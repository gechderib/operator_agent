"""The road in: every event the front door saved, turned into what it means.

    reply            the person is found, a stop is recorded first, and the
                     conversation agent gets the reply as a form     (replies.py)
    owner decision   reaches the action that was waiting for it      (decisions.py)
    owner change     a new price or limit counts from the next action (decisions.py)
    call, order      the record is brought up to date                (updates.py)
    tick             work that has come due is queued                (updates.py)

Nothing here writes to the world. What has to leave goes through the outbox.
"""

from operator_agent.intake.payloads import InboundMail
from operator_agent.intake.reader import Intent, PlainReader, Reader, ReplyForm, guarded
from operator_agent.intake.worker import Intake, IntakeReport

__all__ = [
    "InboundMail",
    "Intake",
    "IntakeReport",
    "Intent",
    "PlainReader",
    "Reader",
    "ReplyForm",
    "guarded",
]
