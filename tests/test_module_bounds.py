"""The sync does not load the MCP server: the daemon runs without its SDK.

Every module of `trove.sync` is imported in a fresh interpreter, and neither
`trove.server` nor any module of the `mcp` package may be loaded on the way,
however indirectly.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

from trove import query

SYNC = Path(__file__).resolve().parents[1] / "src" / "trove" / "sync"

_PROBE = """
import importlib, sys
for name in sys.argv[1:]:
    importlib.import_module(name)
loaded = sorted(m for m in sys.modules
                if m == "trove.server" or m == "mcp" or m.startswith("mcp."))
print("\\n".join(loaded))
"""


def test_no_module_of_the_sync_loads_the_mcp_server() -> None:
    modules = sorted(f"trove.sync.{path.stem}" for path in SYNC.glob("*.py")
                     if path.stem != "__init__")
    assert "trove.sync.export" in modules
    run = subprocess.run([sys.executable, "-c", _PROBE, *modules],
                         capture_output=True, text=True, check=True)
    assert run.stdout.split() == []


def _taken(source: str) -> set[str]:
    """The names a module takes from `trove.query`: imported from it, or read as
    attributes of the module imported whole (`from trove import query`,
    `import trove.query`, under any name)."""
    tree = ast.parse(source)
    taken: set[str] = set()
    whole: set[str] = set()  # the names the module itself is bound to
    dotted = False  # `import trove.query`: read as `trove.query.X`
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "trove.query":
            taken |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module == "trove":
            whole |= {alias.asname or alias.name for alias in node.names
                      if alias.name == "query"}
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "trove.query":
                    if alias.asname:
                        whole.add(alias.asname)
                    else:
                        dotted = True
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        owner = node.value
        named = isinstance(owner, ast.Name) and owner.id in whole
        through = (dotted and isinstance(owner, ast.Attribute) and owner.attr == "query"
                   and isinstance(owner.value, ast.Name) and owner.value.id == "trove")
        if named or through:
            taken.add(node.attr)
    return taken


def test_what_a_module_takes_from_query_is_seen_however_it_imports_it() -> None:
    source = (
        "from trove.query import a\n"
        "from trove import query\n"
        "from trove import query as q\n"
        "import trove.query\n"
        "import trove.query as tq\n"
        "query.b(); q.c; trove.query.d; tq.e\n"
        "other.f\n"
    )
    assert _taken(source) == {"a", "b", "c", "d", "e"}


def test_query_gives_out_what_the_package_takes_from_it() -> None:
    """`query.__all__` is the names other modules import from it: none left over
    from what moved away, none taken past it."""
    taken: set[str] = set()
    for path in SYNC.parent.rglob("*.py"):
        if path.name != "query.py" or path.parent != SYNC.parent:
            taken |= _taken(path.read_text(encoding="utf-8"))
    assert sorted(query.__all__) == sorted(taken)


_CATALOG_PROBE = """
import importlib, sys
importlib.import_module("trove.catalog")
print("\\n".join(sorted(m for m in sys.modules if m == "trove.sync" or m.startswith("trove.sync."))))
"""


def test_the_catalog_loads_nothing_of_the_sync() -> None:
    """The server's side reads the database the sync writes, and depends on no
    module of the sync: what both need lives outside `trove.sync`."""
    run = subprocess.run([sys.executable, "-c", _CATALOG_PROBE],
                         capture_output=True, text=True, check=True)
    assert run.stdout.split() == []
