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

from pydantic import Field, SecretStr, field_validator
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
    # In simhours mode: act in the market (true), or only listen and record (false).
    simhours_acts: bool = True
    # The longest an event's answer is held while the work it started finishes,
    # so the work lands before the market's clock moves on. 0 answers at once.
    deliver_hold_s: float = Field(default=85, ge=0, le=110)
    env: Literal["dev", "test", "prod"] = "dev"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Database.
    database_url: str = "postgresql+psycopg://operator:operator@localhost:5434/operator_agent"
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_echo: bool = False

    # Registries: owners, products and agents as YAML entries.
    registries_dir: Path = Path("registries")

    # The front door: the operator contract's five tools, served over MCP.
    # The owner a run is opened for when the caller names none.
    owner_id: str = "harness-studio"
    http_host: str = "127.0.0.1"
    http_port: int = Field(default=8090, ge=1, le=65535)
    # Host names the door answers to besides this machine, comma separated
    # (the public name of a tunnel or proxy). Empty means this machine only.
    public_hosts: str = ""
    # How calls reach the door.
    #   relay : this machine connects out to Sim Hours and collects its calls
    #   http  : the caller connects in, to /mcp on this machine (local use and tests)
    transport: Literal["http", "relay"] = "relay"
    # Relay only: the address and key shown when the endpoint was registered.
    relay_url: str = ""
    relay_key: SecretStr | None = None
    # Where the first item of each kind is kept, secrets removed. Empty: nowhere.
    relay_samples_dir: str = "records/relay_samples"
    # When a run opens, the tools its world offers are listed once and written
    # here (names and argument shapes, never the token). Empty: not listed.
    world_tools_dir: str = "records/world_tools"
    # An experiment for market runs, off by default: one announcement of the
    # product on the market's cheapest brand channel when a run opens.
    brand_post: bool = False
    # The whsec_ secret Sim Hours shows once for an HTTPS endpoint. When set,
    # every request must carry a valid signature. Leave empty for the relay.
    webhook_secret: SecretStr | None = None
    repo_url: str = ""

    # The loop behind the door: intake, the policy check and the dispatcher.
    # Off: the door only saves what arrives (useful when another process works).
    worker_enabled: bool = True
    worker_interval_s: float = Field(default=2.0, gt=0, le=60)

    # Model calls. Off by default: nothing is spent until this is turned on.
    models_enabled: bool = False
    # Providers in the order they are tried: claude_cli, openrouter.
    model_providers: str = "claude_cli,openrouter"
    # Which Claude model serves each route an agent entry can name.
    model_easy: str = "haiku"
    model_medium: str = "sonnet"
    model_hard: str = "sonnet"
    model_review: str = "haiku"
    claude_cli: str = "claude"
    model_timeout_s: float = Field(default=120.0, gt=0, le=600)
    model_concurrency: int = Field(default=2, ge=1, le=8)
    openrouter_api_key: SecretStr | None = None
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_model: str = "anthropic/claude-haiku-4.5"
    # A second model reads each draft message for what patterns cannot see.
    reviewer_enabled: bool = True

    # The agents' task queue.
    tasks_per_round: int = Field(default=4, ge=1, le=20)
    task_max_attempts: int = Field(default=2, ge=1, le=5)
    # Where an agent's steps are checkpointed: postgres, or memory (tests only).
    checkpoints: Literal["postgres", "memory"] = "postgres"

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

    @field_validator("webhook_secret", "relay_key", "openrouter_api_key", mode="before")
    @classmethod
    def _empty_means_none(cls, value: object) -> object:
        return None if value == "" else value

    @property
    def model_provider_list(self) -> list[str]:
        return [name.strip() for name in self.model_providers.split(",") if name.strip()]

    @property
    def public_host_list(self) -> list[str]:
        return [host.strip() for host in self.public_hosts.split(",") if host.strip()]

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
