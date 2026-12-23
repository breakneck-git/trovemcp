"""Pages missing from a listing that the sync could not confirm as deleted.

A full pass asks about `gone_check_max` of them by id, and Notion may refuse to give
one: they stay in the database and are answered as live. The collection's `degraded`
says how many, by the last full pass that passed. Every id and value is invented.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fake_notion import FakeNotion
from support import FakeClock
from test_sync_runner import DS_A, DS_B, T0, loan, make_runner, page_id, settings_for

from trove import db
from trove.catalog import Catalog
from trove.config import Scenarios
from trove.server import Tools
from trove.settings import Settings
from trove.sync import write
from trove.sync.export import Exporter
from trove.sync.runner import Runner

FULL_S = 900
LOANS = 40
LEFT = 10  # of them stay in Notion: 30 are deleted, 25 of those asked about a pass


@pytest.fixture
def fake() -> Iterator[FakeNotion]:
    with FakeNotion() as notion:
        title = {"Name": {"id": "title", "name": "Name", "type": "title", "title": {}}}
        notion.add_source(DS_A, {"title": [], "properties": title})
        notion.add_source(DS_B, {"title": [], "properties": title})
        for n in range(1, LOANS + 1):
            notion.put_page(DS_A, loan(n))
        yield notion


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(T0)


@pytest.fixture
def settings(conn: sqlite3.Connection) -> Settings:
    plain = settings_for()
    path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    return dataclasses.replace(plain, host=dataclasses.replace(plain.host, db_path=path))


@pytest.fixture
def runner(
    conn: sqlite3.Connection, fake: FakeNotion, clock: FakeClock, settings: Settings
) -> Runner:
    made = make_runner(conn, fake, clock, settings)
    made.start()
    assert made.tick() == "full"
    return made


@pytest.fixture
def tools(runner: Runner, settings: Settings, clock: FakeClock) -> Iterator[Tools]:
    catalog = Catalog(settings, now=lambda: clock.now)
    yield Tools(catalog, Scenarios())
    catalog.close()


def full_tick(runner: Runner, clock: FakeClock) -> str:
    """The next full tick; its stamp."""
    clock.advance(FULL_S)
    assert runner.tick() == "full"
    return db.stamp(clock.now)


def delete(fake: FakeNotion) -> None:
    for n in range(LEFT + 1, LOANS + 1):
        fake.trash(page_id(n))


def line(count: int, at: str) -> str:
    return (f"pages missing from Notion's listing at {at} could not be confirmed as deleted "
            f"and are answered as live: up to {count}")


def test_pages_past_the_check_are_named_until_a_pass_has_checked_them(
    fake: FakeNotion, clock: FakeClock, runner: Runner, tools: Tools
) -> None:
    assert tools.query("loans")["degraded"] == []
    delete(fake)
    at = full_tick(runner, clock)

    answer = tools.query("loans")
    assert answer["count"] == LEFT + 5
    assert answer["degraded"] == [line(5, at)]
    # The data is not behind: what is not known is only whether those pages went.
    assert (answer["freshness"]["warning"], answer["freshness"]["stale"]) == (None, False)
    assert f"loans: {line(5, at)}" in tools.status()["problems"]
    assert tools.query("notices")["degraded"] == []

    full_tick(runner, clock)
    assert tools.query("loans")["degraded"] == []
    assert tools.query("loans")["count"] == LEFT


def test_a_page_notion_refuses_is_named_for_as_long_as_it_does_and_no_longer(
    conn: sqlite3.Connection, fake: FakeNotion, clock: FakeClock, runner: Runner, tools: Tools
) -> None:
    """The row does not change when the refusal ends with the page live: the line goes
    all the same, though the collection is not loaded anew."""

    def rev() -> int:
        row = conn.execute(
            "SELECT data_rev FROM sync_state WHERE collection = 'loans'").fetchone()
        return int(row[0])

    fake.hide(page_id(1))
    fake.fail(rf"/pages/{page_id(1)}$", 403, times=10_000)
    for _ in range(2):
        at = full_tick(runner, clock)
        assert tools.query("loans")["degraded"] == [line(1, at)]
    before = rev()

    fake.clear_failures()
    full_tick(runner, clock)

    assert tools.query("loans")["degraded"] == []
    assert rev() == before


def test_a_full_pass_that_fails_leaves_the_count_of_the_last_that_passed(
    fake: FakeNotion, clock: FakeClock, runner: Runner, tools: Tools
) -> None:
    delete(fake)
    at = full_tick(runner, clock)
    fake.fail(rf"/data_sources/{DS_A}/query", 503, times=10_000)
    full_tick(runner, clock)

    assert tools.query("loans")["degraded"] == [line(5, at)]


def test_the_count_outlives_the_days_the_journal_of_passes_is_kept(
    conn: sqlite3.Connection, fake: FakeNotion, clock: FakeClock, runner: Runner, tools: Tools
) -> None:
    """The last full pass that passed stays in the journal, of each collection; the rest go."""
    first = db.stamp(clock.now)  # the pages outside databases: swept once a day
    delete(fake)
    at = full_tick(runner, clock)

    write.prune_runs(conn, db.stamp(clock.now + timedelta(days=1)))

    assert tools.query("loans")["degraded"] == [line(5, at)]
    left = conn.execute("SELECT kind, collection, started_at FROM sync_runs").fetchall()
    assert sorted(map(tuple, left)) == [
        ("full", "loans", at), ("full", "notices", at), ("full", "pages", first)]


def test_the_export_says_it_too(
    conn: sqlite3.Connection, fake: FakeNotion, clock: FakeClock, runner: Runner,
    settings: Settings, tmp_path: Path,
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    delete(fake)
    at = full_tick(runner, clock)
    host = dataclasses.replace(settings.host, export_dir=out)
    exporter = Exporter(conn, dataclasses.replace(settings, host=host), clock=lambda: clock.now)

    assert exporter.export() is True

    assert json.loads((out / "loans.json").read_text("utf-8"))["degraded"] == [line(5, at)]


def test_the_pages_outside_databases_say_it_by_their_daily_sweep(
    fake: FakeNotion, clock: FakeClock, runner: Runner, tools: Tools
) -> None:
    loose = {**loan(90), "properties": {}}
    fake.put_loose_page(loose)
    clock.advance(86_400)
    runner.tick()
    assert tools.query("pages")["count"] == 1
    fake.hide(loose["id"])
    fake.fail(rf"/pages/{loose['id']}$", 403, times=10_000)
    clock.advance(86_400)
    runner.tick()

    assert tools.query("pages")["degraded"] == [line(1, db.stamp(clock.now))]
