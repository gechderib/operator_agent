"""Chooses the set of adapters for the configured mode."""

from __future__ import annotations

from operator_agent.adapters.sandbox import build_sandbox_world
from operator_agent.domain.enums import Mode
from operator_agent.ports import World
from operator_agent.settings import Settings


def build_world(settings: Settings) -> World:
    if settings.mode is Mode.SANDBOX:
        return build_sandbox_world(start=settings.sandbox_start_time)
    if settings.mode is Mode.SIMHOURS:
        raise NotImplementedError(
            "The Sim Hours adapters are built from a run's own tool list and are not written yet."
        )
    raise ValueError(f"unknown mode: {settings.mode!r}")
