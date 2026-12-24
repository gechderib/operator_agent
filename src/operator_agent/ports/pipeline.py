from __future__ import annotations

from typing import Protocol, runtime_checkable

from operator_agent.domain.shapes import PipelineUpdate, Receipt


@runtime_checkable
class PipelinePort(Protocol):
    """The outside record of where each prospect stands (the market's own pipeline)."""

    async def record(self, update: PipelineUpdate, *, idempotency_key: str) -> Receipt:
        """Record a prospect's state and the reason for it."""
        ...
