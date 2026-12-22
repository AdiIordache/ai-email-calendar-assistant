"""Promises of ``docker-compose.yml`` that a small edit could break without anybody noticing.

Read as text: the YAML parser is not a dependency, and CI runs ``docker compose config``.
"""

from __future__ import annotations

import re
from pathlib import Path

from assistant.config import Settings

ROOT = Path(__file__).parents[2]
COMPOSE = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
LONG_RUNNING = ("postgresql", "temporal", "temporal-ui", "worker", "mcp")
# The settings that the MCP server does without. A new setting belongs here or in its environment.
NOT_FOR_THE_MCP_SERVER = {
    # what could write: it gets no Google credential
    *("google_client_id", "google_client_secret", "google_refresh_token", "google_calendar_id"),
    # of the workflows, the other processes and the eval runner
    *("temporal_address", "temporal_namespace", "temporal_api_key", "temporal_task_queue"),
    "worker_health_port",
    *("retry_initial_seconds", "retry_backoff_coefficient", "retry_max_interval_seconds"),
    *("retry_max_attempts", "retry_budget_seconds", "poll_interval_seconds", "full_sync_days"),
    *("auto_reply_daily_limit", "notify_daily_limit", "approval_reminder_hours"),
    *("approval_expiry_hours", "llm_max_spend_usd"),
}


def _service(name: str) -> str:
    services = COMPOSE.split("\nservices:\n", 1)[1]
    match = re.search(rf"^  {name}:\n((?:    .*\n|\n)+)", services, re.MULTILINE)
    assert match, f"no service {name}"
    return match[1]


def _published() -> list[str]:
    return re.findall(r'^      - "([^"]*:\d+)"$', COMPOSE, re.MULTILINE)


def test_every_published_port_is_bound_to_localhost() -> None:
    assert len(_published()) == 3
    assert all(port.startswith("127.0.0.1:") for port in _published())
    assert COMPOSE.count("ports:") == 3


def test_the_only_published_page_is_the_temporal_ui() -> None:
    published = {n for n in LONG_RUNNING if "ports:" in _service(n)}
    assert published == {"postgresql", "temporal-ui", "mcp"}


def test_every_long_running_service_has_a_health_check_and_restarts() -> None:
    for name in LONG_RUNNING:
        assert "healthcheck:" in _service(name), name
        assert "restart: unless-stopped" in _service(name), name


def test_the_worker_can_be_scaled() -> None:
    assert "container_name" not in COMPOSE
    assert "ports:" not in _service("worker")


def test_the_worker_gets_longer_to_stop_than_it_needs() -> None:
    """The steps get ``GRACEFUL_STOP``; a request to Google that runs even then is waited for."""
    from assistant.ports import GOOGLE_CALL_TIMEOUT_SECONDS
    from assistant.worker.process import GRACEFUL_STOP

    period = re.search(r"stop_grace_period: (\d+)s", _service("worker"))
    assert period
    needed = GRACEFUL_STOP.total_seconds() + GOOGLE_CALL_TIMEOUT_SECONDS
    assert int(period[1]) >= needed + 10  # and the rest: connections, the health endpoint


def test_the_health_check_of_the_worker_asks_the_port_that_the_worker_is_given() -> None:
    assert 'WORKER_HEALTH_PORT: "9464"\n' in _service("worker")
    assert "http://127.0.0.1:9464/healthz" in _service("worker")


def test_every_image_is_pinned_to_an_exact_version() -> None:
    # An image may carry an anchor (&name) for a second service that points to it (*name).
    found = re.findall(r"^ +image: (?:&\S+ )?([^\s*]\S*)$", COMPOSE, re.MULTILINE)
    images = set(found) - {"email-assistant:local"}
    assert len(images) == 4
    assert all(re.search(r":\d+\.\d+", image) for image in images), images


def test_no_password_has_a_fallback_in_the_compose_file() -> None:
    assert re.findall(r"PASSWORD:-", COMPOSE) == []


def test_only_the_worker_gets_the_whole_env_file() -> None:
    assert COMPOSE.count("env_file:") == 1
    assert "env_file:" in _service("worker")


def test_only_the_mcp_server_and_the_report_are_left_out_of_a_normal_start() -> None:
    assert COMPOSE.count("profiles:") == 2
    assert "profiles: [mcp]" in _service("mcp")
    assert "profiles: [report]" in _service("report")


def _variables(name: str) -> set[str]:
    return set(re.findall(r"^      ([A-Z_]+):", _service(name), re.MULTILINE))


def test_the_report_gets_the_database_and_the_time_zone_and_no_credential() -> None:
    assert _variables("report") == {"DATABASE_URL", "MANAGER_TIMEZONE"}


def test_the_report_runs_once_in_a_container_that_can_change_nothing() -> None:
    report = _service("report")
    assert "<<: *app\n" in report
    assert 'restart: "no"\n' in report
    assert "ports:" not in report
    assert "volumes:" not in report
    assert "mem_limit:" in report


def test_the_senders_and_subjects_of_the_report_are_not_kept_as_container_logs() -> None:
    assert "    logging:\n      driver: none\n" in _service("report")


def test_the_mcp_server_gets_every_setting_it_uses_and_no_google_credential() -> None:
    """Its dry run decides with the policy settings of the worker, so none may be forgotten."""
    given = {name.lower() for name in _variables("mcp")}
    assert given == set(Settings.model_fields) - NOT_FOR_THE_MCP_SERVER


def test_the_mcp_server_never_migrates_the_database() -> None:
    assert 'command: ["python", "-m", "assistant.mcp_server"]' in _service("mcp")
    assert "service_completed_successfully" in _service("mcp")


def test_the_mcp_server_can_change_nothing_in_its_container() -> None:
    assert "<<: *app\n" in _service("mcp")
    assert "mem_limit:" in _service("mcp")
    app = COMPOSE.split("\nx-app: &app\n")[1].split("\n\n")[0]
    assert "<<: *locked-down" in app
    assert "read_only: true" in app
    locked_down = COMPOSE.split("\nx-locked-down: &locked-down\n")[1].split("\n\n")[0]
    assert "cap_drop: [ALL]" in locked_down
    assert "no-new-privileges:true" in locked_down


def test_the_mcp_server_is_reached_and_checked_at_its_published_port() -> None:
    assert "MCP_HOST: 0.0.0.0\n" in _service("mcp")  # else only the container itself
    assert 'MCP_PORT: "8765"\n' in _service("mcp")
    assert "http://127.0.0.1:8765/healthz" in _service("mcp")


def test_the_image_and_the_checkout_use_the_same_python() -> None:
    version = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert re.fullmatch(r"3\.12\.\d+", version)
    assert set(re.findall(r"^FROM python:(\S+?)-slim", dockerfile, re.MULTILINE)) == {version}


def test_the_namespace_job_gets_the_configured_retention() -> None:
    line = "TEMPORAL_RETENTION_DAYS: ${TEMPORAL_RETENTION_DAYS:-30}"
    assert line in _service("temporal-namespace")


def test_no_service_asks_for_more_than_a_plain_container() -> None:
    # Our own services drop every capability; one of these lines would give them back.
    for wider in (
        "privileged",
        "cap_add",
        "network_mode",
        "pid:",
        "ipc:",
        "devices:",
        "docker.sock",
    ):
        assert wider not in COMPOSE, wider


def test_the_temporal_ui_is_a_version_that_current_chrome_can_start() -> None:
    # Up to 2.56.1 the page's own content-security policy ('strict-dynamic' with a hash) makes
    # Chrome 160 refuse the page's start script: every file loads and the page stays empty.
    match = re.search(r"image: temporalio/ui:(\d+)\.(\d+)\.(\d+)", COMPOSE)
    assert match is not None
    assert tuple(int(part) for part in match.groups()) >= (2, 56, 4)


def test_the_temporal_namespace_has_one_name_of_its_own_everywhere() -> None:
    # Not Temporal's "default": the traces of this installation are found under its own name, and
    # the trace UI opens there.
    name = Settings.model_fields["temporal_namespace"].default
    assert name == "email-assistant"
    fallbacks = re.findall(r"\$\{TEMPORAL_NAMESPACE:-([^}]*)\}", COMPOSE)
    assert len(fallbacks) == 3
    assert set(fallbacks) == {name}
    assert "TEMPORAL_DEFAULT_NAMESPACE: ${TEMPORAL_NAMESPACE:-" in _service("temporal-ui")
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert f"\nTEMPORAL_NAMESPACE={name}\n" in env_example
    script = (ROOT / "deploy/temporal/create-namespace.sh").read_text(encoding="utf-8")
    assert f'NAMESPACE="${{DEFAULT_NAMESPACE:-{name}}}"' in script
