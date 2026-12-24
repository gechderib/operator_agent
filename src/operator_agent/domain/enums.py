"""The closed sets of values the system uses. Stored in the database as text."""

from __future__ import annotations

from enum import StrEnum


class Mode(StrEnum):
    """Which set of adapters serves the ports."""

    SANDBOX = "sandbox"
    SIMHOURS = "simhours"


class PipelineState(StrEnum):
    """Where a prospect stands. The last three are exits reachable from any state."""

    NEW = "new"
    RESEARCHED = "researched"
    CONTACTED = "contacted"
    IN_CONVERSATION = "in_conversation"
    CALL_BOOKED = "call_booked"
    PILOT_OFFERED = "pilot_offered"
    PILOT_ORDERED = "pilot_ordered"
    DECLINED = "declined"
    OPTED_OUT = "opted_out"
    WITH_OWNER = "with_owner"


class ContactState(StrEnum):
    """Whether a person may be written to."""

    OK = "ok"
    OPTED_OUT = "opted_out"
    BOUNCED = "bounced"


class MemoryScope(StrEnum):
    PROSPECT = "prospect"  # what a team or person said, asked for, wants
    SYSTEM = "system"  # the system's own work: what was sent, promised, learned
    BUSINESS = "business"  # the offer, prices, rules and the owner's edits


class PolicyTier(StrEnum):
    """The outcome the policy check gives an action before it runs."""

    ACT = "act"
    ACT_AND_TELL = "act_and_tell"
    WAIT_FOR_OWNER = "wait_for_owner"
    NEVER = "never"


class ActionType(StrEnum):
    """Every kind of outward action. Each one leaves only through the outbox."""

    SEND_MAIL = "send_mail"
    BOOK_CALL = "book_call"
    REQUEST_APPROVAL = "request_approval"
    SUBMIT_ORDER = "submit_order"
    UPDATE_PIPELINE = "update_pipeline"
    ASK_PERSON = "ask_person"


class ActionSource(StrEnum):
    AUTOMATED = "automated"  # proposed by an agent or a scheduled job
    MANUAL = "manual"  # written by the owner


class OutboxStatus(StrEnum):
    PROPOSED = "proposed"  # written, not yet through the policy check
    WAITING_OWNER = "waiting_owner"
    READY = "ready"  # allowed to go
    SENDING = "sending"  # recorded before the call to the outside
    SENT = "sent"
    REFUSED = "refused"  # by the policy check or the owner
    HELD = "held"  # stopped by the kill switch
    FAILED = "failed"  # tried the allowed number of times
    CANCELLED = "cancelled"  # no longer wanted (e.g. the person opted out meanwhile)


class TaskStatus(StrEnum):
    QUEUED = "queued"
    CLAIMED = "claimed"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class EventStatus(StrEnum):
    RECEIVED = "received"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REFUSED = "refused"


class OrderStatus(StrEnum):
    PLACING = "placing"  # recorded before the call to the delivery channel
    PLACED = "placed"
    IN_PROGRESS = "in_progress"
    DELIVERED = "delivered"
    FAILED = "failed"


class BookingStatus(StrEnum):
    BOOKING = "booking"  # recorded before the call to the calendar
    BOOKED = "booked"
    CANCELLED = "cancelled"
    FAILED = "failed"


class CommitmentStatus(StrEnum):
    OPEN = "open"
    MET = "met"
    WITHDRAWN = "withdrawn"


class SessionState(StrEnum):
    OPEN = "open"
    STOPPED = "stopped"
    ENDED = "ended"


class PlanScope(StrEnum):
    CAMPAIGN = "campaign"
    PROSPECT = "prospect"


class PlanStatus(StrEnum):
    ACTIVE = "active"
    REPLACED = "replaced"
    CLOSED = "closed"
