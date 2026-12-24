from __future__ import annotations

from typing import Protocol, runtime_checkable

from operator_agent.domain.shapes import OutboundMail, Receipt


@runtime_checkable
class MailPort(Protocol):
    """Sends a message to a prospect. Replies come back as events, not through this port."""

    async def send(self, mail: OutboundMail, *, idempotency_key: str) -> Receipt:
        """Send one message. A repeat with the same key sends nothing new."""
        ...
