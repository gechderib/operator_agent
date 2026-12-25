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


# --- Registry vocabulary ------------------------------------------------------


class ProductStatus(StrEnum):
    DRAFT = "draft"
    LIVE = "live"
    PAUSED = "paused"
    RETIRED = "retired"


class ClaimStatus(StrEnum):
    """Only a ``verified`` claim may be sent to a prospect."""

    VERIFIED = "verified"
    STALE = "stale"  # its evidence changed since it was measured
    UNMEASURED = "unmeasured"


class RuleScope(StrEnum):
    BUSINESS = "business"
    PRODUCT = "product"
    AGENT = "agent"


class RuleEnforcement(StrEnum):
    """Where a rule is held. ``code`` and ``policy`` cannot be argued with;
    ``instruction`` relies on a model following what it is told."""

    CODE = "code"
    POLICY = "policy"
    INSTRUCTION = "instruction"


class DeliveryChannel(StrEnum):
    FACTORY_CONTRACT_V1 = "factory_contract_v1"  # submit_order / order_status
    OWNER = "owner"  # the owner delivers by hand


class ModelRoute(StrEnum):
    EASY = "easy"
    MEDIUM = "medium"
    HARD = "hard"
    REVIEW = "review"


class ToolName(StrEnum):
    """Every tool an agent can be given. A tool not listed in an agent's
    registry entry does not exist for that agent."""

    READ_PIPELINE = "read_pipeline"
    READ_MEMORY = "read_memory"
    READ_PRODUCT = "read_product"
    READ_SOURCE = "read_source"
    READ_ORDER_STATUS = "read_order_status"
    WRITE_MEMORY = "write_memory"
    WRITE_PLAN = "write_plan"
    WRITE_FORECAST = "write_forecast"
    CREATE_TASK = "create_task"
    CREATE_TASKS = "create_tasks"
    HAND_TO_OWNER = "hand_to_owner"
    PROPOSE_MAIL = "propose_mail"
    PROPOSE_CALL = "propose_call"
    PROPOSE_ORDER = "propose_order"
    REQUEST_APPROVAL = "request_approval"
    ASK_OWNER = "ask_owner"
    # The agents' own working files: notes and findings that outlive one run.
    READ_FILE = "read_file"
    WRITE_FILE = "write_file"
    LIST_FILES = "list_files"


class ContextSource(StrEnum):
    """Everything that may enter an agent's context. The raw text of a
    prospect's reply is not in this list, so no agent can be given it."""

    OWNER_RULES = "owner_rules"
    ROLE = "role"
    PRODUCT_ENTRY = "product_entry"
    PRODUCT_FIT = "product_fit"  # who a product is for and the signs of a fit; no price
    GOAL_PROGRESS = "goal_progress"
    PIPELINE_SUMMARY = "pipeline_summary"
    PLAN = "plan"
    FORECASTS = "forecasts"
    OPEN_COMMITMENTS = "open_commitments"
    PROSPECT_PROFILE = "prospect_profile"
    PROSPECT_MEMORY = "prospect_memory"
    SYSTEM_MEMORY = "system_memory"
    BUSINESS_MEMORY = "business_memory"
    SENT_HISTORY = "sent_history"
    REPLY_FORM = "reply_form"
    RESEARCH_SOURCE = "research_source"
    APPROVED_ORDER = "approved_order"
    ORDER_STATUS = "order_status"
    TASK = "task"


# Task kinds a person or the owner is waiting on. They run before planning and
# research, and an event's answer is held until they are done.
URGENT_TASKS = ("reply", "rebook_call", "prepare_order", "approval_decided", "owner_changed")
