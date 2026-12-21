"""QA: the migration runner under real process concurrency and release mistakes."""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from assistant.ports import PermanentError
from assistant.store import migrate as migrate_module
from assistant.store.migrate import migrate
from assistant.store.postgres import PostgresStore, create_pool
from tests.unit.store.support import ScratchSchema, execute, fetch

pytestmark = pytest.mark.postgres

SETS = Path(__file__).parent / "migration_sets"
MIGRATIONS_DIR = Path(migrate_module.__file__).parent / "migrations"
PROCESSES = 8

_MIGRATE_DIRECTORY = """
import asyncio, sys
from pathlib import Path
from assistant.store.migrate import migrate
print(",".join(asyncio.run(migrate(sys.argv[1], directory=Path(sys.argv[2])))))
"""


async def run(*args: str, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        *args,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    async with asyncio.timeout(120):
        stdout, stderr = await process.communicate()
    assert process.returncode is not None
    return process.returncode, stdout.decode(), stderr.decode()


async def test_qa_eight_processes_starting_together_apply_the_schema_once(
    fresh_schema: ScratchSchema,
) -> None:
    env = {**os.environ, "DATABASE_URL": fresh_schema.dsn()}

    results = await asyncio.gather(
        *(run("-m", "assistant.store.migrate", env=env) for _ in range(PROCESSES))
    )

    assert [code for code, _, _ in results] == [0] * PROCESSES, [err for _, _, err in results]
    outputs = sorted(out.strip() for _, out, _ in results)
    # Exactly one process applies the whole set, each file once; the others find it done.
    shipped = sorted(path.name for path in MIGRATIONS_DIR.glob("*.sql"))
    applied = [line for out in outputs for line in out.splitlines() if line.startswith("applied ")]
    assert sorted(applied) == [f"applied {name}" for name in shipped]
    assert outputs.count("database schema is up to date") == PROCESSES - 1
    names = await fetch(fresh_schema.dsn(), "SELECT name FROM schema_migrations ORDER BY name")
    assert names == [(name,) for name in shipped]


async def test_qa_eight_processes_apply_each_file_exactly_once(
    fresh_schema: ScratchSchema,
) -> None:
    ordered = str(SETS / "ordered")

    results = await asyncio.gather(
        *(run("-c", _MIGRATE_DIRECTORY, fresh_schema.dsn(), ordered) for _ in range(PROCESSES))
    )

    assert [code for code, _, _ in results] == [0] * PROCESSES, [err for _, _, err in results]
    applied = [name for _, out, _ in results for name in out.strip().split(",") if name]
    assert sorted(applied) == ["0001_create.sql", "0002_add_name.sql", "0010_seed.sql"]
    assert await fetch(fresh_schema.dsn(), "SELECT id, name FROM widgets") == [(1, "first")]


async def test_qa_a_file_added_later_with_an_earlier_name_is_applied_after_the_rest(
    fresh_schema: ScratchSchema,
) -> None:
    # Documents the runner's choice: it applies any file it has not recorded, even one
    # whose name sorts before files that already ran (some tools refuse this instead).
    dsn = fresh_schema.dsn()

    first = await migrate(dsn, directory=SETS / "late_first")
    second = await migrate(dsn, directory=SETS / "late_second")

    assert first == ["0001_create.sql", "0003_seed.sql"]
    assert second == ["0002_add_name.sql"]
    assert await fetch(dsn, "SELECT id, name FROM gizmos") == [(1, "added late")]


async def test_qa_concurrent_failing_runs_all_fail_and_release_the_lock(
    fresh_schema: ScratchSchema,
) -> None:
    dsn = fresh_schema.dsn()
    broken = SETS / "broken"

    outcomes = await asyncio.gather(
        *(migrate(dsn, directory=broken) for _ in range(4)), return_exceptions=True
    )

    assert all(isinstance(o, PermanentError) for o in outcomes), outcomes
    names = await fetch(dsn, "SELECT name FROM schema_migrations")
    assert names == [("0001_create.sql",)]
    async with asyncio.timeout(30):  # the session lock went with each failed connection
        with pytest.raises(PermanentError):
            await migrate(dsn, directory=broken)


async def test_replies_recorded_before_0006_still_count(
    fresh_schema: ScratchSchema, tmp_path: Path
) -> None:
    dsn = fresh_schema.dsn()
    for path in MIGRATIONS_DIR.glob("*.sql"):
        if path.name < "0006":
            (tmp_path / path.name).write_text(path.read_text())
    await migrate(dsn, directory=tmp_path)
    await execute(dsn, "INSERT INTO auto_replies VALUES ('dana@example.com', '2026-03-02 09:00Z')")

    await migrate(dsn)

    pool = await create_pool(dsn)
    try:
        since = datetime(2026, 3, 1, tzinfo=UTC)
        assert await PostgresStore(pool).count_auto_replies("Dana@example.com", since) == 1
    finally:
        await pool.close()
