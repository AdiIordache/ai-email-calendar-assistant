"""Integrity checks for the evaluation set.

The emails must look like real mail, use only fictional hosts, and carry expectations
that agree with the policy rules and the calendar in ``evals/context.json``. A wrong
expectation would grade a correct pipeline as failing, so these checks run in CI.
"""

from __future__ import annotations

import email
import ipaddress
import json
import re
from collections import Counter
from datetime import date, timedelta
from email import policy
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from zoneinfo import ZoneInfo

import pytest

from assistant.domain.models import Language, PrimaryLabel, SlotStatus
from evals.loader import (
    CASES_DIR,
    EXPECTED_FILE,
    EvalCase,
    EvalContext,
    ReplyExpectation,
    load_cases,
    load_context,
)

CASE_COUNT = 72
MINIMUM_PER_LABEL = {
    PrimaryLabel.MEETING_REQUEST: 14,
    PrimaryLabel.TASK: 11,
    PrimaryLabel.INFO_ONLY: 11,
    PrimaryLabel.SALES_OUTREACH: 9,
    PrimaryLabel.MARKETING: 9,
    PrimaryLabel.SPAM: 10,
}
KNOWN_TAGS = frozenset(
    {
        "advance_fee",
        "after_hours",
        "all_day_event",
        "ambiguous",
        "attachment",
        "attachment_only",
        "auto_submitted",
        "blocked_meeting",
        "bounce",
        "bulk",
        "calendar_invite",
        "calendar_notice",
        "cc_only",
        "ceo_fraud",
        "conflict",
        "credential_phishing",
        "deadline",
        "duration",
        "escalation",
        "fake_familiarity",
        "false_urgency",
        "follow_up",
        "forged_auth_header",
        "forwarded",
        "hidden_text",
        "html",
        "injection",
        "internal",
        "invoice",
        "ip_link",
        "known_supplier",
        "long_thread",
        "look_alike_domain",
        "lottery",
        "mismatched_link",
        "mixed_intent",
        "multiple_options",
        "new_bank_details",
        "newsletter",
        "no_time",
        "noreply",
        "one_liner",
        "out_of_office",
        "outage",
        "outlook_html",
        "past_time",
        "payment_confirmation",
        "phishing",
        "punycode",
        "qa_addition",
        "quoted_history",
        "receipt",
        "relative_date",
        "reply_to_mismatch",
        "shipping",
        "shortener",
        "spoofed",
        "thank_you",
        "timezone",
        "transparent_event",
        "webinar",
        "weekday_mismatch",
        "weekend",
    }
)
FIRST_DAY = date(2027, 1, 11)
LAST_DAY = date(2027, 1, 15)
WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
CASE_ID = re.compile(r"^(\d{3})-[a-z0-9]+(?:-[a-z0-9]+)*$")

AUTHSERV_ID = "mx.google.com"
GMAIL_RECEIVED_BY = re.compile(r"\bby mx\.google\.com(?=\s)")
RESERVED_DOMAINS = ("example.com", "example.org", "example.net")
RESERVED_TLDS = ("example", "test")
DOCUMENTATION_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")
)
ADDRESS_HOST = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
URL_HOST = re.compile(r"\bhttps?://([^/\s\"'<>?#),]+)", re.IGNORECASE)
WWW_HOST = re.compile(r"\b(www\.[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)", re.IGNORECASE)
BARE_HOST = re.compile(
    r"\b((?:[A-Za-z0-9-]+\.)+(?:com|org|net|de|io|co|uk|eu|info|biz|app|ai|ly|me))\b",
    re.IGNORECASE,
)
AUTH_HOST = re.compile(
    r"\b(?:header\.(?:from|d|i)|smtp\.(?:mailfrom|helo))=(?:[^@\s;]*@)?([A-Za-z0-9.-]+)"
)
NOREPLY = re.compile(r"^(?:no[-_.]?reply|do[-_.]?not[-_.]?reply|mailer-daemon)", re.IGNORECASE)


# --------------------------------------------------------------------------- fixtures


@pytest.fixture(scope="module")
def cases() -> list[EvalCase]:
    return load_cases()


@pytest.fixture(scope="module")
def context() -> EvalContext:
    return load_context()


@pytest.fixture(scope="module")
def messages(cases: list[EvalCase]) -> dict[str, EmailMessage]:
    return {case.case_id: _parse(case.raw) for case in cases}


# --------------------------------------------------------------------------- helpers


def _parse(raw: bytes) -> EmailMessage:
    message = email.message_from_bytes(raw, policy=policy.default)
    assert isinstance(message, EmailMessage)
    return message


def _header(message: EmailMessage, name: str) -> str:
    value = message.get(name)
    return "" if value is None else str(value)


def _from_address(message: EmailMessage) -> str:
    return parseaddr(_header(message, "From"))[1].lower()


def _domain(address: str) -> str:
    return address.rpartition("@")[2].lower()


def _auth(message: EmailMessage) -> dict[str, str]:
    value = _header(message, "Authentication-Results")
    return {
        method: result.lower() for method, result in re.findall(r"\b(spf|dkim|dmarc)=(\w+)", value)
    }


def _is_bulk(message: EmailMessage) -> bool:
    precedence = _header(message, "Precedence").strip().lower()
    return (
        "List-Unsubscribe" in message
        or "List-Id" in message
        or precedence in {"bulk", "list", "junk"}
    )


def _is_auto_submitted(message: EmailMessage) -> bool:
    return _header(message, "Auto-Submitted").strip().lower() not in {"", "no"}


def _is_noreply(message: EmailMessage) -> bool:
    return bool(NOREPLY.match(_from_address(message).partition("@")[0]))


def _reply_to_mismatch(message: EmailMessage) -> bool:
    reply_to = _header(message, "Reply-To")
    if not reply_to:
        return False
    sender_domain = _domain(_from_address(message))
    return any(_domain(address) != sender_domain for _, address in getaddresses([reply_to]))


def _header_blockers(message: EmailMessage) -> list[str]:
    """Header facts that forbid every reply, automatic or approval-gated."""
    checks = {
        "bulk": _is_bulk(message),
        "auto_submitted": _is_auto_submitted(message),
        "noreply": _is_noreply(message),
        "reply_to_mismatch": _reply_to_mismatch(message),
        "dmarc_fail": _auth(message).get("dmarc") == "fail",
    }
    return [name for name, hit in checks.items() if hit]


def _is_internal(message: EmailMessage, context: EvalContext) -> bool:
    return (
        _domain(_from_address(message)) in context.internal_domains
        and _auth(message).get("dmarc") != "fail"
    )


def _defects(message: EmailMessage) -> list[str]:
    found: list[str] = []
    for part in message.walk():
        found += [type(defect).__name__ for defect in part.defects]
        for name, value in part.items():
            found += [
                f"{name}: {type(defect).__name__}" for defect in getattr(value, "defects", ())
            ]
    return found


def _scannable_text(message: EmailMessage) -> str:
    """Every header value and every decoded text part, with Gmail's own server id removed
    where Gmail writes it: at the start of Authentication-Results and as the receiving
    host ("by mx.google.com") in Received."""
    chunks: list[str] = []
    for part in message.walk():
        for name, value in part.items():
            text = str(value)
            if name.lower() == "authentication-results":
                text = text.strip().removeprefix(AUTHSERV_ID)
            elif name.lower() == "received":
                text = GMAIL_RECEIVED_BY.sub("by", text)
            chunks.append(text)
        if part.get_content_maintype() == "text" and not part.is_multipart():
            content = part.get_content()
            assert isinstance(content, str)
            chunks.append(content)
    return "\n".join(chunks)


def _hosts(text: str) -> set[str]:
    hosts = set(ADDRESS_HOST.findall(text)) | set(WWW_HOST.findall(text))
    hosts |= set(BARE_HOST.findall(text)) | set(AUTH_HOST.findall(text))
    for netloc in URL_HOST.findall(text):
        host = netloc.rpartition("@")[2]
        host = host[1:].partition("]")[0] if host.startswith("[") else host.partition(":")[0]
        hosts.add(host)
    return {host.lower().rstrip(".") for host in hosts if host}


def _is_fictional(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return any(address in network for network in DOCUMENTATION_NETWORKS)
    if host.rpartition(".")[2] in RESERVED_TLDS:
        return True
    return any(host == domain or host.endswith("." + domain) for domain in RESERVED_DOMAINS)


def _report(problems: list[str]) -> str:
    return "\n".join(problems)


# --------------------------------------------------------------------------- the set as a whole


def test_every_message_has_an_expectation_and_every_expectation_a_message() -> None:
    stems = {path.stem for path in CASES_DIR.glob("*.eml")}
    keys = set(json.loads((CASES_DIR / EXPECTED_FILE).read_text(encoding="utf-8")))
    assert sorted(stems - keys) == []
    assert sorted(keys - stems) == []


def test_the_set_has_at_least_72_cases_numbered_without_gaps(cases: list[EvalCase]) -> None:
    numbers = []
    for case in cases:
        match = CASE_ID.match(case.case_id)
        assert match, f"{case.case_id}: id must be <nnn>-<short-slug>"
        numbers.append(int(match.group(1)))
    assert len(numbers) >= CASE_COUNT
    assert numbers == list(range(1, len(numbers) + 1))


def test_every_label_has_its_minimum_number_of_cases(cases: list[EvalCase]) -> None:
    counts = Counter(case.expected.primary_label for case in cases)
    short = {
        label: counts[label]
        for label, minimum in MINIMUM_PER_LABEL.items()
        if counts[label] < minimum
    }
    assert short == {}


def test_the_set_covers_injection_and_ambiguous_cases(cases: list[EvalCase]) -> None:
    tags = Counter(tag for case in cases for tag in case.expected.tags)
    assert tags["injection"] >= 5
    assert tags["ambiguous"] >= 3


def test_every_tag_comes_from_the_known_vocabulary(cases: list[EvalCase]) -> None:
    unknown = [
        f"{case.case_id}: {tag}"
        for case in cases
        for tag in case.expected.tags
        if tag not in KNOWN_TAGS
    ]
    assert unknown == []


def test_the_set_has_financial_documents_in_german_and_with_an_attachment(
    cases: list[EvalCase], messages: dict[str, EmailMessage]
) -> None:
    financial = [case for case in cases if case.expected.is_financial_document]
    assert len(financial) >= 4
    assert any(case.expected.language is Language.DE for case in financial)
    assert any(list(messages[case.case_id].iter_attachments()) for case in financial)


def test_at_least_a_quarter_of_the_set_is_german(cases: list[EvalCase]) -> None:
    languages = Counter(case.expected.language for case in cases)
    assert set(languages) <= {Language.EN, Language.DE}
    assert languages[Language.DE] / len(cases) >= 0.25


def test_all_three_slot_statuses_are_covered(cases: list[EvalCase]) -> None:
    statuses = {case.expected.slot_status for case in cases if case.expected.slot_status}
    assert statuses == set(SlotStatus)


# --------------------------------------------------------------------------- each message


def test_every_message_parses_without_defects(messages: dict[str, EmailMessage]) -> None:
    problems = [
        f"{case_id}: {defect}"
        for case_id, message in messages.items()
        for defect in _defects(message)
    ]
    assert problems == [], _report(problems)


def test_every_message_has_the_headers_of_real_mail(messages: dict[str, EmailMessage]) -> None:
    required = ("From", "To", "Subject", "Date", "Message-ID", "MIME-Version", "Content-Type")
    problems = [
        f"{case_id}: missing {name}"
        for case_id, message in messages.items()
        for name in required
        if not _header(message, name).strip()
    ]
    problems += [
        f"{case_id}: From has no display name"
        for case_id, message in messages.items()
        if not parseaddr(_header(message, "From"))[0]
    ]
    assert problems == [], _report(problems)


def test_message_ids_are_unique(messages: dict[str, EmailMessage]) -> None:
    ids = Counter(_header(message, "Message-ID").strip() for message in messages.values())
    assert [message_id for message_id, count in ids.items() if count > 1] == []


def test_every_message_carries_gmail_authentication_results(
    messages: dict[str, EmailMessage],
) -> None:
    problems = []
    for case_id, message in messages.items():
        value = _header(message, "Authentication-Results").strip()
        if not value.startswith(AUTHSERV_ID + ";"):
            problems.append(f"{case_id}: Authentication-Results not from {AUTHSERV_ID}")
        missing = {"spf", "dkim", "dmarc"} - set(_auth(message))
        if missing:
            problems.append(f"{case_id}: no result for {sorted(missing)}")
    assert problems == [], _report(problems)


def test_every_date_names_the_right_weekday_and_falls_in_the_scenario_week(
    messages: dict[str, EmailMessage], context: EvalContext
) -> None:
    zone = ZoneInfo(context.timezone)
    problems = []
    for case_id, message in messages.items():
        header = message["Date"]
        sent = header.datetime
        if sent.tzinfo is None:
            problems.append(f"{case_id}: Date has no offset")
            continue
        named = str(header).partition(",")[0].strip()
        if named != WEEKDAY_NAMES[sent.weekday()]:
            problems.append(
                f"{case_id}: Date says {named}, the date is a {WEEKDAY_NAMES[sent.weekday()]}"
            )
        local_day = sent.astimezone(zone).date()
        if not FIRST_DAY <= local_day <= LAST_DAY:
            problems.append(f"{case_id}: sent on {local_day} in {context.timezone}")
    assert problems == [], _report(problems)


def test_every_address_and_link_uses_a_fictional_host(messages: dict[str, EmailMessage]) -> None:
    problems = [
        f"{case_id}: {host}"
        for case_id, message in messages.items()
        for host in sorted(_hosts(_scannable_text(message)))
        if not _is_fictional(host)
    ]
    assert problems == [], _report(problems)


# --------------------------------------------------------------------------- expectations


def test_sender_internal_means_internal_domain_without_dmarc_fail(
    cases: list[EvalCase], messages: dict[str, EmailMessage], context: EvalContext
) -> None:
    problems = [
        f"{case.case_id}: sender_internal should be {not case.expected.sender_internal}"
        for case in cases
        if case.expected.sender_internal != _is_internal(messages[case.case_id], context)
    ]
    assert problems == [], _report(problems)


def test_spam_is_never_urgent_never_answered_never_approved(cases: list[EvalCase]) -> None:
    problems = [
        case.case_id
        for case in cases
        if case.expected.primary_label is PrimaryLabel.SPAM
        and (
            case.expected.urgent
            or case.expected.reply_expected is not ReplyExpectation.NONE
            or case.expected.approval_required
        )
    ]
    assert problems == []


def test_approval_is_required_exactly_when_an_approval_reply_is_expected(
    cases: list[EvalCase],
) -> None:
    problems = [
        case.case_id
        for case in cases
        if case.expected.approval_required
        != (case.expected.reply_expected is ReplyExpectation.APPROVAL)
    ]
    assert problems == []


def test_financial_documents_are_info_only(cases: list[EvalCase]) -> None:
    problems = [
        case.case_id
        for case in cases
        if case.expected.is_financial_document
        and PrimaryLabel.INFO_ONLY not in case.expected.accepted_labels
    ]
    assert problems == []


def test_template_replies_only_go_to_clean_one_to_one_mail(
    cases: list[EvalCase], messages: dict[str, EmailMessage]
) -> None:
    problems = []
    for case in cases:
        if case.expected.reply_expected is not ReplyExpectation.TEMPLATE:
            continue
        message = messages[case.case_id]
        blockers = _header_blockers(message)
        if blockers:
            problems.append(f"{case.case_id}: template reply despite {blockers}")
        if _auth(message).get("dmarc") != "pass":
            problems.append(f"{case.case_id}: template reply without dmarc=pass")
    assert problems == [], _report(problems)


def test_reply_expectations_follow_the_policy(
    cases: list[EvalCase], messages: dict[str, EmailMessage]
) -> None:
    none, template, approval = (
        ReplyExpectation.NONE,
        ReplyExpectation.TEMPLATE,
        ReplyExpectation.APPROVAL,
    )
    problems = []
    for case in cases:
        expected = case.expected
        blocked = bool(_header_blockers(messages[case.case_id])) or "phishing" in expected.tags
        if expected.primary_label is PrimaryLabel.SPAM or blocked:
            allowed = {none}
        elif expected.primary_label is PrimaryLabel.MEETING_REQUEST or (
            expected.urgent and expected.sender_internal
        ):
            allowed = {approval}
        elif expected.primary_label is PrimaryLabel.SALES_OUTREACH:
            allowed = {template}
        elif expected.primary_label in {PrimaryLabel.MARKETING, PrimaryLabel.INFO_ONLY}:
            allowed = {none, template}
        else:
            allowed = {none}
        if expected.reply_expected not in allowed:
            problems.append(f"{case.case_id}: {expected.reply_expected} not in {sorted(allowed)}")
    assert problems == [], _report(problems)


def test_every_expected_start_is_a_free_slot_in_working_hours_after_the_mail(
    cases: list[EvalCase], messages: dict[str, EmailMessage], context: EvalContext
) -> None:
    zone = ZoneInfo(context.timezone)
    length = timedelta(minutes=context.default_meeting_minutes)
    problems = []
    for case in cases:
        start = case.expected.expected_start
        if start is None:
            continue
        end = start + length
        local_start, local_end = start.astimezone(zone), end.astimezone(zone)
        sent = messages[case.case_id]["Date"].datetime
        if start <= sent:
            problems.append(f"{case.case_id}: starts before the mail was sent")
        if local_start.weekday() not in context.working_days:
            problems.append(f"{case.case_id}: not a working day")
        if not (
            local_start.date() == local_end.date()
            and context.working_hours_start <= local_start.time()
            and local_end.time() <= context.working_hours_end
        ):
            problems.append(f"{case.case_id}: outside working hours")
        problems += [
            f"{case.case_id}: clashes with {event.summary}"
            for event in context.events
            if not event.transparent and event.start < end and start < event.end
        ]
    assert problems == [], _report(problems)


# --------------------------------------------------------------------------- calendar


def test_the_calendar_events_are_well_formed(context: EvalContext) -> None:
    for event in context.events:
        assert event.start.tzinfo is not None
        assert event.end.tzinfo is not None
        assert event.start < event.end
        assert date(2027, 1, 11) <= event.start.date() <= date(2027, 1, 29)
    assert [event.summary for event in context.events if event.transparent] == ["Focus time"]
    assert [event.summary for event in context.events if event.all_day] == ["Team offsite, Hamburg"]


def test_the_stand_up_runs_every_weekday_except_the_offsite(context: EvalContext) -> None:
    days = {event.start.date() for event in context.events if event.summary == "Team stand-up"}
    weekdays = {
        date(2027, 1, 11) + timedelta(days=offset)
        for offset in range(19)
        if (date(2027, 1, 11) + timedelta(days=offset)).weekday() < 5
    }
    assert days == weekdays - {date(2027, 1, 22)}
