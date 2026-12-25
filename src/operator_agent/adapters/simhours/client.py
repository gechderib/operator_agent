"""One connection to the world of the open Sim Hours run.

The run's address and token arrive with ``start_session`` and are kept on the
run's row. This reads them from there each time a run changes, so a restart
needs nothing but the database. The token goes only into the request header.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.adapters.mcp_client import McpClient, McpError, redact
from operator_agent.db import unit_of_work
from operator_agent.db.tables import RunSession
from operator_agent.domain.enums import SessionState
from operator_agent.ports import PortRejected, PortUnavailable

log = logging.getLogger(__name__)
# Codes that mean "not now": the same call, with the same key, may be tried again.
_NOT_NOW = ("unavailable", "outage", "timeout", "rate_limit", "busy", "temporar", "5")


class NoOpenRun(PortUnavailable):
    """No run is open, so there is no world to talk to."""


def _unavailable(code: str | None, status: int | None) -> bool:
    if status is not None and status >= 500:
        return True
    text = (code or "").lower()
    return any(text.startswith(mark) or mark in text for mark in _NOT_NOW[:-1])


class WorldClient:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        owner_id: str,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self._sessions = sessions
        self._owner_id = owner_id
        self._transport = transport
        self._timeout_s = timeout_s
        self._run_id: str | None = None
        self._mcp: McpClient | None = None

    async def run_id(self) -> str | None:
        async with unit_of_work(self._sessions) as db:
            return await db.scalar(
                select(RunSession.run_id).where(
                    RunSession.owner_id == self._owner_id, RunSession.state == SessionState.OPEN
                )
            )

    def patient(self, timeout_s: float = 150.0) -> WorldClient:
        """The same world, for a call that may take long: a question to a
        person is answered when the market's own clock gets to it."""
        return WorldClient(
            self._sessions, owner_id=self._owner_id, transport=self._transport, timeout_s=timeout_s
        )

    async def _connect(self) -> McpClient:
        async with unit_of_work(self._sessions) as db:
            run = await db.scalar(
                select(RunSession).where(
                    RunSession.owner_id == self._owner_id,
                    RunSession.state == SessionState.OPEN,
                    RunSession.world_url.is_not(None),
                    RunSession.world_token.is_not(None),
                )
            )
            found = (run.run_id, run.world_url, run.world_token) if run else None
        if found is None:
            raise NoOpenRun("no run is open")
        run_id, url, token = found
        if self._mcp is None or run_id != self._run_id:
            if self._mcp is not None:
                await self._mcp.aclose()
            self._mcp = McpClient(url, token, transport=self._transport, timeout_s=self._timeout_s)
            self._run_id = run_id
        return self._mcp

    async def call(self, tool: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        """Call one tool of the world and return its answer's own content.

        Raises PortUnavailable when the call may be tried again with the same
        key, PortRejected when the world understood and refused."""
        mcp = await self._connect()
        try:
            await mcp.start()
            answer = await mcp.call(tool, args or {})
        except McpError as error:
            if error.code == "run_ended":
                await self._close_the_run()
            if _unavailable(error.code, error.status):
                raise PortUnavailable(f"{tool}: {error.code or error.status}") from error
            raise PortRejected(error.code or "refused", str(error)[:300]) from error
        except (httpx.HTTPError, OSError) as error:
            self._mcp = None  # a fresh connection next time
            raise PortUnavailable(f"{tool}: {type(error).__name__}") from error
        return unwrap(tool, answer)

    async def _close_the_run(self) -> None:
        """The world says the run is over. It is closed here too, so nothing
        more is thought about or sent for it, whether or not a stop arrived."""
        async with unit_of_work(self._sessions) as db:
            await db.execute(
                update(RunSession)
                .where(RunSession.owner_id == self._owner_id, RunSession.state == SessionState.OPEN)
                .values(state=SessionState.ENDED)
            )
        self._mcp = None
        log.info("the world reports the run has ended; it is closed here")

    async def aclose(self) -> None:
        if self._mcp is not None:
            await self._mcp.aclose()
            self._mcp = None


def unwrap(tool: str, answer: dict[str, Any]) -> dict[str, Any]:
    """The world wraps an answer as {ok, data: {status, replayed, response}, error}.
    This returns ``response`` with ``replayed`` kept beside it, or raises."""
    if answer.get("ok") is False or answer.get("error"):
        error = answer.get("error") or {}
        if isinstance(error, str):
            code, message = error, error
        else:
            code = str(error.get("code") or error.get("type") or "refused")
            message = str(error.get("message") or error.get("detail") or code)
        if _unavailable(code, None):
            raise PortUnavailable(f"{tool}: {code}")
        raise PortRejected(code, message[:300])
    data = answer.get("data", answer)
    if not isinstance(data, dict):
        return {"value": data}
    status = str(data.get("status") or "ok").lower()
    if _unavailable(status, None):
        raise PortUnavailable(f"{tool}: {status}")
    if status not in ("ok", "success", "accepted", "replayed", "duplicate"):
        inner = data.get("response") if isinstance(data.get("response"), dict) else {}
        message = str(
            inner.get("message")
            or inner.get("reason")
            or inner.get("error")
            or data.get("message")
            or data.get("error")
            # Nothing named: the answer itself, so the reason is never lost.
            or json.dumps(redact(data), default=str)
        )
        code = inner.get("error") if isinstance(inner.get("error"), str) else status
        detail = inner.get("detail") if isinstance(inner.get("detail"), str) else message
        raise PortRejected(str(code)[:64], str(detail)[:300])
    response = data.get("response", data)
    if not isinstance(response, dict):
        response = {"value": response}
    return {**response, "_replayed": bool(data.get("replayed"))}
