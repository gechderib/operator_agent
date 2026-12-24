"""The operator contract, version 1: what each of the five tools takes and returns.

What comes in is read leniently: a field the contract adds later is kept and
ignored, never a reason to fail. What goes out is strict: an answer that does
not match the contract cannot be built.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

CONTRACT = "operator"
CONTRACT_VERSION = "1"

# The event kinds the Week 3 contract names. Any other kind is saved and ignored.
KNOWN_KINDS = frozenset(
    {
        "tick",
        "mail.received",
        "approval.decided",
        "owner.changed",
        "call.updated",
        "delivery.updated",
    }
)

SUMMARY_LIMIT = 2000


class Incoming(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)


class Outgoing(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    def as_answer(self) -> dict[str, Any]:
        """The JSON sent back, and the form kept in the database."""
        return self.model_dump(mode="json", exclude_none=True)


# --- describe -------------------------------------------------------------------


class Description(Outgoing):
    contract: Literal["operator"] = CONTRACT
    contract_version: Literal["1"] = CONTRACT_VERSION
    name: str
    version: str
    repo_url: str | None = None
    models: list[str] | None = None
    products: list[str] | None = None
    capabilities: list[str] | None = None


# --- start_session ----------------------------------------------------------------


class Goal(Incoming):
    text: str
    measure: str


class WorldAccess(Incoming):
    """Where the run's world is and how to reach it. Every part may be absent:
    Sim Hours' contract check opens a session with no token at all."""

    mcp_url: str | None = None
    # A secret. Kept out of every log, trace and agent context.
    operator_token: str | None = Field(default=None, repr=False)
    expires_at: AwareDatetime | None = None


class StartSession(Incoming):
    run_id: str = Field(min_length=1, max_length=200)
    client_name: str = Field(max_length=200)
    # Free text or a structure: the contract does not fix its form.
    brief: Any
    goal: Goal
    world: WorldAccess = Field(default_factory=WorldAccess)
    virtual_now: AwareDatetime
    owner_brief_id: str | None = Field(default=None, max_length=200)
    products: list[Any] | None = None
    deadline_at: AwareDatetime | None = None


class StartAnswer(Outgoing):
    accepted: bool
    message: str | None = None


# --- deliver ----------------------------------------------------------------------


class Deliver(Incoming):
    event_id: str = Field(min_length=1, max_length=200)
    kind: str = Field(min_length=1, max_length=64)
    virtual_now: AwareDatetime
    payload: dict[str, Any] = Field(default_factory=dict)


DeliverStatus = Literal["handled", "deferred", "ignored", "accepted"]


class DeliverAnswer(Outgoing):
    event_id: str
    status: DeliverStatus
    ack: str | None = None
    summary: str | None = Field(default=None, max_length=SUMMARY_LIMIT)
    usage: dict[str, Any] | None = None


# --- status -----------------------------------------------------------------------


class StatusAnswer(Outgoing):
    state: Literal["working", "idle", "stopped", "restarting"]
    in_flight: list[str] | None = None
    memory_version: str | None = None


# --- stop -------------------------------------------------------------------------


class Stop(Incoming):
    stop_id: str = Field(min_length=1, max_length=200)
    reason: str = ""
    virtual_now: AwareDatetime


class StopAnswer(Outgoing):
    stopped: bool
    open_actions: int | None = Field(default=None, ge=0)


def later(a: datetime, b: datetime) -> datetime:
    return a if a >= b else b
