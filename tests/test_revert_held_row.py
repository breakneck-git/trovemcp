"""The revert of a write whose journal row is spoiled inside: what it holds is an object still,
but a title, an icon or a value of a property in it is of no form a write keeps.

It is refused before anything is written, with the number of the row and the key in it, by a dry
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
    DS_OTHER,
    DS_PEOPLE,
    MAIN,
    P1,
    P2,
    T11,
    Daemon,
    _p,
    main_page,
    person_page,
    reopen,
    text,
)
from fake_notion import PERSON_ID, FakeNotion, database_of
from test_attach_file import PDF, Sender, _sender
from test_attach_file_property import _by_hand, _files
from test_body import block
from test_read_body import _put
from test_revert_attach_file import _unknown as _block_unknown
from test_revert_attach_file_property import _unknown
from test_revert_lands_late import LATE
from test_revert_taken_up import _stopped_at
from test_write_admin import (  # noqa: F401 - a fixture
    PROFILES_4,
    admin_daemon,
    stored_hash,
    views_of,
)
from test_write_place_repeat import _going_on

from trove import db, write_protocol
from trove.settings import bare
from trove.sync import passes
from trove.sync.write_journal import PAST_KEEP, trim_past_keep

GONE = "<gone>"
PLANTED = "words of another"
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


def _body(daemon: Daemon, op: str, page: str = P1, **more: Any) -> dict[str, Any]:
    """A write of the body of a page of five blocks, one of them with two of its own."""
    _put(daemon.fake, page, [
        block("bulleted_list_item", "item", children=[
            block("paragraph", "in 1"), block("paragraph", "in 2")]),
        *(block("paragraph", f"p{n}") for n in range(4))])
    if op == "delete_blocks":
        item, *_rest, one, two = daemon.fake.block_ids(page)
        more["block_ids"] = [one, two, daemon.fake.block_ids(item)[-1]]
    if op == "update_block":
        more["block_id"] = daemon.fake.block_ids(page)[1]
    return daemon.call(op=op, profile=PROFILE, page_id=page,
                       expected_body_version=daemon.read_ok(page)["body_version"], **more)


def _appended(daemon: Daemon) -> dict[str, Any]:
    return _body(daemon, "append_body", markdown="x\n\ny\n\nz\n")


def _replaced(daemon: Daemon) -> dict[str, Any]:
    return _body(daemon, "replace_body", markdown="x\n\ny\n\nz\n")


def _deleted(daemon: Daemon) -> dict[str, Any]:
    return _body(daemon, "delete_blocks")


def _updated(daemon: Daemon) -> dict[str, Any]:
    return _body(daemon, "update_block", markdown="new")


def _moved(daemon: Daemon) -> dict[str, Any]:
    daemon.profiles_path.write_text(PROFILES_4.replace(
        '"example_db", "example_people"', '"example_db", "example_people", "other_db"'))
    return daemon.call(op="move_page", profile=PROFILE, page_id=P2,
                       parent={"collection": "other_db"})


def _created(daemon: Daemon) -> dict[str, Any]:
    return daemon.call(op="create_page", profile=PROFILE, parent={"collection": "example_db"},
                       properties={"Name": "Mine", "Amount": 3}, body="Hello")


def _trashed(daemon: Daemon) -> dict[str, Any]:
    return daemon.call(op="trash_page", profile=PROFILE, page_id=P1)


def _restored(daemon: Daemon) -> dict[str, Any]:
    _done(_trashed(daemon))
    return daemon.call(op="restore_page", profile=PROFILE, page_id=P1)


def _attached(daemon: Daemon, **more: Any) -> dict[str, Any]:
    """A file put at the end of the page, or in a property of it."""
    with daemon.profiles_path.open("a") as file:
        file.write(_sender(daemon.root))
    one = Sender(daemon, page_id=P1, **more)
    assert one.heard() == {"go": True}
    one.send(PDF)
    answer = one.heard()
    one.leave()
    return answer


def _attached_in_field(daemon: Daemon) -> dict[str, Any]:
    _files(daemon.fake).append(_by_hand("q3.pdf", 5))
    return _attached(daemon, property="Files")


def _base_trashed(daemon: Daemon) -> dict[str, Any]:
    return daemon.call(op="trash_database", profile=PROFILE, collection="example_db")


def _base_restored(daemon: Daemon) -> dict[str, Any]:
    _done(_base_trashed(daemon))
    return daemon.call(op="restore_database", profile=PROFILE, collection="example_db")


Write = Callable[[Daemon], dict[str, Any]]


def _viewed(daemon: Daemon) -> dict[str, Any]:
    (view,) = views_of(daemon.fake)
    return daemon.call(op="update_view", profile=PROFILE, view_id=view["id"], name="Ours")


def _view_filled(daemon: Daemon) -> dict[str, Any]:
    """Every field of a view, which had none of them but a name."""
    (view,) = views_of(daemon.fake)
    return daemon.call(op="update_view", profile=PROFILE, view_id=view["id"], name="Ours",
                       filter={"property": "Done", "checkbox": {"equals": True}},
                       sorts=[{"property": "Due", "direction": "ascending"}],
                       quick_filters={"Done": {"checkbox": {"equals": True}}},
                       configuration={"type": "table"})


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
    (_texts, "before", "properties.enam.title", 5, "properties"),
    (_texts, "before", "properties.enam.title", None, "properties"),
    (_texts, "before", "properties.enam.title", GONE, "properties"),
    (_texts, "before", "properties.enam.title.0", None, "properties"),
    (_texts, "before", "properties.enot.rich_text.0.type", ["x"], "properties"),
    (_texts, "before", "properties.enot.rich_text.0.text", GONE, "properties"),
    (_texts, "before", "properties.enot.rich_text.0.text.content", 5, "properties"),
    (_texts, "before", "properties.enot.rich_text.0.plain_text", None, "properties"),
    (_texts, "before", "properties.enot.rich_text.0.annotations", "x", "properties"),
    (_texts, "before", "properties.enot.rich_text.1.text.link", "x", "properties"),
    (_texts, "before", "properties.enot.rich_text.1.text.link.url", 5, "properties"),
    (_texts, "before", "properties.enot.rich_text.2.mention", "x", "properties"),
    (_texts, "before", "properties.enot.rich_text.2.mention.type", {}, "properties"),
    (_texts, "before", "properties.enot.rich_text.2.mention.user", "x", "properties"),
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
    (_texts, "before", "properties.efil.files", "x", "properties"),
    (_texts, "before", "properties.efil.files.0", None, "properties"),
    (_texts, "before", "properties.efil.files.0.type", {}, "properties"),
    (_texts, "before", "properties.efil.files.0.external", True, "properties"),
    # The rest of the types a write takes.
    (_texts, "before", "properties.etag.multi_select", None, "properties"),
    (_texts, "before", "properties.etag.multi_select.0", {}, "properties"),
    (_texts, "before", "properties.ests.select", "x", "properties"),
    (_others, "before", "properties.epst.status", {}, "properties"),
    (_others, "before", "properties.eamt.number", True, "properties"),
    (_others, "before", "properties.edue.date", 5, "properties"),
    (_others, "before", "properties.edon.checkbox", None, "properties"),
    (_others, "before", "properties.eown.relation", None, "properties"),
    (_others, "before", "properties.eown.relation.0.id", GONE, "properties"),
    (_others, "before", "properties.eown.relation.0.id", "", "properties"),
    (_others, "before", "properties.ewho.people.0", {}, "properties"),
    (_others, "before", "properties.eurl.url", ["x"], "properties"),
    (_others, "before", "properties.epml.email", 5, "properties"),
    (_others, "before", "properties.epph.phone_number", 5, "properties"),
    (_others, "before", "properties.eppl.place", "x", "properties"),
    (_others, "before", "properties.eppl.place.lat", "x", "properties"),
    (_others, "before", "properties.epve.verification", ["x"], "properties"),
    (_others, "before", "properties.epve.verification.state", GONE, "properties"),
    (_others, "before", "properties.epve.verification.state", "x", "properties"),
    (_others, "before", "properties.epve.verification.date", 5, "properties"),
    (_others, "before", "properties.edue", 5, "properties"),
    (_others, "after", "properties", 5, "properties"),
    (_database, "before", "is_locked", None, "is_locked"),
    (_database, "before", "is_inline", 5, "is_inline"),
    # What a write of a body made, trashed and left.
    (_appended, "after", "made", 5, "made"),
    (_appended, "after", "made", None, "made"),
    (_appended, "after", "made.1", {}, "made"),
    (_appended, "after", "made.1", "no id", "made"),
    (_appended, "after", "made_whole", "x", "made_whole"),
    (_appended, "after", "written", True, "written"),
    (_replaced, "after", "of", "x", "of"),
    (_replaced, "after", "trashed", None, "trashed"),
    (_replaced, "after", "of_old", ["x"], "of_old"),
    (_deleted, "after", "trashed_ids", 5, "trashed_ids"),
    (_deleted, "after", "trashed_ids.0", None, "trashed_ids"),
    (_deleted, "after", "trashed_ids.0", "no id", "trashed_ids"),
    (_deleted, "after", "restored_ids", 5, "restored_ids"),
    (_deleted, "after", "restored_ids", ["no id"], "restored_ids"),
    (_deleted, "after", "own", "x", "own"),
    (_deleted, "after", "own", [None], "own"),
    (_deleted, "after", "own", ["x"], "own"),
    (_deleted, "after", "siblings", ["x"], "siblings"),
    (_deleted, "after", f"siblings.{P1}", None, "siblings"),
    (_deleted, "after", f"siblings.{P1}.0", 5, "siblings"),
    (_deleted, "after", f"siblings.{P1}.0", "no id", "siblings"),
    (_deleted, "after", "reads", {"x": "y"}, "reads"),
    (_deleted, "after", "stood_after", 5, "stood_after"),
    (_deleted, "after", f"stood_after.{P1}", 5, "stood_after"),
    (_deleted, "after", f"stood_after.{P1}", "no id", "stood_after"),
    # One place writes both, by the same parents.
    (_deleted, "after", "stood_after", {}, "stood_after"),
    (_deleted, "after", f"stood_after.{P2}", None, "stood_after"),
    (_deleted, "after", "siblings", {}, "siblings"),
    (_deleted, "after", "unsent", "x", "unsent"),
    # A place, a version, a flag of the trash.
    (_moved, "before", "parent", "x", "parent"),
    (_moved, "before", "parent.type", ["x"], "parent"),
    (_moved, "before", "parent.data_source_id", 5, "parent"),
    (_moved, "after", "parent", {"type": []}, "parent"),
    (_moved, "after", "parent.type", GONE, "parent"),
    (_moved, "after", "parent.data_source_id", GONE, "parent"),
    (_created, "after", "body_version", 5, "body_version"),
    (_created, "after", "properties", "x", "properties"),
    (_created, "after", "properties.eamt.number", "x", "properties"),
    (_trashed, "before", "in_trash", None, "in_trash"),
    (_trashed, "before", "in_trash", 0, "in_trash"),
    (_restored, "before", "in_trash", "x", "in_trash"),
    (_restored, "after", "body_version", None, "body_version"),
    (_base_trashed, "before", "in_trash", None, "in_trash"),
    (_base_trashed, "before", "in_trash", 0, "in_trash"),
    (_base_restored, "before", "in_trash", "x", "in_trash"),
    # A file: where it was put, and what it is known by.
    (_attached, "after", "block_id", GONE, "block_id"),
    (_attached, "after", "block_id", None, "block_id"),
    (_attached, "after", "block_id", {}, "block_id"),
    (_attached, "after", "block_id", "", "block_id"),
    (_attached, "after", "block_id", "no id", "block_id"),
    (_attached, "after", "upload_id", "no id", "upload_id"),
    (_attached, "after", "path_hash", 5, "path_hash"),
    (_attached, "after", "upload_id", ["x"], "upload_id"),
    (_attached_in_field, "after", "property", GONE, "block_id"),
    (_attached_in_field, "after", "property", 5, "property"),
    (_attached_in_field, "after", "path_hash", None, "path_hash"),
    (_attached_in_field, "after", "namesakes", 5, "namesakes"),
    (_attached_in_field, "after", "namesakes", [None], "namesakes"),
    # A view: all of its before goes to Notion.
    (_viewed, "before", "name", None, "name"),
    (_viewed, "before", "name", "", "name"),
    (_viewed, "before", "name", 5, "name"),
    (_view_filled, "before", "filter", "x", "filter"),
    (_view_filled, "before", "filter", [], "filter"),
    (_view_filled, "before", "sorts", {}, "sorts"),
    (_view_filled, "before", "quick_filters", ["x"], "quick_filters"),
    (_view_filled, "before", "configuration", True, "configuration"),
    *((wrote, "after", key, bad, key.partition(".")[0]) for wrote in (_created, _trashed, _restored)
      for key, bad in (("fields", 5), ("fields.x", 5), ("icon", 5), ("cover", "x"))),
    (_texts, "after", "fields", 5, "fields"),
    (_texts, "after", "fields.x", 5, "fields"),
    # The pages in the trash a relation kept, and those whose link the write took out, by its
    # id, and the properties not as asked.
    (_others, "after", "in_trash", True, "in_trash"),
    (_others, "after", "in_trash", {"eown": 5}, "in_trash"),
    (_others, "after", "in_trash", {"eown": ["no id"]}, "in_trash"),
    (_others, "after", "lost_links", True, "lost_links"),
    (_others, "after", "lost_links", {"eown": 5}, "lost_links"),
    (_others, "after", "lost_links", {"eown": ["no id"]}, "lost_links"),
    (_others, "after", "not_as_asked", 5, "not_as_asked"),
    (_others, "after", "not_as_asked", [5], "not_as_asked"),
    (_created, "after", "left_as", 5, "left_as"),
    (_replaced, "after", "left_as", 5, "left_as"),
    (_replaced, "after", "first_lost", 5, "first_lost"),
    (_replaced, "after", "at_start", "x", "at_start"),
    (_deleted, "after", "may_go", "no id", "may_go"),
])
def test_a_row_spoiled_inside_is_refused_by_its_number_and_key(
    daemon: Daemon, wrote: Write, column: str, path: str, bad: Any, key: str
) -> None:
    write_id = _done(wrote(daemon))
    _spoil(daemon, write_id, column, path, bad)

    _refused(daemon, write_id, f"write {write_id} cannot be reverted", f"`{column}`",
             repr(key), "nothing was written", "by hand")


@pytest.mark.parametrize("spelled", [str, lambda block_id: block_id.replace("-", "").upper()],
                         ids=["as it is", "otherwise"])
@pytest.mark.parametrize("nth", [0, -1], ids=["the first", "the last"])
@pytest.mark.parametrize(("wrote", "key", "other"), [
    (_appended, "made", "made"), (_deleted, "trashed_ids", "trashed_ids"),
    (_deleted, "trashed_ids", "left")])
def test_a_block_a_row_names_twice_is_refused_before_a_request(
    daemon: Daemon, wrote: Write, key: str, other: str, nth: int, spelled: Callable[[str], str]
) -> None:
    write_id = _done(wrote(daemon))
    after = json.loads(daemon.writes()[-1]["after_json"])
    _spoil(daemon, write_id, "after", other,
           [*after[other], spelled(after[key][nth])])

    _refused(daemon, write_id, f"write {write_id} cannot be reverted", repr(other), "by hand")


@pytest.mark.parametrize("spelled", [str.upper, bare], ids=["capitals", "no dashes"])
def test_so_is_one_named_twice_in_two_spellings_by_every_list_of_the_row(
    daemon: Daemon, spelled: Callable[[str], str]
) -> None:
    write_id = _done(_deleted(daemon))
    after = json.loads(daemon.writes()[-1]["after_json"])
    twice = spelled(after["trashed_ids"][0])
    parent, stood = next(iter(after["siblings"].items()))
    _spoil(daemon, write_id, "after", "left", [twice])
    _spoil(daemon, write_id, "after", f"siblings.{parent}", [*stood, twice])

    _refused(daemon, write_id, f"write {write_id} cannot be reverted",
             "'trashed_ids', or 'left'", "by hand")


@pytest.mark.parametrize(("wrote", "key", "bad"), [
    (_appended, "made", []), (_appended, "made", GONE), (_deleted, "trashed_ids", []),
    (_deleted, "trashed_ids", GONE)])
def test_a_row_that_names_no_block_of_those_it_says_it_moved_is_refused(
    daemon: Daemon, wrote: Write, key: str, bad: Any
) -> None:
    write_id = _done(wrote(daemon))
    _spoil(daemon, write_id, "after", key, bad)

    _refused(daemon, write_id, f"write {write_id} cannot be reverted", repr(key), "by hand")


@pytest.mark.parametrize("nth", [0, 1])
@pytest.mark.parametrize("wrote", [_appended, _replaced])
def test_a_revert_that_names_fewer_blocks_than_it_left_is_refused(
    daemon: Daemon, wrote: Write, nth: int
) -> None:
    write_id = _done(wrote(daemon))
    daemon.fake.fail("/v1/blocks/", 503, times=60, after=nth, method="DELETE")
    broke = daemon.revert(write_id, PROFILE)["write_id"]
    daemon.fake.clear_failures()
    after = json.loads(daemon.writes()[-1]["after_json"])
    assert len(after["left"]) == after["of_old"] - after["trashed"], after
    _spoil(daemon, broke, "after", "left", after["left"][1:])

    _refused(daemon, write_id, f"row of write {broke}", "'left'", "by hand")


NOT_BEFORE = "the body is not as it was before write {id}"


@pytest.mark.parametrize("nth", [0, 1, 2])
@pytest.mark.parametrize(("wrote", "key"), [(_appended, "made"), (_deleted, "trashed_ids")])
def test_a_revert_by_a_row_that_leaves_a_block_out_says_the_body_is_not_as_before(
    daemon: Daemon, wrote: Write, key: str, nth: int
) -> None:
    """Nothing in the row tells: the blocks it names are moved, and the body is another."""
    write_id = _done(wrote(daemon))
    ids = json.loads(daemon.writes()[-1]["after_json"])[key]
    _spoil(daemon, write_id, "after", key, ids[:nth] + ids[nth + 1:])

    back = daemon.revert(write_id, PROFILE)

    assert back["ok"] is False or NOT_BEFORE.format(id=write_id) in back["warning"], back


@pytest.mark.parametrize("whole", [True, False], ids=["as kept", "one left out"])
@pytest.mark.parametrize("wrote", [_appended, _replaced])
def test_a_revert_in_calls_says_so_where_the_row_of_the_first_leaves_a_block_out(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch, wrote: Write, whole: bool
) -> None:
    write_id = _done(wrote(daemon))
    with monkeypatch.context() as small:
        small.setattr(write_protocol, "trashes_max", lambda: 1)
        first = daemon.revert(write_id, PROFILE)
    assert first["ok"] is True and len(first["left"]) == 2 and "warning" not in first, first
    if not whole:
        _spoil(daemon, first["write_id"], "after", "left", first["left"][:1])

    last = daemon.revert(write_id, PROFILE)

    assert last["ok"] is True and not last["left"], last
    assert (NOT_BEFORE.format(id=write_id) in last.get("warning", "")) != whole, last


@pytest.mark.parametrize("wrote", [_appended, _replaced, _deleted])
def test_a_revert_that_brings_the_body_back_does_not_say_it_is_another(
    daemon: Daemon, wrote: Write
) -> None:
    write_id = _done(wrote(daemon))
    back = daemon.revert(write_id, PROFILE)
    assert back["ok"] is True and "warning" not in back, back
    again = daemon.revert(back["write_id"], PROFILE)
    assert NOT_BEFORE[:20] not in str(again), again


def test_the_revert_of_one_made_in_calls_is_held_to_the_body_the_first_of_them_found(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last of them found a body the first had moved. The body comes back whole, for the row
    of the append is from before it named its blocks, and one before them held a character Notion
    takes in no write."""
    _put(daemon.fake, P1, [block("paragraph", words) for words in ("a\u2028b", "c")])
    write_id = _done(daemon.call(
        op="append_body", profile=PROFILE, page_id=P1, markdown="x\n",
        expected_body_version=daemon.read_ok(P1)["body_version"]))
    for key in ("made", "made_whole"):
        _spoil(daemon, write_id, "after", key, GONE)
    with monkeypatch.context() as small:
        small.setattr(write_protocol, "trashes_max", lambda: 1)
        assert daemon.revert(write_id, PROFILE)["left"]
    last = daemon.revert(write_id, PROFILE)
    assert last["ok"] is True and not last["left"], last

    again = daemon.revert(last["write_id"], PROFILE)

    assert again["ok"] is True and not again.get("left"), again
    assert NOT_BEFORE.format(id=last["write_id"]) in again["warning"], again


def test_a_body_notion_keeps_in_another_form_is_said_so_after_what_could_not_be_written(
    daemon: Daemon
) -> None:
    """Nobody edited it: the text before held a character Notion takes in no write."""
    _put(daemon.fake, P1, [block("paragraph", "a\u2028b")])
    write_id = _done(daemon.call(
        op="replace_body", profile=PROFILE, page_id=P1, markdown="x\n",
        expected_body_version=daemon.read_ok(P1)["body_version"]))

    back = daemon.revert(write_id, PROFILE)

    assert back["ok"] is True, back
    first, then = back["warning"].split(NOT_BEFORE.format(id=write_id))
    assert "U+2028" in first and "not kept" in first, back
    assert "Notion keeps the text in another form" in then, back


@pytest.mark.parametrize("bad", [GONE, None, 5, "no id"], ids=str)
@pytest.mark.parametrize("read", [True, False], ids=["read after", "not read after"])
def test_an_update_whose_row_names_no_block_is_refused_by_its_row(
    daemon: Daemon, read: bool, bad: Any
) -> None:
    write_id = _done(_updated(daemon))
    if not read:
        with daemon.conn:
            daemon.conn.execute("UPDATE writes SET version_after = 'unknown' WHERE id = ?",
                                (write_id,))
    _spoil(daemon, write_id, "after", "block_id", bad)

    _refused(daemon, write_id, f"write {write_id} cannot be reverted", "`after`", "'block_id'",
             "by hand")
    told = daemon.revert(write_id, PROFILE)["error"]
    assert "None" not in told and "no id" not in told, told


@pytest.mark.parametrize("bad", ["no id", "", "x/../y"], ids=json.dumps)
@pytest.mark.parametrize("nth", [0, -1], ids=["the first", "the last"])
def test_a_block_named_by_no_id_wherever_the_row_names_it_is_not_asked_of_notion(
    daemon: Daemon, nth: int, bad: str
) -> None:
    """The lists of the row agree with one another: the form of the id alone tells, before the
    blocks that stand ahead of it in the list are taken out of the trash."""
    write_id = _done(_deleted(daemon))
    after = json.loads(daemon.writes()[-1]["after_json"])
    was = after["trashed_ids"][nth]
    assert any(was in stood for stood in after["siblings"].values())
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = replace(after_json, ?, ?) "
                            "WHERE id = ?", (json.dumps(was), json.dumps(bad), write_id))

    _refused(daemon, write_id, f"write {write_id} cannot be reverted", "`after`", "by hand")
    told = daemon.revert(write_id, PROFILE)["error"]
    assert not bad or bad not in told, told


@pytest.mark.parametrize("bad", ["no id", "", PLANTED], ids=json.dumps)
@pytest.mark.parametrize("nested", [False, True], ids=["the page", "a block"])
@pytest.mark.parametrize("key", ["siblings", "stood_after"])
def test_a_parent_of_blocks_named_by_no_id_is_refused(
    daemon: Daemon, key: str, nested: bool, bad: str
) -> None:
    """Its blocks would come back, and the body they are back in would not be known."""
    write_id = _done(_deleted(daemon))
    after = json.loads(daemon.writes()[-1]["after_json"])
    (was,) = (parent for parent in after[key] if (parent != P1) is nested)
    after[key][bad] = after[key].pop(was)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(after), write_id))

    _refused(daemon, write_id, f"write {write_id} cannot be reverted: a key of {key!r} in "
             f"`after` of the journal row of write {write_id} ", "nothing was written", "by hand")
    told = daemon.revert(write_id, PROFILE)["error"]
    assert not bad or bad not in told, told


@pytest.mark.parametrize("spelled", [str.upper, bare], ids=["capitals", "no dashes"])
@pytest.mark.parametrize("key", ["siblings", "stood_after"])
def test_a_parent_of_blocks_spelled_otherwise_in_one_of_two_keys_is_the_same_parent(
    daemon: Daemon, key: str, spelled: Callable[[str], str]
) -> None:
    write_id = _done(_deleted(daemon))
    after = json.loads(daemon.writes()[-1]["after_json"])
    after[key] = {spelled(parent): held for parent, held in after[key].items()}
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(after), write_id))

    assert daemon.revert(write_id, PROFILE)["ok"] is True


@pytest.mark.parametrize("wrote", [_viewed, _view_filled, _database])
def test_a_row_that_does_not_say_what_a_field_held_before_is_refused(
    daemon: Daemon, wrote: Write
) -> None:
    """The write changed the field, and its revert would leave it so and be told as done."""
    write_id = _done(wrote(daemon))
    (row,) = (row for row in daemon.writes() if row["id"] == write_id)
    for key in json.loads(row["after_json"]):
        _spoil(daemon, write_id, "before", key, GONE)

        _refused(daemon, write_id, f"write {write_id} cannot be reverted", "`before`",
                 "is missing", "nothing was written")
        with daemon.conn:
            daemon.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?",
                                (row["before_json"], write_id))
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET before_json = '{}' WHERE id = ?", (write_id,))
    _refused(daemon, write_id, "is missing", "nothing was written")
    assert not any(one["reverted_by"] for one in daemon.writes())


@pytest.mark.parametrize(("wrote", "column", "path", "bad", "said"), [
    # All of the before of an update_database goes to Notion: a key it never writes too.
    (_database, "before", "in_trash", True, "a key in `before`"),
    (_database, "before", "parent", {"type": "workspace"}, "a key in `before`"),
    (_database, "before", PLANTED, "x", "a key in `before`"),
    (_viewed, "before", PLANTED, "x", "a key in `before`"),
    (_viewed, "before", "parent", {"type": "workspace"}, "a key in `before`"),
    (_viewed, "after", PLANTED, "x", "a key in `before`"),
    (_texts, "before", f"properties.{PLANTED}", 5, "a value of 'properties' in `before`"),
    (_created, "after", f"properties.{PLANTED}", 5, "a value of 'properties' in `after`"),
    (_deleted, "after", f"siblings.{PLANTED}", 5, "a value of 'siblings' in `after`"),
    (_deleted, "after", "reads", {PLANTED: "x"}, "a value of 'reads' in `after`"),
])
def test_a_key_that_is_no_key_of_the_journal_is_not_repeated_in_the_refusal(
    daemon: Daemon, wrote: Write, column: str, path: str, bad: Any, said: str
) -> None:
    write_id = _done(wrote(daemon))
    _spoil(daemon, write_id, column, path, bad)

    _refused(daemon, write_id, f"{said} of the journal row of write {write_id} ")
    told = daemon.revert(write_id, PROFILE)["error"]
    assert not any(key in told for key in (PLANTED, "in_trash", "parent")), told


@pytest.mark.parametrize("state", ["unknown", "pending"])
@pytest.mark.parametrize(("path", "bad"), [
    ("left", 5), ("left", None), ("left.0", {}), ("left.0", "no id"), ("left", GONE),
    ("versions", 5), ("versions.1", None), ("copied", "x")])
def test_a_spoiled_row_of_a_revert_that_broke_off_is_refused_by_its_own_number(
    daemon: Daemon, state: str, path: str, bad: Any
) -> None:
    """The body before was written back, and a block that stood goes to the trash with no
    answer: the next revert goes by what the first left. `pending`: the daemon died there."""
    write_id = _done(_replaced(daemon))
    _stopped_at(daemon, daemon.fake, "DELETE", daemon.fake.block_ids(P1)[1], True)
    broke = daemon.revert(write_id, PROFILE)["write_id"]
    _going_on(daemon, daemon.fake)
    if state == "pending":
        reopen(daemon, broke)
    (row,) = (row for row in daemon.writes() if row["id"] == broke)
    assert (row["state"], json.loads(row["after_json"])["copied"]) == (state, True)
    _spoil(daemon, broke, "after", path, bad)

    _refused(daemon, write_id, f"write {write_id} cannot be reverted", f"row of write {broke}",
             repr(path.split(".")[0]), "`after`", "by hand")


def _trash_lost(daemon: Daemon, wrote: Write, nth: int, late: bool) -> int:
    """A write whose trash of block `nth` has no answer; `late`: it lands once the call is over."""
    daemon.fake.fail(r"/v1/blocks/", 503, times=60, after=nth, method="DELETE")
    answer = wrote(daemon)
    daemon.fake.clear_failures()
    write_id: int = answer["write_id"]
    row = daemon.writes()[-1]
    assert (row["id"], row["state"]) == (write_id, "unknown"), answer
    if late:
        # What a replace wrote stands after the blocks before it.
        after = json.loads(row["after_json"])
        daemon.fake._trash_block(after.get("may_go") or daemon.fake.block_ids(P1)[0])
    return write_id


@LATE
@pytest.mark.parametrize("nth", [0, 1])
@pytest.mark.parametrize(("wrote", "path", "bad"), [
    (_replaced, "trashed", GONE), (_replaced, "of_old", GONE), (_replaced, "versions", []),
    (_replaced, "versions", ["a", "b", "c"]), (_deleted, "left", []), (_deleted, "left", [P1])])
def test_a_spoiled_row_of_a_write_whose_last_trash_has_no_answer_is_refused(
    daemon: Daemon, wrote: Write, path: str, bad: Any, nth: int, late: bool
) -> None:
    write_id = _trash_lost(daemon, wrote, nth, late)
    _spoil(daemon, write_id, "after", path, bad)
    was = daemon.writes()

    _refused(daemon, write_id, f"write {write_id} cannot be reverted", repr(path), "`after`",
             "by hand")
    assert [row for row in daemon.writes() if row["id"] == write_id] \
        == [row for row in was if row["id"] == write_id]


@LATE
@pytest.mark.parametrize("bad", [None, P2], ids=["gone", "another"])
@pytest.mark.parametrize(("nth", "key"), [(0, "left"), (2, "left"), (2, "trashed_ids")])
def test_a_delete_whose_row_does_not_say_where_a_block_of_it_stood_is_refused(
    daemon: Daemon, nth: int, key: str, bad: str | None, late: bool
) -> None:
    """The first of the page, the last in a block of it, one that went to the trash before the
    answer was lost: each is looked for where it stood."""
    write_id = _trash_lost(daemon, _deleted, nth, late)
    after = json.loads(daemon.writes()[-1]["after_json"])
    lost = after[key][0]
    (parent,) = (above for above, stood in after["siblings"].items() if lost in stood)
    _spoil(daemon, write_id, "after", f"siblings.{parent}", [
        one for block_id in after["siblings"][parent]
        if (one := bad if block_id == lost else block_id) is not None])

    _refused(daemon, write_id, f"write {write_id} cannot be reverted", "'siblings'", "`after`",
             "by hand")


@LATE
def test_a_revert_that_lost_the_answer_to_a_trash_and_names_no_block_is_refused(
    daemon: Daemon, late: bool
) -> None:
    write_id = _done(_appended(daemon))
    last = json.loads(daemon.writes()[-1]["after_json"])["made"][-1]
    daemon.fake.fail(r"/v1/blocks/", 503, times=60, after=2, method="DELETE")
    broke = daemon.revert(write_id, PROFILE)["write_id"]
    daemon.fake.clear_failures()
    (row,) = (row for row in daemon.writes() if row["id"] == broke)
    assert (row["state"], json.loads(row["after_json"])["left"]) == ("unknown", [last])
    if late:
        daemon.fake._trash_block(last)
    _spoil(daemon, broke, "after", "left", [])

    _refused(daemon, write_id, f"write {write_id} cannot be reverted", f"row of write {broke}",
             "'left'", "`after`", "by hand")


@pytest.mark.parametrize("path", ["trashed", "of_old"])
def test_a_spoiled_row_whose_lost_trash_was_found_to_have_landed_is_refused(
    daemon: Daemon, path: str
) -> None:
    """The first look found the first block of the body in the trash, and closed the row so."""
    write_id = _trash_lost(daemon, _replaced, 0, True)
    assert daemon.revert(write_id, PROFILE, dry_run=True)["ok"] is True
    (row,) = (row for row in daemon.writes() if row["id"] == write_id)
    assert (row["state"], json.loads(row["after_json"])["first_lost"]) == ("failed", True)
    _spoil(daemon, write_id, "after", path, GONE)

    _refused(daemon, write_id, f"write {write_id} cannot be reverted", repr(path), "`after`",
             "is missing", "by hand")


@pytest.mark.parametrize("state", ["unknown", "pending"])
@pytest.mark.parametrize(("path", "bad"), [
    ("namesakes", 5), ("namesakes", None), ("namesakes.0", {}), ("namesakes.0", 5)])
def test_a_spoiled_row_of_a_revert_that_may_have_taken_a_file_off_is_refused_by_its_number(
    daemon: Daemon, fake: FakeNotion, state: str, path: str, bad: Any
) -> None:
    """The next revert tells the file from those of its name by what that one saw beside it."""
    made = _attached_in_field(daemon)
    broke = _unknown(daemon, fake, made, landed=True)
    if state == "pending":
        reopen(daemon, broke)
    _spoil(daemon, broke, "after", path, bad)

    _refused(daemon, made["write_id"], f"write {made['write_id']} cannot be reverted",
             f"row of write {broke}", "'namesakes'", "`after`", "by hand")


@pytest.mark.parametrize("landed", [True, False])
@pytest.mark.parametrize(("wrote", "unknown"), [
    (_attached, _block_unknown), (_attached_in_field, _unknown)])
def test_a_revert_of_a_file_that_broke_off_is_gone_by_as_it_is_kept(
    daemon: Daemon, fake: FakeNotion, wrote: Write, unknown: Any, landed: bool
) -> None:
    made = wrote(daemon)
    unknown(daemon, fake, made, landed)

    assert daemon.revert(made["write_id"], PROFILE)["ok"] is True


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


@pytest.mark.parametrize("state", ["verified", "unverified", "expired"])
def test_a_verification_goes_back_from_each_state_notion_has(
    daemon: Daemon, fake: FakeNotion, state: str
) -> None:
    """Notion alone makes one `expired`: it is verified anew, to the same end."""
    held = fake.page(P1)["properties"]["Checked"]["verification"]
    held.update(state=state, date=None if state == "unverified" else held["date"])
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, db.utc_now())
    write_id = _done(_values(daemon, {"Checked": {
        "state": "verified" if state == "unverified" else "unverified"}}))
    daemon.mark = len(fake.requests)

    assert _done(daemon.revert(write_id, PROFILE))
    ((_method, _path, sent, _headers),) = (one for one in daemon.requests() if one[0] == "PATCH")
    assert sent["properties"]["epve"]["verification"]["state"] == (
        "unverified" if state == "unverified" else "verified")


@pytest.mark.parametrize("wrote", [_appended, _replaced, _deleted, _updated, _moved, _created,
                                   _trashed, _restored, _attached, _attached_in_field,
                                   _base_trashed, _base_restored, _viewed, _view_filled])
def test_a_row_of_a_body_or_of_a_page_that_holds_what_a_write_keeps_goes_back(
    daemon: Daemon, wrote: Write
) -> None:
    assert daemon.revert(_done(wrote(daemon)), PROFILE)["ok"] is True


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


@pytest.mark.parametrize("wrote", [_created, _others])
def test_a_row_of_a_property_gone_since_the_write_goes_back(daemon: Daemon, wrote: Write) -> None:
    """A write keeps null for one that the page read after it has no more."""
    write_id = _done(wrote(daemon))
    _spoil(daemon, write_id, "after", "properties.eamt", None)

    assert daemon.revert(write_id, PROFILE)["ok"] is True


def _to_state(daemon: Daemon, write_id: int, state: str) -> None:
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = ?, reason = NULL WHERE id = ?",
                            (state, write_id))


@pytest.mark.parametrize(("state", "said"), [
    ("unknown", "attach_file the same file again"), ("pending", "is pending: it may still land"),
    ("failed", "it did not land as far as the daemon saw")])
@pytest.mark.parametrize(("wrote", "place"), [
    (_attached, "block_id"), (_attached_in_field, "property")])
def test_a_file_that_got_to_no_place_yet_is_told_by_what_became_of_its_write(
    daemon: Daemon, wrote: Write, place: str, state: str, said: str
) -> None:
    """The row has its place once the file is there."""
    write_id = _done(wrote(daemon))
    _spoil(daemon, write_id, "after", place, GONE)
    _to_state(daemon, write_id, state)

    _refused(daemon, write_id, said)


def test_a_file_whose_row_says_nothing_is_told_so(daemon: Daemon) -> None:
    write_id = _done(_attached(daemon))
    for path, bad in (("name", 5), ("name", GONE), ("block_id", GONE)):
        _spoil(daemon, write_id, "after", path, bad)
        _refused(daemon, write_id, "says nothing of its file")


def test_a_file_in_a_property_that_notion_gave_no_link_of_is_not_told_there(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A write that is done keeps no `path_hash` then."""
    write_id = _done(_attached_in_field(daemon))
    _spoil(daemon, write_id, "after", "path_hash", GONE)

    for dry_run in (True, False):
        daemon.mark = len(fake.requests)
        answer = daemon.revert(write_id, PROFILE, dry_run=dry_run)
        assert answer["code"] == "version_conflict", answer
        assert "cannot be told from the 'q3.pdf' that is there" in answer["error"], answer
        assert "nothing was written" in answer["error"] and daemon.sent() == []


@pytest.mark.parametrize(("path", "bad"), [("block_id", GONE), ("block_id", 5), ("name", 5)])
def test_a_file_past_the_keep_is_told_so_whatever_its_row_holds(
    daemon: Daemon, path: str, bad: Any
) -> None:
    write_id = _done(_attached(daemon))
    trim_past_keep(daemon.conn, "2999-01-01T00:00:00.000Z", "2999-01-01T00:00:00.000Z")
    _spoil(daemon, write_id, "after", path, bad)

    _refused(daemon, write_id, "past writes_keep_days")


@pytest.mark.parametrize(("path", "bad"), [("trashed", "x"), ("made", 5), ("left", 5)])
def test_a_row_past_the_keep_below_the_one_asked_for_stops_nothing(
    daemon: Daemon, path: str, bad: Any
) -> None:
    """The revert asked for is fresh; the write it undid is past the keep, and nothing in its row
    is gone by."""
    write_id = _done(_appended(daemon))
    back = _done(daemon.revert(write_id, PROFILE))
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET before_json = NULL, after_json = ? WHERE id = ?",
            (json.dumps({PAST_KEEP: "2026-12-31T00:00:00.000Z", path: bad}), write_id))

    answer = daemon.revert(back, PROFILE, dry_run=True)

    assert answer["ok"] is True, answer


def test_a_move_whose_row_names_no_place_is_told_so(daemon: Daemon) -> None:
    """The row of a page whose parent Notion did not name holds an empty one: it is whole."""
    write_id = _done(_moved(daemon))
    _spoil(daemon, write_id, "before", "parent", {})

    _refused(daemon, write_id, f"the place of the page before write {write_id} is lost",
             "move it back by hand")


# -- the rows it goes by -------------------------------------------------------------


@pytest.mark.parametrize(("wrote", "key"), [(_named, "title"), (_viewed, "name")])
def test_a_row_the_reverted_one_undid_is_named_by_its_own_number(
    daemon: Daemon, wrote: Write, key: str
) -> None:
    """The row of a schema keeps a version after it, that of a view none."""
    first = _done(wrote(daemon))
    back = _done(daemon.revert(first, PROFILE))
    _spoil(daemon, first, "before", key, 5)

    _refused(daemon, back, f"write {back} cannot be reverted", f"row of write {first}", repr(key))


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


def test_a_row_that_undoes_itself_has_no_revert(daemon: Daemon) -> None:
    """No write leaves such a row: a revert comes after what it reverts."""
    first = _done(_named(daemon))
    back = _done(daemon.revert(first, PROFILE))
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET reverts = id WHERE id = ?", (back,))

    _refused(daemon, back, f"write {back} (revert) has no revert")


@pytest.mark.parametrize("shape", ["a later one", "each other"])
def test_reverts_that_undo_one_another_have_no_revert(daemon: Daemon, shape: str) -> None:
    """Nor such rows: the one undone comes before."""
    first = _done(_named(daemon))
    back = _done(daemon.revert(first, PROFILE))
    again = _done(daemon.revert(back, PROFILE))
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET reverts = ? WHERE id = ?", (again, back))
        if shape == "a later one":
            daemon.conn.execute("UPDATE writes SET reverts = ? WHERE id = ?", (first, again))
        daemon.conn.execute("UPDATE writes SET reverted_by = NULL")

    _refused(daemon, back, f"write {back} (revert) has no revert")


def _ended_with_nothing_written(daemon: Daemon, write_id: int, state: str,
                                spoil: Callable[[], None]) -> int:
    """A revert of the write that wrote nothing: the row of the write `spoil`ed before one that
    is refused for it, and after any other."""
    if state == "refused":
        spoil()
    if state == "failed":
        for method in ("PATCH", "POST", "DELETE"):
            daemon.fake.fail("", 403, times=9, method=method)
    ended = daemon.revert(write_id, PROFILE, dry_run=state == "dry_run")["write_id"]
    daemon.fake.clear_failures()
    if state != "refused":
        spoil()
    (row,) = (r for r in daemon.writes() if r["id"] == ended)
    assert row["state"] == state, row
    return int(ended)


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("state", ["refused", "failed", "dry_run"])
@pytest.mark.parametrize(("wrote", "column", "path"), [
    (_moved, "before", "parent"), (_named, "before", "title"), (_viewed, "before", "name"),
    (_appended, "after", "made"), (_attached, "after", "block_id")])
def test_a_revert_that_wrote_nothing_has_nothing_to_revert_whatever_the_row_of_the_write_holds(
    daemon: Daemon, wrote: Write, column: str, path: str, state: str, dry_run: bool
) -> None:
    """It is told what one of a row that is whole is, and sends nobody to look at what it
    wrote."""
    write_id = _done(wrote(daemon))
    ended = _ended_with_nothing_written(
        daemon, write_id, state, lambda: _spoil(daemon, write_id, column, path, 5))
    daemon.mark = len(daemon.fake.requests)

    answer = daemon.revert(ended, PROFILE, dry_run=dry_run)

    assert answer["code"] == "invalid_value", answer
    assert answer["error"].endswith(
        f"write {ended} is {state}: it did not land as far as the daemon saw, or was undone "
        "since; nothing to revert")
    assert daemon.sent() == []


@pytest.mark.parametrize(("path", "bad"), [("left", 5), ("trashed", None)])
def test_the_row_of_a_refused_revert_the_next_one_goes_on_from_is_held_to_its_form(
    daemon: Daemon, path: str, bad: Any
) -> None:
    """Notion refused its first request: it wrote nothing, but the next revert goes by the blocks
    it had left and the version of the body in its row."""
    write_id = _done(_appended(daemon))
    ended = _ended_with_nothing_written(daemon, write_id, "failed", lambda: None)
    _spoil(daemon, ended, "after", path, bad)

    _refused(daemon, write_id, f"{path!r} in `after` of the journal row of write {ended} is not")


@pytest.mark.parametrize("path", ["written", "trashed", "trashed_ids", "restored_ids"])
def test_a_failed_revert_that_may_have_moved_a_block_is_held_to_its_form(
    daemon: Daemon, path: str
) -> None:
    """What its row holds of the blocks it moved is none a write keeps: that it wrote nothing is
    not known."""
    write_id = _done(_appended(daemon))
    ended = _ended_with_nothing_written(daemon, write_id, "failed", lambda: None)
    _spoil(daemon, ended, "after", path, "x")

    _refused(daemon, ended, f"{path!r} in `after` of the journal row of write {ended} is not")


def test_the_row_of_a_revert_notion_refused_stops_no_later_one(daemon: Daemon) -> None:
    """The next one goes on from none that wrote nothing."""
    write_id = _done(_attached_in_field(daemon))
    ended = _ended_with_nothing_written(daemon, write_id, "failed", lambda: None)
    _spoil(daemon, ended, "after", "namesakes", 5)

    assert daemon.revert(write_id, PROFILE)["ok"] is True


@pytest.mark.parametrize("after", [None, '{"unsent":true}'])
def test_the_reverts_that_sent_nothing_cost_the_next_one_no_read_each(
    daemon: Daemon, after: str | None
) -> None:
    """Each that the daemon stopped in leaves one more row."""
    write_id = _done(_appended(daemon))

    def rows_read() -> int:
        said: list[str] = []
        daemon.conn.set_trace_callback(said.append)
        try:
            _done(daemon.revert(write_id, PROFILE, dry_run=True))
        finally:
            daemon.conn.set_trace_callback(None)
        return sum(one.startswith("SELECT * FROM writes WHERE id = ") for one in said)

    alone = [rows_read() for _ in range(3)]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = 'pending', after_json = ?, "
                            "version_after = NULL WHERE op = 'revert'", (after,))

    assert [rows_read()] == alone[:1]


@pytest.mark.parametrize("wrote", [_base_trashed, _base_restored])
def test_the_row_of_the_write_a_revert_undid_is_held_to_its_form(
    daemon: Daemon, wrote: Write
) -> None:
    """One done, that keeps no version and says nothing a revert goes on from."""
    write_id = _done(wrote(daemon))
    back = _done(daemon.revert(write_id, PROFILE))
    _spoil(daemon, write_id, "before", "in_trash", 5)

    _refused(daemon, back, f"'in_trash' in `before` of the journal row of write {write_id} is not")


def _broken_off(daemon: Daemon, write_id: int, state: str, reason: str) -> None:
    """The row as a daemon that broke or stopped in the middle of the write leaves it."""
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = ?, reason = ?, version_after = NULL "
                            "WHERE id = ?", (state, reason, write_id))


def test_the_row_of_a_revert_that_may_have_landed_is_held_to_its_form(daemon: Daemon) -> None:
    """It trashed no block as far as it says, but its daemon broke once a request went."""
    write_id = _done(_appended(daemon))
    ended = _ended_with_nothing_written(daemon, write_id, "failed", lambda: None)
    _broken_off(daemon, ended, "failed", "after the write landed: RuntimeError")
    _spoil(daemon, ended, "after", "left", 5)

    _refused(daemon, write_id, f"'left' in `after` of the journal row of write {ended} is not")


def test_a_write_the_daemon_stopped_in_is_held_to_what_it_kept_before(daemon: Daemon) -> None:
    """Its row has no `after` yet: whether it landed is told by what the page held before it."""
    write_id = _done(_texts(daemon))
    _spoil(daemon, write_id, "before", "properties.enam.title", 5)
    _broken_off(daemon, write_id, "unknown", "daemon_stopped")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = NULL WHERE id = ?", (write_id,))

    _refused(daemon, write_id,
             f"'properties' in `before` of the journal row of write {write_id} is not")


# -- the rights to what it wrote come first ------------------------------------------


NO_RIGHTS = """
[profiles.commenter]
comment = ["example_db", "other_db"]

[profiles.page_only]
write = ["page:00000000-0000-4000-8000-000000000099"]

[profiles.mover]
admin = ["other_db"]
"""


def _undone(wrote: Write) -> Write:
    """The revert of the write: what is reverted is that."""
    return lambda daemon: daemon.revert(_done(wrote(daemon)), PROFILE)


def _as_whole_and_spoiled(
    daemon: Daemon, write_id: int, row: int, profile: str, dry_run: bool, column: str, path: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """What a revert answers `profile` over the row as it was written, and over it spoiled."""
    answers = []
    for spoil in (False, True):
        if spoil:
            _spoil(daemon, row, column, path, 5)
        daemon.mark = len(daemon.fake.requests)
        answer = daemon.revert(write_id, profile, dry_run=dry_run)
        assert daemon.sent() == []
        own = daemon.writes()[-1]
        assert answer.pop("write_id") == own["id"]
        answers.append({**answer, **{key: own[key] for key in (
            "state", "reason", "collection", "target_kind", "target_id", "reverts")}})
    return answers[0], answers[1]


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(("wrote", "column", "path", "profiles"), [
    (_texts, "before", "properties.enot.rich_text", ("bystander", "commenter", "page_only")),
    (_texts, "before", f"properties.{PLANTED}", ("bystander", "commenter")),
    (_appended, "after", "made", ("bystander", "commenter", "page_only")),
    (_deleted, "after", "own", ("bystander", "commenter")),
    (_trashed, "before", "in_trash", ("bystander", "commenter", "editor")),
    (_restored, "after", "body_version", ("bystander", "commenter", "editor")),
    (_created, "after", "body_version", ("bystander", "commenter", "editor")),
    (_moved, "before", "parent", ("bystander", "commenter", "editor", "owner")),
    (_database, "before", "title", ("bystander", "commenter", "editor", "keeper")),
    (_database, "before", PLANTED, ("bystander", "editor")),
    (_named, "before", "title", ("bystander", "commenter", "editor", "keeper")),
    (_viewed, "before", "name", ("bystander", "commenter", "editor", "keeper")),
    (_base_trashed, "before", "in_trash", ("bystander", "commenter", "editor", "keeper")),
    (_attached, "after", "block_id", ("bystander", "commenter", "page_only")),
    (_attached_in_field, "after", "property", ("bystander", "commenter", "page_only")),
    (_undone(_texts), "after", "properties.enot.rich_text", ("bystander", "commenter")),
    (_undone(_trashed), "before", "in_trash", ("bystander", "editor")),
    (_undone(_moved), "after", "parent", ("bystander", "editor")),
    (_undone(_database), "before", "title", ("bystander", "editor")),
    (_undone(_named), "before", "title", ("bystander", "editor")),
])
def test_a_profile_with_no_right_to_the_target_is_told_that_alone(
    daemon: Daemon, wrote: Write, column: str, path: str, profiles: tuple[str, ...], dry_run: bool
) -> None:
    write_id = _done(wrote(daemon))
    with daemon.profiles_path.open("a") as file:
        file.write(NO_RIGHTS)

    for profile in profiles:
        kept = daemon.writes()[write_id - 1][f"{column}_json"]
        whole, spoiled = _as_whole_and_spoiled(
            daemon, write_id, write_id, profile, dry_run, column, path)
        assert whole["code"] == "forbidden", (profile, whole)
        assert spoiled == whole, profile
        with daemon.conn:
            daemon.conn.execute(f"UPDATE writes SET {column}_json = ? WHERE id = ?",
                                (kept, write_id))


@pytest.mark.parametrize("profile", ["bystander", "commenter"])
def test_so_it_is_told_where_another_row_of_the_chain_is_spoiled(
    daemon: Daemon, profile: str
) -> None:
    first = _done(_texts(daemon))
    back = _done(daemon.revert(first, PROFILE))
    again = _done(daemon.revert(back, PROFILE))
    with daemon.profiles_path.open("a") as file:
        file.write(NO_RIGHTS)

    for row in (first, back):
        whole, spoiled = _as_whole_and_spoiled(
            daemon, again, row, profile, False, "before", "properties.enot.rich_text")
        assert whole["code"] == "forbidden" and spoiled == whole


def test_so_it_is_told_where_a_revert_that_broke_off_is_spoiled(daemon: Daemon) -> None:
    write_id = _done(_replaced(daemon))
    _stopped_at(daemon, daemon.fake, "DELETE", daemon.fake.block_ids(P1)[1], True)
    broke = daemon.revert(write_id, PROFILE)["write_id"]
    _going_on(daemon, daemon.fake)

    whole, spoiled = _as_whole_and_spoiled(
        daemon, write_id, broke, "bystander", False, "after", "left")
    assert whole["code"] == "forbidden" and spoiled == whole


def test_the_right_is_asked_where_the_page_is_now(daemon: Daemon) -> None:
    """The row was written under another collection than the one that holds the page since."""
    write_id = _done(_values(daemon, {"Amount": 9}, P2))
    _done(_moved(daemon))
    with daemon.profiles_path.open("a") as file:
        file.write(NO_RIGHTS)
    _spoil(daemon, write_id, "before", "properties.eamt.number", "x")

    assert daemon.revert(write_id, "mover")["code"] == "invalid_value"
    refused = daemon.revert(write_id, "editor")
    assert (refused["code"], "'other_db'" in refused["error"]) == ("forbidden", True), refused


def test_the_row_of_a_refusal_has_the_collection_the_page_is_in_now(daemon: Daemon) -> None:
    """Of a row that is whole and of one that is spoiled alike."""
    write_id = _done(_values(daemon, {"Amount": 9}, P2))
    _done(_moved(daemon))

    whole, spoiled = _as_whole_and_spoiled(
        daemon, write_id, write_id, "editor", False, "before", "properties.eamt")
    assert (whole["code"], whole["collection"]) == ("forbidden", "other_db")
    assert spoiled == whole


def test_the_right_to_undo_a_move_is_asked_where_the_page_is_now(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Moved on by hand to a collection the profile holds, from one it does not, in which Trove
    has it until the next pass."""
    was = copy.deepcopy(fake.page(P2)["parent"])
    write_id = _done(_moved(daemon))
    fake.page(P2)["parent"] = was

    assert daemon.revert(write_id, "owner")["code"] == "version_conflict"
    _spoil(daemon, write_id, "before", "parent", 5)
    assert daemon.revert(write_id, "owner")["code"] == "invalid_value"


def test_the_row_of_a_refusal_names_the_move_of_a_page_trove_holds_no_more(
    daemon: Daemon
) -> None:
    """Of a row that is whole and of one that is spoiled alike."""
    write_id = _done(_moved(daemon))
    with daemon.conn:
        daemon.conn.execute("PRAGMA foreign_keys = OFF")
        daemon.conn.execute("DELETE FROM pages WHERE id = ?", (P2,))

    whole, spoiled = _as_whole_and_spoiled(
        daemon, write_id, write_id, PROFILE, False, "before", "parent")
    assert (whole["code"], whole["reverts"]) == ("unknown_collection", write_id)
    assert spoiled == whole


@pytest.mark.parametrize(("wrote", "column", "key"), [
    (_texts, "before", "icon"), (_appended, "after", "made"), (_trashed, "before", "in_trash")])
def test_a_page_moved_by_hand_since_is_no_reason_to_wait_for_the_sync(
    daemon: Daemon, fake: FakeNotion, wrote: Write, column: str, key: str
) -> None:
    """The profile holds both places: the row stays spoiled wherever the page is."""
    write_id = _done(wrote(daemon))
    daemon.profiles_path.write_text(PROFILES_4.replace(
        '"example_db", "example_people"', '"example_db", "example_people", "other_db"'))
    fake.page(P1)["parent"] = {"type": "data_source_id", "data_source_id": DS_OTHER,
                               "database_id": database_of(DS_OTHER)}
    _spoil(daemon, write_id, column, key, 5)

    _refused(daemon, write_id, repr(key))


def test_a_row_that_is_whole_is_refused_in_the_order_it_was(daemon: Daemon) -> None:
    """What it was done with is told before the rights, and nothing is read for them."""
    write_id = _done(_texts(daemon))
    _done(daemon.revert(write_id, PROFILE))
    daemon.mark = len(daemon.fake.requests)

    answer = daemon.revert(write_id, "bystander")
    assert (answer["code"], "already reverted" in answer["error"]) == ("invalid_value", True)
    assert daemon.requests() == []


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
