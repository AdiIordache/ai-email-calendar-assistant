"""Security headers on every response, as a plain ASGI middleware.

The policy allows the dashboard's own stylesheet and nothing else: no scripts, no
frames, no forms, no external assets. Pages are never cached, since they show mail;
static files may be.
"""

from __future__ import annotations

from starlette.datastructures import MutableHeaders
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
