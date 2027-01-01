"""A role trove.toml does not declare is read from the Notion schema: the answers of a
database with no roles declared are those of one that declares what the schema says."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import (
    BORROWER,
    KEEPER,
    NOW,
    NOW_DT,
    TOOL,
    SyncDb,
    build,
    ds_id,
    page_id,
    put_in_place,
    schema,
    settings_for,
    settings_toml,
    shown_pages,
    with_borrowers,
    with_loan_checkins,
)

from trove.answers import query
from trove.catalog import Catalog
from trove.errors import BadCondition, CollectionUnavailable, UnknownCollection
from trove.schema_map import SchemaMap, resolve, rollup_targets
from trove.server import Tools
from trove.settings import Settings, bare, load_settings
from trove.sync import write

A_DAY = {"start": "2026-10-09", "end": None, "time_zone": None}
RANGES = ("before", "after", "on_or_before", "on_or_after")


@pytest.fixture
def dated(sync_db: SyncDb) -> SyncDb:
    """Loans with a date before today, one after it with a time, and one without."""
    sync_db.put("loans", 14, Name="Overdue", Status="Open", Member=[page_id(1)],
                Due="2026-10-01", Fee=5)
    sync_db.put("loans", 15, Name="Lost", Status="Open", Member=[page_id(1)],
                Due="2027-01-01T23:30:00-05:00", Fee=5)
    sync_db.succeed_all()
    return sync_db


def without_dates(settings: Settings) -> Settings:
    """The settings with every date left for the schema to say."""
    return replace(settings, sources=tuple(
        replace(source, date_fields={}) for source in settings.sources))


def undeclared(settings: Settings) -> Settings:
    """The settings with every date and relation left for the schema to say."""
    return replace(settings, sources=tuple(
        replace(source, date_fields={}, relations={}) for source in settings.sources))


def tools_of(settings: Settings) -> Tools:
    return Tools(Catalog(settings, now=lambda: NOW_DT))


def outcome(call: Callable[[], Any]) -> Any:
    """The answer, or the words of the refusal."""
    try:
        return call()
    except BadCondition as exc:
        return f"refused: {exc}"


def names(answer: dict[str, Any], title: str = "Name") -> list[str]:
    return [item[title] for item in answer["items"]]


def loans_with(sync: SyncDb, name: str, kind: str, value: Any) -> None:
    """loans given a property `name` of type `kind`; loan 11 holds `value` in it."""
    write.store_schema(
        sync.conn, sync.sources["loans"], schema("loans", {name: ("p201", kind)}), NOW)
    sync.put("loans", 11, Name="Drill", Status="Open", Member=[page_id(1)], Due="2026-10-20",
             raw={"p201": {"id": "p201", "type": kind, kind: value}})


DATE_QUESTIONS: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = [
    ("query", ("loans", {"Due": {"before": "today"}}), {}),
    ("query", ("loans", {"Due": {"on_or_after": "2026-01-01"}}), {}),
    ("query", ("loans", {"Due": "2026-10-20"}), {}),
    ("query", ("loans", {"Due": {"not": "2026-10-20"}}), {}),
    ("query", ("loans", {"Due": {"contains": "2026"}}), {}),
    ("query", ("loans", {"Due": None}), {}),
    ("query", ("loans", {"Due": {"exists": True}}), {}),
    ("query", ("loans", {"created_time": {"before": "2027-01-01"}}), {}),
    ("query", ("loans", {"created_time": {"contains": "2026-10"}}), {}),
    ("query", ("loans",), {"sort": "Due"}),
    ("query", ("loans",), {"sort": "Due", "order": "desc"}),
    ("aggregate", ("loans", "Due"), {}),
    ("aggregate", ("loans", "Due"), {"bucket": "month"}),
    ("aggregate", ("loans", "created_time"), {"bucket": "month"}),
    ("query", ("checkins", {"Loan.Due": {"before": "today"}}), {}),
    ("query", ("checkins", {"Loan.Due": {"exists": True}}), {}),
    ("aggregate", ("checkins", "Loan.Due"), {"bucket": "month"}),
]


@pytest.mark.parametrize(("tool", "args", "kwargs"), DATE_QUESTIONS, ids=str)
def test_a_date_the_schema_says_answers_as_a_declared_one(
    dated: SyncDb, tool: str, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> None:
    declared = settings_for(dated.path)

    said = outcome(lambda: getattr(tools_of(declared), tool)(*args, **kwargs))
    read = outcome(lambda: getattr(tools_of(without_dates(declared)), tool)(*args, **kwargs))

    assert read == said


def test_a_range_on_an_undeclared_date_selects_by_date(dated: SyncDb) -> None:
    tools = tools_of(without_dates(settings_for(dated.path)))

    late = tools.query("loans", {"Due": {"before": "today"}})
    assert names(late) == ["Overdue"]
    assert late["degraded"] == []
    assert names(tools.query("loans", {"last_edited_time": {"after": "2026-10-16"}},
                             sort="Name")) == ["Bench saw", "Drill", "Lost", "Overdue"]


def test_the_edit_time_of_a_page_is_cut_by_a_bucket(dated: SyncDb) -> None:
    answer = tools_of(settings_for(dated.path)).aggregate(
        "loans", "last_edited_time", bucket="day")

    assert answer["groups"] == [{"key": "2026-10-17", "value": 4}]


@pytest.mark.parametrize("kind", ["created_time", "last_edited_time"])
def test_a_property_that_holds_a_time_as_text_is_a_date(dated: SyncDb, kind: str) -> None:
    loans_with(dated, "Entered", kind, "2026-10-05T22:30:00.000Z")
    tools = tools_of(settings_for(dated.path))

    assert names(tools.query("loans", {"Entered": {"before": "2026-10-06"}})) == ["Drill"]
    assert tools.aggregate("loans", "Entered", bucket="month")["groups"] == [
        {"key": "2026-10", "value": 1}]


def test_a_declared_date_stays_as_declared_and_the_others_are_read_from_the_schema(
    dated: SyncDb,
) -> None:
    loans_with(dated, "Returned", "date", A_DAY)
    span = {"start": "2026-10-10", "end": "2026-11-30", "time_zone": None}
    dated.put("loans", 12, Name="Bench saw", Status="Open",
              raw={"p004": {"id": "p004", "type": "date", "date": span}})
    base = settings_for(dated.path)
    tools = tools_of(replace(base, sources=tuple(
        replace(source, date_fields={"p004": "end"}) if source.name == "loans" else source
        for source in base.sources)))

    # By its end, which only Bench saw has; its start is before the bound.
    assert names(tools.query("loans", {"Due": {"after": "2026-11-01"}})) == ["Bench saw"]
    assert names(tools.query("loans", {"Returned": {"before": "2026-10-10"}})) == ["Drill"]


def test_a_date_property_shadowed_by_the_page_leaves_the_pages_own_time_a_date(
    dated: SyncDb,
) -> None:
    loans_with(dated, "created_time", "date", {**A_DAY, "start": "2020-01-01"})
    tools = tools_of(without_dates(settings_for(dated.path)))

    assert tools.query("loans", {"created_time": {"on_or_after": "2026-10-01"}})["count"] == 4


@pytest.mark.parametrize("kind", ["date", "relation"])
@pytest.mark.parametrize("key", ["id", "url", "version", "archived"])
def test_a_property_named_as_a_key_of_the_page_gives_the_key_no_role(
    dated: SyncDb, kind: str, key: str
) -> None:
    raw = schema("loans")
    raw["properties"][key] = {**raw["properties"]["Due" if kind == "date" else "Member"],
                              "id": "p203", "name": key}
    write.store_schema(dated.conn, dated.sources["loans"], raw, NOW)
    tools = tools_of(undeclared(settings_for(dated.path)))
    drill = next(item for item in tools.query("loans")["items"] if item["Name"] == "Drill")

    assert "Drill" in names(tools.query("loans", {key: drill[key]}))
    assert tools.query("checkins", {f"Loan.{key}": {"in": [drill[key]]}})["count"] == 1
    grouped = tools.aggregate("loans", key)
    assert drill[key] in [group["key"] for group in grouped["groups"]]
    assert (grouped["without_value"], grouped["unresolved"]) == (0, 0)


# A path that ends in a date.


@pytest.mark.parametrize("test", [{"before": "today"}, {"contains": "2026"}, {"exists": True},
                                  None], ids=str)
def test_a_path_to_a_date_with_a_start_takes_no_condition(dated: SyncDb, test: Any) -> None:
    declared = settings_for(dated.path)

    for settings in (declared, without_dates(declared)):
        with pytest.raises(BadCondition, match="a date reached through a path is grouped"):
            tools_of(settings).query("checkins", {"Loan.Due": test})


def test_a_path_to_the_time_a_page_was_made_refuses_a_range(dated: SyncDb) -> None:
    tools = tools_of(settings_for(dated.path))

    for operator in RANGES:
        with pytest.raises(BadCondition, match=f"{operator} does not select by a date reached through a path"):
            tools.query("loans", {"Member.created_time": {operator: "2027-01-01"}})
    with pytest.raises(BadCondition, match="before does not select by a date reached through"):
        tools.query("loans", {"any_of": [
            {"Name": "Drill"}, {"Member.created_time": {"before": "2027-01-01"}}]})


def test_a_path_to_the_time_a_page_was_made_is_read_as_the_text_it_is(dated: SyncDb) -> None:
    dated.put("checkins", 41, Visit="Drill back", Start="2026-10-17", Loan=[page_id(11)])
    base = settings_for(dated.path)
    made = "2026-10-01T09:00:00.000Z"

    # loans declares its created_time.
    for settings in (base, without_dates(base)):
        tools = tools_of(settings)
        for test in ({"contains": "2026-10"}, {"eq": made}, {"in": [made]}, made):
            assert tools.query("checkins", {"Loan.created_time": test})["count"] == 1
        assert tools.query("checkins", {"Loan.created_time": {"contains": "2025"}})["count"] == 0


def test_a_path_to_an_undeclared_date_is_grouped_by_a_bucket(dated: SyncDb) -> None:
    tools = tools_of(without_dates(settings_for(dated.path)))

    for path in ("Loan.Due", "Loan.created_time"):
        assert tools.aggregate("checkins", path, bucket="month")["groups"] == [
            {"key": "2026-10", "value": 1}]


# A range on a field whose type is never a date.


@pytest.mark.parametrize(("kind", "value"), [
    ("status", None), ("status", {"name": "2026-10-01"}), ("number", 5), ("number", None),
    ("checkbox", True), ("url", None), ("email", None), ("phone_number", None),
    ("multi_select", []), ("people", []),
    ("rollup", {"type": "number", "number": None, "function": "sum"}),
    ("rollup", {"type": "number", "number": 5, "function": "sum"}),
    ("rollup", {"type": "array", "array": [], "function": "show_original"}),
], ids=str)
def test_a_range_on_a_type_that_is_never_a_date_is_refused_whatever_the_pages_hold(
    dated: SyncDb, kind: str, value: Any
) -> None:
    loans_with(dated, "Entered", kind, value)
    tools = tools_of(settings_for(dated.path))

    for operator in RANGES:
        with pytest.raises(BadCondition, match=f"Entered.*{kind}.*{operator}"):
            tools.query("loans", {"Entered": {operator: "2026-10-10"}})
    with pytest.raises(BadCondition, match="Entered"):
        tools.aggregate("loans", "Fee", where={"any_of": [
            {"Fee": 5}, {"Entered": {"before": "2026-10-10"}}]})


def test_a_range_on_the_title_or_a_key_of_the_page_that_is_no_date_is_refused(
    dated: SyncDb,
) -> None:
    tools = tools_of(settings_for(dated.path))

    for field in ("Name", "Status", "url", "id", "version", "archived"):
        with pytest.raises(BadCondition, match=f"{field}.*before"):
            tools.query("loans", {field: {"before": "2026-10-10"}})


def of_text(kind: str, text: str) -> Any:
    """The value of a property of type `kind` that holds `text`."""
    if kind == "select":
        return {"name": text} if text else None
    if kind == "formula":
        return {"type": "string", "string": text or None}
    return [{"plain_text": text}] if text else []


BY_VALUE = ("rich_text", "select", "formula")


def test_a_range_on_titles_that_are_dates_selects_by_them(dated: SyncDb) -> None:
    """A title such as `2026-10-01` names a day; one that is no date is in no range."""
    dated.put("loans", 11, Name="2026-10-01", Status="Open")
    dated.put("loans", 12, Name="2026-10-21", Status="Open")
    tools = tools_of(settings_for(dated.path))

    assert names(tools.query("loans", {"Name": {"before": "2026-10-10"}})) == ["2026-10-01"]
    assert names(tools.query("loans", {"Name": {"on_or_after": "2026-10-10"}})) == ["2026-10-21"]


@pytest.mark.parametrize("kind", BY_VALUE)
def test_a_range_on_a_text_selects_by_the_dates_it_holds(dated: SyncDb, kind: str) -> None:
    loans_with(dated, "Entered", kind, of_text(kind, "soon"))
    dated.put("loans", 12, Name="Bench saw", Status="Open",
              raw={"p201": {"id": "p201", "type": kind, kind: of_text(kind, "2026-10-01")}})
    tools = tools_of(settings_for(dated.path))

    assert names(tools.query("loans", {"Entered": {"before": "2026-10-05"}})) == ["Bench saw"]
    assert tools.query("loans", {"Entered": {"after": "2026-10-05"}})["count"] == 0


@pytest.mark.parametrize("kind", BY_VALUE)
def test_a_range_on_a_text_no_page_has_a_value_in_finds_none(dated: SyncDb, kind: str) -> None:
    loans_with(dated, "Entered", kind, of_text(kind, ""))
    tools = tools_of(settings_for(dated.path))

    assert tools.query("loans", {"Entered": {"before": "2026-10-05"}})["count"] == 0


@pytest.mark.parametrize("kind", BY_VALUE)
def test_a_range_on_a_text_that_holds_no_date_is_refused_and_says_what_works(
    dated: SyncDb, kind: str
) -> None:
    """The refusal names the dates of the collection and a condition that finds a month."""
    loans_with(dated, "Entered", kind, of_text(kind, "since 2026-10-01"))
    tools = tools_of(settings_for(dated.path))

    for operator in RANGES:
        with pytest.raises(BadCondition, match=f"Entered.*{operator}") as refused:
            tools.query("loans", {"Entered": {operator: "2026-10-05"}})
        assert "Due" in str(refused.value) and '{"contains": "2026-10"}' in str(refused.value)
    assert names(tools.query("loans", {"Entered": {"contains": "2026-10"}})) == ["Drill"]


def test_a_text_is_judged_by_every_page_not_by_those_the_rest_of_the_condition_selects(dated: SyncDb) -> None:
    """The same range is not refused beside one status and answered beside another."""
    loans_with(dated, "Entered", "rich_text", of_text("rich_text", "2026-10-01"))
    dated.put("loans", 12, Name="Bench saw", Status="Done",
              raw={"p201": {"id": "p201", "type": "rich_text",
                            "rich_text": of_text("rich_text", "soon")}})
    tools = tools_of(settings_for(dated.path))

    late = {"Entered": {"before": "2026-10-05"}}
    assert tools.query("loans", {**late, "Status": "Open"})["count"] == 1
    assert tools.query("loans", {**late, "Status": "Done"})["count"] == 0


def test_a_range_on_a_formula_that_gives_a_number_is_refused(dated: SyncDb) -> None:
    loans_with(dated, "Computed", "formula", {"type": "number", "number": 5})

    with pytest.raises(BadCondition, match="Computed.*before") as refused:
        tools_of(settings_for(dated.path)).query("loans", {"Computed": {"before": "2026-10-05"}})
    assert "contains" not in str(refused.value)


@pytest.mark.parametrize("kind", ["rich_text", "number", "checkbox"])
def test_a_property_named_as_a_time_of_the_page_does_not_say_what_the_time_is(
    dated: SyncDb, kind: str
) -> None:
    value = {"rich_text": of_text("rich_text", "soon"), "number": 5, "checkbox": True}[kind]
    loans_with(dated, "created_time", kind, value)
    tools = tools_of(settings_for(dated.path))

    assert tools.query("loans", {"created_time": {"after": "2026-01-01"}})["count"] == 4


@pytest.mark.parametrize("key", ["url", "version"])
def test_a_date_property_named_as_a_key_of_the_page_does_not_make_the_key_a_date(
    dated: SyncDb, key: str
) -> None:
    loans_with(dated, key, "date", A_DAY)

    with pytest.raises(BadCondition, match=f"{key} is no date.*before"):
        tools_of(settings_for(dated.path)).query("loans", {key: {"before": "2026-10-10"}})


# A range on a field that is no date and holds an object or a list.


@pytest.mark.parametrize(("kind", "value"), [
    ("formula", {"type": "date", "date": A_DAY}),
    ("rollup", {"type": "date", "date": A_DAY, "function": "latest_date"}),
    ("rollup", {"type": "array", "array": [{"type": "date", "date": A_DAY}],
                "function": "show_original"}),
], ids=["formula", "rollup of one date", "rollup of dates"])
def test_a_range_on_a_date_no_property_holds_is_refused(
    dated: SyncDb, kind: str, value: dict[str, Any]
) -> None:
    loans_with(dated, "Computed", kind, value)
    tools = tools_of(settings_for(dated.path))

    for operator in RANGES:
        with pytest.raises(
            BadCondition, match=f"Computed.*{operator}.*compare the date property it is made from"
        ):
            tools.query("loans", {"Computed": {operator: "2026-10-10"}})
    with pytest.raises(BadCondition, match="Computed"):
        tools.aggregate("loans", "Fee", where={"any_of": [
            {"Fee": 5}, {"Computed": {"before": "2026-10-10"}}]})
    with pytest.raises(BadCondition, match="Loan.Computed"):
        tools.query("checkins", {"Loan.Computed": {"before": "2026-10-10"}})
    assert names(tools.query("loans", {"Computed": {"exists": True}})) == ["Drill"]


def test_a_range_on_a_field_of_mixed_values_says_some_pages_cannot_be_compared(
    dated: SyncDb,
) -> None:
    loans_with(dated, "Computed", "formula", {"type": "date", "date": A_DAY})
    dated.put("loans", 12, Name="Bench saw", raw={"p201": {
        "id": "p201", "type": "formula",
        "formula": {"type": "string", "string": "2026-10-01"}}})

    with pytest.raises(BadCondition, match="on some pages.*before cannot compare") as refused:
        tools_of(settings_for(dated.path)).query("loans", {"Computed": {"before": "2026-10-05"}})
    assert "nothing" not in str(refused.value)


def test_a_range_on_a_relation_is_refused(dated: SyncDb) -> None:
    with pytest.raises(BadCondition, match="Member.*before"):
        tools_of(settings_for(dated.path)).query("loans", {"Member": {"before": "today"}})


def test_grouping_by_a_computed_date_says_it_is_no_date_property(dated: SyncDb) -> None:
    loans_with(dated, "Computed", "formula", {"type": "date", "date": A_DAY})
    tools = tools_of(settings_for(dated.path))

    with pytest.raises(BadCondition, match="Computed.*not a date property") as grouped:
        tools.aggregate("loans", "Computed")
    with pytest.raises(BadCondition, match="Computed is not a date") as cut:
        tools.aggregate("loans", "Computed", bucket="month")
    assert "trove.toml" not in str(grouped.value) + str(cut.value)


def test_the_items_of_a_query_do_not_depend_on_the_roles(dated: SyncDb) -> None:
    declared = settings_for(dated.path)

    for name in ("loans", "members", "notices", "checkins", "pages"):
        said, read = (
            json.dumps(query(Catalog(settings, now=lambda: NOW_DT), name)["items"])
            for settings in (declared, undeclared(declared)))
        assert read == said


# --- relations -----------------------------------------------------------------------

UNKNOWN = page_id(999)
RELATION_QUESTIONS: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = [
    ("query", ("loans", {"Member": "Greta"}), {}),
    ("query", ("loans", {"Member": {"contains": "gre"}}), {}),
    ("query", ("loans", {"Member": {"in": ["Greta"]}}), {}),
    ("query", ("loans", {"Member": {"not": "Greta"}}), {}),
    ("query", ("loans", {"Member": {"not_in": ["Greta"]}}), {}),
    ("query", ("loans", {"Member": {"contains": page_id(1)}}), {}),
    ("query", ("loans", {"Member": [page_id(1)]}), {}),
    ("query", ("loans", {"Member": None}), {}),
    ("query", ("loans", {"Member.Name": "Greta"}), {}),
    ("query", ("loans", {"Member.Loans.Due": {"before": "today"}}), {}),
    ("query", ("checkins", {"Loan.Name": "Drill"}), {}),
    ("query", ("checkins", {"Loan.Member": "Greta"}), {}),
    ("query", ("checkins",), {}),
    ("query", ("members",), {}),
    ("aggregate", ("loans", "Member"), {}),
    ("aggregate", ("loans", ["Member", "Due"]), {"bucket": "month"}),
    ("aggregate", ("checkins", "Loan.Member"), {}),
    ("describe", (), {}),
    ("inspect_sync", (), {}),
]


@pytest.fixture
def lent(dated: SyncDb) -> SyncDb:
    """A loan more, whose member is no page the database holds."""
    dated.put("loans", 16, Name="Stray", Status="Open", Member=[UNKNOWN], Fee=1)
    return dated


@pytest.mark.parametrize(("tool", "args", "kwargs"), RELATION_QUESTIONS, ids=str)
def test_a_relation_the_schema_says_answers_as_a_declared_one(
    lent: SyncDb, tool: str, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> None:
    declared = settings_for(lent.path)

    said = outcome(lambda: getattr(tools_of(declared), tool)(*args, **kwargs))
    read = outcome(
        lambda: getattr(tools_of(undeclared(declared)), tool)(*args, **kwargs))

    assert read == said


def test_the_shortest_config_reads_dates_and_relations(lent: SyncDb, tmp_path: Path) -> None:
    config = tmp_path / "trove.toml"
    config.write_text(settings_toml(lent.path, []))
    tools = tools_of(load_settings(config))

    assert names(tools.query("loans", {"Due": {"before": "today"}})) == ["Overdue"]
    assert tools.query("loans", {"Member": "Greta"})["count"] == 4
    assert tools.query("loans", {"Member.Name": "Greta"})["count"] == 4
    by_member = tools.aggregate("loans", "Member")
    assert by_member["groups"] == [{"key": "Greta", "value": 4}]
    assert by_member["unresolved"] == 1
    assert tools.query("notices", {"Member": {"contains": page_id(1)}})["count"] == 1


def test_a_relation_into_a_window_says_what_is_outside_it(dated: SyncDb) -> None:
    old = page_id(998)
    declared = with_loan_checkins(dated, old)

    answer = tools_of(undeclared(declared)).query("loans", {"Name": "Varnish it"})

    assert answer["outside_window"] == {
        "Checkins": {"count": 1, "ids": [old], "truncated": False}}


def test_a_declared_target_stands_over_the_one_of_the_schema() -> None:
    sm = SchemaMap.from_json(json.dumps(schema("loans")), None)
    source = settings_for(Path("unused.db")).sources[0]
    targets = {bare(ds_id(2)): "members"}

    spec, lines = resolve(replace(source, relations={"p003": "branches"}), sm, targets)
    assert (dict(spec.relations), lines) == ({"Member": "branches"}, [])
    spec, lines = resolve(replace(source, relations={}), sm, targets)
    assert (dict(spec.relations), lines) == ({"Member": "members"}, [])


# A relation whose target cannot be followed. Each takes the database `name` away.


def _excluded(sync: SyncDb, settings: Settings, name: str) -> Settings:
    exclude = (sync.sources[name].data_source_id,)
    return replace(settings, sync=replace(settings.sync, exclude=exclude))


def _gone(sync: SyncDb, settings: Settings, name: str) -> Settings:
    sync.fail(name, NOW, "Notion answered 404", http=404)
    return settings


def _unread(sync: SyncDb, settings: Settings, name: str) -> Settings:
    sync.conn.execute("UPDATE data_sources SET schema_json = NULL WHERE collection = ?", (name,))
    return settings


def _untitled(sync: SyncDb, settings: Settings, name: str) -> Settings:
    """Notion answered with a schema that has no title: it is stored as it came."""
    raw = schema(name, sync.extra.get(name))
    raw["properties"] = {
        key: prop for key, prop in raw["properties"].items() if prop["type"] != "title"}
    write.store_schema(sync.conn, sync.sources[name], raw, NOW)
    return settings


def _without_properties(sync: SyncDb, settings: Settings, name: str) -> Settings:
    write.store_schema(sync.conn, sync.sources[name], {"object": "data_source"}, NOW)
    return settings


def _damaged(sync: SyncDb, settings: Settings, name: str) -> Settings:
    sync.conn.execute("UPDATE data_sources SET schema_json = '{' WHERE collection = ?", (name,))
    return settings


def _unregistered(sync: SyncDb, settings: Settings, name: str) -> Settings:
    sync.conn.execute("DELETE FROM sync_state WHERE collection = ?", (name,))
    return settings


def _unnamed(sync: SyncDb, settings: Settings, name: str) -> Settings:
    """The relations of loans and checkins into it do not say where they point."""
    for holder in ("loans", "checkins"):
        raw = schema(holder, sync.extra.get(holder))
        for prop in raw["properties"].values():
            if prop["type"] == "relation" and (
                    prop["relation"]["data_source_id"] == sync.sources[name].data_source_id):
                prop["relation"] = {"type": "single_property", "single_property": {}}
        write.store_schema(sync.conn, sync.sources[holder], raw, NOW)
    return settings


LOST = [_excluded, _gone, _unread, _untitled, _without_properties, _damaged,
        _unregistered, _unnamed]


@pytest.fixture(params=LOST, ids=lambda how: how.__name__.strip("_"))
def unfollowed(request: pytest.FixtureRequest, lent: SyncDb) -> Tools:
    settings = undeclared(settings_for(lent.path))
    return tools_of(request.param(lent, settings, "members"))


def test_an_unfollowed_relation_is_compared_by_id(unfollowed: Tools) -> None:
    greta = page_id(1)
    for where, count in (
        ({"Member": {"contains": greta}}, 4),
        ({"Member": {"contains": greta.replace("-", "")}}, 4),
        ({"Member": {"in": [greta, UNKNOWN]}}, 5),
        ({"Member": {"not": greta}}, 1),
        ({"Member": {"not_in": [UNKNOWN]}}, 4),
        ({"Member": [greta]}, 4),
        ({"Member": None}, 0),
        ({"Member": {"exists": True}}, 5),
        ({"any_of": [{"Member": {"contains": UNKNOWN}}, {"Name": "Drill"}]}, 2),
    ):
        assert unfollowed.query("loans", where)["count"] == count, where
    assert unfollowed.query("checkins", {"Loan.Member": greta})["count"] == 1
    assert unfollowed.query("checkins", {"Loan.Member": {"exists": True}})["count"] == 1


@pytest.mark.parametrize("test", [
    "Greta", {"eq": "Greta"}, {"in": [page_id(1), "Greta"]}, {"not": "Greta"},
    {"not_in": ["Greta"]}, {"contains": "Gre"}, ["Greta"], {"in": [["Greta"]]},
    "", 5, {"not": 5},
], ids=str)
def test_an_unfollowed_relation_compared_by_name_is_refused(unfollowed: Tools, test: Any) -> None:
    said = "Member points at .*: compare it by page id"

    for where in ({"Member": test}, {"any_of": [{"Name": "Drill"}, {"Member": test}]}):
        with pytest.raises(BadCondition, match=said):
            unfollowed.query("loans", where)
        with pytest.raises(BadCondition, match=said):
            unfollowed.aggregate("loans", "Name", where=where)
    with pytest.raises(BadCondition, match=said):
        unfollowed.query("checkins", {"Loan.Member": test})


def test_an_unfollowed_relation_ends_a_path_and_groups_by_id(unfollowed: Tools) -> None:
    with pytest.raises(BadCondition, match="Member.Name.*Member in loans points at .*, so the "
                                           "path cannot go on through it"):
        unfollowed.query("loans", {"Member.Name": "Greta"})

    assert unfollowed.aggregate("loans", "Member")["groups"] == [
        {"key": page_id(1), "value": 4}, {"key": UNKNOWN, "value": 1}]


# Why a database Trove does sync cannot be followed into, in the words its own answers
# refuse with. Of the ways in LOST, one takes it out of the sync, and one leaves the
# schema saying nothing of where the relation points.
_REASONS = [
    (_gone, "Notion does not give the data source: Notion answered 404"),
    (_unread, "the sync has not read its schema yet"),
    (_untitled, "its schema cannot be read: the schema has 0 title properties, not one"),
    (_without_properties, "its schema cannot be read: "),
    (_damaged, "its schema cannot be read: "),
    (_unregistered, "no sync_state row: the sync has not registered it"),
]
_BY_REASON = pytest.mark.parametrize(
    ("how", "reason"), _REASONS, ids=[how.__name__.strip("_") for how, _ in _REASONS])


@_BY_REASON
def test_a_relation_into_a_synced_database_that_cannot_be_read_says_why(
    lent: SyncDb, how: Callable[..., Settings], reason: str
) -> None:
    tools = tools_of(how(lent, undeclared(settings_for(lent.path)), "members"))

    for where in ({"Member": "Greta"}, {"Member.Name": "Greta"}):
        with pytest.raises(BadCondition) as refused:
            tools.query("loans", where)
        said = str(refused.value)
        assert f"points at collection 'members', which cannot be read ({reason}" in said
        assert "does not sync" not in said


@pytest.mark.parametrize("how", [_excluded, _unnamed], ids=["excluded", "unnamed"])
def test_a_relation_into_no_synced_database_says_so(
    lent: SyncDb, how: Callable[..., Settings]
) -> None:
    tools = tools_of(how(lent, undeclared(settings_for(lent.path)), "members"))
    with pytest.raises(BadCondition, match="Member points at a database Trove does not sync"):
        tools.query("loans", {"Member": "Greta"})


def test_a_relation_out_of_the_sync_is_not_blamed_on_another_collection(lent: SyncDb) -> None:
    settings = _excluded(lent, undeclared(settings_for(lent.path)), "members")
    tools = tools_of(_gone(lent, settings, "branches"))
    with pytest.raises(CollectionUnavailable, match="does not give the data source"):
        tools.query("branches")

    with pytest.raises(BadCondition, match="Member points at a database Trove does not sync"):
        tools.query("loans", {"Member": "Greta"})


def _lead(settings: Settings, name: str, prop: str, target: str) -> Settings:
    """The settings with a relation of `name` declared to lead into `target`."""
    pid = schema(name)["properties"][prop]["id"]
    return replace(settings, sources=tuple(
        replace(source, relations={**source.relations, pid: target}) if source.name == name
        else source for source in settings.sources))


@pytest.mark.parametrize(("tool", "args"), [
    ("query", ("loans", {"Member": "Greta"})),
    ("query", ("loans", {"Member": page_id(1)})),
    ("query", ("loans", {"Member.Name": "Greta"})),
    ("query", ("checkins", {"Loan.Member": "Greta"})),
    ("query", ("loans",)),
    ("aggregate", ("loans", "Member")),
    ("describe", ()),
], ids=str)
def test_a_relation_declared_into_no_collection_is_refused_with_its_name(
    lent: SyncDb, tool: str, args: tuple[Any, ...]
) -> None:
    tools = tools_of(_lead(settings_for(lent.path), "loans", "Member", "nowhere"))

    with pytest.raises(UnknownCollection) as refused:
        getattr(tools, tool)(*args)

    said = str(refused.value)
    assert said.startswith("unknown collection 'nowhere'; available: branches, ")
    assert said.endswith("; trove.toml names it in [sources.relations] of loans, for Member: "
                         "name there a collection Trove syncs")


def test_every_relation_declared_into_no_collection_is_named(lent: SyncDb) -> None:
    """One whose schema cannot be read by the id it has in trove.toml."""
    settings = _lead(settings_for(lent.path), "loans", "Member", "nowhere")
    settings = _lead(settings, "checkins", "Loan", "nowhere")
    _untitled(lent, settings, "checkins")
    loan = schema("checkins")["properties"]["Loan"]["id"]

    with pytest.raises(UnknownCollection) as refused:
        tools_of(settings).query("loans", {"Member": "Greta"})
    assert f"of loans, for Member, and of checkins, for {loan}: name" in str(refused.value)


def test_a_collection_no_relation_names_is_refused_with_those_there_are(lent: SyncDb) -> None:
    with pytest.raises(UnknownCollection) as refused:
        tools_of(_lead(settings_for(lent.path), "loans", "Member", "nowhere")).query("elsewhere")
    assert "trove.toml" not in str(refused.value)


# The set of collections moves under one server.


def test_a_database_that_comes_or_goes_changes_the_next_answer_without_reading_pages(
    tmp_path: Path,
) -> None:
    sync = SyncDb(tmp_path / "trove.db")
    sync.register(["loans"])
    sync.put("loans", 11, Name="Drill", Member=[page_id(1)])
    sync.succeed("loans", NOW)
    cat = Catalog(replace(settings_for(sync.path), sources=()), now=lambda: NOW_DT)
    tools = Tools(cat)
    by_name, by_id = {"Member": "Greta"}, {"Member": {"contains": page_id(1)}}

    before = cat.answer()
    held = before.load("loans")
    with pytest.raises(BadCondition, match="does not sync"):
        tools.query("loans", by_name)

    sync.register(["members"])
    sync.put("members", 1, Name="Greta")
    sync.succeed("members", NOW)
    assert names(tools.query("loans", by_name)) == ["Drill"]
    # An answer begun before keeps the collections it began with.
    assert dict(before.collection("loans").relations) == {}
    assert dict(cat.answer().collection("loans").relations) == {"Member": "members"}

    sync.fail("members", NOW, "Notion answered 404", http=404)
    with pytest.raises(BadCondition, match="members.*Notion answered 404"):
        tools.query("loans", by_name)
    assert names(tools.query("loans", by_id)) == ["Drill"]

    assert cat.answer().load("loans") is held
    sync.close()


# --- rollups that show a relation -------------------------------------------------------

ROLLUP_QUESTIONS: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = [
    ("query", ("checkins", {"Borrower": "Greta"}), {}),
    ("query", ("checkins", {"Borrower": {"contains": "am"}}), {}),
    ("query", ("checkins", {"Borrower": {"in": ["Amos"]}}), {}),
    ("query", ("checkins", {"Borrower": {"not": "Amos"}}), {}),
    ("query", ("checkins", {"Borrower": {"not_in": ["Greta"]}}), {}),
    ("query", ("checkins", {"Borrower": {"contains": page_id(1)}}), {}),
    ("query", ("checkins", {"Borrower": None}), {}),
    ("query", ("checkins", {"Borrower": {"exists": True}}), {}),
    ("query", ("checkins", {"Borrower.Status": "Done"}), {}),
    ("query", ("checkins",), {}),
    ("aggregate", ("checkins", "Borrower"), {}),
    ("aggregate", ("checkins", "Borrower.Status"), {}),
    ("describe", (), {}),
    ("inspect_sync", (), {}),
]


@pytest.mark.parametrize(("tool", "args", "kwargs"), ROLLUP_QUESTIONS, ids=str)
def test_a_rollup_the_schema_says_answers_as_a_declared_one(
    sync_db: SyncDb, tool: str, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> None:
    declared = with_borrowers(sync_db)

    said = outcome(lambda: getattr(tools_of(declared), tool)(*args, **kwargs))
    read = outcome(lambda: getattr(tools_of(undeclared(declared)), tool)(*args, **kwargs))

    assert read == said


def test_a_rollup_of_a_relation_is_read_by_title(sync_db: SyncDb) -> None:
    tools = tools_of(undeclared(with_borrowers(sync_db)))

    assert names(tools.query("checkins", {"Borrower": "Amos"}), "Visit") == ["Both back"]
    assert tools.query("checkins", {"Borrower": {"contains": "Gre"}})["count"] == 2
    assert names(tools.query("checkins", {"Borrower.Left": True}), "Visit") == ["Both back"]
    assert names(tools.query("checkins", {"Borrower.Name": "Amos"}), "Visit") == ["Both back"]
    by_borrower = tools.aggregate("checkins", "Borrower")
    assert by_borrower["groups"] == [{"key": "Greta", "value": 2}, {"key": "Amos", "value": 1}]
    assert by_borrower["without_value"] == 1


def test_a_count_of_a_relation_is_a_number(sync_db: SyncDb) -> None:
    tools = tools_of(undeclared(with_borrowers(sync_db, "count")))

    assert names(tools.query("checkins", {"Borrower": 2}), "Visit") == ["Both back"]
    assert tools.aggregate("checkins", "Visit", metric="sum", value_field="Borrower",
                           where={"Visit": "Both back"})["groups"] == [
        {"key": "Both back", "value": 2}]
    assert [group["key"] for group in tools.aggregate("checkins", "Borrower")["groups"]] == [0, 1, 2]


def test_the_schema_of_the_database_between_moves_where_a_rollup_leads(sync_db: SyncDb) -> None:
    """The next answer follows it, and the pages of the collection are not read again."""
    cat = Catalog(undeclared(with_borrowers(sync_db)), now=lambda: NOW_DT)
    held = cat.answer().load("checkins")
    assert cat.answer().collection("checkins").relations["Borrower"] == "members"

    raw = schema("loans", {"Keeper": KEEPER})
    raw["properties"]["Keeper"]["relation"]["data_source_id"] = ds_id(4)
    write.store_schema(sync_db.conn, sync_db.sources["loans"], raw, NOW)
    assert cat.answer().collection("checkins").relations["Borrower"] == "branches"

    write.store_schema(sync_db.conn, sync_db.sources["loans"], schema("loans"), NOW)
    assert "Borrower" not in cat.answer().collection("checkins").relations
    assert cat.answer().load("checkins") is held


def test_a_rollup_leads_by_the_schemas_of_the_database_put_in_the_place_of_another(
    sync_db: SyncDb, tmp_path: Path
) -> None:
    """Their `data_rev` may be the one the schemas held from the file before were read at."""
    whole = build(tmp_path / "whole.db")
    cat = Catalog(undeclared(with_borrowers(sync_db)), now=lambda: NOW_DT)
    with_borrowers(whole)
    raw = schema("loans", {"Keeper": KEEPER})
    raw["properties"]["Keeper"]["relation"]["data_source_id"] = ds_id(4)
    write.store_schema(sync_db.conn, sync_db.sources["loans"], raw, NOW)
    write.store_schema(whole.conn, whole.sources["loans"], schema("loans"), NOW)
    assert cat.answer().collection("checkins").relations["Borrower"] == "branches"
    assert whole.data_rev("loans") == sync_db.data_rev("loans")

    cat.close()
    put_in_place(whole, sync_db)
    assert "Borrower" not in cat.answer().collection("checkins").relations


def test_a_schema_that_cannot_be_read_takes_nothing_from_the_other_collections(
    sync_db: SyncDb,
) -> None:
    """The relations into its database are not followed until it can be read again; the
    pages that hold them are not read anew for it."""
    cat = Catalog(undeclared(with_borrowers(sync_db)), now=lambda: NOW_DT)
    followed = {"Loan": "loans", "Tool": "loans", "Borrower": "members"}
    held = cat.answer().load("checkins")
    assert dict(cat.answer().collection("checkins").relations) == followed

    for spoil in (_untitled, _without_properties):
        spoil(sync_db, cat._settings, "loans")
        assert dict(cat.answer().collection("checkins").relations) == {}
        assert cat.answer().load("checkins") is held

        write.store_schema(
            sync_db.conn, sync_db.sources["loans"], schema("loans", sync_db.extra["loans"]), NOW)
        assert dict(cat.answer().collection("checkins").relations) == followed
        assert cat.answer().load("checkins") is held


def test_a_rollup_named_as_a_key_of_the_page_gives_the_key_no_role(sync_db: SyncDb) -> None:
    settings = undeclared(with_borrowers(sync_db))
    raw = schema("checkins", sync_db.extra["checkins"])
    raw["properties"]["url"] = {**raw["properties"].pop("Borrower"), "name": "url"}
    write.store_schema(sync_db.conn, sync_db.sources["checkins"], raw, NOW)

    assert "url" not in Catalog(settings, now=lambda: NOW_DT).answer().collection("checkins").relations


def test_a_declared_target_of_a_rollup_stands_over_the_one_of_the_schema(sync_db: SyncDb) -> None:
    settings = with_borrowers(sync_db)
    settings = replace(settings, sources=tuple(
        replace(source, relations={BORROWER[0]: "branches"}) if source.name == "checkins"
        else source for source in settings.sources))

    relations = Catalog(settings, now=lambda: NOW_DT).answer().collection("checkins").relations
    assert dict(relations) == {"Borrower": "branches", "Loan": "loans", "Tool": "loans"}


def _followed(rollup: dict[str, Any], keeper: dict[str, Any] | None = None) -> dict[str, str]:
    """Where `Borrower` leads by the schemas, with `rollup` and `keeper` put over what they say
    of it and of the relation it shows."""
    checkins = schema("checkins", {"Tool": TOOL, "Borrower": BORROWER})
    loans = schema("loans", {"Keeper": KEEPER})
    checkins["properties"]["Borrower"]["rollup"].update(rollup)
    loans["properties"]["Keeper"].update(keeper or {})
    here, between = (SchemaMap.from_json(json.dumps(raw), None) for raw in (checkins, loans))
    return rollup_targets(here, {bare(ds_id(1)): between}, {bare(ds_id(1)): "loans",
                                                            bare(ds_id(2)): "members"})


def test_a_rollup_leads_where_the_relation_it_shows_does() -> None:
    assert _followed({}) == {BORROWER[0]: "members"}


def _related(raw: dict[str, Any], name: str, key: str, target: str) -> None:
    """Puts the relation `name`, keyed by `key`, into the schema `raw`."""
    raw["properties"][name] = {"id": key, "name": name, "type": "relation",
                               "relation": {"data_source_id": target}}


@pytest.mark.parametrize(("said", "key"), [
    ("%3Ab", "%253Ab"), ("abcd", "abcd"), ("a-b_c.~!'()*", "a-b_c.~!'()*"),
], ids=["decoded looks encoded", "plain", "bare signs"])
@pytest.mark.parametrize("which", ["relation_property_id", "rollup_property_id"])
def test_a_rollup_leads_by_its_own_property_not_by_one_keyed_as_its_id_is_said(
    sync_db: SyncDb, which: str, said: str, key: str
) -> None:
    """Beside the property the rollup names stands one whose key is `%3Ab` (its id is `:b`)."""
    settings = undeclared(with_borrowers(sync_db))
    checkins, loans = (schema(name, sync_db.extra[name]) for name in ("checkins", "loans"))
    if which == "relation_property_id":
        _related(checkins, "Tool", key, ds_id(1))
        _related(checkins, "Branch", "%3Ab", ds_id(4))
    else:
        _related(loans, "Keeper", key, ds_id(2))
        _related(loans, "Branch", "%3Ab", ds_id(4))
    checkins["properties"]["Borrower"]["rollup"][which] = said
    write.store_schema(sync_db.conn, sync_db.sources["checkins"], checkins, NOW)
    write.store_schema(sync_db.conn, sync_db.sources["loans"], loans, NOW)
    tools = tools_of(settings)

    assert tools.aggregate("checkins", "Borrower")["groups"] == [
        {"key": "Greta", "value": 2}, {"key": "Amos", "value": 1}]
    assert names(tools.query("checkins", {"Borrower": "Amos"}), "Visit") == ["Both back"]


@pytest.mark.parametrize(("rollup", "keeper"), [
    *(({"function": function}, None)
      for function in ("show_unique", "count", "count_values", "unique", None)),
    *(({which: said}, None) for which in ("relation_property_id", "rollup_property_id")
      for said in (":gone", "%3Agone", "100%", "")),
    ({"relation_property_id": "gone"}, None),
    ({"relation_property_id": None}, None),
    ({"relation_property_id": "p014"}, None),
    ({"rollup_property_id": "gone"}, None),
    ({"rollup_property_id": None}, None),
    ({"rollup_property_id": "p005"}, None),
    ({}, {"relation": {}}),
    ({}, {"relation": {"data_source_id": ds_id(9)}}),
    ({}, {"type": "rollup", "rollup": {"function": "show_original",
                                      "relation_property_id": "p003",
                                      "rollup_property_id": "p009"}}),
], ids=str)
def test_a_rollup_that_shows_no_relation_of_a_known_page_leads_nowhere(
    rollup: dict[str, Any], keeper: dict[str, Any] | None
) -> None:
    assert _followed(rollup, keeper) == {}


def _borrower(tools: Tools) -> Any:
    return tools.describe()["collections"]["checkins"]["properties"]["Borrower"]


def test_describe_names_where_a_rollup_leads(sync_db: SyncDb) -> None:
    declared = with_borrowers(sync_db)

    for settings in (declared, undeclared(declared)):
        assert _borrower(tools_of(settings)) == {"type": "rollup", "target": "members"}


# A rollup that shows a relation, and whose target is not known.


def _shows_unique(sync: SyncDb, settings: Settings) -> Settings:
    return undeclared(with_borrowers(sync, "show_unique"))


def _shown_deleted(sync: SyncDb, settings: Settings) -> Settings:
    write.store_schema(sync.conn, sync.sources["loans"], schema("loans"), NOW)
    return settings


def _says_no_ids(sync: SyncDb, settings: Settings) -> Settings:
    raw = schema("checkins", sync.extra["checkins"])
    raw["properties"]["Borrower"]["rollup"] = {"function": "show_original"}
    write.store_schema(sync.conn, sync.sources["checkins"], raw, NOW)
    return settings


def _own_property_gone(sync: SyncDb, settings: Settings, which: str) -> Settings:
    """The rollup still names a property `%3Ab`, keyed `%253Ab`, that is gone from the schema.
    One keyed `%3Ab` (its id is `:b`) is left there, and leads into another database."""
    checkins, loans = (schema(name, sync.extra[name]) for name in ("checkins", "loans"))
    branches = schema("branches", sync.extra.get("branches"))
    if which == "relation_property_id":
        _related(checkins, "Branch", "%3Ab", ds_id(4))
        _related(branches, "Keeper", KEEPER[0], ds_id(4))
    else:
        _related(loans, "Branch", "%3Ab", ds_id(4))
    checkins["properties"]["Borrower"]["rollup"][which] = "%3Ab"
    for name, raw in (("checkins", checkins), ("loans", loans), ("branches", branches)):
        write.store_schema(sync.conn, sync.sources[name], raw, NOW)
    return settings


def _lost(how: Callable[..., Settings], name: str) -> Callable[..., Settings]:
    return lambda sync, settings: how(sync, settings, name)


# The schemas name the database of the pages, `members`, and Trove does not sync it or
# cannot read it.
NAMED = [pytest.param(_lost(how, "members"), id=f"members {how.__name__.strip('_')}")
         for how in LOST if how is not _unnamed]
# The schemas do not say which database it is: it may be one Trove syncs.
NOT_NAMED = [
    *(pytest.param(_lost(how, "loans"), id=f"loans {how.__name__.strip('_')}") for how in LOST),
    pytest.param(_lost(_unnamed, "members"), id="members unnamed"),
    *(pytest.param(how, id=how.__name__.strip("_"))
      for how in (_shows_unique, _shown_deleted, _says_no_ids)),
    *(pytest.param(_lost(_own_property_gone, which), id=f"{which} gone, its id a key of another")
      for which in ("relation_property_id", "rollup_property_id")),
]


def _tools_with(how: Callable[..., Settings], sync: SyncDb) -> Tools:
    return tools_of(how(sync, undeclared(with_borrowers(sync))))


@pytest.fixture(params=[*NAMED, *NOT_NAMED])
def unled(request: pytest.FixtureRequest, sync_db: SyncDb) -> Tools:
    """The tools where `Borrower` holds pages and its schema leads to no collection."""
    return _tools_with(request.param, sync_db)


@pytest.fixture(params=NOT_NAMED)
def unknown(request: pytest.FixtureRequest, sync_db: SyncDb) -> Tools:
    return _tools_with(request.param, sync_db)


@pytest.fixture(params=NAMED)
def unsynced(request: pytest.FixtureRequest, sync_db: SyncDb) -> Tools:
    return _tools_with(request.param, sync_db)


NO_TARGET = (r"Borrower.* points at a database Trove does not know.*"
             r"\[sources\.relations\]")


def test_a_rollup_into_a_database_the_schemas_name_is_not_told_to_name_its_collection(
    unsynced: Tools,
) -> None:
    """There is none to name: Trove syncs none there, or it is the one it cannot read."""
    said = "Borrower points at .*: compare it by page id"
    with pytest.raises(BadCondition, match=said) as by_name:
        unsynced.query("checkins", {"Borrower": "Greta"})
    with pytest.raises(BadCondition, match="Borrower in checkins points at .*, so the path "
                                           "cannot go on") as by_path:
        unsynced.query("checkins", {"Borrower.Name": "Greta"})
    for refused in (by_name, by_path):
        assert "sources.relations" not in str(refused.value)


def test_a_rollup_into_a_database_out_of_the_sync_says_so(sync_db: SyncDb) -> None:
    tools = _tools_with(_lost(_excluded, "members"), sync_db)
    for where in ({"Borrower": "Greta"}, {"Borrower.Name": "Greta"}):
        with pytest.raises(BadCondition, match="points at a database Trove does not sync"):
            tools.query("checkins", where)


@_BY_REASON
def test_a_rollup_into_a_synced_database_that_cannot_be_read_says_why(
    sync_db: SyncDb, how: Callable[..., Settings], reason: str
) -> None:
    tools = _tools_with(_lost(how, "members"), sync_db)
    with pytest.raises(BadCondition) as refused:
        tools.query("checkins", {"Borrower": "Greta"})
    assert (f"Borrower points at collection 'members', which cannot be read ({reason}"
            in str(refused.value))


@pytest.mark.parametrize("test", [
    "Greta", {"in": [page_id(1), "Greta"]}, {"not": "Greta"}, {"not_in": ["Greta"]},
    {"contains": "Gre"}, ["Greta"], "", 5,
], ids=str)
def test_a_rollup_of_unknown_pages_compared_by_name_is_refused(unknown: Tools, test: Any) -> None:
    for where in ({"Borrower": test}, {"any_of": [{"Visit": "Drill back"}, {"Borrower": test}]}):
        with pytest.raises(BadCondition, match=NO_TARGET) as refused:
            unknown.query("checkins", where)
        assert "compare it by page id, or name its collection" in str(refused.value)
        with pytest.raises(BadCondition, match=NO_TARGET):
            unknown.aggregate("checkins", "Visit", where=where)


def test_a_rollup_of_unknown_pages_is_compared_and_grouped_by_id(unled: Tools) -> None:
    greta, amos = page_id(1), page_id(2)
    for test, count in (
        (greta, 2), ({"contains": amos}, 1), ({"contains": amos.replace("-", "")}, 1),
        ({"in": [amos, UNKNOWN]}, 1), ({"not": amos}, 2), ({"not_in": [greta]}, 1),
        (None, 1), ({"exists": True}, 2),
    ):
        assert unled.query("checkins", {"Borrower": test})["count"] == count, test

    grouped = unled.aggregate("checkins", "Borrower")
    assert grouped["groups"] == [{"key": greta, "value": 2}, {"key": amos, "value": 1}]
    assert (grouped["without_value"], grouped["unresolved"]) == (1, 0)
    assert unled.aggregate("checkins", ["Borrower", "Visit"])["groups"][0]["key"] == {
        "Borrower": greta, "Visit": "Both back"}


def test_an_empty_text_left_in_a_relation_not_followed_is_no_group(
    unled: Tools, sync_db: SyncDb
) -> None:
    """A page not read since its rollup came to show pages still holds the texts it showed."""
    left = {"id": BORROWER[0], "type": "rollup", "rollup": {
        "type": "array", "function": "show_original",
        "array": [{"type": "rich_text", "rich_text": []}]}}
    sync_db.put("checkins", 43, Visit="Nothing back", raw={BORROWER[0]: left})

    grouped = unled.aggregate("checkins", "Borrower", include_empty=True)

    assert grouped["groups"] == [
        {"key": page_id(1), "value": 2}, {"key": None, "value": 1}, {"key": page_id(2), "value": 1}]
    assert (grouped["without_value"], grouped["unresolved"]) == (1, 0)


def test_describe_gives_no_target_to_a_rollup_of_unknown_pages(unled: Tools) -> None:
    assert _borrower(unled) == {"type": "rollup"}


def test_a_path_does_not_go_on_through_a_rollup_of_unknown_pages(unknown: Tools) -> None:
    with pytest.raises(BadCondition, match="Borrower in checkins" + NO_TARGET[len("Borrower.*"):]):
        unknown.query("checkins", {"Borrower.Name": "Greta"})


def test_a_path_that_ends_in_a_rollup_of_unknown_pages_is_read_by_id(sync_db: SyncDb) -> None:
    settings = undeclared(with_borrowers(sync_db, "show_unique"))
    sync_db.extra["loans"] = {"Keeper": KEEPER, "Checkins": ("p018", "relation")}
    write.store_schema(sync_db.conn, sync_db.sources["loans"],
                       schema("loans", sync_db.extra["loans"]), NOW)
    sync_db.put("loans", 11, Name="Drill", Checkins=[page_id(41)])
    tools = tools_of(settings)

    with pytest.raises(BadCondition, match=NO_TARGET):
        tools.query("loans", {"Checkins.Borrower": "Greta"})
    assert names(tools.query("loans", {"Checkins.Borrower": page_id(1)})) == ["Drill"]
    assert tools.aggregate("loans", "Checkins.Borrower")["groups"] == [
        {"key": page_id(1), "value": 1}]


def test_each_rollup_of_unknown_pages_in_a_collection_is_refused_by_name(sync_db: SyncDb) -> None:
    rollups = {"Shown": ("p201", "rollup"), "Seen": ("p202", "rollup")}
    write.store_schema(sync_db.conn, sync_db.sources["loans"], schema("loans", rollups), NOW)
    sync_db.put("loans", 11, Name="Drill", raw={
        pid: {**shown_pages([page_id(1)]), "id": pid} for pid, _ in rollups.values()})
    tools = tools_of(settings_for(sync_db.path))

    for name in rollups:
        with pytest.raises(BadCondition, match=f"{name} points at a database Trove does not know"):
            tools.query("loans", {name: "Greta"})
        assert names(tools.query("loans", {name: page_id(1)})) == ["Drill"]


def test_a_rollup_of_relations_with_no_page_in_them_is_one_of_pages(sync_db: SyncDb) -> None:
    loans_with(sync_db, "Shown", "rollup", shown_pages([], [])["rollup"])
    tools = tools_of(settings_for(sync_db.path))

    with pytest.raises(BadCondition, match="Shown points at a database Trove does not know"):
        tools.query("loans", {"Shown": {"contains": "Greta"}})
    assert tools.query("loans", {"Shown": {"contains": page_id(1)}})["count"] == 0


@pytest.mark.parametrize("led", [True, False], ids=["led", "not led"])
@pytest.mark.parametrize("pages", [[[]], [[], []]], ids=str)
def test_every_way_to_ask_for_no_value_finds_a_rollup_of_empty_relations(
    sync_db: SyncDb, pages: list[list[str]], led: bool
) -> None:
    """A rollup over pages none of which has a link is `[[]]` as stored: no page at all."""
    settings = undeclared(with_borrowers(sync_db, "show_original" if led else "show_unique"))
    sync_db.put("checkins", 49, Visit="None borrowed", raw={BORROWER[0]: shown_pages(*pages)})
    tools = tools_of(settings)
    every = set(names(tools.query("checkins"), "Visit"))

    empty = set(names(tools.query("checkins", {"Borrower": {"exists": False}}), "Visit"))
    assert "None borrowed" in empty
    asked: list[tuple[Any, set[str]]] = [
        (None, empty), ({"eq": None}, empty), ({"in": [None]}, empty),
        ({"not": None}, every - empty), ({"not_in": [None]}, every - empty),
        ({"exists": True}, every - empty)]
    for test, found in asked:
        assert set(names(tools.query("checkins", {"Borrower": test}), "Visit")) == found, test


@pytest.mark.parametrize(("value", "found"), [
    ({"type": "number", "number": 5, "function": "sum"}, 5),
    ({"type": "array", "function": "show_original",
      "array": [{"type": "number", "number": 5}]}, {"contains": 5}),
    ({"type": "array", "function": "show_original",
      "array": [{"type": "rich_text", "rich_text": of_text("rich_text", "Greta")}]},
     {"contains": "Greta"}),
], ids=["number", "list of numbers", "list of texts"])
def test_a_rollup_that_holds_no_pages_is_a_value_like_any_other(
    sync_db: SyncDb, value: dict[str, Any], found: Any
) -> None:
    loans_with(sync_db, "Shown", "rollup", value)
    tools = tools_of(settings_for(sync_db.path))

    assert names(tools.query("loans", {"Shown": found})) == ["Drill"]
    if found == {"contains": "Greta"}:
        assert tools.query("loans", {"Shown": {"contains": "no such"}})["count"] == 0
    else:  # a text where every page holds a number finds none, whatever it says
        with pytest.raises(BadCondition, match="Shown holds a number"):
            tools.query("loans", {"Shown": {"contains": "no such"}})


@pytest.mark.parametrize("spelled", [page_id(2).replace("-", ""), "{" + page_id(2) + "}"])
def test_a_followed_rollup_takes_an_id_in_any_spelling(sync_db: SyncDb, spelled: str) -> None:
    tools = tools_of(undeclared(with_borrowers(sync_db)))

    assert names(tools.query("checkins", {"Borrower": spelled}), "Visit") == ["Both back"]
    assert names(tools.query("checkins", {"Borrower": {"contains": spelled}}), "Visit") == [
        "Both back"]
