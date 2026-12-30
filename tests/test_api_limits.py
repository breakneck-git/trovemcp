"""What the Notion API cannot do at any level is refused `api_unsupported`
without a request to Notion, and `describe` lists those limits.

The daemon is that of `daemon.py`; its main collection gets a status
and a place property. Every id, name and value is invented.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from copy import deepcopy
from pathlib import Path

import pytest
from daemon import DS_MAIN, PROFILES, Daemon, _p, main_schema
from fake_notion import FakeNotion
from test_server_write import CALLER, _config, _payload, _refusal, _session
from test_write_outside import ROOT

from trove.version import schema_hash

ADMIN = PROFILES + """
[profiles.owner]
admin = ["*"]
"""
STATUS = {
    "options": [{"id": "st-a", "name": "Open", "color": "gray"}],
    "groups": [{"id": "g1", "name": "To-do", "color": "gray", "option_ids": ["st-a"]},
               {"id": "g2", "name": "Later", "color": "blue", "option_ids": []}],
}


@pytest.fixture(name="daemon")
def limits_daemon(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    fake.add_source(DS_MAIN, {"title": [], "properties": {
        **main_schema(),
        "Stage": _p("estg", "Stage", "status", deepcopy(STATUS)),
        "Spot": _p("espt", "Spot", "place"),
    }})
    d = Daemon(short_dir, fake)
    d.profiles_path.write_text(ADMIN)
    yield d
    d.close()


def _hash(fake: FakeNotion) -> str:
    return schema_hash(fake.source(DS_MAIN)["properties"])


def _new_status(**config: object) -> dict:
    return {"op": "add_property", "name": "Phase", "type": "status", "config": config}


SAFE, DESTRUCTIVE = "update_schema", "update_schema_destructive"
RENAMED = [{"id": "opt-a", "name": "Renamed"}]
REFUSED = [
    (SAFE, {"op": "set_config", "property": "Status", "config": {"options": RENAMED}}, "option"),
    # The groups of a status as it is, not those of a new one: none is "Complete".
    (SAFE, {"op": "add_options", "property": "Stage",
            "options": [{"name": "Shut", "group": "complete"}]}, "group"),
    (SAFE, {"op": "set_config", "property": "Stage", "config": {"groups": []}}, "group"),
    (SAFE, {"op": "add_options", "property": "Stage",
            "options": [{"name": "Held", "group": "Parked"}]}, "group"),
    (SAFE, _new_status(groups=[{"name": "To-do"}]), "group"),
    (SAFE, _new_status(options=[{"name": "A", "group": "Later"}]), "group"),
    (DESTRUCTIVE, {"op": "change_type", "property": "Notes", "type": "status",
                   "config": {"groups": []}}, "group"),
    (DESTRUCTIVE, {"op": "delete_property", "property": "Name"}, "title"),
    (SAFE, {"op": "delete_property", "property": "enam"}, "title"),
    (DESTRUCTIVE, {"op": "change_type", "property": "Name", "type": "rich_text"}, "title"),
    (DESTRUCTIVE, {"op": "change_type", "property": "Notes", "type": "title"}, "title"),
    (SAFE, {"op": "add_property", "name": "Other", "type": "title"}, "title"),
    (DESTRUCTIVE, {"op": "change_type", "property": "Spot", "type": "rich_text"}, "place"),
    (DESTRUCTIVE, {"op": "change_type", "property": "Notes", "type": "place"}, "place"),
]


def test_each_limit_is_refused_by_the_tool_without_asking_notion(
    daemon: Daemon, fake: FakeNotion
) -> None:
    held = _hash(fake)

    async def body(s):
        return [
            _refusal(await s.call(tool, collection="example_db", changes=[change],
                                  expected_schema_hash=held))
            for tool, change, _ in REFUSED
        ] + [_refusal(await s.call(
            "create_database", parent={"page_id": ROOT}, title="Fresh",
            properties={"Name": {"title": {}}, "Phase": {"status": {"groups": []}}},
        ))]

    said = _session(_config(daemon), body, TROVE_PROFILE="owner", TROVE_CALLER=CALLER)

    for answer, word in zip(said, [w for _, _, w in REFUSED] + ["group"], strict=True):
        assert answer.startswith("api_unsupported"), answer
        assert word in answer and "Notion interface" in answer, answer
    assert daemon.since_mark() == []
    assert {r["reason"] for r in daemon.writes()} == {"api_unsupported"}


def test_a_limit_is_refused_when_only_notion_holds_the_schema_the_caller_saw(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.source(DS_MAIN)["properties"]["Extra"] = _p("eext", "Extra", "place")

    answer = daemon.call(op=DESTRUCTIVE, profile="owner", collection="example_db",
                         changes=[{"op": "change_type", "property": "Extra", "type": "url"}],
                         expected_schema_hash=_hash(fake))

    assert answer["code"] == "api_unsupported", answer
    assert fake.patches() == []


@pytest.mark.parametrize("change", [
    {"op": "add_options", "property": "Status", "options": RENAMED},
    {"op": "add_options", "property": "Stage", "options": [{"id": "st-a", "name": "Shut"}]},
])
def test_an_id_in_add_options_is_a_key_it_does_not_take(
    daemon: Daemon, fake: FakeNotion, change: dict
) -> None:
    """add_options adds: an option named by its id is not a rename the API cannot
    do, but a key the operation does not take."""
    answer = daemon.call(op=SAFE, profile="owner", collection="example_db",
                         changes=[change], expected_schema_hash=_hash(fake))
    assert answer["code"] == "invalid_value", answer
    assert "must be a list of {color, description" in answer["error"], answer
    assert fake.patches() == []


@pytest.mark.parametrize("group", [None, "", "  ", 5, False, ["To-do"], {"name": "To-do"}],
                         ids=repr)
@pytest.mark.parametrize("tool, change", [
    (SAFE, lambda group: {"op": "update_options", "property": "Stage",
                          "options": [{"id": "st-a", "color": "red", "group": group}]}),
    (SAFE, lambda group: {"op": "add_options", "property": "Stage",
                          "options": [{"name": "Shut", "group": group}]}),
    (SAFE, lambda group: _new_status(options=[{"name": "A", "group": group}])),
    (DESTRUCTIVE, lambda group: {"op": "change_type", "property": "Notes", "type": "status",
                                 "config": {"options": [{"name": "A", "group": group}]}}),
    ("create_database", lambda group: {"Name": {"title": {}}, "Phase": {
        "status": {"options": [{"name": "A", "group": group}]}}}),
], ids=["update_options", "add_options", "add_property", "change_type", "create_database"])
def test_a_group_that_is_no_name_is_refused_without_asking_notion(
    daemon: Daemon, fake: FakeNotion, tool: str, change: Callable[[object], dict], group: object
) -> None:
    """Notion takes no group but one the status holds; left out, the option stays where it is."""
    asked = {"parent": {"page_id": ROOT}, "title": "Fresh", "properties": change(group)} \
        if tool == "create_database" else {
            "collection": "example_db", "changes": [change(group)],
            "expected_schema_hash": _hash(fake)}

    answer = daemon.call(op=tool, profile="owner", **asked)

    assert (answer["ok"], answer["code"]) == (False, "invalid_value"), answer
    assert f"group {group!r}" in answer["error"] and "leave it out" in answer["error"], answer
    assert [path for method, path in daemon.since_mark() if method != "GET"] == []


@pytest.mark.parametrize("change", [
    {"op": "add_options", "property": "Stage",
     "options": [{"name": "Shut", "color": "red", "group": "to-DO"}]},
    # A group renamed in Notion is one the status holds.
    {"op": "add_options", "property": "Stage", "options": [{"name": "Held", "group": "Later"}]},
    _new_status(options=[{"name": "A", "group": "In progress"}]),
])
def test_what_the_api_does_with_a_status_is_sent(
    daemon: Daemon, fake: FakeNotion, change: dict
) -> None:
    answer = daemon.call(op=SAFE, profile="owner", collection="example_db",
                         changes=[change], expected_schema_hash=_hash(fake))
    assert answer["ok"] is True, answer


def test_describe_lists_what_the_api_cannot_do(daemon: Daemon) -> None:
    async def body(s):
        return _payload(await s.call("describe"))

    limits = _session(_config(daemon), body)["api_limits"]

    assert set(limits) == {"option_rename", "status_groups", "title", "place_conversion",
                           "property_order", "move", "hosted_file",
                           "database_icon_cover"}
    assert "not moved" in limits["move"]
