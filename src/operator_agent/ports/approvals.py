from __future__ import annotations

from typing import Protocol, runtime_checkable

from operator_agent.domain.shapes import ApprovalRequest, Receipt


@runtime_checkable
class ApprovalsPort(Protocol):
    """Asks the owner to decide. The decision comes back later as an event."""

    async def request(self, request: ApprovalRequest, *, idempotency_key: str) -> Receipt:
        """Put one request in the owner's queue."""
        ...
