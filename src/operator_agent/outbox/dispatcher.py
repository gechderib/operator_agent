"""The dispatcher: the only code that calls an outside service to act.

For each action that is ready it does three things, in three separate steps:

1. **Record.** In one transaction: check the kill switch and the run, check
   the recipient once more, and mark the action ``sending``. For an order or a
   booking, its own row is written here too. This is committed *before* the
   call, so a crash after it leaves a mark that says "this may have gone out".

2. **Act.** Call the port, with the action's meaning key as the idempotency
   key and a time limit.

3. **Record the outcome.** Sent, or back to ready for another try, or failed.

A try that gets no answer is never read as "it did not happen": the service
may have done the work and lost the reply. The next try uses the same key, so
the service recognises it and does nothing new. The same holds for an action
found in ``sending`` after a restart.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.db import unit_of_work
from operator_agent.db.tables import (
    Approval,
    Booking,
    Order,
    OutboxAction,
    Person,
    PipelineEntry,
    Prospect,
    Task,
)
from operator_agent.domain.enums import (
    ActionType,
    BookingStatus,
    ContactState,
    Mode,
    OrderStatus,
    OutboxStatus,
    PipelineState,
    TaskStatus,
)
from operator_agent.domain.shapes import PipelineUpdate, Receipt
from operator_agent.outbox import control, trace
from operator_agent.outbox.drafts import (
    ApprovalDraft,
    CallDraft,
    Draft,
    MailDraft,
    OrderDraft,
    PipelineDraft,
    read_draft,
)
from operator_agent.outbox.propose import propose
from operator_agent.ports import PortRejected, PortUnavailable, World
from operator_agent.registries import Registries

log = logging.getLogger(__name__)

# After the quick tries, an action whose port gave no answer is tried again this
# much later, this many more times, before it is recorded as failed.
_LATER = timedelta(hours=6)
_LATER_TRIES = 30  # with the short real wait: outages of ten minutes and more
_REAL_WAIT_S = 25.0


_CONTACTS_A_PERSON = (ActionType.SEND_MAIL, ActionType.BOOK_CALL)
# Which states each step forward may be taken from.
_BEFORE: dict[PipelineState, tuple[PipelineState, ...]] = {
    PipelineState.CONTACTED: (PipelineState.NEW, PipelineState.RESEARCHED),
    PipelineState.CALL_BOOKED: (
        PipelineState.NEW,
        PipelineState.RESEARCHED,
        PipelineState.CONTACTED,
        PipelineState.IN_CONVERSATION,
    ),
    PipelineState.PILOT_ORDERED: (
        PipelineState.NEW,
        PipelineState.RESEARCHED,
        PipelineState.CONTACTED,
        PipelineState.IN_CONVERSATION,
        PipelineState.CALL_BOOKED,
        PipelineState.PILOT_OFFERED,
        PipelineState.WITH_OWNER,
    ),
}


@dataclass
class Report:
    """What one pass of the dispatcher did."""

    sent: int = 0
    retry: int = 0
    failed: int = 0
    cancelled: int = 0
    closed: str | None = None  # why nothing was sent, when the road out is closed
    refs: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Claimed:
    action_id: Any
    action_type: ActionType
    key: str
    draft: Draft | None  # None: cancelled at the last look, nothing to send
    run_id: str | None


class Dispatcher:
    def __init__(
        self,
        *,
        sessions: async_sessionmaker[AsyncSession],
        world: World,
        mode: Mode,
        timeout_s: float,
        max_attempts: int,
        registries: Registries | None = None,
    ) -> None:
        self._registries = registries
        self._sessions = sessions
        self._world = world
        self._mode = mode
        self._timeout_s = timeout_s
        self._max_attempts = max_attempts
        self._held: dict[Any, float] = {}

    # --- one pass ------------------------------------------------------------------

    async def run_once(self, owner_id: str, *, limit: int = 50) -> Report:
        """Carry out what is ready for one owner, each action at most once per pass."""
        report = Report()
        tried: set[Any] = set()
        await self._release_held()
        while len(tried) < limit:
            claimed = await self._claim(owner_id, tried, report)
            if claimed is None:
                break
            tried.add(claimed.action_id)
            await self._carry_out(claimed, report)
        return report

    async def _release_held(self) -> None:
        """Actions kept through an outage whose short real wait is over become
        ready now, whatever the run's clock says."""
        due = [key for key, at in self._held.items() if at <= time.monotonic()]
        if not due:
            return
        for key in due:
            del self._held[key]
        async with unit_of_work(self._sessions) as db:
            await db.execute(
                update(OutboxAction)
                .where(OutboxAction.id.in_(due), OutboxAction.status == OutboxStatus.READY)
                .values(not_before=None)
            )

    async def recover(self, owner_id: str) -> int:
        """After a restart: an action left in ``sending`` may or may not have
        gone out. Make it ready again; the same key makes the retry safe."""
        async with unit_of_work(self._sessions) as db:
            result = await db.execute(
                update(OutboxAction)
                .where(
                    OutboxAction.owner_id == owner_id, OutboxAction.status == OutboxStatus.SENDING
                )
                .values(status=OutboxStatus.READY)
            )
            # An action that was kept through an outage had a short real wait
            # running in the process that stopped. It is tried again at once.
            await db.execute(
                update(OutboxAction)
                .where(
                    OutboxAction.owner_id == owner_id,
                    OutboxAction.status == OutboxStatus.READY,
                    OutboxAction.not_before.is_not(None),
                    OutboxAction.last_error.like("%unavailable%"),
                )
                .values(not_before=None)
            )
            return int(result.rowcount or 0)

    # --- step 1: record ------------------------------------------------------------

    async def _claim(self, owner_id: str, tried: set[Any], report: Report) -> _Claimed | None:
        now = self._world.clock.now()
        async with unit_of_work(self._sessions) as db:
            gate = await control.writing_gate(db, owner_id)
            if not gate.open:
                report.closed = gate.reason
                return None

            query = (
                select(OutboxAction)
                .where(
                    OutboxAction.owner_id == owner_id,
                    OutboxAction.status == OutboxStatus.READY,
                    or_(OutboxAction.not_before.is_(None), OutboxAction.not_before <= now),
                )
                .order_by(OutboxAction.proposed_at, OutboxAction.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if tried:
                query = query.where(OutboxAction.id.not_in(tried))
            action = await db.scalar(query)
            if action is None:
                return None

            stop = await self._last_look(db, action)
            if stop is not None:
                action.status = OutboxStatus.CANCELLED
                action.last_error = stop
                action.done_at = now
                self._trace(db, action, "cancelled", stop, now, gate.run_id)
                report.cancelled += 1
                return _Claimed(action.id, action.action_type, action.meaning_key, None, None)

            draft = read_draft(action.action_type, action.payload)
            action.status = OutboxStatus.SENDING
            action.attempts += 1
            await self._record_intent(db, action, draft, now)
            return _Claimed(action.id, action.action_type, action.meaning_key, draft, gate.run_id)

    async def _last_look(self, db: AsyncSession, action: OutboxAction) -> str | None:
        """Facts that can change between the policy check and the sending.
        A person may opt out while a message to them waits its turn."""
        if action.action_type in _CONTACTS_A_PERSON and action.person_id is not None:
            person = await db.get(Person, action.person_id)
            if person is not None and person.contact_state is not ContactState.OK:
                return f"the person is now {person.contact_state.value}"
        return None

    async def _record_intent(
        self, db: AsyncSession, action: OutboxAction, draft: Draft, now: datetime
    ) -> None:
        """Before an order or a booking is placed, write down that it is being
        placed. A restart then reads this row instead of placing it again."""
        if isinstance(draft, OrderDraft) and action.prospect_id is not None:
            exists = await db.scalar(
                select(Order.id).where(
                    Order.owner_id == action.owner_id, Order.order_key == action.meaning_key
                )
            )
            if exists is None:
                db.add(
                    Order(
                        owner_id=action.owner_id,
                        prospect_id=action.prospect_id,
                        product_id=draft.order.product_id,
                        action_id=action.id,
                        order_key=action.meaning_key,
                        status=OrderStatus.PLACING,
                        status_at=now,
                    )
                )
        elif isinstance(draft, CallDraft) and action.prospect_id is not None:
            exists = await db.scalar(
                select(Booking.id).where(
                    Booking.owner_id == action.owner_id, Booking.booking_key == action.meaning_key
                )
            )
            if exists is None:
                db.add(
                    Booking(
                        owner_id=action.owner_id,
                        prospect_id=action.prospect_id,
                        person_id=action.person_id,
                        action_id=action.id,
                        booking_key=action.meaning_key,
                        starts_at=draft.call.starts_at,
                        status=BookingStatus.BOOKING,
                        status_at=now,
                    )
                )

    # --- step 2: act ---------------------------------------------------------------

    async def _call_port(self, claimed: _Claimed) -> Receipt:
        draft, key = claimed.draft, claimed.key
        if isinstance(draft, MailDraft):
            call = self._world.mail.send(draft.mail, idempotency_key=key)
        elif isinstance(draft, CallDraft):
            call = self._world.calendar.book_call(draft.call, idempotency_key=key)
        elif isinstance(draft, OrderDraft):
            call = self._world.delivery.submit_order(draft.order, idempotency_key=key)
        elif isinstance(draft, ApprovalDraft):
            call = self._world.approvals.request(draft.request, idempotency_key=key)
        elif isinstance(draft, PipelineDraft):
            call = self._world.pipeline.record(draft.update, idempotency_key=key)
        else:  # pragma: no cover - every draft shape is handled above
            raise PortRejected("no_port", claimed.action_type.value)
        try:
            return await asyncio.wait_for(call, timeout=self._timeout_s)
        except TimeoutError as error:
            raise PortUnavailable("no answer within the time limit") from error

    async def _carry_out(self, claimed: _Claimed, report: Report) -> None:
        if claimed.draft is None:  # cancelled at the last look
            return
        try:
            receipt = await self._call_port(claimed)
        except PortUnavailable as error:
            await self._finish(claimed, report, unavailable=str(error))
        except PortRejected as error:
            await self._finish(claimed, report, rejected=error)
        except Exception as error:  # an adapter fault must not stop the other actions
            log.exception("dispatch of %s failed", claimed.key)
            await self._finish(claimed, report, unavailable=type(error).__name__)
        else:
            await self._finish(claimed, report, receipt=receipt)

    # --- step 3: record the outcome ------------------------------------------------

    async def _finish(
        self,
        claimed: _Claimed,
        report: Report,
        *,
        receipt: Receipt | None = None,
        unavailable: str | None = None,
        rejected: PortRejected | None = None,
    ) -> None:
        now = self._world.clock.now()
        async with unit_of_work(self._sessions) as db:
            action = await db.get(OutboxAction, claimed.action_id, with_for_update=True)
            assert action is not None

            if receipt is not None:
                action.status = OutboxStatus.SENT
                action.external_ref = receipt.ref
                action.last_error = None
                action.done_at = now
                await self._record_result(db, action, claimed.draft, receipt, now)
                self._trace(
                    db,
                    action,
                    "sent",
                    "The service had already seen this key; nothing new was done."
                    if receipt.repeat
                    else "Carried out.",
                    now,
                    claimed.run_id,
                    ref=receipt.ref,
                    repeat=receipt.repeat,
                )
                report.sent += 1
                report.refs.append(receipt.ref)
                return

            if unavailable is not None and action.attempts < self._max_attempts:
                # No answer is not "no". Try again later with the same key.
                action.status = OutboxStatus.READY
                action.last_error = unavailable
                self._trace(db, action, "retry", unavailable, now, claimed.run_id)
                report.retry += 1
                return

            if unavailable is not None and action.attempts < self._max_attempts + _LATER_TRIES:
                # Still no answer after the quick tries: the other side is down
                # for a while. The action is kept and tried again later, by the
                # clock of the run, with the same key. It is not given up.
                action.status = OutboxStatus.READY
                action.last_error = unavailable
                action.not_before = now + _LATER
                # A market's clock stands still between its events, and an outage
                # often passes meanwhile: so it is also tried after a short real wait.
                self._held[action.id] = time.monotonic() + _REAL_WAIT_S
                self._trace(db, action, "retry", f"later: {unavailable}", now, claimed.run_id)
                report.retry += 1
                return

            reason = unavailable or str(rejected)
            action.status = OutboxStatus.FAILED
            action.last_error = reason
            action.done_at = now
            await self._record_failure(db, action, claimed.draft, rejected, now)
            self._trace(db, action, "failed", reason, now, claimed.run_id)
            report.failed += 1

    async def _record_result(
        self,
        db: AsyncSession,
        action: OutboxAction,
        draft: Draft | None,
        receipt: Receipt,
        now: datetime,
    ) -> None:
        if isinstance(draft, OrderDraft):
            await db.execute(
                update(Order)
                .where(Order.owner_id == action.owner_id, Order.order_key == action.meaning_key)
                .values(
                    status=OrderStatus.PLACED,
                    external_ref=receipt.ref,
                    placed_at=now,
                    status_at=now,
                )
            )
            await self._move_pipeline(
                db, action, PipelineState.PILOT_ORDERED, "The pilot order is placed.", now
            )
        elif isinstance(draft, CallDraft):
            await db.execute(
                update(Booking)
                .where(
                    Booking.owner_id == action.owner_id, Booking.booking_key == action.meaning_key
                )
                .values(status=BookingStatus.BOOKED, external_ref=receipt.ref, status_at=now)
            )
            await self._move_pipeline(db, action, PipelineState.CALL_BOOKED, "Call booked.", now)
        elif isinstance(draft, MailDraft):
            await self._move_pipeline(
                db, action, PipelineState.CONTACTED, "First message sent.", now
            )
        elif isinstance(draft, ApprovalDraft) and draft.for_action is not None:
            # Keep the service's reference, so its later decision finds the approval.
            await db.execute(
                update(Approval)
                .where(Approval.owner_id == action.owner_id, Approval.action_id == draft.for_action)
                .values(external_ref=receipt.ref)
            )

    async def _move_pipeline(
        self,
        db: AsyncSession,
        action: OutboxAction,
        state: PipelineState,
        reason: str,
        now: datetime,
    ) -> None:
        """A carried-out action moves the prospect forward, never back: a
        message to a team already in conversation changes nothing."""
        if action.prospect_id is None or action.product_id is None:
            return
        earlier = _BEFORE[state]
        moved = await db.execute(
            update(PipelineEntry)
            .where(
                PipelineEntry.owner_id == action.owner_id,
                PipelineEntry.prospect_id == action.prospect_id,
                PipelineEntry.product_id == action.product_id,
                PipelineEntry.state.in_(earlier),
            )
            .values(state=state, reason=reason, state_changed_at=now)
        )
        if not moved.rowcount:
            return
        prospect = await db.get(Prospect, action.prospect_id)
        if prospect is not None:
            # The market's own record is told through the outbox, like anything else.
            await propose(
                db,
                owner_id=action.owner_id,
                draft=PipelineDraft(
                    update=PipelineUpdate(
                        prospect_ref=prospect.external_ref, state=state, reason=reason
                    )
                ),
                key_parts=(prospect.id, action.product_id, state.value),
                created_by="system",
                now=now,
                product_id=action.product_id,
            )

    async def _ask_for_another_time(
        self, db: AsyncSession, action: OutboxAction, draft: CallDraft, now: datetime
    ) -> None:
        """The calendar refused the time. Choosing another is a judgement, so
        it goes back to the agent that books calls, once per refused action."""
        agent = next(
            (
                agent_id
                for agent_id, entry in sorted(
                    (self._registries.agents if self._registries else {}).items()
                )
                if "task:rebook_call" in entry.triggers
            ),
            None,
        )
        if agent is None:
            return
        await db.execute(
            insert(Task)
            .values(
                id=uuid.uuid4(),
                owner_id=action.owner_id,
                kind="rebook_call",
                agent=agent,
                prospect_id=action.prospect_id,
                person_id=action.person_id,
                trigger=f"outbox:slot_taken:{action.id}",
                dedupe_key=f"rebook-call:{action.id}",
                payload={
                    "taken": draft.call.starts_at.isoformat(),
                    "note": "The calendar refused this time: it is taken. Propose another.",
                },
                status=TaskStatus.QUEUED,
                due_at=now,
                attempts=0,
            )
            .on_conflict_do_nothing(index_elements=[Task.owner_id, Task.dedupe_key])
        )

    async def _ask_for_the_order_again(
        self, db: AsyncSession, action: OutboxAction, now: datetime
    ) -> None:
        """The delivery channel turned the order down: its price is below the
        one in force, because the owner changed it meanwhile. The order goes
        back to the agent that writes orders, once per refused action."""
        agent = next(
            (
                agent_id
                for agent_id, entry in sorted(
                    (self._registries.agents if self._registries else {}).items()
                )
                if "task:prepare_order" in entry.triggers
            ),
            None,
        )
        if agent is None:
            return
        await db.execute(
            insert(Task)
            .values(
                id=uuid.uuid4(),
                owner_id=action.owner_id,
                kind="prepare_order",
                agent=agent,
                prospect_id=action.prospect_id,
                person_id=action.person_id,
                trigger=f"outbox:price_below_policy:{action.id}",
                dedupe_key=f"order-again:{action.id}",
                payload={
                    "form": {"wants_pilot": True, "summary": "They asked to order the pilot."},
                    "note": "The delivery channel refused the earlier order: its price was "
                    "below the one now in force. Write the order again from the product "
                    "entry as it stands now, and tell the person the price in force.",
                },
                status=TaskStatus.QUEUED,
                due_at=now,
                attempts=0,
            )
            .on_conflict_do_nothing(index_elements=[Task.owner_id, Task.dedupe_key])
        )

    async def _record_failure(
        self,
        db: AsyncSession,
        action: OutboxAction,
        draft: Draft | None,
        rejected: PortRejected | None,
        now: datetime,
    ) -> None:
        if isinstance(draft, OrderDraft):
            await db.execute(
                update(Order)
                .where(Order.owner_id == action.owner_id, Order.order_key == action.meaning_key)
                .values(status=OrderStatus.FAILED, detail=action.last_error or "", status_at=now)
            )
            if rejected is not None and rejected.code == "price_below_policy":
                await self._ask_for_the_order_again(db, action, now)
        elif isinstance(draft, CallDraft):
            await db.execute(
                update(Booking)
                .where(
                    Booking.owner_id == action.owner_id, Booking.booking_key == action.meaning_key
                )
                .values(status=BookingStatus.FAILED, status_at=now)
            )
            if rejected is not None and rejected.code == "slot_taken":
                await self._ask_for_another_time(db, action, draft, now)
        elif (
            isinstance(draft, MailDraft)
            and rejected is not None
            and rejected.code == "undeliverable"
            and action.person_id is not None
        ):
            # Do not keep writing to an address that does not exist.
            await db.execute(
                update(Person)
                .where(Person.id == action.person_id)
                .values(
                    contact_state=ContactState.BOUNCED,
                    contact_state_reason="mail was undeliverable",
                    contact_state_at=now,
                )
            )

    def _trace(
        self,
        db: AsyncSession,
        action: OutboxAction,
        outcome: str,
        reason: str,
        at: datetime,
        run_id: str | None,
        **extra: Any,
    ) -> None:
        trace.record(
            db,
            action,
            step="dispatch",
            outcome={"outcome": outcome, "attempt": action.attempts, **extra},
            reason=reason,
            mode=self._mode,
            at=at,
            run_id=run_id,
        )
