"""The codes a refusal begins with: `write_base.CODES`, the code that raises them
and README's table name the same ones.

The codes in use are read off the source: the first argument of whatever makes a
refusal (`_makers`), through a conditional expression, an `or` and a helper that
returns the arguments. A code that is no literal there is only one passed on.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator

import pytest
from surface import trees
from test_readme import _table

from trove.write_base import CODES

# The exceptions that take a code first, and the daemon's answer that does.
ROOTS = {"Refused", "Failed"}
ANSWER = ("refusal", "trove.write_base")
# What ends a write under way, `body_write._closed`: its refusal's code is `code=`.
CLOSED = "_closed"
# A parameter given one of the two exceptions to raise.
GIVEN = "Callable[[str, str], Exception]"
# What passes on a code made elsewhere: the one in the daemon's answer, and the two
# parameters of `_closed` (`reason` is none's code: it stands in where `code=` is not
# given, and then the answer is `outcome_unknown` or `partial_write`).
PASSED_ON = {
    ("write_access.py", "code"),
    ("sync/body_write.py", "code"),
    ("sync/body_write.py", "reason"),
}


def _named(node: ast.expr) -> str:
    """A name as the source spells it, one of a module (`write_base.Refused`) too."""
    return ast.unparse(node) if isinstance(node, ast.Name | ast.Attribute) else ""


def _last(node: ast.expr) -> str:
    """The name without the module it is spelled through."""
    return _named(node).rpartition(".")[2]


def _modules(tree: ast.Module) -> Iterator[tuple[str, str]]:
    """What the module may have imported as a module: how it spells it, and its path."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            yield from ((alias.asname or alias.name, f"{node.module}.{alias.name}")
                        for alias in node.names)
        elif isinstance(node, ast.Import):
            yield from ((alias.asname or alias.name, alias.name) for alias in node.names)


def _classes(trees: dict[str, ast.Module]) -> dict[str, bool]:
    """The exceptions that carry a code, by name: whether the class is made with the
    code first, rather than by an `__init__` that gives it, of its own or of its base."""
    found = dict.fromkeys(ROOTS, True)
    classes = [node for tree in trees.values() for node in ast.walk(tree)
               if isinstance(node, ast.ClassDef)]
    while more := [c for c in classes if c.name not in found
                   and any(_last(base) in found for base in c.bases)]:
        for each in more:
            found[each.name] = _over_code(each, found) and not any(
                isinstance(item, ast.FunctionDef) and item.name == "__init__"
                for item in each.body)
    return found


def _over_code(node: ast.ClassDef, classes: dict[str, bool]) -> bool:
    """Whether a base of the class is made with the code first."""
    return any(classes.get(_last(base), False) for base in node.bases)


def _makers(tree: ast.Module, classes: dict[str, bool]) -> set[str]:
    """The names a call of which takes a code first in this module, as it imports,
    defines or is given them."""
    names = {name for name, takes in classes.items() if takes}
    makers = {f"{spelled}.{name}" for spelled, module in _modules(tree)
              for name in (names | {ANSWER[0]} if module == ANSWER[1] else names)}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            makers |= {alias.asname or alias.name for alias in node.names
                       if alias.name in names or (alias.name, node.module) == ANSWER}
        elif isinstance(node, ast.ClassDef) and node.name in names:
            makers.add(node.name)
        elif isinstance(node, ast.FunctionDef):
            args = [*node.args.args, *node.args.kwonlyargs]
            if node.name == ANSWER[0] and args[0].arg == "code":
                makers.add(node.name)
            makers |= {arg.arg for arg in args
                       if arg.annotation is not None and ast.unparse(arg.annotation) == GIVEN}
    return makers


def _given(tree: ast.Module, classes: dict[str, bool]) -> Iterator[ast.expr]:
    """Every expression of this module given as a code."""
    makers = _makers(tree, classes)
    for node in ast.walk(tree):
        if (isinstance(node, ast.ClassDef) and node.name in classes.keys() - ROOTS
                and _over_code(node, classes)):
            for call in ast.walk(node):
                if isinstance(call, ast.Call) and ast.unparse(call.func) == "super().__init__":
                    yield call.args[0]
        elif isinstance(node, ast.Call):
            # `partial(_closed, ..., code=...)` names what it calls among its arguments.
            if any(_named(name) in makers or _last(name) == CLOSED
                   for name in (node.func, *node.args)):
                yield from (word.value for word in node.keywords if word.arg == "code")
            # `type(exc)(exc.code, ...)`: the refusal caught, with more said.
            if node.args and (_named(node.func) in makers
                              or ast.unparse(node.func) == "type(exc)"):
                yield node.args[0]


def _parts(node: ast.expr, tree: ast.Module) -> Iterator[ast.expr]:
    """What the code may be where it is `node`."""
    if isinstance(node, ast.IfExp):
        yield from _parts(node.body, tree)
        yield from _parts(node.orelse, tree)
    elif isinstance(node, ast.BoolOp):
        for value in node.values:
            yield from _parts(value, tree)
    elif isinstance(node, ast.Starred) and isinstance(node.value, ast.Call):
        helper = _named(node.value.func)
        for function in ast.walk(tree):
            if isinstance(function, ast.FunctionDef) and function.name == helper:
                for end in ast.walk(function):
                    if isinstance(end, ast.Return) and isinstance(end.value, ast.Tuple):
                        yield from _parts(end.value.elts[0], tree)
    else:
        yield node


def _in_use(trees: dict[str, ast.Module]) -> tuple[set[str], set[tuple[str, str]]]:
    """The codes the source names, and the expressions that are no literal, by file."""
    classes = _classes(trees)
    codes: set[str] = set()
    others: set[tuple[str, str]] = set()
    for name, tree in trees.items():
        for given in _given(tree, classes):
            for part in _parts(given, tree):
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    codes.add(part.value)
                else:
                    others.add((name, ast.unparse(part)))
    return codes, others


def test_the_codes_declared_are_the_codes_in_use() -> None:
    assert _in_use(trees())[0] == CODES


@pytest.mark.parametrize("raised", [
    pytest.param("from trove import write_base\nraise write_base.Refused('new', 'x')",
                 id="module"),
    pytest.param("from trove import write_base as wb\nraise wb.Refused('new', 'x')", id="as"),
    pytest.param("import trove.write_base\nraise trove.write_base.Refused('new', 'x')",
                 id="dotted"),
    pytest.param("from trove import write_base\nclass Own(write_base.Refused): pass\n"
                 "raise Own('new', 'x')", id="class-of-it"),
    pytest.param("from trove import write_base\nwrite_base.refusal('new', 'x')",
                 id="answer"),
    pytest.param("from trove.sync import body_write\nbody_write._closed(code='new')",
                 id="closed"),
])
def test_a_code_given_through_a_module_is_seen(raised: str) -> None:
    assert "new" in _in_use({"added.py": ast.parse(raised)})[0]


# A refusal with a code of its own, made with what it says alone.
OWN_CODE = """
from trove.write_base import Refused
class Own(Refused):
    def __init__(self, message: str) -> None:
        super().__init__("new", message)
"""


@pytest.mark.parametrize("added", [
    "",
    "class Next(Own):\n    def __init__(self) -> None:\n        super().__init__('some words')",
    "class Next(Own): pass\nraise Next('some words')",
], ids=["the-class", "one-over-it", "one-over-it-with-no-init"])
def test_a_code_a_class_gives_is_seen_and_what_is_said_to_it_is_no_code(added: str) -> None:
    assert _in_use({"added.py": ast.parse(OWN_CODE + added)})[0] == {"new"}


def test_a_code_that_is_no_literal_is_one_passed_on() -> None:
    assert {(name, code) for name, code in _in_use(trees())[1] if code != "exc.code"} == PASSED_ON


def test_readme_has_a_row_for_each_code_and_no_other() -> None:
    rows = _table("### Refusal codes")
    assert [cells[0] for cells in rows] == [f"`{code}`" for code in sorted(CODES)]
    assert all(re.search(r"\w", cells[1]) for cells in rows)
