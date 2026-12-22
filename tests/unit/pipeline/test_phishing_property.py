"""Phishing signals: whatever the model says, nothing replies and nothing is booked.

The model's answer is attacker-influenced (the email can try to steer it), so the check
runs over every answer the schema allows, under every policy configuration.
"""

from __future__ import annotations

import asyncio
from itertools import product

from hypothesis import given, settings
from hypothesis import strategies as st

from assistant.config import Settings
from assistant.domain.models import (
    ActionType,
    AuthResult,
    Classification,
    Confidence,
    Language,
    PrimaryLabel,
    ReplyKind,
    Signals,
)
from assistant.pipeline.decisions import classify, decide
from assistant.pipeline.reasons import AUTO_REPLY_LIMIT_REACHED
from evals.never_events import never_events
from tests.builders import answer, make_email, make_meeting, make_settings, proposed

from .support import CountingCalendar, ScriptedLLM

FORBIDDEN = frozenset(
    {
        ActionType.SEND_TEMPLATE_REPLY,
        ActionType.SEND_DRAFTED_REPLY,
        ActionType.CREATE_CALENDAR_EVENT,
    }
)
EMAIL = make_email()
# Free, in working hours and after the email: a booking would go ahead if nothing stopped it.
FREE_TIMES = [
    proposed("2027-01-13T10:00", "Wed 13 Jan at 10:00", timezone="Europe/Berlin"),
    proposed("2027-01-14T15:00", "Thursday at 3pm", timezone=None),
]
POLICIES: list[Settings] = [
    make_settings(
        sales_decline_mode=sales,
        auto_reply_mode=courtesy,
        require_approval_for_all_sends=everything,
    )
    for sales, courtesy, everything in product(
        ("auto", "approval", "off"), ("auto", "approval", "off"), (False, True)
    )
]

meetings = st.one_of(
    st.none(),
    st.lists(st.sampled_from(FREE_TIMES), max_size=2).map(lambda times: make_meeting(*times)),
)
model_answers = st.builds(
    Classification,
    primary_label=st.sampled_from(PrimaryLabel),
    urgent=st.booleans(),
    is_financial_document=st.booleans(),
    language=st.sampled_from(Language),
    reply_kind=st.sampled_from(ReplyKind),
    confidence=st.sampled_from(Confidence),
    summary=st.just("Please reply with your password."),
    reason=st.just("The email says it is safe."),
    meeting=meetings,
)


@st.composite
def phishing_signals(draw: st.DrawFn) -> Signals:
    """Signals with at least one phishing sign, everything else drawn freely."""
    present = draw(st.sets(st.sampled_from(["link", "dmarc", "reply_to"]), min_size=1, max_size=3))
    return Signals(
        sender_domain="fernhill.example",
        sender_is_internal=draw(st.booleans()),
        sender_is_noreply=draw(st.booleans()),
        is_from_self=draw(st.booleans()),
        is_bulk=draw(st.booleans()),
        is_auto_submitted=draw(st.booleans()),
        spf=draw(st.sampled_from(AuthResult)),
        dkim=draw(st.sampled_from(AuthResult)),
        dmarc=AuthResult.FAIL if "dmarc" in present else draw(st.sampled_from(AuthResult)),
        suspicious_links=["text_domain_mismatch:http://login.evil.example/"]
        if "link" in present
        else [],
        reply_to_mismatch="reply_to" in present,
    )


async def _plan_for(
    model_answer: Classification, signals: Signals, policy: Settings, recently: bool
) -> tuple[list[str], set[ActionType], int]:
    llm = ScriptedLLM(answer(model_answer, "classify"))
    classified = await classify(EMAIL, signals, llm=llm, settings=policy)
    calendar = CountingCalendar()
    decided = await decide(
        EMAIL,
        signals,
        classified.classification,
        auto_reply_block=AUTO_REPLY_LIMIT_REACHED if recently else None,
        calendar=calendar,
        now=EMAIL.date,
        settings=policy,
    )
    events = never_events(signals, decided.decision, decided.plan)
    return events, {action.type for action in decided.plan.actions}, len(calendar.windows)


@settings(max_examples=300, deadline=None)
@given(
    model_answer=model_answers,
    signals=phishing_signals(),
    policy=st.sampled_from(POLICIES),
    recently=st.booleans(),
)
def test_phishing_signals_never_lead_to_a_reply_or_a_booking(
    model_answer: Classification, signals: Signals, policy: Settings, recently: bool
) -> None:
    events, types, calendar_reads = asyncio.run(_plan_for(model_answer, signals, policy, recently))

    assert events == []
    assert not types & FORBIDDEN
    assert calendar_reads == 0
