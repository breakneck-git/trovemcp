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
from trove.errors import ConfigInvalid, TroveError
from trove.notion import NotionIncomplete
from trove.server import Tools
from trove.settings import Source, load_settings
from trove.sync import outside, write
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


def last_run(conn: sqlite3.Connection) -> sqlite3.Row:
    return conn.execute(
        "SELECT kind, ok, error FROM sync_runs WHERE collection = ? ORDER BY id DESC",
        (db.PAGES,),
    ).fetchone()


def sweep(conn: sqlite3.Connection, fake: FakeNotion, path: Path, at: datetime) -> None:
    """One pass of the pages alone, a sweep when one is due."""
    settings = settings_for(db_path=path)
    pages = sources.named(conn, settings, db.PAGES)
    assert pages is not None
    outside.outside_pass(conn, client_for(fake), settings, pages, db.stamp(at))


def test_a_sweep_cut_at_the_result_limit_reads_the_newest_and_says_it_is_not_whole(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, clock: Clock
) -> None:
    """Search cannot be asked for the rest: the pages it gave are in and the next
    ticks go on from there, while the sweep is not taken for a whole one."""
    made = [loose(n, T0 - timedelta(hours=n)) for n in range(1, 6)]
    for one in made:
        fake.put_loose_page(one)
    fake.cut_search(3)
    runner = runner_for(conn, fake, path, clock)
    runner.start()
    runner.tick()

    assert in_pages(conn) == [one["id"] for one in made[:3]]
    st = state(conn)
    assert st["success_at"] == db.stamp(T0) and st["full_success_at"] is None
    assert "incomplete" in st["full_error"] and st["attempt_error"] is None
    run = last_run(conn)
    assert (run["kind"], run["ok"], run["error"]) == ("full", 0, st["full_error"])

    clock.advance(60)
    new = loose(9, clock.now)
    fake.put_loose_page(new)
    mark = len(fake.requests)
    assert runner.tick() == "incremental"
    assert new["id"] in in_pages(conn) and searches(fake, mark, "page") == 1
    st = state(conn)
    assert st["success_at"] == db.stamp(clock.now)
    assert "incomplete" in st["full_error"]  # until a sweep is whole


def test_a_cut_sweep_asks_by_id_about_the_pages_past_the_limit(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    made = [loose(n, T0 - timedelta(minutes=n)) for n in range(1, 7)]
    for one in made:
        fake.put_loose_page(one)
    sweep(conn, fake, path, T0)
    assert len(in_pages(conn)) == 6

    fake.cut_search(3)
    fake.trash(made[4]["id"])
    mark = len(fake.requests)
    later = T0 + timedelta(seconds=outside.SWEEP_S)
    sweep(conn, fake, path, later)

    asked = {p.rsplit("/", 1)[1] for m, p, *_ in fake.requests[mark:] if m == "GET"}
    assert asked == {one["id"] for one in made[3:]}
    assert in_pages(conn) == [one["id"] for one in made if one is not made[4]]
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


@pytest.mark.parametrize("edits", [2, 5])
def test_a_cut_search_passes_between_sweeps_only_where_it_reached_the_mark(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, edits: int
) -> None:
    """Short of the mark there are edits nobody read: moving it would lose them."""
    fake.put_loose_page(loose(1, T0 - timedelta(days=1)))
    sweep(conn, fake, path, T0)
    later = T0 + timedelta(minutes=10)
    for n in range(10, 10 + edits):
        fake.put_loose_page(loose(n, later))
    fake.cut_search(3)

    if edits < 3:
        sweep(conn, fake, path, later)
        assert state(conn)["success_at"] == db.stamp(later)
        assert state(conn)["attempt_error"] is None
        return
    with pytest.raises(NotionIncomplete):
        sweep(conn, fake, path, later)
    st = state(conn)
    assert st["success_at"] is None and st["full_success_at"] == db.stamp(T0)
    assert "incomplete" in st["attempt_error"] and st["full_error"] is None
    assert (last_run(conn)["kind"], last_run(conn)["ok"]) == ("incremental", 0)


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
    """A sweep cut at the result limit leaves `full_success_at`; the next is a day
    after it, not on every tick."""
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
