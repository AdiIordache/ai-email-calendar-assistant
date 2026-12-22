"""The error every command of the eval runner reports to its user."""

from __future__ import annotations


class RunnerError(Exception):
    """The run cannot be started, resumed or reported as asked; the message says why."""
