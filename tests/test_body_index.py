"""The index of page bodies is of their text as it is read, and is built again by
itself: when it was made by another rule, by a sync that did not keep it so, or not
to its end.

A build is made of batches of the bodies kept, without a request to Notion, between
the ticks of the sync. Until it ends the index before it answers, and the answer says
so. The database is a synthetic file, the bodies read from the fake Notion; every
name, id and text is invented.
"""

from __future__ import annotations

import dataclasses
import json
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from db_fixtures import SyncDb, page_id, schema, sources
from fake_notion import FakeNotion
from support import FakeClock, aged, client_for, empty_fake  # noqa: F401 - fixture
from test_body import block, text
from test_body_search import Bodies, ids, kept_settings, tools_for

from trove import body, body_search, db
from trove.errors import BadCondition
from trove.settings import BodySettings, Settings
from trove.sync import bodies, body_queue, write
from trove.sync.runner import Runner

T0 = datetime(2026, 10, 18, 8, 1, tzinfo=UTC)
PAGES = [page_id(n) for n in range(11, 18)]
REBUILT = ("body index is not of this version yet: some texts may be missed until "
           "trove-sync of the same version has built it")
WORDS = ["snake_case", "a[0]", "R&D", "call Alice today", r"C:\temp"]


class Killed(BaseException):
    """The process ended here: nothing of the sync catches it."""


class Waits(threading.Event):
    """The stop of a round: a wait for it moves `clock` by as long, and `then` is called
    after the third."""

    def __init__(self, clock: FakeClock, then: Callable[[], object]) -> None:
        super().__init__()
        self.waits = 0
        self._clock = clock
        self._then = then

    def wait(self, timeout: float | None = None) -> bool:
        assert timeout is not None
        self._clock.advance(timeout)
        self.waits += 1
        if self.waits == 3:
            self._then()
        return self.is_set()


class Host:
    """The sync of one host: its starts and rounds over one database."""

    def __init__(self, sync_db: SyncDb, fake: FakeNotion) -> None:
        self.db = sync_db
        self.conn = sync_db.conn
        self.fake = fake
        self.kept = Bodies(sync_db, fake)
        self.clock = FakeClock(T0)

    def start(self, settings: Settings | None = None) -> None:
        """A process of the sync starts, a minute after the one before it."""
        self.clock.advance(60)
        Runner(self.conn, client_for(self.fake), settings or kept_settings(self.db),
               clock=self.clock, sleep=self.clock.sleep).start()

    def worker(self, clock: Callable[[], datetime] | None = None) -> bodies.Worker:
        return aged(bodies.Worker(self.conn, client_for(self.fake), kept_settings(self.db),
                                  clock or self.clock))

    def drain(self, seconds: float = 60) -> None:
        self.worker().drain(seconds, threading.Event())

    def as_left_by_0_3_1(self) -> None:
        """The index as 0.3.1 made it, of markdown with its signs escaped, by a
        process of its own that knows no key of it."""
        self.clock.advance(60)
        with db.transaction(self.conn):
            for table in ("body_search", "body_search_next"):
                self.conn.execute(f"DROP TABLE IF EXISTS {table}")
            self.conn.execute(
                "CREATE VIRTUAL TABLE body_search USING fts5(text, content='', "
                "contentless_delete=1, tokenize='trigram case_sensitive 1')")
            for rowid, markdown in self.conn.execute(
                    "SELECT p.rowid, b.markdown FROM bodies b JOIN pages p ON p.id = b.page_id "
                    "WHERE b.markdown IS NOT NULL").fetchall():
                self.conn.execute("INSERT INTO body_search(rowid, text) VALUES (?, ?)",
                                  (rowid, markdown.casefold()))
            self.conn.execute("DELETE FROM sync_meta WHERE key = 'body_index'")
            self.started_by_another()

    def started_by_another(self) -> None:
        """A sync that knows no key of the index started."""
        db.set_meta(self.conn, "process_started_at", db.stamp(self.clock.now), "t")

    def rewrite(self, page: str, words: str) -> None:
        """The body of the page read anew, as the sync's worker writes it."""
        with db.transaction(self.conn):
            self.conn.execute("UPDATE bodies SET markdown = ? WHERE page_id = ?", (words, page))
            body_search.put(self.conn, page, words)

    def tables(self) -> set[str]:
        return {row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE name IN ('body_search', 'body_search_next')")}

    def rows(self) -> int:
        return self.conn.execute("SELECT count(*) FROM body_search").fetchone()[0]

    def with_text(self) -> int:
        return self.conn.execute(
            "SELECT count(*) FROM bodies WHERE markdown IS NOT NULL").fetchone()[0]

    def ask(self, words: str) -> dict[str, Any]:
        return tools_for(self.db).query("loans", where={"body": {"contains": words}})

    def found(self, words: str) -> set[str]:
        return ids(self.ask(words))

    def rebuilding(self) -> bool:
        return REBUILT in self.ask("anything")["degraded"]


@pytest.fixture
def host(sync_db: SyncDb, fake: FakeNotion) -> Host:
    for source in sources():
        fake.add_source(source.data_source_id, schema(source.name))
    for n in range(11, 18):
        sync_db.put("loans", n, Name=f"Tool {n}")
    sync_db.succeed_all()
    return Host(sync_db, fake)


@pytest.fixture
def numbered(host: Host) -> Host:
    """Seven bodies read, `mark_11` to `mark_17`, and an index of 0.3.1."""
    for n, page in zip(range(11, 18), PAGES, strict=True):
        host.kept.put(page, f"mark_{n}")
    host.start()
    host.drain()
    host.as_left_by_0_3_1()
    return host


@pytest.fixture
def small(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(body_search, "BATCH", 2)


@pytest.fixture
def read_texts(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """The markdown whose text was taken, in order."""
    seen: list[str] = []
    real = body.visible

    def visible(markdown: str) -> str:
        seen.append(markdown)
        return real(markdown)

    monkeypatch.setattr(body, "visible", visible)
    yield seen


# -- what is found -----------------------------------------------------------------


@pytest.mark.parametrize("words", WORDS)
def test_text_is_found_as_it_is_read(host: Host, words: str) -> None:
    host.fake.put_children(PAGES[0], [
        block("paragraph", r"snake_case a[0] R&D C:\temp"),
        block("paragraph", "call ", text("Alice", bold=True), " today")])
    host.start()
    host.drain()

    assert host.found(words) == {PAGES[0]}
    hits = tools_for(host.db).search(words)
    assert [hit["id"] for hit in hits["items"]] == [PAGES[0]]


def test_the_address_of_a_link_is_found(host: Host) -> None:
    host.fake.put_children(PAGES[0], [
        block("paragraph", "see ", text("here", href="https://example.com/a_b"))])
    host.start()
    host.drain()

    assert host.found("example.com/a_b") == {PAGES[0]}


def test_a_page_nested_past_any_stack_does_not_stop_the_sync(numbered: Host) -> None:
    """Its text is not to be had: it is in the index as its markdown."""
    deep = "> " * 1500 + "deepest word"
    numbered.conn.execute("UPDATE bodies SET markdown = ? WHERE page_id = ?", (deep, PAGES[2]))

    numbered.start()
    numbered.drain()

    assert numbered.found("deepest word") == {PAGES[2]}
    assert numbered.found("mark_17") == {PAGES[6]}
    numbered.rewrite(PAGES[3], deep)
    hits = tools_for(numbered.db).search("deepest word")["items"]
    assert {hit["id"] for hit in hits} == {PAGES[2], PAGES[3]}
    assert all("deepest word" in hit["fragment"] for hit in hits)


@pytest.mark.parametrize("at_hand", ["other", "> " * 1500 + "mark\\_13"],
                         ids=["another text", "too deep to be read"])
def test_a_hit_whose_words_are_not_in_the_text_at_hand_has_no_fragment(
    numbered: Host, at_hand: str
) -> None:
    """The index and the server may read a very deep body apart: the depth at which its
    text is given up is that of the stack each stands on."""
    numbered.start()
    numbered.drain()
    numbered.conn.execute("UPDATE bodies SET markdown = ? WHERE page_id = ?",
                          (at_hand, PAGES[2]))

    (hit,) = tools_for(numbered.db).search("mark_13")["items"]

    assert (hit["id"], hit["fragment"]) == (PAGES[2], None)


# -- an index of 0.3.1 -------------------------------------------------------------


def test_an_index_of_0_3_1_is_built_again_with_no_request(numbered: Host) -> None:
    assert numbered.found("mark_13") == set()
    numbered.start()
    asked = len(numbered.fake.requests)

    numbered.drain()

    assert numbered.found("mark_13") == {PAGES[2]}
    assert len(numbered.fake.requests) == asked
    assert not numbered.rebuilding()
    assert numbered.tables() == {"body_search"}
    assert numbered.rows() == numbered.with_text()
    # No step of the schema: 0.3.1 refuses a file of a later one, and could not be
    # gone back to.
    assert numbered.conn.execute(
        "SELECT value FROM sync_meta WHERE key = 'db_schema'").fetchone()[0] == "13"


def test_a_second_start_builds_nothing(numbered: Host, read_texts: list[str]) -> None:
    numbered.start()
    numbered.drain()
    assert len(read_texts) == numbered.with_text()
    read_texts.clear()

    for _ in range(2):
        numbered.start()
        numbered.drain()

    assert read_texts == []
    assert numbered.found("mark_13") == {PAGES[2]}
    assert not numbered.rebuilding()


def test_until_the_build_ends_the_index_before_it_answers_and_says_so(
    numbered: Host, small: None
) -> None:
    # A server newer than the sync that runs says it as well.
    assert numbered.rebuilding()
    numbered.start()
    numbered.drain(0)

    assert numbered.found("mark\\_11") == {PAGES[0]}
    assert numbered.found("mark\\_17") == {PAGES[6]}
    assert numbered.ask("mark\\_11")["degraded"].count(REBUILT) == 1
    tools = tools_for(numbered.db)
    assert tools.search("mark")["degraded"] == [REBUILT]
    assert REBUILT not in tools.query("loans")["degraded"]

    numbered.drain()

    assert "degraded" not in tools_for(numbered.db).search("mark")
    assert numbered.ask("mark_11")["degraded"] == []


def test_until_the_build_ends_a_fragment_is_of_the_text_as_read_all_the_same(
    numbered: Host, small: None
) -> None:
    """The index before finds by the markdown; what is shown is never markdown."""
    numbered.start()
    numbered.drain(0)
    tools = tools_for(numbered.db)

    by_sign, by_word = tools.search("mark\\_11"), tools.search("mark")

    assert [(hit["id"], hit["fragment"]) for hit in by_sign["items"]] == [(PAGES[0], None)]
    assert by_sign["degraded"] == [REBUILT]
    assert {hit["fragment"] for hit in by_word["items"]} == {f"mark_{n}" for n in range(11, 18)}


# -- batches -----------------------------------------------------------------------


def test_a_round_builds_a_batch_at_least_and_none_after_a_stop(
    numbered: Host, small: None, read_texts: list[str]
) -> None:
    numbered.start()
    stop = threading.Event()

    numbered.worker().drain(0, stop)
    assert len(read_texts) == 2
    numbered.worker().drain(0, stop)
    assert len(read_texts) == 4
    stop.set()
    numbered.worker().drain(60, stop)
    assert len(read_texts) == 4


def test_a_batch_ends_by_the_characters_of_its_bodies_too(
    numbered: Host, read_texts: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A body past the bound by itself is a batch of its own."""
    size = len("mark\\_11\n")
    monkeypatch.setattr(body_search, "BATCH_CHARS", 2 * size)
    numbered.conn.execute("UPDATE bodies SET markdown = ? WHERE page_id = ?",
                          ("long " * size, PAGES[3]))
    numbered.start()

    batches = []
    while numbered.rebuilding():
        numbered.drain(0)
        batches.append(len(read_texts))
        read_texts.clear()

    # The last round of all puts the index in its place.
    assert batches == [2, 1, 1, 2, 1, 0]
    assert numbered.found("long long") == {PAGES[3]}
    assert numbered.rows() == numbered.with_text()


def test_a_change_of_the_last_page_of_a_batch_is_in_the_index_built(
    numbered: Host, small: None
) -> None:
    numbered.start()
    numbered.drain(0)  # the pages 11 and 12

    numbered.rewrite(PAGES[1], "new\\_12")
    numbered.drain()

    assert numbered.found("new_12") == {PAGES[1]}
    assert numbered.found("mark_12") == set()
    assert numbered.rows() == numbered.with_text()


def test_a_stop_asked_for_in_a_batch_ends_the_build_after_it(
    numbered: Host, small: None, read_texts: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    numbered.start()
    stop = threading.Event()
    real = body.visible

    def visible(markdown: str) -> str:
        stop.set()
        return real(markdown)

    monkeypatch.setattr(body, "visible", visible)
    numbered.worker().drain(60, stop)

    assert len(read_texts) == 2


def test_while_a_call_is_under_way_a_round_builds_one_batch_at_the_end_of_its_stretch(
    numbered: Host, small: None, read_texts: list[str]
) -> None:
    numbered.start()
    worker = numbered.worker()
    began = numbered.clock.now
    before: list[int] = []
    stop = Waits(numbered.clock, lambda: before.append(len(read_texts)))

    with worker._client.priority():
        assert worker.drain(5, stop) == 0

    assert before == [0]
    assert len(read_texts) == 2
    assert 5 <= (numbered.clock.now - began).total_seconds() < 6


def test_a_call_that_begins_in_a_batch_is_let_go_before_the_next(
    numbered: Host, small: None, read_texts: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    numbered.start()
    worker = numbered.worker()
    call = worker._client.priority()
    real = body.visible

    def visible(markdown: str) -> str:
        if not read_texts:
            call.__enter__()
        return real(markdown)

    monkeypatch.setattr(body, "visible", visible)
    worker.drain(5, Waits(numbered.clock, lambda: None))
    call.__exit__(None, None, None)

    assert len(read_texts) == 2


def test_a_build_goes_on_to_its_end_once_the_call_is_over(
    numbered: Host, small: None, read_texts: list[str]
) -> None:
    numbered.start()
    worker = numbered.worker()
    call = worker._client.priority()
    before: list[int] = []

    def over() -> None:
        before.append(len(read_texts))
        call.__exit__(None, None, None)

    stop = Waits(numbered.clock, over)
    call.__enter__()
    worker.drain(5, stop)

    assert before == [0]
    assert stop.waits == 3
    assert not numbered.rebuilding()
    assert numbered.rows() == numbered.with_text()


def test_a_stop_asked_for_while_a_build_waits_for_a_call_ends_it_with_no_batch(
    numbered: Host, small: None, read_texts: list[str]
) -> None:
    numbered.start()
    worker = numbered.worker()
    stop = Waits(numbered.clock, lambda: stop.set())

    with worker._client.priority():
        worker.drain(60, stop)

    assert stop.waits == 3
    assert read_texts == []


def test_a_build_ends_with_the_stretch_and_spends_no_request_of_the_bodies(
    numbered: Host, small: None, read_texts: list[str]
) -> None:
    numbered.start()
    clock = FakeClock(numbered.clock.now, step=1)
    worker = numbered.worker(clock)
    due = worker.due()

    left = worker.drain(2, threading.Event())

    assert left == 0
    assert 2 <= len(read_texts) < numbered.with_text()
    assert worker.due() >= due > 0


def test_bodies_are_read_after_a_build_with_the_requests_earned_in_it(
    numbered: Host, small: None
) -> None:
    numbered.start()
    numbered.kept.put(PAGES[0], "read_anew")
    with db.transaction(numbered.conn):
        body_queue.edited(numbered.conn, PAGES[0], db.stamp(numbered.clock.now))
    clock = FakeClock(numbered.clock.now, step=1)
    # A process just started: its bucket is empty, and a request takes 3 s to earn.
    slow = dataclasses.replace(kept_settings(numbered.db),
                               bodies=BodySettings(enabled=True, rpm=20))
    worker = bodies.Worker(numbered.conn, client_for(numbered.fake), slow, clock)

    worker.drain(60, threading.Event())

    assert numbered.found("read_anew") == {PAGES[0]}


def test_a_build_killed_in_a_batch_goes_on_from_the_batch_before(
    numbered: Host, small: None, read_texts: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    numbered.start()
    real = body.visible

    def visible(markdown: str) -> str:
        if len(read_texts) == 5:  # the second page of the third batch
            raise Killed
        return real(markdown)

    with monkeypatch.context() as patch:
        patch.setattr(body, "visible", visible)
        with pytest.raises(Killed):
            numbered.drain()
    assert numbered.found("mark\\_17") == {PAGES[6]}
    del read_texts[:]

    numbered.start()
    numbered.drain()

    assert len(read_texts) == numbered.with_text() - 4
    assert numbered.rows() == numbered.with_text()
    for n, page in zip(range(11, 18), PAGES, strict=True):
        assert numbered.found(f"mark_{n}") == {page}


def test_a_build_killed_as_the_index_is_changed_leaves_the_one_before(
    numbered: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    numbered.start()
    real = db.set_meta

    def set_meta(conn: Any, key: str, value: str, now: str) -> None:
        if key == "body_index" and json.loads(value)["upto"] is None:
            raise Killed
        real(conn, key, value, now)

    with monkeypatch.context() as patch:
        patch.setattr(db, "set_meta", set_meta)
        with pytest.raises(Killed):
            numbered.drain()
    assert numbered.found("mark\\_11") == {PAGES[0]}
    assert numbered.rebuilding()

    numbered.start()
    numbered.drain()

    assert numbered.found("mark_11") == {PAGES[0]}
    assert numbered.rows() == numbered.with_text()
    assert not numbered.rebuilding()


@pytest.mark.parametrize("before", [True, False], ids=["an index before", "the first"])
def test_what_changes_on_either_side_of_the_build_is_in_it_once(
    numbered: Host, small: None, before: bool
) -> None:
    """The build stands after the pages 11 to 14; 15 to 17 are to come."""
    if not before:
        numbered.conn.execute("DROP TABLE body_search")
    numbered.start()
    for _ in range(2):
        numbered.drain(0)
    if before:
        assert numbered.found("mark\\_11") == {PAGES[0]}

    numbered.rewrite(PAGES[0], "new\\_11")
    numbered.rewrite(PAGES[4], "new\\_15")
    for n in (12, 16):  # their titles
        numbered.db.put("loans", n, Name=f"Saw_{n}")
    numbered.db.gone("loans", [PAGES[2], PAGES[6]])
    if before:  # the index that answers has them at once
        assert numbered.found("new_1") == {PAGES[0], PAGES[4]}
        assert numbered.found("saw_1") == {PAGES[1], PAGES[5]}
    # Of the pages the build has passed; one written past it would be there twice.
    assert numbered.conn.execute("SELECT count(*) FROM body_search_next").fetchone()[0] == 3
    numbered.drain()

    assert numbered.found("new_1") == {PAGES[0], PAGES[4]}
    assert numbered.found("saw_1") == {PAGES[1], PAGES[5]}
    assert numbered.found("mark_1") == {PAGES[1], PAGES[3], PAGES[5]}
    assert numbered.rows() == numbered.with_text()


def test_the_same_text_read_again_is_put_in_the_index_being_built_that_lacks_it(
    numbered: Host, small: None
) -> None:
    """The index that answers has a row of the page: that is no proof of one in the next.
    A round reads no body while there is one to build, so the read is given its end."""
    numbered.start()
    numbered.drain(0)
    assert numbered.rebuilding()
    page = PAGES[0]
    numbered.conn.execute("DELETE FROM body_search_next WHERE rowid = "
                          "(SELECT rowid FROM pages WHERE id = ?)", (page,))
    kept = numbered.conn.execute("SELECT markdown, body_version, lossless FROM bodies "
                                 "WHERE page_id = ?", (page,)).fetchone()
    stamp = db.stamp(numbered.clock.now)

    with db.transaction(numbered.conn):
        numbered.worker()._keep(page, tuple(kept), stamp, stamp, None)
    numbered.drain()

    assert not numbered.rebuilding()
    assert numbered.found("mark_11") == {page}
    assert numbered.rows() == numbered.with_text()


# -- whose the index is ------------------------------------------------------------


@pytest.mark.parametrize("enabled", [True, False], ids=["bodies on", "bodies off"])
def test_a_sync_that_did_not_keep_the_index_in_between_has_it_built_again(
    numbered: Host, enabled: bool, read_texts: list[str]
) -> None:
    numbered.start()
    numbered.drain()
    numbered.clock.advance(60)
    numbered.started_by_another()
    assert numbered.rebuilding()
    read_texts.clear()

    numbered.start(kept_settings(numbered.db, enabled=enabled))
    if not enabled:
        numbered.drain()  # it builds none itself
        assert numbered.rebuilding()
        numbered.start()
    numbered.drain()

    assert len(read_texts) == numbered.with_text()
    assert not numbered.rebuilding()


def test_a_server_newer_than_the_sync_promises_no_build_the_sync_does_not_make(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sync of the version before has its index whole and builds nothing."""
    for page in PAGES:
        host.kept.put(page, "kept text")
    host.start()
    host.drain()
    assert host.ask("kept")["degraded"] == []
    monkeypatch.setattr(body, "TEXT_REV", body.TEXT_REV + 1)

    answer = host.ask("kept")

    assert ids(answer) == set(PAGES)
    assert answer["degraded"] == [REBUILT]
    assert not body_search.building(host.conn)


def test_an_index_built_while_another_sync_started_is_not_taken_for_a_current_one(
    numbered: Host, small: None
) -> None:
    """The other sync writes its rows to the index searched alone: what it wrote of the
    pages the build has passed is not in the one that takes its place."""
    numbered.start()
    numbered.drain(0)
    numbered.clock.advance(60)
    numbered.started_by_another()
    numbered.conn.execute("UPDATE bodies SET markdown = 'later' WHERE page_id = ?", (PAGES[0],))

    numbered.drain()

    assert numbered.tables() == {"body_search"}
    assert numbered.rebuilding()

    numbered.start()
    numbered.drain()

    assert numbered.found("later") == {PAGES[0]}
    assert not numbered.rebuilding()


def test_starts_with_bodies_off_keep_the_index(numbered: Host, read_texts: list[str]) -> None:
    numbered.start()
    numbered.drain()
    read_texts.clear()

    numbered.start(kept_settings(numbered.db, enabled=False))
    numbered.db.put("loans", 12, Name="Saw_12")
    numbered.start()
    numbered.drain()

    assert read_texts == ["mark\\_12\n"]
    assert numbered.found("saw_12") == {PAGES[1]}
    assert not numbered.rebuilding()


@pytest.mark.parametrize("enabled", [True, False], ids=["bodies on", "bodies off"])
@pytest.mark.parametrize("why", ["another sync", "another rule", "no key"])
def test_a_build_that_cannot_go_on_is_dropped_and_begun_anew(
    numbered: Host, small: None, monkeypatch: pytest.MonkeyPatch, why: str, enabled: bool
) -> None:
    numbered.start()
    numbered.drain(0)
    assert numbered.tables() == {"body_search", "body_search_next"}
    numbered.conn.execute("UPDATE bodies SET markdown = 'later' WHERE page_id = ?", (PAGES[0],))
    if why == "another sync":
        numbered.clock.advance(60)
        numbered.started_by_another()
    elif why == "another rule":
        monkeypatch.setattr(body, "TEXT_REV", body.TEXT_REV + 1)
    else:
        numbered.conn.execute("DELETE FROM sync_meta WHERE key = 'body_index'")

    if not enabled:
        numbered.start(kept_settings(numbered.db, enabled=False))
        assert numbered.tables() == {"body_search"}
    numbered.start()
    numbered.drain()

    assert numbered.found("later") == {PAGES[0]}
    assert numbered.rows() == numbered.with_text()
    assert numbered.tables() == {"body_search"}


def test_a_start_that_fails_leaves_the_index_as_it_was(
    numbered: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The process of the index is written with the process that starts, or not at all."""
    numbered.start()
    numbered.drain()

    def record_process_start(conn: Any, at: str) -> None:
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(write, "record_process_start", record_process_start)
        with pytest.raises(Killed):
            numbered.start()

    assert not numbered.rebuilding()


# -- a new database ----------------------------------------------------------------


def test_a_new_database_has_a_whole_index_from_its_start(host: Host) -> None:
    host.start()

    assert host.tables() == {"body_search"}
    assert not host.rebuilding()
    assert host.found("anything") == set()


def test_with_bodies_kept_and_no_index_a_search_is_refused_until_it_is_whole(
    numbered: Host, small: None
) -> None:
    numbered.conn.execute("DROP TABLE body_search")
    numbered.start()
    numbered.drain(0)

    with pytest.raises(BadCondition, match="index of page bodies is not built"):
        numbered.ask("mark_11")

    numbered.drain()
    assert numbered.found("mark_11") == {PAGES[0]}


def test_an_index_taken_away_is_built_again_at_the_next_start(numbered: Host) -> None:
    """What renumbers the rows of `pages` drops the index with them."""
    numbered.start()
    numbered.drain()
    numbered.conn.execute("DROP TABLE body_search")

    numbered.start()
    numbered.drain()

    assert numbered.found("mark_11") == {PAGES[0]}


def test_a_build_goes_on_after_a_start_an_hour_later(
    numbered: Host, small: None, read_texts: list[str]
) -> None:
    numbered.start()
    numbered.drain(0)
    numbered.clock.advance(timedelta(hours=1).total_seconds())

    numbered.start()
    numbered.drain()

    assert len(read_texts) == numbered.with_text()
    assert numbered.rows() == numbered.with_text()
