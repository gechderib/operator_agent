"""Run the simulated sales week:

    uv run python -m operator_agent.market --brain rules     no model calls
    uv run python -m operator_agent.market --brain models    the models in .env

It runs in a database of its own (the configured name with ``_market`` added),
rebuilt at the start, so it never touches the rows of a real run.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from decimal import Decimal
from pathlib import Path

from sqlalchemy import text

from operator_agent.agents import ModelReader
from operator_agent.agents.checkpoints import SCHEMA, open_checkpointer
from operator_agent.db import create_engine, create_session_factory
from operator_agent.db.base import Base
from operator_agent.domain.enums import ModelRoute
from operator_agent.market.brain import RuleBrain
from operator_agent.market.simulator import SalesWeek, load_market
from operator_agent.models import Router, build_router
from operator_agent.registries import load_registries
from operator_agent.settings import Settings, get_settings

HARD_CASES = ("northwind", "brightline", "kestrel")


async def _fresh_database(settings: Settings) -> Settings:
    base, _, name = settings.database_url.rpartition("/")
    market = f"{name.split('?')[0]}_market"
    admin = create_engine(settings)
    async with admin.connect() as connection:
        autocommit = await connection.execution_options(isolation_level="AUTOCOMMIT")
        exists = await autocommit.scalar(
            text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": market}
        )
        if not exists:
            await autocommit.execute(text(f'CREATE DATABASE "{market}"'))
    await admin.dispose()
    return settings.model_copy(update={"database_url": f"{base}/{market}"})


async def run(
    brain: str,
    days: int | None,
    out: Path,
    market_dir: Path,
    run_id: str,
    teams_wanted: int | None,
    budget_usd: Decimal | None,
) -> None:
    settings = await _fresh_database(get_settings())
    registries = load_registries(settings.registries_dir)
    engine = create_engine(settings)
    async with engine.begin() as connection:
        await connection.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    teams, script = load_market(market_dir)
    if days:
        script["days"] = days
    if teams_wanted:
        # Keep the teams that hold the hard cases, then fill up in file order.
        hard = [t for t in teams if t["id"] in HARD_CASES]
        rest = [t for t in teams if t["id"] not in HARD_CASES]
        teams = (hard + rest)[:teams_wanted]
    if brain == "rules":
        router = Router([RuleBrain()], {"rules": dict.fromkeys(ModelRoute, "rules-v1")})
        reader = None
    else:
        router = build_router(settings.model_copy(update={"models_enabled": True}))
        if not router.ready:
            raise SystemExit("No model provider is available on this machine.")
        reader = ModelReader(router)
    out.mkdir(parents=True, exist_ok=True)
    try:
        async with open_checkpointer(settings) as checkpointer:
            week = SalesWeek(
                settings=settings,
                registries=registries,
                sessions=create_session_factory(engine),
                router=router,
                checkpointer=checkpointer,
                teams=teams,
                script=script,
                out=out,
                reader=reader,
                review=brain != "rules" and settings.reviewer_enabled,
                run_id=run_id,
                budget_usd=budget_usd,
            )
            results = await week.run()
    finally:
        await engine.dispose()
    short = {
        k: results[k]
        for k in ("pilots_ordered", "pipeline", "messages", "approvals", "orders", "opt_outs",
                  "sent_to_someone_after_they_opted_out", "restarts", "model_calls",
                  "cost_usd_total", "stopped_early", "injection")
    }  # fmt: skip
    print(json.dumps(short, indent=2))
    print(f"written: {out}/results.json, {out}/traces/, {out}/memory/")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the simulated sales week.")
    parser.add_argument("--brain", choices=["rules", "models"], default="rules")
    parser.add_argument("--days", type=int, default=None)
    parser.add_argument("--out", type=Path, default=Path("runs/sales-week"))
    parser.add_argument("--market", type=Path, default=Path("market"))
    parser.add_argument("--run-id", default="sales-week-1")
    parser.add_argument("--teams", type=int, default=None, help="Use only this many teams.")
    parser.add_argument("--budget-usd", type=Decimal, default=None, help="Stop once this is spent.")
    args = parser.parse_args()
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(
        run(args.brain, args.days, args.out, args.market, args.run_id, args.teams, args.budget_usd)
    )


if __name__ == "__main__":
    main()
