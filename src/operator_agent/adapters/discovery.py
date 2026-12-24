"""Learning which tools a run's world offers.

The operator contract names the world's address and a token, and leaves its
tools to be read from the world itself. When a run opens, this asks the world
once for its tool list and writes the names, descriptions and argument shapes
to a file. The Sim Hours adapters are written from that file.

It only lists. It calls no tool, and the token is never written anywhere.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.adapters.mcp_client import McpClient, McpError, redact
from operator_agent.db import unit_of_work
from operator_agent.db.tables import RunSession
from operator_agent.domain.enums import SessionState

log = logging.getLogger(__name__)
MAX_TRIES = 3


def _file_name(run_id: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "-" for c in run_id)[:120] + ".json"


class WorldDiscovery:
    def __init__(
        self,
        *,
        sessions: async_sessionmaker[AsyncSession],
        folder: Path,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._sessions = sessions
        self._folder = folder
        self._transport = transport
        self._tries: dict[str, int] = {}

    async def run_once(self) -> list[str]:
        """List the tools of every open run not listed yet. Returns the run ids written."""
        async with unit_of_work(self._sessions) as db:
            runs = [
                (run.run_id, run.world_url, run.world_token)
                for run in await db.scalars(
                    select(RunSession).where(
                        RunSession.state == SessionState.OPEN,
                        RunSession.world_url.is_not(None),
                        RunSession.world_token.is_not(None),
                    )
                )
            ]
        written = []
        for run_id, url, token in runs:
            target = self._folder / _file_name(run_id)
            if target.exists() or self._tries.get(run_id, 0) >= MAX_TRIES:
                continue
            self._tries[run_id] = self._tries.get(run_id, 0) + 1
            tools = await self._list(url, token)
            if tools is None:
                continue
            self._folder.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(redact({"run_id": run_id, "tools": tools}), indent=2))
            log.info("the world of run %s offers %d tools: %s", run_id, len(tools),
                     ", ".join(str(tool.get("name")) for tool in tools))  # fmt: skip
            written.append(run_id)
        return written

    async def _list(self, url: str, token: str) -> list[dict[str, Any]] | None:
        client = McpClient(url, token, transport=self._transport, timeout_s=20)
        try:
            await client.start()
            return [
                {
                    "name": tool.get("name"),
                    "description": tool.get("description"),
                    "input": tool.get("inputSchema"),
                    "output": tool.get("outputSchema"),
                }
                for tool in await client.list_tools()
            ]
        except (McpError, httpx.HTTPError, KeyError, ValueError) as error:
            # The class only: an error's text can carry an address or a header.
            log.warning("the world's tool list could not be read (%s)", type(error).__name__)
            return None
        finally:
            await client.aclose()
