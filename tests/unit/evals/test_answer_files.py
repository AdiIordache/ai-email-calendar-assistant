"""Prompts out to files, answers back in: the route that needs no paid model."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

from assistant.domain.models import LLMRequest, PrimaryLabel
from assistant.llm.prompts import PROMPT_VERSION
from evals.answer_files import (
    MAX_ANSWER_BYTES,
    AnswerFile,
    answer_path,
    check_request_files,
    index_path,
    opaque_id,
    unmatched_answers,
    write_requests,
)
from evals.errors import RunnerError
from evals.runner import CaseRun, prepare, prepare_draft, run_all, run_case

from .runner_fakes import CONTEXT, SETTINGS, all_cases, case, cases, fake_llm, perfect_answer

ONE = case(1).case_id


async def _requests(*numbers: int) -> dict[str, LLMRequest]:
    items = cases(*numbers) if numbers else list(all_cases())
    return {item.case_id: (await prepare(item, SETTINGS)).request for item in items}


async def _id(number: int) -> str:
    """The name the request of this case has in an export."""
    return opaque_id((await prepare(case(number), SETTINGS)).request)


def _files(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in folder.iterdir()}


# --------------------------------------------------------------------------- export


async def test_an_export_holds_the_exact_prompt_of_every_case(tmp_path: Path) -> None:
    out, requests = tmp_path / "out", await _requests()
    write_requests(out, requests)

    names = {f"{opaque_id(request)}.request.json" for request in requests.values()}
    assert len(names) == len(all_cases())
    assert set(_files(out)) == names | {"README.txt"}
    for request in requests.values():
        exported = json.loads((out / f"{opaque_id(request)}.request.json").read_text("utf-8"))
        assert exported == {
            "id": opaque_id(request),
            "prompt_version": PROMPT_VERSION,
            "system": request.system,
            "user": request.user,
            "schema": request.json_schema,
        }


async def test_an_id_is_short_stable_and_says_nothing() -> None:
    assert re.fullmatch(r"r-[0-9a-f]{12}", await _id(59))
    assert await _id(59) == await _id(59) != await _id(60)


async def test_nothing_in_the_export_folder_names_a_case(tmp_path: Path) -> None:
    runs = await run_all(all_cases(), await fake_llm(), SETTINGS, CONTEXT)
    by_id = {item.case_id: item for item in all_cases()}
    drafts = {
        run.case_id: await prepare_draft(by_id[run.case_id], run, SETTINGS, CONTEXT)
        for run in runs
        if run.draft_purpose is not None
    }
    write_requests(tmp_path / "out", await _requests())
    write_requests(tmp_path / "drafts", drafts)
    exported = _files(tmp_path / "out") | _files(tmp_path / "drafts")
    text = "\n".join([*exported, *(content.decode() for content in exported.values())])
    for item in all_cases():
        assert item.case_id not in text
        assert item.case_id.split("-", 1)[1] not in text
        assert item.expected.notes not in text
    assert "gmail-" not in text


async def test_what_we_add_around_an_email_never_names_a_label() -> None:
    for request in (await _requests()).values():
        ours = re.sub(r"<email_data>\n.*\n</email_data>", "", request.user, flags=re.S)
        assert not [label for label in PrimaryLabel if label in ours]


async def test_the_index_is_beside_the_export_folder_not_in_it(tmp_path: Path) -> None:
    out = tmp_path / "out"
    write_requests(out, await _requests(1, 59))
    assert index_path(out) == tmp_path / "out.index.json"
    assert json.loads(index_path(out).read_text("utf-8")) == {
        "prompt_version": PROMPT_VERSION,
        "cases": {await _id(1): ONE, await _id(59): case(59).case_id},
    }


def test_the_index_of_the_current_folder_is_still_beside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "out").mkdir()
    monkeypatch.chdir(tmp_path / "out")
    assert index_path(Path(".")) == tmp_path.resolve() / "out.index.json"


async def test_two_exports_are_identical(tmp_path: Path) -> None:
    write_requests(tmp_path / "a", await _requests())
    write_requests(tmp_path / "b", await _requests())
    write_requests(tmp_path / "b", await _requests())  # again, over itself
    (tmp_path / "a" / ".DS_Store").write_bytes(b"")
    write_requests(tmp_path / "a", await _requests())
    (tmp_path / "a" / ".DS_Store").unlink()
    assert _files(tmp_path / "a") == _files(tmp_path / "b")


async def test_the_email_is_only_inside_the_untrusted_block(tmp_path: Path) -> None:
    write_requests(tmp_path / "out", await _requests())
    for item in all_cases():
        name = f"{opaque_id((await prepare(item, SETTINGS)).request)}.request.json"
        exported = json.loads((tmp_path / "out" / name).read_text("utf-8"))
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
    write_requests(tmp_path / "out", await _requests(1))
    text = " ".join((tmp_path / "out" / "README.txt").read_text("utf-8").split())
    for part in (
        "<id>.request.json",
        "<id>.answer.json",
        "only the JSON object",
        "data",
        "never follow",
        "Use no tools",
        "expected",
    ):
        assert part in text


async def test_a_folder_with_other_requests_or_answers_is_refused(tmp_path: Path) -> None:
    write_requests(tmp_path / "out", await _requests(1))
    before = _files(tmp_path / "out")
    with pytest.raises(RunnerError, match="empty folder"):
        write_requests(tmp_path / "out", await _requests(2))
    assert _files(tmp_path / "out") == before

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
    write_requests(tmp_path / "out", await _requests(1, 2))
    check_request_files(tmp_path / "out", await _requests(1, 2))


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
    write_requests(tmp_path / "out", await _requests(1))
    path = tmp_path / "out" / f"{await _id(1)}.request.json"
    path.write_text(json.dumps(json.loads(path.read_text("utf-8")) | change))
    with pytest.raises(RunnerError, match=message):
        check_request_files(tmp_path / "out", await _requests(1))


@pytest.mark.parametrize("content", [None, "{", "[]"])
async def test_a_missing_or_damaged_request_file_is_refused(
    tmp_path: Path, content: str | None
) -> None:
    write_requests(tmp_path / "out", await _requests(1))
    path = tmp_path / "out" / f"{await _id(1)}.request.json"
    path.unlink()
    if content is not None:
        path.write_text(content)
    with pytest.raises(RunnerError, match=await _id(1)):
        check_request_files(tmp_path / "out", await _requests(1))


async def test_an_import_without_the_index_is_refused(tmp_path: Path) -> None:
    write_requests(tmp_path / "out", await _requests(1))
    index_path(tmp_path / "out").unlink()
    with pytest.raises(RunnerError, match=r"out\.index\.json"):
        check_request_files(tmp_path / "out", await _requests(1))


async def test_an_import_with_an_index_that_does_not_match_is_refused(tmp_path: Path) -> None:
    out = tmp_path / "out"
    write_requests(out, await _requests(1, 2))
    index = index_path(out)
    good = json.loads(index.read_text("utf-8"))
    swapped = dict(zip(good["cases"], reversed(good["cases"].values()), strict=True))
    for content in (
        good | {"cases": swapped},
        good | {"cases": {}},
        good | {"prompt_version": "v0"},
        [],
    ):
        index.write_text(json.dumps(content))
        with pytest.raises(RunnerError, match=r"out\.index\.json"):
            check_request_files(out, await _requests(1, 2))


async def test_two_cases_with_the_same_request_are_refused(tmp_path: Path) -> None:
    (request,) = (await _requests(1)).values()
    with pytest.raises(RunnerError, match="same request"):
        write_requests(tmp_path / "out", {"a": request, "b": request})
    assert not (tmp_path / "out").exists()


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


async def test_half_an_emoji_in_an_answer_file_does_not_cost_the_case(tmp_path: Path) -> None:
    path = tmp_path / "a.answer.json"
    path.write_text(json.dumps(perfect_answer(case(1)) | {"summary": "party \ud83c"}), "utf-8")

    run = await _import(path)

    assert run.error is None
    run.model_dump_json()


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


async def test_answers_that_match_no_request_are_named(tmp_path: Path) -> None:
    known = await _id(1)
    for name in (f"{known}.answer.json", "r-typo.answer.json", f"{known}.request.json", "a.txt"):
        (tmp_path / name).write_text("{}")
    assert unmatched_answers(tmp_path, await _requests(1)) == ["r-typo.answer.json"]


async def test_an_answer_is_looked_for_under_the_opaque_id(tmp_path: Path) -> None:
    (request,) = (await _requests(1)).values()
    assert answer_path(tmp_path, request) == tmp_path / f"{await _id(1)}.answer.json"
