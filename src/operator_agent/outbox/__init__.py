"""The road out: the one path anything takes to leave the system.

    propose      an agent writes a draft into the outbox          (propose.py)
    review       the policy check decides what may happen to it   (policy.py, review.py)
    approve      the owner decides what was held for them         (approvals.py)
    dispatch     plain code carries out what is allowed, once     (dispatcher.py)

The kill switch (control.py) is read at every step that could write outward.
"""

from operator_agent.outbox.dispatcher import Dispatcher, Report
from operator_agent.outbox.drafts import (
    ApprovalDraft,
    CallDraft,
    MailDraft,
    OrderDraft,
    PipelineDraft,
)
from operator_agent.outbox.policy import Facts, Recipient, Verdict, check
from operator_agent.outbox.propose import Proposed, propose
from operator_agent.outbox.review import review_pending

__all__ = [
    "ApprovalDraft",
    "CallDraft",
    "Dispatcher",
    "Facts",
    "MailDraft",
    "OrderDraft",
    "PipelineDraft",
    "Proposed",
    "Recipient",
    "Report",
    "Verdict",
    "check",
    "propose",
    "review_pending",
]
