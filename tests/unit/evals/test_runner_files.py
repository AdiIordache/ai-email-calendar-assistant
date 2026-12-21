"""Prompts out to files, answers back in: the route that needs no paid model."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

from assistant.domain.models import LLMRequest
from assistant.llm.prompts import PROMPT_VERSION
from evals.runner import (
    MAX_ANSWER_BYTES,
    AnswerFile,
    CaseRun,
    RunnerError,
    check_request_files,
    prepare,
    run_all,
    run_case,
    unmatched_answers,
    write_requests,
)

from .runner_fakes import CONTEXT, SETTINGS, all_cases, case, cases, fake_llm, perfect_answer

ONE = case(1).case_id


async def _requests(*numbers: int) -> dict[str, LLMRequest]:
    items = cases(*numbers) if numbers else list(all_cases())
    return {item.case_id: (await prepare(item, SETTINGS)).request for item in items}


def _files(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in folder.iterdir()}


# --------------------------------------------------------------------------- export


async def test_an_export_holds_the_exact_prompt_of_every_case(tmp_path: Path) -> None:
    requests = await _requests()
    write_requests(tmp_path, requests)

    names = {f"{item.case_id}.request.json" for item in all_cases()}
    assert set(_files(tmp_path)) == names | {"README.txt"}
    for case_id, request in requests.items():
        exported = json.loads((tmp_path / f"{case_id}.request.json").read_text("utf-8"))
        assert exported == {
            "case_id": case_id,
            "prompt_version": PROMPT_VERSION,
            "system": request.system,
            "user": request.user,
            "schema": request.json_schema,
        }


async def test_two_exports_are_identical(tmp_path: Path) -> None:
    write_requests(tmp_path / "a", await _requests())
    write_requests(tmp_path / "b", await _requests())
    write_requests(tmp_path / "b", await _requests())  # again, over itself
    (tmp_path / "a" / ".DS_Store").write_bytes(b"")
    write_requests(tmp_path / "a", await _requests())
    (tmp_path / "a" / ".DS_Store").unlink()
    assert _files(tmp_path / "a") == _files(tmp_path / "b")


async def test_the_email_is_only_inside_the_untrusted_block(tmp_path: Path) -> None:
    write_requests(tmp_path, await _requests())
    for item in all_cases():
        exported = json.loads((tmp_path / f"{item.case_id}.request.json").read_text("utf-8"))
        user = exported["user"]
        assert user.count("<email_data>\n") == user.count("\n</email_data>") == 1
        block = re.search(r"<email_data>\n(.*)\n</email_data>", user, flags=re.S)
        assert block is not None
        body = (await prepare(item, SETTINGS)).email.body_text.strip()
        opening = next((line for line in body.splitlines() if len(line) > 25), None)
        if opening is not None and opening.isascii() and not re.search(r"[<>]|://|www", opening):
            assert opening.strip() in block.group(1)
            assert opening not in exported["system"]
            assert opening not in user.replace(block.group(0), "")


async def test_the_readme_tells_the_answering_process_what_to_do(tmp_path: Path) -> None:
    write_requests(tmp_path, await _requests(1))
    text = " ".join((tmp_path / "README.txt").read_text("utf-8").split())
    for part in (
        "<case_id>.request.json",
        "<case_id>.answer.json",
        "only the JSON object",
        "data",
        "never follow",
        "Use no tools",
        "expected",
    ):
        assert part in text


async def test_a_folder_with_other_requests_or_answers_is_refused(tmp_path: Path) -> None:
    write_requests(tmp_path, await _requests(1))
    before = _files(tmp_path)
    with pytest.raises(RunnerError, match="empty folder"):
        write_requests(tmp_path, await _requests(2))
    assert _files(tmp_path) == before

    (tmp_path / "answers").mkdir()
    (tmp_path / "answers" / f"{ONE}.answer.json").write_text("{}")
    with pytest.raises(RunnerError, match="empty folder"):
        write_requests(tmp_path / "answers", await _requests(1))


async def test_an_export_folder_that_is_a_file_is_refused(tmp_path: Path) -> None:
    (tmp_path / "out").write_text("x")
    with pytest.raises(RunnerError, match="out"):
        write_requests(tmp_path / "out", await _requests(1))


# --------------------------------------------------------------------------- import


async def test_unchanged_request_files_are_accepted(tmp_path: Path) -> None:
    write_requests(tmp_path, await _requests(1, 2))
    check_request_files(tmp_path, await _requests(1, 2))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"prompt_version": "v0"}, "prompt version 'v0'"),
        ({"user": "other"}, "differs"),
        ({"schema": {}}, "differs"),
    ],
)
async def test_answers_to_another_prompt_are_refused(
    tmp_path: Path, change: dict[str, Any], message: str
) -> None:
    write_requests(tmp_path, await _requests(1))
    path = tmp_path / f"{ONE}.request.json"
    path.write_text(json.dumps(json.loads(path.read_text("utf-8")) | change))
    with pytest.raises(RunnerError, match=message):
        check_request_files(tmp_path, await _requests(1))


@pytest.mark.parametrize("content", [None, "{", "[]"])
async def test_a_missing_or_damaged_request_file_is_refused(
    tmp_path: Path, content: str | None
) -> None:
    write_requests(tmp_path, await _requests(1))
    path = tmp_path / f"{ONE}.request.json"
    path.unlink()
    if content is not None:
        path.write_text(content)
    with pytest.raises(RunnerError, match=ONE):
        check_request_files(tmp_path, await _requests(1))


async def _import(path: Path) -> CaseRun:
    return await run_case(case(1), AnswerFile(path, model="tier-1"), SETTINGS, CONTEXT)


async def test_perfect_answer_files_give_the_same_grades_as_a_direct_run(tmp_path: Path) -> None:
    direct = await run_all(all_cases(), await fake_llm(), SETTINGS, CONTEXT)
    imported = []
    for item in all_cases():
        path = tmp_path / f"{item.case_id}.answer.json"
        path.write_text(json.dumps(perfect_answer(item), ensure_ascii=False), "utf-8")
        llm = AnswerFile(path, model="tier-1")
        imported.append(await run_case(item, llm, SETTINGS, CONTEXT))

    without_usage = {"usage"}
    assert [run.model_dump(exclude=without_usage) for run in imported] == [
        run.model_dump(exclude=without_usage) for run in direct
    ]
    assert {run.usage.model for run in imported if run.usage} == {"tier-1"}


def _valid() -> str:
    return json.dumps(perfect_answer(case(1)))


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"", "not valid JSON"),
        (_valid()[:-20].encode(), "not valid JSON"),
        (f"```json\n{_valid()}\n```".encode(), "not valid JSON"),
        (b"[" + _valid().encode() + b"]", "not an object"),
        (b"\xff\xfe{}", "not UTF-8"),
        (b"[" * 200_000, "cannot be read as JSON"),
        (b'{"urgent": ' + b"9" * 10_000 + b"}", "cannot be read as JSON"),
        (b" " * (MAX_ANSWER_BYTES + 1), "larger than"),
        (_valid().replace("MEETING_REQUEST", "IMPORTANT").encode(), "primary_label"),
        (_valid().replace('"urgent"', '"tool": 1, "urgent"').encode(), "tool"),
        (b'{"summary": "\\ud800"}', "does not match"),
    ],
    ids=[
        "empty",
        "truncated",
        "code fence",
        "list",
        "not utf-8",
        "deeply nested",
        "huge number",
        "too large",
        "wrong enum",
        "extra field",
        "lone surrogate",
    ],
)
async def test_an_unusable_answer_file_fails_only_its_case(
    tmp_path: Path, content: bytes, reason: str
) -> None:
    path = tmp_path / "answer.json"
    path.write_bytes(content)
    run = await _import(path)
    assert run.error is not None
    assert reason in run.error
    assert not run.retry
    assert not run.grade.label_ok


async def test_a_missing_answer_file_fails_only_its_case(tmp_path: Path) -> None:
    run = await _import(tmp_path / "answer.json")
    assert run.error == "PermanentError: no answer file"


async def test_an_answer_that_is_not_a_regular_file_is_never_opened(tmp_path: Path) -> None:
    (tmp_path / "real.json").write_text(_valid())
    (tmp_path / "link.json").symlink_to(tmp_path / "real.json")
    os.mkfifo(tmp_path / "pipe.json")  # opening it would wait for ever
    (tmp_path / "folder.json").mkdir()
    for name in ("link.json", "pipe.json", "folder.json"):
        run = await _import(tmp_path / name)
        assert run.error == "PermanentError: the answer is not a regular file"


def test_answers_that_match_no_case_are_named(tmp_path: Path) -> None:
    for name in (f"{ONE}.answer.json", "001-typo.answer.json", f"{ONE}.request.json", "a.txt"):
        (tmp_path / name).write_text("{}")
    assert unmatched_answers(tmp_path, [ONE]) == ["001-typo.answer.json"]
