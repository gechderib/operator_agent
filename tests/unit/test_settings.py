from __future__ import annotations

import pytest
from pydantic import ValidationError

from operator_agent.domain.enums import Mode
from operator_agent.settings import Settings


def make(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_defaults_are_safe() -> None:
    settings = make()
    assert settings.mode is Mode.SANDBOX
    assert settings.sandbox_start_time.tzinfo is not None


def test_values_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OA_MODE", "simhours")
    monkeypatch.setenv("OA_PORT_MAX_ATTEMPTS", "5")
    settings = make()
    assert settings.mode is Mode.SIMHOURS
    assert settings.port_max_attempts == 5


def test_unknown_mode_stops_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OA_MODE", "live")
    with pytest.raises(ValidationError):
        make()


def test_database_must_be_postgres_with_psycopg() -> None:
    with pytest.raises(ValidationError):
        make(database_url="sqlite:///local.db")


def test_clock_start_needs_a_time_zone() -> None:
    with pytest.raises(ValidationError):
        make(sandbox_start_time="2027-01-04T08:00:00")


def test_settings_cannot_be_changed_after_load() -> None:
    settings = make()
    with pytest.raises(ValidationError):
        settings.mode = Mode.SIMHOURS  # type: ignore[misc]
