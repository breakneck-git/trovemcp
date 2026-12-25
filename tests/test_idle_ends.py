"""The ends of the passes that found nothing to write: one commit for all of a tick, and
what a reader, a stop, a failure, a killed process and the daemon's thread find of them.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from db_fixtures import host_settings, upsert_one
from fake_notion import FakeNotion
from support import FakeClock, client_for

from trove import db
from trove.catalog import Catalog
from trove.server import Tools
from trove.settings import Settings, Source
from trove.sync import outside, passes, write
from trove.sync.idle_ends import IdleEnds
from trove.sync.runner import Runner

T0 = datetime(2026, 10, 17, 7, 5, tzinfo=UTC)
INTERVAL = 15
SCHEMA = {"title": [], "properties": {
    "Name": {"id": "title", "name": "Name", "type": "title", "title": {}},
    "Fee": {"id": "pts", "name": "Fee", "type": "number", "number": {"format": "number"}}}}
WAL_HEADER, FRAME_HEADER = 32, 24


def ds(n: int) -> str:
    return f"00000000-0000-4000-8000-0000000010{n:02d}"


def collections(count: int) -> list[Source]:
    return [Source(name=f"shelf_{n}", data_source_id=ds(n)) for n in range(count)]


def page(n: int, edited: datetime = T0 - timedelta(days=1)) -> dict:
    return {"id": f"00000000-0000-4000-8000-{n:012d}",
            "created_time": "2026-10-01T09:00:00.000Z",
            "last_edited_time": db.stamp(edited),
            "properties": {"Fee": {"id": "pts", "type": "number", "number": n}}}


class Stand:
    """A sync of `count` collections of one page each, past its first full tick and the
    first pass of the hour of each."""

    def __init__(self, fake: FakeNotion, path: Path, count: int) -> None:
        self.fake, self.path = fake, path
        self.sources = collections(count)
        for n, source in enumerate(self.sources):
            fake.add_source(source.data_source_id, SCHEMA)
            fake.put_page(source.data_source_id, page(n))
        self.clock = FakeClock(T0)
        self.conn = db.open_writer(path)
        settings = host_settings(*self.sources, interval=INTERVAL)
        self.settings: Settings = replace(settings, host=replace(settings.host, db_path=path))
        self.runner = self.started(self.conn)
        self.tick("full")
        self.tick()

    def started(self, conn: sqlite3.Connection) -> Runner:
        client = client_for(self.fake, clock=self.clock.seconds)
        runner = Runner(conn, client, self.settings, clock=self.clock, sleep=self.clock.sleep)
        runner.start()
        return runner

    def tick(self, kind: str = "incremental") -> str:
        """One tick, an interval after the last; its time."""
        self.clock.advance(INTERVAL)
        assert self.runner.tick() == kind
        return db.stamp(self.clock.now)

    def marks(self, column: str = "success_at", path: Path | None = None) -> list:
        """What another connection reads of each collection."""
        with closing(sqlite3.connect(path or self.path)) as reader:
            found = dict(reader.execute(f"SELECT collection, {column} FROM sync_state"))
        return [found[s.name] for s in self.sources]

    def attempt(self, collection: str) -> str:
        """When the last attempt began, as another connection reads it."""
        with closing(sqlite3.connect(self.path)) as reader:
            return reader.execute("SELECT attempt_at FROM sync_state WHERE collection = ?",
                                  (collection,)).fetchone()[0]

    def answer(self, ask: Callable[[Tools], dict]) -> dict:
        catalog = Catalog(self.settings, now=lambda: self.clock.now)
        try:
            return ask(Tools(catalog))
        finally:
            catalog.close()

    def status(self) -> dict:
        return self.answer(lambda tools: tools.inspect_sync())

    def during(self, n: int | None, act: Callable[[], object]) -> list[int]:
        """Have `act` done while Notion is asked for the pages of collection `n`, or, with
        None, for those outside databases, before it answers; grows by one with each such
        request."""
        asked: list[int] = []
        path = "/search" if n is None else f"/data_sources/{ds(n)}/query"

        def on_post() -> None:
            if self.fake.requests[-1][1].endswith(path):
                asked.append(len(asked))
                act()

        self.fake.slow("POST", on_post)
        return asked


@pytest.fixture
def stand(fake: FakeNotion, tmp_path: Path) -> Iterator[Callable[[int], Stand]]:
    made: list[Stand] = []

    def make(count: int) -> Stand:
        made.append(Stand(fake, tmp_path / f"{count}.db", count))
        return made[-1]

    yield make
    for each in made:
        each.conn.close()


def written(conn: sqlite3.Connection) -> tuple[int, int]:
    """The commits and the frames in the journal file (`-wal`): the header of a frame that
    ends a commit gives the size of the database, of any other 0."""
    path = Path(conn.execute("PRAGMA database_list").fetchone()["file"] + "-wal")
    step = FRAME_HEADER + conn.execute("PRAGMA page_size").fetchone()[0]
    raw = path.read_bytes()[WAL_HEADER:]
    sizes = [raw[at + 4:at + 8] for at in range(0, len(raw), step)]
    return sum(size != bytes(4) for size in sizes), len(sizes)


def test_a_tick_with_nothing_new_is_one_commit_however_many_collections(tmp_path) -> None:
    found = []
    for count in (2, 12):
        with FakeNotion() as fake:
            at = Stand(fake, tmp_path / f"{count}.db", count)
            at.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            now = at.tick()
            found.append(written(at.conn))
            assert at.marks() == at.marks("attempt_at") == [now] * count
            idle = at.conn.execute("SELECT requests, ok FROM sync_runs "
                                   "WHERE kind = 'incremental_idle' AND collection != ?",
                                   (db.PAGES,)).fetchall()
            assert [tuple(row) for row in idle] == [(2, 1)] * count  # two ticks of the hour
            at.conn.close()

    assert found[0] == found[1]
    assert found[0][0] == 1


def test_a_tick_ended_by_a_failure_of_the_process_keeps_the_marks_before_it(
    stand, monkeypatch
) -> None:
    at = stand(3)
    before = at.marks()
    real = passes.incremental_pass

    def failing(conn, client, settings, source, *args, **kwargs):
        if source.name == "shelf_1":
            raise sqlite3.OperationalError("disk I/O error")
        return real(conn, client, settings, source, *args, **kwargs)

    monkeypatch.setattr(passes, "incremental_pass", failing)
    with pytest.raises(sqlite3.OperationalError, match="disk"):
        at.tick()

    assert at.marks() == [db.stamp(at.clock.now), *before[1:]]


def test_a_process_killed_in_a_tick_misses_no_edit(stand, tmp_path: Path) -> None:
    """What it had not recorded, the next one reads from the marks before."""
    at = stand(2)
    before = at.marks()
    left = tmp_path / "left.db"

    def killed() -> None:
        if left.exists():
            return  # asked by the next process
        with closing(sqlite3.connect(at.path)) as now, closing(sqlite3.connect(left)) as copy:
            now.backup(copy)

    asked = at.during(1, killed)
    edited = at.clock.now + timedelta(seconds=5)
    at.tick()
    assert asked == [0]
    assert at.marks(path=left) == before

    # Between the pass before and the one lost, seen only now.
    at.fake.put_page(ds(0), {**page(0, edited), "properties": {
        "Fee": {"id": "pts", "type": "number", "number": 77}}})
    at.clock.advance(3600)
    with closing(db.open_writer(left)) as conn:
        again = at.started(conn)
        assert again.tick() == "incremental"
        assert '"number":77' in conn.execute(
            "SELECT props_json FROM pages WHERE id = ?", (page(0)["id"],)).fetchone()[0]


def test_a_stop_between_two_collections_keeps_the_marks_of_those_passed(stand) -> None:
    at = stand(3)
    before = at.marks()
    stop = threading.Event()
    at.runner._stop = stop
    at.during(1, stop.set)

    now = at.tick()

    assert at.marks() == [now, now, before[2]]


def test_a_tick_of_edits_a_failure_and_nothing_new_says_what_each_pass_did(stand) -> None:
    at = stand(5)
    before = at.marks()
    at.fake.put_page(ds(1), page(1, at.clock.now + timedelta(seconds=5)))
    at.fake.fail(rf"/data_sources/{ds(3)}/query$", 400, times=1, code="validation_error")
    problems = at.status()["problems"]
    seen: list[list] = []
    at.during(4, lambda: seen.append(at.marks()))

    now = at.tick()

    # A failure is recorded at once, and with it what was kept before it.
    assert seen == [[now, now, now, before[3], before[4]]]
    assert at.marks() == [now, now, now, before[3], now]
    status = at.status()
    states = [status["sync_state"][s.name] for s in at.sources]
    assert [s["attempt_at"] for s in states] == [now] * 5
    assert [s["attempt_kind"] for s in states] == ["incremental"] * 5
    errors = [s["attempt_error"] for s in states]
    assert errors[3] and "400" in errors[3]
    assert errors[:3] + errors[4:] == [None] * 4
    assert status["freshness"]["attempt_error"] == f"shelf_3: {errors[3]}"
    assert status["problems"] == problems
    own = at.conn.execute("SELECT collection, ok, pages_upserted FROM sync_runs "
                          "WHERE kind = 'incremental' ORDER BY id").fetchall()
    assert [tuple(row) for row in own] == [("shelf_1", 1, 1), ("shelf_3", 0, 0)]


@pytest.mark.parametrize("silence", [0, 3600])
def test_a_long_pass_that_writes_holds_back_no_mark_of_those_before_it(
    stand, silence: int
) -> None:
    """From the first rows it writes the sync is seen to run, and the collection read
    before it is as fresh as it is: after an hour with no sync, and with none."""
    at = stand(3)
    before = at.marks()
    at.clock.advance(silence)
    for n in range(100, 350):  # three answers of the listing
        at.fake.put_page(ds(1), page(n, at.clock.now))
    seen: list[tuple[list, list, str | None]] = []
    asked = at.during(1, lambda: seen.append(
        (at.marks(), at.marks("attempt_at"), at.status()["freshness"]["warning"])))

    at.runner._last_full = at.clock.now  # no full pass is due
    now = at.tick()

    assert len(asked) == 3
    marks, attempts, warning = seen[2]  # the first answer is written once the second came
    assert marks == [now, before[1], before[2]]
    assert attempts == [now, now, before[2]]
    assert "no sync attempt" not in (warning or "")
    assert at.marks() == [now] * 3


@pytest.mark.parametrize(("n", "collection"), [(0, "shelf_0"), (None, db.PAGES)])
def test_after_an_hour_with_no_sync_a_pass_under_way_is_told_of(
    stand, n: int | None, collection: str
) -> None:
    """A pass with nothing new may wait long for its answer: the data is old, yet the sync
    runs, and no answer says otherwise."""
    at = stand(3)
    at.clock.advance(3600)
    at.runner._last_full = at.clock.now  # no full pass is due
    seen: list[tuple[str, dict]] = []
    at.during(n, lambda: seen.append((
        at.attempt(collection),
        at.answer(lambda tools: tools.query(collection))["freshness"])))

    now = at.tick()

    [(attempt, freshness)] = seen
    assert attempt == now
    assert freshness["stale"]
    assert "minutes old" in freshness["warning"]
    assert "no sync attempt" not in freshness["warning"]
    at.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    at.tick()
    assert written(at.conn)[0] == 1  # the next tick is as any


@pytest.mark.parametrize(("silence", "wait"), [(19 * 60, 300), (11 * 60, 600)])
@pytest.mark.parametrize(("n", "collection"), [(0, "shelf_0"), (None, db.PAGES)])
def test_a_pass_that_waits_past_the_threshold_is_told_of_after_a_silence_short_of_it(
    stand, n: int | None, collection: str, silence: int, wait: int
) -> None:
    """The silence is under the 20 minutes past which an answer says that no attempt is
    made, and a pause Notion asks for takes the pass over them."""
    at = stand(3)
    at.clock.advance(silence - INTERVAL)
    at.runner._last_full = at.clock.now  # no full pass is due
    seen: list[str | None] = []

    def waits() -> None:
        at.clock.advance(wait)
        seen.append(at.answer(lambda tools: tools.query(collection))["freshness"]["warning"])

    at.during(n, waits)
    at.tick()

    [warning] = seen
    assert "minutes old" in (warning or "")
    assert "no sync attempt" not in (warning or "")


@pytest.mark.parametrize("silence", [60, 10 * 60])
def test_after_a_short_silence_no_beginning_is_written(stand, silence: int) -> None:
    """Up to half the threshold: a tick is one commit, as any."""
    at = stand(3)
    at.clock.advance(silence - INTERVAL)
    at.runner._last_full = at.clock.now  # no full pass is due
    before = at.marks("attempt_at")
    seen: list[list] = []
    at.during(1, lambda: seen.append(at.marks("attempt_at")))
    at.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    at.tick()

    assert seen == [before]
    assert written(at.conn)[0] == 1


def test_a_pass_after_a_long_silence_says_nothing_of_the_collections_to_come(stand) -> None:
    at = stand(3)
    at.clock.advance(3600)
    at.runner._last_full = at.clock.now  # no full pass is due
    before = at.marks("attempt_at")
    seen: list[list] = []
    at.during(1, lambda: seen.append(at.marks("attempt_at")))

    now = at.tick()

    assert seen == [[now, now, before[2]]]


def test_a_pass_with_nothing_new_told_of_from_its_beginning_is_no_run_of_its_own(stand) -> None:
    """Its end is recorded at once, not kept with the others, and still goes to the row of
    the hour alone."""
    at = stand(3)
    at.clock.advance(3600)
    at.runner._last_full = at.clock.now  # no full pass is due
    begun: list[str] = []
    at.during(0, lambda: begun.append(at.attempt("shelf_0")))

    now = at.tick()

    assert begun == [now]
    runs = at.conn.execute("SELECT kind, started_at FROM sync_runs WHERE collection = 'shelf_0' "
                           "AND started_at >= ?", (write.hour_of(now),)).fetchall()
    assert [tuple(run) for run in runs] == [("incremental_idle", write.hour_of(now))]


def test_an_end_that_could_not_be_recorded_is_no_success_later(stand, monkeypatch) -> None:
    """The pass is recorded as failed then, with the ends kept before it, and the end of
    the tick makes no good one of it."""
    at = stand(3)
    at.fake.fail(rf"/data_sources/{ds(1)}/query$", 400, times=1, code="validation_error")
    at.tick()  # so the end of its next pass is not kept, but recorded at once
    before = at.marks()
    real = write.record_idle
    failed: list[str] = []

    def failing(conn, collection, *args):
        if collection == "shelf_1" and not failed:
            failed.append(collection)
            raise sqlite3.OperationalError("disk I/O error")
        return real(conn, collection, *args)

    monkeypatch.setattr(write, "record_idle", failing)
    with pytest.raises(sqlite3.OperationalError, match="disk"):
        at.tick()

    assert failed == ["shelf_1"]
    assert at.marks() == [db.stamp(at.clock.now), before[1], before[2]]
    assert "disk I/O error" in at.marks("attempt_error")[1]


def test_a_sweep_that_writes_is_still_told_of_as_a_full_pass(stand) -> None:
    at = stand(1)
    at.clock.advance(outside.SWEEP_S)
    at.runner._last_full = at.clock.now  # no full pass of the databases is due
    for n in range(100, 350):  # three answers of the search
        at.fake.put_loose_page(page(n, at.clock.now))
    seen: list[tuple[int, str]] = []

    def look() -> None:
        stored = at.conn.execute("SELECT count(*) FROM pages WHERE data_source_id = ?",
                                 (db.PAGES,)).fetchone()[0]
        seen.append((stored, at.status()["sync_state"][db.PAGES]["attempt_kind"]))

    at.during(None, look)
    at.tick()

    assert seen[0] == (0, "full")
    assert seen[-1][0] > 0  # an answer is written once the next has come
    assert {kind for _stored, kind in seen} == {"full"}


def test_an_attempt_ahead_of_the_clock_is_not_taken_for_a_long_silence(stand) -> None:
    """As a clock put back leaves it."""
    at = stand(3)
    at.conn.execute("UPDATE sync_state SET attempt_at = ?",
                    (db.stamp(at.clock.now + timedelta(hours=1)),))
    at.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    at.tick()

    assert written(at.conn)[0] == 1


def test_an_attempt_that_ends_a_failure_is_told_at_once(stand) -> None:
    at = stand(3)
    at.fake.fail(rf"/data_sources/{ds(0)}/query$", 400, times=1, code="validation_error")
    at.tick()
    assert at.status()["freshness"]["attempt_error"]
    seen: list[str | None] = []
    at.during(2, lambda: seen.append(at.status()["freshness"]["attempt_error"]))

    at.tick()

    assert seen == [None]


def test_what_the_daemon_writes_of_a_collection_between_its_pass_and_the_commit_stays(
    stand,
) -> None:
    at = stand(2)
    before = at.marks()
    rev, live = at.marks("data_rev")[0], at.marks("pages_live")[0]
    new = page(50)
    kept: list = []

    def daemon() -> None:
        kept.extend(at.marks())
        upsert_one(at.conn, at.sources[0], new, new["properties"], "v", None,
                   db.stamp(at.clock.now))
        write.record_source_http(at.conn, "shelf_0", 403)

    at.during(1, daemon)
    now = at.tick()

    assert kept == before  # the end of the first pass was not recorded yet
    assert at.marks()[0] == now
    assert at.marks("data_rev")[0] == rev + 1
    assert at.marks("pages_live")[0] == live + 1
    assert at.marks("attempt_http")[0] == 403


def test_a_full_pass_does_not_hold_back_the_marks_before_it(stand) -> None:
    """A collection with no mark left is read whole in an incremental tick."""
    at = stand(2)
    at.conn.execute("UPDATE sync_state SET success_at = NULL, full_success_at = NULL, "
                    "full_error_at = ? WHERE collection = 'shelf_1'", (db.stamp(at.clock.now),))
    seen: list = []
    at.during(1, lambda: seen.append(at.marks()[0]))

    now = at.tick()

    assert seen == [now]


def test_a_long_tick_of_nothing_new_records_once_an_interval(stand) -> None:
    """Each answer takes six seconds of the fifteen: the marks of the collections read
    first are seen while the others are read."""
    at = stand(9)
    before = at.marks()
    seen: list[list] = []

    def slow() -> None:
        at.clock.advance(6)
        if "/query" in at.fake.requests[-1][1]:
            seen.append(at.marks())

    at.fake.slow("POST", slow)
    at.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    began = at.clock.now
    at.tick()

    took = (at.clock.now - began).total_seconds() - INTERVAL
    moved = [sum(a != b for a, b in zip(marks, before, strict=True)) for marks in seen]
    # The first end is kept after six seconds, the fourth comes eighteen after it. After
    # these nine come the collections that every settings of the tests has.
    assert moved[:9] == [0, 0, 0, 0, 4, 4, 4, 4, 8]
    assert 3 <= written(at.conn)[0] <= took / INTERVAL
    assert all(a > b for a, b in zip(at.marks(), before, strict=True))


def test_a_clock_put_back_does_not_hold_the_ends(stand) -> None:
    """By more than an interval, yet not past the last full pass: past it, each collection
    is read whole, which records the ends too."""
    at = stand(3)
    before = at.marks()
    asked: list[list] = []

    def back() -> None:
        asked.append(at.marks())
        if len(asked) == 2:
            at.clock.advance(-INTERVAL - 10)

    at.fake.slow("POST", back)
    at.tick()

    assert [marks[0] != before[0] for marks in asked[:3]] == [False, False, True]


def test_an_end_recorded_twice_counts_once(stand) -> None:
    """An interrupt right after the COMMIT leaves it kept: it is recorded again."""
    at = stand(1)
    ends = IdleEnds(at.conn, INTERVAL, at.clock)
    moment = db.stamp(at.clock.now + timedelta(seconds=1))
    counters = replace(write.RunCounters(), requests=3)

    def requests() -> int:
        return at.conn.execute("SELECT requests FROM sync_runs WHERE collection = 'shelf_0' "
                               "AND kind = 'incremental_idle'").fetchone()[0]

    before = requests()
    for _ in range(2):
        ends.add("shelf_0", moment, counters)
        ends.record()

    assert requests() == before + 3
