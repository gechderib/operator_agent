"""A run opened through the front door, and the events delivered into it."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from operator_agent.db.base import REF_LENGTH, Base, Owned, text_enum, timestamp
from operator_agent.domain.enums import EventStatus, SessionState


class RunSession(Owned, Base):
    """One run. ``start_answer`` is what was answered the first time, so a
    repeated start with the same run id gets the same answer and does nothing new."""

    __tablename__ = "run_sessions"

    run_id: Mapped[str] = mapped_column(String(REF_LENGTH), unique=True)
    client_name: Mapped[str] = mapped_column(String(200))
    brief: Mapped[dict[str, Any]] = mapped_column(JSONB)
    goal_text: Mapped[str] = mapped_column(Text)
    goal_measure: Mapped[str] = mapped_column(Text)
    world_url: Mapped[str | None] = mapped_column(Text)
    # A secret. Never logged, never traced, never placed in an agent's context.
    world_token: Mapped[str | None] = mapped_column(Text)
    token_expires_at: Mapped[datetime | None] = timestamp(nullable=True)
    virtual_started_at: Mapped[datetime] = timestamp()
    deadline_at: Mapped[datetime | None] = timestamp(nullable=True)
    owner_brief_id: Mapped[str | None] = mapped_column(String(REF_LENGTH))
    products: Mapped[list[Any] | None] = mapped_column(JSONB)
    # The latest virtual time any call carried. It never moves backwards.
    virtual_now: Mapped[datetime] = timestamp()
    state: Mapped[SessionState] = mapped_column(text_enum(SessionState), default=SessionState.OPEN)
    start_answer: Mapped[dict[str, Any]] = mapped_column(JSONB)
    # The stop that closed the run, and what was answered to it, so a repeat
    # with the same stop id gets the same answer.
    stop_id: Mapped[str | None] = mapped_column(String(REF_LENGTH), unique=True)
    stop_reason: Mapped[str | None] = mapped_column(Text)
    stop_answer: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    stopped_at: Mapped[datetime | None] = timestamp(nullable=True)


class InboundEvent(Owned, Base):
    """One event delivered into a run. Saved before anything acts on it.

    The pair (run, event id) is unique, and ``answer`` keeps what was answered,
    so a repeated delivery returns the first answer and never acts twice.
    """

    __tablename__ = "inbound_events"
    __table_args__ = (UniqueConstraint("run_id", "event_id"),)

    run_id: Mapped[str] = mapped_column(String(REF_LENGTH), index=True)
    event_id: Mapped[str] = mapped_column(String(REF_LENGTH))
    kind: Mapped[str] = mapped_column(String(64), index=True)
    virtual_at: Mapped[datetime] = timestamp()
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[EventStatus] = mapped_column(
        text_enum(EventStatus), default=EventStatus.RECEIVED, index=True
    )
    answer: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # What intake did with the event. Never the text a prospect wrote.
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)


class OwnerChange(Owned, Base):
    """A change the owner made while a run was going: a price, a limit, a rule.

    The registry files are what the owner set before the run. These rows are
    laid over them, oldest first, whenever the policy check reads a price or a
    limit, so a change takes effect on the next action. ``source`` names the
    event that carried it, and makes a repeated event change nothing twice.
    """

    __tablename__ = "owner_changes"
    __table_args__ = (UniqueConstraint("owner_id", "source"),)

    kind: Mapped[str] = mapped_column(String(64), index=True)
    product_id: Mapped[str | None] = mapped_column(String(64))
    value: Mapped[dict[str, Any]] = mapped_column(JSONB)
    note: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(REF_LENGTH))
    effective_at: Mapped[datetime] = timestamp()
