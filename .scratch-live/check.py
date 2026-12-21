"""Fetch every dashboard page from the running uvicorn and check status, headers and HTML."""

from __future__ import annotations

import http.client
import sys
import time
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup
from prometheus_client.parser import text_string_to_metric_families

BASE = f"http://127.0.0.1:{sys.argv[1]}"
TOKENS = ["tok-live-pending-7a7a7a", "tok-live-approved-8b8b8b", "tok-live-expired-9c9c9c"]
CSP = (
    "default-src 'none'; style-src 'self'; img-src 'self'; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'"
)
IDS = [
    "18c2f0a1b2c3d401",
    "18c2f0a1b2c3d402",
    "18c2f0a1b2c3d403",
    "18c2f0a1b2c3d404",
    "odd%2Fid with space/and?query#frag",
    "line\nbreak-id",
]

CASES: list[tuple[str, str, int]] = [
    ("GET", "/", 200),
    ("HEAD", "/", 200),
    ("GET", "/emails", 200),
    ("GET", "/emails?page=2", 200),
    ("GET", "/emails?outcome=failed", 200),
    ("GET", "/emails?label=URGENT", 200),
    ("GET", "/emails?outcome=completed&label=INFO_ONLY", 200),
    *(("GET", "/emails/" + quote(i, safe=""), 200) for i in IDS),
    ("GET", "/emails/unknown-id", 404),
    ("GET", "/emails/" + quote("<script>alert(9)</script>", safe=""), 404),
    ("GET", "/emails?page=0", 400),
    ("GET", "/emails?label=%3Cscript%3E", 400),
    ("GET", "/approvals", 200),
    ("GET", "/healthz", 200),
    ("GET", "/readyz", 200),
    ("GET", "/metrics", 200),
    ("GET", "/static/dashboard.css", 200),
    ("GET", "/docs", 404),
    ("GET", "/openapi.json", 404),
    ("POST", "/", 405),
    ("DELETE", "/emails/18c2f0a1b2c3d401", 405),
    ("OPTIONS", "/approvals", 405),
]


def wait_until_up(client: httpx.Client) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            if client.get("/healthz").status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.25)
    raise SystemExit("dashboard did not come up")


def check(client: httpx.Client, method: str, path: str, status: int) -> list[str]:
    problems: list[str] = []
    response = client.request(method, path)
    if response.status_code != status:
        problems.append(f"status {response.status_code}, wanted {status}")
    h = response.headers
    if h.get("content-security-policy") != CSP:
        problems.append("CSP missing or different")
    if h.get("x-content-type-options") != "nosniff":
        problems.append("nosniff missing")
    if h.get("referrer-policy") != "no-referrer":
        problems.append("referrer-policy missing")
    if not path.startswith("/static/") and h.get("cache-control") != "no-store":
        problems.append("cache-control no-store missing")
    if any(token in response.text for token in TOKENS):
        problems.append("approval token in body")
    ctype = h.get("content-type", "")
    if method == "GET" and ctype.startswith("text/html"):
        page = BeautifulSoup(response.text, "html.parser")
        if page.find("script") or page.find("img") or page.find("form"):
            problems.append("injected element")
        if any(a.lower().startswith("on") for el in page.find_all(True) for a in el.attrs):
            problems.append("event handler attribute")
        for anchor in page.find_all("a"):
            href = str(anchor["href"])
            if not (href.startswith("/") and not href.startswith("//")) and not href.startswith(
                "http://localhost:8080/namespaces/default/workflows/"
            ):
                problems.append(f"odd link {href!r}")
        if page.find("footer") is None or "Read-only, local access only." not in page.text:
            problems.append("footer missing")
    if path == "/metrics":
        families = {f.name for f in text_string_to_metric_families(response.text)}
        wanted = {
            "assistant_emails",
            "assistant_pending_approvals",
            "assistant_model_tokens",
            "assistant_last_email_timestamp_seconds",
        }
        if not wanted <= families:
            problems.append(f"metrics missing {wanted - families}")
    if method == "HEAD" and response.content:
        problems.append("HEAD returned a body")
    print(f"{method:7} {path[:60]!r:64} {response.status_code} {ctype[:40]:40} {'OK' if not problems else problems}")
    return problems


def raw_head(port: int) -> None:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("HEAD", "/")
    response = conn.getresponse()
    body = response.read()
    print(f"raw HEAD /: {response.status}, content-length {response.getheader('content-length')}, body bytes {len(body)}")
    conn.close()


def main() -> None:
    with httpx.Client(base_url=BASE, timeout=20) as client:
        wait_until_up(client)
        problems = [p for case in CASES for p in check(client, *case)]
        raw_head(int(sys.argv[1]))
        overview = BeautifulSoup(client.get("/").text, "html.parser")
        print("overview tiles:", {t["id"]: t.select_one(".tile-value").text for t in overview.select(".tile")})
        detail = BeautifulSoup(client.get("/emails/18c2f0a1b2c3d404").text, "html.parser")
        print("hostile h1:", repr(detail.h1.get_text()))
        print("hostile trace:", detail.select_one(".trace a")["href"])
        print("metrics sample:", [l for l in client.get("/metrics").text.splitlines() if l.startswith("assistant_pending") or l.startswith("assistant_last")])
    print("problems:", problems or "none")


main()
