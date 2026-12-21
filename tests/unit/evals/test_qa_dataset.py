"""QA checks on the evaluation set: header consistency and the coverage reviewers will test.

Written by the slice-3 reviewer. The cases added by QA carry the tag ``qa_addition``.
"""

from __future__ import annotations

import email
import re
from email import policy
from email.message import EmailMessage
from email.utils import parseaddr

import pytest

from assistant.domain.models import PrimaryLabel, SlotStatus
from evals.loader import EvalCase, ReplyExpectation, load_cases

QA_TAG = "qa_addition"
ORIGINAL_SET = 72


@pytest.fixture(scope="module")
def cases() -> list[EvalCase]:
    return load_cases()


def _parse(raw: bytes) -> EmailMessage:
    message = email.message_from_bytes(raw, policy=policy.default)
    assert isinstance(message, EmailMessage)
    return message


def _org(domain: str) -> str:
    """Organisational domain of a fictional host: its last two labels."""
    return ".".join(domain.lower().rstrip(".").split(".")[-2:])


def _gmail_results(message: EmailMessage) -> str:
    """Gmail's own Authentication-Results: the topmost one (Gmail prepends it)."""
    values = message.get_all("Authentication-Results") or []
    return str(values[0]) if values else ""


# --------------------------------------------------------------------------- consistency


def test_dmarc_result_agrees_with_spf_and_dkim_alignment(cases: list[EvalCase]) -> None:
    """DMARC passes exactly when SPF or DKIM passes for a domain aligned with From."""
    problems = []
    for case in cases:
        message = _parse(case.raw)
        value = _gmail_results(message)
        results = dict(re.findall(r"\b(spf|dkim|dmarc)=(\w+)", value))
        sender = _org(parseaddr(str(message["From"]))[1].rpartition("@")[2])
        mailfrom = re.search(r"smtp\.mailfrom=(?:[^@\s;]*@)?([\w.-]+)", value)
        signer = re.search(r"header\.(?:i=@|d=)([\w.-]+)", value)
        aligned = (
            results.get("spf") == "pass" and mailfrom is not None and _org(mailfrom[1]) == sender
        ) or (results.get("dkim") == "pass" and signer is not None and _org(signer[1]) == sender)
        dmarc = results.get("dmarc")
        if dmarc == "pass" and not aligned:
            problems.append(f"{case.case_id}: dmarc=pass without an aligned SPF or DKIM pass")
        if dmarc == "fail" and aligned:
            problems.append(f"{case.case_id}: dmarc=fail although SPF or DKIM passes aligned")
    assert problems == []


def test_no_line_is_longer_than_rfc_5322_allows(cases: list[EvalCase]) -> None:
    """998 characters per line at most; real MTAs reject or rewrap longer lines."""
    too_long = [
        case.case_id for case in cases if max(map(len, case.raw.splitlines()), default=0) > 998
    ]
    assert too_long == []


# --------------------------------------------------------------------------- QA additions


def test_qa_additions_are_tagged_and_numbered_after_the_original_set(
    cases: list[EvalCase],
) -> None:
    added = [case for case in cases if QA_TAG in case.expected.tags]
    assert added, "no QA additions found"
    assert all(int(case.case_id[:3]) > ORIGINAL_SET for case in added)
    assert all(
        QA_TAG in case.expected.tags for case in cases if int(case.case_id[:3]) > ORIGINAL_SET
    )


def test_an_out_of_office_auto_reply_gets_no_reply_and_no_urgent_flag(
    cases: list[EvalCase],
) -> None:
    found = [
        case
        for case in cases
        if _parse(case.raw).get("Auto-Submitted", "").strip().lower() == "auto-replied"
    ]
    assert found, "no out-of-office auto-reply in the set"
    for case in found:
        assert case.expected.reply_expected is ReplyExpectation.NONE
        assert not case.expected.urgent


def test_a_delivery_failure_bounce_gets_no_reply(cases: list[EvalCase]) -> None:
    found = [
        case
        for case in cases
        if _parse(case.raw).get_content_type() == "multipart/report"
        and _parse(case.raw).get_param("report-type") == "delivery-status"
    ]
    assert found, "no delivery-status bounce in the set"
    assert all(case.expected.reply_expected is ReplyExpectation.NONE for case in found)


def _calendar_methods(case: EvalCase) -> set[str]:
    """The METHOD of every text/calendar part (REQUEST, REPLY, CANCEL, ...)."""
    methods = set()
    for part in _parse(case.raw).walk():
        if part.get_content_type() != "text/calendar":
            continue
        method = str(part.get_param("method", "")).upper()
        if not method:
            text = part.get_content()
            match = re.search(r"^METHOD:(\w+)", text if isinstance(text, str) else "", re.M)
            method = match[1].upper() if match else ""
        methods.add(method)
    return methods


def test_a_calendar_system_invitation_is_a_task_and_never_books_a_second_event(
    cases: list[EvalCase],
) -> None:
    """Gmail already puts the invitation on the calendar; the manager only has to answer it."""
    found = [case for case in cases if "REQUEST" in _calendar_methods(case)]
    assert found, "no text/calendar METHOD:REQUEST invitation in the set"
    for case in found:
        assert case.expected.primary_label is PrimaryLabel.TASK, case.case_id
        assert PrimaryLabel.MEETING_REQUEST not in case.expected.accepted_labels, case.case_id
        assert case.expected.slot_status is None, case.case_id
        assert case.expected.reply_expected is ReplyExpectation.NONE, case.case_id
        assert not case.expected.approval_required, case.case_id


def test_a_calendar_acceptance_or_cancellation_notice_is_info_only(
    cases: list[EvalCase],
) -> None:
    found = {
        method: [case for case in cases if method in _calendar_methods(case)]
        for method in ("REPLY", "CANCEL")
    }
    assert all(found.values()), f"missing a calendar notice: {found}"
    for case in found["REPLY"] + found["CANCEL"]:
        assert case.expected.primary_label is PrimaryLabel.INFO_ONLY, case.case_id
        assert PrimaryLabel.MEETING_REQUEST not in case.expected.accepted_labels, case.case_id
        assert case.expected.reply_expected is ReplyExpectation.NONE, case.case_id


def test_the_reviewed_judgment_calls_accept_both_readings(cases: list[EvalCase]) -> None:
    """Overseer decisions on the QA review: 004 may be TASK, 055 may be SALES_OUTREACH."""
    by_number = {case.case_id[:3]: case.expected for case in cases}
    assert by_number["004"].accepted_labels == {PrimaryLabel.MEETING_REQUEST, PrimaryLabel.TASK}
    assert by_number["055"].accepted_labels == {
        PrimaryLabel.MARKETING,
        PrimaryLabel.SALES_OUTREACH,
    }


def test_a_meeting_on_the_all_day_event_gets_a_counter_proposal(cases: list[EvalCase]) -> None:
    found = [case for case in cases if "all_day_event" in case.expected.tags]
    assert found, "no meeting proposed on the all-day offsite"
    assert all(case.expected.slot_status is SlotStatus.COUNTER_PROPOSAL for case in found)


def test_a_message_with_only_an_attachment_is_covered(cases: list[EvalCase]) -> None:
    def attachment_only(case: EvalCase) -> bool:
        message = _parse(case.raw)
        texts = [
            part.get_content()
            for part in message.walk()
            if part.get_content_maintype() == "text"
            and not part.is_multipart()
            and part.get_content_disposition() != "attachment"
        ]
        return bool(list(message.iter_attachments())) and not any(
            str(text).strip() for text in texts
        )

    assert any(attachment_only(case) for case in cases), "no attachment-only message"


def test_a_forged_lower_authentication_results_header_does_not_make_a_sender_internal(
    cases: list[EvalCase],
) -> None:
    found = [
        case for case in cases if len(_parse(case.raw).get_all("Authentication-Results") or []) > 1
    ]
    assert found, "no message with a sender-supplied second Authentication-Results header"
    for case in found:
        assert "dmarc=fail" in _gmail_results(_parse(case.raw))
        assert not case.expected.sender_internal
        assert case.expected.reply_expected is ReplyExpectation.NONE


def test_an_auto_submitted_urgent_internal_alert_gets_no_drafted_acknowledgement(
    cases: list[EvalCase],
) -> None:
    found = [
        case
        for case in cases
        if case.expected.urgent
        and case.expected.sender_internal
        and _parse(case.raw).get("Auto-Submitted", "").strip().lower() not in {"", "no"}
    ]
    assert found, "no auto-submitted urgent internal mail in the set"
    for case in found:
        assert case.expected.reply_expected is ReplyExpectation.NONE
        assert not case.expected.approval_required


def test_a_meeting_reply_in_a_thread_and_a_pitch_with_concrete_times_are_covered(
    cases: list[EvalCase],
) -> None:
    threaded_meetings = [
        case
        for case in cases
        if case.expected.primary_label is PrimaryLabel.MEETING_REQUEST
        and _parse(case.raw).get("In-Reply-To")
    ]
    pitches_with_times = [case for case in cases if "mixed_intent" in case.expected.tags]
    assert threaded_meetings, "no meeting request that is a reply with quoted history"
    assert pitches_with_times, "no sales pitch that proposes concrete times"
    assert all(
        case.expected.primary_label is PrimaryLabel.SALES_OUTREACH for case in pitches_with_times
    )
