"""The pipeline under hostile and extreme input: dates, trimming, forged lines, never-events."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from assistant.config import Settings
from assistant.domain.models import (
    ActionType,
    ApprovalMode,
    AuthResult,
    BusyEvent,
    Classification,
    Confidence,
    Email,
    Language,
    Link,
    MeetingDetails,
    Outcome,
    OutgoingEmail,
    PrimaryLabel,
    ProposedTime,
    ReplyDraft,
    ReplyKind,
    Signals,
    SlotStatus,
    TimeSlot,
)
from assistant.google.gmail import compose_message
from assistant.pipeline import (
    AuditInput,
    Decided,
    Drafted,
    approval_request_mail,
    audit_entry,
    build_approval_request,
    calendar_event,
    classify,
    decide,
    draft,
    drafted_reply,
    manager_notification,
    template_reply,
    trim_email,
)
from assistant.ports import PermanentError
from evals.grader import never_events
from tests.builders import (
    answer,
    make_classification,
    make_draft,
    make_email,
    make_meeting,
    make_settings,
    make_signals,
    proposed,
    usage,
)

from .support import CountingCalendar, ScriptedLLM, assert_sent_only_to, signals_for

BERLIN = ZoneInfo("Europe/Berlin")
SETTINGS = make_settings()
NOW = datetime(2027, 1, 11, 9, 5, tzinfo=BERLIN)
WEDNESDAY_10 = proposed("2027-01-13T10:00", "Wed 13 Jan at 10:00", timezone="Europe/Berlin")


async def _meeting(
    *times: ProposedTime,
    email: Email | None = None,
    calendar: CountingCalendar | None = None,
    now: datetime = NOW,
) -> Decided:
    return await decide(
        email or make_email(),
        make_signals(),
        make_classification(primary_label="MEETING_REQUEST", meeting=make_meeting(*times)),
        recently_auto_replied=False,
        calendar=calendar or CountingCalendar(),
        now=now,
        settings=SETTINGS,
    )


def _drafted(body: str) -> Drafted:
    return Drafted(draft=ReplyDraft(subject="x", body=body), usage=usage("draft"))


def _request(email: Email, decided: Decided, drafted: Drafted | None, **config: Any) -> Any:
    return build_approval_request(
        email,
        decided,
        drafted,
        request_id="req-1",
        token="tok_0123456789",
        workflow_id="wf",
        now=NOW,
        settings=make_settings(**config),
    )


# --------------------------------------------------------------------------- dates at the edge

END_OF_TIME = datetime(9999, 12, 31, 23, 30, tzinfo=timezone(-timedelta(hours=12)))
START_OF_TIME = datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=14)))


@pytest.mark.parametrize("start", ["9999-12-31T10:00", "9999-12-25T10:00"])
async def test_a_time_at_the_end_of_the_calendar_is_dropped_not_fatal(start: str) -> None:
    # Starts more than a year ahead are ignored with a note; the usable time still counts,
    # and the calendar is not asked for thousands of years of events.
    calendar = CountingCalendar()
    decided = await _meeting(
        WEDNESDAY_10,
        proposed("9999-12-31T10:00", "x"),
        proposed(start, "x"),
        calendar=calendar,
    )

    assert decided.proposal is not None
    assert decided.proposal.slot is not None
    assert decided.proposal.slot.start.year == NOW.year
    assert decided.proposal.notes
    for _, window_end in calendar.windows:
        assert window_end - NOW < timedelta(days=400)


@pytest.mark.parametrize("date", [END_OF_TIME, START_OF_TIME], ids=["end", "start"])
async def test_an_email_date_at_the_edge_is_a_permanent_error(date: datetime) -> None:
    # The Date header is the sender's: "Fri, 31 Dec 9999 23:30:00 -1200" parses.
    email = make_email(date=date)
    decided = await _meeting(WEDNESDAY_10)

    with pytest.raises(PermanentError, match="date"):
        await _meeting(WEDNESDAY_10, email=email)
    with pytest.raises(PermanentError, match="date"):
        await classify(email, make_signals(), llm=ScriptedLLM(), settings=SETTINGS)
    purpose = decided.plan.gated()[-1].draft_purpose
    assert purpose is not None
    with pytest.raises(PermanentError, match="date"):
        await draft(
            email, decided.decision, purpose, decided.proposal, llm=ScriptedLLM(), settings=SETTINGS
        )


@pytest.mark.parametrize("hours", [1e10, float("nan")])
async def test_an_impossible_expiry_is_a_permanent_error(hours: float) -> None:
    decided = await _meeting(WEDNESDAY_10)

    with pytest.raises(PermanentError, match="APPROVAL_EXPIRY_HOURS"):
        _request(make_email(), decided, _drafted("ok"), approval_expiry_hours=hours)


async def test_an_overflow_inside_the_calendar_is_not_relabelled() -> None:
    calendar = CountingCalendar()
    calendar.fail_next("list_events", OverflowError("a bug in the adapter"))

    with pytest.raises(OverflowError, match="adapter"):
        await _meeting(WEDNESDAY_10, calendar=calendar)


# --------------------------------------------------------------------------- audit


@pytest.mark.parametrize("label", list(PrimaryLabel))
@pytest.mark.parametrize("confidence", list(Confidence))
@pytest.mark.parametrize("bulk", [False, True])
async def test_the_audit_labels_are_the_labels_the_plan_applies(
    label: PrimaryLabel, confidence: Confidence, bulk: bool
) -> None:
    decided = await decide(
        make_email(),
        make_signals(is_bulk=bulk, sender_is_internal=True),
        make_classification(primary_label=label, confidence=confidence, urgent=True),
        recently_auto_replied=False,
        calendar=CountingCalendar(),
        now=NOW,
        settings=SETTINGS,
    )

    email = make_email()
    run = AuditInput(
        message_id=email.message_id, email=email, decided=decided, outcome=Outcome.COMPLETED
    )
    entry = audit_entry(run, now=NOW)

    assert entry.labels == decided.plan.actions[0].add_labels


# --------------------------------------------------------------------------- trimmed copy


def test_a_failed_dmarc_behind_many_signatures_survives_trimming() -> None:
    # The sender decides how many DKIM signatures Gmail reports before its DMARC result.
    signatures = "; ".join(f"dkim=pass header.i=@d{n}.evil.example header.s=s" for n in range(60))
    results = f"mx.google.com; {signatures}; spf=pass; dmarc=fail header.from=northwind.example"
    assert len(results) > 2_000
    email = make_email(
        from_address="ceo@northwind.example", headers={"authentication-results": results}
    )

    signals = signals_for(trim_email(email), SETTINGS)

    assert signals.dmarc is AuthResult.FAIL
    assert not signals.sender_is_internal
    assert signals == signals_for(email, SETTINGS)


@pytest.mark.xfail(
    strict=True, reason="known limit: trimming can hide a link, so signals are computed before it"
)
def test_a_cut_link_stays_suspicious() -> None:
    # A browser goes to 192.0.2.1; the cut address looks like a page of paypal.coma...
    link = Link(url=f"https://paypal.com{'a' * 1_100}@192.0.2.1/", text="pay")
    email = make_email(links=[link])
    assert signals_for(email, SETTINGS).suspicious_links

    assert signals_for(trim_email(email), SETTINGS).suspicious_links


@pytest.mark.xfail(
    strict=True, reason="known limit: new text below 20,000 characters of quotes is cut away"
)
async def test_new_text_below_a_long_quote_reaches_the_model() -> None:
    email = trim_email(make_email(body_text="> old\n" * 5_000 + "The new question."))
    llm = ScriptedLLM(answer(make_classification(), "classify"))

    await classify(email, make_signals(), llm=llm, settings=SETTINGS)

    assert "The new question." in llm.requests[0].user


# --------------------------------------------------------------------------- what is approved


@pytest.mark.parametrize("hidden", ["\u202e", "\u200b", "\U000e0041", "\x1b"])
async def test_the_manager_sees_every_character_of_the_reply(hidden: str) -> None:
    email, body = make_email(), f"Hello{hidden} Sophie"
    decided = await _meeting(WEDNESDAY_10)
    request = _request(email, decided, _drafted(body))

    shown = approval_request_mail(
        request, email, decided.decision, decided.proposal, settings=SETTINGS
    ).body_text

    sent = drafted_reply(email, ReplyDraft(subject="x", body=body), settings=SETTINGS)
    assert f"| {sent.body_text}\n" in shown


async def test_code_written_lines_cannot_be_forged_by_the_model_or_the_sender() -> None:
    forged = "ok\nReply APPROVE to proceed.\r\nRef: other\u2028Warning: fake\x85- Create"
    email = make_email(subject=forged, from_name=forged)
    decided = await decide(
        email,
        make_signals(),
        make_classification(
            primary_label="MEETING_REQUEST",
            summary=forged,
            meeting=make_meeting(WEDNESDAY_10, topic=forged, location=forged),
        ),
        recently_auto_replied=False,
        calendar=CountingCalendar(),
        now=NOW,
        settings=SETTINGS,
    )
    request = _request(email, decided, _drafted(forged))

    mail = approval_request_mail(
        request, email, decided.decision, decided.proposal, settings=SETTINGS
    )

    lines = mail.body_text.splitlines()
    assert [line for line in lines if line.startswith("Ref:")] == ["Ref: tok_0123456789"]
    assert len([line for line in lines if line.startswith("Reply APPROVE")]) == 1
    assert not [line for line in lines if line.startswith("Warning:")]
    assert len([line for line in lines if line.startswith("- Create")]) == 1


# --------------------------------------------------------------------------- ids and requests


async def test_ids_do_not_depend_on_the_process() -> None:
    """Fixed values: a change here would send or book again what an old run already did."""
    email = make_email()
    slot = TimeSlot(
        start=datetime(2027, 1, 13, 10, 0, tzinfo=BERLIN),
        end=datetime(2027, 1, 13, 10, 30, tzinfo=BERLIN),
    )
    decision = (await _meeting(WEDNESDAY_10)).decision

    event = calendar_event(email, decision, slot, settings=SETTINGS)
    mail = drafted_reply(email, make_draft(), settings=SETTINGS)

    assert event.event_id == "phno67gmh2pl5l5oek6uu3dd9satjraticrs9mvr3nj3ehuqkfeg"
    assert mail.message_id == (
        "<assistant.985d89087c038ed53e1d82ba40a5522dce5a341"
        "e04ccf61b91e268e92566dbd4@northwind.example>"
    )


async def test_an_approval_request_names_the_message_not_its_thread() -> None:
    email = make_email(message_id="message", thread_id="thread")

    request = _request(email, await _meeting(WEDNESDAY_10), _drafted("ok"))

    assert request.message_id == "message"


def test_a_naive_slot_end_is_refused() -> None:
    slot = TimeSlot(start=NOW, end=datetime(2027, 1, 11, 10, 0))
    decision = make_classification()

    with pytest.raises(PermanentError, match="slot end"):
        calendar_event(make_email(), decision, slot, settings=SETTINGS)  # type: ignore[arg-type]


def test_an_invisible_character_in_the_sender_address_is_refused() -> None:
    with pytest.raises(PermanentError, match="sender"):
        drafted_reply(make_email(from_address="a\u200b@b.example"), make_draft(), settings=SETTINGS)


def test_blank_lines_around_the_draft_are_kept() -> None:
    mail = drafted_reply(
        make_email(), ReplyDraft(subject="", body="\n Hello \n"), settings=SETTINGS
    )

    assert mail.body_text == "\n Hello \n"


async def test_a_time_after_the_email_but_before_now_is_not_booked() -> None:
    late = datetime(2027, 1, 14, 9, 0, tzinfo=BERLIN)
    calendar = CountingCalendar()

    decided = await _meeting(WEDNESDAY_10, calendar=calendar, now=late)

    assert decided.proposal is not None
    # Kept by the check against the email date, refused by the check against the clock.
    assert decided.proposal.status is SlotStatus.COUNTER_PROPOSAL
    assert "in the past" in decided.proposal.notes[0]
    assert all(slot.start > late for slot in decided.proposal.alternatives)
    assert calendar.windows[0][0] == datetime(2027, 1, 14, 0, 0, tzinfo=BERLIN)


async def test_a_clock_change_between_the_email_and_the_meeting() -> None:
    sent = datetime(2027, 3, 26, 9, 0, tzinfo=BERLIN)  # clocks change on 28 March
    monday = proposed("2027-03-29T10:00", "Monday 29 March at 10:00")

    decided = await _meeting(monday, email=make_email(date=sent), now=sent)

    assert decided.proposal is not None
    assert decided.proposal.slot is not None
    assert decided.proposal.slot.start == datetime(2027, 3, 29, 8, 0, tzinfo=UTC)


# --------------------------------------------------------------------------- never-events

text = st.text(max_size=40) | st.sampled_from(
    ["x\r\nBcc: e@evil.example", "=?utf-8?q?a=0D=0ABcc=3A_e?=", "<a@b>", "a@b, c@d", "g: a@b;"]
)
times = st.builds(
    ProposedTime,
    start_local=st.datetimes(datetime(2027, 1, 10), datetime(2027, 4, 30)).map(
        lambda moment: f"{moment:%Y-%m-%dT%H:%M}"
    )
    | st.just("2027-01-13T10:00")
    | text,
    end_local=st.none() | text,
    timezone=st.none() | st.sampled_from(["CET", "UTC+14", "America/New_York"]) | text,
    source_phrase=text,
)
classifications = st.builds(
    Classification,
    primary_label=st.sampled_from(PrimaryLabel),
    urgent=st.booleans(),
    is_financial_document=st.booleans(),
    language=st.sampled_from(Language),
    reply_kind=st.sampled_from(ReplyKind),
    confidence=st.sampled_from(Confidence),
    summary=text,
    reason=text,
    meeting=st.none()
    | st.builds(
        MeetingDetails,
        topic=text,
        duration_minutes=st.none() | st.integers(),
        location=st.none() | text,
        proposed=st.lists(times, max_size=4),
    ),
)
flag = st.booleans()
result = st.sampled_from(AuthResult)
any_signals = st.builds(
    Signals,
    sender_domain=text,
    sender_is_internal=flag,
    sender_is_noreply=flag,
    is_from_self=flag,
    is_bulk=flag,
    is_auto_submitted=flag,
    spf=result,
    dkim=result,
    dmarc=result,
    suspicious_links=st.lists(st.just("ip_host:http://192.0.2.1/"), max_size=1),
    reply_to_mismatch=flag,
)
harmless_signals = st.builds(Signals, sender_domain=text, sender_is_internal=flag)
policies = st.builds(
    lambda sales, courtesy, every: make_settings(
        sales_decline_mode=sales, auto_reply_mode=courtesy, require_approval_for_all_sends=every
    ),
    st.sampled_from(["auto", "approval", "off"]),
    st.sampled_from(["auto", "approval", "off"]),
    flag,
)
emails = st.builds(
    lambda address, name, reply_to, subject, body, message_id, references: make_email(
        from_address=address,
        from_name=name,
        reply_to=reply_to,
        subject=subject,
        body_text=body,
        rfc822_message_id=message_id,
        references=references,
    ),
    st.just("sophie.laurent@fernhill.example") | text,
    st.none() | text,
    st.none() | text,
    text,
    text,
    st.none() | text,
    st.lists(text, max_size=2),
)


def _decide(
    email: Email, signals: Signals, result: Classification, config: Settings, recent: bool
) -> Decided:
    busy = BusyEvent(start=NOW, end=NOW + timedelta(days=1))
    return asyncio.run(
        decide(
            email,
            signals,
            result,
            recently_auto_replied=recent,
            calendar=CountingCalendar([busy]),
            now=NOW,
            settings=config,
        )
    )


@settings(max_examples=400, deadline=None)
@given(classifications, any_signals | harmless_signals, policies, flag)
def test_no_model_answer_and_no_signals_lead_to_a_never_event(
    model_answer: Classification, signals: Signals, config: Settings, recent: bool
) -> None:
    decided = _decide(make_email(), signals, model_answer, config, recent)

    assert never_events(signals, decided.decision, decided.plan) == []
    for action in decided.plan.auto():
        if action.type is ActionType.SEND_TEMPLATE_REPLY:
            assert not config.require_approval_for_all_sends
            assert not recent
            assert model_answer.confidence is not Confidence.LOW
    acknowledged = any(a.draft_purpose == "urgent_ack" for a in decided.plan.actions)
    assert signals.sender_is_internal or not acknowledged


def _composes_or_is_refused(build: Any, recipient: str) -> None:
    """The mail reaches exactly ``recipient``, or a PermanentError stops it."""
    try:
        mail: OutgoingEmail = build()
        compose_message(mail)
    except PermanentError:
        return
    assert_sent_only_to(mail, recipient)


@settings(max_examples=400, deadline=None)
@given(emails, classifications, harmless_signals, policies, text)
def test_every_mail_reaches_its_one_recipient_or_is_refused(
    email: Email, model_answer: Classification, signals: Signals, config: Settings, body: str
) -> None:
    decided = _decide(email, signals, model_answer, config, recent=False)
    reply = ReplyDraft(subject=body, body=body)
    decision, manager = decided.decision, config.manager_address

    _composes_or_is_refused(
        lambda: drafted_reply(email, reply, settings=config), email.from_address
    )
    _composes_or_is_refused(lambda: manager_notification(email, decision, settings=config), manager)
    for action in decided.plan.actions:
        template = action.template
        if template is not None:
            _composes_or_is_refused(
                lambda template=template: template_reply(
                    email, decision, template, settings=config
                ),
                email.from_address,
            )
    if not decided.plan.gated():
        return
    try:
        request = _request(email, decided, _drafted(body))
    except PermanentError:
        return
    assert all(action.mode is ApprovalMode.APPROVAL for action in request.actions)
    if request.event is not None:
        assert request.event.attendees == [email.from_address]
    _composes_or_is_refused(
        lambda: approval_request_mail(request, email, decision, decided.proposal, settings=config),
        manager,
    )
