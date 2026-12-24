"""Plans, forecasts and the queue of tasks for the agents."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from operator_agent.db.base import REF_LENGTH, Base, Owned, text_enum, timestamp
from operator_agent.domain.enums import PlanScope, PlanStatus, TaskStatus


class Plan(Owned, Base):
    """What the lead agent decided to do: for the whole campaign, or for one
    prospect. Written down because every run starts with an empty context."""

    __tablename__ = "plans"

    scope: Mapped[PlanScope] = mapped_column(text_enum(PlanScope), index=True)
    prospect_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("prospects.id", ondelete="CASCADE"), index=True
    )
    product_id: Mapped[str] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(Integer, default=1)
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    rationale: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[PlanStatus] = mapped_column(
        text_enum(PlanStatus), default=PlanStatus.ACTIVE, index=True
    )
    made_at: Mapped[datetime] = timestamp()


class Forecast(Owned, Base):
    """What was expected before a plan ran, and how it turned out."""

    __tablename__ = "forecasts"

    plan_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("plans.id", ondelete="SET NULL"), index=True
    )
    subject: Mapped[str] = mapped_column(String(200))
    expected: Mapped[dict[str, Any]] = mapped_column(JSONB)
    actual: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    score: Mapped[float | None] = mapped_column(Float)
    made_at: Mapped[datetime] = timestamp()
    due_at: Mapped[datetime] = timestamp()
    scored_at: Mapped[datetime | None] = timestamp(nullable=True)


class Task(Owned, Base):
    """One piece of work for one agent. ``dedupe_key`` stops the same work
    being queued twice by two triggers."""

    __tablename__ = "tasks"
    __table_args__ = (UniqueConstraint("owner_id", "dedupe_key"),)

    kind: Mapped[str] = mapped_column(String(64), index=True)
    agent: Mapped[str] = mapped_column(String(64), index=True)
    prospect_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("prospects.id", ondelete="CASCADE"), index=True
    )
    person_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("people.id", ondelete="CASCADE"))
    trigger: Mapped[str] = mapped_column(String(REF_LENGTH))
    dedupe_key: Mapped[str] = mapped_column(String(REF_LENGTH))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    status: Mapped[TaskStatus] = mapped_column(
        text_enum(TaskStatus), default=TaskStatus.QUEUED, index=True
    )
    due_at: Mapped[datetime] = timestamp()
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    claimed_by: Mapped[str | None] = mapped_column(String(64))
    claimed_at: Mapped[datetime | None] = timestamp(nullable=True)
    finished_at: Mapped[datetime | None] = timestamp(nullable=True)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)


class WorkspaceFile(Owned, Base):
    """A working file an agent wrote: research notes on a team, a draft plan.

    The agents' file system. A file belongs to one owner, has a path, and is
    replaced whole when written again. It holds an agent's own words, never
    the raw text of a reply or an outside page.
    """

    __tablename__ = "workspace_files"
    __table_args__ = (UniqueConstraint("owner_id", "path"),)

    path: Mapped[str] = mapped_column(String(300))
    content: Mapped[str] = mapped_column(Text)
    written_by: Mapped[str] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = timestamp()
