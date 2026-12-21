"""QA: what is hidden and where a link goes must be read the way a browser reads the HTML.

Dropping an element the reader can see removes its links from every link signal, and
keeping one the reader cannot see hands hidden text to the model.
"""

from __future__ import annotations

import pytest

from assistant.domain.models import Email, Link

from ._signal_support import signals_of
from ._support import parse

_IP = "http://198.51.100.7/login"


def _html(markup: str) -> Email:
    head = "From: a@example.com\nContent-Type: text/html; charset=utf-8\n\n"
    return parse(f"{head}{markup}".encode())


def test_a_repeated_href_keeps_the_first_value_as_browsers_do() -> None:
    email = _html(f'<a href="{_IP}" href="https://bank.example/">Log in</a>')
    assert email.links == [Link(url=_IP, text="Log in")]
    assert signals_of(email).suspicious_links == [f"ip_host:{_IP}"]


def test_a_repeated_style_that_hides_first_hides_the_element() -> None:
    email = _html('<p>Visible</p><div style="display:none" style="color:red">Injected</div>')
    assert email.body_text == "Visible"


def test_a_repeated_style_that_hides_second_does_not_hide_the_element() -> None:
    email = _html(f'<div style="color:red" style="display:none"><a href="{_IP}">x</a></div>')
    assert email.links == [Link(url=_IP, text="x")]


@pytest.mark.parametrize(
    "style",
    [
        "display:none; display:block",
        "display:none !important; display:block !important",
        "visibility:hidden; visibility:visible",
        "opacity:0; opacity:1",
        "font-size:0; font-size:14px",
    ],
)
def test_a_later_declaration_overrides_an_earlier_hiding_one(style: str) -> None:
    email = _html(f'<p>Visible</p><div style="{style}">Shown <a href="{_IP}">here</a></div>')
    assert email.body_text == "Visible\nShown here"
    assert signals_of(email).suspicious_links == [f"ip_host:{_IP}"]


@pytest.mark.parametrize(
    "style",
    [
        "display:block; display:none",
        "display:none !important; display:block",
        "/* a comment */display:none",
        "color:red;/*;*/display:none",
        "opacity:0%",
    ],
)
def test_the_declaration_that_wins_the_cascade_hides_the_element(style: str) -> None:
    assert _html(f'<p>Visible</p><div style="{style}">Injected</div>').body_text == "Visible"


def test_an_inline_display_overrides_the_hidden_attribute() -> None:
    email = _html(f'<p>Visible</p><div hidden style="display:block"><a href="{_IP}">here</a></div>')
    assert email.body_text == "Visible\nhere"
    assert email.links == [Link(url=_IP, text="here")]


@pytest.mark.parametrize("style", ["", "color:red", "display:none", "visibility:visible"])
def test_the_hidden_attribute_hides_unless_display_is_set(style: str) -> None:
    assert _html(f'<p>Visible</p><p hidden style="{style}">Injected</p>').body_text == "Visible"


@pytest.mark.parametrize(
    "style",
    [
        "dis play:none",
        "dis/**/play:none",
        "display:no ne",
        "font-size:0 px",
        "font-size:0foo",
        "opacity:0px",
    ],
)
def test_an_invalid_declaration_hides_nothing(style: str) -> None:
    # Browsers drop invalid declarations, so the element and its links stay visible.
    email = _html(f'<p>Visible</p><div style="{style}">Shown <a href="{_IP}">here</a></div>')
    assert email.body_text == "Visible\nShown here"
