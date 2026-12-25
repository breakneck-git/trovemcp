"""A relation named by what it points at, and a path through relations.

`{"Member": "Greta"}` compares with the title of the related page as well as with
its id; `Loan.Member` on a checkin is the member of the checkin's loan, and
`Loan.Member.Branch` the branch of that. Over the synthetic database of
`db_fixtures.build`: checkin 41 -> loan 11 -> member 1 (Greta) -> branch 31 (Hill).

Every id and value here is invented.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import (
    BORROWER,
    NOW,
    NOW_DT,
    SyncDb,
    build_wide,
    page_id,
    schema,
    settings_for,
    shown_pages,
    with_borrowers,
    with_member_branches,
)

from trove import join
from trove.catalog import Catalog
from trove.errors import BadCondition, CollectionUnavailable
from trove.server import Tools
from trove.sync import write

EARLIER = "2026-10-18T07:30:00.000Z"


@pytest.fixture
def tools(sync_db: SyncDb) -> Iterator[Tools]:
    cat = Catalog(with_member_branches(sync_db), now=lambda: NOW_DT)
    yield Tools(cat)
    cat.close()


def _count(tools: Tools, collection: str, where: dict[str, Any]) -> int:
    return tools.query(collection, where=where)["count"]


# --- a relation named by the title of what it points at ---------------------------


@pytest.mark.parametrize(
    "where, count",
    [
        ({"Member": "Greta"}, 2),
        ({"Member": {"eq": "Greta"}}, 2),
        ({"Member": {"contains": "Greta"}}, 2),
        ({"Member": {"in": ["Greta", "Nothing"]}}, 2),
        ({"Member": {"not": "Greta"}}, 0),
        ({"Member": {"not_in": ["Greta"]}}, 0),
        ({"Member": {"not": "Amos"}}, 2),
        ({"any_of": [{"Member": "Greta"}, {"Name": "no such loan"}]}, 2),
        ({"Member": "Amos"}, 0),
        ({"Member": "Nothing is called this"}, 0),
        ({"Member": {"contains": page_id(1)}}, 2),
        ({"Member": page_id(1)}, 2),
        ({"Member": {"exists": True}}, 2),
    ],
)
def test_a_relation_is_compared_with_the_title_of_the_page_it_points_at(
    tools: Tools, where: dict[str, Any], count: int
) -> None:
    assert _count(tools, "loans", where) == count


def test_a_query_by_member_name_still_answers_with_the_ids(tools: Tools) -> None:
    answer = tools.query("loans", where={"Member": "Greta"}, sort="Name")

    assert [item["Member"] for item in answer["items"]] == [[page_id(1)], [page_id(1)]]


def test_an_aggregate_filtered_by_member_name_still_groups_by_the_name(tools: Tools) -> None:
    answer = tools.aggregate("loans", "Member", where={"Member": "Greta"})

    assert answer["groups"] == [{"key": "Greta", "value": 2}]
    assert tools.aggregate("loans", "Status", where={"Member": "Greta"})["item_count"] == 2


def test_a_name_filter_is_as_old_as_the_collection_it_read(tools: Tools, sync_db: SyncDb) -> None:
    sync_db.last_read("members", EARLIER)

    assert tools.query("loans", where={"Member": "Greta"})["freshness"]["success_at"] == EARLIER


# --- contains: part of a title, or a whole id --------------------------------------


@pytest.mark.parametrize(
    "collection, where, count",
    [
        ("loans", {"Member": {"contains": "Gre"}}, 2),
        ("loans", {"Member": {"contains": "RET"}}, 2),
        ("loans", {"Member": {"contains": "Amo"}}, 0),
        ("loans", {"Member": {"contains": page_id(1)[:-1]}}, 0),
        ("loans", {"Member": {"contains": page_id(1)[-4:]}}, 0),
        # A part of a title is not the title: only `contains` reads parts.
        ("loans", {"Member": "Gre"}, 0),
        ("loans", {"Member": {"eq": "Gre"}}, 0),
        ("loans", {"Member": {"in": ["Gre"]}}, 0),
        # `not` is the opposite of `eq`, so it passes beside `contains`.
        ("loans", {"Member": {"contains": "Gre", "not": "Gre"}}, 2),
        ("loans", {"Member": {"contains": "Gre", "not_in": ["Gre"]}}, 2),
        ("checkins", {"Loan.Member": {"contains": "gre"}}, 1),
        ("checkins", {"Loan.Member.Branch": {"contains": "il"}}, 1),
        ("checkins", {"Loan.Name": {"contains": "ril"}}, 1),
        ("checkins", {"Loan.Status": {"contains": "pe"}}, 1),
        ("checkins", {"Loan.Member": {"contains": page_id(1)[:-1]}}, 0),
        ("checkins", {"Loan.Member": {"contains": page_id(1)}}, 1),
    ],
)
def test_contains_through_a_relation_reads_a_part_of_a_title(
    tools: Tools, collection: str, where: dict[str, Any], count: int
) -> None:
    assert _count(tools, collection, where) == count


def test_a_related_page_with_no_title_is_found_by_its_whole_id_alone(
    tools: Tools, sync_db: SyncDb
) -> None:
    sync_db.put("members", 3)
    sync_db.put("loans", 14, Name="Ladder", Member=[page_id(3)])
    sync_db.put("loans", 15, Name="Hose", Member=[page_id(99)])

    for held in (page_id(3), page_id(99)):
        assert _count(tools, "loans", {"Member": {"contains": held}}) == 1
        assert _count(tools, "loans", {"Member": {"contains": held[-4:]}}) == 0


@pytest.fixture
def readers(tmp_path) -> Iterator[Tools]:
    sync = build_wide(tmp_path / "trove.db")
    cat = Catalog(settings_for(sync.path), now=lambda: NOW_DT)
    yield Tools(cat)
    cat.close()
    sync.close()


@pytest.fixture
def gaps(tmp_path) -> Iterator[Tools]:
    """`readers` with rows that lack a value or a page. Loans: 13 holds nothing, 14 names a
    member the database lacks. Checkins: 42 -> loan 13, 43 has no loan, 44 -> a loan the
    database lacks, 45 -> loan 14."""
    sync = build_wide(tmp_path / "trove.db")
    sync.put("loans", 13, Name="Blank")
    sync.put("loans", 14, Name="Orphan", Member=[page_id(98)])
    for number, loan in ((42, [page_id(13)]), (43, []), (44, [page_id(99)]), (45, [page_id(14)])):
        sync.put("checkins", number, Visit=f"Visit {number}", Loan=loan)
    sync.succeed_all()
    cat = Catalog(settings_for(sync.path), now=lambda: NOW_DT)
    yield Tools(cat)
    cat.close()
    sync.close()


@pytest.mark.parametrize(
    "collection, field, operand, found",
    [
        # A relation field.
        ("loans", "Member", [[page_id(1)]], (11, 12)),
        ("loans", "Member", [[]], (13,)),
        ("loans", "Member", [[page_id(98)], "Nothing"], (14,)),
        # A field that holds a list of its own.
        ("loans", "Tags", [["heavy", "power"]], (11,)),
        ("loans", "Tags", [["power", "heavy"]], (11,)),
        ("loans", "Tags", [[]], (12, 13, 14)),
        ("loans", "Tags", [["heavy", "power"], "Nothing"], (11,)),
        ("loans", "Tags", [None], (12, 13, 14)),
        # A path that ends in a relation.
        ("checkins", "Loan.Member", [[page_id(1)]], (41,)),
        ("checkins", "Loan.Member", [["Greta"]], (41,)),
        ("checkins", "Loan.Member", [[]], (42, 43)),
        ("checkins", "Loan.Member", [[page_id(98)]], (45,)),
        # A path that does not.
        ("checkins", "Loan.Tags", [["heavy", "power"]], (41,)),
        ("checkins", "Loan.Tags", [[]], (42, 43, 45)),
        ("checkins", "Loan.Tags", [None], (42, 43, 45)),
    ],
)
def test_not_in_keeps_exactly_the_rows_in_does_not(
    gaps: Tools, collection: str, field: str, operand: list[Any], found: tuple[int, ...]
) -> None:
    def rows(where: dict[str, Any]) -> list[str]:
        return [item["id"] for item in gaps.query(collection, where=where, sort="id")["items"]]

    inside = rows({field: {"in": operand}})

    assert inside == [page_id(n) for n in found]
    assert rows({field: {"not_in": operand}}) == [each for each in rows({}) if each not in inside]


@pytest.mark.parametrize(
    "where, count",
    [
        ({"Loan.Stage": {"contains": "ou"}}, 1),
        ({"Loan.Tags": {"contains": "power"}}, 1),
        ({"Loan.Tags": {"contains": "pow"}}, 0),
    ],
)
def test_contains_through_a_path_reads_the_end_field_as_it_reads_it_directly(
    readers: Tools, where: dict[str, Any], count: int
) -> None:
    assert _count(readers, "checkins", where) == count


@pytest.mark.parametrize(
    "collection, field",
    [
        ("loans", "Name"),
        ("loans", "Member"),
        ("checkins", "Loan.Member"),
        ("loans", "Due"),
    ],
)
def test_contains_of_empty_text_is_refused_with_exists_to_use(
    tools: Tools, collection: str, field: str
) -> None:
    with pytest.raises(BadCondition, match='"exists": true'):
        tools.query(collection, where={field: {"contains": ""}})
    with pytest.raises(BadCondition, match='"exists": true'):
        tools.query(collection, where={"any_of": [{field: {"contains": ""}}]})


def test_the_hint_for_an_empty_lone_value_on_a_list_is_a_condition_that_runs(
    readers: Tools
) -> None:
    with pytest.raises(BadCondition, match='"exists": false'):
        readers.query("loans", where={"Tags": ""})


# --- a path through relations ------------------------------------------------------


@pytest.mark.parametrize(
    "where, count",
    [
        ({"Loan.Member": "Greta"}, 1),
        ({"Loan.Member": "Amos"}, 0),
        ({"Loan.Member": {"not": "Amos"}}, 1),
        ({"Loan.Member": {"in": ["Amos", "Greta"]}}, 1),
        ({"Loan.Member.Branch": "Hill"}, 1),
        ({"Loan.Member.Branch": "Avon"}, 0),
        ({"Loan.Status": "Open"}, 1),
        ({"Loan.Status": "Done"}, 0),
        ({"Loan.Name": {"contains": "Drill"}}, 1),
        ({"Loan.Fee": 3}, 1),
        ({"any_of": [{"Loan.Member": "Amos"}, {"Loan.Member.Branch": "Hill"}]}, 1),
        ({"Loan.Member": {"exists": True}}, 1),
    ],
)
def test_where_follows_a_path_to_the_value_at_its_end(
    tools: Tools, where: dict[str, Any], count: int
) -> None:
    assert _count(tools, "checkins", where) == count


def test_a_path_through_a_checkin_with_no_loan_is_empty_not_a_failure(
    tools: Tools, sync_db: SyncDb
) -> None:
    sync_db.put("checkins", 42, Visit="Idle", Start="2026-10-17T10:00:00+02:00")

    assert _count(tools, "checkins", {"Loan.Member": {"exists": False}}) == 1
    assert _count(tools, "checkins", {"Loan.Member": {"not": "Greta"}}) == 1


def test_a_path_that_reaches_several_values_is_a_set_like_a_list_field(
    tools: Tools, sync_db: SyncDb
) -> None:
    sync_db.put("loans", 11, Name="Drill", Status="Open", Member=[page_id(1), page_id(2)],
                Due="2026-10-20", Fee=3)

    assert _count(tools, "checkins", {"Loan.Member": "Amos"}) == 1
    assert _count(tools, "checkins", {"Loan.Member": "Greta"}) == 1
    # "does not include", as for a list field: one of the two is Greta.
    assert _count(tools, "checkins", {"Loan.Member": {"not": "Greta"}}) == 0
    assert _count(tools, "checkins", {"Loan.Member": {"not_in": ["Nothing"]}}) == 1


def test_aggregate_groups_by_a_path(tools: Tools) -> None:
    by_member = tools.aggregate("checkins", "Loan.Member")
    by_branch = tools.aggregate("checkins", "Loan.Member.Branch")
    by_state = tools.aggregate("checkins", "Loan.Status")

    assert by_member["groups"] == [{"key": "Greta", "value": 1}]
    assert by_member["group_by"] == "Loan.Member"
    assert by_branch["groups"] == [{"key": "Hill", "value": 1}]
    assert by_state["groups"] == [{"key": "Open", "value": 1}]


def test_aggregate_counts_a_checkin_in_every_member_its_loan_has(
    tools: Tools, sync_db: SyncDb
) -> None:
    sync_db.put("loans", 11, Name="Drill", Status="Open", Member=[page_id(1), page_id(2)])
    sync_db.put("checkins", 42, Visit="Idle", Start="2026-10-17T10:00:00+02:00")

    answer = tools.aggregate("checkins", "Loan.Member")

    assert answer["groups"] == [{"key": "Amos", "value": 1}, {"key": "Greta", "value": 1}]
    assert answer["item_count"] == 2
    assert answer["without_value"] == 1


def test_aggregate_groups_by_a_path_beside_another_field(tools: Tools) -> None:
    answer = tools.aggregate("checkins", ["Loan.Member", "Visit"])

    assert answer["groups"] == [{"key": {"Loan.Member": "Greta", "Visit": "Drill back"}, "value": 1}]


def test_aggregate_buckets_a_path_that_ends_in_a_date(tools: Tools) -> None:
    month = tools.aggregate("checkins", "Loan.Due", bucket="month")
    plain = tools.aggregate("checkins", "Loan.Due")

    assert month["groups"] == [{"key": "2026-10", "value": 1}]
    assert month["bucket"] == "month"
    assert plain["groups"] == [{"key": "2026-10-20", "value": 1}]


def test_aggregate_buckets_the_own_date_of_a_pair_with_a_path(tools: Tools) -> None:
    answer = tools.aggregate("checkins", ["Loan.Member", "Start"], bucket="hour")

    assert answer["groups"] == [{"key": {"Loan.Member": "Greta", "Start": 7}, "value": 1}]


def test_a_bucket_with_a_date_path_and_a_date_field_is_ambiguous(tools: Tools) -> None:
    with pytest.raises(BadCondition, match="ambiguous"):
        tools.aggregate("checkins", ["Loan.Due", "Start"], bucket="day")


def test_a_path_answer_is_as_old_as_every_collection_on_the_way(
    tools: Tools, sync_db: SyncDb
) -> None:
    sync_db.last_read("members", EARLIER)

    where = tools.query("checkins", where={"Loan.Member": "Greta"})
    group = tools.aggregate("checkins", "Loan.Member")

    assert where["freshness"]["success_at"] == EARLIER
    assert group["freshness"]["success_at"] == EARLIER
    assert group["collection_freshness"]["success_at"] == "2026-10-18T08:00:00.000Z"


def test_a_cut_relation_at_the_first_step_of_a_path_is_reported(
    tools: Tools, sync_db: SyncDb
) -> None:
    sync_db.put("checkins", 43, Visit="Cut", Start="2026-10-17T11:00:00+02:00",
                Loan=[page_id(11)], incomplete={"p016": {"known": 1}})

    assert tools.query("checkins", where={"Loan.Member": "Nothing"})["truncated"] == {
        "fields": ["Loan"], "limit": 25
    }


# --- what a path cannot be ---------------------------------------------------------


@pytest.mark.parametrize(
    "path, words",
    [
        ("Loan.Nope", "Nope.*Name"),
        ("Nope.Member", "Nope"),
        ("Loan.Status.Member", "Status.*not a relation"),
        ("Loan.Member.Nope", "Nope"),
        ("Loan.", "Loan"),
        (".Member", "Member"),
        ("Loan..Member", "Loan"),
    ],
)
def test_a_bad_path_is_refused_by_where_and_by_group_by(
    tools: Tools, path: str, words: str
) -> None:
    with pytest.raises(BadCondition, match=words):
        tools.query("checkins", where={path: "x"})
    with pytest.raises(BadCondition, match=words):
        tools.aggregate("checkins", path)


def test_a_path_is_refused_where_it_cannot_work(tools: Tools) -> None:
    with pytest.raises(BadCondition, match="Loan.Member.*path.*where and group_by"):
        tools.query("checkins", fields=["Loan.Member"])
    with pytest.raises(BadCondition, match="Loan.Member.*path.*where and group_by"):
        tools.query("checkins", sort="Loan.Member")
    with pytest.raises(BadCondition, match="Loan.Fee.*path.*where and group_by"):
        tools.aggregate("checkins", "Visit", metric="sum", value_field="Loan.Fee")


def test_a_date_at_the_end_of_a_path_is_not_selectable_in_where(tools: Tools) -> None:
    with pytest.raises(BadCondition, match="Loan.Due.*date.*bucket"):
        tools.query("checkins", where={"Loan.Due": {"before": "2026-11-01"}})


def test_a_path_through_a_collection_the_sync_cannot_read_is_refused_not_empty(
    tools: Tools, sync_db: SyncDb
) -> None:
    sync_db.conn.execute("DELETE FROM sync_state WHERE collection = 'members'")

    with pytest.raises(CollectionUnavailable, match="members"):
        tools.query("checkins", where={"Loan.Member": "Greta"})
    with pytest.raises(CollectionUnavailable, match="members"):
        tools.aggregate("checkins", "Loan.Member.Branch")


def test_a_field_whose_own_name_has_a_dot_is_a_field_not_a_path(
    tools: Tools, sync_db: SyncDb
) -> None:
    from db_fixtures import schema

    from trove.sync import write

    named = schema("checkins", {"Loan.Member": ("lodd", "number")})
    assert write.store_schema(sync_db.conn, sync_db.sources["checkins"], named, EARLIER)
    sync_db.put("checkins", 44, Visit="Dotted", Start="2026-10-17T12:00:00+02:00",
                raw={"lodd": {"id": "lodd", "type": "number", "number": 7}})

    assert tools.query("checkins", where={"Loan.Member": 7})["count"] == 1


# --- a list operand on a relation, a lost link, a cut or a window beyond
# --- the first step of a path -------------------------------------------------------


@pytest.mark.parametrize(
    "where, count",
    [
        ({"Member": [page_id(1)]}, 2),
        ({"Member": {"eq": [page_id(1)]}}, 2),
        ({"Member": {"in": [[page_id(1)]]}}, 2),
        ({"Member": {"in": [[page_id(1)], "Nothing"]}}, 2),
        ({"Member": {"not": [page_id(1)]}}, 0),
        ({"Member": [page_id(2)]}, 0),
        ({"Member": {"not": [page_id(2)]}}, 2),
    ],
)
def test_a_list_operand_on_a_relation_is_compared_with_the_stored_ids(
    tools: Tools, where: dict[str, Any], count: int
) -> None:
    assert _count(tools, "loans", where) == count


def _lost_links(sync_db: SyncDb) -> None:
    """Checkin 42 -> loan 99, which the database lacks; checkin 43 -> loan 14 -> member 98, ditto."""
    sync_db.put("loans", 14, Name="Orphan", Status="Open", Member=[page_id(98)])
    sync_db.put("checkins", 42, Visit="Lost loan", Start="2026-10-17T10:00:00+02:00",
                Loan=[page_id(99)])
    sync_db.put("checkins", 43, Visit="Lost member", Start="2026-10-17T11:00:00+02:00",
                Loan=[page_id(14)])


@pytest.mark.parametrize("path", ["Loan", "Loan.Member", "Loan.Member.Branch"])
def test_aggregate_counts_a_lost_link_on_a_path_as_unresolved_not_as_no_value(
    tools: Tools, sync_db: SyncDb, path: str
) -> None:
    _lost_links(sync_db)

    answer = tools.aggregate("checkins", path)

    assert answer["unresolved"] == (2 if path != "Loan" else 1)
    assert answer["without_value"] == 0
    assert tools.aggregate("loans", "Member")["unresolved"] == 1


def test_a_lost_link_at_the_end_of_a_path_that_is_a_date_is_unresolved(
    tools: Tools, sync_db: SyncDb
) -> None:
    _lost_links(sync_db)

    answer = tools.aggregate("checkins", "Loan.Due", bucket="month")

    assert answer["groups"] == [{"key": "2026-10", "value": 1}]
    # Checkin 42's loan is lost; checkin 43's loan is held and has no target date (its lost
    # member is not on this path).
    assert (answer["without_value"], answer["unresolved"]) == (1, 1)


def test_where_does_not_read_a_lost_link_as_no_value(tools: Tools, sync_db: SyncDb) -> None:
    """Like a lone relation whose page is missing: it still names something, so it is not
    empty, and it is not Greta."""
    _lost_links(sync_db)

    assert _count(tools, "checkins", {"Loan.Member": {"exists": False}}) == 0
    assert _count(tools, "checkins", {"Loan.Member": {"exists": True}}) == 3
    assert _count(tools, "checkins", {"Loan.Member": "Greta"}) == 1
    assert _count(tools, "checkins", {"Loan.Member": {"not": "Greta"}}) == 2
    assert _count(tools, "checkins", {"Loan.Member": {"not_in": ["Greta"]}}) == 2
    # The same of a lone relation, before any path.
    assert _count(tools, "loans", {"Member": {"exists": False}}) == 0


def test_two_members_in_one_branch_count_a_checkin_once_in_that_branch(
    tools: Tools, sync_db: SyncDb
) -> None:
    sync_db.put("members", 3, Name="Shed", Status="Active",
                raw={"p019": {"id": "p019", "type": "relation",
                              "relation": [{"id": page_id(31)}], "has_more": False}})
    sync_db.put("loans", 11, Name="Drill", Status="Open", Member=[page_id(1), page_id(3)])

    answer = tools.aggregate("checkins", "Loan.Member.Branch")

    assert answer["groups"] == [{"key": "Hill", "value": 1}]


def _cut_loan_member(sync_db: SyncDb) -> None:
    """Loan 11's Member could not be read whole."""
    sync_db.put("loans", 11, Name="Drill", Status="Open", Member=[page_id(1)],
                Due="2026-10-20", Fee=3, incomplete={"p003": {"known": 1}})


def test_a_cut_relation_beyond_the_first_step_of_a_path_is_reported(
    tools: Tools, sync_db: SyncDb
) -> None:
    _cut_loan_member(sync_db)
    cut = {"fields": ["Loan.Member"], "limit": 25}

    assert tools.query("loans", where={"Member": "Amos"})["truncated"] == {
        "fields": ["Member"], "limit": 25
    }
    queried = tools.query("checkins", where={"Loan.Member": "Amos"})
    assert (queried["count"], queried["truncated"]) == (0, cut)
    assert tools.aggregate("checkins", "Loan.Member")["truncated"] == cut
    assert tools.aggregate("checkins", "Loan.Member.Branch")["truncated"] == cut


def test_the_ids_outside_the_window_beyond_the_first_step_are_reported(
    sync_db: SyncDb,
) -> None:
    """Member 3 -> loan 13 -> its Checkins: one in the window, one older (`with_loan_checkins`)."""
    from db_fixtures import with_loan_checkins

    old = page_id(49)
    cat = Catalog(with_loan_checkins(sync_db, old), now=lambda: NOW_DT)
    sync_db.put("members", 3, Name="Shed", Status="Active", Loans=[page_id(13)])
    tools = Tools(cat)

    direct = tools.aggregate("loans", "Checkins")
    over_path = tools.aggregate("members", "Loans.Checkins")

    assert direct["outside_window"]["Checkins"]["ids"] == [old]
    assert over_path["outside_window"]["Loans.Checkins"] == {
        "count": 1, "ids": [old], "truncated": False
    }
    assert over_path["truncated"]["fields"] == ["Loans.Checkins"]
    queried = tools.query("members", where={"Loans.Checkins": "Drill back"})
    assert queried["outside_window"]["Loans.Checkins"]["ids"] == [old]


def test_what_a_schema_change_took_from_a_collection_on_the_path_is_reported(
    tools: Tools, sync_db: SyncDb
) -> None:
    from db_fixtures import schema

    from trove.sync import write

    gone = schema("loans")
    del gone["properties"]["Due"]
    assert write.store_schema(sync_db.conn, sync_db.sources["loans"], gone, EARLIER)

    answers = [
        tools.query("checkins", where={"Loan.Member": "Greta"}),
        tools.aggregate("checkins", "Loan.Member"),
    ]

    for answer in answers:
        assert any(line.startswith("loans: dates") for line in answer["degraded"])


def test_a_path_does_not_read_a_value_of_another_type_on_its_first_relation_as_empty(
    tools: Tools, sync_db: SyncDb
) -> None:
    """Checkin 41's Loan holds a number while the schema says relation (the column was
    changed, the page not reread yet): as for a lone field, such a row does not satisfy
    a condition on the path, instead of reading as a path that reaches nothing."""
    sync_db.put("checkins", 41, Visit="Drill back", Start="2026-10-17T09:00:00+02:00",
                raw={"p016": {"id": "p016", "type": "number", "number": 7}})

    assert _count(tools, "checkins", {"Loan": {"exists": False}}) == 0
    assert _count(tools, "checkins", {"Loan.Member": {"exists": False}}) == 0
    assert _count(tools, "checkins", {"Loan.Member.Branch": {"not": "Hill"}}) == 0
    # A condition on another field keeps the row.
    assert _count(tools, "checkins", {"Visit": "Drill back"}) == 1


def _half_lost(sync_db: SyncDb) -> None:
    """Loan 14 -> member 1 (held) and member 98 (the database lacks it); checkin 43 -> loan 14."""
    sync_db.put("loans", 14, Name="Half", Status="Open", Member=[page_id(1), page_id(98)])
    sync_db.put("checkins", 43, Visit="Half lost", Start="2026-10-17T11:00:00+02:00",
                Loan=[page_id(14)])


@pytest.mark.parametrize(
    "collection, group_by, group, partly",
    [
        ("loans", "Member", {"key": "Greta", "value": 3}, 1),
        ("checkins", "Loan.Member", {"key": "Greta", "value": 2}, 1),
        ("checkins", "Loan.Member.Branch", {"key": "Hill", "value": 2}, 1),
    ],
)
def test_aggregate_shows_a_link_lost_beside_a_held_one_without_moving_the_group(
    tools: Tools, sync_db: SyncDb, collection: str, group_by: str, group: dict[str, Any],
    partly: int,
) -> None:
    _half_lost(sync_db)

    answer = tools.aggregate(collection, group_by)

    assert answer["groups"] == [group]
    assert (answer["without_value"], answer["unresolved"]) == (0, 0)
    assert answer["partly_unresolved"] == partly


def test_an_aggregate_with_every_link_held_has_no_partly_unresolved(tools: Tools) -> None:
    assert "partly_unresolved" not in tools.aggregate("loans", "Member")


def test_aggregate_says_when_a_path_counts_a_checkin_in_more_than_one_group(
    tools: Tools, sync_db: SyncDb
) -> None:
    sync_db.put("loans", 11, Name="Drill", Status="Open", Member=[page_id(1), page_id(2)])

    answer = tools.aggregate("checkins", "Loan.Member")

    assert sum(group["value"] for group in answer["groups"]) > answer["item_count"]
    assert answer["counted_in_several_groups"] == 1


def test_aggregate_does_not_say_it_when_a_path_puts_each_checkin_in_one_group(
    tools: Tools, sync_db: SyncDb
) -> None:
    assert "counted_in_several_groups" not in tools.aggregate("checkins", "Loan.Member")
    # Two members of one branch: the checkin is in that branch once.
    sync_db.put("members", 3, Name="Shed", Status="Active",
                raw={"p019": {"id": "p019", "type": "relation",
                              "relation": [{"id": page_id(31)}], "has_more": False}})
    sync_db.put("loans", 11, Name="Drill", Status="Open", Member=[page_id(1), page_id(3)])

    assert "counted_in_several_groups" not in tools.aggregate("checkins", "Loan.Member.Branch")


# --- a negation passed only because the page a link leads to is unknown -------------


def _undetermined(field: str, *pages: int) -> dict[str, Any]:
    return {"fields": [field], "count": len(pages), "ids": [page_id(n) for n in pages],
            "truncated": False}


@pytest.mark.parametrize(
    "collection, where, count, field, pages",
    [
        ("loans", {"Member": {"not": "Greta"}}, 1, "Member", (14,)),
        ("loans", {"Member": {"not_in": ["Greta"]}}, 1, "Member", (14,)),
        ("checkins", {"Loan": {"not": "Drill"}}, 2, "Loan", (42,)),
        ("checkins", {"Loan.Member": {"not": "Greta"}}, 2, "Loan.Member", (42, 43)),
        ("checkins", {"Loan.Member": {"not_in": ["Greta"]}}, 2, "Loan.Member", (42, 43)),
        # Checkin 43's loan is held, so its status is known.
        ("checkins", {"Loan.Status": {"not": "Done"}}, 3, "Loan.Status", (42,)),
        ("loans", {"any_of": [{"Member": {"not": "Greta"}}, {"Name": "none"}]}, 1,
         "Member", (14,)),
        # Whether there is a value behind the missing loan 99 is not known; member 98, whom
        # loan 14 names, is one, held or not.
        ("checkins", {"Loan.Member": {"exists": True}}, 3, "Loan.Member", (42,)),
        ("checkins", {"Loan.Member": {"not": None}}, 3, "Loan.Member", (42,)),
        ("checkins", {"Loan.Member": {"not_in": [None]}}, 3, "Loan.Member", (42,)),
        ("checkins", {"Loan.Member.Name": {"exists": True}}, 3, "Loan.Member.Name", (42, 43)),
        ("checkins", {"Loan.Name": {"not": ""}}, 3, "Loan.Name", (42,)),
    ],
)
def test_a_row_kept_for_a_lost_link_is_named_as_undetermined(
    tools: Tools, sync_db: SyncDb, collection: str, where: dict[str, Any], count: int,
    field: str, pages: tuple[int, ...],
) -> None:
    _lost_links(sync_db)

    answer = tools.query(collection, where=where, sort="id")

    assert answer["count"] == count
    assert answer["undetermined"] == _undetermined(field, *pages)


@pytest.mark.parametrize(
    "collection, where",
    [
        ("loans", {}),
        ("loans", {"Member": {"exists": True}}),
        ("loans", {"Member": "Greta"}),
        # Excluded by what is known.
        ("loans", {"Name": "Drill", "Member": {"not": "Amos"}}),
        # The ids a relation holds are known; only the title of a missing page is not.
        ("loans", {"Member": {"not": page_id(2)}}),
        ("loans", {"Member": {"not_in": [page_id(2)]}}),
        ("loans", {"Member": {"not": [page_id(1)]}}),
        ("loans", {"Member": {"not": None}}),
        # There is a value whatever the missing page is: its id, or that of one held.
        ("checkins", {"Loan": {"exists": True}}),
        ("checkins", {"Loan": {"not": None}}),
        ("checkins", {"Loan.Member": {"exists": False}}),
        # Kept by another alternative, whatever the missing page is.
        ("loans", {"any_of": [{"Member": {"not": "Greta"}}, {"Name": "Orphan"}]}),
    ],
)
def test_an_answer_that_does_not_hang_on_a_lost_link_has_no_undetermined(
    tools: Tools, sync_db: SyncDb, collection: str, where: dict[str, Any]
) -> None:
    _lost_links(sync_db)

    assert "undetermined" not in tools.query(collection, where=where)


def test_an_id_not_spelled_as_the_api_spells_it_is_read_as_a_title(
    tools: Tools, sync_db: SyncDb
) -> None:
    """The text may also be the title of the missing page."""
    _lost_links(sync_db)

    where = {"Member": {"not": page_id(2).replace("-", "")}}

    assert "undetermined" in tools.query("loans", where=where)


def test_a_link_lost_beside_a_held_one_leaves_a_negation_undetermined(
    tools: Tools, sync_db: SyncDb
) -> None:
    _half_lost(sync_db)

    assert tools.query("loans", where={"Member": {"not": "Amos"}})["undetermined"] == (
        _undetermined("Member", 14)
    )
    assert "undetermined" not in tools.query("loans", where={"Member": {"not": "Greta"}})
    # Greta's status is a value whatever that of the member lost beside her is.
    sync_db.put("checkins", 43, Visit="Of both", Start="2026-10-17", Loan=[page_id(14)])
    where = {"Visit": "Of both", "Loan.Member.Status": {"exists": True}}
    assert tools.query("checkins", where=where)["count"] == 1
    assert "undetermined" not in tools.query("checkins", where=where)


def test_an_empty_text_at_the_end_of_a_path_is_asked_for_as_on_the_field(
    tools: Tools, sync_db: SyncDb
) -> None:
    """Loan 11 has a name, 12 none; checkin 43 points at both, 44 at no loan."""
    sync_db.put("loans", 12, Name="", Status="Open")
    for n, loans in ((41, [11]), (42, [12]), (43, [11, 12]), (44, [])):
        sync_db.put("checkins", n, Visit=str(n), Start="2026-10-17",
                    Loan=[page_id(loan) for loan in loans])

    def found(test: Any) -> list[int]:
        answer = tools.query("checkins", where={"Loan.Name": test}, sort="id")
        return [int(item["Visit"]) for item in answer["items"]]

    assert found("") == found({"eq": ""}) == [42, 43]
    assert found({"in": ["", "none"]}) == [42, 43]
    assert found({"not": ""}) == found({"not_in": [""]}) == [41, 44]
    # No value is what it was: none of the pages reached has a text.
    assert found(None) == found({"exists": False}) == [42, 44]
    assert found({"exists": True}) == found({"not": None}) == [41, 43]
    # A list of the texts there, and a group, are without it, as before.
    assert found(["Drill"]) == [41, 43]
    grouped = tools.aggregate("checkins", "Loan.Name")
    assert {g["key"]: g["value"] for g in grouped["groups"]} == {"Drill": 2}
    assert grouped["without_value"] == 2


def test_a_page_with_no_title_is_a_group_wherever_a_relation_leads_to_it(
    tools: Tools, sync_db: SyncDb
) -> None:
    """Member 2 has no title. Loan 11 is Greta's, 12 is that member's, 13 of both, 14 of none."""
    sync_db.put("members", 2, Name="")
    for n, members in ((11, [1]), (12, [2]), (13, [1, 2]), (14, [])):
        sync_db.put("loans", n, Name=f"Loan {n}", Status="Open",
                    Member=[page_id(member) for member in members])
    for n, loans in ((41, [11]), (42, [12]), (43, [13]), (44, [14]), (45, [])):
        sync_db.put("checkins", n, Visit=str(n), Start="2026-10-17",
                    Loan=[page_id(loan) for loan in loans])

    def groups(collection: str, by: str) -> tuple[dict[str, int], int, int]:
        answer = tools.aggregate(collection, by)
        return ({g["key"]: g["value"] for g in answer["groups"]},
                answer["without_value"], answer["unresolved"])

    assert groups("loans", "Member") == ({"Greta": 2, "": 2}, 1, 0)
    # A row with no link, on the way or at the end, is in no group.
    assert groups("checkins", "Loan.Member") == ({"Greta": 2, "": 2}, 2, 0)
    # The title itself is a text, and an empty one is no value.
    assert groups("checkins", "Loan.Member.Name") == ({"Greta": 2}, 3, 0)
    pairs = tools.aggregate("checkins", ["Loan.Member", "Loan.Status"])
    assert {tuple(g["key"].values()): g["value"] for g in pairs["groups"]} == {
        ("Greta", "Open"): 2, ("", "Open"): 2}


def test_undetermined_counts_every_matched_row_not_only_the_returned_ones(
    tools: Tools, sync_db: SyncDb
) -> None:
    for n in range(100, 125):
        sync_db.put("loans", n, Name=f"Lost {n}", Member=[page_id(98)])

    got = tools.query("loans", where={"Member": {"not": "Greta"}}, limit=0)["undetermined"]

    assert (got["count"], len(got["ids"]), got["truncated"]) == (25, 20, True)


def test_aggregate_names_the_undetermined_rows_too(tools: Tools, sync_db: SyncDb) -> None:
    _lost_links(sync_db)

    got = tools.aggregate(
        "checkins", "Visit", where={"Loan.Member": {"not": "Greta"}})["undetermined"]

    assert (got["fields"], sorted(got["ids"])) == (["Loan.Member"], [page_id(42), page_id(43)])


@pytest.mark.parametrize(
    "collection, field, kept, lost",
    [
        # Loans 11 and 12 name Greta, whom the database holds; 14 names a page it lacks.
        ("loans", "Member", (14,), (14,)),
        # Checkin 41 reaches Greta; 42 and 43 end at a page the database lacks.
        ("checkins", "Loan.Member", (42, 43), (42, 43)),
    ],
)
@pytest.mark.parametrize("negation", [{"not": "Greta"}, {"not_in": ["Greta"]}])
def test_a_negation_returns_and_names_the_lost_link_and_still_drops_the_known_one(
    tools: Tools, sync_db: SyncDb, negation: dict[str, Any], collection: str, field: str,
    kept: tuple[int, ...], lost: tuple[int, ...],
) -> None:
    _lost_links(sync_db)

    answer = tools.query(collection, where={field: negation})

    assert sorted(item["id"] for item in answer["items"]) == [page_id(n) for n in kept]
    assert sorted(answer["undetermined"]["ids"]) == [page_id(n) for n in lost]


# --- a path that ends in a relation, compared with ids -----------------------------
#
# With `_lost_links`: checkin 41 reaches Greta (member 1), checkin 42 stops at loan 99,
# which the database lacks, and checkin 43 reaches member 98, which it lacks too.


def _rows(tools: Tools, where: dict[str, Any]) -> tuple[list[str], list[str]]:
    """The checkins `where` selects, and those of them it names as undetermined."""
    answer = tools.query("checkins", where=where, sort="id")
    doubted = answer.get("undetermined", {}).get("ids", [])
    return [item["id"] for item in answer["items"]], sorted(doubted)


def _pages(*numbers: int) -> list[str]:
    return [page_id(n) for n in numbers]


@pytest.mark.parametrize("path", ["Loan.Member", "Loan.Member.id"])
@pytest.mark.parametrize(
    "test, kept, doubted",
    [
        (page_id(1), (41,), ()),
        ({"eq": page_id(1)}, (41,), ()),
        ({"in": [page_id(1), page_id(2)]}, (41,), ()),
        ({"not": page_id(1)}, (42, 43), (42,)),
        ({"not_in": [page_id(1)]}, (42, 43), (42,)),
        (page_id(98), (43,), ()),
        ({"not": page_id(98)}, (41, 42), (42,)),
        ({"not_in": [page_id(1), page_id(98)]}, (42,), (42,)),
        # Whether the missing loan has a member is not known.
        ({"exists": True}, (41, 42, 43), (42,)),
    ],
)
def test_a_path_ending_in_a_relation_is_compared_with_ids_as_its_id_path_is(
    tools: Tools, sync_db: SyncDb, path: str, test: Any, kept: tuple[int, ...],
    doubted: tuple[int, ...],
) -> None:
    _lost_links(sync_db)

    assert _rows(tools, {path: test}) == (_pages(*kept), _pages(*doubted))
    assert _rows(tools, {"any_of": [{path: test}, {"Visit": "none"}]}) == (
        _pages(*kept), _pages(*doubted)
    )


@pytest.mark.parametrize(
    "path, held", [("Loan.Member", page_id(1)), ("Loan.Member.Branch", page_id(31))]
)
def test_a_path_ending_in_a_relation_takes_an_id_in_any_spelling_and_whole(
    tools: Tools, path: str, held: str
) -> None:
    bare = held.replace("-", "")
    for spelled in (held, bare, bare.upper(), "{" + held + "}", "urn:uuid:" + held):
        assert _count(tools, "checkins", {path: spelled}) == 1
        assert _count(tools, "checkins", {path: {"contains": spelled}}) == 1
        assert _count(tools, "checkins", {path: {"not": spelled}}) == 0
        assert _count(tools, "checkins", {path: [spelled]}) == 1
    for part in (held[:-1], held[-4:], bare[:-1]):
        assert _count(tools, "checkins", {path: {"contains": part}}) == 0


def test_a_whole_list_of_titles_on_a_path_finds_what_it_found_before(
    tools: Tools, sync_db: SyncDb
) -> None:
    """A regression guard: as before ids were compared. The list is the titles at the
    end, and the id of a page there that the database lacks."""
    _lost_links(sync_db)

    assert _rows(tools, {"Loan.Member": ["Greta"]}) == (_pages(41), [])
    assert _rows(tools, {"Loan.Member": {"eq": ["Greta"]}}) == (_pages(41), [])
    assert _rows(tools, {"Loan.Member": {"in": [["Greta"]]}}) == (_pages(41), [])
    assert _rows(tools, {"Loan.Member": [page_id(98)]}) == (_pages(43), [])
    sync_db.put("loans", 14, Name="Half", Status="Open", Member=[page_id(1), page_id(98)])
    assert _rows(tools, {"Loan.Member": ["Greta", page_id(98)]}) == (_pages(43), [])


def test_a_whole_list_of_ids_on_a_path_finds_it_too(tools: Tools, sync_db: SyncDb) -> None:
    _lost_links(sync_db)

    assert _rows(tools, {"Loan.Member": [page_id(1)]}) == (_pages(41), [])
    assert _rows(tools, {"Loan.Member": {"in": [[page_id(1)]]}}) == (_pages(41), [])
    # `not` with a list drops what either list equals.
    for named in (["Greta"], [page_id(1)]):
        assert _rows(tools, {"Loan.Member": {"not": named}})[0] == _pages(42, 43)
    # What lies behind the missing loan is not known to be nothing.
    assert _rows(tools, {"Loan.Member": []}) == ([], [])


def test_a_whole_list_at_the_end_of_a_path_is_in_the_order_of_the_relation(
    tools: Tools, sync_db: SyncDb
) -> None:
    """As the database holds a relation: by id, not in the order it was set. The list of a
    relation field itself is taken in any."""
    sync_db.put("loans", 11, Name="Drill", Status="Open", Member=[page_id(2), page_id(1)])

    for collection, path in (("loans", "Member"), ("checkins", "Loan.Member")):
        assert _count(tools, collection, {path: [page_id(1), page_id(2)]}) == 1
        assert _count(tools, collection, {path: [page_id(2), page_id(1)]}) == (path == "Member")
    assert _count(tools, "checkins", {"Loan.Member": ["Greta", "Amos"]}) == 1
    assert _count(tools, "checkins", {"Loan.Member": ["Amos", "Greta"]}) == 0


def test_a_list_negated_on_a_path_is_in_doubt_only_over_a_title(
    tools: Tools, sync_db: SyncDb
) -> None:
    _lost_links(sync_db)

    assert _rows(tools, {"Loan.Member": {"not": ["Nobody"]}})[1] == _pages(42, 43)
    assert _rows(tools, {"Loan.Member": {"not": [page_id(2)]}})[1] == _pages(42)


def test_a_missing_end_page_keeps_the_one_mixed_list_that_found_it(
    tools: Tools, sync_db: SyncDb
) -> None:
    """The titles, then the ids of the missing pages, whatever the ids' own order."""
    sync_db.put("loans", 11, Name="Drill", Status="Open", Member=[page_id(0), page_id(2)])
    bare = page_id(0).replace("-", "")

    assert _rows(tools, {"Loan.Member": ["Amos", page_id(0)]}) == (_pages(41), [])
    assert _rows(tools, {"Loan.Member": ["Amos", bare]}) == (_pages(41), [])
    assert _rows(tools, {"Loan.Member": [page_id(0), page_id(2)]}) == (_pages(41), [])
    for other in (["Amos"], [page_id(0), "Amos"], [page_id(2), page_id(0)]):
        assert _rows(tools, {"Loan.Member": other}) == ([], [])
    assert _rows(tools, {"Loan.Member": {"not": [page_id(1)]}}) == (_pages(41), [])
    assert _rows(tools, {"Loan.Member": {"not": ["Greta"]}}) == (_pages(41), _pages(41))
    assert _rows(tools, {"Loan.Member": {"not": [bare]}}) == (_pages(41), _pages(41))


def test_a_list_names_nothing_behind_a_missing_page_on_the_way(
    tools: Tools, sync_db: SyncDb
) -> None:
    _lost_links(sync_db)

    for named in ([page_id(99)], ["Greta", page_id(99)]):
        assert _rows(tools, {"Loan.Member": named}) == ([], [])
        kept, doubted = _rows(tools, {"Loan.Member": {"not": named}})
        assert page_id(42) in kept and page_id(42) in doubted


def test_a_title_that_looks_like_an_id_is_found_by_a_list_as_written(
    tools: Tools, sync_db: SyncDb
) -> None:
    title = "ab" * 16
    sync_db.put("members", 3, Name=title, Status="Active")
    sync_db.put("loans", 15, Name="Ladder", Member=[page_id(3)])
    sync_db.put("checkins", 45, Visit="Hex", Start="2026-10-17T13:00:00+02:00",
                Loan=[page_id(15)])

    for named in (title, [title], [page_id(3).replace("-", "")]):
        assert _rows(tools, {"Loan.Member": named}) == (_pages(45), [])
    assert _rows(tools, {"Loan.Member": {"not": [title]}}) == (_pages(41), [])


def test_a_title_spelled_as_an_id_still_answers_a_list_in_another_spelling(
    tools: Tools, sync_db: SyncDb
) -> None:
    """A regression guard: a list was always spelled as ids before the titles were read."""
    title = page_id(77)
    sync_db.put("members", 3, Name=title, Status="Active")
    sync_db.put("loans", 15, Name="Ladder", Member=[page_id(3)])
    sync_db.put("checkins", 45, Visit="Hex", Start="2026-10-17T13:00:00+02:00",
                Loan=[page_id(15)])

    for named in ([title], [title.replace("-", "")]):
        assert _rows(tools, {"Loan.Member": named}) == (_pages(45), [])


def test_a_title_spelled_as_an_id_still_answers_a_lone_value_in_another_spelling(
    tools: Tools, sync_db: SyncDb
) -> None:
    """A regression guard: a path read the other spellings beside its titles too."""
    title = page_id(77)
    sync_db.put("members", 3, Name=title, Status="Active")
    sync_db.put("loans", 15, Name="Ladder", Member=[page_id(3)])
    sync_db.put("checkins", 45, Visit="Hex", Start="2026-10-17T13:00:00+02:00",
                Loan=[page_id(15)])
    bare = title.replace("-", "")

    for spelled in (bare, bare.upper(), "urn:uuid:" + title):
        for test in (spelled, {"eq": spelled}, {"in": [spelled]}, {"contains": spelled}):
            assert _rows(tools, {"Loan.Member": test}) == (_pages(45), [])
        for test in ({"not": spelled}, {"not_in": [spelled]}):
            assert _rows(tools, {"Loan.Member": test}) == (_pages(41), [])
        # The field itself never read a title so.
        assert _count(tools, "loans", {"Member": spelled}) == 0


def test_a_list_is_not_what_a_half_lost_path_to_another_field_holds(
    tools: Tools, sync_db: SyncDb
) -> None:
    sync_db.put("checkins", 41, Visit="Drill back", Start="2026-10-17T09:00:00+02:00",
                Loan=[page_id(11), page_id(99)])

    assert _rows(tools, {"Loan.Status": ["Open"]}) == ([], [])
    assert _rows(tools, {"Loan.Status": {"in": [["Open"]]}}) == ([], [])
    assert _rows(tools, {"Loan.Status": {"not": ["Open"]}}) == (_pages(41), _pages(41))


def test_a_list_through_several_pages_is_in_the_order_the_path_meets_them(
    tools: Tools, sync_db: SyncDb
) -> None:
    sync_db.put("loans", 11, Name="Drill", Status="Open", Member=[page_id(2)])
    sync_db.put("loans", 12, Name="Bench saw", Member=[page_id(1)])
    sync_db.put("checkins", 41, Visit="Drill back", Start="2026-10-17T09:00:00+02:00",
                Loan=[page_id(11), page_id(12)])

    for met in ([page_id(2), page_id(1)], ["Amos", "Greta"]):
        assert _count(tools, "checkins", {"Loan.Member": met}) == 1
        assert _count(tools, "checkins", {"Loan.Member": {"in": [met]}}) == 1
        assert _count(tools, "checkins", {"Loan.Member": met[::-1]}) == 0


@pytest.mark.parametrize("path", ["Loan.id", "Loan.Member.id"])
def test_not_empty_text_on_an_id_path_is_never_in_doubt(
    tools: Tools, sync_db: SyncDb, path: str
) -> None:
    """An id is never empty."""
    _lost_links(sync_db)

    for negation in ({"not": ""}, {"not_in": [""]}):
        assert _rows(tools, {path: negation})[1] == []


def test_not_empty_text_on_a_relation_field_is_in_doubt_over_a_missing_page(
    tools: Tools, sync_db: SyncDb
) -> None:
    _lost_links(sync_db)

    for negation in ({"not": ""}, {"not_in": [""]}):
        answer = tools.query("loans", where={"Member": negation})
        assert answer["undetermined"]["ids"] == [page_id(14)]


def test_not_empty_text_is_in_doubt_over_a_missing_page_that_may_be_titled_so(
    tools: Tools, sync_db: SyncDb
) -> None:
    """An empty title is a title at the end of a path too."""
    _lost_links(sync_db)

    for negation in ({"not": ""}, {"not_in": [""]}, {"not": [""]}):
        assert page_id(43) in _rows(tools, {"Loan.Member": negation})[1]
    sync_db.put("members", 98, Name="", Status="Active")
    assert page_id(43) not in _rows(tools, {"Loan.Member": {"not": ""}})[0]


def test_two_pages_of_one_title_are_one_title_and_two_ids_in_a_list(
    tools: Tools, sync_db: SyncDb
) -> None:
    sync_db.put("members", 3, Name="Greta", Status="Active")
    sync_db.put("loans", 11, Name="Drill", Status="Open", Member=[page_id(1), page_id(3)])

    assert _count(tools, "checkins", {"Loan.Member": ["Greta"]}) == 1
    assert _count(tools, "checkins", {"Loan.Member": [page_id(1), page_id(3)]}) == 1
    for other in (["Greta", "Greta"], [page_id(1)], ["Greta", page_id(3)]):
        assert _count(tools, "checkins", {"Loan.Member": other}) == 0


@pytest.mark.parametrize("test", [
    ["Greta"], {"eq": ["Greta"]}, {"not": ["Greta"]}, {"in": [["Greta"]]}, {"not_in": [["Greta"]]},
    [page_id(1), "Greta"],
], ids=str)
def test_a_whole_list_of_titles_on_a_relation_field_is_refused_with_what_to_ask(
    tools: Tools, test: Any
) -> None:
    """The field's list is its ids: a list of titles equals none."""
    for where in ({"Member": test}, {"any_of": [{"Name": "nobody"}, {"Member": test}]}):
        with pytest.raises(BadCondition, match='Member.*{"contains": "Greta"}'):
            tools.query("loans", where)
    assert _count(tools, "loans", {"Member": {"contains": "Greta"}}) == 2
    assert _count(tools, "loans", {"Member": [page_id(1)]}) == 2


def test_a_whole_list_of_ids_on_a_relation_field_is_in_any_order_and_spelling(
    tools: Tools, sync_db: SyncDb
) -> None:
    sync_db.put("members", 2, Name="Amos")
    sync_db.put("loans", 11, Name="Drill", Member=[page_id(1), page_id(2)])
    both = [page_id(2), page_id(1).replace("-", "")]

    for test in (both, {"eq": both}, {"in": [both]}, both[::-1]):
        assert _count(tools, "loans", {"Member": test}) == 1
    everything = _count(tools, "loans", {})
    for test in ({"not": both}, {"not_in": [both]}):
        assert _count(tools, "loans", {"Member": test}) == everything - 1
    assert _count(tools, "loans", {"any_of": [{"Member": both}]}) == 1


def test_a_title_or_an_unread_spelling_leaves_a_missing_end_page_undetermined(
    tools: Tools, sync_db: SyncDb
) -> None:
    _lost_links(sync_db)

    for other in ("Greta", page_id(2).replace("-", "")):
        assert _rows(tools, {"Loan.Member": {"not": other}})[1] == _pages(42, 43)
    assert _rows(tools, {"Loan.Member": {"not": page_id(2)}}) == (
        _pages(41, 42, 43), _pages(42)
    )


@pytest.mark.parametrize(
    "path",
    ["Loan.Member", "Loan.Member.id", "Loan.Member.Branch", "Loan.Member.Branch.id",
     "Loan.Status", "Loan.Name"],
)
def test_the_id_of_a_missing_page_on_the_way_is_not_a_value_of_the_path(
    tools: Tools, sync_db: SyncDb, path: str
) -> None:
    _lost_links(sync_db)
    missing = page_id(99)

    for matching in (missing, {"in": [missing]}, {"contains": missing}, [missing]):
        assert _rows(tools, {path: matching}) == ([], [])
    for negation in ({"not": missing}, {"not_in": [missing]}, {"not": [missing]}):
        kept, doubted = _rows(tools, {path: negation})
        assert page_id(42) in kept and page_id(42) in doubted
    assert page_id(42) in _rows(tools, {path: {"exists": True}})[0]
    assert page_id(42) not in _rows(tools, {path: {"exists": False}})[0]


def test_the_id_path_of_a_missing_page_still_holds_that_pages_own_id(
    tools: Tools, sync_db: SyncDb
) -> None:
    """As the relation itself does: loan 99 is what checkin 42 names."""
    _lost_links(sync_db)

    for path in ("Loan", "Loan.id"):
        assert _rows(tools, {path: page_id(99)}) == (_pages(42), [])
        assert _rows(tools, {path: {"not": page_id(99)}}) == (_pages(41, 43), [])
        # Its id is known, so a negation of another id needs nothing from the page.
        assert _rows(tools, {path: {"not": page_id(11)}}) == (_pages(42, 43), [])


def test_grouping_by_a_path_keeps_titles_as_keys_when_where_names_an_id(
    tools: Tools, sync_db: SyncDb
) -> None:
    _half_lost(sync_db)

    answer = tools.aggregate("checkins", "Loan.Member", where={"Loan.Member": page_id(1)})

    assert answer["groups"] == [{"key": "Greta", "value": 2}]
    assert (answer["item_count"], answer["partly_unresolved"]) == (2, 1)


def test_a_text_that_is_one_pages_title_and_anothers_id_finds_both_through_a_path(
    tools: Tools, sync_db: SyncDb
) -> None:
    sync_db.put("members", 3, Name=page_id(1), Status="Active")
    sync_db.put("loans", 15, Name="Ladder", Member=[page_id(3)])
    sync_db.put("checkins", 45, Visit="Named", Start="2026-10-17T13:00:00+02:00",
                Loan=[page_id(15)])

    assert _rows(tools, {"Loan.Member": page_id(1)})[0] == _pages(41, 45)
    assert _rows(tools, {"Loan.Member": {"not": page_id(1)}})[0] == []


@pytest.mark.parametrize("negation", [{"not": ""}, {"not_in": [""]}])
@pytest.mark.parametrize(
    "path, doubted",
    [
        # A title behind a missing page, on the way or at the end, may be empty.
        ("Loan.Member", (42, 43)),
        ("Loan.Member.Branch", (42, 43)),
        # So may a text there; a status or an id is never an empty text.
        ("Loan.Member.Name", (42, 43)),
        ("Loan.Status", ()),
        ("Loan.id", ()),
        ("Loan.Member.id", ()),
    ],
)
def test_not_of_empty_text_is_in_doubt_where_a_hidden_title_may_be_empty(
    tools: Tools, sync_db: SyncDb, negation: dict[str, Any], path: str,
    doubted: tuple[int, ...],
) -> None:
    _lost_links(sync_db)

    assert _rows(tools, {path: negation}) == (_pages(41, 42, 43), _pages(*doubted))


# --- a path is read once for the pages that link the same way ----------------------


def test_items_linked_the_same_way_read_the_path_once(
    tools: Tools, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Loans 11 and 12 both point at Greta: what `Member.Branch` reaches is read for
    the one list of ids they share, not once an item (a path over a large collection
    was read anew for every item, in time linear in the items, not in the links)."""
    reads = []
    real = join._as_condition_reads

    def counted(*args: Any) -> Any:
        reads.append(args)
        return real(*args)

    monkeypatch.setattr(join, "_as_condition_reads", counted)
    answer = tools.query("loans", where={"Member.Branch": "Hill"}, sort="Name")

    assert [item["id"] for item in answer["items"]] == [page_id(12), page_id(11)]
    assert len(reads) == 1


def test_a_path_grouped_by_is_walked_once_for_pages_that_link_the_same_way(
    tools: Tools, monkeypatch: pytest.MonkeyPatch
) -> None:
    walks = []
    real = join._Index._walk

    def counted(self: Any, *args: Any) -> Any:
        walks.append(args)
        return real(self, *args)

    monkeypatch.setattr(join._Index, "_walk", counted)
    answer = tools.aggregate("loans", "Member.Branch")

    assert [(group["key"], group["value"]) for group in answer["groups"]] == [("Hill", 2)]
    assert len(walks) == 1


def test_a_page_on_the_way_not_read_since_the_field_became_a_relation_has_no_link(
    tmp_path: Path,
) -> None:
    """The empty text it still holds is no lost link."""
    sync = SyncDb(tmp_path / "trove.db", {"loans": {"Member": ("p003", "rich_text")}})
    sync.register()
    sync.put("loans", 11, Name="Drill")
    sync.put("checkins", 41, Visit="Drill back", Start="2026-10-17", Loan=[page_id(11)])
    sync.succeed_all()
    assert write.store_schema(sync.conn, sync.sources["loans"], schema("loans"), NOW)
    tools = Tools(Catalog(settings_for(sync.path), now=lambda: NOW_DT))

    for path in ("Loan.Member", "Loan.Member.Name"):
        answer = tools.aggregate("checkins", path)
        assert (answer["without_value"], answer["unresolved"]) == (1, 0)
        assert _count(tools, "checkins", {path: None}) == 1
        assert "undetermined" not in tools.query("checkins", where={path: {"not": "Greta"}})
    sync.close()


def test_rollups_of_the_same_pages_grouped_otherwise_are_told_apart(tmp_path: Path) -> None:
    """A whole list is compared as the rollup holds it, a list for each page it shows."""
    sync = SyncDb(tmp_path / "trove.db")
    sync.register()
    greta, amos = page_id(1), page_id(2)
    sync.put("members", 1, Name="Greta")
    sync.put("members", 2, Name="Amos")
    settings = with_borrowers(sync)
    for n, pages in ((44, [[greta], [amos]]), (45, [[greta, amos]])):
        sync.put("checkins", n, Visit=f"Visit {n}", Start="2026-10-17",
                 raw={BORROWER[0]: shown_pages(*pages)})
    sync.succeed_all()
    tools = Tools(Catalog(settings, now=lambda: NOW_DT))

    def found(shown: list[Any]) -> list[str]:
        items = tools.query("checkins", where={"Borrower": {"eq": shown}})["items"]
        return [item["Visit"] for item in items]

    assert found([[greta], [amos]]) == ["Visit 44"]
    assert found([[greta, amos]]) == ["Visit 45"]
    sync.close()


_NO_VALUE = {"id": BORROWER[0], "type": "rollup", "rollup": {
    "type": "incomplete", "function": "show_original", "incomplete": {}}}


# Whichever is read first, by the order of the ids.
@pytest.mark.parametrize(("values", "listed"), [
    ((_NO_VALUE, shown_pages()), "Visit 45"), ((shown_pages(), _NO_VALUE), "Visit 44")])
def test_a_rollup_with_no_value_and_one_of_an_empty_list_are_told_apart(
    tmp_path: Path, values: tuple[dict[str, Any], ...], listed: str
) -> None:
    """Neither holds a page, and both are empty; a whole list is compared with the list."""
    sync = SyncDb(tmp_path / "trove.db")
    sync.register()
    settings = with_borrowers(sync)
    for n, value in zip((44, 45), values, strict=True):
        sync.put("checkins", n, Visit=f"Visit {n}", Start="2026-10-17",
                 raw={BORROWER[0]: value})
    sync.succeed_all()
    tools = Tools(Catalog(settings, now=lambda: NOW_DT))

    both = {"Visit 44", "Visit 45"}

    def found(test: Any) -> set[str]:
        items = tools.query("checkins", where={"Borrower": test})["items"]
        return {item["Visit"] for item in items} & both

    for empty in (None, {"exists": False}, {"in": [None]}):
        assert found(empty) == both
    assert found({"exists": True}) == found({"not": None}) == set()
    assert found([]) == found({"in": [[]]}) == {listed}
    assert found({"not": []}) == found({"not_in": [[]]}) == both - {listed}
    sync.close()


@pytest.mark.parametrize(("collection", "field", "first"), [
    ("checkins", "Borrower", 41), ("loans", "Checkins.Borrower", 21)])
def test_a_followed_rollup_with_people_on_one_page_is_still_read_by_title(
    tmp_path: Path, collection: str, field: str, first: int
) -> None:
    """As a page not read since the rollup showed people leaves it: those are pages the
    database lacks, and the rest have their titles, at the end of a path too."""
    sync = SyncDb(tmp_path / "trove.db")
    sync.register()
    greta, amos = page_id(1), page_id(2)
    sync.put("members", 1, Name="Greta")
    sync.put("members", 2, Name="Amos")
    settings = with_borrowers(sync)
    person = {"object": "user", "id": page_id(901), "name": "Ada Corran", "type": "person"}
    people = {**shown_pages(), "rollup": {
        "type": "array", "function": "show_original",
        "array": [{"type": "people", "people": [person]}]}}
    sync.put("checkins", 44, Visit="Of a person", Start="2026-10-17", raw={BORROWER[0]: people})
    sync.extra["loans"]["Checkins"] = ("p018", "relation")
    write.store_schema(sync.conn, sync.sources["loans"], schema("loans", sync.extra["loans"]), NOW)
    for n, checkin in ((21, 41), (22, 42), (23, 43), (24, 44)):
        sync.put("loans", n, Name=f"Loan {n}", Checkins=[page_id(checkin)])
    sync.succeed_all()
    tools = Tools(Catalog(settings, now=lambda: NOW_DT))

    def asked(test: Any) -> tuple[list[int], Any]:
        """The pages found, counted from the first of the four, and the ones in doubt."""
        only = [{"id": page_id(first + n)} for n in range(4)]
        answer = tools.query(collection, where={field: test, "any_of": only}, sort="id")
        return ([int(item["id"][-3:]) - first for item in answer["items"]],
                answer.get("undetermined"))

    assert asked("Greta") == ([0, 1], None)
    assert asked({"contains": "amo"}) == asked(amos) == ([1], None)
    in_doubt = _undetermined(field, first + 3)
    assert asked({"not": "Greta"}) == ([2, 3], in_doubt)
    assert asked({"not": greta.replace("-", "")}) == ([2, 3], in_doubt)
    assert asked({"not": greta}) == ([2, 3], None)
    sync.close()
