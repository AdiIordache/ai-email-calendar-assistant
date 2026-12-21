"""QA: template replies under hostile sender names and subjects."""

from __future__ import annotations

import unicodedata

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from assistant.domain.models import Language, TemplateId
from assistant.domain.templates import render_template, reply_subject

LINE_BREAKERS = "\r\n\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"
hostile = st.lists(
    st.one_of(
        st.characters(),
        st.sampled_from(list(LINE_BREAKERS)),
        st.sampled_from(
            ["Bcc: x@evil.test", "https://evil.test/a", "www.evil.test", "+49 30 123456", "<", ">"]
        ),
    ),
    max_size=40,
).map("".join)


def render(
    template: TemplateId, language: Language, sender_name: str | None, subject: str
) -> tuple[str, str]:
    return render_template(
        template, language, sender_name=sender_name, manager_name="Max", original_subject=subject
    )


@settings(max_examples=300, deadline=None)
@given(
    template=st.sampled_from(TemplateId),
    language=st.sampled_from(Language),
    sender_name=st.one_of(st.none(), hostile),
    subject=hostile,
)
def test_only_the_greeting_depends_on_the_sender(
    template: TemplateId, language: Language, sender_name: str | None, subject: str
) -> None:
    _, body = render(template, language, sender_name, subject)
    _, plain = render(template, language, None, "Offer")

    assert body.splitlines()[1:] == plain.splitlines()[1:]
    greeting = body.splitlines()[0]
    assert greeting.startswith(("Hello", "Guten Tag"))
    assert greeting.endswith(",")
    for forbidden in (*"@:/.<>[](){}", *"0123456789", "\t"):
        assert forbidden not in greeting


@settings(max_examples=300, deadline=None)
@given(subject=hostile)
def test_the_subject_is_one_clean_header_line(subject: str) -> None:
    result = reply_subject(subject)

    # Changed on purpose: an existing reply prefix (RE:, AW:, SV: ...) is kept as written,
    # so the result starts with some reply prefix and gets no second one.
    assert reply_subject(result) == result
    assert len(result) == len(result.strip())
    assert not any(unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for ch in result)
    assert not any(ch.isspace() and ch != " " for ch in result)


@pytest.mark.parametrize(
    "subject",
    [
        "Offer\r\nBcc: victim@example.com",
        "Offer\nContent-Type: text/html",
        "Offer\r\n\r\n<a href=https://evil.test>click</a>",
        "Offer\x00\x1b[31m",
        "=?utf-8?b?T2ZmZXIKQmNjOiB4QGV2aWwudGVzdA==?=",
    ],
)
def test_header_injection_through_the_subject_stays_on_one_line(subject: str) -> None:
    result, _ = render(TemplateId.SALES_DECLINE, Language.EN, None, subject)

    assert "\r" not in result
    assert "\n" not in result
    assert "\x00" not in result
    assert "\x1b" not in result


@pytest.mark.parametrize(
    ("name", "greeting"),
    [
        ("support@bank.test", "Hello,"),
        ("Jane (jane\uff20evil.test)", "Hello Jane jane evil test,"),  # full-width at sign
        ("Jane\u3002evil\uff0etest", "Hello Jane evil test,"),  # IDNA dots
        ("call +49 30 1234 5678 now", "Hello call now,"),
        ("\u202eenaJ", "Hello enaJ,"),
    ],
)
def test_names_cannot_carry_addresses_numbers_or_dots(name: str, greeting: str) -> None:
    _, body = render(TemplateId.ACKNOWLEDGE, Language.EN, name, "Offer")

    assert body.splitlines()[0] == greeting


def test_a_long_name_is_cut_and_never_breaks_the_line() -> None:
    _, body = render(TemplateId.THANK_YOU, Language.DE, "Ä" * 500 + "\n" + "B" * 10, "x")

    greeting = body.splitlines()[0]
    assert greeting == "Guten Tag " + "Ä" * 64 + ","
