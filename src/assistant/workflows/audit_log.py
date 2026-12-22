"""Stores an audit entry and writes its log line, ``audit_entry``: label, actions, outcome."""

from __future__ import annotations

import json
import logging
from typing import Any

from assistant.domain.models import AuditEntry
from assistant.ports import Store

logger = logging.getLogger(__name__)


async def write_entry(store: Store, entry: AuditEntry) -> None:
    """The line follows the entry, so it never reports one that was not stored. Its ``outcome``
    is the email's, not the step's, and it holds no sender, subject or summary."""
    await store.upsert_audit(entry)
    line: dict[str, Any] = {
        "event": "audit_entry",
        "message_id": entry.message_id,
        "label": entry.primary_label,
        "labels": entry.labels,
        "urgent": entry.urgent,
        "actions": {action.type.value: action.status.value for action in entry.actions},
        "outcome": entry.outcome.value,
    }
    if entry.error is not None:
        line["error"] = entry.error
    logger.info(json.dumps(line))
