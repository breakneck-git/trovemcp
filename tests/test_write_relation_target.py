"""A two-way relation changes the schema of its target too: Notion adds the
property of its other side there. A schema change that asks for one — a property
added, its configuration set, its type changed, a database made with one — needs
the level admin on the target collection as well; a target that is not a synced
collection is refused. So does a change that takes the other side of a two-way
relation away — the relation pointed elsewhere, made one-way or deleted — on the
collection it leaves. A one-way relation, and a two-way one into the collection
itself, need the level on that collection only. Every name and id is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from daemon import DS_MAIN, DS_OTHER, DS_PEOPLE, Daemon
from fake_notion import FakeNotion
from test_create_database import (
    admins_daemon,  # noqa: F401 - fixture
    posted,
)
from test_write_admin import PROFILES_4, schema_call, source_patches
from test_write_outside import ROOT, outside_daemon  # noqa: F401 - fixture

UNSYNCED = "00000000-0000-4000-8000-0000000000ff"
BOTH = """
[profiles.both]
admin = ["example_db", "other_db"]

[profiles.with_people]
admin = ["example_db", "example_people"]

[profiles.all_three]
admin = ["example_db", "example_people", "other_db"]
"""


@pytest.fixture(name="admin")
def admin_daemon(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    d = Daemon(short_dir, fake)
    d.profiles_path.write_text(PROFILES_4 + BOTH)
    yield d
    d.close()


def _two_way(target: str) -> dict:
    return {"data_source_id": target, "type": "dual_property",
            "dual_property": {"synced_property_name": "Back link"}}


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("config", [
    _two_way(DS_OTHER),
    _two_way(UNSYNCED),
    # The mode is its shape: `type` is not required.
    {"data_source_id": DS_OTHER, "dual_property": {}},
])
def test_a_two_way_relation_into_a_collection_without_admin_is_forbidden(
    admin: Daemon, fake: FakeNotion, config: dict, dry_run: bool
) -> None:
    answer = schema_call(admin, [{"op": "add_property", "name": "Link", "type": "relation",
                                  "config": config}], dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    assert source_patches(fake) == []
    assert [r["state"] for r in admin.writes()] == ["refused"]


def test_a_two_way_relation_into_a_collection_with_admin_is_made(
    admin: Daemon, fake: FakeNotion
) -> None:
    config = _two_way(DS_OTHER)
    answer = schema_call(admin, [{"op": "add_property", "name": "Link", "type": "relation",
                                  "config": config}], profile="both")

    assert answer["ok"] is True, answer
    assert source_patches(fake) == [{"properties": {"Link": {"relation": config}}}]


@pytest.mark.parametrize("config", [
    {"data_source_id": DS_OTHER, "type": "single_property", "single_property": {}},
    _two_way(DS_MAIN),
])
def test_one_way_or_into_itself_needs_admin_on_the_collection_only(
    admin: Daemon, fake: FakeNotion, config: dict
) -> None:
    answer = schema_call(admin, [{"op": "add_property", "name": "Link", "type": "relation",
                                  "config": config}])

    assert answer["ok"] is True, answer
    assert len(source_patches(fake)) == 1


def test_set_config_pointing_a_relation_two_way_into_another_collection_is_forbidden(
    admin: Daemon, fake: FakeNotion
) -> None:
    answer = schema_call(admin, [{"op": "set_config", "property": "Owner",
                                  "config": _two_way(DS_OTHER)}],
                         op="update_schema_destructive")

    assert answer["code"] == "forbidden", answer
    assert source_patches(fake) == []


def test_set_config_making_a_one_way_relation_two_way_needs_admin_on_its_target(
    admin: Daemon, fake: FakeNotion
) -> None:
    one_way = {"data_source_id": DS_PEOPLE, "type": "single_property", "single_property": {}}
    assert schema_call(admin, [{"op": "set_config", "property": "Owner", "config": one_way}],
                       op="update_schema_destructive", profile="with_people")["ok"] is True

    answer = schema_call(admin, [{"op": "set_config", "property": "Owner",
                                  "config": _two_way(DS_PEOPLE)}],
                         op="update_schema_destructive")

    assert answer["code"] == "forbidden", answer
    assert len(source_patches(fake)) == 1


def test_change_type_into_a_two_way_relation_into_another_collection_is_forbidden(
    admin: Daemon, fake: FakeNotion
) -> None:
    answer = schema_call(admin, [{"op": "change_type", "property": "Notes", "type": "relation",
                                  "config": _two_way(DS_OTHER)}],
                         op="update_schema_destructive")

    assert answer["code"] == "forbidden", answer
    assert source_patches(fake) == []


# -- the collection a two-way relation leaves -----------------------------------
# Owner is two-way into example_people: pointing it elsewhere, making it one-way
# or deleting it takes its other side out of example_people's schema.


@pytest.mark.parametrize(("profile", "ok"), [("both", False), ("all_three", True)])
def test_a_two_way_relation_pointed_elsewhere_needs_admin_on_the_collection_it_leaves(
    admin: Daemon, fake: FakeNotion, profile: str, ok: bool
) -> None:
    answer = schema_call(admin, [{"op": "set_config", "property": "Owner",
                                  "config": _two_way(DS_OTHER)}],
                         op="update_schema_destructive", profile=profile)

    if ok:
        assert answer["ok"] is True, answer
        assert len(source_patches(fake)) == 1
    else:
        assert answer["code"] == "forbidden" and "example_people" in answer["error"], answer
        assert source_patches(fake) == []


@pytest.mark.parametrize(("profile", "ok"), [("owner", False), ("with_people", True)])
def test_a_two_way_relation_made_one_way_needs_admin_on_its_other_side(
    admin: Daemon, fake: FakeNotion, profile: str, ok: bool
) -> None:
    one_way = {"data_source_id": DS_PEOPLE, "type": "single_property", "single_property": {}}
    answer = schema_call(admin, [{"op": "set_config", "property": "Owner", "config": one_way}],
                         op="update_schema_destructive", profile=profile)

    assert (answer["ok"] is True) if ok else (answer["code"] == "forbidden"), answer
    assert len(source_patches(fake)) == (1 if ok else 0)


@pytest.mark.parametrize(("profile", "ok"), [("owner", False), ("with_people", True)])
def test_a_two_way_relation_deleted_needs_admin_on_its_other_side(
    admin: Daemon, fake: FakeNotion, profile: str, ok: bool
) -> None:
    answer = schema_call(admin, [{"op": "delete_property", "property": "Owner"}],
                         op="update_schema_destructive", profile=profile)

    assert (answer["ok"] is True) if ok else (answer["code"] == "forbidden"), answer
    assert len(source_patches(fake)) == (1 if ok else 0)


def test_a_two_way_relation_renamed_needs_no_level_on_its_other_side(
    admin: Daemon, fake: FakeNotion
) -> None:
    """A rename keeps the other side as it is."""
    answer = schema_call(admin, [{"op": "rename_property", "property": "Owner",
                                  "name": "Lead"}])

    assert answer["ok"] is True, answer
    assert source_patches(fake) == [{"properties": {"eown": {"name": "Lead"}}}]


def test_a_one_way_relation_deleted_needs_no_level_on_its_target(
    admin: Daemon, fake: FakeNotion
) -> None:
    one_way = {"data_source_id": DS_PEOPLE, "type": "single_property", "single_property": {}}
    assert schema_call(admin, [{"op": "set_config", "property": "Owner", "config": one_way}],
                       op="update_schema_destructive", profile="with_people")["ok"] is True

    answer = schema_call(admin, [{"op": "delete_property", "property": "Owner"}],
                         op="update_schema_destructive")

    assert answer["ok"] is True, answer


def test_a_two_way_relation_out_of_the_synced_collections_is_not_left(
    admin: Daemon, fake: FakeNotion
) -> None:
    """Its other side lies in a schema Trove cannot weigh a level on."""
    owner = fake.source(DS_MAIN)["properties"]["Owner"]
    owner["relation"] = _two_way(UNSYNCED)
    with admin.conn:  # the schema Trove holds is the same
        row = admin.conn.execute("SELECT schema_json FROM data_sources WHERE id = ?",
                                 (DS_MAIN,)).fetchone()
        held = json.loads(row[0])
        held["properties"]["Owner"]["relation"] = dict(owner["relation"])
        admin.conn.execute("UPDATE data_sources SET schema_json = ? WHERE id = ?",
                           (json.dumps(held), DS_MAIN))

    answer = schema_call(admin, [{"op": "delete_property", "property": "Owner"}],
                         op="update_schema_destructive", profile="all_three")

    assert answer["code"] == "forbidden", answer
    assert "other side" in answer["error"] and "single_property" in answer["error"], answer
    assert source_patches(fake) == []


def test_a_revert_of_a_two_way_relation_needs_admin_on_its_other_side(
    admin: Daemon, fake: FakeNotion
) -> None:
    """A destructive change has no revert; a set_config that keeps the target has,
    and puts the relation back into its other side's schema."""
    renamed = {"data_source_id": DS_PEOPLE, "type": "dual_property",
               "dual_property": {"synced_property_name": "Owners"}}
    first = schema_call(admin, [{"op": "set_config", "property": "Owner", "config": renamed}],
                        profile="with_people")
    assert first["ok"] is True, first

    answer = admin.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer["code"] == "forbidden", answer
    assert len(source_patches(fake)) == 1


def _renamed_other_side(admin: Daemon) -> int:
    """The id of a write that gave the other side of Owner another name: it has a revert, and
    that one puts a relation back."""
    config = {"data_source_id": DS_PEOPLE, "type": "dual_property",
              "dual_property": {"synced_property_name": "Owners"}}
    made = schema_call(admin, [{"op": "set_config", "property": "Owner", "config": config}],
                       profile="with_people")
    assert made["ok"] is True, made
    return made["write_id"]


def _row_holds(admin: Daemon, write_id: int, change: Callable[[dict], object]) -> None:
    """The one property the row holds from before the write, as `change` makes it."""
    held = json.loads(next(r["before_json"] for r in admin.writes() if r["id"] == write_id))
    (prop,) = held["properties"].values()
    change(prop)
    with admin.conn:
        admin.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?",
                           (json.dumps(held), write_id))


ROW_WITHOUT_TARGET = pytest.mark.parametrize("change", [
    lambda prop: prop["relation"].pop("data_source_id"),
    lambda prop: prop["relation"].update(data_source_id=None),
    lambda prop: prop["relation"].update(data_source_id=""),
    lambda prop: prop["relation"].update(data_source_id=" \t"),
    lambda prop: prop["relation"].update(data_source_id="\u00a0"),
    lambda prop: prop["relation"].update(data_source_id=f" {DS_PEOPLE}"),
    lambda prop: prop["relation"].update(data_source_id=[DS_PEOPLE]),
    lambda prop: prop["relation"].update(database_id=prop["relation"].pop("data_source_id")),
    lambda prop: prop.update(relation=None),
    lambda prop: prop.update(relation="text"),
    lambda prop: prop.pop("relation"),
], ids=["no key", "null", "empty", "blank", "a no-break space", "a blank before the id", "a list", "a database", "no config", "a text", "no relation"])


@ROW_WITHOUT_TARGET
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("profile", ["owner", "with_people"])
def test_a_revert_to_a_relation_whose_target_the_row_does_not_hold_is_refused(
    admin: Daemon, fake: FakeNotion, profile: str, change: Callable[[dict], object],
    dry_run: bool
) -> None:
    write_id = _renamed_other_side(admin)
    _row_holds(admin, write_id, change)

    answer = admin.revert(write_id, profile=profile, dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "holds no target of relation 'Owner'" in answer["error"], answer
    assert len(source_patches(fake)) == 1


@ROW_WITHOUT_TARGET
def test_a_revert_of_a_revert_to_a_relation_without_its_target_is_refused(
    admin: Daemon, fake: FakeNotion, change: Callable[[dict], object]
) -> None:
    back = admin.revert(_renamed_other_side(admin), profile="with_people")
    assert back["ok"] is True, back
    _row_holds(admin, back["write_id"], change)

    answer = admin.revert(back["write_id"], profile="owner")

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert len(source_patches(fake)) == 2


def test_a_revert_puts_back_a_relation_with_a_key_a_request_does_not_take(
    admin: Daemon, fake: FakeNotion
) -> None:
    """What the row holds is the answer of Notion, which may say more than a request does."""
    write_id = _renamed_other_side(admin)
    _row_holds(admin, write_id, lambda prop: prop["relation"].update(database_id=UNSYNCED))

    answer = admin.revert(write_id, profile="with_people")

    assert answer["ok"] is True, answer
    assert len(source_patches(fake)) == 2


def _make(d: Daemon, profile: str, properties: dict, **extra: object) -> dict:
    return d.call(op="create_database", profile=profile, parent={"page_id": ROOT},
                  title="Reading list", properties=properties, **extra)


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_database_made_with_a_two_way_relation_needs_admin_on_its_target(
    d: Daemon, dry_run: bool
) -> None:
    properties = {"Title": {"title": {}}, "Link": {"relation": _two_way(DS_OTHER)}}

    answer = _make(d, "root_admin", properties, dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    assert posted(d) == []


def test_a_database_made_with_a_two_way_relation_by_admin_over_all(d: Daemon) -> None:
    properties = {"Title": {"title": {}}, "Link": {"relation": _two_way(DS_OTHER)}}

    answer = _make(d, "star_admin", properties)

    assert answer["ok"] is True, answer
    (body,) = posted(d)
    assert body["initial_data_source"]["properties"] == properties


# -- the keys of a relation's config --------------------------------------------


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(("op", "change"), [
    ("update_schema", {"op": "add_property", "name": "Link", "type": "relation"}),
    ("update_schema_destructive",
     {"op": "change_type", "property": "Notes", "type": "relation"}),
    ("update_schema", {"op": "set_config", "property": "Owner"}),
])
def test_a_change_with_a_key_a_relation_does_not_take_is_refused(
    admin: Daemon, fake: FakeNotion, op: str, change: dict, dry_run: bool
) -> None:
    config = {**_two_way(DS_PEOPLE), "example_key": "x"}

    answer = schema_call(admin, [{**change, "config": config}], op=op, profile="with_people",
                         dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "example_key" in answer["error"] and "data_source_id" in answer["error"]
    assert source_patches(fake) == []


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_database_made_with_a_key_a_relation_does_not_take_is_refused(
    d: Daemon, dry_run: bool
) -> None:
    config = {**_two_way(DS_OTHER), "example_key": "x"}

    answer = _make(d, "star_admin", {"Title": {"title": {}}, "Link": {"relation": config}},
                   dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "Link" in answer["error"] and "example_key" in answer["error"]
    assert posted(d) == []


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("prop", [
    {"relation": [_two_way(DS_OTHER)]},
    {"relation": "x"},
    {"relation": None},
    {"type": "relation"},
    {"type": "relation", "example_key": _two_way(DS_OTHER)},
], ids=["a list", "a text", "null", "none", "another key"])
def test_a_database_made_with_a_relation_whose_config_is_no_object_is_refused(
    d: Daemon, prop: dict, dry_run: bool
) -> None:
    answer = _make(d, "star_admin", {"Title": {"title": {}}, "Link": prop}, dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "config of relation Link must be an object" in answer["error"]
    assert posted(d) == []


# -- the id a relation is pointed by, in whatever spelling ----------------------


BARE = DS_PEOPLE.replace("-", "")
SPELLED = pytest.mark.parametrize("target", [
    f"{{{DS_PEOPLE}}}", f"urn:uuid:{DS_PEOPLE}", f"uuid:{DS_PEOPLE}", f"-{BARE}-", BARE,
    DS_PEOPLE.upper(),
], ids=["in braces", "a urn", "a uuid", "dashes elsewhere", "no dashes", "in capitals"])


@SPELLED
@pytest.mark.parametrize(("op", "change"), [
    ("update_schema", {"op": "add_property", "name": "Link", "type": "relation"}),
    ("update_schema_destructive",
     {"op": "change_type", "property": "Notes", "type": "relation"}),
    ("update_schema", {"op": "set_config", "property": "Owner"}),
], ids=["add_property", "change_type", "set_config"])
def test_a_relation_goes_to_notion_pointed_by_the_id_as_the_api_spells_it(
    admin: Daemon, fake: FakeNotion, op: str, change: dict, target: str
) -> None:
    answer = schema_call(admin, [{**change, "config": _two_way(target)}], op=op,
                         profile="with_people")

    assert answer["ok"] is True, answer
    patches: list[Any] = source_patches(fake)
    assert len(patches) == 1
    (sent,) = patches[0]["properties"].values()
    assert sent == {"relation": _two_way(DS_PEOPLE)}


@SPELLED
def test_a_database_is_made_with_a_relation_pointed_by_the_id_as_the_api_spells_it(
    d: Daemon, target: str
) -> None:
    config = _two_way(target.replace("e2", "e3").replace("E2", "E3"))
    properties = {"Title": {"title": {}}, "Link": {"type": "relation", "relation": config}}

    answer = _make(d, "star_admin", properties)

    assert answer["ok"] is True, answer
    (body,) = posted(d)
    assert body["initial_data_source"]["properties"] == {
        "Title": {"title": {}}, "Link": {"type": "relation", "relation": _two_way(DS_OTHER)}}


@SPELLED
def test_a_revert_points_a_relation_by_the_id_as_the_api_spells_it(
    admin: Daemon, fake: FakeNotion, target: str
) -> None:
    write_id = _renamed_other_side(admin)
    _row_holds(admin, write_id, lambda prop: prop["relation"].update(data_source_id=target))

    answer = admin.revert(write_id, profile="with_people")

    assert answer["ok"] is True, answer
    patch: Any = source_patches(fake)[-1]
    assert patch["properties"]["eown"]["relation"]["data_source_id"] == DS_PEOPLE


# -- a relation that names no target: Notion takes none -------------------------


NO_TARGET = pytest.mark.parametrize("config", [
    {"type": "dual_property", "dual_property": {}},
    {"type": "single_property", "single_property": {}},
    {"data_source_id": "", "type": "single_property", "single_property": {}},
    {"data_source_id": " \t", "type": "dual_property", "dual_property": {}},
    *({"data_source_id": target, "type": mode, mode: {}}
      for target in ("\u00a0", f"{DS_PEOPLE} ", f"\u200b{DS_PEOPLE}", f"{DS_PEOPLE}\ufeff", "example_people")
      for mode in ("single_property", "dual_property")),
    {},
], ids=["two-way", "one-way", "an empty target", "a blank target",
        *(f"{target}, {mode}" for target in (
            "a no-break space", "a blank after the id", "U+200B before it", "U+FEFF after it", "a name")
          for mode in ("one-way", "two-way")), "nothing"])


@NO_TARGET
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(("op", "change"), [
    ("update_schema", {"op": "add_property", "name": "Link", "type": "relation"}),
    ("update_schema_destructive",
     {"op": "change_type", "property": "Notes", "type": "relation"}),
    # Trove does not put in the target the relation has now.
    ("update_schema", {"op": "set_config", "property": "Owner"}),
    ("update_schema_destructive", {"op": "set_config", "property": "Owner"}),
])
def test_a_change_to_a_relation_that_names_no_target_is_refused(
    admin: Daemon, fake: FakeNotion, op: str, change: dict, config: dict, dry_run: bool
) -> None:
    answer = schema_call(admin, [{**change, "config": config}], op=op, profile="with_people",
                         dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "a relation is pointed by data_source_id" in answer["error"], answer
    assert source_patches(fake) == []


@pytest.mark.parametrize("op", ["add_property", "change_type"])
def test_a_relation_with_no_config_at_all_is_refused(
    admin: Daemon, fake: FakeNotion, op: str
) -> None:
    named = {"name": "Link"} if op == "add_property" else {"property": "Notes"}

    answer = schema_call(admin, [{"op": op, **named, "type": "relation"}],
                         op="update_schema" + "_destructive" * (op == "change_type"))

    assert answer["code"] == "invalid_value", answer
    assert "a relation is pointed by data_source_id" in answer["error"], answer
    assert source_patches(fake) == []


@NO_TARGET
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_database_made_with_a_relation_that_names_no_target_is_refused(
    d: Daemon, config: dict, dry_run: bool
) -> None:
    answer = _make(d, "star_admin", {"Title": {"title": {}}, "Link": {"relation": config}},
                   dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "relation Link" in answer["error"], answer
    assert "a relation is pointed by data_source_id" in answer["error"], answer
    assert posted(d) == []
