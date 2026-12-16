"""Pages outside databases: the pseudo-collection `pages`.

Search finds every page shared with the integration; those whose parent is not a
data source go into `pages`, whose one property is the title. Each tick reads the
pages edited since the last pass's mark, newest first, so it costs one search
as a rule; once a day a whole sweep notices the pages that went.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fake_notion import FakeNotion
from test_sync_discover import (  # noqa: F401 - fixtures
    DS_A,
    T0,
    client_for,
    discover_conn,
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
from trove.config import Scenarios
from trove.errors import ConfigInvalid
from trove.server import Tools
from trove.settings import Source, load_settings
from trove.sync import outside
from trove.sync.runner import Runner

ROOT = "00000000-0000-4000-8000-00000000f00d"


def loose(n: int, edited: datetime) -> dict:
    return {
        "id": f"00000000-0000-4000-8000-0000000a{n:04d}",
        "last_edited_time": db.stamp(edited),
        "properties": {"title": {"id": "title", "type": "title", "title": title(f"Loose {n}")}},
    }


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock() -> Clock:
    return Clock()


def runner_for(conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: Clock) -> Runner:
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


def _pages_override(tmp_path: Path, lines: str) -> Path:
    file = tmp_path / "trove.toml"
    file.write_text(
        '[hosts.example-host]\nrole = "replica"\ndb_path = "/tmp/x.db"\n'
        'incremental_interval_s = 30\nintegration = "test"\n\n'
        f'[[sources]]\nname = "pages"\n{lines}'
    )
    return file


@pytest.mark.parametrize("line", [
    f'data_source_id = "{DS_A}"\n', "archived_fields = []\n", "window_days = 7\n",
    'coverage = "window"\n', 'coverage = "full"\n',
    'status_field = "x"\n'])
def test_an_override_of_pages_takes_export_and_bodies_alone(tmp_path: Path, line: str) -> None:
    with pytest.raises(ConfigInvalid) as caught:
        load_settings(_pages_override(tmp_path, line), "example-host")
    key = line.split(" =")[0]
    assert f"{key!r}" in str(caught.value) and "takes export and bodies alone" in str(caught.value)


def test_an_override_of_pages_turns_its_export_off(tmp_path: Path) -> None:
    loaded = load_settings(_pages_override(tmp_path, "export = false\n"), "example-host")

    (pages,) = loaded.sources
    assert pages == Source(name=db.PAGES, data_source_id=db.PAGES, export=False)


# -- the pass ----------------------------------------------------------------------


def test_pages_outside_databases_are_synced_into_pages_and_read_over_mcp(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: Clock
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


def test_pages_not_exported_are_still_synced(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: Clock
) -> None:
    fake.put_loose_page(loose(1, T0))
    off = Source(name=db.PAGES, data_source_id=db.PAGES, export=False)
    runner = Runner(conn, client_for(fake), settings_for(off, db_path=path), clock=clock,
                    sleep=lambda s: None)
    runner.start()
    runner.tick()

    assert in_pages(conn) == [loose(1, T0)["id"]]
    assert sources.named(conn, settings_for(off, db_path=path), db.PAGES) == off


def test_a_tick_reads_the_pages_edited_since_its_mark_with_one_search(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: Clock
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
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: Clock, edited: str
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
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: Clock
) -> None:
    fake.put_loose_page(loose(1, T0))
    fake.partial_search()
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()

    props = conn.execute("SELECT props_json FROM pages WHERE id = ?",
                         (loose(1, T0)["id"],)).fetchone()[0]
    assert "Loose 1" in props


def test_a_search_cut_short_leaves_the_mark_where_it_was(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: Clock
) -> None:
    fake.put_loose_page(loose(1, T0))
    fake.cut_search()
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()

    st = state(conn)
    assert st["success_at"] is None and st["full_success_at"] is None
    assert "NotionIncomplete" in st["attempt_error"] or "incomplete" in st["attempt_error"]


def last_run(conn: sqlite3.Connection) -> sqlite3.Row:
    return conn.execute(
        "SELECT kind, ok, error FROM sync_runs WHERE collection = ? ORDER BY id DESC",
        (db.PAGES,),
    ).fetchone()


def test_a_failing_pass_of_pages_does_not_make_the_answers_stale(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: Clock
) -> None:
    """`pages` is shown by its own block only: the envelope of status, describe and
    the rest is that of the databases."""
    fake.put_loose_page(loose(1, T0))
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.cut_search()
    clock.advance(outside.SWEEP_S)
    runner.tick()
    assert last_run(conn)["kind"] == "full" and last_run(conn)["ok"] == 0
    clock.advance(60)
    runner.tick()  # the databases read up to now

    catalog = Catalog(settings_for(db_path=path), now=lambda: clock.now)
    try:
        tools = Tools(catalog, Scenarios())
        status = tools.status()
        assert status["freshness"]["stale"] is False
        assert status["freshness"]["full_error"] is None
        assert "incomplete" in status["sync_state"][db.PAGES]["full_error"]
        described = tools.describe()
        assert described["freshness"]["stale"] is False
        assert described["collections"][db.PAGES]["freshness"]["full_error"] is not None
    finally:
        catalog.close()


def test_a_failed_sweep_waits_a_day_like_one_that_passed(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: Clock
) -> None:
    """A sweep cut short leaves `full_success_at`; the next is a day after the
    failed one, not on every tick."""
    fake.put_loose_page(loose(1, T0))
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.cut_search()
    clock.advance(outside.SWEEP_S)
    runner.tick()
    assert last_run(conn)["kind"] == "full" and last_run(conn)["ok"] == 0

    clock.advance(60)
    runner.tick()
    assert last_run(conn)["kind"] != "full"
    assert "incomplete" in state(conn)["full_error"]  # status still shows it

    clock.advance(outside.SWEEP_S)
    runner.tick()
    assert last_run(conn)["kind"] == "full"


def test_a_first_sweep_that_failed_waits_a_day_and_holds_up_nothing(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: Clock
) -> None:
    """With no mark at all, the pages have nothing to read from: until the next
    sweep is due a tick passes them by, without an error and without a sweep, and
    the databases keep their rhythm."""
    fake.put_loose_page(loose(1, T0))
    runner = runner_for(conn, fake, path, clock)
    runner.start()  # the data sources are found before the cut
    fake.cut_search()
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

    clock.advance(outside.SWEEP_S)
    runner.tick()
    assert last_run(conn)["kind"] == "full"


# -- pages that went: a sweep once a day -------------------------------------------


def test_a_trashed_page_stays_until_the_daily_sweep_then_goes(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: Clock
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
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: Clock
) -> None:
    moved = loose(1, T0)
    fake.put_loose_page(moved)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()
    fake.set_parent(moved["id"], {"type": "data_source_id", "data_source_id": DS_A})
    fake.hide(moved["id"])  # search has not seen the move yet

    clock.advance(86400 + 1000)
    runner.tick()
    assert in_pages(conn) == []


def test_a_sweep_keeps_a_page_search_missed_but_notion_still_has(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: Clock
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
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: Clock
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


# -- exported as every collection synced ------------------------------------------


def test_pages_is_exported(conn: sqlite3.Connection, path: Path) -> None:
    found = sources.named(conn, settings_for(db_path=path), db.PAGES)
    assert found == Source(name=db.PAGES, data_source_id=db.PAGES)
