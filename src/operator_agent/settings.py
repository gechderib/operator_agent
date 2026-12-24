"""Typed settings, read once from the environment (and a local ``.env`` file).

Only values that change per machine or per run belong here. Business facts
(owners, rules, products, prices, agents) live in the registries, where they
have a schema and a version history.
"""

from __future__ import annotations

from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from operator_agent.domain.enums import Mode


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="OA_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    # Where the agent runs.
    mode: Mode = Mode.SANDBOX
    env: Literal["dev", "test", "prod"] = "dev"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Database.
    database_url: str = "postgresql+psycopg://operator:operator@localhost:5434/operator_agent"
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_echo: bool = False

    # Registries: owners, products and agents as YAML entries.
    registries_dir: Path = Path("registries")

    # Calls to outside services.
    port_timeout_s: float = Field(default=20.0, gt=0, le=110)
    port_max_attempts: int = Field(default=3, ge=1, le=10)

    # Sandbox clock.
    sandbox_start_time: datetime = datetime.fromisoformat("2027-01-04T08:00:00+00:00")

    @field_validator("database_url")
    @classmethod
    def _postgres_with_psycopg(cls, value: str) -> str:
        if not value.startswith("postgresql+psycopg://"):
            raise ValueError("database_url must start with postgresql+psycopg://")
        return value

    @field_validator("sandbox_start_time")
    @classmethod
    def _needs_time_zone(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("sandbox_start_time must carry a time zone, e.g. +00:00")
        return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """The process-wide settings. A missing or wrong value stops the start here."""
    return Settings()
