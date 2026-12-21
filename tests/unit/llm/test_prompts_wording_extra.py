"""Two wording rules added after the model-layer review."""

import re

from assistant.llm.prompts import CLASSIFY_SYSTEM_PROMPT


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text).lower()


CLASSIFY = _flat(CLASSIFY_SYSTEM_PROMPT)


def test_a_german_uhr_time_is_read_as_24_hour() -> None:
    assert '"um 8 uhr" is 08:00' in CLASSIFY
    assert "24-hour" in CLASSIFY


def test_the_financial_flag_is_about_the_email_itself() -> None:
    assert "the email itself is the document" in CLASSIFY
    assert "asks for a sign-off" in CLASSIFY
