"""A person in a condition: by the name as by the id, in a people field, in who created or
last edited a page, and at the end of a path that leads to one.

Every id and name here is invented.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import SyncDb, page_id, schema, spellings
from test_people_answers import (
    ADA,
    ADA_C,
    BEN,
    BEN_H,
    EARLY,
    EDITORS,
    GROUP,
    LATE,
    NAMELESS,
    crew,
    person,
    tools_for,
)

from trove.errors import BadCondition
from trove.server import Tools
from trove.sync import write

TWIN = page_id(907)
NOBODY = {"object": "user", "id": NAMELESS}
RIGHT = "Read user information without email addresses"

EXTRA = {
    "loans": {
        "Owner": ("p201", "people"),
        "Made by": ("p202", "created_by"),
        "Edited by": ("p203", "last_edited_by"),
        "Crew": ("p204", "rollup"),
    },
    "members": {"Keeper": ("p208", "people"), "Added by": ("p209", "created_by")},
}


@pytest.fixture
def named_db(tmp_path: Path) -> Iterator[SyncDb]:
    """Loans 11 to 14, the last with no person; member 1 kept by Ada, 2 by Ben and the
    group, both added by Ben."""
    sync = SyncDb(tmp_path / "trove.db", EXTRA)
    sync.register()
    sync.put("members", 1, Name="Greta", Keeper=[ADA_C], **by("Added by", BEN_H))
    sync.put("members", 2, Name="Amos", Keeper=[BEN_H, GROUP], **by("Added by", BEN_H))
    loan(sync, 11, [ADA_C], ADA_C, BEN_H, member=[1])
    loan(sync, 12, [ADA_C, BEN_H], BEN_H, ADA_C, member=[2])
    loan(sync, 13, [BEN_H], BEN_H, BEN_H, member=[1, 2])
    loan(sync, 14, [], None, None)
    sync.succeed_all()
    yield sync
    sync.close()


def by(field: str, who: Any) -> dict[str, Any]:
    return {field: who}


def loan(sync: SyncDb, n: int, owner: list[Any], made_by: Any = None, edited_by: Any = None,
         *, member: Any = (), **rest: Any) -> None:
    sync.put("loans", n, Name=f"Loan {n}", Owner=owner, Member=[page_id(m) for m in member],
             **{"raw": crew(), **by("Made by", made_by), **by("Edited by", edited_by), **rest})


def loans(tools: Tools, where: dict[str, Any]) -> set[int]:
    return {int(item["Name"].split()[1]) for item in tools.query("loans", where=where)["items"]}


def in_doubt(tools: Tools, where: dict[str, Any]) -> list[str]:
    return tools.query("loans", where=where).get("undetermined", {}).get("ids", [])


# -- every operator --------------------------------------------------------------


@pytest.mark.parametrize(("field", "ada", "ben"), [
    ("Owner", {11, 12}, {12, 13}),
    ("Made by", {11}, {12, 13}),
    ("Edited by", {12}, {11, 13}),
    ("Member.Keeper", {11, 13}, {12, 13}),
])
def test_each_operator_finds_a_person_by_name(
    named_db: SyncDb, field: str, ada: set[int], ben: set[int]
) -> None:
    tools, everyone, some = tools_for(named_db), {11, 12, 13, 14}, {11, 12, 13}

    for test, found in (
        ("Ada Corran", ada),
        ({"eq": "Ada Corran"}, ada),
        ({"in": ["Ada Corran", "Nobody Such"]}, ada),
        ({"in": ["Ada Corran", BEN]}, ada | ben),
        ({"contains": "a corr"}, ada),
        ({"not": "Ada Corran"}, everyone - ada),
        ({"not_in": ["Ada Corran"]}, everyone - ada),
        ({"not_in": ["Ada Corran", None]}, some - ada),
        ({"not_in": ["Ada Corran", "Ben Hale"]}, everyone - ada - ben),
        ({"contains": "corran", "not": "Ben Hale"}, ada - ben),
        (None, {14}),
        ({"exists": True}, some),
        ({"exists": False}, {14}),
    ):
        assert loans(tools, {field: test}) == found, test
    assert loans(tools, {"any_of": [{field: "Ada Corran"}, {"Name": "Loan 14"}]}) == ada | {14}
    # A whole name, but for `contains`; a text no one is called by finds no one.
    assert loans(tools, {field: "Ada"}) == loans(tools, {field: "ada corran"}) == set()


@pytest.mark.parametrize("field", ["Owner", "Made by", "Edited by", "Member.Keeper",
                                   "Member.Added by"])
def test_a_name_answers_as_the_id_does(named_db: SyncDb, field: str) -> None:
    tools = tools_for(named_db)

    by_name = tools.query("loans", where={field: "Ben Hale"})

    assert by_name["count"] > 0
    assert by_name == tools.query("loans", where={field: BEN})
    # The field stays ids, and the names stand beside.
    assert by_name["people"][BEN] == {"name": "Ben Hale", "type": "person"}


@pytest.mark.parametrize("field", ["Owner", "Made by", "Member.Keeper"])
def test_an_id_is_taken_in_any_spelling_and_by_contains_whole(
    named_db: SyncDb, field: str
) -> None:
    tools = tools_for(named_db)
    ada = loans(tools, {field: ADA})

    for spelled in spellings(ADA):
        assert loans(tools, {field: spelled}) == ada
        assert loans(tools, {field: {"contains": spelled}}) == ada
        assert loans(tools, {field: {"not": spelled}}) == {11, 12, 13, 14} - ada
    assert loans(tools, {field: {"contains": ADA[-6:]}}) == set()


def test_a_group_is_found_by_its_name(named_db: SyncDb) -> None:
    loan(named_db, 15, [GROUP])
    tools = tools_for(named_db)

    assert loans(tools, {"Owner": "Editors"}) == {15}
    assert loans(tools, {"Member.Keeper": {"contains": "edit"}}) == {12, 13}


def test_a_name_two_people_have_finds_both_and_an_id_one(named_db: SyncDb) -> None:
    loan(named_db, 15, [person(TWIN, "Ada Corran")])
    tools = tools_for(named_db)

    assert loans(tools, {"Owner": "Ada Corran"}) == {11, 12, 15}
    assert loans(tools, {"Owner": {"not": "Ada Corran"}}) == {13, 14}
    assert loans(tools, {"Owner": TWIN}) == {15}
    assert loans(tools, {"Owner": {"not": TWIN}}) == {11, 12, 13, 14}


def test_of_two_names_of_one_person_the_one_read_later_is_found(named_db: SyncDb) -> None:
    loan(named_db, 15, [person(TWIN, "Ada Lind")], now=LATE)
    loan(named_db, 16, [person(TWIN, "Ada Moor")], now=EARLY)
    tools = tools_for(named_db)

    assert loans(tools, {"Owner": "Ada Lind"}) == {15, 16}
    assert loans(tools, {"Owner": "Ada Moor"}) == set()


def test_a_name_that_reads_as_an_id_is_both(named_db: SyncDb) -> None:
    """As a relation reads the title of a page: a match by either, and `not` excludes both."""
    loan(named_db, 15, [person(TWIN, BEN.replace("-", ""))])
    tools = tools_for(named_db)
    text = BEN.replace("-", "")

    assert loans(tools, {"Owner": text}) == {12, 13, 15}
    assert loans(tools, {"Owner": {"not": text}}) == {11, 14}
    assert loans(tools, {"Owner": BEN}) == {12, 13}


# -- a list ----------------------------------------------------------------------


def test_a_whole_list_is_of_ids_on_a_field_and_of_either_at_the_end_of_a_path(
    named_db: SyncDb,
) -> None:
    """As a relation is compared with a list."""
    tools = tools_for(named_db)

    assert loans(tools, {"Owner": [ADA, BEN]}) == {12}
    assert loans(tools, {"Owner": ["Ada Corran", "Ben Hale"]}) == set()
    assert loans(tools, {"Member.Keeper": [ADA]}) == {11}
    assert loans(tools, {"Member.Keeper": ["Ada Corran"]}) == {11}


def test_a_list_at_the_end_of_a_path_takes_a_name_as_written_and_the_id_of_one_with_none(
    named_db: SyncDb,
) -> None:
    text = BEN.replace("-", "")
    named_db.put("members", 3, Name="Iris", Keeper=[person(TWIN, text)])
    named_db.put("members", 4, Name="Otto", Keeper=[ADA_C, NOBODY])
    loan(named_db, 15, [], member=[3])
    loan(named_db, 16, [], member=[4])
    tools = tools_for(named_db)

    assert loans(tools, {"Member.Keeper": [text]}) == {15}
    assert loans(tools, {"Member.Keeper": ["Ada Corran", NAMELESS]}) == {16}
    assert loans(tools, {"Member.Keeper": [ADA, NAMELESS]}) == {16}


# -- a person with no name ---------------------------------------------------------


@pytest.mark.parametrize("negation", [{"not": "Ada Corran"}, {"not_in": ["Ada Corran"]}])
def test_a_negation_names_the_pages_of_a_person_with_no_name(
    named_db: SyncDb, negation: dict[str, Any]
) -> None:
    named_db.put("members", 3, Name="Iris", Keeper=[NOBODY])
    loan(named_db, 15, [NOBODY], NOBODY, member=[3])
    # Ada is there, whoever the other is.
    loan(named_db, 16, [NOBODY, ADA_C], ADA_C, member=[1, 3])
    tools = tools_for(named_db)

    for field in ("Owner", "Made by", "Member.Keeper"):
        answer = tools.query("loans", where={field: negation})
        assert answer["undetermined"] == {
            "fields": [field], "count": 1, "ids": [page_id(15)], "truncated": False}
        assert page_id(15) in {item["id"] for item in answer["items"]}
        assert page_id(16) not in {item["id"] for item in answer["items"]}
    grouped = tools.aggregate("loans", "Status", where={"Owner": negation})
    assert grouped["undetermined"]["ids"] == [page_id(15)]


def test_an_answer_that_does_not_hang_on_the_name_is_not_in_doubt(named_db: SyncDb) -> None:
    loan(named_db, 15, [NOBODY])
    tools = tools_for(named_db)

    for where in ({"Owner": {"not": ADA}}, {"Owner": {"not": None}}, {"Owner": {"exists": True}},
                  {"Owner": {"not_in": [ADA, BEN]}}, {"Owner": "Ada Corran"},
                  {"any_of": [{"Owner": {"not": "Ada Corran"}}, {"Name": "Loan 15"}]}):
        assert in_doubt(tools, where) == [], where
    assert in_doubt(tools, {"any_of": [{"Owner": {"not": "Ada Corran"}}]}) == [page_id(15)]


def test_no_page_is_in_doubt_where_everyone_has_a_name(named_db: SyncDb) -> None:
    tools = tools_for(named_db)

    for field in ("Owner", "Made by", "Edited by", "Member.Keeper"):
        assert "undetermined" not in tools.query("loans", where={field: {"not": "Ada Corran"}})


def test_a_path_past_a_missing_page_is_in_doubt_by_name_and_by_id(named_db: SyncDb) -> None:
    loan(named_db, 15, [], member=[99])
    tools = tools_for(named_db)

    for who in ("Ada Corran", ADA):
        assert in_doubt(tools, {"Member.Keeper": {"not": who}}) == [page_id(15)]


# -- no name at all ----------------------------------------------------------------


@pytest.fixture
def nameless_db(tmp_path: Path) -> Iterator[SyncDb]:
    """What an integration with no right to read users leaves: ids alone."""
    sync = SyncDb(tmp_path / "trove.db", EXTRA)
    sync.register()
    sync.put("members", 1, Name="Greta", Keeper=[NOBODY], **by("Added by", NOBODY))
    loan(sync, 11, [NOBODY], NOBODY, NOBODY, member=[1])
    loan(sync, 12, [])
    sync.succeed_all()
    yield sync
    sync.close()


FIELDS = ["Owner", "Made by", "Edited by", "Member.Keeper", "Member.Added by"]


@pytest.mark.parametrize("field", FIELDS)
def test_a_name_is_refused_where_no_one_has_one_and_an_id_is_answered(
    nameless_db: SyncDb, field: str
) -> None:
    tools = tools_for(nameless_db)

    for test in ("Ada Corran", {"in": [NAMELESS, "Ada Corran"]}, {"contains": "Ada"},
                 {"not": "Ada Corran"}, {"not_in": ["Ada Corran"]}):
        for where in ({field: test}, {"any_of": [{"Name": "Loan 12"}, {field: test}]}):
            with pytest.raises(BadCondition, match=RIGHT):
                tools.query("loans", where=where)
            with pytest.raises(BadCondition, match=RIGHT):
                tools.aggregate("loans", "Name", where=where)
    assert loans(tools, {field: NAMELESS}) == {11}
    assert loans(tools, {field: {"contains": NAMELESS}}) == {11}
    assert loans(tools, {field: {"not": NAMELESS}}) == {12}
    assert loans(tools, {field: None}) == {12}


@pytest.mark.parametrize("field", FIELDS)
def test_a_field_with_no_person_on_any_page_answers_a_name(tmp_path: Path, field: str) -> None:
    """There is no name it hides: no page is the one asked for, and every page is not."""
    sync = SyncDb(tmp_path / "trove.db", EXTRA)
    sync.register()
    sync.put("members", 1, Name="Greta")
    loan(sync, 11, [], member=[1])
    sync.succeed_all()
    tools = tools_for(sync)

    assert loans(tools, {field: "Ada Corran"}) == set()
    assert loans(tools, {field: {"not": "Ada Corran"}}) == {11}
    assert in_doubt(tools, {field: {"not": "Ada Corran"}}) == []
    sync.close()


def test_the_refusal_is_of_the_field_not_of_the_collection(nameless_db: SyncDb) -> None:
    """Another field that has a name is answered."""
    loan(nameless_db, 13, [ADA_C])
    tools = tools_for(nameless_db)

    assert loans(tools, {"Owner": "Ada Corran"}) == {13}
    with pytest.raises(BadCondition, match=RIGHT):
        tools.query("loans", where={"Made by": "Ada Corran"})


# -- a field cut by the sync, a rollup ------------------------------------------------


def test_a_cut_field_is_named_truncated_for_a_name_as_for_an_id(named_db: SyncDb) -> None:
    """The page may hold the person asked for past the cut, so the answer without it says so."""
    named_db.put("members", 3, Name="Iris", Keeper=[BEN_H], incomplete={"p208": {"known": 1}})
    loan(named_db, 15, [BEN_H], member=[3], incomplete={"p201": {"known": 1}})
    tools = tools_for(named_db)

    for field in ("Owner", "Member.Keeper"):
        answers = [tools.query("loans", where={field: who}) for who in ("Ada Corran", ADA)]
        assert page_id(15) not in {item["id"] for item in answers[0]["items"]}
        assert answers[0]["truncated"]["fields"] == [field]
        assert answers[0] == answers[1]


def test_a_rollup_of_people_is_compared_by_id_alone(named_db: SyncDb) -> None:
    loan(named_db, 15, [], raw=crew({"type": "people", "people": [ADA_C]}))
    tools = tools_for(named_db)

    assert loans(tools, {"Crew": {"contains": ADA}}) == {15}
    assert loans(tools, {"Crew": {"contains": "Ada Corran"}}) == set()


def test_a_path_to_a_page_not_read_since_the_field_became_people_ends_in_no_one(
    tmp_path: Path,
) -> None:
    """The empty text the page still holds is no id."""
    before = {**EXTRA, "members": {"Keeper": ("p208", "rich_text")}}
    sync = SyncDb(tmp_path / "trove.db", before)
    sync.register()
    sync.put("members", 1, Name="Greta")
    loan(sync, 11, [], member=[1])
    sync.succeed_all()
    changed = schema("members", {"Keeper": ("p208", "people")})
    assert write.store_schema(sync.conn, sync.sources["members"], changed, LATE)
    tools = tools_for(sync)

    assert loans(tools, {"Member.Keeper": None}) == {11}
    assert tools.aggregate("loans", "Member.Keeper")["without_value"] == 1
    assert in_doubt(tools, {"Member.Keeper": {"not": "Ada Corran"}}) == []
    sync.close()


# -- aggregate ---------------------------------------------------------------------


def test_aggregate_takes_a_name_in_where(named_db: SyncDb) -> None:
    tools = tools_for(named_db)

    for field, groups in (("Owner", {ADA: 2, BEN: 1}), ("Member.Keeper", {ADA: 1, BEN: 1})):
        answer = tools.aggregate("loans", "Owner", where={field: "Ada Corran"})
        assert {g["key"]: g["value"] for g in answer["groups"]} == groups
        assert answer == tools.aggregate("loans", "Owner", where={field: ADA})


def test_a_person_with_no_name_is_a_group_by_id_and_not_a_lost_link(named_db: SyncDb) -> None:
    named_db.put("members", 3, Name="Iris", Keeper=[NOBODY, BEN_H])
    loan(named_db, 15, [], member=[3])

    answer = tools_for(named_db).aggregate(
        "loans", "Member.Keeper", where={"Member.Keeper": NAMELESS})

    assert {g["key"] for g in answer["groups"]} == {NAMELESS, BEN}
    assert answer["unresolved"] == 0 and "partly_unresolved" not in answer
    assert EDITORS not in answer["people"]
