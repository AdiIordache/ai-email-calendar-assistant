"""Hostile values from email and model never become markup, scripts or broken links.

Every assertion reads the parsed tree: which elements and attributes exist, where each
link points, and what text each cell holds.
"""

from __future__ import annotations

from urllib.parse import quote, urlsplit

import httpx
import pytest
from bs4 import BeautifulSoup
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from assistant.dashboard.present import display
from assistant.domain.models import (
    ActionRecord,
    ActionStatus,
    ActionType,
    ApprovalMode,
    AuditEntry,
    Outcome,
)
from assistant.store.memory import MemoryStore
from tests.unit.dashboard.builders import NOW, approval, audit_entry, usage
from tests.unit.dashboard.client import html, make_client, seed
from tests.unit.dashboard.pages import email_rows, field, find, text

TEMPORAL = "http://localhost:8080"
TRACE_PREFIX = f"{TEMPORAL}/namespaces/default/workflows/"

SCRIPT = "<script>alert(1)</script>"
ATTRIBUTE_BREAKOUT = '"><img src=x onerror=alert(1)>'
SINGLE_QUOTE_BREAKOUT = "' onmouseover='alert(1)' x='"
JS_URL = "javascript:alert(1)"
TABLE_BREAKOUT = "</td></tr></tbody></table><script>alert(1)</script>"
RTL = "invoice\u202egpj.exe"
LONG = "Q" * 10_000

HOSTILE_TEXTS = [SCRIPT, ATTRIBUTE_BREAKOUT, SINGLE_QUOTE_BREAKOUT, JS_URL, TABLE_BREAKOUT, RTL]

HOSTILE_IDS = [
    SCRIPT,
    "line\nbreak\r\nid",
    ATTRIBUTE_BREAKOUT,
    SINGLE_QUOTE_BREAKOUT,
    JS_URL,
    "//evil.example/x",
    "a/b?c=d#e f",
    "id\u202eexe.txt",
    "x" * 1000,  # the longest id the store takes
]

# Elements a page may contain: anything else would be injected.
ALLOWED_ELEMENTS = {
    "html", "head", "meta", "title", "link", "body", "header", "nav", "ul", "li", "a",
    "main", "footer", "h1", "h2", "p", "span", "div", "section", "table", "thead", "tbody",
    "tr", "th", "td", "time", "bdi", "code", "dl", "dt", "dd",
}  # fmt: skip


def hostile_entry(message_id: str = "msg-evil", **changes: object) -> AuditEntry:
    values: dict[str, object] = {
        "subject": SCRIPT + ATTRIBUTE_BREAKOUT + RTL,
        "from_address": f'"Evil{SINGLE_QUOTE_BREAKOUT}" <x@evil.example>{SCRIPT}',
        "summary": f'<a href="{JS_URL}">click</a>{TABLE_BREAKOUT}',
        "error": f"failed\u202e: {SCRIPT}{ATTRIBUTE_BREAKOUT}",
        "workflow_id": f"email-{ATTRIBUTE_BREAKOUT}/../{JS_URL}\u202e",
        "thread_id": SINGLE_QUOTE_BREAKOUT,
        "labels": ["TASK", SCRIPT, "URGENT"],
        "urgent": True,
        "outcome": Outcome.FAILED,
        "actions": [
            ActionRecord(
                type=ActionType.SEND_TEMPLATE_REPLY,
                mode=ApprovalMode.AUTO,
                status=ActionStatus.FAILED,
                detail=TABLE_BREAKOUT,
            )
        ],
        "model_usage": [
            usage(
                purpose=SCRIPT,
                provider=ATTRIBUTE_BREAKOUT,
                model=SINGLE_QUOTE_BREAKOUT,
                prompt_version=JS_URL,
            )
        ],
    }
    values.update(changes)
    return audit_entry(message_id, **values)


def assert_inert(response: httpx.Response) -> BeautifulSoup:
    """The page parses into only our own elements, attributes and links."""
    page = html(response)
    assert "\u202e" not in response.text
    for element in page.find_all(True):
        assert element.name in ALLOWED_ELEMENTS, element.name
        for attribute in element.attrs:
            assert not attribute.lower().startswith("on"), (element.name, attribute)
            assert attribute in {
                "lang", "charset", "name", "content", "rel", "href", "class", "id",
                "aria-label", "aria-current", "scope", "datetime",
            }, (element.name, attribute)  # fmt: skip
    for meta in page.find_all("meta"):
        assert "http-equiv" not in meta.attrs
    for link in page.find_all("link"):
        assert link["href"] == "/static/dashboard.css"
    for anchor in page.find_all("a"):
        assert_safe_href(str(anchor["href"]))
    return page


def assert_safe_href(href: str) -> None:
    """A link is a path on this site or a run in the Temporal UI, fully percent-encoded."""
    assert not any(char in href for char in " \"'<>\\\u202e"), href
    if href.startswith(TRACE_PREFIX):
        assert "/" not in href.removeprefix(TRACE_PREFIX)
        return
    parts = urlsplit(href)
    assert parts.scheme == "", href
    assert parts.netloc == "", href
    assert href.startswith("/"), href


@pytest.fixture
def hostile_store() -> MemoryStore:
    store = MemoryStore()
    seed(
        store,
        [hostile_entry("msg-evil"), *(hostile_entry(i, updated_at=NOW) for i in HOSTILE_IDS)],
        [
            approval("req-evil", message_id="msg-evil", workflow_id=SCRIPT, summary=SCRIPT),
            approval("req-js", message_id=JS_URL, token="tok-js-5e5e5e"),
        ],
    )
    return store


@pytest.mark.parametrize("path", ["/", "/emails", "/emails?label=TASK", "/approvals"])
def test_list_pages_stay_inert(hostile_store: MemoryStore, path: str) -> None:
    response = make_client(hostile_store, temporal_ui_url=TEMPORAL).get(path)

    assert response.status_code == 200
    assert_inert(response)


def test_every_row_keeps_its_seven_cells(hostile_store: MemoryStore) -> None:
    page = assert_inert(make_client(hostile_store).get("/emails"))

    rows = email_rows(page)
    assert len(rows) == 1 + len(HOSTILE_IDS)
    assert all(len(row.find_all("td")) == 7 for row in rows)


def test_hostile_text_is_shown_as_text_in_the_list(hostile_store: MemoryStore) -> None:
    page = assert_inert(make_client(hostile_store).get("/emails"))

    row = next(r for r in email_rows(page) if r.select_one("a.details[href='/emails/msg-evil']"))
    cells = row.find_all("td")
    assert text(cells[1]) == text_of(display(hostile_entry().from_address, 48))
    assert text(cells[2]) == text_of(display(hostile_entry().subject, 90))
    assert "[U+202E]" in text(cells[2])
    labels = [text(chip) for chip in cells[3].select(".chip")]
    assert labels == ["URGENT", "TASK", SCRIPT]


@pytest.mark.parametrize("message_id", ["msg-evil", *HOSTILE_IDS])
def test_every_detail_link_reaches_its_email(hostile_store: MemoryStore, message_id: str) -> None:
    client = make_client(hostile_store, temporal_ui_url=TEMPORAL)
    expected = "/emails/" + quote(message_id, safe="")

    hrefs = [str(a["href"]) for a in html(client.get("/emails")).select("a.details")]
    response = client.get(expected)

    assert expected in hrefs
    assert response.status_code == 200
    page = assert_inert(response)
    assert text(field(page, "Message id")) == text_of(display(message_id))


def test_the_detail_page_shows_every_hostile_value_in_full_as_text(
    hostile_store: MemoryStore,
) -> None:
    entry = hostile_entry()
    page = assert_inert(
        make_client(hostile_store, temporal_ui_url=TEMPORAL).get("/emails/msg-evil")
    )

    assert text(find(page, "h1")) == text_of(display(entry.subject))
    assert text(field(page, "From")) == text_of(display(entry.from_address))
    assert text(field(page, "Summary")) == text_of(display(entry.summary))
    assert text(field(page, "Error")) == text_of(display(entry.error or ""))
    assert text(field(page, "Thread id")) == text_of(display(entry.thread_id))
    assert text(field(page, "Workflow id")) == text_of(display(entry.workflow_id))
    assert "[U+202E]" in text(field(page, "Error"))
    assert page.title is not None
    assert text(page.title) == text_of(display(entry.subject, 80)) + " · Email assistant"


def test_the_trace_link_encodes_a_hostile_workflow_id_exactly(hostile_store: MemoryStore) -> None:
    entry = hostile_entry()
    page = assert_inert(
        make_client(hostile_store, temporal_ui_url=TEMPORAL).get("/emails/msg-evil")
    )

    trace = find(page, ".trace a")
    assert trace["href"] == TRACE_PREFIX + quote(entry.workflow_id, safe="")


def test_a_long_subject_is_cut_in_the_list_and_whole_on_its_page() -> None:
    store = MemoryStore()
    seed(store, [audit_entry("long", subject=LONG, from_address="a" * 500 + "@example.com")])
    client = make_client(store)

    (row,) = email_rows(html(client.get("/emails")))
    detail = html(client.get("/emails/long"))

    subject_cell, sender_cell = row.find_all("td")[2], row.find_all("td")[1]
    assert text(subject_cell) == "Q" * 89 + "…"
    assert len(text(sender_cell)) == 48
    assert text(find(detail, "h1")) == LONG


def test_an_unknown_hostile_id_is_never_reflected() -> None:
    hostile = quote(SCRIPT + ATTRIBUTE_BREAKOUT, safe="")

    response = make_client().get(f"/emails/{hostile}")

    assert response.status_code == 404
    assert_inert(response)
    assert "alert(1)" not in response.text
    assert "onerror" not in response.text


def test_a_hostile_path_is_never_reflected() -> None:
    response = make_client().get("/" + quote(SCRIPT, safe=""))

    assert response.status_code == 404
    assert_inert(response)
    assert "alert(1)" not in response.text


@pytest.mark.parametrize("base", ["javascript:alert(1)//", f'{TEMPORAL}/"><script>x</script>'])
def test_a_hostile_temporal_address_never_becomes_a_script_link(base: str) -> None:
    store = MemoryStore()
    seed(store, [audit_entry("msg-1")])

    response = make_client(store, temporal_ui_url=base).get("/emails/msg-1")

    page = html(response)
    assert page.find("script") is None
    for anchor in page.find_all("a"):
        assert not str(anchor["href"]).lower().startswith("javascript:")


# --------------------------------------------------------------------------- any text


_TEXT = st.text(
    alphabet=st.characters(exclude_categories=["Cs"], exclude_characters="\x00"), max_size=300
)
# Ids without "%": Starlette's TestClient decodes paths twice (uvicorn once), so "%25"
# would arrive as "%". Not "." or "..": no URL path segment can carry those (see report).
_IDS = _TEXT.map(lambda s: s.replace("%", "pct")).filter(lambda s: s not in {".", ".."})


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(subject=_TEXT, sender=_TEXT, summary=_TEXT, message_id=_IDS, workflow_id=_TEXT)
@example(subject=" ", sender="a", summary="b", message_id="m", workflow_id="w")
def test_any_text_renders_inert_and_reachable(
    subject: str, sender: str, summary: str, message_id: str, workflow_id: str
) -> None:
    store = MemoryStore()
    seed(
        store,
        [
            audit_entry(
                message_id,
                subject=subject,
                from_address=sender,
                summary=summary,
                workflow_id=workflow_id,
            )
        ],
    )
    client = make_client(store, temporal_ui_url=TEMPORAL)

    listing = assert_inert(client.get("/emails"))
    (href,) = [str(a["href"]) for a in listing.select("a.details")]
    detail = client.get(href)

    assert detail.status_code == 200
    page = assert_inert(detail)
    assert text(find(page, "h1")) == text_of(
        display(subject) if subject.strip() else "(no subject)"
    )
    assert text(field(page, "Message id")) == text_of(display(message_id))
    if workflow_id:
        assert find(page, ".trace a")["href"] == TRACE_PREFIX + quote(workflow_id, safe="")
    else:  # an email without a run, such as spam Gmail filed itself
        assert text(find(page, ".trace")) == "No workflow ran for this email."


def text_of(value: str) -> str:
    """``value`` with whitespace collapsed, as ``pages.text`` reads a cell."""
    return " ".join(value.split())
