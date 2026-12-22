"""The English names of weekdays and months, for every text the assistant writes or sends to the
model.

Written out so that no text depends on the host's locale. The prompts show them: changing one
needs a new ``llm.prompts.PROMPT_VERSION``.
"""

from __future__ import annotations

# Indexed by ``datetime.weekday()``.
WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
# Indexed by ``datetime.month - 1``.
MONTH_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
