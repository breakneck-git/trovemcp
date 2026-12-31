"""The revert of a write whose journal row is spoiled inside: what it holds is an object still,
but a title, an icon or a value of a property in it is of no form a write keeps.

It is refused before anything is sent, with the number of the row and the key in it, by a dry
run too; a row that holds what Notion gives is reverted as before. The calls go by the socket of
the daemon, Notion is the fake on 127.0.0.1. Every id, name and value is invented.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from typing import Any

import pytest
from daemon import (
    DS_MAIN,
    DS_PEOPLE,
    P1,
    P2,
    T11,
    Daemon,
    _p,
    main_page,
    person_page,
    text,
)
from fake_notion import PERSON_ID, FakeNotion, database_of
from test_write_admin import admin_daemon, stored_hash  # noqa: F401 - a fixture

GONE = "<gone>"
PROFILE = "owner_and_people"
LINK = {"type": "external", "external": {"url": "https://example.com/i.png"}}
CUSTOM = {"type": "custom_emoji", "custom_emoji": {
    "id": "00000000-0000-4000-8000-0000000000e1", "name": "gear",
    "url": "https://example.com/gear.png"}}
BUILT_IN = {"type": "icon", "icon": {"name": "pizza", "color": "blue"}}
STAGE = {"options": [{"id": "s-a", "name": "Open", "color": "gray", "description": None},
                     {"id": "s-b", "name": "Done", "color": "green", "description": "all of it"}],
         "groups": [{"id": "g-1", "name": "To-do", "color": "gray", "option_ids": ["s-a"]},
                    {"id": "g-2", "name": "Complete", "color": "green", "option_ids": ["s-b"]}]}
# Properties beside those of `main_page`: name -> (id, type, config, value).
MORE: dict[str, tuple[str, str, dict[str, Any], Any]] = {
    "Stage": ("epst", "status", STAGE, {"id": "s-a", "name": "Open", "color": "gray"}),
    "Mail": ("epml", "email", {}, "a@example.com"),
    "Phone": ("epph", "phone_number", {}, "123"),
    "Where": ("eppl", "place", {}, {"lat": 1, "lon": 2.5, "name": "Here", "address": None}),
    "Checked": ("epve", "verification", {}, {
        "state": "verified", "verified_by": {"object": "user", "id": PERSON_ID},
        "date": {"start": "2026-10-01T00:00:00.000Z", "end": None, "time_zone": None}}),
}


def _rich(words: str) -> list[dict[str, Any]]:
    """A text with a link and the mentions of a person and of a page, as a read gives it."""
    linked = text(words)
    linked[0]["text"]["link"] = {"url": "https://example.com/a"}
    linked[0]["href"] = "https://example.com/a"
    marks = linked[0]["annotations"]
    return [*text(words), *linked,
            {"type": "mention", "mention": {"type": "user", "user": {
                "object": "user", "id": PERSON_ID, "name": "Ada", "type": "person"}},
             "annotations": marks, "plain_text": "@Ada", "href": None},
            {"type": "mention", "mention": {"type": "page", "page": {"id": P2}},
             "annotations": marks, "plain_text": "Item 2", "href": "https://example.com/x"}]


@pytest.fixture(name="fake")
def full_fake(fake: FakeNotion) -> FakeNotion:
    """The fake with something of every kind in what a write below replaces."""
    source = fake.source(DS_MAIN)
    source.update(title=_rich("Main"), icon=LINK)
    page = main_page(1, link=[T11], notes=_rich("notes"))
    held = page["properties"]
    held["Labels"]["multi_select"] = [{"id": "tag-x", "name": "x", "color": "gray"}]
    held["Files"]["files"] = [{"name": "a", **LINK}]
    held["Site"]["url"] = "https://example.com"
    held["Who"]["people"] = [{"object": "user", "id": PERSON_ID}]
    for name, (pid, kind, config, value) in MORE.items():
        source["properties"][name] = _p(pid, name, kind, copy.deepcopy(config))
        held[name] = {"id": pid, "type": kind, kind: copy.deepcopy(value)}
    page["icon"] = LINK
    fake.put_page(DS_MAIN, page)
    empty = main_page(2)
    for name, prop in source["properties"].items():
        if prop["type"] in ("number", "date", "select", "url", "email", "phone_number", "place"):
            empty["properties"][name] = {"id": prop["id"], "type": prop["type"], prop["type"]: None}
    fake.put_page(DS_MAIN, empty)
    fake.put_page(DS_PEOPLE, person_page(11, [P1]))
    fake.database(database_of(DS_MAIN)).update(
        title=_rich("Base"), description=_rich("About"), icon=LINK, cover=LINK,
        is_inline=False, is_locked=False)
    return fake


def _values(daemon: Daemon, properties: dict[str, Any], page: str = P1, **more: Any
            ) -> dict[str, Any]:
    return daemon.call(op="update_page", profile=PROFILE, page_id=page,
                       expected_version=daemon.version(page), properties=properties, **more)


def _schema(daemon: Daemon, *changes: dict[str, Any]) -> dict[str, Any]:
    return daemon.call(op="update_schema", profile=PROFILE, collection="example_db",
                       changes=list(changes), expected_schema_hash=stored_hash(daemon))


def _texts(daemon: Daemon) -> dict[str, Any]:
    return _values(daemon, {"Notes": "new", "Name": "new", "Labels": ["y"], "Status": "Beta",
                            "Files": []}, icon="🌱", allow_flatten=True)


def _others(daemon: Daemon) -> dict[str, Any]:
    return _values(daemon, {
        "Amount": 9, "Due": {"start": "2026-11-01"}, "Done": True, "Owner": [], "Site": None,
        "Who": [], "Mail": None, "Phone": None, "Where": None, "Stage": "Done",
        "Checked": {"state": "unverified"}})


def _database(daemon: Daemon) -> dict[str, Any]:
    return daemon.call(op="update_database", profile=PROFILE, collection="example_db",
                       title="New", description="Other", icon="🌱",
                       cover="https://example.com/c.png", is_inline=True, is_locked=True)


def _named(daemon: Daemon) -> dict[str, Any]:
    return _schema(daemon, {"op": "set_title", "title": "New"}, {"op": "set_icon", "icon": "🌱"})


def _options(daemon: Daemon) -> dict[str, Any]:
    return _schema(daemon, {"op": "update_options", "property": "Stage",
                            "options": [{"id": "s-b", "color": "red"}]})


def _relation(daemon: Daemon) -> dict[str, Any]:
    now = json.loads(daemon.conn.execute(
        "SELECT schema_json FROM data_sources WHERE id = ?", (DS_MAIN,)).fetchone()[0])
    return _schema(daemon, {"op": "set_config", "property": "Owner",
                            "config": now["properties"]["Owner"]["relation"]})


Write = Callable[[Daemon], dict[str, Any]]


def _done(answer: dict[str, Any]) -> int:
    assert answer["ok"] is True, answer
    write_id: int = answer["write_id"]
    return write_id


def _spoil(daemon: Daemon, write_id: int, column: str, path: str, bad: Any) -> None:
    """`bad` at `path`, its keys by dots, in the before or the after of the row."""
    (row,) = (row for row in daemon.writes() if row["id"] == write_id)
    held = json.loads(row[f"{column}_json"])
    *above, last = (int(key) if key.isdigit() else key for key in path.split("."))
    at = held
    for key in above:
        at = at[key]
    if bad == GONE:
        del at[last]
    else:
        at[last] = bad
    with daemon.conn:
        daemon.conn.execute(f"UPDATE writes SET {column}_json = ? WHERE id = ?",
                            (json.dumps(held), write_id))


def _refused(daemon: Daemon, write_id: int, *said: str) -> None:
    """The revert is refused in words that hold each of `said`, dry or not, nothing sent."""
    for dry_run in (True, False):
        daemon.mark = len(daemon.fake.requests)
        answer = daemon.revert(write_id, PROFILE, dry_run=dry_run)
        assert (answer["ok"], answer.get("code")) == (False, "invalid_value"), answer
        assert all(one in answer["error"] for one in said), answer
        assert daemon.sent() == []


@pytest.mark.parametrize(("wrote", "column", "path", "bad", "key"), [
    # A text: of a page, a schema, a database.
    (_texts, "before", "properties.enam.title", 5, "properties.enam"),
    (_texts, "before", "properties.enam.title", None, "properties.enam"),
    (_texts, "before", "properties.enam.title", GONE, "properties.enam"),
    (_texts, "before", "properties.enam.title.0", None, "properties.enam"),
    (_texts, "before", "properties.enot.rich_text.0.type", ["x"], "properties.enot"),
    (_texts, "before", "properties.enot.rich_text.0.text", GONE, "properties.enot"),
    (_texts, "before", "properties.enot.rich_text.0.text.content", 5, "properties.enot"),
    (_texts, "before", "properties.enot.rich_text.0.plain_text", None, "properties.enot"),
    (_texts, "before", "properties.enot.rich_text.0.annotations", "x", "properties.enot"),
    (_texts, "before", "properties.enot.rich_text.1.text.link", "x", "properties.enot"),
    (_texts, "before", "properties.enot.rich_text.1.text.link.url", 5, "properties.enot"),
    (_texts, "before", "properties.enot.rich_text.2.mention", "x", "properties.enot"),
    (_texts, "before", "properties.enot.rich_text.2.mention.type", {}, "properties.enot"),
    (_texts, "before", "properties.enot.rich_text.2.mention.user", "x", "properties.enot"),
    (_named, "before", "title", "x", "title"),
    (_named, "before", "title", None, "title"),
    (_named, "before", "title.0.text.content", {}, "title"),
    (_named, "after", "title", 5, "title"),
    (_database, "before", "title.2.mention.user", 5, "title"),
    (_database, "before", "description", {"type": []}, "description"),
    (_database, "before", "description.0.text", GONE, "description"),
    (_database, "after", "description.0", 5, "description"),
    # An icon, a cover, a file.
    (_texts, "before", "icon", {"type": []}, "icon"),
    (_texts, "before", "icon", 5, "icon"),
    (_named, "before", "icon.type", {}, "icon"),
    (_named, "after", "icon", {"type": []}, "icon"),
    (_database, "before", "icon", "x", "icon"),
    (_database, "before", "cover.type", ["x"], "cover"),
    (_database, "before", "cover.external", 5, "cover"),
    (_database, "after", "cover.external", "x", "cover"),
    (_texts, "before", "properties.efil.files", "x", "properties.efil"),
    (_texts, "before", "properties.efil.files.0", None, "properties.efil"),
    (_texts, "before", "properties.efil.files.0.type", {}, "properties.efil"),
    (_texts, "before", "properties.efil.files.0.external", True, "properties.efil"),
    # The rest of the types a write takes.
    (_texts, "before", "properties.etag.multi_select", None, "properties.etag"),
    (_texts, "before", "properties.etag.multi_select.0", {}, "properties.etag"),
    (_texts, "before", "properties.ests.select", "x", "properties.ests"),
    (_others, "before", "properties.epst.status", {}, "properties.epst"),
    (_others, "before", "properties.eamt.number", True, "properties.eamt"),
    (_others, "before", "properties.edue.date", 5, "properties.edue"),
    (_others, "before", "properties.edon.checkbox", None, "properties.edon"),
    (_others, "before", "properties.eown.relation", None, "properties.eown"),
    (_others, "before", "properties.eown.relation.0.id", GONE, "properties.eown"),
    (_others, "before", "properties.ewho.people.0", {}, "properties.ewho"),
    (_others, "before", "properties.eurl.url", ["x"], "properties.eurl"),
    (_others, "before", "properties.epml.email", 5, "properties.epml"),
    (_others, "before", "properties.epph.phone_number", 5, "properties.epph"),
    (_others, "before", "properties.eppl.place", "x", "properties.eppl"),
    (_others, "before", "properties.eppl.place.lat", "x", "properties.eppl"),
    (_others, "before", "properties.epve.verification", ["x"], "properties.epve"),
    (_others, "before", "properties.epve.verification.state", GONE, "properties.epve"),
    (_others, "before", "properties.epve.verification.date", 5, "properties.epve"),
    (_others, "before", "properties.edue", 5, "properties.edue"),
    (_others, "after", "properties", 5, "properties"),
    # A flag, and a key that no update_database writes: all of its before goes to Notion.
    (_database, "before", "is_locked", None, "is_locked"),
    (_database, "before", "is_inline", 5, "is_inline"),
    (_database, "before", "in_trash", True, "in_trash"),
    (_database, "before", "parent", {"type": "workspace"}, "parent"),
])
def test_a_row_spoiled_inside_is_refused_by_its_number_and_key(
    daemon: Daemon, wrote: Write, column: str, path: str, bad: Any, key: str
) -> None:
    write_id = _done(wrote(daemon))
    _spoil(daemon, write_id, column, path, bad)

    _refused(daemon, write_id, f"write {write_id} cannot be reverted", f"`{column}`",
             repr(key), "nothing was written", "by hand")


@pytest.mark.parametrize("icon", [LINK, CUSTOM, BUILT_IN, {"type": "emoji", "emoji": "🐳"}],
                         ids=lambda icon: icon["type"])
def test_a_row_that_holds_what_notion_gives_goes_back(
    daemon: Daemon, fake: FakeNotion, icon: dict[str, Any]
) -> None:
    """Every write above, and the revert of its revert."""
    database = fake.database(database_of(DS_MAIN))
    database["icon"] = fake.source(DS_MAIN)["icon"] = fake.page(P1)["icon"] = icon
    for wrote in (_texts, _others, _database, _named, _options, _relation):
        back = daemon.revert(_done(wrote(daemon)), PROFILE)
        again = daemon.revert(_done(back), PROFILE)
        assert daemon.revert(_done(again), PROFILE)["ok"] is True, wrote
    assert database["icon"] == fake.source(DS_MAIN)["icon"] == fake.page(P1)["icon"] == icon


def test_a_page_with_nothing_in_its_fields_is_put_back_to_that(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """`null` is what Notion gives there, and an icon the page had none of."""
    before = copy.deepcopy(fake.page(P2))
    write_id = _done(_values(daemon, {
        "Amount": 9, "Due": {"start": "2026-11-01"}, "Status": "Beta",
        "Site": "https://example.com/b", "Mail": "b@example.com", "Phone": "456",
        "Where": {"lat": 3, "lon": 4}}, P2, icon="🌱"))
    assert fake.page(P2)["icon"] is not None

    assert _done(daemon.revert(write_id, PROFILE))
    page = fake.page(P2)
    assert page["icon"] is None and page["properties"] == before["properties"]


# -- the rows it goes by -------------------------------------------------------------


def test_a_row_the_reverted_one_undid_is_named_by_its_own_number(daemon: Daemon) -> None:
    first = _done(_named(daemon))
    back = _done(daemon.revert(first, PROFILE))
    _spoil(daemon, first, "before", "title", 5)

    _refused(daemon, back, f"write {back} cannot be reverted", f"row of write {first}", "'title'")


def test_a_revert_of_the_write_is_named_by_its_own_number(daemon: Daemon) -> None:
    """One that undid it, and was undone."""
    first = _done(_named(daemon))
    back = _done(daemon.revert(first, PROFILE))
    again = _done(daemon.revert(back, PROFILE))
    _spoil(daemon, back, "after", "icon", {"type": []})

    _refused(daemon, again, f"write {again} cannot be reverted", f"row of write {back}", "'icon'")


def test_a_spoiled_row_of_another_write_stops_nothing(daemon: Daemon) -> None:
    other = _done(_database(daemon))
    _spoil(daemon, other, "before", "title", 5)
    write_id = _done(_named(daemon))

    assert daemon.revert(write_id, PROFILE)["ok"] is True


# -- the options and the relation of a schema ----------------------------------------


@pytest.mark.parametrize(("wrote", "path", "bad"), [
    (_options, "properties.epst.status.options.1.color", 5),
    (_options, "properties.epst.status.options.1.color", ["x"]),
    (_options, "properties.epst.status.options.1.description", 5),
    (_options, "properties.epst.status.groups.0.color", 5),
    (_relation, "properties.eown.relation.dual_property", 5),
    (_relation, "properties.eown.relation.single_property", "x"),
])
def test_an_option_or_a_relation_of_no_form_notion_gives_is_not_put_back(
    daemon: Daemon, wrote: Write, path: str, bad: Any
) -> None:
    write_id = _done(wrote(daemon))
    _spoil(daemon, write_id, "before", path, bad)

    _refused(daemon, write_id, f"the journal holds no property {path.split('.')[1]} to put back")
