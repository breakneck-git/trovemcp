"""The live items and the finished ones, told apart by conditions in `where`: a status
among some values, a ticked checkbox, a rollup of the checkbox of a related page. An
item with no status, no related page, an empty rollup or a checkbox not read yet is live.

Every id and name here is invented.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import NOW, NOW_DT, SyncDb, page_id, schema, settings_for

from trove.catalog import Catalog
from trove.server import Tools
from trove.sync import write

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
GRETA, AMOS, MISSING = page_id(1), page_id(2), page_id(99)
FIELDS = {"Shelved": ("p201", "checkbox"), "Member left": ("p202", "rollup"),
          "Written off": ("p203", "formula")}
# name: status, the checkbox (None: a page not read since the property was added), the
# elements of the rollup, the members, the formula.
LOANS: dict[str, tuple[str | None, bool | None, list[bool | None], list[str], bool | None]] = {
    "open": ("Open", False, [False], [GRETA], False),
    "no status": (None, False, [False], [GRETA], False),
    "no member": ("Open", False, [], [], False),
    "nothing at all": (None, False, [], [], None),
    "a rollup of nothing": ("Open", False, [None], [GRETA], False),
    "no checkbox": ("Open", None, [False], [GRETA], False),
    "done": ("Done", False, [False], [GRETA], False),
    "done, no member": ("Done", False, [], [], None),
    "shelved": ("Open", True, [False], [GRETA], False),
    "shelved, no status": (None, True, [], [], False),
    "member left": ("Open", False, [True], [AMOS], False),
    "member left, no status": (None, False, [True], [AMOS], False),
    "one of two left": ("Open", False, [False, True], [GRETA, AMOS], False),
    "a member not held": ("Open", False, [True], [MISSING], False),
    "written off": ("Open", False, [False], [GRETA], True),
}
BY_STATUS = {"done", "done, no member"}
BY_CHECKBOX = {"shelved", "shelved, no status"}
BY_ROLLUP = {"member left", "member left, no status", "one of two left", "a member not held"}

CASES = [
    pytest.param({"Status": {"not_in": ["Done"]}}, {"Status": {"in": ["Done"]}},
                 BY_STATUS, id="status"),
    pytest.param({"Shelved": {"not": True}}, {"Shelved": True}, BY_CHECKBOX, id="checkbox"),
    pytest.param({"Member left": {"not": True}}, {"Member left": {"contains": True}},
                 BY_ROLLUP, id="rollup"),
    pytest.param({"Written off": {"not": True}}, {"Written off": True},
                 {"written off"}, id="formula"),
    pytest.param(
        {"Status": {"not_in": ["Done"]}, "Shelved": {"not": True},
         "Member left": {"not": True}},
        {"any_of": [{"Status": {"in": ["Done"]}}, {"Shelved": True},
                    {"Member left": {"contains": True}}]},
        BY_STATUS | BY_CHECKBOX | BY_ROLLUP, id="all three"),
]


def tools_over(sync_db: SyncDb) -> Tools:
    """Over `LOANS`."""
    loans = sync_db.sources["loans"]
    write.store_schema(sync_db.conn, loans, schema("loans", FIELDS), NOW)
    sync_db.gone("loans", [page_id(11), page_id(12)])
    for n, (name, (status, shelved, left, members, off)) in enumerate(LOANS.items(), start=50):
        sync_db.put("loans", n, Name=name, Status=status, Member=members, raw={
            **({} if shelved is None else {
                "p201": {"id": "p201", "type": "checkbox", "checkbox": shelved}}),
            "p202": {"id": "p202", "type": "rollup", "rollup": {
                "type": "array", "function": "show_original",
                "array": [{"type": "checkbox", "checkbox": each} for each in left]}},
            "p203": {"id": "p203", "type": "formula",
                     "formula": {"type": "boolean", "boolean": off}}})
    return Tools(Catalog(settings_for(sync_db.path), now=lambda: NOW_DT))


def names(answer: dict[str, Any]) -> set[str]:
    return {item["Name"] for item in answer["items"]}


@pytest.mark.parametrize(("live", "finished", "expected"), CASES)
def test_conditions_part_the_items_into_live_and_finished(
    sync_db: SyncDb, live: dict[str, Any], finished: dict[str, Any], expected: set[str]
) -> None:
    tools = tools_over(sync_db)

    assert names(tools.query("loans", finished)) == expected
    assert names(tools.query("loans", live)) == set(LOANS) - expected


def test_a_path_to_the_checkbox_parts_them_too_but_for_a_page_not_held(sync_db: SyncDb) -> None:
    """The rollup holds the checkbox of a page the database lacks, a path does not
    reach it: the item is kept as live, and named in `undetermined`."""
    tools = tools_over(sync_db)

    live = tools.query("loans", {"Member.Left": {"not": True}})
    finished = tools.query("loans", {"Member.Left": {"contains": True}})

    assert names(finished) == BY_ROLLUP - {"a member not held"}
    assert names(live) == set(LOANS) - names(finished)
    assert live["undetermined"]["count"] == 1


def test_the_two_conditions_of_readme_part_the_items_so(sync_db: SyncDb) -> None:
    """Its names are of another database: they are put in the terms of this one."""
    section = README.read_text(encoding="utf-8").split("### Live items and finished ones")[1]
    here = section.replace("Resolved", "Done").replace("Place closed", "Member left")
    live, finished = (json.loads(block.split("```")[0]) for block in here.split("```json")[1:3])
    tools = tools_over(sync_db)

    assert names(tools.query("loans", finished)) == BY_STATUS | BY_CHECKBOX | BY_ROLLUP
    assert names(tools.query("loans", live)) == set(LOANS) - names(tools.query("loans", finished))


def test_the_condition_of_the_changelog_keeps_every_live_item(sync_db: SyncDb) -> None:
    entry = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").split('Instead of `state="active"`')[1]
    here = entry.replace("Resolved", "Done").replace("Place closed", "Member left")
    live, finished = (json.loads(each.split("`")[0]) for each in here.split("`where=")[1:3])
    tools = tools_over(sync_db)

    assert names(tools.query("loans", finished)) == BY_STATUS | BY_CHECKBOX | BY_ROLLUP
    assert names(tools.query("loans", live)) == set(LOANS) - names(tools.query("loans", finished))


@pytest.mark.parametrize(("gives", "values", "live", "finished"), [
    ("boolean", [None, False, True], {"not": True}, True),
    ("string", [None, "", "Sold", "0", " "], {"exists": False}, {"exists": True}),
    ("date", [None, {"start": "2026-10-21", "end": None}], {"exists": False}, {"exists": True}),
    ("number", [None, 0, 1, -2.5], {"in": [None, 0]}, {"not_in": [None, 0]}),
])
def test_a_formula_of_any_type_finishes_an_item_by_the_conditions_of_readme(
    sync_db: SyncDb, gives: str, values: list[Any], live: Any, finished: Any
) -> None:
    """`archived_fields` of 0.3.2 took an item for finished by any value of the formula but
    none, an empty text, false and 0: what `bool` says of it."""
    section = README.read_text(encoding="utf-8").split("### Live items and finished ones")[1]
    section = section.split("\n## ")[0]
    for condition in (live, finished):
        assert f"`{json.dumps(condition)}`" in section
    write.store_schema(sync_db.conn, sync_db.sources["loans"], schema("loans", FIELDS), NOW)
    sync_db.gone("loans", [page_id(11), page_id(12)])
    for n, value in enumerate(values, start=50):
        sync_db.put("loans", n, Name=repr(value), raw={
            "p203": {"id": "p203", "type": "formula", "formula": {"type": gives, gives: value}}})
    tools = Tools(Catalog(settings_for(sync_db.path), now=lambda: NOW_DT))

    assert names(tools.query("loans", {"Written off": live})) == {repr(v) for v in values if not v}
    assert names(tools.query("loans", {"Written off": finished})) == {repr(v) for v in values if v}
