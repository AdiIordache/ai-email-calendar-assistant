"""``python -m assistant.report``: print what the assistant did, and end (``make report``).

It only reads the database, over connections that cannot write.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import logging
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from assistant.config import Settings, setting_problems
from assistant.domain.models import ApprovalStatus
from assistant.monitoring.service_levels import WINDOW_HOURS, Records
from assistant.monitoring.text import cleaner
from assistant.monitoring.totals import WINDOW
from assistant.ports import PermanentError, Store, TransientError
from assistant.report.content import Section, build_report, to_json
from assistant.report.text import render
from assistant.resilience.rules import BreakerStatus
from assistant.store.breakers import PostgresBreakerStore
from assistant.store.postgres import PostgresStore, create_pool

DEFAULT_EMAILS = 20
MAX_EMAILS = 200


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    # The pool logs each failed connection by itself; the one line below says it once.
    logging.getLogger("psycopg").addHandler(logging.NullHandler())
    now = datetime.now(UTC)
    try:
        settings = _load_settings()
        records, circuits = asyncio.run(_read(settings.database_url, now))
    except (PermanentError, TransientError) as error:
        print(f"FAILED   report: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    report = build_report(
        records,
        circuits,
        sections={Section(arguments.section)} if arguments.section else set(Section),
        limit=arguments.limit,
        clean=cleaner(settings),
        now=now,
    )
    if arguments.json:
        return _write(to_json(report))
    return _write(render(report, ZoneInfo(settings.manager_timezone)))


async def read_records(store: Store, now: datetime) -> Records:
    """What the report is about. An email that is under way for longer than the longest window
    counts as given up: its run was ended by hand."""
    since = now - timedelta(hours=max(WINDOW_HOURS))
    return Records(
        entries=await store.list_audit(limit=WINDOW),
        requests=await store.list_approvals(limit=WINDOW),
        pending=await store.list_approvals(ApprovalStatus.PENDING),
        unfinished=await store.unfinished_since(since, WINDOW),
    )


async def _read(database_url: str, now: datetime) -> tuple[Records, Mapping[str, BreakerStatus]]:
    pool = await create_pool(database_url, read_only=True, max_size=1)
    try:
        records = await read_records(PostgresStore(pool), now)
        return records, await PostgresBreakerStore(pool).snapshot()
    finally:
        await pool.close()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m assistant.report",
        description="Print the recent emails, the service levels and the connection states.",
    )
    parser.add_argument(
        "--limit",
        type=_email_count,
        default=DEFAULT_EMAILS,
        metavar="N",
        help=f"how many emails to list, 1 to {MAX_EMAILS} (default {DEFAULT_EMAILS})",
    )
    parser.add_argument("--section", choices=[s.value for s in Section], help="only this section")
    parser.add_argument("--json", action="store_true", help="one JSON document instead of text")
    return parser


def _email_count(text: str) -> int:
    if text.isdecimal() and 1 <= int(text) <= MAX_EMAILS:
        return int(text)
    raise argparse.ArgumentTypeError(f"must be a number from 1 to {MAX_EMAILS}")


def _load_settings() -> Settings:
    """The settings, or a ``PermanentError`` naming each wrong variable, never its value."""
    try:
        return Settings()
    except ValidationError as error:
        raise PermanentError("; ".join(setting_problems(error))) from None


def _write(text: str) -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        # A terminal that cannot show a letter gets its code instead of an error.
        sys.stdout.reconfigure(errors="backslashreplace")
    try:
        print(text, flush=True)
    except BrokenPipeError:  # the reader, such as ``head``, has seen enough
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    return 0


if __name__ == "__main__":
    sys.exit(main())
