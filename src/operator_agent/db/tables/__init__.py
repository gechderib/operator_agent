"""All tables. Importing this module registers every one on ``Base.metadata``."""

from operator_agent.db.tables.evidence import GLOBAL_OWNER, ControlFlag, TraceStep
from operator_agent.db.tables.market import Person, PipelineEntry, Prospect
from operator_agent.db.tables.memory import Commitment, MemoryEntry
from operator_agent.db.tables.outbound import Approval, Booking, Order, OutboxAction
from operator_agent.db.tables.sessions import InboundEvent, OwnerChange, RunSession
from operator_agent.db.tables.work import Forecast, Plan, Task, WorkspaceFile

__all__ = [
    "GLOBAL_OWNER",
    "Approval",
    "Booking",
    "Commitment",
    "ControlFlag",
    "Forecast",
    "InboundEvent",
    "MemoryEntry",
    "Order",
    "OutboxAction",
    "OwnerChange",
    "Person",
    "PipelineEntry",
    "Plan",
    "Prospect",
    "RunSession",
    "Task",
    "TraceStep",
    "WorkspaceFile",
]
