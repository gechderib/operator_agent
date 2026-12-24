"""Shared behaviour of the sandbox services.

Each sandbox service behaves like the real ones are documented to:

* a write with an idempotency key it has seen returns the first result and
  does nothing new;
* it can be told to fail, either before doing the work or *after* doing it
  (the answer is lost), which is the trap a retry without a key falls into.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from operator_agent.domain.shapes import Receipt
from operator_agent.ports.errors import PortRejected, PortUnavailable


@dataclass(frozen=True, slots=True)
class Call:
    """One write the service carried out."""

    operation: str
    idempotency_key: str
    ref: str
    payload: Any


@dataclass(frozen=True, slots=True)
class _Fault:
    committed: bool


class SandboxService:
    """In-memory stand-in for one outside service."""

    name = "service"

    def __init__(self) -> None:
        self.calls: list[Call] = []
        self._by_key: dict[str, Call] = {}
        self._faults: deque[_Fault] = deque()

    def fail_next(self, times: int = 1, *, committed: bool = False) -> None:
        """Make the next ``times`` writes answer "unavailable".

        With ``committed`` the work is done first and only the answer is lost.
        """
        self._faults.extend(_Fault(committed) for _ in range(times))

    def _write(
        self,
        operation: str,
        idempotency_key: str,
        payload: Any,
        *,
        check: Callable[[], None] | None = None,
    ) -> Receipt:
        if not idempotency_key:
            raise PortRejected("missing_idempotency_key")

        seen = self._by_key.get(idempotency_key)
        if seen is not None:
            return Receipt(ref=seen.ref, repeat=True)

        fault = self._faults.popleft() if self._faults else None
        if fault is not None and not fault.committed:
            raise PortUnavailable(f"{self.name} is unavailable")

        if check is not None:
            check()

        call = Call(
            operation=operation,
            idempotency_key=idempotency_key,
            ref=f"{self.name}-{len(self.calls) + 1:05d}",
            payload=payload,
        )
        self.calls.append(call)
        self._by_key[idempotency_key] = call

        if fault is not None:
            raise PortUnavailable(f"{self.name} did the work and lost the answer")
        return Receipt(ref=call.ref)
