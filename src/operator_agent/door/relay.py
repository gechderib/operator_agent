"""The relay: the door for a machine with no public address.

Instead of Sim Hours calling in, the agent connects out with its relay key and
collects its calls:

    endpoint_inbox_next   wait for the next item (a long poll)
    endpoint_inbox_ack    say it arrived, so it is not offered again
    endpoint_reply        send the answer

An item is a contract tool call, a health check or a probe. Each one is run
through the same ``run_tool`` the MCP endpoint uses, so the door behaves the
same whichever way a call arrived.

Nothing is signed over the relay; the relay key is what proves who we are. An
item that is not acknowledged within 30 seconds is offered again with the same
``message_id``. That is safe here without any extra record, because every tool
that changes something already answers a repeat from its saved first answer.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx

from operator_agent.adapters.mcp_client import McpError, redact
from operator_agent.door.service import FrontDoor
from operator_agent.door.tools import Outcome, run_tool

log = logging.getLogger(__name__)

MAX_REPLY_BYTES = 64 * 1024
POLLERS = 4  # several long polls at once, so one slow item never delays the next
FIRST_BACKOFF_S = 1.0
MAX_BACKOFF_S = 15.0
HOLD_MARGIN_S = 25.0  # left for the answer to travel back before the deadline


class RelayCalls(Protocol):
    """The part of an MCP client the relay needs."""

    async def start(self) -> None: ...

    async def call(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]: ...


class Unreadable(Exception):
    """A relay item with no message id: there is nothing to reply to."""


def read_item(item: dict[str, Any]) -> tuple[str, str, str | None, dict[str, Any]]:
    """An inbox item as (message id, kind, tool, arguments).

    The form seen on real runs is ``{message_id, kind, tool, args, sent_at,
    deadline, delivery, run_id}``. This is the one place that knows it.
    """
    message_id = item.get("message_id") or item.get("id")
    if not message_id:
        raise Unreadable("the item has no message_id")
    kind = str(item.get("kind") or "call")
    tool = item.get("tool") or item.get("name")
    for name in ("args", "arguments", "input"):
        if isinstance(item.get(name), dict):
            return str(message_id), kind, tool, item[name]
    return str(message_id), kind, tool, {}


class RelayWorker:
    def __init__(
        self,
        client: RelayCalls,
        door: FrontDoor,
        *,
        wait_s: int = 20,
        samples_dir: Path | None = None,
    ) -> None:
        self._client = client
        self._door = door
        self._wait_s = wait_s
        self._samples_dir = samples_dir
        self._sampled: set[str] = set()
        self._tasks: set[asyncio.Task[None]] = set()

    # --- collecting ----------------------------------------------------------------

    async def poll_once(self) -> bool:
        """One long poll. True if an item arrived; it is handled in the
        background so the next poll can start at once."""
        answer = await self._client.call("endpoint_inbox_next", {"wait_s": self._wait_s})
        item = answer.get("item")
        if not isinstance(item, dict):
            return False
        task = asyncio.create_task(self._handle_safely(item))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def drain(self) -> None:
        """Wait for every item already collected to be answered."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks))

    async def run_forever(self, stop: asyncio.Event | None = None) -> None:
        stop = stop or asyncio.Event()
        await self._connect(stop)
        await asyncio.gather(*(self._poll_until(stop) for _ in range(POLLERS)))
        await self.drain()

    async def _connect(self, stop: asyncio.Event) -> None:
        backoff = FIRST_BACKOFF_S
        while not stop.is_set():
            try:
                await self._client.start()
                log.info("relay connected")
                return
            except McpError as error:
                if error.code == "unauthorized":
                    raise  # a wrong key will not become right by waiting
                log.warning("relay could not connect: %s (retry in %.0fs)", error, backoff)
            except httpx.HTTPError as error:
                log.warning(
                    "relay could not connect: %s (retry in %.0fs)", type(error).__name__, backoff
                )
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_S)

    async def _poll_until(self, stop: asyncio.Event) -> None:
        backoff = FIRST_BACKOFF_S
        while not stop.is_set():
            try:
                await self.poll_once()
                backoff = FIRST_BACKOFF_S
                await asyncio.sleep(0)  # let the handlers run even when polls answer at once
            except (httpx.HTTPError, McpError) as error:
                log.warning("relay poll failed: %s (retry in %.0fs)", type(error).__name__, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF_S)

    # --- answering -----------------------------------------------------------------

    async def _handle_safely(self, item: dict[str, Any]) -> None:
        try:
            await self.handle(item)
        except Exception:  # one bad item must never end the loop
            log.exception("a relay item could not be handled")

    async def handle(self, item: dict[str, Any]) -> None:
        received = time.monotonic()
        try:
            message_id, kind, tool, arguments = read_item(item)
        except Unreadable as error:
            log.error("unreadable relay item: %s", error)
            self._keep_sample("unreadable", item)
            return
        name = _sample_name(kind, tool, arguments)
        if kind == "webhook":
            name = f"webhook-{str(item.get('type') or 'untyped')[:48]}"
        self._keep_sample(name, item)

        # The acknowledgement travels alongside the work, not before it, so it
        # never delays the answer.
        ack = asyncio.create_task(self._acknowledge(message_id))
        reply = self._as_reply(await self._answer(kind, tool, arguments))
        if kind == "call" and tool in ("deliver", "start_session"):
            await self._hold(item, tool)
        try:
            result = await self._client.call("endpoint_reply", {"message_id": message_id, **reply})
        finally:
            await ack
        log.info(
            "relay %s %s -> %s in %.0f ms (delivery %s)",
            kind,
            tool or "",
            result.get("status", "error" if "error" in reply else "replied"),
            (time.monotonic() - received) * 1000,
            item.get("delivery"),
        )

    async def _hold(self, item: dict[str, Any], tool: str) -> None:
        """An event's answer waits for the work the event started, inside the
        time Sim Hours allows, so a reply lands before the clock moves on."""
        limit = getattr(self._door, "hold_s", 0.0)
        if not limit:
            return
        try:
            deadline = datetime.fromisoformat(str(item.get("deadline")))
            limit = min(limit, (deadline - datetime.now(UTC)).total_seconds() - HOLD_MARGIN_S)
        except ValueError:
            limit = min(limit, 30.0)  # no deadline given: stay well inside the default
        if limit <= 0:
            return
        if tool == "start_session":
            await self._door.wait_until_market_read(min(limit, 30.0))
        else:
            await self._door.wait_until_settled(limit)

    async def _answer(self, kind: str, tool: str | None, arguments: dict[str, Any]) -> Outcome:
        if kind == "health":
            return Outcome(output=self._door.describe().as_answer())
        if kind == "probe":
            return Outcome(output={"ok": True})
        if kind == "call":
            return await run_tool(self._door, tool, arguments)
        if kind == "webhook":
            # A notice from the market (a decision, an order's progress). It is
            # received and kept. What it reports is also read from the market
            # itself by the worker, which is the one road that acts on it; an
            # error here would only make the market send the notice again.
            return Outcome(output={"ok": True, "received": True})
        return Outcome(error_code="unknown_kind", error_message=f"unknown kind {kind[:64]!r}")

    @staticmethod
    def _as_reply(outcome: Outcome) -> dict[str, Any]:
        if not outcome.ok:
            return {"error": outcome.error()}
        encoded = json.dumps(outcome.output)
        if len(encoded.encode()) > MAX_REPLY_BYTES or "\\u0000" in encoded:
            return {"error": {"code": "output_invalid", "message": "the answer is too large"}}
        return {"output": outcome.output}

    async def _acknowledge(self, message_id: str) -> None:
        try:
            await self._client.call("endpoint_inbox_ack", {"message_id": message_id})
        except (httpx.HTTPError, McpError) as error:
            # Not acknowledged means offered again, and a repeat is harmless.
            log.warning("relay ack failed for %s: %s", message_id, type(error).__name__)

    # --- samples -------------------------------------------------------------------

    def _keep_sample(self, name: str, item: dict[str, Any]) -> None:
        """Keep the first item of each kind, secrets removed, so the real form
        of what Sim Hours sends is on file to build against."""
        if self._samples_dir is None or name in self._sampled:
            return
        self._sampled.add(name)
        try:
            self._samples_dir.mkdir(parents=True, exist_ok=True)
            path = self._samples_dir / f"{name}.json"
            if not path.exists():
                path.write_text(json.dumps(redact(item), indent=2, default=str))
        except OSError:
            log.warning("could not keep a sample of %s", name)


def _sample_name(kind: str, tool: str | None, arguments: dict[str, Any]) -> str:
    parts = [kind, tool or ""]
    if tool == "deliver":
        parts.append(str(arguments.get("kind", "")))
    name = "-".join(part for part in parts if part)
    return "".join(char if char.isalnum() or char in "-._" else "_" for char in name)[:80]
