"""The tools in process, on one Catalog: what a cut field, a value of another type,
a renamed field and an older collection do to an answer.

Every id and value here is invented.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from db_fixtures import (
    NOW,
    NOW_DT,
    SyncDb,
    ds_id,
    page_id,
    schema,
    settings_for,
    with_loan_checkins,
)

from trove.catalog import Catalog
from trove.config import Scenarios
from trove.errors import BadCondition
from trove.server import Tools
from trove.sync import write
from trove.write_base import (
    Refused,
)

LATER = "2026-10-18T08:05:00.000Z"
EARLIER = "2026-10-18T07:30:00.000Z"
CUT_LOANS = {"fields": ["Loans"], "limit": 25}
# A page id nothing in the database holds.
ELSEWHERE = page_id(99)


@pytest.fixture
def tools(sync_db: SyncDb) -> Iterator[Tools]:
    cat = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)
    yield Tools(cat, Scenarios())
    cat.close()


@pytest.fixture
def logged(sync_db: SyncDb) -> Iterator[Tools]:
    cat = Catalog(with_loan_checkins(sync_db, page_id(49)), now=lambda: NOW_DT)
    yield Tools(cat, Scenarios())
    cat.close()


def _retype(sync_db: SyncDb, collection: str, name: str, kind: str) -> None:
    changed = schema(collection)
    pid = changed["properties"][name]["id"]
    changed["properties"][name] = {"id": pid, "name": name, "type": kind, kind: {}}
    assert write.store_schema(sync_db.conn, sync_db.sources[collection], changed, LATER)


def _rename(sync_db: SyncDb, collection: str, old: str, new: str) -> None:
    changed = schema(collection)
    changed["properties"][new] = {**changed["properties"].pop(old), "name": new}
    assert write.store_schema(sync_db.conn, sync_db.sources[collection], changed, LATER)


# --- a condition on a cut field -------------------------------------------------


def _cut_member(sync_db: SyncDb) -> None:
    """Member 3's Loans could not be read whole: the loan behind the cut is unknown."""
    sync_db.put("members", 3, Name="Cellar", Loans=[page_id(12)],
                incomplete={"p009": {"known": 1}})


def test_a_query_on_a_cut_field_says_so_when_nothing_matched(
    tools: Tools, sync_db: SyncDb
) -> None:
    _cut_member(sync_db)

    answer = tools.query("members", where={"Loans": {"contains": ELSEWHERE}})

    assert answer["count"] == 0
    assert answer["truncated"] == CUT_LOANS


def test_an_aggregate_on_a_cut_field_says_so_when_nothing_matched(
    tools: Tools, sync_db: SyncDb
) -> None:
    _cut_member(sync_db)

    answer = tools.aggregate("members", "Status", where={"Loans": {"contains": ELSEWHERE}})

    assert answer["item_count"] == 0
    assert answer["truncated"] == CUT_LOANS


def test_what_points_at_a_page_is_found_as_readme_says(tools: Tools) -> None:
    """By the targets `describe` gives and a query of each collection."""
    pointing = {name: field for name, held in tools.describe()["collections"].items()
                for field, prop in held["properties"].items() if prop.get("target") == "members"}

    assert pointing == {"loans": "Member", "notices": "Member"}
    where = {"Member": {"contains": page_id(1)}}
    active = tools.query("loans", where, state="active", limit=25)
    assert [item["Name"] for item in active["items"]] == ["Drill"]
    assert [tools.query(name, where, limit=0)["count"] for name in pointing] == [2, 1]


def test_a_query_of_what_points_at_a_page_says_the_pointer_is_cut_on_a_page_not_counted(
    tools: Tools, sync_db: SyncDb
) -> None:
    """Loan 13's Member was cut: it may point at Greta, the count cannot say."""
    sync_db.put("loans", 13, Name="Unknown", Status="Open", Member=[],
                incomplete={"p003": {"known": 0}})

    loans = tools.query("loans", {"Member": {"contains": page_id(1)}})

    assert loans["count"] == 2
    assert loans["truncated"] == {"fields": ["Member"], "limit": 25}


def test_a_briefing_section_on_a_cut_field_says_so(sync_db: SyncDb) -> None:
    _cut_member(sync_db)
    section = {"title": "holding", "collection": "members",
               "where": {"Loans": {"contains": ELSEWHERE}}}
    cat = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)

    answer = Tools(cat, Scenarios(briefing_sections=(section,))).briefing("2026-11-01")

    assert answer["sections"][0]["count"] == 0
    assert answer["sections"][0]["truncated"] == CUT_LOANS


def test_a_grouped_briefing_section_on_a_cut_field_says_so(sync_db: SyncDb) -> None:
    # Member 3 matched nothing, but its Loans was cut: it may have matched. The
    # grouped section must hand `about` the condition and the candidates, or the
    # cut field is never looked at.
    _cut_member(sync_db)
    section = {"title": "holding by status", "collection": "members", "group_by": "Status",
               "where": {"Loans": {"contains": ELSEWHERE}}}
    cat = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)

    answer = Tools(cat, Scenarios(briefing_sections=(section,))).briefing("2026-11-01")

    assert answer["sections"][0]["item_count"] == 0
    assert answer["sections"][0]["truncated"] == CUT_LOANS


# --- the collection's own freshness --------------------------------------------


def test_query_and_aggregate_carry_the_collections_own_freshness(
    logged: Tools, sync_db: SyncDb
) -> None:
    sync_db.last_read("checkins", EARLIER)

    for answer in (logged.query("loans"), logged.aggregate("loans", "Fee")):
        # The oldest it touched: the window outside_window read.
        assert answer["freshness"]["success_at"] == EARLIER
        assert answer["collection_freshness"]["success_at"] == NOW
        assert set(answer["collection_freshness"]) == set(answer["freshness"])


# --- what each guard of the tools ----------------------------------------------


def test_aggregate_refuses_a_renamed_field(tools: Tools, sync_db: SyncDb) -> None:
    _rename(sync_db, "loans", "Fee", "Score")

    with pytest.raises(BadCondition, match="renamed: Fee → Score"):
        tools.aggregate("loans", "Fee")
    with pytest.raises(BadCondition, match="renamed: Fee → Score"):
        tools.aggregate("loans", "Member", where={"Fee": 3})
    with pytest.raises(BadCondition, match="renamed: Fee → Score"):
        tools.aggregate("loans", "Member", metric="sum", value_field="Fee")


def test_aggregate_groups_by_a_date_field_on_its_start(tools: Tools, sync_db: SyncDb) -> None:
    sync_db.put("loans", 13, Name="Prune", Status="Open", Due="2026-10-20")
    sync_db.succeed("loans", LATER)

    answer = tools.aggregate("loans", "Due")

    assert answer["groups"] == [{"key": "2026-10-20", "value": 2}]
    assert answer["without_value"] == 1
    assert answer["item_count"] == 3


def test_aggregate_groups_a_time_checkin_by_the_start_it_holds(logged: Tools) -> None:
    answer = logged.aggregate("checkins", "Start")

    assert answer["groups"] == [{"key": "2026-10-17T09:00:00+02:00", "value": 1}]
    assert answer["without_value"] == 0


def test_a_grouped_briefing_section_groups_a_date_on_its_start(sync_db: SyncDb) -> None:
    section = {"title": "by target", "collection": "loans", "group_by": "Due"}
    cat = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)

    answer = Tools(cat, Scenarios(briefing_sections=(section,))).briefing("2026-11-01")

    assert answer["sections"][0]["groups"] == [{"key": "2026-10-20", "value": 1}]
    assert answer["sections"][0]["without_value"] == 1


def _without_date_rules(sync_db: SyncDb) -> Tools:
    base = settings_for(sync_db.path)
    sources = tuple(replace(source, date_fields={}) for source in base.sources)
    return Tools(Catalog(replace(base, sources=sources), now=lambda: NOW_DT), Scenarios())


def test_aggregate_groups_a_date_field_the_config_does_not_declare(sync_db: SyncDb) -> None:
    answer = _without_date_rules(sync_db).aggregate("loans", "Due")

    assert answer["groups"] == [{"key": "2026-10-20", "value": 1}]
    assert answer["without_value"] == 1


def test_a_grouped_briefing_section_groups_an_undeclared_date_field(sync_db: SyncDb) -> None:
    section = {"title": "by target", "collection": "loans", "group_by": "Due"}
    base = settings_for(sync_db.path)
    sources = tuple(replace(source, date_fields={}) for source in base.sources)
    cat = Catalog(replace(base, sources=sources), now=lambda: NOW_DT)

    answer = Tools(cat, Scenarios(briefing_sections=(section,))).briefing("2026-11-01")

    assert answer["sections"][0]["groups"] == [{"key": "2026-10-20", "value": 1}]


def test_query_refuses_a_plain_value_on_a_date_field_instead_of_answering_zero(
    tools: Tools,
) -> None:
    with pytest.raises(BadCondition, match="after.*before"):
        tools.query("loans", where={"Due": "2026-10-20"})
    with pytest.raises(BadCondition, match="after.*before"):
        tools.aggregate("loans", "Member", where={"Due": "2026-10-20"})

    assert tools.query("loans", where={"Due": {"after": "2026-10-19"}})["count"] == 1


def test_aggregate_passes_a_value_of_another_type_by(tools: Tools, sync_db: SyncDb) -> None:
    _retype(sync_db, "loans", "Fee", "rich_text")

    assert tools.aggregate("loans", "Member", where={"Fee": 3})["item_count"] == 0
    assert tools.aggregate("loans", "Member", where={"Name": "Drill"})["item_count"] == 1


def test_a_briefing_section_passes_a_value_of_another_type_by(sync_db: SyncDb) -> None:
    _retype(sync_db, "loans", "Fee", "rich_text")
    sections: tuple[dict[str, Any], ...] = (
        {"title": "three", "collection": "loans", "where": {"Fee": 3}},
        {"title": "by member", "collection": "loans", "where": {"Fee": 3},
         "group_by": "Member"},
    )
    cat = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)

    listed, grouped = Tools(cat, Scenarios(briefing_sections=sections)).briefing("2026-11-01")[
        "sections"
    ]

    assert listed["count"] == 0
    assert grouped["item_count"] == 0


def test_a_query_of_what_points_at_a_page_passes_a_pointer_of_another_type_by(
    tools: Tools, sync_db: SyncDb
) -> None:
    """Member became a rollup: the role stays, the pages still hold a relation."""
    assert tools.query("loans", {"Member": {"contains": page_id(1)}})["count"] == 2

    _retype(sync_db, "loans", "Member", "rollup")

    loans = tools.query("loans", {"Member": {"contains": page_id(1)}})
    assert loans["count"] == 0
    assert any(line.startswith("values of another type") for line in loans["degraded"])


def test_aggregate_by_a_relation_is_as_old_as_what_it_resolved(
    tools: Tools, sync_db: SyncDb
) -> None:
    sync_db.last_read("members", EARLIER)

    answer = tools.aggregate("loans", "Member")

    assert answer["groups"] == [{"key": "Greta", "value": 2}]
    assert answer["freshness"]["success_at"] == EARLIER
    assert answer["collection_freshness"]["success_at"] == NOW


def test_an_unreadable_window_leaves_the_answer_and_says_it_cannot_tell(
    logged: Tools, sync_db: SyncDb
) -> None:
    sync_db.conn.execute("DELETE FROM sync_state WHERE collection = 'checkins'")

    answer = logged.query("loans")

    assert answer["count"] == 3
    assert answer["outside_window"] == {"Checkins": None}
    assert answer["freshness"]["success_at"] == NOW


def test_aggregate_and_a_briefing_section_cap_the_ids_outside_the_window(
    logged: Tools, sync_db: SyncDb
) -> None:
    sync_db.put("loans", 14, Name="Busy", raw={"p018": {
        "id": "p018", "type": "relation",
        "relation": [{"id": page_id(1000 + n)} for n in range(30)], "has_more": False,
    }})
    section = {"title": "by state", "collection": "loans", "group_by": "Status"}
    scenarios = Scenarios(briefing_sections=(section,))
    cat = Catalog(with_loan_checkins(sync_db, page_id(49)), now=lambda: NOW_DT)

    asked = logged.aggregate("loans", "Status")["outside_window"]["Checkins"]
    briefed = Tools(cat, scenarios).briefing("2026-10-18")["sections"][0]["outside_window"]["Checkins"]

    for marked in (asked, briefed):
        assert marked["count"] == 31
        assert marked["truncated"] is True
        assert len(marked["ids"]) == 20


# --- a field the collection does not have is refused, not answered around -------


@pytest.mark.parametrize(
    "ask",
    [
        {"where": {"nosuchfield": "x"}},
        {"fields": ["Name", "Nmae"]},
        {"sort": "deadlinee"},
    ],
)
def test_query_refuses_a_field_the_schema_does_not_have(tools: Tools, ask: dict[str, Any]) -> None:
    with pytest.raises(BadCondition) as caught:
        tools.query("loans", **ask)

    message = str(caught.value)
    assert "no such field in the schema" in message
    # The caller is told what there is to choose from.
    assert "Name" in message and "Due" in message


@pytest.mark.parametrize(
    "bad",
    [{"exists": "false"}, {"nosuchop": 1}],
)
def test_query_refuses_a_bad_operator_even_when_nothing_matches_before_it(
    tools: Tools, bad: dict[str, Any]
) -> None:
    where = {"Name": "no page is called this", "Fee": bad}
    with pytest.raises(BadCondition, match="Fee"):
        tools.query("loans", where=where)
    with pytest.raises(BadCondition, match="Fee"):
        tools.aggregate("loans", "Status", where=where)


# --- the window field once it is not a date: refused as a condition, answered as a field ---


def test_a_retyped_window_field_is_still_answered_as_a_field_and_a_sort(
    tools: Tools, sync_db: SyncDb
) -> None:
    _retype(sync_db, "checkins", "Start", "rich_text")

    shown = tools.query("checkins", fields=["Visit", "Start"], sort="Start")
    # Text now: a sum of it is refused, as a metric of numbers over text is.
    summed = tools.aggregate("checkins", "Visit", metric="count", value_field="Start")

    assert "window: type changed" in shown["degraded"]
    assert "window: type changed" in summed["degraded"]


@pytest.mark.parametrize("where", [{"Start": {"after": "2026-10-01"}}, {"Start": "x"}])
def test_a_retyped_window_field_is_refused_as_a_condition(
    tools: Tools, sync_db: SyncDb, where: dict[str, Any]
) -> None:
    _retype(sync_db, "checkins", "Start", "rich_text")

    with pytest.raises(BadCondition, match="Start"):
        tools.query("checkins", where=where)
    with pytest.raises(BadCondition, match="Start"):
        tools.aggregate("checkins", "Visit", where=where)


def test_aggregate_refuses_a_misspelled_group_by_and_value_field(tools: Tools) -> None:
    with pytest.raises(BadCondition, match="Projectt"):
        tools.aggregate("loans", "Projectt")
    with pytest.raises(BadCondition, match="Pointz"):
        tools.aggregate("loans", "Status", metric="sum", value_field="Pointz")


def test_a_schema_field_empty_everywhere_is_not_refused(tools: Tools, sync_db: SyncDb) -> None:
    # Due is in the schema; no loan here need have one.
    answer = tools.query("loans", where={"Due": None}, fields=["Name", "Due"],
                         sort="Due")

    assert answer["count"] > 0


# --- any_of goes through the same checks as a plain condition ---------------------


def test_a_field_the_schema_lacks_is_refused_inside_any_of(tools: Tools) -> None:
    where = {"any_of": [{"Name": "Drill"}, {"nosuchfield": "x"}]}

    with pytest.raises(BadCondition, match="no such field in the schema"):
        tools.query("loans", where=where)
    with pytest.raises(BadCondition, match="nosuchfield"):
        tools.aggregate("loans", "Member", where=where)


def test_a_retyped_window_field_is_refused_inside_any_of(tools: Tools, sync_db: SyncDb) -> None:
    _retype(sync_db, "checkins", "Start", "rich_text")
    where = {"any_of": [{"Visit": "x"}, {"Start": {"not": "x"}}]}

    with pytest.raises(BadCondition, match="Start.*no condition is taken on it"):
        tools.query("checkins", where=where)
    with pytest.raises(BadCondition, match="Start.*no condition is taken on it"):
        tools.aggregate("checkins", "Visit", where=where)


def test_a_cut_field_inside_any_of_is_reported_as_cut(tools: Tools, sync_db: SyncDb) -> None:
    _cut_member(sync_db)
    where = {"any_of": [{"Name": "no member is called this"}, {"Loans": {"contains": ELSEWHERE}}]}

    assert tools.query("members", where=where)["truncated"] == CUT_LOANS
    assert tools.aggregate("members", "Status", where=where)["truncated"] == CUT_LOANS


def test_a_value_of_another_type_inside_any_of_is_passed_by(tools: Tools, sync_db: SyncDb) -> None:
    _retype(sync_db, "loans", "Fee", "rich_text")
    where = {"any_of": [{"Fee": 3}, {"Fee": {"not": 3}}]}

    assert tools.query("loans", where=where)["count"] == 0


# --- a condition on the id of a page ------------------------------------------------

LETTERED = "00000000-0000-4000-8000-00000000cafe"
BARE = LETTERED.replace("-", "")
SPELLINGS = [LETTERED, BARE, LETTERED.upper(), BARE.upper(), f"{{{LETTERED}}}",
             f"urn:uuid:{LETTERED}"]
NOT_IDS = [f"+{BARE[1:]}", f"{BARE[:8]}_{BARE[9:]}", f" {LETTERED}", f"{LETTERED} ",
           BARE[:-1], "Drill", "", None, 7, [LETTERED],
           "{" + LETTERED, LETTERED + "}"]


@pytest.fixture
def lettered(tools: Tools, sync_db: SyncDb) -> Tools:
    sync_db.put("loans", 90, as_id=LETTERED, Name="Lathe")
    return tools


def _ids(answer: dict[str, Any]) -> list[str]:
    return [item["id"] for item in answer["items"]]


@pytest.mark.parametrize("spelled", SPELLINGS)
def test_an_id_in_any_spelling_finds_the_page(lettered: Tools, spelled: str) -> None:
    for test in (spelled, {"eq": spelled}, {"in": [spelled]}):
        assert _ids(lettered.query("loans", where={"id": test})) == [LETTERED]
    assert lettered.aggregate("loans", "Name", where={"id": spelled})["item_count"] == 1


def test_in_takes_ids_of_mixed_spellings_inside_any_of_too(lettered: Tools) -> None:
    where = {"any_of": [{"id": {"in": [BARE.upper(), page_id(11).replace("-", "")]}}]}

    assert sorted(_ids(lettered.query("loans", where=where))) == [page_id(11), LETTERED]


@pytest.mark.parametrize("operator", ["not", "not_in"])
def test_a_negation_reads_an_id_in_any_spelling(lettered: Tools, operator: str) -> None:
    operand = BARE if operator == "not" else [BARE]
    total = lettered.query("loans")["count"]

    answer = lettered.query("loans", where={"id": {operator: operand}})

    assert answer["count"] == total - 1
    assert LETTERED not in _ids(answer)


@pytest.mark.parametrize("value", NOT_IDS)
def test_a_value_that_is_no_page_id_is_refused(lettered: Tools, value: Any) -> None:
    tests = [{"eq": value}, {"not": value}, {"in": [LETTERED, value]},
             {"not_in": [LETTERED, value]}]
    if not isinstance(value, list):
        tests.append(value)
    for test in tests:
        for where in ({"id": test}, {"any_of": [{"Name": "Lathe"}, {"id": test}]}):
            with pytest.raises(Refused, match="^invalid_value: .*is not a page id"):
                lettered.query("loans", where=where)
            with pytest.raises(Refused, match="^invalid_value: .*is not a page id"):
                lettered.aggregate("loans", "Name", where=where)


@pytest.mark.parametrize(
    ("test", "hint"), [([LETTERED], "in"), ({"eq": [LETTERED]}, "in"),
                       ({"not": [LETTERED]}, "not_in")],
)
def test_a_list_as_the_one_id_is_refused_naming_the_operator_for_several(
    lettered: Tools, test: Any, hint: str
) -> None:
    with pytest.raises(Refused) as refused:
        lettered.query("loans", where={"id": test})

    assert str(refused.value) == (
        f"invalid_value: ['{LETTERED}'] is not a page id; for several ids use "
        f'{{"{hint}": [...]}}'
    )


def test_a_briefing_section_reads_an_id_as_query_does(sync_db: SyncDb) -> None:
    sync_db.put("loans", 90, as_id=LETTERED, Name="Lathe")
    sections = ({"title": "one", "collection": "loans", "where": {"id": BARE}},
                {"title": "none", "collection": "loans", "where": {"id": "Lathe"}})
    cat = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)

    found, refused = Tools(cat, Scenarios(briefing_sections=sections)).briefing()["sections"]
    cat.close()

    assert found["count"] == 1
    assert refused["broken"] == "invalid_value: 'Lathe' is not a page id"


# --- a page id as the value of a relation or at the end of a path --------------------

MEMBER = "00000000-0000-4000-8000-00000000beef"
HEX_TITLE = "0000000000004000800000000000FACE"


@pytest.fixture
def linked(sync_db: SyncDb) -> Iterator[Tools]:
    """Loan 90 points at the member MEMBER, who points back at it."""
    sync_db.put("members", 90, as_id=MEMBER, Name="Ines", Loans=[page_id(90)])
    sync_db.put("loans", 90, Name="Lathe", Member=[MEMBER])
    cat = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)
    yield Tools(cat, Scenarios())
    cat.close()


def _spellings(page: str) -> list[str]:
    plain = page.replace("-", "")
    return [plain, page.upper(), plain.upper(), f"{{{page}}}", f"urn:uuid:{page}"]


def _answers(tools: Tools, field: str, value: str) -> list[Any]:
    """What every way to compare `field` with one id answers."""
    tests = [value, {"eq": value}, {"in": [value]}, {"contains": value}, {"not": value},
             {"not_in": [value]}, [value], {"in": [[value]]}]
    out: list[Any] = []
    for test in tests:
        try:
            answer = tools.query("loans", where={field: test})
        except BadCondition as exc:
            out.append(str(exc).split(" ")[0])
            continue
        out.append((sorted(_ids(answer)), answer.get("undetermined")))
    return out


@pytest.mark.parametrize("spelled", _spellings(MEMBER))
@pytest.mark.parametrize("field", ["Member", "Member.id"])
def test_a_relation_or_a_path_reads_an_id_in_any_spelling(
    linked: Tools, field: str, spelled: str
) -> None:
    dashed = _answers(linked, field, MEMBER)

    assert dashed[0][0] == [page_id(90)]
    assert _answers(linked, field, spelled) == dashed
    where = {"any_of": [{field: spelled}]}
    assert linked.aggregate("loans", "Name", where=where)["item_count"] == 1


def test_a_path_compares_a_whole_list_with_what_it_reached_beside_another_spelling(
    linked: Tools,
) -> None:
    where = {"Member.id": {"eq": MEMBER.replace("-", ""), "in": [[MEMBER]]}}

    assert _ids(linked.query("loans", where=where)) == [page_id(90)]


def test_a_relation_the_sync_does_not_follow_reads_an_id_the_same_way(
    linked: Tools, sync_db: SyncDb
) -> None:
    settings = settings_for(sync_db.path)
    srcs = tuple(replace(s, relations={}) for s in settings.sources if s.name != "members")
    sync = replace(settings.sync, exclude=(ds_id(2),))
    cat = Catalog(replace(settings, sources=srcs, sync=sync), now=lambda: NOW_DT)
    tools = Tools(cat, Scenarios())

    plain = MEMBER.replace("-", "")

    assert _answers(tools, "Member", plain) == _answers(tools, "Member", MEMBER)
    assert _ids(tools.query("loans", where={"Member": {"contains": plain}})) == [page_id(90)]
    cat.close()


def test_a_path_ending_in_a_relation_reads_the_id_of_a_missing_page_in_any_spelling(
    linked: Tools, sync_db: SyncDb
) -> None:
    sync_db.put("members", 90, as_id=MEMBER, Name="Ines", Loans=[LETTERED])
    for spelled in (LETTERED, LETTERED.replace("-", "").upper()):
        where = {"Member.Loans": {"contains": spelled}}
        assert _ids(linked.query("loans", where=where)) == [page_id(90)]


def test_a_title_that_reads_as_an_id_is_still_found_by_title(
    linked: Tools, sync_db: SyncDb
) -> None:
    sync_db.put("members", 92, Name=HEX_TITLE)
    sync_db.put("loans", 94, Name="Plane", Member=[page_id(92)])
    sync_db.put("members", 93, Name=f"Import {HEX_TITLE}")
    sync_db.put("loans", 95, Name="Rasp", Member=[page_id(93)])

    assert _ids(linked.query("loans", where={"Member": HEX_TITLE})) == [page_id(94)]
    assert _ids(linked.query("loans", where={"Member.Name": HEX_TITLE})) == [page_id(94)]
    found = linked.query("loans", where={"Member": {"contains": HEX_TITLE}})
    assert sorted(_ids(found)) == [page_id(94), page_id(95)]


# --- aggregate by a bucket of a date field ----------------------------------------


def test_aggregate_buckets_a_time_checkin_by_the_hour_and_the_weekday(logged: Tools) -> None:
    hour = logged.aggregate("checkins", "Start", bucket="hour")
    weekday = logged.aggregate("checkins", "Start", bucket="weekday")
    day = logged.aggregate("checkins", "Start", bucket="day")

    # 09:00 at +02:00 is hour 7 in the sync's zone, UTC by default.
    assert hour["groups"] == [{"key": 7, "value": 1}]
    assert weekday["groups"] == [{"key": 6, "value": 1}]  # Saturday
    assert day["groups"] == [{"key": "2026-10-17", "value": 1}]
    assert day["bucket"] == "day"


def test_aggregate_buckets_a_date_without_a_time_by_month_and_not_by_hour(tools: Tools) -> None:
    month = tools.aggregate("loans", "Due", bucket="month")
    hour = tools.aggregate("loans", "Due", bucket="hour")

    assert month["groups"] == [{"key": "2026-10", "value": 1}]
    assert hour["groups"] == []
    assert hour["without_value"] == 2


def test_aggregate_refuses_a_bucket_on_a_field_that_is_not_a_date(tools: Tools) -> None:
    with pytest.raises(BadCondition, match="Name.*not a date"):
        tools.aggregate("loans", "Name", bucket="day")
    with pytest.raises(BadCondition, match="year"):
        tools.aggregate("loans", "Due", bucket="year")


def test_a_grouped_briefing_section_can_bucket_a_date(sync_db: SyncDb) -> None:
    sections = (
        {"title": "by month", "collection": "loans", "group_by": "Due", "bucket": "month"},
        {"title": "bad", "collection": "loans", "group_by": "Name", "bucket": "month"},
    )
    cat = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)

    good, bad = Tools(cat, Scenarios(briefing_sections=sections)).briefing("2026-11-01")["sections"]

    assert good["groups"] == [{"key": "2026-10", "value": 1}]
    assert good["bucket"] == "month"
    assert "not a date" in bad["broken"]


def test_a_briefing_section_with_a_bucket_and_no_group_by_is_broken_not_ignored(
    sync_db: SyncDb,
) -> None:
    sections = (
        {"title": "listed", "collection": "loans", "bucket": "month"},
        {"title": "fine", "collection": "loans", "where": {"Name": "Drill"}},
    )
    cat = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)

    listed, fine = Tools(cat, Scenarios(briefing_sections=sections)).briefing("2026-11-01")["sections"]

    assert "bucket" in listed["broken"] and "group_by" in listed["broken"]
    assert fine["count"] == 1


# --- two axes and the averages through the tools ---------------------------------


def _more_loans(sync_db: SyncDb) -> None:
    for number, points in ((13, 5), (14, 10)):
        sync_db.put("loans", number, Name=f"t{number}", Status="Open", Member=[page_id(1)], Fee=points)
    sync_db.succeed("loans", LATER)


def test_aggregate_by_member_and_status_names_the_member_and_keeps_both_keys(
    tools: Tools, sync_db: SyncDb
) -> None:
    _more_loans(sync_db)

    answer = tools.aggregate("loans", ["Member", "Status"])

    assert answer["group_by"] == ["Member", "Status"]
    assert answer["groups"] == [
        {"key": {"Member": "Greta", "Status": "Open"}, "value": 3},
        {"key": {"Member": "Greta", "Status": "Done"}, "value": 1},
    ]
    assert answer["item_count"] == 4


def test_aggregate_averages_and_takes_the_median_of_a_numeric_field(
    tools: Tools, sync_db: SyncDb
) -> None:
    _more_loans(sync_db)

    avg = tools.aggregate("loans", "Status", metric="avg", value_field="Fee")
    median = tools.aggregate("loans", "Status", metric="median", value_field="Fee")

    assert {g["key"]: g["value"] for g in avg["groups"]} == {"Open": 6.0, "Done": None}
    assert {g["key"]: g["value"] for g in median["groups"]} == {"Open": 5, "Done": None}


def test_aggregate_refuses_a_second_axis_the_schema_lacks_and_a_text_average(tools: Tools) -> None:
    with pytest.raises(BadCondition, match="Nope"):
        tools.aggregate("loans", ["Member", "Nope"])
    with pytest.raises(BadCondition, match="'Name'.*number"):
        tools.aggregate("loans", "Status", metric="avg", value_field="Name")
    with pytest.raises(BadCondition, match="at most two"):
        tools.aggregate("loans", ["Member", "Status", "Name"])


def test_aggregate_buckets_the_date_axis_of_a_pair(logged: Tools) -> None:
    answer = logged.aggregate("checkins", ["Visit", "Start"], bucket="hour")

    assert answer["groups"] == [{"key": {"Visit": "Drill back", "Start": 7}, "value": 1}]
    assert answer["bucket"] == "hour"


def test_a_grouped_briefing_section_can_group_by_two_fields(sync_db: SyncDb) -> None:
    sections = (
        {"title": "pair", "collection": "loans", "group_by": ["Member", "Status"]},
        {"title": "three", "collection": "loans", "group_by": ["Member", "Status", "Name"]},
    )
    cat = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)

    pair, three = Tools(cat, Scenarios(briefing_sections=sections)).briefing("2026-11-01")["sections"]

    assert pair["group_by"] == ["Member", "Status"]
    # Equal sizes are listed by name.
    assert pair["groups"] == [
        {"key": {"Member": "Greta", "Status": "Done"}, "value": 1},
        {"key": {"Member": "Greta", "Status": "Open"}, "value": 1},
    ]
    assert "at most two" in three["broken"]


def _mixed_points(sync_db: SyncDb) -> None:
    """Two loans on one day, one with a number in Fee and one with text in it."""
    sync_db.put("loans", 13, Name="num", Status="Open", Due="2026-10-20", Fee=3)
    sync_db.put("loans", 14, Name="txt", Status="Open", Due="2026-10-20", Fee="3")
    sync_db.succeed("loans", LATER)


def test_aggregate_by_a_bucketed_date_and_a_field_of_mixed_types_answers(
    tools: Tools, sync_db: SyncDb
) -> None:
    _mixed_points(sync_db)

    answer = tools.aggregate("loans", ["Due", "Fee"], bucket="day", include_empty=True)

    assert {group["key"]["Due"] for group in answer["groups"]} == {"2026-10-20", None}
    assert answer["group_by"] == ["Due", "Fee"]


def test_a_grouped_briefing_section_with_a_bucket_and_mixed_types_answers(sync_db: SyncDb) -> None:
    _mixed_points(sync_db)
    section = {"title": "mixed", "collection": "loans", "group_by": ["Due", "Fee"],
               "bucket": "day"}
    cat = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)

    got = Tools(cat, Scenarios(briefing_sections=(section,))).briefing("2026-11-01")["sections"][0]

    assert "broken" not in got
    assert sum(group["value"] for group in got["groups"]) >= 2


def test_aggregate_answers_a_string_group_by_with_a_string(tools: Tools) -> None:
    assert tools.aggregate("loans", "Status")["group_by"] == "Status"


# --- the title map is built once per aggregate call ---------------------------------


def _loans_with_members(sync_db: SyncDb) -> None:
    for n in range(30):
        sync_db.put("loans", 100 + n, Name=f"Row {n}", Member=[page_id(1), page_id(2), ELSEWHERE])


def test_aggregate_by_a_relation_names_groups_and_counts_the_lost_link(
    tools: Tools, sync_db: SyncDb
) -> None:
    _loans_with_members(sync_db)

    answer = tools.aggregate("loans", "Member", where={"Name": {"contains": "Row"}})

    assert {g["key"]: g["value"] for g in answer["groups"]} == {"Greta": 30, "Amos": 30}
    assert answer["partly_unresolved"] == 30


def test_aggregate_reads_the_target_titles_once_however_many_links(
    tools: Tools, sync_db: SyncDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _loans_with_members(sync_db)
    reads: list[str] = []
    original = Catalog.answer

    def counting(self: Catalog):
        answer = original(self)
        current = type(answer)._current

        def spy(this, name):
            reads.append(name)
            return current(this, name)

        monkeypatch.setattr(type(answer), "_current", spy)
        return answer

    monkeypatch.setattr(Catalog, "answer", counting)

    tools.aggregate("loans", "Member", where={"Name": {"contains": "Row"}})

    assert reads.count("members") <= 1


# --- a value of another type is passed by on a path as on a field -------------------

# Loan 14's Member is a text, not the relation the schema says: it cannot be walked.
_TEXT_PROJECT = {"p003": {"id": "p003", "type": "rich_text", "rich_text": [
    {"type": "text", "text": {"content": "x", "link": None}, "annotations": {}, "plain_text": "x"}
]}}
BY_PATH = {"Member.Status": {"not": "Done"}}


def _mistyped_member(sync_db: SyncDb) -> None:
    sync_db.put("loans", 14, Name="Odd", Status="Open", raw=_TEXT_PROJECT)


def test_a_query_by_a_path_passes_by_a_page_whose_first_step_is_of_another_type(
    tools: Tools, sync_db: SyncDb
) -> None:
    before = tools.query("loans", where=BY_PATH)["count"]
    _mistyped_member(sync_db)

    assert tools.query("loans", where=BY_PATH)["count"] == before


def test_an_aggregate_by_a_path_passes_by_a_page_whose_first_step_is_of_another_type(
    tools: Tools, sync_db: SyncDb
) -> None:
    before = tools.aggregate("loans", "Status", where=BY_PATH)["item_count"]
    _mistyped_member(sync_db)

    assert tools.aggregate("loans", "Status", where=BY_PATH)["item_count"] == before


def test_a_briefing_section_by_a_path_passes_by_a_page_whose_first_step_is_of_another_type(
    sync_db: SyncDb,
) -> None:
    section = {"title": "open", "collection": "loans", "where": BY_PATH}
    cat = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)
    briefing = Tools(cat, Scenarios(briefing_sections=(section,)))
    before = briefing.briefing("2026-11-01")["sections"][0]["count"]
    _mistyped_member(sync_db)

    assert briefing.briefing("2026-11-01")["sections"][0]["count"] == before


def test_a_grouped_briefing_section_by_a_path_passes_by_a_page_whose_first_step_is_of_another_type(
    sync_db: SyncDb,
) -> None:
    section = {"title": "open", "collection": "loans", "group_by": "Status", "where": BY_PATH}
    cat = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)
    briefing = Tools(cat, Scenarios(briefing_sections=(section,)))
    before = briefing.briefing("2026-11-01")["sections"][0]["item_count"]
    _mistyped_member(sync_db)

    assert briefing.briefing("2026-11-01")["sections"][0]["item_count"] == before


# --- a target collection that is gone is not asked about until a link needs it -------


def _members_gone(sync_db: SyncDb) -> None:
    sync_db.fail("members", LATER, "Notion answered 404", http=404)


def test_an_empty_aggregate_by_a_relation_answers_though_its_target_is_gone(
    tools: Tools, sync_db: SyncDb
) -> None:
    _members_gone(sync_db)

    answer = tools.aggregate("loans", "Member", where={"id": {"eq": ELSEWHERE}})

    assert answer["item_count"] == 0 and answer["groups"] == []


def test_an_empty_grouped_briefing_section_answers_though_its_target_is_gone(
    sync_db: SyncDb,
) -> None:
    _members_gone(sync_db)
    section = {"title": "t", "collection": "loans", "group_by": "Member",
               "where": {"id": {"eq": ELSEWHERE}}}
    cat = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)

    got = Tools(cat, Scenarios(briefing_sections=(section,))).briefing("2026-11-01")["sections"][0]

    assert got["item_count"] == 0 and got["groups"] == []
    assert "broken" not in str(got)


# --- a field of a type nobody reads, asked among the fields ----------------------


def _add_sparkle(sync_db: SyncDb) -> None:
    """A column of a type the flattener has no rule for, carried by loan 13."""
    changed = schema("loans")
    changed["properties"]["Sparkle"] = {"id": "tspk", "name": "Sparkle", "type": "sparkle",
                                        "sparkle": {}}
    assert write.store_schema(sync_db.conn, sync_db.sources["loans"], changed, LATER)
    sync_db.put("loans", 13, Name="Glitter", Member=[page_id(1)],
                raw={"tspk": {"id": "tspk", "type": "sparkle", "sparkle": "x"}})


def test_a_field_of_a_type_not_supported_is_left_out_and_said_the_rest_answered(
    tools: Tools, sync_db: SyncDb
) -> None:
    _add_sparkle(sync_db)

    answer = tools.query("loans", where={"Name": "Glitter"}, fields=["Name", "Sparkle"])

    (item,) = answer["items"]
    assert {k: v for k, v in item.items() if k != "version"} == {"id": page_id(13),
                                                                  "Name": "Glitter"}
    assert answer["fields_not_returned"] == {"Sparkle": "type sparkle is not supported"}
    assert "Sparkle: type sparkle is not supported" in answer["degraded"]


def test_fields_all_returned_say_nothing_is_left_out(tools: Tools, sync_db: SyncDb) -> None:
    _add_sparkle(sync_db)

    answer = tools.query("loans", where={"Name": "Glitter"}, fields=["Name"])

    assert "fields_not_returned" not in answer


def test_a_briefing_section_leaves_a_field_of_a_type_not_supported_out_as_query_does(
    tools: Tools, sync_db: SyncDb
) -> None:
    """Notion may change a field's type with no word in the config: the section
    answers the rest, as query does, and is not broken whole."""
    _add_sparkle(sync_db)
    section = {"title": "glitter", "collection": "loans", "where": {"Name": "Glitter"},
               "fields": ["Name", "Sparkle"]}
    cat = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)

    (answered,) = Tools(cat, Scenarios(briefing_sections=(section,))).briefing(
        "2026-11-01")["sections"]

    asked = tools.query("loans", where={"Name": "Glitter"}, fields=["Name", "Sparkle"])
    assert "broken" not in answered
    assert answered["items"] == asked["items"]
    assert answered["fields_not_returned"] == {"Sparkle": "type sparkle is not supported"}
    assert "Sparkle: type sparkle is not supported" in answered["degraded"]


@pytest.mark.parametrize("ask", [{"where": {"Sparkle": "x"}}, {"sort": "Sparkle"},
                                 {"fields": ["Name", "Nmae", "Sparkle"]}])
def test_a_condition_a_sort_or_a_missing_field_beside_it_is_still_refused(
    tools: Tools, sync_db: SyncDb, ask: dict[str, Any]
) -> None:
    _add_sparkle(sync_db)

    with pytest.raises(BadCondition):
        tools.query("loans", **ask)


def test_a_sort_on_a_missing_field_is_refused_as_a_sort(tools: Tools) -> None:
    with pytest.raises(BadCondition) as caught:
        tools.query("loans", sort="deadlinee")

    message = str(caught.value)
    assert message.startswith("sort by 'deadlinee': no such field in the schema")
    assert "condition" not in message and "where" not in message


def test_a_missing_field_asked_back_is_refused_as_fields(tools: Tools) -> None:
    with pytest.raises(BadCondition) as caught:
        tools.query("loans", fields=["Name", "Nmae"])

    message = str(caught.value)
    assert message.startswith("fields: 'Nmae': no such field in the schema")
    assert "condition" not in message
