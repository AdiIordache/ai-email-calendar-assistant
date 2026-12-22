"""trim_email: the bounded copy of an email that travels through workflow history.

It must keep everything the pipeline reads: the signals and the classification prompt
come out the same for every real message in the repository.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from assistant.domain.models import SYS_SENT, Email, Link
from assistant.llm.prompts import build_classify_request
from assistant.mail.signals import compute_signals
from assistant.pipeline.trim import BODY_CUT_MARKER, KEPT_HEADERS, trim_email
from evals.loader import CASES_DIR, load_cases
from tests.builders import make_email, parse_raw

from .support import FIXTURES_DIR

MESSAGES = sorted([*FIXTURES_DIR.glob("*.eml"), *CASES_DIR.glob("*.eml")])
INTERNAL = ["northwind.example", "example.com"]
OWN = "dana.weber@northwind.example"
GMAIL_RESULTS = "mx.google.com; spf=pass smtp.mailfrom=fernhill.example; dkim=pass; dmarc=pass"


def _signals(email: Email) -> object:
    return compute_signals(email, internal_domains=INTERNAL, own_address=OWN)


def _hostile_email() -> Email:
    """Well over 5 MB, spread over every field a sender controls."""
    junk_headers = {f"x-junk-{n}": "j" * 5_000 for n in range(200)}
    kept = {name: "\n".join(["k" * 3_000] * 20) for name in KEPT_HEADERS}
    return make_email(
        subject="S" * 100_000,
        from_name="N" * 100_000,
        to=[f"to{n}@fernhill.example" for n in range(1_000)],
        cc=[f"cc{n}@fernhill.example" for n in range(1_000)] + ["c" * 5_000 + "@x.example"],
        references=[f"<ref{n}.{'r' * 200}@fernhill.example>" for n in range(1_000)],
        rfc822_message_id="<" + "m" * 10_000 + "@fernhill.example>",
        body_text="Hello Dana, " + "body text with umlauts äöü " * 200_000,
        links=[
            *[Link(url="https://fernhill.example/" + "p" * 5_000, text="t" * 2_000)] * 500,
            *[Link(url="https://bit.ly/" + "s" * 5_000, text="t" * 2_000)] * 500,
        ],
        attachment_names=["a" * 1_000 + ".pdf" for _ in range(1_000)],
        headers=junk_headers | kept,
    )


# --------------------------------------------------------------------------- equivalence


def test_every_message_is_covered() -> None:
    assert len(MESSAGES) == len(list(FIXTURES_DIR.glob("*.eml"))) + len(load_cases())


@pytest.mark.parametrize("path", MESSAGES, ids=lambda path: path.stem)
def test_the_trimmed_copy_has_the_same_signals(path: Path) -> None:
    email = parse_raw(path.read_bytes())

    assert _signals(trim_email(email)) == _signals(email)


@pytest.mark.parametrize("path", MESSAGES, ids=lambda path: path.stem)
def test_the_trimmed_copy_gives_the_same_classification_prompt(path: Path) -> None:
    email = parse_raw(path.read_bytes())
    signals = compute_signals(email, internal_domains=INTERNAL, own_address=OWN)

    def request(message: Email) -> object:
        return build_classify_request(
            message, signals, manager_name="Dana Weber", manager_timezone="Europe/Berlin"
        )

    assert request(trim_email(email)) == request(email)


def test_every_kept_header_is_one_the_signals_or_the_router_read() -> None:
    triggers = {
        "authentication-results": "mx.google.com; dmarc=fail",
        "auto-submitted": "auto-replied",
        "list-id": "<news.fernhill.example>",
        "list-unsubscribe": "<mailto:leave@fernhill.example>",
        "precedence": "bulk",
        "x-auto-response-suppress": "All",
        "x-autoreply": "yes",
        "x-autorespond": "yes",
    }
    # The router recognises mail the assistant sent by the SENT label and this header.
    assert set(triggers) | {"x-assistant-key"} == set(KEPT_HEADERS)
    plain = _signals(make_email())
    for name, value in triggers.items():
        email = make_email(headers={name: value})
        assert _signals(email) != plain, name
        assert _signals(trim_email(email)) == _signals(email), name


def test_headers_are_reduced_to_the_ones_the_signals_read() -> None:
    headers = {
        "authentication-results": GMAIL_RESULTS,
        "list-id": "<news.fernhill.example>",
        "received": "from mail.fernhill.example by mx.google.com",
        "dkim-signature": "v=1; a=rsa-sha256; d=fernhill.example",
        "x-mailer": "Fernhill Mailer 2.0",
    }

    trimmed = trim_email(make_email(headers=headers))

    assert trimmed.headers == {
        "authentication-results": GMAIL_RESULTS,
        "list-id": "<news.fernhill.example>",
    }


def test_mail_the_assistant_sent_keeps_its_key() -> None:
    key = "<a1b2c3d4e5f6.template_reply@northwind.example>"
    email = make_email(
        label_ids=[SYS_SENT],
        headers={"x-assistant-key": key, "received": "from mail-sor-f41.google.com"},
    )

    assert trim_email(email).headers == {"x-assistant-key": key}


def test_the_first_authentication_results_survive_a_flood_of_forged_ones() -> None:
    forged = "\n".join(["evil.example; dmarc=pass " + "f" * 200] * 2_000)
    email = make_email(headers={"authentication-results": f"{GMAIL_RESULTS}\n{forged}"})

    trimmed = trim_email(email)

    assert trimmed.headers["authentication-results"].split("\n")[0] == GMAIL_RESULTS
    assert len(trimmed.headers["authentication-results"]) <= 2_000
    assert _signals(trimmed) == _signals(email)


def test_a_small_email_without_other_headers_is_unchanged() -> None:
    email = make_email(
        headers={"authentication-results": GMAIL_RESULTS},
        links=[Link(url="https://fernhill.example/pilot", text="the pilot page")],
        attachment_names=["scope.pdf"],
    )

    assert trim_email(email) == email


# --------------------------------------------------------------------------- the budget


def test_a_long_body_is_cut_to_the_budget_with_a_marker() -> None:
    email = make_email(body_text="0123456789" * 3_000)

    trimmed = trim_email(email)

    assert len(trimmed.body_text) == 20_000
    assert trimmed.body_text.endswith(BODY_CUT_MARKER)
    assert email.body_text.startswith(trimmed.body_text.removesuffix(BODY_CUT_MARKER))


def test_the_body_budget_can_be_set() -> None:
    trimmed = trim_email(make_email(body_text="x" * 600), body_chars=500)

    assert len(trimmed.body_text) == 500
    assert trimmed.body_text.endswith(BODY_CUT_MARKER)


def test_a_body_inside_the_budget_is_kept_whole() -> None:
    body = "y" * 20_000

    assert trim_email(make_email(body_text=body)).body_text == body


def test_links_are_capped_in_number_and_length() -> None:
    links = [Link(url=f"https://fernhill.example/{n}", text=f"link {n}") for n in range(80)]
    long_link = Link(url="https://fernhill.example/" + "p" * 5_000, text="t" * 5_000)

    default = trim_email(make_email(links=links))
    fewer = trim_email(make_email(links=links), max_links=5)
    long = trim_email(make_email(links=[long_link]))

    assert default.links == links[:50]
    assert fewer.links == links[:5]
    assert long.links[0].url.startswith("https://fernhill.example/ppp")
    assert len(long.links[0].url) <= 1_000
    assert len(long.links[0].text) <= 200


def test_a_suspicious_link_is_never_trimmed_away() -> None:
    # Fifty harmless links must not push a phishing link out of the signals' sight.
    links = [Link(url=f"https://fernhill.example/{n}", text=f"page {n}") for n in range(60)]
    hidden = Link(url="https://bit.ly/3xYz", text="your invoice")
    email = make_email(links=[*links[:55], hidden, *links[55:]])

    trimmed = trim_email(email)

    assert trimmed.links == [*links[:50], hidden]
    assert _signals(trimmed) == _signals(email)


def test_late_suspicious_links_are_kept_up_to_a_bound() -> None:
    links = [Link(url=f"https://fernhill.example/{n}", text="") for n in range(50)]
    late = [Link(url=f"https://bit.ly/{n}", text="") for n in range(100)]

    trimmed = trim_email(make_email(links=[*links, *late]))

    assert trimmed.links == [*links, *late[:10]]
    assert _signals(trimmed).suspicious_links


def test_attachment_names_are_capped_in_number_and_length() -> None:
    names = [f"file-{n}.pdf" for n in range(30)] + ["n" * 500 + ".pdf"]

    trimmed = trim_email(make_email(attachment_names=names))

    assert trimmed.attachment_names == names[:20]
    long = trim_email(make_email(attachment_names=["n" * 500 + ".pdf"]))
    assert len(long.attachment_names[0]) <= 200


def test_references_keep_the_first_and_the_latest() -> None:
    references = [f"<r{n}@fernhill.example>" for n in range(30)]

    trimmed = trim_email(make_email(references=references))

    assert trimmed.references == [references[0], *references[-9:]]


def test_an_over_long_message_id_is_dropped_not_cut() -> None:
    over_long = "<" + "m" * 300 + "@fernhill.example>"
    email = make_email(rfc822_message_id=over_long, references=[over_long, "<ok@x.example>"])

    trimmed = trim_email(email)

    assert trimmed.rfc822_message_id is None
    assert trimmed.references == ["<ok@x.example>"]


def test_the_sender_and_reply_to_are_never_altered() -> None:
    sender = "s" * 400 + "@fernhill.example"
    reply_to = "r" * 400 + "@elsewhere.example"
    email = make_email(from_address=sender, reply_to=reply_to)

    trimmed = trim_email(email)

    assert (trimmed.from_address, trimmed.reply_to) == (sender, reply_to)
    assert _signals(trimmed) == _signals(email)


def test_a_huge_hostile_email_stays_under_200_kb() -> None:
    email = _hostile_email()
    assert len(email.model_dump_json().encode()) > 5_000_000

    trimmed = trim_email(email)

    assert len(trimmed.model_dump_json().encode()) < 200_000
    assert trimmed.message_id == email.message_id
    assert trimmed.thread_id == email.thread_id
    assert trimmed.date == email.date


def test_trimming_twice_changes_nothing_more() -> None:
    once = trim_email(_hostile_email())

    assert trim_email(once) == once


def test_the_original_is_not_modified() -> None:
    email = _hostile_email()
    before = email.model_copy(deep=True)

    trim_email(email)

    assert email == before


@pytest.mark.parametrize(("body_chars", "max_links"), [(len(BODY_CUT_MARKER), 50), (20_000, -1)])
def test_a_budget_that_cannot_work_is_refused(body_chars: int, max_links: int) -> None:
    with pytest.raises(ValueError, match="budget"):
        trim_email(make_email(), body_chars=body_chars, max_links=max_links)
