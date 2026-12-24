"""The whole path through the system for one round of the loop: an event
comes in at the front door, and what it calls for goes out through the outbox."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.adapters.sandbox import build_sandbox_world
from operator_agent.db.tables import InboundEvent, Person, Prospect, Task
from operator_agent.domain.enums import ContactState, EventStatus, Mode
from operator_agent.domain.shapes import OutboundMail
from operator_agent.door.service import FrontDoor
from operator_agent.door.shapes import Deliver, StartSession, Stop
from operator_agent.outbox import MailDraft, propose
from operator_agent.registries import load_registries
from operator_agent.runtime import Worker
from operator_agent.settings import Settings

pytestmark = pytest.mark.integration

REGISTRIES = load_registries(Path(__file__).resolve().parents[2] / "registries")
OWNER = "harness-studio"
DAY0 = datetime(2027, 1, 4, 8, 0, tzinfo=UTC)
DANA = "dana@acme.example"

Sessions = async_sessionmaker[AsyncSession]


def at(hours: float) -> datetime:
    return DAY0 + timedelta(hours=hours)


def event(event_id: str, kind: str, hours: float, **payload: Any) -> Deliver:
    return Deliver(event_id=event_id, kind=kind, virtual_now=at(hours), payload=payload)


@pytest.fixture
async def opened(sessions: Sessions, session: AsyncSession) -> FrontDoor:
    """A run opened through the front door, and one person on the prospect list."""
    door = FrontDoor(settings=Settings(), registries=REGISTRIES, sessions=sessions)
    answer = await door.start_session(
        StartSession.model_validate(
            {
                "run_id": "run-1",
                "client_name": "Harness Studio",
                "brief": {},
                "goal": {"text": "Win three pilots.", "measure": "pilots-ordered"},
                "world": {
                    "mcp_url": "https://world.example/mcp",
                    "operator_token": "test-token-not-a-real-one",
                    "expires_at": at(24 * 30).isoformat(),
                },
                "virtual_now": DAY0.isoformat(),
            }
        )
    )
    assert answer.accepted
    prospect = Prospect(owner_id=OWNER, external_ref="acme", name="Acme Returns")
    session.add(prospect)
    await session.flush()
    session.add(
        Person(
            owner_id=OWNER, prospect_id=prospect.id, external_ref="dana", name="Dana", address=DANA
        )
    )
    await session.commit()
    return door


async def draft(session: AsyncSession, body: str, *key: object) -> None:
    await propose(
        session,
        owner_id=OWNER,
        draft=MailDraft(mail=OutboundMail(to=DANA, subject="Your rule backlog", body=body)),
        key_parts=key,
        created_by="outreach",
        now=DAY0,
        product_id="delivery-harness",
    )
    await session.commit()


async def test_one_round_takes_events_in_and_sends_what_is_allowed_out(
    opened: FrontDoor, sessions: Sessions, session: AsyncSession
) -> None:
    world = build_sandbox_world(start=DAY0)
    worker = Worker(sessions=sessions, registries=REGISTRIES, mode=Mode.SANDBOX, world=world)
    await draft(session, "A change costs $400.", "dana", "intro")
    await draft(session, "For you, $40 a change.", "dana", "cheap")

    assert (await opened.deliver(event("e1", "tick", 1))).status == "accepted"
    assert (await opened.status()).state == "working"

    report = await worker.cycle()
    assert (report.events, report.reviewed, report.sent) == (1, 2, 1)
    assert [m.body for m in world.mail.sent] == ["A change costs $400."]  # type: ignore[attr-defined]
    assert (await opened.status()).state == "idle"
    assert (await worker.cycle()).idle  # a second round finds nothing to do


async def test_a_stop_request_from_a_prospect_beats_the_message_waiting_for_them(
    opened: FrontDoor, sessions: Sessions, session: AsyncSession
) -> None:
    world = build_sandbox_world(start=DAY0)
    worker = Worker(sessions=sessions, registries=REGISTRIES, mode=Mode.SANDBOX, world=world)
    await draft(session, "A change costs $400.", "dana", "intro")
    await opened.deliver(event("e1", "mail.received", 1, **{"from": DANA, "body": "Unsubscribe."}))

    await worker.cycle()
    assert world.mail.sent == []  # type: ignore[attr-defined]
    person = await session.scalar(select(Person).where(Person.address == DANA))
    assert person is not None and person.contact_state is ContactState.OPTED_OUT
    assert world.pipeline.states["acme"].state.value == "opted_out"  # type: ignore[attr-defined]


async def test_after_the_run_is_stopped_events_are_closed_and_nothing_leaves(
    opened: FrontDoor, sessions: Sessions, session: AsyncSession
) -> None:
    world = build_sandbox_world(start=DAY0)
    worker = Worker(sessions=sessions, registries=REGISTRIES, mode=Mode.SANDBOX, world=world)
    await draft(session, "A change costs $400.", "dana", "intro")
    await opened.deliver(event("e1", "mail.received", 1, **{"from": DANA, "body": "How much?"}))
    stopped = await opened.stop(Stop(stop_id="s1", reason="owner", virtual_now=at(2)))
    assert stopped.stopped and stopped.open_actions == 1

    report = await worker.cycle()
    # What had arrived before the stop is still recorded, so nothing is lost...
    assert report.events == 1 and report.sent == 0
    assert world.mail.sent == []  # type: ignore[attr-defined]
    waiting = await session.scalar(
        select(InboundEvent.id).where(InboundEvent.status != EventStatus.DONE)
    )
    assert waiting is None
    # ...and the task it queued waits for a run that is open.
    assert len(list(await session.scalars(select(Task)))) == 1


async def test_without_a_world_events_are_still_handled_and_nothing_is_sent(
    opened: FrontDoor, sessions: Sessions, session: AsyncSession
) -> None:
    worker = Worker(sessions=sessions, registries=REGISTRIES, mode=Mode.SIMHOURS, world=None)
    await draft(session, "A change costs $400.", "dana", "intro")
    await opened.deliver(event("e1", "tick", 1))
    report = await worker.cycle()
    assert (report.events, report.reviewed, report.sent) == (1, 1, 0)


async def test_the_worlds_tools_are_listed_once_and_the_token_is_not_written(
    opened: FrontDoor, sessions: Sessions, tmp_path: Path
) -> None:
    import json

    import httpx

    from operator_agent.adapters.discovery import WorldDiscovery

    calls: list[str] = []

    def world(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer test-token-not-a-real-one"
        body = json.loads(request.content)
        calls.append(body["method"])
        if body["method"] == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "serverInfo": {"name": "w", "version": "1"},
            }
        elif body["method"] == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "mail_send",
                        "description": "Send a mail.",
                        "inputSchema": {"type": "object"},
                    }
                ]
            }
        else:
            return httpx.Response(202)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": result})

    discovery = WorldDiscovery(
        sessions=sessions, folder=tmp_path, transport=httpx.MockTransport(world)
    )
    assert await discovery.run_once() == ["run-1"]
    assert await discovery.run_once() == []  # once per run
    written = (tmp_path / "run-1.json").read_text()
    assert json.loads(written)["tools"][0]["name"] == "mail_send"
    assert "test-token" not in written
    assert "tools/call" not in calls  # it lists, and calls nothing
