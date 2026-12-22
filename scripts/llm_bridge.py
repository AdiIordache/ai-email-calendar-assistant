"""Answer the model calls queued by the development bridge (LLM_PROVIDER=bridge).

    python scripts/llm_bridge.py pending --out bridge/
        writes one <id>.json per pending request (id, purpose, schema_name, system, user,
        json_schema) and prints the count
    python scripts/llm_bridge.py answer --id ID --file answer.json --model NAME
        validates the JSON file against the request's schema and stores it as the answer
    python scripts/llm_bridge.py answer-dir --dir bridge/ --model NAME
        does the same for every <id>.answer.json in the folder
    python scripts/llm_bridge.py status
        prints the number of requests per status

The database comes from DATABASE_URL. An invalid answer is rejected with a non-zero exit code
and the validation error; the request then stays pending.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import psycopg

from assistant.config import Settings
from assistant.llm.bridge import (
    Connection,
    PendingRequest,
    count_by_status,
    list_pending,
    store_answer,
)
from assistant.ports import PermanentError, TransientError

ANSWER_SUFFIX = ".answer.json"


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(run(argv))


async def run(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        _check_folders(args)
        dsn = Settings().database_url
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
            match args.command:
                case "pending":
                    return await _pending(conn, args.out)
                case "answer":
                    return await _answer(conn, args.id, args.file, args.model)
                case "answer-dir":
                    return await _answer_dir(conn, args.dir, args.model)
                case _:  # status
                    return await _status(conn)
    except (PermanentError, TransientError) as exc:
        print(f"error: {exc}", file=sys.stderr)
    except psycopg.Error as exc:
        print(f"error: cannot use the database: {exc}", file=sys.stderr)
    return 1


def _check_folders(args: argparse.Namespace) -> None:
    """Folder mistakes are reported before the database is touched."""
    if args.command == "answer-dir" and not args.dir.is_dir():
        raise PermanentError(f"--dir {args.dir} is not a folder")
    if args.command == "pending" and args.out.exists() and not args.out.is_dir():
        raise PermanentError(f"--out {args.out} exists and is not a folder")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Answer model calls queued by the bridge.")
    commands = parser.add_subparsers(dest="command", required=True)
    pending = commands.add_parser("pending", help="export pending requests as JSON files")
    pending.add_argument("--out", type=Path, required=True, help="folder for the files")
    answer = commands.add_parser("answer", help="store the answer to one request")
    answer.add_argument("--id", required=True, help="request id")
    answer.add_argument("--file", type=Path, required=True, help="JSON file with the answer")
    answer.add_argument("--model", required=True, help="who or what wrote the answer")
    answer_dir = commands.add_parser("answer-dir", help=f"store every <id>{ANSWER_SUFFIX}")
    answer_dir.add_argument("--dir", type=Path, required=True, help="folder with the answers")
    answer_dir.add_argument("--model", required=True, help="who or what wrote the answers")
    commands.add_parser("status", help="count requests by status")
    return parser


async def _pending(conn: Connection, out: Path) -> int:
    pending = await list_pending(conn)
    await asyncio.to_thread(_write_requests, out, pending)
    print(f"{len(pending)} pending request(s) written to {out}")
    return 0


async def _answer(conn: Connection, rid: str, path: Path, model: str) -> int:
    data = await asyncio.to_thread(_read_answer, path)
    await store_answer(conn, rid, data, model=model)
    print(f"answered {rid}")
    return 0


async def _answer_dir(conn: Connection, folder: Path, model: str) -> int:
    """Store every answer in the folder; one that is refused does not stop the others."""
    paths = await asyncio.to_thread(lambda: sorted(folder.glob(f"*{ANSWER_SUFFIX}")))
    failures = 0
    for path in paths:
        rid = path.name.removesuffix(ANSWER_SUFFIX)
        try:
            data = await asyncio.to_thread(_read_answer, path)
            await store_answer(conn, rid, data, model=model)
        except PermanentError as exc:
            failures += 1
            print(f"{path.name}: error: {exc}", file=sys.stderr)
        else:
            print(f"answered {rid}")
    print(f"{len(paths) - failures} answered, {failures} failed")
    return 1 if failures else 0


async def _status(conn: Connection) -> int:
    for status, count in (await count_by_status(conn)).items():
        print(f"{status}: {count}")
    return 0


def _write_requests(out: Path, pending: list[PendingRequest]) -> None:
    try:
        out.mkdir(parents=True, exist_ok=True)
        for item in pending:
            text = json.dumps(item.to_json(), indent=2, ensure_ascii=False)
            (out / f"{item.id}.json").write_text(text + "\n", encoding="utf-8")
    except OSError as exc:
        raise PermanentError(f"cannot write to {out}: {exc.strerror or exc}") from exc


def _read_answer(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise PermanentError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise PermanentError(f"{path} is not valid JSON ({exc.msg})") from exc
    if not isinstance(data, dict):
        raise PermanentError(f"{path} must hold a JSON object")
    return data


if __name__ == "__main__":
    sys.exit(main())
