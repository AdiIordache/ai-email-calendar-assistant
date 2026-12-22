"""The worker process: its settings, the schedule, the metrics endpoint and the shutdown."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import socket
import sys
import threading
import uuid
from collections.abc import AsyncIterator
from contextlib import suppress
from datetime import timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from temporalio import activity
from temporalio.api.enums.v1 import EventType
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleOverlapPolicy,
    ScheduleUpdateInput,
)
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.service import RPCError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from assistant.domain.action_names import approval_request
from assistant.domain.ids import ledger_key, workflow_id
from assistant.domain.models import (
    ActionRecord,
    ActionStatus,
    ActionType,
    ApprovalMode,
    ApprovalStatus,
    LedgerState,
    ModelUsage,
    Outcome,
    OutgoingEmail,
    SentMessage,
)
from assistant.google.fake_gmail import FakeGmail
from assistant.google.serial import SerialCalls
from assistant.ports import PermanentError, TransientError
from assistant.resilience.rules import GMAIL, CircuitState, TransitionReason
from assistant.store.breakers import MemoryBreakerStore
from assistant.wiring import build_breakers
from assistant.worker import schedule as schedule_module
from assistant.worker.metrics import Counters, Metrics
from assistant.worker.metrics_server import http_server, metrics_app
from assistant.worker.process import (
    MAX_CONCURRENT_ACTIVITIES,
    concurrent_activities,
    main,
    run,
    serve,
    stop_on_signal,
)
from assistant.worker.schedule import ensure_schedule
from assistant.worker.settings import load_settings
from assistant.workflows.contracts import POLL_SCHEDULE_ID, POLL_WORKFLOW
from assistant.workflows.poller import PollerActivities, PollOutcome, PollSummary
from tests.builders import make_settings
from tests.unit.dashboard.builders import approval, audit_entry
from tests.workflow.support import ManualClock, World
from tests.workflow.test_deps import COMPLETE

from .harness import UniqueGmail, new_inbox
from .slow_workflow import SlowWorkflow

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]


# --------------------------------------------------------------------------- settings


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("POLL_INTERVAL_SECONDS", "soon"),
        ("POLL_INTERVAL_SECONDS", "0"),
        ("METRICS_PORT", "70000"),
        ("TEMPORAL_TASK_QUEUE", " "),
        ("LLM_PROVIDER", "nobody"),
        ("MANAGER_TIMEZONE", "Nowhere/City"),
    ],
)
async def test_a_wrong_setting_is_named_and_no_secret_is_shown(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv("GOOGLE_REFRESH_TOKEN", "planted-refresh")
    monkeypatch.setenv("OPENAI_API_KEY", "planted-key")
    monkeypatch.setenv(name, value)
    with pytest.raises(PermanentError, match=name) as caught:
        load_settings()
    assert "planted" not in str(caught.value)


@pytest.mark.parametrize(
    ("override", "name"),
    [
        ({"gmail_address": ""}, "GMAIL_ADDRESS"),
        ({"google_client_id": ""}, "GOOGLE_CLIENT_ID"),
        ({"google_client_secret": ""}, "GOOGLE_CLIENT_SECRET"),
        ({"google_refresh_token": ""}, "GOOGLE_REFRESH_TOKEN"),
        ({"llm_model": ""}, "LLM_MODEL"),
        ({"openai_api_key": ""}, "OPENAI_API_KEY"),
        ({"llm_provider": "bridge"}, "LLM_ALLOW_DEV_BRIDGE"),
        ({"retry_initial_seconds": 0}, "RETRY_INITIAL_SECONDS"),
    ],
)
async def test_the_start_fails_naming_the_missing_variable(
    override: dict[str, Any], name: str
) -> None:
    with pytest.raises(PermanentError, match=name):
        await run(make_settings(**(COMPLETE | override)), asyncio.Event())


async def test_the_process_ends_with_an_error_code_when_it_cannot_start(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("METRICS_PORT", "none")
    assert main([]) == 1
    assert "METRICS_PORT" in capsys.readouterr().err


async def test_the_command_logs_why_it_cannot_start() -> None:
    """Run as a module the code has another name, which must not hide its log lines."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        *("-m", "assistant.worker"),
        env=os.environ | {"GMAIL_ADDRESS": ""},
        stdout=asyncio.subprocess.PIPE,
    )
    output, _ = await asyncio.wait_for(process.communicate(), 60)
    line = json.loads(output)
    assert process.returncode == 1
    assert (line["level"], line["event"]) == ("CRITICAL", "worker_failed")
    assert "GMAIL_ADDRESS" in line["error"]


# --------------------------------------------------------------------------- schedule


class FakeSchedules:
    """What ``ensure_schedule`` needs of a client, over one stored schedule."""

    def __init__(self) -> None:
        self.stored: Schedule | None = None
        self.creations = self.updates = 0
        self.triggered = False

    async def create_schedule(
        self, id: str, schedule: Schedule, *, trigger_immediately: bool
    ) -> None:
        assert id == POLL_SCHEDULE_ID
        await asyncio.sleep(0)
        if self.stored is not None:
            raise ScheduleAlreadyRunningError
        self.stored = schedule
        self.creations += 1
        self.triggered = trigger_immediately

    def get_schedule_handle(self, id: str) -> FakeSchedules:
        assert id == POLL_SCHEDULE_ID
        return self

    async def update(self, updater: Any) -> None:
        change = updater(
            ScheduleUpdateInput(description=SimpleNamespace(schedule=self.stored))  # type: ignore[arg-type]
        )
        if change is not None:
            self.stored = change.schedule
            self.updates += 1


async def _ensure(client: Any, **settings: Any) -> None:
    await ensure_schedule(client, make_settings(**settings))


async def test_the_schedule_is_created_once_however_many_workers_start() -> None:
    client = FakeSchedules()
    await asyncio.gather(*(_ensure(client) for _ in range(3)))
    assert (client.creations, client.updates) == (1, 0)

    assert client.triggered
    assert client.stored is not None
    assert client.stored.policy.overlap is ScheduleOverlapPolicy.SKIP
    action = client.stored.action
    assert isinstance(action, ScheduleActionStartWorkflow)
    assert (action.workflow, action.task_queue) == (POLL_WORKFLOW, "assistant")


@pytest.mark.parametrize("change", [{"poll_interval_seconds": 60}, {"temporal_task_queue": "b"}])
async def test_a_changed_setting_updates_the_schedule_and_keeps_it_paused(
    change: dict[str, Any],
) -> None:
    client = FakeSchedules()
    await _ensure(client)
    assert client.stored is not None
    client.stored.state.paused = True  # by an operator

    await _ensure(client, **change)
    await _ensure(client, **change)

    assert (client.creations, client.updates) == (1, 1)
    assert client.stored.state.paused
    assert isinstance(client.stored.action, ScheduleActionStartWorkflow)
    wanted = change.get("poll_interval_seconds", 30)
    assert client.stored.spec.intervals[0].every == timedelta(seconds=wanted)
    assert client.stored.action.task_queue == change.get("temporal_task_queue", "assistant")


@pytest_asyncio.fixture(loop_scope="session")
async def server(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Client]:
    """A real Temporal server: the time-skipping one has no schedules. The schedule gets an id
    of its own, so a test can never change that of a running system."""
    address = os.environ.get("TEST_TEMPORAL_ADDRESS", "")
    if not address:
        pytest.skip("TEST_TEMPORAL_ADDRESS is not set: the test server has no schedules")
    client = await Client.connect(address, data_converter=pydantic_data_converter)
    monkeypatch.setattr("assistant.worker.schedule.POLL_SCHEDULE_ID", f"test-{uuid.uuid4()}")
    yield client
    with suppress(RPCError):  # the test created none
        await client.get_schedule_handle(schedule_module.POLL_SCHEDULE_ID).delete()


async def test_a_real_server_keeps_one_schedule_and_takes_the_new_interval(server: Client) -> None:
    queue = f"schedule-{uuid.uuid4()}"
    await asyncio.gather(*(_ensure(server, temporal_task_queue=queue) for _ in range(2)))
    handle = server.get_schedule_handle(schedule_module.POLL_SCHEDULE_ID)
    await handle.pause(note="by hand")
    unchanged = (await handle.describe()).info.last_updated_at

    await _ensure(server, temporal_task_queue=queue)
    assert (await handle.describe()).info.last_updated_at == unchanged

    await _ensure(server, temporal_task_queue=queue, poll_interval_seconds=45)
    schedule = (await handle.describe()).schedule
    assert schedule.spec.intervals[0].every == timedelta(seconds=45)
    assert schedule.state.paused


# --------------------------------------------------------------------------- metrics


async def _get(app: Any, path: str = "/metrics", host: str = "worker:9464") -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://worker:9464") as client:
        return await client.get(path, headers={"host": host})


async def test_the_metrics_show_the_store_the_circuits_and_this_process() -> None:
    clock = ManualClock()
    world = World(clock=clock)
    usage = ModelUsage(
        purpose="classify", provider="openai", model="m1", prompt_version="1", input_tokens=7
    )
    record = ActionRecord(type=ActionType.ARCHIVE, mode=ApprovalMode.AUTO, status=ActionStatus.DONE)
    await world.store.upsert_audit(
        audit_entry(
            labels=["TASK"], outcome=Outcome.COMPLETED, actions=[record], model_usage=[usage]
        )
    )
    pending = approval(created_at=clock.now - timedelta(hours=2))
    await world.store.save_approval(pending)
    breakers = MemoryBreakerStore()
    settings = make_settings(circuit_failure_threshold=1)
    with pytest.raises(TransientError):
        await build_breakers(settings, breakers, clock=clock)[GMAIL].call(_down)

    counters = Counters()
    counters.polled(PollSummary(outcome=PollOutcome.OK))
    counters.activity_failures.labels(activity="classify").inc()
    counters.failed_over("timeout")
    counters.circuit_changed(
        GMAIL, CircuitState.CLOSED, CircuitState.OPEN, TransitionReason.THRESHOLD
    )
    metrics = Metrics(world.store, breakers, counters, clock=clock)
    response = await _get(metrics_app(metrics, settings))

    assert response.status_code == 200
    lines = response.text.splitlines()
    for line in (
        'assistant_emails{label="TASK",outcome="completed"} 1.0',
        'assistant_actions{status="done",type="archive"} 1.0',
        'assistant_model_calls{model="m1",provider="openai"} 1.0',
        'assistant_model_tokens{direction="input",model="m1",provider="openai"} 7.0',
        'assistant_approvals{status="pending"} 1.0',
        'assistant_approvals{status="expired"} 0.0',
        "assistant_oldest_pending_approval_age_seconds 7200.0",
        'assistant_circuit_state{dependency="gmail",state="open"} 1.0',
        'assistant_circuit_state{dependency="gmail",state="closed"} 0.0',
        'assistant_circuit_state{dependency="llm",state="closed"} 1.0',
        "assistant_database_up 1.0",
        'assistant_polls_total{outcome="ok"} 1.0',
        'assistant_activity_failures_total{activity="classify"} 1.0',
        "assistant_model_failovers_total 1.0",
        'assistant_circuit_changes_total{dependency="gmail",reason="threshold",state="open"} 1.0',
    ):
        assert line in lines
    assert pending.status is ApprovalStatus.PENDING


async def _down() -> None:
    raise TransientError("no answer")


async def test_the_metrics_survive_a_lost_database(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    counters = Counters()
    counters.polled(PollSummary(outcome=PollOutcome.FAILED))
    metrics = Metrics(world.store, MemoryBreakerStore(), counters)

    async def lost(**_: Any) -> Any:
        raise TransientError("no database")

    monkeypatch.setattr(world.store, "list_audit", lost)
    text = (await _get(metrics_app(metrics, world.settings))).text
    assert "assistant_database_up 0.0" in text
    assert 'assistant_polls_total{outcome="failed"} 1.0' in text


@pytest.mark.parametrize(
    ("host", "status"),
    [("worker:9464", 200), ("localhost", 200), ("evil.example", 400), ("evil.example:9464", 400)],
)
async def test_only_expected_host_names_are_answered(host: str, status: int) -> None:
    world = World()
    app = metrics_app(Metrics(world.store, MemoryBreakerStore()), world.settings)
    assert (await _get(app, "/healthz", host)).status_code == status


async def test_the_server_answers_to_its_own_address_and_names_a_taken_port() -> None:
    """A scraper that finds scaled workers through DNS calls each by its address."""
    world = World()
    app = metrics_app(Metrics(world.store, MemoryBreakerStore()), world.settings)
    async with http_server(app, 0) as port, httpx.AsyncClient() as client:
        assert (await client.get(f"http://127.0.0.1:{port}/healthz")).status_code == 200
        with pytest.raises(PermanentError, match="METRICS_PORT"):
            async with http_server(app, port):
                pytest.fail("the port was taken")
    with socket.create_server(("", port)):
        pass  # free again


# --------------------------------------------------------------------------- running


@activity.defn
async def slow() -> str:
    """Runs until the test lets it finish."""
    RUNNING.set()
    await FINISH.wait()
    return "finished"


RUNNING, FINISH = asyncio.Event(), asyncio.Event()


async def test_a_stop_lets_the_running_activity_finish(
    temporal: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = World(temporal_task_queue=f"stop-{uuid.uuid4()}", metrics_port=0)
    made: list[dict[str, Any]] = []

    def with_slow(client: Client, **options: Any) -> Worker:
        made.append(options)
        return Worker(
            client,
            **options
            | {
                "workflows": [*options["workflows"], SlowWorkflow],
                "activities": [*options["activities"], slow],
            },
        )

    monkeypatch.setattr("assistant.worker.process.Worker", with_slow)
    stop = asyncio.Event()
    with caplog.at_level(logging.INFO, logger="assistant.worker"):
        running = asyncio.create_task(
            serve(world.deps, MemoryBreakerStore(), temporal.client, stop)
        )
        handle = await temporal.client.start_workflow(
            SlowWorkflow.run,
            id=f"slow-{uuid.uuid4()}",
            task_queue=world.settings.temporal_task_queue,
        )
        await asyncio.wait_for(RUNNING.wait(), 20)
        stop.set()
        await asyncio.sleep(0)
        assert not running.done()
        FINISH.set()
        await asyncio.wait_for(running, 20)

    history = await handle.fetch_history()
    completed = EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
    assert completed in [event.event_type for event in history.events]  # not cancelled
    await handle.terminate()
    assert made[0]["max_concurrent_activities"] == MAX_CONCURRENT_ACTIVITIES
    # The same steps as the workers of the other tests, so that none is missing in production.
    tested = [*world.activities.all(), *PollerActivities(world.deps).all()]
    registered = [step.__name__ for step in made[0]["activities"]]
    assert sorted(registered) == sorted(step.__name__ for step in tested)
    events = [json.loads(r.getMessage())["event"] for r in caplog.records]
    # The test server cannot list search attributes; that must not keep the worker from starting.
    assert events == ["runs_not_tagged", "worker_started", "worker_stopping", "worker_stopped"]


class SlowSendGmail(UniqueGmail):
    """Sends as the real adapter does, from a thread that nothing can stop: the mail goes out when
    the test lets it, also when the caller was cancelled meanwhile."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._requests = SerialCalls()
        self.sending, self.accepted = threading.Event(), threading.Event()

    async def send(self, mail: OutgoingEmail) -> SentMessage:
        self.send_keys.append(mail.message_id)

        def request() -> SentMessage:
            self.sending.set()
            assert self.accepted.wait(30)
            return asyncio.run(FakeGmail.send(self, mail))

        return await self._requests.run(request)


async def test_a_mail_under_way_when_the_worker_must_stop_goes_out_once(
    temporal: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Longer than ``GRACEFUL_STOP``: the step is cancelled, but the process ends only after the
    request has, and the next worker finds the mail instead of sending it again."""
    monkeypatch.setattr("assistant.worker.process.GRACEFUL_STOP", timedelta(0))
    # The test server keeps offering a cached run to the worker that is gone; a real one does not.
    monkeypatch.setattr("assistant.worker.process.Worker", partial(Worker, max_cached_workflows=0))
    queue = f"stop-{uuid.uuid4()}"
    inbox = await new_inbox(temporal, temporal_task_queue=queue, metrics_port=0)
    inbox.task_queue = queue
    gmail = SlowSendGmail(inbox.settings.gmail_address, clock=inbox.world.clock)
    inbox.gmail = inbox.world.gmail = gmail
    inbox.rebuild(gmail=gmail)

    def start(stop: asyncio.Event) -> asyncio.Task[None]:
        return asyncio.create_task(
            serve(inbox.world.deps, MemoryBreakerStore(), temporal.client, stop)
        )

    first = start(stop := asyncio.Event())
    try:
        await inbox.poll()  # the first one starts from "now"
        message_id = inbox.deliver()
        await inbox.poll()
        assert await asyncio.to_thread(gmail.sending.wait, 30)
        stop.set()
        await asyncio.wait({first}, timeout=1)
        assert not first.done()
    finally:
        gmail.accepted.set()
        stop.set()
        await asyncio.wait_for(first, 30)

    [request_mail] = gmail.sent
    action = approval_request((await inbox.request()).request_id)
    entry = await inbox.store.ledger_get(ledger_key(message_id, action))
    assert entry is not None
    assert entry.state is LedgerState.IN_FLIGHT  # it went out, and nobody recorded it
    run = temporal.client.get_workflow_handle(workflow_id(message_id))
    [step] = (await run.describe()).raw_description.pending_activities
    # Temporal hears of it at once and does not wait for the time limit of the step.
    assert step.last_failure.application_failure_info.type == "WorkerShutdown"

    second = start(stop := asyncio.Event())
    try:
        await inbox.handled(message_id, Outcome.AWAITING_APPROVAL)
    finally:
        stop.set()
        await asyncio.wait_for(second, 30)
    assert gmail.sent == [request_mail]
    assert gmail.send_keys == [request_mail.message_id]


async def test_the_bridge_gets_more_slots_so_waiting_answers_do_not_stop_the_poll() -> None:
    settings = make_settings(llm_provider="bridge", llm_allow_dev_bridge=True)
    assert concurrent_activities(settings) > MAX_CONCURRENT_ACTIVITIES


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
async def test_a_signal_asks_for_the_stop(number: signal.Signals) -> None:
    stop = asyncio.Event()
    with stop_on_signal(stop):
        os.kill(os.getpid(), number)
        await asyncio.wait_for(stop.wait(), 5)
