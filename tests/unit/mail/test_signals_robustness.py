"""compute_signals never fails, whatever the sender put in the message."""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from assistant.domain.models import Link

from ._signal_support import signals_of
from ._support import make_email, parse

_URL_PIECES = st.sampled_from(
    ["http://", "https:", "//", "\\", "@", "[", "]", ":", "%", "xn--", ".", "/", "\u3002", "0x"]
)
_URLISH = st.lists(st.one_of(_URL_PIECES, st.text(max_size=8)), max_size=8).map("".join)
_HEADER_NAMES = st.sampled_from(
    ["authentication-results", "auto-submitted", "precedence", "list-id", "x-autoreply"]
)


@settings(deadline=None)
@given(
    from_address=_URLISH,
    reply_to=st.one_of(st.none(), _URLISH),
    headers=st.dictionaries(_HEADER_NAMES, st.text(max_size=120), max_size=5),
    links=st.lists(st.builds(Link, url=_URLISH, text=_URLISH), max_size=6),
)
def test_arbitrary_input_never_raises(
    from_address: str, reply_to: str | None, headers: dict[str, str], links: list[Link]
) -> None:
    email = make_email(from_address=from_address, reply_to=reply_to, headers=headers, links=links)
    signals = signals_of(email)
    assert all(":" in finding for finding in signals.suspicious_links)


@settings(deadline=None)
@given(st.binary(max_size=1500))
def test_any_parsed_message_gives_signals(raw: bytes) -> None:
    signals_of(parse(raw))
