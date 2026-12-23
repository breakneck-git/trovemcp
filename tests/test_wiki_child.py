"""A page under a row of a wiki database stands in one place.

Notion gives such a page in the query of the wiki, with the wiki's properties, and
names its parent by the row (`page_id`). It is a row of the wiki's collection to read;
to write it is a page under a page: the collection's level is on its rows alone, and
`pages`, `*` or a `page:<id>` above it holds it.

Every id, name and value is invented.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from daemon import (
    DS_OTHER,
    DS_PEOPLE,
    NOW,
    O21,
    P2,
    PROFILES,
    T11,
    T12,
    Daemon,
    page_id,
    person_page,
    text,
)
from fake_notion import FakeNotion

from trove import db, sources
from trove.catalog import Catalog
from trove.server import Tools
from trove.settings import Settings
from trove.sync import outside, passes, write

CHILD = page_id(601)  # the wiki > its row O21 > CHILD
PLAIN = page_id(602)  # example_db > its row P2 > PLAIN
O22 = page_id(22)  # another row of the wiki
FOLDER = page_id(500)  # a page of the workspace
UNDER_O21 = {"type": "page_id", "page_id": O21}
WORKSPACE = {"type": "workspace", "workspace": True}

PROFILES_WIKI = PROFILES + f"""
[profiles.wiki_only]
admin = ["example_db", "other_db"]

[profiles.wiki_and_pages]
admin = ["example_db", "other_db", "pages"]

[profiles.pages_only]
admin = ["pages"]

[profiles.under_row]
admin = ["page:{O21}"]

[profiles.elsewhere]
admin = ["other_db", "page:{FOLDER}"]
"""


def _wiki_page(pid: str, name: str) -> dict:
    return {"id": pid, "last_edited_time": NOW, "properties": {
        "Name": {"id": "onam", "type": "title", "title": text(name)}}}


def _loose(pid: str, name: str) -> dict:
    return {"id": pid, "last_edited_time": NOW, "properties": {
        "title": {"id": "title", "type": "title", "title": text(name)}}}


@pytest.fixture(name="daemon")
def wiki_daemon(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    fake.put_page(DS_OTHER, _wiki_page(O22, "Another"))
    fake.make_wiki(DS_OTHER)
    fake.put_loose_page(_wiki_page(CHILD, "Child"), UNDER_O21)
    fake.put_loose_page(_loose(PLAIN, "Plain"), {"type": "page_id", "page_id": P2})
    fake.put_loose_page(_loose(FOLDER, "Folder"), WORKSPACE)
    d = Daemon(short_dir, fake)
    d.profiles_path.write_text(PROFILES_WIKI)
    pages_pass(d)
    wiki_pass(d)
    d.mark = len(fake.requests)
    yield d
    d.close()


def pages_pass(d: Daemon, settings: Settings | None = None) -> None:
    """A pass of the pages outside databases that reads the whole list."""
    settings = settings or d.settings
    pages = sources.named(d.conn, settings, db.PAGES)
    assert pages is not None
    with write.transaction(d.conn):
        d.conn.execute("DELETE FROM sync_runs WHERE collection = ?", (db.PAGES,))
        d.conn.execute("UPDATE sync_state SET full_success_at = NULL WHERE collection = ?",
                       (db.PAGES,))
    outside.outside_pass(d.conn, d.client, settings, pages, db.utc_now())


def wiki_pass(d: Daemon) -> None:
    source = sources.named(d.conn, d.settings, "other_db")
    assert source is not None
    passes.full_pass(d.conn, d.client, d.settings, source, db.utc_now())


def held(d: Daemon, pid: str = CHILD) -> tuple[str, bool]:
    """The data source Trove holds the page in, and whether it is live."""
    row = d.conn.execute("SELECT data_source_id, gone_at FROM pages WHERE id = ?",
                         (pid,)).fetchone()
    return row[0], row[1] is None


def revisions(d: Daemon) -> dict[str, int]:
    return {row[0]: row[1] for row in d.conn.execute(
        "SELECT collection, data_rev FROM sync_state WHERE collection IN ('other_db', 'pages')")}


OPS = ["update_page", "append_body", "replace_body", "add_comment", "trash_page", "move_page"]


def call(d: Daemon, op: str, profile: str, pid: str = CHILD) -> dict:
    asked: dict[str, Any] = {}
    if op == "update_page":
        asked = {"expected_version": d.version(pid), "properties": {"Name": "Renamed"}}
    if op in ("append_body", "replace_body"):
        asked = {"markdown": "new", "expected_body_version": d.read_ok(pid)["body_version"]}
    if op == "add_comment":
        asked = {"text": "note"}
    if op == "move_page":
        asked = {"parent": {"page_id": FOLDER}}
    return d.call(op=op, profile=profile, page_id=pid, **asked)


# -- its place ---------------------------------------------------------------------


def test_the_page_stays_in_the_wiki_over_the_passes_of_both(daemon: Daemon) -> None:
    before, props = revisions(daemon), daemon.props(CHILD)
    assert held(daemon) == (DS_OTHER, True)

    for _ in range(2):
        pages_pass(daemon)
        assert held(daemon) == (DS_OTHER, True)
        assert daemon.props(CHILD) == props
        wiki_pass(daemon)
        assert held(daemon) == (DS_OTHER, True)

    assert revisions(daemon) == before


def test_a_page_moved_out_of_the_wiki_goes_to_the_pages(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.put_loose_page(_loose(CHILD, "Child"), {"type": "page_id", "page_id": FOLDER})

    answer = call(daemon, "trash_page", "wiki_and_pages")
    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert "wait for the sync" in answer["error"]

    pages_pass(daemon)
    assert held(daemon) == (db.PAGES, True)
    wiki_pass(daemon)
    assert held(daemon) == (db.PAGES, True)
    assert call(daemon, "trash_page", "pages_only")["ok"] is True


def test_a_row_of_any_database_moved_under_a_page_goes_to_the_pages_at_once(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Not once a full pass of its database misses it: that one asks of a few such rows a
    pass, and of none while Notion refuses it the database."""
    fake.set_parent(P2, {"type": "page_id", "page_id": FOLDER})

    pages_pass(daemon)

    assert held(daemon, P2) == (db.PAGES, True)
    tools = Tools(Catalog(daemon.settings, now=lambda: datetime.fromisoformat(NOW)))
    assert P2 not in {item["id"] for item in tools.query("example_db")["items"]}
    assert P2 in {item["id"] for item in tools.query(db.PAGES)["items"]}


def test_a_page_moved_under_another_row_is_back_in_the_wiki_with_its_next_pass(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.set_parent(CHILD, {"type": "page_id", "page_id": O22})

    pages_pass(daemon)
    assert held(daemon) == (db.PAGES, True)
    for _ in range(2):
        wiki_pass(daemon)
        assert held(daemon) == (DS_OTHER, True)
        pages_pass(daemon)
        assert held(daemon) == (DS_OTHER, True)


def test_the_page_of_a_wiki_left_out_of_the_sync_is_one_of_the_pages(daemon: Daemon) -> None:
    left_out = replace(daemon.settings, sync=replace(
        daemon.settings.sync, exclude=(DS_OTHER,)))

    pages_pass(daemon, left_out)

    assert held(daemon) == (db.PAGES, True)


def test_the_page_of_a_wiki_no_longer_shared_is_one_of_the_pages(daemon: Daemon) -> None:
    """Nothing reads the page in a data source confirmed gone."""
    source = sources.named(daemon.conn, daemon.settings, "other_db")
    assert source is not None
    with write.transaction(daemon.conn):
        write.record_source_http(daemon.conn, "other_db", 404)
    write.confirm_gone(daemon.conn, source, NOW)

    pages_pass(daemon)

    assert held(daemon) == (db.PAGES, True)


def test_a_page_marked_gone_in_the_wiki_and_still_there_is_one_of_the_pages(
    daemon: Daemon
) -> None:
    daemon.conn.execute("UPDATE pages SET gone_at = ? WHERE id = ?", (NOW, CHILD))
    daemon.conn.commit()

    pages_pass(daemon)

    assert held(daemon) == (db.PAGES, True)


def test_a_page_with_no_parent_held_goes_to_the_pages_once(daemon: Daemon) -> None:
    """The row as an old version left it, before a full pass: it does not tell that the
    page is where the wiki holds it."""
    daemon.conn.execute("UPDATE pages SET parent_json = NULL WHERE id = ?", (CHILD,))
    daemon.conn.commit()

    pages_pass(daemon)
    assert held(daemon) == (db.PAGES, True)

    for _ in range(2):
        wiki_pass(daemon)
        assert held(daemon) == (DS_OTHER, True)
        pages_pass(daemon)
        assert held(daemon) == (DS_OTHER, True)


def test_the_page_goes_with_its_row_to_the_trash(daemon: Daemon, fake: FakeNotion) -> None:
    fake.trash(O21)
    fake.trash(CHILD)  # Notion carries the flag down

    wiki_pass(daemon)
    pages_pass(daemon)

    assert held(daemon) == (DS_OTHER, False)


# -- the right to it ---------------------------------------------------------------


@pytest.mark.parametrize(("op", "profile"), [
    *((op, profile) for op in OPS for profile in ("wiki_and_pages", "pages_only")),
    # It holds no place to move the page to.
    *((op, "under_row") for op in OPS if op != "move_page"),
])
def test_a_profile_that_holds_the_page_writes_it(daemon: Daemon, op: str, profile: str) -> None:
    answer = call(daemon, op, profile)

    assert answer["ok"] is True, answer
    assert daemon.writes()[-1]["state"] == "done"


@pytest.mark.parametrize("op", OPS)
def test_the_right_to_the_wiki_is_not_one_to_the_page(daemon: Daemon, op: str) -> None:
    answer = call(daemon, op, "wiki_only")

    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    assert "'other_db'" in answer["error"] and "its rows alone" in answer["error"]
    for scope in ("'pages'", "'*'", "page:<id>"):
        assert scope in answer["error"]
    assert daemon.sent() == []


def test_a_page_scope_beside_it_does_not_hold_the_page(daemon: Daemon) -> None:
    answer = call(daemon, "trash_page", "elsewhere")

    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    assert "'other_db'" in answer["error"] and "its rows alone" in answer["error"]
    assert f"page:{FOLDER}" in answer["error"]
    assert daemon.sent() == []


def test_a_profile_with_no_right_to_the_wiki_is_not_told_of_it(daemon: Daemon) -> None:
    answer = call(daemon, "trash_page", "editor")

    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    assert "other_db" not in answer["error"]


def test_a_page_under_another_row_since_waits_for_the_sync(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.set_parent(CHILD, {"type": "page_id", "page_id": O22})

    answer = call(daemon, "trash_page", "wiki_and_pages")
    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert daemon.sent() == []

    wiki_pass(daemon)
    assert call(daemon, "trash_page", "wiki_and_pages")["ok"] is True


def test_a_template_of_the_wiki_is_none_of_the_page(daemon: Daemon) -> None:
    answer = daemon.call(op="apply_template", profile="wiki_and_pages", page_id=CHILD,
                         template="default")

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert daemon.sent() == []


def test_a_write_to_the_page_is_reverted_by_the_same_right(daemon: Daemon) -> None:
    done = call(daemon, "trash_page", "pages_only")
    assert done["ok"] is True, done
    refused = daemon.revert(done["write_id"], profile="wiki_only")
    assert refused["ok"] is False and refused["code"] == "forbidden", refused

    back = daemon.revert(done["write_id"], profile="pages_only")

    assert back["ok"] is True, back
    assert held(daemon) == (DS_OTHER, True)


def test_a_page_moved_out_and_back_by_trove(daemon: Daemon) -> None:
    moved = call(daemon, "move_page", "wiki_and_pages")
    assert moved["ok"] is True, moved
    assert held(daemon) == (db.PAGES, True)

    back = daemon.revert(moved["write_id"], profile="wiki_and_pages")
    assert back["ok"] is True, back
    wiki_pass(daemon)
    assert held(daemon) == (DS_OTHER, True)
    pages_pass(daemon)
    assert held(daemon) == (DS_OTHER, True)


def test_a_page_under_a_row_of_any_other_database_is_one_of_the_pages(daemon: Daemon) -> None:
    assert held(daemon, PLAIN) == (db.PAGES, True)

    refused = call(daemon, "trash_page", "wiki_only", PLAIN)
    assert refused["ok"] is False and refused["code"] == "forbidden", refused
    assert call(daemon, "trash_page", "pages_only", PLAIN)["ok"] is True


def test_one_of_the_pages_moved_under_another_page_is_written_at_once(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.set_parent(PLAIN, {"type": "page_id", "page_id": FOLDER})

    answer = call(daemon, "trash_page", "pages_only", PLAIN)

    assert answer["ok"] is True, answer


def test_a_relation_to_one_of_the_pages_keeps_its_title_alone(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.page(PLAIN)["properties"]["Fee"] = {"id": "fee", "type": "number", "number": 7}
    before = daemon.props(PLAIN)

    done = daemon.call(op="update_page", profile="editor", page_id=P2,
                       expected_version=daemon.version(P2), properties={"Owner": [PLAIN]})

    assert done["ok"] is True, done
    assert daemon.props(PLAIN) == before and held(daemon, PLAIN) == (db.PAGES, True)


def test_a_written_relation_shows_at_once_on_its_other_side_in_a_wiki(
    short_dir: Path, fake: FakeNotion,
) -> None:
    fake.make_wiki(DS_PEOPLE)
    under = person_page(603, [])
    fake.put_loose_page(under, {"type": "page_id", "page_id": T11})
    d = Daemon(short_dir, fake)
    try:
        done = d.call(op="update_page", profile="editor", page_id=P2,
                      expected_version=d.version(P2),
                      properties={"Owner": [T12, under["id"]]})
        assert done["ok"] is True, done
        tools = Tools(Catalog(d.settings, now=lambda: datetime.fromisoformat(NOW)))
        linked = tools.query("example_people", where={"Back": {"exists": True}})
    finally:
        d.close()

    assert {item["id"] for item in linked["items"]} == {T11, T12, under["id"]}


def test_a_row_of_the_wiki_is_written_by_the_right_to_the_wiki(daemon: Daemon) -> None:
    parent = json.loads(daemon.conn.execute(
        "SELECT parent_json FROM pages WHERE id = ?", (O21,)).fetchone()[0])
    assert parent["type"] == "database_id"

    assert call(daemon, "update_page", "wiki_only", O21)["ok"] is True
    refused = call(daemon, "trash_page", "pages_only", O21)
    assert refused["ok"] is False and refused["code"] == "forbidden", refused
