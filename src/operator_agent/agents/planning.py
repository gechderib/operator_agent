"""When the planner runs.

The lead agent is the only one that decides what happens next for a prospect.
It costs a model call, so plain code decides when it is worth waking it:

* once when a run opens, to write the campaign plan;
* at most once per virtual day after that, and only if some prospect is
  waiting for a decision.

Events that need its judgement (a refusal, a changed rule, a call that took
place) queue their own task for it in intake.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import exists, func, select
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


async def waiting_for_a_decision(db: AsyncSession, owner_id: str) -> int:
    """Prospects with nothing scheduled, nothing queued and nothing on its way."""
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
    count = await db.scalar(
        select(func.count())
        .select_from(PipelineEntry)
        .where(
            PipelineEntry.owner_id == owner_id,
            PipelineEntry.state.not_in(_SETTLED),
            PipelineEntry.next_action.is_(None),
            ~has_task,
            ~has_action,
        )
    )
    return int(count or 0)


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
    if waiting == 0:
        return False  # nothing needs a decision: no model is called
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
            payload={"waiting_for_a_decision": waiting},
            status=TaskStatus.QUEUED,
            due_at=now,
            attempts=0,
        )
        .on_conflict_do_nothing(index_elements=[Task.owner_id, Task.dedupe_key])
        .returning(Task.id)
    )
    return created is not None
