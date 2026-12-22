"""Ask the slot finder about one slot."""

from __future__ import annotations

from datetime import UTC, datetime

from assistant.config import SchedulingConfig
from assistant.domain.models import BusyEvent, SlotStatus, TimeSlot
from assistant.scheduling.slots import propose_slot

LONG_AGO = datetime(2000, 1, 1, tzinfo=UTC)


def is_accepted(
    slot: TimeSlot, busy: list[BusyEvent], config: SchedulingConfig, *, now: datetime = LONG_AGO
) -> bool:
    """Whether the slot finder takes the slot when it is the only one proposed."""
    proposal = propose_slot([slot], busy, now=now, config=config)
    assert proposal.slot in (slot, None)
    return proposal.status is SlotStatus.PROPOSED_FREE
