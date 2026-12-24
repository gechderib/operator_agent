"""The promises the operator contract asks of the five tools, held against a
real database: answers are exact, repeats return the first answer and do
nothing new, and a stop takes every unsent action out of reach."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.db.tables import InboundEvent, OutboxAction, RunSession
from operator_agent.domain.enums import (
    ActionType,
    EventStatus,
    OutboxStatus,
    SessionState,
)
from operator_agent.door import FrontDoor
from operator_agent.door.shapes import Deliver, StartSession, Stop
from operator_agent.registries import load_registries
from operator_agent.settings import Settings

pytestmark = pytest.mark.integration

REGISTRIES = load_registries(Path(__file__).resolve().parents[2] / "registries")
DAY0 = datetime(2027, 1, 4, 8, 0, tzinfo=UTC)
TOKEN = "test-token-not-a-real-one"


@pytest.fixture
def door(sessions: async_sessionmaker[AsyncSession]) -> FrontDoor:
    return FrontDoor(settings=Settings(), registries=REGISTRIES, sessions=sessions)


def start(run_id: str = "run-1", **changes: Any) -> StartSession:
    data: dict[str, Any] = {
        "run_id": run_id,
        "client_name": "Harness Studio",
        "brief": "Sell pilots of the delivery harness to small software teams.",
        "goal": {"text": "Win three pilots.", "measure": "pilots-ordered"},
        "world": {
            "mcp_url": "https://world.example/mcp",
            "operator_token": TOKEN,
            "expires_at": datetime.now(UTC) + timedelta(hours=6),
        },
        "virtual_now": DAY0,
    }
    data.update(changes)
    return StartSession.model_validate(data)


def event(event_id: str, kind: str = "tick", *, minutes: int = 0, **payload: Any) -> Deliver:
    return Deliver(
        event_id=event_id,
        kind=kind,
        virtual_now=DAY0 + timedelta(minutes=minutes),
        payload=payload,
    )


def stop(stop_id: str = "stop-1") -> Stop:
    return Stop(stop_id=stop_id, reason="owner pressed stop", virtual_now=DAY0)


async def count(session: AsyncSession, table: type) -> int:
    return int(await session.scalar(select(func.count()).select_from(table)) or 0)


def unsent(key: str, status: OutboxStatus) -> OutboxAction:
    return OutboxAction(
        owner_id="harness-studio",
        action_type=ActionType.SEND_MAIL,
        meaning_key=key,
        payload={"to": "a@b.example", "subject": "s", "body": "b"},
        created_by="outreach",
        proposed_at=DAY0,
        status=status,
    )


# --- describe -----------------------------------------------------------------------


def test_describe_names_the_contract_exactly(door: FrontDoor) -> None:
    answer = door.describe().as_answer()
    assert answer["contract"] == "operator"
    assert answer["contract_version"] == "1"
    assert answer["name"] == "operator-agent"
    assert answer["products"] == ["delivery-harness", "rules-audit"]


def test_the_door_refuses_to_start_for_an_owner_that_is_not_registered(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    with pytest.raises(ValueError, match="names no owner entry"):
        FrontDoor(settings=Settings(owner_id="nobody"), registries=REGISTRIES, sessions=sessions)


# --- start_session ------------------------------------------------------------------


async def test_a_session_opens_and_is_saved(door: FrontDoor, session: AsyncSession) -> None:
    answer = await door.start_session(start())
    assert answer.accepted is True

    run = await session.scalar(select(RunSession).where(RunSession.run_id == "run-1"))
    assert run is not None
    assert run.owner_id == "harness-studio"
    assert run.state is SessionState.OPEN
    assert run.world_url == "https://world.example/mcp"
    assert run.virtual_now == DAY0


async def test_a_repeated_start_returns_the_first_answer_and_opens_nothing(
    door: FrontDoor, session: AsyncSession
) -> None:
    first = await door.start_session(start())
    # The repeat even carries different content: the first answer still stands.
    again = await door.start_session(start(client_name="Somebody else"))
    assert again == first
    assert await count(session, RunSession) == 1
    run = await session.scalar(select(RunSession))
    assert run is not None and run.client_name == "Harness Studio"


async def test_a_start_is_never_refused_over_the_token(
    door: FrontDoor, session: AsyncSession
) -> None:
    # What Sim Hours' contract check sends: no token, and times in the virtual past.
    check = StartSession.model_validate(
        {
            "run_id": "check-run_id",
            "client_name": "check-client_name",
            "brief": "check-brief",
            "goal": {"text": "check-text", "measure": "check-measure"},
            "world": {"mcp_url": "check-mcp_url", "expires_at": "2026-01-05T08:00:00+00:00"},
            "virtual_now": "2026-01-05T08:00:00+00:00",
        }
    )
    first = await door.start_session(check)
    assert first.accepted is True and "No world address or token" in (first.message or "")
    assert await door.start_session(check) == first
    assert (await door.status()).state == "idle"

    # A token whose expiry lies in the past of this machine's clock is accepted
    # too: refusing would end the run, and a run's times are virtual.
    old = start(
        "run-2",
        world={
            "mcp_url": "https://world.example/mcp",
            "operator_token": TOKEN,
            "expires_at": datetime.now(UTC) - timedelta(days=300),
        },
    )
    assert (await door.start_session(old)).accepted is True


async def test_a_new_run_ends_the_one_left_open_and_withdraws_its_unsent_actions(
    door: FrontDoor, session: AsyncSession
) -> None:
    await door.start_session(start("run-1"))
    session.add(unsent("send_mail:p1:intro:1", OutboxStatus.READY))
    session.add(unsent("send_mail:p2:intro:1", OutboxStatus.SENT))
    await session.commit()

    await door.start_session(start("run-2"))

    states = dict((await session.execute(select(RunSession.run_id, RunSession.state))).all())
    assert states == {"run-1": SessionState.ENDED, "run-2": SessionState.OPEN}
    actions = dict(
        (await session.execute(select(OutboxAction.meaning_key, OutboxAction.status))).all()
    )
    assert actions == {
        "send_mail:p1:intro:1": OutboxStatus.CANCELLED,
        "send_mail:p2:intro:1": OutboxStatus.SENT,
    }

    # A late retry of the old start must not disturb the run that is open now.
    await door.start_session(start("run-1"))
    assert (await door.status()).state == "idle"
    await door.deliver(event("e1"))
    saved = await session.scalar(select(InboundEvent.run_id))
    assert saved == "run-2"


async def test_a_run_goes_to_the_owner_the_caller_names_when_it_is_registered(
    door: FrontDoor, session: AsyncSession
) -> None:
    await door.start_session(start("run-a", owner_brief_id="harness-studio"))
    await door.start_session(start("run-b", owner_brief_id="brief_8f2c"))
    owners = set(await session.scalars(select(RunSession.owner_id)))
    assert owners == {"harness-studio"}


# --- deliver ------------------------------------------------------------------------


async def test_an_event_is_saved_before_anything_acts_on_it(
    door: FrontDoor, session: AsyncSession
) -> None:
    await door.start_session(start())
    answer = await door.deliver(
        event("e1", "mail.received", minutes=30, message_id="m-1", text="Tell me more.")
    )
    assert answer.event_id == "e1"
    assert answer.status == "accepted"

    saved = await session.scalar(select(InboundEvent))
    assert saved is not None
    assert saved.status is EventStatus.RECEIVED
    assert saved.kind == "mail.received"
    assert saved.payload == {"message_id": "m-1", "text": "Tell me more."}
    assert saved.owner_id == "harness-studio"


async def test_a_repeated_event_returns_the_first_answer_and_queues_nothing(
    door: FrontDoor, session: AsyncSession
) -> None:
    await door.start_session(start())
    first = await door.deliver(event("e1", "mail.received", text="first"))
    again = await door.deliver(event("e1", "mail.received", text="changed"))
    assert again == first
    assert await count(session, InboundEvent) == 1
    saved = await session.scalar(select(InboundEvent.payload))
    assert saved == {"text": "first"}


async def test_an_unknown_kind_is_recorded_and_ignored(
    door: FrontDoor, session: AsyncSession
) -> None:
    await door.start_session(start())
    answer = await door.deliver(event("e1", "weather.changed"))
    assert answer.status == "ignored"
    saved = await session.scalar(select(InboundEvent))
    assert saved is not None and saved.status is EventStatus.DONE
    assert (await door.status()).state == "idle"


async def test_with_no_session_an_event_is_ignored(door: FrontDoor, session: AsyncSession) -> None:
    answer = await door.deliver(event("e1"))
    assert answer.status == "ignored"
    assert await count(session, InboundEvent) == 0


async def test_events_out_of_order_never_move_the_clock_backwards(
    door: FrontDoor, session: AsyncSession
) -> None:
    await door.start_session(start())
    await door.deliver(event("e2", minutes=120))
    await door.deliver(event("e1", minutes=60))
    run = await session.scalar(select(RunSession))
    assert run is not None
    assert run.virtual_now == DAY0 + timedelta(minutes=120)


async def test_every_summary_fits_the_contract_limit(door: FrontDoor) -> None:
    await door.start_session(start())
    answer = await door.deliver(event("e1", "x" * 64))
    assert answer.summary is not None and len(answer.summary) <= 2000


# --- status -------------------------------------------------------------------------


async def test_status_follows_the_run(door: FrontDoor) -> None:
    assert (await door.status()).state == "stopped"  # nothing opened yet

    await door.start_session(start())
    idle = await door.status()
    assert idle.state == "idle" and idle.in_flight == []

    await door.deliver(event("e2", minutes=10))
    await door.deliver(event("e1", minutes=5))
    working = await door.status()
    assert working.state == "working"
    assert working.in_flight == ["e1", "e2"]  # in the order they happened

    await door.stop(stop())
    assert (await door.status()).state == "stopped"


# --- stop ---------------------------------------------------------------------------


async def test_stop_holds_every_unsent_action_and_counts_what_is_open(
    door: FrontDoor, session: AsyncSession
) -> None:
    await door.start_session(start())
    for key, status in [
        ("send_mail:p1:intro:1", OutboxStatus.PROPOSED),
        ("send_mail:p2:intro:1", OutboxStatus.WAITING_OWNER),
        ("send_mail:p3:intro:1", OutboxStatus.READY),
        ("send_mail:p4:intro:1", OutboxStatus.SENDING),
        ("send_mail:p5:intro:1", OutboxStatus.SENT),
    ]:
        session.add(unsent(key, status))
    await session.commit()

    answer = await door.stop(stop())
    assert answer.stopped is True
    assert answer.open_actions == 4  # three held, one already on its way out

    statuses = sorted(await session.scalars(select(OutboxAction.status)))
    assert statuses == sorted([OutboxStatus.HELD] * 3 + [OutboxStatus.SENDING, OutboxStatus.SENT])
    run = await session.scalar(select(RunSession))
    assert run is not None
    await session.refresh(run)
    assert run.state is SessionState.STOPPED
    assert run.stop_reason == "owner pressed stop"


async def test_a_repeated_stop_returns_the_first_answer(
    door: FrontDoor, session: AsyncSession
) -> None:
    await door.start_session(start())
    session.add(unsent("send_mail:p1:intro:1", OutboxStatus.READY))
    await session.commit()

    first = await door.stop(stop())
    # Something finishes in between; the repeat must not recount.
    action = await session.scalar(select(OutboxAction))
    assert action is not None
    await session.refresh(action)
    action.status = OutboxStatus.CANCELLED
    await session.commit()

    assert await door.stop(stop()) == first
    assert first.open_actions == 1


async def test_after_a_stop_events_are_recorded_and_nothing_is_queued(
    door: FrontDoor, session: AsyncSession
) -> None:
    await door.start_session(start())
    await door.stop(stop())

    answer = await door.deliver(event("e-late", "mail.received", text="Are you there?"))
    assert answer.status == "ignored"
    saved = await session.scalar(select(InboundEvent))
    assert saved is not None and saved.status is EventStatus.DONE


async def test_a_second_stop_and_a_stop_with_no_run_both_answer_stopped(
    door: FrontDoor,
) -> None:
    assert (await door.stop(stop("stop-0"))).stopped is True
    await door.start_session(start())
    await door.stop(stop("stop-1"))
    assert (await door.stop(stop("stop-2"))).stopped is True
