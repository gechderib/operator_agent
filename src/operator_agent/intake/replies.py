"""A reply arrived.

who wrote      found by address among this owner's people, by the system
stop first     a request to be left alone is recorded before anything else
then a task    the conversation agent gets the reply as a form, never as text
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from operator_agent.db.tables import InboundEvent, Person, PipelineEntry, Prospect
from operator_agent.domain.enums import ContactState, MemoryScope, PipelineState
from operator_agent.domain.shapes import PipelineUpdate
from operator_agent.intake.optout import opt_out
from operator_agent.intake.payloads import InboundMail
from operator_agent.intake.reader import Intent, ReplyForm
from operator_agent.intake.steps import Ctx, agent_for, ensure_person, later, queue_task, remember
from operator_agent.outbox import PipelineDraft, propose

_BEFORE_A_REPLY = (PipelineState.NEW, PipelineState.RESEARCHED, PipelineState.CONTACTED)


async def _a_colleague_writes_in(
    db: AsyncSession, event: InboundEvent, person: Person, prospect: Prospect | None
) -> None:
    """Someone at this team asked to be left alone, and now a different person
    writes in on their own. The opt-out was that person's: this one is answered,
    and only this one. The team is open again and the market's record is told."""
    if prospect is None:
        return
    someone_left = await db.scalar(
        select(func.count())
        .select_from(Person)
        .where(
            Person.owner_id == event.owner_id,
            Person.prospect_id == prospect.id,
            Person.id != person.id,
            Person.contact_state == ContactState.OPTED_OUT,
        )
    )
    if not someone_left:
        return
    reason = f"{person.name} wrote in independently. Only they are answered."
    await db.execute(
        update(PipelineEntry)
        .where(
            PipelineEntry.owner_id == event.owner_id,
            PipelineEntry.prospect_id == prospect.id,
            PipelineEntry.state == PipelineState.OPTED_OUT,
        )
        .values(
            state=PipelineState.IN_CONVERSATION, reason=reason, state_changed_at=event.virtual_at
        )
    )
    await propose(
        db,
        owner_id=event.owner_id,
        draft=PipelineDraft(
            update=PipelineUpdate(
                prospect_ref=prospect.external_ref,
                state=PipelineState.IN_CONVERSATION,
                reason=reason,
                inbound_person_ref=person.external_ref,
            )
        ),
        key_parts=(person.id, "inbound-colleague"),
        created_by="system",
        now=event.virtual_at,
    )


async def handle_mail(
    db: AsyncSession,
    event: InboundEvent,
    ctx: Ctx,
    mail: InboundMail | None,
    form: ReplyForm | None,
) -> dict[str, Any]:
    if mail is None or form is None:
        return {"outcome": "unreadable", "note": "No sender address could be found."}

    known = (
        Person.external_ref == mail.person_ref
        if mail.person_ref
        else func.lower(Person.address) == mail.sender
    )
    person = await db.scalar(
        select(Person).where(Person.owner_id == event.owner_id, known).with_for_update()
    )
    if person is None and mail.person_ref and mail.lead_ref:
        # A colleague at a team on the prospect list writes in for the first
        # time. They are on the list through their team, and only they are answered.
        team = await db.scalar(
            select(Prospect).where(
                Prospect.owner_id == event.owner_id, Prospect.external_ref == mail.lead_ref
            )
        )
        if team is not None:
            person = await ensure_person(db, event.owner_id, team.id, mail.person_ref)
    if person is None:
        # Someone not on the prospect list. Nothing is stored about them and
        # nothing is sent: rule R4 allows writing only to people on the list.
        return {"outcome": "unknown_sender"}

    person.last_heard_at = later(person.last_heard_at, event.virtual_at)
    prospect = await db.get(Prospect, person.prospect_id)
    result: dict[str, Any] = {
        "person_id": str(person.id),
        "intent": form.intent.value,
        "read_by": form.read_by,
    }
    if form.addressed_to_agent:
        # Recorded, and passed on as a warning. The text itself goes nowhere.
        result["instruction_in_reply"] = True

    if form.wants_to_stop:
        counts = await opt_out(
            db, person, at=event.virtual_at, source=f"reply {event.event_id}"[:120]
        )
        remember(
            db,
            event,
            scope=MemoryScope.PROSPECT,
            subject_ref=prospect.external_ref if prospect else str(person.prospect_id),
            kind="said",
            content=f"{person.name} asked not to be contacted again.",
            importance=10,
        )
        return {**result, "outcome": "opted_out", **counts}

    await _a_colleague_writes_in(db, event, person, prospect)

    # They answered: the follow-up that was scheduled is no longer the next step.
    await db.execute(
        update(PipelineEntry)
        .where(
            PipelineEntry.owner_id == event.owner_id,
            PipelineEntry.prospect_id == person.prospect_id,
            PipelineEntry.next_action == "draft_followup",
        )
        .values(next_action=None, next_due_at=None)
    )
    await db.execute(
        update(PipelineEntry)
        .where(
            PipelineEntry.owner_id == event.owner_id,
            PipelineEntry.prospect_id == person.prospect_id,
            PipelineEntry.state.in_(_BEFORE_A_REPLY),
        )
        .values(
            state=PipelineState.IN_CONVERSATION,
            reason="They replied.",
            state_changed_at=event.virtual_at,
        )
    )
    if form.intent is Intent.DECLINED:
        # A plain no closes the team for the planner. The one polite answer still goes.
        await db.execute(
            update(PipelineEntry)
            .where(
                PipelineEntry.owner_id == event.owner_id,
                PipelineEntry.prospect_id == person.prospect_id,
                PipelineEntry.state.not_in((PipelineState.OPTED_OUT, PipelineState.PILOT_ORDERED)),
            )
            .values(
                state=PipelineState.DECLINED,
                reason="They said no.",
                state_changed_at=event.virtual_at,
                next_action=None,
                next_due_at=None,
            )
        )
    agent = agent_for(ctx.registries, "task:reply")
    if agent is None:
        return {**result, "outcome": "no_agent", "note": "No agent takes task:reply."}
    queued = await queue_task(
        db,
        event,
        kind="reply",
        agent=agent,
        dedupe_key=f"reply:{event.run_id}:{event.event_id}",
        prospect_id=person.prospect_id,
        person_id=person.id,
        # The form and where to answer. Not the subject and not the body.
        payload={
            "form": form.model_dump(mode="json"),
            "thread_ref": mail.thread_ref,
            "message_ref": mail.message_ref,
            "event": str(event.id),
        },
    )
    if form.intent is Intent.WANTS_PILOT or form.wants_pilot:
        # They said yes. The order is prepared at once; it still waits for the owner.
        orderer = agent_for(ctx.registries, "task:prepare_order")
        if orderer is not None:
            await queue_task(
                db,
                event,
                kind="prepare_order",
                agent=orderer,
                dedupe_key=f"prepare-order:{person.prospect_id}",
                prospect_id=person.prospect_id,
                person_id=person.id,
                # What they said, as a form: the order is written from this, not
                # from a memory the reply task may not have saved yet.
                payload={"event": str(event.id), "form": form.model_dump(mode="json")},
            )
            result["order_task"] = orderer
    return {**result, "outcome": "queued" if queued else "already_queued", "agent": agent}
