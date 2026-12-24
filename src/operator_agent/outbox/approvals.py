"""The owner's decision on an action that was waiting for them."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from operator_agent.db.tables import Approval, OutboxAction
from operator_agent.domain.enums import ApprovalStatus, Mode, OutboxStatus
from operator_agent.outbox import trace
from operator_agent.outbox.drafts import read_draft


class NotWaiting(Exception):
    """The approval does not exist, or was already decided differently."""


async def find(
    db: AsyncSession,
    owner_id: str,
    *,
    approval_id: uuid.UUID | None = None,
    external_ref: str | None = None,
) -> Approval | None:
    """An approval by our id, or by the reference the outside service gave it."""
    query = select(Approval).where(Approval.owner_id == owner_id)
    if approval_id is not None:
        query = query.where(Approval.id == approval_id)
    elif external_ref is not None:
        query = query.where(Approval.external_ref == external_ref)
    else:
        return None
    return await db.scalar(query.with_for_update())


async def decide(
    db: AsyncSession,
    approval: Approval,
    *,
    approved: bool,
    at: datetime,
    mode: Mode,
    edit: dict[str, Any] | None = None,
    note: str = "",
) -> OutboxAction:
    """Apply the owner's decision. A repeat of the same decision changes nothing;
    the opposite decision on a decided approval is refused."""
    action = await db.get(OutboxAction, approval.action_id, with_for_update=True)
    assert action is not None
    wanted = ApprovalStatus.APPROVED if approved else ApprovalStatus.REFUSED
    if approval.status is wanted:
        return action
    if approval.status is not ApprovalStatus.PENDING:
        raise NotWaiting(f"the approval was already {approval.status.value}")

    approval.status = wanted
    approval.decided_at = at
    decided_by = "The owner approved it." if approved else "The owner refused it."
    reason = f"{decided_by} {note}".strip()

    if action.status is OutboxStatus.WAITING_OWNER:
        if approved:
            if edit:
                # The owner changed the action before approving it. The change
                # must still be a valid draft, and it is kept as a lesson.
                merged = _merge(action.payload, edit)
                read_draft(action.action_type, merged)
                action.payload = merged
                approval.owner_edit = edit
            action.status = OutboxStatus.READY
        else:
            action.status = OutboxStatus.REFUSED
            action.done_at = at
        action.policy_reason = f"{action.policy_reason or ''} {reason}".strip()
    # Otherwise the action has moved on while waiting (held by a stop, cancelled
    # after an opt-out): the decision is recorded and the action stays where it is.

    trace.record(
        db,
        action,
        step="approval",
        outcome={"approved": approved, "status": action.status.value, "edited": bool(edit)},
        reason=reason,
        mode=mode,
        at=at,
    )
    return action


def _merge(base: dict[str, Any], change: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for name, value in change.items():
        if isinstance(value, dict) and isinstance(merged.get(name), dict):
            merged[name] = _merge(merged[name], value)
        else:
            merged[name] = value
    return merged
