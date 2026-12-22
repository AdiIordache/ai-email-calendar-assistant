"""The shared workflow contract stays importable without Temporal and round-trips as JSON."""

import sys
from datetime import UTC, datetime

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
