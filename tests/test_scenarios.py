"""briefing and project_dossier over the sync database.

Every id and value here is invented.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest
from conftest import SCENARIOS
from db_fixtures import NOW_DT, SyncDb, page_id, schema, settings_for

from trove import answers
from trove.catalog import Catalog
from trove.config import Scenarios
from trove.errors import AmbiguousProject, UnknownProject
from trove.scenarios import briefing, load_scenarios, project_dossier
from trove.selection import aggregated
from trove.sync import write

LATER = "2026-10-18T08:05:00.000Z"


@pytest.fixture
def scenarios(tmp_path: Path) -> Scenarios:
    path = tmp_path / "scenarios.toml"
    path.write_text(SCENARIOS)
    return load_scenarios(path)


def test_a_briefing_is_assembled_from_the_sections_the_config_declares(
    cat: Catalog, scenarios: Scenarios
) -> None:
    report = briefing(cat.answer(), scenarios, today="2026-11-01")

    assert [s["title"] for s in report["sections"]] == ["due back", "loans per member"]


def test_a_grouped_section_counts_only_the_state_it_asked_for(
    cat: Catalog, scenarios: Scenarios
) -> None:
    grouped = briefing(cat.answer(), scenarios, today="2026-11-01")["sections"][1]

    assert grouped["groups"] == [{"key": "Greta", "value": 1}]


def test_today_is_substituted_into_a_date_condition(cat: Catalog, scenarios: Scenarios) -> None:
    before = briefing(cat.answer(), scenarios, today="2026-10-15")["sections"][0]
    after = briefing(cat.answer(), scenarios, today="2026-11-01")["sections"][0]

    assert before["count"] == 0
    assert after["count"] == 1
    assert after["items"][0]["Name"] == "Drill"


def test_a_briefing_section_says_what_its_collection_covers(
    cat: Catalog, scenarios: Scenarios
) -> None:
    report = briefing(cat.answer(), scenarios, today="2026-11-01")

    assert all(section["coverage"] == "full" for section in report["sections"])
    assert all(section["degraded"] == [] for section in report["sections"])


def test_a_section_that_cannot_be_answered_says_why_and_the_rest_answer(
    cat: Catalog, scenarios: Scenarios, sync_db: SyncDb
) -> None:
    renamed = schema("loans")
    renamed["properties"]["Return by"] = {**renamed["properties"].pop("Due"), "name": "Return by"}
    write.store_schema(sync_db.conn, sync_db.sources["loans"], renamed, LATER)

    overdue, grouped = briefing(cat.answer(), scenarios, today="2026-11-01")["sections"]

    assert "renamed: Due → Return by" in overdue["broken"]
    assert "items" not in overdue
    assert grouped["groups"] == [{"key": "Greta", "value": 1}]


def test_a_dossier_is_built_from_what_points_at_the_project(
    cat: Catalog, scenarios: Scenarios
) -> None:
    dossier = project_dossier(cat.answer(), scenarios, "Greta")

    assert dossier["project"]["Name"] == "Greta"
    assert dossier["related"]["loans"]["active"] == 1
    assert dossier["related"]["loans"]["closed"] == 1
    assert dossier["related"]["notices"]["count"] == 1
    assert dossier["built_from"] == "reverse index"


def test_a_dossier_counts_what_points_back_not_the_projects_own_field(
    cat: Catalog, scenarios: Scenarios, sync_db: SyncDb
) -> None:
    sync_db.put("loans", 13, Name="Water", Status="Done", Member=[page_id(1)])

    dossier = project_dossier(cat.answer(), scenarios, "Greta")

    # The member's own Loans still names two; three point back at it.
    assert len(dossier["project"]["Loans"]) == 2
    assert dossier["related"]["loans"]["count"] == 3


def test_a_project_can_be_named_by_id(cat: Catalog, scenarios: Scenarios) -> None:
    assert project_dossier(cat.answer(), scenarios, page_id(1))["project"]["Name"] == "Greta"


def test_a_project_is_found_by_the_title_of_its_schema(
    cat: Catalog, scenarios: Scenarios, sync_db: SyncDb
) -> None:
    renamed = schema("members")
    renamed["properties"]["Label"] = {**renamed["properties"].pop("Name"), "name": "Label"}
    write.store_schema(sync_db.conn, sync_db.sources["members"], renamed, LATER)

    dossier = project_dossier(cat.answer(), scenarios, "Greta")

    assert dossier["project"]["Label"] == "Greta"


def test_an_unknown_project_is_named_as_such(cat: Catalog, scenarios: Scenarios) -> None:
    with pytest.raises(UnknownProject) as raised:
        project_dossier(cat.answer(), scenarios, "Orchard")

    assert "Orchard" in str(raised.value)


def test_two_projects_of_the_same_name_are_a_refusal_not_a_coin_toss(
    cat: Catalog, scenarios: Scenarios, sync_db: SyncDb
) -> None:
    sync_db.put("members", 3, Name="Greta", Status="Active")

    with pytest.raises(AmbiguousProject) as raised:
        project_dossier(cat.answer(), scenarios, "Greta")

    assert page_id(1) in str(raised.value)
    assert page_id(3) in str(raised.value)


def test_a_dossier_flags_the_truncated_fields_of_the_record_it_hands_back(
    cat: Catalog, scenarios: Scenarios, sync_db: SyncDb
) -> None:
    sync_db.put("members", 1, Name="Greta", Status="Active",
                Loans=[page_id(11), page_id(12)], incomplete={"p009": {"known": 2}})

    dossier = project_dossier(cat.answer(), scenarios, "Greta")

    assert dossier["truncated"] == {"fields": ["Loans"], "limit": 25}


def test_a_dossier_returns_the_items_and_not_only_how_many(
    cat: Catalog, scenarios: Scenarios
) -> None:
    loans = project_dossier(cat.answer(), scenarios, "Greta")["related"]["loans"]

    assert [item["Name"] for item in loans["items"]] == ["Drill"]
    assert loans["items"][0]["version"]
    assert loans["returned"] == 1


def test_a_dossier_lists_the_live_work_and_counts_the_rest(
    cat: Catalog, scenarios: Scenarios, sync_db: SyncDb
) -> None:
    for n in (13, 14):
        sync_db.put("loans", n, Name=f"Clear {n}", Status="Done", Member=[page_id(2)])

    loans = project_dossier(cat.answer(), scenarios, "Amos")["related"]["loans"]

    assert loans["listed"] == "active"
    assert loans["items"] == []
    assert (loans["active"], loans["closed"], loans["count"]) == (0, 2, 2)


def test_how_much_a_dossier_lists_is_declared_in_the_config(
    cat: Catalog, sync_db: SyncDb, tmp_path: Path
) -> None:
    sync_db.put("loans", 13, Name="Weed", Status="Open", Member=[page_id(1)])
    path = tmp_path / "narrow.toml"
    path.write_text('[dossier]\nlimit = 1\nprojects_collection = "members"\n')

    loans = project_dossier(cat.answer(), load_scenarios(path), "Greta")["related"]["loans"]

    assert (loans["active"], loans["returned"]) == (2, 1)


def test_each_collection_in_a_dossier_says_whether_it_arrived_truncated(
    cat: Catalog, scenarios: Scenarios, sync_db: SyncDb
) -> None:
    sync_db.put("loans", 13, Name="Weed", Status="Open", Member=[page_id(1)],
                incomplete={"p003": {"known": 1}})

    related = project_dossier(cat.answer(), scenarios, "Greta")["related"]

    assert related["loans"]["truncated"] == {"fields": ["Member"], "limit": 25}
    assert related["notices"]["truncated"] is None


@pytest.mark.parametrize(
    ("asked", "said"),
    [
        ('fields = ["Name", "Nmae"]', "fields: 'Nmae': "),
        ('sort = "deadlinee"', "sort by 'deadlinee': "),
    ],
)
def test_a_section_naming_a_field_the_schema_does_not_have_says_so_and_the_rest_answer(
    cat: Catalog, tmp_path: Path, asked: str, said: str
) -> None:
    path = tmp_path / "scenarios.toml"
    path.write_text(
        SCENARIOS.replace('fields = ["Name", "Due"]\nsort = "Due"', asked).replace(
            'where = { Due = { before = "$today" } }', ""
        )
    )

    typo, grouped = briefing(cat.answer(), load_scenarios(path), today="2026-11-01")["sections"]

    assert typo["broken"].startswith(f"{said}no such field in the schema")
    assert "Name" in typo["broken"] and "Due" in typo["broken"]
    assert "items" not in typo
    assert grouped["groups"] == [{"key": "Greta", "value": 1}]


def test_a_section_showing_a_retyped_window_field_is_degraded_not_broken(
    cat: Catalog, sync_db: SyncDb, tmp_path: Path
) -> None:
    changed = schema("checkins")
    pid = changed["properties"]["Start"]["id"]
    changed["properties"]["Start"] = {"id": pid, "name": "Start", "type": "rich_text", "rich_text": {}}
    assert write.store_schema(sync_db.conn, sync_db.sources["checkins"], changed, LATER)
    path = tmp_path / "scenarios.toml"
    path.write_text(
        SCENARIOS
        + '\n[[briefing.sections]]\ntitle = "checkins"\ncollection = "checkins"\n'
        + 'fields = ["Visit", "Start"]\nsort = "Start"\n'
        + '\n[[briefing.sections]]\ntitle = "checkins since"\ncollection = "checkins"\n'
        + 'where = { Start = { after = "2026-10-01" } }\n'
    )

    *_, shown, since = briefing(cat.answer(), load_scenarios(path), today="2026-11-01")["sections"]

    assert "broken" not in shown
    assert "window: type changed" in shown["degraded"]
    assert "Start" in since["broken"] and "window" in since["broken"]


def _with_relations(sync: SyncDb, added: dict[str, dict[str, tuple[str, str]]]) -> Catalog:
    """A catalog over `sync` where each collection of `added` has more relations
    into `members` (the projects), property name -> (property id, target)."""
    settings = settings_for(sync.path)
    srcs = []
    for source in settings.sources:
        extra = added.get(source.name, {})
        srcs.append(
            dataclasses.replace(
                source, relations={**source.relations, **{p: t for p, t in extra.values()}}
            )
        )
        if extra:
            props = {name: (pid, "relation") for name, (pid, _) in extra.items()}
            write.store_schema(sync.conn, sync.sources[source.name], schema(source.name, props), LATER)
    return Catalog(dataclasses.replace(settings, sources=tuple(srcs)), now=lambda: NOW_DT)


def _pointing(p: str, *members: int) -> dict[str, Any]:
    return {
        p: {
            "id": p, "type": "relation", "relation": [{"id": page_id(n)} for n in members],
            "has_more": False,
        }
    }


def test_a_dossier_with_one_relation_into_the_projects_names_it_in_fields(
    cat: Catalog, scenarios: Scenarios
) -> None:
    notices = project_dossier(cat.answer(), scenarios, "Greta")["related"]["notices"]

    assert (notices["field"], notices["fields"]) == ("Member", ["Member"])


def test_a_dossier_counts_a_page_that_points_through_any_of_the_relations_once(
    sync_db: SyncDb, scenarios: Scenarios
) -> None:
    cosigned = _with_relations(sync_db, {"notices": {"Cosigner": ("p020", "members")}})
    sync_db.put("notices", 22, Title="Both", Member=[page_id(1)], raw=_pointing("p020", 1))
    sync_db.put("notices", 23, Title="Second only", raw=_pointing("p020", 1))
    sync_db.put("notices", 24, Title="Other member", raw=_pointing("p020", 2))

    notices = project_dossier(cosigned.answer(), scenarios, "Greta")["related"]["notices"]

    assert notices["fields"] == ["Member", "Cosigner"]
    assert notices["count"] == 3
    assert sorted(i["Title"] for i in notices["items"]) == ["Both", "Schedule", "Second only"]


def test_a_dossier_names_the_cut_field_of_any_relation_into_the_projects(
    sync_db: SyncDb, scenarios: Scenarios
) -> None:
    cosigned = _with_relations(sync_db, {"notices": {"Cosigner": ("p020", "members")}})
    sync_db.put("notices", 22, Title="Cut", incomplete={"p020": {"known": 1}})

    notices = project_dossier(cosigned.answer(), scenarios, "Greta")["related"]["notices"]

    assert notices["truncated"] == {"fields": ["Cosigner"], "limit": 25}


def test_a_dossier_lists_what_points_at_a_project_from_the_projects_own_collection(
    sync_db: SyncDb, scenarios: Scenarios
) -> None:
    parents = _with_relations(sync_db, {"members": {"Parent": ("p021", "members")}})
    sync_db.put("members", 1, Name="Greta", Status="Active", Loans=[page_id(11), page_id(12)])
    sync_db.put("members", 3, Name="Sub", Status="Active", raw=_pointing("p021", 1))

    members = project_dossier(parents.answer(), scenarios, "Greta")["related"]["members"]

    assert members["fields"] == ["Parent"]
    assert [i["Name"] for i in members["items"]] == ["Sub"]


def test_a_dossier_has_no_entry_for_the_projects_collection_without_a_relation_to_itself(
    cat: Catalog, scenarios: Scenarios
) -> None:
    assert "members" not in project_dossier(cat.answer(), scenarios, "Greta")["related"]


def test_a_project_that_points_at_itself_is_not_among_what_points_at_it(
    sync_db: SyncDb, scenarios: Scenarios
) -> None:
    parents = _with_relations(sync_db, {"members": {"Parent": ("p021", "members")}})
    sync_db.put("members", 1, Name="Greta", Status="Active", Loans=[page_id(11), page_id(12)],
                raw=_pointing("p021", 1))
    sync_db.put("members", 3, Name="Sub", Status="Active", raw=_pointing("p021", 1))

    members = project_dossier(parents.answer(), scenarios, "Greta")["related"]["members"]

    assert [i["Name"] for i in members["items"]] == ["Sub"]
    assert members["count"] == 1


def test_a_cut_relation_of_the_project_itself_is_not_a_hint_that_something_is_missing(
    sync_db: SyncDb, scenarios: Scenarios
) -> None:
    parents = _with_relations(sync_db, {"members": {"Parent": ("p021", "members")}})
    sync_db.put("members", 1, Name="Greta", Status="Active", Loans=[page_id(11), page_id(12)],
                raw=_pointing("p021", 1), incomplete={"p021": {"known": 1}})

    members = project_dossier(parents.answer(), scenarios, "Greta")["related"]["members"]

    assert members["truncated"] is None


def _sections(cat: Catalog, tmp_path: Path, *bodies: str) -> list[dict[str, Any]]:
    path = tmp_path / "sections.toml"
    path.write_text("".join(
        f'[[briefing.sections]]\ntitle = "s{n}"\ncollection = "loans"\n{body}\n'
        for n, body in enumerate(bodies)
    ))
    return briefing(cat.answer(), load_scenarios(path), today="2026-11-01")["sections"]


def test_a_sections_order_and_offset_reach_its_items(cat: Catalog, tmp_path: Path) -> None:
    up, down, later = _sections(
        cat, tmp_path, 'sort = "Name"', 'sort = "Name"\norder = "desc"',
        'sort = "Name"\noffset = 1',
    )

    names = [item["Name"] for item in up["items"]]
    assert len(set(names)) > 1
    assert [item["Name"] for item in down["items"]] == names[::-1]
    assert [item["Name"] for item in later["items"]] == names[1:]
    assert later["count"] == up["count"]


def test_a_sections_metric_value_field_and_include_empty_reach_its_groups(
    cat: Catalog, tmp_path: Path
) -> None:
    counted, latest, empty = _sections(
        cat, tmp_path, 'group_by = "Member"',
        'group_by = "Member"\nmetric = "sum"\nvalue_field = "Fee"',
        'group_by = "Due"\ninclude_empty = true',
    )
    answered = cat.answer()
    asked = aggregated(answered, "loans", {}, "Member", calendar=answered.calendar(),
                       metric="sum", value_field="Fee")

    assert latest["groups"] == asked.result.groups != counted["groups"]
    assert None in [group["key"] for group in empty["groups"]]


@pytest.mark.parametrize("body, named", [
    ('metric = "max"', "metric"),
    ('value_field = "Due"', "value_field"),
    ("include_empty = true", "include_empty"),
    ('group_by = "Member"\norder = "desc"', "order"),
    ('group_by = "Member"\noffset = 1', "offset"),
    ('group_by = "Member"\nlimit = 5', "limit"),
    ('group_by = "Member"\nsort = "Name"', "sort"),
    ('group_by = "Member"\nfields = ["Name"]', "fields"),
    ('group_by = "Member"\nmetric = "median of all"', "median of all"),
    ('sort = "Name"\norder = "down"', "down"),
])
def test_a_section_argument_that_cannot_be_answered_breaks_that_section_alone(
    cat: Catalog, tmp_path: Path, body: str, named: str
) -> None:
    broken, fine = _sections(cat, tmp_path, body, "")

    assert named in broken["broken"]
    assert "broken" not in fine


def test_a_section_stops_at_the_characters_an_answer_of_query_holds(
    cat: Catalog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole, *_ = _sections(cat, tmp_path, 'sort = "Name"')
    assert whole["count"] == whole["returned"] == len(whole["items"]) > 1
    assert not {"cut", "next_offset"} & set(whole)

    # Room for the first item alone.
    monkeypatch.setattr(answers, "ANSWER_CHARS_MAX", len(answers.as_json(whole["items"][0])) + 2)
    first, rest, second = _sections(
        cat, tmp_path, 'sort = "Name"', 'sort = "Name"\noffset = 1\nlimit = 1', 'sort = "Name"')

    assert first["items"] == whole["items"][:1] == second["items"]
    assert (first["count"], first["returned"]) == (whole["count"], 1)
    assert (first["cut"], first["next_offset"]) == ("chars", 1)
    # Cut by its own limit alone: nothing is said, as query says nothing.
    assert rest["items"] == whole["items"][1:2]
    assert not {"cut", "next_offset"} & set(rest)


def test_a_cut_section_with_an_offset_says_the_offset_to_go_on_with_from_the_start(
    cat: Catalog, sync_db: SyncDb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`next_offset` counts from the first item that matched, not from the section's own."""
    for n in (13, 14):
        sync_db.put("loans", n, Name=f"Water {n}", Status="Open")
    whole, *_ = _sections(cat, tmp_path, 'sort = "Name"')
    monkeypatch.setattr(answers, "ANSWER_CHARS_MAX", 2)

    first, *_ = _sections(cat, tmp_path, 'sort = "Name"\noffset = 1')
    assert first["items"] == whole["items"][1:2]
    assert (first["cut"], first["next_offset"], first["count"]) == ("chars", 2, 4)

    then, *_ = _sections(cat, tmp_path, f'sort = "Name"\noffset = {first["next_offset"]}')
    assert then["items"] == whole["items"][2:3]
