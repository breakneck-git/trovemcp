"""A text of the database that cannot be read stops no pass, no reading of bodies and no
building of their index, and a full pass reads anew what Notion still has.

Every column of JSON the sync reads is spoiled in every row at once: cut short, nested too
deep to be read, or JSON that is no object of Notion's. The sync is the real `Runner` over a file, Notion
the fake on 127.0.0.1. Every id, name and value is invented.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import host_settings, page_id
from fake_notion import FakeNotion
from support import FakeClock, aged, client_for
from test_body import block
from test_sync_reverse import (
    BACK,
    DS,
    DS_OTHER,
    LOANS,
    LOANS_SCHEMA,
    OTHER,
    OTHER_SCHEMA,
    REL,
    a_page,
    b_id,
    b_page,
    relation,
    title,
)
from test_sync_runner import T0
from test_sync_window import DS as DS_LOG
from test_sync_window import ENTRIES, make_entry, window_schema

from trove import body_search, db
from trove.naming import folded
from trove.settings import BodySettings, SyncSettings
from trove.sync import bodies, relations
from trove.sync.runner import Runner

SETTINGS = host_settings(
    LOANS, OTHER, ENTRIES, sync=SyncSettings(timezone="+02:00"),
    bodies=BodySettings(enabled=True, rpm=600))
A, STAYS, TRASHED, INSIDE, LEFT = (page_id(n) for n in (1, 2, 3, 4, 5))
CHILD, LOOSE = page_id(601), page_id(602)

TEXTS = {"cut short": '{"a": {"type": "ti', "too deep": "[" * 200_000, "no object": "[]",
         "half a character": '{"a": "\\ud800"}'}
UNREADABLE = pytest.mark.parametrize("spoiled", TEXTS.values(), ids=TEXTS)
# An object the sync can read, though none Notion gives: it stops nothing either, but only
# the texts above are known for spoiled.
OTHERWISE = '{"a": 1}'
SPOILED = pytest.mark.parametrize(
    "spoiled", [*TEXTS.values(), OTHERWISE], ids=[*TEXTS, "not as Notion gives it"])
PAGE_COLUMNS = ["props_json", "incomplete_json", "icon_json", "parent_json"]


class Host:
    """The sync of one host over one database, its ticks a full interval apart."""

    def __init__(self, conn: sqlite3.Connection, fake: FakeNotion) -> None:
        self.conn, self.fake = conn, fake
        self.clock = FakeClock(T0)
        self.start()

    def start(self) -> None:
        self.runner = Runner(self.conn, client_for(self.fake), SETTINGS, clock=self.clock,
                             sleep=self.clock.sleep)
        self.runner.start()

    def tick(self, kind: str) -> None:
        self.clock.advance(SETTINGS.sync.full_interval_s if kind == "full" else 60)
        assert self.runner.tick() == kind
        self.read_bodies()
        for row in self.conn.execute(
                "SELECT collection, attempt_error, full_error FROM sync_state"):
            assert tuple(row)[1:] == (None, None), tuple(row)

    def read_bodies(self) -> None:
        self.clock.advance(120)
        aged(bodies.Worker(self.conn, client_for(self.fake), SETTINGS, self.clock)).drain(
            60, threading.Event())

    def spoil(self, table: str, column: str, text: str, where: str = "TRUE") -> None:
        with db.transaction(self.conn):
            assert self.conn.execute(
                f"UPDATE {table} SET {column} = ? WHERE {where}", (text,)).rowcount

    def rows(self) -> dict[str, tuple[Any, ...]]:
        """What is held of each live page."""
        return {row["id"]: tuple(row) for row in self.conn.execute(
            f"SELECT id, data_source_id, {', '.join(PAGE_COLUMNS)} FROM pages "
            "WHERE gone_at IS NULL")}

    def found(self, words: str) -> set[str]:
        return {row[0] for row in self.conn.execute(
            f"SELECT id FROM pages WHERE rowid IN (SELECT rowid FROM {body_search.TABLE} "
            f"WHERE {body_search.TABLE} MATCH ?)", (f'"{folded(words)}"',))}


@pytest.fixture(name="fake")
def spoiled_fake():
    """Two collections with a relation between them, one a wiki with a page under its row,
    one kept by a window, and a page outside databases."""
    with FakeNotion() as fake:
        fake.add_source(DS, {"title": [], "properties": dict(LOANS_SCHEMA)})
        fake.add_source(DS_OTHER, {"title": [], "properties": dict(OTHER_SCHEMA)})
        fake.add_source(DS_LOG, {"title": [], "properties": window_schema()})
        for page in (a_page(1, [b_id(1)]), a_page(2, []), a_page(3, [])):
            fake.put_page(DS, page)
            fake.put_children(page["id"], [block("paragraph", "common blade")])
        fake.put_page(DS_OTHER, b_page(1, [A]))
        fake.put_page(DS_OTHER, b_page(2, []))
        fake.make_wiki(DS_OTHER)
        fake.put_loose_page(b_page(3, []) | {"id": CHILD}, {"type": "page_id", "page_id": b_id(1)})
        fake.put_page(DS_LOG, make_entry(4, "2026-10-12"))
        fake.put_page(DS_LOG, make_entry(5, "2026-10-12"))
        fake.put_loose_page({**b_page(4, []), "id": LOOSE, "properties": {"title": title("Loose")}},
                            {"type": "workspace", "workspace": True})
        for one in (A, STAYS, TRASHED, INSIDE, LEFT, CHILD, LOOSE, b_id(1), b_id(2)):
            fake.page(one)["icon"] = None  # Notion says of each page that it has none
        yield fake


@pytest.fixture
def host(conn: sqlite3.Connection, fake: FakeNotion) -> Host:
    host = Host(conn, fake)
    host.tick("full")
    assert set(host.rows()) == {A, STAYS, TRASHED, INSIDE, LEFT, CHILD, LOOSE, b_id(1), b_id(2)}
    assert host.found("blade") == {A, STAYS, TRASHED}
    return host


def edited(host: Host) -> None:
    """What people did in Notion since the last tick: a relation moved, a page trashed, and
    another out of its window."""
    fake, now = host.fake, db.stamp(host.clock.now)
    fake.page(A)["properties"].update(Rel=relation(REL, [b_id(2)]), Name=title("Renamed"))
    fake.page(A)["last_edited_time"] = now
    fake.page(b_id(1))["properties"]["Back"] = relation(BACK, [])
    fake.page(b_id(2))["properties"]["Back"] = relation(BACK, [A])
    fake.trash(TRASHED)
    fake.page(LEFT)["properties"]["Start"]["date"]["start"] = "2026-10-01"


@pytest.mark.parametrize("column", PAGE_COLUMNS)
def test_a_page_held_otherwise_than_notion_gives_it_stops_nothing(
    host: Host, column: str
) -> None:
    edited(host)
    host.spoil("pages", column, OTHERWISE)

    host.tick("incremental")
    host.start()
    host.tick("incremental")
    host.tick("full")

    assert set(host.rows()) == {A, STAYS, INSIDE, CHILD, LOOSE, b_id(1), b_id(2)}


@UNREADABLE
@pytest.mark.parametrize("column", PAGE_COLUMNS)
@pytest.mark.parametrize("first", ["incremental", "full", "restart"])
def test_a_page_that_cannot_be_read_is_read_anew_and_stops_nothing(
    host: Host, tmp_path: Path, first: str, column: str, spoiled: str
) -> None:
    """The rows of the pages marked gone and out of the window are spoiled as the live are."""
    edited(host)
    host.spoil("pages", column, spoiled)

    if first == "restart":
        host.start()
    if first != "full":
        host.tick("incremental")
    host.tick("full")
    host.clock.advance(timedelta(days=1).total_seconds())
    host.tick("full")  # the pages outside databases are read whole once a day

    healed = host.rows()
    assert set(healed) == {A, STAYS, INSIDE, CHILD, LOOSE, b_id(1), b_id(2)}
    assert spoiled not in {text for row in healed.values() for text in row}
    assert host.found("blade") == {A, STAYS}
    assert host.found("renamed") == {A}
    # As a sync over a new file holds them.
    fresh = db.open_writer(tmp_path / "fresh.db")
    other = Host(fresh, host.fake)
    other.tick("full")
    assert healed == other.rows()


@pytest.mark.parametrize("spoiled", [*TEXTS.values(), "{}"], ids=[*TEXTS, "emptied"])
def test_a_title_taken_off_a_page_that_cannot_be_read_is_found_no_more(
    host: Host, spoiled: str
) -> None:
    """What the title was is not known then, and is not taken for none."""
    assert host.found("A 1") == {A}
    host.fake.page(A)["properties"]["Name"] = {**title(""), "title": []}
    host.spoil("pages", "props_json", spoiled, f"id = '{A}'")

    host.tick("full")

    assert host.found("A 1") == set()
    assert host.found("blade") == {A, STAYS, TRASHED}


@UNREADABLE
def test_a_relation_moved_on_a_page_that_cannot_be_read_is_read_on_its_other_side(
    host: Host, spoiled: str
) -> None:
    """The page is held, though its row says nothing: it is not taken for a new one, whose
    other sides are not read."""
    fake = host.fake
    fake.page(A)["properties"]["Rel"] = relation(REL, [b_id(2)])
    fake.page(A)["last_edited_time"] = db.stamp(host.clock.now)
    fake.page(b_id(2))["properties"]["Back"] = relation(BACK, [A])
    host.spoil("pages", "props_json", spoiled, f"id = '{A}'")

    host.tick("incremental")

    assert A in host.rows()[b_id(2)][2]


@UNREADABLE
def test_the_other_sides_of_a_page_that_cannot_be_read_are_those_that_hold_it(
    host: Host, spoiled: str
) -> None:
    host.spoil("pages", "props_json", spoiled, f"id = '{A}'")

    assert relations.sides(host.conn, [A, STAYS]) == {A: {b_id(1)}, STAYS: set()}


@UNREADABLE
def test_a_name_given_up_is_kept_where_the_names_before_it_cannot_be_read(
    host: Host, spoiled: str
) -> None:
    fee = {"id": "fee", "type": "number", "number": {"format": "number"}}
    host.fake.set_schema(DS, {**LOANS_SCHEMA, "Fee": {**fee, "name": "Fee"}})
    host.tick("full")
    host.spoil("data_sources", "schema_prev_json", spoiled, f"id = '{DS}'")
    host.fake.set_schema(DS, {**LOANS_SCHEMA, "Cost": {**fee, "name": "Cost"}})

    host.tick("full")

    (held,) = host.conn.execute(
        "SELECT schema_prev_json FROM data_sources WHERE id = ?", (DS,)).fetchone()
    assert json.loads(held)["properties"].keys() == {"Fee"}


@pytest.mark.parametrize("column", PAGE_COLUMNS)
def test_a_page_kept_as_bytes_is_read_anew_and_stops_nothing(host: Host, column: str) -> None:
    """A BLOB in a column of text: what is in it is not looked at."""
    edited(host)
    with db.transaction(host.conn):
        host.conn.execute(f"UPDATE pages SET {column} = CAST('{{\"a\": 1}}' AS BLOB)")

    host.tick("incremental")
    host.start()
    host.tick("incremental")
    host.tick("full")

    assert set(host.rows()) == {A, STAYS, INSIDE, CHILD, LOOSE, b_id(1), b_id(2)}
    assert host.found("renamed") == {A}


@SPOILED
@pytest.mark.parametrize("column", PAGE_COLUMNS)
def test_a_page_that_cannot_be_read_goes_with_its_window(
    host: Host, column: str, spoiled: str
) -> None:
    host.spoil("pages", column, spoiled)
    host.clock.advance(timedelta(days=8).total_seconds())

    host.tick("full")

    assert set(host.rows()) == {A, STAYS, TRASHED, CHILD, LOOSE, b_id(1), b_id(2)}


@SPOILED
@pytest.mark.parametrize("column", ["schema_json", "schema_prev_json"])
@pytest.mark.parametrize("first", ["incremental", "full", "restart"])
def test_a_schema_that_cannot_be_read_is_read_anew_and_stops_nothing(
    host: Host, first: str, column: str, spoiled: str
) -> None:
    def schemas() -> dict[str, str]:
        return dict(host.conn.execute(
            "SELECT id, schema_json FROM data_sources WHERE id != ?", (db.PAGES,)).fetchall())

    held = schemas()
    edited(host)
    host.spoil("data_sources", column, spoiled)

    if first == "restart":
        host.start()
        host.runner.tick()
    elif first == "incremental":
        host.tick("incremental")
    host.tick("full")

    assert schemas() == held
    assert set(host.rows()) == {A, STAYS, INSIDE, CHILD, LOOSE, b_id(1), b_id(2)}


@SPOILED
def test_a_body_kept_too_large_under_bounds_that_cannot_be_read_is_read_anew(
    host: Host, spoiled: str
) -> None:
    host.spoil("bodies", "too_large", spoiled, f"page_id = '{A}'")
    host.spoil("bodies", "markdown", "", f"page_id = '{A}'")

    host.start()
    host.read_bodies()

    kept = host.conn.execute("SELECT markdown, too_large FROM bodies WHERE page_id = ?",
                             (A,)).fetchone()
    assert tuple(kept) == ("common blade\n", None)


@SPOILED
def test_the_index_of_bodies_is_built_anew_where_how_it_stands_cannot_be_read(
    host: Host, spoiled: str
) -> None:
    """The pages it is built of cannot be read either: their bodies are found all the same."""
    host.spoil("pages", "props_json", spoiled)
    host.spoil("sync_meta", "value", spoiled, f"key = '{body_search.KEY}'")
    host.read_bodies()

    host.start()
    host.read_bodies()

    assert body_search.current(host.conn)
    assert host.found("blade") == {A, STAYS, TRASHED}
    assert host.found("none") == set()  # no title is no word


@SPOILED
def test_a_record_of_what_is_gone_that_cannot_be_read_stops_nothing(
    host: Host, spoiled: str
) -> None:
    """It is looked into for a collection whose last answer was a 404."""
    with db.transaction(host.conn):
        db.set_meta(host.conn, db.GONE_KEY, spoiled, db.stamp(T0))
        host.conn.execute("UPDATE sync_state SET attempt_http = 404")
    assert db.gone(host.conn) == set()

    host.tick("incremental")
    host.start()
    host.tick("incremental")
    host.tick("full")

    assert db.gone(host.conn) == set()
