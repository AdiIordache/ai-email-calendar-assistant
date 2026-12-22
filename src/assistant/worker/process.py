"""The worker process from its command line to its end.

It checks its configuration, makes sure the poll schedule exists, and runs the workflows and
activities until it is told to stop. Any number of workers may run side by side. ``--check``
tests the configuration and the connections instead (``check``, docs/operations.md).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from temporalio.client import Client
from temporalio.worker import Worker

from assistant.config import LLMProvider, Settings
from assistant.logging_setup import configure_logging, weak_secrets
from assistant.ports import PermanentError, TransientError
from assistant.resilience.rules import BreakerStore
from assistant.worker.check import check
from assistant.worker.connections import (
    MIGRATE_HINT,
    connect_temporal,
    connections,
    pending_migrations,
)
from assistant.worker.metrics import Counters, CountFailures, Metrics
from assistant.worker.metrics_server import http_server, metrics_app
from assistant.worker.schedule import ensure_schedule
from assistant.worker.search_attributes import runs_can_be_tagged
from assistant.worker.settings import WEAK_VALUE_HINT, load_settings
from assistant.workflows.activities import Activities
from assistant.workflows.approval_steps import ApprovalActivities
from assistant.workflows.deps import Deps
from assistant.workflows.email_workflow import EmailWorkflow
from assistant.workflows.poll_workflow import PollInboxWorkflow
from assistant.workflows.poller import PollerActivities

logger = logging.getLogger("assistant.worker")  # the name the log lines carry

# A backlog after an outage must not hit a provider that has just recovered all at once.
MAX_CONCURRENT_ACTIVITIES = 4
# A call to the development bridge waits up to half an hour for a person, holding its slot.
_BRIDGE_CONCURRENT_ACTIVITIES = 50
# How long a stopping worker lets its activities finish; what is cancelled then is retried by
# another worker. A request to Google that is under way cannot be cancelled: the process waits for
# it (``google.serial``), so the container's stop period must be longer than this and
# ``GOOGLE_CALL_TIMEOUT_SECONDS`` together (docs/operations.md, "Stop", has the whole reckoning).
GRACEFUL_STOP = timedelta(seconds=25)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m assistant.worker", description="The worker.")
    parser.add_argument("--check", action="store_true", help="test the set-up and exit")
    parser.add_argument(
        "--llm", action="store_true", help="with --check: also ask the model (costs a little)"
    )
    args = parser.parse_args(argv)
    if args.llm and not args.check:
        parser.error("--llm only works with --check")
    try:
        settings = load_settings()
        configure_logging(settings, stream=sys.stderr if args.check else sys.stdout)
    except PermanentError as error:
        text = f"{'FAILED':<8} configuration: {error}"
        print(text, file=sys.stdout if args.check else sys.stderr)
        return 1
    if args.check:
        return 0 if asyncio.run(check(settings, llm=args.llm, report=print)) else 1
    return asyncio.run(_run_until_stopped(settings))


async def _run_until_stopped(settings: Settings) -> int:
    stop = asyncio.Event()
    with stop_on_signal(stop):
        try:
            await run(settings, stop)
        except (PermanentError, TransientError) as error:
            logger.critical(json.dumps({"event": "worker_failed", "error": str(error)}))
            return 1
        except Exception:
            logger.critical(json.dumps({"event": "worker_failed"}), exc_info=True)
            return 1
    return 0


def concurrent_activities(settings: Settings) -> int:
    bridge = settings.llm_provider is LLMProvider.BRIDGE
    return _BRIDGE_CONCURRENT_ACTIVITIES if bridge else MAX_CONCURRENT_ACTIVITIES


async def run(settings: Settings, stop: asyncio.Event) -> None:
    """Everything the process does, until ``stop`` is set."""
    counters = Counters()
    opened = connections(
        settings, on_circuit_change=counters.circuit_changed, on_failover=counters.failed_over
    )
    async with opened as c:
        missing = await pending_migrations(c.pool)
        if missing:
            raise PermanentError(f"the database misses {', '.join(missing)}: {MIGRATE_HINT}")
        if weak := weak_secrets(settings):
            text = json.dumps(
                {"event": "weak_secrets", "variables": weak, "problem": WEAK_VALUE_HINT}
            )
            logger.warning(text)
        await retry_repaired_endpoints(c.breaker_store)
        client = await connect_temporal(settings)
        await ensure_schedule(client, settings)
        await serve(c.deps, c.breaker_store, client, stop, counters)


async def retry_repaired_endpoints(store: BreakerStore) -> None:
    """A rejected key or sign-in blocks its service for minutes, also after it was repaired. A
    restart is how an operator says "repaired", so the next call may try at once."""
    now = datetime.now(UTC)
    for name in await store.snapshot():
        if await store.end_endpoint_error_wait(name, now=now):
            _log("circuit_due_after_restart", dependency=name)


async def serve(
    deps: Deps,
    breaker_store: BreakerStore,
    client: Client,
    stop: asyncio.Event,
    counters: Counters | None = None,
) -> None:
    """Run the workflows and activities, and the metrics endpoint, until ``stop`` is set. Then
    take no new work, let the running activities finish within ``GRACEFUL_STOP`` and cancel the
    rest."""
    settings = deps.settings
    counters = counters or Counters()
    metrics = Metrics(deps.store, breaker_store, counters, clock=deps.clock)
    tag_runs = await runs_can_be_tagged(client)
    worker = Worker(
        client,
        task_queue=settings.temporal_task_queue,
        workflows=[EmailWorkflow, PollInboxWorkflow],
        activities=[
            *Activities(deps).all(),
            *ApprovalActivities(deps).all(),
            *PollerActivities(deps, on_poll=counters.polled, tag_runs=tag_runs).all(),
        ],
        interceptors=[CountFailures(counters)],
        max_concurrent_activities=concurrent_activities(settings),
        graceful_shutdown_timeout=GRACEFUL_STOP,
    )
    server = http_server(metrics_app(metrics, settings), settings.metrics_port)
    async with server as port, worker:
        _log(
            "worker_started",
            task_queue=settings.temporal_task_queue,
            poll_interval_seconds=settings.poll_interval_seconds,
            model_provider=settings.llm_provider.value,
            metrics_port=port,
        )
        await stop.wait()
        _log("worker_stopping")
    _log("worker_stopped")


@contextmanager
def stop_on_signal(stop: asyncio.Event) -> Iterator[None]:
    """Set ``stop`` on SIGTERM and SIGINT, instead of ending the process at once."""
    loop, signals = asyncio.get_running_loop(), (signal.SIGTERM, signal.SIGINT)
    for number in signals:
        loop.add_signal_handler(number, stop.set)
    try:
        yield
    finally:
        for number in signals:
            loop.remove_signal_handler(number)


def _log(event: str, **fields: object) -> None:
    logger.info(json.dumps({"event": event, **fields}))
