"""compute_signals: SPF, DKIM and DMARC from Gmail's own Authentication-Results only."""

from __future__ import annotations

import pytest

from assistant.domain.models import AuthResult, Signals
from assistant.mail.signals import compute_signals

from ._signal_support import signals_of
from ._support import make_email, parse, parse_fixture

PASS, FAIL, NONE = AuthResult.PASS, AuthResult.FAIL, AuthResult.NONE


def _auth(*instances: str, auth_serv_id: str = "mx.google.com") -> Signals:
    email = make_email(headers={"authentication-results": "\n".join(instances)})
    return compute_signals(
        email, internal_domains=[], own_address="manager@example.com", auth_serv_id=auth_serv_id
    )


def _results(signals: Signals) -> tuple[AuthResult, AuthResult, AuthResult]:
    return signals.spf, signals.dkim, signals.dmarc


def test_missing_header_gives_none() -> None:
    assert _results(signals_of(make_email())) == (NONE, NONE, NONE)


def test_gmail_results_are_read() -> None:
    assert _results(signals_of(parse_fixture("plain_personal.eml"))) == (PASS, PASS, PASS)


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ("pass", PASS),
        ("fail", FAIL),
        ("softfail", FAIL),
        ("permerror", FAIL),
        ("neutral", NONE),
        ("none", NONE),
        ("temperror", NONE),
        ("policy", NONE),
    ],
)
def test_spf_and_dkim_results_map_to_pass_fail_or_none(result: str, expected: AuthResult) -> None:
    signals = _auth(f"mx.google.com; spf={result} smtp.mailfrom=a.example; dkim={result}")
    assert (signals.spf, signals.dkim) == (expected, expected)


@pytest.mark.parametrize(
    ("result", "expected"),
    [("pass", PASS), ("fail", FAIL), ("permerror", NONE), ("temperror", NONE), ("none", NONE)],
)
def test_dmarc_results_map_to_pass_fail_or_none(result: str, expected: AuthResult) -> None:
    assert _auth(f"mx.google.com; dmarc={result} header.from=example.org").dmarc is expected


def test_results_from_another_server_are_ignored() -> None:
    signals = _auth("mail.attacker.test; spf=pass; dkim=pass; dmarc=pass")
    assert _results(signals) == (NONE, NONE, NONE)


@pytest.mark.parametrize(
    "server", ["mx.google.com.attacker.test", "attacker.mx.google.com", "mx.google.comx"]
)
def test_authserv_id_must_match_exactly(server: str) -> None:
    assert _auth(f"{server}; dmarc=pass").dmarc is NONE


def test_authserv_id_is_compared_case_insensitively() -> None:
    assert _auth("MX.Google.COM; dmarc=pass").dmarc is PASS


def test_authserv_id_may_carry_a_version() -> None:
    assert _auth("mx.google.com 1; spf=pass").spf is PASS


def test_the_first_trusted_instance_wins() -> None:
    signals = _auth(
        "mx.google.com; spf=fail; dkim=fail; dmarc=fail",
        "mx.google.com; spf=pass; dkim=pass; dmarc=pass",
    )
    assert _results(signals) == (FAIL, FAIL, FAIL)


def test_a_custom_authserv_id_can_be_trusted() -> None:
    signals = _auth(
        "mx.google.com; dmarc=fail", "mx.example.net; dmarc=pass", auth_serv_id="mx.example.net"
    )
    assert signals.dmarc is PASS


def test_any_passing_dkim_signature_passes() -> None:
    assert (
        _auth("mx.google.com; dkim=fail header.i=@a.example; dkim=pass header.i=@b.example").dkim
        is PASS
    )


def test_failing_dkim_signatures_without_a_pass_fail() -> None:
    assert _auth("mx.google.com; dkim=neutral; dkim=permerror").dkim is FAIL


def test_results_inside_comments_are_ignored() -> None:
    signals = _auth(
        "mx.google.com; dmarc=fail (p=REJECT) header.from=a.example;"
        " arc=pass (i=1 spf=pass spfdomain=a.example dkim=pass dkdomain=a.example dmarc=pass)"
    )
    assert _results(signals) == (NONE, NONE, FAIL)


def test_quoted_semicolons_do_not_start_a_new_result() -> None:
    signals = _auth('mx.google.com; dkim=fail header.b="abc; dmarc=pass"')
    assert (signals.dkim, signals.dmarc) == (FAIL, NONE)


def test_spacing_and_case_around_results_are_tolerated() -> None:
    assert _auth("mx.google.com;\tSPF = Pass smtp.mailfrom=a.example").spf is PASS


def test_no_result_gives_none() -> None:
    assert _results(_auth("mx.google.com; none")) == (NONE, NONE, NONE)


def test_forged_headers_below_gmails_are_ignored() -> None:
    signals = signals_of(parse_fixture("forged_auth_results.eml"))
    assert _results(signals) == (FAIL, NONE, FAIL)


def test_encoded_line_break_in_a_forged_header_cannot_fake_a_trusted_instance() -> None:
    raw = (
        b"Authentication-Results: mail.attacker.test; spf=none"
        b" =?utf-8?q?=0Amx.google.com;_dmarc=3Dpass?=\n"
        b"From: ceo@example.com\n\nx"
    )
    assert signals_of(parse(raw)).dmarc is NONE
