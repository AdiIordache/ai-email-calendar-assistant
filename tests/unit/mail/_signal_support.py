"""Helper shared by the signal tests."""

from __future__ import annotations

from assistant.domain.models import Email, Signals
from assistant.mail.signals import compute_signals

INTERNAL_DOMAINS = ("example.com",)
OWN_ADDRESS = "manager@example.com"


def signals_of(
    email: Email,
    *,
    internal_domains: tuple[str, ...] = INTERNAL_DOMAINS,
    own_address: str = OWN_ADDRESS,
) -> Signals:
    return compute_signals(email, internal_domains=list(internal_domains), own_address=own_address)
