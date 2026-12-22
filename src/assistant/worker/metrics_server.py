"""The HTTP server inside the worker process: ``/metrics`` and ``/healthz``."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager

import uvicorn
from prometheus_client import CONTENT_TYPE_LATEST
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route
from starlette.types import Scope

from assistant.config import Settings
from assistant.monitoring.hosts import AllowedHosts
from assistant.ports import PermanentError
from assistant.worker.metrics import Metrics


def metrics_app(metrics: Metrics, settings: Settings) -> Starlette:
    """``/metrics`` and ``/healthz``. There is no login: like the dashboard it answers only to
    expected host names, and to its own address, by which a scraper finds scaled workers."""
    names = settings.dashboard_hosts() | {"worker"}

    def allowed(scope: Scope) -> frozenset[str]:
        server = scope.get("server")
        return names | {server[0]} if server else names

    async def exposition(_: Request) -> Response:
        return Response(await metrics.exposition(), media_type=CONTENT_TYPE_LATEST)

    async def health(_: Request) -> Response:
        return PlainTextResponse("ok")

    return Starlette(
        routes=[Route("/metrics", exposition), Route("/healthz", health)],
        middleware=[Middleware(AllowedHosts, allowed=allowed)],
    )


class _Server(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        """The worker handles the signals: its activities finish before this server stops."""
        yield


@asynccontextmanager
async def http_server(app: Starlette, port: int) -> AsyncIterator[int]:
    """Serve ``app`` on every interface; the port it got."""
    try:
        listener = socket.create_server(("", port))
    except OSError as error:
        raise PermanentError(f"METRICS_PORT {port} cannot be used: {error.strerror}") from None
    config = uvicorn.Config(
        app, log_config=None, access_log=False, lifespan="off", timeout_graceful_shutdown=2
    )
    server = _Server(config)
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        yield listener.getsockname()[1]
    finally:
        server.should_exit = True
        await serving
        listener.close()
