"""When the planner runs.

The lead agent is the only one that decides what happens next for a prospect.
It costs a model call, so plain code decides when it is worth waking it:

* once when a run opens, to write the campaign plan;
* at most once per virtual day after that, and only if some prospect is
  waiting for a decision;
* not again for the same waiting teams in the same states: if it looked at
  them and left them as they are, it is asked again only after a week.

Events that need its judgement (a refusal, a changed rule, a call that took
place) queue their own task for it in intake.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta

from sqlalchemy import exists, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from operator_agent.db.tables import OutboxAction, PipelineEntry, RunSession, Task
from operator_agent.domain.enums import OutboxStatus, PipelineState, SessionState, TaskStatus
from operator_agent.registries import Registries

_SETTLED = (PipelineState.DECLINED, PipelineState.OPTED_OUT, PipelineState.PILOT_ORDERED)
_IN_HAND = (TaskStatus.QUEUED, TaskStatus.CLAIMED)
_ON_ITS_WAY = (
    OutboxStatus.PROPOSED,
    OutboxStatus.WAITING_OWNER,
    OutboxStatus.READY,
    OutboxStatus.SENDING,
)


LOOK_AGAIN_AFTER = timedelta(days=7)


async def waiting_for_a_decision(db: AsyncSession, owner_id: str) -> list[str]:
    """Prospects with nothing scheduled, nothing queued and nothing on its
    way, each as "<prospect id>:<state>", in a fixed order."""
    has_task = exists().where(
        Task.owner_id == owner_id,
        Task.prospect_id == PipelineEntry.prospect_id,
        Task.status.in_(_IN_HAND),
    )
    has_action = exists().where(
        OutboxAction.owner_id == owner_id,
        OutboxAction.prospect_id == PipelineEntry.prospect_id,
        OutboxAction.status.in_(_ON_ITS_WAY),
    )
    rows = await db.execute(
        select(PipelineEntry.prospect_id, PipelineEntry.state)
        .where(
            PipelineEntry.owner_id == owner_id,
            PipelineEntry.state.not_in(_SETTLED),
            PipelineEntry.next_action.is_(None),
            ~has_task,
            ~has_action,
        )
        .order_by(PipelineEntry.prospect_id)
    )
    return [f"{prospect_id}:{state.value}" for prospect_id, state in rows.all()]


async def wake_the_planner(
    db: AsyncSession, registries: Registries, owner_id: str, now: datetime
) -> bool:
    """Queue the lead agent if there is something for it to decide. True if queued."""
    lead = next((a.id for a in registries.agents.values() if "heartbeat" in a.triggers), None)
    run = await db.scalar(
        select(RunSession).where(
            RunSession.owner_id == owner_id,
            RunSession.state == SessionState.OPEN,
            RunSession.start_answer["accepted"].as_boolean(),
        )
    )
    if lead is None or run is None:
        return False
    waiting = await waiting_for_a_decision(db, owner_id)
    if not waiting:
        return False  # nothing needs a decision: no model is called
    seen = hashlib.sha256("|".join(waiting).encode()).hexdigest()[:16]
    last = await db.scalar(
        select(Task)
        .where(Task.owner_id == owner_id, Task.kind == "heartbeat")
        .order_by(Task.due_at.desc())
        .limit(1)
    )
    if (
        last is not None
        and (last.payload or {}).get("seen") == seen
        and now - last.due_at < LOOK_AGAIN_AFTER
    ):
        return False  # it has looked at exactly this and left it as it is
    created = await db.scalar(
        insert(Task)
        .values(
            id=uuid.uuid4(),
            owner_id=owner_id,
            kind="heartbeat",
            agent=lead,
            trigger="heartbeat",
            # One planning run per virtual day, however often this is called.
            dedupe_key=f"heartbeat:{run.run_id}:{now.date().isoformat()}",
            payload={"waiting_for_a_decision": len(waiting), "seen": seen},
            status=TaskStatus.QUEUED,
            due_at=now,
            attempts=0,
        )
        .on_conflict_do_nothing(index_elements=[Task.owner_id, Task.dedupe_key])
        .returning(Task.id)
    )
    return created is not None
