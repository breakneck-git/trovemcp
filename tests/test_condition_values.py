"""What a condition may compare a field with: null inside a list of alternatives, a
test that says nothing, and a value of another type than the field's.

The database is a synthetic file (`db_fixtures`); the tools run in process.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import NOW_DT, SyncDb, page_id, settings_for

from trove.catalog import Catalog
from trove.config import Scenarios
from trove.errors import BadCondition
from trove.server import Tools


@pytest.fixture
def tools(tmp_path: Path) -> Iterator[Tools]:
    """Three loans: 11 with nothing in it, 12 and 13 with a value in every field."""
    sync = SyncDb(tmp_path / "trove.db", {
        "loans": {"Tags": ("p104", "multi_select"), "Paid": ("p121", "checkbox")}})
    sync.register()
    sync.put("members", 1, Name="Greta", Status="Active", Left=True)
    sync.put("members", 2, Name="Hal", Status=None, Left=False)
    sync.put("loans", 11, Name="", Status=None, Member=[], Tags=[], Fee=None, Due=None, Paid=False)
    sync.put("loans", 12, Name="Drill", Status="Open", Member=[page_id(1)], Tags=["a"], Fee=1,
             Due={"start": "2026-10-21", "end": None}, Paid=True)
    sync.put("loans", 13, Name="Saw", Status="Done", Member=[page_id(2)], Tags=["b"], Fee=0,
             Due={"start": "2026-10-22", "end": None}, Paid=False)
    sync.succeed_all()
    yield Tools(Catalog(settings_for(sync.path), now=lambda: NOW_DT), Scenarios())
    sync.close()


def found(tools: Tools, where: dict[str, Any]) -> list[int]:
    """The loans the condition keeps, by their number."""
    items = tools.query("loans", where, ["Name"])["items"]
    return sorted(int(item["id"][-2:]) for item in items)


# --- null among the alternatives of in and not_in --------------------------------


@pytest.mark.parametrize("field", ["Name", "Status", "Member", "Tags", "Fee", "Due"])
def test_null_among_alternatives_is_no_value_as_exists_reads_it(tools: Tools, field: str) -> None:
    assert found(tools, {field: {"in": [None]}}) == [11] == found(tools, {field: {"exists": False}})
    assert found(tools, {field: {"not_in": [None]}}) == [12, 13]


@pytest.mark.parametrize("field, value", [
    ("Name", "Drill"), ("Status", "Open"), ("Member", "Greta"), ("Member", page_id(1)),
    ("Tags", "a"), ("Tags", ["a"]), ("Fee", 1),
])
def test_null_stands_beside_other_alternatives(tools: Tools, field: str, value: Any) -> None:
    assert found(tools, {field: {"in": [None, value]}}) == [11, 12]
    assert found(tools, {field: {"not_in": [None, value]}}) == [13]


def test_null_among_alternatives_is_a_path_that_reaches_nothing(tools: Tools) -> None:
    # Loan 11 has no member, the member of 13 has no status.
    assert found(tools, {"Member.Status": {"in": [None]}}) == [11, 13]
    assert found(tools, {"Member.Status": {"in": [None]}}) == found(tools, {"Member.Status": None})
    assert found(tools, {"Member.Status": {"not_in": [None]}}) == [12]
    assert found(tools, {"Member.Status": {"in": [None, "Active"]}}) == [11, 12, 13]


# --- a test that says nothing -----------------------------------------------------


@pytest.mark.parametrize("where", [
    {"Name": {}}, {"Member": {}}, {"Member.Status": {}}, {"id": {}}, {"Name": "Drill", "Fee": {}},
    {"any_of": [{"Name": "Drill"}, {"Fee": {}}]},
], ids=str)
def test_an_empty_test_of_a_field_is_refused_with_what_to_write(
    tools: Tools, where: dict[str, Any]
) -> None:
    with pytest.raises(BadCondition, match='would match every item.*{"exists": true}'):
        tools.query("loans", where)
    with pytest.raises(BadCondition, match='would match every item.*{"exists": true}'):
        tools.aggregate("loans", "Status", where=where)


def test_a_condition_on_no_field_is_every_item(tools: Tools) -> None:
    assert found(tools, {}) == [11, 12, 13]
