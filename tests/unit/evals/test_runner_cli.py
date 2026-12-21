"""``python -m evals.run``: every subcommand, its files, messages and exit codes."""

from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from assistant.config import LLMProvider, Settings
from assistant.domain.models import LLMRequest
from assistant.ports import LLMClient, PermanentError, TransientError
from evals.loader import CASES_DIR
from evals.run import main
from evals.runner import ResultsFile, RunResults

from .runner_fakes import SETTINGS, FakeLLM, Reply, all_cases, case, fake_llm, perfect_answer

DAY = date(2027, 2, 1)
MODEL = "fake-model-1"
GOOD_DRAFT: Reply = {"subject": "s", "body": "That works.\n\nBest regards\nDana Weber"}
IDS = [case(number).case_id for number in (1, 2, 3, 4)]


def _no_client(settings: Settings) -> LLMClient:
    raise AssertionError("no client may be built")


class Cli:
    """The command line with a fake model, its own results folder and four cases."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.results = folder / "results"
        self.cases = folder / "cases"
        self.llm: FakeLLM | None = None
        self.settings: dict[str, Any] = {
            "llm_provider": LLMProvider.OPENAI,
            "llm_model": MODEL,
            "llm_max_spend_usd": 5.0,
        }
        self.cases.mkdir()
        expected = json.loads((CASES_DIR / "expected.json").read_text("utf-8"))
        kept = {case_id: expected[case_id] for case_id in IDS}
        (self.cases / "expected.json").write_text(json.dumps(kept), "utf-8")
        for case_id in IDS:
            shutil.copy(CASES_DIR / f"{case_id}.eml", self.cases)

    def model(
        self,
        replies: dict[str, Reply] | None = None,
        draft: Callable[[LLMRequest], Reply] | None = None,
    ) -> FakeLLM:
        self.llm = asyncio.run(fake_llm(replies, draft))
        return self.llm

    def __call__(self, command: str, *args: object) -> int:
        llm = self.llm
        return main(
            [command, "--cases", str(self.cases), *map(str, args)],
            settings_factory=lambda: SETTINGS.model_copy(update=self.settings),
            client_factory=_no_client if llm is None else lambda settings: llm,
            results_dir=self.results,
            today=DAY,
        )

    def saved(self, name: str) -> RunResults:
        return ResultsFile.load(self.results / f"{name}.json").results

    def answer(self, folder: Path, replies: dict[str, Reply] | None = None) -> None:
        """Play the answering process: one answer file per request."""
        for name, case_id in index(folder).items():
            item = next(item for item in all_cases() if item.case_id == case_id)
            data = (replies or {}).get(case_id) or perfect_answer(item)
            (folder / f"{name}.answer.json").write_text(json.dumps(data), "utf-8")


def index(folder: Path) -> dict[str, str]:
    """Opaque id to case id, as the export wrote it."""
    path = folder.with_name(f"{folder.name}.index.json")
    cases: dict[str, str] = json.loads(path.read_text("utf-8"))["cases"]
    return cases


def named(folder: Path, case_id: str, suffix: str) -> Path:
    opaque = next(name for name, known in index(folder).items() if known == case_id)
    return folder / f"{opaque}{suffix}"


@pytest.fixture
def cli(tmp_path: Path) -> Cli:
    return Cli(tmp_path)


# --------------------------------------------------------------------------- files


def test_export_then_import_of_perfect_answers_meets_the_bar(
    cli: Cli, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out, report = tmp_path / "out", tmp_path / "reports" / "tier-1.md"
    assert cli("export", "--out", out) == 0
    assert "4 requests" in capsys.readouterr().out
    cli.answer(out)

    options = ("--answers", out, "--model", "tier-1", "--name", "trial")
    assert cli("import", *options, "--report", report) == 0

    text = report.read_text("utf-8")
    assert "`tier-1`" in text
    assert "Date: 2027-02-01" in text
    assert "**Release bar: met**" in text
    assert cli.saved("trial").model == "tier-1"
    assert cli("import", *options) == 0  # importing again is free and allowed
    assert "**Release bar: met**" in capsys.readouterr().out


def test_missing_and_bad_answers_fail_their_cases_only(
    cli: Cli, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    cli("export", "--out", out)
    cli.answer(out, {IDS[1]: {"primary_label": "TASK"}})
    named(out, IDS[0], ".answer.json").rename(out / "r-typo.answer.json")
    capsys.readouterr()

    assert cli("import", "--answers", out, "--model", "m", "--name", "trial") == 1
    printed = capsys.readouterr()
    assert "Failed to answer: 2" in printed.out
    assert "r-typo.answer.json" in printed.err
    assert [run.error is None for run in cli.saved("trial").cases] == [False, False, True, True]


def test_answers_to_an_older_prompt_are_refused(
    cli: Cli, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    cli("export", "--out", out)
    cli.answer(out)
    path = named(out, IDS[0], ".request.json")
    path.write_text(json.dumps(json.loads(path.read_text("utf-8")) | {"prompt_version": "v0"}))
    assert cli("import", "--answers", out, "--model", "m", "--name", "trial") == 2
    assert "v0" in capsys.readouterr().err
    assert not cli.results.exists()


def test_an_import_without_its_index_is_refused(
    cli: Cli, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    cli("export", "--out", out)
    cli.answer(out)
    (tmp_path / "out.index.json").unlink()
    assert cli("import", "--answers", out, "--model", "m", "--name", "trial") == 2
    assert "out.index.json" in capsys.readouterr().err


def test_an_import_never_overwrites_a_live_run(cli: Cli, tmp_path: Path) -> None:
    out = tmp_path / "out"
    cli("export", "--out", out)
    cli.answer(out)
    cli.model()
    assert cli("run", "--name", "trial", "--yes") == 0
    before = cli.saved("trial")
    assert cli("import", "--answers", out, "--model", "m", "--name", "trial") == 2
    assert cli.saved("trial") == before


def test_drafts_by_files(cli: Cli, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out, drafts = tmp_path / "out", tmp_path / "drafts"
    cli("export", "--out", out)
    cli.answer(out)
    cli("import", "--answers", out, "--model", "m", "--name", "trial")

    assert cli("export-drafts", "--name", "trial", "--out", drafts) == 0
    assert sorted(index(drafts).values()) == IDS
    assert len(list(drafts.glob("*.request.json"))) == 4
    for case_id in IDS[:3]:
        named(drafts, case_id, ".answer.json").write_text(json.dumps(GOOD_DRAFT))
    capsys.readouterr()

    options = ("--drafts", "--answers", drafts, "--name", "trial")
    assert cli("import", *options, "--model", "m") == 0
    assert "Drafted replies: 3 of 4 pass" in capsys.readouterr().out
    assert cli("import", *options, "--model", "another") == 2


def test_drafts_need_a_run_first(cli: Cli, tmp_path: Path) -> None:
    assert cli("export-drafts", "--name", "trial", "--out", tmp_path / "drafts") == 2
    options = ("--answers", tmp_path, "--name", "trial", "--model", "m")
    assert cli("import", "--drafts", *options) == 2


# --------------------------------------------------------------------------- live


def test_without_yes_the_cost_is_shown_and_nothing_is_sent(
    cli: Cli, capsys: pytest.CaptureFixture[str]
) -> None:
    llm = cli.model()
    prices = ("--input-usd-per-mtok", 2, "--output-usd-per-mtok", 8)
    assert cli("run", "--name", "trial", *prices) == 2
    printed = capsys.readouterr().out
    assert "4 cases" in printed
    assert "estimate" in printed
    assert "$5.00" in printed
    assert "--yes" in printed
    assert llm.asked == []
    assert not cli.results.exists()


def test_a_run_without_prices_says_the_spend_cap_cannot_work(
    cli: Cli, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.model()
    assert cli("run", "--name", "trial") == 2
    assert "LLM_MAX_SPEND_USD is not enforced" in capsys.readouterr().out


def test_a_live_run_is_graded_saved_and_reported(
    cli: Cli, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    llm = cli.model()
    assert cli("run", "--name", "trial", "--yes", "--concurrency", 2) == 0
    assert sorted(llm.asked) == IDS
    assert "**Release bar: met**" in capsys.readouterr().out
    saved = cli.saved("trial")
    assert (saved.provider, saved.model, saved.date) == ("openai", MODEL, DAY)
    assert saved.spent.total == 440

    report = tmp_path / "again.md"
    assert cli("report", "--name", "trial", "--report", report) == 0
    assert "**Release bar: met**" in report.read_text("utf-8")


def test_a_run_below_the_bar_exits_with_one(cli: Cli) -> None:
    cli.model({IDS[0]: perfect_answer(case(1)) | {"primary_label": "TASK", "meeting": None}})
    assert cli("run", "--name", "trial", "--yes") == 1
    assert cli("report", "--name", "trial") == 1


def test_a_live_run_can_draft_the_replies_too(cli: Cli, capsys: pytest.CaptureFixture[str]) -> None:
    llm = cli.model(draft=lambda request: GOOD_DRAFT)
    assert cli("run", "--name", "trial", "--yes", "--drafts") == 0
    assert len(llm.drafts) == 4
    assert "Drafted replies: 4 of 4 pass" in capsys.readouterr().out
    assert cli.saved("trial").spent.total == 880


def test_the_bridge_is_refused(cli: Cli, capsys: pytest.CaptureFixture[str]) -> None:
    cli.settings |= {"llm_provider": LLMProvider.BRIDGE, "llm_allow_dev_bridge": True}
    assert cli("run", "--name", "trial", "--yes") == 2
    error = capsys.readouterr().err
    assert "export" in error
    assert "import" in error


def test_the_token_cap_ends_the_run_and_resume_finishes_it(
    cli: Cli, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.model()
    options = ("--name", "trial", "--yes", "--concurrency", 1)
    assert cli("run", *options, "--max-total-tokens", 220) == 1
    assert "token cap" in capsys.readouterr().err
    assert [run.case_id for run in cli.saved("trial").cases] == IDS[:2]

    llm = cli.model()
    assert cli("run", *options, "--resume", "--max-total-tokens", 1000) == 0
    assert llm.asked == IDS[2:]
    assert cli.saved("trial").spent.total == 440


def test_the_spend_cap_ends_the_run(cli: Cli, capsys: pytest.CaptureFixture[str]) -> None:
    cli.model()
    # The output price does not enter the estimate, so the run starts: $1 an answer.
    prices = ("--input-usd-per-mtok", 0, "--output-usd-per-mtok", 100_000)
    cli.settings |= {"llm_max_spend_usd": 2.0}
    assert cli("run", "--name", "trial", "--yes", "--concurrency", 1, *prices) == 1
    assert "spend cap" in capsys.readouterr().err
    assert len(cli.saved("trial").cases) == 2


def test_a_run_estimated_above_the_spend_cap_does_not_start(
    cli: Cli, capsys: pytest.CaptureFixture[str]
) -> None:
    llm = cli.model()
    cli.settings |= {"llm_max_spend_usd": 0.001}
    prices = ("--input-usd-per-mtok", 10, "--output-usd-per-mtok", 10)
    assert cli("run", "--name", "trial", "--yes", *prices) == 2
    assert "LLM_MAX_SPEND_USD" in capsys.readouterr().err
    assert llm.asked == []


def test_an_interrupted_run_can_be_resumed(cli: Cli, capsys: pytest.CaptureFixture[str]) -> None:
    cli.model({IDS[2]: KeyboardInterrupt()})
    assert cli("run", "--name", "trial", "--yes", "--concurrency", 1) == 1
    assert "--resume" in capsys.readouterr().err
    assert len(cli.saved("trial").cases) == 2

    llm = cli.model()
    assert cli("run", "--name", "trial", "--yes", "--resume") == 0
    assert sorted(llm.asked) == IDS[2:]


def test_a_transient_error_is_recorded_and_asked_again_on_resume(cli: Cli) -> None:
    cli.model({IDS[1]: TransientError("429")})
    assert cli("run", "--name", "trial", "--yes") == 1
    assert len(cli.saved("trial").cases) == 4
    llm = cli.model()
    assert cli("run", "--name", "trial", "--yes", "--resume") == 0
    assert llm.asked == [IDS[1]]


def test_resume_refuses_another_model(cli: Cli, capsys: pytest.CaptureFixture[str]) -> None:
    cli.model()
    cli("run", "--name", "trial", "--yes")
    cli.settings |= {"llm_model": "other-model"}
    llm = cli.model()
    assert cli("run", "--name", "trial", "--yes", "--resume") == 2
    assert "other-model" in capsys.readouterr().err
    assert llm.asked == []


def test_an_existing_run_is_never_overwritten(cli: Cli) -> None:
    cli.model()
    cli("run", "--name", "trial", "--yes")
    llm = cli.model()
    assert cli("run", "--name", "trial", "--yes") == 2
    assert llm.asked == []


def test_a_missing_key_is_a_usage_error(cli: Cli, capsys: pytest.CaptureFixture[str]) -> None:
    def broken(settings: Settings) -> LLMClient:
        raise PermanentError("OPENAI_API_KEY must be set")

    argv = ["run", "--name", "trial", "--yes"]
    code = main(
        argv,
        settings_factory=lambda: SETTINGS.model_copy(update=cli.settings),
        client_factory=broken,
        results_dir=cli.results,
        today=DAY,
    )
    assert code == 2
    assert "OPENAI_API_KEY" in capsys.readouterr().err


def test_a_bad_environment_is_a_usage_error_that_shows_no_value(
    cli: Cli, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LLM_MAX_SPEND_USD", "hunter2")
    code = main(
        ["run", "--name", "trial"],
        settings_factory=lambda: Settings(_env_file=None),
        client_factory=_no_client,
        results_dir=cli.results,
        today=DAY,
    )
    assert code == 2
    error = capsys.readouterr().err
    assert "llm_max_spend_usd" in error
    assert "hunter2" not in error


# --------------------------------------------------------------------------- arguments


@pytest.mark.parametrize(
    "args",
    [
        ("run",),
        ("run", "--name", "../escape"),
        ("run", "--name", ""),
        ("run", "--name", "tier.index"),
        ("run", "--name", "x", "--concurrency", "0"),
        ("run", "--name", "x", "--max-total-tokens", "-1"),
        ("run", "--name", "x", "--input-usd-per-mtok", "nan", "--output-usd-per-mtok", "1"),
        ("import", "--answers", ".", "--name", "x", "--model", " "),
        ("bogus",),
    ],
)
def test_bad_arguments_exit_with_two(cli: Cli, args: tuple[str, ...]) -> None:
    with pytest.raises(SystemExit) as stop:
        cli(*args)
    assert stop.value.code == 2


def test_one_price_without_the_other_is_refused(cli: Cli) -> None:
    cli.model()
    assert cli("run", "--name", "trial", "--yes", "--input-usd-per-mtok", 1) == 2


def test_a_report_on_an_unknown_run_is_a_usage_error(cli: Cli) -> None:
    assert cli("report", "--name", "nothing") == 2


def test_an_unusable_cases_folder_is_a_usage_error(cli: Cli, tmp_path: Path) -> None:
    (cli.cases / f"{IDS[0]}.eml").unlink()
    assert cli("export", "--out", tmp_path / "out") == 2
    shutil.rmtree(cli.cases)
    assert cli("export", "--out", tmp_path / "out") == 2


def test_results_are_ignored_by_git() -> None:
    ignored = (CASES_DIR.parent / "results" / ".gitignore").read_text("utf-8").split()
    assert ignored == ["*", "!.gitignore"]
