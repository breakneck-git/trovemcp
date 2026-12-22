"""A role trove.toml does not declare is read from the Notion schema: the answers of a
database with no roles declared are those of one that declares what the schema says."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from db_fixtures import NOW, NOW_DT, SyncDb, page_id, schema, settings_for

from trove.answers import query
from trove.catalog import Catalog
from trove.config import Scenarios
from trove.errors import BadCondition
from trove.server import Tools
from trove.settings import Settings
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


def tools_of(settings: Settings, scenarios: Scenarios | None = None) -> Tools:
    return Tools(Catalog(settings, now=lambda: NOW_DT), scenarios or Scenarios())


def outcome(call: Callable[[], Any]) -> Any:
    """The answer, or the words of the refusal."""
    try:
        return call()
    except BadCondition as exc:
        return f"refused: {exc}"


def names(answer: dict[str, Any]) -> list[str]:
    return [item["Name"] for item in answer["items"]]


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


# A path that ends in a date.


def test_a_path_to_the_time_a_page_was_made_refuses_a_range(dated: SyncDb) -> None:
    tools = tools_of(settings_for(dated.path))

    for operator in RANGES:
        with pytest.raises(BadCondition, match=f"Member.created_time.*{operator}"):
            tools.query("loans", {"Member.created_time": {operator: "2027-01-01"}})
    with pytest.raises(BadCondition, match="Member.created_time.*before"):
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
        with pytest.raises(BadCondition, match=f"Computed.*{operator}"):
            tools.query("loans", {"Computed": {operator: "2026-10-10"}})
    with pytest.raises(BadCondition, match="Computed"):
        tools.aggregate("loans", "Fee", where={"any_of": [
            {"Fee": 5}, {"Computed": {"before": "2026-10-10"}}]})
    with pytest.raises(BadCondition, match="Loan.Computed"):
        tools.query("checkins", {"Loan.Computed": {"before": "2026-10-10"}})
    assert names(tools.query("loans", {"Computed": {"exists": True}})) == ["Drill"]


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


def test_the_items_of_the_export_do_not_depend_on_the_roles(dated: SyncDb) -> None:
    declared = settings_for(dated.path)
    undeclared = replace(declared, sources=tuple(
        replace(source, date_fields={}, relations={}) for source in declared.sources))

    for name in ("loans", "members", "notices", "checkins", "pages"):
        said, read = (
            json.dumps(query(Catalog(settings, now=lambda: NOW_DT), name, limit=None,
                             answer_chars=None)["items"])
            for settings in (declared, undeclared))
        assert read == said
