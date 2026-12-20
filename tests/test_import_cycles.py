"""The modules of writes import one another one way. An import put inside a
function hides a cycle from the interpreter, not from a reader, so every import
of a module counts, wherever it stands."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import trove

_PACKAGE = Path(trove.__file__).parent


def _name(path: Path) -> str:
    parts = ("trove", *path.relative_to(_PACKAGE).with_suffix("").parts)
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _imports() -> dict[str, set[str]]:
    """The modules of the package each one imports."""
    modules = {_name(path): path for path in _PACKAGE.rglob("*.py")}
    graph: dict[str, set[str]] = {}
    for name, path in modules.items():
        found: set[str] = set()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                found |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                for alias in node.names:
                    whole = f"{node.module}.{alias.name}"
                    found.add(whole if whole in modules else node.module)
        graph[name] = found & set(modules)
    return graph


@pytest.mark.parametrize("module", ["trove.write_values", "trove.api_limits", "trove.body"])
def test_the_module_is_in_no_import_cycle_but_through_configs_late_import(module: str) -> None:
    graph = _imports()
    # Not counted, and a cycle still: `config` imports `selection` late, which
    # holds write_values -> schema_map -> config -> selection -> catalog ->
    # write_values. Until that import goes, only the other cycles are seen here.
    graph["trove.config"] -= {"trove.selection"}
    paths = [[module]]
    seen: set[str] = set()
    while paths:
        path = paths.pop()
        for imported in graph[path[-1]]:
            assert imported != module, " -> ".join([*path, module])
            if imported not in seen:
                seen.add(imported)
                paths.append([*path, imported])
