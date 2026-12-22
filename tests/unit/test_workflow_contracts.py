"""The shared workflow contract stays importable without Temporal and round-trips as JSON."""

import sys
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from assistant.domain.models import ApprovalVerdict
from assistant.workflows import contracts


def test_contract_module_does_not_import_temporal() -> None:
    assert "temporalio" not in contracts.__dict__
    assert not any(name.startswith("temporalio") for name in vars(contracts))
    assert sys.modules[contracts.__name__] is contracts


def test_approval_decision_round_trips() -> None:
    decision = contracts.ApprovalDecision(
        request_id="r1",
        verdict=ApprovalVerdict.APPROVE,
        reply_message_id="m2",
        received_at=datetime(2027, 1, 4, 9, 0, tzinfo=UTC),
    )
    assert contracts.ApprovalDecision.model_validate_json(decision.model_dump_json()) == decision


@pytest.mark.parametrize("received_at", ["2027-01-11T09:00:00+01:00", "2027-01-11T08:00:00Z"])
def test_the_signal_of_a_run_that_already_waits_still_loads_and_keeps_its_json(
    received_at: str,
) -> None:
    payload = (
        '{"request_id":"r1","verdict":"approve","reply_message_id":"reply-1",'
        f'"received_at":"{received_at}"}}'
    )

    decision = contracts.ApprovalDecision.model_validate_json(payload)

    assert decision.received_at == datetime(2027, 1, 11, 8, 0, tzinfo=UTC)
    assert decision.model_dump_json() == payload


def test_a_decision_without_a_time_zone_is_refused() -> None:
    with pytest.raises(ValidationError, match="timezone"):
        contracts.ApprovalDecision(
            request_id="r1",
            verdict=ApprovalVerdict.APPROVE,
            reply_message_id="m2",
            received_at=datetime(2027, 1, 4, 9, 0),
        )
