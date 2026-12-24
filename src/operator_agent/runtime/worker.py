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

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.adapters import build_world
from operator_agent.db import unit_of_work
from operator_agent.db.tables import RunSession
from operator_agent.domain.enums import Mode, SessionState
from operator_agent.intake import Intake, Reader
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
        interval_s: float = 2.0,
        port_timeout_s: float = 20.0,
        port_max_attempts: int = 3,
    ) -> None:
        self._sessions = sessions
        self._registries = registries
        self._mode = mode
        self._world = world
        self._interval_s = interval_s
        self._intake = Intake(sessions=sessions, registries=registries, mode=mode, reader=reader)
        self._dispatcher = (
            Dispatcher(
                sessions=sessions,
                world=world,
                mode=mode,
                timeout_s=port_timeout_s,
                max_attempts=port_max_attempts,
            )
            if world is not None
            else None
        )

    async def recover(self) -> None:
        """After a start: put back what was caught mid-way by the last stop."""
        for owner_id in self._registries.owners:
            events = await self._intake.recover(owner_id)
            actions = await self._dispatcher.recover(owner_id) if self._dispatcher else 0
            if events or actions:
                log.info("recovered for %s: %d events, %d actions", owner_id, events, actions)

    async def cycle(self) -> CycleReport:
        report = CycleReport()
        for owner_id in self._registries.owners:
            report.events += (await self._intake.run_once(owner_id)).done
            now = await self._virtual_now(owner_id)
            if now is None:
                continue  # no run is open: nothing may be reviewed or sent
            async with unit_of_work(self._sessions) as db:
                reviewed = await review_pending(
                    db, self._registries, owner_id, now=now, mode=self._mode
                )
            report.reviewed += len(reviewed)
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

    async def _virtual_now(self, owner_id: str) -> datetime | None:
        async with unit_of_work(self._sessions) as db:
            return await db.scalar(
                select(RunSession.virtual_now).where(
                    RunSession.owner_id == owner_id,
                    RunSession.state == SessionState.OPEN,
                    RunSession.start_answer["accepted"].as_boolean(),
                )
            )


def build_worker(
    settings: Settings,
    registries: Registries,
    sessions: async_sessionmaker[AsyncSession],
    *,
    reader: Reader | None = None,
) -> Worker:
    world: World | None
    try:
        world = build_world(settings)
    except NotImplementedError as error:
        # Intake and the policy check still run. Nothing is sent until the
        # adapters for this mode exist.
        log.warning("no world for mode %s: %s Nothing will be sent.", settings.mode.value, error)
        world = None
    return Worker(
        sessions=sessions,
        registries=registries,
        mode=settings.mode,
        world=world,
        reader=reader,
        interval_s=settings.worker_interval_s,
        port_timeout_s=settings.port_timeout_s,
        port_max_attempts=settings.port_max_attempts,
    )
