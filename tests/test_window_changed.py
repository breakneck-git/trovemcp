"""What an answer says a collection covers after its window is changed in trove.toml.

The config is read at the start, the database follows at the end of the next full
pass: until then the answer speaks of the database, `window` with the boundary of
the last pass that cut it. The sync is a Runner over the fake Notion, the answer
the block every tool carries. Every id and value is invented.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from fake_notion import FakeNotion
from support import FakeClock
from test_sync_runner import T0, make_runner
from test_sync_window import (
    DS,
    ENTRIES,
    SETTINGS,
    START,
    WINDOW_UTC,
    make_entry,
    page_id,
)

from trove import db
from trove.catalog import Catalog
from trove.describe import about
from trove.errors import CollectionUnavailable
from trove.settings import Settings, Source
from trove.sync.runner import Runner

DS_LOANS = "00000000-0000-4000-8000-0000000000e2"
REL = "rel"
LOANS = Source(name="loans", data_source_id=DS_LOANS, relations={REL: "checkins"})
WHOLE = replace(ENTRIES, window_field=None, window_days=None)
OLD, RECENT = page_id(1), page_id(2)
OUTSIDE = {"Checkins": {"count": 1, "ids": [OLD], "truncated": False}}

Block = Callable[[str], dict[str, Any]]


@dataclass
class Setup:
    """A database synced with the window of 7 days: OLD is out of it, RECENT in."""

    conn: sqlite3.Connection
    fake: FakeNotion
    clock: FakeClock
    path: Path

    def settings(self, checkins: Source) -> Settings:
        return replace(SETTINGS, host=replace(SETTINGS.host, db_path=self.path),
                       sources=(LOANS, checkins))

    def restarted(self, checkins: Source) -> tuple[Runner, Block]:
        """The sync and the server started anew with this [[sources]] entry."""
        settings = self.settings(checkins)
        self.clock.advance(60)
        runner = make_runner(self.conn, self.fake, self.clock, settings)
        runner.start()
        catalog = Catalog(settings, now=lambda: self.clock.now)

        def block(name: str) -> dict[str, Any]:
            answer = catalog.answer()
            return about(answer, name, answer.load(name).items)

        return runner, block

    def tick(self, runner: Runner) -> str | None:
        self.clock.advance(15)
        return runner.tick()

    def stored(self) -> set[str]:
        return {row[0] for row in self.conn.execute(
            "SELECT id FROM pages WHERE data_source_id = ?", (DS,))}

    def state(self) -> sqlite3.Row:
        return self.conn.execute(
            "SELECT * FROM sync_state WHERE collection = 'checkins'").fetchone()


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[Setup]:
    path = tmp_path / "t.db"
    conn = db.open_writer(path)
    title = {"id": "title", "name": "Name", "type": "title", "title": {}}
    with FakeNotion() as fake:
        fake.add_source(DS, {"title": [], "properties": {
            "Name": title, "Start": {"id": START, "name": "Start", "type": "date", "date": {}}}})
        fake.add_source(DS_LOANS, {"title": [], "properties": {
            "Name": title,
            "Checkins": {"id": REL, "name": "Checkins", "type": "relation",
                         "relation": {"data_source_id": DS}}}})
        fake.put_page(DS, make_entry(1, "2026-01-05"))
        fake.put_page(DS, make_entry(2, "2026-10-16"))
        loan = make_entry(101, None)
        del loan["properties"]["Start"]
        loan["properties"]["Checkins"] = {
            "id": REL, "type": "relation", "has_more": False,
            "relation": [{"id": OLD}, {"id": RECENT}]}
        fake.put_page(DS_LOANS, loan)
        made = Setup(conn, fake, FakeClock(T0), path)
        runner, _ = made.restarted(ENTRIES)
        assert runner.tick() == "full"
        assert made.stored() == {RECENT}
        yield made
    conn.close()


def assert_window(block: Block, start: str) -> None:
    checkins = block("checkins")
    assert checkins["coverage"] == "window"
    assert checkins["window_start"] == start


def test_a_window_taken_off_is_answered_until_a_full_pass_ends(setup: Setup) -> None:
    runner, block = setup.restarted(WHOLE)
    assert_window(block, WINDOW_UTC)

    assert setup.tick(runner) == "incremental"
    assert setup.stored() == {RECENT}
    assert_window(block, WINDOW_UTC)
    assert block("loans")["outside_window"] == OUTSIDE

    assert setup.tick(runner) == "full"
    assert setup.stored() == {OLD, RECENT}
    whole = block("checkins")
    assert whole["coverage"] == "full"
    assert "window_start" not in whole and "window_note" not in whole
    assert "outside_window" not in block("loans")
    assert setup.state()["window_start"] is None


def test_an_answer_begun_before_the_full_pass_ended_is_of_one_moment(setup: Setup) -> None:
    """The pages are read anew after the pass: the coverage is of those pages, not of
    the state selected before them."""
    runner, _ = setup.restarted(WHOLE)
    setup.tick(runner)
    answer = Catalog(setup.settings(WHOLE), now=lambda: setup.clock.now).answer()

    assert setup.tick(runner) == "full"

    block = about(answer, "checkins", [])
    assert block["coverage"] == "full" and "window_start" not in block


@pytest.mark.parametrize("why", ["rate limited", "past the ceiling of a query"])
def test_a_full_pass_that_failed_leaves_the_old_window(setup: Setup, why: str) -> None:
    runner, block = setup.restarted(WHOLE)
    setup.tick(runner)
    if why == "rate limited":
        setup.fake.fail(rf"/data_sources/{DS}/query", 429, 50)
    else:
        setup.fake.limit_results(DS, 1)

    assert setup.tick(runner) == "full"

    assert setup.state()["full_error"] is not None
    assert_window(block, WINDOW_UTC)
    assert "outside_window" in block("loans")
    assert setup.state()["window_start"] == WINDOW_UTC


def test_a_longer_window_is_answered_once_a_full_pass_has_read_it(setup: Setup) -> None:
    runner, block = setup.restarted(replace(ENTRIES, window_days=3000))
    assert setup.tick(runner) == "incremental"
    assert_window(block, WINDOW_UTC)
    assert block("loans")["outside_window"] == OUTSIDE

    assert setup.tick(runner) == "full"
    assert setup.stored() == {OLD, RECENT}
    assert_window(block, "2018-07-30T22:00:00.000Z")
    assert block("loans")["outside_window"]["Checkins"]["count"] == 0


@pytest.mark.parametrize(("checkins", "coverage"), [(ENTRIES, "window"), (WHOLE, "full")])
def test_a_collection_the_sync_has_not_registered_covers_what_the_config_says(
    setup: Setup, checkins: Source, coverage: str
) -> None:
    """Asked of a relation's target too: the answer about loans stands without it."""
    setup.conn.execute("DELETE FROM sync_state WHERE collection = 'checkins'")
    answer = Catalog(setup.settings(checkins), now=lambda: setup.clock.now).answer()

    assert answer.coverage("checkins") == coverage
    loans = about(answer, "loans", answer.load("loans").items)
    assert loans.get("outside_window") == ({"Checkins": None} if coverage == "window" else None)
    with pytest.raises(CollectionUnavailable, match="no sync_state row"):
        about(answer, "checkins", [])
