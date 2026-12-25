"""Adapters for a Sim Hours market: its services behind our ports, and the
sync that brings its owner, products and prospects into the system."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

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


# A question to a person takes the market most of a minute, and it answers
# nothing else meanwhile. A call that lands behind one must wait, not fail.
PATIENCE_S = 75.0


def market_timeout_s(settings: Settings) -> float:
    return max(settings.port_timeout_s, PATIENCE_S)


_BEFORE_ANY_RUN = datetime(2000, 1, 1, tzinfo=UTC)


def build_simhours(settings: Settings, sessions: async_sessionmaker[AsyncSession]) -> SimHours:
    owner = settings.owner_id
    client = WorldClient(sessions, owner_id=owner, timeout_s=market_timeout_s(settings))
    approvals = SimHoursApprovals(client, sessions, owner)
    approvals.ask_beside = True
    world = World(
        # The run's time arrives with each event; the loop moves this clock to it.
        # It starts long before any run, so it follows the market's time from the
        # first event: a later start would hold it still until the market caught up.
        clock=SandboxClock(_BEFORE_ANY_RUN),
        mail=SimHoursMail(client, sessions, owner),
        pipeline=SimHoursPipeline(client, sessions, owner),
        calendar=SimHoursCalendar(client, sessions, owner),
        approvals=approvals,
        delivery=SimHoursDelivery(client, sessions, owner),
    )
    return SimHours(world=world, market=MarketSync(
            client=client,
            sessions=sessions,
            owner_id=owner,
            ask_beside=True,
            keep_dir=Path(settings.world_tools_dir) if settings.world_tools_dir else None,
            brand_post=settings.brand_post,
        ), client=client)


__all__ = ["MarketSync", "SimHours", "WorldClient", "build_simhours", "market_timeout_s"]
