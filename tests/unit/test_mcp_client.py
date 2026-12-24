"""The outgoing MCP client: how it identifies itself and how it reads answers."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from operator_agent.adapters.mcp_client import McpClient, McpError, redact

KEY = "relay-key-not-a-real-one"


def client(handler: Any) -> McpClient:
    return McpClient("https://relay.example/mcp", KEY, transport=httpx.MockTransport(handler))


def answer(request: httpx.Request, result: dict[str, Any], **headers: str) -> httpx.Response:
    request_id = json.loads(request.content).get("id")
    return httpx.Response(
        200, json={"jsonrpc": "2.0", "id": request_id, "result": result}, headers=headers
    )


async def test_it_sends_the_key_as_a_bearer_and_keeps_the_session() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        method = json.loads(request.content)["method"]
        if method == "initialize":
            return answer(request, {}, **{"mcp-session-id": "s-1"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        return answer(request, {"structuredContent": {"item": None}})

    mcp = client(handler)
    await mcp.start()
    await mcp.start()  # a second start does nothing
    assert await mcp.call("endpoint_inbox_next", {"wait_s": 1}) == {"item": None}

    assert [json.loads(r.content)["method"] for r in seen] == [
        "initialize",
        "notifications/initialized",
        "tools/call",
    ]
    assert all(r.headers["authorization"] == f"Bearer {KEY}" for r in seen)
    assert seen[-1].headers["mcp-session-id"] == "s-1"


async def test_it_reads_an_answer_sent_as_an_event_stream_or_as_text() -> None:
    def stream(request: httpx.Request) -> httpx.Response:
        body = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"text": '{"ok": true}'}]}}
        return httpx.Response(
            200,
            content=f"event: message\ndata: {json.dumps(body)}\n\n",
            headers={"content-type": "text/event-stream"},
        )

    assert await client(stream).call("anything") == {"ok": True}


async def test_a_refused_key_is_an_error_that_does_not_show_the_key() -> None:
    with pytest.raises(McpError) as raised:
        await client(lambda request: httpx.Response(401)).call("anything")
    assert raised.value.code == "unauthorized"
    assert KEY not in str(raised.value)


async def test_a_tool_error_carries_its_code() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return answer(
            request,
            {
                "isError": True,
                "content": [{"text": '{"error": {"code": "run_closed", "message": "no run"}}'}],
            },
        )

    with pytest.raises(McpError, match="no run") as raised:
        await client(handler).call("endpoint_reply")
    assert raised.value.code == "run_closed"


def test_redact_hides_anything_named_like_a_secret() -> None:
    item = {
        "args": {
            "world": {"mcp_url": "https://w.example", "operator_token": "abc", "expires_at": "t"},
            "list": [{"api_key": "k", "name": "n"}],
        },
        "Authorization": "Bearer x",
    }
    cleaned = redact(item)
    assert cleaned["args"]["world"] == {
        "mcp_url": "https://w.example",
        "operator_token": "<redacted>",
        "expires_at": "t",
    }
    assert cleaned["args"]["list"] == [{"api_key": "<redacted>", "name": "n"}]
    assert cleaned["Authorization"] == "<redacted>"
    assert item["args"]["world"]["operator_token"] == "abc"  # the original is untouched
