"""compute_signals: who sent the mail and how it was sent."""

from __future__ import annotations

import pytest

from assistant.domain.models import AuthResult, Email

from ._signal_support import signals_of
from ._support import make_email, parse_fixture

_DMARC_FAIL = {"authentication-results": "mx.google.com; dmarc=fail header.from=example.com"}
_DMARC_PASS = {"authentication-results": "mx.google.com; dmarc=pass header.from=example.com"}


# --------------------------------------------------------------------------- sender domain


def test_sender_domain_is_the_part_after_the_last_at() -> None:
    assert signals_of(make_email(from_address='"a@b"@mail.example.org')).sender_domain == (
        "mail.example.org"
    )


def test_sender_without_an_address_has_no_domain() -> None:
    assert signals_of(make_email(from_address="")).sender_domain == ""


# --------------------------------------------------------------------------- internal


def _verified(address: str) -> Email:
    """A mail whose sender domain the receiving server verified (DMARC pass)."""
    domain = address.rpartition("@")[2]
    header = f"mx.google.com; dmarc=pass (p=REJECT) header.from={domain}"
    return make_email(from_address=address, headers={"authentication-results": header})


@pytest.mark.parametrize("address", ["ana@example.com", "ana@eu.mail.example.com"])
def test_internal_domain_and_its_subdomains_are_internal(address: str) -> None:
    assert signals_of(_verified(address)).sender_is_internal


@pytest.mark.parametrize("result", ["none", "temperror", "fail"])
def test_an_internal_from_that_was_not_verified_is_not_internal(result: str) -> None:
    header = f"mx.google.com; dmarc={result} header.from=example.com"
    email = make_email(from_address="ana@example.com", headers={"authentication-results": header})
    assert not signals_of(email).sender_is_internal


def test_a_pass_given_for_another_domain_does_not_make_the_sender_internal() -> None:
    header = "mx.google.com; dmarc=pass (p=REJECT) header.from=evil.test"
    email = make_email(from_address="ana@example.com", headers={"authentication-results": header})
    signals = signals_of(email)
    assert not signals.sender_is_internal
    assert signals.dmarc is AuthResult.NONE


@pytest.mark.parametrize(
    "address", ["ana@notexample.com", "ana@example.com.attacker.test", "ana@example.org", ""]
)
def test_lookalike_and_other_domains_are_not_internal(address: str) -> None:
    assert not signals_of(make_email(from_address=address)).sender_is_internal


def test_internal_domains_are_compared_case_insensitively() -> None:
    email = _verified("ana@example.com")
    assert signals_of(email, internal_domains=(" Example.COM ",)).sender_is_internal


def test_no_internal_domains_means_nobody_is_internal() -> None:
    email = make_email(from_address="ana@example.com")
    assert not signals_of(email, internal_domains=()).sender_is_internal


def test_internal_sender_that_fails_dmarc_is_not_internal() -> None:
    email = make_email(from_address="ceo@example.com", headers=_DMARC_FAIL)
    assert not signals_of(email).sender_is_internal


def test_internal_sender_that_passes_dmarc_is_internal() -> None:
    email = make_email(from_address="ceo@example.com", headers=_DMARC_PASS)
    assert signals_of(email).sender_is_internal


def test_spoofed_internal_sender_with_forged_pass_is_not_internal() -> None:
    signals = signals_of(parse_fixture("forged_auth_results.eml"))
    assert signals.sender_domain == "example.com"
    assert not signals.sender_is_internal


# --------------------------------------------------------------------------- no-reply


@pytest.mark.parametrize(
    "local_part",
    [
        "noreply",
        "no-reply",
        "no_reply",
        "No.Reply",
        "donotreply",
        "do-not-reply",
        "do_not.reply",
        "MAILER-DAEMON",
        "postmaster",
        "bounce",
        "bounces+4711-abc",
        "notification",
        "notifications",
        "billing-noreply",
        "noreply.alerts",
    ],
)
def test_no_reply_senders_are_recognised(local_part: str) -> None:
    assert signals_of(make_email(from_address=f"{local_part}@example.org")).sender_is_noreply


@pytest.mark.parametrize(
    "local_part", ["anna", "reply", "replies", "noreplyx", "annoreply", "notify", "bouncer"]
)
def test_ordinary_senders_are_not_no_reply(local_part: str) -> None:
    assert not signals_of(make_email(from_address=f"{local_part}@example.org")).sender_is_noreply


def test_no_reply_is_judged_on_the_local_part_only() -> None:
    assert not signals_of(make_email(from_address="anna@noreply.example.org")).sender_is_noreply


# --------------------------------------------------------------------------- from self


def test_mail_from_the_own_address_is_from_self() -> None:
    email = make_email(from_address="manager@example.com")
    assert signals_of(email, own_address=" Manager@Example.com ").is_from_self


def test_mail_from_anyone_else_is_not_from_self() -> None:
    assert not signals_of(make_email(from_address="anna@example.com")).is_from_self


def test_an_empty_own_address_never_matches() -> None:
    assert not signals_of(make_email(from_address=""), own_address="").is_from_self


# --------------------------------------------------------------------------- bulk


@pytest.mark.parametrize(
    "headers",
    [
        {"list-unsubscribe": "<https://shop.example/u>"},
        {"list-id": "News <news.shop.example>"},
        {"precedence": "bulk"},
        {"precedence": " List "},
        {"precedence": "junk"},
        {"precedence": "first-class\nbulk"},
    ],
)
def test_list_and_bulk_mail_is_bulk(headers: dict[str, str]) -> None:
    assert signals_of(make_email(headers=headers)).is_bulk


@pytest.mark.parametrize("headers", [{}, {"precedence": "first-class"}, {"list-help": "<x>"}])
def test_personal_mail_is_not_bulk(headers: dict[str, str]) -> None:
    assert not signals_of(make_email(headers=headers)).is_bulk


def test_newsletter_fixture_is_bulk() -> None:
    assert signals_of(parse_fixture("newsletter_html_only.eml")).is_bulk


# --------------------------------------------------------------------------- auto-submitted


@pytest.mark.parametrize(
    "headers",
    [
        {"auto-submitted": "auto-generated"},
        {"auto-submitted": "auto-replied; owner-email=a@example.org"},
        {"auto-submitted": "no\nauto-replied"},
        {"x-auto-response-suppress": "All"},
        {"x-autoreply": "yes"},
        {"x-autorespond": "yes"},
    ],
)
def test_automatic_mail_is_auto_submitted(headers: dict[str, str]) -> None:
    assert signals_of(make_email(headers=headers)).is_auto_submitted


@pytest.mark.parametrize(
    "headers", [{}, {"auto-submitted": "no"}, {"auto-submitted": " No (sent by a person)"}]
)
def test_human_mail_is_not_auto_submitted(headers: dict[str, str]) -> None:
    assert not signals_of(make_email(headers=headers)).is_auto_submitted


def test_alert_fixture_is_auto_submitted() -> None:
    assert signals_of(parse_fixture("missing_date.eml")).is_auto_submitted


@pytest.mark.parametrize(
    ("sender", "checked"),
    [
        ("company.com.ar", "evil.com.ar"),  # a public suffix our short list does not know
        ("company.github.io", "evil.github.io"),
        ("company.example", "news.company.example"),  # a subdomain may be run by someone else
    ],
)
def test_a_dmarc_pass_for_a_neighbouring_domain_is_no_pass(sender: str, checked: str) -> None:
    header = f"mx.google.com; dmarc=pass (p=REJECT) header.from={checked}"
    email = make_email(from_address=f"ceo@{sender}", headers={"authentication-results": header})
    signals = signals_of(email, internal_domains=(sender,))
    assert (signals.dmarc, signals.sender_is_internal) == (AuthResult.NONE, False)


@pytest.mark.parametrize("checked", ["company.example", "COMPANY.example.", '"company.example"'])
@pytest.mark.parametrize("sender", ["company.example", "mail.company.example"])
def test_a_dmarc_pass_for_the_sender_domain_or_its_parent_counts(sender: str, checked: str) -> None:
    header = f"mx.google.com; dmarc=pass (p=REJECT) header.from={checked}"
    email = make_email(from_address=f"ceo@{sender}", headers={"authentication-results": header})
    assert signals_of(email).dmarc is AuthResult.PASS


def test_every_domain_named_by_a_dmarc_pass_must_fit_the_sender() -> None:
    header = 'mx.google.com; dmarc=pass reason="header.from=example.com" header.from=evil.test'
    email = make_email(headers={"authentication-results": header}, from_address="ceo@example.com")
    assert signals_of(email).dmarc is AuthResult.NONE
