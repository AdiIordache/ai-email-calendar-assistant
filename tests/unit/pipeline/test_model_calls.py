"""classify and draft: one model call each, built and parsed by the prompt module."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from assistant.domain.models import (
    ActionPlan,
    Decision,
    DraftPurpose,
    PrimaryLabel,
    SlotProposal,
    SlotStatus,
    TimeSlot,
)
from assistant.llm.prompts import build_classify_request, build_draft_request
from assistant.pipeline.decisions import Classified, Decided, Drafted, classify, draft
from assistant.ports import NotFoundError, PermanentError, TransientError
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

from .support import ScriptedLLM

SETTINGS = make_settings()


def _decision(**overrides: object) -> Decision:
    values: dict[str, object] = {
        "primary_label": PrimaryLabel.MEETING_REQUEST,
        "urgent": False,
        "is_financial_document": False,
        "language": "en",
        "reply_kind": "none",
        "summary": "Sophie asks for a call.",
    }
    return Decision.model_validate(values | overrides)


def _free_slot() -> SlotProposal:
    start = datetime(2027, 1, 13, 9, 0, tzinfo=UTC)
    slot = TimeSlot(start=start, end=start + timedelta(minutes=30))
    return SlotProposal(status=SlotStatus.PROPOSED_FREE, slot=slot)


# --------------------------------------------------------------------------- classify


async def test_classify_sends_the_prompt_modules_request_and_returns_the_parsed_answer() -> None:
    email, signals = make_email(), make_signals()
    expected = make_classification(primary_label="MEETING_REQUEST", meeting=make_meeting())
    llm = ScriptedLLM(answer(expected, "classify"))

    result = await classify(email, signals, llm=llm, settings=SETTINGS)

    assert llm.requests == [
        build_classify_request(
            email, signals, manager_name="Dana Weber", manager_timezone="Europe/Berlin"
        )
    ]
    assert result == Classified(classification=expected, usage=usage("classify"))


async def test_classify_uses_the_configured_manager_name_and_zone() -> None:
    settings = make_settings(manager_name="Jonas Becker", manager_timezone="America/New_York")
    llm = ScriptedLLM(answer(make_classification(), "classify"))

    await classify(make_email(), make_signals(), llm=llm, settings=settings)

    assert "Manager: Jonas Becker" in llm.requests[0].user
    assert "America/New_York" in llm.requests[0].user


async def test_classify_accepts_enum_values_in_any_case_like_the_parser_does() -> None:
    data = make_classification().model_dump(mode="json") | {"primary_label": "task"}
    llm = ScriptedLLM(answer(data, "classify"))

    result = await classify(make_email(), make_signals(), llm=llm, settings=SETTINGS)

    assert result.classification.primary_label is PrimaryLabel.TASK


async def test_classify_rejects_an_answer_that_does_not_fit_the_schema() -> None:
    data = make_classification().model_dump(mode="json") | {"primary_label": "SHOPPING"}
    llm = ScriptedLLM(answer(data, "classify"))

    with pytest.raises(PermanentError, match="Classification"):
        await classify(make_email(), make_signals(), llm=llm, settings=SETTINGS)


@pytest.mark.parametrize(
    "error",
    [TransientError("rate limited"), PermanentError("bad request"), NotFoundError("gone")],
    ids=["transient", "permanent", "not-found"],
)
async def test_classify_lets_model_errors_through_unchanged(error: Exception) -> None:
    llm = ScriptedLLM(error)

    with pytest.raises(type(error)) as raised:
        await classify(make_email(), make_signals(), llm=llm, settings=SETTINGS)

    assert raised.value is error


# --------------------------------------------------------------------------- draft


async def test_draft_sends_the_prompt_modules_request_and_returns_the_parsed_draft() -> None:
    email, decision, proposal = make_email(), _decision(), _free_slot()
    expected = make_draft()
    llm = ScriptedLLM(answer(expected, "draft"))

    result = await draft(
        email, decision, DraftPurpose.MEETING_CONFIRM, proposal, llm=llm, settings=SETTINGS
    )

    assert llm.requests == [
        build_draft_request(
            email,
            decision,
            DraftPurpose.MEETING_CONFIRM,
            proposal=proposal,
            manager_name="Dana Weber",
            manager_timezone="Europe/Berlin",
        )
    ]
    assert result == Drafted(draft=expected, usage=usage("draft"))


async def test_draft_without_a_proposal_works_for_an_urgent_acknowledgement() -> None:
    llm = ScriptedLLM(answer(make_draft(), "draft"))

    result = await draft(
        make_email(),
        _decision(primary_label="TASK", urgent=True),
        DraftPurpose.URGENT_ACK,
        None,
        llm=llm,
        settings=SETTINGS,
    )

    assert result.draft == make_draft()
    assert "URGENT_ACK" in llm.requests[0].user


async def test_draft_rejects_an_answer_that_does_not_fit_the_schema() -> None:
    llm = ScriptedLLM(answer({"subject": "Re: hello"}, "draft"))

    with pytest.raises(PermanentError, match="ReplyDraft"):
        await draft(
            make_email(),
            _decision(),
            DraftPurpose.MEETING_ASK_TIMES,
            None,
            llm=llm,
            settings=SETTINGS,
        )


@pytest.mark.parametrize(
    "error",
    [TransientError("timeout"), PermanentError("refused"), NotFoundError("gone")],
    ids=["transient", "permanent", "not-found"],
)
async def test_draft_lets_model_errors_through_unchanged(error: Exception) -> None:
    llm = ScriptedLLM(error)

    with pytest.raises(type(error)) as raised:
        await draft(
            make_email(),
            _decision(),
            DraftPurpose.MEETING_ASK_TIMES,
            None,
            llm=llm,
            settings=SETTINGS,
        )

    assert raised.value is error


# --------------------------------------------------------------------------- result types


def test_results_survive_a_json_round_trip_as_the_temporal_converter_does_it() -> None:
    start = datetime(2027, 1, 13, 10, 0, tzinfo=UTC)
    slot = TimeSlot(start=start, end=start + timedelta(minutes=30))
    results = [
        Classified(
            classification=make_classification(
                primary_label="MEETING_REQUEST",
                meeting=make_meeting(proposed("2027-01-13T10:00", "Wed 13 Jan at 10:00")),
            ),
            usage=usage("classify"),
        ),
        Decided(
            decision=_decision(),
            plan=ActionPlan(),
            proposal=SlotProposal(status=SlotStatus.PROPOSED_FREE, slot=slot, notes=["n"]),
        ),
        Decided(decision=_decision(), plan=ActionPlan(), proposal=None),
        Drafted(draft=make_draft(), usage=usage("draft")),
    ]

    for result in results:
        assert type(result).model_validate_json(result.model_dump_json()) == result
