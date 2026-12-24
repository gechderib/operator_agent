"""The five sandbox services. Nothing here leaves the process."""

from __future__ import annotations

from operator_agent.adapters.sandbox._service import SandboxService
from operator_agent.domain.enums import OrderStatus
from operator_agent.domain.shapes import (
    ApprovalRequest,
    CallRequest,
    OrderState,
    OutboundMail,
    PilotOrder,
    PipelineUpdate,
    Receipt,
)
from operator_agent.ports.errors import PortRejected


class SandboxMail(SandboxService):
    name = "mail"

    def __init__(self) -> None:
        super().__init__()
        self.undeliverable: set[str] = set()

    async def send(self, mail: OutboundMail, *, idempotency_key: str) -> Receipt:
        def check() -> None:
            if mail.to in self.undeliverable:
                raise PortRejected("undeliverable", mail.to)

        return self._write("send", idempotency_key, mail, check=check)

    @property
    def sent(self) -> list[OutboundMail]:
        return [call.payload for call in self.calls]


class SandboxPipeline(SandboxService):
    name = "pipeline"

    async def record(self, update: PipelineUpdate, *, idempotency_key: str) -> Receipt:
        return self._write("record", idempotency_key, update)

    @property
    def states(self) -> dict[str, PipelineUpdate]:
        """The latest recorded state of each prospect."""
        return {call.payload.prospect_ref: call.payload for call in self.calls}


class SandboxCalendar(SandboxService):
    name = "calendar"

    async def book_call(self, request: CallRequest, *, idempotency_key: str) -> Receipt:
        def check() -> None:
            taken = {call.payload.starts_at for call in self.calls}
            if request.starts_at in taken:
                raise PortRejected("slot_taken", request.starts_at.isoformat())

        return self._write("book_call", idempotency_key, request, check=check)

    @property
    def bookings(self) -> list[CallRequest]:
        return [call.payload for call in self.calls]


class SandboxApprovals(SandboxService):
    name = "approvals"

    async def request(self, request: ApprovalRequest, *, idempotency_key: str) -> Receipt:
        return self._write("request", idempotency_key, request)

    @property
    def pending(self) -> list[ApprovalRequest]:
        return [call.payload for call in self.calls]


class SandboxDelivery(SandboxService):
    name = "delivery"

    def __init__(self) -> None:
        super().__init__()
        self._status: dict[str, OrderStatus] = {}

    async def submit_order(self, order: PilotOrder, *, idempotency_key: str) -> Receipt:
        return self._write("submit_order", idempotency_key, order)

    def _known(self, order_ref: str) -> bool:
        return any(call.ref == order_ref for call in self.calls)

    async def order_status(self, order_ref: str) -> OrderState:
        if not self._known(order_ref):
            raise PortRejected("unknown_order", order_ref)
        status = self._status.get(order_ref, OrderStatus.PLACED)
        return OrderState(order_ref=order_ref, status=status)

    def set_status(self, order_ref: str, status: OrderStatus) -> None:
        """Test helper: move an order along, as the real channel would over time."""
        if not self._known(order_ref):
            raise KeyError(order_ref)
        self._status[order_ref] = status

    def ref_for(self, idempotency_key: str) -> str | None:
        """The order placed under a key, if any. This is how a caller that lost
        the answer finds out whether its order went through."""
        call = self._by_key.get(idempotency_key)
        return call.ref if call else None

    @property
    def orders(self) -> list[PilotOrder]:
        return [call.payload for call in self.calls]
