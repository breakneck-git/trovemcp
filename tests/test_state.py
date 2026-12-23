"""`state` where nothing declared in trove.toml closes a page: a refusal, as every page
would be active and none closed. Decided by what is declared, not by what the schema
still holds of it."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from db_fixtures import NOW, NOW_DT, SyncDb, page_id, schema, settings_for

from trove.catalog import Catalog
from trove.config import Scenarios
from trove.errors import BadCondition, CollectionUnavailable, UnknownCollection
from trove.server import Tools
from trove.settings import Settings
from trove.sync import write

KEYS = ("archived_fields", "archived_rollup", "status_field", "closed_status")
NO_ROLES: dict[str, Any] = {
    "archived_fields": (), "archived_rollup": None, "status_field": None, "closed_status": ()}


def declaring(path: Any, **roles: Any) -> Settings:
    """The settings with the roles of `loans` that close a page set to `roles` alone."""
    base = settings_for(path)
    return replace(base, sources=tuple(
        replace(source, **{**NO_ROLES, **roles}) if source.name == "loans" else source
        for source in base.sources))


def tools_of(settings: Settings, scenarios: Scenarios | None = None) -> Tools:
    return Tools(Catalog(settings, now=lambda: NOW_DT), scenarios or Scenarios())


ASKED: list[Callable[[Tools, str, str], Any]] = [
    lambda tools, name, state: tools.query(name, state=state),
    lambda tools, name, state: tools.aggregate(name, "created_time", bucket="month", state=state),
]
BOTH = pytest.mark.parametrize("ask", ASKED, ids=["query", "aggregate"])
NOTHING_CLOSES = pytest.mark.parametrize("roles", [
    {}, {"status_field": "p002"}, {"closed_status": ("Done",)},
], ids=["none", "status_field alone", "closed_status alone"])


@BOTH
@NOTHING_CLOSES
@pytest.mark.parametrize("state", ["active", "closed"])
def test_a_state_nothing_declared_tells_is_refused_and_says_what_to_declare(
    sync_db: SyncDb, ask: Callable[..., Any], roles: dict[str, Any], state: str
) -> None:
    tools = tools_of(declaring(sync_db.path, **roles))

    with pytest.raises(BadCondition) as refused:
        ask(tools, "loans", state)

    said = str(refused.value)
    assert "'state'" in said and "loans" in said and repr(state) in said and '"any"' in said
    assert all(key in said for key in KEYS)


@BOTH
def test_a_database_no_source_names_refuses_a_state(
    sync_db: SyncDb, ask: Callable[..., Any]
) -> None:
    tools = tools_of(replace(settings_for(sync_db.path), sources=()))

    for state in ("active", "closed"):
        with pytest.raises(BadCondition, match="closed_status"):
            ask(tools, "loans", state)


@NOTHING_CLOSES
def test_every_page_is_answered_where_no_state_is_asked(
    sync_db: SyncDb, roles: dict[str, Any]
) -> None:
    tools = tools_of(declaring(sync_db.path, **roles))

    assert tools.query("loans")["count"] == 2
    assert tools.query("loans", state="any")["count"] == 2
    assert tools.aggregate("loans", "Name")["item_count"] == 2
    assert tools.aggregate("loans", "Name", state="any")["item_count"] == 2


@pytest.mark.parametrize("roles", [
    {"archived_fields": ("p201",)}, {"archived_rollup": "p202"},
    {"status_field": "p002", "closed_status": ("Done",)},
], ids=["archived_fields", "archived_rollup", "status"])
def test_any_one_of_the_ways_to_close_a_page_answers_a_state(
    sync_db: SyncDb, roles: dict[str, Any]
) -> None:
    write.store_schema(sync_db.conn, sync_db.sources["loans"], schema("loans", {
        "Shelved": ("p201", "checkbox"), "Member left": ("p202", "rollup")}), NOW)
    ticked = {"type": "checkbox", "checkbox": True}
    sync_db.put("loans", 12, Name="Bench saw", Status="Done", raw={
        "p201": {"id": "p201", **ticked},
        "p202": {"id": "p202", "type": "rollup", "rollup": {
            "type": "array", "function": "show_original", "array": [ticked]}}})
    tools = tools_of(declaring(sync_db.path, **roles))

    assert [i["Name"] for i in tools.query("loans", state="active")["items"]] == ["Drill"]
    assert [i["Name"] for i in tools.query("loans", state="closed")["items"]] == ["Bench saw"]


@BOTH
def test_pages_outside_databases_refuse_a_state_without_advice_to_declare(
    sync_db: SyncDb, ask: Callable[..., Any]
) -> None:
    """Their entry in [[sources]] takes no such key."""
    sync_db.put_loose(70, "Loose")
    sync_db.succeed_all()
    tools = tools_of(settings_for(sync_db.path))

    for state in ("active", "closed"):
        with pytest.raises(BadCondition, match="'state'.*pages") as refused:
            ask(tools, "pages", state)
        said = str(refused.value)
        assert '"any"' in said and "trove.toml" not in said
        assert not any(key in said for key in KEYS)


@BOTH
def test_a_declared_field_gone_from_notion_answers_as_before_and_says_so(
    sync_db: SyncDb, ask: Callable[..., Any]
) -> None:
    without = schema("loans")
    del without["properties"]["Status"]
    write.store_schema(sync_db.conn, sync_db.sources["loans"], without, NOW)
    tools = tools_of(settings_for(sync_db.path))

    for state in ("active", "closed"):
        assert any("status: field deleted" in line
                   for line in ask(tools, "loans", state)["degraded"])
    assert tools.query("loans", state="active")["count"] == 2


@BOTH
def test_what_was_refused_before_is_refused_in_the_same_words(
    sync_db: SyncDb, ask: Callable[..., Any]
) -> None:
    tools = tools_of(declaring(sync_db.path))

    with pytest.raises(BadCondition, match="unknown state 'open'; known: active, closed, any"):
        ask(tools, "loans", "open")
    with pytest.raises(UnknownCollection):
        ask(tools, "looms", "active")
    sync_db.fail("loans", NOW, "Notion answered 404", http=404)
    with pytest.raises(CollectionUnavailable, match="the data source is gone"):
        ask(tools, "loans", "active")


def test_a_section_with_a_state_nothing_tells_is_broken_and_the_others_answer(
    sync_db: SyncDb,
) -> None:
    tools = tools_of(declaring(sync_db.path), Scenarios(briefing_sections=(
        {"title": "open", "collection": "loans", "state": "active"},
        {"title": "open by member", "collection": "loans", "state": "active",
         "group_by": "Member"},
        {"title": "all", "collection": "loans"},
    )))

    listed, grouped, every = tools.briefing()["sections"]
    assert "closed_status" in listed["broken"] and "closed_status" in grouped["broken"]
    assert every["count"] == 2


@pytest.mark.parametrize(("roles", "listed", "names"), [
    ({"status_field": "p002"}, "all", ["Drill", "Bench saw"]),
    ({}, "all", ["Drill", "Bench saw"]),
    ({"archived_fields": ("p201",)}, "all", ["Drill", "Bench saw"]),
    ({"status_field": "p002", "archived_fields": ("p201",)}, "active", ["Drill"]),
    ({"status_field": "p002", "closed_status": ("Done",)}, "active", ["Drill"]),
], ids=["status_field alone", "none", "archive alone", "status_field with an archive", "status"])
def test_a_dossier_lists_the_active_only_where_a_page_can_be_closed(
    sync_db: SyncDb, roles: dict[str, Any], listed: str, names: list[str]
) -> None:
    write.store_schema(sync_db.conn, sync_db.sources["loans"],
                       schema("loans", {"Shelved": ("p201", "checkbox")}), NOW)
    sync_db.put("loans", 12, Name="Bench saw", Status="Done", Member=[page_id(1)],
                raw={"p201": {"id": "p201", "type": "checkbox", "checkbox": True}})
    tools = tools_of(declaring(sync_db.path, **roles), Scenarios(projects_collection="members"))

    loans = tools.project_dossier("Greta")["related"]["loans"]

    assert loans["listed"] == listed
    assert [item["Name"] for item in loans["items"]] == names
    assert ("closed" in loans) is ("active" in loans) is (listed == "active")
