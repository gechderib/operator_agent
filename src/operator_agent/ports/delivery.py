from __future__ import annotations

from typing import Protocol, runtime_checkable

from operator_agent.domain.shapes import OrderState, PilotOrder, Receipt


@runtime_checkable
class DeliveryPort(Protocol):
    """The delivery channel named in a product's registry entry."""

    async def submit_order(self, order: PilotOrder, *, idempotency_key: str) -> Receipt:
        """Place one pilot order. A repeat with the same key places nothing new."""
        ...

    async def order_status(self, order_ref: str) -> OrderState:
        """Read an order's state. Safe to call as often as needed."""
        ...
