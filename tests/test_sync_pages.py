"""Pages outside databases: the pseudo-collection `pages`.

Search finds every page shared with the integration; those whose parent is not a
data source go into `pages`, whose one property is the title. Each tick reads the
pages edited since the last pass's mark, newest first, so it costs one search
as a rule; once a day a whole sweep notices the pages that went.
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import logging
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from db_fixtures import upsert_one
from fake_notion import FakeNotion, database_of
from support import NOTION_VERSION, FakeClock, client_for
from test_sync_discover import (  # noqa: F401 - fixtures
    DS_A,
    DS_B,
    DS_C,
    NOW,
    T0,
    discover_fake,
    discover_path,
    page,
    searches,
    settings_for,
    title,
)
from test_sync_full import restored_while_checked

from trove import db, sources
from trove.catalog import Catalog
from trove.errors import ConfigInvalid, TroveError
from trove.notion import (
    REFUSALS_IN_A_ROW,
    STOPPED,
    NotionClient,
    NotionHTTPError,
    NotionUnavailable,
    RateLimited,
    Stopped,
)
from trove.server import Tools
from trove.settings import Settings, Source, SyncSettings, load_settings
from trove.sync import outside, passes, write
from trove.sync.runner import Runner

DS_NEW = "00000000-0000-4000-8000-0000000000d4"
ROOT = "00000000-0000-4000-8000-00000000f00d"


def loose(n: int, edited: datetime) -> dict:
    return {
        "id": f"00000000-0000-4000-8000-0000000a{n:04d}",
        "last_edited_time": db.stamp(edited),
        "properties": {"title": {"id": "title", "type": "title", "title": title(f"Loose {n}")}},
    }


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(T0)


def runner_for(conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock) -> Runner:
    return Runner(conn, client_for(fake), settings_for(db_path=path), clock=clock,
                  sleep=lambda s: None)


def in_pages(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT id FROM pages WHERE data_source_id = ? AND gone_at IS NULL ORDER BY id",
        (db.PAGES,))]


def state(conn: sqlite3.Connection) -> sqlite3.Row:
    return conn.execute("SELECT * FROM sync_state WHERE collection = ?", (db.PAGES,)).fetchone()


# -- the collection itself ---------------------------------------------------------


def test_a_new_database_holds_the_pages_collection_with_its_title_alone(
    conn: sqlite3.Connection,
) -> None:
    row = conn.execute("SELECT * FROM data_sources WHERE id = ?", (db.PAGES,)).fetchone()
    assert row["collection"] == db.PAGES
    assert '"type": "title"' in row["schema_json"]
    assert state(conn) is not None
    assert db.PAGES in sources.names(conn, settings_for(db_path=Path("unused")))


def test_a_collection_that_had_the_name_pages_gives_it_up_with_its_marks(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A [[sources]] entry could be named `pages` before schema 5: the migration
    moves it aside, its sync_state with it, and adds the pseudo-collection."""
    monkeypatch.setattr(db, "SCHEMA_VERSION", 4)  # before V5, which moves it aside
    old = db.open_writer(path)
    old.execute("INSERT INTO data_sources(id, collection) VALUES (?, 'pages')", (DS_A,))
    old.execute("INSERT INTO sync_state(collection, full_success_at) VALUES ('pages', 'mark')")
    old.commit()
    old.close()
    monkeypatch.undo()

    conn = db.open_writer(path)
    try:
        rows = dict(conn.execute("SELECT id, collection FROM data_sources").fetchall())
        assert rows == {DS_A: "pages_000000d1", db.PAGES: db.PAGES}
        marks = dict(conn.execute("SELECT collection, full_success_at FROM sync_state"))
        assert marks == {"pages_000000d1": "mark", db.PAGES: None}
    finally:
        conn.close()


@pytest.mark.parametrize("kept", [True, False])
def test_the_runs_of_a_collection_that_had_the_name_pages_go_with_it(
    path: Path, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, kept: bool
) -> None:
    """Its passes go aside with it, or go where its data source is gone: one that
    passed just before the migration is no sweep of the pages outside databases,
    which have none yet and sweep at once."""
    monkeypatch.setattr(db, "SCHEMA_VERSION", 4)  # before V5, which moves it aside
    old = db.open_writer(path)
    if kept:
        old.execute("INSERT INTO data_sources(id, collection) VALUES (?, 'pages')", (DS_A,))
    old.execute("INSERT INTO sync_state(collection, full_success_at) VALUES ('pages', ?)",
                (NOW,))
    old.execute("INSERT INTO sync_runs(kind, collection, started_at, ok) "
                "VALUES ('full', 'pages', ?, 1)", (NOW,))
    old.commit()
    old.close()
    monkeypatch.undo()
    put_pages(fake, 3)

    conn = db.open_writer(path)
    try:
        runs = [tuple(r) for r in conn.execute("SELECT collection, ok FROM sync_runs")]
        assert runs == ([("pages_000000d1", 1)] if kept else [])
        sweep(conn, fake, path, T0 + timedelta(seconds=1))
        assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 1)
    finally:
        conn.close()


def _pages_override(tmp_path: Path, lines: str) -> Path:
    file = tmp_path / "trove.toml"
    file.write_text(
        '[hosts.example-host]\ndb_path = "/tmp/x.db"\n'
        'incremental_interval_s = 30\n\n'
        f'[[sources]]\nname = "pages"\n{lines}'
    )
    return file


@pytest.mark.parametrize("line", [
    f'data_source_id = "{DS_A}"\n', "window_days = 7\n",
    'coverage = "window"\n', 'coverage = "full"\n'])
def test_an_override_of_pages_takes_bodies_alone(tmp_path: Path, line: str) -> None:
    with pytest.raises(ConfigInvalid) as caught:
        load_settings(_pages_override(tmp_path, line))
    key = line.split(" =")[0]
    assert f"{key!r}" in str(caught.value) and "takes bodies alone" in str(caught.value)


def test_an_override_of_pages_turns_its_bodies_off(tmp_path: Path) -> None:
    loaded = load_settings(_pages_override(tmp_path, "bodies = false\n"))

    (pages,) = loaded.sources
    assert pages == Source(name=db.PAGES, data_source_id=db.PAGES, bodies=False)


# -- the pass ----------------------------------------------------------------------


def test_pages_outside_databases_are_synced_into_pages_and_read_over_mcp(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    under_page, in_workspace = loose(1, T0), loose(2, T0)
    fake.put_loose_page(under_page)
    fake.put_loose_page(in_workspace, {"type": "workspace", "workspace": True})
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()

    assert in_pages(conn) == sorted([under_page["id"], in_workspace["id"]])
    assert page(1)["id"] not in in_pages(conn)  # a row of a data source stays its own
    catalog = Catalog(settings_for(db_path=path), now=lambda: T0)
    try:
        answer = catalog.answer()
        items = answer.load(db.PAGES).items
        assert sorted(i["title"] for i in items) == ["Loose 1", "Loose 2"]
        st = answer.state(db.PAGES)
        assert st["pages_live"] == 2 and st["full_success_at"] is not None
    finally:
        catalog.close()


def test_pages_with_an_override_are_still_synced(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    fake.put_loose_page(loose(1, T0))
    off = Source(name=db.PAGES, data_source_id=db.PAGES, bodies=False)
    runner = Runner(conn, client_for(fake), settings_for(off, db_path=path), clock=clock,
                    sleep=lambda s: None)
    runner.start()
    runner.tick()

    assert in_pages(conn) == [loose(1, T0)["id"]]
    assert sources.named(conn, settings_for(off, db_path=path), db.PAGES) == off


def test_a_tick_reads_the_pages_edited_since_its_mark_with_one_search(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    for n in range(150):
        fake.put_loose_page(loose(n, T0 - timedelta(days=1)))
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    assert len(in_pages(conn)) == 150

    clock.advance(60)
    new = loose(500, clock.now)
    fake.put_loose_page(new)
    mark = len(fake.requests)
    assert runner.tick() == "incremental"

    assert new["id"] in in_pages(conn)
    assert searches(fake, mark, "page") == 1 and searches(fake, mark) == 0


# Listed above the pages that stop the walk; the second below its mark as text.
@pytest.mark.parametrize("edited", ["not a time", "2026-10-17T05:00:00"])
def test_a_page_with_no_edit_time_is_refused_and_the_walk_goes_on(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock, edited: str
) -> None:
    old = loose(1, T0 - timedelta(days=1))
    fake.put_loose_page(old)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()

    clock.advance(60)
    broken = {**loose(2, clock.now), "last_edited_time": edited}
    new = loose(3, clock.now)
    fake.put_loose_page(broken)  # listed by its text
    fake.put_loose_page(new)
    assert runner.tick() == "incremental"

    assert in_pages(conn) == sorted([old["id"], new["id"]])
    run = conn.execute("SELECT ok, pages_refused FROM sync_runs WHERE collection = ? "
                       "ORDER BY id DESC", (db.PAGES,)).fetchone()
    assert (run["ok"], run["pages_refused"]) == (1, 1)


def test_a_partial_page_in_the_search_is_read_by_id(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    fake.put_loose_page(loose(1, T0))
    fake.partial_search()
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()

    props = conn.execute("SELECT props_json FROM pages WHERE id = ?",
                         (loose(1, T0)["id"],)).fetchone()[0]
    assert "Loose 1" in props


def test_a_page_notion_refuses_by_id_is_passed_over_and_the_search_goes_on(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    made = [loose(n, T0 - timedelta(minutes=n)) for n in range(3)]
    for one in made:
        fake.put_loose_page(one)
    fake.partial_search()
    refused_id = made[1]["id"]
    fake.fail(rf"/pages/{refused_id}$", 400, times=100, code="validation_error")
    caplog.set_level(logging.WARNING, logger="trove.sync")

    sweep(conn, fake, path, T0)

    assert in_pages(conn) == sorted([made[0]["id"], made[2]["id"]])
    assert [rec for rec in caplog.records
            if rec.levelno == logging.WARNING and refused_id in rec.getMessage()]
    assert last_run(conn)["ok"] == 1


@pytest.mark.parametrize(
    ("status", "raised"),
    [(401, NotionHTTPError), (408, NotionHTTPError), (409, NotionHTTPError),
     (429, RateLimited), (500, NotionUnavailable)],
)
def test_a_read_by_id_that_would_fail_every_page_stops_the_search(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, status: int, raised: type
) -> None:
    made = [loose(n, T0 - timedelta(minutes=n)) for n in range(3)]
    for one in made:
        fake.put_loose_page(one)
    fake.partial_search()
    fake.fail(rf"/pages/{made[1]['id']}$", status, times=100, retry_after="0")

    with pytest.raises(raised):
        sweep(conn, fake, path, T0)

    assert made[2]["id"] not in in_pages(conn)
    assert last_run(conn)["ok"] == 0


@pytest.mark.parametrize(("status", "code"),
                         [(400, "validation_error"), (403, "restricted_resource")])
@pytest.mark.parametrize("stored", [False, True])
def test_refusals_alike_on_every_page_read_by_id_stop_the_search(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, stored: bool, status: int,
    code: str
) -> None:
    # A 400 that answers every read alike is not the pages' own: past a few alike
    # in a row, with no live page to read or that one refused as well, the pass
    # stops, as for any refusal that would meet every page.
    kept = loose(100, T0 - timedelta(days=2))
    if stored:
        fake.put_loose_page(kept)
        sweep(conn, fake, path, T0 - timedelta(days=2))
    made = [loose(n, T0 - timedelta(minutes=n)) for n in range(REFUSALS_IN_A_ROW + 2)]
    for one in made:
        fake.put_loose_page(one)
    fake.partial_search()
    fake.fail(r"^/v1/pages/[^/]+$", status, times=100, code=code)

    with pytest.raises(NotionHTTPError):
        sweep(conn, fake, path, T0)

    assert in_pages(conn) == ([kept["id"]] if stored else [])
    assert last_run(conn)["ok"] == 0
    assert f"{status}" in (state(conn)["full_error"] or "")


@pytest.mark.parametrize(("status", "code"),
                         [(400, "validation_error"), (403, "restricted_resource")])
def test_refusals_of_the_pages_own_in_a_row_do_not_stop_the_search(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, status: int, code: str
) -> None:
    # The search lists them in the same order every pass: past REFUSALS_IN_A_ROW
    # a stored live page is read to tell, and the pass goes to its end.
    kept = loose(100, T0 - timedelta(days=1))
    fake.put_loose_page(kept)
    sweep(conn, fake, path, T0)
    later = T0 + timedelta(days=1, seconds=1000)
    broken = [loose(n, later - timedelta(minutes=n)) for n in range(1, REFUSALS_IN_A_ROW + 3)]
    good = loose(50, later - timedelta(minutes=60))
    for one in [*broken, good]:
        fake.put_loose_page(one)
    fake.partial_search()
    for one in broken:
        fake.fail(rf"^/v1/pages/{one['id']}$", status, times=100, code=code)

    sweep(conn, fake, path, later)

    assert in_pages(conn) == sorted([kept["id"], good["id"]])
    assert last_run(conn)["ok"] == 1


def test_a_probe_answered_gone_tells_the_refusals_are_the_pages_own(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    # The page the probe reads is gone (404): Notion answered, so requests are
    # served and the refusals are the pages' own.
    dead = loose(100, T0 - timedelta(days=1))
    fake.put_loose_page(dead)
    sweep(conn, fake, path, T0)
    later = T0 + timedelta(seconds=120)
    broken = [loose(n, later - timedelta(seconds=n)) for n in range(1, REFUSALS_IN_A_ROW + 3)]
    good = loose(50, later - timedelta(seconds=60))
    for one in [*broken, good]:
        fake.put_loose_page(one)
    fake.partial_search()
    for one in broken:
        fake.fail(rf"^/v1/pages/{one['id']}$", 400, times=100, code="validation_error")
    fake.fail(rf"^/v1/pages/{dead['id']}$", 404, times=100, code="object_not_found")

    sweep(conn, fake, path, later)

    assert good["id"] in in_pages(conn)
    assert last_run(conn)["ok"] == 1


def test_a_probe_answered_403_tells_the_refusals_are_not_the_pages_own(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    # A 403 says the token lacks a permission, or the workspace is past a limit:
    # not an answer about the page the probe reads, so the reading stops.
    dead = loose(100, T0 - timedelta(days=1))
    fake.put_loose_page(dead)
    sweep(conn, fake, path, T0)
    later = T0 + timedelta(seconds=120)
    broken = [loose(n, later - timedelta(seconds=n)) for n in range(1, REFUSALS_IN_A_ROW + 3)]
    good = loose(50, later - timedelta(seconds=60))
    for one in [*broken, good]:
        fake.put_loose_page(one)
    fake.partial_search()
    for one in broken:
        fake.fail(rf"^/v1/pages/{one['id']}$", 400, times=100, code="validation_error")
    fake.fail(rf"^/v1/pages/{dead['id']}$", 403, times=100, code="restricted_resource")

    with pytest.raises(NotionHTTPError):
        sweep(conn, fake, path, later)

    assert good["id"] not in in_pages(conn)
    assert last_run(conn)["ok"] == 0


def test_a_page_read_by_id_answered_403_is_not_gone_and_the_search_goes_on(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A 403 may be the page's own (no permission on that object): it is passed over
    and named, it stays, not gone, and the pages after it are read."""
    made = [loose(n, T0 - timedelta(minutes=n)) for n in range(3)]
    for one in made:
        fake.put_loose_page(one)
    sweep(conn, fake, path, T0)
    later = T0 + timedelta(seconds=db.SWEEP_S)
    newer = loose(10, later - timedelta(seconds=30))
    fake.put_loose_page(newer)
    fake.partial_search()
    refused_id = made[1]["id"]
    fake.fail(rf"/pages/{refused_id}$", 403, times=100, code="restricted_resource")
    caplog.set_level(logging.WARNING, logger="trove.sync")

    sweep(conn, fake, path, later)

    assert last_run(conn)["ok"] == 1
    assert in_pages(conn) == sorted([*(one["id"] for one in made), newer["id"]])
    assert refused_id not in gone_at(conn)
    assert [rec for rec in caplog.records
            if rec.levelno == logging.WARNING and refused_id in rec.getMessage()]


def test_pages_gone_before_they_are_read_by_id_are_no_refusals(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """However many in a row are gone between the search and the read: none is told as
    refused, and the pages after them are read."""
    made = [loose(n, T0 - timedelta(minutes=n)) for n in range(REFUSALS_IN_A_ROW + 2)]
    for one in made:
        fake.put_loose_page(one)
    fake.partial_search()
    for one in made[:-1]:
        fake.fail(rf"^/v1/pages/{one['id']}$", 404, times=100, code="object_not_found")
    caplog.set_level(logging.WARNING, logger="trove.sync")

    sweep(conn, fake, path, T0)

    assert in_pages(conn) == [made[-1]["id"]]
    assert last_run(conn)["ok"] == 1
    assert [rec for rec in caplog.records if "is not read" in rec.getMessage()] == []


def test_a_page_read_by_id_is_as_new_as_that_read_and_not_as_the_search(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """After the search the daemon writes the page, and someone edits it again in the same
    minute, all before the pass reads it by id: what the pass read is the newer."""
    def named(name: str) -> dict:
        one = loose(1, T0)
        one["properties"]["title"]["title"] = title(name)
        return one

    fake.put_loose_page(named("As found"))
    fake.partial_search()
    settings = settings_for(db_path=path)
    pages = sources.named(conn, settings, db.PAGES)
    assert pages is not None
    client, daemon = client_for(fake), client_for(fake)
    get_page = client.get_page

    def written_first(page_id: str) -> dict:
        fake.put_loose_page(named("As the daemon wrote it"))
        assert passes.write_through(conn, daemon, settings, pages, {}, daemon.get_page(page_id),
                                    daemon.received_at(), None) is not None
        fake.put_loose_page(named("As edited since"))
        return get_page(page_id)

    ticks = itertools.count()
    clock = lambda: db.stamp(T0 + timedelta(milliseconds=next(ticks)))
    with (mock.patch.object(client, "get_page", written_first),
          mock.patch.object(db, "utc_now", clock)):
        outside.outside_pass(conn, client, settings, pages, db.stamp(T0))

    (props,) = conn.execute("SELECT props_json FROM pages WHERE id = ?",
                            (loose(1, T0)["id"],)).fetchone()
    assert "As edited since" in props


def test_pages_gone_between_refusals_start_their_count_anew(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    # Refused pages and pages gone by the time they are read (404) alternate:
    # never REFUSALS_IN_A_ROW refusals in a row, and no live page to read anyway.
    made = [loose(n, T0 - timedelta(minutes=n)) for n in range(2 * REFUSALS_IN_A_ROW + 2)]
    for one in made:
        fake.put_loose_page(one)
    fake.partial_search()
    for i, one in enumerate(made):
        if i % 2:
            fake.fail(rf"^/v1/pages/{one['id']}$", 404, times=100, code="object_not_found")
        else:
            fake.fail(rf"^/v1/pages/{one['id']}$", 400, times=100, code="validation_error")

    sweep(conn, fake, path, T0)

    assert in_pages(conn) == []
    assert last_run(conn)["ok"] == 1


def test_refusals_with_pages_read_between_them_do_not_stop_the_search(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    # More refusals than REFUSALS_IN_A_ROW in all, but a page read after each.
    made = [loose(n, T0 - timedelta(minutes=n)) for n in range(2 * REFUSALS_IN_A_ROW + 2)]
    for one in made:
        fake.put_loose_page(one)
    fake.partial_search()
    for one in made[1::2]:
        fake.fail(rf"^/v1/pages/{one['id']}$", 400, times=100, code="validation_error")

    sweep(conn, fake, path, T0)

    assert in_pages(conn) == sorted(one["id"] for one in made[0::2])
    assert last_run(conn)["ok"] == 1


def test_a_sweep_keeps_a_page_notion_refuses_by_id_and_says_so(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    kept, other = loose(1, T0), loose(2, T0)
    fake.put_loose_page(kept)
    fake.put_loose_page(other)
    sweep(conn, fake, path, T0)
    fake.unsearchable(kept["id"])
    fake.fail(rf"^/v1/pages/{kept['id']}$", 400, times=100, code="validation_error")
    caplog.set_level(logging.WARNING, logger="trove.sync")

    sweep(conn, fake, path, T0 + timedelta(days=1, seconds=1000))

    assert in_pages(conn) == sorted([kept["id"], other["id"]])
    assert [rec for rec in caplog.records if kept["id"] in rec.getMessage()]
    assert last_run(conn)["ok"] == 1


def last_run(conn: sqlite3.Connection) -> sqlite3.Row:
    return conn.execute(
        "SELECT * FROM sync_runs WHERE collection = ? ORDER BY id DESC",
        (db.PAGES,),
    ).fetchone()


def put_pages(fake: FakeNotion, count: int, per_minute: int = 1, until: datetime = T0) -> list[dict]:
    """`count` pages outside databases, the last edited first: the newest at `until`,
    `per_minute` of them in each minute before it."""
    made = [loose(n, until - timedelta(minutes=n // per_minute)) for n in range(count)]
    for one in made:
        fake.put_loose_page(one)
    return made


def ids(made: list[dict]) -> set[str]:
    return {one["id"] for one in made}


def directions(fake: FakeNotion, mark: int = 0) -> list[str]:
    """Which way each search for pages since request `mark` was sorted."""
    return [b["sort"]["direction"] for m, p, b, _h in fake.requests[mark:]
            if m == "POST" and p.endswith("/search") and b["filter"]["value"] == "page"]


def sweep(conn: sqlite3.Connection, fake: FakeNotion, path: Path, at: datetime) -> None:
    """One pass of the pages alone, a sweep when one is due."""
    settings = settings_for(db_path=path)
    pages = sources.named(conn, settings, db.PAGES)
    assert pages is not None
    # The answers come when the pass runs: the host's clock is the test's too.
    with mock.patch.object(db, "utc_now", lambda: db.stamp(at)):
        outside.outside_pass(conn, client_for(fake), settings, pages, db.stamp(at))


# The two rows of databases (`discover_fake`) are edited before any page here: search
# gives them last, and they count against its limit.


@pytest.mark.parametrize("count", [90, 148])
def test_a_list_within_the_result_limit_takes_no_second_search(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, count: int
) -> None:
    made = put_pages(fake, count)
    fake.cut_search(150)

    sweep(conn, fake, path, T0)

    assert set(in_pages(conn)) == ids(made)
    assert directions(fake) == ["descending"] * (1 if count < 99 else 2)
    assert state(conn)["full_success_at"] == db.stamp(T0)


@pytest.mark.parametrize("per_minute", [1, 7])
@pytest.mark.parametrize("count", [149, 220, 280])
def test_a_cut_sweep_is_read_from_both_ends_and_is_whole_where_they_meet(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, count: int, per_minute: int
) -> None:
    made = put_pages(fake, count, per_minute)
    fake.cut_search(150)

    sweep(conn, fake, path, T0)

    assert set(in_pages(conn)) == ids(made)
    st = state(conn)
    assert st["full_success_at"] == db.stamp(T0)
    assert st["full_error"] is None and st["attempt_error"] is None
    run = last_run(conn)
    assert (run["kind"], run["ok"], run["error"]) == ("full", 1, None)
    # A page both searches gave is one page read; the two more are rows of a database.
    assert run["pages_read"] == count + 2


def test_the_second_search_stops_where_the_first_one_ended(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    put_pages(fake, 400)
    fake.cut_search(350)

    sweep(conn, fake, path, T0)

    # 52 pages are left to the second search: they are on its first page.
    assert directions(fake) == ["descending"] * 4 + ["ascending"]
    assert state(conn)["full_success_at"] == db.stamp(T0)


def test_a_minute_the_limit_falls_in_is_read_whole(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """More pages of one minute than the first search had room for: the second goes on
    to the end of that minute, not to the first page of it."""
    newer = put_pages(fake, 100, until=T0)
    crowd = [loose(n, T0 - timedelta(days=1)) for n in range(1000, 1120)]
    older = [loose(n, T0 - timedelta(days=2)) for n in range(2000, 2020)]
    for one in crowd + older:
        fake.put_loose_page(one)
    fake.cut_search(150)

    sweep(conn, fake, path, T0)

    assert set(in_pages(conn)) == ids(newer + crowd + older)
    assert state(conn)["full_success_at"] == db.stamp(T0)


def test_a_list_past_both_ends_names_the_gap_and_is_no_failure(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The middle cannot be had: what the two searches gave is in, the next ticks go
    on from there, and the sweep is not taken for a whole one."""
    made = put_pages(fake, 400)
    fake.cut_search(150)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    assert runner.tick() == "full"

    # 150 from one end; 148 and the two rows of databases from the other.
    assert set(in_pages(conn)) == ids(made[:150] + made[252:])
    st = state(conn)
    assert st["success_at"] == db.stamp(T0) and st["full_success_at"] is None
    assert st["attempt_error"] is None and st["attempt_kind"] == "full"
    # The earlier time first.
    assert (f"between {made[252]['last_edited_time']} and {made[149]['last_edited_time']}"
            in st["full_error"])
    run = last_run(conn)
    assert (run["kind"], run["ok"], run["error"]) == ("full", 0, st["full_error"])

    clock.advance(60)
    new = loose(900, clock.now)
    fake.put_loose_page(new)
    mark = len(fake.requests)
    assert runner.tick() == "incremental"
    assert new["id"] in in_pages(conn) and directions(fake, mark) == ["descending"]
    later = state(conn)
    assert later["success_at"] == db.stamp(clock.now)
    assert later["full_error"] == st["full_error"]  # until a sweep is whole
    assert "pass failed" not in caplog.text and "ended not whole" in caplog.text


def test_a_list_of_twice_the_limit_is_read_but_not_taken_for_whole(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """The second search ends at the page after the last of the first: nothing shows
    that there is none between."""
    made = put_pages(fake, 298)
    fake.cut_search(150)

    sweep(conn, fake, path, T0)

    assert set(in_pages(conn)) == ids(made)
    st = state(conn)
    assert st["success_at"] == db.stamp(T0) and st["full_success_at"] is None
    assert last_run(conn)["ok"] == 0


@pytest.mark.parametrize("given", [0, 50, 120])
def test_a_second_search_that_ends_short_of_the_first_is_not_whole(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, given: int
) -> None:
    """Its end says nothing is left, but it never came to the time the first ended at."""
    made = put_pages(fake, 400)
    fake.cut_search(150)
    fake.end_search("ascending", given)

    sweep(conn, fake, path, T0)

    # The first two the second search gives are the rows of databases.
    reached = 400 - max(given - 2, 0)
    assert set(in_pages(conn)) == ids(made[:150] + made[reached:])
    st = state(conn)
    assert st["full_success_at"] is None and st["attempt_error"] is None
    assert st["success_at"] == db.stamp(T0)
    since = made[reached]["last_edited_time"] if given else "the first edit"
    assert f"from {since} to {made[149]['last_edited_time']} may be unread" in st["full_error"]
    assert "not in the order" not in st["full_error"]
    run = last_run(conn)
    assert (run["kind"], run["ok"], run["error"]) == ("full", 0, st["full_error"])


def test_a_second_search_that_ends_within_the_minute_of_the_first_is_not_whole(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """It came to the time the first ended at, but not past it: pages of that minute
    may be left that neither gave."""
    newer = put_pages(fake, 100)
    minute = T0 - timedelta(days=1)
    crowd = [loose(n, minute) for n in range(1000, 1120)]
    older = [loose(n, T0 - timedelta(days=2)) for n in range(2000, 2020)]
    for one in crowd + older:
        fake.put_loose_page(one)
    fake.cut_search(150)
    # The 20 older pages and 10 of the crowd; the first gave 48 of it, after the newer
    # pages and the two rows of databases.
    fake.end_search("ascending", 30)

    sweep(conn, fake, path, T0)

    assert set(in_pages(conn)) == ids(newer + crowd[:10] + crowd[72:] + older)
    st = state(conn)
    assert st["full_success_at"] is None and st["attempt_error"] is None
    assert st["success_at"] == db.stamp(T0)
    at = db.stamp(minute)
    assert f"from {at} to {at} may be unread" in st["full_error"]
    run = last_run(conn)
    assert (run["kind"], run["ok"], run["error"]) == ("full", 0, st["full_error"])


def test_edits_past_the_limit_made_while_the_sync_was_down_are_read(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    put_pages(fake, 250)
    sweep(conn, fake, path, T0)
    later = T0 + timedelta(days=3)
    edited = put_pages(fake, 200, until=later)
    fake.cut_search(150)

    sweep(conn, fake, path, later)

    stored = dict(conn.execute("SELECT id, last_edited_time FROM pages").fetchall())
    assert all(stored[one["id"]] == one["last_edited_time"] for one in edited)
    assert state(conn)["full_success_at"] == db.stamp(later)


@pytest.mark.parametrize(
    ("direction", "places"),
    [("descending", (10, 140)), ("ascending", (5, 60))],
    ids=["first search", "second search"],
)
def test_a_sweep_whose_search_is_out_of_order_is_not_whole(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, direction: str, places: tuple[int, int]
) -> None:
    """Where the ends met is told by the edit times: out of order they tell nothing."""
    put_pages(fake, 250)
    fake.cut_search(150)
    fake.muddle_search(direction, *places)

    sweep(conn, fake, path, T0)

    st = state(conn)
    assert st["success_at"] == db.stamp(T0) and st["full_success_at"] is None
    assert "not in the order of last_edited_time" in st["full_error"]
    assert st["attempt_error"] is None and last_run(conn)["ok"] == 0


NOT_MET = "whether the two met is not known"


@pytest.mark.parametrize("places", [(5, 200), (0, 251)], ids=["early", "at once"])
def test_a_second_search_past_the_end_of_the_first_with_no_page_of_it_is_not_whole(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, places: tuple[int, int]
) -> None:
    """A later page given too early ends it: pages before that one are not read, and
    what it gave does not show why."""
    made = put_pages(fake, 250)
    fake.cut_search(150)
    fake.muddle_search("ascending", *places)

    sweep(conn, fake, path, T0)

    st = state(conn)
    assert st["success_at"] == db.stamp(T0) and st["full_success_at"] is None
    assert NOT_MET in st["full_error"] and made[149]["last_edited_time"] in st["full_error"]
    assert st["attempt_error"] is None and last_run(conn)["ok"] == 0


@pytest.mark.parametrize("what", ["edited", "trashed"])
def test_a_sweep_whose_first_search_ended_at_a_page_changed_since_says_so(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, what: str
) -> None:
    """The second search has no page of that time to give. All are read, but nothing
    tells that from pages left out: the sweep is not whole, at no request more."""
    made = put_pages(fake, 250)
    fake.cut_search(150)

    def change() -> None:
        if directions(fake)[-1:] != ["ascending"]:
            return
        if what == "edited":
            fake.put_loose_page(loose(149, T0 + timedelta(minutes=1)))
        else:
            fake.trash(made[149]["id"])

    fake.slow("POST", change)

    sweep(conn, fake, path, T0)

    assert set(in_pages(conn)) == ids(made)
    st = state(conn)
    assert st["success_at"] == db.stamp(T0) and st["full_success_at"] is None
    assert st["attempt_error"] is None
    assert NOT_MET in st["full_error"] and made[149]["last_edited_time"] in st["full_error"]
    assert "not in the order" not in st["full_error"]
    run = last_run(conn)
    assert (run["kind"], run["ok"], run["error"]) == ("full", 0, st["full_error"])
    # Two pages of results from each end, and no page read by id.
    assert directions(fake) == ["descending"] * 2 + ["ascending"] * 2
    assert len(fake.requests) == 4


def test_a_cut_sweep_of_partial_pages_is_not_whole(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """A page the search gave without its edit time is read by id, later: its time is
    no word on the order of the search."""
    made = put_pages(fake, 10)
    fake.cut_search(8)
    fake.partial_search()

    sweep(conn, fake, path, T0)

    assert set(in_pages(conn)) == ids(made)
    st = state(conn)
    assert st["success_at"] == db.stamp(T0) and st["full_success_at"] is None


@pytest.mark.parametrize("place", [10, 210], ids=["first search", "second search"])
def test_a_page_edited_before_it_is_read_by_id_does_not_spoil_the_sweep(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, place: int
) -> None:
    made = put_pages(fake, 220)
    fake.cut_search(150)
    fake.partial_page(made[place]["id"])
    edited = loose(place, T0 + timedelta(minutes=1))
    fake.slow("GET", lambda: fake.put_loose_page(edited))

    sweep(conn, fake, path, T0)

    stored = dict(conn.execute("SELECT id, last_edited_time FROM pages").fetchall())
    assert stored[edited["id"]] == edited["last_edited_time"]
    assert set(in_pages(conn)) == ids(made)
    assert state(conn)["full_success_at"] == db.stamp(T0)


def test_a_page_edited_between_the_two_searches_comes_with_the_next_pass(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    made = put_pages(fake, 250)
    fake.cut_search(150)
    edited = loose(200, T0 + timedelta(minutes=1))

    def edit() -> None:
        if directions(fake) and directions(fake)[-1] == "ascending":
            fake.put_loose_page(edited)

    fake.slow("POST", edit)
    sweep(conn, fake, path, T0)
    assert made[200]["id"] not in in_pages(conn)

    fake.slow("POST", lambda: None)
    sweep(conn, fake, path, T0 + timedelta(minutes=2))

    row = conn.execute("SELECT last_edited_time FROM pages WHERE id = ?",
                       (edited["id"],)).fetchone()
    assert row is not None and row[0] == edited["last_edited_time"]


def test_a_sweep_with_a_gap_asks_by_id_about_the_pages_in_it(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    made = put_pages(fake, 12)
    sweep(conn, fake, path, T0)
    assert len(in_pages(conn)) == 12

    # Three from one end; one and the two rows of databases from the other.
    fake.cut_search(3)
    fake.trash(made[5]["id"])
    mark = len(fake.requests)
    later = T0 + timedelta(seconds=db.SWEEP_S)
    sweep(conn, fake, path, later)

    asked = {p.rsplit("/", 1)[1] for m, p, *_ in fake.requests[mark:] if m == "GET"}
    assert asked == ids(made[3:11])
    assert set(in_pages(conn)) == ids(made) - {made[5]["id"]}
    st = state(conn)
    assert st["full_success_at"] == db.stamp(T0) and st["success_at"] == db.stamp(later)


@pytest.mark.parametrize("failure", ["another reason", "no reason", "no has_more", "429"])
def test_a_sweep_not_read_to_its_end_leaves_the_mark_where_it_was(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, failure: str
) -> None:
    for n in range(150):
        fake.put_loose_page(loose(n, T0))
    if failure == "another reason":
        fake.cut_search(120, "something_else")
    elif failure == "no reason":
        fake.cut_search(120, None)
    else:
        fake.cut_search(120)
        if failure == "no has_more":
            fake.drop_has_more()
        else:
            fake.fail(r"/search$", 429, times=100, after=1)

    with pytest.raises(TroveError):
        sweep(conn, fake, path, T0)

    st = state(conn)
    assert st["success_at"] is None and st["full_success_at"] is None
    assert st["attempt_error"] and st["full_error"] == st["attempt_error"]
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 0)


@pytest.mark.parametrize("failure", ["another reason", "429"])
def test_a_failure_of_the_second_search_is_one_of_the_pass(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, failure: str
) -> None:
    made = put_pages(fake, 290)
    fake.cut_search(150)
    if failure == "429":
        fake.fail(r"/search$", 429, times=100, after=2)
    else:
        def other_reason() -> None:
            if directions(fake) and directions(fake)[-1] == "ascending":
                fake.cut_search(150, "something_else")

        fake.slow("POST", other_reason)

    with pytest.raises(TroveError):
        sweep(conn, fake, path, T0)

    st = state(conn)
    assert st["success_at"] is None and st["full_success_at"] is None
    assert st["attempt_error"] and st["full_error"] == st["attempt_error"]
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 0)
    assert ids(made[:150]) <= set(in_pages(conn))  # what was read stays


def test_a_cut_search_between_sweeps_that_reached_the_mark_is_enough(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    fake.put_loose_page(loose(1, T0 - timedelta(days=1)))
    sweep(conn, fake, path, T0)
    later = T0 + timedelta(minutes=10)
    for n in (10, 11):
        fake.put_loose_page(loose(n, later))
    fake.cut_search(3)
    mark = len(fake.requests)

    sweep(conn, fake, path, later)

    assert state(conn)["success_at"] == db.stamp(later)
    assert state(conn)["full_success_at"] == db.stamp(T0)
    assert directions(fake, mark) == ["descending"]
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("incremental", 1)


def test_a_cut_search_short_of_the_mark_goes_on_as_a_sweep(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    """The edits past the limit would be lost by moving the mark, and read on no later
    tick by leaving it: the pass has read all the first search gives, so it reads the
    other end too. One pass, one row of the journal, and the day counts from it."""
    caplog.set_level(logging.INFO, logger="trove.sync")
    put_pages(fake, 50, until=T0 - timedelta(days=1))
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    before = conn.execute("SELECT count(*) FROM sync_runs WHERE collection = ?",
                          (db.PAGES,)).fetchone()[0]

    clock.advance(600)
    edited = [loose(n, clock.now - timedelta(seconds=n - 100)) for n in range(100, 300)]
    for one in edited:
        fake.put_loose_page(one)
    fake.cut_search(150)
    assert runner.tick() == "incremental"

    assert ids(edited) <= set(in_pages(conn))
    st = state(conn)
    assert st["full_success_at"] == db.stamp(clock.now)
    assert (st["attempt_kind"], st["attempt_error"]) == ("full", None)
    assert conn.execute("SELECT count(*) FROM sync_runs WHERE collection = ?",
                        (db.PAGES,)).fetchone()[0] == before + 1
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 1)
    assert not [rec for rec in caplog.records
                if "pass failed" in rec.getMessage() or "recovered" in rec.getMessage()]

    clock.advance(15)
    mark = len(fake.requests)
    assert runner.tick() == "incremental"
    assert len(directions(fake, mark)) <= 2 and "ascending" not in directions(fake, mark)
    clock.advance(db.SWEEP_S - 15 - 1)
    runner.tick()
    sweeps = conn.execute("SELECT count(*) FROM sync_runs WHERE collection = ? "
                          "AND kind = 'full'", (db.PAGES,)).fetchone()[0]
    clock.advance(1)
    runner.tick()
    assert conn.execute("SELECT count(*) FROM sync_runs WHERE collection = ? "
                        "AND kind = 'full'", (db.PAGES,)).fetchone()[0] == sweeps + 1


@pytest.mark.parametrize("kind", ["incremental", "sweep", "became a sweep"])
def test_a_failed_attempt_on_the_pages_is_told_until_a_later_one_passes(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, kind: str
) -> None:
    put_pages(fake, 50, until=T0 - timedelta(days=1))
    sweep(conn, fake, path, T0)
    fake.fail(r"/search$", 500, times=3)  # every attempt of the client
    with pytest.raises(TroveError):
        sweep(conn, fake, path, T0 + timedelta(minutes=1))
    failed = state(conn)["attempt_error"]
    assert failed

    at = T0 + (timedelta(days=2) if kind == "sweep" else timedelta(minutes=2))
    if kind == "became a sweep":
        for n in range(100, 300):
            fake.put_loose_page(loose(n, at - timedelta(seconds=n - 100)))
        fake.cut_search(150)
    during: list[tuple[str, str, str | None]] = []

    def look() -> None:
        reader = sqlite3.connect(path)
        try:
            during.append(reader.execute(
                "SELECT attempt_at, attempt_kind, attempt_error FROM sync_state "
                "WHERE collection = ?", (db.PAGES,)).fetchone())
        finally:
            reader.close()

    fake.slow("POST", look)
    sweep(conn, fake, path, at)

    # An incremental attempt a minute after the one before is recorded to begin only once it
    # has rows to write: until then the one before it is told of.
    before = (db.stamp(T0 + timedelta(minutes=1)), "incremental", failed)
    swept = (db.stamp(at), "full", failed)
    assert list(dict.fromkeys(during)) == {
        "incremental": [before], "sweep": [swept], "became a sweep": [before, swept]}[kind]
    assert (state(conn)["attempt_kind"], state(conn)["attempt_error"]) == (
        "incremental" if kind == "incremental" else "full", None)


def test_a_cut_search_is_read_on_to_a_mark_past_its_first_page(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """Every page of a cut answer is marked incomplete, the first too: the walk goes
    on, and one that reaches the mark has read every edit since."""
    for n in range(150):
        fake.put_loose_page(loose(n, T0 - timedelta(days=1)))
    sweep(conn, fake, path, T0)
    later = T0 + timedelta(minutes=10)
    edited = [loose(n, later) for n in range(200, 320)]
    for one in edited:
        fake.put_loose_page(one)
    fake.cut_search(200)
    mark = len(fake.requests)

    sweep(conn, fake, path, later)

    assert {one["id"] for one in edited} <= set(in_pages(conn))
    assert searches(fake, mark, "page") == 2
    st = state(conn)
    assert st["success_at"] == db.stamp(later) and st["attempt_error"] is None
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("incremental", 1)


def test_the_end_of_a_cut_sweep_is_recorded_whole_or_not_at_all(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(5):
        fake.put_loose_page(loose(n, T0))
    fake.cut_search(3)

    def interrupted(*args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(write, "write_run", interrupted)
    with pytest.raises(KeyboardInterrupt):
        sweep(conn, fake, path, T0)
    st = state(conn)
    assert st["success_at"] is None and st["full_error"] is None


def test_a_failing_pass_of_pages_does_not_make_the_answers_stale(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    """`pages` is shown by its own block only: the envelope of status, describe and
    the rest is that of the databases."""
    put_pages(fake, 10)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.cut_search(3)
    clock.advance(db.SWEEP_S)
    runner.tick()
    assert last_run(conn)["kind"] == "full" and last_run(conn)["ok"] == 0
    clock.advance(60)
    runner.tick()  # the databases read up to now

    catalog = Catalog(settings_for(db_path=path), now=lambda: clock.now)
    try:
        tools = Tools(catalog)
        status = tools.inspect_sync()
        assert status["freshness"]["stale"] is False
        assert status["freshness"]["full_error"] is None
        assert "incomplete" in status["sync_state"][db.PAGES]["full_error"]
        described = tools.describe()
        assert described["freshness"]["stale"] is False
        assert described["collections"][db.PAGES]["freshness"]["full_error"] is not None
    finally:
        catalog.close()


def test_a_failed_sweep_waits_a_day_like_one_that_passed(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    """A sweep with a gap leaves `full_success_at`; the next is a day after it, not on
    every tick."""
    put_pages(fake, 10)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.cut_search(3)
    clock.advance(db.SWEEP_S)
    runner.tick()
    assert last_run(conn)["kind"] == "full" and last_run(conn)["ok"] == 0

    clock.advance(60)
    runner.tick()
    assert last_run(conn)["kind"] != "full"
    assert "incomplete" in state(conn)["full_error"]  # status still shows it

    clock.advance(db.SWEEP_S)
    runner.tick()
    assert last_run(conn)["kind"] == "full"


def test_a_first_sweep_that_failed_waits_and_holds_up_nothing(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    """With no mark at all, the pages have nothing to read from: until the next
    sweep is due, `full_interval_s` after it, a tick passes them by, without a
    request and without a sweep, and the databases keep their rhythm."""
    fake.put_loose_page(loose(1, T0))
    runner = runner_for(conn, fake, path, clock)
    runner.start()  # the data sources are found before the cut
    fake.cut_search(reason=None)  # not the result limit: the sweep fails
    assert runner.tick() == "full"
    assert last_run(conn)["kind"] == "full" and last_run(conn)["ok"] == 0
    assert state(conn)["success_at"] is None and state(conn)["full_success_at"] is None

    clock.advance(600)  # within full_interval_s: a full tick now is the pages' doing
    runs = conn.execute("SELECT count(*) FROM sync_runs WHERE collection = ?",
                        (db.PAGES,)).fetchone()[0]
    assert runner.tick() == "incremental"  # the pages hold no tick full
    assert conn.execute("SELECT count(*) FROM sync_runs WHERE collection = ?",
                        (db.PAGES,)).fetchone()[0] == runs
    assert "incomplete" in state(conn)["full_error"]

    clock.advance(settings_for(db_path=path).sync.full_interval_s - 600)
    runner.tick()
    assert conn.execute("SELECT count(*) FROM sync_runs WHERE collection = ?",
                        (db.PAGES,)).fetchone()[0] == runs + 1
    assert last_run(conn)["kind"] == "full"


def test_while_no_sweep_has_passed_the_pages_stay_stale(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A first sweep that failed leaves the pages unread until the next is due, up to
    an hour: till then every answer says why, and the log does not call them recovered.
    The ticks between make no request and write no journal row."""
    caplog.set_level(logging.INFO, logger="trove.sync")
    fake.put_loose_page(loose(1, T0))
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    fake.cut_search(reason=None)  # not the result limit: the sweep fails
    assert runner.tick() == "full"

    clock.advance(600)  # within full_interval_s: no discovery searches either
    runs = conn.execute("SELECT count(*) FROM sync_runs WHERE collection = ?",
                        (db.PAGES,)).fetchone()[0]
    mark = len(fake.requests)
    caplog.clear()
    assert runner.tick() == "incremental"
    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith(db.PAGES)]
    assert "no sweep" in line and "recovered" not in line
    catalog = Catalog(settings_for(db_path=path), now=lambda: clock.now)
    try:
        said = Tools(catalog).describe()["collections"][db.PAGES]["freshness"]
    finally:
        catalog.close()
    assert said["stale"] and said["full_error"] and said["full_error"] in said["warning"]
    assert not [r for r in fake.requests[mark:] if "/search" in r[1]]
    assert conn.execute("SELECT count(*) FROM sync_runs WHERE collection = ?",
                        (db.PAGES,)).fetchone()[0] == runs


def test_a_sweep_the_network_broke_is_tried_again_after_full_interval_s(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A sweep that failed on its way (the network, 5xx, 429) is no sweep that read
    the list: it is due again `full_interval_s` after it began, not a day after,
    and so after a restart too, for the day is counted from the journal."""
    caplog.set_level(logging.INFO, logger="trove.sync")
    put_pages(fake, 3)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    clock.advance(db.SWEEP_S)
    # The search of the discovery goes through; the pages' sweep finds the network down.
    fake.fail(r"/search$", 500, times=3, after=1)
    assert runner.tick() == "full"
    failed = last_run(conn)
    assert (failed["kind"], failed["ok"]) == ("full", 0)
    assert failed["error"].startswith("Notion is unavailable")
    assert [rec.getMessage() for rec in caplog.records
            if rec.levelno == logging.WARNING and rec.getMessage().startswith("pages:")] == [
        "pages: full pass failed: Notion is unavailable: HTTP 500"]

    clock.advance(60)
    runner.tick()
    assert last_run(conn)["kind"] != "full"

    interval = settings_for(db_path=path).sync.full_interval_s
    clock.advance(interval - 60)
    restarted = runner_for(conn, fake, path, clock)
    restarted.start()
    caplog.clear()
    restarted.tick()
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 1)
    assert state(conn)["full_error"] is None
    done = [rec.getMessage() for rec in caplog.records
            if rec.levelno == logging.INFO and rec.getMessage().startswith("pages: full pass")]
    assert len(done) == 1 and done[0].startswith("pages: full pass done in ")
    assert done[0].endswith(f", {last_run(conn)['requests']} requests")


def test_a_sweep_that_keeps_failing_for_the_moment_waits_longer_each_time(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """Each sweep in a row that the network, 5xx or 429 broke waits twice as long as the
    one before, from `full_interval_s` up to a day: a listing broken halfway is not sent
    every `full_interval_s` while Notion is down. The wait is read from the journal, so a
    restart keeps it; a sweep that passes brings it back to `full_interval_s`."""
    put_pages(fake, 3)
    sweep(conn, fake, path, T0)
    interval = settings_for(db_path=path).sync.full_interval_s

    def fails(at: datetime) -> None:
        fake.fail(r"/search$", 500, times=100)
        with pytest.raises(NotionUnavailable):
            sweep(conn, fake, path, at)
        fake.clear_failures()
        assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 0)

    def sweeps() -> int:
        return conn.execute("SELECT count(*) FROM sync_runs WHERE collection = ?"
                            " AND kind = 'full'", (db.PAGES,)).fetchone()[0]

    def waits_for(at: datetime, wait: float) -> None:
        # Not due a second before: the pass is no sweep. The journal folds an idle
        # pass into the hour's row, so the sweeps are counted.
        before = sweeps()
        sweep(conn, fake, path, at + timedelta(seconds=wait - 1))
        assert sweeps() == before

    at = T0 + timedelta(seconds=db.SWEEP_S)
    fails(at)
    waits = []
    for n in range(8):
        wait = min(interval * 2 ** n, db.SWEEP_S)
        waits.append(wait)
        waits_for(at, wait)
        at += timedelta(seconds=wait)
        fails(at)
    assert waits[:3] == [interval, 2 * interval, 4 * interval]
    assert waits[-1] == db.SWEEP_S

    waits_for(at, db.SWEEP_S)
    at += timedelta(seconds=db.SWEEP_S)
    sweep(conn, fake, path, at)
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 1)

    at += timedelta(seconds=db.SWEEP_S)
    fails(at)
    waits_for(at, interval)
    at += timedelta(seconds=interval)
    fails(at)
    # A stop is no failure of Notion's: the row ends at it, and a failure after it
    # waits `full_interval_s` again.
    at += timedelta(seconds=2 * interval)
    stop = threading.Event()
    stop.set()
    with pytest.raises(Stopped):
        _sweep_with(conn, NotionClient("t", version=NOTION_VERSION, base_url=fake.base_url,
                                       sleep=lambda s: None, stop=stop), path, at)
    waits_for(at, interval)
    at += timedelta(seconds=interval)
    fails(at)
    waits_for(at, interval)
    sweep(conn, fake, path, at + timedelta(seconds=interval))
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 1)


@pytest.mark.parametrize("status", [400, 500])
def test_while_no_sweep_has_passed_a_failed_one_is_tried_again_within_the_hour(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, status: int
) -> None:
    """Before the first sweep passes the pages are not read at all (`NoSweepYet`):
    whatever broke the last one, a refusal too, the next is
    due `full_interval_s` after it, twice as long after each failed one before it in a
    row, an hour at most, not a day. Once one passes, the waits are those of any sweep."""
    put_pages(fake, 3)
    interval = settings_for(db_path=path).sync.full_interval_s
    assert interval * 4 == outside.FIRST_SWEEP_MAX_S == 3600

    def sweeps() -> int:
        return conn.execute("SELECT count(*) FROM sync_runs WHERE collection = ?"
                            " AND kind = 'full'", (db.PAGES,)).fetchone()[0]

    def fails(at: datetime, with_status: int = status) -> None:
        before = sweeps()
        fake.fail(r"/search$", with_status, times=100)
        with pytest.raises((NotionHTTPError, NotionUnavailable)):
            sweep(conn, fake, path, at)
        fake.clear_failures()
        assert sweeps() == before + 1
        assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 0)

    def waits_for(at: datetime, wait: float) -> None:
        before = sweeps()
        with pytest.raises(outside.NoSweepYet):
            sweep(conn, fake, path, at + timedelta(seconds=wait - 1))
        assert sweeps() == before

    at = T0
    fails(at)
    waits = []
    for n in range(5):
        wait = min(interval * 2 ** n, 3600)
        waits.append(wait)
        waits_for(at, wait)
        at += timedelta(seconds=wait)
        fails(at)
    assert waits == [interval, 2 * interval, 3600, 3600, 3600]

    at += timedelta(seconds=3600)
    sweep(conn, fake, path, at)
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 1)

    # A sweep has passed: a refusal waits a day again, the pages read from the mark.
    at += timedelta(seconds=db.SWEEP_S)
    fails(at, 400)
    sweep(conn, fake, path, at + timedelta(seconds=db.SWEEP_S - 1))
    assert last_run(conn)["kind"] != "full"
    sweep(conn, fake, path, at + timedelta(seconds=db.SWEEP_S))
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 1)


def test_a_failed_sweep_waits_full_interval_s_where_that_is_longer_than_a_day(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """The day is a cap on the doubling, not on `full_interval_s` itself."""
    put_pages(fake, 3)
    settings = settings_for(db_path=path)
    interval = 2 * db.SWEEP_S
    settings = dataclasses.replace(
        settings, sync=dataclasses.replace(settings.sync, full_interval_s=interval))
    pages = sources.named(conn, settings, db.PAGES)
    assert pages is not None

    def full_rows() -> int:
        return conn.execute("SELECT count(*) FROM sync_runs WHERE collection = ?"
                            " AND kind = 'full'", (db.PAGES,)).fetchone()[0]

    outside.outside_pass(conn, client_for(fake), settings, pages, db.stamp(T0))
    failed_at = T0 + timedelta(seconds=db.SWEEP_S)
    fake.fail(r"/search$", 500, times=100)
    with pytest.raises(NotionUnavailable):
        outside.outside_pass(conn, client_for(fake), settings, pages, db.stamp(failed_at))
    fake.clear_failures()
    before = full_rows()
    outside.outside_pass(conn, client_for(fake), settings, pages,
                         db.stamp(failed_at + timedelta(seconds=interval - 1)))
    assert full_rows() == before
    outside.outside_pass(conn, client_for(fake), settings, pages,
                         db.stamp(failed_at + timedelta(seconds=interval)))
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 1)


def _sweep_with(conn: sqlite3.Connection, client: NotionClient, path: Path, at: datetime) -> None:
    settings = settings_for(db_path=path)
    pages = sources.named(conn, settings, db.PAGES)
    assert pages is not None
    outside.outside_pass(conn, client, settings, pages, db.stamp(at))


@pytest.mark.parametrize("status", [400, 404])
def test_a_sweep_notion_refuses_waits_a_day(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, status: int
) -> None:
    """A refusal would come again at once: the next sweep is a day after, not
    `full_interval_s` after, as after a failure of the moment."""
    put_pages(fake, 3)
    sweep(conn, fake, path, T0)
    failed_at = T0 + timedelta(seconds=db.SWEEP_S)
    fake.fail(r"/search$", status, times=1)
    with pytest.raises(NotionHTTPError):
        sweep(conn, fake, path, failed_at)
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 0)

    interval = settings_for(db_path=path).sync.full_interval_s
    sweep(conn, fake, path, failed_at + timedelta(seconds=interval))
    assert last_run(conn)["kind"] != "full"
    sweep(conn, fake, path, failed_at + timedelta(seconds=db.SWEEP_S))
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 1)


def test_a_sweep_a_stop_cut_short_is_tried_again_after_full_interval_s(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """A stop read no list: with a restart every day, a sweep waiting a day after
    one would never come."""
    put_pages(fake, 3)
    sweep(conn, fake, path, T0)
    stopped_at = T0 + timedelta(seconds=db.SWEEP_S)
    stop = threading.Event()
    stop.set()
    stopping = NotionClient("t", version=NOTION_VERSION, base_url=fake.base_url,
                            sleep=lambda s: None, stop=stop)
    with pytest.raises(Stopped):
        _sweep_with(conn, stopping, path, stopped_at)
    assert (last_run(conn)["kind"], last_run(conn)["error"]) == ("full", STOPPED)

    interval = settings_for(db_path=path).sync.full_interval_s
    sweep(conn, fake, path, stopped_at + timedelta(seconds=interval - 1))
    assert last_run(conn)["kind"] != "full"
    sweep(conn, fake, path, stopped_at + timedelta(seconds=interval))
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 1)


def test_the_journal_names_the_kind_of_the_pages_own_pass(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The pages keep a rhythm of their own: in a full tick their pass between sweeps
    is an incremental one, and the journal says so, not the kind of the tick."""
    put_pages(fake, 3)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    clock.advance(settings_for(db_path=path).sync.full_interval_s)
    caplog.set_level(logging.WARNING, logger="trove.sync")
    fake.fail(r"/search$", 500, times=3, after=1)
    assert runner.tick() == "full"
    assert last_run(conn)["kind"] == "incremental"
    assert [rec.getMessage() for rec in caplog.records
            if rec.getMessage().startswith("pages:")] == [
        "pages: incremental pass failed: Notion is unavailable: HTTP 500"]


def test_a_full_pass_of_a_database_that_passed_is_journaled(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="trove.sync")
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    lines = [rec.getMessage() for rec in caplog.records if " full pass done in " in rec.getMessage()]
    names = {line.split(":")[0] for line in lines}
    known = {s.name for s in sources.known(conn, settings_for(db_path=path))}
    assert names == known
    for line in lines:
        name = line.split(":")[0]
        requests = conn.execute(
            "SELECT requests FROM sync_runs WHERE collection = ? AND kind = 'full'", (name,)
        ).fetchone()[0]
        assert line.endswith(f", {requests} requests")


# -- pages that went: a sweep once a day -------------------------------------------


def test_a_trashed_page_stays_until_the_daily_sweep_then_goes(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    gone = loose(1, T0)
    fake.put_loose_page(gone)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.trash(gone["id"])

    clock.advance(1000)  # past full_interval_s: a full tick, but no sweep yet
    assert runner.tick() == "full"
    assert in_pages(conn) == [gone["id"]]

    clock.advance(86400)
    runner.tick()
    assert in_pages(conn) == []


def test_a_page_moved_into_a_database_leaves_pages_at_the_sweep(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    moved = loose(1, T0)
    fake.put_loose_page(moved)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    assert set(in_pages(conn)) == {moved["id"]}
    fake.set_parent(moved["id"], {"type": "data_source_id", "data_source_id": DS_A})
    fake.hide(moved["id"])  # search has not seen the move yet

    clock.advance(86400 + 1000)
    runner.tick()
    assert in_pages(conn) == []


def test_a_page_moved_into_a_wiki_database_leaves_pages_at_the_sweep(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """Notion names the parent of a row of a wiki database by the database, and the
    sync need not read that one: the page is outside databases no more. The page
    under it stays."""
    moved, child = loose(1, T0), loose(2, T0)
    fake.put_loose_page(moved)
    fake.put_loose_page(child, under(moved["id"]))
    sweep(conn, fake, path, T0)
    assert in_pages(conn) == sorted([moved["id"], child["id"]])
    fake.set_parent(moved["id"], {"type": "database_id", "database_id": database_of(DS_NEW)})

    sweep(conn, fake, path, T0 + timedelta(days=1, seconds=1000))

    assert in_pages(conn) == [child["id"]]
    assert last_run(conn)["pages_gone"] == 1


def turned_into_a_wiki(fake: FakeNotion, page_id: str, ds_id: str) -> None:
    """The page is a wiki database now, its id the same: search lists it no more, a
    read of it as a page is refused with a 400, and as a block it is a database."""
    fake.delete(page_id)
    fake.add_source(ds_id, {"title": title("Handbook"), "properties": {
        "Name": {"id": "title", "name": "Name", "type": "title", "title": {}}}},
        database_id=page_id)
    fake.fail(rf"^/v1/pages/{page_id}$", 400, times=100, code="validation_error")


def test_a_page_turned_into_a_wiki_database_leaves_pages_at_the_sweep(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    turned, other = loose(1, T0), loose(2, T0)
    fake.put_loose_page(turned)
    fake.put_loose_page(other)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    assert in_pages(conn) == sorted([turned["id"], other["id"]])
    turned_into_a_wiki(fake, turned["id"], DS_C)
    fake.put_page(DS_C, page(7))

    clock.advance(86400 + 1000)
    runner.tick()

    assert in_pages(conn) == [other["id"]]
    assert last_run(conn)["gone_unchecked"] == 0
    rows = conn.execute("SELECT id, gone_at FROM pages WHERE data_source_id = ?", (DS_C,))
    assert [tuple(r) for r in rows] == [(page(7)["id"], None)]


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500])
def test_a_page_refused_whose_kind_cannot_be_read_stays_until_it_can(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, status: int
) -> None:
    """A 400 for the page alone is no proof that it is a database: Notion has to say so."""
    turned, other = loose(1, T0), loose(2, T0)
    fake.put_loose_page(turned)
    fake.put_loose_page(other)
    sweep(conn, fake, path, T0)
    turned_into_a_wiki(fake, turned["id"], DS_C)
    fake.fail(rf"^/v1/blocks/{turned['id']}$", status, times=100)

    sweep(conn, fake, path, T0 + timedelta(days=1, seconds=1000))
    assert in_pages(conn) == sorted([turned["id"], other["id"]])
    assert last_run(conn)["gone_unchecked"] == 1

    fake.clear_failures()
    fake.fail(rf"^/v1/pages/{turned['id']}$", 400, times=100, code="validation_error")
    sweep(conn, fake, path, T0 + timedelta(days=2, seconds=2000))
    assert in_pages(conn) == [other["id"]]


def asked(fake: FakeNotion, kind: str, among: set[str], mark: int) -> list[str]:
    """Which of `among` were read by id as `kind` (pages or blocks) since request
    `mark`, a read sent again counted once."""
    found = [p.rpartition("/")[2] for m, p, _b, _h in fake.requests[mark:]
             if m == "GET" and p.startswith(f"/v1/{kind}/")]
    return list(dict.fromkeys(i for i in found if i in among))


@pytest.mark.parametrize(("status", "code"), [
    (403, "restricted_resource"), (400, "invalid_request"), (422, "validation_error"),
])
def test_only_a_400_validation_error_has_a_page_read_as_a_block(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, status: int, code: str
) -> None:
    turned = loose(1, T0)
    fake.put_loose_page(turned)
    sweep(conn, fake, path, T0)
    turned_into_a_wiki(fake, turned["id"], DS_C)
    fake.clear_failures()
    fake.fail(rf"^/v1/pages/{turned['id']}$", status, times=100, code=code)
    mark = len(fake.requests)

    sweep(conn, fake, path, T0 + timedelta(days=1, seconds=1000))

    assert in_pages(conn) == [turned["id"]]
    assert asked(fake, "blocks", {turned["id"]}, mark) == []


@pytest.mark.parametrize("block", [
    {"id": loose(1, T0)["id"], "type": "child_page"},
    {"id": loose(2, T0)["id"], "type": "child_database"},
    {"id": loose(1, T0)["id"]},
    {"type": "child_database"},
    {"id": 7, "type": "child_database"},
])
def test_a_block_that_does_not_say_the_page_is_a_database_leaves_it(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, block: dict
) -> None:
    turned = loose(1, T0)
    fake.put_loose_page(turned)
    sweep(conn, fake, path, T0)
    turned_into_a_wiki(fake, turned["id"], DS_C)
    fake.fail(rf"^/v1/blocks/{turned['id']}$", 200, times=100, raw=json.dumps(block).encode())
    mark = len(fake.requests)

    sweep(conn, fake, path, T0 + timedelta(days=1, seconds=1000))

    assert asked(fake, "blocks", {turned["id"]}, mark) == [turned["id"]]
    assert in_pages(conn) == [turned["id"]]
    assert last_run(conn)["gone_unchecked"] == 1


@pytest.mark.parametrize(("status", "read"), [(401, 1), (429, 1), (500, 2), (403, 2)])
def test_a_read_of_the_block_that_fails_for_every_page_stops_the_checks(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, status: int, read: int
) -> None:
    """As the same failure of the read of the page does; a refusal of the block
    alone (403) has the next page checked, and so has a 5xx, until as many were not
    served as end the checks (`passes.UNSERVED_MAX`)."""
    turned = ids([loose(1, T0), loose(2, T0)])
    for n in (1, 2):
        fake.put_loose_page(loose(n, T0))
    sweep(conn, fake, path, T0)
    for one, ds_id in zip(sorted(turned), (DS_C, DS_NEW), strict=True):
        turned_into_a_wiki(fake, one, ds_id)
    fake.fail(r"^/v1/blocks/", status, times=100)
    mark = len(fake.requests)

    sweep(conn, fake, path, T0 + timedelta(days=1, seconds=1000))

    assert len(asked(fake, "blocks", turned, mark)) == read
    assert set(in_pages(conn)) == turned
    assert last_run(conn)["gone_unchecked"] == 2


def test_pages_turned_into_databases_in_a_row_are_no_refusals(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    turned = ids(put_pages(fake, REFUSALS_IN_A_ROW + 2))
    sweep(conn, fake, path, T0)
    for n, one in enumerate(sorted(turned)):
        turned_into_a_wiki(fake, one, f"00000000-0000-4000-8000-000000000e{n:02d}")
    caplog.set_level(logging.WARNING, logger="trove.sync")
    mark = len(fake.requests)

    sweep(conn, fake, path, T0 + timedelta(days=1, seconds=1000))

    assert in_pages(conn) == []
    run = last_run(conn)
    assert (run["pages_gone"], run["gone_unchecked"]) == (len(turned), 0)
    by_id = [p for m, p, _b, _h in fake.requests[mark:] if m == "GET"]
    assert len(by_id) == 2 * len(turned)  # the page and its block, no more
    assert caplog.records == []


def test_refusals_in_a_row_that_are_no_databases_still_stop_the_checks(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    refused = ids(put_pages(fake, REFUSALS_IN_A_ROW + 2))
    sweep(conn, fake, path, T0)
    for one in refused:
        fake.unsearchable(one)
    fake.fail(r"^/v1/(pages|blocks)/", 400, times=100, code="validation_error")
    mark = len(fake.requests)

    sweep(conn, fake, path, T0 + timedelta(days=1, seconds=1000))

    assert set(in_pages(conn)) == refused
    assert len(asked(fake, "pages", refused, mark)) == REFUSALS_IN_A_ROW
    assert len(asked(fake, "blocks", refused, mark)) == REFUSALS_IN_A_ROW
    assert last_run(conn)["gone_unchecked"] == len(refused)


def test_a_row_of_a_database_turned_into_a_database_leaves_its_collection(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    turned, kept = page(1)["id"], page(3)["id"]
    fake.put_page(DS_A, page(3))
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    turned_into_a_wiki(fake, turned, DS_C)
    fake.put_page(DS_C, page(7))

    clock.advance(1000)
    assert runner.tick() == "full"

    live = {tuple(r) for r in conn.execute(
        "SELECT id, data_source_id FROM pages WHERE gone_at IS NULL")}
    assert live == {(kept, DS_A), (page(2)["id"], DS_B), (page(7)["id"], DS_C)}


def renamed(page: dict, name: str, edited: datetime) -> dict:
    """The page under another title, edited at `edited`."""
    return {**page, "last_edited_time": db.stamp(edited),
            "properties": {"title": {"id": "title", "type": "title", "title": title(name)}}}


def title_of(conn: sqlite3.Connection, page_id: str) -> str:
    props = json.loads(conn.execute(
        "SELECT props_json FROM pages WHERE id = ?", (page_id,)).fetchone()[0])
    return props["title"]["title"][0]["plain_text"]


def reads_of(fake: FakeNotion, page_id: str, mark: int) -> list[str]:
    """The requests that read the id as a page or a block since `mark`, each counted."""
    return [p for m, p, _b, _h in fake.requests[mark:]
            if m == "GET" and p in (f"/v1/pages/{page_id}", f"/v1/blocks/{page_id}")]


def test_a_page_under_a_page_turned_into_a_wiki_database_keeps_its_edits(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """A database is not in the trash: what stands under its id is written, by a
    pass between sweeps and by a sweep, as under a page Notion answers 404 for."""
    turned, child = loose(1, T0), loose(2, T0)
    fake.put_loose_page(turned)
    fake.put_loose_page(child, under(turned["id"]))
    sweep(conn, fake, path, T0)
    turned_into_a_wiki(fake, turned["id"], DS_C)
    day = T0 + timedelta(days=1, seconds=1000)
    sweep(conn, fake, path, day)
    assert in_pages(conn) == [child["id"]]

    for name, at, kind in (("Between", day + timedelta(minutes=5), "incremental"),
                           ("At a sweep", day + timedelta(days=1, minutes=5), "full")):
        fake.put_loose_page(renamed(child, name, at), under(turned["id"]))
        mark = len(fake.requests)
        sweep(conn, fake, path, at)
        assert last_run(conn)["kind"] == kind
        assert title_of(conn, child["id"]) == name
        assert in_pages(conn) == [child["id"]]
        assert reads_of(fake, turned["id"], mark) == [
            f"/v1/pages/{turned['id']}", f"/v1/blocks/{turned['id']}"]


def test_a_page_under_a_wiki_database_in_the_trash_goes_with_it_and_comes_back(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """The block that says the page is a database says whether it is in the trash: what
    stands under it is as under a page in the trash, at no more requests."""
    turned, child = loose(1, T0), loose(2, T0)
    fake.put_loose_page(turned)
    fake.put_loose_page(child, under(turned["id"]))
    sweep(conn, fake, path, T0)
    turned_into_a_wiki(fake, turned["id"], DS_C)
    day = T0 + timedelta(days=1, seconds=1000)
    sweep(conn, fake, path, day)
    assert in_pages(conn) == [child["id"]]
    reads = [f"/v1/pages/{turned['id']}", f"/v1/blocks/{turned['id']}"]

    for trashed, live in ((True, []), (False, [child["id"]])):
        fake.database(turned["id"])["in_trash"] = trashed
        day += timedelta(days=1, seconds=1000)
        fake.put_loose_page(renamed(child, f"Trashed {trashed}", day), under(turned["id"]))
        mark = len(fake.requests)
        sweep(conn, fake, path, day)
        assert in_pages(conn) == live
        assert reads_of(fake, turned["id"], mark) == reads


def test_a_page_turned_into_a_database_in_the_trash_takes_the_pages_under_it(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """In the sweep that finds it to be a database, too."""
    turned, child = loose(1, T0), loose(2, T0)
    fake.put_loose_page(turned)
    fake.put_loose_page(child, under(turned["id"]))
    sweep(conn, fake, path, T0)
    turned_into_a_wiki(fake, turned["id"], DS_C)
    fake.database(turned["id"])["in_trash"] = True

    sweep(conn, fake, path, T0 + timedelta(days=1, seconds=1000))

    assert in_pages(conn) == []


def refused_partial(fake: FakeNotion, count: int) -> list[str]:
    """Pages search lists in part, each refused for itself when it is read by id."""
    made = [loose(50 + n, T0 + timedelta(hours=1, minutes=-n)) for n in range(count)]
    for one in made:
        fake.put_loose_page(one)
        fake.partial_page(one["id"])
        fake.fail(rf"^/v1/pages/{one['id']}$", 400, times=100, code="invalid_request")
    return [one["id"] for one in made]


def test_a_page_turned_into_a_database_shows_that_notion_serves_pages(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """Refusals alike in a row have a page known to be there read: that it is a
    database now is an answer about it, and the pages are read on."""
    turned = loose(1, T0)
    fake.put_loose_page(turned)
    sweep(conn, fake, path, T0)
    turned_into_a_wiki(fake, turned["id"], DS_C)
    refused = refused_partial(fake, REFUSALS_IN_A_ROW + 1)
    mark = len(fake.requests)

    sweep(conn, fake, path, T0 + timedelta(days=1, seconds=1000))

    assert asked(fake, "pages", set(refused), mark) == refused
    assert state(conn)["full_error"] is None
    assert in_pages(conn) == []


def test_a_known_page_notion_serves_is_read_once_and_not_as_a_block(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    known = loose(1, T0)
    fake.put_loose_page(known)
    sweep(conn, fake, path, T0)
    refused_partial(fake, REFUSALS_IN_A_ROW)
    mark = len(fake.requests)

    sweep(conn, fake, path, T0 + timedelta(days=1, seconds=1000))

    assert reads_of(fake, known["id"], mark) == [f"/v1/pages/{known['id']}"]
    assert [p for _m, p, _b, _h in fake.requests[mark:] if p.startswith("/v1/blocks/")] == []


@pytest.mark.parametrize("status", [400, 401, 403, 500])
def test_a_known_page_refused_that_is_not_shown_to_be_a_database_stops_the_reads(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, status: int
) -> None:
    turned = loose(1, T0)
    fake.put_loose_page(turned)
    sweep(conn, fake, path, T0)
    turned_into_a_wiki(fake, turned["id"], DS_C)
    fake.fail(r"^/v1/blocks/", status, times=100)
    refused = refused_partial(fake, REFUSALS_IN_A_ROW + 1)
    mark = len(fake.requests)

    with pytest.raises(NotionHTTPError):
        sweep(conn, fake, path, T0 + timedelta(days=1, seconds=1000))

    assert asked(fake, "pages", set(refused), mark) == refused[:REFUSALS_IN_A_ROW]


def test_a_page_search_lists_in_part_that_is_a_database_now_leaves_at_the_sweep(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """Passed over where search lists it, with no read of it as a block there: it is met
    by none of the reads, so the sweep's check by id takes it."""
    turned, other = loose(1, T0), loose(2, T0)
    fake.put_loose_page(turned)
    fake.put_loose_page(other)
    sweep(conn, fake, path, T0)
    turned_into_a_wiki(fake, turned["id"], DS_C)
    fake.put_loose_page(turned)  # search has not seen the change yet
    fake.partial_page(turned["id"])
    block = {"id": turned["id"], "type": "child_database"}
    fake.fail(rf"^/v1/blocks/{turned['id']}$", 200, times=100, raw=json.dumps(block).encode())
    mark = len(fake.requests)

    sweep(conn, fake, path, T0 + timedelta(days=1, seconds=1000))

    assert in_pages(conn) == [other["id"]]
    assert reads_of(fake, turned["id"], mark).count(f"/v1/blocks/{turned['id']}") == 1


def test_a_page_the_sweep_found_to_be_a_database_is_not_read_again_for_the_pages_under_it(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    turned, child = loose(1, T0), loose(2, T0)
    fake.put_loose_page(turned)
    fake.put_loose_page(child, under(turned["id"]))
    sweep(conn, fake, path, T0)
    turned_into_a_wiki(fake, turned["id"], DS_C)
    mark = len(fake.requests)

    sweep(conn, fake, path, T0 + timedelta(days=1, seconds=1000))

    assert in_pages(conn) == [child["id"]]
    assert reads_of(fake, turned["id"], mark) == [
        f"/v1/pages/{turned['id']}", f"/v1/blocks/{turned['id']}"]


def test_a_page_turned_into_a_database_ends_a_row_of_refusals(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """It is an answer for a page: the refusals on both sides of it are not in a row."""
    at = T0 + timedelta(days=1, seconds=1000)
    checked = sorted(ids(put_pages(fake, REFUSALS_IN_A_ROW + 2)), key=lambda i: hashlib.sha256(
        (db.stamp(at) + i).encode()).hexdigest())  # the order the sweep checks them in
    sweep(conn, fake, path, T0)
    turned = checked[REFUSALS_IN_A_ROW - 1]
    for one in checked:
        if one == turned:
            turned_into_a_wiki(fake, one, DS_C)
        else:
            fake.unsearchable(one)
            fake.fail(rf"^/v1/pages/{one}$", 400, times=100, code="invalid_request")
    mark = len(fake.requests)

    sweep(conn, fake, path, at)

    assert asked(fake, "pages", set(checked), mark) == checked
    assert in_pages(conn) == sorted(set(checked) - {turned})
    assert last_run(conn)["gone_unchecked"] == len(checked) - 1


def tops_gone(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, count: int
) -> tuple[list[str], list[str]]:
    """The ids of pages in the trash and of the page under each, all marked gone, in
    the order search lists the pages under them."""
    tops = [loose(n, T0 - timedelta(minutes=n)) for n in range(1, count + 1)]
    children = [loose(50 + n, T0 - timedelta(minutes=n)) for n in range(1, count + 1)]
    for top, child in zip(tops, children, strict=True):
        fake.put_loose_page(top)
        fake.put_loose_page(child, under(top["id"]))
    sweep(conn, fake, path, T0)
    for top in tops:
        fake.trash(top["id"])
    sweep(conn, fake, path, T0 + timedelta(days=1, seconds=1000))
    assert in_pages(conn) == []
    return [p["id"] for p in tops], [p["id"] for p in children]


TWO_DAYS = timedelta(days=2, seconds=2000)


@pytest.mark.parametrize(("status", "read"), [(401, 1), (429, 1), (500, 1), (403, 2)])
def test_a_page_above_whose_kind_cannot_be_read_leaves_the_pages_under_it_as_they_are(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, status: int, read: int
) -> None:
    """A read of the block that fails for every page stops the reads of the pages
    above, as the same failure of the read of the page does; a refusal of the block
    alone (403) does not."""
    tops, _ = tops_gone(conn, fake, path, 2)
    for one, ds_id in zip(tops, (DS_C, DS_NEW), strict=True):
        turned_into_a_wiki(fake, one, ds_id)
    fake.fail(r"^/v1/blocks/", status, times=100)
    mark = len(fake.requests)

    sweep(conn, fake, path, T0 + TWO_DAYS)

    assert len(asked(fake, "pages", set(tops), mark)) == read
    assert in_pages(conn) == []


def test_the_read_of_a_page_above_as_a_block_counts_against_gone_check_max(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    tops, children = tops_gone(conn, fake, path, 2)
    for one, ds_id in zip(tops, (DS_C, DS_NEW), strict=True):
        turned_into_a_wiki(fake, one, ds_id)
    settings = with_gone_check_max(path, 2)
    pages = sources.named(conn, settings, db.PAGES)
    assert pages is not None
    mark = len(fake.requests)

    outside.outside_pass(conn, client_for(fake), settings, pages, db.stamp(T0 + TWO_DAYS))

    assert asked(fake, "pages", set(tops), mark) == tops[:1]  # the page and its block: two
    assert in_pages(conn) == children[:1]


def test_a_page_above_turned_into_a_database_ends_a_row_of_refusals(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    tops, children = tops_gone(conn, fake, path, REFUSALS_IN_A_ROW + 2)
    turned = REFUSALS_IN_A_ROW - 1
    for n, one in enumerate(tops):
        if n == turned:
            turned_into_a_wiki(fake, one, DS_C)
        else:
            fake.fail(rf"^/v1/pages/{one}$", 400, times=100, code="invalid_request")
    mark = len(fake.requests)

    sweep(conn, fake, path, T0 + TWO_DAYS)

    assert asked(fake, "pages", set(tops), mark) == tops
    assert in_pages(conn) == [children[turned]]


def test_a_sweep_keeps_a_page_search_missed_but_notion_still_has(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    kept = loose(1, T0)
    fake.put_loose_page(kept)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.unsearchable(kept["id"])

    clock.advance(86400 + 1000)
    runner.tick()
    assert in_pages(conn) == [kept["id"]]


def test_a_sweep_leaves_a_page_restored_while_it_was_checked(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    restored = loose(1, T0)
    fake.put_loose_page(restored)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.trash(restored["id"])
    settings = settings_for(db_path=path)
    pages = sources.named(conn, settings, db.PAGES)
    assert pages is not None
    client = client_for(fake)
    restored_while_checked(conn, client, fake, pages, restored["id"])

    counters = outside.outside_pass(conn, client, settings, pages,
                                    db.stamp(T0 + timedelta(days=1, seconds=1000)))

    assert in_pages(conn) == [restored["id"]]
    assert counters.pages_gone == 0


# -- pages under a page that went -------------------------------------------------
#
# The fake leaves a page under a trashed one as it is: listed by search and live when
# read by id. Only its ancestor says it went.


def under(page_id: str) -> dict:
    return {"type": "page_id", "page_id": page_id}


def family(fake: FakeNotion) -> tuple[dict, dict, dict, dict]:
    """A page, its child, the child's child, and a page beside them."""
    top, child, grandchild, other = (loose(n, T0 - timedelta(minutes=n)) for n in range(1, 5))
    fake.put_loose_page(top)
    fake.put_loose_page(child, under(top["id"]))
    fake.put_loose_page(grandchild, under(child["id"]))
    fake.put_loose_page(other)
    return top, child, grandchild, other


def gone_at(conn: sqlite3.Connection) -> dict[str, str]:
    return {r[0]: r[1] for r in conn.execute(
        "SELECT id, gone_at FROM pages WHERE data_source_id = ? AND gone_at IS NOT NULL",
        (db.PAGES,))}


def test_the_pages_under_a_trashed_page_go_with_it_at_the_sweep(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    top, child, grandchild, other = family(fake)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    assert len(in_pages(conn)) == 4
    fake.trash(top["id"])

    clock.advance(86400 + 1000)
    runner.tick()
    assert in_pages(conn) == [other["id"]]
    assert set(gone_at(conn)) == {top["id"], child["id"], grandchild["id"]}
    assert last_run(conn)["pages_gone"] == 3


def test_the_pages_under_a_trashed_page_stay_gone_pass_after_pass(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    top, _, _, other = family(fake)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.trash(top["id"])
    clock.advance(86400 + 1000)
    runner.tick()
    marked = gone_at(conn)
    rev = state(conn)["data_rev"]

    clock.advance(1000)  # a pass between sweeps
    runner.tick()
    clock.advance(86400)  # and the next sweep
    runner.tick()
    assert in_pages(conn) == [other["id"]]
    assert gone_at(conn) == marked
    assert state(conn)["data_rev"] == rev
    assert last_run(conn)["pages_gone"] == 0


def test_a_page_under_a_trashed_page_that_search_missed_goes_too(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    top, child, grandchild, other = family(fake)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.trash(top["id"])
    fake.unsearchable(child["id"])  # read by id at the sweep: live, under the trashed page

    clock.advance(86400 + 1000)
    runner.tick()
    assert in_pages(conn) == [other["id"]]
    assert set(gone_at(conn)) == {top["id"], child["id"], grandchild["id"]}
    # Read by id live, then marked with the page above: gone, not refuted as well.
    assert (last_run(conn)["pages_gone"], last_run(conn)["gone_refuted"]) == (3, 0)


def test_a_page_under_a_trashed_page_is_counted_gone_once(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    top, child, grandchild, other = family(fake)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.trash(top["id"])
    clock.advance(86400 + 1000)
    runner.tick()
    assert (last_run(conn)["pages_gone"], last_run(conn)["gone_refuted"]) == (3, 0)

    # As an earlier version left them: the page above gone, those under it live.
    conn.execute("UPDATE pages SET gone_at = NULL WHERE id IN (?, ?)",
                 (child["id"], grandchild["id"]))
    conn.commit()
    mark = len(fake.requests)
    clock.advance(86400)
    runner.tick()
    assert in_pages(conn) == [other["id"]]
    assert (last_run(conn)["pages_gone"], last_run(conn)["gone_refuted"]) == (2, 0)
    # Met under a page marked gone: no candidate to read by id, the page above read once.
    reads = [p for m, p, _b, _h in fake.requests[mark:] if m == "GET" and "/v1/pages/" in p]
    assert reads == [f"/v1/pages/{top['id']}"]


def test_a_page_search_missed_under_a_page_marked_before_goes(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    """Read by id at the sweep, it stands under a page marked gone a day before,
    that the pass then reads by id to know it is in the trash."""
    top, child, grandchild, other = family(fake)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.trash(top["id"])
    clock.advance(86400 + 1000)
    runner.tick()
    conn.execute("UPDATE pages SET gone_at = NULL WHERE id IN (?, ?)",
                 (child["id"], grandchild["id"]))
    conn.commit()
    fake.unsearchable(child["id"])

    clock.advance(86400)
    runner.tick()
    assert last_run(conn)["ok"] == 1
    assert in_pages(conn) == [other["id"]]
    assert (last_run(conn)["pages_gone"], last_run(conn)["gone_refuted"]) == (2, 0)


def test_the_pages_under_a_page_notion_refuses_stay(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    top, child, grandchild, other = family(fake)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.hide(top["id"])
    fake.fail(rf"/v1/pages/{top['id']}$", 404, times=50)

    clock.advance(86400 + 1000)
    runner.tick()
    assert set(gone_at(conn)) == {top["id"]}
    clock.advance(86400)
    runner.tick()
    assert in_pages(conn) == sorted([child["id"], grandchild["id"], other["id"]])


def test_the_pages_under_a_trashed_page_notion_then_refuses_with_403_stay_gone(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    """A 403 on the page above says nothing of the trash: whether it is in it is not
    known, the pages under it stay held as they were, gone, not written back live
    as under a page that is not in the trash."""
    top, _, _, other = family(fake)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.trash(top["id"])
    clock.advance(86400 + 1000)
    runner.tick()
    marked = gone_at(conn)
    assert len(marked) == 3

    fake.fail(rf"^/v1/pages/{top['id']}$", 403, times=100, code="restricted_resource")
    clock.advance(86400)
    runner.tick()
    assert last_run(conn)["kind"] == "full"
    assert in_pages(conn) == [other["id"]]
    assert gone_at(conn) == marked
    reads = [p for m, p, _b, _h in fake.requests if m == "GET" and p == f"/v1/pages/{top['id']}"]
    assert reads, "the page above is read by id at the sweep"


def test_the_pages_under_a_page_moved_into_a_database_stay(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    top, child, grandchild, other = family(fake)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.set_parent(top["id"], {"type": "data_source_id", "data_source_id": DS_A})

    clock.advance(86400 + 1000)
    runner.tick()  # the sweep that marks the page above gone
    assert in_pages(conn) == sorted([child["id"], grandchild["id"], other["id"]])
    clock.advance(86400)
    runner.tick()
    assert in_pages(conn) == sorted([child["id"], grandchild["id"], other["id"]])


def test_a_page_listed_before_the_restored_page_above_it_comes_back_at_once(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    top, child, _, _ = family(fake)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.trash(top["id"])
    clock.advance(86400 + 1000)
    runner.tick()

    fake.restore(top["id"])
    fake.put_loose_page({**top, "last_edited_time": db.stamp(clock.now)})
    fake.put_loose_page(  # edited after: search lists it first
        {**child, "last_edited_time": db.stamp(clock.now + timedelta(seconds=5))},
        under(top["id"]))
    clock.advance(1000)  # a pass between sweeps
    runner.tick()
    assert child["id"] in in_pages(conn)


def test_a_page_above_read_by_id_out_of_the_trash_asks_nothing_above_it(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    """Notion serves a page under one in the trash in the trash itself: the page
    above read by id out of it has none above it in it, so the page marked gone
    above that one is not read, and the page held under it comes back."""
    top, child, grandchild, _ = family(fake)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.trash(top["id"])
    clock.advance(86400 + 1000)
    runner.tick()
    assert top["id"] not in in_pages(conn) and child["id"] not in in_pages(conn)

    fake.restore(top["id"])
    for one in (top, child):
        fake.unsearchable(one["id"])  # marked gone, met only by id
    fake.put_loose_page(
        {**grandchild, "last_edited_time": db.stamp(clock.now + timedelta(seconds=5))},
        under(child["id"]))
    mark = len(fake.requests)
    clock.advance(1000)  # a pass between sweeps
    runner.tick()

    assert page_reads(fake, mark) == [child["id"]]
    assert grandchild["id"] in in_pages(conn)


def test_a_page_search_lists_partial_is_read_by_id_and_asks_nothing_above_it(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    """A page search lists with no properties is read by id: read out of the
    trash, it has none above it in it, so the page marked gone above it is not
    read, and the page comes back."""
    top, child, _, _ = family(fake)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.trash(top["id"])
    clock.advance(86400 + 1000)
    runner.tick()
    assert child["id"] not in in_pages(conn)

    fake.restore(top["id"])
    fake.unsearchable(top["id"])  # marked gone, not met by search
    fake.put_loose_page(
        {**child, "last_edited_time": db.stamp(clock.now + timedelta(seconds=5))},
        under(top["id"]))
    fake.partial_page(child["id"])
    mark = len(fake.requests)
    clock.advance(1000)  # a pass between sweeps
    runner.tick()

    assert page_reads(fake, mark) == [child["id"]]
    assert child["id"] in in_pages(conn)


def test_a_page_the_sweep_reads_by_id_asks_nothing_above_it(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    """A live page search no longer lists is read by id at the sweep: read out
    of the trash, it has none above it in it, so the page marked gone above it is
    not read, and the page stays."""
    top, child, _, _ = family(fake)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    for one in (top, child):
        fake.unsearchable(one["id"])
    fake.delete(top["id"])
    clock.advance(86400 + 1000)
    runner.tick()
    assert top["id"] not in in_pages(conn) and child["id"] in in_pages(conn)

    fake.put_loose_page(top)  # back, and still marked gone
    fake.unsearchable(top["id"])
    mark = len(fake.requests)
    clock.advance(86400 + 1000)
    runner.tick()

    assert page_reads(fake, mark) == [child["id"]]
    assert child["id"] in in_pages(conn)


def page_reads(fake: FakeNotion, mark: int) -> list[str]:
    """The ids of the pages read by id since `mark`, a retry counted once."""
    found: list[str] = []
    for method, path, _body, _headers in fake.requests[mark:]:
        if method == "GET" and path.startswith("/v1/pages/"):
            page_id = path.split("?")[0].split("/")[3]
            if not found or found[-1] != page_id:
                found.append(page_id)
    return found


def two_trashed_families(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> tuple[Runner, list[dict], list[dict]]:
    """Two pages, each with a page under it, in the trash and marked gone with them."""
    tops = [loose(n, T0 - timedelta(minutes=n)) for n in (1, 3)]
    children = [loose(n, T0 - timedelta(minutes=n)) for n in (2, 4)]
    for top, child in zip(tops, children, strict=True):
        fake.put_loose_page(top)
        fake.put_loose_page(child, under(top["id"]))
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    for top in tops:
        fake.trash(top["id"])
    clock.advance(86400 + 1000)
    runner.tick()
    assert in_pages(conn) == []
    return runner, tops, children


def test_a_page_above_that_cannot_be_read_leaves_the_pages_under_it_as_they_are(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    runner, tops, _ = two_trashed_families(conn, fake, path, clock)
    fake.fail(rf"/v1/pages/{tops[0]['id']}$", 500, times=50)
    fake.fail(rf"/v1/pages/{tops[1]['id']}$", 500, times=50)

    clock.advance(86400)
    runner.tick()
    assert in_pages(conn) == []  # not known: not written back live


def test_a_read_that_fails_for_every_page_stops_the_reads_of_the_pages_above(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    runner, tops, _ = two_trashed_families(conn, fake, path, clock)
    for top in tops:
        fake.fail(rf"/v1/pages/{top['id']}$", 500, times=50)

    mark = len(fake.requests)
    clock.advance(86400)
    runner.tick()
    assert len(set(page_reads(fake, mark)) & {top["id"] for top in tops}) == 1
    assert in_pages(conn) == []


def test_the_reads_of_the_pages_above_count_against_gone_check_max(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    _, tops, _ = two_trashed_families(conn, fake, path, clock)
    settings = settings_for(db_path=path)
    settings = dataclasses.replace(
        settings, sync=dataclasses.replace(settings.sync, gone_check_max=1))
    pages = sources.named(conn, settings, db.PAGES)
    assert pages is not None

    mark = len(fake.requests)
    outside.outside_pass(conn, client_for(fake), settings, pages,
                         db.stamp(T0 + timedelta(days=2, seconds=1000)))
    assert len(set(page_reads(fake, mark)) & {top["id"] for top in tops}) == 1
    assert in_pages(conn) == []


def test_a_token_refused_stops_the_reads_of_the_pages_above(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    runner, tops, _ = two_trashed_families(conn, fake, path, clock)
    for top in tops:
        fake.fail(rf"/v1/pages/{top['id']}$", 401, times=50)

    mark = len(fake.requests)
    clock.advance(86400)
    runner.tick()
    assert len(set(page_reads(fake, mark)) & {top["id"] for top in tops}) == 1
    assert in_pages(conn) == []


def with_gone_check_max(path: Path, limit: int) -> Settings:
    settings = settings_for(db_path=path)
    return dataclasses.replace(
        settings, sync=dataclasses.replace(settings.sync, gone_check_max=limit))


def test_the_reads_of_the_pages_above_leave_the_sweep_the_rest_of_gone_check_max(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    two_trashed_families(conn, fake, path, clock)
    missed = [loose(n, T0 + timedelta(days=1, seconds=1050)) for n in (5, 6)]
    for one in missed:
        fake.put_loose_page(one)
    sweep(conn, fake, path, T0 + timedelta(days=1, seconds=1100))  # written, not a sweep
    for one in missed:
        fake.unsearchable(one["id"])  # candidates of the next sweep, live by id
    settings = with_gone_check_max(path, 3)
    pages = sources.named(conn, settings, db.PAGES)
    assert pages is not None

    counters = outside.outside_pass(conn, client_for(fake), settings, pages,
                                    db.stamp(T0 + timedelta(days=2, seconds=1000)))
    # Two reads of the pages above, then one candidate of the two.
    assert (counters.gone_refuted, counters.gone_unchecked) == (1, 1)


def test_the_sweeps_requests_leave_the_reads_of_the_pages_above_the_rest(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    """Every request of the sweep counts, a page refused for itself too: with the
    budget spent, the page above the page read by id is not known, and the pages
    under it stay as they are. The page above is marked gone but back from the
    trash, not searchable yet: read by id, a page under one still in the trash
    would be in the trash itself, and its page above no question."""
    top, child, grandchild, other = family(fake)
    refused = loose(5, T0 - timedelta(minutes=5))
    fake.put_loose_page(refused)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.trash(top["id"])
    clock.advance(86400 + 1000)
    runner.tick()
    conn.execute("UPDATE pages SET gone_at = NULL WHERE id IN (?, ?)",
                 (child["id"], grandchild["id"]))
    conn.commit()
    fake.restore(top["id"])
    fake.unsearchable(top["id"])
    fake.unsearchable(child["id"])
    fake.unsearchable(refused["id"])
    fake.fail(rf"/v1/pages/{refused['id']}$", 400, times=50)
    settings = with_gone_check_max(path, 2)
    pages = sources.named(conn, settings, db.PAGES)
    assert pages is not None

    mark = len(fake.requests)
    outside.outside_pass(conn, client_for(fake), settings, pages,
                         db.stamp(T0 + timedelta(days=2, seconds=1000)))
    assert top["id"] not in page_reads(fake, mark)
    assert in_pages(conn) == sorted([child["id"], grandchild["id"], refused["id"], other["id"]])


def test_a_page_above_found_in_the_trash_at_the_sweep_takes_the_pages_held_under_it(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    """The page at the bottom is held under one marked gone, which is read by id
    live, under the top page, live in the database: only the sweep's read of the
    top page finds the trash, and the pass marks all three."""
    top, child, grandchild, other = family(fake)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    conn.execute("UPDATE pages SET gone_at = ? WHERE id = ?", (db.stamp(T0), child["id"]))
    conn.commit()
    fake.unsearchable(child["id"])
    fake.trash(top["id"])

    clock.advance(86400 + 1000)
    runner.tick()
    assert in_pages(conn) == [other["id"]]
    assert set(gone_at(conn)) == {top["id"], child["id"], grandchild["id"]}


def test_the_pages_under_a_restored_page_come_back(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    top, child, grandchild, other = family(fake)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.trash(top["id"])
    clock.advance(86400 + 1000)
    runner.tick()

    fake.restore(top["id"])
    fake.put_loose_page({**top, "last_edited_time": db.stamp(clock.now)})  # restoring edits it
    clock.advance(86400)
    runner.tick()
    assert in_pages(conn) == sorted([top["id"], child["id"], grandchild["id"], other["id"]])


def test_a_page_under_a_trashed_row_of_a_database_goes_at_the_sweep_after(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: FakeClock
) -> None:
    """The pass of `pages` may come before the one that marks the row: the page
    under it goes at the sweep after, that meets it under a row marked gone (the row
    gone has the next pass sweep)."""
    row = page(1)  # a row of DS_A
    child = loose(1, T0)
    fake.put_loose_page(child, under(row["id"]))
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    assert in_pages(conn) == [child["id"]]
    fake.trash(row["id"])

    clock.advance(86400 + 1000)
    runner.tick()
    assert conn.execute("SELECT gone_at FROM pages WHERE id = ?", (row["id"],)).fetchone()[0]
    clock.advance(86400)
    runner.tick()
    assert in_pages(conn) == []


# -- a page back has the next pass sweep -------------------------------------------


def windows(count: int) -> datetime:
    """`count` times `full_interval_s` after T0: a sweep for a note waits that long
    after the last one."""
    return T0 + timedelta(seconds=count * SyncSettings().full_interval_s)


def bring_back(conn: sqlite3.Connection, path: Path, one: dict, at: datetime) -> None:
    """The page marked gone, then written live again, as a restore through the
    daemon writes it."""
    pages = sources.named(conn, settings_for(db_path=path), db.PAGES)
    assert pages is not None
    with db.transaction(conn):
        conn.execute("UPDATE pages SET gone_at = ? WHERE id = ?", (db.stamp(at), one["id"]))
    upsert_one(conn, pages, {**one, "created_time": one["last_edited_time"]},
               {}, "v-back", None, db.stamp(at))


def test_the_pass_after_a_sweep_for_a_page_back_does_not_sweep(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    made = put_pages(fake, 3)
    sweep(conn, fake, path, T0)
    bring_back(conn, path, made[0], T0 + timedelta(seconds=60))

    sweep(conn, fake, path, windows(1))
    assert last_run(conn)["kind"] == "full"
    sweep(conn, fake, path, windows(2))
    assert last_run(conn)["kind"].startswith("incremental")


def test_a_pass_begun_with_a_page_back_reads_the_list_once(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    made = put_pages(fake, 3)
    sweep(conn, fake, path, T0)
    bring_back(conn, path, made[0], T0 + timedelta(seconds=60))
    mark = len(fake.requests)

    sweep(conn, fake, path, windows(1))
    assert last_run(conn)["kind"] == "full"
    assert directions(fake, mark) == ["descending"]


def test_a_page_back_while_a_sweep_reads_has_the_next_pass_sweep_too(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """The writer's lock is held for a transaction, not a pass: a restore through
    the daemon lands while the sweep reads. The sweep may have read the list before
    it, so it is not taken for met."""
    made = put_pages(fake, 3)
    sweep(conn, fake, path, T0)
    bring_back(conn, path, made[0], T0 + timedelta(seconds=60))
    landed: list[bool] = []

    def restore_while_read() -> None:
        if not landed:
            landed.append(True)
            bring_back(conn, path, made[1], T0 + timedelta(seconds=90))

    fake.slow("POST", restore_while_read)
    sweep(conn, fake, path, windows(1))
    assert landed and last_run(conn)["kind"] == "full"
    fake.slow("POST", lambda: None)

    sweep(conn, fake, path, windows(2))
    assert last_run(conn)["kind"] == "full"
    sweep(conn, fake, path, windows(3))
    assert last_run(conn)["kind"].startswith("incremental")



def test_a_page_under_one_gone_before_stays_when_the_daemon_restores_that_one(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """The page above went in an earlier sweep: this one reads it by id, still in the
    trash, and then the daemon restores it. Its row is newer than that read,
    so the live page moved under it is not marked gone."""
    top, child, _grandchild, _other = family(fake)
    fake.set_parent(child["id"], {"type": "workspace", "workspace": True})
    sweep(conn, fake, path, T0)
    fake.trash(top["id"])
    sweep(conn, fake, path, windows(100))
    assert top["id"] not in in_pages(conn) and child["id"] in in_pages(conn)
    fake.set_parent(child["id"], under(top["id"]))
    settings = settings_for(db_path=path)
    pages = sources.named(conn, settings, db.PAGES)
    assert pages is not None
    client, daemon = client_for(fake), client_for(fake)
    confirm = passes.mark_confirmed_gone

    def restored_first(*args: Any, **kwargs: Any) -> object:
        """The sweep has read the page above and gathered what it asks about."""
        fake.restore(top["id"])
        live = daemon.get_page(top["id"])
        assert passes.write_through(conn, daemon, settings, pages, {}, live,
                                    daemon.received_at(), None) is not None
        return confirm(*args, **kwargs)

    ticks = itertools.count()
    clock = lambda: db.stamp(windows(200) + timedelta(milliseconds=next(ticks)))
    with (mock.patch.object(passes, "mark_confirmed_gone", restored_first),
          mock.patch.object(db, "utc_now", clock)):
        outside.outside_pass(conn, client, settings, pages, db.stamp(windows(200)))

    assert {top["id"], child["id"]} <= set(in_pages(conn))


def test_a_write_of_the_daemon_does_not_come_between_the_check_and_the_marks(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """The daemon has moved the child out from under the page in the trash, and its thread
    writes the row as soon as the writer's lock lets it: at once if the lock is free after
    the sweep has checked the row, else once the marks are made. The child is live after
    either, unless the marks go over a row they did not see."""
    top, child, _grandchild, _other = family(fake)
    sweep(conn, fake, path, T0)
    fake.trash(top["id"])
    settings = settings_for(db_path=path)
    pages = sources.named(conn, settings, db.PAGES)
    assert pages is not None
    client, daemon = client_for(fake), client_for(fake)
    checked = outside._written_since
    wrote: list[bool] = []

    def write_row(wait: bool) -> None:
        lock = conn.lock  # type: ignore[attr-defined]
        if not wrote and lock.acquire(blocking=wait):
            try:
                live = daemon.get_page(child["id"])
                assert passes.write_through(conn, daemon, settings, pages, {}, live,
                                            daemon.received_at(), None) is not None
                wrote.append(wait)
            finally:
                lock.release()

    def written_since(*args: Any) -> str | None:
        answer = checked(*args)
        if args[-1] == child["id"]:
            fake.set_parent(child["id"], {"type": "workspace", "workspace": True})
            thread = threading.Thread(target=write_row, args=(False,))
            thread.start()
            thread.join()
        return answer

    ticks = itertools.count()
    clock = lambda: db.stamp(windows(100) + timedelta(milliseconds=next(ticks)))
    with (mock.patch.object(outside, "_written_since", written_since),
          mock.patch.object(db, "utc_now", clock)):
        outside.outside_pass(conn, client, settings, pages, db.stamp(windows(100)))
        write_row(True)

    assert len(wrote) == 1
    assert child["id"] in in_pages(conn)


@pytest.mark.parametrize("how", ["moved", "restored"])
def test_pages_the_daemon_takes_out_of_the_trash_during_a_sweep_stay(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, how: str
) -> None:
    """The sweep has read the page above in the trash; before it marks anything the daemon
    moves the child out from under it, or restores the page above. What the sweep read is
    older than those rows: neither the child nor the page under it is marked gone, and
    the next pass sweeps, for the pages it passed over may be gone all the same."""
    top, child, grandchild, _other = family(fake)
    sweep(conn, fake, path, T0)
    fake.trash(top["id"])
    settings = settings_for(db_path=path)
    pages = sources.named(conn, settings, db.PAGES)
    assert pages is not None
    client, daemon = client_for(fake), client_for(fake)
    read = client.get_page

    def get_page(page_id: str) -> dict:
        answer = read(page_id)
        if page_id == top["id"]:
            if how == "moved":
                fake.set_parent(child["id"], {"type": "workspace", "workspace": True})
            else:
                fake.restore(top["id"])
            live = daemon.get_page(child["id"] if how == "moved" else top["id"])
            assert passes.write_through(conn, daemon, settings, pages, {}, live,
                                        daemon.received_at(), None) is not None
        return answer

    ticks = itertools.count()
    clock = lambda: db.stamp(windows(100) + timedelta(milliseconds=next(ticks)))
    with (mock.patch.object(client, "get_page", get_page),
          mock.patch.object(db, "utc_now", clock)):
        outside.outside_pass(conn, client, settings, pages, db.stamp(windows(100)))

    assert last_run(conn)["kind"] == "full"
    assert {child["id"], grandchild["id"]} <= set(in_pages(conn))
    assert (top["id"] in in_pages(conn)) == (how == "restored")
    sweep(conn, fake, path, windows(101))
    assert last_run(conn)["kind"] == "full"
    assert {child["id"], grandchild["id"]} <= set(in_pages(conn))


# -- a row of a collection gone has the next pass sweep ------------------------------


def a_row(conn: sqlite3.Connection, path: Path, at: datetime, start: str = "2026-10-01"
          ) -> Source:
    """Row 1 of DS_A written live, as a pass of its collection writes it; its date
    `when` starts at `start`."""
    rows = Source(name="rows", data_source_id=DS_A, window_field="when", window_days=7)
    write.ensure_source(conn, rows, None)
    when = {"when": {"id": "when", "type": "date", "date": {"start": start}}}
    upsert_one(conn, rows, {**page(1), "properties": when}, when, "v-row", None,
               db.stamp(at))
    return rows


def test_a_row_gone_has_the_next_pass_sweep_with_one_search(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """A row marked gone may have taken pages under it to the trash: the next pass of
    the pages reads the whole list, one search on a list within the limit, and the
    pass after it is incremental again."""
    put_pages(fake, 3)
    sweep(conn, fake, path, T0)
    rows = a_row(conn, path, T0)
    assert write.mark_gone(conn, rows, [page(1)["id"]], db.stamp(T0)) == 1
    mark = len(fake.requests)

    sweep(conn, fake, path, windows(1))
    assert last_run(conn)["kind"] == "full"
    assert directions(fake, mark) == ["descending"]
    sweep(conn, fake, path, windows(2))
    assert last_run(conn)["kind"].startswith("incremental")


def test_a_row_marked_gone_twice_or_not_at_all_has_no_sweep(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """Only a row that was live and is marked gone asks for a sweep: one not held, or
    marked gone before, does not."""
    put_pages(fake, 3)
    sweep(conn, fake, path, T0)
    rows = a_row(conn, path, T0)
    write.mark_gone(conn, rows, [page(1)["id"]], db.stamp(T0))
    sweep(conn, fake, path, windows(1))
    assert last_run(conn)["kind"] == "full"

    assert write.mark_gone(conn, rows, [page(1)["id"], page(9)["id"]], db.stamp(T0)) == 0
    sweep(conn, fake, path, windows(2))
    assert last_run(conn)["kind"].startswith("incremental")


def test_a_row_out_of_the_window_has_no_sweep(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """A row that left the window is deleted, not gone: nothing went with it."""
    put_pages(fake, 3)
    sweep(conn, fake, path, T0)
    rows = a_row(conn, path, T0)
    assert write.prune_window(conn, rows, "when", T0, UTC, db.stamp(T0)) == 1
    assert write.prune_ids(conn, a_row(conn, path, T0), [page(1)["id"]], db.stamp(T0)) == 1

    sweep(conn, fake, path, windows(1))
    assert last_run(conn)["kind"].startswith("incremental")


def test_a_row_gone_while_a_sweep_reads_has_the_next_pass_sweep_too(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """A row marked gone while the sweep reads (the writer's lock is held for a
    transaction, not a pass): the sweep may have read the list before it."""
    put_pages(fake, 3)
    sweep(conn, fake, path, T0)
    rows = a_row(conn, path, T0)
    write.mark_gone(conn, rows, [page(1)["id"]], db.stamp(T0))
    rows_b = Source(name="rows_b", data_source_id=DS_B)
    write.ensure_source(conn, rows_b, None)
    upsert_one(conn, rows_b, page(2), {}, "v-row", None, db.stamp(T0))
    landed: list[bool] = []

    def gone_while_read() -> None:
        if not landed:
            landed.append(True)
            write.mark_gone(conn, rows_b, [page(2)["id"]], db.stamp(T0))

    fake.slow("POST", gone_while_read)
    sweep(conn, fake, path, windows(1))
    assert landed and last_run(conn)["kind"] == "full"
    fake.slow("POST", lambda: None)

    sweep(conn, fake, path, windows(2))
    assert last_run(conn)["kind"] == "full"
    sweep(conn, fake, path, windows(3))
    assert last_run(conn)["kind"].startswith("incremental")


def test_a_row_gone_and_a_sweep_that_failed_halfway_have_the_next_one_sweep(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """A sweep that failed on its way did not meet the pages that went with the row:
    the note stays, and the next sweep marks them, not the daily one."""
    put_pages(fake, 150)
    row = page(1)  # a row of DS_A
    child = loose(150, T0 - timedelta(days=30))
    fake.put_loose_page(child, under(row["id"]))
    sweep(conn, fake, path, T0)
    assert child["id"] in in_pages(conn)
    rows = a_row(conn, path, T0)
    fake.trash(row["id"])
    assert write.mark_gone(conn, rows, [row["id"]], db.stamp(T0)) == 1

    interval = settings_for(db_path=path).sync.full_interval_s
    fake.fail(r"/search$", 400, times=100, code="validation_error", after=1)
    with pytest.raises(NotionHTTPError):
        sweep(conn, fake, path, T0 + timedelta(seconds=interval))
    fake.clear_failures()
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 0)
    assert child["id"] in in_pages(conn)

    sweep(conn, fake, path, T0 + timedelta(seconds=2 * interval))
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 1)
    assert child["id"] not in in_pages(conn)
    sweep(conn, fake, path, T0 + timedelta(seconds=3 * interval))
    assert last_run(conn)["kind"].startswith("incremental")


def test_a_row_gone_and_a_sweep_with_a_gap_take_the_note_off(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """A sweep whose two searches did not meet asks by id about the pages in the gap,
    those under the row with them: the note is met, and a sweep again would leave the
    same gap."""
    put_pages(fake, 12)
    row = page(1)  # a row of DS_A
    child = loose(50, T0 - timedelta(minutes=5, seconds=30))  # in the gap below
    fake.put_loose_page(child, under(row["id"]))
    sweep(conn, fake, path, T0)
    assert child["id"] in in_pages(conn)
    rows = a_row(conn, path, T0)
    fake.trash(row["id"])
    assert write.mark_gone(conn, rows, [row["id"]], db.stamp(T0)) == 1

    fake.cut_search(3)
    sweep(conn, fake, path, T0 + timedelta(seconds=60))
    assert last_run(conn)["kind"] == "full"
    assert "cut at the result limit" in last_run(conn)["error"]
    assert child["id"] not in in_pages(conn)
    sweep(conn, fake, path, T0 + timedelta(seconds=120))
    assert last_run(conn)["kind"].startswith("incremental")


# -- a note waits for search to see what changed ------------------------------------
#
# Search lists a page under a row that came back from the trash only some seconds
# later (17-20 s measured). A note is due `write.SEARCH_LAG_S` after it was made: a
# sweep before would not meet the page, and would take the note off.


def with_bodies(path: Path) -> Settings:
    settings = settings_for(db_path=path)
    return dataclasses.replace(
        settings, bodies=dataclasses.replace(settings.bodies, enabled=True))


def pass_of_pages(conn: sqlite3.Connection, fake: FakeNotion, settings: Settings,
                  at: datetime) -> None:
    pages = sources.named(conn, settings, db.PAGES)
    assert pages is not None
    outside.outside_pass(conn, client_for(fake), settings, pages, db.stamp(at))


def a_row_gone_with_the_page_under_it(
    conn: sqlite3.Connection, fake: FakeNotion, settings: Settings, child: dict
) -> Source:
    """Row 1 of DS_A with `child` under it, both read; the row then in the trash and
    marked gone, and the child gone with it at the sweep after."""
    put_pages(fake, 3)
    row = page(1)
    fake.put_loose_page(child, under(row["id"]))
    pass_of_pages(conn, fake, settings, T0)
    rows = a_row(conn, settings.host.db_path, T0)
    fake.trash(row["id"])
    assert write.mark_gone(conn, rows, [row["id"]], db.stamp(T0)) == 1
    pass_of_pages(conn, fake, settings, windows(1))
    assert child["id"] not in in_pages(conn)
    return rows


def swept(conn: sqlite3.Connection, fake: FakeNotion, settings: Settings, at: datetime
          ) -> bool:
    """Whether the pass of the pages at `at` was a sweep (an idle pass adds to the
    hour's row, not one of its own)."""
    before = full_runs(conn)
    pass_of_pages(conn, fake, settings, at)
    return full_runs(conn) > before


def queued(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT page_id FROM body_queue")}


def test_a_row_back_has_its_sweep_once_search_lists_what_came_back(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    settings = with_bodies(path)
    child = loose(50, T0 - timedelta(days=30))
    a_row_gone_with_the_page_under_it(conn, fake, settings, child)
    back = windows(3)
    fake.restore(page(1)["id"])
    fake.hide(child["id"])  # search does not list it yet
    a_row(conn, path, back)  # the row back: a note

    assert not swept(conn, fake, settings, back + timedelta(seconds=8))
    assert child["id"] not in in_pages(conn)

    fake.show(child["id"])  # 20 s on
    assert swept(conn, fake, settings, back + timedelta(seconds=write.SEARCH_LAG_S))
    assert child["id"] in in_pages(conn)
    assert child["id"] in queued(conn)


def test_the_daily_sweep_before_a_note_is_due_leaves_it(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    settings = with_bodies(path)
    child = loose(50, T0 - timedelta(days=30))
    a_row_gone_with_the_page_under_it(conn, fake, settings, child)
    daily = windows(1) + timedelta(days=1)
    back = daily - timedelta(seconds=8)
    fake.restore(page(1)["id"])
    fake.hide(child["id"])
    a_row(conn, path, back)

    assert swept(conn, fake, settings, daily)
    assert child["id"] not in in_pages(conn)

    fake.show(child["id"])
    # The note is due; a sweep for it waits full_interval_s after the last, as it did.
    assert not swept(conn, fake, settings, back + timedelta(seconds=write.SEARCH_LAG_S))
    assert swept(conn, fake, settings,
                 daily + timedelta(seconds=settings.sync.full_interval_s))
    assert child["id"] in in_pages(conn)


def test_a_row_gone_has_its_sweep_once_the_note_is_due(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    settings = with_bodies(path)
    put_pages(fake, 3)
    row = page(1)
    child = loose(50, T0 - timedelta(days=30))
    fake.put_loose_page(child, under(row["id"]))
    pass_of_pages(conn, fake, settings, T0)
    rows = a_row(conn, path, T0)
    gone = windows(1)
    fake.trash(row["id"])
    assert write.mark_gone(conn, rows, [row["id"]], db.stamp(gone)) == 1

    assert not swept(conn, fake, settings, gone + timedelta(seconds=8))
    assert child["id"] in in_pages(conn)

    assert swept(conn, fake, settings, gone + timedelta(seconds=write.SEARCH_LAG_S))
    assert child["id"] not in in_pages(conn)
    assert not swept(conn, fake, settings, windows(3))


def test_the_note_of_a_row_gone_counts_from_the_answer_that_showed_it(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """A long full pass: the answer that shows the row gone comes well after the
    pass began, and search is given its lag from that answer."""
    settings = with_bodies(path)
    put_pages(fake, 3)
    child = loose(50, T0 - timedelta(days=30))
    fake.put_loose_page(child, under(page(1)["id"]))
    pass_of_pages(conn, fake, settings, T0)
    rows = a_row(conn, path, T0)
    began = windows(1)
    answered = began + timedelta(seconds=50)
    fake.trash(page(1)["id"])
    assert write.mark_gone(conn, rows, [page(1)["id"]], db.stamp(began),
                           fetched_at=db.stamp(answered)) == 1

    assert not swept(conn, fake, settings, began + timedelta(seconds=write.SEARCH_LAG_S))
    assert swept(conn, fake, settings, answered + timedelta(seconds=write.SEARCH_LAG_S))
    assert child["id"] not in in_pages(conn)


def test_the_note_of_a_row_back_counts_from_the_answer_that_showed_it(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """A long pass: the answer that shows the row back comes well after it began."""
    settings = with_bodies(path)
    child = loose(50, T0 - timedelta(days=30))
    rows = a_row_gone_with_the_page_under_it(conn, fake, settings, child)
    began = windows(3)
    answered = began + timedelta(seconds=50)
    fake.restore(page(1)["id"])
    when = {"when": {"id": "when", "type": "date", "date": {"start": "2026-10-01"}}}
    upsert_one(conn, rows, {**page(1), "properties": when}, when, "v-row", None,
               db.stamp(began), fetched_at=db.stamp(answered))

    assert not swept(conn, fake, settings, began + timedelta(seconds=write.SEARCH_LAG_S))
    assert swept(conn, fake, settings, answered + timedelta(seconds=write.SEARCH_LAG_S))
    assert child["id"] in in_pages(conn)


def test_a_sweep_leaves_a_note_made_before_it_that_is_not_due_yet(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """Notes are not made in the order of their times: a write through the daemon
    reads the clock after the pass began. One made first and due later stays through
    a sweep for one due now."""
    settings = with_bodies(path)
    put_pages(fake, 3)
    pass_of_pages(conn, fake, settings, T0)
    rows = a_row(conn, path, T0)
    rows_b = Source(name="rows_b", data_source_id=DS_B)
    write.ensure_source(conn, rows_b, None)
    upsert_one(conn, rows_b, page(2), {}, "v-row", None, db.stamp(T0))
    gone = windows(1)
    write.mark_gone(conn, rows_b, [page(2)["id"]], db.stamp(gone + timedelta(seconds=30)))
    write.mark_gone(conn, rows, [page(1)["id"]], db.stamp(gone))

    assert swept(conn, fake, settings, gone + timedelta(seconds=write.SEARCH_LAG_S))
    later = gone + timedelta(seconds=write.SEARCH_LAG_S + settings.sync.full_interval_s)
    assert swept(conn, fake, settings, later)
    assert not swept(conn, fake, settings,
                     later + timedelta(seconds=settings.sync.full_interval_s))


def test_a_note_made_while_a_sweep_reads_is_left_for_the_next(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """A note made while the sweep reads, already due by the time it began: the sweep
    may have read the list before the change, so it does not take it off."""
    settings = with_bodies(path)
    put_pages(fake, 3)
    pass_of_pages(conn, fake, settings, T0)
    rows = a_row(conn, path, T0)
    landed: list[bool] = []

    def gone_while_read() -> None:
        if not landed:
            landed.append(True)
            write.mark_gone(conn, rows, [page(1)["id"]], db.stamp(T0))

    fake.slow("POST", gone_while_read)
    assert swept(conn, fake, settings, windows(1) + timedelta(days=1))
    assert landed
    fake.slow("POST", lambda: None)

    assert swept(conn, fake, settings, windows(2) + timedelta(days=1))
    assert not swept(conn, fake, settings, windows(3) + timedelta(days=1))


def full_runs(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT count(*) FROM sync_runs WHERE collection = ?"
                        " AND kind = 'full'", (db.PAGES,)).fetchone()[0]


def a_row_with_a_page_under_it_gone(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> dict:
    """Pages outside databases swept at T0, a page under row 1 of DS_A among them; the
    row then in the trash and marked gone. The page under it."""
    put_pages(fake, 3)
    child = loose(50, T0 - timedelta(days=30))
    fake.put_loose_page(child, under(page(1)["id"]))
    sweep(conn, fake, path, T0)
    assert child["id"] in in_pages(conn)
    rows = a_row(conn, path, T0)
    fake.trash(page(1)["id"])
    assert write.mark_gone(conn, rows, [page(1)["id"]], db.stamp(T0)) == 1
    return child


def test_rows_gone_on_every_tick_have_a_sweep_once_a_full_interval(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """Each sweep reads the whole list: a note waits `full_interval_s` after the last
    sweep that read it, however many rows go meanwhile."""
    child = a_row_with_a_page_under_it_gone(conn, fake, path)
    rows_b = Source(name="rows_b", data_source_id=DS_B)
    write.ensure_source(conn, rows_b, None)
    interval = settings_for(db_path=path).sync.full_interval_s
    swept_at: list[float] = []
    gone_at: float | None = None
    for tick in range(1, int(2 * interval) // 30 + 1):
        at = T0 + timedelta(seconds=30 * tick)
        upsert_one(conn, rows_b, page(100 + tick), {}, "v-row", None, db.stamp(at))
        assert write.mark_gone(conn, rows_b, [page(100 + tick)["id"]], db.stamp(at)) == 1
        before = full_runs(conn)
        sweep(conn, fake, path, at)
        if full_runs(conn) > before:
            swept_at.append(30 * tick)
        if gone_at is None and child["id"] not in in_pages(conn):
            gone_at = 30 * tick
    assert swept_at == [interval, 2 * interval]
    assert gone_at == interval


def test_a_note_after_sweeps_with_a_gap_waits_a_full_interval(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """A sweep whose two searches did not meet read the list: however many in a row,
    a note waits `full_interval_s` after the last, as after one that passed."""
    put_pages(fake, 12)
    fake.cut_search(3)
    sweep(conn, fake, path, T0)
    later = T0 + timedelta(seconds=db.SWEEP_S)
    sweep(conn, fake, path, later)
    assert full_runs(conn) == 2 and "cut at the result limit" in last_run(conn)["error"]
    rows = a_row(conn, path, later)
    assert write.mark_gone(conn, rows, [page(1)["id"]], db.stamp(later)) == 1

    interval = settings_for(db_path=path).sync.full_interval_s
    sweep(conn, fake, path, later + timedelta(seconds=interval - 1))
    assert full_runs(conn) == 2
    sweep(conn, fake, path, later + timedelta(seconds=interval))
    assert full_runs(conn) == 3


def test_a_note_after_sweeps_that_failed_waits_longer_and_a_stop_ends_the_row(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """A sweep for a note that failed, a refusal too, has the next wait twice as long
    after each such failure in a row, up to a day: a note is no cause to read the whole
    list on every tick while Notion refuses it. A stop ends the row."""
    child = a_row_with_a_page_under_it_gone(conn, fake, path)
    interval = settings_for(db_path=path).sync.full_interval_s

    def fails(at: datetime) -> None:
        fake.fail(r"/search$", 400, times=100, code="validation_error")
        with pytest.raises(NotionHTTPError):
            sweep(conn, fake, path, at)
        fake.clear_failures()
        assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 0)

    def waits_for(at: datetime, wait: float) -> None:
        before = full_runs(conn)
        sweep(conn, fake, path, at + timedelta(seconds=wait - 1))
        assert full_runs(conn) == before

    waits_for(T0, interval)
    at = T0 + timedelta(seconds=interval)
    fails(at)
    waits = []
    for n in range(8):
        wait = min(interval * 2 ** n, db.SWEEP_S)
        waits.append(wait)
        waits_for(at, wait)
        at += timedelta(seconds=wait)
        fails(at)
    assert waits[:4] == [interval, 2 * interval, 4 * interval, 8 * interval]
    assert waits[-1] == db.SWEEP_S
    assert child["id"] in in_pages(conn)

    waits_for(at, db.SWEEP_S)
    at += timedelta(seconds=db.SWEEP_S)
    sweep(conn, fake, path, at)
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 1)
    assert child["id"] not in in_pages(conn)

    # Once a sweep has read the list, a note waits `full_interval_s` again.
    rows_b = Source(name="rows_b", data_source_id=DS_B)
    write.ensure_source(conn, rows_b, None)
    upsert_one(conn, rows_b, page(2), {}, "v-row", None, db.stamp(at))
    assert write.mark_gone(conn, rows_b, [page(2)["id"]], db.stamp(at)) == 1
    waits_for(at, interval)
    at += timedelta(seconds=interval)
    fails(at)
    waits_for(at, interval)
    at += timedelta(seconds=interval)
    fails(at)
    waits_for(at, 2 * interval)

    # A stop is no failure of Notion's: the row ends at it.
    at += timedelta(seconds=2 * interval)
    stop = threading.Event()
    stop.set()
    with pytest.raises(Stopped):
        _sweep_with(conn, NotionClient("t", version=NOTION_VERSION, base_url=fake.base_url,
                                       sleep=lambda s: None, stop=stop), path, at)
    waits_for(at, interval)
    at += timedelta(seconds=interval)
    fails(at)
    waits_for(at, interval)
    sweep(conn, fake, path, at + timedelta(seconds=interval))
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("full", 1)


# -- a collection as every other -------------------------------------------------


def test_pages_is_a_collection_with_no_override_of_its_own(conn: sqlite3.Connection, path: Path) -> None:
    found = sources.named(conn, settings_for(db_path=path), db.PAGES)
    assert found == Source(name=db.PAGES, data_source_id=db.PAGES)


def test_each_search_answer_with_a_change_moves_data_rev_once(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    made = put_pages(fake, 150)  # with the two rows of databases: answers of 100 and 52
    start = state(conn)["data_rev"]
    sweep(conn, fake, path, T0)
    assert state(conn)["data_rev"] == start + 2
    assert state(conn)["pages_live"] == 150

    sweep(conn, fake, path, T0 + timedelta(minutes=1))
    assert state(conn)["data_rev"] == start + 2

    fake.put_loose_page(loose(0, T0 + timedelta(minutes=2)) | {"id": made[0]["id"]})
    sweep(conn, fake, path, T0 + timedelta(minutes=3))
    assert state(conn)["data_rev"] == start + 3
    assert state(conn)["pages_live"] == 150
