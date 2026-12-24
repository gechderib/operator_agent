"""The teams being sold to, the people in them, and where each one stands."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from operator_agent.db.base import REF_LENGTH, Base, Owned, text_enum, timestamp
from operator_agent.domain.enums import ContactState, PipelineState


class Prospect(Owned, Base):
    """A team that might buy. ``external_ref`` is its id in the outside market."""

    __tablename__ = "prospects"
    __table_args__ = (UniqueConstraint("owner_id", "external_ref"),)

    external_ref: Mapped[str] = mapped_column(String(REF_LENGTH))
    name: Mapped[str] = mapped_column(String(200))
    profile: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)


class Person(Owned, Base):
    """One person in a team. ``contact_state`` is the single place that says
    whether this owner may write to them."""

    __tablename__ = "people"
    __table_args__ = (UniqueConstraint("owner_id", "address"),)

    prospect_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("prospects.id", ondelete="CASCADE"), index=True
    )
    external_ref: Mapped[str | None] = mapped_column(String(REF_LENGTH))
    name: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(200), default="")
    address: Mapped[str] = mapped_column(String(320))
    contact_state: Mapped[ContactState] = mapped_column(
        text_enum(ContactState), default=ContactState.OK
    )
    contact_state_reason: Mapped[str | None] = mapped_column(Text)
    contact_state_at: Mapped[datetime | None] = timestamp(nullable=True)
    # When this person last wrote to us. Messages sent after it are unanswered.
    last_heard_at: Mapped[datetime | None] = timestamp(nullable=True)


class PipelineEntry(Owned, Base):
    """Where one prospect stands for one product, and why."""

    __tablename__ = "pipeline"
    __table_args__ = (UniqueConstraint("owner_id", "prospect_id", "product_id"),)

    prospect_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("prospects.id", ondelete="CASCADE"), index=True
    )
    product_id: Mapped[str] = mapped_column(String(64))
    state: Mapped[PipelineState] = mapped_column(
        text_enum(PipelineState), default=PipelineState.NEW, index=True
    )
    reason: Mapped[str] = mapped_column(Text, default="")
    state_changed_at: Mapped[datetime] = timestamp()
    next_action: Mapped[str | None] = mapped_column(String(64))
    next_due_at: Mapped[datetime | None] = timestamp(nullable=True)
