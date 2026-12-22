"""``env_value`` in lib.sh reads one variable of a .env file as compose does, and runs nothing."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.deploy.conftest import GCP, ROOT, Run


def _read(run: Run, scratch: Path, content: str, name: str = "KEY") -> str:
    file = scratch / "sample.env"
    file.write_bytes(content.encode())
    result = run("bash", "-c", '. "$1"; env_value "$2" "$3"', "-", GCP / "lib.sh", name, file)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    return result.stdout


@pytest.mark.parametrize(
    ("line", "value"),
    [
        ("KEY=plain", "plain"),
        ("KEY=", ""),
        ('KEY="two words"', "two words"),
        ("KEY='two words'", "two words"),
        ("KEY=two words", "two words"),
        ("KEY=a#b", "a#b"),
        ("KEY=a # a comment", "a"),
        ("KEY= # only a comment", ""),
        ("KEY='a # b'", "a # b"),
        ("KEY='a' # a comment", "a"),
        ('KEY="a # b" # a comment', "a # b"),
        ("KEY=a=b==", "a=b=="),
        ("KEY='$HOME'", "$HOME"),
        ('KEY="say \\"hi\\" \\\\"', 'say "hi" \\'),
        ("KEY=it's", "it's"),
        ("KEY=back\\slash", "back\\slash"),
        ("KEY=trailing  ", "trailing"),
        ("  export KEY = value", "value"),
        ("KEY=*", "*"),
        ("KEY=-n", "-n"),
    ],
)
def test_a_value_is_read_as_written(run: Run, scratch: Path, line: str, value: str) -> None:
    assert _read(run, scratch, f"OTHER=1\n{line}\nLAST=2\n") == value


def test_a_missing_key_is_empty(run: Run, scratch: Path) -> None:
    assert _read(run, scratch, "OTHER=1\n") == ""


def test_a_similar_or_commented_name_is_another_variable(run: Run, scratch: Path) -> None:
    assert _read(run, scratch, "# KEY=no\nMY_KEY=no\nKEY_2=no\nX=KEY=no\n") == ""


def test_the_last_of_several_lines_wins(run: Run, scratch: Path) -> None:
    assert _read(run, scratch, "KEY=first\nKEY=second\n") == "second"


def test_windows_line_endings_are_no_part_of_the_value(run: Run, scratch: Path) -> None:
    assert _read(run, scratch, "KEY=value\r\nOTHER=1\r\n") == "value"
    assert _read(run, scratch, "KEY='value'\r\n") == "value"


def test_the_last_line_needs_no_line_ending(run: Run, scratch: Path) -> None:
    assert _read(run, scratch, "OTHER=1\nKEY=value") == "value"


@pytest.mark.parametrize("quote", ["", '"', "'"])
def test_a_value_is_never_executed(run: Run, scratch: Path, quote: str) -> None:
    proof = scratch / "executed"
    value = f"$(touch {proof})`touch {proof}`;touch {proof}"
    assert _read(run, scratch, f"KEY={quote}{value}{quote}\n") == value
    assert not proof.exists()


# ------------------------------------------------------------------------------ ports

PORTS = ("DASHBOARD_PORT", "TEMPORAL_UI_PORT", "POSTGRES_PORT")


def _port(run: Run, scratch: Path, name: str, content: str) -> str:
    file = scratch / "sample.env"
    file.write_text(content)
    command = '. "$1"; port_value "$2" "$3"'
    result = run("bash", "-c", command, "-", GCP / "lib.sh", name, file)
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.mark.parametrize("name", PORTS)
@pytest.mark.parametrize("content", ["", "{name}=\n"])
def test_a_port_that_is_not_set_is_the_one_compose_uses(
    run: Run, scratch: Path, name: str, content: str
) -> None:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    defaults = set(re.findall(rf"\$\{{{name}:-(\d+)\}}", compose))
    assert {_port(run, scratch, name, content.format(name=name))} == defaults
    template = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert {_port(run, scratch, name, template)} == defaults


@pytest.mark.parametrize("name", PORTS)
def test_a_port_in_the_env_file_wins(run: Run, scratch: Path, name: str) -> None:
    assert _port(run, scratch, name, f"{name}=1234\n") == "1234"


def test_no_port_is_written_into_the_deployment_code() -> None:
    for file in (*GCP.glob("*.sh"), *GCP.glob("*.tf"), GCP / "gcp.mk"):
        assert not re.search(r"\b(8000|8080|55432)\b", file.read_text(encoding="utf-8")), file.name
