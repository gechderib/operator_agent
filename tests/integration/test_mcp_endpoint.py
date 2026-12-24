"""The door as Sim Hours reaches it: MCP over HTTP at /mcp."""

from __future__ import annotations

import base64
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.door.app import create_app
from operator_agent.door.signing import sign
from operator_agent.registries import load_registries
from operator_agent.settings import Settings

pytestmark = pytest.mark.integration

REGISTRIES = load_registries(Path(__file__).resolve().parents[2] / "registries")
SECRET = "whsec_" + base64.b64encode(b"a test key, never a real one....").decode()
TOKEN = "test-token-not-a-real-one"
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


Sessions = async_sessionmaker[AsyncSession]


@asynccontextmanager
async def door(
    sessions: Sessions, *, secret: str | None = None
) -> AsyncIterator[httpx.AsyncClient]:
    """The application, started and stopped inside the test's own task."""
    app = create_app(Settings(webhook_secret=secret), registries=REGISTRIES, sessions=sessions)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            yield client


def rpc(method: str, params: dict[str, Any] | None = None) -> bytes:
    return json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    ).encode()


async def call(client: httpx.AsyncClient, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    response = await client.post(
        "/mcp", content=rpc("tools/call", {"name": tool, "arguments": arguments}), headers=HEADERS
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


def start_arguments() -> dict[str, Any]:
    return {
        "run_id": "run-http",
        "client_name": "Harness Studio",
        "brief": {"text": "Sell pilots."},
        "goal": {"text": "Win three pilots.", "measure": "pilots-ordered"},
        "world": {
            "mcp_url": "https://world.example/mcp",
            "operator_token": TOKEN,
            "expires_at": (datetime.now(UTC) + timedelta(hours=6)).isoformat(),
        },
        "virtual_now": "2027-01-04T08:00:00Z",
        "a_field_added_later": True,
    }


async def test_the_five_tools_are_listed_with_their_schemas(sessions: Sessions) -> None:
    async with door(sessions) as client:
        response = await client.post("/mcp", content=rpc("tools/list"), headers=HEADERS)
        assert response.status_code == 200, response.text
        tools = {tool["name"]: tool for tool in response.json()["result"]["tools"]}
        assert list(tools) == ["describe", "start_session", "deliver", "status", "stop"]
        assert tools["deliver"]["inputSchema"]["required"] == ["event_id", "kind", "virtual_now"]
        assert "status" in tools["deliver"]["outputSchema"]["properties"]


async def test_a_whole_run_through_the_endpoint(sessions: Sessions) -> None:
    async with door(sessions) as client:
        described = await call(client, "describe", {})
        assert described["structuredContent"]["contract"] == "operator"
        assert described["structuredContent"]["contract_version"] == "1"
        # The same answer is also there as text, for a caller that reads only text.
        assert json.loads(described["content"][0]["text"]) == described["structuredContent"]

        started = await call(client, "start_session", start_arguments())
        assert started["structuredContent"] == {"accepted": True, "message": "Session opened."}

        event = {
            "event_id": "evt-1",
            "kind": "mail.received",
            "virtual_now": "2027-01-04T09:00:00Z",
            "payload": {"text": "Tell me more."},
        }
        first = await call(client, "deliver", event)
        assert first["structuredContent"]["status"] == "accepted"
        assert await call(client, "deliver", event) == first

        assert (await call(client, "status", {}))["structuredContent"] == {
            "state": "working",
            "in_flight": ["evt-1"],
        }

        stop = {"stop_id": "stop-1", "reason": "test", "virtual_now": "2027-01-04T10:00:00Z"}
        stopped = await call(client, "stop", stop)
        assert stopped["structuredContent"] == {"stopped": True, "open_actions": 0}
        assert await call(client, "stop", stop) == stopped
        assert (await call(client, "status", {}))["structuredContent"] == {"state": "stopped"}


async def test_a_bad_input_is_an_error_that_never_echoes_the_token(sessions: Sessions) -> None:
    async with door(sessions) as client:
        arguments = start_arguments()
        del arguments["run_id"]
        arguments["virtual_now"] = "not a time"
        result = await call(client, "start_session", arguments)
        assert result["isError"] is True
        assert TOKEN not in json.dumps(result)
        problems = result["structuredContent"]["error"]["problems"]
        assert any(problem.startswith("run_id:") for problem in problems)
        assert any(problem.startswith("virtual_now:") for problem in problems)


async def test_an_unknown_tool_is_an_error(sessions: Sessions) -> None:
    async with door(sessions) as client:
        assert (await call(client, "send_money", {}))["isError"] is True


async def test_a_request_from_an_unlisted_host_is_refused(sessions: Sessions) -> None:
    async with door(sessions) as client:
        response = await client.post(
            "/mcp", content=rpc("tools/list"), headers={**HEADERS, "host": "evil.example"}
        )
        assert response.status_code in (403, 421)


async def test_the_liveness_page_answers(sessions: Sessions) -> None:
    async with door(sessions) as client:
        response = await client.get("/healthz")
        assert response.json() == {"status": "ok", "mode": "sandbox"}


# --- with a webhook secret set --------------------------------------------------------


async def test_with_a_secret_an_unsigned_request_is_refused(sessions: Sessions) -> None:
    async with door(sessions, secret=SECRET) as signed_client:
        response = await signed_client.post("/mcp", content=rpc("tools/list"), headers=HEADERS)
        assert response.status_code == 401
        assert "missing" in response.json()["error"]


async def test_with_a_secret_a_signed_request_passes_and_a_tampered_one_does_not(
    sessions: Sessions,
) -> None:
    async with door(sessions, secret=SECRET) as signed_client:
        body = rpc("tools/call", {"name": "describe", "arguments": {}})
        now = int(time.time())
        signed = {
            **HEADERS,
            "webhook-id": "msg_1",
            "webhook-timestamp": str(now),
            "webhook-signature": sign(SECRET, "msg_1", now, body),
        }
        response = await signed_client.post("/mcp", content=body, headers=signed)
        assert response.status_code == 200, response.text
        assert response.json()["result"]["structuredContent"]["contract"] == "operator"

        tampered = body.replace(b"describe", b"stop")
        response = await signed_client.post("/mcp", content=tampered, headers=signed)
        assert response.status_code == 401
