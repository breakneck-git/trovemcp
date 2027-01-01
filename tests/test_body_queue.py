"""The queue of page bodies has an index of its errors, made at the start of the sync.

Every page written looks in the queue for the bodies held for it in the trash
(`body_queue.release`), and on a first sync the queue holds every page there is. The
index is no migration: the number of the schema stays, so the version before opens the
file. The database is a synthetic file; every name, id and text is invented.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from functools import partial
from typing import Any

import pytest
from db_fixtures import SyncDb, page_id, schema, sources
from fake_notion import FakeNotion
from support import FakeClock, client_for
from test_body_index import T0
from test_body_search import kept_settings

from trove import body_held, db
from trove.sync import body_queue
from trove.sync.runner import Runner

INDEXES = {"body_queue_by_error", "body_queue_refresh", "body_queue_failed"}


@pytest.fixture
def unindexed(sync_db: SyncDb, fake: FakeNotion) -> SyncDb:
    """The database as the version before left it, its queue with no index."""
    for source in sources():
        fake.add_source(source.data_source_id, schema(source.name))
    assert INDEXES.isdisjoint(indexes(sync_db.conn))
    return sync_db


def start(sync_db: SyncDb, fake: FakeNotion, *, bodies_on: bool) -> None:
    """The sync starts, with no pass yet."""
    clock = FakeClock(T0)
    Runner(sync_db.conn, client_for(fake), kept_settings(sync_db, enabled=bodies_on),
           clock=clock, sleep=clock.sleep).start()


def indexes(conn: sqlite3.Connection) -> dict[str, str]:
    return {row[0]: row[1] for row in conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL")}


def structure(conn: sqlite3.Connection) -> tuple[list[tuple[Any, ...]], int]:
    """All the file declares, and the number SQLite moves with each change of it."""
    declared = [tuple(row) for row in conn.execute(
        "SELECT type, name, sql FROM sqlite_master ORDER BY type, name")]
    return declared, conn.execute("PRAGMA schema_version").fetchone()[0]


def schemas(conn: sqlite3.Connection) -> tuple[str, str]:
    meta = {row[0]: row[1] for row in conn.execute("SELECT key, value FROM sync_meta")}
    return meta["db_schema"], meta["db_read_schema"]


def fill(conn: sqlite3.Connection, count: int) -> None:
    """`count` pages queued: most never read, one in ten with an error of its own."""
    with db.transaction(conn):
        conn.executemany(
            "INSERT INTO body_queue(page_id, reason, queued_at, last_error) "
            "VALUES (?, 'first', 't', ?)",
            [(page_id(n), f"{n}: not read" if n % 10 == 0 else None)
             for n in range(1000, 1000 + count)])


def release_steps(conn: sqlite3.Connection) -> int:
    """The steps SQLite takes to look for the bodies held for a page, none of them."""
    steps = 0

    def step() -> int:
        nonlocal steps
        steps += 1
        return 0

    with db.transaction(conn):
        conn.set_progress_handler(step, 1)
        try:
            body_queue.release(conn, page_id(1))
        finally:
            conn.set_progress_handler(None, 1)
    return steps


def test_a_page_written_costs_as_much_beside_a_long_queue_as_beside_a_short_one(
    unindexed: SyncDb, fake: FakeNotion
) -> None:
    conn = unindexed.conn
    start(unindexed, fake, bodies_on=True)
    conn.execute("DELETE FROM body_queue")
    fill(conn, 100)
    short = release_steps(conn)
    conn.execute("DELETE FROM body_queue")
    fill(conn, 10_000)

    assert 0 < release_steps(conn) <= short + 20


@pytest.mark.parametrize("words", [
    body_held.held, body_held.held_before, partial(body_held.held, lost=True)],
    ids=["held", "held before", "held, not found"])
def test_the_bodies_held_for_the_page_alone_are_released(
    unindexed: SyncDb, fake: FakeNotion, words: Callable[[str], str]
) -> None:
    conn = unindexed.conn
    start(unindexed, fake, bodies_on=True)
    with db.transaction(conn):
        conn.execute("DELETE FROM body_queue")
        for n, above in ((11, 1), (12, 1), (13, 2)):
            conn.execute(
                "INSERT INTO body_queue(page_id, reason, queued_at, not_before, attempts, "
                "last_error) VALUES (?, 'edited', 't', 'later', 3, ?)",
                (page_id(n), words(page_id(above))))

        body_queue.release(conn, page_id(1))

    assert [tuple(row) for row in conn.execute(
        "SELECT page_id, not_before, attempts FROM body_queue ORDER BY page_id")] == [
        (page_id(11), None, 0), (page_id(12), None, 0), (page_id(13), "later", 3)]


@pytest.mark.parametrize("bodies_on", [True, False], ids=["bodies on", "bodies off"])
def test_a_start_makes_the_indexes_once_and_the_schema_keeps_its_number(
    unindexed: SyncDb, fake: FakeNotion, bodies_on: bool
) -> None:
    conn = unindexed.conn

    start(unindexed, fake, bodies_on=bodies_on)

    assert indexes(conn).keys() >= INDEXES
    assert schemas(conn) == ("13", "5")
    made = structure(conn)
    start(unindexed, fake, bodies_on=bodies_on)
    assert structure(conn) == made
    assert schemas(conn) == ("13", "5")
