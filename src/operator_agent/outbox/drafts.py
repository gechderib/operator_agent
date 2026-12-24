"""What may be put in the outbox: one draft shape per kind of outward action.

A draft is what an agent hands over. Beside the thing to send it carries what
the agent *says* about it (which claims it makes, which discount it offers).
The policy check does not trust those statements alone: it also reads the text.
"""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import Field

from operator_agent.domain.enums import ActionType
from operator_agent.domain.shapes import (
    ApprovalRequest,
    CallRequest,
    OutboundMail,
    PilotOrder,
    PipelineUpdate,
    Shape,
)


class MailDraft(Shape):
    mail: OutboundMail
    # Ids of the product claims the message makes.
    claims: tuple[str, ...] = ()
    discount_pct: int = Field(default=0, ge=0, le=100)


class CallDraft(Shape):
    call: CallRequest


class OrderDraft(Shape):
    order: PilotOrder
    discount_pct: int = Field(default=0, ge=0, le=100)


class ApprovalDraft(Shape):
    request: ApprovalRequest
    # The outbox action the owner is asked about, if the request is for one.
    for_action: uuid.UUID | None = None


class PipelineDraft(Shape):
    update: PipelineUpdate


Draft = MailDraft | CallDraft | OrderDraft | ApprovalDraft | PipelineDraft

DRAFT_FOR: dict[ActionType, type[Shape]] = {
    ActionType.SEND_MAIL: MailDraft,
    ActionType.BOOK_CALL: CallDraft,
    ActionType.SUBMIT_ORDER: OrderDraft,
    ActionType.REQUEST_APPROVAL: ApprovalDraft,
    ActionType.UPDATE_PIPELINE: PipelineDraft,
}
ACTION_FOR: dict[type[Shape], ActionType] = {shape: action for action, shape in DRAFT_FOR.items()}


def read_draft(action_type: ActionType, payload: dict[str, Any]) -> Draft:
    """A stored payload back as its draft. Raises if the payload is not one."""
    shape = DRAFT_FOR.get(action_type)
    if shape is None:
        raise ValueError(f"no draft shape for {action_type.value}")
    return shape.model_validate(payload)  # type: ignore[return-value]
