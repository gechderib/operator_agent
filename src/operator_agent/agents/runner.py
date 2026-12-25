"""The task queue: which agent runs next, and what happens when it ends.

A task is one piece of work for one agent. This runner takes the tasks that
are due, one at a time, and hands each to the executor. A task is claimed
only while the road out is open (a run is open and the owner has not paused),
so a stop also stops the agents from thinking.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.agents.executor import Executor, OverBudget
from operator_agent.db import unit_of_work
from operator_agent.db.tables import PipelineEntry, RunSession, Task
from operator_agent.domain.enums import URGENT_TASKS, PipelineState, SessionState, TaskStatus
from operator_agent.models import ModelUnavailable, Router
from operator_agent.outbox import control

log = logging.getLogger(__name__)
WORKER = "runner"


@dataclass
class TaskReport:
    done: int = 0
    retry: int = 0
    failed: int = 0
    waiting: int = 0  # left in the queue: no model could answer
    summaries: list[str] = field(default_factory=list)


class TaskRunner:
    def __init__(
        self,
        *,
        sessions: async_sessionmaker[AsyncSession],
        executor: Executor,
        router: Router,
        max_attempts: int = 2,
        parallel: bool = False,
    ) -> None:
        self._sessions = sessions
        self._executor = executor
        self._router = router
        self._max_attempts = max_attempts
        # Tasks of one round side by side: each has its own database session.
        self._parallel = parallel

    async def recover(self, owner_id: str) -> int:
        """Tasks that were running when the process stopped go back in the
        queue. Their checkpoints are kept, so each continues where it was."""
        async with unit_of_work(self._sessions) as db:
            moved = await db.execute(
                update(Task)
                .where(Task.owner_id == owner_id, Task.status == TaskStatus.CLAIMED)
                .values(status=TaskStatus.QUEUED, claimed_by=None)
            )
            return moved.rowcount

    async def run_once(self, owner_id: str, *, limit: int = 3) -> TaskReport:
        report = TaskReport()
        if not self._router.ready:
            return report  # no model: nothing is claimed and nothing is counted
        tried: set[Any] = set()
        if self._parallel:
            for _ in range(limit):
                task_id = await self._claim(owner_id, tried)
                if task_id is None:
                    break
                tried.add(task_id)
            await asyncio.gather(*(self._run(task_id, report) for task_id in tried))
            return report
        for _ in range(limit):
            task_id = await self._claim(owner_id, tried)
            if task_id is None:
                break
            tried.add(task_id)
            await self._run(task_id, report)
        return report

    async def _claim(self, owner_id: str, tried: set[Any]) -> Any | None:
        async with unit_of_work(self._sessions) as db:
            gate = await control.writing_gate(db, owner_id)
            if not gate.open:
                return None
            now = await db.scalar(
                select(RunSession.virtual_now).where(
                    RunSession.owner_id == owner_id, RunSession.state == SessionState.OPEN
                )
            )
            query = (
                select(Task)
                .where(
                    Task.owner_id == owner_id,
                    Task.status == TaskStatus.QUEUED,
                    Task.due_at <= now,
                )
                .order_by(Task.kind.not_in(URGENT_TASKS), Task.due_at, Task.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if tried:
                query = query.where(Task.id.not_in(tried))
            task = await db.scalar(query)
            if task is None:
                return None
            task.status = TaskStatus.CLAIMED
            task.claimed_by = WORKER
            task.claimed_at = now
            task.attempts += 1
            return task.id

    async def _run(self, task_id: Any, report: TaskReport) -> None:
        try:
            outcome = await self._executor.run(task_id)
        except (ModelUnavailable, OverBudget) as error:
            # Not the task's fault. It waits, and the attempt is not counted.
            await self._put_back(task_id, str(error), count=False)
            report.waiting += 1
            return
        except Exception as error:  # noqa: BLE001 - one bad task must not stop the queue
            log.error("task %s failed: %s", task_id, type(error).__name__)
            if await self._put_back(task_id, f"{type(error).__name__} while running", count=True):
                report.retry += 1
            else:
                report.failed += 1
            return
        async with unit_of_work(self._sessions) as db:
            task = await db.get(Task, task_id, with_for_update=True)
            assert task is not None
            now = await db.scalar(
                select(RunSession.virtual_now)
                .where(RunSession.owner_id == task.owner_id)
                .order_by(RunSession.created_at.desc())
                .limit(1)
            )
            task.status = TaskStatus.DONE
            task.finished_at = now
            task.error = None
            task.result = {
                "summary": outcome.summary,
                "turns": outcome.turns,
                "tools": list(outcome.tools_used),
                "stopped_because": outcome.stopped_because,
            }
            await self._after(db, task, now)
        report.done += 1
        report.summaries.append(outcome.summary)

    async def _after(self, db: AsyncSession, task: Task, now: Any) -> None:
        """What a finished task means for the pipeline, decided by code."""
        if task.kind == "research" and task.prospect_id is not None:
            await db.execute(
                update(PipelineEntry)
                .where(
                    PipelineEntry.owner_id == task.owner_id,
                    PipelineEntry.prospect_id == task.prospect_id,
                    PipelineEntry.state == PipelineState.NEW,
                )
                .values(
                    state=PipelineState.RESEARCHED,
                    reason="Research is done.",
                    state_changed_at=now,
                )
            )

    async def _put_back(self, task_id: Any, note: str, *, count: bool) -> bool:
        """True if the task will be tried again."""
        async with unit_of_work(self._sessions) as db:
            task = await db.get(Task, task_id, with_for_update=True)
            if task is None:
                return False
            task.error = note[:500]
            task.claimed_by = None
            if not count:
                task.attempts = max(task.attempts - 1, 0)
                task.status = TaskStatus.QUEUED
                return True
            if task.attempts >= self._max_attempts:
                task.status = TaskStatus.FAILED
                return False
            task.status = TaskStatus.QUEUED
            return True
