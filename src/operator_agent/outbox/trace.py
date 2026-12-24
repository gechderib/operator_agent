"""One line in the record for each decision the road out takes."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from operator_agent.db.tables import OutboxAction, TraceStep
from operator_agent.domain.enums import Mode


def record(
    db: AsyncSession,
    action: OutboxAction,
    *,
    step: str,
    outcome: dict[str, Any],
    reason: str,
    mode: Mode,
    at: datetime,
    run_id: str | None = None,
) -> None:
    """What was decided about an action and why. Never the action's text:
    the outbox row holds that, and the record points at it."""
    db.add(
        TraceStep(
            owner_id=action.owner_id,
            run_id=run_id,
            task_id=action.task_id,
            step=step,
            trigger=f"outbox:{action.meaning_key}",
            agent=action.created_by,
            action={"action_id": str(action.id), "type": action.action_type.value, **outcome},
            reason=reason,
            mode=mode,
            virtual_at=at,
        )
    )
