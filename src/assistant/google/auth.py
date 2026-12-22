"""Google OAuth: the scopes, credentials from the environment, and the one-time consent step.

The worker never runs a browser flow. It builds credentials from the refresh token in
``GOOGLE_REFRESH_TOKEN``; ``python -m assistant.google.auth`` (``make auth``) runs the
installed-app loopback flow once and prints that line for ``.env``.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from typing import Any, Final, Protocol

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from assistant.config import Settings, get_settings
from assistant.google.transport import authorized_http
from assistant.ports import PermanentError

# Together these cover history.list, messages.list with q, labels.create, messages.send,
# messages.modify, events.list and events.insert.
SCOPES: Final[tuple[str, ...]] = (
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar.events",
)

AUTH_URI: Final = "https://accounts.google.com/o/oauth2/auth"
TOKEN_URI: Final = "https://oauth2.googleapis.com/token"  # noqa: S105 (an endpoint, not a secret)

_CONSENT_SCREEN_REMINDER: Final = (
    'Before you continue: the OAuth consent screen of the Google Cloud project must be "In '
    'production". A refresh token created while the app is in "Testing" expires after 7 days.'
)


def _require(settings: Settings, *field_names: str) -> None:
    """Raise PermanentError naming every listed setting that is empty."""
    missing = [name.upper() for name in field_names if not str(getattr(settings, name)).strip()]
    if missing:
        raise PermanentError(
            f"Missing environment variable(s): {', '.join(missing)}. Set them in .env."
        )


def build_credentials(settings: Settings) -> Credentials:
    """User credentials from the stored refresh token; the access token is fetched on first use."""
    _require(settings, "google_client_id", "google_client_secret", "google_refresh_token")
    return Credentials(  # type: ignore[no-untyped-call]  # google-auth leaves __init__ untyped
        token=None,
        refresh_token=settings.google_refresh_token.strip(),
        token_uri=TOKEN_URI,
        client_id=settings.google_client_id.strip(),
        client_secret=settings.google_client_secret.strip(),
        scopes=list(SCOPES),
    )


def build_gmail_service(settings: Settings) -> Any:
    """The Gmail v1 discovery client. Uses the discovery document bundled with the library.

    Its transport never sends a write twice by itself (see ``transport``): a send whose
    connection drops is reported, and the side-effect ledger decides what happens next.
    """
    http = authorized_http(build_credentials(settings))
    return build("gmail", "v1", http=http, cache_discovery=False)


def build_calendar_service(settings: Settings) -> Any:
    """The Calendar v3 discovery client. Uses the discovery document bundled with the library.

    The library's own transport is enough here, although it may repeat an insert whose
    connection dropped: the event carries its own id, so Google answers the repeat with 409.
    """
    return build("calendar", "v3", credentials=build_credentials(settings), cache_discovery=False)


# --------------------------------------------------------------------------- consent step


class _ObtainedCredentials(Protocol):
    @property
    def refresh_token(self) -> str | None: ...


class ConsentFlow(Protocol):
    """The part of ``InstalledAppFlow`` the consent step uses."""

    def run_local_server(
        self, *, port: int, access_type: str, prompt: str
    ) -> _ObtainedCredentials: ...


FlowFactory = Callable[[dict[str, Any], Sequence[str]], ConsentFlow]


def _consent_failure_help(error_name: str) -> str:
    if error_name == "AccessDeniedError":
        return (
            "Sign-in was not completed: access was declined in the browser.\n"
            "Run this step again and, in the browser:\n"
            "  1. choose the mailbox account the assistant should work on;\n"
            '  2. on the "Google hasn\'t verified this app" page click "Advanced", then '
            '"Go to <app name> (unsafe)" (not "Back to safety");\n'
            "  3. tick BOTH access boxes (Gmail and Calendar), then Continue.\n"
            "If the account is not allowed to use the app, add it as a test user or publish "
            "the consent screen to production."
        )
    return (
        f"Sign-in did not complete ({error_name}). Check GOOGLE_CLIENT_ID and "
        "GOOGLE_CLIENT_SECRET (a Desktop-app OAuth client), that the Gmail and Calendar APIs "
        "are enabled in the project, and run this step again."
    )


def main(*, settings: Settings | None = None, flow_factory: FlowFactory | None = None) -> int:
    """Run the consent flow once and print ``GOOGLE_REFRESH_TOKEN=...``; 0 on success, else 1."""
    if settings is None:
        settings = get_settings()
    if flow_factory is None:
        flow_factory = InstalledAppFlow.from_client_config
    try:
        _require(settings, "google_client_id", "google_client_secret")
    except PermanentError as exc:
        print(exc, file=sys.stderr)
        return 1

    print(_CONSENT_SCREEN_REMINDER)
    client_config = {
        "installed": {
            "client_id": settings.google_client_id.strip(),
            "client_secret": settings.google_client_secret.strip(),
            "auth_uri": AUTH_URI,
            "token_uri": TOKEN_URI,
            "redirect_uris": ["http://localhost"],
        }
    }
    flow = flow_factory(client_config, list(SCOPES))
    try:
        # access_type=offline asks for a refresh token; prompt=consent makes Google issue a
        # new one even when this client was authorised before.
        credentials = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    except Exception as exc:  # the OAuth library raises many unrelated error classes here
        # The error text can carry the authorisation response, so only its class is shown.
        print(_consent_failure_help(type(exc).__name__), file=sys.stderr)
        return 1
    if not credentials.refresh_token:
        print(
            "Google returned no refresh token. Remove the app's access at "
            "https://myaccount.google.com/permissions and run this step again.",
            file=sys.stderr,
        )
        return 1

    print("Add this line to .env (it is a secret: do not commit it):")
    print(f"GOOGLE_REFRESH_TOKEN={credentials.refresh_token}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
