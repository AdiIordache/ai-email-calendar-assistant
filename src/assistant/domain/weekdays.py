"""The English weekday names, for every text the assistant writes or sends to the model."""

from __future__ import annotations

# Indexed by ``datetime.weekday()``. Written out so that no text depends on the host's locale.
# The prompts show them: changing one needs a new ``llm.prompts.PROMPT_VERSION``.
WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
