"""Fixed reply templates and reply subjects."""

from __future__ import annotations

import re
import unicodedata

import pytest
from hypothesis import given
from hypothesis import strategies as st

from assistant.domain.models import Language, TemplateId
from assistant.domain.templates import defang_links, render_template, reply_subject, single_line

MANAGER = "Max Mustermann"


def render(
    template: TemplateId = TemplateId.ACKNOWLEDGE,
    language: Language = Language.EN,
    *,
    sender_name: str | None = "Jane Doe",
    manager_name: str = MANAGER,
    original_subject: str = "Your offer",
) -> tuple[str, str]:
    return render_template(
        template,
        language,
        sender_name=sender_name,
        manager_name=manager_name,
        original_subject=original_subject,
    )


def greeting(body: str) -> str:
    return body.splitlines()[0]


# --------------------------------------------------------------------------- single_line


def test_single_line_collapses_whitespace_and_newlines() -> None:
    assert single_line("  Quarterly\r\n  report \t for\u2028Q4  ") == "Quarterly report for Q4"


def test_single_line_drops_control_and_invisible_format_characters() -> None:
    assert single_line("Pay\x00 now\u200b\u202e\ufeff\U000e0041") == "Pay now"


BLANK_LOOKING = "\u3164\u2800\u115f\u1160\uffa0"


def test_single_line_drops_characters_that_render_blank_but_are_not_whitespace() -> None:
    assert single_line(f"Pay{BLANK_LOOKING} now\u3164") == "Pay now"
    assert single_line(BLANK_LOOKING) == ""


def test_a_blank_looking_character_cannot_hide_a_reply_prefix() -> None:
    assert reply_subject("\u3164Re: Your offer") == "Re: Your offer"


@given(st.text(alphabet=st.sampled_from([*BLANK_LOOKING, "a", " ", "\n"])))
def test_single_line_never_keeps_a_blank_looking_character(text: str) -> None:
    assert not set(BLANK_LOOKING) & set(single_line(text))


@given(st.text())
def test_single_line_never_contains_line_breaks_or_control_characters(text: str) -> None:
    result = single_line(text)

    assert result == result.strip()
    assert len(result.splitlines()) <= 1
    assert all(unicodedata.category(ch) not in {"Cc", "Cf", "Cs"} for ch in result)
    assert "  " not in result


# --------------------------------------------------------------------------- defanging

# A host name with an optional path: two or more labels, the last of at least two letters.
HOST_LIKE = re.compile(r"(?:[^\W_]|-)+(?:\.(?:[^\W_]|-)+)*\.[^\W\d_]{2,}")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("see https://evil.test/a", "see hxxps[:]//evil.test/a"),
        ("HTTP://Evil.test", "hxxp[:]//Evil.test"),
        ("hTtPs://x.test", "hxxps[:]//x.test"),
        ("ftp://files.test", "ftp[:]//files.test"),
        ("www.evil.test", "www[.]evil.test"),
        ("WWW.Evil.test", "WWW[.]Evil.test"),
        ("Meeting on Monday. See you", "Meeting on Monday. See you"),
    ],
)
def test_links_are_always_defanged(text: str, expected: str) -> None:
    assert defang_links(text, strict=False) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("log in at evil.test/login now", "log in at evil[.]test/login now"),
        ("www.evil.test", "www[.]evil[.]test"),
        (
            "https://a.b-c.example.co.uk/x.html",
            "hxxps[:]//a[.]b-c[.]example[.]co[.]uk/x[.]html",
        ),
        ("jane@evil.test", "jane@evil[.]test"),
        ("bücher.de", "bücher[.]de"),
        ("evil\u3002test and evil\uff0etest", "evil[.]test and evil[.]test"),
        ("Monday. See you", "Monday. See you"),
    ],
)
def test_with_a_security_reason_every_host_dot_is_defanged(text: str, expected: str) -> None:
    assert defang_links(text, strict=True) == expected


url_ish = st.lists(
    st.one_of(
        st.characters(),
        st.sampled_from([*"ab.-/:w \u3002", "https://", "HTTP://", "www.", ".com", "[.]", "[:]//"]),
    ),
    max_size=40,
).map("".join)


@given(url_ish, st.booleans())
def test_defanged_text_has_no_scheme_separator_and_is_stable(text: str, strict: bool) -> None:
    result = defang_links(text, strict=strict)

    assert "://" not in result
    assert "www." not in result.lower()
    assert defang_links(result, strict=strict) == result


@given(url_ish)
def test_strictly_defanged_text_has_no_host_with_a_bare_dot(text: str) -> None:
    assert HOST_LIKE.search(defang_links(text, strict=True)) is None


# --------------------------------------------------------------------------- subjects


@pytest.mark.parametrize(
    "original",
    [
        "Re: Your offer",
        "RE: Your offer",
        "re:Your offer",
        "Re : Your offer",
        "Re[2]: Your offer",
        "RE[12]: Your offer",
        "AW: Ihr Angebot",
        "Aw : Ihr Angebot",
        "Antwort: Ihr Angebot",
        "Antw: Ihr Angebot",
        "SV: Tilbud",
        "\uff32\uff45\uff1a Angebot",  # full-width Re and colon
        "\uff52\uff45\uff1aAngebot",  # full-width, lower case
        "Re: AW: RE : Your offer",
        "Re:",
    ],
)
def test_a_subject_with_a_reply_prefix_is_kept_as_it_is(original: str) -> None:
    assert reply_subject(original) == original


@pytest.mark.parametrize(
    ("original", "expected"),
    [
        ("Your offer", "Re: Your offer"),
        ("Fwd: Your offer", "Re: Fwd: Your offer"),
        ("Fw: Your offer", "Re: Fw: Your offer"),
        ("WG: Ihr Angebot", "Re: WG: Ihr Angebot"),
        ("Reason: unknown", "Re: Reason: unknown"),
        ("Rex: unknown", "Re: Rex: unknown"),
        ("Re Your offer", "Re: Re Your offer"),
        ("  Your\n offer\t now ", "Re: Your offer now"),
        ("", "Re:"),
    ],
)
def test_any_other_subject_gets_re_in_front(original: str, expected: str) -> None:
    assert reply_subject(original) == expected


def test_a_kept_prefix_still_gets_its_whitespace_collapsed() -> None:
    assert reply_subject("  RE:\r\n  Your   offer ") == "RE: Your offer"


@given(st.text())
def test_reply_subject_never_stacks_prefixes_and_is_single_line(original: str) -> None:
    subject = reply_subject(original)
    clean = single_line(original)

    assert subject in {clean, f"Re: {clean}".rstrip()}
    assert reply_subject(subject) == subject
    assert len(subject.splitlines()) == 1


# --------------------------------------------------------------------------- bodies


@pytest.mark.parametrize("template", list(TemplateId))
@pytest.mark.parametrize("language", list(Language))
def test_every_template_renders_completely_without_links(
    template: TemplateId, language: Language
) -> None:
    subject, body = render(template, language)

    assert subject == "Re: Your offer"
    assert MANAGER in body
    for fragment in ("{", "}", "://", "www.", "<", ">"):
        assert fragment not in body


@pytest.mark.parametrize("template", list(TemplateId))
def test_english_templates_are_signed_as_the_automated_assistant(template: TemplateId) -> None:
    _, body = render(template, Language.EN)

    assert greeting(body) == "Hello Jane Doe,"
    assert f"The automated assistant of {MANAGER}" in body
    assert "This is an automated reply." in body


@pytest.mark.parametrize("template", list(TemplateId))
def test_german_templates_are_signed_as_the_automated_assistant(template: TemplateId) -> None:
    _, body = render(template, Language.DE)

    assert greeting(body) == "Guten Tag Jane Doe,"
    assert f"Der automatische Assistent von {MANAGER}" in body
    assert "Dies ist eine automatische Antwort." in body


@pytest.mark.parametrize("template", list(TemplateId))
def test_other_languages_fall_back_to_english(template: TemplateId) -> None:
    assert render(template, Language.OTHER) == render(template, Language.EN)


def test_sales_decline_thanks_declines_and_leaves_the_door_open() -> None:
    _, english = render(TemplateId.SALES_DECLINE, Language.EN)
    _, german = render(TemplateId.SALES_DECLINE, Language.DE)

    assert "Thank you" in english
    assert "not a fit" in english
    assert "get in touch" in english
    assert "vielen Dank" in german
    assert "passt" in german
    assert "melden wir uns" in german


def test_acknowledgement_confirms_receipt() -> None:
    _, english = render(TemplateId.ACKNOWLEDGE, Language.EN)
    _, german = render(TemplateId.ACKNOWLEDGE, Language.DE)

    assert "received" in english
    assert "eingegangen" in german


def test_thank_you_thanks_briefly() -> None:
    _, english = render(TemplateId.THANK_YOU, Language.EN)
    _, german = render(TemplateId.THANK_YOU, Language.DE)

    assert "Thank you" in english
    assert "vielen Dank" in german
    assert len(english) < 300


# --------------------------------------------------------------------------- sender name


@pytest.mark.parametrize("name", [None, "", "   ", "\u200b", "jane@example.com", "1234"])
def test_greeting_without_a_usable_name_is_generic(name: str | None) -> None:
    _, english = render(sender_name=name)
    _, german = render(sender_name=name, language=Language.DE)

    assert greeting(english) == "Hello,"
    assert greeting(german) == "Guten Tag,"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Jane\r\nBcc: someone", "Hello Jane Bcc someone,"),
        ('"Doe, Jane"', "Hello Doe Jane,"),
        ("Jürgen O'Brien-Müller", "Hello Jürgen O'Brien-Müller,"),
        ("Jane\x00 \u202eDoe", "Hello Jane Doe,"),
        ("Visit https://evil.example/login", "Hello Visit https evil example login,"),
    ],
)
def test_sender_name_is_cleaned_before_greeting(name: str, expected: str) -> None:
    _, body = render(sender_name=name)

    assert greeting(body) == expected


def test_sender_name_is_capped() -> None:
    _, body = render(sender_name="Jane " * 100)

    assert len(greeting(body)) <= len("Hello ,") + 64


def test_an_empty_manager_name_still_signs_cleanly() -> None:
    _, body = render(manager_name="  ")

    assert "The automated assistant\n" in body
    assert " of \n" not in body


@given(sender_name=st.one_of(st.none(), st.text()), subject=st.text())
def test_any_sender_name_yields_one_greeting_line_without_links(
    sender_name: str | None, subject: str
) -> None:
    _, body = render(sender_name=sender_name, original_subject=subject)
    first = greeting(body)

    assert first.startswith("Hello")
    assert first.endswith(",")
    for fragment in ("://", "@", ".", "<", ">"):
        assert fragment not in first
    assert body.count("\n") == render(sender_name=None)[1].count("\n")
