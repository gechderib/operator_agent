"""The owner decided something: an approval, or a change to a price or a rule.

Both arrive as events through the front door, which only Sim Hours can reach
with the endpoint's key. A mail that *says* the owner agreed is a reply from a
prospect and never comes this way.
"""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from operator_agent.db.tables import (
    Approval,
    InboundEvent,
    MemoryEntry,
    OutboxAction,
    OwnerChange,
    PipelineEntry,
    Prospect,
)
from operator_agent.domain.enums import ActionType, MemoryScope, OutboxStatus, PipelineState
from operator_agent.domain.shapes import PipelineUpdate
from operator_agent.intake import learning
from operator_agent.intake.payloads import Decision, OwnerEdit
from operator_agent.intake.steps import Ctx, TryLater, agent_for, queue_task, remember
from operator_agent.outbox import PipelineDraft, approvals, control, effective, propose
from operator_agent.registries import overlay

_KEY_PREFIX = f"{ActionType.REQUEST_APPROVAL.value}:"
_PART = {
    ActionType.SEND_MAIL: "mail",
    ActionType.SUBMIT_ORDER: "order",
    ActionType.BOOK_CALL: "call",
}
_RECHECK = (ActionType.SEND_MAIL, ActionType.SUBMIT_ORDER, ActionType.BOOK_CALL)
_NO_RECHECK = frozenset({"pause", "resume", "forget"})


# --- approval.decided -----------------------------------------------------------------


async def _find_approval(db: AsyncSession, owner_id: str, refs: tuple[str, ...]) -> Approval | None:
    """The approval a decision names. The service may name it by its own
    reference, or echo one of ours: the approval, the action, or the key the
    request was sent under."""
    for ref in refs:
        found = await approvals.find(db, owner_id, external_ref=ref)
        if found is not None:
            return found
        candidate = ref.removeprefix(_KEY_PREFIX)
        try:
            as_id = uuid.UUID(candidate)
        except ValueError:
            continue
        found = await db.scalar(
            select(Approval)
            .where(
                Approval.owner_id == owner_id,
                (Approval.id == as_id) | (Approval.action_id == as_id),
            )
            .with_for_update()
        )
        if found is not None:
            return found
    return None


def _as_draft_change(action_type: ActionType, edit: dict[str, Any]) -> dict[str, Any]:
    """An owner's edit in the shape of the draft it changes. An edit that
    names the fields directly ("body": ...) is placed under the right part."""
    part = _PART.get(action_type)
    if part is None or part in edit:
        return edit
    top = {name: edit[name] for name in ("discount_pct", "claims") if name in edit}
    inner = {name: value for name, value in edit.items() if name not in top}
    return {**top, part: inner} if inner else top


async def _order_refused(
    db: AsyncSession,
    event: InboundEvent,
    ctx: Ctx,
    order: OutboxAction,
    note: str,
    result: dict[str, Any],
) -> None:
    """The owner said no to an order. The team is not dropped and not left as
    it was: it is with the owner, here and in the market's record, with the
    reason; and the planner is told, so the person hears where they stand."""
    if order.prospect_id is None:
        return
    prospect = await db.get(Prospect, order.prospect_id)
    if prospect is None:
        return
    reason = "The owner did not approve the pilot order for this team. " + (
        f"Their note: {note}" if note else "They gave no note."
    )
    moved = await db.execute(
        update(PipelineEntry)
        .where(
            PipelineEntry.owner_id == event.owner_id,
            PipelineEntry.prospect_id == prospect.id,
            PipelineEntry.state.not_in(
                (
                    PipelineState.OPTED_OUT,
                    PipelineState.DECLINED,
                    PipelineState.PILOT_ORDERED,
                    PipelineState.WITH_OWNER,
                )
            ),
        )
        .values(
            state=PipelineState.WITH_OWNER,
            reason=reason[:1000],
            state_changed_at=event.virtual_at,
            next_action=None,
            next_due_at=None,
        )
    )
    if moved.rowcount:
        await propose(
            db,
            owner_id=event.owner_id,
            draft=PipelineDraft(
                update=PipelineUpdate(
                    prospect_ref=prospect.external_ref,
                    state=PipelineState.WITH_OWNER,
                    reason=reason[:1000],
                )
            ),
            key_parts=(prospect.id, "with_owner", "order-refused", order.id),
            created_by="system",
            now=event.virtual_at,
            product_id=order.product_id,
        )
    agent = agent_for(ctx.registries, "event:approval.decided")
    if agent is not None:
        await queue_task(
            db,
            event,
            kind="approval_decided",
            agent=agent,
            dedupe_key=f"order-refused:{order.id}",
            prospect_id=order.prospect_id,
            person_id=order.person_id,
            payload={
                **result,
                "kind": "pilot-order",
                "note": "The owner did not approve this team's pilot order, so no order is "
                "placed and the team is with the owner. Have the person told plainly, once: "
                f"no order is placed and the owner will be in touch. Owner's note: {note}",
            },
        )


async def handle_approval(
    db: AsyncSession, event: InboundEvent, ctx: Ctx, decision: Decision | None
) -> dict[str, Any]:
    if decision is None:
        return {"outcome": "unreadable", "note": "The payload names no decision."}
    approval = await _find_approval(db, event.owner_id, decision.refs)
    if approval is None:
        raise TryLater("the decision names an approval that is not recorded yet")

    waiting = await db.get(OutboxAction, approval.action_id)
    assert waiting is not None
    edit = _as_draft_change(waiting.action_type, decision.edit) if decision.edit else None
    try:
        action = await approvals.decide(
            db,
            approval,
            approved=decision.approved,
            at=event.virtual_at,
            mode=ctx.mode,
            edit=edit if decision.approved else None,
            note=decision.note,
        )
    except approvals.NotWaiting as error:
        return {"outcome": "already_decided", "approval_id": str(approval.id), "note": str(error)}
    except (ValidationError, ValueError):
        # The owner's edit does not make a valid draft. Sending the unedited
        # version would go against what they decided, so nothing moves.
        return {
            "outcome": "edit_not_applied",
            "approval_id": str(approval.id),
            "note": "The owner's edit is not a valid change to this action. It still waits.",
        }

    result = {
        "outcome": "approved" if decision.approved else "refused",
        "approval_id": str(approval.id),
        "action_id": str(action.id),
        "action_status": action.status.value,
        "edited": bool(edit and decision.approved),
    }
    asked = waiting.action_type is ActionType.REQUEST_APPROVAL
    if asked and decision.approved:
        # The owner said yes to a question an agent asked. The planner is told,
        # or the answer would sit in the database and nobody would act on it.
        agent = agent_for(ctx.registries, "event:approval.decided")
        if agent is not None:
            await queue_task(
                db,
                event,
                kind="approval_decided",
                agent=agent,
                dedupe_key=f"approval:{approval.id}",
                prospect_id=action.prospect_id,
                person_id=action.person_id,
                payload={**result, "kind": approval.kind, "note": decision.note or ""},
            )
    if waiting.action_type is ActionType.SUBMIT_ORDER and not decision.approved:
        await _order_refused(db, event, ctx, waiting, decision.note or "", result)
    if result["edited"] or not decision.approved:
        # What the owner changed or refused is a lesson for later drafts.
        changed = ", ".join(sorted(_leaves(edit))) if result["edited"] and edit else ""
        remember(
            db,
            event,
            scope=MemoryScope.BUSINESS,
            subject_ref=action.product_id or event.owner_id,
            kind="owner_edit" if result["edited"] else "owner_refusal",
            content=(
                f"The owner changed {changed} of a {approval.kind} before approving it."
                if result["edited"]
                else f"The owner refused a {approval.kind}. {decision.note}".strip()
            ),
            importance=8,
        )
        agent = agent_for(ctx.registries, "event:approval.decided")
        if agent is not None:
            await queue_task(
                db,
                event,
                kind="approval_decided",
                agent=agent,
                dedupe_key=f"approval:{approval.id}",
                prospect_id=action.prospect_id,
                person_id=action.person_id,
                payload={**result, "kind": approval.kind},
            )
    return result


def _leaves(value: dict[str, Any], prefix: str = "") -> list[str]:
    names: list[str] = []
    for name, inner in value.items():
        path = f"{prefix}{name}"
        names += _leaves(inner, f"{path}.") if isinstance(inner, dict) else [path]
    return names


# --- owner.changed --------------------------------------------------------------------


def _describe(edit: OwnerEdit) -> str:
    subject = f" of {edit.product_id}" if edit.product_id else ""
    value = edit.value
    if edit.kind == overlay.PRICE:
        text = f"The owner set the price{subject} to ${value.get('price_usd')}."
    elif edit.kind == overlay.PILOT_PRICE:
        text = f"The owner set the pilot price{subject} to ${value.get('price_usd')}."
    elif edit.kind == overlay.MAX_DISCOUNT:
        text = f"The owner set the largest discount{subject} to {value.get('pct')}%."
    elif edit.kind == overlay.PRODUCT_STATUS:
        text = f"The owner set the status{subject} to {value.get('status')}."
    elif edit.kind == overlay.OUTREACH:
        text = f"The owner changed how often people may be written to: {value}."
    elif edit.kind == overlay.SMALL_TEAM:
        text = (
            f"Teams under {value.get('under')} people need the owner's written yes before "
            "an order, and are not written to first."
        )
    elif edit.kind == overlay.RULE:
        text = f"The owner added or changed a rule: {value.get('text')}"
    elif edit.kind == "forget":
        who = value.get("prospect_ref") or value.get("person_ref")
        text = f"The owner asked that what is recorded about {who} be forgotten."
    elif edit.kind in ("pause", "resume"):
        text = "The owner paused the work." if edit.kind == "pause" else "The owner resumed."
    else:
        text = "The owner changed something this system could not read. It is kept as sent."
    return f"{text} {edit.note}".strip()


# How a note about each kind of change begins: what a later change replaces.
_TOPIC = {
    overlay.PRICE: "The owner set the price",
    overlay.PILOT_PRICE: "The owner set the pilot price",
    overlay.MAX_DISCOUNT: "The owner set the largest discount",
    overlay.PRODUCT_STATUS: "The owner set the status",
    overlay.OUTREACH: "The owner changed how often",
    overlay.SMALL_TEAM: "Teams under",
}


async def handle_owner_change(
    db: AsyncSession, event: InboundEvent, ctx: Ctx, edits: list[OwnerEdit]
) -> dict[str, Any]:
    products = {
        product.id for product in await effective.products_now(db, ctx.registries, event.owner_id)
    }
    applied: list[str] = []
    for index, edit in enumerate(edits):
        product_id = edit.product_id if edit.product_id in products else None
        if edit.kind in (overlay.PRICE, overlay.PILOT_PRICE, overlay.PRODUCT_STATUS):
            if product_id is None and len(products) == 1:
                product_id = next(iter(products))  # the owner has one product: it is that one
            if product_id is None:
                edit = OwnerEdit(
                    overlay.OTHER, None, {"unplaced": edit.kind, **edit.value}, edit.note
                )
        if edit.kind == "pause":
            await control.pause(
                db, event.owner_id, reason=edit.note or "owner.changed", at=event.virtual_at
            )
        elif edit.kind == "resume":
            await control.resume(
                db, event.owner_id, reason=edit.note or "owner.changed", at=event.virtual_at
            )
        created = await db.scalar(
            insert(OwnerChange)
            .values(
                id=uuid.uuid4(),
                owner_id=event.owner_id,
                kind=edit.kind,
                product_id=product_id,
                value=edit.value,
                note=edit.note,
                source=f"{event.run_id}:{event.event_id}:{index}"[:200],
                effective_at=event.virtual_at,
            )
            .on_conflict_do_nothing(index_elements=[OwnerChange.owner_id, OwnerChange.source])
            .returning(OwnerChange.id)
        )
        if created is None:
            continue
        applied.append(edit.kind)
        if edit.kind == "forget":
            await learning.forget(
                db,
                event.owner_id,
                event.virtual_at,
                prospect_ref=edit.value.get("prospect_ref"),
                person_ref=edit.value.get("person_ref"),
            )
        subject = product_id or event.owner_id
        note = MemoryEntry(
            owner_id=event.owner_id,
            scope=MemoryScope.BUSINESS,
            subject_ref=subject[:200],
            kind="owner_change",
            content=_describe(OwnerEdit(edit.kind, product_id, edit.value, edit.note)),
            source=f"event:{event.kind}:{event.event_id}"[:200],
            importance=9 if edit.kind in overlay.APPLIED_BY_CODE else 10,
            observed_at=event.virtual_at,
        )
        # A second change to the same thing replaces the first: the older note
        # keeps its row, marked as replaced, and is no longer shown to an agent.
        topic = _TOPIC.get(edit.kind)
        if topic is not None:
            older = list(
                await db.scalars(
                    select(MemoryEntry)
                    .where(
                        MemoryEntry.owner_id == event.owner_id,
                        MemoryEntry.scope == MemoryScope.BUSINESS,
                        MemoryEntry.kind == "owner_change",
                        MemoryEntry.subject_ref == subject[:200],
                        MemoryEntry.content.like(f"{topic}%"),
                        MemoryEntry.replaced_at.is_(None),
                        MemoryEntry.forgotten_at.is_(None),
                    )
                    .order_by(MemoryEntry.observed_at.desc())
                )
            )
            for entry in older:
                entry.replaced_at = event.virtual_at
            if older:
                note.replaces_id = older[0].id
        db.add(note)

    rechecked = 0
    # A pause, a resume or a request to forget changes no price and no limit, so
    # what the owner already approved stays approved.
    if any(kind not in _NO_RECHECK for kind in applied):
        # What was allowed under the old price or limit, and has not left yet,
        # goes back through the policy check under the new one.
        moved = await db.execute(
            update(OutboxAction)
            .where(
                OutboxAction.owner_id == event.owner_id,
                OutboxAction.status == OutboxStatus.READY,
                OutboxAction.action_type.in_(_RECHECK),
            )
            .values(status=OutboxStatus.PROPOSED, not_before=None)
        )
        rechecked = moved.rowcount
    if applied:
        agent = agent_for(ctx.registries, "event:owner.changed")
        if agent is not None:
            await queue_task(
                db,
                event,
                kind="owner_changed",
                agent=agent,
                dedupe_key=f"owner-changed:{event.run_id}:{event.event_id}",
                payload={"changes": applied},
            )
    by_code = [
        kind
        for kind in applied
        if kind in overlay.APPLIED_BY_CODE or kind in ("pause", "resume", "forget")
    ]
    return {
        "outcome": "recorded" if applied else "already_recorded",
        "changes": applied,
        "applied_by_code": by_code,
        "for_the_agents_to_read": [kind for kind in applied if kind not in by_code],
        "rechecked": rechecked,
    }
