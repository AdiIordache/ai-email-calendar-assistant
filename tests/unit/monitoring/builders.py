"""Domain objects, settings and a hand-moved clock for the tests of what is shown."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from assistant.config import Settings
from assistant.domain.models import (
    Action,
    ActionRecord,
    ActionStatus,
    ActionType,
    ApprovalMode,
    ApprovalRequest,
    ApprovalStatus,
    AuditEntry,
    DraftPurpose,
    ModelUsage,
    Outcome,
    PrimaryLabel,
)
from assistant.store.memory import MemoryStore

NOW = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)

# A database nobody listens on: a test that reached it would fail, not hang.
UNREACHABLE_DATABASE = "postgresql://nobody@127.0.0.1:1/none"


class FixedClock:
    """A clock that only moves when the test moves it."""

    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def settings(**values: object) -> Settings:
    """Settings from these values only, never from the environment's ``.env``."""
    base: dict[str, object] = {
        "manager_timezone": "Europe/Berlin",
        "temporal_ui_url": "http://localhost:8080",
        "temporal_namespace": "default",
        "database_url": UNREACHABLE_DATABASE,
        # Starlette's test client calls the app as "testserver".
        "dashboard_allowed_hosts": "testserver,localhost",
    }
    return Settings(_env_file=None, **{**base, **values})  # type: ignore[call-arg]


def usage(**changes: Any) -> ModelUsage:
    return ModelUsage(
        purpose="classify",
        provider="anthropic",
        model="model-small",
        prompt_version="classify-v3",
        input_tokens=900,
        output_tokens=120,
        latency_ms=850,
    ).model_copy(update=changes)


def audit_entry(message_id: str = "msg-1", /, **changes: Any) -> AuditEntry:
    entry = AuditEntry(
        message_id=message_id,
        thread_id=f"thread-{message_id}",
        workflow_id=f"email-{message_id}",
        from_address="dana@example.com",
        subject="Q2 plan",
        received_at=NOW - timedelta(minutes=5),
        labels=[PrimaryLabel.MEETING_REQUEST.value],
        urgent=False,
        actions=[
            ActionRecord(
                type=ActionType.APPLY_LABELS, mode=ApprovalMode.AUTO, status=ActionStatus.DONE
            ),
            ActionRecord(
                type=ActionType.CREATE_CALENDAR_EVENT,
                mode=ApprovalMode.APPROVAL,
                status=ActionStatus.PENDING_APPROVAL,
                detail="waiting for the manager",
            ),
        ],
        outcome=Outcome.AWAITING_APPROVAL,
        model_usage=[usage()],
        summary="Dana asks to meet about the Q2 plan.",
        error=None,
        updated_at=NOW,
    )
    return entry.model_copy(update=changes)


def approval(request_id: str = "req-1", /, **changes: Any) -> ApprovalRequest:
    request = ApprovalRequest(
        request_id=request_id,
        token=f"tok-{request_id}-9d1f4c7b2e",
        message_id="msg-1",
        workflow_id="email-msg-1",
        approval_thread_id=f"approval-thread-{request_id}",
        summary="Dana asks to meet about the Q2 plan; Tuesday 10:00 is free.",
        actions=[
            Action(type=ActionType.CREATE_CALENDAR_EVENT, mode=ApprovalMode.APPROVAL),
            Action(
                type=ActionType.SEND_DRAFTED_REPLY,
                mode=ApprovalMode.APPROVAL,
                draft_purpose=DraftPurpose.MEETING_CONFIRM,
            ),
        ],
        draft_subject="Re: Q2 plan",
        draft_body="Tuesday at 10:00 works.",
        created_at=NOW - timedelta(minutes=4),
        expires_at=NOW + timedelta(hours=71),
    )
    return request.model_copy(update=changes)


class FailingStore(MemoryStore):
    """Every read of what is shown raises ``error``."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error

    async def get_cursor(self) -> str | None:
        raise self.error

    async def get_audit(self, message_id: str) -> AuditEntry | None:
        raise self.error

    async def list_audit(self, limit: int = 100, offset: int = 0) -> list[AuditEntry]:
        raise self.error

    async def list_approvals(
        self, status: ApprovalStatus | None = None, limit: int | None = None
    ) -> list[ApprovalRequest]:
        raise self.error

    async def list_message_approvals(self, message_id: str) -> list[ApprovalRequest]:
        raise self.error

    async def unfinished_since(self, since: datetime, limit: int) -> list[datetime]:
        raise self.error
