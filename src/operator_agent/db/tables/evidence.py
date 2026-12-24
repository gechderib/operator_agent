"""The record of every step, and the owner's pause."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, Integer, Numeric, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from operator_agent.db.base import OWNER_ID_LENGTH, REF_LENGTH, Base, Owned, text_enum, timestamp
from operator_agent.domain.enums import Mode


class TraceStep(Owned, Base):
    """One step: what triggered it, which agent ran, what entered its context,
    which model at what cost, what it did, and why."""

    __tablename__ = "traces"

    run_id: Mapped[str | None] = mapped_column(String(REF_LENGTH), index=True)
    task_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    step: Mapped[str] = mapped_column(String(64), index=True)
    trigger: Mapped[str] = mapped_column(String(REF_LENGTH))
    agent: Mapped[str | None] = mapped_column(String(64), index=True)
    agent_version: Mapped[str | None] = mapped_column(String(32))
    # Each part that entered the context, with its source and size.
    context: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    model: Mapped[str | None] = mapped_column(String(100))
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), default=Decimal("0"))
    action: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    reason: Mapped[str] = mapped_column(Text, default="")
    mode: Mapped[Mode] = mapped_column(text_enum(Mode))
    virtual_at: Mapped[datetime] = timestamp()


GLOBAL_OWNER = "*"


class ControlFlag(Base):
    """The kill switch. One row per owner, and one for the whole system (``*``).

    Read before every action. ``stop_answer`` keeps what was answered to a stop
    request, so a repeat with the same stop id gets the same answer.
    """

    __tablename__ = "control_flags"

    owner_id: Mapped[str] = mapped_column(String(OWNER_ID_LENGTH), primary_key=True)
    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[str] = mapped_column(Text, default="")
    stop_id: Mapped[str | None] = mapped_column(String(REF_LENGTH))
    stop_answer: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    changed_at: Mapped[datetime] = timestamp()
