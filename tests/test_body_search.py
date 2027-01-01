"""A condition on the text of page bodies: `where: {"body": {"contains": ...}}`.

The sync keeps the bodies (`sync/bodies.py`) and, with [bodies] on, an index of
their text that it builds at its start and keeps with every body it writes or
drops. `query` finds by it the pages whose title or body holds the text, as
`contains` finds it in a field: a substring, case aside.

The database is a synthetic file (`db_fixtures.build`), the bodies read by the
sync's own worker from the fake Notion; the tools run in process. Every name,
id and text is invented.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sqlite3
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import db_fixtures
import pytest
from db_fixtures import (
    NOW,
    NOW_DT,
    SCHEMAS,
    SyncDb,
    build,
    page_id,
    put_in_place,
    settings_for,
    upsert_one,
)
from fake_notion import FakeNotion
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from support import (
    bodies_read,
    body_reader,
    empty_fake,  # noqa: F401 - fixture
)
from test_body import block
from test_read_body_db import LOAN, Setup
from test_server_write import _env, _text

from trove import body_search, db
from trove.catalog import Catalog
from trove.errors import BadCondition, DatabaseBusy
from trove.server import Tools
from trove.settings import BodySettings, Settings
from trove.sync import bodies, body_queue, body_read, write
from trove.write_base import (
    Refused,
)

DRILL, SAW, LADDER = page_id(11), page_id(12), page_id(13)
HAMMER = page_id(14)


def kept_settings(sync_db: SyncDb, *, enabled: bool = True) -> Settings:
    """Bodies on for loans alone."""
    base = settings_for(sync_db.path)
    srcs = tuple(s if s.name == "loans" else dataclasses.replace(s, bodies=False)
                 for s in base.sources)
    return dataclasses.replace(base, sources=srcs,
                               bodies=BodySettings(enabled=enabled, rpm=600))


class Bodies:
    """The sync's side: bodies in the fake, read by the sync's worker."""

    def __init__(self, sync_db: SyncDb, fake: FakeNotion) -> None:
        self.sync_db = sync_db
        self.fake = fake
        self.pages: list[str] = []

    def put(self, page: str, *texts: str) -> None:
        self.pages.append(page)
        self.fake.put_children(page, [block("paragraph", text) for text in texts])

    def worker(self, settings: Settings | None = None) -> bodies.Worker:
        return body_reader(self.sync_db.conn, self.fake, settings or kept_settings(self.sync_db))

    def read(self, settings: Settings | None = None) -> None:
        """A start of the sync and one round of its queue."""
        bodies_read(self.worker(settings), self.sync_db.conn, *self.pages)


@pytest.fixture
def kept(sync_db: SyncDb, fake: FakeNotion) -> Bodies:
    sync_db.put("loans", 13, Name="Ladder", Status="Open")
    sync_db.succeed_all()
    return Bodies(sync_db, fake)


def tools_for(sync_db: SyncDb, settings: Settings | None = None) -> Tools:
    cat = Catalog(settings or kept_settings(sync_db), now=lambda: NOW_DT)
    return Tools(cat)


def ids(answer: dict[str, Any]) -> set[str]:
    return {item["id"] for item in answer["items"]}


# -- found -------------------------------------------------------------------------


def test_an_answer_begun_before_another_database_is_in_place_gives_no_body_of_it(
    kept: Bodies, sync_db: SyncDb, tmp_path: Path
) -> None:
    """Its pages are of the file before: a search or a body beside them would be of another."""
    whole = build(tmp_path / "whole.db")
    whole.succeed_all()
    for bodies_of, said in ((kept, "old hinge"), (Bodies(whole, kept.fake), "new blade")):
        bodies_of.put(DRILL, said)
        bodies_of.read()
        bodies_of.sync_db.conn.execute("UPDATE sync_state SET data_rev = 7")
    cat = Catalog(kept_settings(sync_db), now=lambda: NOW_DT)
    begun = cat.answer()
    begun.load("loans")

    cat.close()
    put_in_place(whole, sync_db)

    for read in (lambda: begun.body_matches("loans", ["blade"]), lambda: begun.kept_body(DRILL),
                 lambda: begun.body(DRILL)):
        with pytest.raises(DatabaseBusy, match="opened anew"):
            read()
    answer = cat.answer()
    assert answer.body_matches("loans", ["blade"])[0] == {"blade": {DRILL}}
    assert answer.kept_body(DRILL).markdown == "new blade\n"


def test_a_body_is_found_by_part_of_a_word_whatever_its_case(kept: Bodies, sync_db) -> None:
    kept.put(DRILL, "Задачи на неделю", "check the chuck")
    kept.put(SAW, "blade guard")
    kept.put(LADDER, "nothing here")
    kept.read()

    tools = tools_for(sync_db)
    assert ids(tools.query("loans", where={"body": {"contains": "задач"}})) == {DRILL}
    assert ids(tools.query("loans", where={"body": {"contains": "CHUCK"}})) == {DRILL}
    # A substring, not words: across a space, inside a word.
    assert ids(tools.query("loans", where={"body": {"contains": "e gua"}})) == {SAW}


def test_a_body_condition_goes_with_the_others(kept: Bodies, sync_db) -> None:
    for page in (DRILL, SAW, LADDER):
        kept.put(page, "oil the hinge")
    kept.read()

    answer = tools_for(sync_db).query(
        "loans", where={"body": {"contains": "hinge"}, "Status": "Open"})

    assert ids(answer) == {DRILL, LADDER}
    assert answer["count"] == 2


def test_aggregate_reads_a_body_condition_as_query_does(kept: Bodies, sync_db) -> None:
    kept.put(DRILL, "spare bits")
    kept.put(SAW, "spare blade")
    kept.put(LADDER, "rungs")
    kept.read()
    sync_db.put("loans", 14, Name="Spare hammer", Status="Open")  # its body is not read yet
    tools = tools_for(sync_db)

    for where in ({"body": {"contains": "SPARE"}},
                  {"any_of": [{"body": {"contains": "blade"}}, {"Name": "Drill"}]},
                  {"body": {"contains": "spare"}, "Status": "Open"}):
        queried = tools.query("loans", where=where)
        grouped = tools.aggregate("loans", "Name", where=where)
        assert grouped["item_count"] == queried["count"] > 0
        assert {g["key"] for g in grouped["groups"]} == {i["Name"] for i in queried["items"]}
        assert grouped["degraded"] == queried["degraded"]
    assert UNREAD.format(1) in grouped["degraded"]

    for bad in ("spare", {"not": "spare"}, {"contains": "ab"}):
        with pytest.raises((BadCondition, Refused)) as by_query:
            tools.query("loans", where={"body": bad})
        with pytest.raises((BadCondition, Refused)) as by_aggregate:
            tools.aggregate("loans", "Name", where={"body": bad})
        assert str(by_aggregate.value) == str(by_query.value)


def test_aggregate_reads_the_body_where_a_property_has_its_name(kept: Bodies, sync_db) -> None:
    sync_db.extra = {"loans": {"body": ("p099", "rich_text")}}
    sync_db.register(["loans"])
    sync_db.put("loans", 11, Name="Drill", Status="Open", body="in the property")
    sync_db.succeed_all()
    kept.put(DRILL, "in the page")
    kept.read()
    tools = tools_for(sync_db)

    grouped = tools.aggregate("loans", "Name", where={"body": {"contains": "the page"}})
    assert [g["key"] for g in grouped["groups"]] == ["Drill"]
    assert "field body: not filterable — body in where is the page body" in grouped["degraded"]
    assert tools.aggregate("loans", "Name", where={"body": {"contains": "the property"}})[
        "item_count"] == 0


def test_a_body_condition_is_an_alternative_like_any_other(kept: Bodies, sync_db) -> None:
    kept.put(DRILL, "spare bits")
    kept.put(SAW, "blade")
    kept.put(LADDER, "rungs")
    kept.read()

    answer = tools_for(sync_db).query("loans", where={"any_of": [
        {"body": {"contains": "rung"}}, {"Name": "Drill"}]})

    assert ids(answer) == {DRILL, LADDER}


def test_a_body_condition_beside_an_any_of_keeps_both(kept: Bodies, sync_db) -> None:
    kept.put(DRILL, "spare bits")
    kept.put(SAW, "spare blade")
    kept.put(LADDER, "spare rungs")
    kept.read()

    answer = tools_for(sync_db).query("loans", where={
        "body": {"contains": "spare"}, "any_of": [{"Name": "Drill"}, {"Name": "Ladder"}]})

    assert ids(answer) == {DRILL, LADDER}


def test_a_body_condition_with_one_on_the_id_keeps_both(kept: Bodies, sync_db) -> None:
    kept.put(DRILL, "spare bits")
    kept.put(SAW, "spare blade")
    kept.read()

    answer = tools_for(sync_db).query(
        "loans", where={"body": {"contains": "spare"}, "id": {"in": [SAW, LADDER]}})

    assert ids(answer) == {SAW}


def test_the_title_is_searched_with_the_body(kept: Bodies, sync_db) -> None:
    kept.put(SAW, "blade")
    kept.read()

    answer = tools_for(sync_db).query("loans", where={"body": {"contains": "bench"}})

    assert ids(answer) == {SAW}  # "Bench saw"


def test_today_is_one_day_in_every_part_of_a_question(kept: Bodies, sync_db) -> None:
    """It is 2026-10-22. Due the 20th, the drill (its body read) and the ladder (its body
    not) are past; the hammer, due the 25th, is coming. So the ladder is no page the body
    condition misses, and the count by day has the 25th alone."""
    sync_db.put("loans", 13, Name="Ladder", Status="Open", Due="2026-10-20")
    sync_db.put("loans", 14, Name="Hammer", Status="Open", Due="2026-10-25")
    kept.put(DRILL, "spare bits")
    kept.put(HAMMER, "spare handle")
    kept.read()
    with db.transaction(sync_db.conn):  # the ladder's body not read yet
        body_queue.forget(sync_db.conn, [LADDER])
        body_queue.edited(sync_db.conn, LADDER, NOW)
    coming = {"Due": {"on_or_after": "today"}}
    cat = Catalog(kept_settings(sync_db), now=lambda: datetime(2026, 10, 22, 8, 0, tzinfo=UTC))
    try:
        tools = Tools(cat)
        listed = tools.query("loans", {**coming, "body": {"contains": "spare"}}, sort="Due")
        counted = tools.aggregate("loans", "Due", where=coming, bucket="day")
    finally:
        cat.close()

    assert ids(listed) == {HAMMER}
    assert not [line for line in listed["degraded"] if line.startswith("body_unread")]
    assert counted["groups"] == [{"key": "2026-10-25", "value": 1}]
    assert counted["item_count"] == 1


def test_the_items_answered_are_the_pages_as_ever(kept: Bodies, sync_db) -> None:
    kept.put(DRILL, "spare bits")
    kept.read()

    answer = tools_for(sync_db).query(
        "loans", where={"body": {"contains": "bits"}}, fields=["Name"])

    assert answer["items"] == [
        {"id": DRILL, "version": answer["items"][0]["version"], "Name": "Drill"}]


# -- what the index keeps ----------------------------------------------------------


def test_a_body_read_anew_is_found_by_its_new_text_only(kept: Bodies, sync_db) -> None:
    kept.put(DRILL, "old words")
    kept.read()
    kept.put(DRILL, "new words")
    sync_db.put("loans", 11, Name="Drill", Status="Open", edited="2026-10-18T07:00:00.000Z")
    with db.transaction(sync_db.conn):  # as the sync's upsert queues it
        body_queue.edited(sync_db.conn, DRILL, "2026-10-18T07:30:00.000Z")

    kept.read()

    tools = tools_for(sync_db)
    assert ids(tools.query("loans", where={"body": {"contains": "new w"}})) == {DRILL}
    assert ids(tools.query("loans", where={"body": {"contains": "old w"}})) == set()


def _read_again(kept: Bodies, page: str) -> None:
    """The page queued as an edit queues it, and its body read."""
    with db.transaction(kept.sync_db.conn):
        body_queue.edited(kept.sync_db.conn, page, "2026-10-18T07:30:00.000Z")
    kept.read()


def _index_data(sync_db: SyncDb) -> list[tuple]:
    """What the tables behind the index hold."""
    return [tuple(row) for row in sync_db.conn.execute(
        f"SELECT id, block FROM {body_search.TABLE}_data ORDER BY id")]


def test_a_body_read_again_with_the_same_text_writes_neither_it_nor_its_index(
    kept: Bodies, sync_db
) -> None:
    """The text and its index are many pages of the database, what is said of the read is
    a row of `bodies`: told by the size of the journal file."""
    kept.put(DRILL, *(f"{n} " + "word " * 300 for n in range(150)))
    kept.read()
    before = sync_db.conn.execute("SELECT * FROM bodies WHERE page_id = ?", (DRILL,)).fetchone()
    assert len(before["markdown"]) > 200_000
    index = _index_data(sync_db)
    edited = "2026-10-18T07:00:00.000Z"
    sync_db.put("loans", 11, Name="Drill", Fee=9, edited=edited)
    kept.fake.date = lambda: datetime(2026, 10, 18, 8, 0, 30, tzinfo=UTC)
    sync_db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    _read_again(kept, DRILL)

    journal = sync_db.path.with_name(sync_db.path.name + "-wal").stat().st_size
    assert journal < 100_000  # less than half the text alone
    assert _index_data(sync_db) == index
    after = sync_db.conn.execute("SELECT * FROM bodies WHERE page_id = ?", (DRILL,)).fetchone()
    assert (after["markdown"], after["body_version"]) == (
        before["markdown"], before["body_version"])
    assert (after["page_edited_at"], after["synced_at"]) == (edited, "2026-10-18T08:00:28.000Z")
    assert before["synced_at"] != after["synced_at"]
    assert sync_db.conn.execute("SELECT count(*) FROM body_queue WHERE page_id = ?",
                                (DRILL,)).fetchone()[0] == 0
    assert _found(sync_db, "149 word") == {DRILL}


def test_a_body_read_again_with_the_same_text_is_put_in_an_index_without_it(
    kept: Bodies, sync_db
) -> None:
    kept.put(SAW, "blade")
    kept.read()
    with db.transaction(sync_db.conn):
        body_search.drop(sync_db.conn, [SAW])
    assert _found(sync_db, "blade") == set()

    _read_again(kept, SAW)

    assert _found(sync_db, "blade") == _found(sync_db, "bench") == {SAW}


def test_a_body_read_again_with_the_same_text_after_a_rename_is_found_by_the_new_title(
    kept: Bodies, sync_db
) -> None:
    kept.put(SAW, "blade")
    kept.read()
    sync_db.put("loans", 12, Name="Mitre saw", edited="2026-10-18T07:00:00.000Z")
    sync_db.conn.execute("UPDATE bodies SET error = 'a read that failed'")

    _read_again(kept, SAW)

    assert _found(sync_db, "mitre") == _found(sync_db, "blade") == {SAW}
    assert _found(sync_db, "bench") == set()
    assert _index_rows(sync_db, "blade") == 1
    assert sync_db.conn.execute("SELECT error FROM bodies WHERE page_id = ?",
                                (SAW,)).fetchone()[0] is None


def test_a_title_changed_is_found_by_its_new_words_before_the_body_is_read_again(
    kept: Bodies, sync_db
) -> None:
    kept.put(SAW, "blade")
    kept.read()

    # The page renamed; its body not read again (the read failing, or not yet due).
    sync_db.put("loans", 12, Name="Mitre saw", edited="2026-10-18T07:00:00.000Z")

    tools = tools_for(sync_db)
    assert ids(tools.query("loans", where={"body": {"contains": "mitre"}})) == {SAW}
    assert ids(tools.query("loans", where={"body": {"contains": "bench"}})) == set()
    assert ids(tools.query("loans", where={"body": {"contains": "blade"}})) == {SAW}
    assert _index_rows(sync_db, "blade") == 1


def test_a_page_written_again_as_it_was_keeps_one_row_in_the_index(
    kept: Bodies, sync_db
) -> None:
    kept.put(SAW, "blade")
    kept.read()

    for _ in range(2):
        sync_db.put("loans", 12, Name="Mitre saw", edited="2026-10-18T07:00:00.000Z")

    assert _index_rows(sync_db, "blade") == 1
    assert _index_rows(sync_db, "mitre") == 1


def test_a_page_written_again_unchanged_leaves_the_index_alone(kept: Bodies, sync_db) -> None:
    kept.put(SAW, "blade")
    kept.read()
    sync_db.put("loans", 12, Name="Mitre saw", edited="2026-10-18T07:00:00.000Z")
    statements: list[str] = []
    sync_db.conn.set_trace_callback(statements.append)
    try:
        sync_db.put("loans", 12, Name="Mitre saw", edited="2026-10-18T07:00:00.000Z")
    finally:
        sync_db.conn.set_trace_callback(None)

    assert statements  # the page was written
    assert not [s for s in statements if body_search.TABLE in s]


def _index_writes(sync_db: SyncDb, write_page: Callable[[], object]) -> list[str]:
    """The statements that change the index while `write_page` runs."""
    statements: list[str] = []
    sync_db.conn.set_trace_callback(statements.append)
    try:
        write_page()
    finally:
        sync_db.conn.set_trace_callback(None)
    assert statements  # the page was written
    return [s for s in statements
            if s.startswith(("INSERT", "DELETE")) and body_search.TABLE in s]


def test_a_change_of_another_property_leaves_the_index_alone(kept: Bodies, sync_db) -> None:
    kept.put(SAW, "blade")
    kept.read()
    sync_db.put("loans", 12, Name="Mitre saw", Fee=1)

    assert _index_writes(sync_db, lambda: sync_db.put(
        "loans", 12, Name="Mitre saw", Fee=2, Status="Open")) == []

    assert _found(sync_db, "mitre") == _found(sync_db, "blade") == {SAW}


def test_a_page_whose_body_is_empty_is_found_by_its_new_title(kept: Bodies, sync_db) -> None:
    """An empty body is a text kept, not none: its page is in the index by its title."""
    # A body read empty is asked after: whether its page is in the trash.
    kept.fake.put_loose_page({"id": SAW, "last_edited_time": "2026-10-17T10:00:00.000Z"},
                             {"type": "workspace", "workspace": True})
    kept.put(SAW)
    kept.read()
    assert sync_db.conn.execute(
        "SELECT markdown FROM bodies WHERE page_id = ?", (SAW,)).fetchone()[0] == ""
    assert _found(sync_db, "bench") == {SAW}

    sync_db.put("loans", 12, Name="Mitre saw")

    assert _found(sync_db, "mitre") == {SAW}
    assert _found(sync_db, "bench") == set()


def test_a_page_whose_title_was_taken_off_is_found_by_it_no_more(kept: Bodies, sync_db) -> None:
    kept.put(SAW, "blade")
    kept.read()

    sync_db.put("loans", 12, Name="")

    assert _found(sync_db, "bench") == set()
    assert _found(sync_db, "blade") == {SAW}


def test_a_title_formatted_anew_with_the_same_text_leaves_the_index_alone(
    kept: Bodies, sync_db
) -> None:
    kept.put(SAW, "blade")
    kept.read()
    sync_db.put("loans", 12, Name="Mitre saw")
    parts = [{"type": "text", "text": {"content": part, "link": None},
              "annotations": {"bold": bold}, "plain_text": part}
             for part, bold in (("Mitre", True), (" saw", False))]
    pid = SCHEMAS["loans"]["Name"][0]
    bold = {pid: {"id": pid, "type": "title", "title": parts}}

    assert _index_writes(sync_db, lambda: sync_db.put("loans", 12, raw=bold)) == []

    assert _found(sync_db, "mitre saw") == {SAW}


def test_a_title_under_another_property_is_still_the_title(kept: Bodies, sync_db) -> None:
    """The title told by its type, not by the id of its property: the same text under
    another one is no change, and a new text under it is found at once."""
    kept.put(SAW, "blade")
    kept.read()
    sync_db.put("loans", 12, Name="Mitre saw")
    source = sync_db.sources["loans"]

    def put(text: str) -> None:
        props = {"q001": {"id": "q001", "type": "title", "title": [{"plain_text": text}]}}
        upsert_one(sync_db.conn, source, {
            "id": SAW, "created_time": "2026-10-01T09:00:00.000Z",
            "last_edited_time": "2026-10-17T10:00:00.000Z"}, props, text, None, NOW)

    assert _index_writes(sync_db, lambda: put("Mitre saw")) == []
    assert _found(sync_db, "mitre") == {SAW}

    put("Band saw")
    assert _found(sync_db, "band") == {SAW}
    assert _found(sync_db, "mitre") == set()


@pytest.mark.parametrize("body", ["not read", "no text", "never on"])
def test_a_page_with_no_text_kept_is_written_with_no_title_read(
    kept: Bodies, sync_db, monkeypatch, body: str
) -> None:
    """To read the two titles is to parse the properties of the page twice: with bodies
    off, or none kept of the page, there is no row of the index to keep in step."""
    if body != "never on":
        kept.put(SAW, "blade")
        kept.read()
        gone = sync_db.conn.execute(
            "DELETE FROM bodies WHERE page_id = ?" if body == "not read" else
            "UPDATE bodies SET markdown = NULL WHERE page_id = ?", (SAW,))
        assert gone.rowcount == 1  # its text was kept until now
    assert body_search.exists(sync_db.conn) == (body != "never on")
    read: list[str] = []
    title = body_search.title

    def told(props_json: str) -> str | None:
        read.append(props_json)
        return title(props_json)

    monkeypatch.setattr(body_search, "title", told)

    assert _index_writes(sync_db, lambda: sync_db.put(
        "loans", 12, Name="Mitre saw", Fee=2)) == []

    assert read == []
    stored = tools_for(sync_db).query("loans", where={"Name": "Mitre saw"}, fields=["Fee"])
    assert [(item["id"], item["Fee"]) for item in stored["items"]] == [(SAW, 2)]


@pytest.mark.parametrize("keep_body", [True, False], ids=["bodies on", "bodies off since"])
def test_a_new_title_is_found_and_the_old_one_is_not_with_bodies_on_or_off_since(
    kept: Bodies, sync_db, keep_body: bool
) -> None:
    kept.put(SAW, "blade")
    kept.read()
    pid = SCHEMAS["loans"]["Name"][0]

    for text in ("Mitre saw", "Band saw"):
        upsert_one(sync_db.conn, sync_db.sources["loans"], {
            "id": SAW, "created_time": "2026-10-01T09:00:00.000Z",
            "last_edited_time": "2026-10-17T10:00:00.000Z"},
            {pid: {"id": pid, "type": "title", "title": [{"plain_text": text}]}},
            text, None, NOW, keep_body=keep_body)

    assert _found(sync_db, "band") == _found(sync_db, "blade") == {SAW}
    assert _found(sync_db, "mitre") == set()
    assert _index_rows(sync_db, "blade") == 1


def test_a_body_read_after_its_page_was_renamed_is_found_by_the_new_title(
    kept: Bodies, sync_db
) -> None:
    # Renamed before its first read.
    sync_db.put("loans", 12, Name="Mitre saw")
    kept.put(SAW, "blade")
    kept.read()
    assert _found(sync_db, "mitre") == _found(sync_db, "blade") == {SAW}
    assert _found(sync_db, "bench") == set()

    # Renamed again, and its new body read after.
    sync_db.put("loans", 12, Name="Band saw", edited="2026-10-18T07:00:00.000Z")
    kept.put(SAW, "teeth")
    with db.transaction(sync_db.conn):  # as the sync's upsert queues it
        body_queue.edited(sync_db.conn, SAW, "2026-10-18T07:30:00.000Z")
    kept.read()

    assert _found(sync_db, "band") == _found(sync_db, "teeth") == {SAW}
    assert _found(sync_db, "mitre") == _found(sync_db, "blade") == set()


@pytest.mark.parametrize("title", ["Mitre saw", "Band saw"], ids=["same title", "new title"])
def test_a_page_moved_to_another_collection_is_found_there_by_its_title_and_body(
    kept: Bodies, sync_db, title: str
) -> None:
    kept.put(SAW, "blade")
    kept.read()
    sync_db.put("loans", 12, Name="Mitre saw")
    pid = SCHEMAS["notices"]["Title"][0]
    props = {pid: {"id": pid, "type": "title", "title": [{"plain_text": title}]}}

    upsert_one(sync_db.conn, sync_db.sources["notices"], {
        "id": SAW, "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": "2026-10-17T10:00:00.000Z"}, props, title, None, NOW,
        keep_body=True)

    both = dataclasses.replace(kept_settings(sync_db), sources=settings_for(sync_db.path).sources)
    for words in (title, "blade"):
        where = {"body": {"contains": words}}
        assert ids(tools_for(sync_db, both).query("notices", where=where)) == {SAW}
        assert ids(tools_for(sync_db, both).query("loans", where=where)) == set()
    assert _index_rows(sync_db, "mitre") == (title == "Mitre saw")


@pytest.mark.parametrize("title", ["Mitre saw", "Band saw"], ids=["same title", "new title"])
def test_a_page_back_from_the_trash_is_found_once_its_body_is_read(
    kept: Bodies, sync_db, title: str
) -> None:
    kept.put(SAW, "blade")
    kept.read()
    sync_db.put("loans", 12, Name="Mitre saw")
    sync_db.gone("loans", [SAW])
    assert _found(sync_db, "blade") == set()

    sync_db.put("loans", 12, Name=title)
    kept.read()

    assert _found(sync_db, title) == _found(sync_db, "blade") == {SAW}
    assert _index_rows(sync_db, "mitre") == (title == "Mitre saw")


def test_a_page_gone_or_out_of_the_window_is_found_no_more(kept: Bodies, sync_db) -> None:
    for page in (DRILL, SAW, LADDER):
        kept.put(page, "common text")
    kept.read()

    sync_db.gone("loans", [DRILL])
    write.prune_ids(sync_db.conn, sync_db.sources["loans"], [SAW], db.utc_now())

    answer = tools_for(sync_db).query("loans", where={"body": {"contains": "common"}})
    assert ids(answer) == {LADDER}
    assert _index_rows(sync_db, "common") == 1


def test_bodies_read_before_the_index_are_in_it_once_after_the_next_start(
    kept: Bodies, sync_db
) -> None:
    kept.put(DRILL, "kept before")
    kept.read()
    # A file whose bodies were read by a sync before the index was built.
    sync_db.conn.execute(f"DROP TABLE {body_search.TABLE}")

    kept.read()
    kept.read()  # a second start adds nothing twice

    answer = tools_for(sync_db).query("loans", where={"body": {"contains": "before"}})
    assert ids(answer) == {DRILL}
    assert _index_rows(sync_db, "before") == 1


def test_a_collection_turned_to_bodies_false_has_its_text_dropped_from_the_index(
    kept: Bodies, sync_db
) -> None:
    kept.put(DRILL, "drill notes")
    kept.read()
    off = kept_settings(sync_db)
    off = dataclasses.replace(off, sources=tuple(
        dataclasses.replace(s, bodies=False) for s in off.sources))

    kept.worker(off).start()

    assert _index_rows(sync_db, "notes") == 0


def test_a_full_disk_is_not_taken_for_a_sqlite_without_the_index(
    kept: Bodies, sync_db
) -> None:
    sync_db.conn.execute("PRAGMA max_page_count = 1")  # as many as it has: no fewer

    with pytest.raises(sqlite3.OperationalError, match="database or disk is full"):
        kept.worker().start()
    assert not body_search.exists(sync_db.conn)

    sync_db.conn.execute("PRAGMA max_page_count = 1000000")
    kept.worker().start()
    assert body_search.building(sync_db.conn) or body_search.exists(sync_db.conn)


def _found(sync_db: SyncDb, text: str) -> set[str]:
    """The loans whose title or body holds `text`."""
    return ids(tools_for(sync_db).query("loans", where={"body": {"contains": text}}))


def _index_rows(sync_db: SyncDb, text: str) -> int:
    return sync_db.conn.execute(
        f"SELECT count(*) FROM {body_search.TABLE} WHERE {body_search.TABLE} MATCH ?",
        (body_search.phrase(text),)).fetchone()[0]


# -- not read, refused -------------------------------------------------------------


UNREAD = ("body_unread: {} pages with no body text kept (not read yet, or past "
          "read_body's limits) match no body condition")


def test_a_body_too_large_once_is_found_after_the_bounds_grow(
    kept: Bodies, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(body_read, "TREE_BLOCKS_MAX", 1000)
    kept.fake.put_children(LADDER, [block("paragraph", f"rung {i}") for i in range(1001)])
    kept.read()
    monkeypatch.setattr(body_read, "TREE_BLOCKS_MAX", 2000)

    kept.read()

    answer = tools_for(kept.sync_db).query("loans", where={"body": {"contains": "rung 1000"}})
    assert ids(answer) == {LADDER}


def test_pages_whose_body_is_not_read_are_counted_not_matched(
    kept: Bodies, sync_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(body_read, "TREE_BLOCKS_MAX", 1000)
    kept.put(DRILL, "spare bits")
    kept.put(SAW, "blade")
    # Past read_body's limits: kept with no text.
    kept.fake.put_children(LADDER, [block("paragraph", f"spare {i}")
                                    for i in range(1001)])
    kept.read()
    # Two pages the sync has met since: queued, their bodies not read yet.
    sync_db.put("loans", 14, Name="Spare saw")
    sync_db.put("loans", 15, Name="Spare drill")

    answer = tools_for(sync_db).query("loans", where={"body": {"contains": "spare"}})

    assert ids(answer) == {DRILL}
    assert UNREAD.format(3) in answer["degraded"]


def test_a_body_read_while_the_query_looks_is_counted_by_one_snapshot(
    kept: Bodies, sync_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sync reads a body between the search of the text and the list of the
    bodies kept: the page is counted unread, as it stood when the search began, not
    taken for a body looked into that does not hold the text."""
    kept.put(DRILL, "spare bits")
    kept.put(SAW, "spare blade")
    kept.put(LADDER, "rungs")
    kept.read()
    # The saw's body not read yet: queued, none kept.
    with db.transaction(sync_db.conn):
        body_queue.forget(sync_db.conn, [SAW])
        body_queue.edited(sync_db.conn, SAW, NOW)
    real = body_search.matching

    def the_sync_reads_meanwhile(conn: Any, data_source_id: str, text: str) -> frozenset[str]:
        found = real(conn, data_source_id, text)
        kept.read()
        return found

    monkeypatch.setattr(body_search, "matching", the_sync_reads_meanwhile)
    answer = tools_for(sync_db).query("loans", where={"body": {"contains": "spare"}})

    assert sync_db.conn.execute("SELECT 1 FROM bodies WHERE page_id = ?", (SAW,)).fetchone()
    assert ids(answer) == {DRILL}
    assert UNREAD.format(1) in answer["degraded"]


def test_only_the_pages_the_other_conditions_keep_are_counted_unread(
    kept: Bodies, sync_db
) -> None:
    kept.put(DRILL, "spare bits")
    kept.put(SAW, "blade")
    kept.put(LADDER, "rungs")
    kept.read()
    sync_db.put("loans", 14, Name="Spare saw", Status="Open")
    sync_db.put("loans", 15, Name="Spare drill", Status="Done")

    tools = tools_for(sync_db)
    answer = tools.query("loans", where={"body": {"contains": "spare"}, "Status": "Open"})
    assert ids(answer) == {DRILL}
    assert UNREAD.format(1) in answer["degraded"]
    # One the other conditions keep with a body of its own matches: none is unread.
    answer = tools.query("loans", where={"body": {"contains": "spare"}, "Name": "Drill"})
    assert not any(line.startswith("body_unread") for line in answer["degraded"])


def test_a_page_another_alternative_returns_is_not_counted_unread(kept: Bodies, sync_db) -> None:
    kept.put(DRILL, "spare bits")
    kept.put(SAW, "blade")
    kept.put(LADDER, "rungs")
    kept.read()
    # Two pages met since, their bodies not read yet; one is kept by its name.
    sync_db.put("loans", 14, Name="Spare saw")
    sync_db.put("loans", 15, Name="Spare drill")

    answer = tools_for(sync_db).query("loans", where={"any_of": [
        {"body": {"contains": "spare"}}, {"Name": "Spare saw"}]})

    assert ids(answer) == {DRILL, page_id(14)}
    assert UNREAD.format(1) in answer["degraded"]


def test_a_query_without_a_body_condition_says_nothing_of_bodies(kept: Bodies, sync_db) -> None:
    kept.read()

    answer = tools_for(sync_db).query("loans")

    assert not any(line.startswith("body_unread") for line in answer["degraded"])


@pytest.mark.parametrize("test", [
    {"contains": "ab"}, {"contains": ""}, {"eq": "spare bits"}, "spare bits",
    {"not": "spare"}, {"exists": True}, {"contains": 123}, {"contains": "abc", "eq": "x"},
])
def test_a_body_condition_but_contains_of_3_characters_is_refused(
    kept: Bodies, sync_db, test: Any
) -> None:
    kept.read()

    # A text of the wrong length is refused as a value; any other test as a condition.
    with pytest.raises((BadCondition, Refused), match="condition on 'body'|a body is searched"):
        tools_for(sync_db).query("loans", where={"body": test})


def test_another_operator_on_the_body_is_refused_in_words(kept: Bodies, sync_db) -> None:
    kept.read()

    with pytest.raises(BadCondition, match="body is the page body; only contains is accepted"):
        tools_for(sync_db).query("loans", where={"body": {"eq": "spare bits"}})


def test_a_short_text_is_refused_in_words(kept: Bodies, sync_db) -> None:
    kept.read()

    with pytest.raises(Refused, match="invalid_value: a body is searched for 3 to"):
        tools_for(sync_db).query("loans", where={"any_of": [{"body": {"contains": "ab"}}]})


def test_a_body_condition_where_bodies_are_off_is_refused(kept: Bodies, sync_db) -> None:
    kept.read()

    with pytest.raises(BadCondition, match="not kept on this host"):
        tools_for(sync_db, kept_settings(sync_db, enabled=False)).query(
            "loans", where={"body": {"contains": "spare"}})
    with pytest.raises(BadCondition, match="not kept for members"):
        tools_for(sync_db).query("members", where={"body": {"contains": "spare"}})


def test_a_body_condition_before_the_sync_built_the_index_is_refused(
    kept: Bodies, sync_db
) -> None:
    with pytest.raises(BadCondition, match="index of page bodies is not built"):
        tools_for(sync_db).query("loans", where={"body": {"contains": "spare"}})


# -- over stdio --------------------------------------------------------------------


def test_a_client_over_stdio_finds_a_page_by_its_body(short_dir, fake) -> None:
    setup = Setup(short_dir, fake)
    try:
        setup.keep((LOAN, [block("paragraph", "Задачи на неделю")]))

        async def run() -> tuple[types.CallToolResult, types.CallToolResult]:
            params = StdioServerParameters(
                command=sys.executable, args=["-m", "trove.server"],
                env=_env(setup.config()), cwd=setup.root)
            async with stdio_client(params) as (read, write_), \
                    ClientSession(read, write_) as session:
                await session.initialize()
                found = await session.call_tool(
                    "query", {"collection": "loans", "where": {"body": {"contains": "задач"}}})
                short = await session.call_tool(
                    "query", {"collection": "loans", "where": {"body": {"contains": "за"}}})
                return found, short

        found, short = asyncio.run(run())
    finally:
        setup.close()

    assert [item["id"] for item in json.loads(_text(found))["items"]] == [LOAN]
    assert short.is_error and _text(short).startswith("invalid_value")
    assert "3 to" in _text(short)


# -- a property named body ---------------------------------------------------------


def test_a_property_named_body_is_answered_but_a_condition_reads_the_body(
    kept: Bodies, sync_db
) -> None:
    sync_db.extra = {"loans": {"body": ("p099", "rich_text")}}
    sync_db.register(["loans"])
    sync_db.put("loans", 11, Name="Drill", Status="Open", body="in the property")
    sync_db.succeed_all()
    kept.put(DRILL, "in the page")
    kept.read()

    tools = tools_for(sync_db)
    answer = tools.query("loans", where={"body": {"contains": "the page"}}, fields=["body"])
    assert [item["body"] for item in answer["items"]] == ["in the property"]
    line = "field body: not filterable — body in where is the page body"
    assert answer["degraded"].count(line) == 1
    assert tools.query("loans", where={"body": {"contains": "the property"}})["items"] == []
    # Without a condition on the body, nothing is said of it.
    assert not any(line.startswith("field body")
                   for line in tools.query("loans", fields=["body"])["degraded"])


def test_without_a_property_named_body_nothing_is_said_of_one(kept: Bodies, sync_db) -> None:
    kept.put(DRILL, "in the page")
    kept.read()

    answer = tools_for(sync_db).query("loans", where={"body": {"contains": "the page"}})

    assert ids(answer) == {DRILL}
    assert not any(line.startswith("field body") for line in answer["degraded"])


# -- a body that waits to be read anew ----------------------------------------------


def _behind(said: list[str]) -> list[str]:
    return [line for line in said if line.startswith("body_behind")]


def _of_bodies(said: list[str]) -> list[str]:
    return [line for line in said if line.startswith("body_")]


def _says(pages: int) -> list[str]:
    return [(f"body_behind: {pages} pages edited since their body was read are searched by the "
             "text of before")] if pages else []


@pytest.fixture
def behind(kept: Bodies, sync_db: SyncDb) -> Tools:
    """The saw is edited in Notion, and its body not read again yet."""
    kept.put(DRILL, "spare bits")
    kept.put(SAW, "blade guard")
    kept.put(LADDER, "rungs")
    kept.read()
    with db.transaction(sync_db.conn):
        sync_db.conn.execute("DELETE FROM body_queue")
        body_queue.edited(sync_db.conn, SAW, NOW)
    return tools_for(sync_db)


SPARE, BLADE = {"body": {"contains": "spare"}}, {"body": {"contains": "blade"}}


@pytest.mark.parametrize("where, found, pages", [
    (SPARE, {DRILL}, 1),            # its new text may hold what the old one does not
    (BLADE, {SAW}, 1),              # and lack what the old one holds
    ({**SPARE, "Name": "Bench saw"}, set(), 1),
    ({"any_of": [SPARE, BLADE]}, {DRILL, SAW}, 1),
    # Whatever its body holds, the saw is left out, or kept.
    ({**SPARE, "Name": "Drill"}, {DRILL}, 0),
    ({"any_of": [SPARE, {"Name": "Bench saw"}]}, {DRILL, SAW}, 0),
    ({"body": {"contains": "SAW"}}, {SAW}, 0),  # its title holds the text
    ({"body": {"contains": "bench"}}, {SAW}, 0),
    ({"Name": "Bench saw"}, {SAW}, 0),
], ids=["found or not", "found by the old", "with its name", "any of two", "of another name",
        "by its name anyway", "by its title", "by its title in small letters", "no text"])
def test_the_pages_judged_by_the_text_of_before_an_edit_are_counted(
    behind: Tools, where: dict[str, Any], found: set[str], pages: int
) -> None:
    answer = behind.query("loans", where)

    assert ids(answer) == found and _behind(answer["degraded"]) == _says(pages)
    grouped = behind.aggregate("loans", "Name", where=where)
    assert _behind(grouped["degraded"]) == _says(pages)


@pytest.fixture
def of_two_types(kept: Bodies, sync_db: SyncDb, monkeypatch: pytest.MonkeyPatch) -> None:
    """A formula that gives a text on the drill and the ladder, and a number on the saw."""
    monkeypatch.setitem(db_fixtures._EMPTY, "formula", {"type": "string", "string": None})
    sync_db.extra = {"loans": {"Grade": ("p190", "formula")}}
    sync_db.register(["loans"])
    for n, name, kind, value in ((11, "Drill", "string", "high"), (12, "Bench saw", "number", 5),
                                 (13, "Ladder", "string", "low")):
        sync_db.put("loans", n, Name=name, Status="Open", raw={
            "p190": {"id": "p190", "type": "formula", "formula": {"type": kind, kind: value}}})
    sync_db.succeed_all()


@pytest.mark.parametrize("where, found, pages", [
    ({**SPARE, "Grade": "high"}, {DRILL}, 0),
    ({"any_of": [SPARE, {"Grade": "low"}]}, {DRILL, LADDER}, 1),
    ({**SPARE, "Grade": {"contains": "hi"}}, {DRILL}, 0),
    ({**SPARE, "Grade": {"not": "low"}}, {DRILL}, 1),
    ({**SPARE, "Grade": {"in": ["high", "low"]}}, {DRILL}, 0),
    ({**SPARE, "Grade": {"not_in": ["low"]}}, {DRILL}, 1),
    # By the name a relation goes by: the condition is run over copies that carry it.
    ({**SPARE, "Member": {"not_in": ["Ada"]}, "Grade": {"not_in": ["low"]}}, {DRILL}, 1),
    ({**SPARE, "Member": {"not_in": ["Ada"]}, "Grade": {"not_in": [5, "high"]}}, set(), 0),
], ids=["value", "any_of", "contains", "not", "in", "not_in", "beside a name",
        "beside a name, of both types"])
@pytest.mark.parametrize("kept_with", ["the text of before", "no text"])
def test_a_field_is_judged_by_every_page_not_by_those_counted_alone(
    of_two_types: None, behind: Tools, sync_db: SyncDb, kept_with: str,
    where: dict[str, Any], found: set[str], pages: int
) -> None:
    """The one page edited, or not read, holds a number there, and the condition is on a
    text."""
    said = _says(pages)
    if kept_with == "no text":
        with db.transaction(sync_db.conn):
            sync_db.conn.execute("UPDATE bodies SET markdown = NULL WHERE page_id = ?", (SAW,))
        said = [UNREAD.format(pages)] if pages else []

    answer = behind.query("loans", where)

    assert ids(answer) == found and _of_bodies(answer["degraded"]) == said
    grouped = behind.aggregate("loans", "Name", where=where)
    assert _of_bodies(grouped["degraded"]) == said


def test_a_body_kept_at_another_edit_than_the_last_is_of_before_with_no_queuing(
    behind: Tools, sync_db: SyncDb
) -> None:
    """As `read_body` tells one (`KeptBody.current`)."""
    with db.transaction(sync_db.conn):
        sync_db.conn.execute("DELETE FROM body_queue")
    assert _behind(behind.query("loans", SPARE)["degraded"]) == []
    with db.transaction(sync_db.conn):
        sync_db.conn.execute("UPDATE bodies SET page_edited_at = '2026-10-01T00:00:00.000Z' "
                             "WHERE page_id = ?", (LADDER,))

    assert _behind(behind.query("loans", SPARE)["degraded"]) == _says(1)
    assert behind.search("spare", ["loans"])["body_behind"] == {"loans": 1}


@pytest.mark.parametrize("failed", [None, "HTTP 503"], ids=["waiting", "refused by Notion"])
@pytest.mark.parametrize("reason", ["sweep", "first", "render"])
def test_a_body_that_is_only_checked_is_not_of_before(
    behind: Tools, sync_db: SyncDb, reason: str, failed: str | None
) -> None:
    """A reading that failed says nothing of an edit."""
    assert behind.search("spare", ["loans"])["body_behind"] == {"loans": 1}
    with db.transaction(sync_db.conn):
        sync_db.conn.execute("UPDATE body_queue SET reason = ?, last_error = ?", (reason, failed))

    assert "body_behind" not in behind.search("spare", ["loans"])
    assert _behind(behind.query("loans", SPARE)["degraded"]) == []


def test_a_body_not_kept_with_text_is_unread_and_not_of_before(
    behind: Tools, sync_db: SyncDb
) -> None:
    with db.transaction(sync_db.conn):
        sync_db.conn.execute("UPDATE bodies SET markdown = NULL WHERE page_id = ?", (SAW,))

    answer = behind.search("spare", ["loans"])

    assert answer["body_unread"] == {"loans": 1} and "body_behind" not in answer
