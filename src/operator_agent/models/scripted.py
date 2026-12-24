"""A model that answers from a script. Used by the tests and the simulator,
so the whole system can be run without one paid call."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from decimal import Decimal

from operator_agent.models.base import ModelCall, ModelReply, ModelUnavailable

Answer = str | Callable[[ModelCall], str]


class ScriptedModel:
    name = "scripted"

    def __init__(self, answers: Iterable[Answer] = (), *, default: Answer | None = None) -> None:
        self._answers = list(answers)
        self._default = default
        self.calls: list[ModelCall] = []

    def available(self) -> bool:
        return True

    async def complete(self, call: ModelCall, model: str) -> ModelReply:
        self.calls.append(call)
        if self._answers:
            answer = self._answers.pop(0)
        elif self._default is not None:
            answer = self._default
        else:
            raise ModelUnavailable("the script has no more answers")
        text = answer(call) if callable(answer) else answer
        return ModelReply(
            text=text,
            model=model,
            provider=self.name,
            tokens_in=sum(len(m.content) for m in call.messages) // 4 + len(call.system) // 4,
            tokens_out=len(text) // 4,
            cost_usd=Decimal("0.001"),
        )
