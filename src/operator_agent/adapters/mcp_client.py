"""A small MCP client over streamable HTTP (JSON-RPC 2.0).

Used wherever the agent connects out: to the Sim Hours relay to collect its
calls, and to the world's services during a run. The token is sent as a bearer
header and is never part of an error message or a log line.
"""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

_SECRET_NAME = re.compile(r"token|secret|key|authorization|password", re.IGNORECASE)
PROTOCOL_VERSION = "2025-03-26"


class McpError(Exception):
    """A failed MCP call. ``code`` is the tool's own error code when it gave one,
    ``status`` the HTTP status when the request itself was refused."""

    def __init__(self, message: str, *, code: str | None = None, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def redact(value: Any) -> Any:
    """A copy with every value hidden whose name looks like a secret. Applied
    to anything from outside before it reaches a file or a log."""
    if isinstance(value, dict):
        return {
            name: "<redacted>" if _SECRET_NAME.search(str(name)) else redact(inner)
            for name, inner in value.items()
        }
    if isinstance(value, list):
        return [redact(inner) for inner in value]
    return value


def _tool_error(result: dict[str, Any]) -> tuple[str, str | None]:
    """The message and code of a tool error, whose exact form varies."""
    content = result.get("content") or []
    text = content[0].get("text", "") if content and isinstance(content[0], dict) else ""
    payload: Any = result.get("structuredContent")
    if not isinstance(payload, dict):
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
    if isinstance(payload, dict):
        error = payload.get("error", payload)
        if isinstance(error, dict):
            code = error.get("code")
            return str(error.get("message") or text or "tool error"), None if code is None else str(
                code
            )
        if isinstance(error, str):
            return error, None
    return text or "tool error", None


class McpClient:
    def __init__(
        self,
        url: str,
        token: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 45.0,
        client_name: str = "operator-agent",
    ) -> None:
        self._url = url
        self._client_name = client_name
        if transport is None:
            # Connections are kept open for minutes: opening a new one to Sim
            # Hours was measured at seconds, a call on an open one at 0.3 s.
            transport = httpx.AsyncHTTPTransport(
                retries=1,
                limits=httpx.Limits(
                    max_connections=40, max_keepalive_connections=20, keepalive_expiry=300
                ),
            )
        self._http = httpx.AsyncClient(
            transport=transport,
            timeout=timeout_s,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
            },
        )
        self._next_id = 0
        self._session_id: str | None = None
        self._started = False

    async def _post(
        self, method: str, params: dict[str, Any] | None = None, *, notify: bool = False
    ) -> dict[str, Any]:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            self._next_id += 1
            message["id"] = self._next_id
        headers = {"Mcp-Session-Id": self._session_id} if self._session_id else {}
        response = await self._http.post(self._url, json=message, headers=headers)

        if response.status_code in (401, 403):
            raise McpError("the key was refused", code="unauthorized", status=response.status_code)
        if response.status_code >= 400:
            raise McpError(f"HTTP {response.status_code}", status=response.status_code)
        self._session_id = response.headers.get("mcp-session-id", self._session_id)
        if notify or not response.content:
            return {}

        if response.headers.get("content-type", "").startswith("text/event-stream"):
            for line in response.text.splitlines():
                if line.startswith("data:"):
                    data = json.loads(line[5:].strip())
                    if data.get("id") == message["id"]:
                        return data
            raise McpError("the event stream held no answer")
        return response.json()

    async def start(self) -> None:
        if self._started:
            return
        await self._post(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": self._client_name, "version": "1"},
            },
        )
        await self._post("notifications/initialized", notify=True)
        self._started = True

    async def list_tools(self) -> list[dict[str, Any]]:
        answer = await self._post("tools/list")
        if "error" in answer:
            raise McpError(f"tools/list: {answer['error'].get('message')}")
        return list(answer["result"]["tools"])

    async def call(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        answer = await self._post("tools/call", {"name": tool, "arguments": arguments or {}})
        if "error" in answer:
            error = answer["error"]
            raise McpError(f"{tool}: {error.get('message')}", code=str(error.get("code")))
        result = answer["result"]
        if result.get("isError"):
            message, code = _tool_error(result)
            raise McpError(f"{tool}: {message}", code=code)
        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]
        content = result.get("content") or []
        if not content:
            return {}
        try:
            parsed = json.loads(content[0].get("text", ""))
        except ValueError as error:
            raise McpError(f"{tool}: the answer was not JSON") from error
        return parsed if isinstance(parsed, dict) else {"value": parsed}

    async def aclose(self) -> None:
        await self._http.aclose()
