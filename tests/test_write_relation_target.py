"""A two-way relation changes the schema of its target too: Notion adds the
property of its other side there. A schema change that asks for one — a property
added, its configuration set, its type changed, a database made with one — needs
the level admin on the target collection as well; a target that is not a synced
collection is refused. A one-way relation, and a two-way one into the collection
itself, need the level on that collection only. Every name and id is invented.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fake_notion import FakeNotion
from test_create_database import ADMIN, posted
from test_write_admin import PROFILES_4, schema_call, source_patches
from test_write_daemon import DS_MAIN, DS_OTHER, DS_PEOPLE, Daemon
from test_write_outside import ROOT, outside_daemon  # noqa: F401 - fixture

UNSYNCED = "00000000-0000-4000-8000-0000000000ff"
BOTH = """
[profiles.both]
admin = ["example_db", "other_db"]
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
    """The config names no target: the one the relation points at now is it."""
    one_way = {"data_source_id": DS_PEOPLE, "type": "single_property", "single_property": {}}
    assert schema_call(admin, [{"op": "set_config", "property": "Owner", "config": one_way}],
                       op="update_schema_destructive")["ok"] is True

    answer = schema_call(admin, [{"op": "set_config", "property": "Owner",
                                  "config": {"type": "dual_property", "dual_property": {}}}],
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


def _make(d: Daemon, profile: str, properties: dict, **extra: object) -> dict:
    return d.call(op="create_database", profile=profile, parent={"page_id": ROOT},
                  title="Reading list", properties=properties, **extra)


@pytest.fixture
def d(daemon: Daemon) -> Daemon:
    daemon.profiles_path.write_text(daemon.profiles_path.read_text() + ADMIN)
    return daemon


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
