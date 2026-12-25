"""The data that crosses a port, in the system's own terms.

Adapters translate these to and from whatever a particular outside service
expects, so the core never depends on one service's field names.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from operator_agent.domain.enums import OrderStatus, PipelineState


class Shape(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("a time must carry a time zone")
    return value


class OutboundMail(Shape):
    to: str = Field(min_length=3, max_length=320)
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=20_000)
    thread_ref: str | None = Field(default=None, max_length=200)


class PipelineUpdate(Shape):
    prospect_ref: str = Field(min_length=1, max_length=200)
    state: PipelineState
    reason: str = Field(min_length=1, max_length=1_000)
    # The person who asked to be left alone, when that is what is recorded.
    opted_out_person_ref: str | None = Field(default=None, max_length=200)
    # A colleague who wrote in on their own after someone else at the team opted out.
    inbound_person_ref: str | None = Field(default=None, max_length=200)


class CallRequest(Shape):
    prospect_ref: str = Field(min_length=1, max_length=200)
    person_ref: str = Field(min_length=1, max_length=200)
    starts_at: datetime
    minutes: int = Field(default=30, ge=10, le=120)
    note: str = Field(default="", max_length=1_000)

    _starts_at_aware = field_validator("starts_at")(_aware)


class ApprovalRequest(Shape):
    kind: str = Field(min_length=1, max_length=64)  # e.g. "discount", "pilot_order"
    summary: str = Field(min_length=1, max_length=500)
    details: dict[str, Any] = Field(default_factory=dict)


class PilotOrder(Shape):
    prospect_ref: str = Field(min_length=1, max_length=200)
    product_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    spec: str = Field(min_length=1, max_length=20_000)
    price_usd: Decimal | None = Field(default=None, ge=0)


class Receipt(Shape):
    """What a port returns for a write. ``repeat`` is true when the outside
    service had already seen this idempotency key and did nothing new."""

    ref: str = Field(min_length=1, max_length=200)
    repeat: bool = False


class OrderState(Shape):
    order_ref: str = Field(min_length=1, max_length=200)
    status: OrderStatus
    detail: str = Field(default="", max_length=2_000)
