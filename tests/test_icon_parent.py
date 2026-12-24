"""A page's own icon and parent in the answer: `query` gives them when `fields`
names them, and only then.

Every id and value is invented.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from db_fixtures import NOW_DT, SyncDb, settings_for
from test_icon_parent_sync import (  # noqa: F401 - plain_fixture is the fixture plain
    DS,
    EMOJI,
    HOSTED,
    SIGNED,
    UNDER,
    plain_fixture,
    stored,
)

from trove import answers, db
from trove.catalog import Catalog
from trove.errors import BadCondition, BadSort
from trove.flatten import page_parent
from trove.server import Tools
from trove.sync.pages import same_parent

DB_ID = "00000000-0000-4000-8000-0000000000db"


def ask(sync: SyncDb, collection: str = "loans", **kwargs: Any) -> dict[str, Any]:
    sync.succeed_all()
    cat = Catalog(settings_for(sync.path), now=lambda: NOW_DT)
    try:
        return answers.query(cat, collection, **kwargs)
    finally:
        cat.close()


def by_id(answer: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["id"]: item for item in answer["items"]}

# -- the forms ----------------------------------------------------------------


@pytest.mark.parametrize(("icon", "want"), [
    (None, None),
    (EMOJI, EMOJI),
    ({"type": "external", "external": {"url": "https://example.test/i.png"}},
     {"type": "external", "url": "https://example.test/i.png"}),
    (HOSTED, {"type": "file", "url": None}),
    ({"type": "file_upload", "file_upload": {"id": UNDER}}, {"type": "file_upload", "url": None}),
    ({"type": "custom_emoji", "custom_emoji": {
        "id": UNDER.replace("-", ""), "name": "gear", "url": SIGNED}},
     {"type": "custom_emoji", "id": UNDER, "name": "gear"}),
    ({"type": "icon", "icon": {"name": "gear", "color": "green"}},
     {"type": "icon", "name": "gear", "color": "green"}),
    ({"type": "sticker", "sticker": {"url": SIGNED}}, {"type": "sticker"}),
    # A shape that is no icon Notion has: its type is said, and as none.
    ("gear", {"type": None}),
    ({"url": "https://example.test/i.png"}, {"type": None}),
])
def test_the_icon_is_answered_in_one_form_without_a_signed_link(
    plain: SyncDb, icon: Any, want: Any
) -> None:
    pid = plain.put("loans", 11, Name="Drill", page_keys={"icon": icon})

    (item,) = ask(plain, fields=["icon"])["items"]

    assert item["icon"] == want
    assert "Signature" not in stored(plain.conn, pid)["icon_json"]


@pytest.mark.parametrize(("parent", "want"), [
    ({"type": "data_source_id", "data_source_id": DS.replace("-", ""),
      "database_id": DB_ID.upper()},
     {"type": "data_source_id", "id": DS, "database_id": DB_ID}),
    # ASSUMPTION: Notion may leave out the database (`FakeNotion.name_databases`).
    ({"type": "data_source_id", "data_source_id": DS},
     {"type": "data_source_id", "id": DS, "database_id": None}),
    # A row of a wiki database: Notion names the database, not its data source.
    ({"type": "database_id", "database_id": DB_ID.replace("-", "").upper()},
     {"type": "database_id", "id": DB_ID}),
    ({"type": "page_id", "page_id": UNDER.replace("-", "")}, {"type": "page_id", "id": UNDER}),
    ({"type": "block_id", "block_id": UNDER}, {"type": "block_id", "id": UNDER}),
    ({"type": "workspace", "workspace": True}, {"type": "workspace"}),
    ({"type": "agent_id", "agent_id": UNDER}, {"type": "agent_id"}),
    ("nowhere", {"type": None}),
])
def test_the_parent_is_answered_in_one_form_its_ids_as_the_api_spells_them(
    plain: SyncDb, parent: dict, want: dict
) -> None:
    plain.put("loans", 11, Name="Drill", page_keys={"parent": parent})

    (item,) = ask(plain, fields=["parent"])["items"]

    assert item["parent"] == want


IN_DS = {"type": "data_source_id", "data_source_id": DS}
UNDER_PAGE = {"type": "page_id", "page_id": UNDER}
WORKSPACE = {"type": "workspace", "workspace": True}


@pytest.mark.parametrize(("one", "other", "same"), [
    (UNDER_PAGE, {"type": "page_id", "page_id": UNDER.replace("-", "").upper()}, True),
    (UNDER_PAGE, {"type": "page_id", "page_id": DS}, False),
    (UNDER_PAGE, {"type": "block_id", "block_id": UNDER}, False),
    (IN_DS, {**IN_DS, "database_id": DB_ID}, True),
    (WORKSPACE, WORKSPACE, True),
    # None of these says where the page is.
    ({"type": "page_id"}, {"type": "page_id"}, False),
    ({"type": "agent_id", "agent_id": UNDER}, {"type": "agent_id", "agent_id": UNDER}, False),
    (WORKSPACE, {"type": "agent_id", "agent_id": UNDER}, False),
    ({}, {}, False),
])
def test_two_parents_are_one_place_by_their_type_and_id(
    one: dict, other: dict, same: bool
) -> None:
    assert same_parent(page_parent(one), page_parent(other)) is same
    assert same_parent(page_parent(other), page_parent(one)) is same


def test_a_page_outside_databases_has_them_too(plain: SyncDb) -> None:
    pid = plain.put_loose(61, "Loose note", page_keys={
        "icon": EMOJI, "parent": {"type": "page_id", "page_id": UNDER}})

    (item,) = [i for i in ask(plain, db.PAGES, fields=["icon", "parent"])["items"]
               if i["id"] == pid]

    assert (item["icon"], item["parent"]) == (EMOJI, {"type": "page_id", "id": UNDER})


def test_the_icon_is_no_part_of_the_version(plain: SyncDb) -> None:
    plain.put("loans", 11, Name="Drill")
    (before,) = ask(plain, fields=["Name"])["items"]
    plain.put("loans", 11, Name="Drill", page_keys={
        "icon": EMOJI, "parent": {"type": "page_id", "page_id": UNDER}})

    (after,) = ask(plain, fields=["Name"])["items"]

    assert after["version"] == before["version"]


# -- the answer --------------------------------------------------------------------


def test_unread_has_no_key_and_is_named_while_none_is_null(plain: SyncDb) -> None:
    none = plain.put("loans", 11, Name="Drill", page_keys={"icon": None, "parent": {
        "type": "workspace", "workspace": True}})
    unread = plain.put("loans", 12, Name="Saw")

    answer = ask(plain, fields=["Name", "icon", "parent"])

    items = by_id(answer)
    assert items[none]["icon"] is None and items[none]["parent"] == {"type": "workspace"}
    assert "icon" not in items[unread] and "parent" not in items[unread]
    assert {"icon", "parent"} <= set(answer["truncated"]["fields"])


def test_without_the_name_in_fields_the_answer_is_as_before(plain: SyncDb) -> None:
    plain.put("loans", 11, Name="Drill", page_keys={"icon": EMOJI})
    plain.put("loans", 12, Name="Saw")

    asks: list[dict[str, Any]] = [{}, {"fields": ["Name"]}]
    for kwargs in asks:
        answer = ask(plain, **kwargs)
        assert all("icon" not in i and "parent" not in i for i in answer["items"])
        assert answer["truncated"] is None
        assert not any("icon" in line for line in answer["degraded"])


def test_a_property_named_icon_wins_and_is_said_only_when_asked(tmp_path: Path) -> None:
    sync = SyncDb(tmp_path / "trove.db", {"loans": {"icon": ("p0ic", "rich_text")}})
    sync.register()
    sync.put("loans", 11, Name="Drill", icon="a word", page_keys={"icon": EMOJI})
    try:
        asked = ask(sync, fields=["icon", "parent"])
        plain_answer = ask(sync, fields=["Name"])
    finally:
        sync.close()

    (item,) = asked["items"]
    assert item["icon"] == "a word"
    lines = [line for line in asked["degraded"] if "icon" in line]
    assert len(lines) == 1 and "property 'icon'" in lines[0]
    assert not any("icon" in line for line in plain_answer["degraded"])


@pytest.mark.parametrize("field", ["icon", "parent"])
def test_icon_and_parent_are_refused_anywhere_but_fields(plain: SyncDb, field: str) -> None:
    plain.put("loans", 11, Name="Drill", page_keys={"icon": EMOJI})

    with pytest.raises(BadCondition, match="only in fields"):
        ask(plain, where={field: {"exists": True}})
    with pytest.raises(BadSort, match="only in fields"):
        ask(plain, sort=field)
    with pytest.raises(BadCondition, match="only in fields"):
        ask(plain, where={f"Member.{field}": {"exists": True}})
    cat = Catalog(settings_for(plain.path), now=lambda: NOW_DT)
    try:
        with pytest.raises(BadCondition, match="only in fields"):
            Tools(cat).aggregate("loans", group_by=field)
    finally:
        cat.close()


@pytest.mark.parametrize("field", ["icon", "parent"])
def test_aggregate_names_the_argument_that_asked_for_icon_or_parent(
    plain: SyncDb, field: str
) -> None:
    """Neither group_by nor value_field is a condition: the refusal says which
    argument it was, and stays a BadCondition."""
    plain.put("loans", 11, Name="Drill", page_keys={"icon": EMOJI})
    cat = Catalog(settings_for(plain.path), now=lambda: NOW_DT)
    try:
        tools = Tools(cat)
        with pytest.raises(BadCondition, match=rf"^group_by '{field}': .*only in fields"):
            tools.aggregate("loans", group_by=field)
        with pytest.raises(BadCondition, match=rf"^value_field '{field}': .*only in fields"):
            tools.aggregate("loans", group_by="Name", metric="sum", value_field=field)
    finally:
        cat.close()
    with pytest.raises(BadSort, match=rf"^sort by '{field}': .*only in fields"):
        ask(plain, sort=field)
