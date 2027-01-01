"""A page moved in Notion from one place the sync reads to another.

A move leaves the page's `last_edited_time` as it was, so no pass of edits lists it. The
check that finds the page out of its old place has read it by id whole: the row goes to
the new place with that answer, and at no time between is the page in no answer. Marked
gone is only a page that went where the sync does not read.

Notion is the fake on 127.0.0.1 and the database a fresh file per test. Every id and
value is invented.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import host_settings
from fake_notion import FakeNotion, database_of
from support import FakeClock, client_for
from test_body import block
from test_sync_bodies import (
    DS_A,
    DS_B,
    LOANS,
    NOTICES,
    OLD_EDIT,
    T0,
    body_gets,
    page_id,
    put_body,
    queued,
    run_rounds,
    settings_for,
    stored,
)
from test_sync_bodies import runner_for as bodies_runner

from trove import db
from trove.catalog import Catalog, NotKept
from trove.notion import NotionHTTPError
from trove.server import Tools
from trove.settings import BodySettings, Settings, Source, SyncSettings
from trove.sync import outside, passes, write
from trove.sync.runner import Kind, Runner

DS_C = "00000000-0000-4000-8000-0000000000d3"
WORKSPACE = {"type": "workspace", "workspace": True}
START = "strt"
SCHEMA = {
    "Name": {"id": "title", "name": "Name", "type": "title", "title": {}},
    "Fee": {"id": "pts", "name": "Fee", "type": "number", "number": {}},
}
START_FIELD = {"Start": {"id": START, "name": "Start", "type": "date", "date": {}}}
AT = [f"2026-10-17T07:{minute:02d}:00.000Z" for minute in (0, 15, 30, 45)]


def in_source(ds: str) -> dict:
    return {"type": "data_source_id", "data_source_id": ds}


def under(page: str) -> dict:
    return {"type": "page_id", "page_id": page}


@pytest.fixture(name="clock")
def clock_of_all(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    clock = FakeClock(T0)
    monkeypatch.setattr(db, "utc_now", lambda: db.stamp(clock.now))
    monkeypatch.setattr(db, "now_utc", lambda: clock.now)
    return clock


@pytest.fixture(name="fake")
def two_databases() -> Iterator[FakeNotion]:
    with FakeNotion() as fake:
        for ds in (DS_A, DS_B):
            fake.add_source(ds, {"title": [], "properties": dict(SCHEMA)})
        yield fake


def put(fake: FakeNotion, n: int, parent: dict, *, edited: str = OLD_EDIT,
        start: str | None = None) -> str:
    """Page `n` in Notion, standing under `parent`; its id."""
    page: dict[str, Any] = {
        "id": page_id(n), "last_edited_time": edited,
        "created_time": "2026-10-01T09:00:00.000Z",
        "properties": {
            "Name": {"id": "title", "type": "title", "title": []},
            "Fee": {"id": "pts", "type": "number", "number": n},
        },
    }
    if start is not None:
        page["properties"]["Start"] = {
            "id": START, "type": "date", "date": {"start": start, "end": None, "time_zone": None}}
    fake.put_page(DS_A, page)
    fake.set_parent(page_id(n), parent)
    return page_id(n)


def started(conn: sqlite3.Connection, fake: FakeNotion, clock: FakeClock, *sources: Source,
            **sync: Any) -> Runner:
    settings = settings_for(*(sources or (LOANS, NOTICES)), enabled=False)
    settings = dataclasses.replace(settings, sync=dataclasses.replace(settings.sync, **sync))
    runner = Runner(conn, client_for(fake), settings, clock=clock, sleep=clock.sleep)
    runner.start()
    return runner


def ticks(runner: Runner, clock: FakeClock, seconds: float) -> list[Kind]:
    """Ticks an interval apart for so long; their kinds."""
    kinds = []
    for _ in range(int(seconds // 15)):
        clock.advance(15)
        kinds.append(runner.tick())
    return kinds


def live(conn: sqlite3.Connection) -> dict[str, str]:
    """The live pages, and the data source each is held in."""
    return {row[0]: row[1] for row in conn.execute(
        "SELECT id, data_source_id FROM pages WHERE gone_at IS NULL")}


def row(conn: sqlite3.Connection, pid: str) -> dict | None:
    found = conn.execute("SELECT * FROM pages WHERE id = ?", (pid,)).fetchone()
    return None if found is None else dict(found)


# -- a page is in an answer at every tick ------------------------------------------


def test_a_row_moved_while_the_full_pass_of_its_new_place_fails_is_still_somewhere(
    conn, fake, clock
) -> None:
    pid = put(fake, 1, in_source(DS_A))
    runner = started(conn, fake, clock)
    ticks(runner, clock, 60)
    fake.set_parent(pid, in_source(DS_B))
    clock.advance(900)
    fake.fail(rf"/data_sources/{DS_B}/query", 503, times=3)

    assert ticks(runner, clock, 15) == ["full"]

    assert live(conn) == {pid: DS_B}
    ticks(runner, clock, 60)
    assert live(conn) == {pid: DS_B}


def test_a_row_moved_between_the_listings_of_one_tick_is_still_somewhere(
    conn, fake, clock
) -> None:
    """The first database is listed, the page goes to it from the second, and then the
    second is listed."""
    pid = put(fake, 1, in_source(DS_B))
    runner = started(conn, fake, clock)
    ticks(runner, clock, 60)
    clock.advance(900)
    asked = [0]

    def during() -> None:
        asked[0] += 1  # the search for data sources, the query of A, the query of B
        if asked[0] == 3:
            fake.set_parent(pid, in_source(DS_A))

    fake.slow("POST", during)
    assert ticks(runner, clock, 15) == ["full"]

    assert live(conn) == {pid: DS_A}


def test_a_page_moved_into_a_database_and_swept_before_its_full_pass_is_still_somewhere(
    conn, fake, clock
) -> None:
    pid = put(fake, 1, WORKSPACE)
    runner = started(conn, fake, clock)
    ticks(runner, clock, 60)
    clock.advance(86400 - 300)
    assert ticks(runner, clock, 15) == ["full"]  # the databases are read whole, no sweep yet
    fake.set_parent(pid, in_source(DS_A))

    for _ in range(40):  # the sweep is among these ticks, the next full tick after them
        assert ticks(runner, clock, 15) == ["incremental"]
        assert pid in live(conn)

    assert live(conn) == {pid: DS_A}


def test_a_row_moved_to_a_database_never_read_whole_is_still_somewhere(
    conn, fake, clock, monkeypatch
) -> None:
    pid = put(fake, 1, in_source(DS_A))
    runner = started(conn, fake, clock)
    ticks(runner, clock, 60)
    read_at = "SELECT full_success_at FROM sync_state WHERE collection = 'notices'"
    before = conn.execute(read_at).fetchone()[0]
    fake.set_parent(pid, in_source(DS_B))
    listed = passes.write_listing

    def refused(conn_, client, settings, source, *rest, **kw):
        if source.name == NOTICES.name and not kw["repeats"]:  # the full pass alone
            raise NotionHTTPError(400, "validation_error")
        return listed(conn_, client, settings, source, *rest, **kw)

    monkeypatch.setattr(passes, "write_listing", refused)
    ticks(runner, clock, 1800)

    assert live(conn) == {pid: DS_B}
    error = conn.execute(
        "SELECT full_error FROM sync_state WHERE collection = 'notices'").fetchone()[0]
    # Nobody has read the database whole since: what it says of itself stays as it was.
    assert "validation_error" in error
    assert conn.execute(read_at).fetchone()[0] == before


# -- which place, and what is written ----------------------------------------------

OTHER = Source(name="other", data_source_id=DS_C)
WINDOWED = Source(name="other", data_source_id=DS_C, window_field=START, window_days=7)


def settings_of(*sources: Source, exclude: tuple[str, ...] = (), bodies: bool = False,
                **sync: Any) -> Settings:
    return host_settings(*sources, sync=SyncSettings(exclude=exclude, timezone="+02:00", **sync),
                         bodies=BodySettings(enabled=bodies))


def full(conn: sqlite3.Connection, fake: FakeNotion, settings: Settings, source: Source, at: str,
         ) -> passes.FullCounters:
    return passes.full_pass(conn, client_for(fake), settings, source, at)


def swept(conn: sqlite3.Connection, fake: FakeNotion, settings: Settings, at: str,
          ) -> write.RunCounters:
    pages = Source(name=db.PAGES, data_source_id=db.PAGES)
    return outside.outside_pass(conn, client_for(fake), settings, pages, at)


def revisions(conn: sqlite3.Connection) -> dict[str, tuple[int, int]]:
    return {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT collection, data_rev, pages_live FROM sync_state")}


def test_a_moved_row_is_written_as_the_check_read_it_and_the_passes_after_write_nothing(
    conn, fake
) -> None:
    settings = settings_of(LOANS, NOTICES)
    pid = put(fake, 1, in_source(DS_A))
    put(fake, 2, in_source(DS_A))
    for source in (LOANS, NOTICES):
        full(conn, fake, settings, source, AT[0])
    before = revisions(conn)
    put(fake, 1, in_source(DS_B), edited="2026-10-16T11:00:00.000Z")

    counters = full(conn, fake, settings, LOANS, AT[1])

    assert (counters.pages_upserted, counters.pages_gone, counters.gone_unchecked) == (1, 0, 0)
    held = row(conn, pid)
    assert held is not None
    assert (held["data_source_id"], held["gone_at"]) == (DS_B, None)
    assert held["last_edited_time"] == "2026-10-16T11:00:00.000Z"
    assert json.loads(held["parent_json"]) == {
        "type": "data_source_id", "id": DS_B, "database_id": None}
    after = revisions(conn)
    assert (before["loans"][1], after["loans"][1]) == (2, 1)
    assert (before["notices"][1], after["notices"][1]) == (0, 1)
    assert after["loans"][0] > before["loans"][0]
    assert after["notices"][0] > before["notices"][0]

    for source in (LOANS, NOTICES):
        again = full(conn, fake, settings, source, AT[2])
        assert (again.pages_upserted, again.pages_gone, again.gone_unchecked) == (0, 0, 0)
    assert row(conn, pid) == held
    assert revisions(conn) == after


def test_a_row_moved_out_of_the_databases_is_in_the_pages_as_the_sweep_would_write_it(
    conn, fake
) -> None:
    settings = settings_of(LOANS)
    pid = put(fake, 1, in_source(DS_A))
    full(conn, fake, settings, LOANS, AT[0])
    fake.set_parent(pid, WORKSPACE)

    full(conn, fake, settings, LOANS, AT[1])

    held = row(conn, pid)
    assert live(conn) == {pid: db.PAGES}
    assert swept(conn, fake, settings, AT[2]).pages_upserted == 0
    assert row(conn, pid) == held


@pytest.mark.parametrize("parent", [
    WORKSPACE, in_source(DS_B), {"type": "database_id", "database_id": database_of(DS_B)},
    in_source(DS_C),
], ids=["pages left out", "database left out", "wiki left out", "not found yet"])
def test_a_row_moved_where_the_sync_does_not_read_is_marked_gone(conn, fake, parent) -> None:
    settings = settings_of(LOANS, exclude=(DS_B, db.PAGES))
    pid = put(fake, 1, in_source(DS_A))
    full(conn, fake, settings, LOANS, AT[0])
    fake.set_parent(pid, parent)

    counters = full(conn, fake, settings, LOANS, AT[1])

    held = row(conn, pid)
    assert held is not None and (held["data_source_id"], held["gone_at"]) == (DS_A, AT[1])
    assert (counters.pages_upserted, counters.pages_gone) == (0, 1)


def test_a_row_moved_to_a_database_confirmed_gone_is_marked_gone(conn, fake) -> None:
    """The passes leave such a database out: nothing would keep the row."""
    settings = settings_of(LOANS)
    pid = put(fake, 1, in_source(DS_A))
    full(conn, fake, settings, LOANS, AT[0])
    write.ensure_source(conn, NOTICES, "Notices")
    with write.transaction(conn):
        write.record_source_http(conn, NOTICES.name, 404)
    write.confirm_gone(conn, NOTICES, AT[0], write.returns(conn))
    assert db.gone(conn) == {"notices"}
    fake.set_parent(pid, in_source(DS_B))

    assert full(conn, fake, settings, LOANS, AT[1]).pages_gone == 1

    assert pid not in live(conn)


def test_a_page_in_the_trash_of_its_new_place_is_marked_gone(conn, fake) -> None:
    settings = settings_of(LOANS, NOTICES)
    pid = put(fake, 1, in_source(DS_A))
    for source in (LOANS, NOTICES):
        full(conn, fake, settings, source, AT[0])
    fake.set_parent(pid, in_source(DS_B))
    fake.trash(pid)

    assert full(conn, fake, settings, LOANS, AT[1]).pages_gone == 1

    assert live(conn) == {}


@pytest.mark.parametrize("spelled", [str, str.upper, lambda i: i.replace("-", "")])
@pytest.mark.parametrize("from_pages", [False, True])
def test_a_page_moved_into_a_wiki_goes_to_its_one_data_source(
    conn, fake, spelled: Callable[[str], str], from_pages: bool
) -> None:
    """Notion names the database of such a row, not its data source."""
    settings = settings_of(LOANS, NOTICES)
    fake.make_wiki(DS_B)
    pid = put(fake, 1, WORKSPACE if from_pages else in_source(DS_A))
    for source in (LOANS, NOTICES):
        full(conn, fake, settings, source, AT[0])
    swept(conn, fake, settings, AT[0])
    assert live(conn) == {pid: db.PAGES if from_pages else DS_A}
    fake.set_parent(pid, {"type": "database_id", "database_id": spelled(database_of(DS_B))})

    if from_pages:
        counters = swept(conn, fake, settings, "2026-10-18T08:00:00.000Z")
    else:
        counters = full(conn, fake, settings, LOANS, AT[1])

    assert live(conn) == {pid: DS_B}
    assert (counters.pages_upserted, counters.pages_gone) == (1, 0)


def test_a_page_moved_into_a_database_of_two_data_sources_stays_and_is_said(conn, fake) -> None:
    """Which of the two holds it Notion does not say: the row stays where it is, counted
    with those not checked, and the full pass of its data source takes it over."""
    fake.add_source(DS_C, {"title": [], "properties": dict(SCHEMA)},
                    database_id=database_of(DS_B))
    settings = settings_of(LOANS, NOTICES, OTHER)
    pid = put(fake, 1, in_source(DS_A))
    for source in (LOANS, NOTICES, OTHER):
        full(conn, fake, settings, source, AT[0])
    before = row(conn, pid)
    fake.set_parent(pid, {"type": "database_id", "database_id": database_of(DS_B)})

    counters = full(conn, fake, settings, LOANS, AT[1])

    assert (counters.pages_upserted, counters.pages_gone, counters.gone_unchecked) == (0, 0, 1)
    assert row(conn, pid) == before
    path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    settings = dataclasses.replace(settings, host=dataclasses.replace(settings.host, db_path=path))
    catalog = Catalog(settings, now=db.now_utc)
    try:
        assert "could not be confirmed as deleted" in str(
            Tools(catalog).query("loans")["degraded"])
    finally:
        catalog.close()

    fake.set_parent(pid, in_source(DS_C))
    full(conn, fake, settings, OTHER, AT[2])
    assert live(conn) == {pid: DS_C}


def windowed(fake: FakeNotion) -> None:
    fake.add_source(DS_C, {"title": [], "properties": {**SCHEMA, **START_FIELD}})


@pytest.mark.parametrize("start", ["2026-10-15", None], ids=["in the window", "no date"])
def test_a_row_moved_into_a_windowed_database_is_written(conn, fake, start) -> None:
    windowed(fake)
    settings = settings_of(LOANS, WINDOWED)
    pid = put(fake, 1, in_source(DS_A), start=start)
    for source in (LOANS, WINDOWED):
        full(conn, fake, settings, source, AT[0])
    fake.set_parent(pid, in_source(DS_C))

    counters = full(conn, fake, settings, LOANS, AT[1])

    assert live(conn) == {pid: DS_C}
    assert (counters.pages_upserted, counters.pages_pruned, counters.pages_gone) == (1, 0, 0)


def test_a_row_moved_out_of_the_window_of_its_new_place_is_cut_not_gone(conn, fake) -> None:
    windowed(fake)
    settings = settings_of(LOANS, WINDOWED)
    pid = put(fake, 1, in_source(DS_A), start="2026-10-01")
    for source in (LOANS, WINDOWED):
        full(conn, fake, settings, source, AT[0])
    fake.set_parent(pid, in_source(DS_C))

    counters = full(conn, fake, settings, LOANS, AT[1])

    assert row(conn, pid) is None
    assert (counters.pages_upserted, counters.pages_pruned, counters.pages_gone) == (0, 1, 0)


def test_a_page_cut_so_from_the_pages_asks_for_no_sweep(conn, fake) -> None:
    """It is none of the pages outside databases any more: the whole list, read again,
    would say nothing of it."""
    windowed(fake)
    settings = settings_of(WINDOWED)
    pid = put(fake, 1, WORKSPACE, start="2026-10-01")
    full(conn, fake, settings, WINDOWED, AT[0])
    swept(conn, fake, settings, AT[0])
    assert live(conn) == {pid: db.PAGES}
    fake.set_parent(pid, in_source(DS_C))

    counters = swept(conn, fake, settings, "2026-10-18T08:00:00.000Z")

    assert row(conn, pid) is None
    assert (counters.pages_pruned, counters.pages_gone) == (1, 0)
    assert write.sweep_needed(conn, "2026-10-19T08:00:00.000Z") is None


def test_a_row_moved_where_the_window_cannot_cut_is_written(conn, fake) -> None:
    """The date field of the window went from the schema: nothing is cut by it."""
    windowed(fake)
    settings = settings_of(LOANS, WINDOWED)
    pid = put(fake, 1, in_source(DS_A), start="2026-10-01")
    full(conn, fake, settings, LOANS, AT[0])
    fake.set_schema(DS_C, dict(SCHEMA))
    assert full(conn, fake, settings, WINDOWED, AT[0]).window_unusable is not None
    fake.set_parent(pid, in_source(DS_C))

    counters = full(conn, fake, settings, LOANS, AT[1])

    assert live(conn) == {pid: DS_C}
    assert (counters.pages_upserted, counters.pages_pruned) == (1, 0)


@pytest.mark.parametrize("then", ["moved on", "back"])
def test_a_row_the_daemon_writes_during_the_check_stays_as_it_wrote_it(
    conn, fake, monkeypatch, then: str
) -> None:
    """Moved to B, read so by the check; then the daemon moves it on to C, or back to A,
    and writes the row. What the check read is older."""
    fake.add_source(DS_C, {"title": [], "properties": dict(SCHEMA)})
    settings = settings_of(LOANS, NOTICES, OTHER)
    pid = put(fake, 1, in_source(DS_A))
    for source in (LOANS, NOTICES, OTHER):
        full(conn, fake, settings, source, AT[0])
    fake.set_parent(pid, in_source(DS_B))
    place = OTHER if then == "moved on" else LOANS
    daemon = client_for(fake)
    checked = passes._confirmed_gone

    def written_meanwhile(*args, **kwargs):
        found = checked(*args, **kwargs)
        fake.set_parent(pid, in_source(place.data_source_id))
        # The host's clock goes back meanwhile: no time of reading tells which was first.
        passes.write_through(conn, daemon, settings, place, {}, daemon.get_page(pid),
                             "2026-10-17T06:00:00.000Z", None)
        return found

    monkeypatch.setattr(passes, "_confirmed_gone", written_meanwhile)
    conn.execute("UPDATE pages SET fetched_at = NULL")  # a row of an old version
    counters = full(conn, fake, settings, LOANS, AT[1])

    assert live(conn) == {pid: place.data_source_id}
    assert (counters.pages_upserted, counters.pages_gone) == (0, 0)


def test_a_moved_page_with_no_edit_time_stays_and_is_counted(conn, fake, caplog) -> None:
    settings = settings_of(LOANS, NOTICES)
    pid = put(fake, 1, in_source(DS_A))
    for source in (LOANS, NOTICES):
        full(conn, fake, settings, source, AT[0])
    before = row(conn, pid)
    fake.set_parent(pid, in_source(DS_B))
    fake.drop_key(pid, "last_edited_time")

    with caplog.at_level(logging.WARNING):
        counters = full(conn, fake, settings, LOANS, AT[1])

    assert row(conn, pid) == before
    assert (counters.gone_unchecked, counters.pages_refused, counters.pages_gone) == (1, 1, 0)
    assert pid in caplog.text


def test_the_moved_pages_count_against_gone_check_max_and_the_rest_stay(conn, fake) -> None:
    settings = settings_of(LOANS, NOTICES, gone_check_max=2)
    for n in range(1, 6):
        put(fake, n, in_source(DS_A))
    for source in (LOANS, NOTICES):
        full(conn, fake, settings, source, AT[0])
    for n in range(1, 6):
        fake.set_parent(page_id(n), in_source(DS_B))

    counters = full(conn, fake, settings, LOANS, AT[1])

    assert (counters.pages_upserted, counters.gone_unchecked, counters.pages_gone) == (2, 3, 0)
    assert sorted(live(conn).values()) == [DS_A] * 3 + [DS_B] * 2


def test_a_long_field_of_a_moved_page_is_read_whole(conn, fake) -> None:
    settings = settings_of(LOANS, NOTICES)
    pid = put(fake, 1, in_source(DS_A))
    for source in (LOANS, NOTICES):
        full(conn, fake, settings, source, AT[0])
    targets = [{"id": page_id(100 + n)} for n in range(40)]
    fake.page(pid)["properties"]["Rel"] = {
        "id": "rel", "type": "relation", "relation": targets[:25], "has_more": True}
    fake.put_property_items(pid, "rel", [
        {"object": "property_item", "id": "rel", "type": "relation", "relation": target}
        for target in targets])
    fake.set_parent(pid, in_source(DS_B))

    full(conn, fake, settings, LOANS, AT[1])

    held = row(conn, pid)
    assert held is not None and (held["data_source_id"], held["incomplete_json"]) == (DS_B, None)
    assert json.loads(held["props_json"])["rel"]["relation"] == targets


# -- the body, and what is said ----------------------------------------------------


@pytest.mark.parametrize("keeps", [True, False])
def test_the_body_goes_with_the_page_and_is_not_read_again(conn, fake, keeps: bool) -> None:
    """The old place is read first: the row moves over from its check, never gone. A
    place that keeps no bodies takes none."""
    clock = FakeClock(T0)
    pid = put(fake, 1, in_source(DS_A))
    put_body(fake, pid, [block("paragraph", "kept text")])
    target = dataclasses.replace(NOTICES, bodies=keeps)
    runner = bodies_runner(conn, fake, clock, settings_for(LOANS, target))
    run_rounds(runner, clock, 3)
    assert stored(conn, 1)["markdown"] == "kept text\n"
    mark = len(fake.requests)
    fake.set_parent(pid, in_source(DS_B))
    clock.advance(900)

    run_rounds(runner, clock, 3)

    assert live(conn) == {pid: DS_B}
    kept = stored(conn, 1)
    assert (kept is not None and kept["markdown"] == "kept text\n") is keeps
    assert body_gets(fake, mark) == [] and queued(conn) == {}


def test_read_body_of_a_page_gone_says_it_may_have_been_moved(conn, fake) -> None:
    settings = settings_of(LOANS, exclude=(DS_B,), bodies=True)
    pid = put(fake, 1, in_source(DS_A))
    full(conn, fake, settings, LOANS, AT[0])
    fake.set_parent(pid, in_source(DS_B))
    full(conn, fake, settings, LOANS, AT[1])
    path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    catalog = Catalog(dataclasses.replace(
        settings, host=dataclasses.replace(settings.host, db_path=path)), now=db.now_utc)
    try:
        with pytest.raises(NotKept) as said:
            catalog.answer().kept_body(pid)
    finally:
        catalog.close()
    assert ("trashed, archived or deleted in Notion, or moved where the sync does not read, "
            f"at {AT[1]}") in str(said.value)
