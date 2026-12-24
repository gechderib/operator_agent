"""Intake: every saved event is turned into what it means for the system.

The front door only saves an event and answers. This worker takes the saved
events one at a time, oldest first:

    claim     mark the event ``processing``, in its own transaction
    read      (replies only) fill in the form; no transaction is open
    apply     change the records and mark the event ``done``, in one transaction

Because the changes and the ``done`` mark commit together, an event either
took effect or it did not. If the process dies in between, ``recover`` puts
the event back and it is handled again from the start; the reading has no
effect outside the form, so doing it twice changes nothing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.db import unit_of_work
from operator_agent.db.tables import InboundEvent
from operator_agent.domain.enums import EventStatus, Mode
from operator_agent.intake import payloads
from operator_agent.intake.decisions import handle_approval, handle_owner_change
from operator_agent.intake.reader import PlainReader, Reader, ReplyForm, guarded
from operator_agent.intake.replies import handle_mail
from operator_agent.intake.steps import Ctx, TryLater, trace
from operator_agent.intake.updates import handle_call, handle_delivery, handle_tick
from operator_agent.registries import Registries

log = logging.getLogger(__name__)


@dataclass
class IntakeReport:
    done: int = 0
    retry: int = 0
    failed: int = 0
    outcomes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Read:
    """What was worked out from an event before the applying transaction."""

    mail: payloads.InboundMail | None = None
    form: ReplyForm | None = None


class Intake:
    def __init__(
        self,
        *,
        sessions: async_sessionmaker[AsyncSession],
        registries: Registries,
        mode: Mode,
        reader: Reader | None = None,
        max_attempts: int = 5,
    ) -> None:
        self._sessions = sessions
        self._ctx = Ctx(registries=registries, mode=mode)
        self._floor = PlainReader()
        self._reader = reader
        self._max_attempts = max_attempts

    async def recover(self, owner_id: str) -> int:
        """Put back events that were being handled when the process stopped."""
        async with unit_of_work(self._sessions) as db:
            moved = await db.execute(
                update(InboundEvent)
                .where(
                    InboundEvent.owner_id == owner_id,
                    InboundEvent.status == EventStatus.PROCESSING,
                )
                .values(status=EventStatus.RECEIVED)
            )
            return moved.rowcount

    async def run_once(self, owner_id: str, *, limit: int = 50) -> IntakeReport:
        report = IntakeReport()
        tried: set[Any] = set()
        for _ in range(limit):
            event_id = await self._claim(owner_id, tried)
            if event_id is None:
                break
            tried.add(event_id)
            await self._handle(event_id, report)
        return report

    # --- claim ---------------------------------------------------------------------

    async def _claim(self, owner_id: str, tried: set[Any]) -> Any | None:
        async with unit_of_work(self._sessions) as db:
            query = (
                select(InboundEvent)
                .where(
                    InboundEvent.owner_id == owner_id,
                    InboundEvent.status == EventStatus.RECEIVED,
                )
                # In the order things happened, so a stop request is recorded
                # before a later message is answered.
                .order_by(InboundEvent.virtual_at, InboundEvent.created_at, InboundEvent.event_id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if tried:
                query = query.where(InboundEvent.id.not_in(tried))
            event = await db.scalar(query)
            if event is None:
                return None
            event.status = EventStatus.PROCESSING
            event.attempts += 1
            return event.id

    # --- read and apply ------------------------------------------------------------

    async def _handle(self, event_id: Any, report: IntakeReport) -> None:
        try:
            async with unit_of_work(self._sessions) as db:
                event = await db.get(InboundEvent, event_id)
                assert event is not None
                kind, payload = event.kind, dict(event.payload or {})
            read = await self._read(kind, payload)

            async with unit_of_work(self._sessions) as db:
                event = await db.get(InboundEvent, event_id, with_for_update=True)
                assert event is not None
                if event.status is not EventStatus.PROCESSING:
                    return  # recovered and taken by another worker meanwhile
                result = await self._apply(db, event, read)
                event.status = EventStatus.DONE
                event.result = result
                event.error = None
                trace(db, event, self._ctx, result)
            report.done += 1
            report.outcomes.append(str(result.get("outcome", "")))
        except Exception as error:  # noqa: BLE001 - one bad event must not stop the queue
            await self._record_failure(event_id, error, report)

    async def _read(self, kind: str, payload: dict[str, Any]) -> _Read:
        if kind != "mail.received":
            return _Read()
        mail = payloads.read_mail(payload)
        if mail is None:
            return _Read()
        floor = await self._floor.read(mail)
        if self._reader is None or floor.wants_to_stop:
            # A request to stop needs no further reading, and gets none.
            return _Read(mail=mail, form=floor)
        try:
            form = guarded(await self._reader.read(mail), floor)
        except Exception as error:  # noqa: BLE001 - a reader that fails must not lose the reply
            log.warning(
                "the reply reader failed (%s); the plain reading is used", type(error).__name__
            )
            form = floor
        return _Read(mail=mail, form=form)

    async def _apply(self, db: AsyncSession, event: InboundEvent, read: _Read) -> dict[str, Any]:
        payload = dict(event.payload or {})
        ctx = self._ctx
        if event.kind == "mail.received":
            return await handle_mail(db, event, ctx, read.mail, read.form)
        if event.kind == "approval.decided":
            return await handle_approval(db, event, ctx, payloads.read_decision(payload))
        if event.kind == "owner.changed":
            return await handle_owner_change(db, event, ctx, payloads.read_owner_change(payload))
        if event.kind == "call.updated":
            return await handle_call(db, event, ctx, payloads.read_call_update(payload))
        if event.kind == "delivery.updated":
            return await handle_delivery(db, event, ctx, payloads.read_delivery_update(payload))
        if event.kind == "tick":
            return await handle_tick(db, event, ctx)
        return {"outcome": "unknown_kind"}

    async def _record_failure(self, event_id: Any, error: Exception, report: IntakeReport) -> None:
        waiting = isinstance(error, TryLater)
        # The class of the error and our own words only: an error's message can
        # quote the payload, and a prospect's text does not belong in a log.
        note = str(error) if waiting else f"{type(error).__name__} while handling the event"
        async with unit_of_work(self._sessions) as db:
            event = await db.get(InboundEvent, event_id, with_for_update=True)
            if event is None or event.status is not EventStatus.PROCESSING:
                return
            event.error = note[:500]
            if event.attempts >= self._max_attempts:
                event.status = EventStatus.FAILED
                event.result = {
                    "outcome": "gave_up",
                    "attempts": event.attempts,
                    "note": note[:300],
                }
                trace(db, event, self._ctx, event.result)
                report.failed += 1
            else:
                event.status = EventStatus.RECEIVED
                report.retry += 1
        if not waiting:
            log.error("event %s: %s", event_id, note)
