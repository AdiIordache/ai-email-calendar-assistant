"""Matching a reply to its approval request, and checking it really comes from the manager."""

from __future__ import annotations

import pytest

from assistant.domain.approval import (
    approval_subject,
    contains_token,
    is_authentic_manager_reply,
    token_line,
)
from assistant.domain.models import SYS_SENT, AuthResult, Email, Signals

from .builders import email, signals

TOKEN = "Qx7_kP2-vB9mR4tL8wZ1cF6hJ3nD5sY0"
MANAGER = "max@example.org"


def test_approval_subject_carries_the_token_and_the_original_subject() -> None:
    assert approval_subject(TOKEN, "Planning\r\n next   week") == (
        f"[Assistant approval {TOKEN}] Planning next week"
    )


def test_approval_subject_without_an_original_subject() -> None:
    assert approval_subject(TOKEN, " \n") == f"[Assistant approval {TOKEN}]"


def test_token_line() -> None:
    assert token_line(TOKEN) == f"Ref: {TOKEN}"


def test_token_is_found_in_the_reply_subject() -> None:
    subject = f"Re: {approval_subject(TOKEN, 'Planning')}"

    assert contains_token(subject, "APPROVE", TOKEN)


def test_token_is_found_in_the_quoted_body() -> None:
    body = f"APPROVE\n\n> {token_line(TOKEN)}"

    assert contains_token("Re: Planning", body, TOKEN)


def test_a_different_token_does_not_match() -> None:
    other = "Zz9_aaaaaaaaaaaaaaaaaaaaaaaaaaaa"

    assert not contains_token(f"Re: [Assistant approval {other}]", token_line(other), TOKEN)


def test_only_the_exact_token_matches() -> None:
    longer = f"[Assistant approval {TOKEN}x]"
    prefixed = f"Ref: a{TOKEN}"

    assert not contains_token(longer, prefixed, TOKEN)
    assert not contains_token(f"[Assistant approval {TOKEN[:-1]}]", "", TOKEN)


def test_an_empty_token_never_matches() -> None:
    assert not contains_token("anything", "anything", "")


# --------------------------------------------------------------------------- authenticity


def check(mail: Email, facts: Signals, *, manager_is_inbox: bool) -> bool:
    return is_authentic_manager_reply(
        mail, facts, manager_address=MANAGER, manager_is_inbox=manager_is_inbox
    )


def test_inbox_manager_reply_needs_the_sent_label() -> None:
    sent = email(from_address=MANAGER, label_ids=[SYS_SENT])
    received = email(from_address=MANAGER, label_ids=["INBOX"])

    assert check(sent, signals(), manager_is_inbox=True)
    assert not check(received, signals(dmarc=AuthResult.PASS), manager_is_inbox=True)


def test_separate_manager_reply_needs_dmarc_pass() -> None:
    mail = email(from_address=MANAGER)

    assert check(mail, signals(dmarc=AuthResult.PASS), manager_is_inbox=False)
    assert not check(mail, signals(dmarc=AuthResult.FAIL), manager_is_inbox=False)
    assert not check(mail, signals(dmarc=AuthResult.NONE), manager_is_inbox=False)


def test_spf_and_dkim_without_dmarc_are_not_enough() -> None:
    facts = signals(spf=AuthResult.PASS, dkim=AuthResult.PASS, dmarc=AuthResult.NONE)

    assert not check(email(from_address=MANAGER), facts, manager_is_inbox=False)


def test_the_sent_label_does_not_replace_dmarc_for_a_separate_manager() -> None:
    mail = email(from_address=MANAGER, label_ids=[SYS_SENT])

    assert not check(mail, signals(), manager_is_inbox=False)


@pytest.mark.parametrize("manager_is_inbox", [True, False])
def test_a_reply_from_anyone_else_is_not_authentic(manager_is_inbox: bool) -> None:
    mail = email(from_address="max@example.org.evil.test", label_ids=[SYS_SENT])

    assert not check(mail, signals(dmarc=AuthResult.PASS), manager_is_inbox=manager_is_inbox)


def test_the_address_comparison_ignores_case() -> None:
    mail = email(from_address=MANAGER)

    assert is_authentic_manager_reply(
        mail,
        signals(dmarc=AuthResult.PASS),
        manager_address="Max@Example.org",
        manager_is_inbox=False,
    )


def test_an_unconfigured_manager_address_matches_nobody() -> None:
    mail = email(from_address="", label_ids=[SYS_SENT])

    assert not is_authentic_manager_reply(
        mail, signals(dmarc=AuthResult.PASS), manager_address="", manager_is_inbox=True
    )
