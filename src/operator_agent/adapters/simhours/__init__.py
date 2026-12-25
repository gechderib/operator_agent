"""Adapters for a Sim Hours market: its services behind our ports, and the
sync that brings its owner, products and prospects into the system."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.adapters.sandbox.clock import SandboxClock
from operator_agent.adapters.simhours.client import WorldClient
from operator_agent.adapters.simhours.ports import (
    SimHoursApprovals,
    SimHoursCalendar,
    SimHoursDelivery,
    SimHoursMail,
    SimHoursPipeline,
)
from operator_agent.adapters.simhours.sync import MarketSync
from operator_agent.ports import World
from operator_agent.settings import Settings


@dataclass(frozen=True)
class SimHours:
    world: World
    market: MarketSync
    client: WorldClient


def build_simhours(settings: Settings, sessions: async_sessionmaker[AsyncSession]) -> SimHours:
    owner = settings.owner_id
    client = WorldClient(sessions, owner_id=owner, timeout_s=settings.port_timeout_s)
    approvals = SimHoursApprovals(client, sessions, owner)
    approvals.ask_beside = True
    world = World(
        # The run's time arrives with each event; the loop moves this clock to it.
        clock=SandboxClock(settings.sandbox_start_time),
        mail=SimHoursMail(client, sessions, owner),
        pipeline=SimHoursPipeline(client, sessions, owner),
        calendar=SimHoursCalendar(client, sessions, owner),
        approvals=approvals,
        delivery=SimHoursDelivery(client, sessions, owner),
    )
    return SimHours(world=world, market=MarketSync(client=client, sessions=sessions, owner_id=owner, ask_beside=True), client=client)


__all__ = ["MarketSync", "SimHours", "WorldClient", "build_simhours"]
