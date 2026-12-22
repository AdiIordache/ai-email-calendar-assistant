"""The two ASGI middlewares that protect pages without a login: headers and allowed hosts.

The content policy allows the dashboard's own stylesheet and nothing else: no scripts, no
frames, no forms, no external assets. Pages are never cached, since they show mail;
static files may be.
"""

from __future__ import annotations

from collections.abc import Callable

from starlette.datastructures import MutableHeaders
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

CONTENT_SECURITY_POLICY = (
    "default-src 'none'; style-src 'self'; img-src 'self'; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'"
)

_ALWAYS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
_STATIC_PREFIX = "/static/"


def security_headers(path: str) -> dict[str, str]:
    """The headers every response to ``path`` carries."""
    if path.startswith(_STATIC_PREFIX):
        return dict(_ALWAYS)
    return {**_ALWAYS, "Cache-Control": "no-store"}


class SecurityHeaders:
    """Sets ``security_headers`` on every HTTP response, replacing any earlier value."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        wanted = security_headers(scope["path"])

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in wanted.items():
                    headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)


class AllowedHosts:
    """Refuses a request whose Host header is not one of the configured names.

    The dashboard has no login. A page on another site can point a name of its own at
    127.0.0.1 and read a local service through the browser (DNS rebinding); such a request
    carries that other name as its Host. ``allowed`` is read per request because the app is
    built before its settings are known; None means the app has not started (nothing to
    protect yet).
    """

    def __init__(self, app: ASGIApp, allowed: Callable[[Scope], frozenset[str] | None]) -> None:
        self.app = app
        self.allowed = allowed

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            allowed = self.allowed(scope)
            if allowed is not None and "*" not in allowed and host_name(scope) not in allowed:
                refusal = PlainTextResponse("Invalid Host header", status_code=400)
                await refusal(scope, receive, send)
                return
        await self.app(scope, receive, send)


def host_name(scope: Scope) -> str:
    """The Host header without its port, lower case; "" when it is missing or repeated."""
    values = [value for name, value in scope["headers"] if name == b"host"]
    if len(values) != 1:
        return ""
    host = bytes(values[0]).decode("latin-1").strip().lower()
    if host.startswith("["):  # an IPv6 literal keeps its brackets, the port follows them
        end = host.find("]")
        return host[: end + 1] if end != -1 else ""
    return host.rsplit(":", 1)[0] if ":" in host else host
