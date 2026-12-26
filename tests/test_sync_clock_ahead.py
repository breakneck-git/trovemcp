"""A host whose clock is ahead of Notion's.

A pass asks for the pages edited since the last one, by a time of the host's clock, and
Notion dates an edit by its own. Where the host is ahead by more than the overlap, the
bound is taken back by as much as the answers of Notion say (their Date), so an edit is
read within a tick or two all the same.

Notion is the fake on 127.0.0.1 and the database a fresh file per test. Every id and
value is invented.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fake_notion import FakeNotion
from support import FakeClock
from test_sync_bodies import DS_A, LOANS
from test_sync_moved import (  # noqa: F401 - fixtures
    WORKSPACE,
    clock_of_all,
    in_source,
    put,
    started,
    ticks,
    two_databases,
)

from trove import db
from trove.catalog import Answer, Catalog
from trove.settings import SyncSettings
from trove.sync import write
from trove.sync.runner import Runner

OVERLAP_S = SyncSettings().overlap_s

WHERE = pytest.mark.parametrize("parent", [in_source(DS_A), WORKSPACE], ids=["row", "page"])


def ahead(fake: FakeNotion, clock: FakeClock, seconds: float) -> None:
    """From now on the host's clock is ahead of Notion's by so much."""
    fake.date = lambda: clock.now - timedelta(seconds=seconds)


def fee(conn: sqlite3.Connection, pid: str) -> int:
    row = conn.execute("SELECT props_json FROM pages WHERE id = ?", (pid,)).fetchone()
    return json.loads(row[0])["pts"]["number"]


def edit(fake: FakeNotion, pid: str) -> None:
    """Edit the page in Notion late in a minute of its clock: the edit is dated by the
    start of the minute, up to 59 s before."""
    page = fake.page(pid)
    page["properties"]["Fee"]["number"] = 70
    page["last_edited_time"] = db.stamp(fake._now().replace(second=0, microsecond=0))


def late_in_a_minute(fake: FakeNotion, runner: Runner, clock: FakeClock) -> None:
    while fake._now().second < 45:
        ticks(runner, clock, 15)


def asked_since(fake: FakeNotion) -> datetime:
    """The bound the last pass of the edits of a database asked Notion for."""
    return next(
        datetime.fromisoformat(body["filter"]["last_edited_time"]["on_or_after"])
        for _method, path, body, _ in reversed(fake.requests)
        if path.endswith(f"{DS_A}/query") and "last_edited_time" in (body.get("filter") or {}))


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "clock" in r.getMessage()]


@WHERE
@pytest.mark.parametrize("seconds", [0, 60, 90, 300, 7200])
def test_an_edit_is_read_within_two_ticks_though_the_clock_of_the_host_is_ahead(
    conn, fake, clock, parent: dict, seconds: int
) -> None:
    pid = put(fake, 1, parent)
    ahead(fake, clock, seconds)
    runner = started(conn, fake, clock)
    ticks(runner, clock, 60)
    late_in_a_minute(fake, runner, clock)
    edit(fake, pid)

    assert ticks(runner, clock, 30) == ["incremental"] * 2

    assert fee(conn, pid) == 70


def test_the_bound_is_taken_back_by_as_much_as_the_clock_is_ahead(conn, fake, clock) -> None:
    ahead(fake, clock, 300)
    runner = started(conn, fake, clock)
    ticks(runner, clock, 60)
    last = clock.now
    ticks(runner, clock, 15)

    assert asked_since(fake) == last - timedelta(seconds=OVERLAP_S + 300)


@pytest.mark.parametrize("said", ["10 s ahead", "30 s ahead", "an hour behind", "no Date",
                                  "no time", "no zone"])
def test_the_bound_stays_where_the_clock_is_right_or_nothing_is_said_of_it(
    conn, fake, clock, caplog, said: str
) -> None:
    fake.date = {
        "10 s ahead": lambda: clock.now - timedelta(seconds=10),
        "30 s ahead": lambda: clock.now - timedelta(seconds=30),
        "an hour behind": lambda: clock.now + timedelta(hours=1),
        "no Date": lambda: "",
        "no time": lambda: "soon",
        "no zone": lambda: "Sat, 17 Oct 2026 01:00:00 -0000",
    }[said]
    runner = started(conn, fake, clock)
    ticks(runner, clock, 60)
    last = clock.now
    ticks(runner, clock, 15)

    assert asked_since(fake) == last - timedelta(seconds=OVERLAP_S)
    assert warnings(caplog) == []


@WHERE
def test_an_edit_is_read_within_two_ticks_with_the_least_overlap_there_may_be(
    conn, fake, clock, parent: dict
) -> None:
    """A minute, which the date of an edit made at the end of one takes whole: nothing of
    it is left for the clock."""
    pid = put(fake, 1, parent)
    ahead(fake, clock, 29)
    runner = started(conn, fake, clock, overlap_s=60)
    ticks(runner, clock, 60)
    late_in_a_minute(fake, runner, clock)
    clock.advance(59 - fake._now().second)
    edit(fake, pid)

    assert ticks(runner, clock, 30) == ["incremental"] * 2

    assert fee(conn, pid) == 70


@pytest.mark.parametrize("overlap_s,seconds,back", [
    (60, -3600, 0), (60, -1, 0), (60, 0, 0), (60, 1, 1), (60, 29, 29),
    (75, 15, 0), (75, 16, 16),
    (120, 29, 0), (120, 30, 0), (120, 31, 31), (600, 31, 31),
])
def test_the_bound_is_taken_back_by_what_the_overlap_does_not_cover(
    conn, fake, clock, overlap_s: int, seconds: int, back: int
) -> None:
    """Never forward, where the clock of the host is behind."""
    ahead(fake, clock, seconds)
    runner = started(conn, fake, clock, overlap_s=overlap_s)
    ticks(runner, clock, 60)
    last = clock.now
    ticks(runner, clock, 15)

    assert asked_since(fake) == last - timedelta(seconds=overlap_s + back)


def test_the_log_says_once_that_the_clock_is_ahead_until_it_was_right_again(
    conn, fake, clock, caplog
) -> None:
    caplog.set_level(logging.WARNING)
    ahead(fake, clock, 300)
    runner = started(conn, fake, clock, LOANS)
    ticks(runner, clock, 120)
    assert len(warnings(caplog)) == 1 and "300 s" in warnings(caplog)[0]

    for seconds in (29, 31, 29, 31):  # about the tolerance: not said on every tick
        ahead(fake, clock, seconds)
        ticks(runner, clock, 15)
    assert len(warnings(caplog)) == 1

    ahead(fake, clock, 0)
    ticks(runner, clock, 15)
    ahead(fake, clock, 300)
    ticks(runner, clock, 60)
    assert len(warnings(caplog)) == 2


def test_one_answer_on_its_way_while_the_host_slept_is_no_clock_to_set(
    conn, fake, clock, caplog
) -> None:
    """The host sleeps for an hour between the answer of Notion and the look at the time it
    came: that answer alone says that the clock is ahead, and the one after it does not."""
    slept = [0]

    def date() -> datetime:
        slept[0] -= 1
        return clock.now - timedelta(hours=1 if slept[0] >= 0 else 0)

    fake.date = date
    runner = started(conn, fake, clock, LOANS)
    for _ in range(3):
        slept[0] = 1
        ticks(runner, clock, 60)
        assert slept[0] < -1  # others came after it
    assert warnings(caplog) == []

    slept[0] = 2
    ticks(runner, clock, 60)
    assert len(warnings(caplog)) == 1 and "3600 s" in warnings(caplog)[0]


def answer(conn: sqlite3.Connection, runner: Runner, clock: FakeClock,
           quiet_s: float | None = None) -> Answer:
    """What a server says of the database at this moment."""
    settings = runner._settings
    path = Path(conn.execute("PRAGMA database_list").fetchone()["file"])
    return Catalog(dataclasses.replace(
        settings, host=dataclasses.replace(settings.host, db_path=path),
        sync=dataclasses.replace(settings.sync, quiet_interval_s=quiet_s)), now=clock).answer()


def ahead_and_back(conn, fake, clock: FakeClock) -> Runner:
    """A sync whose clock went two hours ahead, a property came to a database of its
    meanwhile, and the clock was set right."""
    runner = started(conn, fake, clock)
    ticks(runner, clock, 60)
    clock.advance(7200)
    fake.source(DS_A)["properties"]["Colour"] = {
        "id": "colr", "name": "Colour", "type": "rich_text", "rich_text": {}}
    ticks(runner, clock, 1200)
    clock.advance(-7200)
    return runner


def test_full_passes_keep_their_schedule_once_a_clock_that_was_ahead_is_set_right(
    conn, fake, clock
) -> None:
    """Else each pass is a full one until the clock comes to where it had been."""
    put(fake, 1, in_source(DS_A))
    runner = ahead_and_back(conn, fake, clock)

    kinds = ticks(runner, clock, 1800)

    # One at once, for what went before says nothing of when; then one in 900 s.
    assert [n for n, kind in enumerate(kinds) if kind == "full"] == [0, 60]
    fresh = answer(conn, runner, clock).freshness(["loans"])
    assert (fresh.age_minutes, fresh.stale, fresh.warning) == (0, False, None)


def test_a_pass_of_a_clock_that_was_ahead_says_nothing_of_the_age(conn, fake, clock) -> None:
    """Until the next one, which is as soon as the sync runs: not known, and not below 0."""
    runner = ahead_and_back(conn, fake, clock)

    told = answer(conn, runner, clock, quiet_s=60)

    fresh = told.freshness(["loans"])
    assert (fresh.success_at, fresh.age_minutes, fresh.stale) == (None, None, True)
    assert fresh.warning is not None
    assert fresh.warning.startswith("no successful sync pass yet for loans: age unknown")
    assert told.to_check(["loans"]) == ["loans"]  # asked for before the answer


def test_a_clock_that_was_ahead_makes_no_full_pass_late(conn, fake, clock) -> None:
    """The last pass of the edits is later than the last full one by the time it was ahead."""
    runner = started(conn, fake, clock)
    ticks(runner, clock, 60)
    clock.advance(7200)
    write.record_success(conn, "loans", db.stamp(clock.now))
    clock.advance(-7200)

    assert answer(conn, runner, clock).freshness(["loans"]).warning is None


def test_a_schema_is_looked_at_beside_another_program_that_writes(conn) -> None:
    """The look at every tick takes no lock where there is nothing to put right."""
    write.store_schema(conn, LOANS, {"properties": {}}, db.stamp(datetime.fromisoformat(
        "2026-10-17T07:00:00.000Z")))
    path = conn.execute("PRAGMA database_list").fetchone()["file"]
    with closing(sqlite3.connect(path, isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        began = time.monotonic()
        write.schemas_not_ahead(conn, "2026-10-17T07:00:00.000Z")
        took = time.monotonic() - began
        other.execute("ROLLBACK")

    assert took < 1
