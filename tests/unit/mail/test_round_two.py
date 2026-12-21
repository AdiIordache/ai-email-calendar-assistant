"""Round 2 decisions: every Reply-To address, clickable targets, disagreeing body parts,
and size limits. The attacks they answer are in test_qa_open_decisions.py."""

from __future__ import annotations

import pytest

from assistant.domain.models import Link

from ._signal_support import signals_of
from ._support import parse

_IP = "http://198.51.100.7/login"


def _html(markup: str) -> bytes:
    return f"From: a@example.org\nContent-Type: text/html; charset=utf-8\n\n{markup}".encode()


def _links(markup: str) -> list[Link]:
    return parse(_html(markup)).links


# --------------------------------------------------------------------------- reply-to


@pytest.mark.parametrize(
    ("reply_to", "expected", "mismatch"),
    [
        ("anna@example.org", "anna@example.org", False),
        ("anna@example.org, bob@mail.example.org", "anna@example.org", False),
        ("anna@example.org,", "anna@example.org", False),
        ("anna@example.org, collect@evil.test, b@other.test", "collect@evil.test", True),
        ("anna@example.org\nReply-To: collect@evil.test", "collect@evil.test", True),
        ("Team: anna@example.org, collect@evil.test;", "collect@evil.test", True),
        # An address we cannot read may still be one for the reader's mail client.
        ("anna@example.org, collect@evil.test.", "<>", True),
        ("collect@evil.test., x@evil.test", "x@evil.test", True),
    ],
)
def test_reply_to_is_the_first_address_outside_the_sender_domain(
    reply_to: str, expected: str, mismatch: bool
) -> None:
    email = parse(f"From: anna@example.org\nReply-To: {reply_to}\n\nx".encode())
    assert (email.reply_to, signals_of(email).reply_to_mismatch) == (expected, mismatch)


# --------------------------------------------------------------------------- links


def test_area_and_form_targets_are_links() -> None:
    markup = (
        '<map><area href="https://a.example/map" alt="Our shop"></map>'
        '<form action="https://a.example/form"><button formaction="https://a.example/b">Go</button>'
        '<input type="submit" formaction="https://a.example/i"></form><form action=""></form>'
    )
    assert _links(markup) == [
        Link(url="https://a.example/map", text="Our shop"),
        Link(url="https://a.example/form"),
        Link(url="https://a.example/b"),
        Link(url="https://a.example/i"),
    ]


@pytest.mark.parametrize(
    ("base", "href", "url"),
    [
        ("https://a.example/x/", "login", "https://a.example/x/login"),
        ("https://a.example/x/", "/login", "https://a.example/login"),
        ("https://a.example/x/", "?q=1", "https://a.example/x/?q=1"),
        ("https://a.example/x/", "//b.example/y", "//b.example/y"),
        ("https://a.example/x/", "https://b.example/y", "https://b.example/y"),
        ("https://a.example/x/", "https:login", "https://a.example/x/login"),
        ("https://a.example/x/", "javascript:go()", "javascript:go()"),
        ("https:\\\\a.example\\x\\", "login", "https://a.example/x/login"),
        ("//a.example/x/", "login", "//a.example/x/login"),
        ("/x/", "login", "login"),  # no host to resolve against
        ("http://[bad/", "login", "login"),
    ],
)
def test_relative_links_are_resolved_against_the_base(base: str, href: str, url: str) -> None:
    markup = f'<head><base href="{base}"></head><a href="{href}">Go</a>'
    assert _links(markup) == [Link(url=url, text="Go")]


def test_only_the_first_base_with_a_target_counts() -> None:
    markup = (
        '<base target="_blank"><base href="https://a.example/"><base href="https://b.example/">'
        '<a href="x">Go</a>'
    )
    assert _links(markup) == [Link(url="https://a.example/x", text="Go")]


def test_a_huge_base_is_not_copied_into_every_link() -> None:
    base = f"http://{'u' * 5_000}@198.51.100.7/"
    email = parse(_html(f'<base href="{base}"><a href="a">A</a><a href="b">B</a>'))
    assert [link.url for link in email.links] == [base, "a", "b"]
    assert f"ip_host:{base}" in signals_of(email).suspicious_links


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "JaVaScRiPt:alert(1)",
        " java\tscript:alert(1)",
        "data:text/html,<h1>Log in</h1>",
        "file:///etc/passwd",
        "file://198.51.100.7/share",
        "vbscript:x",
    ],
)
def test_targets_that_run_or_open_local_content_are_suspicious(url: str) -> None:
    email = parse(_html(f"<a href='{url}'>Open</a>"))
    findings = signals_of(email).suspicious_links
    assert f"dangerous_scheme:{email.links[0].url}" in findings


@pytest.mark.parametrize("url", ["tel:+4930123", "cid:part1", "#top", "https://a.example/data:x"])
def test_harmless_targets_are_not_flagged_for_their_scheme(url: str) -> None:
    assert signals_of(parse(_html(f'<a href="{url}">Go</a>'))).suspicious_links == []
