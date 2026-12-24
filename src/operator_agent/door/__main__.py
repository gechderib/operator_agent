"""Start the front door:  python -m operator_agent.door

``OA_TRANSPORT=http`` serves the MCP endpoint on this machine.
``OA_TRANSPORT=relay`` connects out to Sim Hours and collects the calls.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import uvicorn

from operator_agent.adapters.mcp_client import McpClient
from operator_agent.db import create_engine, create_session_factory
from operator_agent.door.app import create_app
from operator_agent.door.relay import RelayWorker
from operator_agent.door.service import FrontDoor
from operator_agent.registries import load_registries
from operator_agent.runtime import build_worker
from operator_agent.settings import Settings, get_settings


def serve_http(settings: Settings) -> None:
    uvicorn.run(
        create_app(settings, with_worker=True),
        host=settings.http_host,
        port=settings.http_port,
        log_level=settings.log_level.lower(),
        # Query strings and headers are not logged: they can carry secrets.
        access_log=False,
    )


async def serve_relay(settings: Settings) -> None:
    if not settings.relay_url or settings.relay_key is None:
        raise SystemExit("OA_TRANSPORT=relay needs OA_RELAY_URL and OA_RELAY_KEY in .env")
    engine = create_engine(settings)
    registries = load_registries(settings.registries_dir)
    sessions = create_session_factory(engine)
    door = FrontDoor(settings=settings, registries=registries, sessions=sessions)
    client = McpClient(settings.relay_url, settings.relay_key.get_secret_value())
    samples = Path(settings.relay_samples_dir) if settings.relay_samples_dir else None
    stop = asyncio.Event()
    work = None
    if settings.worker_enabled:
        # The loop that handles what the door saves runs beside it.
        work = asyncio.create_task(build_worker(settings, registries, sessions).run_forever(stop))
    try:
        await RelayWorker(client, door, samples_dir=samples).run_forever(stop)
    finally:
        stop.set()
        if work is not None:
            await work
        await client.aclose()
        await engine.dispose()


def main() -> None:
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    # The HTTP library logs every address it calls; keep those out of the log.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if settings.transport == "relay":
        asyncio.run(serve_relay(settings))
    else:
        serve_http(settings)


if __name__ == "__main__":
    main()
