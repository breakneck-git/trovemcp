"""Level `admin` through the daemon: the
schema of a collection, its database, its views, and the revert of each.

The daemon is that of `daemon.py`: a real socket, the sync's own
database, the fake Notion on 127.0.0.1. Every id, name and value is invented.
"""

from __future__ import annotations

import itertools
import json
import os
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from daemon import (
    DS_MAIN,
    DS_OTHER,
    DS_PEOPLE,
    MAIN,
    NOW,
    P1,
    PROFILES,
    Daemon,
    may_have_landed,
)
from fake_notion import FakeNotion, database_of
from test_server_write import CALLER, _config, _session
from test_write_broken_look import _logged

from trove.notion import REQUEST_S, SOURCE_NOT_FOUND, Stopped
from trove.sync import passes, writes_admin
from trove.sync.write_journal import LANDED_THEN_FAILED
from trove.version import schema_hash
from trove.write_base import (
    TEXT_OBJECTS_MAX,
)
from trove.write_protocol import ANSWER_CHARS_MAX, ANSWER_TIMEOUT_S

PROFILES_4 = PROFILES + """
[profiles.owner]
admin = ["example_db"]

[profiles.owner_and_people]
admin = ["example_db", "example_people"]

[profiles.keeper]
write = ["example_db"]
delete = ["example_db"]
"""


@pytest.fixture(name="daemon")
def admin_daemon(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    d = Daemon(short_dir, fake)
    d.profiles_path.write_text(PROFILES_4)
    yield d
    d.close()


def stored_hash(d: Daemon, ds_id: str = DS_MAIN) -> str:
    row = d.conn.execute("SELECT schema_json FROM data_sources WHERE id = ?", (ds_id,)).fetchone()
    return schema_hash(json.loads(row[0])["properties"])


# -- admin holds write and delete ----------------------------------------


def test_admin_on_a_collection_writes_and_trashes_its_pages(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = daemon.call(profile="owner", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Done": True})
    assert answer["ok"] is True, answer

    answer = daemon.call(op="trash_page", profile="owner", page_id=P1)
    assert answer["ok"] is True, answer
    assert fake.page(P1)["in_trash"] is True


# -- update_schema -------------------------------------


LONG = "x" * 500_000


def schema_call(d: Daemon, changes: list[dict], *, profile: str = "owner",
                op: str = "update_schema", **request: object) -> dict:
    request.setdefault("expected_schema_hash", stored_hash(d))
    return d.call(op=op, profile=profile, collection="example_db", changes=changes, **request)


def source_patches(fake: FakeNotion) -> list[object]:
    return [body for path, body in fake.patches() if path == f"/v1/data_sources/{DS_MAIN}"]


def test_update_schema_patches_the_data_source_and_writes_it_through(
    daemon: Daemon, fake: FakeNotion
) -> None:
    before = stored_hash(daemon)
    answer = schema_call(daemon, [
        {"op": "add_property", "name": "Size", "type": "number",
         "config": {"format": "percent"}},
        {"op": "rename_property", "property": "Notes", "name": "Remarks"},
        {"op": "add_options", "property": "Status", "options": [
            {"name": "Gamma", "color": "green"}]},
        {"op": "set_config", "property": "Total", "config": {"expression": "2 + 2"}},
        {"op": "set_title", "title": "Examples"},
        {"op": "set_icon", "icon": "🧪"},
    ])

    assert answer["ok"] is True, answer
    assert source_patches(fake) == [{
        "properties": {
            "Size": {"number": {"format": "percent"}},
            "enot": {"name": "Remarks"},
            # The complete list: the options held, by id, and the new one.
            "ests": {"select": {"options": [
                {"id": "opt-a"}, {"id": "opt-b"}, {"name": "Gamma", "color": "green"}]}},
            "etot": {"formula": {"expression": "2 + 2"}},
        },
        "title": [{"type": "text", "text": {"content": "Examples"}}],
        "icon": {"type": "emoji", "emoji": "🧪"},
    }]
    live = fake.source(DS_MAIN)["properties"]
    assert [o["name"] for o in live["Status"]["select"]["options"]] == ["Alpha", "Beta", "Gamma"]
    # Written through: the next describe and update_schema see the new schema.
    assert stored_hash(daemon) == answer["schema_hash"] != before
    assert answer["schema_hash"] == schema_hash(live)
    assert answer["db_fresh"] is True
    assert "Remarks" in answer["schema"] and "Notes" not in answer["schema"]
    assert answer["diff"]["Notes"][1]["name"] == "Remarks"
    assert answer["diff"]["Size"][0] is None

    (row,) = daemon.writes()
    assert row["state"] == "done" and row["op"] == "update_schema"
    assert row["target_kind"] == "data_source" and row["target_id"] == DS_MAIN
    assert row["collection"] == "example_db" and row["profile"] == "owner"
    assert row["version_before"] == before and row["version_after"] == answer["schema_hash"]
    kept = json.loads(row["before_json"])
    assert kept["properties"]["enot"]["name"] == "Notes"
    assert kept["properties"]["etot"]["formula"] == {"expression": "1 + 1"}
    assert kept["title"] == [] and kept["icon"] is None


@pytest.mark.parametrize("asked", [
    lambda d: {"op": "update_schema", "expected_schema_hash": stored_hash(d), "changes": [
        {"op": "add_property", "name": "Long", "type": "formula",
         "config": {"expression": LONG}}]},
    lambda d: {"op": "update_database", "description": "\u5b57" * 170_000},
    lambda d: {"op": "create_view", "name": "Open", "type": "table",
               "filter": {"property": "Notes", "rich_text": {"contains": LONG}}},
], ids=["update_schema", "update_database", "create_view"])
def test_a_request_longer_than_notion_takes_is_refused_unsent(
    daemon: Daemon, asked: Callable[[Daemon], dict]
) -> None:
    answer = daemon.call(profile="owner", collection="example_db", **asked(daemon))

    assert answer["code"] == "invalid_value", str(answer)[:300]
    assert "500000 bytes" in answer["error"] and daemon.sent() == [], str(answer)[:300]


@pytest.mark.parametrize("asked", [
    {"op": "update_schema", "changes": [
        {"op": "add_property", "name": "Extra", "config": {"type": "checkbox"}}]},
    {"op": "update_schema_destructive", "changes": [
        {"op": "delete_property", "property": "Points"}]},
    {"op": "update_database", "is_locked": True},
    {"op": "trash_database"},
    {"op": "restore_database"},
    {"op": "create_view", "name": "Open", "type": "table"},
], ids=lambda asked: asked["op"])
def test_a_404_of_the_collection_says_what_to_look_at(
    daemon: Daemon, fake: FakeNotion, asked: dict
) -> None:
    """Each looks at the data source of the collection before it writes."""
    if asked["op"].startswith("update_schema"):
        asked = {**asked, "expected_schema_hash": stored_hash(daemon)}
    fake.fail(f"/v1/data_sources/{DS_MAIN}$", 404, 1, code="object_not_found")

    answer = daemon.call(profile="owner", collection="example_db", **asked)

    assert answer["code"] == "notion_error", answer
    assert SOURCE_NOT_FOUND in answer["error"], answer
    assert (fake.posts(), fake.patches()) == ([], [])


def test_update_schema_at_another_hash_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.source(DS_MAIN)["properties"]["Extra"] = {
        "id": "eext", "name": "Extra", "type": "checkbox", "checkbox": {}}
    answer = schema_call(daemon, [{"op": "rename_property", "property": "Notes",
                                   "name": "Remarks"}])

    assert answer["code"] == "version_conflict", answer
    assert "Extra" in answer["error"]
    assert source_patches(fake) == []
    assert daemon.writes()[0]["state"] == "refused"


def test_update_schema_needs_admin(daemon: Daemon, fake: FakeNotion) -> None:
    answer = schema_call(daemon, [{"op": "set_title", "title": "x"}], profile="keeper")
    assert answer["code"] == "forbidden", answer
    assert "admin" in answer["error"]
    assert source_patches(fake) == []


@pytest.mark.parametrize(("change", "says"), [
    ({"op": "add_property", "name": "Amount", "type": "number"}, "already"),
    ({"op": "add_property", "name": "Press", "type": "button"}, "button"),
    ({"op": "rename_property", "property": "Notes", "name": "Amount"}, "already"),
    ({"op": "rename_property", "property": "Ghost", "name": "x"}, "Ghost"),
    ({"op": "add_options", "property": "Amount", "options": [{"name": "x"}]}, "select"),
    ({"op": "add_options", "property": "Status", "options": [{"name": " alpha "}]}, "already"),
    ({"op": "set_config", "property": "Status", "config": {"options": []}}, "add_options"),
    ({"op": "set_config", "property": "Owner", "config": {
        "data_source_id": DS_OTHER, "type": "single_property", "single_property": {}}},
     "update_schema_destructive"),
    ({"op": "delete_property", "property": "Notes"}, "update_schema_destructive"),
    ({"op": "change_type", "property": "Notes", "type": "number"}, "update_schema_destructive"),
    ({"op": "drop_everything"}, "drop_everything"),
    ({"op": "rename_property", "property": "Notes", "name": "A", "type": "number"},
     "rename_property takes no type"),
])
def test_update_schema_refuses_what_it_does_not_do(
    daemon: Daemon, fake: FakeNotion, change: dict, says: str
) -> None:
    answer = schema_call(daemon, [change])
    assert answer["ok"] is False, answer
    assert answer["code"] in ("invalid_value", "unknown_property"), answer
    assert says in answer["error"]
    assert source_patches(fake) == []


SAFE, DESTRUCTIVE = "update_schema", "update_schema_destructive"


@pytest.mark.parametrize("wrong", [{}, []], ids=["an object", "a list"])
@pytest.mark.parametrize(("op", "change", "says"), [
    (SAFE, lambda v: {"op": "add_property", "name": "R", "type": "relation",
                      "config": {"data_source_id": DS_MAIN, "type": v}}, "relation R"),
    (SAFE, lambda v: {"op": "set_config", "property": "Owner", "config": {"type": v}},
     "relation Owner"),
    (DESTRUCTIVE, lambda v: {"op": "set_config", "property": "Owner", "config": {"type": v}},
     "relation Owner"),
    (DESTRUCTIVE, lambda v: {"op": "set_config", "property": "Owner",
                             "config": {"data_source_id": v}}, "relation Owner"),
    (DESTRUCTIVE, lambda v: {"op": "change_type", "property": "Notes", "type": "relation",
                             "config": {"type": v}}, "relation Notes"),
    (SAFE, lambda v: {"op": "update_options", "property": "Status",
                      "options": [{"id": v, "color": "red"}]}, "options of Status"),
], ids=["mode of a new relation", "mode", "mode, destructive", "target", "mode of a new type",
        "id of an option"])
def test_a_schema_change_with_another_type_where_a_text_goes_is_refused(
    daemon: Daemon, fake: FakeNotion, op: str, change: Callable[[object], dict], says: str,
    wrong: object,
) -> None:
    answer = schema_call(daemon, [change(wrong)], op=op, profile="owner_and_people")

    assert answer["code"] == "invalid_value", answer
    assert says in answer["error"], answer
    assert source_patches(fake) == []


def _changes(*changes: dict, op: str = SAFE) -> Callable[[Daemon], dict]:
    return lambda d: {"op": op, "collection": "example_db", "changes": list(changes),
                      "expected_schema_hash": stored_hash(d)}


def _on_the_view(**request: object) -> Callable[[Daemon], dict]:
    return lambda d: {"op": "update_view", "view_id": views_of(d.fake)[0]["id"], **request}


def _on_the_collection(op: str, **request: object) -> Callable[[Daemon], dict]:
    return lambda _d: {"op": op, "collection": "example_db", **request}


@pytest.mark.parametrize(("asked", "says"), [
    (_changes(), "changes must be a list of {op: ..., ...}"),
    (_changes({"op": "set_title", "title": "A"}, {"op": "set_title", "title": "B"}),
     "set_title is given twice"),
    (_changes({"op": "set_icon", "icon": None}, {"op": "set_icon", "icon": None}),
     "set_icon is given twice"),
    (_changes({"op": "set_title"}), ("title must be the name of the database: a text, "
      "and not an empty one")),
    (_changes({"op": "rename_property", "name": "A"}),
     "property must be a property name or id"),
    (_changes({"op": "add_property", "name": " ", "type": "number"}),
     "add_property takes a name"),
    (_changes({"op": "add_property", "name": "Size"}), "add_property 'Size' takes a type"),
    (_changes({"op": "rename_property", "property": "Notes", "name": " "}),
     "rename_property of Notes takes the new name"),
    (_changes({"op": "change_type", "property": "Notes"}, op=DESTRUCTIVE),
     "change_type of Notes takes the new type"),
    (_on_the_collection("create_view", name="Open", type="table", position="start"),
     "position must be {type: start|end|after_view}"),
    (_on_the_collection("update_database", description=5), "description must be text"),
    (_on_the_view(name=" "), "name of a view must be a text, and not an empty one"),
], ids=["no changes", "two titles", "two icons", "no title", "no property", "no name", "no type",
        "no new name", "no new type", "position", "description", "name of a view"])
def test_a_request_that_misses_what_it_is_of_is_told_what_to_give(
    daemon: Daemon, asked: Callable[[Daemon], dict], says: str
) -> None:
    answer = daemon.call(profile="owner", **asked(daemon))

    assert (answer["code"], answer["error"]) == ("invalid_value", f"invalid_value: {says}")
    assert daemon.sent() == []


@pytest.mark.parametrize("over", [0, 1], ids=["to the limit", "one past it"])
def test_options_are_added_up_to_as_many_as_notion_takes(
    daemon: Daemon, fake: FakeNotion, over: int
) -> None:
    held = len(fake.source(DS_MAIN)["properties"]["Status"]["select"]["options"])
    new = [{"name": f"Option {n}"} for n in range(100 - held + over)]

    answer = schema_call(daemon, [{"op": "add_options", "property": "Status", "options": new}])

    now = len(fake.source(DS_MAIN)["properties"]["Status"]["select"]["options"])
    if over:
        assert answer["code"] == "invalid_value", answer
        assert "Status would hold 101 options; Notion takes at most 100" in answer["error"]
        assert (now, source_patches(fake)) == (held, [])
    else:
        assert answer["ok"] is True, answer
        assert now == 100


@pytest.mark.parametrize("spelled", [DS_PEOPLE.replace("-", ""), DS_PEOPLE.upper(),
                                     f"{{{DS_PEOPLE}}}"],
                         ids=["no dashes", "capitals", "braces"])
def test_a_relation_pointed_where_it_points_is_the_safe_change_in_any_spelling(
    daemon: Daemon, fake: FakeNotion, spelled: str
) -> None:
    change = {"op": "set_config", "property": "Owner", "config": {"data_source_id": spelled}}

    refused = schema_call(daemon, [change], op=DESTRUCTIVE, profile="owner_and_people")
    assert refused["code"] == "invalid_value" and "loses nothing" in refused["error"], refused
    assert source_patches(fake) == []

    # The answer to the PATCH is lost: the read after it finds the target it asked for.
    fake.fail(SOURCE, 503, times=1, method="PATCH", applied=True)
    answer = schema_call(daemon, [change], profile="owner_and_people")
    assert answer["ok"] is True, answer
    assert source_patches(fake) == [
        {"properties": {"eown": {"relation": {"data_source_id": DS_PEOPLE}}}}]


def test_two_changes_of_one_property_are_refused(daemon: Daemon, fake: FakeNotion) -> None:
    answer = schema_call(daemon, [
        {"op": "rename_property", "property": "Notes", "name": "A"},
        {"op": "rename_property", "property": "enot", "name": "B"},
    ])
    assert answer["code"] == "invalid_value", answer
    assert source_patches(fake) == []


def test_update_schema_dry_run_sends_nothing(daemon: Daemon, fake: FakeNotion) -> None:
    answer = schema_call(daemon, [{"op": "rename_property", "property": "Notes",
                                   "name": "Remarks"}], dry_run=True)
    assert list(answer) == ["ok", "dry_run", "write_id", "schema_hash", "notion_request"]
    assert answer["ok"] is True and answer["dry_run"] is True, answer
    assert answer["notion_request"] == {
        "method": "PATCH", "path": f"/v1/data_sources/{DS_MAIN}",
        "body": {"properties": {"enot": {"name": "Remarks"}}},
    }
    assert source_patches(fake) == []
    assert daemon.writes()[0]["state"] == "dry_run"


def test_a_lost_answer_to_a_schema_write_that_landed_is_done(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(f"/v1/data_sources/{DS_MAIN}$", 502, 1, method="PATCH", applied=True)
    answer = schema_call(daemon, [{"op": "rename_property", "property": "Notes",
                                   "name": "Remarks"}])
    assert answer["ok"] is True, answer
    assert len(source_patches(fake)) == 1
    assert daemon.writes()[0]["state"] == "done"


def test_a_lost_answer_to_a_schema_write_that_did_not_land_is_failed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(f"/v1/data_sources/{DS_MAIN}$", 502, 1, method="PATCH")
    answer = schema_call(daemon, [{"op": "rename_property", "property": "Notes",
                                   "name": "Remarks"}])
    assert answer["code"] == "notion_error", answer
    assert "did not land" in answer["error"]
    assert len(source_patches(fake)) == 1
    assert daemon.writes()[0]["state"] == "failed"


def test_a_lost_answer_and_a_failed_read_is_unknown(daemon: Daemon, fake: FakeNotion) -> None:
    fake.fail(f"/v1/data_sources/{DS_MAIN}$", 502, 1, method="PATCH", applied=True)
    fake.fail(f"/v1/data_sources/{DS_MAIN}$", 404, 1, method="GET", after=1)
    answer = schema_call(daemon, [{"op": "rename_property", "property": "Notes",
                                   "name": "Remarks"}])
    assert answer["code"] == "outcome_unknown", answer
    assert daemon.writes()[0]["state"] == "unknown"


# -- update_schema_destructive ------------------------------


def test_destructive_changes_delete_and_change_type(daemon: Daemon, fake: FakeNotion) -> None:
    answer = schema_call(daemon, [
        {"op": "delete_property", "property": "Site"},
        {"op": "change_type", "property": "Notes", "type": "number",
         "config": {"format": "number"}},
    ], op="update_schema_destructive")

    assert answer["ok"] is True, answer
    assert source_patches(fake) == [{"properties": {
        "eurl": None, "enot": {"number": {"format": "number"}}}}]
    live = fake.source(DS_MAIN)["properties"]
    assert "Site" not in live and live["Notes"]["type"] == "number"
    (row,) = daemon.writes()
    assert row["op"] == "update_schema_destructive" and row["state"] == "done"
    assert json.loads(row["before_json"])["properties"]["eurl"]["type"] == "url"


def test_a_relation_points_elsewhere_only_by_the_destructive_change(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A relation's target, or two-way into one-way, loses its values
    or its other side — set_config of update_schema_destructive, a person confirms.
    Owner is two-way: its other side leaves example_people, where the level admin
    is needed too."""
    config = {"data_source_id": DS_OTHER, "type": "single_property", "single_property": {}}
    answer = schema_call(daemon, [{"op": "set_config", "property": "Owner", "config": config}],
                         op="update_schema_destructive", profile="owner_and_people")
    assert answer["ok"] is True, answer
    assert source_patches(fake) == [{"properties": {"eown": {"relation": config}}}]
    assert fake.source(DS_MAIN)["properties"]["Owner"]["relation"]["data_source_id"] == DS_OTHER


def test_a_two_way_relation_points_elsewhere_only_with_admin_on_its_other_side(
    daemon: Daemon, fake: FakeNotion
) -> None:
    config = {"data_source_id": DS_OTHER, "type": "single_property", "single_property": {}}
    answer = schema_call(daemon, [{"op": "set_config", "property": "Owner", "config": config}],
                         op="update_schema_destructive")
    assert answer["code"] == "forbidden" and "example_people" in answer["error"], answer
    assert source_patches(fake) == []
    assert fake.source(DS_MAIN)["properties"]["Owner"]["relation"]["data_source_id"] == DS_PEOPLE


# The mode of a relation is the shape of its config: single_property or
# dual_property, `type` optional. Two-way into one-way by either shape is destructive.
TO_ONE_WAY = [
    {"data_source_id": DS_PEOPLE, "single_property": {}},
    {"data_source_id": DS_PEOPLE, "type": "single_property", "single_property": {}},
]


@pytest.mark.parametrize("config", TO_ONE_WAY)
def test_a_two_way_relation_into_one_way_is_not_the_safe_change(
    daemon: Daemon, fake: FakeNotion, config: dict
) -> None:
    answer = schema_call(daemon, [{"op": "set_config", "property": "Owner", "config": config}])
    assert answer["code"] == "invalid_value", answer
    assert "update_schema_destructive" in answer["error"]
    assert source_patches(fake) == []
    assert fake.source(DS_MAIN)["properties"]["Owner"]["relation"]["type"] == "dual_property"


@pytest.mark.parametrize("op", ["update_schema", "update_schema_destructive"])
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("change", [
    {"op": ["x"], "property": "Notes"},
    {"op": {"a": 1}, "property": "Notes"},
    {"op": None, "property": "Notes"},
    {"property": "Notes"},
])
def test_a_change_whose_op_is_not_a_string_is_refused_before_notion_is_asked(
    daemon: Daemon, fake: FakeNotion, change: dict, dry_run: bool, op: str
) -> None:
    asked = len(fake.requests)

    # A schema other than the one Trove holds: past the entry of the call the
    # changes are looked at only on the schema read from Notion.
    answer = schema_call(daemon, [change], op=op, dry_run=dry_run,
                         expected_schema_hash="not-the-held-one")

    assert answer["code"] == "invalid_value" and "no change" in answer["error"], answer
    assert fake.requests[asked:] == []


def test_a_name_that_is_an_id_only_in_the_schema_read_from_notion_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Trove's schema is behind the one the caller saw: the change is looked at on
    the schema read from Notion, where `efrs` is the id of a property."""
    fake.source(DS_MAIN)["properties"]["Fresh"] = {"id": "efrs", "name": "Fresh",
                                                   "type": "rich_text", "rich_text": {}}
    live = schema_hash(fake.source(DS_MAIN)["properties"])
    assert live != stored_hash(daemon)
    daemon.mark = len(fake.requests)

    answer = schema_call(daemon, [{"op": "add_property", "name": "efrs", "type": "number"}],
                         expected_schema_hash=live)

    assert answer["code"] == "invalid_value", answer
    assert "'Fresh'" in answer["error"], answer
    assert daemon.sent() == []


@pytest.mark.parametrize("op", ["update_schema", "update_schema_destructive"])
def test_a_property_named_by_the_id_of_another_is_refused(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    """`ests` is the id of Status and the name of another property."""
    fake.source(DS_MAIN)["properties"]["ests"] = {"id": "eamb", "name": "ests",
                                                  "type": "rich_text", "rich_text": {}}
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, NOW)
    asked = len(fake.requests)

    answer = schema_call(daemon, [{"op": "rename_property", "property": "ests",
                                   "name": "Renamed"}], op=op)

    assert answer["code"] == "invalid_value", answer
    assert "'Status'" in answer["error"] and "eamb" in answer["error"], answer
    assert fake.requests[asked:] == []


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("name, meant", [
    ("title", "the title property"),
    ("ests", "'Status'"),
], ids=["title", "an id"])
def test_a_property_added_under_a_name_notion_reads_as_an_id_is_refused_before_notion(
    daemon: Daemon, fake: FakeNotion, name: str, meant: str, dry_run: bool
) -> None:
    """Notion reads a key of the properties it is sent as a name or an id, and the
    title property's id is `title`: the new property would change that one."""
    asked = len(fake.requests)

    answer = schema_call(daemon, [{"op": "add_property", "name": name, "type": "rich_text"}],
                         dry_run=dry_run)

    assert answer["code"] == "invalid_value", answer
    assert name in answer["error"] and meant in answer["error"], answer
    assert fake.requests[asked:] == []


@pytest.mark.parametrize("op", ["update_schema", "update_schema_destructive"])
@pytest.mark.parametrize("config", [
    {"database_id": "00000000-0000-4000-8000-0000000000d9", "single_property": {}},
    {"database_id": "00000000-0000-4000-8000-0000000000d9"},
])
def test_a_relation_config_takes_only_its_target_and_mode(
    daemon: Daemon, fake: FakeNotion, config: dict, op: str
) -> None:
    """A relation is pointed by data_source_id: any other key, database_id
    too, is refused before it could point the relation elsewhere unconfirmed."""
    owner = fake.source(DS_MAIN)["properties"]["Owner"]
    owner["relation"] = {"data_source_id": DS_PEOPLE, "type": "single_property",
                         "single_property": {}}
    with daemon.conn:  # the schema Trove holds is the one-way relation too
        row = daemon.conn.execute("SELECT schema_json FROM data_sources WHERE id = ?",
                                  (DS_MAIN,)).fetchone()
        held = json.loads(row[0])
        held["properties"]["Owner"]["relation"] = dict(owner["relation"])
        daemon.conn.execute("UPDATE data_sources SET schema_json = ? WHERE id = ?",
                            (json.dumps(held), DS_MAIN))
    answer = schema_call(daemon, [{"op": "set_config", "property": "Owner", "config": config}],
                         op=op)
    assert answer["code"] == "invalid_value", answer
    assert "database_id" in answer["error"]
    assert source_patches(fake) == []


@pytest.mark.parametrize("config", TO_ONE_WAY)
def test_a_two_way_relation_into_one_way_is_the_destructive_change(
    daemon: Daemon, fake: FakeNotion, config: dict
) -> None:
    answer = schema_call(daemon, [{"op": "set_config", "property": "Owner", "config": config}],
                         op="update_schema_destructive", profile="owner_and_people")
    assert answer["ok"] is True, answer
    assert source_patches(fake) == [{"properties": {"eown": {"relation": config}}}]


@pytest.mark.parametrize(("change", "says"), [
    ({"op": "set_config", "property": "Total", "config": {"expression": "3"}}, "update_schema"),
    ({"op": "set_config", "property": "Owner", "config": {"data_source_id": DS_PEOPLE}},
     "update_schema"),
    ({"op": "delete_property", "property": "Name"}, "title"),
    ({"op": "change_type", "property": "Name", "type": "rich_text"}, "title"),
    ({"op": "change_type", "property": "Notes", "type": "title"}, "title"),
    ({"op": "rename_property", "property": "Notes", "name": "x"}, "update_schema"),
])
def test_destructive_refuses_the_title_and_the_rest(
    daemon: Daemon, fake: FakeNotion, change: dict, says: str
) -> None:
    answer = schema_call(daemon, [change], op="update_schema_destructive")
    assert answer["code"] == ("api_unsupported" if says == "title" else "invalid_value"), answer
    assert says in answer["error"]
    assert source_patches(fake) == []


# -- revert of the schema -------------------------------------------------


def test_revert_puts_back_names_configuration_title_and_icon(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.source(DS_MAIN)["icon"] = {"type": "emoji", "emoji": "📦"}
    fake.source(DS_MAIN)["title"] = [{"type": "text", "text": {"content": "Old"},
                                      "plain_text": "Old", "annotations": {"bold": True},
                                      "href": None}]
    first = schema_call(daemon, [
        {"op": "rename_property", "property": "Notes", "name": "Remarks"},
        {"op": "set_config", "property": "Total", "config": {"expression": "2 + 2"}},
        {"op": "set_title", "title": "New"},
        {"op": "set_icon", "icon": None},
    ])
    assert first["ok"] is True, first

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer["ok"] is True, answer
    assert source_patches(fake)[-1] == {
        "properties": {"enot": {"name": "Notes"}, "etot": {"formula": {"expression": "1 + 1"}}},
        "title": [{"type": "text", "text": {"content": "Old", "link": None},
                   "annotations": {"bold": True}}],
        "icon": {"type": "emoji", "emoji": "📦"},
    }
    live = fake.source(DS_MAIN)
    assert "Notes" in live["properties"] and live["icon"]["emoji"] == "📦"
    rows = daemon.writes()
    assert rows[-1]["op"] == "revert" and rows[-1]["state"] == "done"
    assert rows[-1]["target_kind"] == "data_source"
    assert rows[0]["reverted_by"] == rows[-1]["id"]
    assert stored_hash(daemon) == answer["schema_hash"]

    # The revert of a revert writes the change again.
    again = daemon.call(op="revert", profile="owner", write_id=answer["write_id"])
    assert again["ok"] is True, again
    assert "Remarks" in fake.source(DS_MAIN)["properties"]


def lose_the_answer(fake: FakeNotion, *, applied: bool) -> None:
    """The answer to the next PATCH of the data source is lost; whether the write
    behind it was carried out."""
    fake.fail(f"/v1/data_sources/{DS_MAIN}$", 502, times=1, method="PATCH", applied=applied)


def told_whether_it_landed(d: Daemon, answer: dict, *, applied: bool) -> None:
    assert answer["ok"] is applied, answer
    if not applied:
        assert "did not land" in answer["error"], answer
    assert d.writes()[-1]["state"] == ("done" if applied else "failed")


@pytest.mark.parametrize("applied", [True, False], ids=["landed", "not landed"])
@pytest.mark.parametrize("change", [
    {"op": "rename_property", "property": "Notes", "name": "Remarks"},
    {"op": "set_config", "property": "Total", "config": {"expression": "2 + 2"}},
    {"op": "set_title", "title": "New"},
    {"op": "set_icon", "icon": "🧪"},
], ids=lambda change: change["op"])
def test_a_lost_answer_of_a_revert_of_a_schema_is_ok_only_where_it_landed(
    daemon: Daemon, fake: FakeNotion, change: dict, applied: bool
) -> None:
    first = schema_call(daemon, [change])
    assert first["ok"] is True, first
    lose_the_answer(fake, applied=applied)

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    told_whether_it_landed(daemon, answer, applied=applied)
    assert (daemon.writes()[0]["reverted_by"] is not None) is applied
    assert len(source_patches(fake)) == 2


@pytest.mark.parametrize("applied", [True, False], ids=["landed", "not landed"])
def test_a_lost_answer_of_a_change_of_type_is_ok_only_where_it_landed(
    daemon: Daemon, fake: FakeNotion, applied: bool
) -> None:
    lose_the_answer(fake, applied=applied)

    answer = schema_call(daemon, [{"op": "change_type", "property": "Notes", "type": "number"}],
                         op="update_schema_destructive")

    told_whether_it_landed(daemon, answer, applied=applied)
    assert len(source_patches(fake)) == 1


RENAMED = {"op": "rename_property", "property": "Notes", "name": "Remarks"}
RECOLOURED = {"op": "update_options", "property": "Status",
              "options": [{"id": "opt-b", "color": "green"}]}


@pytest.mark.parametrize("change", [RENAMED, RECOLOURED], ids=lambda change: change["op"])
def test_a_property_or_an_option_deleted_since_stops_the_revert_of_its_change(
    daemon: Daemon, fake: FakeNotion, change: dict
) -> None:
    first = schema_call(daemon, [change])
    assert first["ok"] is True, first
    held = fake.source(DS_MAIN)["properties"]
    if change is RENAMED:
        del held["Remarks"]
    else:
        options = held["Status"]["select"]["options"]
        options[:] = [o for o in options if o["id"] != "opt-b"]

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer["code"] == "version_conflict", answer
    assert len(source_patches(fake)) == 1


@pytest.mark.parametrize("gone", ["before", "now"])
@pytest.mark.parametrize(("change", "says"), [
    (RENAMED, "the journal holds no property enot to put back"),
    (RECOLOURED, "option opt-b is not held now: nothing to put back"),
], ids=["property", "option"])
def test_a_schema_row_that_names_what_is_not_there_is_refused_and_nothing_is_sent(
    daemon: Daemon, fake: FakeNotion, change: dict, says: str, gone: str
) -> None:
    """What the row changed is not in what it kept from before, or not in the schema
    though that is at the version the row gives: no value to put back, or nowhere."""
    first = schema_call(daemon, [change])
    assert first["ok"] is True, first
    row = daemon.writes()[0]
    before, version = json.loads(row["before_json"]), row["version_after"]
    held = fake.source(DS_MAIN)["properties"] if gone == "now" else before["properties"]
    if change is RENAMED:
        del held["Remarks" if gone == "now" else "enot"]
    else:
        select = held["Status" if gone == "now" else "ests"]["select"]
        select["options"] = [o for o in select["options"] if o["id"] != "opt-b"]
    if gone == "now":
        version = schema_hash(held)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET before_json = ?, version_after = ? WHERE id = ?",
                            (json.dumps(before), version, row["id"]))

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer["code"] == "invalid_value", answer
    assert says in answer["error"], answer
    assert len(source_patches(fake)) == 1


@pytest.mark.parametrize(("changes", "op", "says"), [
    ([{"op": "add_property", "name": "Size", "type": "number"}], "update_schema",
     "update_schema_destructive"),
    ([{"op": "add_options", "property": "Status", "options": [{"name": "Gamma"}]}],
     "update_schema", "by hand in Notion"),
    ([{"op": "delete_property", "property": "Site"}], "update_schema_destructive",
     "by hand"),
])
def test_revert_refuses_what_would_lose_or_cannot_bring_back_data(
    daemon: Daemon, fake: FakeNotion, changes: list[dict], op: str, says: str
) -> None:
    first = schema_call(daemon, changes, op=op)
    assert first["ok"] is True, first
    patches = len(source_patches(fake))

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer["code"] == "invalid_value", answer
    assert says in answer["error"]
    assert len(source_patches(fake)) == patches
    assert daemon.writes()[0]["reverted_by"] is None


def test_revert_of_a_schema_changed_since_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first = schema_call(daemon, [{"op": "rename_property", "property": "Notes",
                                  "name": "Remarks"}])
    fake.source(DS_MAIN)["properties"]["Extra"] = {
        "id": "eext", "name": "Extra", "type": "checkbox", "checkbox": {}}

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer["code"] == "version_conflict", answer
    assert len(source_patches(fake)) == 1


@pytest.mark.parametrize(("change", "key", "edited"), [
    ({"op": "set_title", "title": "Ours"}, "title",
     [{"type": "text", "text": {"content": "Edited"}, "plain_text": "Edited",
       "annotations": {}, "href": None}]),
    ({"op": "set_icon", "icon": "🌱"}, "icon", {"type": "emoji", "emoji": "🌵"}),
    ({"op": "set_icon", "icon": "🌱"}, "icon", None),
], ids=["title", "icon", "icon cleared"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_revert_of_a_schema_leaves_a_title_or_an_icon_edited_since(
    daemon: Daemon, fake: FakeNotion, change: dict, key: str, edited: object, dry_run: bool
) -> None:
    """No hash of a schema shows them: they are compared with what the write left."""
    first = schema_call(daemon, [change])
    assert first["ok"] is True, first
    fake.source(DS_MAIN)[key] = edited

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"],
                         dry_run=dry_run)

    assert answer.get("code") == "version_conflict", answer
    assert key in answer["error"]
    assert len(source_patches(fake)) == 1
    assert fake.source(DS_MAIN)[key] == edited
    rows = daemon.writes()
    assert rows[-1]["state"] == "refused" and rows[0]["reverted_by"] is None


def test_revert_of_a_title_edited_since_is_a_conflict_before_it_is_planned(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The title held before the write is too long to put back, which the plan of a
    revert refuses: what someone edited since is told first."""
    fake.source(DS_MAIN)["title"] = words(*["a"] * (TEXT_OBJECTS_MAX + 1))
    first = schema_call(daemon, [{"op": "set_title", "title": "Ours"}])
    assert first["ok"] is True, first
    fake.source(DS_MAIN)["title"] = words("Edited")

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer.get("code") == "version_conflict", answer


def words(*parts: str, **annotations: bool) -> list[dict]:
    """A title as Notion gives it, a chunk to each of `parts`."""
    return [{"type": "text", "text": {"content": part, "link": None}, "plain_text": part,
             "annotations": annotations, "href": None} for part in parts]


def once_patched(fake: FakeNotion, edit: Callable[[], object]) -> None:
    """Someone makes `edit` in Notion once a PATCH is answered, before the first read
    after it."""
    made: list[bool] = []

    def passes() -> None:
        if fake.patches() and not made:
            made.append(True)
            edit()

    fake.slow("GET", passes)


def edit_after_patch(fake: FakeNotion, held: dict, key: str, edited: object) -> None:
    """Someone sets `key` of `held` so (`once_patched`)."""
    once_patched(fake, lambda: held.update({key: edited}))


def renamed(fake: FakeNotion, pid: str, name: str) -> None:
    """The property `pid` of the collection is renamed in Notion."""
    source = fake.source(DS_MAIN)
    source["properties"] = {
        (name if prop["id"] == pid else held): {**prop, "name": name} if prop["id"] == pid
        else prop for held, prop in source["properties"].items()}


def answer_patch_as(fake: FakeNotion, shown: dict) -> None:
    """The next PATCH of the data source is carried out and answered with `shown`."""
    fake.fail(rf"/data_sources/{DS_MAIN}$", 200, times=1, method="PATCH", applied=True,
              raw=json.dumps(shown).encode())


@pytest.mark.parametrize(("change", "key", "edited"), [
    ({"op": "set_title", "title": "Ours"}, "title", words("Edited")),
    ({"op": "set_icon", "icon": "🌱"}, "icon", {"type": "emoji", "emoji": "🌵"}),
    ({"op": "set_icon", "icon": "🌱"}, "icon", None),
], ids=["title", "icon", "icon cleared"])
def test_revert_of_a_schema_leaves_an_edit_made_before_the_write_was_read_back(
    daemon: Daemon, fake: FakeNotion, change: dict, key: str, edited: object
) -> None:
    """The row keeps what the write left, not what the read after it found."""
    edit_after_patch(fake, fake.source(DS_MAIN), key, edited)
    first = schema_call(daemon, [change])
    assert first["ok"] is True, first
    assert fake.source(DS_MAIN)[key] == edited

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer.get("code") == "version_conflict", answer
    assert key in answer["error"]
    assert len(source_patches(fake)) == 1
    assert fake.source(DS_MAIN)[key] == edited


def test_a_title_only_formatted_before_it_was_read_back_is_reverted(
    daemon: Daemon, fake: FakeNotion
) -> None:
    edit_after_patch(fake, fake.source(DS_MAIN), "title", words("Ou", "rs", bold=True))
    first = schema_call(daemon, [{"op": "set_title", "title": "Ours"}])

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer["ok"] is True, answer
    assert fake.source(DS_MAIN)["title"] == []


@pytest.mark.parametrize("shown", [
    {"title": words("Ou", "rs"), "icon": {"type": "emoji", "emoji": "🌱", "more": 1}},
    {},
], ids=["another form", "neither of them"])
def test_the_form_of_the_answer_to_a_schema_write_is_no_conflict(
    daemon: Daemon, fake: FakeNotion, shown: dict
) -> None:
    """Nobody edited: what the answer shows otherwise than a read, or leaves out, is
    still what the write left."""
    answer_patch_as(fake, {"object": "data_source", "id": DS_MAIN,
                           "properties": fake.source(DS_MAIN)["properties"], **shown})
    first = schema_call(daemon, [{"op": "set_title", "title": "Ours"},
                                 {"op": "set_icon", "icon": "🌱"}])
    assert first["ok"] is True, first

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer["ok"] is True, answer
    assert fake.source(DS_MAIN)["title"] == [] and fake.source(DS_MAIN)["icon"] is None


@pytest.mark.parametrize(("icon", "more"), [
    ({"type": "external", "external": {"url": "https://example.com/a.png"}}, {"name": "a"}),
    ({"type": "custom_emoji", "custom_emoji": {"id": "00000000-0000-4000-8000-0000000000e1"}},
     {"name": "a", "url": "https://example.com/e.png"}),
], ids=["external", "custom emoji"])
@pytest.mark.parametrize("edited", [False, True])
def test_an_icon_put_back_compares_by_its_link_or_its_id(
    daemon: Daemon, fake: FakeNotion, icon: dict, more: dict, edited: bool
) -> None:
    """The revert of a revert: the icon the first one put back came in its answer with
    fields a read does not give."""
    kind = icon["type"]
    fake.source(DS_MAIN)["icon"] = icon
    first = schema_call(daemon, [{"op": "set_icon", "icon": "🌱"}])
    answer_patch_as(fake, {**fake.source(DS_MAIN),
                           "icon": {"type": kind, kind: {**icon[kind], **more}}})
    back = daemon.call(op="revert", profile="owner", write_id=first["write_id"])
    assert back["ok"] is True and fake.source(DS_MAIN)["icon"] == icon, back
    if edited:
        fake.source(DS_MAIN)["icon"] = {"type": kind, kind: {"url": "https://example.com/b.png",
                                                              "id": "another"}}

    answer = daemon.call(op="revert", profile="owner", write_id=back["write_id"])

    if edited:
        assert answer.get("code") == "version_conflict", answer
    else:
        assert answer.get("ok") is True, answer
        assert fake.source(DS_MAIN)["icon"] == {"type": "emoji", "emoji": "🌱"}


def test_the_journal_keeps_the_title_notion_answered_with(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Notion kept the title otherwise than it was sent: that is no edit of anyone's."""
    edit_after_patch(fake, fake.source(DS_MAIN), "title", words("Ours"))
    answer_patch_as(fake, {**fake.source(DS_MAIN), "title": words("Ours")})
    first = schema_call(daemon, [{"op": "set_title", "title": "Ours "}])
    assert first["ok"] is True, first

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer["ok"] is True, answer
    assert fake.source(DS_MAIN)["title"] == []


RENAME = {"op": "rename_property", "property": "Notes", "name": "Remarks"}


@pytest.mark.parametrize("pid", ["enot", "eurl"], ids=["the same property", "another"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_property_edited_before_the_schema_was_read_back_is_not_taken_as_ours(
    daemon: Daemon, fake: FakeNotion, pid: str, dry_run: bool
) -> None:
    once_patched(fake, lambda: renamed(fake, pid, "Theirs"))
    first = schema_call(daemon, [RENAME])

    assert first["ok"] is True, first
    assert first["schema_hash"] is None and first["version"] is None
    assert "Theirs" in first["warning"] and "describe" in first["warning"]
    assert "revert does not undo" in first["warning"]
    assert "Theirs" in first["schema"]
    assert first["diff"]["Notes"][1]["name"] == "Remarks"
    (row,) = daemon.writes()
    assert row["state"] == "done" and row["version_after"] == "unknown"
    assert json.loads(row["after_json"])["properties"]["enot"]["name"] == "Remarks"

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"],
                         dry_run=dry_run)

    assert answer.get("code") == "version_conflict", answer
    assert "expected_schema_hash" not in answer["error"] and "describe" in answer["error"]
    assert len(source_patches(fake)) == 1
    assert "Theirs" in fake.source(DS_MAIN)["properties"]
    rows = daemon.writes()
    assert rows[-1]["state"] == "refused" and rows[0]["reverted_by"] is None


def test_a_destructive_change_gives_no_version_with_an_edit_in_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    once_patched(fake, lambda: renamed(fake, "enot", "Theirs"))
    answer = schema_call(daemon, [{"op": "delete_property", "property": "Site"}],
                         op="update_schema_destructive")

    assert answer["ok"] is True, answer
    assert answer["schema_hash"] is None and answer["version"] is None
    assert "Theirs" in answer["warning"] and "revert" not in answer["warning"]
    assert answer["diff"]["Site"][1] is None
    assert daemon.writes()[0]["version_after"] == "unknown"


def test_a_revert_of_a_schema_gives_no_version_with_an_edit_in_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first = schema_call(daemon, [RENAME])
    made: list[bool] = []

    def edit() -> None:
        if len(source_patches(fake)) == 2 and not made:
            made.append(True)
            renamed(fake, "enot", "Theirs")

    fake.slow("GET", edit)
    back = daemon.call(op="revert", profile="owner", write_id=first["write_id"])
    assert back["ok"] is True and back["schema_hash"] is None, back
    assert "Theirs" in back["warning"]

    again = daemon.call(op="revert", profile="owner", write_id=back["write_id"])

    assert again.get("code") == "version_conflict", again
    assert "Theirs" in fake.source(DS_MAIN)["properties"]


@pytest.mark.parametrize("edited", [True, False])
def test_a_schema_write_whose_answer_was_lost_has_no_version(
    daemon: Daemon, fake: FakeNotion, edited: bool
) -> None:
    """The read that finds the change there tells nothing of the rest of the schema."""
    if edited:
        once_patched(fake, lambda: renamed(fake, "eurl", "Theirs"))
    fake.fail(f"/v1/data_sources/{DS_MAIN}$", 502, 1, method="PATCH", applied=True)
    first = schema_call(daemon, [RENAME])

    assert first["ok"] is True, first
    assert first["schema_hash"] is None and first["version"] is None
    assert "answer to the write was lost" in first["warning"]
    (row,) = daemon.writes()
    assert row["state"] == "done" and row["version_after"] == "unknown"

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer.get("code") == "version_conflict", answer
    assert len(source_patches(fake)) == 1


@pytest.mark.parametrize("change", [
    {"op": "add_property", "name": "Extra", "type": "url"},
    {"op": "add_options", "property": "Status", "options": [{"name": "Gamma"}]},
], ids=lambda change: change["op"])
def test_the_revert_of_what_was_added_is_invalid_with_no_version_too(
    daemon: Daemon, fake: FakeNotion, change: dict
) -> None:
    """A revert takes neither away, whatever the schema is: not a conflict."""
    fake.fail(f"/v1/data_sources/{DS_MAIN}$", 502, 1, method="PATCH", applied=True)
    first = schema_call(daemon, [change])
    assert first["ok"] is True and first["schema_hash"] is None, first

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer.get("code") == "invalid_value", answer
    assert len(source_patches(fake)) == 1


def test_the_descriptions_say_how_the_revert_of_what_was_added_is_refused(
    daemon: Daemon
) -> None:
    async def body(s):
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="owner", TROVE_CALLER=CALLER)

    for op in ("revert", "update_schema"):
        said = tools[op].description or ""
        # Refused whole: nothing of such a change, its names or title, is put back.
        assert "added a property or an option is refused whole" in said, op
        assert "not an added property or option" not in said, op
        assert "it does not take away an added" not in said, op


def answered_otherwise(fake: FakeNotion, **more: object) -> None:
    """The next PATCH, of RENAME, is answered with Notes in another form than a read's."""
    props = {("Remarks" if name == "Notes" else name):
             ({**prop, "name": "Remarks", **more} if name == "Notes" else prop)
             for name, prop in fake.source(DS_MAIN)["properties"].items()}
    answer_patch_as(fake, {**fake.source(DS_MAIN), "properties": props})


def test_a_schema_answered_in_another_form_has_no_version_and_is_written_by_describe(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answered_otherwise(fake, description="")
    first = schema_call(daemon, [RENAME])
    assert first["ok"] is True and first["schema_hash"] is None, first
    assert "Remarks" in first["warning"]

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])
    assert answer.get("code") == "version_conflict", answer
    assert len(source_patches(fake)) == 1

    # stored_hash is the schema_hash describe gives.
    after = schema_call(daemon, [{"op": "rename_property", "property": "Remarks",
                                  "name": "Notes"}])
    assert after["ok"] is True and after["schema_hash"] == stored_hash(daemon), after
    assert "warning" not in after


def test_a_schema_write_answered_without_the_properties_has_no_version(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer_patch_as(fake, {"object": "data_source", "id": DS_MAIN})
    first = schema_call(daemon, [RENAME])

    assert first["ok"] is True, first
    assert first["schema_hash"] is None and first["warning"]
    assert "Remarks" in first["schema"]
    assert first["diff"] == {}  # not [Notes, null]: nothing was deleted
    assert daemon.writes()[0]["version_after"] == "unknown"


def test_the_options_a_change_removed_are_named_though_its_answer_gave_none(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer_patch_as(fake, {"object": "data_source", "id": DS_MAIN})
    first = schema_call(daemon, [{"op": "remove_options", "property": "Status",
                                  "options": ["Beta"]}], op="update_schema_destructive")
    assert first["ok"] is True, first

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert "'Beta'" in answer["error"] and "'Alpha'" not in answer["error"], answer


# What a row holds from before its write where that is lost: nothing, or no object.
LOST_BEFORE = pytest.mark.parametrize(
    "lost", ["null", "5", '"text"', "[1]", '{"properties": ', "{}"])


@LOST_BEFORE
def test_a_change_that_removed_options_no_row_names_says_they_are_lost(
    daemon: Daemon, fake: FakeNotion, lost: str
) -> None:
    done = schema_call(daemon, [{"op": "remove_options", "property": "Status",
                                 "options": ["Beta"]}], op="update_schema_destructive")
    _before_is(daemon, done, lost)

    said = _not_reverted(daemon, done)

    assert f"write {done['write_id']} removed options" in said, said
    assert f"what 'Status' held before write {done['write_id']} is lost" in said, said
    assert "add_options" in said and "None" not in said and "`before`" not in said, said


@pytest.mark.parametrize("lost", ["5", '"text"', "[1]"])
@pytest.mark.parametrize("made", [
    lambda d: database_call(d, title="Other"),
    lambda d: d.call(op="trash_database", profile="owner", collection="example_db"),
    lambda d: _view_named(d)[0], lambda d: _collection_titled(d)[0],
], ids=["update_database", "trash_database", "update_view", "update_schema"])
def test_a_write_whose_state_before_is_no_object_is_not_reverted(
    daemon: Daemon, made: Callable[[Daemon], dict], lost: str
) -> None:
    done = made(daemon)
    _before_is(daemon, done, lost)

    said = _not_reverted(daemon, done)

    assert "holds no state to put back" in said, said


OF_STATUS = {"op": "remove_options", "property": "Status", "options": ["Beta"]}
OF_LABELS = {"op": "remove_options", "property": "Labels", "options": ["x"]}


@pytest.mark.parametrize("lost, kept", [("Status", "Labels: 'x'"), ("Labels", "Status: 'Beta'")])
def test_the_options_the_row_holds_are_named_beside_those_it_does_not(
    daemon: Daemon, fake: FakeNotion, lost: str, kept: str
) -> None:
    done = schema_call(daemon, [OF_STATUS, OF_LABELS], op="update_schema_destructive")
    held = _held(daemon, done, "before_json")
    del held["properties"][fake.source(DS_MAIN)["properties"][lost]["id"]]
    _before_is(daemon, done, json.dumps(held))

    said = _not_reverted(daemon, done)

    assert f"removed options: {kept}" in said, said
    assert f"what '{lost}' held before write {done['write_id']} is lost" in said, said


@pytest.mark.parametrize("beside", [False, True])
def test_options_the_row_names_and_does_not_hold_are_lost(
    daemon: Daemon, fake: FakeNotion, beside: bool
) -> None:
    done = schema_call(daemon, [OF_STATUS], op="update_schema_destructive")
    held = _held(daemon, done, "after_json")
    ids = held["changes"][0]["options"]
    held["changes"][0]["options"] = [*(ids if beside else []), "no such id"]
    _after_is(daemon, done, held)

    said = _not_reverted(daemon, done)

    assert f"what 'Status' held before write {done['write_id']} is lost" in said, said
    assert ("Status: 'Beta'" in said) is beside, said


def test_the_options_of_a_property_held_as_one_that_has_none_are_lost(
    daemon: Daemon, fake: FakeNotion
) -> None:
    done = schema_call(daemon, [OF_STATUS], op="update_schema_destructive")
    held = _held(daemon, done, "before_json")
    status = fake.source(DS_MAIN)["properties"]["Status"]["id"]
    held["properties"][status] = {"name": "Status", "type": "number", "number": 5}
    _before_is(daemon, done, json.dumps(held))

    said = _not_reverted(daemon, done)

    assert f"what 'Status' held before write {done['write_id']} is lost" in said, said


# What a row of an earlier version, which names no option it removed, may hold of the property
# after its write: whatever does not say which options were left.
UNSAID_AFTER: dict[str, Callable[[dict], object]] = {
    "no property": lambda left: None,
    "a text": lambda left: "text",
    "another type": lambda left: {**left, "type": "rich_text", "rich_text": {}},
    "another type that has options": lambda left: {
        **left, "type": "multi_select", "multi_select": {"options": []}},
    "no configuration": lambda left: {k: v for k, v in left.items() if k != left["type"]},
    "a configuration of null": lambda left: {**left, left["type"]: None},
    "an empty configuration": lambda left: {**left, left["type"]: {}},
    "options of null": lambda left: {**left, left["type"]: {"options": None}},
    "options of 0": lambda left: {**left, left["type"]: {"options": 0}},
    "options of false": lambda left: {**left, left["type"]: {"options": False}},
    "options of an empty text": lambda left: {**left, left["type"]: {"options": ""}},
    "options of an empty object": lambda left: {**left, left["type"]: {"options": {}}},
}


def _of_an_older_version(daemon: Daemon) -> tuple[dict, dict, str]:
    """A change that removed 'Beta' and left 'Alpha', whose row names no option: its answer,
    what the row holds from after it, and the id of the property."""
    done = schema_call(daemon, [OF_STATUS], op="update_schema_destructive")
    held = _held(daemon, done, "after_json")
    del held["changes"][0]["options"]
    _after_is(daemon, done, held)
    return done, held, held["changes"][0]["property"]


def test_the_options_a_row_of_an_older_version_removed_are_those_not_left(daemon: Daemon) -> None:
    done, held, status = _of_an_older_version(daemon)
    assert "removed options: Status: 'Beta' (blue). " in _not_reverted(daemon, done)
    left = held["properties"][status]
    none_left = {**left, left["type"]: {"options": []}}
    _after_is(daemon, done, {**held, "properties": {status: none_left}})
    assert "removed options: Status: 'Alpha' (red), 'Beta' (blue). " in _not_reverted(daemon, done)


@pytest.mark.parametrize("after", UNSAID_AFTER.values(), ids=UNSAID_AFTER)
def test_which_options_a_row_of_an_older_version_removed_is_not_guessed(
    daemon: Daemon, after: Callable[[dict], object]
) -> None:
    """The row holds all the property had, so nothing of it is said to be lost."""
    done, held, status = _of_an_older_version(daemon)
    left = held["properties"][status]
    _after_is(daemon, done, {**held, "properties": {status: after(left)}})

    said = _not_reverted(daemon, done)

    assert f"write {done['write_id']} removed options" in said, said
    assert "which of those of 'Status'" in said and "the row's `before`" in said, said
    assert "'Alpha'" not in said and "'Beta'" not in said and "is lost" not in said, said


def test_a_row_of_an_older_version_that_leaves_every_option_does_not_say_which_went(
    daemon: Daemon
) -> None:
    done, held, _ = _of_an_older_version(daemon)
    _after_is(daemon, done, {**held, "properties": _held(daemon, done, "before_json")["properties"]})

    said = _not_reverted(daemon, done)

    assert "which of those of 'Status'" in said and "is lost" not in said, said


def test_the_options_a_row_of_an_older_version_removed_are_lost_with_its_before(
    daemon: Daemon
) -> None:
    done, _, _ = _of_an_older_version(daemon)
    _before_is(daemon, done, "null")

    said = _not_reverted(daemon, done)

    assert f"what 'Status' held before write {done['write_id']} is lost" in said, said
    assert "which of those" not in said and "`before`" not in said, said


def test_a_change_of_type_alone_is_told_as_one(daemon: Daemon) -> None:
    done = schema_call(daemon, [{"op": "change_type", "property": "Amount", "type": "rich_text"}],
                       op="update_schema_destructive")

    said = _not_reverted(daemon, done)

    assert f"write {done['write_id']} deleted a property or changed its type" in said, said
    assert "cannot be read" not in said, said


def test_a_relation_pointed_elsewhere_is_not_told_as_a_property_deleted(
    daemon: Daemon, fake: FakeNotion
) -> None:
    done = schema_call(daemon, [ELSEWHERE], op="update_schema_destructive",
                       profile="owner_and_people")

    said = _not_reverted(daemon, done)

    assert f"write {done['write_id']} pointed a relation elsewhere" in said, said
    assert "deleted" not in said and "set_config" in said and "the row's `before`" in said, said


def test_a_relation_pointed_elsewhere_whose_target_before_is_lost_sends_to_no_row(
    daemon: Daemon, fake: FakeNotion
) -> None:
    done = schema_call(daemon, [ELSEWHERE, OF_STATUS], op="update_schema_destructive",
                       profile="owner_and_people")
    held = _held(daemon, done, "before_json")
    del held["properties"][fake.source(DS_MAIN)["properties"]["Owner"]["id"]]
    _before_is(daemon, done, json.dumps(held))

    said = _not_reverted(daemon, done)

    assert "pointed a relation elsewhere" in said and "`before`" not in said, said


def test_all_that_a_destructive_change_did_is_told(daemon: Daemon, fake: FakeNotion) -> None:
    done = schema_call(daemon, [OF_STATUS, ELSEWHERE,
                                {"op": "delete_property", "property": "Notes"}],
                       op="update_schema_destructive", profile="owner_and_people")

    said = _not_reverted(daemon, done)

    for did in ("removed options: Status: 'Beta'", "pointed a relation elsewhere",
                "deleted a property or changed its type"):
        assert f"write {done['write_id']} {did}" in said, said


@pytest.mark.parametrize("lost", [
    {"properties": [1]}, {"properties": "text"}, {"properties": {"stat": "text"}},
    {"properties": {"stat": {"type": "select", "select": {"options": []}}}},
    {"properties": {"stat": {"name": "Status", "type": "select", "select": "text"}}},
    {"properties": {"stat": {"name": "Status", "type": "select", "select": {"options": "text"}}}},
    {"properties": {"stat": {"name": "Status", "type": "select",
                             "select": {"options": [{"id": "opt-b"}]}}}},
], ids=["a list", "a text", "a property that is a text", "a property with no name",
        "a configuration that is a text", "options that are a text", "an option with no name"])
def test_options_removed_from_a_property_the_row_does_not_hold_whole_are_lost(
    daemon: Daemon, fake: FakeNotion, lost: dict
) -> None:
    done = schema_call(daemon, [{"op": "remove_options", "property": "Status",
                                 "options": ["Beta"]}], op="update_schema_destructive")
    pid = fake.source(DS_MAIN)["properties"]["Status"]["id"]
    _before_is(daemon, done, json.dumps(lost).replace('"stat"', json.dumps(pid)))

    said = _not_reverted(daemon, done)

    assert f"before write {done['write_id']} is lost" in said and "add_options" in said, said


@pytest.mark.parametrize("left", ["null", "{", "{}", '{"changes": []}', '{"changes": ["text"]}'])
@pytest.mark.parametrize("change", [
    {"op": "remove_options", "property": "Status", "options": ["Beta"]},
    {"op": "delete_property", "property": "Notes"},
], ids=["options", "a property"])
def test_a_destructive_change_whose_row_does_not_say_what_it_did_is_not_told_as_another(
    daemon: Daemon, fake: FakeNotion, change: dict, left: str
) -> None:
    done = schema_call(daemon, [change], op="update_schema_destructive")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (left, done["write_id"]))

    said = _not_reverted(daemon, done)

    assert f"what write {done['write_id']} did to the schema cannot be read" in said, said
    assert f"write {done['write_id']} deleted" not in said, said
    assert "page history" in said and "the row's `before`" in said, said
    _before_is(daemon, done, "null")
    assert "`before`" not in _not_reverted(daemon, done)


@LOST_BEFORE
def test_a_change_that_deleted_a_property_is_not_reverted_whatever_its_row_holds_from_before(
    daemon: Daemon, fake: FakeNotion, lost: str
) -> None:
    done = schema_call(daemon, [{"op": "delete_property", "property": "Notes"}],
                       op="update_schema_destructive")
    _before_is(daemon, done, lost)

    said = _not_reverted(daemon, done)

    assert f"write {done['write_id']} deleted a property" in said, said


@LOST_BEFORE
def test_a_view_deleted_whose_row_holds_none_of_it_is_made_again_by_hand(
    daemon: Daemon, fake: FakeNotion, lost: str
) -> None:
    made = daemon.call(op="create_view", profile="owner", collection="example_db",
                       name="Open", type="table")
    done = daemon.call(op="delete_view", profile="owner", view_id=made["view"]["id"])
    _before_is(daemon, done, lost)

    said = _not_reverted(daemon, done)

    assert "the view before write" in said and "is lost" in said, said
    assert "create_view" in said and "`before`" not in said, said


# A two-way relation made a one-way one to another database.
ELSEWHERE = {"op": "set_config", "property": "Owner", "config": {
    "data_source_id": DS_OTHER, "type": "single_property", "single_property": {}}}


def _held(daemon: Daemon, done: dict, column: str) -> dict:
    assert done["ok"] is True, done
    return json.loads(daemon.writes()[-1][column])


def _after_is(daemon: Daemon, done: dict, held: dict) -> None:
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(held), done["write_id"]))


def _before_is(daemon: Daemon, done: dict, held: str) -> None:
    assert done["ok"] is True, done
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?",
                            (held, done["write_id"]))


def _not_reverted(daemon: Daemon, done: dict) -> str:
    """The words of the refusal, with nothing asked of Notion."""
    asked = len(daemon.fake.requests)
    answer = daemon.call(op="revert", profile="owner", write_id=done["write_id"])
    assert answer.get("code") == "invalid_value", answer
    assert len(daemon.fake.requests) == asked
    return answer["error"]


def test_a_change_of_a_schema_whose_database_goes_to_the_trash_meanwhile_is_answered(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The schema read again after the change is of a data source in the trash: the sync
    does not take it, and the change is answered by what Notion said to it."""
    fake.slow("PATCH", lambda: fake.database(DB_MAIN).update(in_trash=True))
    before = stored_hash(daemon)

    answer = schema_call(daemon, [RENAME])

    assert answer["ok"] is True and answer["db_fresh"] is False, answer
    assert "Notes" not in answer["schema"]
    assert stored_hash(daemon) == before


def test_a_schema_not_read_back_is_reverted_by_the_answer_of_its_write(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(f"/v1/data_sources/{DS_MAIN}$", 404, 1, method="GET", after=1)
    first = schema_call(daemon, [RENAME])
    assert first["ok"] is True and first["db_fresh"] is False, first
    assert first["schema_hash"] == schema_hash(fake.source(DS_MAIN)["properties"])
    assert "warning" not in first

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer["ok"] is True, answer
    assert "Notes" in fake.source(DS_MAIN)["properties"]


def test_revert_of_a_schema_change_needs_admin(daemon: Daemon, fake: FakeNotion) -> None:
    first = schema_call(daemon, [{"op": "rename_property", "property": "Notes",
                                  "name": "Remarks"}])
    answer = daemon.call(op="revert", profile="keeper", write_id=first["write_id"])
    assert answer["code"] == "forbidden", answer
    assert len(source_patches(fake)) == 1


def test_admin_on_star_covers_the_collection_and_on_another_does_not(
    daemon: Daemon, fake: FakeNotion
) -> None:
    daemon.profiles_path.write_text(
        PROFILES_4 + '\n[profiles.star]\nadmin = ["*"]\n[profiles.near]\nadmin = ["other_db"]\n'
    )
    answer = schema_call(daemon, [{"op": "set_title", "title": "x"}], profile="near")
    assert answer["code"] == "forbidden", answer
    assert source_patches(fake) == []

    answer = schema_call(daemon, [{"op": "set_title", "title": "x"}], profile="star")
    assert answer["ok"] is True, answer
    assert len(source_patches(fake)) == 1


# -- the database ---------------------------------------------

DB_MAIN = database_of(DS_MAIN)


def db_patches(fake: FakeNotion, db_id: str = DB_MAIN) -> list[object]:
    return [body for path, body in fake.patches() if path == f"/v1/databases/{db_id}"]


def test_update_database_patches_the_database_of_the_collection(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = daemon.call(op="update_database", profile="owner", collection="example_db",
                         title="Examples", description="Made up", icon="🗂",
                         cover="https://example.com/cover.png", is_inline=True,
                         is_locked=True)

    assert answer["ok"] is True, answer
    assert db_patches(fake) == [{
        "title": [{"type": "text", "text": {"content": "Examples"}}],
        "description": [{"type": "text", "text": {"content": "Made up"}}],
        "icon": {"type": "emoji", "emoji": "🗂"},
        "cover": {"type": "external", "external": {"url": "https://example.com/cover.png"}},
        "is_inline": True,
        "is_locked": True,
    }]
    assert answer["database"]["id"] == DB_MAIN
    assert answer["database"]["title"] == "Examples"
    assert answer["diff"]["is_locked"] == [False, True]
    assert answer["diff"]["title"] == ["New database", "Examples"]
    fields = {"title", "description", "icon", "cover", "is_inline", "is_locked"}
    assert fields <= set(answer["diff"])
    assert fields | {"id", "url", "in_trash"} <= set(answer["database"])
    (row,) = daemon.writes()
    assert row["op"] == "update_database" and row["state"] == "done"
    assert row["target_kind"] == "database" and row["target_id"] == DB_MAIN
    assert row["collection"] == "example_db"
    assert json.loads(row["before_json"])["is_locked"] is False


def test_update_database_takes_something_to_write(daemon: Daemon, fake: FakeNotion) -> None:
    answer = daemon.call(op="update_database", profile="owner", collection="example_db")
    assert answer["code"] == "invalid_value", answer
    assert "nothing to write" in answer["error"]
    assert db_patches(fake) == []


def test_update_database_dry_run_sends_nothing(daemon: Daemon, fake: FakeNotion) -> None:
    answer = daemon.call(op="update_database", profile="owner", collection="example_db",
                         is_locked=True, dry_run=True)
    assert list(answer) == ["ok", "dry_run", "write_id", "notion_request", "revertible"]
    assert answer["ok"] is True and answer["dry_run"] is True, answer
    assert answer["notion_request"] == {
        "method": "PATCH", "path": f"/v1/databases/{DB_MAIN}", "body": {"is_locked": True}}
    assert db_patches(fake) == []


def test_the_dry_run_of_the_revert_of_an_update_database_sends_nothing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    made = daemon.call(op="update_database", profile="owner", collection="example_db",
                       title="Renamed")
    assert made["ok"] is True, made
    daemon.mark = len(fake.requests)

    dry = daemon.revert(made["write_id"], "owner", dry_run=True)

    assert dry["ok"] is True and dry["dry_run"] is True, dry
    assert daemon.sent() == []
    assert daemon.revert(made["write_id"], "owner")["ok"] is True
    assert daemon.sent() != []


def test_a_database_with_a_collection_out_of_the_profile_is_forbidden(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The trash takes the whole database: every data source in it is the
    profile's to administer, or none is touched."""
    fake.add_source("00000000-0000-4000-8000-0000000000e9",
                    {"title": [], "properties": {}}, database_id=DB_MAIN)
    for op in ("trash_database", "update_database"):
        answer = daemon.call(op=op, profile="owner", collection="example_db", is_locked=True)
        if op == "trash_database":
            answer = daemon.call(op=op, profile="owner", collection="example_db")
        assert answer["code"] == "forbidden", answer
        assert "e9" in answer["error"]
    assert db_patches(fake) == []


def test_a_database_with_a_synced_collection_the_profile_does_not_administer_is_forbidden(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Both data sources are synced; the profile is admin on one: a write to
    their database is a write to the other, and is refused."""
    fake.source(DS_OTHER)["parent"] = {"type": "database_id", "database_id": DB_MAIN}
    fake.database(DB_MAIN)["data_sources"].append({"id": DS_OTHER, "name": ""})
    for request in ({"op": "update_database", "is_locked": True}, {"op": "trash_database"},
                    {"op": "restore_database"}):
        answer = daemon.call(profile="owner", collection="example_db", **request)
        assert answer["code"] == "forbidden", answer
        assert "other_db" in answer["error"]
    assert db_patches(fake) == []


def test_a_collection_out_of_a_database_has_none_to_administer(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.source(DS_MAIN)["parent"] = {"type": "data_source_id", "data_source_id": DS_OTHER}
    answer = daemon.call(op="trash_database", profile="owner", collection="example_db")
    assert answer["code"] == "invalid_value", answer
    assert "not in a database" in answer["error"]
    assert db_patches(fake) == []


@pytest.mark.parametrize(("request_", "says"), [
    ({"clear": ["title"]}, "clear"),
    ({"clear": "icon"}, "clear"),
    ({"clear": [{}]}, "clear"),
    ({"clear": ["icon"], "icon": "🗂"}, "icon"),
])
def test_update_database_clear_takes_icon_and_cover_not_given(
    daemon: Daemon, fake: FakeNotion, request_: dict, says: str
) -> None:
    answer = daemon.call(op="update_database", profile="owner", collection="example_db",
                         **request_)
    assert answer["code"] == "invalid_value", answer
    assert says in answer["error"]
    assert db_patches(fake) == []


def test_trash_and_restore_database(daemon: Daemon, fake: FakeNotion) -> None:
    answer = daemon.call(op="trash_database", profile="owner", collection="example_db")
    assert answer["ok"] is True, answer
    assert fake.database(DB_MAIN)["in_trash"] is True
    assert answer["diff"] == {"in_trash": [False, True]}

    answer = daemon.call(op="restore_database", profile="owner", collection="example_db")
    assert answer["ok"] is True, answer
    assert fake.database(DB_MAIN)["in_trash"] is False
    assert db_patches(fake) == [{"in_trash": True}, {"in_trash": False}]
    assert [r["op"] for r in daemon.writes()] == ["trash_database", "restore_database"]


# The way on from a write that found the database where it was to put it, by whether that is
# the trash.
THEN = {True: "to bring it back all the same, restore_database collection=example_db",
        False: "to trash it all the same, trash_database collection=example_db"}


@pytest.mark.parametrize("op", ["trash_database", "restore_database"])
def test_a_write_that_found_the_database_so_already_is_not_reverted(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    """What put the database in the trash, or took it out, was not that write."""
    trashed = op == "trash_database"
    fake.database(DB_MAIN)["in_trash"] = trashed
    done = daemon.call(op=op, profile="owner", collection="example_db")
    assert done["ok"] is True, done

    for dry_run in (True, False):
        undone = daemon.call(op="revert", profile="owner", write_id=done["write_id"],
                             dry_run=dry_run)
        assert undone.get("code") == "invalid_value", undone
        there = "in" if trashed else "out of"
        assert undone["error"].endswith(
            f"was {there} the trash before it; nothing to revert; {THEN[trashed]}"), undone
    assert fake.database(DB_MAIN)["in_trash"] is trashed
    assert db_patches(fake) == [{"in_trash": trashed}]


@pytest.mark.parametrize("op", ["trash_database", "restore_database"])
def test_a_revert_that_found_the_database_so_already_is_not_reverted(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    """A person undid the write before its revert did."""
    trashed = op == "trash_database"
    fake.database(DB_MAIN)["in_trash"] = not trashed
    done = daemon.call(op=op, profile="owner", collection="example_db")
    assert done["ok"] is True, done
    fake.database(DB_MAIN)["in_trash"] = not trashed
    undone = daemon.call(op="revert", profile="owner", write_id=done["write_id"])
    assert undone["ok"] is True, undone
    patched = db_patches(fake)

    again = daemon.call(op="revert", profile="owner", write_id=undone["write_id"])

    assert again.get("code") == "invalid_value", again
    assert again["error"].endswith(f"nothing to revert; {THEN[not trashed]}"), again
    first = daemon.call(op="revert", profile="owner", write_id=done["write_id"])
    assert first["error"].endswith(
        f"already reverted by write {undone['write_id']}, which changed nothing; "
        f"{THEN[not trashed]}"), first
    assert fake.database(DB_MAIN)["in_trash"] is not trashed
    assert db_patches(fake) == patched


@pytest.mark.parametrize("op", ["trash_database", "restore_database"])
def test_a_row_that_does_not_say_where_the_database_was_is_reverted(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    trashed = op == "trash_database"
    fake.database(DB_MAIN)["in_trash"] = not trashed
    done = daemon.call(op=op, profile="owner", collection="example_db")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET before_json = '{}' WHERE id = ?",
                            (done["write_id"],))

    undone = daemon.call(op="revert", profile="owner", write_id=done["write_id"])

    assert undone["ok"] is True, undone
    assert fake.database(DB_MAIN)["in_trash"] is not trashed


@pytest.mark.parametrize("held", ["null", "0", "1", '"false"'])
@pytest.mark.parametrize("op", ["trash_database", "restore_database"])
def test_a_row_of_a_database_that_holds_no_flag_there_is_refused(
    daemon: Daemon, fake: FakeNotion, op: str, held: str
) -> None:
    """A write keeps true or false: what stands there instead is not taken for either."""
    trashed = op == "trash_database"
    fake.database(DB_MAIN)["in_trash"] = not trashed
    done = daemon.call(op=op, profile="owner", collection="example_db")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?",
                            (f'{{"in_trash": {held}}}', done["write_id"]))
    patched = db_patches(fake)

    refused = daemon.call(op="revert", profile="owner", write_id=done["write_id"])

    assert refused.get("code") == "invalid_value" and "'in_trash'" in refused["error"], refused
    assert db_patches(fake) == patched
    assert fake.database(DB_MAIN)["in_trash"] is trashed


def test_trash_database_needs_admin(daemon: Daemon, fake: FakeNotion) -> None:
    answer = daemon.call(op="trash_database", profile="keeper", collection="example_db")
    assert answer["code"] == "forbidden", answer
    assert db_patches(fake) == []


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("title", ["", "  ", "\u200b"], ids=ascii)
def test_a_database_is_not_left_without_a_title(
    daemon: Daemon, fake: FakeNotion, title: str, dry_run: bool
) -> None:
    """Notion takes an empty one and calls the database `New database`: with the answer lost
    that is neither the title before nor the one sent."""
    answer = daemon.call(op="update_database", profile="owner", collection="example_db",
                         title=title, description="Made up", dry_run=dry_run)

    assert answer["code"] == "invalid_value" and "title" in answer["error"], answer
    assert db_patches(fake) == []


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("title", ["", "  ", "\u200b", 5], ids=ascii)
def test_a_collection_is_not_left_without_a_title(
    daemon: Daemon, fake: FakeNotion, title: object, dry_run: bool
) -> None:
    """Notion calls its database `New database` then."""
    answer = schema_call(daemon, [{"op": "set_title", "title": title}], dry_run=dry_run)

    assert answer["code"] == "invalid_value" and "title" in answer["error"], answer
    assert source_patches(fake) == []


def test_a_description_is_emptied_and_put_back(daemon: Daemon, fake: FakeNotion) -> None:
    for description in ("Made up", ""):
        answer = daemon.call(op="update_database", profile="owner", collection="example_db",
                             description=description)
        assert answer["ok"] is True, answer
    assert answer["diff"] == {"description": ["Made up", ""]}

    undone = daemon.call(op="revert", profile="owner", write_id=answer["write_id"])

    assert undone["ok"] is True, undone
    assert undone["diff"] == {"description": ["", "Made up"]}


def test_revert_of_database_writes(daemon: Daemon, fake: FakeNotion) -> None:
    fake.database(DB_MAIN)["title"] = [{"type": "text", "text": {"content": "Old"},
                                        "plain_text": "Old", "annotations": {}, "href": None}]
    first = daemon.call(op="update_database", profile="owner", collection="example_db",
                        title="New", is_locked=True)
    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])
    assert answer["ok"] is True, answer
    assert db_patches(fake)[-1] == {
        "title": [{"type": "text", "text": {"content": "Old", "link": None}}],
        "is_locked": False,
    }
    assert fake.database(DB_MAIN)["is_locked"] is False

    trashed = daemon.call(op="trash_database", profile="owner", collection="example_db")
    answer = daemon.call(op="revert", profile="owner", write_id=trashed["write_id"])
    assert answer["ok"] is True, answer
    assert fake.database(DB_MAIN)["in_trash"] is False
    rows = daemon.writes()
    assert rows[0]["reverted_by"] == rows[1]["id"]
    assert rows[2]["reverted_by"] == rows[3]["id"]


def test_revert_of_a_database_changed_since_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first = daemon.call(op="update_database", profile="owner", collection="example_db",
                        is_locked=True)
    fake.database(DB_MAIN)["is_locked"] = False
    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])
    assert answer["code"] == "version_conflict", answer
    assert "is_locked" in answer["error"]
    assert len(db_patches(fake)) == 1


@pytest.mark.parametrize(("key", "ours", "edited"), [
    ("title", "Ours", words("Edited")),
    ("icon", "🌱", {"type": "emoji", "emoji": "🌵"}),
])
def test_revert_of_a_database_leaves_an_edit_made_right_after_the_write(
    daemon: Daemon, fake: FakeNotion, key: str, ours: str, edited: object
) -> None:
    # An icon where none was could not be reverted at all: the edit is to one held.
    fake.database(DB_MAIN)["icon"] = {"type": "emoji", "emoji": "🗂"}
    edit_after_patch(fake, fake.database(DB_MAIN), key, edited)
    first = daemon.call(op="update_database", profile="owner", collection="example_db",
                        **{key: ours})
    assert first["ok"] is True, first

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer.get("code") == "version_conflict", answer
    assert key in answer["error"]
    assert len(db_patches(fake)) == 1
    assert fake.database(DB_MAIN)[key] == edited


def _database_locked(d: Daemon) -> tuple[dict, Callable[[], object]]:
    done = d.call(op="update_database", profile="owner", collection="example_db",
                  is_locked=True, title="Ours")
    return done, lambda: d.fake.database(DB_MAIN).update(is_locked=False)


def _database_put_back(d: Daemon) -> tuple[dict, Callable[[], object]]:
    done, _edit = _database_locked(d)
    undone = d.call(op="revert", profile="owner", write_id=done["write_id"])
    return undone, lambda: d.fake.database(DB_MAIN).update(is_locked=True)


def _view_named(d: Daemon) -> tuple[dict, Callable[[], object]]:
    (view,) = views_of(d.fake)
    done = d.call(op="update_view", profile="owner", view_id=view["id"], name="Ours", sorts=None)
    return done, lambda: d.fake.views()[view["id"]].update(name="Edited")


def _collection_titled(d: Daemon) -> tuple[dict, Callable[[], object]]:
    done = schema_call(d, [{"op": "set_title", "title": "Ours"}])
    return done, lambda: d.fake.source(DS_MAIN).update(title=words("Edited"))


def _property_renamed(d: Daemon) -> tuple[dict, Callable[[], object]]:
    done = schema_call(d, [{"op": "rename_property", "property": "Notes", "name": "Ours"}])
    return done, lambda: renamed(d.fake, "enot", "Edited")


@pytest.mark.parametrize("left", ["null", "{}", "a part"])
@pytest.mark.parametrize("edited", [True, False], ids=["edited since", "as it was left"])
@pytest.mark.parametrize("wrote", [
    _database_locked, _database_put_back, _view_named, _collection_titled, _property_renamed,
], ids=["database", "revert of a database", "view", "title of a collection", "schema"])
def test_a_row_that_does_not_say_what_its_write_left_is_not_reverted(
    daemon: Daemon, fake: FakeNotion, wrote: Callable, edited: bool, left: str
) -> None:
    """There is nothing to know an edit made since by, and the revert would write over it."""
    done, edit = wrote(daemon)
    assert done["ok"] is True, done
    if left == "a part":  # the row lacks one of what the write changed
        held = json.loads(daemon.conn.execute(
            "SELECT after_json FROM writes WHERE id = ?", (done["write_id"],)).fetchone()[0])
        held.pop(next(key for key in ("is_locked", "name", "title", "properties") if key in held))
        left = json.dumps(held)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (left, done["write_id"]))
    if edited:
        edit()
    asked = [r[:3] for r in fake.requests if r[0] != "GET"]

    answer = daemon.call(op="revert", profile="owner", write_id=done["write_id"])

    assert answer.get("code") == "invalid_value", answer
    assert "holds no state" in answer["error"]
    assert [r[:3] for r in fake.requests if r[0] != "GET"] == asked


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("lost", [
    lambda held: held.pop("changes"),
    lambda held: held.update(changes=[]),
    lambda held: held.update(changes=None),
    lambda held: held.update(changes="text"),
    lambda held: held.update(changes=held["changes"][0]),
    lambda held: held.update(changes=5),
    lambda held: held["changes"].append("text"),
    lambda held: held["changes"].append({}),
    lambda held: held["changes"][0].pop("op"),
    lambda held: held["changes"][0].update(op=["rename_property"]),
    lambda held: held["changes"][0].update(op="example_op"),
    lambda held: held["changes"][0].pop("property"),
    lambda held: held["changes"][0].update(property=["enot"]),
    lambda held: held["changes"][0].update(op="update_options", options=5),
    lambda held: held["changes"][0].update(op="update_options", options=[["opt-b"]]),
], ids=["no changes", "an empty list", "null", "a text", "an object", "a number",
        "a text beside", "an empty one beside", "no op", "an op that is a list", "an unknown op",
        "no property", "a property that is a list", "options that are a number",
        "an option that is a list"])
@pytest.mark.parametrize("back", [False, True], ids=["the write", "its revert"])
def test_a_row_that_does_not_say_what_its_schema_change_did_is_not_reverted(
    daemon: Daemon, fake: FakeNotion, back: bool, lost: Callable[[dict], object], dry_run: bool
) -> None:
    """The revert puts back what the changes name: with none named it would send nothing, and
    the row would be told as reverted."""
    done, _edit = _property_renamed(daemon)
    if back:
        done = daemon.call(op="revert", profile="owner", write_id=done["write_id"])
    assert done["ok"] is True, done
    held = json.loads(daemon.conn.execute(
        "SELECT after_json FROM writes WHERE id = ?", (done["write_id"],)).fetchone()[0])
    lost(held)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(held), done["write_id"]))
    asked = len(fake.requests)

    answer = daemon.call(op="revert", profile="owner", write_id=done["write_id"],
                         dry_run=dry_run)

    assert answer.get("code") == "invalid_value", answer
    assert f"write {done['write_id']} holds no state" in answer["error"]
    assert "the row's `before`" in answer["error"]  # as list_writes names it
    assert len(fake.requests) == asked


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("lost", [
    lambda held: held.update(properties=[held["properties"]]),
    lambda held: held.update(properties="text"),
    lambda held: held.pop("properties"),
    lambda held: held["properties"].update(enot={}),
    lambda held: held["properties"].update(enot="text"),
    lambda held: held["properties"]["enot"].pop("name"),
    lambda held: held["properties"]["enot"].update(name=5),
    lambda held: held["properties"]["enot"].pop("type"),
    lambda held: held["properties"]["enot"].update(
        type="status", status={"options": [], "groups": ["text"]}),
    lambda held: held["properties"]["enot"].update(
        type="status", status={"options": [], "groups": 0}),
    lambda held: held["properties"]["enot"].update(
        type="status", status={"options": [], "groups": False}),
    lambda held: held["properties"]["enot"].update(
        type="status", status={"options": [], "groups": ""}),
    lambda held: held["properties"]["enot"].update(
        type="status", status={"options": [], "groups": {}}),
], ids=["a list", "a text", "none", "an empty property", "a property that is a text",
        "no name", "a name that is a number", "no type", "a group that is a text",
        "groups of 0", "groups of false", "groups of an empty text", "groups of an empty object"])
def test_a_property_the_row_does_not_hold_whole_from_before_is_not_put_back(
    daemon: Daemon, fake: FakeNotion, lost: Callable[[dict], object], dry_run: bool
) -> None:
    done, _edit = _property_renamed(daemon)
    held = json.loads(daemon.conn.execute(
        "SELECT before_json FROM writes WHERE id = ?", (done["write_id"],)).fetchone()[0])
    lost(held)
    _before_is(daemon, done, json.dumps(held))
    sent = source_patches(fake)

    answer = daemon.call(op="revert", profile="owner", write_id=done["write_id"],
                         dry_run=dry_run)

    assert answer.get("code") == "invalid_value", answer
    assert "the journal holds no property enot to put back" in answer["error"], answer
    assert source_patches(fake) == sent


@pytest.mark.parametrize("config", ["text", None, [1]], ids=["a text", "null", "a list"])
def test_a_configuration_the_row_does_not_hold_from_before_is_not_put_back(
    daemon: Daemon, fake: FakeNotion, config: object
) -> None:
    done = schema_call(daemon, [{"op": "set_config", "property": "Total",
                                 "config": {"expression": "2 + 2"}}])
    held = json.loads(daemon.conn.execute(
        "SELECT before_json FROM writes WHERE id = ?", (done["write_id"],)).fetchone()[0])
    (prop,) = held["properties"].values()
    prop[prop["type"]] = config
    _before_is(daemon, done, json.dumps(held))
    sent = source_patches(fake)

    answer = daemon.call(op="revert", profile="owner", write_id=done["write_id"])

    assert answer.get("code") == "invalid_value", answer
    assert "the journal holds no configuration of 'Total' to put back" in answer["error"], answer
    assert source_patches(fake) == sent


@pytest.mark.parametrize("mode", [5, [], ["dual_property"], {}],
                         ids=["a number", "an empty list", "a list", "an object"])
def test_a_relation_whose_mode_before_the_row_does_not_say_is_not_put_back(
    daemon: Daemon, fake: FakeNotion, mode: object
) -> None:
    owner = fake.source(DS_MAIN)["properties"]["Owner"]
    done = schema_call(daemon, [{"op": "set_config", "property": "Owner",
                                 "config": owner["relation"]}], profile="owner_and_people")
    held = _held(daemon, done, "before_json")
    held["properties"][owner["id"]]["relation"]["type"] = mode
    _before_is(daemon, done, json.dumps(held))
    sent = source_patches(fake)

    answer = daemon.call(op="revert", profile="owner_and_people", write_id=done["write_id"])

    assert answer.get("code") == "invalid_value", answer
    assert f"the journal holds no property {owner['id']} to put back" in answer["error"], answer
    assert source_patches(fake) == sent


@pytest.mark.parametrize("spoil, refused", [
    (lambda prop: prop["relation"].pop("type"), None),
    (lambda prop: prop["relation"].update(type=None), None),
    (lambda prop: prop.update(relation="text"), "holds no target of relation 'Owner' to put back"),
    (lambda prop: prop.update(relation=None), "holds no target of relation 'Owner' to put back"),
], ids=["no mode", "a mode of null", "a configuration that is a text", "one of null"])
def test_a_relation_is_put_back_by_its_target_whether_its_mode_is_said_or_not(
    daemon: Daemon, fake: FakeNotion, spoil: Callable[[dict], object], refused: str | None
) -> None:
    owner = fake.source(DS_MAIN)["properties"]["Owner"]
    done = schema_call(daemon, [{"op": "set_config", "property": "Owner",
                                 "config": owner["relation"]}], profile="owner_and_people")
    held = _held(daemon, done, "before_json")
    spoil(held["properties"][owner["id"]])
    _before_is(daemon, done, json.dumps(held))

    answer = daemon.call(op="revert", profile="owner_and_people", write_id=done["write_id"])

    assert answer["ok"] is (refused is None), answer
    assert (refused or "") in answer.get("error", ""), answer
    assert len(source_patches(fake)) == (2 if refused is None else 1)


@pytest.mark.parametrize("left", ["null", "{}"])
@pytest.mark.parametrize("op", ["trash_database", "restore_database"])
def test_the_trash_of_a_database_is_undone_whatever_its_row_says_it_left(
    daemon: Daemon, fake: FakeNotion, op: str, left: str
) -> None:
    """The op says what was done, and in the trash or out of it is all there is to put back."""
    trashed = op == "trash_database"
    fake.database(DB_MAIN)["in_trash"] = not trashed
    done = daemon.call(op=op, profile="owner", collection="example_db")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (left, done["write_id"]))

    undone = daemon.call(op="revert", profile="owner", write_id=done["write_id"])

    assert undone["ok"] is True, undone
    assert fake.database(DB_MAIN)["in_trash"] is not trashed


# -- views ------------------------------------------------------


def views_of(fake: FakeNotion, ds_id: str = DS_MAIN) -> list[dict]:
    return [v for v in fake.views().values() if v["data_source_id"] == ds_id]


def view_requests(fake: FakeNotion) -> list[tuple[str, str, object]]:
    return [(m, p, b) for m, p, b, _h in fake.requests
            if p.startswith("/v1/views") and m != "GET"]


def test_list_views_reads_every_view_of_the_collection(daemon: Daemon, fake: FakeNotion) -> None:
    answer = daemon.call(op="list_views", profile="owner", collection="example_db")

    assert answer["ok"] is True, answer
    assert answer["collection"] == "example_db"
    (view,) = answer["views"]
    assert view["name"] == "Default view" and view["type"] == "table"
    assert view["database_id"] == DB_MAIN and view["data_source_id"] == DS_MAIN
    assert {"id", "url", "filter", "sorts", "quick_filters", "configuration"} <= set(view)
    # A read: no row in the journal of writes.
    assert daemon.writes() == []


def test_list_views_reads_every_view_past_the_first_page_of_them(
    daemon: Daemon, fake: FakeNotion
) -> None:
    for n in range(100):  # with the one there is, one more than a page of the listing holds
        fake._new_view({"data_source_id": DS_MAIN, "database_id": DB_MAIN,
                        "name": f"View {n}", "type": "table"})

    answer = daemon.call(op="list_views", profile="owner", collection="example_db")

    assert answer["ok"] is True, answer
    assert [view["name"] for view in answer["views"]] == [
        "Default view", *(f"View {n}" for n in range(100))]


def test_list_views_gives_the_ids_a_configuration_names_properties_by(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Notion gives the id of a property encoded in the schema and as it is in a view."""
    held = json.loads(daemon.conn.execute(
        "SELECT schema_json FROM data_sources WHERE id = ?", (DS_MAIN,)).fetchone()[0])
    held["properties"]["Status"]["id"] = "%5C%60Sj"
    daemon.conn.execute("UPDATE data_sources SET schema_json = ? WHERE id = ?",
                        (json.dumps(held), DS_MAIN))
    daemon.conn.commit()

    answer = daemon.call(op="list_views", profile="owner", collection="example_db")

    ids = answer["property_ids"]
    assert ids["Status"] == "\\`Sj"
    assert ids["Amount"] == "eamt"
    assert set(ids) == set(held["properties"])


# What Notion answers for a view of a type its API does not support, as a wiki database has.
UNSUPPORTED = json.dumps({"object": "error", "status": 400, "code": "validation_error",
                          "message": "Unsupported view type: page"}).encode()


def add_views(fake: FakeNotion, n: int) -> list[str]:
    """`n` views more of the collection; the ids of all it has, as Notion lists them."""
    for i in range(n):
        fake._new_view({"data_source_id": DS_MAIN, "database_id": DB_MAIN,
                        "name": f"View {i}", "type": "table"})
    return [v["id"] for v in views_of(fake)]


def turn_round(fake: FakeNotion) -> None:
    """Notion lists the views in another order from now on."""
    views = fake.views()
    held = list(views.items())[::-1]
    views.clear()
    views.update(held)


def list_views(daemon: Daemon, **more: object) -> dict:
    return daemon.call(op="list_views", profile="owner", collection="example_db", **more)


def test_a_view_notion_refuses_is_unread_and_the_others_come(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first, refused, last = add_views(fake, 2)
    fake.fail(f"/v1/views/{refused}", 400, 1, method="GET", raw=UNSUPPORTED)

    answer = list_views(daemon)

    assert answer["ok"] is True, answer
    assert [v["id"] for v in answer["views"]] == [first, last]
    assert answer["unread"] == [
        {"id": refused, "error": "HTTP 400 validation_error: Unsupported view type: page"}]
    assert "next" not in answer


@pytest.mark.parametrize("status", [403, 404])
def test_a_view_gone_or_not_shared_is_unread_too(
    daemon: Daemon, fake: FakeNotion, status: int
) -> None:
    first, refused, last = add_views(fake, 2)
    fake.fail(f"/v1/views/{refused}", status, 1, method="GET")

    answer = list_views(daemon)

    assert answer["ok"] is True, answer
    assert [v["id"] for v in answer["views"]] == [first, last]
    (unread,) = answer["unread"]
    assert unread["id"] == refused and unread["error"].startswith(f"HTTP {status} ")


def reads_of(fake: FakeNotion, view_id: str) -> int:
    return [(m, p) for m, p, _b, _h in fake.requests].count(("GET", f"/v1/views/{view_id}"))


@pytest.mark.parametrize(("status", "nth"), [
    (401, 1), (408, 1), (409, 1), (429, 0), (503, 0)])
def test_a_failure_that_is_not_of_the_view_ends_list_views(
    daemon: Daemon, fake: FakeNotion, status: int, nth: int
) -> None:
    """One of the moment, a 429 or a 503, only where no view has been read."""
    failed = add_views(fake, 2)[nth]
    fake.fail(f"/v1/views/{failed}", status, 50, method="GET")

    answer = list_views(daemon)

    assert answer["ok"] is False, answer
    assert "views" not in answer and "unread" not in answer


@pytest.mark.parametrize("status", [429, 503])
def test_list_views_stops_at_a_view_notion_does_not_serve_now_and_goes_on_from_it(
    daemon: Daemon, fake: FakeNotion, status: int
) -> None:
    first, failed, last = add_views(fake, 2)
    fake.fail(f"/v1/views/{failed}", status, 50, retry_after="300", method="GET")

    answer = list_views(daemon)

    assert answer["ok"] is True, answer
    assert [v["id"] for v in answer["views"]] == [first] and answer["next"] == first
    assert "unread" not in answer
    # The pause a 429 asks for is not waited out: the other writes wait for this call.
    assert status != 429 or reads_of(fake, failed) == 1

    fake.clear_failures()
    rest = list_views(daemon, after=answer["next"])

    assert [v["id"] for v in rest["views"]] == [failed, last]
    assert "next" not in rest and "unread" not in rest


def test_no_view_is_asked_for_again_past_the_time_of_list_views(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, failed, _last = add_views(fake, 2)
    fake.fail(f"/v1/views/{failed}", 503, 50, method="GET")
    monkeypatch.setattr(writes_admin, "VIEWS_S", 0.4)  # less than the first back-off step

    answer = list_views(daemon)

    assert [v["id"] for v in answer["views"]] == [first] and answer["next"] == first
    assert reads_of(fake, failed) <= 1


def test_the_first_view_of_a_call_is_asked_for_again_after_a_429(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Else no call would get past it while Notion answers 429 now and then."""
    ids = add_views(fake, 2)
    fake.fail(f"/v1/views/{ids[0]}", 429, 1, method="GET")

    answer = list_views(daemon)

    assert answer["ok"] is True, answer
    assert [v["id"] for v in answer["views"]] == ids and "next" not in answer


def test_the_time_of_list_views_counts_the_list_of_ids_too(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, *_others = add_views(fake, 2)
    waits = iter([0.6])
    fake.slow("GET", lambda: time.sleep(next(waits, 0)))
    monkeypatch.setattr(writes_admin, "VIEWS_S", 0.5)

    answer = list_views(daemon)

    assert [v["id"] for v in answer["views"]] == [first] and answer["next"] == first


def test_views_past_the_characters_of_one_answer_come_in_the_next(
    daemon: Daemon, fake: FakeNotion
) -> None:
    ids = add_views(fake, 7)
    for view in fake.views().values():
        view["name"] = "n" * (ANSWER_CHARS_MAX * 2 // 5)

    answers = [list_views(daemon)]
    while "next" in answers[-1] and len(answers) < len(ids):
        answers.append(list_views(daemon, after=answers[-1]["next"]))

    # The third passes the bound, and the call stops after it.
    assert [len(a["views"]) for a in answers] == [3, 3, 2]
    assert [v["id"] for a in answers for v in a["views"]] == ids


def test_a_view_notion_gives_only_the_type_of_is_unread(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The schema of the API allows such an answer: shown as a view, it would have no
    filter and no sorts, as if it were known to have none."""
    whole, partial = add_views(fake, 1)
    view = fake.views()[partial]
    # `data_source_id` is what the fake lists the views of a data source by.
    for key in set(view) - {"object", "id", "parent", "type", "data_source_id"}:
        del view[key]

    answer = list_views(daemon)

    assert [v["id"] for v in answer["views"]] == [whole]
    assert answer["unread"] == [
        {"id": partial, "error": "Notion gave only the type of the view: table"}]


@pytest.mark.parametrize(("bound", "least"), [("VIEWS_S", 0.0), ("ANSWER_CHARS_MAX", 1)])
def test_the_calls_of_list_views_together_give_each_view_once(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, bound: str, least: float
) -> None:
    """Though the view a call stopped at is deleted before the next one, and Notion then
    lists the rest in another order."""
    ids = add_views(fake, 4)
    monkeypatch.setattr(writes_admin, bound, least)

    seen: list[str] = []
    answer = list_views(daemon)
    for _ in ids:
        seen += [v["id"] for v in answer["views"]]
        if "next" not in answer:
            break
        del fake.views()[answer["next"]]
        turn_round(fake)
        answer = list_views(daemon, after=answer["next"])

    assert "next" not in answer
    assert sorted(seen) == sorted(ids)


def test_list_views_goes_on_past_a_view_it_could_not_read(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused, other = add_views(fake, 1)
    fake.fail(f"/v1/views/{refused}", 400, 5, method="GET", raw=UNSUPPORTED)
    monkeypatch.setattr(writes_admin, "VIEWS_S", 0.0)

    answer = list_views(daemon)
    rest = list_views(daemon, after=answer["next"])

    assert (answer["views"], [u["id"] for u in answer["unread"]]) == ([], [refused])
    assert [v["id"] for v in rest["views"]] == [other]
    assert "unread" not in rest and "next" not in rest


def test_views_come_in_the_order_notion_lists_them(daemon: Daemon, fake: FakeNotion) -> None:
    ids = add_views(fake, 3)
    turn_round(fake)

    assert [v["id"] for v in list_views(daemon)["views"]] == ids[::-1]


def test_after_of_list_views_is_an_id(daemon: Daemon, fake: FakeNotion) -> None:
    asked = len(fake.requests)

    answer = list_views(daemon, after="x")

    assert answer["code"] == "invalid_value" and "after must be the next" in answer["error"]
    assert len(fake.requests) == asked


def test_list_views_ends_before_the_wait_for_its_answer_does() -> None:
    """With the request under way as its time ran out."""
    assert writes_admin.VIEWS_S + REQUEST_S < ANSWER_TIMEOUT_S


@pytest.mark.parametrize("request_", [
    {"op": "update_view", "name": "Open"}, {"op": "delete_view"},
], ids=["update_view", "delete_view"])
def test_a_view_notion_refuses_to_give_is_neither_changed_nor_deleted(
    daemon: Daemon, fake: FakeNotion, request_: dict
) -> None:
    """Which collection it shows is not known, nor then whether the profile may."""
    _first, refused = add_views(fake, 1)
    fake.fail(f"/v1/views/{refused}", 400, 5, method="GET", raw=UNSUPPORTED)

    answer = daemon.call(profile="owner", view_id=refused, **request_)

    assert answer["code"] == "notion_error", answer
    assert "HTTP 400 validation_error: Unsupported view type: page" in answer["error"]
    assert view_requests(fake) == []
    assert [(r["op"], r["state"]) for r in daemon.writes()] == [(request_["op"], "failed")]


@pytest.mark.parametrize(("profile", "collection", "code"), [
    ("keeper", "example_db", "forbidden"),
    ("owner", "no_such", "unknown_collection"),
    ("no_such", "example_db", "config_invalid"),
    ("owner", "example_db", "notion_error"),
])
def test_a_list_views_refused_or_failed_leaves_no_row_either(
    daemon: Daemon, fake: FakeNotion, profile: str, collection: str, code: str
) -> None:
    if code == "notion_error":
        fake.fail("/v1/views", 400, 1, method="GET")

    answer = daemon.call(op="list_views", profile=profile, collection=collection)

    assert (answer["code"], answer["write_id"]) == (code, None), answer
    assert daemon.writes() == []


@pytest.mark.parametrize(("request_", "code", "said", "rows"), [
    ({"op": "list_views"}, "sync_down", "nothing was read", []),
    ({"op": "create_view", "name": "Open", "type": "table"}, "internal_error",
     "nothing was written", [("create_view", "failed", "RuntimeError")]),
], ids=["list_views", "create_view"])
def test_a_bug_in_the_daemon_ends_list_views_as_a_read(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    request_: dict, code: str, said: str, rows: list[tuple[str, str, str]]
) -> None:
    """As it ends read_body; the write beside it is still told as a write."""
    def broken(*_args: object, **_more: object) -> dict:
        raise RuntimeError("a bug of ours")

    monkeypatch.setattr(daemon.client, "_send", broken)

    answer = daemon.call(profile="owner", collection="example_db", **request_)

    assert answer["code"] == code, answer
    assert answer["error"] == f"{code}: internal error: RuntimeError; {said}"
    assert [(r["op"], r["state"], r["reason"]) for r in daemon.writes()] == rows
    assert _logged(caplog) == 1


def test_a_daemon_stopping_in_a_list_views_is_sync_down(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stopped(*_args: object, **_more: object) -> dict:
        raise Stopped

    monkeypatch.setattr(daemon.client, "_send", stopped)

    answer = daemon.call(op="list_views", profile="owner", collection="example_db")

    assert answer["code"] == "sync_down" and "stopping" in answer["error"], answer
    assert "written" not in answer["error"] and daemon.writes() == [], answer


def test_a_daemon_stopping_between_two_views_is_no_failure_of_the_read(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture
) -> None:
    """Told as any stop, and not logged as a call that broke."""
    add_views(fake, 1)
    get_view, given = daemon.client.get_view, list[str]()

    def stopped(view_id: str) -> dict:
        if given:
            raise Stopped
        given.append(view_id)
        return get_view(view_id)

    monkeypatch.setattr(daemon.client, "get_view", stopped)

    answer = list_views(daemon)

    assert len(given) == 1
    assert answer["code"] == "sync_down" and "stopping" in answer["error"], answer
    assert [r for r in caplog.records if r.exc_info] == []


def test_list_views_takes_no_dry_run(daemon: Daemon, fake: FakeNotion) -> None:
    answer = daemon.call(op="list_views", profile="owner", collection="example_db", dry_run=True)

    assert (answer["ok"], answer.get("code")) == (False, "invalid_value"), answer
    assert "dry_run" in answer["error"]
    assert view_requests(fake) == []


def test_create_view_posts_into_the_collection_s_database(daemon: Daemon, fake: FakeNotion) -> None:
    answer = daemon.call(op="create_view", profile="owner", collection="example_db",
                         name="Open", type="board",
                         filter={"property": "Done", "checkbox": {"equals": False}},
                         sorts=[{"property": "Due", "direction": "ascending"}],
                         position={"type": "start"})

    assert answer["ok"] is True, answer
    assert view_requests(fake) == [("POST", "/v1/views", {
        "data_source_id": DS_MAIN, "database_id": DB_MAIN, "name": "Open", "type": "board",
        "filter": {"property": "Done", "checkbox": {"equals": False}},
        "sorts": [{"property": "Due", "direction": "ascending"}],
        "position": {"type": "start"},
    })]
    view = answer["view"]
    assert view["name"] == "Open" and view["id"] in fake.views()
    (row,) = daemon.writes()
    assert row["op"] == "create_view" and row["state"] == "done"
    assert row["target_kind"] == "view" and row["target_id"] == view["id"]
    assert row["collection"] == "example_db"


@pytest.mark.parametrize(("request_", "says"), [
    ({"type": "board"}, "name"),
    ({"name": "x", "type": "spreadsheet"}, "type"),
    ({"name": "x", "type": "dashboard"}, "dashboard"),
    ({"name": "x", "type": "table", "sorts": "Due"}, "sorts"),
])
def test_create_view_checks_its_request(
    daemon: Daemon, fake: FakeNotion, request_: dict, says: str
) -> None:
    answer = daemon.call(op="create_view", profile="owner", collection="example_db", **request_)
    assert answer["code"] == "invalid_value", answer
    assert says in answer["error"]
    assert view_requests(fake) == []


def test_a_lost_answer_to_create_view_is_unknown(daemon: Daemon, fake: FakeNotion) -> None:
    fake.fail("/v1/views$", 502, 1, method="POST", applied=True)
    answer = daemon.call(op="create_view", profile="owner", collection="example_db",
                         name="Open", type="table")
    assert answer["code"] == "outcome_unknown", answer
    assert "list_views" in answer["error"]
    assert answer["error"].endswith("see whether the view was made before making it again"), answer
    assert len(view_requests(fake)) == 1
    assert daemon.writes()[0]["state"] == "unknown"


def test_update_view_patches_only_what_is_given(daemon: Daemon, fake: FakeNotion) -> None:
    (view,) = views_of(fake)
    answer = daemon.call(op="update_view", profile="owner", view_id=view["id"],
                         name="Everything", filter=None)
    assert answer["ok"] is True, answer
    assert view_requests(fake) == [("PATCH", f"/v1/views/{view['id']}",
                                    {"name": "Everything", "filter": None})]
    assert answer["diff"] == {"name": ["Default view", "Everything"], "filter": [None, None]}
    assert answer["view"]["name"] == "Everything"
    (row,) = daemon.writes()
    assert row["target_kind"] == "view" and row["collection"] == "example_db"


def test_the_diff_of_a_view_is_by_the_field_it_changed(daemon: Daemon, fake: FakeNotion) -> None:
    (view,) = views_of(fake)
    answer = daemon.call(op="update_view", profile="owner", view_id=view["id"],
                         sorts=[{"property": "Due", "direction": "ascending"}],
                         quick_filters={"Done": {"checkbox": {"equals": True}}},
                         configuration={"type": "table"})
    assert answer["ok"] is True, answer
    assert {"sorts", "quick_filters", "configuration"} <= set(answer["diff"])


def test_a_view_named_by_its_id_spelled_otherwise_is_journaled_as_the_api_spells_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    # `list_writes` finds the rows of a target by its id compared as it is stored.
    (view,) = views_of(fake)
    daemon.call(op="update_view", profile="owner", view_id=view["id"].replace("-", "").upper(),
                name="Everything")
    (row,) = daemon.writes()
    assert (row["target_kind"], row["target_id"]) == ("view", view["id"])


@pytest.mark.parametrize(("op", "extra"), [("update_view", {"name": "x"}), ("delete_view", {})])
def test_a_view_id_in_capitals_without_dashes_goes_to_notion_as_the_api_spells_it(
    daemon: Daemon, fake: FakeNotion, op: str, extra: dict
) -> None:
    # Notion answers 400 "should be a valid uuid" to such an id in the path.
    # The last view of a database cannot be deleted: one more is made first.
    view = daemon.call(op="create_view", profile="owner", collection="example_db",
                       name="Open", type="table")["view"]
    answer = daemon.call(op=op, profile="owner", view_id=view["id"].replace("-", "").upper(),
                         **extra)
    assert answer["ok"] is True, answer
    paths = [p for _m, p, _b, _h in fake.requests if p.startswith("/v1/views/")]
    assert paths and set(paths) == {f"/v1/views/{view['id']}"}, paths


def test_a_view_to_follow_named_in_capitals_goes_to_notion_as_the_api_spells_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    (view,) = views_of(fake)
    answer = daemon.call(op="create_view", profile="owner", collection="example_db",
                         name="Next", type="table",
                         position={"type": "after_view",
                                   "view_id": view["id"].replace("-", "").upper()})
    assert answer["ok"] is True, answer
    ((_m, _p, body),) = view_requests(fake)
    assert isinstance(body, dict)
    assert body["position"] == {"type": "after_view", "view_id": view["id"]}


def test_a_view_of_a_collection_out_of_the_profile_is_forbidden(
    daemon: Daemon, fake: FakeNotion
) -> None:
    (view,) = views_of(fake, DS_PEOPLE)
    for op, extra in (("update_view", {"name": "x"}), ("delete_view", {})):
        answer = daemon.call(op=op, profile="owner", view_id=view["id"], **extra)
        assert answer["code"] == "forbidden", answer
    assert view_requests(fake) == []


def test_a_view_of_a_data_source_trove_does_not_sync_is_unknown(
    daemon: Daemon, fake: FakeNotion
) -> None:
    (view,) = views_of(fake)
    view["data_source_id"] = "00000000-0000-4000-8000-0000000000e9"
    answer = daemon.call(op="delete_view", profile="owner", view_id=view["id"])
    assert answer["code"] == "unknown_collection", answer
    assert view_requests(fake) == []


def test_a_view_id_that_is_not_an_id_sends_nothing(daemon: Daemon, fake: FakeNotion) -> None:
    for op, extra in (("update_view", {"name": "x"}), ("delete_view", {})):
        for view_id in ("..", "../pages/x", "not-an-id"):
            answer = daemon.call(op=op, profile="owner", view_id=view_id, **extra)
            assert answer["code"] == "invalid_value", answer
    assert [p for _m, p, _b, _h in fake.requests if p.startswith("/v1/views")] == []


def test_a_dry_run_of_a_view_write_sends_no_write_and_says_what_it_would_send(
    daemon: Daemon, fake: FakeNotion
) -> None:
    (view,) = views_of(fake)
    path = f"/v1/views/{view['id']}"
    cases = [
        ({"op": "create_view", "collection": "example_db", "name": "Open", "type": "table"},
         {"method": "POST", "path": "/v1/views", "body": {
             "data_source_id": DS_MAIN, "database_id": DB_MAIN, "name": "Open",
             "type": "table"}}),
        ({"op": "update_view", "view_id": view["id"], "name": "Everything"},
         {"method": "PATCH", "path": path, "body": {"name": "Everything"}}),
        ({"op": "delete_view", "view_id": view["id"]}, {"method": "DELETE", "path": path}),
    ]
    for request, shown in cases:
        answer = daemon.call(profile="owner", dry_run=True, **request)

        assert list(answer) == ["ok", "dry_run", "write_id", "notion_request"]
        assert answer["ok"] is True and answer["dry_run"] is True, answer
        assert answer["notion_request"] == shown
        assert daemon.writes()[-1]["state"] == "dry_run"
    assert view_requests(fake) == []
    assert [v["name"] for v in views_of(fake)] == ["Default view"]


@pytest.mark.parametrize("op", ["apply_template", "apply_template_destructive"])
def test_a_dry_run_of_a_template_sends_no_write_and_says_what_it_would_send(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    extra: dict[str, object] = {}
    if op == "apply_template_destructive":
        extra["expected_body_version"] = daemon.call(op="read_body", page_id=P1)["body_version"]
    daemon.mark = len(fake.requests)

    answer = daemon.call(op=op, profile="owner", page_id=P1, template="default",
                         dry_run=True, **extra)

    assert list(answer) == ["ok", "dry_run", "write_id", "notion_request"]
    assert answer["ok"] is True and answer["dry_run"] is True, answer
    sent = answer["notion_request"]
    assert (sent["method"], sent["path"]) == ("PATCH", f"/v1/pages/{P1}")
    assert sent["body"]["template"] == {"type": "default"}
    assert sent["body"].get("erase_content", False) is (op == "apply_template_destructive")
    assert daemon.writes()[-1]["state"] == "dry_run"
    assert daemon.sent() == []


@pytest.mark.parametrize("op", ["update_schema", "update_database", "create_view", "update_view"])
def test_a_write_that_landed_and_then_broke_in_the_daemon_is_a_failed_row_that_says_so(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The request went and Notion did it; the daemon broke making the answer. The
    journal, which `list_writes` and `revert` read, must not say it did not land."""
    request: dict[str, object] = {"op": op, "profile": "owner", "caller": "t",
                                  "collection": "example_db"}
    if op == "update_schema":
        request |= {"changes": [{"op": "rename_property", "property": "Notes",
                                 "name": "Remarks"}],
                    "expected_schema_hash": stored_hash(daemon)}
        target: tuple[object, str] = (passes, "schema_read_again")
    elif op == "update_database":
        request["title"] = "Examples"
        target = (writes_admin, "_database_shown")
    elif op == "create_view":
        request |= {"name": "Open", "type": "table"}
        target = (writes_admin, "_view_shown")
    else:
        (view,) = views_of(fake)
        request = {"op": op, "profile": "owner", "caller": "t", "view_id": view["id"],
                   "name": "Everything"}
        target = (writes_admin, "_view_shown")

    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("the answer could not be made")

    monkeypatch.setattr(*target, broken)
    may_have_landed(daemon.service.handle(request, os.getuid()))

    row = daemon.writes()[-1]
    assert (row["op"], row["state"]) == (op, "failed")
    assert row["reason"] == f"{LANDED_THEN_FAILED}: RuntimeError"
    assert len([m for m, p, _b, _h in fake.requests if m in ("PATCH", "POST")
                and not p.endswith("/query")]) == 1


def test_delete_view_and_its_row(daemon: Daemon, fake: FakeNotion) -> None:
    made = daemon.call(op="create_view", profile="owner", collection="example_db",
                       name="Open", type="table")
    answer = daemon.call(op="delete_view", profile="owner", view_id=made["view"]["id"])
    assert answer["ok"] is True, answer
    assert made["view"]["id"] not in fake.views()
    row = daemon.writes()[-1]
    assert row["op"] == "delete_view" and row["state"] == "done"
    assert json.loads(row["before_json"])["name"] == "Open"

    answer = daemon.call(op="revert", profile="owner", write_id=row["id"])
    assert answer["code"] == "invalid_value", answer
    assert "create_view from the row's `before`" in answer["error"]


def test_a_lost_answer_to_a_delete_that_landed_is_done_and_not_sent_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    made = daemon.call(op="create_view", profile="owner", collection="example_db",
                       name="Open", type="table")
    view_id = made["view"]["id"]
    fake.fail(f"/v1/views/{view_id}$", 502, 1, method="DELETE", applied=True)

    answer = daemon.call(op="delete_view", profile="owner", view_id=view_id)

    assert answer["ok"] is True, answer
    assert view_id not in fake.views()
    sent = [(m, p) for m, p, _b, _h in fake.requests if p == f"/v1/views/{view_id}"]
    # The view read for its collection, the DELETE once, the read that finds it gone.
    assert [m for m, _p in sent] == ["GET", "DELETE", "GET"]
    assert daemon.writes()[-1]["state"] == "done"


def test_the_last_view_is_notion_s_to_refuse(daemon: Daemon, fake: FakeNotion) -> None:
    (view,) = views_of(fake)
    answer = daemon.call(op="delete_view", profile="owner", view_id=view["id"])
    assert answer["code"] == "notion_error", answer
    assert daemon.writes()[0]["state"] == "failed"


def test_revert_of_create_view_deletes_it(daemon: Daemon, fake: FakeNotion) -> None:
    made = daemon.call(op="create_view", profile="owner", collection="example_db",
                       name="Open", type="table")
    answer = daemon.call(op="revert", profile="owner", write_id=made["write_id"])
    assert answer["ok"] is True, answer
    assert made["view"]["id"] not in fake.views()
    assert view_requests(fake)[-1][:2] == ("DELETE", f"/v1/views/{made['view']['id']}")
    rows = daemon.writes()
    assert rows[0]["reverted_by"] == rows[1]["id"]
    # A delete has no revert: the revert of this revert is refused.
    again = daemon.call(op="revert", profile="owner", write_id=answer["write_id"])
    assert again["code"] == "invalid_value", again


@pytest.mark.parametrize(("field", "theirs"), [
    ("name", "Theirs"),
    ("type", "board"),
    ("filter", {"property": "Done", "checkbox": {"equals": True}}),
    ("sorts", None),
    ("quick_filters", {"Done": {"checkbox": {"equals": True}}}),
    ("configuration", {"type": "table", "wrap_cells": True}),
])
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry run", "revert"])
def test_revert_of_create_view_leaves_a_view_changed_since(
    daemon: Daemon, fake: FakeNotion, field: str, theirs: object, dry_run: bool
) -> None:
    made = daemon.call(op="create_view", profile="owner", collection="example_db",
                       name="Open", type="table",
                       sorts=[{"property": "Due", "direction": "ascending"}])
    view_id = made["view"]["id"]
    fake.views()[view_id][field] = theirs

    answer = daemon.call(op="revert", profile="owner", write_id=made["write_id"],
                         dry_run=dry_run)

    assert answer.get("code") == "version_conflict", answer
    assert answer["error"].endswith(
        f"the view changed after the write: {field}; delete_view deletes it all the same"), answer
    assert fake.views()[view_id][field] == theirs
    assert [m for m, _p, _b in view_requests(fake)] == ["POST"]
    rows = daemon.writes()
    assert rows[-1]["state"] == "refused" and rows[0]["reverted_by"] is None

    # What the refusal advises.
    assert daemon.call(op="delete_view", profile="owner", view_id=view_id)["ok"] is True
    assert view_id not in fake.views()


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry run", "revert"])
def test_revert_of_create_view_leaves_a_view_that_shows_another_collection_now(
    daemon: Daemon, fake: FakeNotion, dry_run: bool
) -> None:
    """The profile holds admin on both: the level does not stop it."""
    daemon.profiles_path.write_text(
        PROFILES_4 + '\n[profiles.both]\nadmin = ["example_db", "other_db"]\n')
    made = daemon.call(op="create_view", profile="both", collection="example_db",
                       name="Open", type="table")
    view_id = made["view"]["id"]
    fake.views()[view_id]["data_source_id"] = DS_OTHER

    answer = daemon.call(op="revert", profile="both", write_id=made["write_id"],
                         dry_run=dry_run)

    assert answer.get("code") == "version_conflict", answer
    assert "data_source_id; delete_view deletes it all the same" in answer["error"], answer
    assert view_id in fake.views()


def test_revert_of_create_view_compares_what_notion_answered_not_what_was_asked(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Notion names a property by its id and writes out the configuration; a key one answer
    has as null, another may leave out. Its link is no edit of the view."""
    new_view = fake._new_view

    def spelled(body: dict) -> dict:
        view = new_view(body)
        view["sorts"] = [{"property": "edue", "direction": "ascending"}]
        view["configuration"] = {"type": "table", "properties": [{"property_id": "edue"}]}
        return {key: value for key, value in view.items() if key != "filter"}

    monkeypatch.setattr(fake, "_new_view", spelled)
    made = daemon.call(op="create_view", profile="owner", collection="example_db",
                       name="Open", type="table",
                       sorts=[{"property": "Due", "direction": "ascending"}])
    view = fake.views()[made["view"]["id"]]
    assert view["filter"] is None and view["quick_filters"] is None
    del view["quick_filters"]
    view["url"] = "https://www.notion.so/elsewhere"

    dry = daemon.call(op="revert", profile="owner", write_id=made["write_id"], dry_run=True)
    assert dry["ok"] is True and view["id"] in fake.views(), dry
    answer = daemon.call(op="revert", profile="owner", write_id=made["write_id"])

    assert answer["ok"] is True, answer
    assert view["id"] not in fake.views()


@pytest.mark.parametrize("held", [None, '{"id": "x", "object": "view"}'],
                         ids=["none", "the id alone"])
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry run", "revert"])
def test_revert_of_create_view_without_the_view_it_left_deletes_nothing(
    daemon: Daemon, fake: FakeNotion, held: str | None, dry_run: bool
) -> None:
    made = daemon.call(op="create_view", profile="owner", collection="example_db",
                       name="Open", type="table")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (held, made["write_id"]))

    answer = daemon.call(op="revert", profile="owner", write_id=made["write_id"],
                         dry_run=dry_run)

    assert answer.get("code") == "invalid_value", answer
    assert "holds no view as it was made" in answer["error"], answer
    assert "delete_view" in answer["error"], answer
    assert made["view"]["id"] in fake.views()


def test_revert_of_update_view_puts_back_its_fields(daemon: Daemon, fake: FakeNotion) -> None:
    (view,) = views_of(fake)
    view["sorts"] = [{"property": "Due", "direction": "descending"}]
    first = daemon.call(op="update_view", profile="owner", view_id=view["id"],
                        name="Everything", sorts=None)
    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])
    assert answer["ok"] is True, answer
    assert view_requests(fake)[-1] == ("PATCH", f"/v1/views/{view['id']}", {
        "name": "Default view", "sorts": [{"property": "Due", "direction": "descending"}]})

    first = daemon.call(op="update_view", profile="owner", view_id=view["id"], name="Again")
    fake.views()[view["id"]]["name"] = "Someone else's"
    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])
    assert answer["code"] == "version_conflict", answer


def _board(column: str, name: str, dated: str = "edue", date: str = "Due",
           cover: str = "Photo") -> dict:
    """The configuration of a view as Notion writes it out: beside the id of a property, its
    name."""
    return {"type": "board",
            "properties": [{"property_id": "edue", "property_name": date, "visible": True}],
            "group_by": {"property_id": column, "property_name": name, "type": "select"},
            "date_property_id": dated, "date_property_name": date,
            "cover": {"property_id": None, "property_name": cover}}


@pytest.mark.parametrize(("now", "refused"), [
    (_board("esta", "State", date="Deadline"), False),   # both properties renamed
    (_board("epri", "Status"), True),                    # another column of the same name
    (_board("esta", "Status", dated="eopn"), True),
    (_board("esta", "Status", cover="Scan"), True),      # no id says it is the same one
], ids=["renamed", "another column", "another date", "a name alone"])
@pytest.mark.parametrize("op", ["create_view", "update_view"])
def test_a_property_renamed_since_is_no_change_of_a_view(
    daemon: Daemon, fake: FakeNotion, op: str, now: dict, refused: bool
) -> None:
    """The revert compares the properties of a configuration by their ids."""
    if op == "create_view":
        said = daemon.call(op=op, profile="owner", collection="example_db", name="Open",
                           type="board", configuration=_board("esta", "Status"))
        view_id = said["view"]["id"]
    else:
        (view,) = views_of(fake)
        view_id = view["id"]
        said = daemon.call(op=op, profile="owner", view_id=view_id,
                           configuration=_board("esta", "Status"))
    assert said["ok"] is True, said
    fake.views()[view_id]["configuration"] = now

    answer = daemon.call(op="revert", profile="owner", write_id=said["write_id"])

    if refused:
        assert answer.get("code") == "version_conflict", answer
        assert "changed after the write: configuration;" in answer["error"], answer
    else:
        assert answer["ok"] is True, answer


def test_update_view_clears_the_fields_it_names(daemon: Daemon, fake: FakeNotion) -> None:
    """The MCP server drops null arguments: `clear` is how a client clears a field."""
    (view,) = views_of(fake)
    view["filter"] = {"property": "Done", "checkbox": {"equals": True}}
    answer = daemon.call(op="update_view", profile="owner", view_id=view["id"],
                         clear=["filter", "sorts"])
    assert answer["ok"] is True, answer
    assert view_requests(fake) == [("PATCH", f"/v1/views/{view['id']}",
                                    {"filter": None, "sorts": None})]
    assert fake.views()[view["id"]]["filter"] is None

    answer = daemon.call(op="update_view", profile="owner", view_id=view["id"], clear=["name"])
    assert answer["code"] == "invalid_value", answer

    answer = daemon.call(op="update_view", profile="owner", view_id=view["id"],
                         filter={"property": "Done", "checkbox": {"equals": True}},
                         clear=["filter"])
    assert answer["code"] == "invalid_value", answer
    assert "given and named in clear" in answer["error"]
    assert len(view_requests(fake)) == 1


@pytest.mark.parametrize("named_by", ["Notes", "enot"], ids=["name", "id"])
def test_a_rename_of_a_property_whose_name_is_null_keeps_its_key_as_the_name(
    daemon: Daemon, fake: FakeNotion, named_by: str
) -> None:
    fake.source(DS_MAIN)["properties"]["Notes"]["name"] = None
    first = daemon.call(
        op="update_schema", profile="owner", collection="example_db",
        expected_schema_hash=schema_hash(fake.source(DS_MAIN)["properties"]),
        changes=[{"op": "rename_property", "property": named_by, "name": "Remarks"}],
    )

    assert first["ok"] is True, first
    assert list(first["diff"]) == ["Notes"]
    (prev,) = daemon.conn.execute(
        "SELECT schema_prev_json FROM data_sources WHERE id = ?", (DS_MAIN,)
    ).fetchone()
    assert json.loads(prev)["properties"]["Notes"]["name"] == "Notes"

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer["ok"] is True, answer
    assert source_patches(fake)[-1] == {"properties": {"enot": {"name": "Notes"}}}
    assert "Notes" in fake.source(DS_MAIN)["properties"]


def test_a_revert_names_a_property_whose_name_is_null_by_its_key(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.source(DS_MAIN)["properties"]["Total"]["name"] = None
    first = daemon.call(
        op="update_schema", profile="owner", collection="example_db",
        expected_schema_hash=schema_hash(fake.source(DS_MAIN)["properties"]),
        changes=[{"op": "set_config", "property": "Total", "config": {"expression": "2 + 2"}}],
    )
    assert first["ok"] is True, first

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer["ok"] is True, answer
    assert list(answer["diff"]) == ["Total"]


# -- an answer lost, and an edit made before the read that looks for the write --


def view_renamed(d: Daemon, **request: object) -> dict:
    (view,) = views_of(d.fake)
    return d.call(op="update_view", profile="owner", view_id=view["id"], **request)


def database_call(d: Daemon, **request: object) -> dict:
    return d.call(op="update_database", profile="owner", collection="example_db", **request)


SOURCE, DATABASE, VIEW = r"/data_sources/[^/]+$", r"/databases/[^/]+$", r"/views/[^/]+$"
EDITED: dict[str, tuple[str, Callable[[Daemon], dict], Callable[[FakeNotion], object]]] = {
    "the title of a collection": (
        SOURCE, lambda d: schema_call(d, [{"op": "set_title", "title": "Ours"}]),
        lambda fake: fake.source(DS_MAIN).update(title=words("Theirs"))),
    "the icon of a collection": (
        SOURCE, lambda d: schema_call(d, [{"op": "set_icon", "icon": "🌱"}]),
        lambda fake: fake.source(DS_MAIN).update(icon={"type": "emoji", "emoji": "🌵"})),
    "a property": (
        SOURCE, lambda d: schema_call(d, [RENAME]),
        lambda fake: renamed(fake, "enot", "Theirs")),
    "an added property": (
        SOURCE, lambda d: schema_call(d, [{"op": "add_property", "name": "Size",
                                           "type": "number"}]),
        lambda fake: renamed(fake, fake.source(DS_MAIN)["properties"]["Size"]["id"], "Theirs")),
    "one of two changes": (
        SOURCE, lambda d: schema_call(d, [RENAME, {"op": "set_title", "title": "Ours"}]),
        lambda fake: fake.source(DS_MAIN).update(title=[])),
    "the title of a database": (
        DATABASE, lambda d: database_call(d, title="Ours"),
        lambda fake: fake.database(DB_MAIN).update(title=words("Theirs"))),
    "the name of a view": (
        VIEW, lambda d: view_renamed(d, name="Ours"),
        lambda fake: views_of(fake)[0].update(name="Theirs")),
}


@pytest.mark.parametrize("case", EDITED)
def test_a_lost_answer_and_an_edit_since_leave_the_outcome_unknown(
    daemon: Daemon, fake: FakeNotion, case: str
) -> None:
    """The write landed and someone wrote over it: what is read is neither what was there
    before nor what was sent, and tells nothing of the write."""
    path, write, edit = EDITED[case]
    once_patched(fake, lambda: edit(fake))
    fake.fail(path, 502, 1, method="PATCH", applied=True)

    answer = write(daemon)

    assert answer.get("code") == "outcome_unknown", answer
    assert "did not land" not in answer["error"] and "read the " in answer["error"]
    target = {SOURCE: "data source", DATABASE: "database", VIEW: "view"}[path]
    assert answer["error"].endswith(f"read the {target} before writing it again"), answer
    (row,) = daemon.writes()
    assert row["state"] == "unknown" and row["reason"] == "outcome_unknown"

    def held() -> str:
        return json.dumps([fake.source(DS_MAIN), fake.database(DB_MAIN), views_of(fake)])

    sent, left = len(fake.patches()), held()
    for dry_run in (True, False):
        back = daemon.call(op="revert", profile="owner", write_id=row["id"], dry_run=dry_run)
        assert back.get("code") == "invalid_value" and "unknown" in back["error"], back
        assert f"look at the {target} first" in back["error"], back
    assert len(fake.patches()) == sent and held() == left


@pytest.mark.parametrize("case", EDITED)
def test_a_lost_answer_and_nothing_changed_is_a_write_that_did_not_land(
    daemon: Daemon, fake: FakeNotion, case: str
) -> None:
    path, write, _edit = EDITED[case]
    fake.fail(path, 502, 1, method="PATCH")

    answer = write(daemon)

    assert answer.get("code") == "notion_error", answer
    # The request may land after the read: the refusal says what that read found.
    assert "is as it was: the write did not land when last read" in answer["error"]
    assert daemon.writes()[0]["state"] == "failed"


def set_title(d: Daemon, text: str) -> dict:
    return schema_call(d, [{"op": "set_title", "title": text}])


def linked(text: str, url: str) -> list[dict]:
    return [{**part, "text": {"content": text, "link": {"url": url}}, "href": url}
            for part in words(text)]


# A text of a collection or a database: its path, where Notion holds it, its write.
TEXTS: dict[str, tuple[str, Callable[[FakeNotion], dict], str,
                       Callable[[Daemon, str], dict]]] = {
    "the title of a collection": (
        SOURCE, lambda fake: fake.source(DS_MAIN), "title", set_title),
    "the title of a database": (
        DATABASE, lambda fake: fake.database(DB_MAIN), "title",
        lambda d, text: database_call(d, title=text)),
    "the description of a database": (
        DATABASE, lambda fake: fake.database(DB_MAIN), "description",
        lambda d, text: database_call(d, description=text)),
}
FORMATTED = {"bold": words("same", bold=True), "a link": linked("same", "https://example.com/a")}


@pytest.mark.parametrize("how", FORMATTED)
@pytest.mark.parametrize("what", TEXTS)
def test_formatting_not_taken_off_after_a_lost_answer_did_not_land(
    daemon: Daemon, fake: FakeNotion, what: str, how: str
) -> None:
    path, holder, key, write = TEXTS[what]
    holder(fake)[key] = FORMATTED[how]
    fake.fail(path, 502, 1, method="PATCH")

    answer = write(daemon, "same")

    assert answer.get("code") == "notion_error", answer
    assert "did not land" in answer["error"]
    assert daemon.writes()[-1]["state"] == "failed"
    assert holder(fake)[key] == FORMATTED[how]


@pytest.mark.parametrize("how", FORMATTED)
@pytest.mark.parametrize("what", TEXTS)
def test_formatting_not_put_back_after_a_lost_answer_did_not_land(
    daemon: Daemon, fake: FakeNotion, what: str, how: str
) -> None:
    path, holder, key, write = TEXTS[what]
    holder(fake)[key] = FORMATTED[how]
    first = write(daemon, "same")
    assert first["ok"] is True, first
    fake.fail(path, 502, 1, method="PATCH")

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer.get("code") == "notion_error", answer
    assert "did not land" in answer["error"]
    assert daemon.writes()[-1]["state"] == "failed"


@pytest.mark.parametrize("back", [False, True], ids=["taken off", "put back"])
@pytest.mark.parametrize("what", TEXTS)
def test_a_text_that_landed_though_its_answer_was_lost_is_done_in_the_form_notion_keeps(
    daemon: Daemon, fake: FakeNotion, what: str, back: bool
) -> None:
    """Cut in other pieces, its address in another form."""
    path, holder, key, write = TEXTS[what]
    holder(fake)[key] = linked("same", "HTTPS://Example.com")
    first = write(daemon, "same") if back else {}
    sent = len(fake.patches()) + 1
    kept = linked("same", "https://example.com/") if back else words("sa", "me")

    def keep() -> None:
        if len(fake.patches()) == sent:
            holder(fake)[key] = kept

    fake.slow("GET", keep)
    fake.fail(path, 502, 1, method="PATCH", applied=True)

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"]) \
        if back else write(daemon, "same")

    assert answer["ok"] is True, answer
    assert daemon.writes()[-1]["state"] == "done"
    assert len(fake.patches()) == sent


@pytest.mark.parametrize("what", TEXTS)
def test_the_words_sent_formatted_by_someone_after_a_lost_answer_are_unknown(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    path, holder, key, write = TEXTS[what]
    edit_after_patch(fake, holder(fake), key, words("Ours", bold=True))
    fake.fail(path, 502, 1, method="PATCH", applied=True)

    answer = write(daemon, "Ours")

    assert answer.get("code") == "outcome_unknown", answer
    assert holder(fake)[key] == words("Ours", bold=True)


def test_an_icon_notion_hosts_read_under_another_link_is_the_one_before(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Notion signs the link of a file it hosts anew for each read: the icon is as it
    was, and the write whose answer was lost did not land."""
    held = fake.source(DS_MAIN)
    links = itertools.count()

    def signed() -> None:
        held["icon"] = {"type": "file", "file": {
            "url": f"https://files.example.com/a.png?sig={next(links)}",
            "expiry_time": "2026-10-17T08:00:00.000Z"}}

    fake.slow("GET", signed)
    fake.fail(SOURCE, 502, 1, method="PATCH")

    answer = schema_call(daemon, [{"op": "set_icon", "icon": "🌱"}])

    assert next(links) > 1  # read before the write and after it
    assert answer.get("code") == "notion_error", answer
    assert "did not land" in answer["error"]
    assert daemon.writes()[0]["state"] == "failed"


def test_a_view_there_after_a_lost_delete_was_not_deleted_whoever_edited_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    view = daemon.call(op="create_view", profile="owner", collection="example_db",
                       name="Board", type="table")["view"]
    fake.fail(VIEW, 502, 1, method="DELETE",
              then=lambda: fake.views()[view["id"]].update(name="Theirs"))

    answer = daemon.call(op="delete_view", profile="owner", view_id=view["id"])

    assert answer.get("code") == "notion_error", answer
    assert "did not land" in answer["error"]


def test_the_row_of_a_revert_of_a_database_or_a_view_names_the_write_it_reverts(
    daemon: Daemon, fake: FakeNotion
) -> None:
    trashed = daemon.call(op="trash_database", profile="owner", collection="example_db")
    untrashed = daemon.call(op="revert", profile="owner", write_id=trashed["write_id"])
    locked = daemon.call(op="update_database", profile="owner", collection="example_db",
                         is_locked=True)
    unlocked = daemon.call(op="revert", profile="owner", write_id=locked["write_id"])
    (view,) = views_of(fake)
    renamed = daemon.call(op="update_view", profile="owner", view_id=view["id"], name="X")
    named_back = daemon.call(op="revert", profile="owner", write_id=renamed["write_id"])
    made = daemon.call(op="create_view", profile="owner", collection="example_db",
                       name="Open", type="table")
    unmade = daemon.call(op="revert", profile="owner", write_id=made["write_id"])
    pairs = [(trashed, untrashed), (locked, unlocked), (renamed, named_back), (made, unmade)]
    assert all(back["ok"] for _, back in pairs), pairs

    rows = {r["id"]: r for r in daemon.writes()}

    assert [rows[back["write_id"]]["reverts"] for _, back in pairs] \
        == [write["write_id"] for write, _ in pairs]


def test_a_failed_revert_of_a_database_names_the_write_it_reverts(
    daemon: Daemon, fake: FakeNotion
) -> None:
    trashed = daemon.call(op="trash_database", profile="owner", collection="example_db")
    fake.fail(f"/v1/databases/{DB_MAIN}$", 400, 1, method="PATCH")

    back = daemon.call(op="revert", profile="owner", write_id=trashed["write_id"])

    rows = {r["id"]: r for r in daemon.writes()}
    assert rows[back["write_id"]]["state"] == "failed", back
    assert rows[back["write_id"]]["reverts"] == trashed["write_id"]
    assert rows[trashed["write_id"]]["reverted_by"] is None


def test_the_revert_of_a_revert_of_a_trash_trashes_the_database_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    trashed = daemon.call(op="trash_database", profile="owner", collection="example_db")
    back = daemon.call(op="revert", profile="owner", write_id=trashed["write_id"])

    again = daemon.call(op="revert", profile="owner", write_id=back["write_id"])

    assert again["ok"] is True, again
    assert fake.database(DB_MAIN)["in_trash"] is True
    assert {r["id"]: r["reverts"] for r in daemon.writes()}[again["write_id"]] \
        == back["write_id"]


# -- a database inline in a body goes with the page that holds it ---------------

ROW_ADMIN = PROFILES + """
[profiles.rowadmin]
admin = ["example_db"]
"""


def test_a_database_inline_in_a_body_goes_at_the_level_on_its_page_not_on_its_own(
    daemon: Daemon, fake: FakeNotion
) -> None:
    from test_body import other
    from test_read_body import _put

    daemon.profiles_path.write_text(ROW_ADMIN)
    refused = daemon.call(op="trash_database", profile="rowadmin", collection="other_db")
    db_id = database_of(DS_OTHER)
    _put(fake, P1, [{**other("child_database", {"title": "Other"}), "id": db_id,
                     "has_children": True}])
    version = daemon.call(op="read_body", page_id=P1)["body_version"]

    trashed = daemon.call(op="delete_blocks", profile="rowadmin", page_id=P1,
                          block_ids=[db_id], expected_body_version=version)

    assert refused["code"] == "forbidden", refused
    assert trashed["ok"] is True, trashed
    assert fake.deletes() == [db_id]


def test_trash_database_says_a_database_inline_in_a_body_goes_with_its_page(
    daemon: Daemon
) -> None:
    async def body(s):
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="owner", TROVE_CALLER=CALLER)

    said = tools["trash_database"].description or ""
    assert "inline in the body of a page" in said and "delete_blocks" in said \
        and "trash_page" in said, said


# -- a character Notion leaves out of a text ---------------------------------------


CUT = "U+200B: not kept, for Notion leaves such a character out of a text"


@pytest.mark.parametrize("dry_run", [False, True], ids=["done", "dry run"])
def test_a_character_notion_leaves_out_of_a_title_in_a_schema_is_said(
    daemon: Daemon, dry_run: bool
) -> None:
    answer = schema_call(daemon, [{"op": "set_title", "title": "Boo\u200bks"}], dry_run=dry_run)

    assert answer["ok"] is True, answer
    assert answer["warning"] == f"set_title: {CUT}"


@pytest.mark.parametrize("dry_run", [False, True], ids=["done", "dry run"])
@pytest.mark.parametrize(("change", "held"), [
    ({"op": "add_property", "name": "Te\u200brm", "type": "number"}, "Te\u200brm"),
    ({"op": "add_property", "name": "Term", "type": "select",
      "config": {"options": [{"name": "One"}, {"name": "Tw\u200bo"}]}}, "Tw\u200bo"),
    ({"op": "rename_property", "property": "eamt", "name": "Cou\u200bnt"}, "Cou\u200bnt"),
    ({"op": "add_options", "property": "Status",
      "options": [{"name": "Ga\u200bmma", "description": "a\u200bb"}]}, "Ga\u200bmma"),
    ({"op": "update_options", "property": "Status",
      "options": [{"name": "Alpha", "description": "a\u200bb"}]}, "a\u200bb"),
    ({"op": "change_type", "property": "Amount", "type": "select",
      "config": {"options": [{"name": "On\u200be"}]}}, "On\u200be"),
], ids=["property", "option of a new property", "new name", "option",
        "description put on an option", "option of another type"])
def test_a_name_in_a_schema_is_kept_as_sent_and_nothing_is_said(
    daemon: Daemon, fake: FakeNotion, change: dict, held: str, dry_run: bool
) -> None:
    """Notion leaves nothing out of a name, unlike a text (seen live)."""
    op = "update_schema_destructive" if change["op"] == "change_type" else "update_schema"

    answer = schema_call(daemon, [change], op=op, dry_run=dry_run)

    assert answer["ok"] is True and "warning" not in answer, answer
    kept = json.dumps(fake.source(DS_MAIN)["properties"])
    assert (json.dumps(held).strip('"') in kept) is not dry_run


def test_what_is_left_out_is_said_after_what_the_warning_says_already(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(f"/v1/data_sources/{DS_MAIN}$", 503, times=1, method="PATCH", applied=True)

    answer = schema_call(daemon, [{"op": "set_title", "title": "Boo\u200bks"}])

    assert answer["ok"] is True, answer
    assert answer["warning"].startswith("the change landed, but ")
    assert answer["warning"].endswith(f"revert does not undo this change; set_title: {CUT}")


@pytest.mark.parametrize("dry_run", [False, True], ids=["done", "dry run"])
@pytest.mark.parametrize("key", ["title", "description"])
def test_a_character_notion_leaves_out_of_a_text_of_a_database_is_said(
    daemon: Daemon, key: str, dry_run: bool
) -> None:
    def written(text: str) -> dict:
        return daemon.call(op="update_database", profile="owner", collection="example_db",
                           dry_run=dry_run, **{key: text})

    answer = written("Boo\u200bks")
    assert answer["ok"] is True, answer
    assert answer["warning"] == f"{key}: {CUT}"
    assert "warning" not in written("Two\rlines")


@pytest.mark.parametrize("dry_run", [False, True], ids=["done", "dry run"])
@pytest.mark.parametrize("op", ["create_view", "update_view"])
def test_the_name_of_a_view_is_kept_as_sent_and_nothing_is_said(
    daemon: Daemon, fake: FakeNotion, op: str, dry_run: bool
) -> None:
    asked = ({"collection": "example_db", "type": "table"} if op == "create_view"
             else {"view_id": add_views(fake, 1)[-1]})

    answer = daemon.call(op=op, profile="owner", name="Op\u200ben", dry_run=dry_run, **asked)

    assert answer["ok"] is True and "warning" not in answer, answer
    assert dry_run or answer["view"]["name"] == "Op\u200ben", answer
