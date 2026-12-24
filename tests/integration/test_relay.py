"""The relay against a stand-in for Sim Hours' inbox: every item is answered
once, a re-offered item gets the same answer, and no secret is kept or sent back."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.adapters.mcp_client import McpError
from operator_agent.db.tables import InboundEvent, RunSession
from operator_agent.door import FrontDoor
from operator_agent.door.relay import RelayWorker
from operator_agent.registries import load_registries
from operator_agent.settings import Settings

pytestmark = pytest.mark.integration

REGISTRIES = load_registries(Path(__file__).resolve().parents[2] / "registries")
TOKEN = "test-token-not-a-real-one"


class FakeRelay:
    """Hands out queued items and records what is sent back."""

    def __init__(self, items: list[dict[str, Any]], *, fail_ack: bool = False) -> None:
        self.items = list(items)
        self.acks: list[str] = []
        self.replies: list[dict[str, Any]] = []
        self.fail_ack = fail_ack

    async def start(self) -> None:
        return None

    async def call(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        arguments = arguments or {}
        if tool == "endpoint_inbox_next":
            return {"item": self.items.pop(0) if self.items else None}
        if tool == "endpoint_inbox_ack":
            if self.fail_ack:
                raise McpError("ack lost")
            self.acks.append(arguments["message_id"])
            return {"acked": True}
        if tool == "endpoint_reply":
            self.replies.append(arguments)
            return {"status": "accepted"}
        raise AssertionError(f"unexpected relay tool {tool}")


def item(message_id: str, tool: str, args: dict[str, Any], kind: str = "call") -> dict[str, Any]:
    return {
        "message_id": message_id,
        "run_id": None,
        "kind": kind,
        "sent_at": "2026-12-25T06:00:00+00:00",
        "deadline": "2026-12-25T06:01:00+00:00",
        "delivery": 1,
        "tool": tool,
        "args": args,
    }


def start_args() -> dict[str, Any]:
    return {
        "run_id": "run-relay",
        "client_name": "Harness Studio",
        "brief": "Sell pilots.",
        "goal": {"text": "Win three pilots.", "measure": "pilots-ordered"},
        "world": {
            "mcp_url": "https://world.example/mcp",
            "operator_token": TOKEN,
            "expires_at": (datetime.now(UTC) + timedelta(hours=6)).isoformat(),
        },
        "virtual_now": "2027-01-04T08:00:00Z",
    }


EVENT = {
    "event_id": "evt-1",
    "kind": "mail.received",
    "virtual_now": "2027-01-04T09:00:00Z",
    "payload": {"text": "Tell me more."},
}


async def run(
    sessions: async_sessionmaker[AsyncSession],
    items: list[dict[str, Any]],
    *,
    samples: Path | None = None,
    fail_ack: bool = False,
) -> FakeRelay:
    relay = FakeRelay(items, fail_ack=fail_ack)
    door = FrontDoor(settings=Settings(), registries=REGISTRIES, sessions=sessions)
    worker = RelayWorker(relay, door, wait_s=0, samples_dir=samples)
    # One item at a time, in order, the way a run delivers them.
    while await worker.poll_once():
        await worker.drain()
    return relay


async def test_a_whole_run_arrives_through_the_relay(
    sessions: async_sessionmaker[AsyncSession], session: AsyncSession
) -> None:
    relay = await run(
        sessions,
        [
            item("m1", "describe", {}, kind="health"),
            item("m2", "start_session", start_args()),
            item("m3", "deliver", EVENT),
            item("m4", "status", {}),
            item(
                "m5",
                "stop",
                {"stop_id": "s1", "reason": "end", "virtual_now": EVENT["virtual_now"]},
            ),
        ],
    )
    outputs = {reply["message_id"]: reply["output"] for reply in relay.replies}
    assert outputs["m1"]["contract"] == "operator" and outputs["m1"]["contract_version"] == "1"
    assert outputs["m2"] == {"accepted": True, "message": "Session opened."}
    assert outputs["m3"]["event_id"] == "evt-1" and outputs["m3"]["status"] == "accepted"
    assert outputs["m4"] == {"state": "working", "in_flight": ["evt-1"]}
    assert outputs["m5"] == {"stopped": True, "open_actions": 0}
    assert sorted(relay.acks) == ["m1", "m2", "m3", "m4", "m5"]

    run_row = await session.scalar(select(RunSession))
    assert run_row is not None and run_row.run_id == "run-relay"


async def test_an_item_offered_again_gets_the_same_answer_and_acts_once(
    sessions: async_sessionmaker[AsyncSession], session: AsyncSession
) -> None:
    again = {**item("m3", "deliver", EVENT), "delivery": 2}
    relay = await run(
        sessions,
        [item("m2", "start_session", start_args()), item("m3", "deliver", EVENT), again],
    )
    assert relay.replies[1] == relay.replies[2]
    count = await session.scalar(select(func.count()).select_from(InboundEvent))
    assert count == 1


async def test_a_lost_acknowledgement_does_not_lose_the_answer(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    relay = await run(sessions, [item("m1", "status", {})], fail_ack=True)
    assert relay.replies == [{"message_id": "m1", "output": {"state": "stopped"}}]


async def test_what_cannot_be_run_is_answered_with_an_error_not_silence(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    bad_start = start_args()
    del bad_start["goal"]
    relay = await run(
        sessions,
        [
            item("m1", "send_money", {}),
            item("m2", "start_session", bad_start),
            item("m3", "anything", {}, kind="telegram"),
            item("m4", "", {}, kind="probe"),
        ],
    )
    replies = {reply["message_id"]: reply for reply in relay.replies}
    assert replies["m1"]["error"]["code"] == "unknown_tool"
    assert replies["m2"]["error"]["code"] == "invalid_input"
    assert any(p.startswith("goal:") for p in replies["m2"]["error"]["problems"])
    assert replies["m3"]["error"]["code"] == "unknown_kind"
    assert replies["m4"]["output"] == {"ok": True}
    assert TOKEN not in json.dumps(relay.replies)


async def test_an_item_with_no_message_id_is_dropped_and_the_loop_goes_on(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    relay = await run(sessions, [{"kind": "call", "tool": "status"}, item("m2", "status", {})])
    assert [reply["message_id"] for reply in relay.replies] == ["m2"]


async def test_the_first_item_of_each_kind_is_kept_without_its_secrets(
    sessions: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    await run(
        sessions,
        [
            item("m1", "start_session", start_args()),
            item("m2", "deliver", EVENT),
            item("m3", "deliver", {**EVENT, "event_id": "evt-2"}),
            item("m4", "deliver", {**EVENT, "event_id": "evt-3", "kind": "tick"}),
        ],
        samples=tmp_path,
    )
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "call-deliver-mail.received.json",
        "call-deliver-tick.json",
        "call-start_session.json",
    ]
    kept = (tmp_path / "call-start_session.json").read_text()
    assert TOKEN not in kept
    assert json.loads(kept)["args"]["world"]["operator_token"] == "<redacted>"
    # The first mail event, not the second.
    first = json.loads((tmp_path / "call-deliver-mail.received.json").read_text())
    assert first["args"]["event_id"] == "evt-1"
