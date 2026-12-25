"""The front door: the five tools of the operator contract as plain methods.

The door does three things and nothing else: it checks what came in, it saves
it, and it answers. It never calls a model and never writes to the world, so
every tool answers in milliseconds whatever the agents are doing.

Each tool that changes anything keeps its first answer beside the key it was
called with (run id, event id, stop id). A repeat finds that answer and returns
it, so a retry from Sim Hours can never open a run, queue an event or stop a
run twice.
"""

from __future__ import annotations

import asyncio
import time
from importlib.metadata import PackageNotFoundError, version

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.db import unit_of_work
from operator_agent.db.tables import InboundEvent, OutboxAction, OwnerChange, RunSession, Task
from operator_agent.domain.enums import (
    URGENT_TASKS,
    EventStatus,
    Mode,
    ModelRoute,
    OutboxStatus,
    SessionState,
    TaskStatus,
)
from operator_agent.door.shapes import (
    KNOWN_KINDS,
    Deliver,
    DeliverAnswer,
    Description,
    StartAnswer,
    StartSession,
    StatusAnswer,
    Stop,
    StopAnswer,
    later,
)
from operator_agent.registries import Registries
from operator_agent.settings import Settings

NAME = "operator-agent"

# What the agent can do, as the describe tool reports it.
CAPABILITIES = [
    "idempotent_start_deliver_stop",
    "events_saved_before_work",
    "owner_approval_before_orders",
    "kill_switch",
    "test_mode_only",
]

# Outbox rows a stop takes out of the dispatcher's reach.
_NOT_YET_SENT = (OutboxStatus.PROPOSED, OutboxStatus.WAITING_OWNER, OutboxStatus.READY)
# Events the workers still owe an outcome for.
_UNFINISHED = (EventStatus.RECEIVED, EventStatus.PROCESSING)
IN_FLIGHT_LIMIT = 50


def package_version() -> str:
    try:
        return version("operator-agent")
    except PackageNotFoundError:  # running from a source tree that is not installed
        return "0.0.0"


class FrontDoor:
    def __init__(
        self,
        *,
        settings: Settings,
        registries: Registries,
        sessions: async_sessionmaker[AsyncSession],
    ) -> None:
        if settings.owner_id not in registries.owners:
            raise ValueError(f"OA_OWNER_ID names no owner entry: {settings.owner_id!r}")
        self._settings = settings
        self._registries = registries
        self._sessions = sessions

    # --- describe ------------------------------------------------------------------

    def describe(self) -> Description:
        """The health check. Reads nothing from the database, so it cannot be slow."""
        routes = {agent.model.route for agent in self._registries.agents.values()}
        return Description(
            name=NAME,
            version=package_version(),
            repo_url=self._settings.repo_url or None,
            models=[route.value for route in ModelRoute if route in routes],
            products=sorted(self._registries.products),
            capabilities=CAPABILITIES,
        )

    # --- start_session -------------------------------------------------------------

    async def start_session(self, request: StartSession) -> StartAnswer:
        async with unit_of_work(self._sessions) as db:
            answer = self._judge_start(request)
            owner_id = self._owner_for(request)

            created = await db.scalar(
                insert(RunSession)
                .values(
                    owner_id=owner_id,
                    run_id=request.run_id,
                    client_name=request.client_name,
                    brief={"brief": request.brief},
                    goal_text=request.goal.text,
                    goal_measure=request.goal.measure,
                    world_url=request.world.mcp_url,
                    world_token=request.world.operator_token,
                    token_expires_at=request.world.expires_at,
                    virtual_started_at=request.virtual_now,
                    virtual_now=request.virtual_now,
                    deadline_at=request.deadline_at,
                    owner_brief_id=request.owner_brief_id,
                    products=request.products,
                    state=SessionState.OPEN if answer.accepted else SessionState.ENDED,
                    start_answer=answer.as_answer(),
                )
                .on_conflict_do_nothing(index_elements=[RunSession.run_id])
                .returning(RunSession.id)
            )
            if created is not None:
                if answer.accepted:
                    await self._close_what_came_before(db, owner_id, request.run_id)
                return answer

            # The run id was seen before: the first answer stands.
            first = await db.scalar(
                select(RunSession.start_answer).where(RunSession.run_id == request.run_id)
            )
            return StartAnswer.model_validate(first)

    async def _close_what_came_before(self, db: AsyncSession, owner_id: str, run_id: str) -> None:
        """Deliveries carry no run id, so one run is open at a time. A new run
        ends any run left open, and withdraws the actions the owner's last run
        wrote but never sent: they were meant for a world that is gone."""
        await db.execute(
            update(RunSession)
            .where(RunSession.state == SessionState.OPEN, RunSession.run_id != run_id)
            .values(state=SessionState.ENDED)
        )
        await db.execute(
            update(OutboxAction)
            .where(
                OutboxAction.owner_id == owner_id,
                OutboxAction.status.in_((*_NOT_YET_SENT, OutboxStatus.HELD)),
            )
            .values(status=OutboxStatus.CANCELLED)
        )

    def _judge_start(self, request: StartSession) -> StartAnswer:
        """A run is accepted whenever it can be saved. Refusing ends the run at
        once, so nothing uncertain is a reason to refuse: the token's expiry is
        not compared with any clock here (a run's times are virtual, and a
        token that has really expired shows itself on its first use), and a
        session without a token is opened and simply cannot reach a world."""
        if not request.world.mcp_url or not request.world.operator_token:
            return StartAnswer(
                accepted=True, message="Session opened. No world address or token was given."
            )
        return StartAnswer(accepted=True, message="Session opened.")

    def _owner_for(self, request: StartSession) -> str:
        """The owner a run belongs to: the one the caller names if it is a
        registered owner, otherwise the owner this installation is set up for."""
        if request.owner_brief_id in self._registries.owners:
            return str(request.owner_brief_id)
        return self._settings.owner_id

    # --- deliver -------------------------------------------------------------------

    async def deliver(self, request: Deliver) -> DeliverAnswer:
        async with unit_of_work(self._sessions) as db:
            run = await self._current_run(db)
            if run is None:
                return DeliverAnswer(
                    event_id=request.event_id,
                    status="ignored",
                    summary="No session is open, so the event was not taken.",
                )

            answer, status = self._judge_event(request, run)
            created = await db.scalar(
                insert(InboundEvent)
                .values(
                    owner_id=run.owner_id,
                    run_id=run.run_id,
                    event_id=request.event_id,
                    kind=request.kind,
                    virtual_at=request.virtual_now,
                    payload=request.payload,
                    status=status,
                    answer=answer.as_answer(),
                )
                .on_conflict_do_nothing(index_elements=[InboundEvent.run_id, InboundEvent.event_id])
                .returning(InboundEvent.id)
            )
            if created is None:
                # The same event again: the first answer, and nothing new queued.
                first = await db.scalar(
                    select(InboundEvent.answer).where(
                        InboundEvent.run_id == run.run_id,
                        InboundEvent.event_id == request.event_id,
                    )
                )
                return DeliverAnswer.model_validate(first)

            # Events can arrive out of order; the run's clock only moves forward.
            run.virtual_now = later(run.virtual_now, request.virtual_now)
            return answer

    async def settled(self) -> bool:
        """True when nothing an event started is still on its way: every event
        handled, no reply or order task waiting, nothing ready to leave."""
        async with unit_of_work(self._sessions) as db:
            run = await self._current_run(db)
            if run is None or run.state is not SessionState.OPEN:
                return True
            events = await db.scalar(
                select(func.count())
                .select_from(InboundEvent)
                .where(
                    InboundEvent.run_id == run.run_id,
                    InboundEvent.status.in_((EventStatus.RECEIVED, EventStatus.PROCESSING)),
                )
            )
            tasks = await db.scalar(
                select(func.count())
                .select_from(Task)
                .where(
                    Task.owner_id == run.owner_id,
                    Task.kind.in_(URGENT_TASKS),
                    or_(
                        Task.status == TaskStatus.CLAIMED,
                        and_(Task.status == TaskStatus.QUEUED, Task.due_at <= run.virtual_now),
                    ),
                )
            )
            leaving = await db.scalar(
                select(func.count())
                .select_from(OutboxAction)
                .where(
                    OutboxAction.owner_id == run.owner_id,
                    OutboxAction.status.in_(
                        (OutboxStatus.PROPOSED, OutboxStatus.READY, OutboxStatus.SENDING)
                    ),
                    or_(
                        OutboxAction.not_before.is_(None),
                        OutboxAction.not_before <= run.virtual_now,
                    ),
                )
            )
            return not (events or tasks or leaving)

    async def wait_until_market_read(self, limit_s: float, *, every_s: float = 0.3) -> bool:
        """Hold the answer to a start until the run's market has been read and
        the owner's people asked what is not written: both belong to the brief,
        before the first event."""
        until = time.monotonic() + limit_s
        while time.monotonic() < until:
            async with unit_of_work(self._sessions) as db:
                run = await self._current_run(db)
                if run is None or run.state is not SessionState.OPEN:
                    return False
                read = await db.scalar(
                    select(func.count())
                    .select_from(OwnerChange)
                    .where(OwnerChange.source.like(f"market:{run.run_id}:%"))
                )
            if read:
                await asyncio.sleep(1.0)  # the questions leave right after the pages are kept
                return True
            await asyncio.sleep(every_s)
        return False

    async def wait_until_settled(self, limit_s: float, *, every_s: float = 0.5) -> bool:
        """Hold for at most ``limit_s`` while the work finishes. The answer to
        the event is the same either way; only its moment changes."""
        until = time.monotonic() + limit_s
        quiet = 0
        while time.monotonic() < until:
            # Twice in a row: a task that just finished may have queued another.
            quiet = quiet + 1 if await self.settled() else 0
            if quiet >= 2:
                return True
            await asyncio.sleep(every_s)
        return False

    @property
    def hold_s(self) -> float:
        """How long an event's answer may be held. Only when agents act in a market."""
        s = self._settings
        acting = s.mode is Mode.SIMHOURS and s.simhours_acts and s.models_enabled
        return s.deliver_hold_s if acting else 0.0

    def _judge_event(self, request: Deliver, run: RunSession) -> tuple[DeliverAnswer, EventStatus]:
        if run.state is not SessionState.OPEN:
            return (
                DeliverAnswer(
                    event_id=request.event_id,
                    status="ignored",
                    summary="The run is stopped. The event is recorded and nothing will act on it.",
                ),
                EventStatus.DONE,
            )
        if request.kind not in KNOWN_KINDS:
            return (
                DeliverAnswer(
                    event_id=request.event_id,
                    status="ignored",
                    summary=f"Unknown kind {request.kind[:64]!r}. Recorded, not acted on.",
                ),
                EventStatus.DONE,
            )
        # Saved first; the workers do the thinking afterwards, so a slow model
        # call can never make this answer late.
        return (
            DeliverAnswer(
                event_id=request.event_id,
                status="accepted",
                summary="Saved. The work it needs is queued.",
            ),
            EventStatus.RECEIVED,
        )

    # --- status --------------------------------------------------------------------

    async def status(self) -> StatusAnswer:
        async with unit_of_work(self._sessions) as db:
            run = await self._current_run(db)
            if run is None or run.state is not SessionState.OPEN:
                return StatusAnswer(state="stopped")
            waiting = list(
                await db.scalars(
                    select(InboundEvent.event_id)
                    .where(
                        InboundEvent.run_id == run.run_id,
                        InboundEvent.status.in_(_UNFINISHED),
                    )
                    .order_by(InboundEvent.virtual_at, InboundEvent.created_at)
                    .limit(IN_FLIGHT_LIMIT)
                )
            )
            return StatusAnswer(state="working" if waiting else "idle", in_flight=waiting)

    # --- stop ----------------------------------------------------------------------

    async def stop(self, request: Stop) -> StopAnswer:
        async with unit_of_work(self._sessions) as db:
            first = await db.scalar(
                select(RunSession.stop_answer).where(RunSession.stop_id == request.stop_id)
            )
            if first is not None:
                return StopAnswer.model_validate(first)

            run = await self._current_run(db, lock=True)
            if run is None:
                return StopAnswer(stopped=True, open_actions=0)
            if run.state is not SessionState.OPEN:
                # Already stopped by an earlier stop: still stopped, nothing to redo.
                return StopAnswer(
                    stopped=True, open_actions=await self._open_actions(db, run.owner_id)
                )

            # Take everything not yet sent out of the dispatcher's reach, in the
            # same transaction that closes the run.
            await db.execute(
                update(OutboxAction)
                .where(
                    OutboxAction.owner_id == run.owner_id,
                    OutboxAction.status.in_(_NOT_YET_SENT),
                )
                .values(status=OutboxStatus.HELD)
            )
            answer = StopAnswer(
                stopped=True, open_actions=await self._open_actions(db, run.owner_id)
            )
            run.state = SessionState.STOPPED
            run.stop_id = request.stop_id
            run.stop_reason = request.reason
            run.stop_answer = answer.as_answer()
            run.stopped_at = request.virtual_now
            run.virtual_now = later(run.virtual_now, request.virtual_now)
            return answer

    # --- shared reads --------------------------------------------------------------

    async def _current_run(self, db: AsyncSession, *, lock: bool = False) -> RunSession | None:
        """The run that calls without a run id belong to: the open one, or
        failing that the one stopped or ended last. A refused start is never it."""
        query = (
            select(RunSession)
            .where(RunSession.start_answer["accepted"].as_boolean())
            .order_by(
                (RunSession.state == SessionState.OPEN).desc(),
                RunSession.created_at.desc(),
                RunSession.virtual_now.desc(),
            )
            .limit(1)
        )
        if lock:
            query = query.with_for_update()
        return await db.scalar(query)

    async def _open_actions(self, db: AsyncSession, owner_id: str) -> int:
        """Actions written but not carried out: the held ones, and any that was
        already on its way out when the stop arrived."""
        count = await db.scalar(
            select(func.count())
            .select_from(OutboxAction)
            .where(
                OutboxAction.owner_id == owner_id,
                OutboxAction.status.in_((OutboxStatus.HELD, OutboxStatus.SENDING)),
            )
        )
        return int(count or 0)
