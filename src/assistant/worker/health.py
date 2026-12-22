"""The HTTP server inside the worker process: ``/healthz``, for the container's health check."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager

import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route
from starlette.types import Scope

from assistant.monitoring.hosts import AllowedHosts
from assistant.ports import PermanentError

_NAMES = frozenset({"localhost", "127.0.0.1", "[::1]", "worker"})


def health_app() -> Starlette:
    """``/healthz``, which says only that the process is alive. There is no login: it answers only
    to the names of this machine and of the compose service, and to its own address."""

    def allowed(scope: Scope) -> frozenset[str]:
        server = scope.get("server")
        return _NAMES | {server[0]} if server else _NAMES

    async def health(_: Request) -> Response:
        return PlainTextResponse("ok")

    return Starlette(
        routes=[Route("/healthz", health)],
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
        raise PermanentError(
            f"WORKER_HEALTH_PORT {port} cannot be used: {error.strerror}"
        ) from None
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
