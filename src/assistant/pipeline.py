"""The decision pipeline: one parsed email in, what should happen out.

Composes the tested pieces (signals, prompts, guardrails, policy, templates, approval
text, ids, time resolution, slot finder) into the functions that both the workflow
activities and the offline eval runner call, so the eval measures the same logic that
runs in production. The only side effects are the model call and the calendar read;
everything that leaves the system is built here, so recipients and headers are decided
by code in one place.
"""

from __future__ import annotations

from pydantic import BaseModel

from assistant.config import Settings
from assistant.domain.models import (
    ActionPlan,
    Classification,
    Decision,
    DraftPurpose,
    Email,
    ModelUsage,
    ReplyDraft,
    Signals,
    SlotProposal,
)
from assistant.llm.prompts import (
    build_classify_request,
    build_draft_request,
    parse_classification,
    parse_draft,
)
from assistant.ports import LLMClient

# --------------------------------------------------------------------------- results


class Classified(BaseModel):
    """The model's classification of one email and what the call cost."""

    classification: Classification
    usage: ModelUsage


class Decided(BaseModel):
    """The decision after guardrails, the action plan, and the slot found for a meeting."""

    decision: Decision
    plan: ActionPlan
    proposal: SlotProposal | None = None  # only for meeting requests that reach the slot finder


class Drafted(BaseModel):
    """A model-written reply, shown to the manager before anything is sent."""

    draft: ReplyDraft
    usage: ModelUsage


# --------------------------------------------------------------------------- model calls


async def classify(
    email: Email, signals: Signals, *, llm: LLMClient, settings: Settings
) -> Classified:
    """Model call 1. Errors from the model propagate unchanged (the caller retries)."""
    request = build_classify_request(
        email,
        signals,
        manager_name=settings.manager_name,
        manager_timezone=settings.manager_timezone,
    )
    response = await llm.complete(request)
    return Classified(classification=parse_classification(response), usage=response.usage)


async def draft(
    email: Email,
    decision: Decision,
    purpose: DraftPurpose,
    proposal: SlotProposal | None,
    *,
    llm: LLMClient,
    settings: Settings,
) -> Drafted:
    """Model call 2, only for an approval-gated reply. Errors propagate unchanged."""
    request = build_draft_request(
        email,
        decision,
        purpose,
        proposal=proposal,
        manager_name=settings.manager_name,
        manager_timezone=settings.manager_timezone,
    )
    response = await llm.complete(request)
    return Drafted(draft=parse_draft(response), usage=response.usage)
