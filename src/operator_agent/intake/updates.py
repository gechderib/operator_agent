"""Something we started moved on: a call, an order. And the heartbeat."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from operator_agent.db.tables import Booking, InboundEvent, Order, PipelineEntry
from operator_agent.domain.enums import BookingStatus, OrderStatus
from operator_agent.intake import learning
from operator_agent.intake.payloads import StatusUpdate
from operator_agent.intake.steps import Ctx, TryLater, agent_for, queue_task


def _words(status: object, *words: str) -> dict[str, object]:
    return dict.fromkeys(words, status)


_CALL: dict[str, BookingStatus] = {
    **_words(BookingStatus.BOOKED, "booked", "confirmed", "scheduled", "accepted", "rescheduled"),
    **_words(BookingStatus.CANCELLED, "cancelled", "canceled", "declined", "no_show", "missed"),
    **_words(BookingStatus.FAILED, "failed", "error", "rejected"),
}  # type: ignore[dict-item]
_CALL_HELD = frozenset({"completed", "done", "held", "finished", "ended"})
_ORDER: dict[str, OrderStatus] = {
    **_words(OrderStatus.PLACED, "placed", "accepted", "queued", "received", "pending"),
    **_words(OrderStatus.IN_PROGRESS, "in_progress", "running", "building", "started", "working"),
    **_words(OrderStatus.DELIVERED, "delivered", "done", "completed", "released", "succeeded"),
    **_words(OrderStatus.FAILED, "failed", "rejected", "cancelled", "canceled", "error"),
}  # type: ignore[dict-item]


async def handle_call(
    db: AsyncSession, event: InboundEvent, ctx: Ctx, update: StatusUpdate | None
) -> dict[str, Any]:
    if update is None:
        return {"outcome": "unreadable", "note": "The payload names no call or no status."}
    booking = await db.scalar(
        select(Booking)
        .where(
            Booking.owner_id == event.owner_id,
            Booking.external_ref.in_(update.refs) | Booking.booking_key.in_(update.refs),
        )
        .with_for_update()
    )
    if booking is None:
        raise TryLater("the update names a call that is not recorded yet")

    held = update.status in _CALL_HELD
    status = _CALL.get(update.status)
    if status is None and not held:
        return {"outcome": "unknown_status", "booking_id": str(booking.id), "status": update.status}
    if status is not None and event.virtual_at >= booking.status_at:
        booking.status = status
        booking.status_at = event.virtual_at

    result: dict[str, Any] = {
        "outcome": "held" if held else booking.status.value,
        "booking_id": str(booking.id),
    }
    # A call that took place, or fell through, is something to follow up.
    agent = agent_for(ctx.registries, "heartbeat")
    if agent is not None and (held or status is not BookingStatus.BOOKED):
        await queue_task(
            db,
            event,
            kind="call_update",
            agent=agent,
            dedupe_key=f"call:{booking.id}:{update.status}",
            prospect_id=booking.prospect_id,
            person_id=booking.person_id,
            payload=result,
        )
    return result


async def handle_delivery(
    db: AsyncSession, event: InboundEvent, ctx: Ctx, update: StatusUpdate | None
) -> dict[str, Any]:
    if update is None:
        return {"outcome": "unreadable", "note": "The payload names no order or no status."}
    order = await db.scalar(
        select(Order)
        .where(
            Order.owner_id == event.owner_id,
            Order.external_ref.in_(update.refs) | Order.order_key.in_(update.refs),
        )
        .with_for_update()
    )
    if order is None:
        raise TryLater("the update names an order that is not recorded yet")
    status = _ORDER.get(update.status)
    if status is None:
        return {"outcome": "unknown_status", "order_id": str(order.id), "status": update.status}

    # Updates can arrive out of order: an older one never overwrites a newer.
    if event.virtual_at >= order.status_at:
        order.status = status
        order.detail = update.detail
        order.status_at = event.virtual_at
    result = {"outcome": order.status.value, "order_id": str(order.id)}
    agent = agent_for(ctx.registries, "event:delivery.updated")
    if agent is not None:
        await queue_task(
            db,
            event,
            kind="delivery_update",
            agent=agent,
            dedupe_key=f"delivery:{order.id}:{order.status.value}",
            prospect_id=order.prospect_id,
            payload=result,
        )
    return result


async def handle_tick(db: AsyncSession, event: InboundEvent, ctx: Ctx) -> dict[str, Any]:
    """The heartbeat. It looks for work that has come due and queues only
    that. When nothing is due, nothing is queued and no model is called."""
    due = list(
        await db.scalars(
            select(PipelineEntry)
            .where(
                PipelineEntry.owner_id == event.owner_id,
                PipelineEntry.next_action.is_not(None),
                PipelineEntry.next_due_at <= event.virtual_at,
            )
            .order_by(PipelineEntry.next_due_at)
            .limit(100)
            .with_for_update(skip_locked=True)
        )
    )
    queued = 0
    for entry in due:
        assert entry.next_action is not None and entry.next_due_at is not None
        agent = agent_for(ctx.registries, f"task:{entry.next_action}")
        if agent is None:
            continue  # left in place: it shows up as overdue instead of vanishing
        queued += await queue_task(
            db,
            event,
            kind=entry.next_action,
            agent=agent,
            dedupe_key=f"due:{entry.id}:{entry.next_action}:{entry.next_due_at.isoformat()}",
            prospect_id=entry.prospect_id,
            payload={"pipeline_entry": str(entry.id), "product_id": entry.product_id},
            due_at=entry.next_due_at,
        )
        entry.next_action = None
        entry.next_due_at = None
    # The system's own housekeeping, with no model: a forecast whose time has
    # come is scored, and notes that have outgrown their place are folded.
    scored = await learning.score_forecasts(db, event.owner_id, event.virtual_at)
    folded = await learning.compact_memory(db, event.owner_id, event.virtual_at)
    result: dict[str, Any] = {"outcome": "queued" if queued else "nothing_due", "queued": queued}
    if scored:
        result["forecasts_scored"] = scored
    if folded:
        result["notes_folded"] = folded
    return result
