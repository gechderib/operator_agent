"""What a model call is, whoever answers it."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol

from operator_agent.domain.enums import ModelRoute


class ModelUnavailable(Exception):
    """No answer could be had: the provider is off, down, or out of budget."""


@dataclass(frozen=True)
class Message:
    role: str  # "user" or "assistant"
    content: str


@dataclass(frozen=True)
class ModelCall:
    route: ModelRoute
    system: str
    messages: tuple[Message, ...]
    max_tokens: int = 1_000


@dataclass(frozen=True)
class ModelReply:
    text: str
    model: str
    provider: str
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: Decimal = field(default_factory=lambda: Decimal("0"))


class ModelClient(Protocol):
    """One provider. ``name`` is used in the record and in the settings."""

    name: str

    def available(self) -> bool: ...

    async def complete(self, call: ModelCall, model: str) -> ModelReply: ...
