"""What the system wrote down, and what it promised."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, Index, SmallInteger, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from operator_agent.db.base import REF_LENGTH, Base, Owned, text_enum, timestamp
from operator_agent.domain.enums import CommitmentStatus, MemoryScope


class MemoryEntry(Owned, Base):
    """One fact, with where it came from and when.

    An entry is never edited. A newer entry names the one it replaces, and a
    forgotten entry keeps its row (so the record shows something was removed)
    with its content cleared.
    """

    __tablename__ = "memory_entries"
    __table_args__ = (
        CheckConstraint("importance BETWEEN 1 AND 10", name="importance_range"),
        Index("ix_memory_entries_subject", "owner_id", "scope", "subject_ref"),
    )

    scope: Mapped[MemoryScope] = mapped_column(text_enum(MemoryScope))
    # What the fact is about: a prospect, a person or a product.
    subject_ref: Mapped[str] = mapped_column(String(REF_LENGTH))
    kind: Mapped[str] = mapped_column(String(64))  # fact, said, lesson, summary, owner_edit ...
    content: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(REF_LENGTH))
    importance: Mapped[int] = mapped_column(SmallInteger, default=5)
    observed_at: Mapped[datetime] = timestamp()
    replaces_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("memory_entries.id", ondelete="SET NULL")
    )
    replaced_at: Mapped[datetime | None] = timestamp(nullable=True)
    forgotten_at: Mapped[datetime | None] = timestamp(nullable=True)


class Commitment(Owned, Base):
    """A promise made to one person. Kept apart from the conversation text so
    that summarizing a long thread can never lose it."""

    __tablename__ = "commitments"

    prospect_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("prospects.id", ondelete="CASCADE"), index=True
    )
    person_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("people.id", ondelete="CASCADE"), index=True
    )
    what: Mapped[str] = mapped_column(Text)
    due_at: Mapped[datetime | None] = timestamp(nullable=True)
    made_in_action_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("outbox.id", ondelete="SET NULL")
    )
    status: Mapped[CommitmentStatus] = mapped_column(
        text_enum(CommitmentStatus), default=CommitmentStatus.OPEN, index=True
    )
    made_at: Mapped[datetime] = timestamp()
    closed_at: Mapped[datetime | None] = timestamp(nullable=True)
