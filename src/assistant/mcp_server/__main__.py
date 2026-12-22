"""``python -m assistant.mcp_server``: the MCP server from its command line to its end.

Over HTTP by default; with ``--stdio`` for a client that starts the process itself. It connects the
database, with transactions that cannot write, and the model. It gets no Gmail and no calendar.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import socket
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import uvicorn
from pydantic import ValidationError

from assistant.config import LLMProvider, Settings
from assistant.logging_setup import configure_logging
from assistant.mcp_server.server import build_server, http_app
from assistant.mcp_server.tools import Tools
from assistant.ports import LLMClient, PermanentError, TransientError
from assistant.store.breakers import MemoryBreakerStore, PostgresBreakerStore
from assistant.store.postgres import PostgresStore, create_pool
from assistant.wiring import build_resilient_llm

logger = logging.getLogger("assistant.mcp_server")

# How long a stopping server waits for its running calls; Docker kills after 10 seconds.
_STOP_SECONDS = 5


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m assistant.mcp_server", description="The read-only MCP server."
    )
    parser.add_argument(
        "--stdio", action="store_true", help="talk over stdin and stdout instead of HTTP"
    )
    stdio = parser.parse_args(argv).stdio
    try:
        settings = _load_settings()
        # On stdio, stdout belongs to the protocol.
        configure_logging(settings, stream=sys.stderr if stdio else sys.stdout)
    except PermanentError as error:
        print(f"FAILED   configuration: {error}", file=sys.stderr)
        return 1
    try:
        asyncio.run(run(settings, stdio=stdio))
    except (PermanentError, TransientError) as error:
        logger.critical(json.dumps({"event": "mcp_server_failed", "error": str(error)}))
        return 1
    except KeyboardInterrupt:
        pass  # Ctrl-C is how it is stopped by hand
    return 0


async def run(settings: Settings, *, stdio: bool) -> None:
    """Serve until the client leaves (stdio) or the process is told to stop (HTTP)."""
    async with open_tools(settings) as tools:
        if stdio:
            _log_start(transport="stdio")
            await build_server(tools).run_stdio_async()
            return
        with _listener(settings.mcp_host.strip(), settings.mcp_port) as listener:
            config = uvicorn.Config(
                http_app(tools, settings), log_config=None, timeout_graceful_shutdown=_STOP_SECONDS
            )
            _log_start(transport="http", port=settings.mcp_port)
            await uvicorn.Server(config).serve(sockets=[listener])


@asynccontextmanager
async def open_tools(settings: Settings) -> AsyncIterator[Tools]:
    """The tools on the configured database and model, disconnected at the end of the block."""
    llm = dry_run_model(settings)
    pool = await create_pool(settings.database_url, read_only=True)
    try:
        yield Tools(
            PostgresStore(pool),
            PostgresBreakerStore(pool),
            llm=llm,
            settings=settings,
            clock=lambda: datetime.now(UTC),
        )
    finally:
        await pool.close()


def dry_run_model(settings: Settings) -> LLMClient | None:
    """The configured model with its failover; None for the development bridge, where a person
    types the answers. The breakers keep their state in memory: a failing dry run must not stop the
    worker's calls."""
    if settings.llm_provider is LLMProvider.BRIDGE:
        return None
    try:
        return build_resilient_llm(settings, MemoryBreakerStore())
    except ValueError as error:  # a setting that the resilience policies refuse
        raise PermanentError(str(error)) from None


def _listener(host: str, port: int) -> socket.socket:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        return socket.create_server((host, port), family=family)
    except OSError as error:
        raise PermanentError(
            f"cannot listen on MCP_HOST {host}, MCP_PORT {port}: {error.strerror}"
        ) from None


def _load_settings() -> Settings:
    """The settings, or a ``PermanentError`` naming each wrong variable, never its value."""
    try:
        return Settings()
    except ValidationError as error:
        problems = error.errors(include_url=False, include_input=False)
        texts = [f"{'.'.join(map(str, p['loc'])).upper()}: {p['msg']}" for p in problems]
        raise PermanentError("; ".join(texts)) from None


def _log_start(**fields: object) -> None:
    logger.info(json.dumps({"event": "mcp_server_started", **fields}))


if __name__ == "__main__":
    sys.exit(main())
