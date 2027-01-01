"""Bodies kept by the sync: a page the sync reads with a new `last_edited_time`
is queued, and the queue is worked between ticks within `[bodies] rpm`; the row
in `bodies` is what a live `read_body` of the same tree answers.

Notion is the fake on 127.0.0.1 and the database a fresh file per test. Every id
and text is invented.
"""

from __future__ import annotations

import inspect
import itertools
import json
import socket
import sqlite3
import threading
import urllib.error
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from db_fixtures import host_settings, page_id, upsert_one
from fake_notion import FakeNotion, database_of
from support import NOTION_VERSION, FakeClock, aged, client_for
from test_body import block

from trove import body, body_held, body_search, db
from trove.notion import REQUEST_S, NotionClient, NotionUnavailable
from trove.settings import BodySettings, Settings, Source, SyncSettings
from trove.sync import bodies, body_queue, body_read, write
from trove.sync.body_read import Reader
from trove.sync.runner import Runner
from trove.sync.write_journal import Failed
from trove.write_base import Refused

DS_A = "00000000-0000-4000-8000-0000000000d1"
DS_B = "00000000-0000-4000-8000-0000000000d2"
OLD_EDIT = "2026-10-16T10:00:00.000Z"
T0 = datetime(2026, 10, 17, 7, 0, tzinfo=UTC)

LOANS = Source(name="loans", data_source_id=DS_A)
NOTICES = Source(name="notices", data_source_id=DS_B)


def loan(n: int, edited: str = OLD_EDIT) -> dict:
    return {
        "id": page_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": edited,
        "properties": {"Fee": {"id": "pts", "type": "number", "number": n}},
    }



def settings_for(*sources: Source, enabled: bool = True, rpm: float = 600) -> Settings:
    chosen = sources or (LOANS,)
    left_out = tuple(s.data_source_id for s in (LOANS, NOTICES)
                     if s.data_source_id not in {c.data_source_id for c in chosen})
    return host_settings(
        *chosen,
        sync=SyncSettings(exclude=left_out),
        interval=15,
        bodies=BodySettings(enabled=enabled, rpm=rpm),
    )


@pytest.fixture
def fake():
    with FakeNotion() as fake:
        fake.add_source(DS_A, {"title": [], "properties": {}})
        fake.add_source(DS_B, {"title": [], "properties": {}})
        yield fake


def put_body(fake: FakeNotion, parent: str, blocks: list[dict]) -> None:
    """The blocks under `parent` in the fake, each one's children under it."""
    fake.put_children(parent, [{k: v for k, v in b.items() if k != "children"} for b in blocks])
    for b in blocks:
        if b.get("children"):
            put_body(fake, b["id"], b["children"])


def runner_for(conn, fake, clock: FakeClock, settings: Settings) -> Runner:
    """A started runner, an interval after its process began: the bucket of its
    bodies holds what that interval earned."""
    runner = Runner(conn, client_for(fake, clock=clock.seconds), settings, clock=clock, sleep=clock.sleep)
    clock.advance(settings.host.incremental_interval_s)
    runner.start()
    return runner


def run_once(runner: Runner, clock: FakeClock) -> None:
    """One tick and the pause after it: the loop ends at its first sleep."""
    clock.stop = threading.Event()
    runner.run(clock.stop)


def rounds(most: int = 100) -> Iterator[int]:
    """For a loop that ends once something came: a test it never comes to fails, not hangs."""
    yield from range(most)
    pytest.fail(f"not come to in {most} rounds")


def stored(conn: sqlite3.Connection, n: int) -> Any:
    row = conn.execute("SELECT * FROM bodies WHERE page_id = ?", (page_id(n),)).fetchone()
    return dict(row) if row is not None else None


def queued(conn: sqlite3.Connection) -> dict[str, dict]:
    return {r["page_id"]: dict(r) for r in conn.execute("SELECT * FROM body_queue")}


def body_gets(fake: FakeNotion, mark: int = 0) -> list[str]:
    paths = [path.split("?")[0] for method, path, *_ in fake.requests[mark:] if method == "GET"]
    return [path for path in paths if path.endswith("/children")]


def live(conn, fake, n: int) -> dict:
    return body_read.read_body(conn, client_for(fake), page_id(n))


def test_a_page_the_sync_reads_gets_the_body_a_live_read_body_answers(conn, fake) -> None:
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [
        block("heading_1", "Plan", is_toggleable=False),
        block("bulleted_list_item", "a", children=[block("to_do", "deep", checked=True)]),
        block("paragraph", "end"),
    ])
    clock = FakeClock(T0, stop_after=1)
    fake.date = lambda: T0 + timedelta(seconds=30)  # Notion's clock

    run_once(runner_for(conn, fake, clock, settings_for()), clock)

    row = stored(conn, 1)
    answer = live(conn, fake, 1)
    assert (row["markdown"], row["body_version"], bool(row["lossless"])) == (
        answer["markdown"], answer["body_version"], answer["lossless"])
    assert "- [x] deep" in row["markdown"]
    # When Notion read it: the Date of its first answer less 2 s at least.
    assert (row["page_edited_at"], row["synced_at"]) == (
        OLD_EDIT, db.stamp(T0 + timedelta(seconds=28)))
    assert row["render_rev"] == body.RENDER_REV
    assert (row["too_large"], row["error"]) == (None, None)
    assert queued(conn) == {}


def test_an_edited_page_has_its_body_read_again_and_an_unedited_one_not(conn, fake) -> None:
    for n in (1, 2):
        fake.put_page(DS_A, loan(n))
        put_body(fake, page_id(n), [block("paragraph", f"first {n}")])
    clock = FakeClock(T0, stop_after=1)
    runner = runner_for(conn, fake, clock, settings_for())
    run_once(runner, clock)

    edited = db.stamp(clock.now)
    put_body(fake, page_id(1), [block("paragraph", "second")])
    fake.put_page(DS_A, loan(1, edited=edited))
    mark = len(fake.requests)
    run_once(runner, clock)

    assert stored(conn, 1)["markdown"] == "second\n"
    assert stored(conn, 1)["page_edited_at"] == edited
    assert stored(conn, 2)["markdown"] == "first 2\n"
    assert body_gets(fake, mark) == [f"/v1/blocks/{page_id(1)}/children"]


def test_with_bodies_off_no_body_is_read_or_queued(conn, fake) -> None:
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [block("paragraph", "text")])
    clock = FakeClock(T0, stop_after=1)

    run_once(runner_for(conn, fake, clock, settings_for(enabled=False)), clock)

    assert conn.execute("SELECT count(*) FROM pages WHERE id = ?", (page_id(1),)).fetchone()[0]
    assert body_gets(fake) == []
    assert queued(conn) == {} and stored(conn, 1) is None


def test_the_index_of_bodies_is_built_at_the_start_with_bodies_on_only(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)

    runner_for(conn, fake, clock, settings_for(enabled=False))
    assert not body_search.exists(conn)

    runner_for(conn, fake, clock, settings_for())
    assert body_search.exists(conn)


def test_a_collection_left_out_of_bodies_has_none_read(conn, fake) -> None:
    fake.put_page(DS_A, loan(1))
    fake.put_page(DS_B, loan(2))
    clock = FakeClock(T0, stop_after=1)

    settings = settings_for(LOANS, replace(NOTICES, bodies=False))
    run_once(runner_for(conn, fake, clock, settings), clock)

    assert stored(conn, 1) is not None
    assert stored(conn, 2) is None and page_id(2) not in queued(conn)
    assert f"/v1/blocks/{page_id(2)}/children" not in body_gets(fake)


def moved(conn, fake, clock: FakeClock, source: Source, target: Source) -> tuple[Runner, int]:
    """Page 1 with its body, synced in `source` and then moved in Notion to `target`,
    its edit time as it was, as a move leaves it; the runner, and the number of
    requests before the move. A pass lists `target` first: the row moves over, not found
    gone from `source` before."""
    fake.put_page(source.data_source_id, loan(1))
    put_body(fake, page_id(1), [block("paragraph", "kept text")])
    runner = runner_for(conn, fake, clock, settings_for(target, source))
    run_rounds(runner, clock, 3)
    assert (stored(conn, 1) is not None) is source.bodies
    mark = len(fake.requests)
    fake.put_page(target.data_source_id, loan(1))
    return runner, mark


def in_collection(conn: sqlite3.Connection) -> str:
    return conn.execute("SELECT d.collection FROM pages p JOIN data_sources d "
                        "ON d.id = p.data_source_id").fetchone()[0]


def test_a_page_moved_to_a_collection_that_keeps_bodies_is_queued_with_the_move(
    conn, fake
) -> None:
    clock = FakeClock(T0)
    quiet = replace(NOTICES, bodies=False)
    runner, _mark = moved(conn, fake, clock, quiet, LOANS)

    clock.advance(3600)
    runner._stop = threading.Event()  # the one of the rounds before is set
    assert runner.tick() == "full"  # the move leaves the edit time: no other lists it

    assert in_collection(conn) == "loans"
    assert {k: v["reason"] for k, v in queued(conn).items()} == {page_id(1): "first"}
    run_rounds(runner, clock, 1)
    assert stored(conn, 1)["markdown"] == "kept text\n"
    assert queued(conn) == {}


def test_a_page_moved_between_collections_that_keep_bodies_is_not_read_again(
    conn, fake
) -> None:
    clock = FakeClock(T0)
    runner, mark = moved(conn, fake, clock, NOTICES, LOANS)
    clock.advance(3600)

    run_rounds(runner, clock, 3)

    assert in_collection(conn) == "loans"
    assert stored(conn, 1)["markdown"] == "kept text\n"
    assert body_gets(fake, mark) == []


def test_a_page_moved_to_a_collection_that_keeps_no_bodies_loses_its_own(conn, fake) -> None:
    """As at the start of a sync whose collection keeps none: no body, no queuing and
    no row of the index is left, though the process is not started again."""
    clock = FakeClock(T0)
    quiet = replace(LOANS, bodies=False)
    runner, mark = moved(conn, fake, clock, NOTICES, quiet)
    with conn:
        body_queue.edited(conn, page_id(1), db.stamp(clock.now))
    clock.advance(3600)

    run_rounds(runner, clock, 3)

    assert in_collection(conn) == "loans"
    assert stored(conn, 1) is None and queued(conn) == {}
    assert conn.execute(f"SELECT count(*) FROM {body_search.TABLE}").fetchone()[0] == 0
    assert body_gets(fake, mark) == []


def test_a_live_page_with_neither_a_body_nor_a_queuing_is_found_by_the_next_full_pass(
    conn, fake
) -> None:
    """However it came to be so, an older version's move included, with no start
    between; a round of bodies looks for none, for that reads every page."""
    clock = FakeClock(T0)
    fake.put_page(DS_A, loan(1))
    fake.put_page(DS_B, loan(2))
    put_body(fake, page_id(1), [block("paragraph", "kept text")])
    runner = runner_for(conn, fake, clock, settings_for(LOANS, replace(NOTICES, bodies=False)))
    run_rounds(runner, clock, 2)
    with conn:
        body_queue.forget(conn, [page_id(1)])

    run_rounds(runner, clock, 1)
    assert stored(conn, 1) is None and queued(conn) == {}
    clock.advance(3600)
    fake.fail(rf"/data_sources/{DS_A}/query", 503, times=3)  # one that fails finds none
    run_rounds(runner, clock, 1)
    assert stored(conn, 1) is None and queued(conn) == {}
    clock.advance(3600)
    run_rounds(runner, clock, 1)

    assert stored(conn, 1)["markdown"] == "kept text\n"
    assert stored(conn, 2) is None and queued(conn) == {}


def test_the_first_body_of_a_moved_page_is_queued_without_reading_the_others(
    conn, fake
) -> None:
    """It goes with each move, in the writer's transaction: the plan of its query looks
    up the page by its id, not all of its collection."""
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1, 2, 3)
    asked: list[str] = []
    conn.set_trace_callback(asked.append)
    with db.transaction(conn):
        conn.execute("DELETE FROM body_queue")
        assert body_queue.first(conn, [DS_A], db.stamp(T0), page_id=page_id(2)) == 1
    conn.set_trace_callback(None)

    assert list(queued(conn)) == [page_id(2)]
    query = next(sql for sql in asked if sql.startswith("INSERT OR IGNORE INTO body_queue"))
    plan = [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {query}")]
    assert plan[0].startswith("SEARCH p ") and plan[0].endswith("(id=?)"), plan


def first_done(conn: sqlite3.Connection, collection: str) -> str | None:
    row = conn.execute("SELECT bodies_first_done_at FROM sync_state WHERE collection = ?",
                       (collection,)).fetchone()
    return row[0] if row else None


def test_a_fresh_install_says_the_first_read_done_only_once_its_bodies_are_read(
    conn, fake
) -> None:
    """At the first start the database has no page yet: nothing is queued `first`, and
    the pages the first full pass writes are queued as edited. The first read of the
    bodies is done when they are read, not at that start."""
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [block("paragraph", "kept")])
    clock = FakeClock(T0, stop_after=1)

    runner = runner_for(conn, fake, clock, settings_for(LOANS))
    assert first_done(conn, "loans") is None
    assert runner.tick() == "full"
    assert page_id(1) in queued(conn)
    assert first_done(conn, "loans") is None

    run_once(runner, clock)
    assert stored(conn, 1)["markdown"] == "kept\n"
    assert first_done(conn, "loans") is not None


def test_pages_stored_before_bodies_were_on_are_queued_first_at_the_start(conn, fake) -> None:
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [block("paragraph", "kept")])
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for(enabled=False)), clock)

    runner = runner_for(conn, fake, clock, settings_for())

    assert {k: v["reason"] for k, v in queued(conn).items()} == {page_id(1): "first"}
    # A second start queues nothing twice.
    runner_for(conn, fake, clock, settings_for())
    assert len(queued(conn)) == 1
    run_once(runner, clock)
    assert stored(conn, 1)["markdown"] == "kept\n"
    assert queued(conn) == {}


def test_the_queue_spends_no_more_than_rpm_and_reads_the_freshest_first(conn, fake) -> None:
    # Each body of one line is one request; a pause of 15 s at 60 a minute allows 15.
    for n in range(1, 21):
        fake.put_page(DS_A, loan(n, edited=f"2026-10-16T10:{n:02d}:00.000Z"))
        put_body(fake, page_id(n), [block("paragraph", f"line {n}")])
    clock = FakeClock(T0, stop_after=1)

    run_once(runner_for(conn, fake, clock, settings_for(rpm=60)), clock)

    read = {r["page_id"] for r in conn.execute("SELECT page_id FROM bodies")}
    assert read == {page_id(n) for n in range(6, 21)}
    assert len(body_gets(fake)) == 15
    assert set(queued(conn)) == {page_id(n) for n in range(1, 6)}
    assert sum(clock.sleeps) == 15


def test_a_read_that_fails_part_way_keeps_the_old_body_and_is_tried_again(
    conn, fake
) -> None:
    toggle = block("toggle", "open", children=[block("paragraph", "inside")])
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [toggle])
    clock = FakeClock(T0, stop_after=1)
    runner = runner_for(conn, fake, clock, settings_for())
    run_once(runner, clock)
    before = stored(conn, 1)

    edited = db.stamp(clock.now)
    changed = block("toggle", "open", children=[block("paragraph", "changed")])
    put_body(fake, page_id(1), [changed])
    fake.put_page(DS_A, loan(1, edited=edited))
    fake.fail(rf"/v1/blocks/{changed['id']}/children", 404, times=1)
    run_once(runner, clock)

    assert stored(conn, 1)["markdown"] == before["markdown"]
    assert stored(conn, 1)["page_edited_at"] == OLD_EDIT
    assert "404" in stored(conn, 1)["error"]
    entry = queued(conn)[page_id(1)]
    assert (entry["reason"], entry["attempts"]) == ("edited", 1)
    assert "404" in entry["last_error"]
    assert entry["not_before"] > db.stamp(clock.now - timedelta(seconds=15))

    clock.advance(120)
    run_once(runner, clock)

    after = stored(conn, 1)
    assert after["markdown"] == live(conn, fake, 1)["markdown"]
    assert (after["page_edited_at"], after["error"]) == (edited, None)
    assert queued(conn) == {}


@pytest.mark.parametrize(("tries", "ahead", "within"), [(1, 1, 3), (4, 1, 17), (11, 24, 1)])
def test_a_body_that_failed_while_the_clock_was_ahead_does_not_wait_for_that_time(
    conn, fake, tries: int, ahead: int, within: int
) -> None:
    """The clock is so many hours ahead while the reads fail, then set right."""
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [block("paragraph", "text")])
    # Twice a read: a page out of the trash has its body asked for once more.
    fake.fail(rf"/v1/blocks/{page_id(1)}/children", 404, times=2 * tries)
    clock = FakeClock(T0 + timedelta(hours=ahead), stop_after=1)
    runner = runner_for(conn, fake, clock, settings_for())
    for _ in rounds():
        failed = queued(conn).get(page_id(1), {})
        if failed.get("attempts") == tries:
            break
        if failed.get("not_before"):
            clock.now = max(clock.now, datetime.fromisoformat(failed["not_before"]))
        run_once(runner, clock)

    clock.now -= timedelta(hours=ahead)
    clock.advance(60 * within)
    run_once(runner, clock)

    assert stored(conn, 1)["markdown"] == "text\n"


def test_a_failed_body_waits_its_time_out(conn, fake) -> None:
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [block("paragraph", "text")])
    fake.fail(rf"/v1/blocks/{page_id(1)}/children", 404, times=4)  # two reads, twice each
    clock = FakeClock(T0, stop_after=1)
    runner = runner_for(conn, fake, clock, settings_for())
    for _ in rounds():
        if queued(conn).get(page_id(1), {}).get("attempts") == 2:
            break
        run_once(runner, clock)
    due = datetime.fromisoformat(queued(conn)[page_id(1)]["not_before"])

    for _ in rounds():
        if clock.now >= due:
            break
        assert stored(conn, 1) is None
        run_once(runner, clock)
    run_once(runner, clock)

    assert stored(conn, 1)["markdown"] == "text\n"


def test_a_body_that_failed_many_times_is_not_read_before_its_time(conn, fake) -> None:
    """Twice as long after each failure, six hours at most: the wait is not taken for one a
    clock since set back made too long."""
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [block("paragraph", "text")])
    fake.fail(rf"/v1/blocks/{page_id(1)}/children", 404, times=10**6)
    clock = FakeClock(T0, stop_after=1)
    runner = runner_for(conn, fake, clock, settings_for())

    waits: list[int] = []
    for _ in rounds():
        if len(waits) == 12:
            break
        run_once(runner, clock)
        row = queued(conn).get(page_id(1), {})
        if row.get("attempts") != len(waits) + 1:
            continue
        due = datetime.fromisoformat(row["not_before"])
        waits.append(round((due - clock.now).total_seconds() / 60))
        if waits[-1] > 10:
            clock.advance(300)
            run_once(runner, clock)
            assert queued(conn)[page_id(1)]["attempts"] == len(waits)
        clock.now = max(clock.now, due)

    assert waits[-6:] == [64, 128, 256, 360, 360, 360]


def test_a_body_too_large_to_read_is_kept_as_a_row_without_text(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(body_read, "TREE_BLOCKS_MAX", 1000)
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [block("paragraph", f"line {i}") for i in range(1001)])
    clock = FakeClock(T0, stop_after=1)

    run_once(runner_for(conn, fake, clock, settings_for()), clock)

    row = stored(conn, 1)
    assert (row["markdown"], row["body_version"], row["lossless"]) == (None, None, None)
    assert json.loads(row["too_large"]) == {"blocks": 1001, "gets": 11,
                                            "blocks_max": 1000, "gets_max": 2000}
    assert queued(conn) == {}


def _too_large_at(conn, fake, monkeypatch: pytest.MonkeyPatch, clock: FakeClock) -> None:
    """Page 1, its body of 1001 blocks kept too large under a bound of 1000."""
    monkeypatch.setattr(body_read, "TREE_BLOCKS_MAX", 1000)
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [block("paragraph", f"line {i}") for i in range(1001)])
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    assert stored(conn, 1)["markdown"] is None


def test_a_body_too_large_under_other_bounds_is_read_anew_at_start(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _too_large_at(conn, fake, monkeypatch, clock)
    monkeypatch.setattr(body_read, "TREE_BLOCKS_MAX", 2000)

    run_once(runner_for(conn, fake, clock, settings_for()), clock)

    row = stored(conn, 1)
    assert row["too_large"] is None and row["markdown"].count("line ") == 1001
    assert queued(conn) == {}


def test_a_body_too_large_under_the_same_bounds_is_not_read_again(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _too_large_at(conn, fake, monkeypatch, clock)
    mark = len(fake.requests)

    runner = runner_for(conn, fake, clock, settings_for())
    assert queued(conn) == {}
    run_once(runner, clock)

    assert body_gets(fake, mark) == []


def test_a_body_too_large_kept_with_no_bounds_said_is_queued_anew(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row kept before the bounds were written down with it was kept under others."""
    clock = FakeClock(T0, stop_after=1)
    _too_large_at(conn, fake, monkeypatch, clock)
    conn.execute("UPDATE bodies SET too_large = ? WHERE page_id = ?",
                 (json.dumps({"blocks": 1001, "gets": 11}), page_id(1)))

    runner_for(conn, fake, clock, settings_for())
    runner_for(conn, fake, clock, settings_for())  # a start again queues it once

    assert list(queued(conn)) == [page_id(1)]


def test_a_body_the_sync_cannot_render_is_kept_queued_and_the_rest_are_read(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in (1, 2):
        fake.put_page(DS_A, loan(n, edited=f"2026-10-16T10:0{n}:00.000Z"))
        put_body(fake, page_id(n), [block("paragraph", f"text {n}")])
    real = body.render

    def render(tree: list[dict]):
        if tree and tree[0]["paragraph"]["rich_text"][0]["plain_text"] == "text 2":
            raise KeyError("an answer of a shape we do not expect")
        return real(tree)

    monkeypatch.setattr(body, "render", render)
    clock = FakeClock(T0, stop_after=1)

    run_once(runner_for(conn, fake, clock, settings_for()), clock)

    assert stored(conn, 1)["markdown"] == "text 1\n"
    assert stored(conn, 2) is None
    entry = queued(conn)[page_id(2)]
    assert entry["attempts"] == 1 and "KeyError" in entry["last_error"]


def test_a_body_refused_for_another_cause_than_its_length_is_tried_again(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kept as too large, it would not be read before its next edit."""
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    put_body(fake, page_id(1), [block("paragraph", "text 1")])
    worker = worker_for(conn, fake, clock)

    def refuses(_tree: list[dict]) -> body.Body:
        raise Refused("invalid_value", "a block that is none")

    with monkeypatch.context() as patch:
        patch.setattr(body, "render", refuses)
        after(worker, clock, 15)

    assert stored(conn, 1) is None
    entry = queued(conn)[page_id(1)]
    assert entry["attempts"] == 1 and "a block that is none" in entry["last_error"]
    after(worker, clock, 3600)
    assert stored(conn, 1)["markdown"] == "text 1\n"


def test_a_page_outside_databases_has_its_body_kept_too(conn, fake) -> None:
    loose = page_id(501)
    fake.put_loose_page({"id": loose, "last_edited_time": OLD_EDIT,
                         "properties": {"title": {"id": "title", "type": "title", "title": []}}})
    put_body(fake, loose, [block("paragraph", "outside")])
    clock = FakeClock(T0, stop_after=1)

    run_once(runner_for(conn, fake, clock, settings_for()), clock)

    assert stored(conn, 501)["markdown"] == "outside\n"


# A page outside databases and the page under it: Notion gives the body of the one
# under as empty while the one above is in the trash, and serves the one under in
# the trash too (the fake does, `FakeNotion._above_in_trash`).
TOP, CHILD = 601, 602


def loose_page(n: int, edited: str = OLD_EDIT) -> dict:
    return {"id": page_id(n), "last_edited_time": edited,
            "properties": {"title": {"id": "title", "type": "title", "title": []}}}


def put_family(fake: FakeNotion) -> None:
    fake.put_loose_page(loose_page(TOP))  # under a page not shared: Notion refuses it by id
    fake.put_loose_page(loose_page(CHILD), {"type": "page_id", "page_id": page_id(TOP)})
    put_body(fake, page_id(CHILD), [block("paragraph", "kept text")])


def restore_top(fake: FakeNotion, clock: FakeClock) -> None:
    fake.restore(page_id(TOP))
    fake.put_loose_page(loose_page(TOP, db.stamp(clock.now)))  # restoring edits it


def test_an_empty_body_under_a_page_in_the_trash_keeps_the_body_before(conn, fake) -> None:
    put_family(fake)
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    assert stored(conn, CHILD)["markdown"] == "kept text\n"
    fake.trash(page_id(TOP))

    clock.advance(bodies.SWEEP_S + 60)  # read again by the sweep of bodies
    worker_for(conn, fake, clock).drain(60, threading.Event())

    assert stored(conn, CHILD)["markdown"] == "kept text\n"
    held = body_held.held(page_id(TOP))
    assert "trash" in held and stored(conn, CHILD)["error"] == held
    # Still queued: read_body answers the copy as stale.
    assert queued(conn)[page_id(CHILD)]["last_error"] == held


@pytest.mark.parametrize("above", ["database_id", "data_source_id"])
def test_a_body_held_for_a_database_in_the_trash_is_tried_once_a_row_of_it_is_live(
    conn, fake, above: str
) -> None:
    """Notion serves the rows of a database in the trash in the trash too: a body read
    empty there is held for the database, and tried again at once when any row of it is
    written live, not once the wait of a failed read is over."""
    fake.put_page(DS_A, loan(1))
    fake.put_page(DS_A, loan(2))
    put_body(fake, page_id(1), [block("paragraph", "kept text")])
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    assert stored(conn, 1)["markdown"] == "kept text\n"

    db_id = database_of(DS_A)
    parent = {"type": above, "database_id": db_id,
              **({"data_source_id": DS_A} if above == "data_source_id" else {})}
    fake.database(db_id)["in_trash"] = True
    fake.set_parent(page_id(1), parent)
    fake.trash(page_id(1))
    put_body(fake, page_id(1), [])
    clock.advance(bodies.SWEEP_S + 60)
    worker_for(conn, fake, clock).drain(60, threading.Event())

    held = queued(conn)[page_id(1)]
    assert held["last_error"] == body_held.held(body_held.database(db_id))
    assert held["not_before"] is not None and held["attempts"] == 1
    assert stored(conn, 1)["markdown"] == "kept text\n"

    back = {**fake.page(page_id(2)), "parent": parent,
            "last_edited_time": db.stamp(clock.now)}
    upsert_one(conn, LOANS, back, {}, "v2", None, db.stamp(clock.now))

    held = queued(conn)[page_id(1)]
    assert (held["not_before"], held["attempts"]) == (None, 0)


def test_a_body_kept_too_large_read_empty_under_a_page_in_the_trash_is_held(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy kept too large has no text, and is no empty body either: one read
    empty over it under a page in the trash is held, the copy as it was."""
    monkeypatch.setattr(body_read, "TREE_BLOCKS_MAX", 1000)
    put_family(fake)
    put_body(fake, page_id(CHILD), [block("paragraph", f"line {i}") for i in range(1001)])
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    too_large = stored(conn, CHILD)["too_large"]
    assert stored(conn, CHILD)["markdown"] is None and too_large is not None
    fake.trash(page_id(TOP))

    clock.advance(bodies.SWEEP_S + 60)  # read again by the sweep of bodies
    worker_for(conn, fake, clock).drain(60, threading.Event())

    assert queued(conn)[page_id(CHILD)]["last_error"] == body_held.held(page_id(TOP))
    assert (stored(conn, CHILD)["markdown"], stored(conn, CHILD)["too_large"]) == (None,
                                                                                too_large)


def test_a_new_page_under_a_page_in_the_trash_has_no_empty_copy_then_its_body(
    conn, fake
) -> None:
    """A body read empty with no copy before is held too while a page above is in
    the trash: Notion gives it empty there, and it is no body. Once that page is
    back, the body is read."""
    put_family(fake)
    fake.trash(page_id(TOP))
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)

    assert stored(conn, CHILD) is None
    assert queued(conn)[page_id(CHILD)]["last_error"] == body_held.held(page_id(TOP))

    restore_top(fake, clock)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)

    assert stored(conn, CHILD)["markdown"] == "kept text\n"
    assert page_id(CHILD) not in queued(conn)


def test_text_added_to_an_empty_page_then_its_parent_trashed_holds_the_empty_copy(
    conn, fake
) -> None:
    """A page kept with an empty body gets text, and the page above goes to the
    trash before the body is read again: Notion gives the body empty there, and
    the empty copy is no current body. The page is held, and read once that
    page is back."""
    put_family(fake)
    put_body(fake, page_id(CHILD), [])
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    assert stored(conn, CHILD)["markdown"] == ""

    clock.advance(600)  # edited past the minute of the read: no `same_minute`
    fake.put_loose_page(loose_page(CHILD, db.stamp(clock.now - timedelta(seconds=120))),
                        {"type": "page_id", "page_id": page_id(TOP)})
    put_body(fake, page_id(CHILD), [block("paragraph", "added text")])
    fake.trash(page_id(TOP))
    mark = len(fake.requests)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)

    assert body_gets(fake, mark)  # read again: the edit queued it
    assert queued(conn)[page_id(CHILD)]["last_error"] == body_held.held(page_id(TOP))
    assert stored(conn, CHILD)["page_edited_at"] == OLD_EDIT  # the copy before, as it was

    restore_top(fake, clock)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)

    assert stored(conn, CHILD)["markdown"] == "added text\n"
    assert page_id(CHILD) not in queued(conn)


def test_a_body_held_for_a_page_in_the_trash_is_read_once_that_page_is_back(
    conn, fake
) -> None:
    put_family(fake)
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    fake.trash(page_id(TOP))
    clock.advance(bodies.SWEEP_S + 60)
    worker_for(conn, fake, clock).drain(60, threading.Event())

    restore_top(fake, clock)
    put_body(fake, page_id(CHILD), [block("paragraph", "text after")])
    run_once(runner_for(conn, fake, clock, settings_for()), clock)

    assert stored(conn, CHILD)["markdown"] == "text after\n"
    assert stored(conn, CHILD)["error"] is None
    assert page_id(CHILD) not in queued(conn)


def test_a_body_held_under_the_words_of_an_earlier_version_is_read_once_the_page_is_back(
    conn, fake
) -> None:
    """A queue row an earlier version held says it in its own words: the page
    back from the trash releases it as well."""
    put_family(fake)
    fake.trash(page_id(TOP))
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    with db.transaction(conn):
        conn.execute("UPDATE body_queue SET last_error = ?, not_before = ? WHERE page_id = ?",
                     (f"{body_held.trashed(page_id(TOP))}, and the body before is kept",
                      db.stamp(clock.now + timedelta(days=1)), page_id(CHILD)))

    restore_top(fake, clock)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)

    assert stored(conn, CHILD)["markdown"] == "kept text\n"
    assert page_id(CHILD) not in queued(conn)


def test_the_bodies_under_a_page_back_from_the_trash_are_read_once_search_lists_them(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep marked the page under one in the trash gone with it, its body
    dropped; the page above met back has a pass sweep once search lists what came
    back with it (`write.SEARCH_LAG_S`), and that brings it back too."""
    put_family(fake)
    clock = FakeClock(T0, stop_after=1)
    host_clock_is(monkeypatch, clock)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    fake.trash(page_id(TOP))
    clock.advance(db.SWEEP_S + 1000)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    assert stored(conn, CHILD) is None

    clock.advance(SyncSettings().full_interval_s)  # a sweep for a note waits that long
    restore_top(fake, clock)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    assert stored(conn, CHILD) is None
    clock.advance(write.SEARCH_LAG_S)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)

    assert stored(conn, CHILD)["markdown"] == "kept text\n"


def test_the_bodies_under_a_row_back_from_the_trash_are_read_once_search_lists_them(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page under a row went with it at a sweep; the pass of the collection
    that meets the row back has a pass of the pages bring it back too, once search
    lists it (`write.SEARCH_LAG_S`)."""
    fake.put_page(DS_A, loan(1))
    fake.put_loose_page(loose_page(CHILD), {"type": "page_id", "page_id": page_id(1)})
    put_body(fake, page_id(CHILD), [block("paragraph", "kept text")])
    clock = FakeClock(T0, stop_after=1)
    host_clock_is(monkeypatch, clock)
    runner = runner_for(conn, fake, clock, settings_for())
    run_once(runner, clock)
    assert stored(conn, CHILD)["markdown"] == "kept text\n"
    fake.trash(page_id(1))
    for _ in range(2):  # the row goes at one sweep, the page under it at the next
        clock.advance(db.SWEEP_S + 1000)
        run_once(runner, clock)
    assert stored(conn, CHILD) is None

    clock.advance(SyncSettings().full_interval_s)  # a sweep for a note waits that long
    fake.restore(page_id(1))
    fake.put_page(DS_A, loan(1, db.stamp(clock.now)))  # restoring edits it
    for _ in range(2):  # the pages may come before the collection in a tick
        run_once(runner, clock)
    assert stored(conn, CHILD) is None
    clock.advance(write.SEARCH_LAG_S)
    run_once(runner, clock)

    assert stored(conn, CHILD)["markdown"] == "kept text\n"


def _gone(conn: sqlite3.Connection, n: int) -> bool:
    row = conn.execute("SELECT gone_at FROM pages WHERE id = ?", (page_id(n),)).fetchone()
    return row is not None and row[0] is not None


def host_clock_is(monkeypatch: pytest.MonkeyPatch, clock: FakeClock) -> None:
    """A sweep note counts from when its answer came: the host's clock, the test's."""
    monkeypatch.setattr(db, "utc_now", lambda: db.stamp(clock.now))


def _row_with_a_page_under_it(fake: FakeNotion, conn, clock: FakeClock) -> Runner:
    fake.put_page(DS_A, loan(1))
    fake.put_loose_page(loose_page(CHILD), {"type": "page_id", "page_id": page_id(1)})
    put_body(fake, page_id(CHILD), [block("paragraph", "kept text")])
    runner = runner_for(conn, fake, clock, settings_for())
    run_once(runner, clock)
    assert stored(conn, CHILD)["markdown"] == "kept text\n"
    return runner


def test_the_page_under_a_row_goes_once_search_lists_it_not_a_day_after(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The full pass of the collection marks the row in the trash gone; a pass of the
    pages once search lists what went with it (`write.SEARCH_LAG_S`) marks the page
    under it gone too, its body dropped, as a sweep would, not at the next daily
    sweep. Back from the trash, the row brings it back, its body read again."""
    clock = FakeClock(T0, stop_after=1)
    host_clock_is(monkeypatch, clock)
    runner = _row_with_a_page_under_it(fake, conn, clock)
    fake.trash(page_id(1))
    clock.advance(SyncSettings().full_interval_s + 60)  # a full pass, no daily sweep
    for _ in range(2):  # the pages may come before the collection in a tick
        run_once(runner, clock)
    assert _gone(conn, 1)
    clock.advance(write.SEARCH_LAG_S)
    run_once(runner, clock)
    assert _gone(conn, CHILD)
    assert stored(conn, CHILD) is None

    clock.advance(SyncSettings().full_interval_s)  # a sweep for a note waits that long
    fake.restore(page_id(1))
    fake.put_page(DS_A, loan(1, db.stamp(clock.now)))  # restoring edits it
    for _ in range(2):
        run_once(runner, clock)
    clock.advance(write.SEARCH_LAG_S)
    run_once(runner, clock)
    assert not _gone(conn, CHILD)
    assert stored(conn, CHILD)["markdown"] == "kept text\n"


def test_the_page_under_a_row_notion_answers_404_for_stays(conn, fake) -> None:
    """A row gone by a 404 (unshared, not in the trash): the page under it stays,
    its body with it."""
    clock = FakeClock(T0, stop_after=1)
    runner = _row_with_a_page_under_it(fake, conn, clock)
    fake.hide(page_id(1))
    fake.fail(rf"^/v1/pages/{page_id(1)}$", 404, times=100, code="object_not_found")
    clock.advance(SyncSettings().full_interval_s + 60)
    for _ in range(3):
        run_once(runner, clock)
    assert _gone(conn, 1)
    assert not _gone(conn, CHILD)
    assert stored(conn, CHILD)["markdown"] == "kept text\n"


def page_gets(fake: FakeNotion, mark: int = 0) -> list[str]:
    return [path for method, path, *_ in fake.requests[mark:]
            if method == "GET" and path.startswith("/v1/pages/")]


def test_an_empty_body_read_empty_again_asks_for_no_page(conn, fake) -> None:
    put_family(fake)
    put_body(fake, page_id(CHILD), [])
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    assert stored(conn, CHILD)["markdown"] == ""
    mark = len(fake.requests)

    clock.advance(bodies.SWEEP_S + 60)  # read again by the sweep of bodies
    worker_for(conn, fake, clock).drain(60, threading.Event())

    assert stored(conn, CHILD)["synced_at"] >= db.stamp(T0 + timedelta(seconds=bodies.SWEEP_S))
    assert page_gets(fake, mark) == []


def _emptied_under_trash(
    conn, fake, pages: int, trashed: int
) -> tuple[list[str], list[str]]:
    """A chain of `pages` pages, the lowest `trashed` of them in the trash, the
    body of the lowest, alone due to be read, read empty; the chain from the lowest up
    and the pages then read by id."""
    chain = [page_id(n) for n in range(700, 700 + pages)]  # the topmost first
    fake.put_loose_page(loose_page(700))
    for above, n in zip(chain, range(701, 700 + pages), strict=False):
        fake.put_loose_page(loose_page(n), {"type": "page_id", "page_id": above})
    put_body(fake, chain[-1], [block("paragraph", "kept text")])
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    for gone in chain[len(chain) - trashed:]:
        fake.trash(gone)
    put_body(fake, chain[-1], [])
    mark = len(fake.requests)

    clock.advance(bodies.SWEEP_S + 60)
    with db.transaction(conn):  # the body of one in the trash itself is looked into as well
        conn.execute("UPDATE bodies SET synced_at = ? WHERE page_id != ?",
                     (db.stamp(clock.now), chain[-1]))
    worker_for(conn, fake, clock).drain(60, threading.Event())

    return chain[::-1], [path.rsplit("/", 1)[1] for path in page_gets(fake, mark)]


def _held_error(conn: sqlite3.Connection, page: str) -> str:
    return conn.execute("SELECT error FROM bodies WHERE page_id = ?", (page,)).fetchone()[0]


def test_the_pages_above_are_read_only_up_to_the_first_one_out_of_the_trash(conn, fake) -> None:
    up, read = _emptied_under_trash(conn, fake, pages=6, trashed=2)

    assert read == up[:3]  # two in the trash and the one above them
    assert _held_error(conn, up[0]) == body_held.held(up[1])


def test_a_body_read_empty_out_of_the_trash_reads_only_its_own_page(conn, fake) -> None:
    """Notion serves a page under one in the trash in the trash itself: one served
    out of it has none above it in it."""
    up, read = _emptied_under_trash(conn, fake, pages=6, trashed=0)

    assert read == up[:1]
    assert stored(conn, 705)["markdown"] == ""  # the lowest of the chain


def test_a_trash_longer_than_the_pages_read_holds_the_body_under_the_last_read(
    conn, fake
) -> None:
    """Not the topmost of the trash then: the reads end at `ABOVE_MAX`."""
    up, read = _emptied_under_trash(conn, fake, pages=body_read.ABOVE_MAX + 3,
                                    trashed=body_read.ABOVE_MAX + 2)

    assert read == up[:body_read.ABOVE_MAX]
    assert _held_error(conn, up[0]) == body_held.held(up[body_read.ABOVE_MAX - 1])


def test_a_body_read_empty_of_a_page_notion_refuses_keeps_the_body_before(
    conn, fake
) -> None:
    put_family(fake)
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    put_body(fake, page_id(CHILD), [])
    fake.fail(rf"/v1/pages/{page_id(CHILD)}$", 404, times=5)

    clock.advance(bodies.SWEEP_S + 60)
    worker_for(conn, fake, clock).drain(60, threading.Event())

    assert stored(conn, CHILD)["markdown"] == "kept text\n"
    assert stored(conn, CHILD)["error"] != body_held.held(page_id(CHILD))
    assert "404" in stored(conn, CHILD)["error"]


def test_a_body_read_empty_of_a_page_notion_refuses_with_a_403_is_not_held_gone(
    conn, fake
) -> None:
    """A 403 says the token lacks a permission, or the workspace is past a limit:
    not that the page went. The body before stays, and the read is a failure that
    names it, to be tried again, not a page held for the trash."""
    put_family(fake)
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    put_body(fake, page_id(CHILD), [])
    fake.fail(rf"/v1/pages/{page_id(CHILD)}$", 403, times=5, code="restricted_resource")

    clock.advance(bodies.SWEEP_S + 60)
    worker_for(conn, fake, clock).drain(60, threading.Event())

    assert stored(conn, CHILD)["markdown"] == "kept text\n"
    assert stored(conn, CHILD)["error"] != body_held.held(page_id(CHILD))
    assert "403" in stored(conn, CHILD)["error"]


def test_a_lasting_403_on_the_page_of_an_empty_body_waits_as_a_failed_read(
    conn, fake
) -> None:
    """Not read again on every round: the failure waits 60 s, then twice as long."""
    put_family(fake)
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    put_body(fake, page_id(CHILD), [])
    fake.fail(rf"/v1/pages/{page_id(CHILD)}$", 403, times=1000, code="restricted_resource")
    clock.advance(bodies.SWEEP_S + 60)
    worker = worker_for(conn, fake, clock)
    stop = threading.Event()

    def wait() -> float:
        until = datetime.fromisoformat(queued(conn)[page_id(CHILD)]["not_before"])
        return (until - clock.now).total_seconds()

    worker.drain(60, stop)
    assert wait() == bodies.RETRY_BASE_S
    mark = len(fake.requests)
    clock.advance(bodies.RETRY_BASE_S - 1)
    worker.drain(60, stop)
    assert page_gets(fake, mark) == []
    clock.advance(1)
    worker.drain(60, stop)
    assert page_gets(fake, mark) == [f"/v1/pages/{page_id(CHILD)}"]
    assert wait() == 2 * bodies.RETRY_BASE_S


def test_a_body_emptied_under_a_page_not_in_the_trash_is_kept_empty(conn, fake) -> None:
    put_family(fake)
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    put_body(fake, page_id(CHILD), [])
    clock.advance(300)
    fake.put_loose_page(loose_page(CHILD, db.stamp(clock.now - timedelta(seconds=120))),
                        {"type": "page_id", "page_id": page_id(TOP)})

    run_once(runner_for(conn, fake, clock, settings_for()), clock)

    assert stored(conn, CHILD)["markdown"] == ""
    assert stored(conn, CHILD)["error"] is None
    assert page_id(CHILD) not in queued(conn)


def _no_network(monkeypatch: pytest.MonkeyPatch, client: NotionClient) -> list[str]:
    """Every request of `client` for blocks fails before it reaches Notion; their
    paths, one for each try."""
    real, tried = client._opener.open, []

    def refuse(request, *args, **kwargs):
        path = request.full_url.split("/v1", 1)[1]
        if "/children" not in path:
            return real(request, *args, **kwargs)
        tried.append("/v1" + path.split("?")[0])
        raise urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))

    monkeypatch.setattr(client._opener, "open", refuse)
    return tried


@pytest.mark.parametrize("lost", ["429", "network"])
def test_a_read_that_gets_no_answer_ends_the_round_and_leaves_the_queue_as_it_was(
    conn, fake, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    for n in (1, 2):
        fake.put_page(DS_A, loan(n))
        put_body(fake, page_id(n), [block("paragraph", f"text {n}")])
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for(enabled=False)), clock)
    runner = runner_for(conn, fake, clock, settings_for())
    before = queued(conn)
    mark = len(fake.requests)
    tried: list[str] = []
    if lost == "network":
        tried = _no_network(monkeypatch, runner._client)
    else:
        fake.fail(r"/v1/blocks/.*/children", 429, times=1000, retry_after="0")

    run_once(runner, clock)

    assert queued(conn) == before
    assert stored(conn, 1) is None and stored(conn, 2) is None
    # The round ended at the first body, after the client's own tries of its one
    # request: the second was not asked for, nor the first again.
    gets = tried or body_gets(fake, mark)
    tries = inspect.signature(NotionClient).parameters["max_retries"].default
    assert set(gets) == {f"/v1/blocks/{page_id(1)}/children"}
    assert 1 <= len(gets) <= tries


# -- a 5xx left after the client's tries -----------------------------------------------


def _queue_of(conn, fake, clock: FakeClock, count: int, *bad: int,
              deep: bool = False) -> None:
    """Pages 1 to `count`, the first the last edited, so read in that order: a line
    each, but those of `bad` answer a 503 for good; `deep`: to the request for the
    blocks in their toggle, after their first was answered."""
    for n in range(1, count + 1):
        fake.put_page(DS_A, loan(n, f"2026-10-16T10:{59 - n:02d}:00.000Z"))
        toggle = block("toggle", "more", children=[block("paragraph", "in it")])
        put_body(fake, page_id(n), [toggle if deep and n in bad
                                    else block("paragraph", f"line {n}")])
        if n in bad:
            broken = toggle["id"] if deep else page_id(n)
            fake.fail(rf"/v1/blocks/{broken}/children", 503, times=10**6)
    run_once(runner_for(conn, fake, clock, settings_for(enabled=False)), clock)


def _failed_pages(conn: sqlite3.Connection) -> list[str]:
    return sorted(page for page, row in queued(conn).items() if row["attempts"])


def _quietly(conn, fake, clock: FakeClock, count: int,
             *bad: int) -> tuple[Runner, list[datetime]]:
    """A runner whose ticks come once in 15 minutes, its first two over and the
    third due, and when each of the rest begins. Pages 1 to `count` were edited since, the
    first the last; those of `bad` answer a 503 for good."""
    settings = settings_for()
    runner = runner_for(conn, fake, clock, replace(
        settings, sync=replace(settings.sync, quiet_interval_s=900)))
    ticks: list[datetime] = []
    tick = runner.tick

    def told() -> object:
        ticks.append(clock.now)
        return tick()

    run_rounds(runner, clock, 2)
    edited = clock.now
    clock.advance(900)
    for n in range(1, count + 1):
        fake.put_page(DS_A, loan(n, db.stamp(edited + timedelta(minutes=count - n))))
        put_body(fake, page_id(n), [block("paragraph", f"line {n}")])
        if n in bad:
            fake.fail(rf"/v1/blocks/{page_id(n)}/children", 503, times=10**6)
    runner.tick = told  # type: ignore[assignment, method-assign]
    return runner, ticks


def test_an_outage_between_two_rare_ticks_is_no_failure_of_the_bodies(conn, fake) -> None:
    """Notion goes down once the passes are over; the first body asked for takes the
    failure as its own, as with the usual ticks, and no other does."""
    clock = FakeClock(T0, stop_after=1)
    runner, ticks = _quietly(conn, fake, clock, 5)
    fake.fail("/v1/blocks/", 503, times=10**6,
              then=lambda: fake.fail("/v1/(data_sources|search)", 503, times=10**6))

    run_rounds(runner, clock, 12)
    assert _failed_pages(conn) == [page_id(1)]
    assert len(ticks) > 1

    fake.clear_failures()
    run_rounds(runner, clock, 12)
    assert queued(conn) == {}


@pytest.mark.parametrize("count", [1, 5])
def test_a_body_notion_never_gives_brings_no_tick_sooner(conn, fake, count: int) -> None:
    clock = FakeClock(T0, stop_after=1)
    runner, ticks = _quietly(conn, fake, clock, count, 1)

    run_rounds(runner, clock, 20)

    assert _failed_pages(conn) == [page_id(1)]
    assert len(ticks) == 1


def test_bodies_that_failed_of_a_database_since_gone_bring_no_tick_sooner(conn, fake) -> None:
    """Whether Notion is down is told by a tick where the bodies cannot: they ask for none
    of a database that is away, and it holds no doubt of theirs."""
    clock = FakeClock(T0, stop_after=1)
    runner, ticks = _quietly(conn, fake, clock, 5)
    fake.fail("/v1/blocks/", 503, times=10**6)
    run_rounds(runner, clock, 1)  # two pages fail, one after the other
    assert _failed_pages(conn) == [page_id(1)] and len(ticks) == 1

    _collection_away(conn, True)
    run_rounds(runner, clock, 5)

    assert len(ticks) == 1


@pytest.mark.parametrize("deep", [False, True])
def test_a_body_that_always_meets_a_5xx_waits_as_a_refused_one_and_the_rest_are_read(
    conn, fake, deep: bool
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 5, 1, deep=deep)
    worker = worker_for(conn, fake, clock)

    worker.drain(15, threading.Event())

    assert [n for n in range(2, 6) if stored(conn, n) is None] == []
    row = queued(conn)[page_id(1)]
    assert row["attempts"] == 1 and "HTTP 503" in row["last_error"]
    assert row["not_before"] == db.stamp(clock.now + timedelta(seconds=60))
    after(worker, clock, 60)
    row = queued(conn)[page_id(1)]
    assert row["attempts"] == 2
    assert row["not_before"] == db.stamp(clock.now + timedelta(seconds=120))


def test_a_5xx_on_the_trash_check_of_an_empty_body_waits_and_the_copy_before_stays(
    conn, fake
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 2)
    worker = worker_for(conn, fake, clock)
    worker.drain(15, threading.Event())
    assert stored(conn, 1)["markdown"] == "line 1\n"
    put_body(fake, page_id(1), [])
    fake.fail(rf"/v1/pages/{page_id(1)}$", 503, times=10**6)
    with db.transaction(conn):
        body_queue.edited(conn, page_id(1), db.stamp(clock.now))
        body_queue.refresh(conn, page_id(1), db.stamp(clock.now))

    after(worker, clock, 15)

    kept = stored(conn, 1)
    assert kept["markdown"] == "line 1\n" and "HTTP 503" in kept["error"]
    assert queued(conn)[page_id(1)]["attempts"] == 1


def test_many_bodies_that_always_meet_a_5xx_all_come_to_wait_and_the_rest_are_read(
    conn, fake
) -> None:
    """The tries again of those that failed keep none of the others waiting."""
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 50, *range(1, 11))
    worker = worker_for(conn, fake, clock)

    for _ in range(60):
        after(worker, clock, 15)

    assert [n for n in range(11, 51) if stored(conn, n) is None] == []
    assert _failed_pages(conn) == [page_id(n) for n in range(1, 11)]


def test_a_body_read_between_two_that_meet_a_5xx_keeps_the_round_going(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 6, 1, 3, 5)
    worker = worker_for(conn, fake, clock)

    worker.drain(15, threading.Event())

    assert [n for n in (2, 4, 6) if stored(conn, n) is None] == []
    assert _failed_pages(conn) == [page_id(n) for n in (1, 3, 5)]


def test_two_bodies_that_always_meet_a_5xx_with_no_other_queued_both_say_so(
    conn, fake
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 2, 1, 2)
    worker = worker_for(conn, fake, clock)

    for _ in range(4):
        after(worker, clock, 15)

    assert _failed_pages(conn) == [page_id(1), page_id(2)]


def test_a_5xx_on_every_page_ends_each_round_and_fails_one_page_of_the_queue(
    conn, fake
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 30)
    worker = worker_for(conn, fake, clock)
    fake.fail(r"/v1/blocks/.*/children", 503, times=10**6)
    asked = []
    for _ in range(20):  # five minutes
        mark = len(fake.requests)
        after(worker, clock, 15)
        asked.append(len(set(body_gets(fake, mark))))

    assert asked == [2] + [1] * 19  # the second page in a row ends the round
    assert _failed_pages(conn) == [page_id(1)]
    assert len(queued(conn)) == 30

    fake._failures.clear()  # Notion is back
    for _ in range(4):
        after(worker, clock, 15)
    assert queued(conn) == {}


def test_a_restart_after_a_5xx_leaves_the_failed_body_waiting(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 3, 1, 2)
    worker_for(conn, fake, clock).drain(15, threading.Event())
    assert _failed_pages(conn) == [page_id(1)]

    worker_for(conn, fake, clock).drain(15, threading.Event())  # a new process

    assert _failed_pages(conn) == [page_id(1), page_id(2)]
    assert stored(conn, 3) is not None


def test_a_body_cut_by_a_5xx_is_read_anew_from_its_first_request(conn, fake) -> None:
    """Hours may pass before its next try: what was read before is no part of it."""
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    put_body(fake, page_id(1), [block("paragraph", f"one {i}") for i in range(250)])
    worker = worker_for(conn, fake, clock)
    fake.fail(r"/v1/blocks/.*/children", 503, times=3, after=2)
    worker.drain(15, threading.Event())
    assert stored(conn, 1) is None
    put_body(fake, page_id(1), [block("paragraph", f"two {i}") for i in range(250)])
    mark = len(fake.requests)

    after(worker, clock, 60)

    assert len(body_gets(fake, mark)) == 3
    kept, now = stored(conn, 1), live(conn, fake, 1)
    assert (kept["markdown"], kept["body_version"]) == (now["markdown"], now["body_version"])


def test_the_clients_repeats_of_a_body_request_count_against_rpm(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 40, *range(1, 41, 2))  # every other one fails
    worker = worker_for(conn, fake, clock, settings_for(rpm=60), empty=True)
    mark = len(fake.requests)

    for _ in range(4):
        after(worker, clock, 15)

    # A minute, no less, and the last one's repeats.
    assert 60 <= len(body_gets(fake, mark)) <= 60 + 2


# -- a 5xx of Notion's own, told by the passes of the tick --------------------------


def _rounds(conn, runner: Runner, clock: FakeClock, most: int) -> int:
    """Rounds of the loop until no body is queued, `most` at most; how many."""
    for done in range(most):
        if not queued(conn):
            return done
        run_rounds(runner, clock, 1)
    return most


@pytest.mark.parametrize(("pages", "hours"), [(1, 3), (2, 3), (3, 6), (30, 3)])
def test_an_outage_leaves_the_queue_as_it_was_and_the_bodies_are_read_once_it_ends(
    conn, fake, pages: int, hours: int
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, pages)
    runner = runner_for(conn, fake, clock, settings_for())
    before = queued(conn)
    fake.fail(r"/v1/", 503, times=10**7)

    run_rounds(runner, clock, hours * 240)  # a round each 15 s

    assert queued(conn) == before
    fake.clear_failures()
    assert _rounds(conn, runner, clock, 20) <= 2


@pytest.mark.parametrize("pages", [1, 2, 3])
def test_an_outage_that_begins_after_the_passes_fails_one_page_once(
    conn, fake, pages: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, pages)
    runner = runner_for(conn, fake, clock, settings_for())
    real_tick = Runner.tick
    ticks: list[int] = []

    def tick(self: Runner):
        kind = real_tick(self)
        if not ticks:
            fake.fail(r"/v1/", 503, times=10**7)
        ticks.append(1)
        return kind

    monkeypatch.setattr(Runner, "tick", tick)
    run_rounds(runner, clock, 3 * 240)

    assert [row["attempts"] for row in queued(conn).values()].count(1) == 1
    assert sum(row["attempts"] for row in queued(conn).values()) == 1
    fake.clear_failures()
    assert _rounds(conn, runner, clock, 20) <= 3


def test_a_restart_in_an_outage_fails_no_page(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 3)
    before = queued(conn)
    fake.fail(r"/v1/", 503, times=10**7)

    for _ in range(4):  # a process each time
        runner = runner_for(conn, fake, clock, settings_for())
        before = before or queued(conn)  # queued by the first
        run_rounds(runner, clock, 5)

    assert queued(conn) == before
    fake.clear_failures()
    assert _rounds(conn, runner, clock, 20) <= 2


@pytest.mark.parametrize("other_fails", [False, True])
def test_a_page_that_always_meets_a_5xx_holds_no_other_while_passes_go_through(
    conn, fake, other_fails: bool
) -> None:
    """A source of its own that always fails so says nothing of the rest of Notion."""
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 5, 1)
    if other_fails:
        fake.fail(rf"/v1/data_sources/{DS_B}/query", 503, times=10**7)
    runner = runner_for(conn, fake, clock, settings_for(LOANS, NOTICES))

    run_rounds(runner, clock, 3)

    assert [n for n in range(2, 6) if stored(conn, n) is None] == []
    assert _failed_pages(conn) == [page_id(1)]


# -- a page Notion gives no answer of JSON for, or none in time -----------------------


def _page_fails(monkeypatch: pytest.MonkeyPatch, runner: Runner | bodies.Worker, clock: FakeClock,
                error: Exception, *pages: int, takes: float = 10,
                path: str = "/blocks/{}/") -> None:
    """Each try of a body request of `pages` (of `path`, by the id) takes the client's 10 s,
    or `takes`, then `error`."""
    real = runner._client._opener.open

    def fail(request, *args, **kwargs):
        if any(path.format(page_id(n)) in request.full_url for n in pages):
            clock.advance(takes)
            raise error
        return real(request, *args, **kwargs)

    monkeypatch.setattr(runner._client._opener, "open", fail)


@pytest.mark.parametrize("how", ["not json", "no answer in time"])
def test_a_page_with_no_usable_answer_holds_no_other_while_passes_go_through(
    conn, fake, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 5)
    runner = runner_for(conn, fake, clock, settings_for())
    if how == "not json":
        fake.fail(rf"/v1/blocks/{page_id(1)}/", 200, times=10**6, raw=b"<html>")
    else:
        _page_fails(monkeypatch, runner, clock, TimeoutError("timed out"), 1)

    run_rounds(runner, clock, 3)

    assert [n for n in range(2, 6) if stored(conn, n) is None] == []
    assert _failed_pages(conn) == [page_id(1)]
    assert "Notion is unavailable" in queued(conn)[page_id(1)]["last_error"]


@pytest.mark.parametrize("error", [
    urllib.error.URLError(ConnectionRefusedError(61, "Connection refused")),
    urllib.error.URLError(socket.gaierror(8, "nodename nor servname provided")),
    urllib.error.URLError(TimeoutError("timed out")),  # no connection in time
    ConnectionResetError(54, "Connection reset by peer"),
], ids=["refused", "dns", "connect timeout", "reset"])
@pytest.mark.parametrize("gone", ["the network", "the bodies alone"])
def test_a_connection_that_fails_is_no_pages_fault(
    conn, fake, monkeypatch: pytest.MonkeyPatch, error: Exception, gone: str
) -> None:
    """With the passes cut off too the queue stays as it was; where they go through, the
    first page takes the failure once, as with a 5xx, and no other does."""
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 3)
    runner = runner_for(conn, fake, clock, settings_for())
    before = queued(conn)
    if gone == "the network":
        _page_fails(monkeypatch, runner, clock, error, 1, path="/v1/")
    else:
        _page_fails(monkeypatch, runner, clock, error, 1, 2, 3, takes=0.1)

    run_rounds(runner, clock, 5)

    now = queued(conn)
    assert len(before) == 3
    if gone == "the network":
        assert now == before
    else:
        assert [now[page_id(n)]["attempts"] for n in (1, 2, 3)] == [1, 0, 0]


@pytest.mark.parametrize("how", ["not json", "no answer in time"])
def test_an_outage_with_no_usable_answer_leaves_the_queue_as_it_was(
    conn, fake, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 2)
    runner = runner_for(conn, fake, clock, settings_for())
    before = queued(conn)
    if how == "not json":
        fake.fail(r"/v1/", 200, times=10**7, raw=b"<html>")
    else:
        fake.fail(r"/query$|/search$", 503, times=10**7)
        _page_fails(monkeypatch, runner, clock, TimeoutError("timed out"), 1, 2)

    run_rounds(runner, clock, 240)

    assert queued(conn) == before


def test_pages_that_answer_in_no_time_hold_the_next_tick_by_one_of_them_at_most(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three tries of 10 s a page: a round begins none once its stretch is over."""
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 12)
    runner = runner_for(conn, fake, clock, settings_for(rpm=60))
    _page_fails(monkeypatch, runner, clock, TimeoutError("timed out"), *range(1, 9))
    real_tick = Runner.tick
    began: list[datetime] = []

    def tick(self: Runner):
        began.append(clock.now)
        return real_tick(self)

    monkeypatch.setattr(Runner, "tick", tick)

    run_rounds(runner, clock, 60)

    apart = [(b - a).total_seconds() for a, b in itertools.pairwise(began)]
    assert max(apart) <= 15 + 30
    assert [n for n in range(9, 13) if stored(conn, n) is None] == []


def test_pages_never_served_fail_once_each_and_the_rest_are_read(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Twelve of them first in the queue, and more others than a round reads."""
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 42)
    runner = runner_for(conn, fake, clock, settings_for(rpm=60))  # 15 requests a round
    _page_fails(monkeypatch, runner, clock, TimeoutError("timed out"), *range(1, 13))

    run_rounds(runner, clock, 24)

    assert [n for n in range(13, 43) if stored(conn, n) is None] == []
    assert _failed_pages(conn) == [page_id(n) for n in range(1, 13)]


def test_pages_never_served_with_no_other_queued_fail_once_each_is_asked(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 5, *range(1, 6))
    worker = worker_for(conn, fake, clock)

    for _ in range(4):  # two pages, then one a round
        after(worker, clock, 15)
    assert _failed_pages(conn) == [page_id(1)]
    after(worker, clock, 15)

    rows = queued(conn)
    assert [rows[page_id(n)]["attempts"] for n in range(1, 6)] == [1] * 5
    assert all("HTTP 503" in row["last_error"] for row in rows.values())
    # Each waits from its own read, the second page's a minute ago by now.
    assert rows[page_id(2)]["not_before"] == db.stamp(clock.now)
    assert rows[page_id(5)]["not_before"] == db.stamp(clock.now + timedelta(seconds=45))


def test_a_page_not_served_whose_copy_is_kept_says_so_once_another_is_read(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    kept(conn, fake, clock, 1, 2, 3)
    with db.transaction(conn):
        for n in (1, 2, 3):
            body_queue.edited(conn, page_id(n), db.stamp(clock.now))
    for n in (1, 2):
        fake.fail(rf"/v1/blocks/{page_id(n)}/children", 503, times=10**6)
    worker = worker_for(conn, fake, clock)

    after(worker, clock, 15)
    assert stored(conn, 2)["error"] is None  # Notion may be down
    mark = len(fake.requests)
    after(worker, clock, 15)

    assert set(body_gets(fake, mark)) == {f"/v1/blocks/{page_id(3)}/children"}
    assert stored(conn, 2)["markdown"] == "text 2\n"
    assert "HTTP 503" in stored(conn, 2)["error"]


def test_a_page_not_served_and_edited_since_is_read_anew_with_no_failure(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 3, 1, 2)
    worker = worker_for(conn, fake, clock)
    after(worker, clock, 15)
    later = db.stamp(clock.now + timedelta(seconds=1))
    with db.transaction(conn):
        body_queue.edited(conn, page_id(2), later)

    clock.advance(15)
    real = worker._read
    states: list[dict] = []

    def read(*args):
        outcome = real(*args)
        states.append(queued(conn)[page_id(2)])
        return outcome

    worker._read = read  # type: ignore[method-assign]
    worker.drain(15, threading.Event())

    # The third page was read: the edit of the second stands as it was queued.
    assert (states[0]["queued_at"], states[0]["attempts"]) == (later, 0)


def test_an_outage_the_passes_met_too_is_no_failure_of_a_page_not_served_before_it(
    conn, fake
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 3, 1, 2)
    runner = runner_for(conn, fake, clock, settings_for())
    run_rounds(runner, clock, 1)
    assert _failed_pages(conn) == [page_id(1)]
    fake.fail(r"/v1/", 503, times=10**6)
    run_rounds(runner, clock, 1)  # no pass goes through
    fake.clear_failures()

    run_rounds(runner, clock, 1)

    assert stored(conn, 3) is not None and stored(conn, 2) is not None


def test_the_pages_asked_before_an_outage_are_not_asked_again_right_after_it(conn, fake) -> None:
    """They wait until Notion gives another body, or each of the others was asked too."""
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 5, 1, 2, 3, 4)
    worker = worker_for(conn, fake, clock)
    after(worker, clock, 15)
    worker.notion_answers = False
    after(worker, clock, 15)
    worker.notion_answers = True
    mark = len(fake.requests)

    after(worker, clock, 15)

    assert set(body_gets(fake, mark)) == {f"/v1/blocks/{page_id(3)}/children"}


def _collection_away(conn: sqlite3.Connection, away: bool) -> None:
    """The data source of the loans confirmed gone, or answered for again."""
    with db.transaction(conn):
        conn.execute("INSERT OR REPLACE INTO sync_meta(key, value, updated_at) VALUES (?, ?, ?)",
                     (db.GONE_KEY, json.dumps({DS_A: db.stamp(T0)} if away else {}), db.stamp(T0)))
        conn.execute("UPDATE sync_state SET attempt_http = ? WHERE collection = 'loans'",
                     (404 if away else None,))
    assert db.gone(conn) == ({"loans"} if away else set())


def test_pages_of_a_collection_away_are_not_taken_for_asked(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 4, 1, 2, 3, 4)
    worker = worker_for(conn, fake, clock)
    after(worker, clock, 15)
    before = queued(conn)
    _collection_away(conn, True)

    after(worker, clock, 15)

    assert queued(conn) == before
    _collection_away(conn, False)
    for _ in range(3):
        after(worker, clock, 15)
    assert _failed_pages(conn) == [page_id(n) for n in range(1, 5)]


def test_a_process_ended_after_failures_are_written_leaves_the_queue_of_one_that_was_not(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 6, 1, 2, 3)
    worker = worker_for(conn, fake, clock)
    for _ in range(2):
        after(worker, clock, 15)
    assert _failed_pages(conn) == [page_id(1)]

    def killed(*_args: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(body_queue, "count", killed)
        with pytest.raises(KeyboardInterrupt):
            after(worker, clock, 15)
    left = queued(conn)
    for _ in range(2):  # a process each time
        worker_for(conn, fake, clock).drain(15, threading.Event())

    assert [(page, row["attempts"]) for page, row in sorted(left.items())] == [
        (page_id(n), 1) for n in (1, 2, 3)]
    assert queued(conn) == left


# -- a page whose every request is cut off, the network itself there ---------------------


def _reset() -> Exception:
    return ConnectionResetError(54, "Connection reset by peer")


@pytest.mark.parametrize("bad", [1, 3])
def test_a_page_whose_requests_are_cut_off_holds_no_other_while_passes_go_through(
    conn, fake, monkeypatch: pytest.MonkeyPatch, bad: int
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 5)
    runner = runner_for(conn, fake, clock, settings_for())
    _page_fails(monkeypatch, runner, clock, _reset(), bad, takes=0.1)

    run_rounds(runner, clock, 3)

    assert [n for n in range(1, 6) if stored(conn, n) is None] == [bad]
    assert _failed_pages(conn) == [page_id(bad)]
    assert "network error" in queued(conn)[page_id(bad)]["last_error"]


def test_a_page_cut_off_on_the_trash_check_holds_no_other(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its body is read, empty, from the start each time."""
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 5)
    put_body(fake, page_id(1), [])
    runner = runner_for(conn, fake, clock, settings_for())
    _page_fails(monkeypatch, runner, clock, _reset(), 1, takes=0.1, path="/pages/{}")

    run_rounds(runner, clock, 3)

    assert [n for n in range(1, 6) if stored(conn, n) is None] == [1]
    assert _failed_pages(conn) == [page_id(1)]


def test_pages_cut_off_fail_once_each_and_the_rest_are_read(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Twelve of them first in the queue, two rounds each."""
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 42)
    runner = runner_for(conn, fake, clock, settings_for(rpm=60))  # 15 requests a round
    _page_fails(monkeypatch, runner, clock, _reset(), *range(1, 13), takes=0.1)

    run_rounds(runner, clock, 40)

    assert [n for n in range(13, 43) if stored(conn, n) is None] == []
    assert _failed_pages(conn) == [page_id(n) for n in range(1, 13)]


def test_a_page_cut_off_fails_only_with_a_tick_gone_through_between_two_cuts(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 2)
    worker = worker_for(conn, fake, clock)
    before = queued(conn)
    _page_fails(monkeypatch, worker, clock, _reset(), 1, takes=0.1)

    for _ in range(3):  # stretches of one pause
        after(worker, clock, 15)
    assert queued(conn) == before and worker.in_doubt
    worker.notion_answers = False  # the network was gone: nothing is held against the page
    assert not worker.in_doubt
    after(worker, clock, 15)
    worker.notion_answers = True
    after(worker, clock, 15)
    assert queued(conn) == before and worker.in_doubt
    worker.notion_answers = True
    assert not worker.in_doubt
    after(worker, clock, 15)

    assert _failed_pages(conn) == [page_id(1)]
    assert stored(conn, 2) is not None


def test_only_the_first_try_again_of_a_page_cut_off_takes_two_cuts_to_fail(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 1)
    worker = worker_for(conn, fake, clock)
    _put_off(conn, clock, 1)
    _page_fails(monkeypatch, worker, clock, _reset(), 1, takes=0.1)
    attempts = []

    for _ in range(4):
        after(worker, clock, 3600)
        attempts.append(queued(conn)[page_id(1)]["attempts"])

    assert attempts == [3, 4, 5, 6]


def test_a_page_cut_off_where_it_failed_before_leaves_the_round_to_the_others(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 2)
    worker = worker_for(conn, fake, clock)
    _page_fails(monkeypatch, worker, clock, _reset(), 1, takes=0.1)
    after(worker, clock, 15)
    worker.notion_answers = True
    after(worker, clock, 15)
    assert queued(conn)[page_id(1)]["attempts"] == 1 and stored(conn, 2) is not None
    put_body(fake, page_id(2), [block("paragraph", "edited since")])
    with db.transaction(conn):
        body_queue.edited(conn, page_id(2), db.stamp(clock.now))

    after(worker, clock, 3600)

    assert queued(conn)[page_id(1)]["attempts"] == 2
    assert stored(conn, 2)["markdown"] == "edited since\n"


def test_a_body_read_after_one_cut_leaves_no_doubt_of_notion(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    put_body(fake, page_id(1), [block("paragraph", "text 1")])
    worker = worker_for(conn, fake, clock)
    state = _cut_after(monkeypatch, worker)
    after(worker, clock, 15)
    assert worker.in_doubt

    state["at"] = -1
    after(worker, clock, 15)

    assert stored(conn, 1) is not None and not worker.in_doubt


def test_a_page_cut_off_and_edited_since_is_cut_off_for_the_first_time(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 1)
    worker = worker_for(conn, fake, clock)
    _page_fails(monkeypatch, worker, clock, _reset(), 1, takes=0.1)
    after(worker, clock, 15)
    worker.notion_answers = True
    with db.transaction(conn):
        body_queue.edited(conn, page_id(1), db.stamp(clock.now + timedelta(seconds=1)))

    after(worker, clock, 15)
    assert _failed_pages(conn) == []
    worker.notion_answers = True
    after(worker, clock, 15)

    assert _failed_pages(conn) == [page_id(1)]


def test_a_429_on_one_page_alone_is_never_its_failure(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 1)
    worker = worker_for(conn, fake, clock)
    before = queued(conn)
    fake.fail(rf"/v1/blocks/{page_id(1)}/children", 429, times=1000, retry_after="0")

    for _ in range(4):
        after(worker, clock, 15)
        worker.notion_answers = True

    assert len(before) == 1 and queued(conn) == before


def _cut_after(monkeypatch: pytest.MonkeyPatch, worker: bodies.Worker) -> dict[str, int]:
    """Each request for blocks is cut off once `answered` of them are `at`."""
    real = worker._client._opener.open
    state = {"at": 0, "answered": 0}

    def opened(request, *args, **kwargs):
        if state["answered"] == state["at"]:
            raise _reset()
        reply = real(request, *args, **kwargs)
        state["answered"] += 1
        return reply

    monkeypatch.setattr(worker._client._opener, "open", opened)
    return state


@pytest.mark.parametrize("stuck", [False, True])
def test_a_long_body_cut_off_further_on_each_time_has_not_failed(
    conn, fake, monkeypatch: pytest.MonkeyPatch, stuck: bool
) -> None:
    """A network that comes and goes: what was read is kept. Cut off twice at the same
    request it has failed (`stuck`)."""
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    put_body(fake, page_id(1), [block("paragraph", f"line {n}") for n in range(350)])
    worker = worker_for(conn, fake, clock)
    state = _cut_after(monkeypatch, worker)

    for at in (1, 2, 3):
        state["at"] = at
        after(worker, clock, 15)
        assert _failed_pages(conn) == [] and state["answered"] == at
        worker.notion_answers = True
    if not stuck:
        state["at"] = -1
    after(worker, clock, 15)

    assert _failed_pages(conn) == ([page_id(1)] if stuck else [])
    assert (stored(conn, 1) is None) == stuck
    assert state["answered"] == (3 if stuck else 4)  # no request sent anew


def _failed_by_a_cut(conn, fake, monkeypatch: pytest.MonkeyPatch, clock: FakeClock,
                     ) -> tuple[bodies.Worker, dict[str, int]]:
    """A body of four requests that failed by a cut with two of them answered, none of the
    next try yet, and the state of `_cut_after`."""
    synced(conn, fake, clock, 1)
    put_body(fake, page_id(1), [block("paragraph", f"line {n}") for n in range(350)])
    worker = worker_for(conn, fake, clock)
    state = _cut_after(monkeypatch, worker)
    state["at"] = 2
    after(worker, clock, 15)
    worker.notion_answers = True
    after(worker, clock, 15)
    assert queued(conn)[page_id(1)]["attempts"] == 1
    state["answered"] = 0
    return worker, state


def test_a_failed_body_cut_off_where_it_failed_before_has_failed_again_at_once(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker, state = _failed_by_a_cut(conn, fake, monkeypatch, clock)

    after(worker, clock, 3600)

    assert queued(conn)[page_id(1)]["attempts"] == 2 and state["answered"] == 2


@pytest.mark.parametrize("at", [1, 3])
def test_a_failed_body_cut_off_twice_at_another_place_has_failed_again(
    conn, fake, monkeypatch: pytest.MonkeyPatch, at: int
) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker, state = _failed_by_a_cut(conn, fake, monkeypatch, clock)
    state["at"] = at

    after(worker, clock, 3600)
    assert queued(conn)[page_id(1)]["attempts"] == 1
    after(worker, clock, 15)

    assert queued(conn)[page_id(1)]["attempts"] == 2 and state["answered"] == at


@pytest.mark.parametrize("at", [1, 3])
def test_a_failed_body_cut_off_at_another_place_is_read_on_from_there(
    conn, fake, monkeypatch: pytest.MonkeyPatch, at: int
) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker, state = _failed_by_a_cut(conn, fake, monkeypatch, clock)
    state["at"] = at

    after(worker, clock, 3600)
    assert queued(conn)[page_id(1)]["attempts"] == 1 and state["answered"] == at
    state["at"] = -1
    after(worker, clock, 15)

    assert stored(conn, 1) is not None
    assert state["answered"] == 4  # no request sent anew


def test_a_network_gone_between_two_rare_ticks_is_no_failure_of_the_bodies(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gone once the passes are over: a tick is called for, and meets it too."""
    clock = FakeClock(T0, stop_after=1)
    runner, ticks = _quietly(conn, fake, clock, 5)
    real = runner._client._opener.open
    gone: list[str] = []

    def opened(request, *args, **kwargs):
        if gone or "/blocks/" in request.full_url:
            gone.append(request.full_url)
            raise _reset()
        return real(request, *args, **kwargs)

    monkeypatch.setattr(runner._client._opener, "open", opened)
    run_rounds(runner, clock, 12)
    assert len(queued(conn)) == 5 and _failed_pages(conn) == []
    assert len(ticks) > 1

    monkeypatch.setattr(runner._client._opener, "open", real)
    run_rounds(runner, clock, 12)
    assert queued(conn) == {}


def test_a_page_that_failed_before_and_is_cut_off_brings_no_tick_sooner(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    runner, ticks = _quietly(conn, fake, clock, 1)
    _page_fails(monkeypatch, runner, clock, _reset(), 1, takes=0.1)
    run_rounds(runner, clock, 2)
    assert _failed_pages(conn) == [page_id(1)]
    told = len(ticks)

    run_rounds(runner, clock, 40)  # ten minutes

    assert len(ticks) == told
    assert queued(conn)[page_id(1)]["attempts"] >= 3


def test_the_time_a_failed_page_was_cut_off_in_is_counted_to_its_rest(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 2)
    runner = runner_for(conn, fake, clock, settings_for())
    _put_off(conn, clock, 2, 1)
    _page_fails(monkeypatch, runner, clock, _reset(), 1)
    monkeypatch.setattr(runner._client, "_sleep", clock.advance)
    run_rounds(runner, clock, 2)
    assert queued(conn)[page_id(1)]["attempts"] == 4 and stored(conn, 2) is None
    failed = clock.now

    while stored(conn, 2) is None and clock.now - failed < timedelta(hours=1):
        run_rounds(runner, clock, 1)

    # Three tries of 10 s and the waits between them, three times over, and a round.
    assert 3 * 31.5 - 30 <= (clock.now - failed).total_seconds() <= 3 * 31.5 + 60


# -- the tries again of failed bodies, all of them together ----------------------------


def _reads_noted(monkeypatch: pytest.MonkeyPatch, clock: FakeClock) -> list[tuple[str, float]]:
    """Each read of a body from here on, as it ends: the page and the seconds it took."""
    real = bodies.Worker._read
    noted: list[tuple[str, float]] = []

    def read(self: bodies.Worker, reading, *args):
        began = clock.now
        outcome = real(self, reading, *args)
        noted.append((reading.item[0], (clock.now - began).total_seconds()))
        return outcome

    monkeypatch.setattr(bodies.Worker, "_read", read)
    return noted


def test_tries_again_of_failed_bodies_take_a_quarter_of_the_time(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 25)
    runner = runner_for(conn, fake, clock, settings_for(rpm=60))
    _page_fails(monkeypatch, runner, clock, TimeoutError("timed out"), *range(1, 25))
    run_rounds(runner, clock, 60)
    assert len(_failed_pages(conn)) == 24
    noted = _reads_noted(monkeypatch, clock)
    began = clock.now

    run_rounds(runner, clock, 240)

    assert 0 < sum(took for _, took in noted) <= 0.27 * (clock.now - began).total_seconds()
    # In turn: none is tried again before each of the others was.
    tries = [[page for page, _ in noted].count(page_id(n)) for n in range(1, 25)]
    assert max(tries) - min(tries) <= 1


def _asked_fail_from(monkeypatch: pytest.MonkeyPatch, nth: int) -> Callable[[], int]:
    """The `nth` request of the first page's body is refused; how many it was asked."""
    real = Reader.page
    asked: list[str] = []

    def page(self: Reader, block_id: str, cursor: str | None):
        if block_id == page_id(1):
            asked.append(block_id)
            if len(asked) >= nth:
                self.gets += 1
                raise Failed("validation_error", "HTTP 400", 400)
        return real(self, block_id, cursor)

    monkeypatch.setattr(Reader, "page", page)
    return lambda: len(asked)


def _put_off(conn, clock: FakeClock, *pages: int, reason: str = "edited") -> None:
    """The pages queued with a failure behind them, due since: the last of them longest."""
    with db.transaction(conn):
        for ago, n in enumerate(pages, 1):
            conn.execute(
                "INSERT OR REPLACE INTO body_queue(page_id, reason, queued_at, not_before, "
                "attempts, last_error) VALUES (?, ?, ?, ?, 3, 'HTTP 503')",
                (page_id(n), reason, db.stamp(clock.now),
                 db.stamp(clock.now - timedelta(minutes=ago))))


def _failing_slowly(conn, fake, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, count: int,
                    *bad: int) -> bodies.Worker:
    """A worker with pages 1 to `count` queued: a read of `bad` fails after 30 s."""
    synced(conn, fake, clock, *range(1, count + 1))
    for n in range(1, count + 1):
        put_body(fake, page_id(n), [block("paragraph", f"text {n}")])
    worker = worker_for(conn, fake, clock)
    real = Reader.page

    def page(self: Reader, block_id: str, cursor: str | None):
        if block_id in {page_id(n) for n in bad}:
            self.gets += 1
            clock.advance(30)
            raise Failed("failed", "HTTP 503", reached=True)
        return real(self, block_id, cursor)

    monkeypatch.setattr(Reader, "page", page)
    return worker


@pytest.mark.parametrize("reason", ["edited", "refresh"])
def test_no_failed_body_is_tried_for_three_times_as_long_as_the_last_one_took(
    conn, fake, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """The bodies not failed yet are read meanwhile, one written through the daemon too."""
    clock = FakeClock(T0, stop_after=1)
    worker = _failing_slowly(conn, fake, clock, monkeypatch, 4, 1)
    _put_off(conn, clock, 2, 1, reason=reason)
    noted = _reads_noted(monkeypatch, clock)

    worker.drain(60, threading.Event())
    assert [page for page, _ in noted] == [page_id(n) for n in (1, 3, 4)]
    after(worker, clock, 89)
    assert len(noted) == 3
    after(worker, clock, 1)

    assert [page for page, _ in noted[3:]] == [page_id(2)]


def test_a_failure_taken_for_notion_being_down_holds_the_tries_again_too(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker = _failing_slowly(conn, fake, clock, monkeypatch, 3, 1, 2)
    noted = _reads_noted(monkeypatch, clock)
    worker.drain(60, threading.Event())  # both fail, the second at its end
    worker.drain(15, threading.Event())
    assert [page for page, _ in noted] == [page_id(n) for n in (1, 2, 3)]

    after(worker, clock, 89)
    assert len(noted) == 3  # the first is due since 59 s
    after(worker, clock, 1)

    assert [page for page, _ in noted[3:]] == [page_id(1)]


def test_a_body_that_failed_in_a_round_is_not_tried_again_in_its_turn_there(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The third page, taken with the others at the start, is written through the daemon
    and fails before its turn; that comes after its own wait and before the end of the
    rest."""
    clock = FakeClock(T0, stop_after=1)
    worker = _failing_slowly(conn, fake, clock, monkeypatch, 3, 3)
    failing = Reader.page

    def page(self: Reader, block_id: str, cursor: str | None):
        if block_id == page_id(1):
            with db.transaction(conn):
                body_queue.refresh(conn, page_id(3), db.stamp(clock.now + timedelta(seconds=1)))
        if block_id == page_id(2):
            clock.advance(61)
        return failing(self, block_id, cursor)

    monkeypatch.setattr(Reader, "page", page)
    noted = _reads_noted(monkeypatch, clock)

    worker.drain(300, threading.Event())

    assert [page for page, _ in noted] == [page_id(n) for n in (1, 3, 2)]


def test_failed_bodies_that_are_read_again_wait_for_no_other(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After an outage the queue is read at once, the longest due first, before the bodies
    never tried."""
    clock = FakeClock(T0, stop_after=1)
    worker = _failing_slowly(conn, fake, clock, monkeypatch, 5)
    _put_off(conn, clock, 1, 3, 2)
    noted = _reads_noted(monkeypatch, clock)

    worker.drain(60, threading.Event())

    assert [page for page, _ in noted] == [page_id(n) for n in (2, 3, 1, 4, 5)]
    assert queued(conn) == {}


def test_after_a_try_again_that_fails_a_body_not_failed_is_read_next(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rest of the tries again is over long before the next read each time."""
    clock = FakeClock(T0, stop_after=1)
    worker = _failing_slowly(conn, fake, clock, monkeypatch, 5, 1, 2)
    _put_off(conn, clock, 2, 1)
    monkeypatch.setattr(bodies, "RETRY_REST", 0)
    noted = _reads_noted(monkeypatch, clock)

    worker.drain(300, threading.Event())

    assert [page for page, _ in noted] == [page_id(n) for n in (1, 3, 2, 4, 5)]


def test_a_body_written_through_the_daemon_does_not_take_the_turn_of_the_others(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker = _failing_slowly(conn, fake, clock, monkeypatch, 4, 1, 2)
    _put_off(conn, clock, 2, 1)
    monkeypatch.setattr(bodies, "RETRY_REST", 0)
    failing = Reader.page

    def page(self: Reader, block_id: str, cursor: str | None):
        if block_id == page_id(1):
            with db.transaction(conn):
                body_queue.refresh(conn, page_id(4), db.stamp(clock.now))
        return failing(self, block_id, cursor)

    monkeypatch.setattr(Reader, "page", page)
    noted = _reads_noted(monkeypatch, clock)

    worker.drain(300, threading.Event())

    assert [page for page, _ in noted] == [page_id(n) for n in (1, 4, 3, 2)]


def test_with_no_other_body_to_read_the_failed_ones_are_tried_one_after_another(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker = _failing_slowly(conn, fake, clock, monkeypatch, 3, 1, 2, 3)
    _put_off(conn, clock, 3, 2, 1)
    monkeypatch.setattr(bodies, "RETRY_REST", 0)
    noted = _reads_noted(monkeypatch, clock)

    worker.drain(80, threading.Event())

    assert [page for page, _ in noted] == [page_id(n) for n in (1, 2, 3)]


def test_a_body_that_fails_for_the_first_time_gives_no_turn_to_the_others(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker = _failing_slowly(conn, fake, clock, monkeypatch, 5, 1, 2, 3)
    _put_off(conn, clock, 3, 2)
    monkeypatch.setattr(bodies, "RETRY_REST", 0)
    noted = _reads_noted(monkeypatch, clock)

    worker.drain(300, threading.Event())

    assert [page for page, _ in noted] == [page_id(n) for n in (2, 1, 3, 4, 5)]


def test_a_body_held_for_an_outage_that_was_none_is_not_asked_for_again_in_that_round(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its failure is written down only then, though it is old enough for the next try."""
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 2, 1, 2)
    worker = worker_for(conn, fake, clock)
    monkeypatch.setattr(bodies, "RETRY_REST", 0)
    noted = _reads_noted(monkeypatch, clock)
    worker.drain(15, threading.Event())
    assert [page for page, _ in noted] == [page_id(1), page_id(2)]
    assert _failed_pages(conn) == [page_id(1)]

    after(worker, clock, 120)

    assert noted[2:] == []
    assert _failed_pages(conn) == [page_id(1), page_id(2)]
    after(worker, clock, 1)
    assert sorted(page for page, _ in noted[2:]) == [page_id(1), page_id(2)]


def test_a_body_failed_for_the_first_time_is_tried_again_beside_one_that_always_fails(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each round has the time for one read, and every failed body is due by the next."""
    clock = FakeClock(T0, stop_after=1)
    worker = _failing_slowly(conn, fake, clock, monkeypatch, 2, 1, 2)
    _put_off(conn, clock, 1)
    noted = _reads_noted(monkeypatch, clock)

    for _ in range(9):
        worker.drain(1, threading.Event())
        clock.advance(1900)

    tried = [page for page, _ in noted]
    assert len(tried) == 9
    assert tried.count(page_id(2)) >= 4


@pytest.mark.parametrize(("rpm", "pause", "bad"), [
    (6, 900, 2), (6, 900, 3), (12, 900, 3), (6, 1800, 1)])
def test_an_edit_is_read_however_rare_the_ticks_while_other_bodies_fail(
    conn, fake, monkeypatch: pytest.MonkeyPatch, rpm: float, pause: int, bad: int
) -> None:
    """A read that fails takes the whole of a small bucket, and every failed body is due
    again by the next tick."""
    clock = FakeClock(T0, stop_after=1)
    monkeypatch.setattr(db, "utc_now", lambda: db.stamp(clock.now))
    fake.date = lambda: clock.now
    good = bad + 1
    _queue_of(conn, fake, clock, good)
    runner = runner_for(conn, fake, clock, settings_for(rpm=rpm))

    def ticks(count: int) -> None:
        for _ in range(count):
            run_rounds(runner, clock, 1)
            clock.advance(pause)

    ticks(20)
    assert stored(conn, good)["markdown"].strip() == f"line {good}"
    for n in range(1, good):
        fake.fail(rf"/blocks/{page_id(n)}/children", 504, times=10**9)
        fake.put_page(DS_A, loan(n, db.stamp(clock.now.replace(second=0))))
    ticks(20)
    assert len(_failed_pages(conn)) == bad

    put_body(fake, page_id(good), [block("paragraph", "edited")])
    fake.put_page(DS_A, loan(good, db.stamp(clock.now.replace(second=0))))
    ticks(30)

    assert stored(conn, good)["markdown"].strip() == "edited"


# The most the tries again rest after one request the client sent three times: a sleep of
# the host counts for no more than the longest it takes.
LONGEST_REST = timedelta(seconds=3 * 3 * (REQUEST_S + 1))


def test_a_host_asleep_in_a_read_that_fails_holds_the_tries_again_no_longer_than_a_slow_one(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 2)
    runner = runner_for(conn, fake, clock, settings_for())
    _put_off(conn, clock, 2, 1)
    _page_fails(monkeypatch, runner, clock, TimeoutError("timed out"), 1)
    slow = runner._client._opener.open
    slept: list[int] = []

    def asleep(request, *args, **kwargs):
        if f"/blocks/{page_id(1)}/" in request.full_url and not slept:
            slept.append(1)
            clock.advance(8 * 3600)
        return slow(request, *args, **kwargs)

    monkeypatch.setattr(runner._client._opener, "open", asleep)
    run_rounds(runner, clock, 1)
    assert slept and stored(conn, 2) is None
    woke = clock.now

    while stored(conn, 2) is None and clock.now - woke < timedelta(hours=2):
        run_rounds(runner, clock, 1)

    assert clock.now - woke <= LONGEST_REST + timedelta(seconds=30)


@pytest.mark.parametrize(("path", "takes", "took"), [
    # An answer that comes in pieces, never whole: each try to the end of its time.
    ("/blocks/{}/", REQUEST_S, 91.5),
    # A body read empty, and whether the page is in the trash not answered.
    ("/pages/{}", 10, 31.5),
], ids=["three tries of 30 s", "the look for the trash"])
def test_all_the_time_a_failed_read_took_is_counted_to_its_rest(
    conn, fake, monkeypatch: pytest.MonkeyPatch, path: str, takes: float, took: float
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 2)
    put_body(fake, page_id(1), [])
    runner = runner_for(conn, fake, clock, settings_for())
    _put_off(conn, clock, 2, 1)
    _page_fails(monkeypatch, runner, clock, TimeoutError("timed out"), 1, takes=takes, path=path)
    monkeypatch.setattr(runner._client, "_sleep", clock.advance)
    noted = _reads_noted(monkeypatch, clock)
    run_rounds(runner, clock, 1)
    [(page, seconds)] = noted
    assert page == page_id(1) and took <= seconds <= took + 1
    failed = clock.now

    while stored(conn, 2) is None:
        run_rounds(runner, clock, 1)

    # From the end of the round it failed in, and to the end of one the rest was over in.
    assert 3 * took - 30 <= (clock.now - failed).total_seconds() <= 3 * took + 60


def test_the_hours_a_cut_read_waited_for_the_network_hold_no_try_again(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first page is cut by a network that is gone, and is not served once it is back."""
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 2)
    runner = runner_for(conn, fake, clock, settings_for())
    _put_off(conn, clock, 2, 1)
    real = runner._client._opener.open
    _page_fails(monkeypatch, runner, clock,
                urllib.error.URLError(ConnectionRefusedError(61, "Connection refused")), 1,
                path="/v1/")
    run_rounds(runner, clock, 6 * 120)  # some 6 hours
    assert stored(conn, 2) is None and queued(conn)[page_id(1)]["attempts"] == 3
    monkeypatch.setattr(runner._client._opener, "open", real)
    _page_fails(monkeypatch, runner, clock, TimeoutError("timed out"), 1)
    back = clock.now

    while stored(conn, 2) is None and clock.now - back < timedelta(hours=2):
        run_rounds(runner, clock, 1)

    # 30 s of its own, three times as long after it, and a round.
    assert clock.now - back <= timedelta(seconds=30 + 90 + 30)


def test_a_long_read_that_fails_holds_the_tries_again_for_the_requests_it_took(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Quick requests, but at `rpm` they are the time of the bodies: 4 a minute here."""
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1, 2)
    put_body(fake, page_id(1), [block("paragraph", f"line {n}") for n in range(401)])
    put_body(fake, page_id(2), [block("paragraph", "text 2")])
    worker = worker_for(conn, fake, clock, settings_for(rpm=4))
    _put_off(conn, clock, 2, 1)
    asked = _asked_fail_from(monkeypatch, 5)

    while asked() < 5:
        after(worker, clock, 15)
    failed = clock.now
    while stored(conn, 2) is None:
        after(worker, clock, 15)

    # Five requests are 75 s of the bodies at that rpm.
    assert timedelta(seconds=3 * 75) <= clock.now - failed <= timedelta(seconds=3 * 75 + 30)


def test_a_short_failure_ends_no_longer_wait_of_the_tries_again(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker = _failing_slowly(conn, fake, clock, monkeypatch, 3, 1)
    fake.fail(rf"/v1/blocks/{page_id(3)}/children", 404, times=1000)
    _put_off(conn, clock, 2, 1)
    noted = _reads_noted(monkeypatch, clock)

    worker.drain(60, threading.Event())  # the first fails in 30 s, the third at once
    after(worker, clock, 60)

    assert [page for page, _ in noted] == [page_id(1), page_id(3)]


def test_a_clock_set_back_ends_the_wait_of_the_tries_again(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker = _failing_slowly(conn, fake, clock, monkeypatch, 2, 1)
    _put_off(conn, clock, 2, 1)
    with db.transaction(conn):
        conn.execute("UPDATE body_queue SET not_before = ? WHERE page_id = ?",
                     (db.stamp(clock.now - timedelta(days=2)), page_id(2)))
        conn.execute("UPDATE body_queue SET not_before = ? WHERE page_id = ?",
                     (db.stamp(clock.now - timedelta(days=3)), page_id(1)))
    worker.drain(30, threading.Event())
    assert stored(conn, 2) is None

    clock.now -= timedelta(days=1)
    aged(worker)
    worker.drain(30, threading.Event())

    assert stored(conn, 2)["markdown"] == "text 2\n"


@pytest.mark.parametrize(("how", "cap"), [
    ("5xx", 30 * 60), ("not json", 30 * 60), ("no answer in time", 30 * 60),
    ("refused", 6 * 3600)])
def test_the_wait_of_a_body_not_served_grows_to_half_an_hour_of_a_refused_one_to_six(
    conn, fake, monkeypatch: pytest.MonkeyPatch, how: str, cap: int
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 1)
    worker = worker_for(conn, fake, clock)
    if how == "no answer in time":
        def late(*_args, **_kwargs):
            raise TimeoutError("timed out")
        monkeypatch.setattr(worker._client._opener, "open", late)
    else:
        status, raw = {"5xx": (503, None), "not json": (200, b"<html>"),
                       "refused": (403, None)}[how]
        fake.fail(r"/children", status, times=10**6, raw=raw)
    waits = []
    for _ in range(12):
        after(worker, clock, 15)
        until = datetime.fromisoformat(queued(conn)[page_id(1)]["not_before"])
        waits.append((until - clock.now).total_seconds())
        clock.advance(waits[-1])

    assert waits == [min(cap, 60 * 2**n) for n in range(12)]


@pytest.mark.parametrize("count", [1, 3])
def test_after_hours_of_an_outage_of_blocks_alone_the_bodies_are_read_in_half_an_hour(
    conn, fake, count: int
) -> None:
    """The passes go through all the while, so each page of the queue fails."""
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, count)
    runner = runner_for(conn, fake, clock, settings_for())
    fake.fail(r"/v1/blocks/", 503, times=10**7)
    run_rounds(runner, clock, 4 * 60 * 3)
    assert _failed_pages(conn) == [page_id(n) for n in range(1, count + 1)]
    fake.clear_failures()

    run_rounds(runner, clock, 4 * 32)

    assert queued(conn) == {}


def test_an_answer_that_does_not_come_in_time_is_told_from_no_connection(fake) -> None:
    release = threading.Event()
    fake.hold(r"/children", release)
    client = NotionClient("t", version=NOTION_VERSION, base_url=fake.base_url,
                          sleep=lambda s: None, timeout_s=0.1)
    try:
        with pytest.raises(NotionUnavailable) as late:
            client.block_children(page_id(1))
    finally:
        release.set()
    assert late.value.reached
    nowhere = NotionClient("t", version=NOTION_VERSION, base_url="http://127.0.0.1:9/v1",
                           sleep=lambda s: None)
    with pytest.raises(NotionUnavailable) as refused:
        nowhere.block_children(page_id(1))
    assert not refused.value.reached


# -- the host's clock set back in a stretch --------------------------------------------


@pytest.mark.parametrize("back", [3600, 5])
def test_a_clock_set_back_while_bodies_are_read_makes_the_pause_no_longer(
    conn, fake, monkeypatch: pytest.MonkeyPatch, back: int
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 4)
    runner = runner_for(conn, fake, clock, settings_for())
    real = Reader.page
    asked = []

    def page(self: Reader, block_id: str, cursor: str | None):
        asked.append(block_id)
        clock.advance(-back if len(asked) == 2 else 2)
        return real(self, block_id, cursor)

    monkeypatch.setattr(Reader, "page", page)

    # Three requests of 2 s each; the one in which the clock went back counts as none.
    assert run_rounds(runner, clock, 1) == [15 - 6]
    assert len(asked) == 4


def test_a_clock_set_back_leaves_a_stretch_no_longer_than_asked(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    _queue_of(conn, fake, clock, 30)
    worker = worker_for(conn, fake, clock)
    real = Reader.page
    asked = []

    def page(self: Reader, block_id: str, cursor: str | None):
        asked.append(block_id)
        clock.advance(-3600 if len(asked) == 1 else 5)
        return real(self, block_id, cursor)

    monkeypatch.setattr(Reader, "page", page)

    assert worker.drain(15, threading.Event()) == 0
    assert len(asked) == 1 + 3


# -- the queue and the worker, one rule at a time ------------------------------------


def synced(conn, fake, clock: FakeClock, *pages: int, **settings) -> None:
    """The pages in the fake and in the database, bodies not kept: a queue to fill."""
    for n in pages:
        fake.put_page(DS_A, loan(n))
    run_once(runner_for(conn, fake, clock, settings_for(enabled=False)), clock)


def worker_for(conn, fake, clock, settings: Settings | None = None, *,
               empty: bool = False) -> bodies.Worker:
    """A started worker; its bucket of requests full, as in a process an
    interval old, or with `empty` as a new process has it: a round reads what
    the clock earns from here."""
    worker = bodies.Worker(conn, client_for(fake), settings or settings_for(), clock)
    worker.start()
    worker.notion_answers = True  # as the passes of a tick before it found
    return worker if empty else aged(worker)


def after(worker: bodies.Worker, clock: FakeClock, seconds: float,
          stop: threading.Event | None = None) -> float:
    """A round of `seconds` after as many of the clock: the bucket earned rpm of them."""
    clock.advance(seconds)
    return worker.drain(seconds, stop or threading.Event())


def test_a_body_read_while_its_page_was_queued_anew_is_not_kept_and_stays_queued(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    put_body(fake, page_id(1), [block("paragraph", "old")])
    worker = worker_for(conn, fake, clock, settings_for(rpm=15), empty=True)
    real = Reader.page
    later = db.stamp(clock.now + timedelta(seconds=1))

    def page(self: Reader, block_id: str, cursor: str | None):
        answer = real(self, block_id, cursor)
        # A write through the daemon lands while the body is being read.
        with db.transaction(conn):
            body_queue.edited(conn, page_id(1), later)
        return answer

    monkeypatch.setattr(Reader, "page", page)
    after(worker, clock, 4)  # budget for one body: 15 a minute, 4 s

    assert stored(conn, 1) is None  # Notion may have answered part before the write
    entry = queued(conn)[page_id(1)]
    assert (entry["reason"], entry["queued_at"]) == ("edited", later)


def test_an_edit_queues_the_page_anew_at_once_with_its_count_cleared(conn) -> None:
    conn.execute("INSERT INTO body_queue(page_id, reason, queued_at, not_before, attempts, "
                 "last_error) VALUES ('p1', 'first', '2026-10-17T07:00:00.000Z', "
                 "'2026-10-17T09:00:00.000Z', 3, 'HTTP 404')")

    with db.transaction(conn):
        body_queue.edited(conn, "p1", "2026-10-17T07:05:00.000Z")

    assert queued(conn)["p1"] == {
        "page_id": "p1", "reason": "edited", "queued_at": "2026-10-17T07:05:00.000Z",
        "not_before": None, "attempts": 0, "last_error": None}


def test_a_failed_read_waits_60_then_120_seconds_and_never_more_than_6_hours(
    conn, fake
) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    fake.fail(rf"/v1/blocks/{page_id(1)}/children", 404, times=1000)
    worker = worker_for(conn, fake, clock)

    def drained_wait() -> float:
        worker.drain(15, threading.Event())
        row = queued(conn)[page_id(1)]
        until = datetime.fromisoformat(row["not_before"])
        return (until - clock.now).total_seconds()

    assert drained_wait() == 60
    clock.advance(60)
    assert drained_wait() == 120
    conn.execute("UPDATE body_queue SET attempts = 10")
    clock.advance(120)
    assert drained_wait() == 6 * 3600
    assert queued(conn)[page_id(1)]["attempts"] == 11


def test_a_body_longer_than_its_rounds_budget_is_read_on_in_the_next(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1, 2)
    for n in (1, 2):  # 250 blocks: three requests a body
        put_body(fake, page_id(n), [block("paragraph", f"{n}.{i}") for i in range(250)])
    worker = worker_for(conn, fake, clock, settings_for(rpm=60), empty=True)
    stop = threading.Event()

    after(worker, clock, 1, stop)  # one request allowed: the first of body 1
    assert len(body_gets(fake)) == 1 and stored(conn, 1) is None
    after(worker, clock, 3, stop)  # three: body 1 read on and done, and the first of body 2
    assert len(body_gets(fake)) == 4 and stored(conn, 1) is not None
    after(worker, clock, 2, stop)
    assert len(body_gets(fake)) == 6 and stored(conn, 2) is not None


def _cut_by_no_answer(conn, fake, clock: FakeClock) -> bodies.Worker:
    """Page 1, a body of three requests, read two of them in a round, and the
    third left unanswered in the next: it met a 429."""
    synced(conn, fake, clock, 1)
    put_body(fake, page_id(1), [block("paragraph", f"one {i}") for i in range(250)])
    worker = worker_for(conn, fake, clock, settings_for(rpm=60), empty=True)
    stop = threading.Event()
    after(worker, clock, 2, stop)
    assert len(body_gets(fake)) == 2 and stored(conn, 1) is None
    fake.fail(r"/v1/blocks/.*/children", 429, times=1, retry_after="0")
    after(worker, clock, 1, stop)
    assert stored(conn, 1) is None
    return worker


def test_a_body_cut_by_a_request_with_no_answer_is_read_on_from_that_request(
    conn, fake
) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker = _cut_by_no_answer(conn, fake, clock)
    mark = len(fake.requests)

    after(worker, clock, 1)  # one request: the one that got no answer

    assert len(body_gets(fake, mark)) == 1
    kept, now = stored(conn, 1), live(conn, fake, 1)
    assert (kept["markdown"], kept["body_version"]) == (now["markdown"], now["body_version"])


def test_requests_with_no_answer_do_not_make_a_body_read_on_too_large(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(body_read, "TREE_GETS_MAX", 4)  # the body's three and one
    clock = FakeClock(T0, stop_after=1)
    worker = _cut_by_no_answer(conn, fake, clock)
    fake.fail(r"/v1/blocks/.*/children", 429, times=1, retry_after="0")
    after(worker, clock, 1)  # a second round with no answer
    assert stored(conn, 1) is None

    after(worker, clock, 3)

    kept, now = stored(conn, 1), live(conn, fake, 1)
    assert kept["too_large"] is None
    assert (kept["markdown"], kept["body_version"]) == (now["markdown"], now["body_version"])


def test_a_body_too_large_after_requests_with_no_answer_records_the_ones_answered(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(body_read, "TREE_GETS_MAX", 3)
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    put_body(fake, page_id(1), [block("paragraph", f"{i}") for i in range(350)])  # 4 requests
    worker = worker_for(conn, fake, clock, settings_for(rpm=60), empty=True)
    stop = threading.Event()
    after(worker, clock, 2, stop)  # two answered
    fake.fail(r"/v1/blocks/.*/children", 429, times=1, retry_after="0")
    after(worker, clock, 1, stop)  # the third with no answer
    assert stored(conn, 1) is None

    after(worker, clock, 3, stop)  # the third answered; a fourth is past the bound

    too_large = json.loads(stored(conn, 1)["too_large"])
    assert (too_large["gets"], too_large["gets_max"], too_large["blocks"]) == (3, 3, 300)


def test_a_body_cut_by_no_answer_and_edited_since_is_read_anew_whole(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker = _cut_by_no_answer(conn, fake, clock)
    put_body(fake, page_id(1), [block("paragraph", f"two {i}") for i in range(250)])
    with db.transaction(conn):
        body_queue.edited(conn, page_id(1), db.stamp(clock.now + timedelta(seconds=1)))
    mark = len(fake.requests)

    after(worker, clock, 3)

    assert len(body_gets(fake, mark)) == 3  # from the first request, none kept
    kept, now = stored(conn, 1), live(conn, fake, 1)
    assert kept["markdown"].startswith("two 0\n")
    assert (kept["markdown"], kept["body_version"]) == (now["markdown"], now["body_version"])


def test_a_new_worker_reads_a_body_cut_by_no_answer_from_the_start(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    _cut_by_no_answer(conn, fake, clock)
    worker = worker_for(conn, fake, clock, settings_for(rpm=60), empty=True)  # a new process
    mark = len(fake.requests)

    after(worker, clock, 3)

    assert len(body_gets(fake, mark)) == 3
    kept, now = stored(conn, 1), live(conn, fake, 1)
    assert (kept["markdown"], kept["body_version"]) == (now["markdown"], now["body_version"])


def test_pauses_too_short_for_one_request_add_up_to_one(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    put_body(fake, page_id(1), [block("paragraph", "slow")])
    worker = worker_for(conn, fake, clock, settings_for(rpm=2), empty=True)
    stop = threading.Event()

    after(worker, clock, 15, stop)  # half a request: none sent
    assert body_gets(fake) == [] and stored(conn, 1) is None
    after(worker, clock, 15, stop)  # the second half: the one request the body takes
    assert len(body_gets(fake)) == 1 and stored(conn, 1) is not None


def test_a_round_with_nothing_to_read_saves_no_more_than_one_request(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1, 2, 3)
    for n in (1, 2, 3):  # one request a body
        put_body(fake, page_id(n), [block("paragraph", f"body {n}")])
    worker = worker_for(conn, fake, clock, settings_for(rpm=60))
    with db.transaction(conn):  # nothing due for the first rounds: six failures behind each
        conn.execute("UPDATE body_queue SET attempts = 6, not_before = ?",
                     (db.stamp(clock.now + timedelta(hours=1)),))
    stop = threading.Event()
    for _ in range(3):
        after(worker, clock, 10, stop)  # ten requests each, none spent
    with db.transaction(conn):
        conn.execute("UPDATE body_queue SET attempts = 0, not_before = NULL")

    after(worker, clock, 1, stop)  # one request of its own, and at most one saved
    assert len(body_gets(fake)) == 2  # not the thirty unspent


def test_requests_up_the_pages_above_an_emptied_body_count_against_rpm(conn, fake) -> None:
    """The pages above a body read empty are read by id, past the round's
    budget; what they took over it is owed by the rounds after."""
    chain = [page_id(n) for n in range(610, 616)]  # the topmost first, CHILD last
    fake.put_loose_page(loose_page(610))
    for above, n in zip(chain, range(611, 616), strict=False):
        fake.put_loose_page(loose_page(n), {"type": "page_id", "page_id": above})
    for n in range(620, 630):
        fake.put_loose_page(loose_page(n))
        put_body(fake, page_id(n), [block("paragraph", f"filler {n}")])
    put_body(fake, chain[-1], [block("paragraph", "kept text")])
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    fake.trash(chain[0])  # every page under it in the trash: each one is read
    put_body(fake, chain[-1], [])
    clock.advance(bodies.SWEEP_S + 60)  # every body read again by the sweep of bodies
    worker = worker_for(conn, fake, clock, settings_for(rpm=60), empty=True)
    mark = len(fake.requests)

    for _ in range(20):  # twenty rounds of a second: twenty requests at 60 a minute
        after(worker, clock, 1)

    assert len(page_gets(fake, mark)) >= 6  # the emptied body was read, its pages above too
    assert len(body_gets(fake, mark)) + len(page_gets(fake, mark)) <= 20 + 1


def test_a_round_that_fails_part_way_carries_nothing(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    put_body(fake, page_id(1), [block("paragraph", "text")])
    worker = worker_for(conn, fake, clock, settings_for(rpm=2), empty=True)
    stop = threading.Event()
    after(worker, clock, 15, stop)  # half a request, carried
    real = worker._next

    def failing(*_args: object):
        monkeypatch.setattr(worker, "_next", real)
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(worker, "_next", failing)
    with pytest.raises(sqlite3.OperationalError):
        after(worker, clock, 15, stop)  # the half carried and a half of its own, then a failure

    after(worker, clock, 15, stop)  # half a request again: what was carried went with the failure
    assert body_gets(fake) == []


@pytest.mark.parametrize("meanwhile", ["edited", "gone"])
def test_a_body_left_under_way_is_not_read_on_once_its_queuing_changed(
    conn, fake, meanwhile: str
) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    put_body(fake, page_id(1), [block("paragraph", f"1.{i}") for i in range(250)])
    worker = worker_for(conn, fake, clock, settings_for(rpm=60), empty=True)
    stop = threading.Event()
    after(worker, clock, 1, stop)  # the first of three requests
    if meanwhile == "edited":
        with db.transaction(conn):
            body_queue.edited(conn, page_id(1), db.stamp(clock.now + timedelta(seconds=1)))
    else:
        write.mark_gone(conn, LOANS, [page_id(1)], db.stamp(clock.now))

    after(worker, clock, 10, stop)

    gets = body_gets(fake)
    if meanwhile == "edited":  # read anew from its first page of children
        assert len(gets) == 4 and stored(conn, 1) is not None and queued(conn) == {}
    else:
        assert len(gets) == 1 and stored(conn, 1) is None


def test_a_stop_ends_the_round_before_any_body(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    worker = worker_for(conn, fake, clock)
    stop = threading.Event()
    stop.set()

    assert worker.drain(15, stop) == 15
    assert body_gets(fake) == [] and set(queued(conn)) == {page_id(1)}


def test_no_body_is_begun_past_the_end_of_the_pause(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, *range(1, 6))
    stepping = FakeClock(T0, step=10, stop_after=1)
    stepping.now = clock.now
    worker = worker_for(conn, fake, stepping)

    assert worker.drain(30, threading.Event()) == 0
    assert 0 < len(body_gets(fake)) < 5


def test_a_second_start_queues_none_of_the_bodies_already_read(conn, fake) -> None:
    fake.put_page(DS_A, loan(1))
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    assert stored(conn, 1) is not None and queued(conn) == {}

    runner_for(conn, fake, clock, settings_for())

    assert queued(conn) == {}


def test_a_page_back_from_gone_is_queued_even_at_the_same_edit_time(conn, fake) -> None:
    fake.put_page(DS_A, loan(1))
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    conn.execute("UPDATE pages SET gone_at = ?", (db.stamp(clock.now),))
    row = conn.execute("SELECT props_json, version FROM pages").fetchone()

    upsert_one(conn, LOANS, fake.page(page_id(1)), json.loads(row["props_json"]),
               row["version"], None, db.stamp(clock.now), keep_body=True,
               fetched_at="9999-12-31T00:00:00.000Z")

    assert queued(conn)[page_id(1)]["reason"] == "edited"


def test_a_gone_page_has_no_body_read(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    worker = worker_for(conn, fake, clock)
    conn.execute("UPDATE pages SET gone_at = ?", (db.stamp(clock.now),))

    worker.drain(15, threading.Event())

    assert body_gets(fake) == [] and stored(conn, 1) is None


@pytest.mark.parametrize("waits", [False, True])
def test_a_body_never_served_does_not_hold_the_others_where_a_full_pass_waits(
    conn, fake, waits: bool
) -> None:
    """One collection alone: its full pass failed in a way that waits for the next full
    tick, the passes of edits go through. Notion answers, so the body it never serves is
    that page's own failure, and the bodies after it are read."""
    for n in range(1, 6):
        fake.put_page(DS_A, loan(n, edited=f"2026-10-16T10:0{n}:00.000Z"))
        put_body(fake, page_id(n), [block("paragraph", f"text {n}")])
    settings = settings_for(LOANS)
    settings = replace(settings, sync=replace(
        settings.sync, exclude=(*settings.sync.exclude, db.PAGES)))
    fake.fail(rf"/blocks/{page_id(5)}/children", 504, times=10**9)
    clock = FakeClock(T0)
    runner = runner_for(conn, fake, clock, settings)
    runner.tick()
    if waits:
        fake.fail(r"/query", 400, times=1, code="validation_error")
        clock.advance(settings.sync.full_interval_s)
        assert runner.tick() == "full"

    for _ in range(40):
        clock.advance(15)
        assert runner.tick() == "incremental"
        runner._bodies.drain(15, clock.stop)

    assert {row[0] for row in conn.execute("SELECT page_id FROM bodies")} == {
        page_id(n) for n in range(1, 5)}
    error = conn.execute("SELECT full_error FROM sync_state WHERE collection = 'loans'").fetchone()
    assert (error[0] is not None) is waits  # the collection is said to fail all the same


def test_a_collection_whose_edits_wait_says_nothing_of_whether_notion_answers(
    conn, fake
) -> None:
    """Its pass of edits was not given whole and waits for the full tick: the ticks between
    send no request, so a body not served may be Notion down, not a failure of its page."""
    settings = settings_for(LOANS)
    settings = replace(settings, sync=replace(
        settings.sync, exclude=(*settings.sync.exclude, db.PAGES)))
    clock = FakeClock(T0)
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [block("paragraph", "text 1")])
    runner = runner_for(conn, fake, clock, settings)
    runner.tick()
    for n in range(2, 7):
        fake.put_page(DS_A, loan(n, edited=db.stamp(clock.now)))
    fake.limit_results(DS_A, 3)
    clock.advance(15)
    runner.tick()  # cut: from here on it waits
    fake.fail(r"/children", 503, times=10**9)

    for _ in range(4):
        clock.advance(15)
        mark = len(fake.requests)
        assert runner.tick() == "incremental" and len(fake.requests) == mark
        runner._bodies.drain(15, clock.stop)

    assert body_gets(fake) != [] and _failed_pages(conn) == []


def test_a_body_notion_answers_incomplete_waits_its_turn_and_the_next_is_read(
    conn, fake
) -> None:
    clock = FakeClock(T0, stop_after=1)
    fake.put_page(DS_A, loan(1, edited="2026-10-16T10:02:00.000Z"))  # the head
    fake.put_page(DS_A, loan(2))
    synced(conn, fake, clock)
    put_body(fake, page_id(1), [block("paragraph", f"1.{i}") for i in range(150)])
    put_body(fake, page_id(2), [block("paragraph", "whole")])
    fake.drop_next_cursor()  # page 1 says has_more with no cursor: never whole
    worker = worker_for(conn, fake, clock)

    worker.drain(15, threading.Event())

    assert stored(conn, 2)["markdown"] == "whole\n"
    entry = queued(conn)[page_id(1)]
    assert entry["attempts"] == 1 and "incomplete" in entry["last_error"]
    assert entry["not_before"] > db.stamp(clock.now)
    assert stored(conn, 1) is None


def test_a_read_that_fails_after_its_page_was_queued_anew_writes_nothing_of_it(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    put_body(fake, page_id(1), [block("paragraph", "old")])
    worker = worker_for(conn, fake, clock, settings_for(rpm=12), empty=True)  # 3 a round
    after(worker, clock, 15)
    assert stored(conn, 1)["error"] is None
    with db.transaction(conn):
        body_queue.edited(conn, page_id(1), db.stamp(clock.now))
    fake.fail(rf"/v1/blocks/{page_id(1)}/children", 404, times=2)
    mark = len(fake.requests)
    real = Reader.page
    later = db.stamp(clock.now + timedelta(seconds=1))

    def page(self: Reader, block_id: str, cursor: str | None):
        # A write through the daemon lands while the body is being read.
        with db.transaction(conn):
            body_queue.edited(conn, page_id(1), later)
        return real(self, block_id, cursor)

    monkeypatch.setattr(Reader, "page", page)
    after(worker, clock, 15)

    assert len(body_gets(fake, mark)) == 2  # not found, and once more: the read failed
    assert stored(conn, 1)["error"] is None
    entry = queued(conn)[page_id(1)]
    assert (entry["queued_at"], entry["attempts"], entry["last_error"],
            entry["not_before"]) == (later, 0, None, None)


def test_a_body_longer_than_the_pause_lets_each_tick_through_and_is_read_whole(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 39 toggles, each with a child: the page and each toggle, 40 requests.
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [block("toggle", f"t{i}", children=[block("paragraph", f"c{i}")])
                                for i in range(39)])
    clock = FakeClock(T0, stop_after=1)
    # 15 requests a bucket, 5 s of them at 3 a second: less than the pause.
    runner = runner_for(conn, fake, clock, settings_for(rpm=60))
    real = Reader.page

    def page(self: Reader, block_id: str, cursor: str | None):
        clock.advance(1)  # a request to Notion takes a second
        return real(self, block_id, cursor)

    monkeypatch.setattr(Reader, "page", page)
    ticks: list[datetime] = []
    real_tick = Runner.tick

    def tick(self: Runner):
        ticks.append(clock.now)
        return real_tick(self)

    monkeypatch.setattr(Runner, "tick", tick)
    stop = threading.Event()

    def sleep(seconds: float) -> None:
        clock.now += timedelta(seconds=seconds)
        if stored(conn, 1) is not None or len(ticks) > 10:
            stop.set()

    runner._sleep = sleep
    runner.run(stop)

    assert stored(conn, 1)["markdown"] == live(conn, fake, 1)["markdown"]
    assert len(body_gets(fake)) == 40 + 40  # the sync's read once, and the live one
    gaps = [(b - a).total_seconds() for a, b in itertools.pairwise(ticks)]
    assert len(ticks) >= 3 and max(gaps) <= 15 + 1  # late by one request at most


# -- the bucket of requests: bodies get time after every tick ------------------------


def ticks_take(monkeypatch: pytest.MonkeyPatch, clock: FakeClock, seconds: float) -> None:
    """Each tick of properties takes `seconds` of the clock."""
    real_tick = Runner.tick

    def tick(self: Runner):
        clock.advance(seconds)
        return real_tick(self)

    monkeypatch.setattr(Runner, "tick", tick)


def run_rounds(runner: Runner, clock: FakeClock, rounds: int) -> list[float]:
    """`rounds` ticks of the loop, each with the pause after it; the sleeps."""
    stop = threading.Event()
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.advance(seconds)
        if len(sleeps) >= rounds:
            stop.set()

    runner._sleep = sleep
    runner.run(stop)
    return sleeps


def test_an_edited_body_is_read_when_each_tick_takes_longer_than_the_interval(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tick of 20 s at an interval of 15 leaves no pause before the next: the
    bodies still get a stretch of their own after each tick."""
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [block("paragraph", "first")])
    clock = FakeClock(T0, stop_after=1)
    runner = runner_for(conn, fake, clock, settings_for(rpm=60))
    run_once(runner, clock)
    assert "first" in stored(conn, 1)["markdown"]

    ticks_take(monkeypatch, clock, 20)
    fake.put_page(DS_A, loan(1, edited="2026-10-17T06:59:00.000Z"))
    put_body(fake, page_id(1), [block("paragraph", "second")])
    run_rounds(runner, clock, 3)

    assert "second" in stored(conn, 1)["markdown"]
    assert queued(conn) == {}


def test_bodies_spend_no_more_than_rpm_over_a_long_run_of_slow_ticks(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(1, 81):  # one request a body
        fake.put_page(DS_A, loan(n))
        put_body(fake, page_id(n), [block("paragraph", f"line {n}")])
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for(enabled=False)), clock)
    settings = settings_for(rpm=12)  # 3 requests an interval of 15 s: the cap
    runner = runner_for(conn, fake, clock, settings)
    ticks_take(monkeypatch, clock, 20)
    began = clock.now
    mark = len(fake.requests)

    run_rounds(runner, clock, 20)

    spent = len(body_gets(fake, mark))
    window = (clock.now - began).total_seconds()
    cap = 12 * 15 / 60
    assert spent <= 12 * window / 60 + cap
    assert spent >= 20 * 2  # every round read some, though none had a pause


def test_a_new_worker_reads_no_body_before_time_has_passed(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    put_body(fake, page_id(1), [block("paragraph", "later")])
    worker = worker_for(conn, fake, clock, settings_for(rpm=60), empty=True)

    worker.drain(60, threading.Event())

    assert body_gets(fake) == [] and stored(conn, 1) is None


def test_restarts_in_a_row_spend_no_more_than_rpm(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, *range(1, 101))
    for n in range(1, 101):  # one request a body, more than the restarts may read
        put_body(fake, page_id(n), [block("paragraph", f"line {n}")])
    mark = len(fake.requests)
    began = clock.now

    for _ in range(5):  # a process lives 10 s, and the next starts at once
        worker = worker_for(conn, fake, clock, settings_for(rpm=60), empty=True)
        after(worker, clock, 10)

    window = (clock.now - began).total_seconds()
    earned = 60 * window / 60
    assert earned <= len(body_gets(fake, mark)) <= earned + 60 * 15 / 60


def test_a_debt_is_paid_before_any_body_is_read(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    put_body(fake, page_id(1), [block("paragraph", "owed")])
    worker = worker_for(conn, fake, clock, settings_for(rpm=60), empty=True)
    worker._carried = -3.0  # three requests spent past a round's budget
    stop = threading.Event()

    after(worker, clock, 2, stop)  # two requests earned: one still owed
    assert body_gets(fake) == []
    after(worker, clock, 2, stop)  # the debt paid, one request to spend
    assert len(body_gets(fake)) == 1 and stored(conn, 1) is not None


def body_requests_take(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, seconds: float
) -> None:
    """Each body request takes `seconds` of the clock."""
    real = Reader.page

    def page(self: Reader, block_id: str, cursor: str | None):
        clock.advance(seconds)
        return real(self, block_id, cursor)

    monkeypatch.setattr(Reader, "page", page)


def before_a_429(conn, fake, clock: FakeClock, *, pages: int, rps: float = 3) -> Runner:
    """A runner at `rpm` 60 whose next tick meets a 429 that asks for 30 s, its
    bucket of requests full: the backoff makes the pause after it 120 s. Of the
    bodies of `pages`, one request each, a first round has read 15."""
    for n in range(1, pages + 1):
        fake.put_page(DS_A, loan(n))
        put_body(fake, page_id(n), [block("paragraph", f"line {n}")])
    settings = settings_for(rpm=60)
    settings = replace(settings, sync=replace(settings.sync, rps=rps))
    runner = runner_for(conn, fake, clock, settings)
    run_once(runner, clock)
    clock.advance(15)
    fake.fail(r"/query$", 429, times=1, retry_after="30")
    return runner


def to_the_next_tick(
    monkeypatch: pytest.MonkeyPatch, runner: Runner, clock: FakeClock, fake: FakeNotion
) -> tuple[float, list[tuple[float, int]]]:
    """One tick of the loop and all that comes before the next: the seconds from
    tick to tick, and each sleep with the body requests sent before it."""
    stop = threading.Event()
    mark = len(fake.requests)
    ticks: list[datetime] = []
    sleeps: list[tuple[float, int]] = []
    real_tick = Runner.tick

    def tick(self: Runner):
        ticks.append(clock.now)
        if len(ticks) == 2:
            stop.set()
            return "incremental"
        return real_tick(self)

    def sleep(seconds: float) -> None:
        sleeps.append((seconds, len(body_gets(fake, mark))))
        assert len(sleeps) < 100, "the next tick never comes"
        clock.advance(seconds)

    monkeypatch.setattr(Runner, "tick", tick)
    runner._sleep = sleep
    runner.run(stop)
    return (ticks[1] - ticks[0]).total_seconds(), sleeps


def test_no_body_is_asked_for_while_notion_asks_to_wait_after_a_429(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    runner = before_a_429(conn, fake, clock, pages=40)
    assert queued(conn)

    _pause, sleeps = to_the_next_tick(monkeypatch, runner, clock, fake)

    assert sleeps[0] == (30, 0)  # the wait Notion asked for, and no body asked meanwhile
    assert sleeps[-1][1] > 0  # read after it
    # The pause of the backoff in all, the wait Notion asked for part of it.
    assert sum(seconds for seconds, _ in sleeps) == runner.backoff.interval() == 120


@pytest.mark.parametrize("request_s", [0, 0.5])
def test_bodies_are_read_at_rpm_through_the_long_pause_after_a_429(
    conn, fake, monkeypatch: pytest.MonkeyPatch, request_s: float
) -> None:
    clock = FakeClock(T0, stop_after=1)
    runner = before_a_429(conn, fake, clock, pages=150)
    body_requests_take(monkeypatch, clock, request_s)
    mark = len(fake.requests)

    pause, _sleeps = to_the_next_tick(monkeypatch, runner, clock, fake)

    earned = 60 * (120 - 30) / 60
    bucket = 60 * 15 / 60
    assert earned <= len(body_gets(fake, mark)) <= earned + bucket
    assert pause == 120  # the next tick is no later for it


def test_the_pause_after_a_429_with_no_body_to_read_is_as_long(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    runner = before_a_429(conn, fake, clock, pages=1)
    assert queued(conn) == {}
    mark = len(fake.requests)

    pause, sleeps = to_the_next_tick(monkeypatch, runner, clock, fake)

    assert pause == sum(seconds for seconds, _ in sleeps) == 120
    assert body_gets(fake, mark) == []


def test_a_stop_between_two_stretches_of_a_long_pause_ends_it(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    runner = before_a_429(conn, fake, clock, pages=150)
    mark = len(fake.requests)
    stop = threading.Event()
    sleeps: list[tuple[float, int]] = []

    def sleep(seconds: float) -> None:
        sleeps.append((seconds, len(body_gets(fake, mark))))
        clock.advance(seconds)
        if len(sleeps) == 2:
            stop.set()  # SIGTERM after the first stretch

    runner._sleep = sleep
    runner.run(stop)

    assert sleeps == [(30, 0), (15, 15)]  # nothing slept after the stop
    assert len(body_gets(fake, mark)) == 15  # nor asked for


def test_a_body_request_told_to_wait_holds_the_next_stretch_as_long(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 429 on a body request asks for more than the interval: the
    next body request of the same pause comes no sooner."""
    clock = FakeClock(T0, stop_after=1)
    runner = before_a_429(conn, fake, clock, pages=150)
    fake.fail(r"/v1/blocks/.*/children", 429, times=1, retry_after="40")
    real = Reader.page
    asked: list[datetime] = []

    def page(self: Reader, block_id: str, cursor: str | None):
        asked.append(clock.now)
        return real(self, block_id, cursor)

    monkeypatch.setattr(Reader, "page", page)
    pause, _sleeps = to_the_next_tick(monkeypatch, runner, clock, fake)

    assert (asked[1] - asked[0]).total_seconds() == 40
    assert pause == 120


def test_a_body_request_told_to_wait_past_the_pause_makes_it_as_much_longer(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    runner = before_a_429(conn, fake, clock, pages=150)
    body_requests_take(monkeypatch, clock, 0.5)
    # Four stretches of 15 requests, then a 429 with 29.5 s of the pause left.
    fake.fail(r"/v1/blocks/.*/children", 429, times=1, retry_after="40", after=60)
    mark = len(fake.requests)

    pause, _sleeps = to_the_next_tick(monkeypatch, runner, clock, fake)

    assert len(body_gets(fake, mark)) == 60 + 1  # it was met, and nothing asked after
    assert pause == 120 - 29.5 + 40


def before_a_body_429(conn, fake, clock: FakeClock, *, times: int, retry_after: str,
                      let: int = 0, blocks: int = 1) -> Runner:
    """A runner at `rpm` 60 whose next tick, clean, queues one body of `blocks`; its
    requests past the first `let` are answered 429 with `retry_after`, `times` of
    them. Its client waits on `clock`, as the daemon's waits for real."""
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [block("paragraph", f"line {i}") for i in range(blocks)])
    client = NotionClient("t", version=NOTION_VERSION, base_url=fake.base_url,
                          sleep=clock.advance, clock=clock.seconds)
    runner = Runner(conn, client, settings_for(rpm=60), clock=clock, sleep=clock.sleep)
    clock.advance(15)
    runner.start()
    run_once(runner, clock)
    assert queued(conn) == {} and not runner.backoff.active
    clock.advance(15)
    fake.put_page(DS_A, loan(1, db.stamp(clock.now - timedelta(seconds=90))))
    fake.fail(r"/v1/blocks/.*/children", 429, times=times, retry_after=retry_after, after=let)
    return runner


@pytest.mark.parametrize(("waited", "times"), [
    (290, 1),  # the client waited it all before the repeat
    (100, 1),  # a part of it
    (290, 3),  # the last attempt of three, which nobody repeats
])
def test_the_bodies_wait_for_what_is_left_of_a_wait_and_no_longer(
    conn, fake, waited: int, times: int
) -> None:
    """However much of it the client waited in the pass, the first body is asked for as
    the wait of the last 429 ends."""
    clock = FakeClock(T0, stop_after=1)
    runner = before_a_body_429(conn, fake, clock, times=0, retry_after="0")
    fake.fail(r"/query$", 429, times=times, retry_after="290")
    runner._client._sleep = lambda s: clock.advance(min(s, waited))
    met: list[datetime] = []
    read: list[datetime] = []
    real = NotionClient._send

    def send(self: NotionClient, *args):
        if "/children" in args[1]:
            read.append(clock.now)
            clock.stop.set()
        try:
            return real(self, *args)
        except Exception:
            met.append(clock.now)
            raise

    clock.stop, clock.stop_after = threading.Event(), None
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(NotionClient, "_send", send)
        runner.run(clock.stop)

    assert len(met) == times and len(read) == 1
    # The requests of the pass after the wait are kept apart by the rate.
    assert (read[0] - met[-1]).total_seconds() == pytest.approx(290, abs=3)


def test_a_429_met_by_a_body_request_slows_the_sync_as_one_met_by_a_pass(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    runner = before_a_body_429(conn, fake, clock, times=1, retry_after="1")

    pause, _sleeps = to_the_next_tick(monkeypatch, runner, clock, fake)

    assert runner._client.stats().http_429 == 1
    assert (runner.backoff.active, runner.backoff.interval()) == (True, 120)
    assert pause == pytest.approx(120)


def test_no_pass_begins_before_the_wait_a_body_request_was_told_is_over(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    runner = before_a_body_429(conn, fake, clock, times=1, retry_after="200")
    real = NotionClient._send
    told: list[datetime] = []

    def send(self: NotionClient, *args):
        try:
            return real(self, *args)
        finally:
            if "/children" in args[1]:
                told.append(clock.now)

    monkeypatch.setattr(NotionClient, "_send", send)
    to_the_next_tick(monkeypatch, runner, clock, fake)

    assert runner._client.stats().http_429 == 1
    assert (clock.now - told[-1]).total_seconds() == pytest.approx(200)


def test_a_host_clock_set_back_in_a_tick_makes_the_pause_after_a_body_429_no_longer(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    runner = before_a_body_429(conn, fake, clock, times=1, retry_after="1")
    real_tick = Runner.tick
    ended: list[datetime] = []

    def tick(self: Runner):
        kind = real_tick(self)
        clock.advance(-100)
        # The client's clock is monotonic: it is not set back.
        runner._client._clock = lambda: clock.now.timestamp() + 100
        ended.append(clock.now)
        return kind

    monkeypatch.setattr(Runner, "tick", tick)
    to_the_next_tick(monkeypatch, runner, clock, fake)

    assert runner._client.stats().http_429 == 1
    assert runner.backoff.interval() == 120
    # The interval, and the body request before it: with the clock behind the
    # tick's start, the time since is not known and counts as none.
    assert (clock.now - ended[0]).total_seconds() <= 120 + 1


@pytest.mark.parametrize(("retry_after", "asked", "longest"), [
    ("300", 1, 300 + 20),  # one wait, the stretch and one request more
    ("40", 3, 1 + 3 * 40),  # after the tick, then 40 and 80 s on
])
def test_a_429_on_every_body_request_holds_the_next_pass_for_one_wait(
    conn, fake, monkeypatch: pytest.MonkeyPatch, retry_after: str, asked: int, longest: float
) -> None:
    """One body request a stretch, never sent again in place."""
    clock = FakeClock(T0, stop_after=1)
    runner = before_a_body_429(conn, fake, clock, times=100, retry_after=retry_after)
    mark = len(fake.requests)

    pause, _sleeps = to_the_next_tick(monkeypatch, runner, clock, fake)

    assert len(body_gets(fake, mark)) == runner._client.stats().http_429 == asked
    assert pause <= longest + 1e-3


def test_a_429_late_in_a_long_pause_makes_it_longer_by_one_wait_at_most(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The backoff grown to its cap: a pause of 480 s, every body request in it told
    to wait 300 s. The second is told so with 180 s of the pause left."""
    clock = FakeClock(T0, stop_after=1)
    runner = before_a_body_429(conn, fake, clock, times=100, retry_after="300")
    for _ in range(3):
        runner.backoff.on_429(clock.now.timestamp())
    assert runner.backoff.interval() == 480

    pause, _sleeps = to_the_next_tick(monkeypatch, runner, clock, fake)

    assert runner._client.stats().http_429 == 2
    assert 600 <= pause <= 480 + 300


def test_a_429_of_a_pass_and_one_of_the_bodies_after_it_are_one_step_of_the_backoff(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The interval grows once; the clean minutes count from the later of the two."""
    clock = FakeClock(T0, stop_after=1)
    runner = before_a_429(conn, fake, clock, pages=150)
    ticked = clock.now
    # The pass is told to wait 30 s, a stretch of 15 requests follows; the first
    # request of the next stretch, 45 s after the tick, is told to wait too.
    fake.fail(r"/v1/blocks/.*/children", 429, times=1, retry_after="1", after=15)

    pause, _sleeps = to_the_next_tick(monkeypatch, runner, clock, fake)

    assert runner._client.stats().http_429 == 2
    assert pause == runner.backoff.interval() == 120
    runner.backoff.on_clean(ticked.timestamp() + 45 + 599)
    assert runner.backoff.active
    runner.backoff.on_clean(ticked.timestamp() + 45 + 600)
    assert not runner.backoff.active


def test_a_body_that_met_a_429_is_read_on_from_that_request_with_no_failure_counted(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    runner = before_a_body_429(conn, fake, clock, times=1, retry_after="40", let=1, blocks=250)
    mark = len(fake.requests)
    waiting: list[tuple[int, str | None]] = []

    def drain(self: bodies.Worker, seconds: float, stop: threading.Event) -> float:
        left = real_drain(self, seconds, stop)
        waiting.extend((q["attempts"], q["last_error"]) for q in queued(conn).values())
        return left

    real_drain = bodies.Worker.drain
    monkeypatch.setattr(bodies.Worker, "drain", drain)
    to_the_next_tick(monkeypatch, runner, clock, fake)

    asked = [path for _method, path, *_ in fake.requests[mark:] if "/children" in path]
    assert len(asked) == 4 and asked[1] == asked[2]  # three pages, the second asked twice
    assert len(set(asked)) == 3
    assert waiting == [(0, None)]  # queued as it was after the 429, then read
    kept, now = stored(conn, 1), live(conn, fake, 1)
    assert (kept["markdown"], kept["body_version"]) == (now["markdown"], now["body_version"])


def test_a_long_pause_grows_by_no_bucket_at_each_stretch(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At a request each 4 s a bucket takes 60 s: the second stretch has the 30 s
    left of the pause, not a bucket's time of its own."""
    clock = FakeClock(T0, stop_after=1)
    runner = before_a_429(conn, fake, clock, pages=60, rps=0.25)
    body_requests_take(monkeypatch, clock, 4)

    pause, _sleeps = to_the_next_tick(monkeypatch, runner, clock, fake)

    assert 120 <= pause <= 120 + 4  # late by the request under way at most


def test_a_stop_in_the_wait_notion_asked_for_reads_no_body(conn, fake) -> None:
    for n in range(1, 41):
        fake.put_page(DS_A, loan(n))
        put_body(fake, page_id(n), [block("paragraph", f"line {n}")])
    clock = FakeClock(T0, stop_after=1)
    runner = runner_for(conn, fake, clock, settings_for(rpm=60))
    run_once(runner, clock)
    clock.advance(15)
    fake.fail(r"/query$", 429, times=1, retry_after="30")
    mark = len(fake.requests)
    stop = threading.Event()
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        stop.set()  # SIGTERM in the wait

    runner._sleep = sleep
    runner.run(stop)

    assert sleeps == [30] and body_gets(fake, mark) == []


def test_a_tick_after_an_idle_stretch_comes_at_once(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing to read: the time the bucket would take is not slept."""
    clock = FakeClock(T0, stop_after=1)
    runner = runner_for(conn, fake, clock, settings_for(rpm=600))  # 50 s of bucket
    ticks_take(monkeypatch, clock, 20)

    assert run_rounds(runner, clock, 3) == [0, 0, 0]


def test_a_stretch_cut_by_time_keeps_its_unspent_requests(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, *range(1, 41))
    for n in range(1, 41):
        put_body(fake, page_id(n), [block("paragraph", f"line {n}")])
    worker = worker_for(conn, fake, clock, settings_for(rpm=60), empty=True)
    real = Reader.page
    slow = [True]

    def page(self: Reader, block_id: str, cursor: str | None):
        if slow[0]:
            clock.advance(2)  # Notion answers in two seconds
        return real(self, block_id, cursor)

    monkeypatch.setattr(Reader, "page", page)
    after(worker, clock, 10)  # ten requests earned, five sent in the ten seconds
    assert len(body_gets(fake)) == 5
    slow[0] = False

    after(worker, clock, 1)  # the five left, and eleven seconds since: the cap

    assert len(body_gets(fake)) == 5 + 15


def test_a_round_that_cannot_reach_notion_keeps_no_more_than_one_request(conn, fake) -> None:
    """A body read empty asks for its page, whether it is in the trash: Notion
    answers that with nothing, and the round ends with its budget unspent."""
    clock = FakeClock(T0, stop_after=1)
    fake.put_page(DS_A, loan(1, edited="2026-10-16T11:00:00.000Z"))  # the freshest
    for n in range(2, 22):
        fake.put_page(DS_A, loan(n))
        put_body(fake, page_id(n), [block("paragraph", f"line {n}")])
    run_once(runner_for(conn, fake, clock, settings_for(enabled=False)), clock)
    worker = worker_for(conn, fake, clock, settings_for(rpm=60), empty=True)
    tries = inspect.signature(NotionClient).parameters["max_retries"].default
    fake.fail(rf"/v1/pages/{page_id(1)}$", 503, times=tries, retry_after="0")
    after(worker, clock, 10)  # body 1 read empty, its page unanswered
    assert stored(conn, 1) is None
    mark = len(fake.requests)

    after(worker, clock, 1)  # one request kept, one earned

    assert len(body_gets(fake, mark)) + len(page_gets(fake, mark)) <= 2


def test_a_stop_ends_the_stretch_of_bodies_under_way(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(1, 21):
        fake.put_page(DS_A, loan(n))
        put_body(fake, page_id(n), [block("paragraph", f"line {n}")])
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for(enabled=False)), clock)
    runner = runner_for(conn, fake, clock, settings_for(rpm=60))
    stop = threading.Event()
    real = Reader.page
    sent: list[str] = []

    def page(self: Reader, block_id: str, cursor: str | None):
        sent.append(block_id)
        if len(sent) == 3:
            stop.set()  # SIGTERM while the third body is read
        return real(self, block_id, cursor)

    monkeypatch.setattr(Reader, "page", page)
    runner._sleep = clock.advance
    runner.run(stop)

    assert len(sent) == 3
    assert len(queued(conn)) == 20 - 3


def test_properties_wait_for_bodies_no_longer_than_the_cap_at_rps(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At 600 a minute and an interval of 15 s the bucket holds 150 requests, at
    3 a second 50 s of them: the tick after waits that long, and a request more."""
    for n in range(1, 201):
        fake.put_page(DS_A, loan(n))
        put_body(fake, page_id(n), [block("paragraph", f"line {n}")])
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for(enabled=False)), clock)
    settings = settings_for(rpm=600)
    runner = runner_for(conn, fake, clock, settings)
    real = Reader.page

    def page(self: Reader, block_id: str, cursor: str | None):
        clock.advance(1)  # a request to Notion takes a second
        return real(self, block_id, cursor)

    monkeypatch.setattr(Reader, "page", page)
    ticks: list[datetime] = []
    real_tick = Runner.tick

    def tick(self: Runner):
        ticks.append(clock.now)
        return real_tick(self)

    monkeypatch.setattr(Runner, "tick", tick)
    run_rounds(runner, clock, 4)

    gaps = [(b - a).total_seconds() for a, b in itertools.pairwise(ticks)]
    cap_s = 600 * 15 / 60 / settings.sync.rps
    assert max(gaps) > 15  # the bodies had more than the pause
    assert max(gaps) <= cap_s + 1


# -- a body goes with its page ---------------------------------------------------------


def kept(conn, fake, clock: FakeClock, *pages: int, settings: Settings | None = None) -> None:
    """The pages in the fake and in the database, each with its body read."""
    for n in pages:
        fake.put_page(DS_A, loan(n))
        put_body(fake, page_id(n), [block("paragraph", f"text {n}")])
    run_once(runner_for(conn, fake, clock, settings or settings_for()), clock)
    assert all(stored(conn, n) is not None for n in pages)


def test_a_page_gone_takes_its_body_and_its_queuing_with_it(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    kept(conn, fake, clock, 1, 2)
    with db.transaction(conn):
        body_queue.edited(conn, page_id(1), db.stamp(clock.now))

    write.mark_gone(conn, LOANS, [page_id(1)], db.stamp(clock.now))

    assert stored(conn, 1) is None and page_id(1) not in queued(conn)
    assert stored(conn, 2) is not None


def test_a_page_that_left_the_window_takes_its_body_and_its_queuing_with_it(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    kept(conn, fake, clock, 1, 2)
    with db.transaction(conn):
        body_queue.edited(conn, page_id(1), db.stamp(clock.now))

    write.prune_ids(conn, LOANS, [page_id(1)], db.stamp(clock.now))

    assert stored(conn, 1) is None and page_id(1) not in queued(conn)
    assert stored(conn, 2) is not None


def test_a_collection_turned_to_bodies_false_has_its_bodies_dropped_at_the_start(
    conn, fake
) -> None:
    clock = FakeClock(T0, stop_after=1)
    for n in (9, 10):
        fake.put_page(DS_B, loan(n))
    kept(conn, fake, clock, 1, settings=settings_for(LOANS, NOTICES))
    assert stored(conn, 9) is not None and stored(conn, 10) is not None
    with db.transaction(conn):
        body_queue.edited(conn, page_id(1), db.stamp(clock.now))
    # Gone under a sync that kept the bodies of gone pages (schema 7 before this).
    conn.execute("UPDATE pages SET gone_at = ? WHERE id = ?", (db.stamp(clock.now), page_id(10)))

    runner_for(conn, fake, clock, settings_for(replace(LOANS, bodies=False), NOTICES))

    assert stored(conn, 1) is None and stored(conn, 10) is None and queued(conn) == {}
    assert stored(conn, 9) is not None


def test_a_page_gone_while_its_body_is_read_gets_no_body(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    put_body(fake, page_id(1), [block("paragraph", "text")])
    worker = worker_for(conn, fake, clock)
    real = Reader.page

    def page(self: Reader, block_id: str, cursor: str | None):
        # A full pass finds the page trashed while its body is being read.
        write.mark_gone(conn, LOANS, [page_id(1)], db.stamp(clock.now))
        return real(self, block_id, cursor)

    monkeypatch.setattr(Reader, "page", page)
    worker.drain(15, threading.Event())

    assert stored(conn, 1) is None and queued(conn) == {}


# -- an edit in the same minute as the read ---------------------------------------------

MINUTE = "2026-10-17T12:00:00.000Z"  # Notion gives last_edited_time to the minute
NOTION_NOON = datetime(2026, 10, 17, 12, 0, tzinfo=UTC)


def same_minute_setup(conn, fake, clock: FakeClock, said: float,
                      rpm: float = 600) -> bodies.Worker:
    """Page 1 edited at 12:00 as Notion says it, its body read with Notion's
    clock at 12:00 + `said` seconds."""
    fake.put_page(DS_A, loan(1, edited=MINUTE))
    synced(conn, fake, clock)
    put_body(fake, page_id(1), [block("paragraph", "first")])
    fake.date = lambda: NOTION_NOON + timedelta(seconds=said)
    clock.now = NOTION_NOON + timedelta(seconds=said)  # the host's clock agrees
    return worker_for(conn, fake, clock, settings_for(rpm=rpm))


def test_an_empty_copy_read_in_the_minute_of_its_edit_is_held_once_text_comes_under_the_trash(
    conn, fake
) -> None:
    """Text added in the minute of the edit leaves `last_edited_time` as the
    empty copy has it; read again after that minute under a page in the trash,
    the body Notion gives empty is held, not kept as the current one."""
    fake.put_loose_page(loose_page(TOP))
    fake.put_loose_page(loose_page(CHILD, edited=MINUTE),
                        {"type": "page_id", "page_id": page_id(TOP)})
    put_body(fake, page_id(CHILD), [])
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock)
    fake.date = lambda: NOTION_NOON + timedelta(seconds=50)
    clock.now = NOTION_NOON + timedelta(seconds=50)
    worker = worker_for(conn, fake, clock)
    worker.drain(15, threading.Event())
    assert stored(conn, CHILD)["markdown"] == ""
    assert queued(conn)[page_id(CHILD)]["reason"] == "same_minute"

    put_body(fake, page_id(CHILD), [block("paragraph", "added text")])
    fake.trash(page_id(TOP))
    clock.advance(12)
    fake.date = lambda: NOTION_NOON + timedelta(seconds=63)
    worker.drain(15, threading.Event())

    assert queued(conn)[page_id(CHILD)]["last_error"] == body_held.held(page_id(TOP))
    assert stored(conn, CHILD)["synced_at"] == "2026-10-17T12:00:48.000Z"  # the copy before


def test_an_empty_copy_queued_after_a_body_write_is_held_under_the_trash(conn, fake) -> None:
    """A body written through the daemon may not move the `last_edited_time` the
    sync has read yet: an empty body read for it under a page in the trash is
    held, not kept over the empty copy."""
    put_family(fake)
    put_body(fake, page_id(CHILD), [])
    clock = FakeClock(T0, stop_after=1)
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    assert stored(conn, CHILD)["markdown"] == ""

    put_body(fake, page_id(CHILD), [block("paragraph", "written text")])
    fake.trash(page_id(TOP))
    clock.advance(60)
    with db.transaction(conn):
        body_queue.refresh(conn, page_id(CHILD), db.stamp(clock.now))
    worker_for(conn, fake, clock).drain(60, threading.Event())

    assert queued(conn)[page_id(CHILD)]["last_error"] == body_held.held(page_id(TOP))


def test_a_body_read_in_the_minute_of_its_edit_is_read_again_after_that_minute(
    conn, fake
) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker = same_minute_setup(conn, fake, clock, said=50)

    worker.drain(15, threading.Event())

    row = stored(conn, 1)
    # Date of the first answer less max(rtt, 2 s): 12:00:50 - 2 s.
    assert (row["markdown"], row["synced_at"]) == ("first\n", "2026-10-17T12:00:48.000Z")
    entry = queued(conn)[page_id(1)]
    assert entry["reason"] == "same_minute" and entry["attempts"] == 0
    # 12:01:00 is 12 s after 12:00:48: so long after now by the host's clock.
    assert entry["not_before"] == db.stamp(clock.now + timedelta(seconds=12))

    # A second edit at 12:00:55 leaves last_edited_time at 12:00.
    put_body(fake, page_id(1), [block("paragraph", "second")])
    worker.drain(15, threading.Event())
    assert stored(conn, 1)["markdown"] == "first\n"  # not due yet

    clock.advance(12)
    fake.date = lambda: NOTION_NOON + timedelta(seconds=63)
    worker.drain(15, threading.Event())

    assert stored(conn, 1)["markdown"] == "second\n"
    assert stored(conn, 1)["synced_at"] == "2026-10-17T12:01:01.000Z"
    assert queued(conn) == {}


def test_a_body_read_after_the_minute_of_its_edit_is_done(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker = same_minute_setup(conn, fake, clock, said=62)

    worker.drain(15, threading.Event())

    assert stored(conn, 1)["synced_at"] == "2026-10-17T12:01:00.000Z"
    assert queued(conn) == {}


def test_a_slow_answer_takes_its_round_trip_off_the_time_of_the_read(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    same_minute_setup(conn, fake, clock, said=58)
    ticks = iter(range(0, 10**6, 5))
    # Every reading of the client's clock is 5 s on: the answer took 5 s.
    slow = NotionClient("synthetic-token-0000", version=NOTION_VERSION,
                        base_url=fake.base_url, sleep=lambda s: None,
                        clock=lambda: float(next(ticks)))
    worker = bodies.Worker(conn, slow, settings_for(), clock)

    after(worker, clock, 15)

    assert stored(conn, 1)["synced_at"] == "2026-10-17T12:00:53.000Z"


def test_a_page_queued_anew_while_read_in_its_minute_stays_edited(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker = same_minute_setup(conn, fake, clock, said=50, rpm=4)  # one request a round
    real = Reader.page
    later = db.stamp(clock.now + timedelta(seconds=1))

    def page(self: Reader, block_id: str, cursor: str | None):
        answer = real(self, block_id, cursor)
        with db.transaction(conn):
            body_queue.edited(conn, page_id(1), later)
        return answer

    monkeypatch.setattr(Reader, "page", page)
    worker.drain(15, threading.Event())

    assert stored(conn, 1) is None
    entry = queued(conn)[page_id(1)]
    assert (entry["reason"], entry["queued_at"], entry["not_before"]) == ("edited", later, None)


def test_the_time_of_a_read_is_that_of_its_first_answer(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker = same_minute_setup(conn, fake, clock, said=0)
    put_body(fake, page_id(1), [block("toggle", "t", children=[block("paragraph", "in")])])
    answers = iter(range(40, 10**6, 30))
    fake.date = lambda: NOTION_NOON + timedelta(seconds=next(answers))  # 12:00:40, 12:01:10

    worker.drain(15, threading.Event())

    assert len(body_gets(fake)) == 2
    assert stored(conn, 1)["synced_at"] == "2026-10-17T12:00:38.000Z"
    assert queued(conn)[page_id(1)]["reason"] == "same_minute"


def test_an_answer_with_no_date_takes_the_hosts_clock_at_the_start_of_the_read(
    conn, fake
) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker = same_minute_setup(conn, fake, clock, said=0)
    fake.date = lambda: "no date at all"

    worker.drain(15, threading.Event())

    assert stored(conn, 1)["synced_at"] == db.stamp(clock.now - timedelta(seconds=2))


def test_a_body_written_through_the_daemon_is_read_before_fresher_edits(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    fake.put_page(DS_A, loan(1))  # the older edit
    fake.put_page(DS_A, loan(2, edited="2026-10-16T11:00:00.000Z"))
    synced(conn, fake, clock)
    for n in (1, 2):
        put_body(fake, page_id(n), [block("paragraph", f"text {n}")])
    worker = worker_for(conn, fake, clock, settings_for(rpm=4))  # one request a round
    with db.transaction(conn):
        conn.execute("INSERT INTO bodies(page_id, render_rev, page_edited_at, synced_at) "
                     "VALUES (?, 1, ?, ?)", (page_id(1), OLD_EDIT, db.stamp(clock.now)))
        body_queue.refresh(conn, page_id(1), db.stamp(clock.now))

    worker.drain(15, threading.Event())

    assert stored(conn, 1)["markdown"] == "text 1\n" and stored(conn, 2) is None
    assert set(queued(conn)) == {page_id(2)}


def test_a_round_puts_the_whole_queue_in_order_once_not_for_each_body(conn, fake) -> None:
    """The last look, of a queue read to its end, finds none. What is asked before each
    body finds its row by a key of its own."""
    clock = FakeClock(T0, stop_after=1)
    pages = range(1, 21)
    synced(conn, fake, clock, *pages)
    for n in pages:
        put_body(fake, page_id(n), [block("paragraph", f"text {n}")])
    worker = worker_for(conn, fake, clock)
    asked: list[str] = []
    conn.set_trace_callback(asked.append)

    worker.drain(60, threading.Event())

    conn.set_trace_callback(None)
    assert [stored(conn, n)["markdown"] for n in pages] == [f"text {n}\n" for n in pages]
    looks = [sql for sql in asked if sql.startswith("SELECT q.page_id")]
    whole = [sql for sql in looks if "CASE WHEN q.reason" in sql]
    assert len(whole) <= 2
    # The first table of each, `q`: the rows the others are looked up by.
    plans = {conn.execute(f"EXPLAIN QUERY PLAN {sql}").fetchone()[3]
             for sql in looks if sql not in whole}
    assert plans == {"SCAN q USING INDEX body_queue_refresh",  # of `refresh` rows alone
                     "SCAN q USING INDEX body_queue_failed",  # of failed ones, in order
                     "SEARCH q USING INDEX sqlite_autoindex_body_queue_1 (page_id=?)"}


def _on_the_first_read(monkeypatch: pytest.MonkeyPatch, act: Callable[[], object]) -> list[str]:
    """Have `act` done while the first body of a round is read; the pages read, in order."""
    real = Reader.page
    read: list[str] = []

    def page(self: Reader, block_id: str, cursor: str | None):
        read.append(block_id)
        if len(read) == 1:
            act()
        return real(self, block_id, cursor)

    monkeypatch.setattr(Reader, "page", page)
    return read


def test_a_body_written_through_the_daemon_in_a_round_is_the_next_one_read(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1, 2, 3, 4)
    worker = worker_for(conn, fake, clock)

    def written() -> None:
        with db.transaction(conn):
            body_queue.refresh(conn, page_id(4), db.stamp(clock.now + timedelta(seconds=1)))

    read = _on_the_first_read(monkeypatch, written)
    worker.drain(60, threading.Event())

    # An empty body is listed twice, one after the other.
    assert read == [page_id(n) for n in (1, 1, 4, 4, 2, 2, 3, 3)]
    assert queued(conn) == {}


def test_a_page_edited_in_a_round_is_read_after_the_pages_the_round_began_with(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The freshest edit, of a page that was not queued, waits for the pages the round
    began with. One of these gone meanwhile is passed by."""
    clock = FakeClock(T0, stop_after=1)
    kept(conn, fake, clock, 1, 2, 3, 4, 9)
    with db.transaction(conn):
        for n in (1, 2, 3, 4):
            body_queue.edited(conn, page_id(n), db.stamp(clock.now))
    worker = worker_for(conn, fake, clock, settings_for(rpm=12))  # three requests a round
    now = db.stamp(clock.now + timedelta(seconds=1))

    def edited() -> None:
        put_body(fake, page_id(9), [block("paragraph", "edited")])
        with db.transaction(conn):
            conn.execute("UPDATE pages SET last_edited_time = ? WHERE id = ?", (now, page_id(9)))
            body_queue.edited(conn, page_id(9), now)
        write.mark_gone(conn, LOANS, [page_id(2)], now)

    read = _on_the_first_read(monkeypatch, edited)
    worker.drain(15, threading.Event())
    # The batch is of three pages, and one of them went: a new one begins with the edit.
    assert read == [page_id(n) for n in (1, 3, 9)]

    after(worker, clock, 60)
    assert read == [page_id(n) for n in (1, 3, 9, 4)]
    assert stored(conn, 9)["markdown"] == "edited\n"
    assert stored(conn, 2) is None and page_id(4) not in queued(conn)


# -- the sweep every 7 days, and a new render ------------------------------------------

WEEK = timedelta(days=7)


def read_at(conn, n: int, moment: datetime) -> None:
    conn.execute("UPDATE bodies SET synced_at = ? WHERE page_id = ?", (db.stamp(moment), page_id(n)))


def test_a_body_read_a_week_ago_is_read_again_and_a_younger_one_not(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    kept(conn, fake, clock, 1, 2)
    read_at(conn, 1, clock.now - WEEK - timedelta(seconds=1))
    read_at(conn, 2, clock.now - WEEK + timedelta(minutes=1))
    put_body(fake, page_id(1), [block("paragraph", "changed below the page")])
    put_body(fake, page_id(2), [block("paragraph", "changed too")])
    worker = worker_for(conn, fake, clock)

    worker.drain(15, threading.Event())

    assert stored(conn, 1)["markdown"] == "changed below the page\n"
    assert stored(conn, 2)["markdown"] == "text 2\n"
    assert queued(conn) == {}


def _looks_for_the_weekly_check(conn: sqlite3.Connection, act: Callable[[], object]) -> int:
    """How many times `act` has the kept bodies looked through for those due."""
    asked: list[str] = []
    conn.set_trace_callback(asked.append)
    act()
    conn.set_trace_callback(None)
    return sum("SELECT b.page_id, 'sweep'" in sql for sql in asked)


def test_the_bodies_due_for_the_weekly_check_are_looked_for_once_an_hour(conn, fake) -> None:
    """Each look reads every body kept, with the lock of the writer held."""
    clock = FakeClock(T0, stop_after=1)
    kept(conn, fake, clock, 1)
    worker = worker_for(conn, fake, clock)

    def three_hours() -> None:
        for _ in range(3 * 240):
            after(worker, clock, 15)

    assert _looks_for_the_weekly_check(conn, three_hours) == 3


def test_a_body_due_within_the_hour_is_read_at_the_next_look_or_the_next_start(
    conn, fake
) -> None:
    clock = FakeClock(T0, stop_after=1)
    kept(conn, fake, clock, 1)
    worker = worker_for(conn, fake, clock)
    after(worker, clock, 15)
    read_at(conn, 1, clock.now - WEEK + timedelta(minutes=10))
    put_body(fake, page_id(1), [block("paragraph", "changed")])

    after(worker, clock, 59 * 60)
    assert stored(conn, 1)["markdown"] == "text 1\n"
    after(worker, clock, 60)
    assert stored(conn, 1)["markdown"] == "changed\n"

    read_at(conn, 1, clock.now - WEEK - timedelta(seconds=1))
    put_body(fake, page_id(1), [block("paragraph", "changed again")])
    worker_for(conn, fake, clock).drain(15, threading.Event())  # a new process
    assert stored(conn, 1)["markdown"] == "changed again\n"


@pytest.mark.parametrize("back", [timedelta(minutes=40), timedelta(days=1)])
def test_a_clock_set_back_puts_off_no_look_for_the_weekly_check(
    conn, fake, back: timedelta
) -> None:
    clock = FakeClock(T0, stop_after=1)
    kept(conn, fake, clock, 1)
    worker = worker_for(conn, fake, clock)

    def rounds(minutes: int) -> None:
        for _ in range(minutes * 4):
            after(worker, clock, 15)

    assert _looks_for_the_weekly_check(conn, lambda: rounds(50)) == 1
    clock.now -= back

    assert _looks_for_the_weekly_check(conn, lambda: rounds(11)) == 1
    assert _looks_for_the_weekly_check(conn, lambda: rounds(1)) == 0


def test_a_look_for_the_weekly_check_that_fails_is_made_again_the_next_round(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    kept(conn, fake, clock, 1)
    read_at(conn, 1, clock.now - WEEK - timedelta(seconds=1))
    put_body(fake, page_id(1), [block("paragraph", "changed")])
    worker = worker_for(conn, fake, clock)

    def full(*_args: object) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(body_queue, "sweep", full)
        with pytest.raises(sqlite3.OperationalError):
            after(worker, clock, 15)
    after(worker, clock, 15)

    assert stored(conn, 1)["markdown"] == "changed\n"


def test_the_sweep_reads_the_longest_unread_first_and_after_any_edit(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    kept(conn, fake, clock, 1, 2, 3)
    read_at(conn, 1, clock.now - 2 * WEEK)
    read_at(conn, 2, clock.now - 3 * WEEK)
    worker = worker_for(conn, fake, clock, settings_for(rpm=4), empty=True)  # one a round
    with db.transaction(conn):
        body_queue.edited(conn, page_id(3), db.stamp(clock.now))
    for n in (1, 2, 3):
        put_body(fake, page_id(n), [block("paragraph", f"new {n}")])
    order = []
    for _ in range(3):
        before = {n: stored(conn, n)["markdown"] for n in (1, 2, 3)}
        after(worker, clock, 15)
        order += [n for n in (1, 2, 3) if stored(conn, n)["markdown"] != before[n]]

    assert order == [3, 2, 1]
    assert queued(conn) == {}


def test_a_new_render_queues_every_body_made_by_an_older_one_at_the_start(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    kept(conn, fake, clock, 1, 2)
    conn.execute("UPDATE bodies SET render_rev = ? WHERE page_id = ?",
                 (1, page_id(1)))

    for _ in range(2):  # a second start adds none
        runner_for(conn, fake, clock, settings_for())

    assert {k: v["reason"] for k, v in queued(conn).items()} == {page_id(1): "render"}
    monkeypatch.setattr(body, "RENDER_REV", body.RENDER_REV + 1)
    runner_for(conn, fake, clock, settings_for())
    assert {k: v["reason"] for k, v in queued(conn).items()} == {
        page_id(1): "render", page_id(2): "render"}


@pytest.mark.parametrize(("markdown", "lossless", "anew"), [
    ("plain\n", 1, False),
    ("**bold**, ~~gone~~ and 1.5\n", 1, False),
    # A block with nothing to read says of what stands under it nothing: a list that starts
    # elsewhere than 1 may; an image, a sub-page and a named file have none.
    ("a\n\n> <!-- notion:synced_block x -->\n\nb\n", 0, True),
    ("<!-- notion:tab x -->\n", 0, True),
    ("<!-- notion:kind_to_come x -->\n", 0, True),
    ("<!-- notion:image x -->\n\n<!-- notion:child_page y -->\n", 0, False),
    ("<!-- notion:child_database x -->\n\n<!-- notion:pdf y --> Plan\n", 0, False),
    # What 0.3 wrote or told otherwise under the same number.
    ("a\\|b\n:-:\n", 1, True),
    ("- **:---**\n", 1, True),
    ("| a |\n| --- |\n| :-: |\n", 0, True),
    ("a\\|b\n\\:-:\n", 1, False),
    ("well :-) and a:-:b\n", 1, False),
    (">\n>\n> - a\n", 0, True),
    ("- a\n\n  >\n  >\n  > ---\n", 0, True),
    ("> a\n>\n> - a\n", 0, False),
    ("[a](file:///x)\n", 1, True),
    ("[a](<JavaScript:x y>)\n", 1, True),
    ("[a](vbscript:x)\n", 1, True),
    ("[a](data:text/plain,x)\n", 1, True),
    ("[a](https://example.com/file:x)\n", 1, False),
    ("[a](https://example.com/" + "a" * 2000 + ")\n", 1, True),
    ("[a](https://example.com/" + "a" * 900 + ")\n", 1, False),
    # Each word of it is short: a space is taken in `<>` alone.
    ("[a](<https://example.com/" + "a " * 1000 + "b>)\n", 1, True),
    ("[a](<https://example.com/" + "a " * 400 + "b>)\n", 1, False),
    ("a\n\n  ```made up\n  x\n  ```\n", 1, True),
    ("```visual basic\nx\n```\n\n````\nx\n````\n", 1, False),
    ("".join(f"{'  ' * n}- x\n\n" for n in range(40)), 1, True),
    ("".join(f"{'  ' * n}- x\n\n" for n in range(39)), 1, False),
    ("0" + "".join(f"**{n}**{n}" for n in range(60)) + "\n", 1, True),
    ("".join(f"**{n}** {n}\n\n" for n in range(60)), 1, False),
    ("a" * 200_001 + "\n", 1, True),
    ("```\n" + ("a" * 99 + "\n\n") * 2100 + "```\n", 1, True),
    (None, None, False),  # kept too large, with no text
    ("text\n\n- a\n\n  1. b\n", 1, True),
    ("1.\n", 1, True),
    ("**a***b*\n", 0, True),
    ("~~a~~b\n", 0, True),
])
def test_of_the_bodies_of_render_4_only_those_render_5_may_write_otherwise_are_read_anew(
    conn, fake, markdown: str | None, lossless: int | None, anew: bool
) -> None:
    clock = FakeClock(T0, stop_after=1)
    kept(conn, fake, clock, 1)
    conn.execute("UPDATE bodies SET markdown = ?, lossless = ?, render_rev = 4", (markdown, lossless))

    for _ in range(2):  # a second start changes nothing more
        runner_for(conn, fake, clock, settings_for())
        assert {k: v["reason"] for k, v in queued(conn).items()} == (
            {page_id(1): "render"} if anew else {})
        assert stored(conn, 1)["render_rev"] == (4 if anew else 5)
        assert stored(conn, 1)["markdown"] == markdown


def test_a_new_render_leaves_a_page_queued_as_edited_as_it_is(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(T0, stop_after=1)
    kept(conn, fake, clock, 1)
    with db.transaction(conn):
        body_queue.edited(conn, page_id(1), db.stamp(clock.now))
    monkeypatch.setattr(body, "RENDER_REV", body.RENDER_REV + 1)

    runner_for(conn, fake, clock, settings_for())

    assert queued(conn)[page_id(1)]["reason"] == "edited"


def test_the_sweep_leaves_a_page_already_queued_as_it_is(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    kept(conn, fake, clock, 1)
    read_at(conn, 1, clock.now - 2 * WEEK)
    later = db.stamp(clock.now + timedelta(hours=1))
    conn.execute("INSERT INTO body_queue(page_id, reason, queued_at, not_before, attempts) "
                 "VALUES (?, 'edited', ?, ?, 6)", (page_id(1), db.stamp(clock.now), later))
    worker = worker_for(conn, fake, clock)
    mark = len(fake.requests)

    worker.drain(15, threading.Event())

    entry = queued(conn)[page_id(1)]
    assert (entry["reason"], entry["not_before"], entry["attempts"]) == ("edited", later, 6)
    assert body_gets(fake, mark) == []


def test_a_date_far_from_the_hosts_clock_is_not_taken_and_the_wait_is_bounded(
    conn, fake
) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker = same_minute_setup(conn, fake, clock, said=0)
    clock.now = T0  # the host's clock: 07:00, hours before the edit at 12:00
    fake.date = lambda: datetime(2020, 1, 1, tzinfo=UTC)  # a cached answer, say

    worker.drain(15, threading.Event())

    assert stored(conn, 1)["synced_at"] == db.stamp(clock.now - timedelta(seconds=2))
    entry = queued(conn)[page_id(1)]
    # Never longer than the minute and the lead taken off: 62 s, not hours.
    assert (entry["reason"], entry["not_before"]) == (
        "same_minute", db.stamp(clock.now + timedelta(seconds=62)))


def test_a_date_without_a_zone_takes_the_hosts_clock(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker = same_minute_setup(conn, fake, clock, said=0)
    fake.date = lambda: "Sat, 17 Oct 2026 07:00:00 -0000"  # parsed as naive

    worker.drain(15, threading.Event())

    assert stored(conn, 1)["synced_at"] == db.stamp(clock.now - timedelta(seconds=2))


def test_a_body_read_in_its_minute_after_failed_tries_starts_its_count_anew(
    conn, fake
) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker = same_minute_setup(conn, fake, clock, said=50)
    conn.execute("UPDATE body_queue SET attempts = 3, last_error = 'HTTP 500'")

    worker.drain(15, threading.Event())

    entry = queued(conn)[page_id(1)]
    assert (entry["reason"], entry["attempts"], entry["last_error"]) == ("same_minute", 0, None)


@pytest.mark.parametrize("edited", ["2026-10-17T12:00:00", "e2"])
def test_a_page_whose_edit_time_is_no_time_has_its_body_read_and_done(
    conn, fake, edited: str, caplog: pytest.LogCaptureFixture
) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    # A row stored before the sync refused such a time (`pages.edited_at`).
    conn.execute("UPDATE pages SET last_edited_time = ? WHERE id = ?", (edited, page_id(1)))
    put_body(fake, page_id(1), [block("paragraph", "text")])
    worker = worker_for(conn, fake, clock)

    worker.drain(15, threading.Event())

    assert stored(conn, 1)["markdown"] == "text\n"
    assert queued(conn) == {}
    assert "last_edited_time" in caplog.text


def body_runs(conn: sqlite3.Connection) -> dict[str, tuple]:
    rows = conn.execute("SELECT * FROM sync_runs WHERE kind = 'bodies'").fetchall()
    return {r["collection"]: (r["started_at"], r["requests"], r["pages_read"], r["ok"])
            for r in rows}


def test_the_requests_spent_on_bodies_are_counted_in_the_hours_row_of_each_collection(
    conn, fake
) -> None:
    clock = FakeClock(T0, stop_after=1)
    fake.put_page(DS_A, loan(1))
    fake.put_page(DS_A, loan(2))
    fake.put_page(DS_B, loan(3))
    run_once(runner_for(conn, fake, clock, settings_for(LOANS, NOTICES, enabled=False)), clock)
    # 250 blocks: three requests; one with a child: two; an empty one read for the
    # first time: one, its page read by id, whether it is under the trash, and, out of it, the
    # body once more: three.
    put_body(fake, page_id(1), [block("paragraph", f"1.{i}") for i in range(250)])
    put_body(fake, page_id(2), [block("bulleted_list_item", "a",
                                      children=[block("paragraph", "b")])])
    worker = worker_for(conn, fake, clock, settings_for(LOANS, NOTICES, rpm=60), empty=True)
    stop = threading.Event()
    mark = len(fake.requests)

    after(worker, clock, 2, stop)  # two requests: body 1 is left under way
    assert body_runs(conn)["loans"][1:3] == (2, 0)
    after(worker, clock, 10, stop)  # the rest of body 1, then bodies 2 and 3

    assert len(body_gets(fake, mark)) == 7
    hour = write.hour_of(db.stamp(clock()))
    assert body_runs(conn) == {"loans": (hour, 5, 2, 1), "notices": (hour, 3, 1, 1)}


def test_a_round_that_sends_no_request_writes_no_row_of_bodies(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    worker = worker_for(conn, fake, clock)

    worker.drain(15, threading.Event())

    assert body_runs(conn) == {}

    # The row is there as soon as a round does send one.
    fake.put_page(DS_A, loan(1))
    run_once(runner_for(conn, fake, clock, settings_for(enabled=False)), clock)
    put_body(fake, page_id(1), [block("paragraph", "text")])
    worker_for(conn, fake, clock).drain(15, threading.Event())

    assert body_runs(conn)["loans"][1:3] == (1, 1)


def test_a_round_across_the_hour_counts_in_the_hour_it_began(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1, 2)
    stepping = FakeClock(T0, step=10, stop_after=1)
    worker = worker_for(conn, fake, stepping)
    stepping.now = T0 - timedelta(seconds=15)  # 06:59:45, ten seconds a reading

    worker.drain(60, threading.Event())

    assert stepping.now > T0  # the round went on past 07:00
    assert body_runs(conn)["loans"][0] == write.hour_of(db.stamp(T0 - timedelta(seconds=15)))


def test_a_429_met_by_a_round_is_counted_in_its_row(conn, fake) -> None:
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    fake.fail(r"/v1/blocks/.*/children", 429, times=1, retry_after="0")
    worker = worker_for(conn, fake, clock)

    worker.drain(15, threading.Event())
    assert stored(conn, 1) is None  # the 429 ended the round
    worker.drain(15, threading.Event())

    assert stored(conn, 1) is not None
    row = conn.execute("SELECT http_429 FROM sync_runs WHERE kind = 'bodies'").fetchone()
    assert row["http_429"] == 1


def test_a_body_found_too_large_at_the_start_of_a_round_is_counted_read(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(body_read, "TREE_GETS_MAX", 100)
    clock = FakeClock(T0, stop_after=1)
    synced(conn, fake, clock, 1)
    # 100 items, each with a child: one request for the items and one a child,
    # 101 in all, past the TREE_GETS_MAX of one read.
    put_body(fake, page_id(1), [block("bulleted_list_item", f"{i}",
                                      children=[block("paragraph", f"{i}.0")])
                                for i in range(100)])
    # 100 requests a bucket: 400 a minute over an interval of 15 s.
    worker = worker_for(conn, fake, clock, settings_for(rpm=400), empty=True)
    stop = threading.Event()

    after(worker, clock, 15, stop)  # the round's budget is spent: under way
    assert body_runs(conn)["loans"][1:3] == (100, 0)
    after(worker, clock, 10, stop)  # no request left to the read: too large at once

    assert json.loads(stored(conn, 1)["too_large"])["gets"] == 100
    assert body_runs(conn)["loans"][1:3] == (100, 1)


def test_the_429s_of_a_round_are_counted_in_the_row_of_the_body_that_met_them(
    conn, fake
) -> None:
    clock = FakeClock(T0, stop_after=1)
    # Read freshest first: 1 (loans), 3 (notices), then 2 (loans).
    fake.put_page(DS_A, loan(1, edited="2026-10-16T12:00:00.000Z"))
    fake.put_page(DS_B, loan(3, edited="2026-10-16T11:00:00.000Z"))
    fake.put_page(DS_A, loan(2))
    run_once(runner_for(conn, fake, clock, settings_for(LOANS, NOTICES, enabled=False)), clock)
    for n in (1, 3):
        fake.fail(rf"/v1/blocks/{page_id(n)}/children", 429, times=1, retry_after="0")
    worker = worker_for(conn, fake, clock, settings_for(LOANS, NOTICES))

    for _ in range(3):  # each 429 ends its round
        worker.drain(15, threading.Event())

    assert all(stored(conn, n) is not None for n in (1, 2, 3))
    rows = conn.execute("SELECT collection, http_429 FROM sync_runs WHERE kind = 'bodies'")
    assert {r["collection"]: r["http_429"] for r in rows} == {"loans": 1, "notices": 1}
