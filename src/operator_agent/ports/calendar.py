from __future__ import annotations

from typing import Protocol, runtime_checkable

from operator_agent.domain.shapes import CallRequest, Receipt


@runtime_checkable
class CalendarPort(Protocol):
    """Books a call between the owner and a prospect."""

    async def book_call(self, request: CallRequest, *, idempotency_key: str) -> Receipt:
        """Book one call. A repeat with the same key books nothing new."""
        ...
