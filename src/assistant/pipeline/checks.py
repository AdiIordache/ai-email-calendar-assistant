"""The one check that several steps of the pipeline make on what they are given."""

from __future__ import annotations

from datetime import datetime

from assistant.ports import PermanentError


def require_aware(value: datetime, name: str) -> None:
    """Guards ``now``, a plain argument (the stored times are typed); ``PermanentError``, as a
    naive clock is a caller's bug that no retry can fix. ``scheduling.times`` has its own."""
    if value.utcoffset() is None:
        raise PermanentError(f"{name} must be timezone-aware")
