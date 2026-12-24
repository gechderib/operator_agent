"""The six interfaces between the core and everything that is not ours.

The core depends only on these. Which implementation stands behind them
(the local sandbox, or the services Sim Hours provides) is a setting.
"""

from __future__ import annotations

from dataclasses import dataclass

from operator_agent.ports.approvals import ApprovalsPort
from operator_agent.ports.calendar import CalendarPort
from operator_agent.ports.clock import ClockPort
from operator_agent.ports.delivery import DeliveryPort
from operator_agent.ports.errors import PortError, PortRejected, PortUnavailable
from operator_agent.ports.mail import MailPort
from operator_agent.ports.pipeline import PipelinePort


@dataclass(frozen=True, slots=True)
class World:
    """One complete set of ports."""

    clock: ClockPort
    mail: MailPort
    pipeline: PipelinePort
    calendar: CalendarPort
    approvals: ApprovalsPort
    delivery: DeliveryPort


__all__ = [
    "ApprovalsPort",
    "CalendarPort",
    "ClockPort",
    "DeliveryPort",
    "MailPort",
    "PipelinePort",
    "PortError",
    "PortRejected",
    "PortUnavailable",
    "World",
]
