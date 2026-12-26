"""The check of a collection at the time of a question: `[sync] quiet_interval_s`.

With the key the passes come rarely, and a question over data older than
`incremental_interval_s` asks the daemon, on its socket, to read the edits of the
collections it is of. Here is the daemon's half: the operation `check`, the runner that
carries it out in its own thread, and the pauses it wakes.

What waits or wakes runs in real threads, on intervals of a fraction of a second; what
comes when is told on a fake clock. Every id, name and value is invented.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from daemon import (
    DS_MAIN,
    DS_OTHER,
    DS_PEOPLE,
    P1,
    PROFILES,
    T11,
    TOKEN,
    ask,
    main_page,
    text,
)
from db_fixtures import host_settings
from fake_notion import FakeNotion
from support import NOTION_VERSION, FakeClock
from test_sync_runner import process_env, trove_sync

from trove import body_search, db, sources
from trove.notion import NotionClient, RateLimited, token_refused
from trove.profiles import ProfileStore
from trove.settings import BodySettings, Source, SyncSettings, WriteSettings
from trove.sync import accounts, passes, write
from trove.sync.asks import Asks
from trove.sync.runner import Kind, Runner
from trove.sync.write_socket import WriteServer
from trove.sync.writes import WriteService

MAIN = Source(name="example_db", data_source_id=DS_MAIN, relations={"eown": "example_people"})
PEOPLE = Source(name="example_people", data_source_id=DS_PEOPLE, relations={"xbck": "example_db"})
OTHER = Source(name="other_db", data_source_id=DS_OTHER)
DS_NEW = "00000000-0000-4000-8000-0000000000e9"
NAMES = ["example_db", "example_people", "other_db"]
# The age past which data are checked, in the tests with real threads.
INTERVAL = 0.3
QUIET = 900.0
T0 = datetime(2026, 10, 17, 7, 0, tzinfo=UTC)
# How long anything that comes at once may take on a loaded machine.
SOON = 20.0


def until(said: Callable[[], object], within: float = SOON) -> None:
    """Wait for `said` to hold."""
    end = time.monotonic() + within
    while not said():
        assert time.monotonic() < end, "it did not come"
        time.sleep(0.005)


def of(ds_id: str) -> str:
    return f"/v1/data_sources/{ds_id}/query"


class Sync:
    """`trove-sync` in this process: its runner in a thread of its own on the real clock,
    the socket beside it, one connection and one client for both."""

    def __init__(self, root: Path, fake: FakeNotion, *, quiet: float | None = QUIET,
                 interval: float = INTERVAL, bodies: BodySettings | None = None,
                 rps: float = 1000) -> None:
        self.fake = fake
        self.path = root / "w.sock"
        profiles = root / "profiles.toml"
        profiles.write_text(PROFILES)
        self.settings = host_settings(
            MAIN, PEOPLE, OTHER, path=root / "t.db", interval=interval,
            sync=SyncSettings(quiet_interval_s=quiet, exclude=(db.PAGES,)),
            write=WriteSettings(socket=self.path, profiles=profiles),
            bodies=bodies or BodySettings(),
        )
        self.conn = db.open_writer(root / "t.db")
        self.stop = threading.Event()
        self.client = NotionClient(TOKEN, version=NOTION_VERSION, base_url=fake.base_url,
                                   rps=rps, stop=self.stop)
        self.asks = Asks()
        self.runner = Runner(self.conn, self.client, self.settings, asks=self.asks)
        self.ticks: list[Kind] = []
        tick = self.runner.tick

        def told() -> Kind:
            self.ticks.append(tick())
            return self.ticks[-1]

        self.runner.tick = told  # type: ignore[method-assign]
        self.runner.start()
        store = ProfileStore(profiles, lambda: sources.names(self.conn, self.settings))
        self.service = WriteService(self.conn, self.client, self.settings, store,
                                    accounts=accounts.Accounts(None), asks=self.asks)
        self.server = WriteServer(self.path, self.service)
        self.server.start()
        self.thread = threading.Thread(target=self.runner.run, args=(self.stop,),
                                       name="the-sync", daemon=True)

    def run(self) -> Sync:
        """The loop begun and its first tick over."""
        self.thread.start()
        until(lambda: self.ticks)
        return self

    def grown_old(self) -> Sync:
        """The data older than the interval, and nothing asked of Notion meanwhile."""
        time.sleep(self.settings.host.incremental_interval_s + 0.1)
        self.mark = len(self.fake.requests)
        return self

    def check(self, *names: str, schema: bool = False) -> list[str]:
        answer = ask(self.path, {"op": "check", "collections": list(names),
                                 **({"schema": True} if schema else {})})
        assert answer["ok"] is True, answer
        return answer["checked"]

    def since(self) -> list[str]:
        """The paths asked of Notion since the data grew old."""
        return [path.split("?")[0] for _m, path, _b, _h in self.fake.requests[self.mark:]]

    def amount(self, pid: str = P1) -> Any:
        row = self.conn.execute("SELECT props_json FROM pages WHERE id = ?", (pid,)).fetchone()
        return json.loads(row[0])["eamt"]["number"]

    def end(self) -> None:
        self.stop.set()
        self.asks.close()

    def close(self) -> None:
        self.end()
        self.fake.clear_failures()
        if self.thread.is_alive():
            self.thread.join(SOON)
        self.server.close()
        self.conn.close()


@pytest.fixture
def started(short_dir: Path, fake: FakeNotion) -> Iterator[Callable[..., Sync]]:
    made: list[Sync] = []

    def start(**how: Any) -> Sync:
        made.append(Sync(short_dir, fake, **how))
        return made[-1]

    yield start
    for sync in made:
        sync.close()


def edit(fake: FakeNotion, amount: float) -> None:
    """A person sets the Amount of the first page, now."""
    fake.put_page(DS_MAIN, main_page(1, link=[T11], amount=amount, edited=db.stamp(db.now_utc())))


# -- without the key -------------------------------------------------------


def test_without_the_key_too_a_question_over_young_data_sends_nothing_and_does_not_wait(
    started
) -> None:
    sync = started(quiet=None, interval=600).run()
    mark = len(sync.fake.requests)

    began = time.monotonic()
    assert sync.check("example_db") == ["example_db"]

    assert time.monotonic() - began < 1.5
    assert sync.fake.requests[mark:] == []


# -- when the passes come ---------------------------------------------------


def cadence(conn, fake, *, quiet: float | None, rounds: int,
            during: Callable[[int, FakeClock], None] = lambda n, clock: None,
            asks: Asks | None = None, bodies: BodySettings | None = None,
            clock: FakeClock | None = None, exclude: tuple[str, ...] = (db.PAGES,),
            **sync: Any) -> list[tuple[float, Kind]]:
    """The ticks of `rounds` pauses, each by the second it began at and its kind; `during`
    is told of each pause before it is slept."""
    clock = clock or FakeClock(T0, stop_after=rounds)
    settings = host_settings(
        MAIN, PEOPLE, OTHER, interval=60,
        sync=SyncSettings(quiet_interval_s=quiet, exclude=exclude, **sync),
        bodies=bodies or BodySettings())
    client = NotionClient(TOKEN, version=NOTION_VERSION, base_url=fake.base_url,
                          sleep=lambda s: None, clock=clock.seconds, rps=1000)

    def sleep(seconds: float) -> None:
        during(len(clock.sleeps), clock)
        clock.sleep(seconds)

    runner = Runner(conn, client, settings, clock=clock, sleep=sleep, asks=asks)
    runner.start()
    ticks: list[tuple[float, Kind]] = []
    tick = runner.tick

    def told() -> Kind:
        at = (clock.now - T0).total_seconds()
        ticks.append((at, tick()))
        return ticks[-1][1]

    runner.tick = told  # type: ignore[method-assign]
    runner.run(clock.stop)
    return ticks


def test_with_nobody_asking_the_passes_come_once_a_quiet_interval(conn, fake) -> None:
    assert cadence(conn, fake, quiet=900, rounds=31, full_interval_s=3600) == [
        (0, "full"), (900, "incremental"), (1800, "incremental")]


def failing(fake: FakeNotion, **how: Any) -> Callable[[int, FakeClock], None]:
    """Notion failing one collection in the tick of 900 s alone."""
    def during(n: int, _clock: FakeClock) -> None:
        fake.clear_failures()
        if n == 14:
            fake.fail(of(DS_OTHER), times=1000, **how)
    return during


@pytest.mark.parametrize(("how", "again"), [
    ({"status": 503}, 960), ({"status": 429, "retry_after": "1"}, 1020)])
def test_a_tick_that_notion_did_not_serve_is_not_waited_out_quietly(
    conn, fake, how: dict[str, Any], again: int
) -> None:
    """The next comes as without the key, after the backoff too; then it is quiet again."""
    ticks = cadence(conn, fake, quiet=900, rounds=33, full_interval_s=3600,
                    during=failing(fake, **how))

    assert [at for at, _kind in ticks] == [0, 900, again, again + 900]


def test_a_sweep_that_failed_keeps_ticks_from_being_quiet_only_till_a_clean_one(
    conn, fake
) -> None:
    """The error of the sweep of the pages stands until the next one, up to a day: the tick
    after next goes by what its own passes met."""
    fake.fail("/v1/search", 503, times=1000)

    ticks = cadence(conn, fake, quiet=900, rounds=33, full_interval_s=3600, exclude=(),
                    during=lambda n, clock: fake.clear_failures())

    assert "HTTP 503" in conn.execute(
        "SELECT full_error FROM sync_state WHERE collection = ?", (db.PAGES,)).fetchone()[0]
    assert [at for at, _kind in ticks] == [0, 60, 960, 1860]


@pytest.mark.parametrize("status", [400, 403])
def test_a_collection_notion_refuses_keeps_no_tick_from_being_quiet(
    conn, fake, status: int
) -> None:
    ticks = cadence(conn, fake, quiet=900, rounds=31, full_interval_s=3600,
                    during=failing(fake, status=status))

    assert [at for at, _kind in ticks] == [0, 900, 1800]


def test_an_error_of_our_own_keeps_no_tick_from_being_quiet(conn, fake, monkeypatch) -> None:
    def broken(*_args: Any, **_named: Any) -> None:
        raise RuntimeError("not what we expect")

    monkeypatch.setattr(passes, "incremental_pass", broken)

    ticks = cadence(conn, fake, quiet=900, rounds=31, full_interval_s=3600)

    assert [at for at, _kind in ticks] == [0, 900, 1800]


def test_a_check_that_failed_keeps_no_tick_from_being_quiet(conn, fake) -> None:
    asks = Asks()

    def during(n: int, _clock: FakeClock) -> None:
        if n == 2:
            fake.fail(of(DS_OTHER), 503, times=1000)
            questioned(asks, "other_db")
        elif n == 4:
            fake.clear_failures()

    ticks = cadence(conn, fake, quiet=900, rounds=32, full_interval_s=3600, during=during,
                    asks=asks)

    assert conn.execute("SELECT COUNT(*) FROM sync_runs WHERE collection = 'other_db'"
                        " AND ok = 0").fetchone()[0] == 1
    assert [at for at, _kind in ticks] == [0, 900, 1800]


def test_without_the_key_the_passes_come_once_an_interval(conn, fake) -> None:
    assert cadence(conn, fake, quiet=None, rounds=3) == [
        (0, "full"), (60, "incremental"), (120, "incremental")]


def test_without_the_key_a_question_for_a_schema_moves_no_pass(conn, fake) -> None:
    asks = Asks()
    read: list[int] = []

    def during(n: int, _clock: FakeClock) -> None:
        read.append([path for _m, path, _b, _h in fake.requests].count(source_of(DS_MAIN)))
        if n == 1:
            questioned(asks, "example_db", schema=True)

    ticks = cadence(conn, fake, quiet=None, rounds=3, during=during, asks=asks)

    assert ticks == [(0, "full"), (60, "incremental"), (120, "incremental")]
    assert read == [read[0], read[0], read[0] + 1]


def test_a_full_pass_due_in_a_quiet_pause_does_not_wait_for_its_end(conn, fake) -> None:
    ticks = cadence(conn, fake, quiet=900, rounds=22, full_interval_s=1200)
    assert ticks == [(0, "full"), (900, "incremental"), (1200, "full")]


def test_a_changed_schema_is_read_whole_within_an_interval(conn, fake) -> None:
    def changed(n: int, clock: FakeClock) -> None:
        if n == 2:
            conn.execute("UPDATE data_sources SET schema_at = ? WHERE id = ?",
                         (db.stamp(clock.now), DS_MAIN))

    assert cadence(conn, fake, quiet=900, rounds=4, during=changed) == [
        (0, "full"), (180, "full")]


def test_a_new_collection_is_read_within_an_interval(conn, fake) -> None:
    def made(n: int, _clock: FakeClock) -> None:
        if n == 1:  # as a create_database through the daemon leaves it
            fake.add_source(DS_NEW, {"title": [], "properties": {}})
            write.ensure_source(conn, Source(name="new_db", data_source_id=DS_NEW), "New")

    assert cadence(conn, fake, quiet=900, rounds=4, during=made) == [
        (0, "full"), (120, "full")]


def test_after_a_429_the_rounds_are_as_far_apart_as_the_backoff_says(conn, fake) -> None:
    """The interval grown by a 429 comes back after 600 clean seconds, no tick needed."""
    fake.fail(of(DS_MAIN), 429, times=1, retry_after="1")
    slept: list[float] = []

    cadence(conn, fake, quiet=5000, rounds=8, full_interval_s=9000,
            during=lambda _n, clock: slept.append((clock.now - T0).total_seconds()))

    assert slept == [0, 120, 240, 360, 480, 600, 660, 720]


# -- the check --------------------------------------------------------------


def test_a_question_has_the_edit_read_by_one_request_and_no_tick(started) -> None:
    sync = started().run().grown_old()
    edit(sync.fake, 41)
    ticks = len(sync.ticks)

    assert sync.check("example_db") == ["example_db"]

    assert sync.amount() == 41
    assert sync.since() == [of(DS_MAIN)]
    assert len(sync.ticks) == ticks
    # The mark is in the database, where the server that asked reads it.
    age = db.now_utc() - datetime.fromisoformat(sync.conn.execute(
        "SELECT success_at FROM sync_state WHERE collection = 'example_db'").fetchone()[0])
    assert age.total_seconds() < SOON


def test_the_mark_of_a_check_that_found_nothing_is_in_the_database_at_its_answer(started) -> None:
    sync = started(interval=2).run().grown_old()
    before = db.stamp(db.now_utc())

    assert sync.check("example_db") == ["example_db"]

    assert sync.conn.execute("SELECT success_at FROM sync_state WHERE collection = 'example_db'"
                             ).fetchone()[0] >= before


def test_data_younger_than_the_interval_are_not_read_again(started) -> None:
    sync = started(interval=600).run()
    mark = len(sync.fake.requests)

    assert sync.check("example_db", "other_db") == ["example_db", "other_db"]

    assert sync.fake.requests[mark:] == []


def test_each_collection_of_a_question_is_checked(started) -> None:
    sync = started().run().grown_old()

    assert sync.check("example_db", "example_people") == ["example_db", "example_people"]

    assert sync.since() == [of(DS_MAIN), of(DS_PEOPLE)]


def test_questions_that_come_at_once_share_one_check(started) -> None:
    sync = started(interval=2).run().grown_old()
    release = threading.Event()
    sync.fake.hold(of(DS_MAIN), release)

    with ThreadPoolExecutor(10) as pool:
        asked = [pool.submit(sync.check, "example_db") for _ in range(10)]
        until(lambda: sync.since())
        time.sleep(0.2)
        release.set()
        assert [a.result() for a in asked] == [["example_db"]] * 10

    assert sync.since() == [of(DS_MAIN)]


def test_a_silent_notion_holds_a_question_two_seconds_and_the_next_not_at_all(started) -> None:
    sync = started().run().grown_old()
    release = threading.Event()
    sync.fake.hold(of(DS_MAIN), release)

    began = time.monotonic()
    assert sync.check("example_db") == []
    first = time.monotonic() - began
    began = time.monotonic()
    assert sync.check("other_db") == []
    second = time.monotonic() - began
    release.set()

    assert 1.9 < first < 2.5
    assert second < 1.0
    # Not forgotten: checked once Notion answers.
    until(lambda: of(DS_OTHER) in sync.since())


@pytest.mark.parametrize("name", ["no_such_db", db.PAGES])
def test_what_no_pass_of_edits_is_of_is_not_checked(started, name: str) -> None:
    sync = started().run().grown_old()

    began = time.monotonic()
    assert sync.check(name) == []

    assert time.monotonic() - began < 1.5
    assert sync.since() == []


def test_a_collection_never_read_whole_is_not_read_for_a_question(started) -> None:
    sync = started().run().grown_old()
    sync.conn.execute("UPDATE sync_state SET success_at = NULL, full_success_at = NULL "
                      "WHERE collection = 'other_db'")

    assert sync.check("other_db") == []

    assert sync.since() == []


def test_a_collection_confirmed_gone_is_not_asked_for(started) -> None:
    sync = started().run().grown_old()
    db.set_meta(sync.conn, db.GONE_KEY, json.dumps({DS_OTHER: db.utc_now()}), db.utc_now())
    sync.conn.execute(
        "UPDATE sync_state SET attempt_http = 404 WHERE collection = 'other_db'")

    assert sync.check("other_db", "example_db") == ["example_db"]

    assert sync.since() == [of(DS_MAIN)]


def test_a_check_that_failed_is_not_tried_again_within_the_interval(started) -> None:
    sync = started(interval=2).run().grown_old()
    sync.fake.fail(of(DS_MAIN), 400, times=1, code="validation_error")

    assert sync.check("example_db") == []
    assert sync.check("example_db") == []
    assert sync.since() == [of(DS_MAIN)]

    sync.grown_old()
    assert sync.check("example_db") == ["example_db"]


def test_a_429_ends_the_checks_for_as_long_as_the_backoff_says(started) -> None:
    sync = started().run().grown_old()
    sync.fake.fail(of(DS_MAIN), 429, times=1, retry_after="1")

    assert sync.check("example_db", "other_db") == []
    assert sync.runner.backoff.interval() == SyncSettings().backoff_floor_s
    began = time.monotonic()
    assert sync.check("example_people") == []

    assert time.monotonic() - began < 1.5
    assert sync.since() == [of(DS_MAIN)]


def test_the_passes_and_the_checks_are_made_by_one_thread(started, monkeypatch) -> None:
    threads: set[str] = set()
    for kind in ("incremental_pass", "full_pass"):
        real = getattr(passes, kind)

        def told(*args: Any, _real: Callable[..., Any] = real, **named: Any) -> Any:
            threads.add(threading.current_thread().name)
            return _real(*args, **named)

        monkeypatch.setattr(passes, kind, told)
    sync = started().run().grown_old()

    assert sync.check("example_db") == ["example_db"]

    assert threads == {"the-sync"}


# -- a 429 in a check: nothing is sent while Notion asks to wait ----------------


def questioned(asks: Asks, name: str, *, schema: bool = False) -> None:
    """A question over `name` from now on, asked in a thread of its own."""
    threading.Thread(target=asks.check, args=([name],), kwargs={"schema": schema},
                     daemon=True).start()
    until(lambda: asks.waiting)


@pytest.fixture
def timed() -> Iterator[tuple[FakeNotion, FakeClock]]:
    """A Notion that says when, on the clock beside it, each request came."""
    clock = FakeClock(T0)
    with FakeNotion(clock=clock.seconds) as fake:
        for ds_id in (DS_MAIN, DS_PEOPLE, DS_OTHER):
            fake.add_source(ds_id, {"title": [], "properties": {}})
        yield fake, clock


def came(fake: FakeNotion, mark: int, kind: str) -> list[tuple[float, str]]:
    return [(at - T0.timestamp(), path.split("?")[0]) for (_m, path, _b, _h), at
            in list(zip(fake.requests, fake.request_times, strict=True))[mark:]
            if path.split("?")[0].endswith(kind)]


def test_in_a_pause_the_next_tick_waits_as_long_as_a_check_was_told_to(conn, timed) -> None:
    fake, clock = timed
    clock.stop_after = 3
    asks = Asks()

    def asked(n: int, _clock: FakeClock) -> None:
        if n == 0:
            fake.fail(of(DS_MAIN), 429, times=1, retry_after="100")
            questioned(asks, "example_db")

    ticks = cadence(conn, fake, quiet=60, rounds=3, during=asked, asks=asks, clock=clock,
                    full_interval_s=3600)

    assert ticks[:2] == [(0, "full"), (160, "incremental")]


def test_a_question_does_not_cut_short_a_wait_longer_than_the_backoff(
    conn, timed, monkeypatch
) -> None:
    """Notion asks to wait 300 s, the backoff is over in 120: at 150 nothing is sent."""
    fake, clock = timed
    clock.stop_after = 3
    asks = Asks()
    said: list[list[str]] = []
    sleep = clock.sleep

    def woken(seconds: float) -> None:
        """The wait of 300 s is cut at 150 by a question, as `Asks.wait` is."""
        if len(clock.sleeps) != 1:
            return sleep(seconds)
        assert seconds == 300
        sleep(150)
        threading.Thread(target=lambda: said.append(asks.check(["other_db"])),
                         daemon=True).start()
        until(lambda: asks.waiting)

    monkeypatch.setattr(clock, "sleep", woken)

    def asked(n: int, _clock: FakeClock) -> None:
        if n == 0:
            fake.fail(of(DS_MAIN), 429, times=1, retry_after="300")
            questioned(asks, "example_db")

    cadence(conn, fake, quiet=600, rounds=3, during=asked, asks=asks, clock=clock,
            full_interval_s=3600)

    until(lambda: said)
    assert said == [[]]
    # The check that met the 429 came at 60: nothing more before 360.
    assert [at for at, _path in came(fake, 0, "/query") if 0 < at < 360] == [60]


@pytest.mark.parametrize("schema", [False, True], ids=["edits", "schema"])
def test_the_wait_a_write_was_told_to_holds_a_question_of_a_later_round_too(
    started, schema: bool
) -> None:
    """The round it came in is over, and with it no pass and no body had met it."""
    sync = started().run()
    sync.fake.fail(f"/v1/pages/{P1}", 429, times=1, retry_after="3")
    with sync.client.raising_429(), pytest.raises(RateLimited):
        sync.client.get_page(P1)
    told = time.monotonic()
    sync.grown_old()
    time.sleep(2 * INTERVAL)

    assert sync.check("example_db", schema=schema) == []
    assert sync.since() == []
    assert time.monotonic() - told < 3, "the machine was too slow to tell"

    time.sleep(max(0.0, told + 3.1 - time.monotonic()))
    assert sync.check("example_db", schema=schema) == ["example_db"]


def test_in_a_tick_the_next_collection_waits_as_long(conn, timed) -> None:
    fake, clock = timed
    clock.stop_after = 4
    asks = Asks()
    mark: list[int] = []

    def asked(n: int, _clock: FakeClock) -> None:
        if n == 1:  # the tick of 120: the question comes in the pass of its first
            mark.append(len(fake.requests))
            fake.fail(of(DS_OTHER), 429, times=1, retry_after="100")
            fake.fail(of(DS_MAIN), 503, times=1,
                      then=lambda: questioned(asks, "other_db"))

    cadence(conn, fake, quiet=120, rounds=4, during=asked, asks=asks, clock=clock,
            full_interval_s=3600)

    assert came(fake, mark[0], "/query")[:5] == [
        (120, of(DS_MAIN)), (120, of(DS_MAIN)), (120, of(DS_OTHER)),
        (220, of(DS_PEOPLE)), (220, of(DS_OTHER))]


def test_the_bodies_wait_as_long(conn, timed) -> None:
    fake, clock = timed
    fake.put_page(DS_MAIN, {**main_page(1), "properties": {}})
    paths = _long_body(fake, 3)
    clock.stop_after = 6
    asks = Asks()
    fake.fail(of(DS_OTHER), 429, times=1, retry_after="100", after=1)

    def asked_later() -> None:
        clock.advance(61)
        questioned(asks, "other_db")

    fake.fail(paths[0] + "$", 503, times=1, then=asked_later)

    cadence(conn, fake, quiet=9000, rounds=6, asks=asks, clock=clock,
            bodies=BodySettings(enabled=True, rpm=60), full_interval_s=9000)

    at = {path: when for when, path in came(fake, 0, "/children")}
    ((limited, _path),) = came(fake, 0, f"{DS_OTHER}/query")[1:]
    assert at[paths[0]] == limited
    assert at[paths[1]] >= limited + 100


# -- beside the other work ----------------------------------------------------


def test_a_question_in_a_full_tick_is_answered_between_two_collections(started) -> None:
    """The one asked for has its turn once the full pass under way is over, before the
    full pass of the next begins."""
    sync = started()
    now = db.stamp(db.now_utc())
    for source in (MAIN, PEOPLE, OTHER):
        passes.full_pass(sync.conn, sync.client, sync.settings, source, now)
    sync.conn.execute("UPDATE data_sources SET schema_at = ?", (db.stamp(db.now_utc()),))
    sync.grown_old()
    release = threading.Event()
    sync.fake.hold(of(DS_MAIN), release)
    sync.thread.start()
    until(lambda: of(DS_MAIN) in sync.since())

    with ThreadPoolExecutor(1) as pool:
        asked = pool.submit(sync.check, "other_db")
        until(lambda: sync.asks.waiting)
        release.set()
        assert asked.result() == ["other_db"]

    until(lambda: sync.ticks)
    queries = [p for p in sync.since() if p.endswith("/query")]
    assert queries[:3] == [of(DS_MAIN), of(DS_OTHER), of(DS_PEOPLE)]


def _long_body(fake: FakeNotion, levels: int) -> list[str]:
    """A body of the first page read by `levels` requests, one under another; their paths."""
    parents = [P1, *(f"00000000-0000-4000-8000-0000000b{n:04d}" for n in range(1, levels))]
    for n, parent in enumerate(parents):
        below = parents[n + 1] if n + 1 < levels else None
        fake.put_children(parent, [{
            "object": "block", "id": below or f"00000000-0000-4000-8000-0000000c{n:04d}",
            "type": "paragraph", "has_children": below is not None, "in_trash": False,
            "paragraph": {"rich_text": text(f"level {n}"), "color": "default"},
        }])
    return [f"/v1/blocks/{parent}/children" for parent in parents]


def test_a_question_does_not_wait_for_the_end_of_a_body(started, fake) -> None:
    levels = 6
    paths = _long_body(fake, levels)
    sync = started(bodies=BodySettings(enabled=True, rpm=60_000), interval=1)
    release = threading.Event()
    sync.fake.hold(paths[2], release)
    sync.thread.start()
    until(lambda: any(path.startswith(paths[2]) for _m, path, _b, _h in sync.fake.requests))
    sync.grown_old()

    with ThreadPoolExecutor(1) as pool:
        asked = pool.submit(sync.check, "example_db")
        until(lambda: sync.asks.waiting)
        release.set()
        assert asked.result() == ["example_db"]

    until(lambda: sync.conn.execute("SELECT 1 FROM bodies WHERE page_id = ?", (P1,)).fetchone())
    assert sync.since()[0] == of(DS_MAIN)
    asked_for = [path.split("?")[0] for _m, path, _b, _h in sync.fake.requests]
    assert [asked_for.count(path) for path in paths] == [1] * levels  # none read twice
    kept = sync.conn.execute("SELECT markdown FROM bodies WHERE page_id = ?", (P1,)).fetchone()[0]
    assert f"level {levels - 1}" in kept


def test_the_requests_of_a_check_are_none_of_the_bodies(started, fake) -> None:
    """What the bodies may send, and what their row counts, is as without the question."""
    paths = _long_body(fake, 6)
    sync = started(bodies=BodySettings(enabled=True, rpm=60_000), interval=1)
    release = threading.Event()
    sync.fake.hold(paths[2], release)
    sync.thread.start()
    until(lambda: any(path.startswith(paths[2]) for _m, path, _b, _h in sync.fake.requests))
    sync.grown_old()

    with ThreadPoolExecutor(1) as pool:
        asked = pool.submit(sync.check, "example_db", "example_people")
        until(lambda: sync.asks.waiting)
        release.set()
        assert asked.result() == ["example_db", "example_people"]

    def sent() -> int:
        return len([path for _m, path, _b, _h in sync.fake.requests
                    if path.startswith(("/v1/blocks/", "/v1/pages/"))])

    def counted() -> int:
        return sync.conn.execute("SELECT COALESCE(sum(requests), 0) FROM sync_runs "
                                 "WHERE kind = 'bodies'").fetchone()[0]

    until(lambda: sent() >= len(paths) and counted() == sent())


def test_a_question_waits_for_one_batch_of_the_index_at_most(started, monkeypatch) -> None:
    sync = started(bodies=BodySettings(enabled=True, rpm=60_000), interval=1)
    batches: list[bool] = []  # whether a question waited as each began
    monkeypatch.setattr(body_search, "building", lambda _conn: len(batches) < 200)

    def batch(*_args: Any) -> None:
        batches.append(sync.asks.waiting)
        time.sleep(0.02)

    monkeypatch.setattr(body_search, "build", batch)
    sync.thread.start()
    until(lambda: batches)
    sync.grown_old()

    assert sync.check("example_db") == ["example_db"]

    assert sum(batches) <= 1  # one it came just before


def test_a_question_that_waits_holds_back_neither_a_write_nor_the_index(started) -> None:
    sync = started().run().grown_old()
    release = threading.Event()
    sync.fake.hold(of(DS_MAIN), release)

    with ThreadPoolExecutor(1) as pool:
        asked = pool.submit(sync.check, "example_db")
        until(lambda: sync.since())
        assert sync.client.calls_under_way() == 0
        answer = ask(sync.path, {"op": "trash_page", "profile": "wide", "caller": "t",
                                 "page_id": P1, "dry_run": True})
        assert not asked.done()
        assert answer["ok"] is True, answer
        release.set()
        asked.result()


def test_a_check_leaves_no_row_among_the_writes(started) -> None:
    sync = started().run().grown_old()

    sync.check("example_db")

    assert sync.conn.execute("SELECT count(*) FROM writes").fetchone()[0] == 0


# -- the end -----------------------------------------------------------------


def test_a_stop_ends_a_quiet_pause_at_once(started) -> None:
    sync = started(interval=600).run()

    began = time.monotonic()
    sync.end()
    sync.thread.join(SOON)

    assert not sync.thread.is_alive()
    assert time.monotonic() - began < 2
    assert sync.conn.execute("SELECT value FROM sync_meta WHERE key = 'process_stopped_at'"
                             ).fetchone()[0]


def test_a_stop_does_not_wait_for_a_question(started) -> None:
    sync = started()  # its loop not begun: nobody takes the question
    with ThreadPoolExecutor(1) as pool:
        asked = pool.submit(sync.check, "example_db")
        until(lambda: sync.asks.waiting)
        began = time.monotonic()
        sync.end()
        assert asked.result() == []

    assert time.monotonic() - began < 1
    assert sync.check("example_db") == []


# -- what is asked -------------------------------------------------------------


@pytest.mark.parametrize("collections", [None, "example_db", [], [1], [*NAMES, "one_more"]])
def test_a_check_of_no_list_of_names_is_refused(started, collections: object) -> None:
    sync = started()

    answer = ask(sync.path, {"op": "check", "collections": collections})

    assert (answer["ok"], answer["code"]) == (False, "invalid_value")


def test_a_check_takes_no_other_key(started) -> None:
    sync = started()

    answer = ask(sync.path, {"op": "check", "collections": ["example_db"], "wait": True})

    assert (answer["ok"], answer["code"]) == (False, "invalid_value")
    assert "wait" in answer["error"]


# -- a question over a field the copy does not know -------------------------


def source_of(ds_id: str) -> str:
    return f"/v1/data_sources/{ds_id}"


def add_field(fake: FakeNotion, name: str, kind: str = "number") -> None:
    """A person gives the first database a number, or a field of another `kind`."""
    fake.source(DS_MAIN)["properties"][name] = {
        "id": "enew", "name": name, "type": kind,
        kind: {"format": "number"} if kind == "number" else {}}


def knows(sync: Sync, name: str) -> bool:
    return name in json.loads(sync.conn.execute(
        "SELECT schema_json FROM data_sources WHERE id = ?", (DS_MAIN,)).fetchone()[0])[
            "properties"]


def test_the_schema_is_read_for_a_question_that_asks_for_it_then_the_edits(started) -> None:
    sync = started(interval=2).run().grown_old()
    add_field(sync.fake, "Term")
    edit(sync.fake, 41)

    assert sync.check("example_db", schema=True) == ["example_db"]

    assert knows(sync, "Term")
    assert sync.amount() == 41
    assert sync.since()[:2] == [source_of(DS_MAIN), of(DS_MAIN)]


@pytest.mark.parametrize("quiet", [QUIET, None], ids=["quiet", "no key"])
def test_the_schema_is_read_however_young_the_data_and_once_an_interval(
    started, quiet: float | None
) -> None:
    sync = started(quiet=quiet, interval=600).run()
    mark = len(sync.fake.requests)

    for _ in range(3):
        assert sync.check("example_db", schema=True) == ["example_db"]

    assert [path for _m, path, _b, _h in sync.fake.requests[mark:]] == [source_of(DS_MAIN)]


def test_a_schema_read_again_and_the_same_writes_nothing(conn, fake) -> None:
    """Or a misspelt name asked for all day would grow the log of the database."""
    client = NotionClient(TOKEN, version=NOTION_VERSION, base_url=fake.base_url, rps=1000)
    passes.refresh_schema(conn, client, MAIN, db.stamp(T0))
    changes = conn.total_changes

    assert passes.refresh_schema(conn, client, MAIN, db.stamp(T0 + timedelta(hours=1))) is False

    assert conn.total_changes == changes


@pytest.mark.parametrize("key", [True, False], ids=["quiet", "no key"])
def test_the_process_reads_the_schema_for_a_question_with_the_key_or_without(
    short_dir: Path, fake: FakeNotion, key: bool
) -> None:
    """`trove-sync` as it is started."""
    profiles, path = short_dir / "profiles.toml", short_dir / "w.sock"
    profiles.write_text(PROFILES)
    env = process_env(short_dir, fake.base_url, ("[sync]\nquiet_interval_s = 60\n" * key) + "".join(
        f'[[sources]]\nname = "{s.name}"\ndata_source_id = "{s.data_source_id}"\n'
        for s in (MAIN, PEOPLE, OTHER))
        + f'[write]\nsocket = "{path}"\nprofiles = "{profiles}"\n')
    sync = subprocess.Popen([trove_sync()], env=env, stderr=subprocess.DEVNULL)
    try:
        until(path.exists)
        request = {"op": "check", "collections": ["example_db"], "schema": True}
        # The first pass may outlast the wait of a question.
        until(lambda: ask(path, request)["checked"] == ["example_db"])
    finally:
        sync.terminate()
        assert sync.wait(SOON) == 0


def test_a_question_for_the_schema_does_not_join_a_check_under_way(started) -> None:
    sync = started(interval=2).run().grown_old()
    release = threading.Event()
    sync.fake.hold(of(DS_MAIN), release)

    with ThreadPoolExecutor(2) as pool:
        plain = pool.submit(sync.check, "example_db")
        until(lambda: sync.since())
        whole = pool.submit(sync.check, "example_db", schema=True)
        time.sleep(0.2)
        release.set()
        assert (plain.result(), whole.result()) == (["example_db"], ["example_db"])

    assert sync.since()[:2] == [of(DS_MAIN), source_of(DS_MAIN)]


@pytest.mark.parametrize("how", ["500", "401", "404", "in the trash", "429", "an odd answer"])
def test_a_schema_that_cannot_be_read_ends_neither_the_question_nor_the_sync(
    started, how: str, caplog: pytest.LogCaptureFixture
) -> None:
    sync = started(interval=600).run()
    path = rf"{source_of(DS_MAIN)}$"
    if how == "in the trash":
        sync.fake.source(DS_MAIN)["in_trash"] = True
    elif how == "an odd answer":
        sync.fake.fail(path, 200, times=1, raw=b'{"title": 7}')
    else:
        sync.fake.fail(path, int(how), times=10)
    mark = len(sync.fake.requests)

    assert sync.check("example_db", schema=True) == []
    until(lambda: not sync.asks.waiting)  # the tries of a 5xx outlast the question
    (line,) = [r.getMessage() for r in caplog.records
               if "schema not read for a question" in r.getMessage()]
    assert (token_refused(None) in line) is (how == "401"), line
    asked = len(sync.fake.requests)
    assert asked > mark
    # Nor is it asked for again at once.
    assert sync.check("example_db", schema=True) == []

    assert len(sync.fake.requests) == asked
    assert sync.thread.is_alive()
    if how != "429":
        assert sync.check("other_db", schema=True) == ["other_db"]


@pytest.mark.parametrize("name", ["no_such_db", db.PAGES])
def test_what_has_no_schema_of_its_own_is_not_asked_for(started, name: str) -> None:
    sync = started().run().grown_old()

    assert sync.check(name, schema=True) == []

    assert sync.since() == []


@pytest.mark.parametrize("schema", [1, "true", None])
def test_a_question_whose_schema_is_neither_true_nor_false_is_refused(
    started, schema: object
) -> None:
    sync = started()

    answer = ask(sync.path, {"op": "check", "collections": ["example_db"], "schema": schema})

    assert (answer["ok"], answer["code"]) == (False, "invalid_value")
    assert "schema" in answer["error"]
