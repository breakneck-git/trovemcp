"""What a condition may compare a field with: null inside a list of alternatives, a
test that says nothing, and a value of another type than the field's.

The database is a synthetic file (`db_fixtures`); the tools run in process.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import db_fixtures
import pytest
from db_fixtures import NOW_DT, SyncDb, page_id, settings_for

from trove.catalog import Catalog
from trove.errors import BadCondition
from trove.server import Tools
from trove.write_base import Refused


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
    yield Tools(Catalog(settings_for(sync.path), now=lambda: NOW_DT))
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


def test_null_inside_a_list_of_values_does_not_make_the_field_empty(tmp_path: Path) -> None:
    """A rollup of numbers of which one is not filled in holds a value all the same."""
    sync = SyncDb(tmp_path / "rollup.db", {"loans": {"Fees": ("p122", "rollup")}})
    sync.register()
    for n, held in ((11, []), (12, [0, None])):
        sync.put("loans", n, Name=f"Loan {n}", raw={"p122": {
            "id": "p122", "type": "rollup", "rollup": {
                "type": "array", "function": "show_original",
                "array": [{"type": "number", "number": each} for each in held]}}})
    sync.succeed_all()
    tools = Tools(Catalog(settings_for(sync.path), now=lambda: NOW_DT))

    assert tools.query("loans", {"Fees": [0, None]})["count"] == 1
    assert found(tools, {"Fees": {"in": [None]}}) == [11]
    assert found(tools, {"Fees": {"exists": False}}) == [11]
    assert found(tools, {"Fees": {"not_in": [None]}}) == [12]
    assert found(tools, {"Fees": {"in": [None, 0]}}) == [11, 12]
    sync.close()


@pytest.mark.parametrize(("kind", "nothing", "value"), [
    ("number", None, 7), ("rich_text", [], [{"type": "text", "plain_text": "late"}]),
])
def test_a_rollup_whose_every_element_is_empty_has_no_value(
    tmp_path: Path, kind: str, nothing: Any, value: Any
) -> None:
    """To a condition and a sort as to `aggregate`; one element with a value is one."""
    sync = SyncDb(tmp_path / "rollup.db", {"loans": {"Seen": ("p122", "rollup")}})
    sync.register()
    for n, held in ((11, [nothing, nothing]), (12, [nothing, value]), (13, [value]), (14, [])):
        sync.put("loans", n, Name=f"Loan {n}", raw={"p122": {
            "id": "p122", "type": "rollup", "rollup": {
                "type": "array", "function": "show_original",
                "array": [{"type": kind, kind: each} for each in held]}}})
    sync.succeed_all()
    tools = Tools(Catalog(settings_for(sync.path), now=lambda: NOW_DT))

    assert tools.aggregate("loans", group_by="Seen")["without_value"] == 2
    for none in ({"exists": False}, {"in": [None]}):
        assert found(tools, {"Seen": none}) == [11, 14]
    for some in ({"exists": True}, {"not": None}, {"not_in": [None]}):
        assert found(tools, {"Seen": some}) == [12, 13]
    for order in ("asc", "desc"):
        items = tools.query("loans", fields=["Name"], sort="Seen", order=order)["items"]
        assert [item["Name"] for item in items][2:] == ["Loan 11", "Loan 14"]
    sync.close()


@pytest.mark.parametrize("operator", ["in", "not_in"])
def test_null_is_no_page_id(tools: Tools, operator: str) -> None:
    with pytest.raises(Refused, match="None is not a page id"):
        tools.query("loans", {"id": {operator: [None]}})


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


# --- a list compared whole -------------------------------------------------------


def test_tags_are_compared_whole_in_any_order(tools: Tools, tmp_path: Path) -> None:
    sync = SyncDb(tmp_path / "tags.db", {"loans": {"Tags": ("p104", "multi_select")}})
    sync.register()
    for n, tags in ((11, ["urgent", "bug"]), (12, ["bug"]), (13, [])):
        sync.put("loans", n, Name=f"Loan {n}", Tags=tags)
    sync.succeed_all()
    tagged = Tools(Catalog(settings_for(sync.path), now=lambda: NOW_DT))

    for both in (["urgent", "bug"], ["bug", "urgent"]):
        assert found(tagged, {"Tags": both}) == [11]
        assert found(tagged, {"Tags": {"in": [both, ["bug"]]}}) == [11, 12]
        assert found(tagged, {"Tags": {"not": both}}) == [12, 13]
        assert found(tagged, {"any_of": [{"Tags": {"not_in": [both]}}]}) == [12, 13]
    assert found(tagged, {"Tags": ["urgent"]}) == []
    assert found(tagged, {"Tags": []}) == [13]
    sync.close()


# --- a value of another type than the field's -------------------------------------


@pytest.mark.parametrize("test", [
    2026, {"eq": 5}, {"not": 5}, {"in": ["a", 5]}, {"not_in": [True]}, {"contains": 5}, {"eq": {"a": 1}},
], ids=str)
@pytest.mark.parametrize("field", [
    "Name", "Status", "Tags", "Member", "Member.Name", "Member.Status", "url", "version"])
def test_a_text_is_compared_with_a_text_alone(tools: Tools, field: str, test: Any) -> None:
    for where in _where_each(field, test):
        with pytest.raises(BadCondition, match=f"{field}.*takes (a text|the title or the id)"):
            tools.query("loans", where)
        with pytest.raises(BadCondition, match=f"{field}.*takes (a text|the title or the id)"):
            tools.aggregate("loans", "Status", where=where)


@pytest.mark.parametrize("field", ["Name", "Status"])
@pytest.mark.parametrize("test", [["Open"], {"in": [["Open"]]}, {"not": ["Open"]}], ids=str)
def test_a_list_on_a_field_of_one_text_is_refused(tools: Tools, field: str, test: Any) -> None:
    with pytest.raises(BadCondition, match=f"{field}.*takes a text"):
        tools.query("loans", {field: test})


def _where_each(field: str, test: Any) -> list[dict[str, Any]]:
    """The test alone, and as an alternative behind one that every item satisfies."""
    return [{field: test}, {"any_of": [{"archived": False}, {field: test}]}]


@pytest.mark.parametrize("test", [
    True, {"eq": False}, {"not": True}, {"in": [1, True]}, {"not_in": [False]}, "1", {"in": ["1"]}, [True],
    {"eq": ""}, {"in": [None, ""]},
], ids=str)
@pytest.mark.parametrize("field", ["Fee", "Loans.Fee"])
def test_a_number_is_compared_with_a_number_alone(tools: Tools, field: str, test: Any) -> None:
    collection = "members" if "." in field else "loans"
    for where in _where_each(field, test):
        with pytest.raises(BadCondition, match=f"{field}.*of type number.*takes a number"):
            tools.query(collection, where)


@pytest.mark.parametrize("test", [
    1, {"eq": 0}, {"not": 1}, {"in": [True, 1]}, {"not_in": [0]}, "true", [1], {"eq": ""},
], ids=str)
@pytest.mark.parametrize("field", ["Paid", "archived", "Member.Left"])
def test_a_checkbox_is_compared_with_true_or_false_alone(
    tools: Tools, field: str, test: Any
) -> None:
    for where in _where_each(field, test):
        with pytest.raises(BadCondition, match=f"{field}.*takes true or false"):
            tools.query("loans", where)


@pytest.mark.parametrize("field, operand", [
    ("Fee", "1"), ("Fee", 1), ("Fee", ""), ("Paid", "true"), ("Paid", True), ("archived", False),
])
def test_contains_on_a_number_or_a_checkbox_is_refused(
    tools: Tools, field: str, operand: Any
) -> None:
    for where in _where_each(field, {"contains": operand}):
        with pytest.raises(BadCondition, match=f"{field}.*contains looks for a part of a text"):
            tools.query("loans", where)


@pytest.mark.parametrize("where, kept", [
    ({"Fee": 1}, [12]), ({"Fee": 1.0}, [12]), ({"Fee": 0}, [13]), ({"Fee": {"in": [0, 1]}}, [12, 13]),
    ({"Fee": None}, [11]), ({"Fee": {"not": None}}, [12, 13]), ({"Fee": {"not": 1}}, [11, 13]),
    ({"Fee": {"exists": True}}, [12, 13]),
    ({"Paid": True}, [12]), ({"Paid": {"not": True}}, [11, 13]), ({"Paid": {"in": [False]}}, [11, 13]),
    ({"archived": False}, [11, 12, 13]), ({"Member.Left": True}, [12]), ({"Member.Left": False}, [13]),
    # A path reaches a set of values: contains asks whether the value is one of them.
    ({"Member.Left": {"contains": True}}, [12]), ({"Member.Left": [True]}, [12]),
], ids=str)
def test_a_value_of_the_fields_type_is_compared_as_before(
    tools: Tools, where: dict[str, Any], kept: list[int]
) -> None:
    assert found(tools, where) == kept


def test_a_list_on_a_field_that_holds_one_value_is_refused(tools: Tools) -> None:
    for where in ({"Fee": [1]}, {"Fee": {"in": [[1]]}}, {"Paid": [True]}):
        with pytest.raises(BadCondition, match="takes (a number|true or false)"):
            tools.query("loans", where)


def test_contains_through_a_path_takes_a_value_of_the_end_fields_type(tools: Tools) -> None:
    with pytest.raises(BadCondition, match="Member.Left.*takes true or false"):
        tools.query("loans", {"Member.Left": {"contains": 1}})


# --- archived: false on every page that an answer can have ------------------------


@pytest.mark.parametrize("where", [
    {"archived": True}, {"archived": {"eq": True}}, {"archived": {"in": [True]}},
    {"archived": {"not": False}}, {"archived": {"not_in": [False]}}, {"archived": None},
    {"archived": {"exists": False}}, {"any_of": [{"archived": True}, {"Name": "Drill"}]},
    {"Member.archived": True}, {"Member.archived": {"contains": True}},
    {"Member.archived": [True]},
], ids=str)
def test_archived_asked_for_what_no_page_here_is_is_refused(
    tools: Tools, where: dict[str, Any]
) -> None:
    for call in (lambda: tools.query("loans", where),
                 lambda: tools.aggregate("loans", "Status", where=where)):
        with pytest.raises(BadCondition, match="archived is false on every page.*in the trash"):
            call()


@pytest.mark.parametrize("where, kept", [
    ({"archived": {"not": True}}, [11, 12, 13]), ({"archived": {"in": [True, False]}}, [11, 12, 13]),
    ({"archived": {"exists": True}}, [11, 12, 13]), ({"archived": {"not": None}}, [11, 12, 13]),
    # At the end of a path a loan with no member has no value.
    ({"Member.archived": False}, [12, 13]), ({"Member.archived": {"not": False}}, [11]),
    ({"Member.archived": None}, [11]), ({"Member.archived": {"contains": False}}, [12, 13]),
    ({"Member.archived": [False]}, [12, 13]), ({"Member.archived": {"exists": True}}, [12, 13]),
    # Only a loan whose member the database lacks could meet it.
    ({"Member.archived": {"exists": True, "not": False}}, []),
], ids=str)
def test_archived_asked_for_what_a_page_here_can_be_is_answered(
    tools: Tools, where: dict[str, Any], kept: list[int]
) -> None:
    assert found(tools, where) == kept


@pytest.mark.parametrize("field, test, said", [
    ("Member.archived", {"contains": [False]}, "contains looks for one value"),
    ("Member.archived", {"eq": True, "after": "2026-10-01"}, "after cannot compare|after does not select by"),
    ("archived", {"eq": True, "after": "2026-10-01"}, "after does not select by"),
    *[(field, test, said) for field in ("archived", "Member.archived") for test, said in (
        ({"eq": True, "in": True}, "in expects a list of values"),
        ({"eq": True, "not_in": False}, "not_in expects a list of values"),
        ({"eq": True, "exists": "yes"}, "exists expects true or false"),
        ({"eq": True, "like": 1}, "unknown operator 'like'"),
        ({}, "an empty test"))],
], ids=str)
def test_a_test_of_archived_that_cannot_be_read_is_refused_for_that(
    tools: Tools, field: str, test: dict[str, Any], said: str
) -> None:
    """Though no page would meet it."""
    with pytest.raises(BadCondition, match=said) as refused:
        tools.query("loans", {field: test})
    assert "leave the condition out" not in str(refused.value)


def test_archived_is_asked_of_a_page_known_beside_one_the_database_lacks(tmp_path: Path) -> None:
    """Only such a loan has a member not archived and is more than a list of one false."""
    sync = SyncDb(tmp_path / "trove.db")
    sync.register()
    sync.put("members", 1, Name="Greta")
    sync.put("loans", 11, Name="known", Member=[page_id(1)])
    sync.put("loans", 12, Name="both", Member=[page_id(1), page_id(98)])
    sync.succeed_all()
    tools = Tools(Catalog(settings_for(sync.path), now=lambda: NOW_DT))

    assert found(tools, {"Member.archived": {"eq": False, "not": [False]}}) == [12]
    sync.close()


# --- a part of a time is looked for in its text, which is in UTC --------------------


def _late(tmp_path: Path) -> SyncDb:
    sync = SyncDb(tmp_path / "late.db")
    sync.register()
    sync.put("members", 1, Name="Greta")
    sync.put("loans", 11, Name="late", Member=[page_id(1)])
    sync.conn.execute("UPDATE pages SET created_time = '2026-10-01T23:30:00.000Z', "
                      "last_edited_time = '2026-10-01T23:30:00.000Z'")
    sync.succeed_all()
    return sync


@pytest.mark.parametrize("field", ["created_time", "last_edited_time"])
@pytest.mark.parametrize("timezone, days", [("+05:00", 0), ("Asia/Tokyo", 0), ("UTC", 1),
                                            (None, 1)])
def test_a_part_of_a_time_says_that_it_is_of_the_text_in_utc(
    tmp_path: Path, timezone: str | None, days: int, field: str
) -> None:
    """The page was made at 23:30 of the first in UTC, which is the second to the east."""
    sync = _late(tmp_path)
    tools = Tools(Catalog(settings_for(sync.path, timezone=timezone), now=lambda: NOW_DT))
    part = {field: {"contains": "2026-10-01"}}
    day = {field: {"on_or_after": "2026-10-01", "on_or_before": "2026-10-01"}}

    said = [tools.query("loans", part)["degraded"],
            tools.query("loans", {"any_of": [part, {"Name": "x"}]})["degraded"],
            tools.aggregate("loans", "Name", where=part)["degraded"]]

    assert tools.query("loans", part)["count"] == 1
    assert tools.query("loans", day)["count"] == days
    if days:
        assert said == [[], [], []]
    else:
        assert said[0] == said[1] == said[2] and len(said[0]) == 1
        [line] = said[0]
        for word in (field, "contains", "UTC", "on_or_after", "on_or_before"):
            assert word in line
    # A day compared as one, a whole time, the end of a path, a part of any other text, and a
    # part that is none say nothing.
    for where in (day, {field: "2026-10-01T23:30:00.000Z"}, {field: {"contains": None}},
                  {f"Member.{field}": {"contains": "2026-10-01"}}, {"Name": {"contains": "la"}}):
        assert tools.query("loans", where)["degraded"] == []
    sync.close()


@pytest.mark.parametrize("timezone, lines", [
    *[(name, 0) for name in ("Etc/UTC", "GMT", "Etc/GMT", "Zulu", "+00:00", "Africa/Abidjan")],
    ("Europe/London", 1), ("Africa/Casablanca", 1), ("Africa/Sao_Tome", 1),
])
def test_a_part_of_a_time_says_nothing_where_the_clock_is_always_that_of_utc(
    tmp_path: Path, timezone: str, lines: int
) -> None:
    """Whatever the zone is called; that of London is not in summer, and that of Sao Tome was
    an hour ahead in 2018 alone."""
    sync = _late(tmp_path)
    tools = Tools(Catalog(settings_for(sync.path, timezone=timezone), now=lambda: NOW_DT))

    answer = tools.query("loans", {"created_time": {"contains": "2026-10"}})

    assert len(answer["degraded"]) == lines
    sync.close()


# --- a formula that gives true on one page and 1 on another -------------------------


def _formula(value: bool | int) -> dict[str, Any]:
    kind = "boolean" if isinstance(value, bool) else "number"
    return {"p190": {"id": "p190", "type": "formula", "formula": {"type": kind, kind: value}}}


@pytest.fixture
def mixed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Tools]:
    """Members 1, 2 and 3 give true, 1 and nothing; loan 11 leads to the first, 12 to the
    second, 13 to both and 14 to one the database lacks. The loans give true, 1, 0 and true."""
    monkeypatch.setitem(db_fixtures._EMPTY, "formula", {"type": "string", "string": None})
    both = {"Mixed": ("p190", "formula")}
    sync = SyncDb(tmp_path / "mixed.db", {"members": both, "loans": both})
    sync.register()
    sync.put("members", 1, Name="Greta", raw=_formula(True))
    sync.put("members", 2, Name="Hal", raw=_formula(1))
    sync.put("members", 3, Name="Ida")
    for n, members, value in ((11, [1], True), (12, [2], 1), (13, [1, 2], 0), (14, [98], True)):
        sync.put("loans", n, Name=f"Loan {n}", Member=[page_id(m) for m in members],
                 raw=_formula(value))
    sync.succeed_all()
    yield Tools(Catalog(settings_for(sync.path), now=lambda: NOW_DT))
    sync.close()


@pytest.mark.parametrize("where, kept", [
    ({"Mixed": True}, [11, 14]), ({"Mixed": 1}, [12]), ({"Mixed": False}, []), ({"Mixed": 0}, [13]),
    ({"Member.Mixed": True}, [11, 13]), ({"Member.Mixed": 1}, [12, 13]),
    ({"Member.Mixed": [True, 1]}, [13]), ({"Member.Mixed": [1]}, [12]),
    ({"Member.Mixed": {"contains": 1}}, [12, 13]), ({"Member.Mixed": {"in": [True]}}, [11, 13]),
    ({"Member.Mixed": {"not": True}}, [12, 14]),
], ids=str)
def test_true_and_1_of_a_formula_are_told_apart_at_the_end_of_a_path_too(
    mixed: Tools, where: dict[str, Any], kept: list[int]
) -> None:
    assert found(mixed, where) == kept


def test_true_and_1_at_the_end_of_a_path_are_groups_of_their_own(mixed: Tools) -> None:
    answer = mixed.aggregate("loans", "Member.Mixed")

    assert [(repr(each["key"]), each["value"]) for each in answer["groups"]] == [
        ("1", 2), ("True", 2)]
    assert answer["counted_in_several_groups"] == 1


def test_true_taken_for_1_does_not_hide_that_a_lost_link_decides(mixed: Tools) -> None:
    """Loan 14 gives true, not 1: it is kept by the other alternative alone, which hangs on
    a member the database lacks."""
    where = {"any_of": [{"Mixed": 1}, {"Member": {"not": "Greta"}}]}
    answer = mixed.query("loans", where)

    assert found(mixed, where) == [12, 14]
    assert answer["undetermined"]["ids"] == [page_id(14)]
    # Asked for true, it is kept by that alternative, whoever the member is.
    where = {"any_of": [{"Mixed": True}, {"Member": {"not": "Greta"}}]}
    assert found(mixed, where) == [11, 12, 14]
    assert "undetermined" not in mixed.query("loans", where)
