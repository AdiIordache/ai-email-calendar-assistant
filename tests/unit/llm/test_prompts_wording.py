"""Prompt wording: German clock times, financial documents and suspicious links."""

import re
from pathlib import Path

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


def test_every_link_finding_the_signals_can_produce_has_readable_wording() -> None:
    from assistant.llm.prompts import _LINK_REASONS
    from assistant.mail import signals

    source = Path(signals.__file__).read_text()
    produced = set(re.findall(r'findings\.append\(f?"([a-z_]+):', source))

    assert produced, "the signals module no longer builds findings this way"
    assert produced <= set(_LINK_REASONS)


def test_a_script_link_is_described_without_a_made_up_host() -> None:
    from assistant.llm.prompts import _suspicious_link

    shown = _suspicious_link("dangerous_scheme:javascript:alert(1)")

    assert shown == "link that runs code or opens a local file instead of a web page"


def test_a_forwarded_invoice_is_still_a_financial_document() -> None:
    from assistant.llm import prompts

    system = (
        " ".join(prompts.CLASSIFY_SYSTEM.split()) if hasattr(prompts, "CLASSIFY_SYSTEM") else ""
    )
    text = system or " ".join(Path(prompts.__file__).read_text().replace("\\\n", "").split())

    assert "carries it as its attachment or forwards it in full" in text


def test_internal_is_described_as_the_code_decides_it() -> None:
    # mail.signals: one of the configured domains, and the receiving server's DMARC result is pass.
    prompt = " ".join(CLASSIFY_SYSTEM_PROMPT.split())

    assert "domains and passed the DMARC check" in prompt
    assert "authentication not failed" not in prompt
