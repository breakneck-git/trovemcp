"""A page's own icon and parent in the sync's file: schema 13, kept as the page is
listed, in one form with no signed link (`flatten.page_icon`, `flatten.page_parent`).

Every id and value is invented.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import SyncDb, host_settings, page_id
from fake_notion import FakeNotion
from support import client_for

from trove import db
from trove.settings import Source
from trove.sync import passes, write

SIGNED = "https://files.example.test/icon.png?X-Amz-Signature=first"
HOSTED = {"type": "file", "file": {"url": SIGNED, "expiry_time": "2026-10-18T09:00:00.000Z"}}
EMOJI = {"type": "emoji", "emoji": "🔧"}
UNDER = "00000000-0000-4000-8000-0000000000aa"
DS = "00000000-0000-4000-8000-0000000000d1"
T0 = "2026-10-17T07:00:00.000Z"
T1 = "2026-10-17T07:15:00.000Z"


@pytest.fixture(name="plain")
def plain_fixture(tmp_path: Path) -> Iterator[SyncDb]:
    """The five collections registered, no page yet."""
    folder = tmp_path / "sync"
    folder.mkdir()
    sync = SyncDb(folder / "trove.db")
    sync.register()
    yield sync
    sync.close()


def stored(conn: sqlite3.Connection, pid: str) -> sqlite3.Row:
    return conn.execute("SELECT * FROM pages WHERE id = ?", (pid,)).fetchone()


def forget(conn: sqlite3.Connection, pid: str) -> None:
    """The row as a sync before the columns left it: neither read."""
    with db.transaction(conn):
        conn.execute("UPDATE pages SET icon_json = NULL, parent_json = NULL WHERE id = ?", (pid,))
# -- the file ----------------------------------------------------------------------


def test_a_v12_file_gets_both_columns_unread_and_keeps_its_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "trove.db"
    with monkeypatch.context() as m:
        m.setattr(db, "SCHEMA_VERSION", 12)
        old = db.open_writer(path)
    assert "icon_json" not in [r[1] for r in old.execute("PRAGMA table_info(pages)")]
    old.execute("INSERT INTO data_sources(id, collection) VALUES (?, 'loans')", (DS,))
    old.execute(
        "INSERT INTO pages(id, data_source_id, props_json, version, last_edited_time, "
        "created_time, synced_at) VALUES (?, ?, '{}', 'v1', ?, ?, ?)",
        (page_id(1), DS, T0, T0, T0))
    old.commit()
    old.close()

    conn = db.open_writer(path)

    row = stored(conn, page_id(1))
    assert (row["props_json"], row["version"]) == ("{}", "v1")
    assert (row["icon_json"], row["parent_json"]) == (None, None)
    meta = dict(conn.execute("SELECT key, value FROM sync_meta").fetchall())
    assert meta["db_schema"] == "13"
    conn.close()
    # Opened again: nothing more to do, no error.
    assert db.migrate(db.open_writer(path)) == 13


def test_a_row_with_either_unread_is_not_unchanged_until_written_again(plain: SyncDb) -> None:
    keys = {"icon": EMOJI, "parent": {"type": "page_id", "page_id": UNDER}}
    loose = plain.put_loose(61, "Loose note", page_keys=keys)
    row = plain.put("loans", 11, Name="Drill", page_keys=keys)
    pages = Source(name=db.PAGES, data_source_id=db.PAGES)
    cases = [(plain.sources["loans"], row), (pages, loose)]
    for source, pid in cases:
        listed = {**dict(stored(plain.conn, pid)), "id": pid, "properties": {}, **keys}
        version = listed["version"]
        assert write.unchanged(plain.conn, source, listed, version, 25)
        forget(plain.conn, pid)
        assert not write.unchanged(plain.conn, source, listed, version, 25)

    # A listing writes them back in: the row is as listed again.
    plain.put_loose(61, "Loose note", page_keys=keys)
    plain.put("loans", 11, Name="Drill", page_keys=keys)
    for source, pid in cases:
        listed = {**dict(stored(plain.conn, pid)), "id": pid, "properties": {}, **keys}
        assert write.unchanged(plain.conn, source, listed, listed["version"], 25)


def test_an_answer_without_the_keys_leaves_them_as_stored(plain: SyncDb) -> None:
    keys = {"icon": EMOJI, "parent": {"type": "page_id", "page_id": UNDER}}
    pid = plain.put("loans", 11, Name="Drill", page_keys=keys)
    rev = plain.data_rev("loans")

    plain.put("loans", 11, Name="Drill")

    row = stored(plain.conn, pid)
    assert json.loads(row["icon_json"]) == EMOJI
    assert json.loads(row["parent_json"]) == {"type": "page_id", "id": UNDER}
    assert plain.data_rev("loans") == rev


def test_another_icon_moves_the_data_rev_and_the_same_one_does_not(plain: SyncDb) -> None:
    plain.put("loans", 11, Name="Drill", page_keys={"icon": EMOJI})
    first = plain.data_rev("loans")
    plain.put("loans", 11, Name="Drill", page_keys={"icon": EMOJI})
    assert plain.data_rev("loans") == first

    plain.put("loans", 11, Name="Drill", page_keys={"icon": {"type": "emoji", "emoji": "🔩"}})
    assert plain.data_rev("loans") > first
    second = plain.data_rev("loans")
    plain.put("loans", 11, Name="Drill", page_keys={
        "icon": {"type": "emoji", "emoji": "🔩"}, "parent": {"type": "page_id", "page_id": UNDER}})
    assert plain.data_rev("loans") > second


# -- a pass over Notion ------------------------------------------------------------


def listed_page(n: int, icon: Any) -> dict:
    return {
        "id": page_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        # Within the overlap an incremental pass reads again.
        "last_edited_time": "2026-10-17T06:59:00.000Z",
        "icon": icon,
        "properties": {"Name": {"id": "title", "type": "title", "title": []}},
    }


@pytest.fixture
def listed(fake: FakeNotion) -> FakeNotion:
    fake.add_source(DS, {"title": [], "properties": {}})
    return fake


def test_a_pass_fills_a_row_read_before_the_columns_and_then_leaves_it(
    listed: FakeNotion, conn: sqlite3.Connection
) -> None:
    source = Source(name="loans", data_source_id=DS)
    on = host_settings(source, role="primary")
    listed.put_page(DS, listed_page(1, HOSTED))
    client = client_for(listed)
    passes.full_pass(conn, client, on, source, T0)
    forget(conn, page_id(1))

    passes.incremental_pass(conn, client, on, source, T1)

    row = stored(conn, page_id(1))
    assert json.loads(row["icon_json"]) == {"type": "file", "url": None}
    assert json.loads(row["parent_json"]) == {
        "type": "data_source_id", "id": DS, "database_id": None}
    assert row["synced_at"] == T1


def test_a_new_signed_link_of_the_same_icon_writes_nothing(
    listed: FakeNotion, conn: sqlite3.Connection
) -> None:
    source = Source(name="loans", data_source_id=DS)
    on = host_settings(source, role="primary")
    listed.put_page(DS, listed_page(1, HOSTED))
    client = client_for(listed)
    passes.full_pass(conn, client, on, source, T0)
    rev = conn.execute("SELECT data_rev FROM sync_state WHERE collection = 'loans'").fetchone()[0]
    again = {"type": "file", "file": {"url": SIGNED.replace("first", "second"),
                                      "expiry_time": "2026-10-18T10:00:00.000Z"}}
    listed.put_page(DS, listed_page(1, again))

    passes.incremental_pass(conn, client, on, source, T1)
    passes.full_pass(conn, client, on, source, T1)

    assert stored(conn, page_id(1))["synced_at"] in (T0, T1)
    assert conn.execute(
        "SELECT data_rev FROM sync_state WHERE collection = 'loans'").fetchone()[0] == rev
    for row in conn.execute("SELECT * FROM pages"):
        assert not any("Signature" in str(value) for value in tuple(row))
