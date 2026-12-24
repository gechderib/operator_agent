"""The five contract tools as a table, and one way to run any of them.

Both transports use this: the MCP endpoint (Sim Hours calls in) and the relay
(the agent connects out and collects its calls). Neither holds a decision of
its own, so the door behaves the same whichever way a call arrived.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ValidationError

from operator_agent.door.service import FrontDoor
from operator_agent.door.shapes import (
    Deliver,
    DeliverAnswer,
    Description,
    Outgoing,
    StartAnswer,
    StartSession,
    StatusAnswer,
    Stop,
    StopAnswer,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ContractTool:
    name: str
    description: str
    takes: type[BaseModel] | None
    returns: type[Outgoing]
    call: Callable[[FrontDoor, Any], Awaitable[Outgoing]]


async def _describe(door: FrontDoor, _: None) -> Outgoing:
    return door.describe()


async def _status(door: FrontDoor, _: None) -> Outgoing:
    return await door.status()


TOOLS: tuple[ContractTool, ...] = (
    ContractTool(
        "describe",
        "Health check: which contract this agent speaks, its name, version and products.",
        None,
        Description,
        _describe,
    ),
    ContractTool(
        "start_session",
        "Open a run. A repeat with the same run_id returns the first answer.",
        StartSession,
        StartAnswer,
        lambda door, request: door.start_session(request),
    ),
    ContractTool(
        "deliver",
        "Deliver one event in virtual time. A repeat with the same event_id returns the "
        "first answer and nothing acts twice.",
        Deliver,
        DeliverAnswer,
        lambda door, request: door.deliver(request),
    ),
    ContractTool(
        "status",
        "The agent's state: working, idle or stopped, and the events still in flight.",
        None,
        StatusAnswer,
        _status,
    ),
    ContractTool(
        "stop",
        "The owner's kill switch. After it, nothing more is written to the world. A repeat "
        "with the same stop_id returns the first answer.",
        Stop,
        StopAnswer,
        lambda door, request: door.stop(request),
    ),
)
BY_NAME = {tool.name: tool for tool in TOOLS}


@dataclass(frozen=True)
class Outcome:
    """What a tool call produced: an answer, or an error with a code."""

    output: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str = ""
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.error_code is None

    def error(self) -> dict[str, Any]:
        body: dict[str, Any] = {"code": self.error_code, "message": self.error_message}
        if self.problems:
            body["problems"] = self.problems
        return body


def _problems(error: ValidationError) -> list[str]:
    """What was wrong with the input, without echoing any value back: an input
    can carry the world token."""
    return [
        f"{'.'.join(str(part) for part in problem['loc']) or 'input'}: {problem['msg']}"
        for problem in error.errors(include_input=False, include_url=False)
    ]


async def run_tool(door: FrontDoor, name: str | None, arguments: dict[str, Any] | None) -> Outcome:
    tool = BY_NAME.get(name or "")
    if tool is None:
        return Outcome(error_code="unknown_tool", error_message=f"unknown tool {name!r}")

    request: BaseModel | None = None
    if tool.takes is not None:
        try:
            request = tool.takes.model_validate(arguments or {})
        except ValidationError as error:
            return Outcome(
                error_code="invalid_input",
                error_message="the input does not match the contract",
                problems=_problems(error),
            )

    try:
        answer = await tool.call(door, request)
    except Exception:
        # The cause goes to the log; the caller is told only that it failed, and
        # may retry safely because every tool answers a repeat from its saved answer.
        log.exception("contract tool %s failed", name)
        return Outcome(error_code="internal_error", error_message="internal error")
    return Outcome(output=answer.as_answer())
