"""The sync does not load the MCP server: the daemon runs without its SDK.

Every module of `trove.sync` is imported in a fresh interpreter, and neither
`trove.server` nor any module of the `mcp` package may be loaded on the way,
however indirectly.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from collections.abc import Iterator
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
    assert "trove.sync.runner" in modules
    run = subprocess.run([sys.executable, "-c", _PROBE, *modules],
                         capture_output=True, text=True, check=True)
    assert run.stdout.split() == []


# The nodes with names of their own: a name bound in one is not the module's.
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef,
           ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_QUERY = "query"  # a name bound to trove.query itself
_TROVE = "trove"  # `trove` after `import trove.query`: read as `trove.query.X`


def _own(scope: ast.AST) -> Iterator[ast.AST]:
    """The nodes of `scope` outside the scopes nested in it, those included."""
    for child in ast.iter_child_nodes(scope):
        yield child
        if not isinstance(child, _SCOPES):
            yield from _own(child)


def _absolute(node: ast.ImportFrom, package: str) -> str:
    """The module `node` imports from, a relative one read from `package`."""
    if not node.level:
        return node.module or ""
    parts = package.split(".")
    base = parts[:len(parts) - node.level + 1]
    return ".".join([*base, *([node.module] if node.module else [])])


def _taken(source: str, package: str = "trove") -> set[str]:
    """The names a module of `package` takes from `trove.query`: imported from
    it, or read as attributes of the module imported whole (`from trove import
    query`, `from . import query`, `import trove.query`, under any name) where
    that name is not bound to something else in a function, lambda,
    comprehension or class."""
    taken: set[str] = set()

    def visit(scope: ast.AST, outer: dict[str, str | None]) -> None:
        own = list(_own(scope))
        local: dict[str, str | None] = {}
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            given = scope.args
            for arg in (*given.posonlyargs, *given.args, *given.kwonlyargs,
                        given.vararg, given.kwarg):
                if arg is not None:
                    local[arg.arg] = None
        for node in own:
            if isinstance(node, ast.ImportFrom):
                module = _absolute(node, package)
                for alias in node.names:
                    if module == "trove.query":
                        taken.add(alias.name)
                    whole = (module, alias.name) == ("trove", "query")
                    local[alias.asname or alias.name] = _QUERY if whole else None
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        local[alias.asname] = _QUERY if alias.name == "trove.query" else None
                    elif alias.name == "trove.query":
                        local["trove"] = _TROVE
                    else:
                        local.setdefault(alias.name.split(".")[0], None)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                local.setdefault(node.id, None)
            elif (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                                    ast.ExceptHandler))
                  and node.name):
                local.setdefault(node.name, None)
        for node in own:
            if isinstance(node, (ast.Global, ast.Nonlocal)):
                for name in node.names:
                    local.pop(name, None)
        bound = {**outer, **local}
        for node in own:
            if isinstance(node, _SCOPES):
                # A class's names are not seen from the functions in it.
                visit(node, outer if isinstance(scope, ast.ClassDef) else bound)
            elif isinstance(node, ast.Attribute):
                owner = node.value
                named = isinstance(owner, ast.Name) and bound.get(owner.id) == _QUERY
                through = (isinstance(owner, ast.Attribute) and owner.attr == "query"
                           and isinstance(owner.value, ast.Name)
                           and bound.get(owner.value.id) == _TROVE)
                if named or through:
                    taken.add(node.attr)

    visit(ast.parse(source), {})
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


def test_a_name_query_bound_in_a_function_is_not_the_module() -> None:
    source = (
        "from trove import query\n"
        "def f(query): return query.strip\n"
        "def g():\n    query = 1\n    return query.real\n"
        "def h():\n    def inner(): return query.nested\n    query = 1\n"
        "def k():\n    global query\n    return query.declared\n"
        "class C:\n    query = 1\n    def m(self): return query.method\n"
        "[query.item for query in ()]\n"
        "(lambda query: query.lam)\n"
        "query.module\n"
    )
    assert _taken(source) == {"declared", "method", "module"}


def test_a_relative_import_of_query_is_seen() -> None:
    source = "from . import query\nfrom . import query as q\nfrom .query import a\nquery.b; q.c\n"
    assert _taken(source, "trove") == {"a", "b", "c"}
    assert _taken("from .. import query\nfrom ..query import d\nquery.e\n",
                  "trove.sync") == {"d", "e"}
    # Under trove.sync, `.query` is a module of its own, not trove.query.
    assert _taken("from . import query\nfrom .query import g\nquery.f\n", "trove.sync") == set()


def test_query_gives_out_what_the_package_takes_from_it() -> None:
    """`query.__all__` is the names other modules import from it: none left over
    from what moved away, none taken past it."""
    taken: set[str] = set()
    for path in SYNC.parent.rglob("*.py"):
        if path.name != "query.py" or path.parent != SYNC.parent:
            package = ".".join(path.parent.relative_to(SYNC.parents[1]).parts)
            taken |= _taken(path.read_text(encoding="utf-8"), package)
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
