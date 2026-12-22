"""Which part of ``src/assistant`` may import which: the architecture as a table.

Rules are at the bottom and I/O is at the edge. The logic knows the outside world only through
the interfaces in ``ports``; the adapters implement them; only the composition roots
(``wiring``, ``workflows.deps``, ``worker``, ``report.__main__``, ``mcp_server.__main__``) choose
an adapter and connect it.

The imports are read from the source with ``ast``, nothing is imported, and an import inside a
function or under ``TYPE_CHECKING`` counts like any other. Names are relative to ``assistant``;
a package name covers everything in it, and the most specific row wins.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

PACKAGE = Path(__file__).parents[2] / "src" / "assistant"

ANYTHING = {"*"}  # for a composition root

MAY_IMPORT: dict[str, set[str]] = {
    "__init__": set(),
    # Shared by everything: settings, interfaces and their errors, one helper for HTTP headers.
    # The interfaces are written in domain types and the domain raises the errors of ``ports``:
    # no circle, because ``domain.models`` imports nothing.
    "config": set(),
    "domain.models": set(),
    "ports": {"domain.models"},
    "http_errors": set(),
    "bounded_wait": {"ports"},
    "logging_setup": {"config", "ports"},
    "shown_text": {"config", "llm.untrusted", "logging_setup"},
    # The rules. No I/O, no adapter.
    "domain": {"config", "domain", "ports"},
    "mail": {"domain", "mail", "ports"},
    "scheduling": {"config", "domain", "scheduling"},
    "pipeline": set(),  # a new module here needs a row of its own
    "pipeline.checks": {"ports"},
    "pipeline.reasons": {"domain.guardrails"},
    "pipeline.decisions": {
        "config",
        "domain",
        "llm.answers",
        "llm.prompts",
        "pipeline.checks",
        "pipeline.reasons",
        "ports",
        "scheduling",
    },
    "pipeline.outgoing": {"config", "domain", "ports"},
    "pipeline.approval_request": {
        "config",
        "domain",
        "pipeline.checks",
        "pipeline.decisions",
        "pipeline.outgoing",
        "ports",
    },
    "pipeline.audit": {"domain", "pipeline.checks", "pipeline.decisions"},
    "pipeline.run_card": {"domain.models", "llm.untrusted", "shown_text"},
    "pipeline.trim": {"domain.models", "mail.signals", "ports"},
    # The adapters. None of them knows another one.
    "google": {"config", "domain", "google", "http_errors", "ports"},
    "llm": {"config", "domain", "http_errors", "llm", "ports"},
    "store": {"config", "domain", "ports", "store"},
    "store.rules": {"ports"},  # what both stores accept: no PostgreSQL
    "store.memory": {"domain", "ports", "store.rules"},
    "store.breakers": {
        "bounded_wait",
        "ports",
        "resilience.rules",
        "store.postgres",
        "store.rules",
    },
    # Retries, circuit breakers and model failover.
    "resilience": set(),  # a new module here needs a row of its own
    "resilience.rules": {"config"},  # the breakers' rules: the report and the stores use them
    "resilience.retries": {"config", "resilience.rules"},
    "resilience.circuit": {"ports", "resilience.rules"},
    "resilience.guarded": {"domain.models", "ports", "resilience.circuit"},
    "resilience.failover": {"domain.models", "ports", "resilience.circuit", "resilience.rules"},
    # Temporal. The workflows decide the order of the steps, the activities do them through ports.
    "workflows": set(),  # a new module here needs a row of its own
    "workflows.contracts": {"domain"},
    "workflows.tags": {"domain.models"},
    "workflows.routing": {"domain", "mail", "ports"},
    "workflows.steps": {"config", "ports", "resilience.circuit", "resilience.retries"},
    "workflows.side_effects": {"domain", "ports"},
    "workflows.audit_log": {"domain.models", "ports"},
    "workflows.activities": {
        "config",
        "domain",
        "mail",
        "pipeline",
        "ports",
        "resilience.retries",
        "shown_text",
        "store.rules",
        "workflows.audit_log",
        "workflows.side_effects",
        "workflows.steps",
    },
    "workflows.approval_steps": {
        "domain",
        "pipeline.approval_request",
        "pipeline.decisions",
        "pipeline.outgoing",
        "ports",
        "workflows.side_effects",
        "workflows.steps",
    },
    "workflows.email_workflow": {
        "domain",
        "pipeline.audit",
        "pipeline.decisions",
        "pipeline.outgoing",
        "pipeline.reasons",
        "pipeline.run_card",
        "workflows.activities",
        "workflows.approval_steps",
        "workflows.contracts",
        "workflows.steps",
        "workflows.tags",
    },
    "workflows.manager_answers": {
        "domain",
        "mail.quotes",
        "pipeline.outgoing",
        "ports",
        "workflows.contracts",
        "workflows.routing",
        "workflows.side_effects",
        "workflows.steps",
    },
    "workflows.poller": {
        "domain",
        "mail.signals",
        "pipeline.audit",
        "pipeline.reasons",
        "pipeline.run_card",
        "pipeline.trim",
        "ports",
        "shown_text",
        "store.rules",
        "workflows.audit_log",
        "workflows.contracts",
        "workflows.manager_answers",
        "workflows.routing",
        "workflows.side_effects",
        "workflows.steps",
        "workflows.tags",
    },
    "workflows.poll_workflow": {
        "ports",
        "workflows.activities",
        "workflows.contracts",
        "workflows.poller",
        "workflows.steps",
    },
    # What the report and the MCP server both show.
    "monitoring": {"domain", "monitoring"},
    # What `make report` prints. Only its command connects anything: the store, to read it.
    "report": {
        "config",
        "domain.models",
        "monitoring",
        "report",
        "resilience.rules",
        "shown_text",
    },
    "report.__main__": {
        "config",
        "domain.models",
        "monitoring",
        "ports",
        "report",
        "resilience.rules",
        "shown_text",
        "store.breakers",
        "store.postgres",
    },
    # The optional MCP server: it reads the store and decides about an email without acting on it.
    "mcp_server": set(),  # a new module here needs a row of its own
    "mcp_server.results": {
        "domain.models",
        "monitoring.totals",
        "shown_text",
    },
    "mcp_server.triage": {
        "bounded_wait",
        "config",
        "domain.models",
        "mail",
        "mcp_server.results",
        "pipeline.decisions",
        "ports",
        "shown_text",
    },
    "mcp_server.tools": {
        "bounded_wait",
        "config",
        "domain",
        "mcp_server.results",
        "mcp_server.triage",
        "monitoring.totals",
        "pipeline.outgoing",
        "ports",
        "resilience.rules",
        "shown_text",
    },
    "mcp_server.server": {"config", "mcp_server.tools", "ports"},
    # Its composition root connects the store and the model: no Google.
    "mcp_server.__main__": {
        "config",
        "logging_setup",
        "mcp_server",
        "ports",
        "store.breakers",
        "store.postgres",
        "wiring",
    },
    "wiring": {"config", "llm.factory", "ports", "resilience"},
    "workflows.deps": ANYTHING,
    "worker": ANYTHING,
    # Its parts that connect nothing.
    "worker.settings": {"config", "google.gmail", "ports"},
    "worker.schedule": {"config", "ports", "workflows.contracts"},
    "worker.health": {"ports", "worker.hosts"},
    "worker.hosts": set(),
    "worker.search_attributes": {"workflows.tags"},
}

# There is no web page here, so nothing needs what one is built with.
NOT_NEEDED = {"fastapi", "jinja2", "prometheus_client"}

# Imports that break a rule above and are kept, each with its reason.
EXCEPTIONS: dict[tuple[str, str], str] = {
    ("workflows.activities", "llm.bridge"): (
        "one constant, the wait of the development bridge, from which the time limit of a model "
        "step is computed"
    ),
    ("workflows.activities", "workflows.deps"): "for type checking only: Deps is passed in",
    ("workflows.approval_steps", "workflows.deps"): "for type checking only: Deps is passed in",
    ("workflows.manager_answers", "workflows.deps"): "for type checking only: Deps is passed in",
    ("workflows.poller", "workflows.deps"): "for type checking only: Deps is passed in",
}


def test_every_module_has_a_row_and_every_row_a_module() -> None:
    modules = [module for module, _ in _modules()]
    assert not [module for module in modules if not _rows(module)], "decide what it may import"
    assert not [name for name in MAY_IMPORT if name not in modules], "no such module any more"


def test_every_import_follows_the_table() -> None:
    broken = [
        f"{module} must not import {imported}"
        for module, path in _modules()
        for imported in sorted(_imports(path.read_text(encoding="utf-8")))
        if not _is_allowed(module, imported) and (module, imported) not in EXCEPTIONS
    ]
    assert not broken, "\n".join(broken)


def test_nothing_depends_on_the_optional_mcp_server() -> None:
    importers = {
        module
        for module, path in _modules()
        for imported in _imports(path.read_text(encoding="utf-8"))
        if _covers("mcp_server", imported)
    }
    assert not [module for module in importers if not _covers("mcp_server", module)]


def test_nothing_imports_what_only_a_web_page_needs() -> None:
    """The removed dashboard, and libraries that other packages may still install."""
    found = [
        f"{module} imports {name}"
        for module, path in _modules()
        for name in sorted(_imported_names(path.read_text(encoding="utf-8")))
        if name.split(".")[0] in NOT_NEEDED or _covers("assistant.dashboard", name)
    ]
    assert not found


def test_every_exception_is_still_needed() -> None:
    """An exception whose import is gone, or that the table allows by now, must be deleted."""
    imports = {module: _imports(path.read_text(encoding="utf-8")) for module, path in _modules()}
    unused = [
        (module, imported)
        for module, imported in EXCEPTIONS
        if imported not in imports.get(module, set()) or _is_allowed(module, imported)
    ]
    assert not unused


def test_an_adapter_imported_by_the_logic_is_found() -> None:
    """The check itself, for every way to write the import."""
    for source in (
        "from assistant.google.gmail import KEY_HEADER",
        "from assistant.google import gmail",
        "import assistant.google.gmail",
        "def late():\n    from assistant.google.gmail import KEY_HEADER",
    ):
        assert _imports(source) == {"google.gmail"}, source
    assert not _is_allowed("workflows.routing", "google.gmail")
    assert not _is_allowed("workflows.activities", "store.postgres")
    assert _is_allowed("workflows.activities", "store.rules")


def _is_allowed(module: str, imported: str) -> bool:
    allowed = MAY_IMPORT[max(_rows(module), key=len)]  # the most specific row
    return allowed is ANYTHING or any(_covers(name, imported) for name in allowed)


def _rows(module: str) -> list[str]:
    """The rows of the table that cover ``module``."""
    return [name for name in MAY_IMPORT if _covers(name, module)]


def _covers(name: str, module: str) -> bool:
    return module == name or module.startswith(f"{name}.")


def _modules() -> Iterator[tuple[str, Path]]:
    for path in sorted(PACKAGE.rglob("*.py")):
        parts = path.relative_to(PACKAGE).with_suffix("").parts
        if len(parts) > 1 and parts[-1] == "__init__":
            parts = parts[:-1]
        yield ".".join(parts), path


def _imports(source: str) -> set[str]:
    """The modules of this package that ``source`` imports."""
    found = {
        name if _is_module(name) else name.rpartition(".")[0] for name in _imported_names(source)
    }
    return {name.removeprefix("assistant.") for name in found if _covers("assistant", name)}


def _imported_names(source: str) -> set[str]:
    """What ``source`` imports, from this package or another, each with its full dotted name."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert not node.level, "write absolute imports: this check cannot read relative ones"
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def _is_module(name: str) -> bool:
    path = PACKAGE.parent.joinpath(*name.split("."))
    return path.is_dir() or path.with_suffix(".py").is_file()
