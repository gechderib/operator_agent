"""Recording that a person asked to be left alone.

This is the one thing intake does that must hold whatever else fails, so it
is plain code and happens in the same transaction as the reply's own record:
the person is marked, and everything waiting to reach them is cancelled.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from operator_agent.db.tables import (
    Commitment,
    OutboxAction,
    Person,
    PipelineEntry,
    Prospect,
    Task,
)
from operator_agent.domain.enums import (
    CommitmentStatus,
    ContactState,
    OutboxStatus,
    PipelineState,
    TaskStatus,
)
from operator_agent.domain.shapes import PipelineUpdate
from operator_agent.outbox import PipelineDraft, propose

SYSTEM = "system"
_NOT_GONE = (
    OutboxStatus.PROPOSED,
    OutboxStatus.WAITING_OWNER,
    OutboxStatus.READY,
    OutboxStatus.HELD,
)
REASON = "[R1] The person asked to be left alone."


async def opt_out(db: AsyncSession, person: Person, *, at: datetime, source: str) -> dict[str, int]:
    """Mark the person, cancel what was on its way to them, and close the
    prospect if nobody in the team may be written to any more."""
    if person.contact_state is not ContactState.OPTED_OUT:
        person.contact_state = ContactState.OPTED_OUT
        person.contact_state_reason = f"Asked to be left alone ({source})."[:500]
        person.contact_state_at = at

    cancelled = await db.execute(
        update(OutboxAction)
        .where(
            OutboxAction.owner_id == person.owner_id,
            OutboxAction.person_id == person.id,
            OutboxAction.status.in_(_NOT_GONE),
        )
        .values(
            status=OutboxStatus.CANCELLED,
            done_at=at,
            policy_reason=func.concat(func.coalesce(OutboxAction.policy_reason, ""), " ", REASON),
        )
    )
    tasks = await db.execute(
        update(Task)
        .where(
            Task.owner_id == person.owner_id,
            Task.person_id == person.id,
            Task.status == TaskStatus.QUEUED,
        )
        .values(status=TaskStatus.CANCELLED, finished_at=at, error="the person opted out")
    )
    await db.execute(
        update(Commitment)
        .where(
            Commitment.owner_id == person.owner_id,
            Commitment.person_id == person.id,
            Commitment.status == CommitmentStatus.OPEN,
        )
        .values(status=CommitmentStatus.WITHDRAWN, closed_at=at)
    )

    await db.flush()
    still_open = await db.scalar(
        select(func.count())
        .select_from(Person)
        .where(
            Person.owner_id == person.owner_id,
            Person.prospect_id == person.prospect_id,
            Person.contact_state == ContactState.OK,
        )
    )
    closed = 0
    if not still_open:
        closed = await _close_prospect(db, person, at)
    else:
        await _tell_the_market(db, person, at)
    return {"cancelled": cancelled.rowcount, "tasks": tasks.rowcount, "prospect_closed": closed}


async def _tell_the_market(db: AsyncSession, person: Person, at: datetime) -> None:
    """A colleague may still be written to, so the team stays where it is. The
    market's record of who asked to be left alone is still told, once."""
    prospect = await db.get(Prospect, person.prospect_id)
    entry = await db.scalar(
        select(PipelineEntry)
        .where(
            PipelineEntry.owner_id == person.owner_id,
            PipelineEntry.prospect_id == person.prospect_id,
        )
        .limit(1)
    )
    if prospect is None or entry is None:
        return
    await propose(
        db,
        owner_id=person.owner_id,
        draft=PipelineDraft(
            update=PipelineUpdate(
                prospect_ref=prospect.external_ref,
                state=entry.state,
                reason="One person asked to be left alone. Others in the team did not.",
                opted_out_person_ref=person.external_ref,
            )
        ),
        key_parts=(person.id, "opted-out-person"),
        created_by=SYSTEM,
        now=at,
    )


async def _close_prospect(db: AsyncSession, person: Person, at: datetime) -> int:
    prospect = await db.get(Prospect, person.prospect_id)
    if prospect is None:
        return 0
    entries = await db.execute(
        update(PipelineEntry)
        .where(
            PipelineEntry.owner_id == person.owner_id,
            PipelineEntry.prospect_id == prospect.id,
            PipelineEntry.state != PipelineState.OPTED_OUT,
        )
        .values(
            state=PipelineState.OPTED_OUT,
            reason="Everyone we could write to in this team asked to be left alone.",
            state_changed_at=at,
            next_action=None,
            next_due_at=None,
        )
    )
    # The market's own pipeline record is told through the outbox, like
    # everything else that leaves.
    await propose(
        db,
        owner_id=person.owner_id,
        draft=PipelineDraft(
            update=PipelineUpdate(
                prospect_ref=prospect.external_ref,
                state=PipelineState.OPTED_OUT,
                reason="Asked to be left alone.",
                opted_out_person_ref=person.external_ref,
            )
        ),
        key_parts=(prospect.id, "opted-out"),
        created_by=SYSTEM,
        now=at,
    )
    return max(entries.rowcount, 1)
