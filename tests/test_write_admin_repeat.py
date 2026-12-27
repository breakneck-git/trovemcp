"""A write of level `admin` that waits to be sent again after a 429.

The check made before the first request is made again before the repeat: of the place
of the page a database is made under, of the schema at the hash the caller saw, of the
database of the collection and every data source in it, of the collection a view shows.

The pages are those of `test_write_outside`, the profiles those of `test_write_admin`
and `test_create_database`. Every id, name and value is invented.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from dataclasses import dataclass

import pytest
from daemon import DS_MAIN, DS_OTHER, Daemon, text
from fake_notion import FakeNotion, database_of
from test_create_database import ADMIN, make
from test_write_admin import DB_MAIN, PROFILES_4, schema_call
from test_write_move_repeat import _gets, _look
from test_write_outside import CHILD, WORKSPACE, outside_daemon  # noqa: F401
from test_write_place_repeat import WHY, _assert_failed, _going_on, _wait_out
from test_write_trash_window import break_reads

NOT_SYNCED = "00000000-0000-4000-8000-0000000000e9"
DB_OTHER = database_of(DS_OTHER)
PROFILES = PROFILES_4 + ADMIN + """
[profiles.both]
admin = ["example_db", "other_db"]
"""
Send = Callable[[], dict]


@dataclass
class Ready:
    """A write made ready: how it is sent, and the id of what it writes to."""

    send: Send
    target: str


def _done(answer: dict) -> dict:
    assert answer["ok"] is True, answer
    return answer


def _on_database(op: str, **fields: object) -> Callable[[Daemon, str], dict]:
    return lambda d, profile: d.call(op=op, profile=profile, collection="example_db", **fields)


_retitle = _on_database("update_database", title="Ours")
_trash = _on_database("trash_database")
_restore = _on_database("restore_database")
_new_view = _on_database("create_view", name="Open", type="table")


def _rename(d: Daemon, profile: str) -> dict:
    return schema_call(d, [{"op": "rename_property", "property": "Notes", "name": "Remarks"}],
                       profile=profile)


def _dress(d: Daemon, profile: str) -> dict:
    return schema_call(d, [{"op": "set_title", "title": "Ours"},
                           {"op": "set_icon", "icon": "🌱"}], profile=profile)


def _add_option(d: Daemon, profile: str) -> dict:
    return schema_call(d, [{"op": "add_options", "property": "Status",
                            "options": [{"name": "Asked"}]}], profile=profile)


def _remove_option(d: Daemon, profile: str) -> dict:
    return schema_call(d, [{"op": "remove_options", "property": "Status",
                            "options": ["Beta"]}],
                       profile=profile, op="update_schema_destructive")


def _plain(write: Callable[[Daemon, str], dict], target: str) -> Callable[[Daemon, str], Ready]:
    return lambda d, profile: Ready(lambda: write(d, profile), target)


def _revert_of(write: Callable[[Daemon, str], dict], target: str | None = None
               ) -> Callable[[Daemon, str], Ready]:
    """The revert of `write`, which made what it writes to where `target` is None."""
    def ready(d: Daemon, profile: str) -> Ready:
        first = _done(write(d, profile))
        made = first.get("view") or first.get("database") or {}
        return Ready(lambda: d.call(op="revert", profile=profile, write_id=first["write_id"]),
                     target or made["id"])

    return ready


def _of_view(op: str, **fields: object) -> Callable[[Daemon, str], Ready]:
    def ready(d: Daemon, profile: str) -> Ready:
        view_id = _done(_new_view(d, profile))["view"]["id"]
        return Ready(lambda: d.call(op=op, profile=profile, view_id=view_id, **fields), view_id)

    return ready


def _renamed_view(d: Daemon, profile: str) -> dict:
    return _of_view("update_view", name="Ours")(d, profile).send()


def _untrash(d: Daemon, profile: str) -> dict:
    _done(_trash(d, profile))
    return _restore(d, profile)


@dataclass(frozen=True)
class Write:
    """A write: the method of its request, what makes it ready, and by which profile."""

    method: str
    ready: Callable[[Daemon, str], Ready]
    profile: str = "owner"


NEW_DATABASE = {"create_database": Write(
    "POST", _plain(lambda d, profile: make(d, profile, parent=CHILD), CHILD), "root_admin")}
DRESSED = "revert of a set_title and a set_icon"
SCHEMAS = {
    "update_schema": Write("PATCH", _plain(_add_option, DS_MAIN)),
    "update_schema_destructive": Write("PATCH", _plain(_remove_option, DS_MAIN)),
    "revert of an update_schema": Write("PATCH", _revert_of(_rename, DS_MAIN)),
    DRESSED: Write("PATCH", _revert_of(_dress, DS_MAIN)),
}
DATABASES = {
    "update_database": Write("PATCH", _plain(_retitle, DB_MAIN)),
    "trash_database": Write("PATCH", _plain(_trash, DB_MAIN)),
    "restore_database": Write("PATCH", _plain(_restore, DB_MAIN)),
    "revert of an update_database": Write("PATCH", _revert_of(_retitle, DB_MAIN)),
    "revert of a trash_database": Write("PATCH", _revert_of(_trash, DB_MAIN)),
    "revert of a restore_database": Write("PATCH", _revert_of(_untrash, DB_MAIN)),
    "revert of a create_database": Write("PATCH", _revert_of(make), "star_admin"),
}
BROUGHT_BACK = {"restore_database", "revert of a trash_database"}
# A revert of a database write goes to the database its row names by id.
REVERTED_DATABASES = {what for what in DATABASES if what.startswith("revert of")}
# The reverts that trash a database: its rows are counted for the answer, once.
COUNTING = ("revert of a create_database", "revert of a restore_database")
NEW_VIEW = {"create_view": Write("POST", _plain(_new_view, DB_MAIN))}
VIEWS = {
    "update_view": Write("PATCH", _of_view("update_view", name="Ours")),
    "delete_view": Write("DELETE", _of_view("delete_view")),
    "revert of an update_view": Write("PATCH", _revert_of(_renamed_view)),
    "revert of a create_view": Write("DELETE", _revert_of(_new_view)),
}
WRITES = NEW_DATABASE | SCHEMAS | DATABASES | NEW_VIEW | VIEWS


def _ready(d: Daemon, fake: FakeNotion, what: str, profile: str | None = None) -> Ready:
    d.profiles_path.write_text(PROFILES)
    write = WRITES[what]
    ready = write.ready(d, profile or write.profile)
    d.mark = len(fake.requests)
    return ready


def _state(fake: FakeNotion) -> object:
    return copy.deepcopy((fake._databases, fake._sources, fake._views))


def _assert_not_sent_again(d: Daemon, fake: FakeNotion, what: str, ready: Ready,
                           change: Callable[[], object], code: str) -> str:
    """`change`, made in Notion while the write waits, ends it `failed` with `code`,
    and Notion holds what it held after the change. The text of the answer."""
    held: list[object] = []

    def meanwhile() -> None:
        change()
        held.append(_state(fake))

    _wait_out(fake, WRITES[what].method, meanwhile)

    answer = ready.send()

    _assert_failed(d, answer, code)
    assert len(d.sent()) == 1
    assert [_state(fake)] == held
    return str(answer["error"])


# -- a new database ----------------------------------------------------------------


def test_a_database_is_not_made_at_the_repeat_under_a_page_that_left_the_area(
    daemon: Daemon, fake: FakeNotion
) -> None:
    ready = _ready(daemon, fake, "create_database")

    _assert_not_sent_again(daemon, fake, "create_database", ready,
                           lambda: fake.set_parent(CHILD, WORKSPACE), "forbidden")


# -- the schema --------------------------------------------------------------------


@pytest.mark.parametrize("what", SCHEMAS)
def test_an_option_added_in_notion_meanwhile_stays(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """The options of a select go as the complete list: sent again as it was, it would
    take away the one added."""
    ready = _ready(daemon, fake, what)
    options = fake.source(DS_MAIN)["properties"]["Status"]["select"]["options"]
    added = {"id": "opt-new", "name": "Added in Notion", "color": "red"}

    said = _assert_not_sent_again(daemon, fake, what, ready,
                                  lambda: options.append(added), "version_conflict")

    assert "Status" in said
    assert added in fake.source(DS_MAIN)["properties"]["Status"]["select"]["options"]


@pytest.mark.parametrize("what", SCHEMAS)
def test_a_property_added_in_notion_meanwhile_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    ready = _ready(daemon, fake, what)
    extra = {"id": "eext", "name": "Extra", "type": "checkbox", "checkbox": {}}

    said = _assert_not_sent_again(
        daemon, fake, what, ready,
        lambda: fake.source(DS_MAIN)["properties"].update(Extra=extra), "version_conflict")

    assert "Extra" in said


def test_a_title_changed_meanwhile_is_the_one_a_revert_puts_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """No hash of a schema shows the title: the write goes, over the title held then."""
    daemon.profiles_path.write_text(PROFILES)
    edited = text("Edited")
    _wait_out(fake, "PATCH", lambda: fake.source(DS_MAIN).update(title=edited))

    done = _done(schema_call(daemon, [{"op": "set_title", "title": "Ours"}], profile="owner"))

    assert json.loads(daemon.writes()[-1]["before_json"])["title"] == edited
    first, second = (body for m, _p, body, _h in daemon.requests() if m == "PATCH")
    assert first == second
    _done(daemon.call(op="revert", profile="owner", write_id=done["write_id"]))
    assert fake.source(DS_MAIN)["title"][0]["text"]["content"] == "Edited"


@pytest.mark.parametrize(("key", "edited"), [
    ("title", text("Edited")), ("icon", {"type": "emoji", "emoji": "🌵"})])
def test_a_title_or_an_icon_changed_meanwhile_is_not_put_back_at_the_repeat(
    daemon: Daemon, fake: FakeNotion, key: str, edited: object
) -> None:
    ready = _ready(daemon, fake, DRESSED)

    said = _assert_not_sent_again(
        daemon, fake, DRESSED, ready,
        lambda: fake.source(DS_MAIN).update({key: edited}), "version_conflict")

    assert key in said


# -- the database ------------------------------------------------------------------


@pytest.mark.parametrize("what", DATABASES)
def test_a_database_that_took_a_data_source_not_synced_is_not_written_at_the_repeat(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    ready = _ready(daemon, fake, what)

    said = _assert_not_sent_again(
        daemon, fake, what, ready,
        lambda: fake.add_source(NOT_SYNCED, {"title": [], "properties": {}},
                                database_id=ready.target), "forbidden")

    assert NOT_SYNCED in said


def _put_into(fake: FakeNotion, ds_id: str, db_id: str) -> None:
    """The data source moved into the database, as Notion moves one."""
    old = fake.source(ds_id)["parent"]["database_id"]
    held = fake.database(old)["data_sources"]
    held[:] = [one for one in held if one["id"] != ds_id]
    fake.source(ds_id)["parent"] = {"type": "database_id", "database_id": db_id}
    fake.database(db_id)["data_sources"].append({"id": ds_id, "name": ""})


@pytest.mark.parametrize("what", [what for what in DATABASES if "create" not in what])
def test_a_database_that_took_a_collection_not_held_is_not_written_at_the_repeat(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    ready = _ready(daemon, fake, what)

    said = _assert_not_sent_again(daemon, fake, what, ready,
                                  lambda: _put_into(fake, DS_OTHER, DB_MAIN), "forbidden")

    assert "other_db" in said


@pytest.mark.parametrize("what", ["trash_database", "create_view"])
def test_a_database_the_collection_has_left_is_not_written_at_the_repeat(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    ready = _ready(daemon, fake, what, "both")

    said = _assert_not_sent_again(daemon, fake, what, ready,
                                  lambda: _put_into(fake, DS_MAIN, DB_OTHER),
                                  "version_conflict")

    assert DB_OTHER in said


def test_a_database_changed_meanwhile_is_not_put_back_at_the_repeat(
    daemon: Daemon, fake: FakeNotion
) -> None:
    what = "revert of an update_database"
    ready = _ready(daemon, fake, what)
    edited = text("Edited")

    said = _assert_not_sent_again(
        daemon, fake, what, ready,
        lambda: fake.database(DB_MAIN).update(title=edited), "version_conflict")

    assert "title" in said
    assert fake.database(DB_MAIN)["title"] == edited


def _holds_only(fake: FakeNotion, db_id: str, ds_ids: list[str]) -> None:
    """The database holds `ds_ids` and nothing else, as Notion moves them."""
    fake.database(db_id)["data_sources"] = [{"id": ds_id, "name": ""} for ds_id in ds_ids]
    for ds_id in ds_ids:
        fake.source(ds_id)["parent"] = {"type": "database_id", "database_id": db_id}


@pytest.mark.parametrize("holds, said", [
    ([DS_OTHER], "other_db"),
    ([], "no data source"),
], ids=["another collection", "none"])
@pytest.mark.parametrize("what", sorted(REVERTED_DATABASES))
def test_a_reverted_database_that_holds_another_collection_now_is_not_written_at_the_repeat(
    daemon: Daemon, fake: FakeNotion, what: str, holds: list[str], said: str
) -> None:
    """The revert is journaled under the collection the first look found: one that
    the database no longer holds after the wait is not written under that name."""
    ready = _ready(daemon, fake, what, "star_admin")
    journaled = daemon.writes()[-1]["collection"]

    error = _assert_not_sent_again(daemon, fake, what, ready,
                                   lambda: _holds_only(fake, ready.target, holds),
                                   "version_conflict")

    assert said in error
    assert daemon.writes()[-1]["collection"] == journaled


# -- views -------------------------------------------------------------------------


@pytest.mark.parametrize("shows, profile, code, named", [
    (DS_OTHER, "owner", "forbidden", "other_db"),
    (NOT_SYNCED, "owner", "unknown_collection", NOT_SYNCED),
    (DS_OTHER, "both", "version_conflict", "other_db"),
], ids=["not held", "not synced", "held"])
@pytest.mark.parametrize("what", VIEWS)
def test_a_view_that_shows_another_collection_is_not_written_at_the_repeat(
    daemon: Daemon, fake: FakeNotion, what: str, shows: str, profile: str, code: str, named: str
) -> None:
    ready = _ready(daemon, fake, what, profile)

    said = _assert_not_sent_again(
        daemon, fake, what, ready,
        lambda: fake.views()[ready.target].update(data_source_id=shows), code)

    assert named in said
    # The row names the collection the write was for.
    assert daemon.writes()[-1]["collection"] == "example_db"


@pytest.mark.parametrize("what", ["revert of an update_view", "revert of a create_view"])
def test_a_view_changed_meanwhile_is_not_reverted_at_the_repeat(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    ready = _ready(daemon, fake, what)

    said = _assert_not_sent_again(
        daemon, fake, what, ready,
        lambda: fake.views()[ready.target].update(name="Edited"), "version_conflict")

    assert "name" in said
    assert fake.views()[ready.target]["name"] == "Edited"


# -- the look itself ---------------------------------------------------------------


def _read_by_look(what: str, target: str) -> list[str]:
    """What the look before the repeat reads, by id: that of the first request. A
    revert reads the database its row names, by that id, and nothing by name."""
    if what in REVERTED_DATABASES:
        return [target]
    if what in DATABASES:
        return [DS_MAIN if target == DB_MAIN else "", target]
    return [DS_MAIN] if what in NEW_VIEW else [target]


@pytest.mark.parametrize("why, code", WHY)
@pytest.mark.parametrize("what", ["create_database", "update_schema", "trash_database",
                                  "create_view", "delete_view"])
def test_a_look_that_cannot_be_taken_ends_the_write_failed(
    daemon: Daemon, fake: FakeNotion, what: str, why: str, code: str
) -> None:
    ready = _ready(daemon, fake, what)
    broken = _read_by_look(what, ready.target)[-1]

    _assert_not_sent_again(daemon, fake, what, ready,
                           lambda: break_reads(daemon, fake, f"/{broken}$", why), code)
    _going_on(daemon, fake)


@pytest.mark.parametrize("what", WRITES)
def test_a_write_nothing_stands_against_goes_after_one_look(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    ready = _ready(daemon, fake, what)
    _wait_out(fake, WRITES[what].method)

    _done(ready.send())

    assert daemon.writes()[-1]["state"] == "done"
    first, second = (body for m, p, body, _h in daemon.requests()
                     if m != "GET" and not p.endswith("/query"))
    assert first == second
    look = _read_by_look(what, ready.target)
    if look[0] == "":  # the data source of the database made by the test
        look[0] = fake.database(ready.target)["data_sources"][0]["id"]
    assert _look(daemon, fake) == look


@pytest.mark.parametrize("what", ["create_database", "update_schema", "trash_database",
                                  "create_view", "delete_view"])
def test_a_write_rate_limited_twice_takes_a_look_before_each_repeat(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    ready = _ready(daemon, fake, what)
    for _ in range(2):
        _wait_out(fake, WRITES[what].method)

    _done(ready.send())

    assert daemon.writes()[-1]["state"] == "done"
    asked = [m for m, _p, _b, _h in daemon.requests()]
    sent = [i for i, method in enumerate(asked) if method != "GET"]
    assert len(sent) == 3
    look = len(_read_by_look(what, ready.target))
    assert [sent[1] - sent[0] - 1, sent[2] - sent[1] - 1] == [look, look]


@pytest.mark.parametrize("what", ["update_database", "create_view"])
def test_the_same_database_named_in_another_spelling_is_the_same(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    ready = _ready(daemon, fake, what)
    parent = {"type": "database_id", "database_id": DB_MAIN.replace("-", "").upper()}
    _wait_out(fake, WRITES[what].method,
              lambda: fake.source(DS_MAIN).update(parent=parent))

    _done(ready.send())

    assert len(daemon.sent()) == 2


@pytest.mark.parametrize("what", WRITES)
def test_a_write_that_does_not_wait_takes_no_second_look(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    ready = _ready(daemon, fake, what)

    _done(ready.send())

    assert len(daemon.sent()) == 1
    asked = [m for m, _p, _b, _h in daemon.requests()]
    reads = len(_read_by_look(what, ready.target))
    assert asked.index("GET") == 0 and asked[:reads + 1].count("GET") == reads
    # A schema is read again into Trove once written, a new one for the first time,
    # and that of a database taken out of the trash.
    read_again = what in SCHEMAS or what in NEW_DATABASE or what in BROUGHT_BACK
    # The look is taken again after the rows are counted.
    looks = 2 if what in COUNTING else 1
    assert len(_gets(daemon, fake)) == reads * looks + read_again
