"""The options a select, multi_select or status holds: update_options changes
their colour, description and group, remove_options (destructive, a person
confirms) takes them away. A rename stays api_unsupported.

The daemon and its status property are those of `test_api_limits`. Every id,
name and value is invented.
"""

from __future__ import annotations

import json

import pytest
from fake_notion import FakeNotion
from test_api_limits import DESTRUCTIVE, SAFE, _hash, daemon  # noqa: F401 - fixture
from test_server_write import CALLER, _config, _payload, _session
from test_write_daemon import DS_MAIN, Daemon, fake, short_dir  # noqa: F401 - fixtures

CONFIRM = "anthropic/requiresUserInteraction"


def call(d: Daemon, notion: FakeNotion, op: str, *changes: dict) -> dict:
    return d.call(op=op, profile="owner", collection="example_db",
                  changes=list(changes), expected_schema_hash=_hash(notion))


def patches(notion: FakeNotion) -> list[object]:
    return [body for path, body in notion.patches() if path == f"/v1/data_sources/{DS_MAIN}"]


def stage(notion: FakeNotion) -> dict:
    return notion.source(DS_MAIN)["properties"]["Stage"]["status"]


def group_of(config: dict, option_id: str) -> str | None:
    return next((g["name"] for g in config["groups"] if option_id in g["option_ids"]), None)


def test_update_options_sends_the_complete_list_with_the_changes_by_id(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    assert call(daemon, fake, SAFE, {"op": "add_options", "property": "Stage",
                                     "options": [{"name": "Shut"}]})["ok"] is True
    answer = call(daemon, fake, SAFE,
                  {"op": "update_options", "property": "Stage", "options": [
                      {"name": " open ", "color": "red", "description": "Not begun",
                       "group": "later"}]},
                  {"op": "update_options", "property": "Status", "options": [
                      {"id": "opt-b", "color": "green"}]})

    assert answer["ok"] is True, answer
    shut = stage(fake)["options"][1]["id"]
    assert patches(fake)[-1] == {"properties": {
        # The options left alone go by id: an option left out would be removed.
        "estg": {"status": {"options": [
            {"id": "st-a", "color": "red", "description": "Not begun", "group": "later"},
            {"id": shut}]}},
        "ests": {"select": {"options": [{"id": "opt-a"}, {"id": "opt-b", "color": "green"}]}},
    }}
    held = stage(fake)
    assert held["options"][0]["color"] == "red"
    assert held["options"][0]["description"] == "Not begun"
    assert group_of(held, "st-a") == "Later" and group_of(held, shut) == "To-do"
    row = daemon.writes()[-1]
    assert (row["op"], row["state"]) == ("update_schema", "done")


def test_a_revert_of_update_options_puts_colour_description_and_group_back(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    first = call(daemon, fake, SAFE, {"op": "update_options", "property": "Stage", "options": [
        {"id": "st-a", "color": "red", "description": "Not begun", "group": "Later"}]})
    assert first["ok"] is True, first

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer["ok"] is True, answer
    assert patches(fake)[-1] == {"properties": {"estg": {"status": {"options": [
        {"id": "st-a", "color": "gray", "description": None, "group": "To-do"}]}}}}
    held = stage(fake)
    assert held["options"][0]["color"] == "gray"
    assert group_of(held, "st-a") == "To-do"


def test_remove_options_is_destructive_and_has_no_revert(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    removal = {"op": "remove_options", "property": "Status", "options": ["BETA"]}
    unconfirmed = call(daemon, fake, SAFE, removal)
    assert unconfirmed["code"] == "invalid_value", unconfirmed
    assert "update_schema_destructive" in unconfirmed["error"]
    assert patches(fake) == []

    answer = call(daemon, fake, DESTRUCTIVE, removal)

    assert answer["ok"] is True, answer
    assert patches(fake) == [{"properties": {"ests": {"select": {"options": [{"id": "opt-a"}]}}}}]
    live = fake.source(DS_MAIN)["properties"]["Status"]["select"]["options"]
    assert [o["name"] for o in live] == ["Alpha"]
    row = daemon.writes()[-1]
    assert (row["op"], row["state"]) == ("update_schema_destructive", "done")
    kept = json.loads(row["before_json"])["properties"]["ests"]["select"]["options"]
    assert {"id": "opt-b", "name": "Beta"}.items() <= kept[1].items()

    refused = daemon.call(op="revert", profile="owner", write_id=answer["write_id"])
    assert refused["code"] == "invalid_value", refused
    # The option comes back by add_options; the values of the pages do not.
    assert "add_options" in refused["error"] and "'Beta'" in refused["error"]
    assert "pages" in refused["error"]
    assert len(patches(fake)) == 1


@pytest.mark.parametrize(("op", "change", "code", "says"), [
    (SAFE, {"op": "update_options", "property": "Stage",
            "options": [{"name": "Ghost", "color": "red"}]}, "unknown_option", "Ghost"),
    (SAFE, {"op": "update_options", "property": "Stage",
            "options": [{"id": "st-a", "name": "Shut"}]}, "api_unsupported", "renamed"),
    (SAFE, {"op": "update_options", "property": "Stage",
            "options": [{"name": "Open", "group": "Parked"}]}, "api_unsupported", "group"),
    (SAFE, {"op": "update_options", "property": "Status",
            "options": [{"name": "Alpha", "group": "To-do"}]}, "invalid_value",
     "{id or name, color, description}"),
    (SAFE, {"op": "update_options", "property": "Stage",
            "options": [{"name": "Open"}]}, "invalid_value", "color"),
    (SAFE, {"op": "update_options", "property": "Stage", "options": [
        {"name": "Open", "color": "red"}, {"id": "st-a", "color": "blue"}]},
     "invalid_value", "twice"),
    (SAFE, {"op": "update_options", "property": "Notes",
            "options": [{"name": "x", "color": "red"}]}, "invalid_value", "select"),
    (DESTRUCTIVE, {"op": "remove_options", "property": "Status", "options": ["Ghost"]},
     "unknown_option", "Ghost"),
    (DESTRUCTIVE, {"op": "remove_options", "property": "Status", "options": []},
     "invalid_value", "names or ids"),
    (DESTRUCTIVE, {"op": "update_options", "property": "Stage",
                   "options": [{"name": "Open", "color": "red"}]}, "invalid_value", "loses nothing"),
])
def test_option_changes_refused_without_asking_notion(
    daemon: Daemon, fake: FakeNotion, op: str, change: dict, code: str, says: str  # noqa: F811
) -> None:
    answer = call(daemon, fake, op, change)
    assert answer["code"] == code, answer
    assert says in answer["error"], answer
    assert patches(fake) == []


def test_the_tools_say_what_they_do_with_options(daemon: Daemon) -> None:  # noqa: F811
    async def body(s):
        return await s.tools(), _payload(await s.call("describe"))

    tools, described = _session(_config(daemon), body, TROVE_PROFILE="owner",
                                TROVE_CALLER=CALLER)

    safe, destructive = tools["update_schema"], tools["update_schema_destructive"]
    assert "update_options" in (safe.description or "")
    assert not (safe.meta or {}).get(CONFIRM)
    text = destructive.description or ""
    assert (destructive.meta or {}).get(CONFIRM) is True
    assert "remove_options" in text and "add_options" in text and "pages" in text
    assert "option_rename" in described["api_limits"]
