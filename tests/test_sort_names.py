"""`query` sorts a relation by the titles of its pages and people by their names, as
`where` compares them, and a list of numbers by the numbers.

The ids of the members and of the people run against the alphabet, so an order by id is
never the one asked for. Every id and name here is invented.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import (
    BORROWER,
    NOW,
    SyncDb,
    page_id,
    schema,
    settings_for,
    shown_pages,
    with_borrowers,
    with_loan_checkins,
)
from test_people_answers import crew, person
from test_roles_from_schema import _excluded, _gone, _unread, tools_of, undeclared

from trove.catalog import Answer
from trove.server import Tools
from trove.sync import write

ZOE, HAL, ADA, BLANK, LOST, LOST_TOO = 1, 2, 3, 4, 98, 99
MEMBERS = {ZOE: "Zoe", HAL: "Hal", ADA: "Ada", BLANK: ""}
EARLIER = "2026-10-18T06:00:00.000Z"
RIGHT = "Read user information without email addresses"
EXTRA = {
    "loans": {
        "Owner": ("p201", "people"),
        "Made by": ("p202", "created_by"),
        "Crew": ("p204", "rollup"),
        "Counts": ("p205", "rollup"),
    },
}
BOTH_WAYS = pytest.mark.parametrize("order", ["asc", "desc"])


@pytest.fixture
def sync(tmp_path: Path) -> Iterator[SyncDb]:
    db = SyncDb(tmp_path / "trove.db", EXTRA)
    db.register()
    for n, name in MEMBERS.items():
        db.put("members", n, Name=name)
    db.succeed_all()
    yield db
    db.close()


def who(n: int, named: bool = True) -> dict[str, Any]:
    """A person called as member `n`; not `named`, as Notion gives one without the right."""
    if n in MEMBERS and named:
        return person(page_id(900 + n), MEMBERS[n])
    return {"object": "user", "id": page_id(900 + n)}


def put(sync: SyncDb, loans: dict[str, tuple[int, ...]], field: str = "Member",
        named: bool = True) -> None:
    """A loan for each name, its `field` holding these members or the people called so."""
    for n, (name, held) in enumerate(loans.items(), start=11):
        value: Any = ([page_id(m) for m in held] if field == "Member"
                      else [who(m, named) for m in held])
        if field == "Made by":
            value = value[0] if value else None
        sync.put("loans", n, **{"Name": name, "raw": {**crew(), **_counts()}, field: value})


def _counts(*values: Any) -> dict[str, Any]:
    return {"p205": {"id": "p205", "type": "rollup", "rollup": {
        "type": "array", "function": "show_original", "array": [
            {"type": kind, kind: value} for kind, value in values]}}}


def tools_for(sync: SyncDb) -> Tools:
    return tools_of(settings_for(sync.path))


def ordered(tools: Tools, field: str, order: str = "asc", **asked: Any) -> list[str]:
    return [item["Name"]
            for item in tools.query("loans", sort=field, order=order, **asked)["items"]]


def both(tools: Tools, field: str) -> tuple[list[str], list[str]]:
    return ordered(tools, field), ordered(tools, field, "desc")


# -- by name -----------------------------------------------------------------------


@pytest.mark.parametrize("field", ["Member", "Owner", "Made by"])
def test_loans_are_ordered_by_the_names_and_the_empty_ones_come_last(
    sync: SyncDb, field: str
) -> None:
    put(sync, {"of Zoe": (ZOE,), "of none": (), "of Hal": (HAL,), "of Ada": (ADA,)}, field)
    tools = tools_for(sync)

    assert both(tools, field) == (["of Ada", "of Hal", "of Zoe", "of none"],
                                  ["of Zoe", "of Hal", "of Ada", "of none"])
    assert ordered(tools, field, limit=2, offset=1) == ["of Hal", "of Zoe"]


@pytest.mark.parametrize("field", ["Member", "Owner"])
def test_several_names_are_taken_in_the_order_of_the_alphabet_both_ways(
    sync: SyncDb, field: str
) -> None:
    """`desc` turns the loans over, not the names in one: Ada and Zoe come after Ada and
    Hal, and are not led by Zoe."""
    put(sync, {"Hal": (HAL,), "Ada Zoe": (ZOE, ADA), "Ada": (ADA,), "Ada Hal": (HAL, ADA)}, field)

    up, down = both(tools_for(sync), field)

    assert up == ["Ada", "Ada Hal", "Ada Zoe", "Hal"]
    assert down == up[::-1]


def test_names_are_compared_by_the_rule_of_titles(sync: SyncDb) -> None:
    """A capital before a small letter, for one as for the other."""
    for n, name in ((21, "ada"), (22, "Bo"), (23, "Zed")):
        sync.put("members", n, Name=name)
    for n, member in ((11, 21), (12, 22), (13, 23)):
        sync.put("loans", n, Name=["ada", "Bo", "Zed"][n - 11], Member=[page_id(member)])
    tools = tools_for(sync)

    assert ordered(tools, "Member") == ordered(tools, "Name") == ["Bo", "Zed", "ada"]


def test_the_items_keep_their_ids(sync: SyncDb) -> None:
    put(sync, {"pair": (ZOE, ADA)})
    tools = tools_for(sync)
    assert tools.query("loans", sort="Member")["items"] == tools.query("loans")["items"]


# -- a name that is not known --------------------------------------------------------


def test_one_with_no_name_stands_after_the_names_beside_it(sync: SyncDb) -> None:
    """A page the database lacks, or one with an empty title: which, and how many, does
    not tell the loans apart."""
    put(sync, {"Ada Zoe": (ADA, ZOE), "Ada lost": (LOST, ADA), "Ada blank": (BLANK, ADA),
               "Ada": (ADA,), "Hal": (HAL,)})
    up, down = both(tools_for(sync), "Member")

    assert (up[:2], set(up[2:4]), up[4]) == (["Ada", "Ada Zoe"], {"Ada lost", "Ada blank"}, "Hal")
    assert (down[0], set(down[1:3]), down[3:]) == (
        "Hal", {"Ada lost", "Ada blank"}, ["Ada Zoe", "Ada"])


@BOTH_WAYS
def test_loans_with_no_name_known_stand_by_id_between_the_named_and_the_empty(
    sync: SyncDb, order: str
) -> None:
    put(sync, {"none": (), "lost too": (LOST_TOO,), "blank": (BLANK,), "lost": (LOST,),
               "Zoe": (ZOE,)})
    assert ordered(tools_for(sync), "Member", order) == [
        "Zoe", "blank", "lost", "lost too", "none"]


@BOTH_WAYS
def test_people_with_no_name_stand_by_id_between_the_named_and_the_empty(
    sync: SyncDb, order: str
) -> None:
    put(sync, {"none": (), "lost too": (LOST_TOO,), "lost": (LOST,), "Zoe": (ZOE,)}, "Owner")

    answer = tools_for(sync).query("loans", sort="Owner", order=order)

    assert [item["Name"] for item in answer["items"]] == ["Zoe", "lost", "lost too", "none"]
    assert answer["degraded"] == []


# -- no name at all: by id, and said -------------------------------------------------


def said_of(tools: Tools, field: str, collection: str = "loans") -> str:
    (line,) = tools.query(collection, sort=field)["degraded"]
    assert line.startswith("sort: ") and "in the order of the ids" in line
    return line


CLOSED = "Member points at collection 'members', which cannot be read "
GONE = CLOSED + "(Notion does not give the data source: Notion answered 404"
UNREAD = CLOSED + "(the sync has not read its schema yet"


@pytest.mark.parametrize(("how", "declared", "why"), [
    (_excluded, False, "Member points at a database Trove does not sync"),
    (_gone, False, GONE), (_gone, True, GONE), (_unread, False, UNREAD), (_unread, True, UNREAD),
], ids=["not synced", "gone", "gone, in trove.toml", "not read", "not read, in trove.toml"])
def test_a_relation_into_what_cannot_be_read_is_ordered_by_id_and_says_why(
    sync: SyncDb, how: Callable[..., Any], declared: bool, why: str
) -> None:
    put(sync, {"third": (ADA,), "first": (ZOE,), "none": (), "second": (HAL,)})
    settings = settings_for(sync.path)
    tools = tools_of(how(sync, settings if declared else undeclared(settings), "members"))

    assert both(tools, "Member") == (["first", "second", "third", "none"],
                                     ["third", "second", "first", "none"])
    assert why in said_of(tools, "Member")


def test_people_of_whom_notion_names_none_are_ordered_by_id_and_it_is_said(sync: SyncDb) -> None:
    """The name of a group does not say that people have theirs."""
    put(sync, {"third": (ADA,), "first": (ZOE,), "none": ()}, "Owner", named=False)
    group = {"object": "group", "id": page_id(950), "name": "Aides"}
    sync.put("loans", 14, Name="group", Owner=[group], raw={**crew(), **_counts()})
    tools = tools_for(sync)

    assert both(tools, "Owner") == (["first", "third", "group", "none"],
                                    ["group", "third", "first", "none"])
    said = said_of(tools, "Owner")
    assert "Notion gave the name of no person in Owner" in said and RIGHT in said


def test_a_rollup_of_people_is_ordered_by_id_and_it_is_said(sync: SyncDb) -> None:
    for n, name, member in ((11, "third", ADA), (12, "first", ZOE)):
        sync.put("loans", n, Name=name, raw={
            **crew({"type": "people", "people": [who(member)]}), **_counts()})
    tools = tools_for(sync)

    assert both(tools, "Crew") == (["first", "third"], ["third", "first"])
    assert "Crew is a rollup of people, which takes no name" in said_of(tools, "Crew")


def test_nothing_is_said_where_no_loan_answered_holds_an_id(sync: SyncDb) -> None:
    put(sync, {"one": (ZOE,), "none": ()})
    tools = tools_of(_gone(sync, undeclared(settings_for(sync.path)), "members"))

    assert tools.query("loans", {"Name": "none"}, sort="Member")["degraded"] == []


def _borrowed(path: Path, function: str) -> tuple[list[str], list[str], list[str]]:
    """The visits by the borrower, up and down, and what `degraded` says. The tools of the
    visits are kept by Amos, by Amos and Greta, and by no one."""
    db = SyncDb(path)
    db.register()
    tools = tools_of(with_borrowers(db, function))
    for n, name in ((1, "Amos"), (2, "Greta")):
        db.put("members", n, Name=name)
    db.succeed_all()
    up, down = (tools.query("checkins", sort="Borrower", order=order) for order in ("asc", "desc"))
    db.close()
    return ([item["Visit"] for item in up["items"]], [item["Visit"] for item in down["items"]],
            up["degraded"])


def test_a_rollup_that_shows_a_relation_is_ordered_by_the_titles(tmp_path: Path) -> None:
    assert _borrowed(tmp_path / "trove.db", "show_original") == (
        ["Drill back", "Both back", "Nothing back"],
        ["Both back", "Drill back", "Nothing back"], [])


@pytest.fixture
def shown(tmp_path: Path) -> Iterator[Callable[[bool], Tools]]:
    """Visits whose tools have a keeper, one of them no page the database holds, and three
    with none: of no tool, of one with no keeper, of two such. The tools to ask, by titles
    or, with `named` false, by the ids alone."""
    db = SyncDb(tmp_path / "trove.db")
    db.register()
    settings = with_borrowers(db)
    for n, name in ((1, "Amos"), (2, "Greta")):
        db.put("members", n, Name=name)
    for n, visit, pages in ((44, "one bare", [[]]), (45, "two bare", [[], []]),
                            (46, "lost", [[page_id(LOST)]])):
        db.put("checkins", n, Visit=visit, Start="2026-10-17",
               raw={BORROWER[0]: shown_pages(*pages)})
    db.succeed_all()

    def tools(named: bool) -> Tools:
        return tools_of(settings if named else _gone(db, undeclared(settings), "members"))

    yield tools
    db.close()


@pytest.mark.parametrize(("named", "order", "first"), [
    (True, "asc", ["Drill back", "Both back", "lost"]),
    (True, "desc", ["Both back", "Drill back", "lost"]),
    (False, "asc", ["Both back", "Drill back", "lost"]),
    (False, "desc", ["lost", "Drill back", "Both back"]),
], ids=["by name", "by name, desc", "by id", "by id, desc"])
def test_a_rollup_of_pages_that_hold_nothing_is_empty(
    shown: Callable[[bool], Tools], named: bool, order: str, first: list[str]
) -> None:
    """As `exists` takes it, whether it shows one such page or two."""
    tools = shown(named)
    none = {item["Visit"] for item in
            tools.query("checkins", {"Borrower": {"exists": False}})["items"]}
    assert none == {"Nothing back", "one bare", "two bare"}

    got = [item["Visit"] for item in tools.query("checkins", sort="Borrower", order=order)["items"]]

    assert (got[:3], set(got[3:])) == (first, none)


def test_visits_that_are_all_empty_stand_the_same_both_ways(
    shown: Callable[[bool], Tools]
) -> None:
    up, down = (shown(True).query("checkins", {"Borrower": None}, sort="Borrower", order=order)
                for order in ("asc", "desc"))
    assert up["items"] == down["items"] and up["count"] == 3


def test_a_rollup_that_counts_a_relation_is_ordered_by_the_number(tmp_path: Path) -> None:
    assert _borrowed(tmp_path / "trove.db", "count") == (
        ["Nothing back", "Drill back", "Both back"],
        ["Both back", "Drill back", "Nothing back"], [])


# -- numbers -------------------------------------------------------------------------


def test_a_list_of_numbers_is_ordered_by_the_numbers(sync: SyncDb) -> None:
    """A linked page with no number leaves an empty one in the list; a list of such alone
    is no value, and comes last in both orders."""
    for n, numbers in enumerate([(100, None), (100,), (9, 100), (None, 20), (10,), (9, None),
                                 (9,), (None,), (9, 11), (-1.5,), ()], start=11):
        name = " ".join("-" if each is None else str(each) for each in numbers)
        sync.put("loans", n, Name=name or "none", raw={
            **crew(), **_counts(*(("number", each) for each in numbers))})

    assert both(tools_for(sync), "Counts") == (
        ["-1.5", "9", "9 11", "9 100", "9 -", "10", "100", "100 -", "- 20", "-", "none"],
        ["- 20", "100 -", "100", "10", "9 -", "9 100", "9 11", "9", "-1.5", "-", "none"])


@pytest.mark.parametrize(("kind", "low", "high"), [
    ("number", 9, 10), ("date", {"start": "2026-01-09"}, {"start": "2026-01-10"}),
])
def test_an_empty_one_in_a_list_stands_alike_among_numbers_and_dates(
    sync: SyncDb, kind: str, low: Any, high: Any
) -> None:
    rows = {"high -": (high, None), "low -": (low, None), "- low": (None, low),
            "low high": (low, high), "low": (low,), "high": (high,)}
    for n, (name, values) in enumerate(rows.items(), start=11):
        sync.put("loans", n, Name=name, raw={
            **crew(), **_counts(*((kind, each) for each in values))})

    assert both(tools_for(sync), "Counts") == (
        ["low", "low high", "low -", "high", "high -", "- low"],
        ["- low", "high -", "high", "low -", "low high", "low"])


def test_a_list_not_of_numbers_alone_is_ordered_as_its_text(sync: SyncDb) -> None:
    """A checkbox is no number, nor is a list with a word in it one of numbers."""
    rows = {
        "10 word": (("number", 10), ("rich_text", [{"plain_text": "w"}])),
        "9 word": (("number", 9), ("rich_text", [{"plain_text": "w"}])),
        "true": (("checkbox", True),), "false": (("checkbox", False),),
    }
    for n, (name, values) in enumerate(rows.items(), start=11):
        sync.put("loans", n, Name=name, raw={**crew(), **_counts(*values)})

    assert ordered(tools_for(sync), "Counts") == ["10 word", "9 word", "false", "true"]


# -- what the answer was made from ---------------------------------------------------


def loads(monkeypatch: pytest.MonkeyPatch, ask: Callable[[], Any]) -> int:
    """How many times `ask` takes the pages of members."""
    taken = []
    real = Answer.load

    def counted(self: Answer, name: str) -> Any:
        taken.append(name)
        return real(self, name)

    with monkeypatch.context() as patch:
        patch.setattr(Answer, "load", counted)
        ask()
    return taken.count("members")


def test_the_pages_a_relation_leads_to_are_read_once_and_only_for_an_order_by_it(
    sync: SyncDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    put(sync, {"of Zoe": (ZOE,), "of Hal": (HAL,)})
    tools, where = tools_for(sync), {"Member": {"not": "Ada"}}

    def read(where: dict[str, Any] | None = None, sort: str | None = None) -> int:
        return loads(monkeypatch, lambda: tools.query("loans", where, sort=sort))

    assert (read(), read(sort="Name")) == (0, 0)
    assert (read(where), read(sort="Member"), read(where, "Member")) == (1, 1, 1)


def test_an_order_by_a_relation_is_as_old_as_the_titles_and_says_what_they_lack(
    sync: SyncDb,
) -> None:
    put(sync, {"of Zoe": (ZOE,), "of Hal": (HAL,)})
    sync.last_read("members", EARLIER)
    retyped = schema("members", {"Status": ("p007", "select")})
    write.store_schema(sync.conn, sync.sources["members"], retyped, EARLIER)
    tools = tools_for(sync)

    plain, by_name = tools.query("loans", sort="Name"), tools.query("loans", sort="Member")

    assert (plain["freshness"]["success_at"], plain["degraded"]) == (NOW, [])
    assert by_name["freshness"]["success_at"] == EARLIER
    assert by_name["collection_freshness"]["success_at"] == NOW
    (line,) = by_name["degraded"]
    assert line.startswith("members: values of another type")


def test_a_field_cut_on_a_loan_ordered_by_it_is_named_though_the_loan_is_not_returned(
    sync: SyncDb,
) -> None:
    sync.put("loans", 11, Name="whole", Member=[page_id(ADA)])
    sync.put("loans", 12, Name="cut", Member=[page_id(ZOE)], Status="Open",
             incomplete={"p003": {"known": 1}})
    tools = tools_for(sync)

    def cut(**asked: Any) -> Any:
        answer = tools.query("loans", limit=1, **asked)
        assert [item["Name"] for item in answer["items"]] == ["whole"]
        return answer["truncated"]

    assert cut(sort="Member") == {"fields": ["Member"], "limit": 25}
    assert cut(sort="Name", order="desc") is None
    # The loans ordered are those the condition kept.
    assert cut(where={"Name": "whole"}, sort="Member") is None


def test_the_ids_outside_a_window_of_the_loans_ordered_are_told(sync: SyncDb) -> None:
    sync.put("checkins", 41, Visit="A visit", Start="2026-10-17")
    tools = tools_of(with_loan_checkins(sync, page_id(49)))
    sync.put("loans", 11, Name="Drill")

    def outside(**asked: Any) -> Any:
        return tools.query("loans", limit=0, **asked)["outside_window"]["Checkins"]["ids"]

    assert outside(sort="Checkins") == [page_id(49)]
    assert outside(sort="Name") == outside(where={"Name": "Drill"}, sort="Checkins") == []


# -- values that are no ids in a field [sources.relations] names ----------------------


def led(sync: SyncDb) -> Tools:
    """`Counts`, a rollup, declared to lead to the members."""
    settings = settings_for(sync.path)
    return tools_of(replace(settings, sources=tuple(
        replace(source, relations={**source.relations, "p205": "members"})
        if source.name == "loans" else source for source in settings.sources)))


def put_counts(sync: SyncDb, loans: dict[str, list[tuple[str, Any]]]) -> None:
    for n, (name, values) in enumerate(loans.items(), start=11):
        sync.put("loans", n, Name=name, raw={**crew(), **_counts(*values)})


def text(value: str) -> tuple[str, Any]:
    return "rich_text", [{"plain_text": value}]


def test_numbers_in_a_field_said_to_hold_pages_are_ordered_as_numbers(sync: SyncDb) -> None:
    put_counts(sync, {"100": [("number", 100)], "9": [("number", 9)], "none": [],
                      "10": [("number", 10)], "null": [("number", None)]})

    assert both(led(sync), "Counts") == (["9", "10", "100", "none", "null"],
                                         ["100", "10", "9", "none", "null"])


def test_texts_in_a_field_said_to_hold_pages_are_ordered_as_texts(sync: SyncDb) -> None:
    put_counts(sync, {"pear": [text("pear")], "apple": [text("apple")], "blank": [text("")],
                      "fig": [text("fig")]})
    tools = led(sync)

    assert both(tools, "Counts") == (["apple", "fig", "pear", "blank"],
                                     ["pear", "fig", "apple", "blank"])
    assert tools.query("loans", sort="Counts")["degraded"] == []


def test_ids_beside_values_that_are_none_go_by_the_names(sync: SyncDb) -> None:
    put_counts(sync, {
        "of Zoe": [("relation", [{"id": page_id(ZOE)}])], "9": [("number", 9)],
        "of Ada": [("relation", [{"id": page_id(ADA)}])]})

    names = ordered(led(sync), "Counts")

    assert names.index("of Ada") < names.index("of Zoe")


@pytest.mark.parametrize("kind, value", [
    ("rich_text", [{"plain_text": "written before"}]), ("number", 7), ("checkbox", False),
    ("date", {"start": "2026-10-10", "end": None, "time_zone": None}),
], ids=["text", "number", "checkbox", "date"])
@pytest.mark.parametrize("field, prop", [("Member", "p003"), ("Owner", "p201")])
@BOTH_WAYS
def test_a_value_of_before_a_field_held_ids_stands_after_the_names(
    sync: SyncDb, order: str, field: str, prop: str, kind: str, value: Any
) -> None:
    """The column was of another type, and the page has not been read since."""
    put(sync, {"none": (), "of Ada": (ADA,), "of Zoe": (ZOE,)}, field)
    sync.put("loans", 14, Name="of before", raw={
        **crew(), **_counts(), prop: {"id": prop, "type": kind, kind: value}})

    named = ["of Ada", "of Zoe"] if order == "asc" else ["of Zoe", "of Ada"]
    assert ordered(tools_for(sync), field, order) == [*named, "of before", "none"]


def put_before(sync: SyncDb, field: str, held: dict[str, tuple[int, ...]],
               before: dict[str, tuple[str, Any]]) -> None:
    """Loans whose `field` holds ids, and after them those not read since it was of another
    type: by the name of the loan, that type and the value."""
    put(sync, held, field)
    prop = {"Member": "p003", "Owner": "p201"}[field]
    for n, (name, (kind, value)) in enumerate(before.items(), start=30):
        sync.put("loans", n, Name=name, raw={
            **crew(), **_counts(), prop: {"id": prop, "type": kind, kind: value}})


def _text(text: str) -> tuple[str, Any]:
    return "rich_text", [{"plain_text": text}]


# None of them in the order it is put in.
BEFORE = {"nothing": ("number", None), "blank": _text(""), "text": _text("written before"),
          "8": ("number", 8), "7": ("number", 7)}
IN_ORDER = ["7", "8", "text"]


def nameless(sync: SyncDb, field: str) -> Tools:
    """The tools of a sync that knows no name of what the field holds."""
    settings = settings_for(sync.path)
    return tools_of(_excluded(sync, undeclared(settings), "members") if field == "Member"
                    else settings)


@pytest.mark.parametrize("field", ["Member", "Owner"])
@BOTH_WAYS
def test_values_of_before_stand_by_their_text_and_the_empty_ones_last(
    sync: SyncDb, order: str, field: str
) -> None:
    put_before(sync, field, {"of Zoe": (ZOE,)}, BEFORE)

    got = ordered(tools_for(sync), field, order)

    assert got[:4] == ["of Zoe", *IN_ORDER] and set(got[4:]) == {"nothing", "blank"}


@pytest.mark.parametrize("field", ["Member", "Owner"])
@pytest.mark.parametrize(("order", "by_id"), [
    ("asc", ["first", "third"]), ("desc", ["third", "first"])])
def test_values_of_before_stand_after_the_ids_where_no_name_is_known(
    sync: SyncDb, order: str, by_id: list[str], field: str
) -> None:
    put_before(sync, field, {}, BEFORE)
    for n, name, member in ((50, "third", ADA), (51, "first", ZOE)):
        value: Any = [page_id(member) if field == "Member" else who(member, named=False)]
        sync.put("loans", n, **{"Name": name, "raw": {**crew(), **_counts()}, field: value})
    tools = nameless(sync, field)

    got = ordered(tools, field, order)

    assert got[:5] == [*by_id, *IN_ORDER] and set(got[5:]) == {"nothing", "blank"}
    said = tools.query("loans", sort=field, order=order)["degraded"][-1]
    assert "so the items are in the order of the ids it holds" in said


@BOTH_WAYS
def test_values_of_before_with_no_id_beside_them_are_not_said_to_go_by_ids(
    sync: SyncDb, order: str
) -> None:
    put_before(sync, "Member", {}, BEFORE)

    answer = nameless(sync, "Member").query("loans", sort="Member", order=order)

    assert [item["Name"] for item in answer["items"]][:3] == IN_ORDER
    assert answer["degraded"][-1] == (
        "sort: Member points at a database Trove does not sync, and no item holds an id: those "
        "with a value of before it held ids are in the order of its text")
