"""The scheduler and the `trove-sync` process.

One process per host: passes never overlap, a full pass comes every 15 minutes,
a 429 slows the host and ten clean minutes bring it back, the first pass after a
start is incremental when there are marks to go from. Time is a fake clock that
only `sleep` (or a fixed step per reading) moves; Notion is the fake on
127.0.0.1 and the database a fresh file per test. Every id and value is
invented, the token included.

By hand, against the fake (what test_sigterm_stops_cleanly does):

    TROVE_HOST=example-host TROVE_DB=$(mktemp -d)/t.db TROVE_CONFIG=<synthetic toml> \
    TROVE_NOTION_TOKEN=synthetic TROVE_NOTION_URL=<fake base_url> uv run trove-sync
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from db_fixtures import host_settings
from fake_notion import FakeNotion
from support import NOTION_VERSION, FakeClock
from test_server_stdio import TOOLS, _calls, _payload

from trove import db
from trove.catalog import Catalog
from trove.errors import CollectionUnavailable, ConfigInvalid
from trove.notion import STOPPED, NotionClient
from trove.server import Tools
from trove.settings import Settings, Source, SyncSettings, load_settings
from trove.sync import heartbeat, passes, runner, write
from trove.sync.runner import Backoff, Runner

DS_A = "00000000-0000-4000-8000-0000000000d1"
DS_B = "00000000-0000-4000-8000-0000000000d2"
TOKEN = "synthetic-token-0000"
OLD_EDIT = "2026-10-16T10:00:00.000Z"
T0 = datetime(2026, 10, 17, 7, 0, tzinfo=UTC)

LOANS = Source(name="loans", data_source_id=DS_A)
NOTES = Source(name="notices", data_source_id=DS_B)


def settings_for(
    *sources: Source, interval: float = 15, sync: SyncSettings | None = None
) -> Settings:
    """The test's sources; the fake's other data sources are excluded, so only they
    are synced (the sync would discover the rest)."""
    chosen = sources or (LOANS, NOTES)
    left_out = tuple(s.data_source_id for s in (LOANS, NOTES) if s not in chosen)
    sync = sync or SyncSettings()
    return host_settings(
        *chosen,
        sync=replace(sync, exclude=sync.exclude + left_out),
        interval=interval,
    )


def page_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def loan(n: int, edited: str = OLD_EDIT) -> dict:
    return {
        "id": page_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": edited,
        "properties": {"Fee": {"id": "pts", "type": "number", "number": n}},
    }



@pytest.fixture(name="fake")
def runner_fake():
    with FakeNotion() as fake:
        fake.add_source(DS_A, {"title": [], "properties": {}})
        fake.add_source(DS_B, {"title": [], "properties": {}})
        fake.put_page(DS_A, loan(1))
        fake.put_page(DS_B, loan(2))
        yield fake


def make_runner(
    conn: sqlite3.Connection,
    fake: FakeNotion,
    clock: FakeClock,
    settings: Settings | None = None,
    exporter: SpyExporter | None = None,
    heartbeat_url: str | None = None,
) -> Runner:
    client = NotionClient(
        TOKEN, version=NOTION_VERSION, base_url=fake.base_url, sleep=lambda s: None,
        clock=clock.seconds,
    )
    return Runner(
        conn, client, settings or settings_for(), clock=clock, sleep=clock.sleep,
        exporter=exporter, heartbeat_url=heartbeat_url,
    )


class SpyExporter:
    """Counts the exports the runner asks for, and whether it was closed."""

    def __init__(self) -> None:
        self.calls = 0
        self.closed = False

    def export(self) -> bool:
        self.calls += 1
        return True

    def close(self) -> None:
        self.closed = True


def runs(conn: sqlite3.Connection, kind: str) -> list[dict]:
    """The runs of the data sources; that of the pages outside databases, a pass of
    its own, is test_sync_pages'."""
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM sync_runs WHERE kind = ? AND collection != ? ORDER BY id",
            (kind, db.PAGES),
        )
    ]


def state(conn: sqlite3.Connection, collection: str) -> dict:
    return dict(
        conn.execute("SELECT * FROM sync_state WHERE collection = ?", (collection,)).fetchone()
    )


def query_filters(fake: FakeNotion, mark: int = 0) -> list[dict | None]:
    return [
        (body or {}).get("filter")
        for method, path, body, _ in fake.requests[mark:]
        if method == "POST" and path.endswith("/query")
    ]


def spy_incremental(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Record every incremental_pass the runner makes, then make it for real."""
    calls: list[dict] = []
    real = passes.incremental_pass

    def spy(conn, client, settings, source, started_at, *, baseline_ok=False):
        calls.append(
            {"source": source.name, "started_at": started_at, "baseline_ok": baseline_ok}
        )
        return real(conn, client, settings, source, started_at, baseline_ok=baseline_ok)

    monkeypatch.setattr(passes, "incremental_pass", spy)
    return calls


# -- Backoff ---------------------------------------------------------------


@pytest.mark.parametrize("sleeps", [1, 3])
def test_the_clock_of_the_tests_stops_on_the_sleep_it_is_told_to(sleeps: int) -> None:
    """A runner under it ends there: one sleep later is one round more."""
    clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC), stop_after=sleeps)

    for taken in range(1, sleeps + 1):
        clock.sleep(1)
        assert clock.stop.is_set() == (taken == sleeps)


def test_backoff_sequences() -> None:
    backoff = Backoff(base_s=15, floor_s=120, cap_s=480, recover_s=600)
    assert backoff.interval() == 15 and backoff.active is False
    seen = []
    for n in range(4):
        backoff.on_429(1000.0 + n)
        seen.append(backoff.interval())
    assert seen == [120, 240, 480, 480]
    assert backoff.active is True

    backoff.on_clean(1003.0 + 599)  # the last 429 was at 1003
    assert backoff.interval() == 480 and backoff.active is True
    backoff.on_clean(1003.0 + 600)
    assert backoff.interval() == 15 and backoff.active is False

    server = Backoff(base_s=120, floor_s=120, cap_s=480, recover_s=600)
    seen = []
    for n in range(3):
        server.on_429(float(n))
        seen.append(server.interval())
    assert seen == [240, 480, 480]


def test_backoff_clean_without_a_429_changes_nothing() -> None:
    backoff = Backoff(base_s=15, floor_s=120, cap_s=480, recover_s=600)
    backoff.on_clean(0.0)
    backoff.on_clean(10_000.0)
    assert backoff.interval() == 15 and backoff.active is False


# -- choice of pass --------------------------------------------------------


def test_empty_db_starts_with_full(conn, fake) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    assert r.tick() == "full"
    assert [run["collection"] for run in runs(conn, "full")] == ["loans", "notices"]
    assert all(run["ok"] == 1 for run in runs(conn, "full"))


def test_after_downtime_incremental_then_full(conn, fake) -> None:
    clock = FakeClock(T0)
    first = make_runner(conn, fake, clock)
    first.start()
    assert first.tick() == "full"

    clock.advance(3600)  # the host slept; a new process starts
    fake.put_page(DS_A, loan(1, edited=db.stamp(clock.now - timedelta(minutes=30))))
    again = make_runner(conn, fake, clock)
    again.start()
    assert again.tick() == "incremental"
    assert state(conn, "loans")["success_at"] == db.stamp(clock.now)
    clock.advance(15)
    assert again.tick() == "full"
    assert len(runs(conn, "full")) == 4


def test_schema_change_at_start_means_full(conn, fake) -> None:
    clock = FakeClock(T0)
    first = make_runner(conn, fake, clock)
    first.start()
    first.tick()

    clock.advance(60)
    fake.set_schema(DS_A, {"Fee": {"id": "pts", "name": "Fee", "type": "number"}})
    again = make_runner(conn, fake, clock)
    again.start()
    assert again.tick() == "full"


def test_first_incremental_after_first_full_uses_full_start(conn, fake) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock, settings_for(LOANS))
    r.start()
    assert r.tick() == "full"
    assert state(conn, "loans")["full_success_at"] == db.stamp(T0)
    assert state(conn, "loans")["success_at"] is None

    clock.advance(15)
    mark = len(fake.requests)
    assert r.tick() == "incremental"
    (flt,) = query_filters(fake, mark)
    assert flt == {
        "timestamp": "last_edited_time",
        "last_edited_time": {"on_or_after": db.stamp(T0 - timedelta(seconds=120))},
    }


def test_full_every_15_minutes(conn, fake) -> None:
    clock = FakeClock(T0)
    clock.stop_after = 70
    r = make_runner(conn, fake, clock, settings_for(LOANS))
    r.start()
    r.run(clock.stop)

    assert clock.sleeps == [15] * 70
    full = runs(conn, "full")
    assert [run["started_at"] for run in full] == [
        db.stamp(T0),
        db.stamp(T0 + timedelta(seconds=900)),
    ]


def test_passes_do_not_overlap(conn, fake, monkeypatch) -> None:
    calls = spy_incremental(monkeypatch)
    clock = FakeClock(T0, step=20)  # every reading of the clock is 20 s later
    clock.stop_after = 4
    r = make_runner(conn, fake, clock, settings_for(LOANS))
    r.start()
    r.run(clock.stop)

    assert clock.sleeps == [0, 0, 0, 0]
    starts = [c["started_at"] for c in calls]
    assert len(starts) == 3 and starts == sorted(starts)
    full_start = runs(conn, "full")[0]["started_at"]
    assert full_start < starts[0]


def _meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM sync_meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def test_a_stop_is_marked_when_the_loop_ends_and_cleared_at_the_next_start(
    conn, fake
) -> None:
    clock = FakeClock(T0)
    clock.stop_after = 2
    r = make_runner(conn, fake, clock)
    r.start()
    assert _meta(conn, "process_stopped_at") in (None, "")
    r.run(clock.stop)
    assert _meta(conn, "process_stopped_at") == db.stamp(clock.now)

    again = make_runner(conn, fake, clock)
    again.start()
    assert _meta(conn, "process_stopped_at") == ""


def test_a_loop_ended_by_an_exception_is_not_marked_stopped(conn, fake, monkeypatch) -> None:
    """A database failure ends the process for its supervisor: that is no stop
    asked for, and freshness must not call it one."""
    from trove import catalog

    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()

    def broken() -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(r, "tick", broken)
    with pytest.raises(sqlite3.OperationalError):
        r.run(clock.stop)

    assert _meta(conn, "process_stopped_at") == ""
    rows = [dict(row) for row in conn.execute(catalog._STATES)]
    stopped_at = _meta(conn, "process_stopped_at") or None
    assert catalog._freshness(rows, clock.now, 20, stopped_at).stopped_at is None


def test_stop_ends_the_tick_between_collections(conn, fake, monkeypatch) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    real = passes.full_pass

    def full_then_stop(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        finally:
            clock.stop.set()  # SIGTERM while the first collection is read

    monkeypatch.setattr(passes, "full_pass", full_then_stop)
    r.run(clock.stop)

    assert [run["collection"] for run in runs(conn, "full")] == ["loans"]
    assert clock.sleeps == []


def test_stop_in_a_retry_pause_ends_the_incremental_pass_on_record(conn, fake) -> None:
    clock = FakeClock(T0)
    first = make_runner(conn, fake, clock)
    first.start()
    assert first.tick() == "full"
    success = state(conn, "loans")["success_at"]

    clock.advance(3600)
    fake.fail(r"/query$", 429, times=1, retry_after="30")
    def pause(seconds: float) -> None:
        if seconds == 30:  # SIGTERM in the pause Notion asked for, not the rate's
            clock.stop.set()

    stopping = NotionClient(
        TOKEN, version=NOTION_VERSION, base_url=fake.base_url, sleep=pause, stop=clock.stop
    )
    again = Runner(conn, stopping, settings_for(), clock=clock, sleep=clock.sleep)
    again.start()
    mark = len(fake.requests)
    again.run(clock.stop)

    loans = state(conn, "loans")
    assert (loans["attempt_kind"], loans["success_at"]) == ("incremental", success)
    assert loans["attempt_error"] == STOPPED
    assert state(conn, "notices")["attempt_at"] < loans["attempt_at"]  # never begun
    assert len(fake.requests) - mark == 1
    assert clock.sleeps == []


# -- 429 -------------------------------------------------------------------


def test_429_slows_host(conn, fake) -> None:
    clock = FakeClock(T0)
    clock.stop_after = 3
    r = make_runner(conn, fake, clock)
    r.start()
    # The full pass makes one query per collection; the next one is a 429 once.
    fake.fail(r"/query$", 429, times=1, after=2)
    r.run(clock.stop)

    assert clock.sleeps == [15, 120, 120]
    assert r.backoff.active is True


def test_run_returns_to_the_base_interval_after_10_clean_minutes(conn, fake) -> None:
    clock = FakeClock(T0)
    clock.stop_after = 7
    r = make_runner(conn, fake, clock, settings_for(LOANS))
    r.start()
    # The full pass at 0 s makes one query; the incremental one at 15 s is a 429.
    fake.fail(r"/query$", 429, times=1, after=1)
    r.run(clock.stop)

    # Clean ticks at 135…495 s are under 600 s after the 429; the one at 615 s is not.
    assert clock.sleeps == [15, 120, 120, 120, 120, 120, 15]
    assert r.backoff.active is False


def test_pause_after_a_429_is_less_the_tick_and_at_least_retry_after(conn, fake) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock, settings_for(LOANS))
    r.start()
    assert r.tick() == "full"

    # Each reading of the clock is 5 s later: run reads it before and after the
    # tick, the tick at its start and at each of its two collections (the source
    # and the pages outside databases) — 20 s a tick.
    clock.step = 5
    fake.fail(r"/query$", 429, times=1, retry_after="1")
    clock.stop_after = 1
    r.run(clock.stop)
    assert clock.sleeps == [120 - 20]

    clock.stop.clear()
    fake.fail(r"/query$", 429, times=1, retry_after="300")
    clock.stop_after = 2
    r.run(clock.stop)
    # 240 − 15 is less than what is left of the 300, two readings of the clock later.
    assert clock.sleeps[1] == 300 - 10


def test_swallowed_429_still_pauses_by_retry_after(conn, fake) -> None:
    fake.put_page(DS_A, loan(3))
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock, settings_for(LOANS))
    r.start()
    assert r.tick() == "full"

    # Page 3 leaves the listing; reading it by id is a 429 on every attempt,
    # which the full pass swallows: the candidate waits for the next full pass.
    fake.hide(page_id(3))
    fake.fail(rf"/pages/{page_id(3)}$", 429, times=3, retry_after="300")
    clock.advance(900)
    clock.stop_after = 1
    r.run(clock.stop)

    _first, swallowed = runs(conn, "full")
    assert swallowed["ok"] == 1 and swallowed["gone_unchecked"] == 1
    assert clock.sleeps[0] >= 300
    assert r.backoff.active is True


def _waiting_runner(conn, fake, clock: FakeClock) -> Runner:
    """A runner whose client waits on the runner's own clock, as in the process."""
    client = NotionClient(TOKEN, version=NOTION_VERSION, base_url=fake.base_url,
                          sleep=clock.advance, clock=clock.seconds)
    r = Runner(conn, client, settings_for(LOANS), clock=clock, sleep=clock.sleep)
    r.start()
    assert r.tick() == "full"
    return r


def test_a_wait_the_client_took_in_the_pass_is_not_taken_again_after_it(conn, fake) -> None:
    clock = FakeClock(T0)
    r = _waiting_runner(conn, fake, clock)
    fake.fail(r"/query$", 429, times=1, retry_after="290")
    clock.stop_after = 1

    r.run(clock.stop)

    assert r.backoff.active is True
    # The pass took 290 s of the wait and a moment more: longer than the interval of
    # 120 s after a 429, so the next begins at once.
    assert clock.sleeps == [0]


def test_the_wait_of_the_last_attempt_is_taken_after_the_pass(conn, fake) -> None:
    fake.put_page(DS_A, loan(3))
    clock = FakeClock(T0)
    r = _waiting_runner(conn, fake, clock)
    # Read by id, page 3 is a 429 on each of the three attempts: the client waits after
    # the first two, and gives up at the third.
    fake.hide(page_id(3))
    fake.fail(rf"/pages/{page_id(3)}$", 429, times=3, retry_after="290")
    clock.advance(900)
    clock.stop_after = 1

    r.run(clock.stop)

    (slept,) = clock.sleeps
    assert slept == pytest.approx(290, abs=2)  # less what the pass did after it


# -- baseline_ok -----------------------------------------------------------


def test_baseline_ok_rules(conn, fake, monkeypatch) -> None:
    calls = spy_incremental(monkeypatch)
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock, settings_for(LOANS))
    r.start()
    assert r.tick() == "full"

    def next_tick(after: float) -> bool:
        clock.advance(after)
        assert r.tick() == "incremental"
        return calls[-1]["baseline_ok"]

    assert next_tick(15) is False  # the first incremental pass of the process
    assert next_tick(15) is True
    fake.fail(r"/query$", 500, times=3)
    assert next_tick(15) is True  # this one fails
    assert state(conn, "loans")["attempt_error"] is not None
    assert next_tick(15) is False  # after a failed pass
    assert next_tick(15) is True
    assert next_tick(31) is False  # a gap over twice the base interval
    assert next_tick(15) is True
    assert next_tick(30) is True  # twice the base interval exactly is no gap
    r.backoff.on_429(clock.now.timestamp())
    assert next_tick(15) is False  # in a 429 backoff
    assert len(calls) == 9


# -- the stamp of a pass ---------------------------------------------------


def _full_runs_since(conn: sqlite3.Connection, collection: str, moment: datetime) -> int:
    """Full passes (a sweep, for the pages) of `collection` begun from `moment` on,
    up to now: those stamped ahead of the clock are not counted."""
    return conn.execute(
        "SELECT count(*) FROM sync_runs WHERE collection = ? AND kind = 'full'"
        " AND started_at >= ? AND started_at < ?",
        (collection, db.stamp(moment), db.stamp(moment + timedelta(hours=1))),
    ).fetchone()[0]


def _attempts(conn: sqlite3.Connection) -> dict[str, str]:
    return {r[0]: r[1] for r in conn.execute("SELECT collection, attempt_at FROM sync_state")}


@pytest.mark.parametrize("back_ms", [1000, 0])
def test_a_pass_stamp_is_never_one_a_pass_before_took(conn, fake, back_ms) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    r.tick()
    clock.advance(15)
    r.tick()
    before = _attempts(conn)

    clock.now = datetime.fromisoformat(before["loans"]) - timedelta(milliseconds=back_ms)
    r.tick()

    after = _attempts(conn)
    assert all(after[name] != before[name] for name in before), (before, after)
    # The time the pass began, not a time ahead of it.
    assert all(after[name] <= db.stamp(clock.now + timedelta(milliseconds=1)) for name in after)


def test_a_restarted_runner_takes_no_stamp_of_the_database(conn, fake) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    r.tick()
    before = _attempts(conn)
    assert before and all(before.values()), before  # a stamp for every collection to compare

    clock.now = T0  # the clock is back at the first pass's start
    again = make_runner(conn, fake, clock)
    again.start()
    again.tick()

    after = _attempts(conn)
    assert set(after) == set(before)
    assert all(after[name] != before[name] for name in before), (before, after)


def test_after_the_clock_was_ahead_an_edit_of_now_is_read_by_the_next_pass(
    conn, fake
) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    r.tick()
    clock.advance(15)
    r.tick()
    clock.advance(2 * 3600)  # the clock jumps two hours ahead
    assert r.tick() == "full"
    clock.advance(15)
    assert r.tick() == "incremental"
    assert state(conn, "loans")["success_at"] > db.stamp(T0 + timedelta(hours=1))

    clock.now = T0 + timedelta(seconds=60)  # and comes back; the sync restarts
    edited = {**loan(1, edited=db.stamp(T0 + timedelta(seconds=50)))}
    edited["properties"] = {"Fee": {"id": "pts", "type": "number", "number": 99}}
    fake.put_page(DS_A, edited)
    again = make_runner(conn, fake, clock)
    again.start()
    assert again.tick() == "incremental"

    row = conn.execute("SELECT props_json FROM pages WHERE id = ?", (page_id(1),)).fetchone()
    assert '"number": 99' in row[0] or '"number":99' in row[0], row[0]
    # Both marks were taken ahead: the collection was read whole. The next
    # incremental pass goes from that, and the age is read against the clock again.
    clock.advance(15)
    assert again.tick() == "full"  # the first full one after a start
    for _ in range(4):
        clock.advance(15)
        assert again.tick() == "incremental"
    assert state(conn, "loans")["success_at"] == db.stamp(clock.now)
    # Read whole once for the marks ahead, once as the first full tick after a start.
    assert _full_runs_since(conn, "loans", T0 + timedelta(seconds=60)) == 2
    assert state(conn, "loans")["attempt_error"] is None


def test_after_the_clock_was_hours_ahead_the_age_and_the_window_follow_the_clock(
    conn, fake, monkeypatch
) -> None:
    from trove import catalog

    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    r.tick()
    clock.now = T0 + timedelta(hours=3)
    r.tick()
    clock.now = T0 + timedelta(seconds=30)  # the clock comes back
    nows: list[str] = []
    for name in ("full_pass", "incremental_pass"):
        real = getattr(passes, name)

        def spy(*args, _real=real, **kwargs):
            nows.append(args[4])  # the pass's `now`: its window is taken from it
            return _real(*args, **kwargs)

        monkeypatch.setattr(passes, name, spy)
    for _ in range(4):
        clock.advance(15)
        r.tick()

    assert nows and all(now <= db.stamp(clock.now + timedelta(milliseconds=2)) for now in nows)
    rows = [dict(row) for row in conn.execute(catalog._STATES + " WHERE collection != ?",
                                              (db.PAGES,))]
    fresh = catalog._freshness(rows, clock.now, 60)
    assert fresh.age_minutes is not None and 0 <= fresh.age_minutes <= 1, fresh
    assert fresh.stale is False
    # The sync stops: an hour and more on, the data reads stale.
    assert catalog._freshness(rows, clock.now + timedelta(minutes=90), 60).stale is True


def test_after_the_clock_went_back_past_the_last_full_pass_the_next_is_full(
    conn, fake
) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    r.tick()
    clock.advance(15)
    r.tick()
    clock.advance(2 * 3600)
    assert r.tick() == "full"

    back = T0 + timedelta(seconds=60)
    clock.now = back
    assert r.tick() == "full"
    kinds = []
    for _ in range(4):
        clock.advance(15)
        kinds.append(r.tick())
    assert kinds == ["incremental"] * 4
    assert _full_runs_since(conn, "loans", back) == 1


def test_after_the_clock_was_hours_ahead_the_pages_are_read_with_no_sweep_a_tick(
    conn, fake
) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    r.tick()
    clock.now = T0 + timedelta(hours=3)
    r.tick()
    back = T0 + timedelta(seconds=30)
    clock.now = back
    for _ in range(6):
        clock.advance(15)
        r.tick()
        # The pages are read every tick, from a mark at or before now.
        assert state(conn, db.PAGES)["attempt_at"] == db.stamp(clock.now)

    assert _full_runs_since(conn, db.PAGES, back) <= 1


def test_after_the_clock_was_ahead_the_pages_are_swept_again(conn, fake) -> None:
    """A sweep stamped while the clock was days ahead says nothing of when it ran:
    the pages outside databases are swept at the next tick, not days later."""
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    r.tick()
    clock.advance(3 * 86400)
    r.tick()
    assert state(conn, db.PAGES)["full_success_at"] > db.stamp(T0 + timedelta(days=2))

    back = T0 + timedelta(seconds=60)
    clock.now = back
    r.tick()

    pages = state(conn, db.PAGES)
    assert pages["attempt_kind"] == "full" and pages["attempt_at"] <= db.stamp(clock.now)
    for _ in range(4):
        clock.advance(15)
        r.tick()
    assert _full_runs_since(conn, db.PAGES, back) == 1  # one sweep, then a day's rhythm


def test_an_end_that_did_not_commit_is_not_taken_for_the_last_pass_s(
    conn, fake, monkeypatch
) -> None:
    """The clean end of an incremental pass is told by `success_at` equal to its
    stamp: a pass stamped as the last one was would be taken for ended."""
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    r.tick()
    clock.advance(15)
    r.tick()
    last = _attempts(conn)["loans"]
    assert state(conn, "loans")["success_at"] == last

    real = passes.finish_incremental

    def interrupted(conn, client, source, started_at, counters, before, error):
        if error is None:
            raise KeyboardInterrupt  # before its COMMIT: nothing of this end stays
        return real(conn, client, source, started_at, counters, before, error)

    monkeypatch.setattr(passes, "finish_incremental", interrupted)
    clock.now = datetime.fromisoformat(last)  # the clock is back where it was
    with pytest.raises(KeyboardInterrupt):
        r.tick()

    assert state(conn, "loans")["attempt_error"] == "KeyboardInterrupt"


# -- failures --------------------------------------------------------------


def test_one_collection_failure_does_not_stop_tick(conn, fake) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    assert r.tick() == "full"

    clock.advance(15)
    fake.fail(rf"/data_sources/{DS_A}/query$", 404, times=1)
    assert r.tick() == "incremental"
    assert "404" in state(conn, "loans")["attempt_error"]
    notes = state(conn, "notices")
    assert notes["attempt_error"] is None and notes["success_at"] == db.stamp(clock.now)

    clock.advance(15)
    conn.execute("PRAGMA query_only=ON")  # the database refuses every write
    with pytest.raises(sqlite3.Error):
        r.tick()


# A page with no id: an answer of a shape the sync does not expect.
_ODD_LISTING = b'{"object": "list", "results": [{"object": "page"}], "has_more": false}'


def test_an_unexpected_error_in_one_collection_is_recorded_and_the_tick_goes_on(
    conn, fake, caplog
) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    assert r.tick() == "full"

    clock.advance(15)
    fake.fail(rf"/data_sources/{DS_A}/query$", 200, times=1, raw=_ODD_LISTING)
    with caplog.at_level(logging.ERROR, logger="trove.sync"):
        assert r.tick() == "incremental"

    loans = state(conn, "loans")
    assert loans["attempt_error"], loans
    notes = state(conn, "notices")
    assert notes["attempt_error"] is None and notes["success_at"] == db.stamp(clock.now)
    failed = [run for run in runs(conn, "incremental") if run["collection"] == "loans"]
    assert failed and failed[-1]["ok"] == 0 and failed[-1]["error"] == loans["attempt_error"]
    # Not swallowed: the traceback is in the log, under the collection's name.
    logged = [rec for rec in caplog.records if "loans" in rec.getMessage()]
    assert logged and logged[-1].exc_info is not None, [rec.getMessage() for rec in logged]

    clock.advance(15)
    assert r.tick() == "incremental"
    assert state(conn, "loans")["attempt_error"] is None


def test_one_collection_failure_does_not_stop_full_tick(conn, fake) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    # A refusal that says nothing of the data source itself (not 403 / 404) nor of the
    # request (not 400, which waits for the next full tick).
    fake.fail(rf"/data_sources/{DS_A}$", 401, times=1)
    assert r.tick() == "full"
    full = {run["collection"]: run for run in runs(conn, "full")}
    assert full["loans"]["ok"] == 0 and full["notices"]["ok"] == 1
    # loans has no mark yet: the next tick reads it whole, and notices goes on by its edits.
    clock.advance(15)
    assert r.tick() == "incremental"
    assert [run["ok"] for run in runs(conn, "full") if run["collection"] == "loans"] == [0, 1]
    assert [run["collection"] for run in runs(conn, "full")].count("notices") == 1


def test_a_new_source_that_always_fails_with_5xx_does_not_hold_every_tick_full(
    conn, fake
) -> None:
    """The first pass of loans ends with a 504 every time: notices keeps its own rhythm,
    loans is tried by itself on every tick, and is read once Notion answers."""
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    fake.fail(rf"/data_sources/{DS_A}/query", 504, times=10_000)

    kinds = []
    for _ in range(6):
        kinds.append(r.tick())
        clock.advance(15)

    assert kinds == ["full"] + ["incremental"] * 5
    full = [run["collection"] for run in runs(conn, "full")]
    assert (full.count("notices"), full.count("loans")) == (1, 6)
    assert "504" in state(conn, "loans")["attempt_error"]

    fake.clear_failures()
    assert r.tick() == "incremental"
    loans = state(conn, "loans")
    assert loans["attempt_error"] is None and loans["pages_live"] == 1


def test_a_restart_with_a_source_notion_refuses_begins_with_the_edits(conn, fake) -> None:
    """What the process before was told of loans stands in the database: the next one,
    which has tried nothing yet, does not read every collection whole for it."""
    fake.fail(rf"/data_sources/{DS_A}", 404, times=10_000)
    clock = FakeClock(T0)
    before = make_runner(conn, fake, clock)
    before.start()
    assert before.tick() == "full"
    clock.advance(15)

    after = make_runner(conn, fake, clock)
    after.start()

    assert after.tick() == "incremental"
    assert [run["collection"] for run in runs(conn, "full")].count("notices") == 1


@pytest.mark.parametrize("status", [404, 403])
def test_a_source_notion_refuses_does_not_hold_every_tick_full(conn, fake, status) -> None:
    """DS_A is not shared with the integration (404), or the token lacks a permission
    for it (403), on every request: notes keeps its own rhythm, and loans is still
    tried on every tick, so sharing it later is picked up without a restart."""
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    fake.fail(rf"/data_sources/{DS_A}", status, times=10_000)
    r.start()

    kinds = []
    for _ in range(6):
        kinds.append(r.tick())
        clock.advance(15)

    assert kinds == ["full"] + ["incremental"] * 5
    assert [run["collection"] for run in runs(conn, "full")].count("notices") == 1
    refused = state(conn, "loans")
    assert refused["attempt_http"] == status and refused["success_at"] is None
    assert refused["attempt_at"] == db.stamp(clock.now - timedelta(seconds=15))
    assert str(status) in refused["attempt_error"]
    # The schedule reads both as refused; the MCP tells them apart: 404 is gone, 403
    # is served as stale, with the refusal named.
    path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    settings = settings_for()
    catalog = Catalog(replace(settings, host=replace(settings.host, db_path=path)),
                      now=lambda: clock.now)
    try:
        answer = catalog.answer()
        # Never read, so not served either way: by its refusal (404), or for its
        # schema not read yet (403, whose rows are served once there are some).
        with pytest.raises(CollectionUnavailable) as caught:
            answer.load("loans")
        assert ("the data source is gone" in caught.value.reason) == (status == 404)
        if status == 403:
            fresh = answer.freshness(["loans"])
            assert fresh.stale
            assert str(fresh.warning).startswith("Notion refused the data source (403")
    finally:
        catalog.close()

    fake.clear_failures()
    r.tick()

    shared = state(conn, "loans")
    assert shared["attempt_http"] is None and shared["attempt_error"] is None
    assert shared["full_success_at"] == db.stamp(clock.now)


def _failures_logged(caplog, source: str) -> list[str]:
    return [
        r.getMessage() for r in caplog.records
        if r.levelno == logging.WARNING and r.getMessage().startswith(f"{source}: ")
        and "pass failed" in r.getMessage()
    ]


@pytest.mark.parametrize("status", [404, 403])
def test_a_source_notion_refuses_is_warned_of_once_not_every_tick(
    conn, fake, caplog, status: int
) -> None:
    caplog.set_level(logging.INFO, logger="trove.sync")
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    fake.fail(rf"/data_sources/{DS_A}", status, times=10_000)
    r.start()

    for _ in range(6):
        r.tick()
        clock.advance(15)

    warned = _failures_logged(caplog, "loans")
    assert len(warned) == 1 and str(status) in warned[0]
    # The attempts themselves are still made and recorded, tick by tick.
    assert len([run for run in runs(conn, "full") if run["collection"] == "loans"]) == 6


def test_a_changed_error_of_a_source_is_warned_of_again_with_the_count(
    conn, fake, caplog
) -> None:
    caplog.set_level(logging.INFO, logger="trove.sync")
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    fake.fail(rf"/data_sources/{DS_A}", 404, times=10_000)
    r.start()
    for _ in range(3):
        r.tick()
        clock.advance(15)

    fake.clear_failures()
    fake.fail(rf"/data_sources/{DS_A}", 403, times=10_000)
    r.tick()

    warned = _failures_logged(caplog, "loans")
    assert len(warned) == 2
    assert "404" in warned[0] and "403" in warned[1]
    assert "repeated 2 more times" in warned[1]


def test_a_source_that_comes_back_is_said_to_have(conn, fake, caplog) -> None:
    caplog.set_level(logging.INFO, logger="trove.sync")
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    fake.fail(rf"/data_sources/{DS_A}", 404, times=10_000)
    r.start()
    for _ in range(3):
        r.tick()
        clock.advance(15)

    fake.clear_failures()
    r.tick()
    clock.advance(15)
    r.tick()

    back = [r.getMessage() for r in caplog.records if "recovered" in r.getMessage()]
    assert len(back) == 1 and back[0].startswith("loans: ") and "after 3 failed ticks" in back[0]
    # A second failure after that is a new event, warned of again.
    fake.fail(rf"/data_sources/{DS_A}", 404, times=10_000)
    r.tick()
    assert len(_failures_logged(caplog, "loans")) == 2


def test_a_recovery_counts_every_failed_tick_across_a_changed_error(conn, fake, caplog) -> None:
    caplog.set_level(logging.INFO, logger="trove.sync")
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    fake.fail(rf"/data_sources/{DS_A}", 404, times=10_000)
    r.start()
    for _ in range(3):
        r.tick()
        clock.advance(15)
    fake.clear_failures()
    fake.fail(rf"/data_sources/{DS_A}", 403, times=10_000)
    for _ in range(2):
        r.tick()
        clock.advance(15)

    fake.clear_failures()
    r.tick()

    back = [r.getMessage() for r in caplog.records if "recovered" in r.getMessage()]
    assert len(back) == 1 and "after 5 failed ticks" in back[0]


# -- a source whose listing Notion does not give whole ----------------------


def _cut_loans(fake) -> None:
    """More rows of loans in one minute than a query gives: no pass reads it whole."""
    for n in range(10, 15):
        fake.put_page(DS_A, loan(n))
    fake.limit_results(DS_A, 3)


def _of(conn, kind: str, collection: str) -> list[dict]:
    return [run for run in runs(conn, kind) if run["collection"] == collection]


def _ticks(r, clock, count: int) -> list[str]:
    kinds = []
    for _ in range(count):
        kinds.append(r.tick())
        clock.advance(15)
    return kinds


def _spy_beats(monkeypatch) -> list[tuple[bool, str]]:
    """Every heartbeat sent: whether it said up, and why not."""
    beats: list[tuple[bool, str]] = []

    def send(url: str | None, up: bool, why: str = "") -> bool:
        beats.append((up, why))
        return True

    monkeypatch.setattr(heartbeat, "send", send)
    return beats


def test_a_source_not_given_whole_does_not_hold_every_tick_full(conn, fake) -> None:
    clock = FakeClock(T0)
    _cut_loans(fake)
    r = make_runner(conn, fake, clock)
    r.start()

    kinds = _ticks(r, clock, 60)  # full_interval_s, 900 s

    assert kinds == ["full"] + ["incremental"] * 59
    assert [run["ok"] for run in _of(conn, "full", "loans")] == [0]
    assert len(_of(conn, "full", "notices")) == 1
    notes = state(conn, "notices")
    assert notes["attempt_error"] is None
    assert notes["success_at"] == db.stamp(clock.now - timedelta(seconds=15))

    # The next full tick tries it again, and the one after it, once each.
    assert _ticks(r, clock, 61) == ["full"] + ["incremental"] * 59 + ["full"]
    assert [run["started_at"] for run in _of(conn, "full", "loans")] == [
        db.stamp(T0 + timedelta(seconds=900 * n)) for n in range(3)
    ]
    loans = state(conn, "loans")
    assert loans["full_success_at"] is None and loans["success_at"] is None
    assert "incomplete listing" in loans["attempt_error"]


def test_a_source_given_whole_again_is_read_by_the_next_full_tick(conn, fake, caplog) -> None:
    caplog.set_level(logging.INFO, logger="trove.sync")
    clock = FakeClock(T0)
    _cut_loans(fake)
    r = make_runner(conn, fake, clock)
    r.start()
    _ticks(r, clock, 60)

    fake.limit_results(DS_A, 100)
    assert _ticks(r, clock, 2) == ["full", "incremental"]

    loans = state(conn, "loans")
    assert loans["full_success_at"] == db.stamp(T0 + timedelta(seconds=900))
    assert loans["success_at"] == db.stamp(T0 + timedelta(seconds=915))
    assert loans["attempt_error"] is None and loans["pages_live"] == 6
    back = [r.getMessage() for r in caplog.records if "recovered" in r.getMessage()]
    assert back == ["loans: recovered after 60 failed ticks"]


def test_a_source_not_given_whole_is_warned_of_once_and_stays_failed(
    conn, fake, caplog, monkeypatch
) -> None:
    caplog.set_level(logging.INFO, logger="trove.sync")
    beats = _spy_beats(monkeypatch)
    clock = FakeClock(T0)
    _cut_loans(fake)
    sync = replace(SyncSettings(), heartbeat_interval_s=1)  # every tick sends one
    r = make_runner(conn, fake, clock, settings_for(sync=sync), heartbeat_url="http://unused")
    r.start()

    _ticks(r, clock, 10)

    assert len(_failures_logged(caplog, "loans")) == 1
    assert not [rec for rec in caplog.records if "recovered" in rec.getMessage()]
    assert len(beats) == 10
    assert all(not up and "loans: " in why and "incomplete listing" in why for up, why in beats)


def test_a_source_with_a_mark_whose_full_pass_fails_still_gets_its_edits(
    conn, fake, caplog, monkeypatch
) -> None:
    caplog.set_level(logging.INFO, logger="trove.sync")
    beats = _spy_beats(monkeypatch)
    clock = FakeClock(T0)
    sync = replace(SyncSettings(), heartbeat_interval_s=1)
    r = make_runner(conn, fake, clock, settings_for(sync=sync), heartbeat_url="http://unused")
    r.start()
    _ticks(r, clock, 2)
    assert beats == [(True, "")] * 2

    _cut_loans(fake)
    clock.advance(900)
    assert _ticks(r, clock, 1) == ["full"]
    fake.put_page(DS_A, loan(99, edited=db.stamp(clock.now)))
    assert _ticks(r, clock, 3) == ["incremental"] * 3

    assert conn.execute("SELECT 1 FROM pages WHERE id = ?", (page_id(99),)).fetchone()
    loans = state(conn, "loans")
    assert loans["full_success_at"] == db.stamp(T0)
    assert "incomplete listing" in loans["full_error"]
    assert loans["success_at"] == db.stamp(clock.now - timedelta(seconds=15))
    # Its full pass still fails: neither up nor recovered.
    assert [up for up, _why in beats[2:]] == [False] * 4
    assert len(_failures_logged(caplog, "loans")) == 1
    assert not [rec for rec in caplog.records if "recovered" in rec.getMessage()]


def test_an_incremental_pass_not_given_whole_waits_for_the_next_full_tick(conn, fake) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    _ticks(r, clock, 1)
    for n in range(10, 15):
        fake.put_page(DS_A, loan(n, edited=db.stamp(clock.now)))
    fake.limit_results(DS_A, 3)

    assert _ticks(r, clock, 59) == ["incremental"] * 59
    assert [run["ok"] for run in _of(conn, "incremental", "loans")] == [0]
    assert state(conn, "loans")["success_at"] is None

    # The full pass goes through: the incremental ones start again at once.
    fake.limit_results(DS_A, 100)
    assert _ticks(r, clock, 2) == ["full", "incremental"]
    loans = state(conn, "loans")
    assert loans["attempt_error"] is None
    assert loans["success_at"] == db.stamp(clock.now - timedelta(seconds=15))


def test_an_incremental_pass_is_tried_again_though_the_full_one_fails_too(conn, fake) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    _ticks(r, clock, 1)
    for n in range(10, 15):
        fake.put_page(DS_A, loan(n, edited=db.stamp(clock.now)))
    fake.limit_results(DS_A, 3)
    _ticks(r, clock, 120)  # 59 incremental, the full one, 59 incremental, the full one

    assert [run["ok"] for run in _of(conn, "full", "loans")] == [1, 0, 0]
    assert [run["ok"] for run in _of(conn, "incremental", "loans")] == [0, 0]


def test_a_retry_that_fails_otherwise_is_tried_again_at_once(conn, fake) -> None:
    """Only what would fail the same way waits: a 401 in its place is tried every tick."""
    clock = FakeClock(T0)
    _cut_loans(fake)
    r = make_runner(conn, fake, clock)
    r.start()
    _ticks(r, clock, 60)

    fake.fail(rf"/data_sources/{DS_A}/query$", 401, times=2)
    assert _ticks(r, clock, 4) == ["full"] + ["incremental"] * 3
    # Cut at the first tick; then the full tick and the two after it try it again.
    assert [run["ok"] for run in _of(conn, "full", "loans")] == [0, 0, 0, 0]


def test_the_error_of_a_source_that_waits_does_not_grow(conn, fake, monkeypatch) -> None:
    """A fresh exception each tick: one raised again would gather a traceback a tick."""
    seen: list[BaseException] = []
    real = Runner._failed

    def spy(self, source, kind, exc):
        seen.append(exc)
        real(self, source, kind, exc)

    monkeypatch.setattr(Runner, "_failed", spy)
    clock = FakeClock(T0)
    _cut_loans(fake)
    r = make_runner(conn, fake, clock)
    r.start()
    _ticks(r, clock, 5)
    assert len({id(exc) for exc in seen}) == 5
    assert len({str(exc) for exc in seen}) == 1


# -- a source whose full pass fails the same way each time ------------------

EVERY_TICK = replace(SyncSettings(), heartbeat_interval_s=1)  # a heartbeat each tick
START = "strt"
DATED = {"Start": {"id": START, "name": "Start", "type": "date", "date": {}}}
UNDATED = {"Name": {"id": "title", "name": "Name", "type": "title", "title": {}}}


def _windowed(field: str = START) -> Settings:
    """`settings_for`, loans kept by a window on `field`."""
    loans = replace(LOANS, window_field=field, window_days=7)
    return replace(settings_for(sync=EVERY_TICK), sources=(loans, NOTES))


def _asked(fake, since: int) -> list[str]:
    """The requests of loans itself from number `since` on."""
    return [f"{method} {path}" for method, path, *_ in fake.requests[since:] if DS_A in path]


def _recovered(caplog) -> list[str]:
    return [rec.getMessage() for rec in caplog.records if "recovered" in rec.getMessage()]


@pytest.mark.parametrize("path", ["$", "/query$"], ids=["schema", "query"])
def test_a_source_always_refused_as_invalid_waits_for_the_full_tick(
    conn, fake, caplog, monkeypatch, path
) -> None:
    caplog.set_level(logging.INFO, logger="trove.sync")
    beats = _spy_beats(monkeypatch)
    clock = FakeClock(T0)
    r = make_runner(
        conn, fake, clock, settings_for(sync=EVERY_TICK), heartbeat_url="http://unused")
    r.start()
    fake.fail(rf"/data_sources/{DS_A}{path}", 400, times=10_000, code="validation_error")

    assert _ticks(r, clock, 1) == ["full"]
    mark = len(fake.requests)
    assert _ticks(r, clock, 59) == ["incremental"] * 59
    assert _asked(fake, mark) == []
    assert _ticks(r, clock, 2) == ["full", "incremental"]

    assert [run["ok"] for run in _of(conn, "full", "loans")] == [0, 0]
    assert len(_of(conn, "full", "notices")) == 2
    assert state(conn, "notices")["success_at"] == db.stamp(clock.now - timedelta(seconds=15))
    assert beats == [(False, "loans: Notion answered 400 (validation_error)")] * 62
    assert len(_failures_logged(caplog, "loans")) == 1
    assert _recovered(caplog) == []


def test_a_source_whose_window_field_is_wrong_waits_for_the_full_tick(
    conn, fake, caplog, monkeypatch
) -> None:
    caplog.set_level(logging.INFO, logger="trove.sync")
    beats = _spy_beats(monkeypatch)
    clock = FakeClock(T0)
    fake.set_schema(DS_A, DATED)
    r = make_runner(conn, fake, clock, _windowed("wrong"), heartbeat_url="http://unused")
    r.start()

    assert _ticks(r, clock, 1) == ["full"]
    mark = len(fake.requests)
    assert _ticks(r, clock, 59) == ["incremental"] * 59
    assert _asked(fake, mark) == []
    assert _ticks(r, clock, 2) == ["full", "incremental"]

    assert len(_of(conn, "full", "notices")) == 2
    assert beats == [(False, "loans: window field deleted")] * 62
    assert len(_failures_logged(caplog, "loans")) == 1
    assert _recovered(caplog) == []
    loans = state(conn, "loans")
    assert (loans["attempt_error"], loans["full_error"]) == (None, "window field deleted")

    # The config put right, the sync starts anew: read at once.
    r = make_runner(conn, fake, clock, _windowed(), heartbeat_url="http://unused")
    r.start()
    assert _ticks(r, clock, 2) == ["full", "incremental"]
    assert beats[62:] == [(True, "")] * 2
    assert state(conn, "loans")["full_error"] is None


def test_a_source_refused_once_is_read_by_the_next_full_tick(
    conn, fake, caplog, monkeypatch
) -> None:
    caplog.set_level(logging.INFO, logger="trove.sync")
    beats = _spy_beats(monkeypatch)
    clock = FakeClock(T0)
    r = make_runner(
        conn, fake, clock, settings_for(sync=EVERY_TICK), heartbeat_url="http://unused")
    r.start()
    fake.fail(rf"/data_sources/{DS_A}/query$", 400, times=1)

    assert _ticks(r, clock, 62) == ["full"] + ["incremental"] * 59 + ["full", "incremental"]

    loans = state(conn, "loans")
    assert loans["full_success_at"] == db.stamp(T0 + timedelta(seconds=900))
    assert loans["success_at"] == db.stamp(T0 + timedelta(seconds=915))
    assert [up for up, _why in beats] == [False] * 60 + [True] * 2
    assert _recovered(caplog) == ["loans: recovered after 60 failed ticks"]


def test_a_source_with_a_mark_whose_full_pass_is_refused_still_gets_its_edits(
    conn, fake, caplog, monkeypatch
) -> None:
    caplog.set_level(logging.INFO, logger="trove.sync")
    beats = _spy_beats(monkeypatch)
    clock = FakeClock(T0)
    r = make_runner(
        conn, fake, clock, settings_for(sync=EVERY_TICK), heartbeat_url="http://unused")
    r.start()
    _ticks(r, clock, 1)
    clock.advance(900)
    fake.fail(rf"/data_sources/{DS_A}$", 400, times=10_000)

    assert _ticks(r, clock, 1) == ["full"]
    fake.put_page(DS_A, loan(99, edited=db.stamp(clock.now)))
    assert _ticks(r, clock, 3) == ["incremental"] * 3

    assert conn.execute("SELECT 1 FROM pages WHERE id = ?", (page_id(99),)).fetchone()
    assert [up for up, _why in beats] == [True] + [False] * 4
    assert len(_failures_logged(caplog, "loans")) == 1
    assert _recovered(caplog) == []


def test_a_source_with_a_mark_whose_window_field_went_is_failed_until_it_is_back(
    conn, fake, caplog, monkeypatch
) -> None:
    caplog.set_level(logging.INFO, logger="trove.sync")
    beats = _spy_beats(monkeypatch)
    clock = FakeClock(T0)
    fake.set_schema(DS_A, DATED)
    r = make_runner(conn, fake, clock, _windowed(), heartbeat_url="http://unused")
    r.start()
    _ticks(r, clock, 2)
    assert beats == [(True, "")] * 2

    fake.set_schema(DS_A, UNDATED)
    clock.advance(900)
    assert _ticks(r, clock, 1) == ["full"]
    fake.put_page(DS_A, loan(99, edited=db.stamp(clock.now)))
    assert _ticks(r, clock, 59) == ["incremental"] * 59

    assert conn.execute("SELECT 1 FROM pages WHERE id = ?", (page_id(99),)).fetchone()
    loans = state(conn, "loans")
    assert loans["success_at"] == db.stamp(clock.now - timedelta(seconds=15))
    assert loans["attempt_error"] is None
    assert beats[2:] == [(False, "loans: window field deleted")] * 60
    assert len(_failures_logged(caplog, "loans")) == 1
    assert _recovered(caplog) == []

    fake.set_schema(DS_A, DATED)
    assert _ticks(r, clock, 2) == ["full", "incremental"]
    assert beats[62:] == [(True, "")] * 2
    assert _recovered(caplog) == ["loans: recovered after 60 failed ticks"]
    assert state(conn, "loans")["full_error"] is None


def test_a_full_pass_that_fails_once_does_not_hold_its_source_failed(
    conn, fake, caplog, monkeypatch
) -> None:
    """Notion was down for a moment: the next pass that goes through is a recovery,
    with no wait for the next full one."""
    caplog.set_level(logging.INFO, logger="trove.sync")
    beats = _spy_beats(monkeypatch)
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock, settings_for(sync=EVERY_TICK),
                    heartbeat_url="http://unused")
    r.start()
    _ticks(r, clock, 2)
    beats.clear()
    clock.advance(900)
    fake.fail(rf"/data_sources/{DS_A}$", 500, times=10_000)
    assert _ticks(r, clock, 1) == ["full"]
    fake.clear_failures()

    assert _ticks(r, clock, 5) == ["incremental"] * 5

    assert [up for up, _why in beats] == [False] + [True] * 5
    assert _recovered(caplog) == ["loans: recovered after 1 failed ticks"]


@pytest.mark.parametrize("passing", [500, 429, 401, 403, "bug"])
@pytest.mark.parametrize("lasting", ["window", "invalid", "incomplete"])
def test_a_source_not_read_whole_stays_failed_though_its_next_full_pass_fails_otherwise(
    conn, fake, caplog, monkeypatch, lasting, passing
) -> None:
    """Only a full pass that went through tells that the source is read whole."""
    caplog.set_level(logging.INFO, logger="trove.sync")
    beats = _spy_beats(monkeypatch)
    clock = FakeClock(T0)
    fake.set_schema(DS_A, DATED)
    settings = _windowed() if lasting == "window" else settings_for(sync=EVERY_TICK)
    r = make_runner(conn, fake, clock, settings, heartbeat_url="http://unused")
    r.start()
    _ticks(r, clock, 2)
    beats.clear()

    if lasting == "window":
        fake.set_schema(DS_A, UNDATED)
    elif lasting == "invalid":
        fake.fail(rf"/data_sources/{DS_A}$", 400, times=1)
    else:
        _cut_loans(fake)
    clock.advance(900)
    assert _ticks(r, clock, 60) == ["full"] + ["incremental"] * 59

    with monkeypatch.context() as patched:
        if passing == "bug":
            real = passes.full_pass

            def broken(conn, client, settings, source, now):
                if source.name == "loans":
                    raise KeyError("results")
                return real(conn, client, settings, source, now)

            patched.setattr(passes, "full_pass", broken)
        else:
            fake.fail(rf"/data_sources/{DS_A}$", passing, times=10_000)
        assert _ticks(r, clock, 1) == ["full"]
    fake.clear_failures()
    fake.put_page(DS_A, loan(99, edited=db.stamp(clock.now)))
    assert _ticks(r, clock, 59) == ["incremental"] * 59

    assert [up for up, _why in beats] == [False] * 120
    assert _recovered(caplog) == []
    assert conn.execute("SELECT 1 FROM pages WHERE id = ?", (page_id(99),)).fetchone()

    fake.set_schema(DS_A, DATED)
    fake.limit_results(DS_A, 100)
    assert _ticks(r, clock, 2) == ["full", "incremental"]
    assert [up for up, _why in beats[120:]] == [True] * 2
    assert _recovered(caplog) == ["loans: recovered after 120 failed ticks"]


@pytest.mark.parametrize("otherwise", [500, 403, "bug"])
@pytest.mark.parametrize("lasting", ["window", "invalid", "incomplete"])
def test_a_source_that_waited_and_then_failed_otherwise_is_told_by_the_last_error(
    conn, fake, caplog, monkeypatch, lasting, otherwise
) -> None:
    """The log, the heartbeat and `full_error` say the same: why the last try failed."""
    caplog.set_level(logging.INFO, logger="trove.sync")
    beats = _spy_beats(monkeypatch)
    clock = FakeClock(T0)
    fake.set_schema(DS_A, DATED)
    settings = _windowed() if lasting == "window" else settings_for(sync=EVERY_TICK)
    r = make_runner(conn, fake, clock, settings, heartbeat_url="http://unused")
    r.start()
    _ticks(r, clock, 2)
    if lasting == "window":
        fake.set_schema(DS_A, UNDATED)
    elif lasting == "invalid":
        fake.fail(rf"/data_sources/{DS_A}$", 400, times=1)
    else:
        _cut_loans(fake)
    clock.advance(900)
    assert _ticks(r, clock, 60) == ["full"] + ["incremental"] * 59
    first = state(conn, "loans")["full_error"]
    beats.clear()
    caplog.clear()

    with monkeypatch.context() as patched:
        if otherwise == "bug":
            real = passes.refresh_schema

            def broken(conn, client, source, now):
                if source.name == "loans":
                    raise KeyError("results")
                return real(conn, client, source, now)

            patched.setattr(passes, "refresh_schema", broken)
        else:
            fake.fail(rf"/data_sources/{DS_A}$", otherwise, times=10_000)
        assert _ticks(r, clock, 1) == ["full"]
    fake.clear_failures()
    _ticks(r, clock, 59)

    last = state(conn, "loans")["full_error"]
    assert last and last != first
    assert [up for up, _why in beats] == [False] * 60
    assert all(last in why for _up, why in beats), beats[:2]
    lines = [rec.getMessage() for rec in caplog.records if "pass failed" in rec.getMessage()]
    assert len(lines) == 1 and last in lines[0], lines


def test_a_source_that_waited_and_is_then_not_shared_is_tried_every_tick(conn, fake) -> None:
    """With no mark: shared again, it is read by the next tick, as any such source."""
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    fake.fail(rf"/data_sources/{DS_A}$", 400, times=1)
    _ticks(r, clock, 60)
    fake.fail(rf"/data_sources/{DS_A}$", 403, times=3)

    assert _ticks(r, clock, 4) == ["full"] + ["incremental"] * 3

    assert [run["ok"] for run in _of(conn, "full", "loans")] == [0, 0, 0, 0, 1]
    assert state(conn, "loans")["full_success_at"] == db.stamp(clock.now - timedelta(seconds=15))


def test_an_incremental_pass_refused_as_invalid_is_tried_again_at_once(conn, fake) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    _ticks(r, clock, 2)
    fake.fail(rf"/data_sources/{DS_A}/query$", 400, times=3)

    mark = len(fake.requests)
    assert _ticks(r, clock, 4) == ["incremental"] * 4

    assert len(_asked(fake, mark)) == 4  # one query a tick
    assert [run["ok"] for run in _of(conn, "incremental", "loans")] == [0, 0, 0]
    loans = state(conn, "loans")
    assert loans["attempt_error"] is None
    assert loans["success_at"] == db.stamp(clock.now - timedelta(seconds=15))


@pytest.mark.parametrize("status", [401, 500])
def test_a_source_that_fails_for_now_is_tried_again_every_tick(conn, fake, status) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock)
    r.start()
    fake.fail(rf"/data_sources/{DS_A}", status, times=10_000)
    assert _ticks(r, clock, 3) == ["full"] + ["incremental"] * 2

    fake.clear_failures()
    assert _ticks(r, clock, 2) == ["incremental"] * 2
    assert [run["ok"] for run in _of(conn, "full", "loans")] == [0, 0, 0, 1]


def test_half_of_a_surrogate_pair_in_one_page_does_not_stop_its_collection(conn, fake) -> None:
    """A text cut in the middle of an emoji: JSON carries the half left, UTF-8 cannot.
    The page is kept with U+FFFD in its place, and so are the pages beside it."""
    clock = FakeClock(T0)
    note = {"id": "nt", "type": "rich_text", "rich_text": [
        {"type": "text", "plain_text": "cut \ud83d", "text": {"content": "cut \ud83d"}},
        {"type": "text", "plain_text": "whole \U0001f600", "text": {"content": "whole \U0001f600"}},
    ]}
    fake.put_page(DS_A, {**loan(3), "properties": {"Note": note}})
    fake.put_page(DS_A, loan(4))
    r = make_runner(conn, fake, clock)
    r.start()
    _ticks(r, clock, 2)

    loans = state(conn, "loans")
    assert loans["attempt_error"] is None and loans["pages_live"] == 3
    held = json.loads(conn.execute(
        "SELECT props_json FROM pages WHERE id = ?", (page_id(3),)).fetchone()[0])
    assert [part["plain_text"] for part in held["nt"]["rich_text"]] == [
        "cut \ufffd", "whole \U0001f600"]


# -- the Trove export ----------------------------------------


def test_export_after_a_whole_full_tick_only(conn, fake) -> None:
    spy = SpyExporter()
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock, exporter=spy)
    r.start()

    assert r.tick() == "full" and spy.calls == 1
    clock.advance(15)
    assert r.tick() == "incremental" and spy.calls == 1


def test_stopped_full_tick_does_not_export(conn, fake, monkeypatch) -> None:
    spy = SpyExporter()
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock, exporter=spy)
    r.start()
    real = passes.full_pass

    def full_then_stop(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        finally:
            clock.stop.set()  # SIGTERM while the first collection is read

    monkeypatch.setattr(passes, "full_pass", full_then_stop)
    r.run(clock.stop)

    assert [run["collection"] for run in runs(conn, "full")] == ["loans"]
    assert spy.calls == 0


def test_a_stop_during_the_last_collection_does_not_export(conn, fake, monkeypatch) -> None:
    """The tick went over every collection (it is whole), but the stop came while the
    last was read: the process is ending, and the export is not started."""
    spy = SpyExporter()
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock, exporter=spy)
    r.start()
    real = passes.full_pass

    def stop_on_the_last(conn, client, settings, source, at):
        try:
            return real(conn, client, settings, source, at)
        finally:
            if source.name == "notices":
                clock.stop.set()

    monkeypatch.setattr(passes, "full_pass", stop_on_the_last)
    r.run(clock.stop)

    assert [run["collection"] for run in runs(conn, "full")] == ["loans", "notices"]
    assert spy.calls == 0


def test_a_full_tick_with_a_failed_collection_still_exports(conn, fake) -> None:
    """The pass went to the end; the export itself decides what a failed collection
    means (its rows held: exported with its error; unreadable: its file is broken and
    the rest are published)."""
    spy = SpyExporter()
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock, exporter=spy)
    r.start()
    fake.fail(rf"/data_sources/{DS_A}$", 400, times=1)

    assert r.tick() == "full" and spy.calls == 1


def test_close_closes_the_exporter(conn, fake) -> None:
    spy = SpyExporter()
    r = make_runner(conn, fake, FakeClock(T0), exporter=spy)
    r.close()
    assert spy.closed
    make_runner(conn, fake, FakeClock(T0)).close()  # no exporter: nothing to close


# -- sync_meta -------------------------------------------------------------


def test_meta_has_no_token(conn, fake, monkeypatch) -> None:
    monkeypatch.setenv("TROVE_NOTION_TOKEN", TOKEN)
    monkeypatch.setenv("TROVE_SYNC_VERSION", "abc1234")
    r = make_runner(conn, fake, FakeClock(T0))
    r.start()

    meta = {row["key"]: row["value"] for row in conn.execute("SELECT * FROM sync_meta")}
    assert meta == {
        "db_schema": str(db.SCHEMA_VERSION),
        "db_read_schema": str(db.reader_needs(db.SCHEMA_VERSION)),
        "sync_version": "abc1234",
        "host": "example-host",
        "role": "replica",
        "process_started_at": db.stamp(T0),
        "people.kept_by": db.stamp(T0),
        "process_stopped_at": "",
        "previous_stopped_at": "",
        "integration": "Trove test",
        "timezone": "+00:00",
    }
    for value in meta.values():
        assert TOKEN not in value


def test_what_0_3_2_left_of_the_removed_dates_is_in_no_ones_way(
    conn, fake, tmp_path: Path
) -> None:
    """The marks stay as they were, for a way back to 0.3.2, and `status` shows them."""
    left = {"writeback.last_page": f"{DS_A} a page"}
    for key, value in left.items():
        conn.execute("INSERT INTO sync_meta(key, value, updated_at) VALUES (?, ?, ?)",
                     (key, value, db.stamp(T0)))
    conn.execute("INSERT INTO sync_runs(kind, collection, started_at, finished_at, ok) "
                 "VALUES ('writeback', 'loans', ?, ?, 1)", (db.stamp(T0), db.stamp(T0)))
    settings = settings_for(LOANS)
    r = make_runner(conn, fake, FakeClock(T0), settings)
    r.start()

    assert r.tick() == "full"

    on_disk = replace(settings, host=replace(settings.host, db_path=tmp_path / "trove.db"))
    catalog = Catalog(on_disk, now=lambda: T0)
    try:
        status = Tools(catalog).status()
    finally:
        catalog.close()
    assert status["sync_meta"].items() >= left.items()
    assert {"writeback", "full"} <= {run["kind"] for run in status["sync_runs"]}


def test_the_label_in_the_database_is_that_of_the_last_start(
    conn, fake, tmp_path: Path, monkeypatch
) -> None:
    """`integration` is optional: a start without it leaves no label of an earlier one."""
    monkeypatch.setenv("TROVE_HOST", "example-host")
    monkeypatch.delenv("TROVE_DB", raising=False)
    config = tmp_path / "trove.toml"
    label = 'integration = "Trove test"\n'
    assert label in CONFIG

    def started(text: str) -> str:
        config.write_text(text)
        make_runner(conn, fake, FakeClock(T0), load_settings(config)).start()
        (value,) = conn.execute(
            "SELECT value FROM sync_meta WHERE key = 'integration'").fetchone()
        return value

    assert started(CONFIG) == "Trove test"
    assert started(CONFIG.replace(label, "")) == ""
    assert started(CONFIG) == "Trove test"


def test_sync_version_from_git_else_unknown(monkeypatch) -> None:
    monkeypatch.delenv("TROVE_SYNC_VERSION", raising=False)
    package = Path(runner.__file__).parent
    head = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"], cwd=package,
        check=False, capture_output=True, text=True,
    )
    if head.returncode == 0:
        assert runner.sync_version() == head.stdout.strip()
    monkeypatch.setenv("PATH", "")  # no git to ask
    assert runner.sync_version() == "unknown"


def test_start_survives_notion_out_of_reach(conn, fake) -> None:
    fake.fail(r"/data_sources/", 500, times=6)
    r = make_runner(conn, fake, FakeClock(T0))
    r.start()
    meta = {row["key"] for row in conn.execute("SELECT key FROM sync_meta")}
    assert "process_started_at" in meta


# -- the process -----------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8123/v1",
        "http://localhost:8123/v1",
        "http://[::1]:8123/v1",
        "https://LOCALHOST/v1",
    ],
)
def test_notion_url_on_loopback_is_taken(monkeypatch, url: str) -> None:
    monkeypatch.setenv("TROVE_NOTION_URL", url)
    assert runner._notion_url() == url


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1.evil.com/v1",
        "http://localhost\uff20evil.com/v1",  # a fullwidth @
        "http://localhost.evil.com/v1",
        "http://evil.com/127.0.0.1",
        "https://api.notion.com/v1",
        "file://localhost/etc/hosts",
        "127.0.0.1:8123",
        "http://[::1/v1",
    ],
)
def test_notion_url_off_loopback_is_refused(monkeypatch, url: str) -> None:
    monkeypatch.setenv("TROVE_NOTION_URL", url)
    with pytest.raises(ConfigInvalid) as info:
        runner._notion_url()
    assert "TROVE_NOTION_URL" in str(info.value)


def test_empty_notion_url_is_unset(monkeypatch) -> None:
    monkeypatch.setenv("TROVE_NOTION_URL", "")
    assert runner._notion_url() is None
    monkeypatch.delenv("TROVE_NOTION_URL")
    assert runner._notion_url() is None

CONFIG = f"""
[sync]

[hosts.example-host]
role = "replica"
db_path = "unused.db"
incremental_interval_s = 1
integration = "Trove test"

[[sources]]
name = "loans"
data_source_id = "{DS_A}"
archived_fields = []
"""


def trove_sync() -> str:
    script = Path(sys.executable).parent / "trove-sync"
    assert script.is_file(), "the trove-sync entry point is not installed"
    return str(script)


def process_env(tmp_path: Path, url: str, config_text: str = CONFIG, **extra: str) -> dict[str, str]:
    config = tmp_path / "trove.toml"
    config.write_text(config_text)
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("TROVE_")
    }
    env.update(
        TROVE_CONFIG=str(config),
        TROVE_HOST="example-host",
        TROVE_DB=str(tmp_path / "t.db"),
        TROVE_NOTION_TOKEN=TOKEN,
        TROVE_NOTION_URL=url,
        **extra,
    )
    return env


def test_a_config_of_0_2_2_is_refused_before_the_database_is_opened(tmp_path: Path) -> None:
    old = CONFIG + 'coverage = "window"\nwindow_field = "exStart"\n'
    env = process_env(tmp_path, "http://127.0.0.1:9/v1", old)
    path = tmp_path / "t.db"
    conn = db.open_writer(path)
    db.set_meta(conn, "host", "example-host", "2026-10-17T07:00:00.000Z")
    conn.close()
    before = path.read_bytes()

    ended = subprocess.run(
        [trove_sync()], env=env, capture_output=True, text=True, timeout=30, check=False
    )

    assert ended.returncode == 2, ended.stderr
    assert "source 'loans'" in ended.stderr and "window_days = 7" in ended.stderr
    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["t.db", "trove.toml"]


def wait_for_runs(path: Path, kinds: set[str], deadline_s: float = 30) -> set[str]:
    deadline = time.monotonic() + deadline_s
    seen: set[str] = set()
    while time.monotonic() < deadline:
        if path.is_file():
            try:
                reader = db.open_reader(path)
                try:
                    seen = {row[0] for row in reader.execute("SELECT kind FROM sync_runs")}
                finally:
                    reader.close()
            except sqlite3.Error:
                seen = set()
            if kinds <= seen:
                return seen
        time.sleep(0.05)
    return seen


def wait_for_meta(path: Path, key: str, deadline_s: float = 30) -> str | None:
    """The value of `key` in sync_meta once it is there, or None at the target."""
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        try:
            reader = db.open_reader(path)
            try:
                row = reader.execute("SELECT value FROM sync_meta WHERE key = ?", (key,)).fetchone()
            finally:
                reader.close()
        except sqlite3.Error:
            row = None
        if row is not None:
            return row[0]
        time.sleep(0.05)
    return None


def test_sigterm_stops_cleanly(tmp_path: Path, fake) -> None:
    env = process_env(tmp_path, fake.base_url)
    proc = subprocess.Popen(
        [trove_sync()], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        # A full pass, then an incremental one that changed nothing.
        seen = wait_for_runs(tmp_path / "t.db", {"full", "incremental_idle"})
        assert {"full", "incremental_idle"} <= seen
        proc.send_signal(signal.SIGTERM)
        _out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == 0, err.decode()
    assert TOKEN.encode() not in err

    # Left in rollback mode: one file, header byte 18 = 1, so a reader
    # that may not write the directory opens it while the sync is down.
    assert not (tmp_path / "t.db-wal").exists()
    assert not (tmp_path / "t.db-shm").exists()
    with open(tmp_path / "t.db", "rb") as file:
        assert file.read(19)[18] == 1

    check = sqlite3.connect(tmp_path / "t.db")
    try:
        assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert check.execute(
            "SELECT ok FROM sync_runs WHERE kind = 'full' AND collection = 'loans'"
        ).fetchone()[0] == 1
    finally:
        check.close()


def test_the_smallest_config_of_readme_syncs_and_serves(tmp_path: Path, fake) -> None:
    """README's first trove.toml, its db_path alone changed and a source with no key
    but its name and id: no TROVE_HOST for the sync nor for the server."""
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    block = readme.split("The smallest one that works:")[1].split("```")[1]
    text = textwrap.dedent(block.removeprefix("toml\n"))
    assert text.count('"/absolute/path/to/trove.db"') == 1
    path = tmp_path / "t.db"
    text = text.replace('"/absolute/path/to/trove.db"', json.dumps(str(path)))
    text += f'\n[[sources]]\nname = "loans"\ndata_source_id = "{DS_A}"\n'
    fake.set_schema(DS_A, {
        "Name": {"id": "title", "name": "Name", "type": "title", "title": {}},
        "Fee": {"id": "pts", "name": "Fee", "type": "number", "number": {}},
    })
    env = process_env(tmp_path, fake.base_url, text)
    del env["TROVE_HOST"], env["TROVE_DB"]
    proc = subprocess.Popen(
        [trove_sync()], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        seen = wait_for_runs(path, {"full"})
        proc.send_signal(signal.SIGTERM)
        _out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert "full" in seen, err.decode()
    assert proc.returncode == 0, err.decode()

    names, (every, *told) = _calls(tmp_path / "trove.toml", [
        ("query", {"collection": "loans", **state})
        for state in ({}, {"state": "active"}, {"state": "closed"})
    ], {"TROVE_HOST": ""})

    assert set(names) == TOOLS
    assert _payload(every)["count"] == 1
    # Nothing in it says what closes a page.
    for refused in told:
        assert refused.is_error and "closed_status" in refused.content[0].text


def test_the_process_scrubs_signed_links_from_old_rows_of_the_journal(
    tmp_path: Path, fake
) -> None:
    """A journal an older daemon wrote keeps the signed link of a file Notion
    hosts; the daemon takes it out once it starts, before it writes anything."""
    signed = "https://hosted.example.test/old.png?signature=z"
    before = {"properties": {"efil": {"id": "efil", "type": "files", "files": [
        {"name": "old.png", "type": "file",
         "file": {"url": signed, "expiry_time": "2026-12-03T10:00:00.000Z"}}]}}}
    path = tmp_path / "t.db"
    conn = db.open_writer(path)
    conn.execute(
        "INSERT INTO writes(created_at, op, state, before_json) VALUES (?, ?, ?, ?)",
        ("2026-12-01T00:00:00Z", "update_page", "done", json.dumps(before)),
    )
    db.close_writer(conn, path)

    env = process_env(tmp_path, fake.base_url)
    proc = subprocess.Popen(
        [trove_sync()], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        assert "full" in wait_for_runs(path, {"full"})
        proc.send_signal(signal.SIGTERM)
        _out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == 0, err.decode()

    check = sqlite3.connect(path)
    try:
        kept = json.loads(check.execute("SELECT before_json FROM writes").fetchone()[0])
    finally:
        check.close()
    assert kept["properties"]["efil"]["files"] == [
        {"name": "old.png", "type": "file", "file": {}}]


def test_sigterm_with_export_leaves_rollback_mode(tmp_path: Path, fake) -> None:
    """The export's reader is closed before the writer, so the file still goes back to
    rollback mode. A set the readers' contract ([export.contract]) does not
    take is not published: the export of the first full pass reads it all and
    publishes nothing, and says so in `export.last_error`."""
    out = tmp_path / "export"
    out.mkdir()
    # A schema with no title is refused by the reader, and nothing would be read.
    fake.set_schema(DS_A, {
        "Name": {"id": "title", "name": "Name", "type": "title", "title": {}},
        "Fee": {"id": "pts", "name": "Fee", "type": "number", "number": {}},
    })
    config = CONFIG.replace(
        'integration = "Trove test"', f'integration = "Trove test"\nexport_dir = "{out}"'
    ) + '\n[export.contract.loans.wrapper]\nowner = ["str"]\n'
    env = process_env(tmp_path, fake.base_url, config_text=config)
    proc = subprocess.Popen(
        [trove_sync()], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        seen = wait_for_runs(tmp_path / "t.db", {"full", "incremental_idle"})
        assert {"full", "incremental_idle"} <= seen
        error = wait_for_meta(tmp_path / "t.db", "export.last_error")
        proc.send_signal(signal.SIGTERM)
        _out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == 0, err.decode()
    assert error is not None and " contract: loans: " in error, err.decode()
    assert list(out.iterdir()) == []
    assert not (tmp_path / "t.db-wal").exists()
    assert not (tmp_path / "t.db-shm").exists()
    with open(tmp_path / "t.db", "rb") as file:
        assert file.read(19)[18] == 1


@pytest.mark.parametrize("sent", [signal.SIGTERM, signal.SIGINT], ids=["sigterm", "ctrl_c"])
def test_sigterm_during_a_long_retry_after_stops_within_the_supervisor_s_grace(
    tmp_path: Path, fake, sent
) -> None:
    # launchd kills a job 20 s after SIGTERM (ExitTimeOut): a stop must not
    # wait out the pause Notion asked for, nor the rest of the pass.
    fake.fail(r"/query$", 429, times=10, retry_after="30")
    env = process_env(tmp_path, fake.base_url)
    proc = subprocess.Popen(
        [trove_sync()], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        deadline = time.monotonic() + 30
        while not any(path.endswith("/query") for _m, path, _b, _h in fake.requests):
            assert time.monotonic() < deadline, "the pass never listed"
            time.sleep(0.05)
        time.sleep(0.3)  # into the 30 s pause
        proc.send_signal(sent)
        # Within the supervisor's 20 s, and well short of what is left of the pause.
        try:
            _out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            pytest.fail("trove-sync still runs 10 s after SIGTERM")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == 0, err.decode()
    assert TOKEN.encode() not in err
    assert sum(path.endswith("/query") for _m, path, _b, _h in fake.requests) == 1

    # Left in rollback mode, with the stop on record.
    assert not (tmp_path / "t.db-wal").exists()
    with open(tmp_path / "t.db", "rb") as file:
        assert file.read(19)[18] == 1
    check = sqlite3.connect(tmp_path / "t.db")
    try:
        assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert check.execute(
            "SELECT value FROM sync_meta WHERE key = 'process_stopped_at'"
        ).fetchone()[0]
        kind, error = check.execute(
            "SELECT attempt_kind, attempt_error FROM sync_state WHERE collection = 'loans'"
        ).fetchone()
        assert kind == "full"
        assert error == STOPPED
        assert check.execute(
            "SELECT ok FROM sync_runs WHERE kind = 'full' AND collection = 'loans'"
        ).fetchone()[0] == 0
    finally:
        check.close()


SIGNAL_STORM = """
import os, signal, sys, threading, time
from trove.sync import runner

stop = threading.Event()
runner._stop_on_signals(stop)

def storm():
    end = time.monotonic() + 2
    while time.monotonic() < end:
        os.kill(os.getpid(), signal.SIGTERM)
        os.kill(os.getpid(), signal.SIGINT)
        time.sleep(0.0005)

threading.Thread(target=storm, daemon=True).start()
end = time.monotonic() + 2
while time.monotonic() < end:
    stop.wait(0.0001)  # the throttle's and the pause's wait, over and over
print("done", stop.is_set(), flush=True)
"""


def test_signals_landing_in_the_stop_wait_do_not_deadlock() -> None:
    # A handler that sets the event runs in the main thread, which may be inside
    # the event's own wait holding its (non-reentrant) lock: it waits for itself
    # and launchd SIGKILLs the process 20 s later, close_writer never run.
    try:
        done = subprocess.run(
            [sys.executable, "-c", SIGNAL_STORM],
            check=False, capture_output=True, text=True, timeout=20,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("the process hangs in a signal handler")
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.split() == ["done", "True"]
    assert done.stderr == ""


SIGNAL_RIGHT_AFTER_THE_HANDLER = """
import os, signal, threading
from trove.sync import runner

real_signal = signal.signal

def signal_then_sigterm(signum, handler):
    previous = real_signal(signum, handler)
    if signum == signal.SIGTERM:
        os.kill(os.getpid(), signal.SIGTERM)  # lands before the next line runs
    return previous

signal.signal = signal_then_sigterm
stop = threading.Event()
runner._stop_on_signals(stop)
print("stop", stop.wait(2), flush=True)
"""


def test_a_signal_right_after_the_handler_is_installed_still_stops() -> None:
    # The handler does nothing by itself: a signal it takes before the wakeup
    # fd is set would be swallowed, and only launchd's SIGKILL would end it.
    done = subprocess.run(
        [sys.executable, "-c", SIGNAL_RIGHT_AFTER_THE_HANDLER],
        check=False, capture_output=True, text=True, timeout=20,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.split() == ["stop", "True"]


def test_process_without_token_exits_2(tmp_path: Path, fake) -> None:
    env = process_env(tmp_path, fake.base_url)
    del env["TROVE_NOTION_TOKEN"]
    done = subprocess.run([trove_sync()], env=env, check=False, capture_output=True, timeout=30)
    assert done.returncode == 2
    assert b"TROVE_NOTION_TOKEN" in done.stderr
    assert fake.requests == []


@pytest.mark.parametrize("hosts", ["", "[hosts]\n"])
def test_process_with_no_host_in_its_config_is_told_to_add_one(tmp_path: Path, hosts: str) -> None:
    env = process_env(tmp_path, "http://127.0.0.1:9/v1", hosts)
    del env["TROVE_HOST"]
    done = subprocess.run(
        [trove_sync()], env=env, check=False, capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 2
    assert done.stderr == (
        f"trove-sync: config {tmp_path / 'trove.toml'} is not usable: "
        "[hosts] has no host: add [hosts.<name>]\n"
    )


def test_process_refuses_a_notion_url_off_this_machine(tmp_path: Path, fake) -> None:
    env = process_env(tmp_path, "https://notion.example.invalid/v1")
    done = subprocess.run([trove_sync()], env=env, check=False, capture_output=True, timeout=30)
    assert done.returncode == 2
    assert b"TROVE_NOTION_URL" in done.stderr
    assert TOKEN.encode() not in done.stderr


def test_start_keeps_the_data_source_titles(conn, fake) -> None:
    fake.add_source(DS_A, {"title": [{"type": "text", "plain_text": "Loans"}], "properties": {}})
    make_runner(conn, fake, FakeClock(T0)).start()

    titles = dict(conn.execute(
        "SELECT collection, title FROM data_sources WHERE id != ?", (db.PAGES,)).fetchall())
    assert titles == {"loans": "Loans", "notices": ""}  # an untitled source is "", not unknown


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_discovery_says_to_check_the_token_and_the_connection(
    conn, fake, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    fake.fail(r"/v1/search", status, times=1, code="unauthorized")

    make_runner(conn, fake, FakeClock(T0)).start()

    (line,) = [r.getMessage() for r in caplog.records if "discovery" in r.getMessage()]
    assert str(status) in line
    assert "check the token" in line
    assert "connected" in line


def test_a_discovery_that_failed_otherwise_gives_no_hint_of_the_token(
    conn, fake, caplog: pytest.LogCaptureFixture
) -> None:
    fake.fail(r"/v1/search", 400, times=1, code="validation_error")

    make_runner(conn, fake, FakeClock(T0)).start()

    (line,) = [r.getMessage() for r in caplog.records if "discovery" in r.getMessage()]
    assert "token" not in line


def _problems(conn: sqlite3.Connection, clock: FakeClock) -> list[str]:
    """`status`'s problems of the database the runner writes, read as the server reads them."""
    path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    settings = settings_for(LOANS)
    settings = replace(settings, host=replace(settings.host, db_path=path))
    catalog = Catalog(settings, now=lambda: clock.now)
    try:
        warning = catalog.answer().freshness(["loans"]).warning or ""
        problems = catalog.problems()
        # The freshness warning names what problems names.
        assert all(line.removeprefix("loans: ") in warning for line in problems)
        return problems
    finally:
        catalog.close()


def test_a_restart_after_downtime_names_no_full_pass_overdue_before_it_is_tried(
    conn, fake
) -> None:
    """The first tick after a start is incremental, so the edits of the time the host was
    down come first: after a stop asked for, the full pass, not tried yet, is no problem
    until the next tick tries it. One that is tried and fails is."""
    clock = FakeClock(T0)
    fake.set_schema(DS_A, {"Name": {"id": "title", "name": "Name", "type": "title"}})
    first = make_runner(conn, fake, clock, settings_for(LOANS))
    first.start()
    assert first.tick() == "full"
    with write.transaction(conn):
        write.record_process_stop(conn, db.stamp(clock.now))

    clock.advance(3600)  # four times the full pass's period, the host asleep
    again = make_runner(conn, fake, clock, settings_for(LOANS))
    again.start()
    assert again.tick() == "incremental"
    assert _problems(conn, clock) == []

    clock.advance(15)
    fake.fail(DS_A + r"/query$", 503, times=50)
    assert again.tick() == "full"
    assert _problems(conn, clock) == [
        f"loans: no full pass has passed since {db.stamp(T0)}, one is due every 15 minutes: "
        + state(conn, "loans")["full_error"]
    ]


def test_a_restart_after_a_crash_names_the_full_pass_overdue_at_once(conn, fake) -> None:
    """A process that ended without being asked to may keep ending before its full pass:
    the next is given no time to get to it."""
    clock = FakeClock(T0)
    fake.set_schema(DS_A, {"Name": {"id": "title", "name": "Name", "type": "title"}})
    first = make_runner(conn, fake, clock, settings_for(LOANS))
    first.start()
    assert first.tick() == "full"

    clock.advance(3600)
    again = make_runner(conn, fake, clock, settings_for(LOANS))
    again.start()
    assert again.tick() == "incremental"
    assert _problems(conn, clock) == [
        f"loans: no full pass has passed since {db.stamp(T0)}, one is due every 15 minutes"]


def test_a_fresh_install_is_fresh_once_its_first_full_pass_passed(conn, fake) -> None:
    """The first tick of an empty database is a full pass: it read the whole collection,
    so the data is as fresh as an incremental pass would make it, before any has run."""
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock, settings_for(LOANS))
    r.start()
    assert r.tick() == "full"
    clock.advance(60)

    path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    settings = settings_for(LOANS)
    settings = replace(settings, host=replace(settings.host, db_path=path))
    catalog = Catalog(settings, now=lambda: clock.now)
    try:
        fresh = catalog.answer().freshness(["loans"])
    finally:
        catalog.close()
    assert fresh.stale is False, fresh
    assert fresh.age_minutes == 1
    assert fresh.warning is None
