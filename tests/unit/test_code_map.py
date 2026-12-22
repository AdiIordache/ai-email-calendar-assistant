"""docs/code-map.md names every module of ``src/assistant`` and ``evals``, and no other."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).parents[2]
CODE_MAP = ROOT / "docs" / "code-map.md"

# A row of the map: the path of the module from the root, then its job.
_ROW = re.compile(r"^\| `((?:src/assistant|evals)/[\w/]+\.py)` \| (.+) \|$", re.MULTILINE)


def _modules() -> set[str]:
    """Every module with code in it. A package file that only holds a docstring needs no row."""
    paths = [*(ROOT / "src" / "assistant").rglob("*.py"), *(ROOT / "evals").rglob("*.py")]
    return {path.relative_to(ROOT).as_posix() for path in paths if path.name != "__init__.py"}


def _rows() -> list[str]:
    return [path for path, _job in _ROW.findall(CODE_MAP.read_text(encoding="utf-8"))]


def test_the_map_names_every_module() -> None:
    assert sorted(_modules() - set(_rows())) == []


def test_the_map_names_no_module_that_does_not_exist() -> None:
    assert sorted(set(_rows()) - _modules()) == []


def test_the_map_names_each_module_once() -> None:
    assert [path for path, count in Counter(_rows()).items() if count > 1] == []
