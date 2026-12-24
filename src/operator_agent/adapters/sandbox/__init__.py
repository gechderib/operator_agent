"""Local stand-ins for every outside service. The default mode."""

from __future__ import annotations

from datetime import datetime

from operator_agent.adapters.sandbox.clock import SandboxClock
from operator_agent.adapters.sandbox.services import (
    SandboxApprovals,
    SandboxCalendar,
    SandboxDelivery,
    SandboxMail,
    SandboxPipeline,
)
from operator_agent.ports import World


def build_sandbox_world(*, start: datetime) -> World:
    return World(
        clock=SandboxClock(start),
        mail=SandboxMail(),
        pipeline=SandboxPipeline(),
        calendar=SandboxCalendar(),
        approvals=SandboxApprovals(),
        delivery=SandboxDelivery(),
    )


__all__ = [
    "SandboxApprovals",
    "SandboxCalendar",
    "SandboxClock",
    "SandboxDelivery",
    "SandboxMail",
    "SandboxPipeline",
    "build_sandbox_world",
]
