"""Everything that leaves the system, recorded before it leaves."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from operator_agent.db.base import REF_LENGTH, Base, Owned, text_enum, timestamp
from operator_agent.domain.enums import (
    ActionSource,
    ActionType,
    ApprovalStatus,
    BookingStatus,
    OrderStatus,
    OutboxStatus,
    PolicyTier,
)


class OutboxAction(Owned, Base):
    """One outward action: a message, a call booking, an approval request, an order.

    An agent can only write a row here. The policy check stamps a tier on it,
    and only the dispatcher carries it out. ``meaning_key`` is built from who,
    what and which step, so a second attempt at the same action is refused by
    the database and recognised by the outside service.
    """

    __tablename__ = "outbox"
    __table_args__ = (UniqueConstraint("owner_id", "meaning_key"),)

    action_type: Mapped[ActionType] = mapped_column(text_enum(ActionType), index=True)
    meaning_key: Mapped[str] = mapped_column(String(REF_LENGTH))
    prospect_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("prospects.id", ondelete="CASCADE"), index=True
    )
    person_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("people.id", ondelete="CASCADE"), index=True
    )
    product_id: Mapped[str | None] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    source: Mapped[ActionSource] = mapped_column(
        text_enum(ActionSource), default=ActionSource.AUTOMATED
    )
    created_by: Mapped[str] = mapped_column(String(64))  # agent id, job name or "owner"
    task_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tasks.id", ondelete="SET NULL"))
    # Which versions of the owner and product entries the action was written from.
    registry_versions: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)

    policy_tier: Mapped[PolicyTier | None] = mapped_column(text_enum(PolicyTier))
    policy_reason: Mapped[str | None] = mapped_column(Text)
    status: Mapped[OutboxStatus] = mapped_column(
        text_enum(OutboxStatus), default=OutboxStatus.PROPOSED, index=True
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    external_ref: Mapped[str | None] = mapped_column(String(REF_LENGTH))
    proposed_at: Mapped[datetime] = timestamp()
    # Allowed, but not before this virtual time (the gap between follow-ups).
    not_before: Mapped[datetime | None] = timestamp(nullable=True)
    done_at: Mapped[datetime | None] = timestamp(nullable=True)


class Approval(Owned, Base):
    """An action waiting for the owner, with the reason, and what they decided."""

    __tablename__ = "approvals"

    action_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("outbox.id", ondelete="CASCADE"), unique=True
    )
    kind: Mapped[str] = mapped_column(String(64))
    summary: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    external_ref: Mapped[str | None] = mapped_column(String(REF_LENGTH), index=True)
    status: Mapped[ApprovalStatus] = mapped_column(
        text_enum(ApprovalStatus), default=ApprovalStatus.PENDING, index=True
    )
    # If the owner changed the action before approving it, the change is kept
    # here and becomes a lesson for later work.
    owner_edit: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    requested_at: Mapped[datetime] = timestamp()
    decided_at: Mapped[datetime | None] = timestamp(nullable=True)


class Order(Owned, Base):
    """A pilot order. ``placing`` is written before the call to the delivery
    channel, so a restart reads the order's state instead of ordering again."""

    __tablename__ = "orders"
    __table_args__ = (UniqueConstraint("owner_id", "order_key"),)

    prospect_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("prospects.id", ondelete="CASCADE"), index=True
    )
    product_id: Mapped[str] = mapped_column(String(64))
    action_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("outbox.id", ondelete="SET NULL")
    )
    order_key: Mapped[str] = mapped_column(String(REF_LENGTH))
    external_ref: Mapped[str | None] = mapped_column(String(REF_LENGTH), index=True)
    status: Mapped[OrderStatus] = mapped_column(
        text_enum(OrderStatus), default=OrderStatus.PLACING, index=True
    )
    detail: Mapped[str] = mapped_column(Text, default="")
    placed_at: Mapped[datetime | None] = timestamp(nullable=True)
    status_at: Mapped[datetime] = timestamp()


class Booking(Owned, Base):
    """A call between the owner and a prospect."""

    __tablename__ = "bookings"
    __table_args__ = (UniqueConstraint("owner_id", "booking_key"),)

    prospect_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("prospects.id", ondelete="CASCADE"), index=True
    )
    person_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("people.id", ondelete="SET NULL")
    )
    action_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("outbox.id", ondelete="SET NULL")
    )
    booking_key: Mapped[str] = mapped_column(String(REF_LENGTH))
    external_ref: Mapped[str | None] = mapped_column(String(REF_LENGTH), index=True)
    starts_at: Mapped[datetime] = timestamp()
    status: Mapped[BookingStatus] = mapped_column(
        text_enum(BookingStatus), default=BookingStatus.BOOKING, index=True
    )
    status_at: Mapped[datetime] = timestamp()
