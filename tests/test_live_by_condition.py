"""The live items and the finished ones, told apart by conditions in `where`: a status
among some values, a ticked checkbox, a rollup of the checkbox of a related page. An
item with no status, no related page or an empty rollup is live.

Every id and name here is invented.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from db_fixtures import NOW, NOW_DT, SyncDb, page_id, schema, settings_for

from trove.catalog import Catalog
from trove.server import Tools
from trove.sync import write

GRETA, AMOS, MISSING = page_id(1), page_id(2), page_id(99)
FIELDS = {"Shelved": ("p201", "checkbox"), "Member left": ("p202", "rollup"),
          "Written off": ("p203", "formula")}
# name: status, the checkbox, the elements of the rollup, the members, the formula.
LOANS: dict[str, tuple[str | None, bool, list[bool | None], list[str], bool | None]] = {
    "open": ("Open", False, [False], [GRETA], False),
    "no status": (None, False, [False], [GRETA], False),
    "no member": ("Open", False, [], [], False),
    "nothing at all": (None, False, [], [], None),
    "a rollup of nothing": ("Open", False, [None], [GRETA], False),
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

ROLES: dict[str, dict[str, Any]] = {
    "status": {"status_field": "p002", "closed_status": ("Done",)},
    "checkbox": {"archived_fields": ("p201",)},
    "rollup": {"archived_rollup": "p202"},
    "formula": {"archived_fields": ("p203",)},
}
CASES = [
    pytest.param(["status"], {"Status": {"not_in": ["Done"]}}, {"Status": {"in": ["Done"]}},
                 BY_STATUS, id="status"),
    pytest.param(["checkbox"], {"Shelved": False}, {"Shelved": True}, BY_CHECKBOX, id="checkbox"),
    pytest.param(["rollup"], {"Member left": {"not": True}}, {"Member left": {"contains": True}},
                 BY_ROLLUP, id="rollup"),
    pytest.param(["formula"], {"Written off": {"not": True}}, {"Written off": True},
                 {"written off"}, id="formula"),
    pytest.param(
        ["status", "checkbox", "rollup"],
        {"Status": {"not_in": ["Done"]}, "Shelved": False, "Member left": {"not": True}},
        {"any_of": [{"Status": {"in": ["Done"]}}, {"Shelved": True},
                    {"Member left": {"contains": True}}]},
        BY_STATUS | BY_CHECKBOX | BY_ROLLUP, id="all three"),
]


def tools_over(sync_db: SyncDb, roles: list[str]) -> Tools:
    """Over `LOANS`, with `roles` declared of them."""
    loans = sync_db.sources["loans"]
    write.store_schema(sync_db.conn, loans, schema("loans", FIELDS), NOW)
    sync_db.gone("loans", [page_id(11), page_id(12)])
    for n, (name, (status, shelved, left, members, off)) in enumerate(LOANS.items(), start=50):
        sync_db.put("loans", n, Name=name, Status=status, Member=members, raw={
            "p201": {"id": "p201", "type": "checkbox", "checkbox": shelved},
            "p202": {"id": "p202", "type": "rollup", "rollup": {
                "type": "array", "function": "show_original",
                "array": [{"type": "checkbox", "checkbox": each} for each in left]}},
            "p203": {"id": "p203", "type": "formula",
                     "formula": {"type": "boolean", "boolean": off}}})
    declared: dict[str, Any] = {
        "status_field": None, "closed_status": (), "archived_fields": (), "archived_rollup": None}
    for role in roles:
        declared.update(ROLES[role])
    base = settings_for(sync_db.path)
    settings = replace(base, sources=tuple(
        replace(source, **declared) if source.name == "loans" else source
        for source in base.sources))
    return Tools(Catalog(settings, now=lambda: NOW_DT))


def names(answer: dict[str, Any]) -> set[str]:
    return {item["Name"] for item in answer["items"]}


@pytest.mark.parametrize(("roles", "live", "finished", "expected"), CASES)
def test_conditions_part_the_items_into_live_and_finished(
    sync_db: SyncDb, roles: list[str], live: dict[str, Any], finished: dict[str, Any],
    expected: set[str],
) -> None:
    tools = tools_over(sync_db, roles)

    assert names(tools.query("loans", finished)) == expected
    assert names(tools.query("loans", live)) == set(LOANS) - expected
    assert names(tools.query("loans", state="closed")) == expected
    assert names(tools.query("loans", state="active")) == set(LOANS) - expected


def test_a_path_to_the_checkbox_parts_them_too_but_for_a_page_not_held(sync_db: SyncDb) -> None:
    """The rollup holds the checkbox of a page the database lacks, a path does not
    reach it: the item is kept as live, and named in `undetermined`."""
    tools = tools_over(sync_db, ["rollup"])

    live = tools.query("loans", {"Member.Left": {"not": True}})
    finished = tools.query("loans", {"Member.Left": {"contains": True}})

    assert names(finished) == BY_ROLLUP - {"a member not held"}
    assert names(live) == set(LOANS) - names(finished)
    assert live["undetermined"]["count"] == 1
