"""The loop behind the front door.

The door saves what arrives and answers at once. This loop does the rest, a
round every couple of seconds, for each owner:

    intake      saved events become records, tasks and decisions   (the road in)
    review      proposed actions get their policy tier             (the road out)
    dispatch    what is allowed leaves, once                       (the road out)

Each part is safe to run again after a crash, so the loop needs no state of
its own: it starts by putting back whatever was caught mid-way, and goes on.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.adapters import build_world
from operator_agent.adapters.discovery import WorldDiscovery
from operator_agent.adapters.simhours import MarketSync, build_simhours, market_timeout_s
from operator_agent.agents import (
    Executor,
    ModelReader,
    TaskReport,
    TaskRunner,
    build_reviewer,
    wake_the_planner,
)
from operator_agent.agents.checkpoints import open_checkpointer
from operator_agent.db import unit_of_work
from operator_agent.db.tables import RunSession
from operator_agent.domain.enums import Mode, SessionState
from operator_agent.intake import Intake, Reader
from operator_agent.models import Router, build_router
from operator_agent.outbox import Dispatcher, review_pending
from operator_agent.ports import World
from operator_agent.registries import Registries
from operator_agent.settings import Settings

log = logging.getLogger(__name__)


@dataclass
class CycleReport:
    events: int = 0
    reviewed: int = 0
    sent: int = 0

    @property
    def idle(self) -> bool:
        return not (self.events or self.reviewed or self.sent)


class Worker:
    def __init__(
        self,
        *,
        sessions: async_sessionmaker[AsyncSession],
        registries: Registries,
        mode: Mode,
        world: World | None,
        reader: Reader | None = None,
        runner: TaskRunner | None = None,
        market: MarketSync | None = None,
        tasks_per_round: int = 3,
        interval_s: float = 2.0,
        port_timeout_s: float = 20.0,
        port_max_attempts: int = 3,
    ) -> None:
        self._sessions = sessions
        self._registries = registries
        self._mode = mode
        self._world = world
        self._interval_s = interval_s
        self._runner = runner
        self._market = market
        self._tasks_per_round = tasks_per_round
        self._intake = Intake(sessions=sessions, registries=registries, mode=mode, reader=reader)
        self._dispatcher = (
            Dispatcher(
                sessions=sessions,
                world=world,
                mode=mode,
                timeout_s=port_timeout_s,
                max_attempts=port_max_attempts,
                registries=registries,
            )
            if world is not None
            else None
        )

    async def recover(self) -> None:
        """After a start: put back what was caught mid-way by the last stop."""
        for owner_id in self._registries.owners:
            events = await self._intake.recover(owner_id)
            actions = await self._dispatcher.recover(owner_id) if self._dispatcher else 0
            tasks = await self._runner.recover(owner_id) if self._runner else 0
            if events or actions or tasks:
                log.info(
                    "recovered for %s: %d events, %d actions, %d tasks",
                    owner_id,
                    events,
                    actions,
                    tasks,
                )

    async def cycle(self) -> CycleReport:
        report = CycleReport()
        if self._market is not None:
            # A market's owner, products and prospects are read before its events:
            # a reply from someone not yet known would be turned away.
            await self._market.run_once()
            if await self._market.pending():
                return report
            await self._market.poll_approvals()
            await self._market.ask_those_who_wrote()
        for owner_id in self._registries.owners:
            handled = await self._intake.run_once(owner_id)
            report.events += handled.done
            if self._market is not None and handled.done:
                await self._market.after_events()
            now = await self._virtual_now(owner_id)
            if now is None:
                continue  # no run is open: nothing may be reviewed or sent
            async with unit_of_work(self._sessions) as db:
                reviewed = await review_pending(
                    db, self._registries, owner_id, now=now, mode=self._mode
                )
            report.reviewed += len(reviewed)
            if self._runner is not None:
                async with unit_of_work(self._sessions) as db:
                    await wake_the_planner(db, self._registries, owner_id, now)
            if self._dispatcher is not None and self._world is not None:
                # A local clock follows the run's time. A real one is its own.
                move = getattr(self._world.clock, "set", None)
                if callable(move):
                    move(now)
                report.sent += (await self._dispatcher.run_once(owner_id)).sent
        return report

    async def run_forever(self, stop: asyncio.Event | None = None) -> None:
        stop = stop or asyncio.Event()
        await self.recover()
        while not stop.is_set():
            try:
                report = await self.cycle()
                if not report.idle:
                    log.info(
                        "round: %d events, %d reviewed, %d sent",
                        report.events,
                        report.reviewed,
                        report.sent,
                    )
            except Exception as error:  # noqa: BLE001 - the loop outlives one bad round
                log.error("a round failed: %s", type(error).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self._interval_s)

    async def run_tasks(self) -> TaskReport:
        """One round of the agents' queue. Apart from ``cycle``, because a model
        call takes seconds and intake and the dispatcher should not wait for it."""
        total = TaskReport()
        if self._runner is None:
            return total
        for owner_id in self._registries.owners:
            report = await self._runner.run_once(owner_id, limit=self._tasks_per_round)
            total.done += report.done
            total.retry += report.retry
            total.failed += report.failed
            total.waiting += report.waiting
        return total

    async def run_tasks_forever(self, stop: asyncio.Event) -> None:
        while self._runner is not None and not stop.is_set():
            try:
                report = await self.run_tasks()
                if report.done or report.failed:
                    log.info("agents: %d tasks done, %d failed", report.done, report.failed)
            except Exception as error:  # noqa: BLE001 - the loop outlives one bad round
                log.error("an agents round failed: %s", type(error).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self._interval_s)

    async def _virtual_now(self, owner_id: str) -> datetime | None:
        async with unit_of_work(self._sessions) as db:
            return await db.scalar(
                select(RunSession.virtual_now).where(
                    RunSession.owner_id == owner_id,
                    RunSession.state == SessionState.OPEN,
                    RunSession.start_answer["accepted"].as_boolean(),
                )
            )


def _world(
    settings: Settings, sessions: async_sessionmaker[AsyncSession]
) -> tuple[World | None, MarketSync | None]:
    if settings.mode is Mode.SIMHOURS:
        if not settings.simhours_acts:
            # Listening only: every event is saved and answered, nothing is sent.
            log.warning("OA_SIMHOURS_ACTS is off: the system listens and sends nothing")
            return None, None
        simhours = build_simhours(settings, sessions)
        return simhours.world, simhours.market
    return build_world(settings), None


async def serve(
    settings: Settings,
    registries: Registries,
    sessions: async_sessionmaker[AsyncSession],
    stop: asyncio.Event,
) -> None:
    """Run everything behind the door until ``stop`` is set: the loop, and the
    agents if model calls are turned on."""
    router = build_router(settings)
    if settings.world_tools_dir:
        discovery = WorldDiscovery(sessions=sessions, folder=Path(settings.world_tools_dir))
        background = asyncio.create_task(_discover_until(discovery, stop))
        try:
            await _serve(settings, registries, sessions, stop, router)
        finally:
            await background
        return
    await _serve(settings, registries, sessions, stop, router)


async def _discover_until(discovery: WorldDiscovery, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await discovery.run_once()
        except Exception as error:  # noqa: BLE001 - listing tools must never stop the system
            log.warning("world discovery failed: %s", type(error).__name__)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=5)


async def _serve(
    settings: Settings,
    registries: Registries,
    sessions: async_sessionmaker[AsyncSession],
    stop: asyncio.Event,
    router: Router,
) -> None:
    world, market = _world(settings, sessions)
    common: dict[str, Any] = {
        "sessions": sessions,
        "registries": registries,
        "mode": settings.mode,
        "world": world,
        "market": market,
        "interval_s": settings.worker_interval_s,
        "port_timeout_s": (
            market_timeout_s(settings)
            if settings.mode is Mode.SIMHOURS
            else settings.port_timeout_s
        ),
        "port_max_attempts": settings.port_max_attempts,
    }
    if not router.ready:
        log.warning("model calls are off or no provider is there: the agents will not run")
        await Worker(**common).run_forever(stop)
        return
    async with open_checkpointer(settings) as checkpointer:
        executor = Executor(
            sessions=sessions,
            registries=registries,
            router=router,
            mode=settings.mode,
            checkpointer=checkpointer,
            review=build_reviewer(router) if settings.reviewer_enabled else None,
        )
        worker = Worker(
            **common,
            reader=ModelReader(router),
            runner=TaskRunner(
                sessions=sessions,
                executor=executor,
                router=router,
                max_attempts=settings.task_max_attempts,
                # In a market the clock does not wait: one team's reply must not
                # queue behind another's.
                parallel=settings.mode is Mode.SIMHOURS,
            ),
            tasks_per_round=settings.tasks_per_round,
        )
        await asyncio.gather(worker.run_forever(stop), worker.run_tasks_forever(stop))
