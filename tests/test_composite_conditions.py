"""Conditions on a value the database holds otherwise than its cell shows it: an ID, a file,
a place, a verification, a date or a time that a formula or a rollup gives.

A condition is answered by what the cell shows, or refused with what to ask instead: no
rows, or every row, only where that is so. The database is a synthetic file
(`db_fixtures`); the tools run in process.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import NOW_DT, SyncDb, page_id, settings_for

from trove.catalog import Catalog
from trove.errors import BadCondition
from trove.server import Tools

_KINDS = {
    "Ticket": "unique_id", "Bare": "unique_id", "Files": "files", "Place": "place",
    "Verified": "verification", "Made": "created_time",
    "Fx text": "formula", "Fx number": "formula", "Fx check": "formula", "Fx date": "formula",
    "Fx mixed": "formula", "Fx none": "formula",
    "Sum": "rollup", "Latest": "rollup", "Rl number": "rollup", "Rl text": "rollup",
    "Rl check": "rollup", "Rl date": "rollup", "Rl made": "rollup", "Rl file": "rollup",
    "Rl ticket": "rollup", "Rl place": "rollup", "Rl verified": "rollup",
}
_EXTRA = {name: (f"z{n:03}", kind) for n, (name, kind) in enumerate(_KINDS.items())}


def _day(start: str, end: str | None = None) -> dict[str, Any]:
    return {"start": start, "end": end, "time_zone": None}


def _file(name: str, url: str | None = None) -> dict[str, Any]:
    return ({"name": name, "type": "file", "file": {}} if url is None else
            {"name": name, "type": "external", "external": {"url": url}})


def _given(kind: str, value: Any) -> dict[str, Any]:
    return {"type": kind, kind: value}


def _rolled(*values: dict[str, Any]) -> dict[str, Any]:
    return {**_given("array", list(values)), "function": "show_original"}


def _place(number: int) -> dict[str, Any]:
    return {"lat": 1.5, "lon": 2.5, "name": f"Hill {number}", "address": None}


def _checked(state: str) -> dict[str, Any]:
    return {"state": state, "verified_by": None, "date": None}


def _row(number: int, day: str, file: str, *, text: str, check: bool) -> dict[str, Any]:
    """The API's value of every field, for a row told apart by its number, day and file."""
    made = f"{day}T09:00:00.000Z"
    return {
        "Ticket": {"prefix": "TK", "number": number}, "Bare": {"prefix": None, "number": number},
        "Files": [_file(file), _file("all.txt", "https://example.test/all.txt")],
        "Place": _place(number),
        "Verified": _checked("verified" if check else "expired"),
        "Made": made,
        "Fx text": _given("string", text), "Fx number": _given("number", number),
        "Fx check": _given("boolean", check), "Fx date": _given("date", _day(day)),
        "Fx mixed": _given("string", text) if check else _given("number", number),
        "Fx none": _given("string", None),
        "Sum": {**_given("number", number), "function": "sum"},
        "Latest": {**_given("date", _day(day)), "function": "latest_date"},
        "Rl number": _rolled(_given("number", number)),
        "Rl text": _rolled(_given("rich_text", [{"plain_text": text}])),
        "Rl check": _rolled(_given("checkbox", check)),
        "Rl date": _rolled(_given("date", _day(day))),
        "Rl made": _rolled(_given("created_time", made)),
        "Rl file": _rolled(_given("files", [_file(file)])),
        "Rl ticket": _rolled(_given("unique_id", {"prefix": "TK", "number": number})),
        "Rl place": _rolled(_given("place", _place(number))),
        "Rl verified": _rolled(_given("verification", _checked("verified" if check else "expired"))),
    }


_NOTHING: dict[str, Any] = {
    **dict.fromkeys(_KINDS), "Files": [],
    **{name: _given("string", None) for name in _KINDS if name.startswith("Fx")},
    **{name: _rolled() for name in _KINDS if name.startswith("Rl")},
    "Sum": {**_given("number", None), "function": "sum"},
    "Latest": {**_given("date", None), "function": "latest_date"},
}


def _raw(values: dict[str, Any]) -> dict[str, Any]:
    return {_EXTRA[name][0]: {"id": _EXTRA[name][0], **_given(_KINDS[name], value)}
            for name, value in values.items()}


@pytest.fixture(autouse=True)
def _every_kind_can_be_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    import db_fixtures

    for kind in _KINDS.values():
        if kind not in db_fixtures._EMPTY:
            monkeypatch.setitem(db_fixtures._EMPTY, kind, None)


def _tools_over(path: Path, rows: dict[str, dict[str, Any]]) -> Tools:
    """Members 1, 2, ... named by `rows`, each with its values and nothing else, and loans 11,
    12, ... of the same names that point at them one each: what a field answers, the end of a
    path must too."""
    sync = SyncDb(path, {"members": _EXTRA})
    sync.register()
    for n, (name, values) in enumerate(rows.items(), start=1):
        sync.put("members", n, Name=name, raw=_raw({**_NOTHING, **values}))
        sync.put("loans", 10 + n, Name=name, Member=[page_id(n)])
    sync.succeed_all()
    sync.close()
    return Tools(Catalog(settings_for(path, timezone="UTC"), now=lambda: NOW_DT))


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    """A and B with a value in every field, and C with none."""
    return _tools_over(tmp_path / "trove.db", {
        "A": _row(10, "2026-10-10", "plan.pdf", text="10", check=True),
        "B": _row(1, "2026-10-02", "b.png", text="x", check=False),
        "C": {},
    })


Ask = Callable[[Tools, str, Any], str]


def _of_field(tools: Tools, field: str, test: Any) -> str:
    return "".join(i["Name"] for i in tools.query("members", {field: test}, ["Name"])["items"])


def _of_path(tools: Tools, field: str, test: Any) -> str:
    return "".join(i["Name"] for i in
                   tools.query("loans", {f"Member.{field}": test}, ["Name"])["items"])


def _of_alternative(tools: Tools, field: str, test: Any) -> str:
    where = {"any_of": [{"Name": "nobody"}, {field: test}]}
    return "".join(i["Name"] for i in tools.query("members", where, ["Name"])["items"])


everywhere = pytest.mark.parametrize(
    "ask", [_of_field, _of_path, _of_alternative], ids=["field", "path", "any_of"])


# --- a file by its name -----------------------------------------------------------


@pytest.mark.parametrize("field", ["Files", "Rl file"])
@pytest.mark.parametrize("test, names", [
    ({"contains": "plan.pdf"}, "A"), ({"in": ["plan.pdf", "b.png"]}, "AB"),
    ({"not": "plan.pdf"}, "BC"), ({"not_in": ["plan.pdf"]}, "BC"),
    ({"contains": "plan"}, ""),  # one whole element of a list, as of tags
    ({"contains": {"name": "plan.pdf", "url": None}}, "A"),
    ({"contains": {"name": "plan.pdf", "url": "https://example.test/plan.pdf"}}, ""),
    ({"in": [{"name": "plan.pdf", "url": None}, "b.png"]}, "AB"),
    ({"not": {"name": "plan.pdf", "url": None}}, "BC"),
    (None, "C"), ({"exists": True}, "AB"), ({"exists": False}, "C"),
], ids=str)
@everywhere
def test_a_file_is_compared_by_its_name(
    tools: Tools, ask: Ask, field: str, test: Any, names: str
) -> None:
    if test is None and ask is not _of_path:
        pytest.skip("null alone on a list is refused, but at the end of a path")
    assert ask(tools, field, test) == names


def test_files_are_compared_whole_by_their_names_or_as_the_items_give_them(tools: Tools) -> None:
    given = tools.query("members", {"Name": "A"}, ["Files"])["items"][0]["Files"]
    for ask in (_of_field, _of_path):
        assert ask(tools, "Files", ["plan.pdf", "all.txt"]) == "A"
        assert ask(tools, "Files", given) == "A"
        assert ask(tools, "Files", {"in": [["b.png", "all.txt"], given]}) == "AB"
        assert ask(tools, "Files", {"not": ["plan.pdf", "all.txt"]}) == "BC"
        assert ask(tools, "Files", ["plan.pdf"]) == ""


@pytest.mark.parametrize("field, value", [
    ("Files", "plan.pdf"), ("Rl file", "plan.pdf"), ("Rl ticket", "TK-10"), ("Rl number", 10),
    ("Files", {"name": "plan.pdf", "url": None}),
], ids=str)
def test_what_the_refusal_of_a_lone_value_on_a_list_says_to_use_finds_it(
    tools: Tools, field: str, value: Any
) -> None:
    with pytest.raises(BadCondition, match="holds a list.*contains"):
        tools.query("members", {field: {"eq": value}})
    assert _of_field(tools, field, {"contains": value}) == "A"


# --- an ID by its text ------------------------------------------------------------


@pytest.mark.parametrize("field, test, names", [
    ("Ticket", "TK-10", "A"), ("Ticket", {"eq": "TK-10"}, "A"), ("Ticket", {"not": "TK-10"}, "BC"),
    ("Ticket", {"in": ["TK-10", "TK-1"]}, "AB"), ("Ticket", {"not_in": ["TK-10"]}, "BC"),
    ("Ticket", {"contains": "k-10"}, "A"), ("Ticket", {"contains": "TK-1"}, "AB"),
    ("Ticket", {"eq": {"prefix": "TK", "number": 10}}, "A"),
    ("Ticket", {"in": [{"prefix": "TK", "number": 10}, "TK-1"]}, "AB"),
    ("Ticket", {"not": {"prefix": "TK", "number": 10}}, "BC"),
    ("Ticket", None, "C"), ("Ticket", {"not": None}, "AB"), ("Ticket", {"in": [None, "TK-1"]}, "BC"),
    ("Bare", 10, "A"), ("Bare", "10", "A"), ("Bare", {"not": 10}, "BC"),
    ("Bare", {"in": [10, "1"]}, "AB"), ("Bare", {"not_in": [10]}, "BC"),
    ("Bare", {"contains": "1"}, "AB"),
    ("Rl ticket", {"contains": "TK-10"}, "A"), ("Rl ticket", {"contains": "TK-1"}, "B"),
    ("Rl ticket", {"in": ["TK-10", "TK-1"]}, "AB"), ("Rl ticket", {"not": "TK-10"}, "BC"),
    ("Rl ticket", ["TK-10"], "A"),
], ids=str)
@everywhere
def test_an_id_is_compared_by_the_text_its_cell_shows(
    tools: Tools, ask: Ask, field: str, test: Any, names: str
) -> None:
    assert ask(tools, field, test) == names


@pytest.mark.parametrize("test", [10, {"in": [10]}, {"not": 10}, {"not_in": ["TK-1", 10]}], ids=str)
@everywhere
def test_the_number_alone_of_an_id_with_a_prefix_is_refused_with_how_to_write_it(
    tools: Tools, ask: Ask, test: Any
) -> None:
    with pytest.raises(BadCondition, match='Ticket.*"TK-10"'):
        ask(tools, "Ticket", test)


def test_the_items_still_give_an_id_and_a_file_as_the_database_holds_them(tools: Tools) -> None:
    item = tools.query("members", {"Ticket": "TK-10"}, ["Ticket", "Files"])["items"][0]
    assert item["Ticket"] == {"prefix": "TK", "number": 10}
    assert item["Files"][0] == {"name": "plan.pdf", "url": None}


# --- a verification by its state ---------------------------------------------------


@pytest.mark.parametrize("field, test, names", [
    ("Verified", "verified", "A"), ("Verified", {"eq": "expired"}, "B"),
    ("Verified", {"not": "verified"}, "BC"), ("Verified", {"in": ["verified", "expired"]}, "AB"),
    ("Verified", {"not_in": ["verified"]}, "BC"), ("Verified", {"contains": "VERI"}, "A"),
    ("Verified", None, "C"), ("Verified", {"exists": True}, "AB"), ("Verified", "Verified", ""),
    ("Verified", {"in": [_checked("expired"), "verified"]}, "AB"),
    ("Rl verified", {"contains": "verified"}, "A"), ("Rl verified", {"in": ["expired"]}, "B"),
    ("Rl verified", {"not": "verified"}, "BC"), ("Rl verified", {"contains": "veri"}, ""),
], ids=str)
@everywhere
def test_a_verification_is_compared_by_its_state(
    tools: Tools, ask: Ask, field: str, test: Any, names: str
) -> None:
    assert ask(tools, field, test) == names


def test_a_part_of_a_state_finds_unverified_by_verified_and_the_whole_does_not(
    tmp_path: Path
) -> None:
    tools = _tools_over(tmp_path / "states.db", {
        "V": {"Verified": _checked("verified")}, "U": {"Verified": _checked("unverified")}})
    for ask in (_of_field, _of_path, _of_alternative):
        assert ask(tools, "Verified", {"contains": "verified"}) == "VU"
        assert ask(tools, "Verified", "verified") == "V"


def test_the_items_still_give_a_verification_as_the_database_holds_it(tools: Tools) -> None:
    (item,) = tools.query("members", {"Verified": "verified"}, ["Verified"])["items"]
    assert item["Verified"] == _checked("verified")


@everywhere
def test_a_verification_takes_no_number(tools: Tools, ask: Ask) -> None:
    with pytest.raises(BadCondition, match="Verified holds a text"):
        ask(tools, "Verified", {"not": 1})


# --- an object with no text of its own --------------------------------------------


_NO_LOOK = {"Place": "Hill 10", "Fx date": "2026-10-10", "Latest": "2026-10-10",
            "Rl date": "2026-10-10"}


@pytest.mark.parametrize("field", _NO_LOOK)
@pytest.mark.parametrize("operator", ["eq", "not", "in", "not_in", "contains"])
@everywhere
def test_an_object_that_shows_as_no_one_text_takes_no_text(
    tools: Tools, ask: Ask, field: str, operator: str
) -> None:
    value = _NO_LOOK[field]
    said = "compare the date property" if value.startswith("2026") else "as the items give it"
    with pytest.raises(BadCondition, match=f"{field}.*{said}"):
        ask(tools, field, {operator: [value] if "in" in operator.split("_") else value})


@everywhere
def test_a_place_with_a_state_is_no_verification(tmp_path: Path, ask: Ask) -> None:
    tools = _tools_over(tmp_path / "places.db", {
        "A": {"Place": {**_place(10), "state": "verified"}}})
    with pytest.raises(BadCondition, match="Place.*as the items give it"):
        ask(tools, "Place", {"eq": "verified"})


@pytest.mark.parametrize("field", [*_NO_LOOK, "Verified"])
@everywhere
def test_an_object_is_asked_whole_or_whether_it_is_there(
    tools: Tools, ask: Ask, field: str
) -> None:
    whole = tools.query("members", {"Name": "A"}, [field])["items"][0][field]
    whole = whole[0] if isinstance(whole, list) else whole
    assert ask(tools, field, {"in": [whole]}) == "A"
    assert ask(tools, field, {"not": whole}) == "BC"
    assert ask(tools, field, {"exists": True}) == "AB"
    assert ask(tools, field, {"not": None}) == "AB"
    assert ask(tools, field, {"in": [None]}) == "C"
    if field != "Rl date":
        assert ask(tools, field, {"eq": whole}) == "A"
    # Alone, its keys are taken for operators.
    with pytest.raises(BadCondition, match="unknown operator"):
        ask(tools, field, whole)


# --- a formula that gives a date on some pages and another value on the rest --------


@pytest.fixture
def blended(tmp_path: Path) -> Tools:
    return _tools_over(tmp_path / "blended.db", {
        "D": {"Fx mixed": _given("date", _day("2026-10-10"))},
        "T": {"Fx mixed": _given("string", "no date")},
        "N": {"Fx mixed": _given("number", 7)},
        "Y": {"Fx mixed": _given("boolean", True)},
        "Z": {},
        "B": {"Fx mixed": _given("string", "2026-10-10 10 boxes")},
        "M": {"Fx mixed": _given("string", "2026-10-10 10:30 meeting")},
    })


@pytest.mark.parametrize("test, names", [
    ("no date", "T"), ({"not": "no date"}, "DNYZBM"), ({"in": ["no date", None]}, "TZ"),
    ({"not_in": ["no date"]}, "DNYZBM"), ({"contains": "NO"}, "T"), ("soon", ""),
    (7, "N"), ({"not": 7}, "DTYZBM"), ({"in": [7, "no date"]}, "TN"),
    (True, "Y"), ({"not_in": [True, 7]}, "DTZBM"),
    # A text that a day or a time only begins, or a number that no day is.
    ("2026-10-10 or later", ""), ("2026", ""), ("10", ""),
    ("2026-10-10 10 boxes", "B"), ({"in": ["2026-10-10 10:30 meeting"]}, "M"),
    ({"contains": "2026-10-10 10 b"}, "B"), ({"not": "2026-10-10 10 boxes"}, "DTNYZM"),
    # What is written as no month and no day is a text too, and no page holds these.
    ("today", ""), ("09:00", ""),
], ids=str)
@everywhere
def test_what_is_no_date_in_such_a_formula_is_compared(
    blended: Tools, ask: Ask, test: Any, names: str
) -> None:
    assert ask(blended, "Fx mixed", test) == names


@pytest.mark.parametrize("text", [
    "2026-10-10", "2026-10", "2026-10-10T09:00", "2026-10-10T09:00:00.000+02:00", "2026-10-10 09:00",
    "2026-10-10T09:00:00Z"])
@pytest.mark.parametrize("operator", ["eq", "not", "in", "not_in", "contains"])
@everywhere
def test_a_day_against_such_a_formula_is_refused_as_against_dates_alone(
    blended: Tools, ask: Ask, operator: str, text: str
) -> None:
    operand = [text] if operator in ("in", "not_in") else text
    with pytest.raises(BadCondition, match="Fx mixed.*compare the date property"):
        ask(blended, "Fx mixed", {operator: operand})


def test_an_aggregate_takes_the_same_conditions_on_such_a_formula(blended: Tools) -> None:
    answer = blended.aggregate("members", "Name", where={"Fx mixed": "no date"})
    assert [group["key"] for group in answer["groups"]] == ["T"]
    with pytest.raises(BadCondition, match="Fx mixed.*compare the date property"):
        blended.aggregate("members", "Name", where={"Fx mixed": "2026-10-10"})


def test_a_day_is_compared_with_a_text_beside_an_object_that_is_no_date(tmp_path: Path) -> None:
    """The property a rollup reads was of another type when some of the pages were read."""
    tools = _tools_over(tmp_path / "mixed.db", {
        "P": {"Rl place": _rolled(_given("place", _place(1)))},
        "T": {"Rl place": _rolled(_given("rich_text", [{"plain_text": "2026-10-10"}]))}})
    for ask in (_of_field, _of_path, _of_alternative):
        assert ask(tools, "Rl place", {"contains": "2026-10-10"}) == "T"


# --- a value of another type than a formula or a rollup gives ---------------------


@pytest.mark.parametrize("field, value, holds", [
    ("Fx text", 10, "a text"), ("Fx number", "10", "a number"), ("Fx check", "true", "true or false"),
    ("Sum", "10", "a number"), ("Rl number", "10", "a number"), ("Rl text", 10, "a text"),
    ("Rl check", "true", "true or false"),
    # Python takes True for 1.
    ("Fx number", True, "a number"), ("Fx check", 1, "true or false"), ("Rl number", True, "a number"),
    ("Rl check", 1, "true or false"), ("Fx text", {"start": "x"}, "a text"),
    ("Files", 5, "a text"), ("Rl file", 5, "a text"),
], ids=str)
@pytest.mark.parametrize("operator", ["eq", "not", "in", "not_in", "contains"])
@everywhere
def test_a_value_of_a_type_no_page_holds_is_refused_with_the_type_they_do(
    tools: Tools, ask: Ask, field: str, value: Any, holds: str, operator: str
) -> None:
    operand = [None, value] if operator in ("in", "not_in") else value
    with pytest.raises(BadCondition, match=f"{field}.*({holds}|looks for a part of a text)"):
        ask(tools, field, {operator: operand})


@pytest.mark.parametrize("field, value", [("Fx number", 10), ("Sum", 10), ("Fx check", True), ("Bare", 10)])
def test_contains_with_no_text_to_look_in_or_for_is_refused(
    tools: Tools, field: str, value: Any
) -> None:
    with pytest.raises(BadCondition, match=f"{field}.*contains looks for a part of a text"):
        _of_field(tools, field, {"contains": value})
    assert _of_field(tools, field, value) == "A"


@pytest.mark.parametrize("field, test", [
    ("Fx text", ["10"]), ("Fx number", {"not": [10]}), ("Sum", {"in": [[10]]}), ("Ticket", ["TK-10"]),
], ids=str)
def test_a_list_where_no_page_holds_one_is_refused(tools: Tools, field: str, test: Any) -> None:
    with pytest.raises(BadCondition, match=f"{field}.*holds no list"):
        _of_field(tools, field, test)


@pytest.mark.parametrize("field", ["Files", "Fx text", "Fee", "Name", "Rl number"])
def test_contains_takes_one_value_not_a_list(tools: Tools, field: str) -> None:
    collection = "loans" if field == "Fee" else "members"
    with pytest.raises(BadCondition, match=field):
        tools.query(collection, {field: {"contains": ["a", "b"]}})


@pytest.mark.parametrize("test, names", [
    (5, ""), ("a", ""), (True, ""), ({"in": ["a", 5]}, ""), ({"not": 5}, "ABC"), (["a"], ""),
    ({"contains": "a"}, ""),
], ids=str)
@everywhere
def test_a_field_empty_on_every_page_answers_that_none_has_it(
    tools: Tools, ask: Ask, test: Any, names: str
) -> None:
    assert ask(tools, "Fx none", test) == names


@everywhere
def test_a_field_of_two_types_takes_both(tools: Tools, ask: Ask) -> None:
    assert ask(tools, "Fx mixed", "10") == "A"
    assert ask(tools, "Fx mixed", 1) == "B"
    assert ask(tools, "Fx mixed", {"not": 1}) == "AC"
    with pytest.raises(BadCondition, match="Fx mixed.*a number or a text"):
        ask(tools, "Fx mixed", {"eq": {"start": "x"}})


@pytest.mark.parametrize("field", ["Fx number", "Fx check", "Ticket", "Place", "Fx date", "Files"])
def test_null_and_the_empty_text_ask_of_no_value_whatever_the_field_holds(
    tools: Tools, field: str
) -> None:
    assert _of_field(tools, field, {"in": [None]}) == "C"
    assert _of_field(tools, field, {"in": [None, ""]}) == "C"
    assert _of_field(tools, field, {"not_in": [None, ""]}) == "AB"


# --- what a refusal says to write --------------------------------------------------


def _forms(said: str) -> list[dict[str, Any]]:
    """The tests a refusal gives as JSON."""
    found, at = [], said.find("{")
    while at >= 0:
        try:
            form, length = json.JSONDecoder().raw_decode(said[at:])
        except ValueError:
            form, length = None, 1
        found += [form] if form else []
        at = said.find("{", at + length)
    return found


@pytest.mark.parametrize("field, test, form", [
    ("Place", "Hill 10", "eq"), ("Rl verified", "verified", "contains"),
    ("Rl place", "Hill 10", "contains"), ("Fx number", {"contains": 10}, "eq"),
    ("Place", {"contains": {"name": "Hill 10"}}, "eq"),
    ("Ticket", {"contains": {"prefix": "TK", "number": 10}}, "eq"),
    ("Fx date", {"contains": {"start": "2026-10-10"}}, "eq"),
    ("Files", "plan.pdf", "contains"), ("Files", "plënka.pdf", "contains"), ("Files", "", "exists"),
    ("Rl date", {"eq": {"start": "2026-10-10"}}, "contains"), ("Rl ticket", "TK-10", "contains"),
    ("Rl number", None, "exists"),
    ("Loans", ["Ada Corran"], "contains"), ("Loans", ["Zoë"], "contains"),
    ("Loans", [""], "exists"), ("Loans", {"not": [""]}, "exists"),
    ("Made", "2026-10-10", "on_or_after"), ("Made", "2026-99-99", "on_or_after"),
    ("created_time", "2026-02-30", "on_or_after"), ("created_time", {"contains": "today"}, "on_or_after"),
], ids=str)
def test_what_a_refusal_says_to_write_is_taken(
    tools: Tools, field: str, test: Any, form: str
) -> None:
    with pytest.raises(BadCondition, match=field) as said:
        tools.query("members", {field: test})
    forms = _forms(str(said.value))
    assert form in [operator for each in forms for operator in each]
    for each in forms:
        tools.query("members", {field: each})


@pytest.mark.parametrize("field, test", [
    ("Made", "2026-10-10"), ("Made", "2026-99-99"), ("Made", {"contains": "today"}),
    ("Place", "Hill 10"), ("Rl place", "Hill 10"), ("Place", {"not": "Hill 10"}),
], ids=str)
def test_what_a_refusal_at_the_end_of_a_path_says_to_write_finds_the_page(
    tools: Tools, field: str, test: Any
) -> None:
    with pytest.raises(BadCondition, match=f"Member.{field}") as said:
        tools.query("loans", {f"Member.{field}": test})
    form = _forms(str(said.value))[0]
    assert list(form) == ["contains"]
    assert _of_path(tools, field, form) == "A"


def test_a_refusal_writes_the_letters_as_they_were_given(tools: Tools) -> None:
    for field, value in (("Files", "plënka.pdf"), ("Loans", ["Zoë"])):
        with pytest.raises(BadCondition, match="plënka.pdf|Zoë"):
            tools.query("members", {field: value})


@pytest.mark.parametrize("test", [
    "10", {"eq": "10"}, {"in": ["10"]}, {"not": "10"}, {"not_in": ["TK-1", "10"]}], ids=str)
@pytest.mark.parametrize("field", ["Ticket", "Rl ticket"])
@everywhere
def test_the_number_alone_of_an_id_is_refused_as_a_text_too(
    tools: Tools, ask: Ask, field: str, test: Any
) -> None:
    with pytest.raises(BadCondition, match=f'{field}.*"TK-10"'):
        ask(tools, field, test)


def test_a_part_of_an_id_may_be_digits_alone(tools: Tools) -> None:
    for ask in (_of_field, _of_path, _of_alternative):
        assert ask(tools, "Ticket", {"contains": "10"}) == "A"
    with pytest.raises(BadCondition, match='Rl ticket.*"TK-10"'):
        _of_field(tools, "Rl ticket", {"contains": "10"})  # one whole element of a list


def test_a_lone_value_on_a_rollup_empty_on_every_page_is_refused_as_on_a_list(
    tmp_path: Path
) -> None:
    tools = _tools_over(tmp_path / "empty.db", {"A": {}, "B": {}})
    with pytest.raises(BadCondition, match="Rl number holds a list"):
        _of_field(tools, "Rl number", 10)
    assert _of_field(tools, "Rl number", {"contains": 10}) == ""


@pytest.mark.parametrize("test, names", [
    ({"contains": "noon"}, ""), ("2026-10-10", ""), ({"not": "2026-10-10"}, "AB"),
    ({"contains": "2026-10-10"}, "A"),
], ids=str)
@everywhere
def test_a_formula_whose_texts_are_all_times_is_compared_as_a_text(
    tmp_path: Path, ask: Ask, test: Any, names: str
) -> None:
    tools = _tools_over(tmp_path / "stamps.db", {
        "A": {"Fx text": _given("string", "2026-10-10T09:00:00.000Z")},
        "B": {"Fx text": _given("string", "2026-10-02T09:00:00.000Z")}})
    assert ask(tools, "Fx text", test) == names


# --- a day against the time a page was made ---------------------------------------


@pytest.mark.parametrize("test", [
    "2026-10-10", {"eq": "2026-10-10"}, {"in": ["2026-10-10"]}, {"not": "2026-10-10"},
    {"not_in": ["2026-10-10"]}, "2026-10", "2026-10-10T09:00:00Z",
], ids=str)
@pytest.mark.parametrize("field", ["Made", "created_time", "last_edited_time"])
def test_a_time_a_page_was_made_takes_a_whole_time_and_says_how_to_ask_for_a_day(
    tools: Tools, field: str, test: Any
) -> None:
    for ask in (_of_field, _of_alternative):
        with pytest.raises(BadCondition, match=f"{field}.*on_or_after.*on_or_before"):
            ask(tools, field, test)
    with pytest.raises(BadCondition, match=f'{field}.*{{"contains": "2026-10-10"}}'):
        _of_path(tools, field, test)


@pytest.mark.parametrize("test, names", [
    ("", ""), ({"eq": ""}, ""), ({"not": ""}, "ABC"), ({"in": [None, ""]}, "C"),
    ({"not_in": [None, ""]}, "AB"),
], ids=str)
@everywhere
def test_the_empty_text_asks_a_time_of_no_value(
    tools: Tools, ask: Ask, test: Any, names: str
) -> None:
    assert ask(tools, "Made", test) == names


def test_what_the_refusal_of_a_day_says_to_use_finds_the_day(tools: Tools) -> None:
    day = "2026-10-10"
    assert _of_field(tools, "Made", {"on_or_after": day, "on_or_before": day}) == "A"
    assert _of_path(tools, "Made", {"contains": day}) == "A"


@everywhere
def test_a_whole_time_and_a_part_of_one_are_compared_as_before(tools: Tools, ask: Ask) -> None:
    whole = "2026-10-10T09:00:00.000Z"
    assert ask(tools, "Made", whole) == "A"
    assert ask(tools, "Made", {"in": [whole, None]}) == "AC"
    assert ask(tools, "Made", {"not": whole}) == "BC"
    assert ask(tools, "Made", {"contains": "2026-10-10"}) == "A"


@pytest.mark.parametrize("word", ["today", "October", "10 am", "10/10/2026"])
@pytest.mark.parametrize("field", ["Made", "created_time"])
def test_a_text_that_no_time_can_hold_is_refused_with_how_to_ask_for_a_day(
    tools: Tools, field: str, word: str
) -> None:
    for ask in (_of_field, _of_alternative):
        with pytest.raises(BadCondition, match=f"{field}.*{word}.*on_or_after.*on_or_before"):
            ask(tools, field, {"contains": word})
    with pytest.raises(BadCondition, match=f'{field}.*{word}.*{{"contains": "2026-10-10"}}'):
        _of_path(tools, field, {"contains": word})


@pytest.mark.parametrize("part, names", [
    ("2026-10", "AB"), ("2026-10-10", "A"), ("09:00", "AB"), ("t09:00:00.000z", "AB"),
    ("2026-11", ""),
])
@everywhere
def test_a_part_that_a_time_can_hold_is_looked_for(
    tools: Tools, ask: Ask, part: str, names: str
) -> None:
    assert ask(tools, "Made", {"contains": part}) == names


@pytest.mark.parametrize("test", [
    "2026-10-10", {"in": ["2026-10-10"]}, {"not": "2026-10-10"}, {"not_in": ["2026-10-10"]},
    {"contains": "2026-10-10"}, ["2026-10-10"],
    {"contains": "2026-10"}, {"contains": "October"}, {"in": ["today"]}, {"not": "today"},
], ids=str)
@everywhere
def test_a_day_against_the_times_a_rollup_shows_is_sent_to_the_property_itself(
    tools: Tools, ask: Ask, test: Any
) -> None:
    with pytest.raises(BadCondition, match="Rl made.*compare the property it is made from") as said:
        ask(tools, "Rl made", test)
    assert "on_or_after" not in str(said.value)  # a rollup refuses it too
    assert ask(tools, "Rl made", {"contains": "2026-10-10T09:00:00.000Z"}) == "A"


# --- the order --------------------------------------------------------------------


def _ordered(tools: Tools, field: str, **how: Any) -> list[str]:
    return [i["Name"] for i in tools.query("members", {}, ["Name"], sort=field, **how)["items"]]


def _ticket(number: int, prefix: str | None = "TK") -> dict[str, Any]:
    return {"prefix": prefix, "number": number}


@pytest.mark.parametrize("field", ["Ticket", "Bare", "Rl ticket"])
def test_ids_are_ordered_by_their_number(tmp_path: Path, field: str) -> None:
    tools = _tools_over(tmp_path / "order.db", {**{
        str(number): {"Ticket": _ticket(number), "Bare": _ticket(number, None),
                      "Rl ticket": _rolled(_given("unique_id", _ticket(number)))}
        for number in (10, 9, 100, 2)}, "none": {}})
    assert _ordered(tools, field) == ["2", "9", "10", "100", "none"]
    assert _ordered(tools, field, order="desc", limit=2) == ["100", "10"]


@pytest.mark.parametrize("field", ["Fx date", "Latest", "Rl date"])
def test_dates_a_formula_or_a_rollup_gives_are_ordered_by_their_start(
    tmp_path: Path, field: str
) -> None:
    dates = {"long": _day("2026-10-01", "2026-12-31"), "short": _day("2026-10-05", "2026-10-30"),
             "one day": _day("2026-10-20"),
             # An hour and a half later than the next, though its text is the lesser.
             "west": _day("2026-10-02T23:30:00.000-05:00"), "east": _day("2026-10-03T01:00:00.000+03:00")}
    tools = _tools_over(tmp_path / "order.db", {**{
        name: {"Fx date": _given("date", when), "Rl date": _rolled(_given("date", when)),
               "Latest": {**_given("date", when), "function": "latest_date"}}
        for name, when in dates.items()}, "none": {}})
    assert _ordered(tools, field) == ["long", "east", "west", "short", "one day", "none"]
    assert _ordered(tools, field, order="desc") == ["one day", "short", "west", "east", "long", "none"]


def test_a_rollup_of_several_is_ordered_by_the_first_and_then_by_the_next(tmp_path: Path) -> None:
    def shown(*numbers: int | None) -> dict[str, Any]:
        return {"Rl ticket": _rolled(*(_given("unique_id", n and _ticket(n)) for n in numbers))}

    tools = _tools_over(tmp_path / "order.db", {
        "10": shown(10), "9 100": shown(9, 100), "9 11": shown(9, 11), "9": shown(9), "none": {}})
    assert _ordered(tools, "Rl ticket") == ["9", "9 11", "9 100", "10", "none"]


def test_a_rollup_of_dates_and_of_words_is_ordered_without_a_failure(tmp_path: Path) -> None:
    tools = _tools_over(tmp_path / "order.db", {
        "word": {"Rl date": _rolled(_given("rich_text", [{"plain_text": "soon"}]))},
        "later": {"Rl date": _rolled(_given("date", _day("2026-10-20")))},
        "both": {"Rl date": _rolled(_given("date", _day("2026-10-02")),
                                    _given("rich_text", [{"plain_text": "soon"}]))},
        "sooner": {"Rl date": _rolled(_given("date", _day("2026-10-02", "2026-12-31")))}})
    assert _ordered(tools, "Rl date") == ["sooner", "both", "later", "word"]


def test_a_rollup_of_objects_with_no_order_of_their_own_is_ordered_as_one_of_words(
    tmp_path: Path
) -> None:
    """By the text of the whole list, not by its elements."""
    def shown(*numbers: int) -> dict[str, Any]:
        return {"Rl place": _rolled(*(_given("place", _place(n)) for n in numbers)),
                "Rl text": _rolled(*(_given("rich_text", [{"plain_text": f"Hill {n}"}])
                                     for n in numbers))}

    tools = _tools_over(tmp_path / "order.db", {
        "1": shown(1), "1 2": shown(1, 2), "2": shown(2), "none": {}})
    assert _ordered(tools, "Rl place") == _ordered(tools, "Rl text") == ["1 2", "1", "2", "none"]
