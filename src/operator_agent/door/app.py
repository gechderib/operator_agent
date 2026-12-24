"""The web application: the MCP endpoint at ``/mcp`` and a liveness page.

uv run python -m operator_agent.door
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.types import ASGIApp

from operator_agent.db import create_engine, create_session_factory
from operator_agent.door.mcp_server import build_mcp_server
from operator_agent.door.service import NAME, FrontDoor, package_version
from operator_agent.door.signing import SignatureGate
from operator_agent.registries import Registries, load_registries
from operator_agent.runtime import build_worker
from operator_agent.settings import Settings, get_settings

MCP_PATH = "/mcp"
_LOCAL = ("127.0.0.1", "localhost", "[::1]")


def _transport_security(settings: Settings) -> TransportSecuritySettings:
    """Which Host and Origin headers the endpoint answers to: this machine,
    plus the public names the owner lists. Anything else is refused, which
    stops a web page in a browser on this machine from reaching the door."""
    public = settings.public_host_list
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"{host}:*" for host in _LOCAL] + list(_LOCAL) + public,
        allowed_origins=[f"http://{host}:*" for host in _LOCAL]
        + [f"https://{host}" for host in public],
    )


def create_app(
    settings: Settings | None = None,
    *,
    registries: Registries | None = None,
    sessions: async_sessionmaker[AsyncSession] | None = None,
    with_worker: bool = False,
) -> FastAPI:
    """Build the application. ``registries`` and ``sessions`` can be handed in
    by a test; otherwise they come from the settings. ``with_worker`` runs the
    loop that handles what the door saves, for as long as the application runs."""
    settings = settings or get_settings()
    registries = registries or load_registries(settings.registries_dir)

    engine = None
    if sessions is None:
        engine = create_engine(settings)
        sessions = create_session_factory(engine)

    door = FrontDoor(settings=settings, registries=registries, sessions=sessions)
    server = build_mcp_server(door)
    mcp_app: ASGIApp = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        # One JSON answer per call and no connection state: each call stands
        # alone, so a restart between two calls loses nothing.
        json_response=True,
        stateless_http=True,
        transport_security=_transport_security(settings),
        host=settings.http_host,
    )
    if settings.webhook_secret is not None:
        mcp_app = SignatureGate(mcp_app, secret=settings.webhook_secret.get_secret_value())

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        stop = asyncio.Event()
        work = None
        if with_worker and settings.worker_enabled:
            worker = build_worker(settings, registries, sessions)
            work = asyncio.create_task(worker.run_forever(stop))
        try:
            async with server.session_manager.run():
                yield
        finally:
            stop.set()
            if work is not None:
                await work
        if engine is not None:
            await engine.dispose()

    app = FastAPI(
        title=NAME, version=package_version(), lifespan=lifespan, docs_url=None, redoc_url=None
    )
    app.state.door = door

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "mode": settings.mode.value}

    # Everything else, which is only /mcp, goes to the MCP server.
    app.mount("/", mcp_app)
    return app
