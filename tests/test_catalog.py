"""The MCP side of the sync database: flat collections, rereads by data_rev,
freshness from sync_state, consistency under a live writer, the loud refusals.

Every id and value here is invented.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from db_fixtures import (
    KEEPER,
    NOW,
    NOW_DT,
    SyncDb,
    build,
    ds_id,
    page_id,
    put_in_place,
    schema,
    settings_for,
    with_borrowers,
)
from support import FakeClock

from trove import catalog as catalog_module
from trove import db
from trove.catalog import Answer, Catalog, Freshness
from trove.errors import (
    CollectionUnavailable,
    DatabaseBusy,
    DatabaseNotFound,
    DatabaseNotHeld,
    DatabaseSchema,
    DatabaseUnreadable,
    TroveError,
    UnknownCollection,
)
from trove.notion import STOPPED
from trove.schema_map import SchemaMap
from trove.settings import Source
from trove.sync import write

LATER = "2026-10-18T08:05:00.000Z"


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    folder = tmp_path / "sync"
    folder.mkdir()
    return folder / "trove.db"


@pytest.fixture
def sync(db_path: Path) -> Iterator[SyncDb]:
    sync = build(db_path)
    yield sync
    sync.close()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW_DT)


@pytest.fixture
def cat(sync: SyncDb, clock: FakeClock) -> Catalog:
    return Catalog(settings_for(sync.path), now=clock)


def by_id(items: list[dict]) -> dict[str, dict]:
    return {item["id"]: item for item in items}


def checkpoint(conn: sqlite3.Connection) -> tuple[int, int, int]:
    return tuple(conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())


@pytest.fixture
def read_only_dir(db_path: Path) -> Iterator[Path]:
    """The database's directory without write permission, as the sync host keeps it."""
    if os.geteuid() == 0:
        pytest.skip("root writes into a read-only directory")
    folder = db_path.parent
    yield folder
    folder.chmod(0o755)


# --- items -----------------------------------------------------------------


def test_items_are_flat_and_named(cat: Catalog, sync: SyncDb) -> None:
    items = by_id(cat.answer().load("loans").items)
    loan = items[page_id(11)]
    assert loan["Name"] == "Drill"
    assert loan["Status"] == "Open"
    assert loan["Member"] == [page_id(1)]
    assert loan["Due"]["start"] == "2026-10-20"
    assert loan["Fee"] == 3
    assert loan["archived"] is False
    stored = sync.conn.execute(
        "SELECT version FROM pages WHERE id = ?", (page_id(11),)
    ).fetchone()[0]
    assert loan["version"] == stored
    # No key is a property id: everything is by name.
    assert not {"p001", "p002", "p003", "p004", "p005"} & set(loan)


def test_a_page_url_is_made_on_the_apis_host(cat: Catalog) -> None:
    loan = by_id(cat.answer().load("loans").items)[page_id(11)]
    assert loan["url"] == "https://app.notion.com/p/" + page_id(11).replace("-", "")


def test_gone_rows_hidden(cat: Catalog, sync: SyncDb) -> None:
    assert set(by_id(cat.answer().load("loans").items)) == {page_id(11), page_id(12)}
    sync.gone("loans", [page_id(12)])
    assert set(by_id(cat.answer().load("loans").items)) == {page_id(11)}


def test_unknown_collection(cat: Catalog) -> None:
    with pytest.raises(UnknownCollection):
        cat.answer().load("nope")


def test_reload_only_changed_collection(cat: Catalog, sync: SyncDb) -> None:
    before = {name: cat.answer().load(name) for name in cat.names}
    sync.put("loans", 11, Name="Drill", Status="Open", Member=[page_id(1)], Fee=5)
    after = {name: cat.answer().load(name) for name in cat.names}
    assert after["loans"] is not before["loans"]
    assert by_id(after["loans"].items)[page_id(11)]["Fee"] == 5
    for name in cat.names:
        if name != "loans":
            assert after[name] is before[name], name


def test_a_success_mark_alone_does_not_reload(
    cat: Catalog, sync: SyncDb, clock: FakeClock
) -> None:
    before = cat.answer().load("loans")
    rev = sync.data_rev("loans")
    clock.advance(300)
    sync.succeed("loans", LATER)
    assert sync.data_rev("loans") == rev
    assert cat.answer().load("loans") is before
    assert cat.answer().freshness(["loans"]).success_at == LATER


def test_incomplete_by_names(cat: Catalog, sync: SyncDb) -> None:
    sync.put(
        "loans", 13, Name="Cut", Member=[page_id(1)],
        incomplete={"p003": {"known": 25}, "zzzz": {"known": 3}},
    )
    loaded = cat.answer().load("loans")
    # A pid the schema does not know (a column since removed) is skipped.
    assert loaded.incomplete == {page_id(13): {"Member"}}


def test_collection_roles_by_name(cat: Catalog) -> None:
    loans = cat.answer().collection("loans")
    assert loans.title_field == "Name"
    assert dict(loans.relations) == {"Member": "members"}
    assert dict(loans.date_fields) == {
        "Due": "start", "created_time": "", "last_edited_time": ""}
    assert cat.answer().coverage("checkins") == "window"
    assert cat.answer().collection("notices").title_field == "Title"


def test_titles_use_the_title_of_the_schema(cat: Catalog) -> None:
    assert cat.answer().titles("members", [page_id(1), page_id(2), "nope"]) == ["Greta", "Amos"]
    assert cat.answer().titles("notices", [[page_id(21)]]) == ["Schedule"]


def test_a_title_is_named_once_however_often_the_value_points_at_it(
    cat: Catalog, sync: SyncDb
) -> None:
    sync.put("members", 3, Name="Greta", Status="Active")

    # The same id twice, and two pages that carry the same title.
    assert cat.answer().titles("members", [page_id(1), page_id(1)]) == ["Greta"]
    assert cat.answer().titles("members", [page_id(1), page_id(3), page_id(2)]) == [
        "Greta",
        "Amos",
    ]


# --- freshness ---------------------------------------------------------------


def test_freshness_envelope(cat: Catalog) -> None:
    fresh = cat.answer().freshness(["loans"])
    assert fresh.envelope() == {
        "success_at": NOW,
        "age_minutes": 0,
        "stale": False,
        "warning": None,
        "full_success_at": NOW,
        "attempt_error": None,
        "full_error": None,
        "stopped_at": None,
    }


@pytest.mark.parametrize(
    ("minutes", "stale"), [(19, False), (20, False), (21, True)]
)
def test_stale_by_age(cat: Catalog, clock: FakeClock, minutes: int, stale: bool) -> None:
    clock.now = NOW_DT + timedelta(minutes=minutes)
    fresh = cat.answer().freshness(["loans"])
    assert fresh.age_minutes == minutes
    assert fresh.stale is stale
    assert (fresh.warning is not None) is stale


def test_stale_by_error(cat: Catalog, sync: SyncDb) -> None:
    sync.fail("loans", LATER, "HTTP 503")
    fresh = cat.answer().freshness(["loans"])
    assert fresh.stale is True
    assert fresh.success_at == NOW
    assert fresh.attempt_error is not None and "HTTP 503" in fresh.attempt_error
    assert fresh.warning is not None and "HTTP 503" in fresh.warning


def _stopped(sync: SyncDb, at: str) -> None:
    """The daemon asked to stop at `at`: the pass under way records the stop as
    its attempt's error, and the daemon marks its exit."""
    sync.fail("loans", at, STOPPED)
    write.record_process_stop(sync.conn, at)


def test_a_sync_stopped_on_purpose_is_said_so_not_failed(cat: Catalog, sync: SyncDb) -> None:
    _stopped(sync, LATER)
    fresh = cat.answer().freshness(["loans"])
    assert fresh.stale is False
    assert fresh.attempt_error is None
    assert fresh.stopped_at == LATER
    assert fresh.warning == f"the sync was stopped at {LATER}"


def test_a_sync_stopped_long_ago_is_stale_by_age(
    cat: Catalog, sync: SyncDb, clock: FakeClock
) -> None:
    _stopped(sync, LATER)
    clock.now = NOW_DT + timedelta(minutes=60)
    fresh = cat.answer().freshness(["loans"])
    assert fresh.stale is True and fresh.attempt_error is None
    assert fresh.warning == (f"the sync was stopped at {LATER}; "
                             "data is 60 minutes old, threshold is 20")


def test_a_sync_that_stopped_without_a_word_is_said_not_to_answer(
    cat: Catalog, sync: SyncDb, clock: FakeClock
) -> None:
    sync.succeed("loans", LATER)
    clock.now = NOW_DT + timedelta(minutes=60)
    fresh = cat.answer().freshness(["loans"])
    assert fresh.stale is True and fresh.stopped_at is None
    assert fresh.warning == (f"no sync attempt since {LATER}: the sync is not running "
                             "or not answering; data is 55 minutes old, threshold is 20")


def test_a_restarted_sync_is_no_longer_stopped(
    cat: Catalog, sync: SyncDb
) -> None:
    _stopped(sync, LATER)
    write.record_process_start(sync.conn, "2026-10-18T08:06:00.000Z")
    fresh = cat.answer().freshness(["loans"])
    assert fresh.stopped_at is None and fresh.warning is None and fresh.stale is False


def test_stale_without_success(db_path: Path, clock: FakeClock) -> None:
    sync = SyncDb(db_path)
    sync.register()
    cat = Catalog(settings_for(db_path), now=clock)
    fresh = cat.answer().freshness(["loans"])
    assert fresh.success_at is None
    assert fresh.age_minutes is None
    assert fresh.stale is True
    assert fresh.warning
    sync.close()


def test_full_error_does_not_make_stale(cat: Catalog, sync: SyncDb) -> None:
    sync.full("loans", LATER, "listing failed")
    fresh = cat.answer().freshness(["loans"])
    assert fresh.stale is False
    assert fresh.full_success_at == NOW
    assert fresh.full_error is not None and "listing failed" in fresh.full_error


def test_freshness_is_oldest_of_collections(cat: Catalog, sync: SyncDb, clock: FakeClock) -> None:
    sync.succeed("loans", "2026-10-18T08:25:00.000Z")
    sync.full("members", "2026-10-17T08:00:00.000Z")
    clock.now = NOW_DT + timedelta(minutes=30)
    both = cat.answer().freshness(["loans", "members"])
    assert both.success_at == NOW
    assert both.age_minutes == 30
    assert both.stale is True
    assert both.full_success_at == "2026-10-17T08:00:00.000Z"
    assert cat.answer().freshness(["loans"]).stale is False


def test_freshness_not_newer_than_items(
    cat: Catalog, sync: SyncDb, clock: FakeClock
) -> None:
    """The envelope's stamps and the items come from one sync_state selection: a
    pass that commits pages and its success between the two must not show up
    in the envelope without its pages in the items."""
    cat.answer().load("loans")
    answer = cat.answer()
    sync.put("loans", 14, Name="New", Member=[page_id(1)])
    clock.advance(300)
    sync.succeed("loans", LATER)
    loaded = answer.load("loans")
    fresh = answer.freshness(["loans"])
    assert page_id(14) not in by_id(loaded.items)
    assert fresh.success_at == NOW
    # The next answer sees both.
    answer = cat.answer()
    assert page_id(14) in by_id(answer.load("loans").items)
    assert answer.freshness(["loans"]).success_at == LATER


def test_reload_takes_stamps_from_inside_its_transaction(
    cat: Catalog, sync: SyncDb, clock: FakeClock
) -> None:
    """A collection reread mid-answer reports the stamps of the rows it read,
    and caches the data_rev of the same snapshot."""
    cat.answer().load("loans")
    sync.put("loans", 14, Name="First", Member=[page_id(1)])
    answer = cat.answer()  # sees data_rev moved, success still NOW
    sync.put("loans", 15, Name="Second", Member=[page_id(1)])
    clock.advance(300)
    sync.succeed("loans", LATER)
    loaded = answer.load("loans")
    assert {page_id(14), page_id(15)} <= set(by_id(loaded.items))
    assert answer.state("loans")["data_rev"] == sync.data_rev("loans")
    assert answer.state("loans")["pages_live"] == len(loaded.items)
    assert answer.freshness(["loans"]).success_at == LATER
    assert cat.answer().load("loans") is loaded


def test_reload_is_one_snapshot(cat: Catalog, sync: SyncDb, db_path: Path) -> None:
    """A page committed while the reread is between its statements stays out of
    this read and is picked up by the next one."""
    cat.answer().load("members")
    sync.put("loans", 14, Name="Before", Member=[page_id(1)])
    other = SyncDb(db_path)
    reader = cat._conn
    assert reader is not None

    def inject(statement: str) -> None:
        if statement.lstrip().upper().startswith("SELECT") and "FROM pages" in statement:
            reader.set_trace_callback(None)
            other.put("loans", 15, Name="During", Member=[page_id(1)])

    reader.set_trace_callback(inject)
    answer = cat.answer()
    loaded = answer.load("loans")
    ids = set(by_id(loaded.items))
    assert page_id(14) in ids
    assert page_id(15) not in ids
    assert answer.state("loans")["pages_live"] == len(loaded.items)
    assert page_id(15) in by_id(cat.answer().load("loans").items)
    other.close()


def test_an_answer_takes_its_collections_and_their_states_from_one_snapshot(
    cat: Catalog, db_path: Path
) -> None:
    """A database the sync finds while an answer is between its statements is no part of
    it, rather than one with no state; the next answer has it whole."""
    cat.answer()
    reader = cat._conn
    assert reader is not None
    other = SyncDb(db_path)
    found = Source(name="found_since", data_source_id=page_id(990))
    injected: list[str] = []

    def inject(statement: str) -> None:
        # The states name `data_sources` too, within the statement that reads them.
        if (not injected and "FROM data_sources" in statement
                and "FROM sync_state" not in statement):
            injected.append(statement)
            write.ensure_source(other.conn, found, None)

    reader.set_trace_callback(inject)
    during = cat.answer()
    reader.set_trace_callback(None)

    assert injected
    assert "found_since" not in during.names
    after = cat.answer()
    assert "found_since" in after.names
    assert after.state("found_since")["collection"] == "found_since"
    other.close()


def test_window_start_moves_without_data_rev(cat: Catalog, sync: SyncDb) -> None:
    before = cat.answer().load("checkins")
    rev = sync.data_rev("checkins")
    assert cat.answer().window_start("checkins") is None
    start = datetime(2026, 10, 11, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    pruned = write.prune_window(
        sync.conn, sync.sources["checkins"], "p015", start, timezone(timedelta(hours=2)),
        db.utc_now(),
    )
    assert pruned == 0
    assert sync.data_rev("checkins") == rev
    assert cat.answer().window_start("checkins") == "2026-10-10T22:00:00.000Z"
    assert cat.answer().load("checkins") is before


@pytest.mark.parametrize("table", ["sync_state", "data_sources"])
def test_missing_state_row_is_loud(db_path: Path, clock: FakeClock, table: str) -> None:
    sync = build(db_path)
    if table == "sync_state":
        sync.conn.execute("DELETE FROM sync_state WHERE collection = 'branches'")
    else:
        sync.conn.execute("DELETE FROM pages WHERE data_source_id = ?",
                          (sync.sources["branches"].data_source_id,))
        sync.conn.execute("DELETE FROM data_sources WHERE collection = 'branches'")
    cat = Catalog(settings_for(db_path), now=clock)
    with pytest.raises(CollectionUnavailable) as caught:
        cat.answer().load("branches")
    assert caught.value.name == "branches"
    if table == "sync_state":
        with pytest.raises(CollectionUnavailable):
            cat.answer().freshness(["loans", "branches"])
        with pytest.raises(CollectionUnavailable):
            cat.answer().window_start("branches")
    # The others still answer.
    assert cat.answer().load("loans").items
    sync.close()


def test_unreadable_schema_is_unavailable(cat: Catalog, sync: SyncDb) -> None:
    sync.conn.execute("BEGIN IMMEDIATE")
    sync.conn.execute(
        "UPDATE data_sources SET schema_json = '{' WHERE collection = 'branches'")
    sync.conn.execute(
        "UPDATE sync_state SET data_rev = data_rev + 1 WHERE collection = 'branches'")
    sync.conn.execute("COMMIT")
    with pytest.raises(CollectionUnavailable):
        cat.answer().load("branches")
    assert cat.answer().load("loans").items


# --- the writer and the reader ------------------------------------------------


def test_consistent_read_under_writer(cat: Catalog, db_path: Path) -> None:
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            other = SyncDb(db_path)
            for n in range(200):
                other.put("loans", 1000 + n, Name=f"Row {n}", Member=[page_id(1)])
            other.close()
        except BaseException as exc:  # noqa: BLE001 - reported in the main thread
            errors.append(exc)

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        for _ in range(200):
            answer = cat.answer()
            loaded = answer.load("loans")
            assert len(loaded.items) == answer.state("loans")["pages_live"]
    finally:
        thread.join()
    assert not errors
    answer = cat.answer()
    assert len(answer.load("loans").items) == 202


def test_parallel_answers_from_threads(cat: Catalog, db_path: Path) -> None:
    """The MCP server runs a synchronous tool in a worker thread
    (`anyio.to_thread.run_sync`), so answers on one Catalog overlap."""
    errors: list[BaseException] = []
    start = threading.Barrier(5)

    def writer() -> None:
        try:
            other = SyncDb(db_path)
            start.wait()
            for n in range(100):
                other.put("loans", 2000 + n, Name=f"Row {n}", Member=[page_id(1)])
            other.close()
        except BaseException as exc:  # noqa: BLE001 - reported in the main thread
            errors.append(exc)

    def reader() -> None:
        try:
            start.wait()
            for _ in range(50):
                answer = cat.answer()
                loaded = answer.load("loans")
                fresh = answer.freshness(["loans", "members"])
                assert len(loaded.items) == answer.state("loans")["pages_live"]
                assert fresh.success_at == NOW
                assert answer.titles("members", [page_id(1)]) == ["Greta"]
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer)] + [
        threading.Thread(target=reader) for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(cat.answer().load("loans").items) == 102


def test_failed_reread_closes_its_transaction(cat: Catalog, sync: SyncDb) -> None:
    """A reread that fails inside its transaction rolls it back: no snapshot is
    left held, and the next answer reads afresh."""
    cat.answer().load("members")
    sync.put("loans", 14, Name="Before", Member=[page_id(1)])
    reader = cat._conn
    assert reader is not None

    def deny_pages(action: int, table: str | None, *_: object) -> int:
        if action == sqlite3.SQLITE_READ and table == "pages":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    reader.set_authorizer(deny_pages)
    asked: list[str] = []
    reader.set_trace_callback(asked.append)
    # Reaches the client in words, not as a raw sqlite3 error.
    with pytest.raises(DatabaseUnreadable) as caught:
        cat.answer().load("loans")
    assert "prohibited" in str(caught.value)
    assert asked[-1] == "ROLLBACK"
    sync.put("loans", 15, Name="After", Member=[page_id(1)])
    assert checkpoint(sync.conn)[0] == 0
    assert {page_id(14), page_id(15)} <= set(by_id(cat.answer().load("loans").items))


@pytest.mark.parametrize("by", ["refusal", "close"])
def test_a_database_put_in_the_place_of_another_is_read_anew(
    cat: Catalog, sync: SyncDb, tmp_path: Path, by: str
) -> None:
    """Its `data_rev` may be the one the pages held from the file before were read at."""
    sync.put("loans", 11, Name="Before")
    assert by_id(cat.answer().load("loans").items)[page_id(11)]["Name"] == "Before"
    whole = build(tmp_path / "whole.db")
    whole.put("loans", 11, Name="After")
    assert whole.data_rev("loans") == sync.data_rev("loans")
    if by == "close":
        cat.close()
    else:
        reader = cat._conn
        assert reader is not None
        reader.set_authorizer(lambda *_: sqlite3.SQLITE_DENY)
        with pytest.raises(DatabaseUnreadable):
            cat.answer()
    put_in_place(whole, sync)
    assert by_id(cat.answer().load("loans").items)[page_id(11)]["Name"] == "After"


def test_a_database_put_in_the_place_of_another_leads_by_its_own_schemas(
    cat: Catalog, sync: SyncDb, tmp_path: Path
) -> None:
    """A rollup leads where the schema of another collection says, held by its `data_rev`,
    which in the new file may be the one of the file before."""
    whole = build(tmp_path / "whole.db")
    for each in (sync, whole):
        with_borrowers(each)
    other = schema("loans", {"Keeper": KEEPER})
    other["properties"]["Keeper"]["relation"]["data_source_id"] = ds_id(4)
    write.store_schema(whole.conn, whole.sources["loans"], other, NOW)
    for each in (sync, whole):
        each.conn.execute("UPDATE sync_state SET data_rev = 7")
    assert cat.answer().collection("checkins").relations["Borrower"] == "members"

    cat.close()
    put_in_place(whole, sync)

    assert cat.answer().collection("checkins").relations["Borrower"] == "branches"


READS = {
    "pages": lambda answer: answer.load("loans"),
    "stamps": lambda answer: answer.freshness(["loans"]),
    "problems": lambda answer: answer.problems(),
    "marks": lambda answer: answer.meta(),
    "passes": lambda answer: answer.runs(5),
    "search": lambda answer: answer.search_failure(),
    "journal": lambda answer: answer.writes(None, None, None, 5),
}


@pytest.mark.parametrize("read", READS.values(), ids=READS)
def test_an_answer_begun_before_another_database_is_in_place_reads_none_of_it(
    cat: Catalog, sync: SyncDb, tmp_path: Path, read: Callable[[Answer], object]
) -> None:
    """What it holds is of the file before: another call may have opened the new one, or it
    would be the first itself. Asked again, the call is of the new file."""
    sync.put("loans", 11, Name="Before")
    whole = build(tmp_path / "whole.db")
    whole.put("loans", 11, Name="After")
    assert whole.data_rev("loans") == sync.data_rev("loans")
    begun, other = cat.answer(), cat.answer()

    cat.close()
    put_in_place(whole, sync)

    for late in (begun, other):
        with pytest.raises(DatabaseBusy, match=r"is busy \(opened anew\); ask again in a moment"):
            read(late)
    read(cat.answer())
    assert by_id(cat.answer().load("loans").items)[page_id(11)]["Name"] == "After"


def test_an_answer_that_read_its_pages_gives_no_stamps_of_another_database(
    cat: Catalog, sync: SyncDb, tmp_path: Path
) -> None:
    sync.put("loans", 11, Name="Before")
    whole = build(tmp_path / "whole.db")
    whole.put("loans", 11, Name="After")
    cat.answer().load("loans")
    begun = cat.answer()

    cat.close()
    put_in_place(whole, sync)
    cat.answer().load("loans")

    assert by_id(begun.load("loans").items)[page_id(11)]["Name"] == "Before"
    with pytest.raises(DatabaseBusy, match="opened anew"):
        begun.freshness(["loans"])


def test_an_answer_begun_before_the_same_database_is_opened_anew_is_refused_and_the_next_is_not(
    cat: Catalog
) -> None:
    """A read SQLite refused lets go of the file, whatever is there after."""
    begun = cat.answer()
    reader = cat._conn
    assert reader is not None
    reader.set_authorizer(lambda *_: sqlite3.SQLITE_DENY)
    with pytest.raises(DatabaseUnreadable):
        cat.answer()

    with pytest.raises(DatabaseBusy, match="opened anew"):
        begun.load("loans")
    answer = cat.answer()
    assert answer.load("loans").items and answer.freshness(["loans"]).full_success_at == NOW


def test_every_read_goes_through_an_answer() -> None:
    # Separate selections for the items and the freshness could disagree.
    for name in ("load", "freshness", "window_start", "state", "collection", "titles"):
        assert not hasattr(Catalog, name), name


def test_not_held_is_a_database_not_found() -> None:
    from trove.errors import DatabaseNotHeld

    error = DatabaseNotHeld("/x/trove.db", "SQLITE_READONLY_DIRECTORY")
    assert isinstance(error, DatabaseNotFound)
    assert "does not hold it open" in str(error)
    assert vars(catalog_module)["DatabaseNotHeld"] is DatabaseNotHeld


def test_reader_holds_no_snapshot(cat: Catalog, sync: SyncDb) -> None:
    calls = [
        lambda: cat.answer().load("loans"),
        lambda: cat.answer().freshness(["loans", "members"]),
        lambda: cat.answer().window_start("checkins"),
        lambda: cat.answer().titles("members", [page_id(1)]),
    ]
    for n, call in enumerate(calls):
        call()
        sync.put("loans", 500 + n, Name=f"After {n}", Member=[page_id(1)])
        busy = checkpoint(sync.conn)[0]
        assert busy == 0, n


def test_missing_file_is_refused_at_start(tmp_path: Path, clock: FakeClock) -> None:
    with pytest.raises(DatabaseNotFound):
        Catalog(settings_for(tmp_path / "absent.db"), now=clock)


def test_no_wal_readonly_dir_refuses(
    sync: SyncDb, db_path: Path, read_only_dir: Path, clock: FakeClock
) -> None:
    sync.close()
    assert sorted(p.name for p in read_only_dir.iterdir()) == ["trove.db"]
    read_only_dir.chmod(0o555)
    cat = Catalog(settings_for(db_path), now=clock)
    with pytest.raises(DatabaseNotFound) as caught:
        cat.answer().load("loans")
    assert "does not hold it open" in str(caught.value)
    with pytest.raises(DatabaseNotFound):
        cat.answer().freshness(["loans"])


class _RefusingConnection:
    """The reader's connection after its probe passed, refusing the next query the
    way SQLite does when the sync lets go of the file."""

    def __init__(self, real: sqlite3.Connection) -> None:
        self._real = real

    def execute(self, *args: object) -> sqlite3.Cursor:
        refusal = sqlite3.OperationalError("unable to open database file")
        refusal.sqlite_errorname = "SQLITE_CANTOPEN"
        raise refusal

    def __getattr__(self, name: str) -> object:
        return getattr(self._real, name)


def test_refusal_inside_a_read_closes_under_the_held_lock(cat: Catalog) -> None:
    """`answer()` holds the lock when `_reading` meets a refusal and calls `close()`,
    which takes it again: the lock is reentrant, or the call hangs."""
    cat.answer().freshness(["loans"])
    real = cat._conn
    assert real is not None
    cat._conn = _RefusingConnection(real)  # type: ignore[assignment]
    outcome: list[BaseException | None] = []

    def ask() -> None:
        try:
            cat.answer()
            outcome.append(None)
        except Exception as exc:  # reported in the main thread  # noqa: BLE001 - reported in the main thread
            outcome.append(exc)

    thread = threading.Thread(target=ask, daemon=True)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive(), "answer() hangs: the lock is taken again by close()"
    assert isinstance(outcome[0], DatabaseNotHeld)
    # The connection was dropped; the next call opens it afresh.
    assert cat._conn is None
    assert len(cat.answer().load("loans").items) == 2


class _ToldOfWaiting:
    """The lock `real`, that says when a thread has to wait for it."""

    def __init__(self, real: Any, waits: Callable[[], object]) -> None:
        self._real, self._waits = real, waits

    def __enter__(self) -> None:
        if not self._real.acquire(blocking=False):
            self._waits()
            self._real.acquire()

    def __exit__(self, *_: object) -> None:
        self._real.release()


def test_a_database_let_go_of_by_another_call_is_open_till_the_read_under_way_ends(
    cat: Catalog
) -> None:
    """The other thread asks to close the file with the read begun and no row of it taken. The
    read goes on once that thread waits for it or, were there nothing to wait for, is done."""
    answer = cat.answer()
    marks = answer.meta()
    real = cat._conn
    assert real is not None and marks
    waits_or_done = threading.Event()

    def let_go() -> None:
        cat.close()
        waits_or_done.set()

    other = threading.Thread(target=let_go, daemon=True)

    def execute(*args: Any) -> sqlite3.Cursor:
        other.start()
        assert waits_or_done.wait(timeout=60)
        return real.execute(*args)

    cat._lock = _ToldOfWaiting(cat._lock, waits_or_done.set)  # type: ignore[assignment]
    cat._conn = SimpleNamespace(execute=execute, close=real.close)  # type: ignore[assignment]

    assert answer.meta() == marks
    other.join(timeout=60)
    assert not other.is_alive() and cat._conn is None


def test_reads_while_writer_open(
    sync: SyncDb, db_path: Path, read_only_dir: Path, clock: FakeClock
) -> None:
    read_only_dir.chmod(0o555)
    cat = Catalog(settings_for(db_path), now=clock)
    assert len(cat.answer().load("loans").items) == 2
    sync.put("loans", 13, Name="Late", Member=[page_id(1)])
    assert len(cat.answer().load("loans").items) == 3


def test_reads_after_writer_closed(
    sync: SyncDb, db_path: Path, read_only_dir: Path, clock: FakeClock
) -> None:
    read_only_dir.chmod(0o555)
    cat = Catalog(settings_for(db_path), now=clock)
    assert cat.answer().freshness(["loans"]).stale is False
    sync.close()
    clock.now = NOW_DT + timedelta(minutes=30)
    assert len(cat.answer().load("loans").items) == 2
    fresh = cat.answer().freshness(["loans"])
    assert fresh.stale is True
    assert fresh.age_minutes == 30


def test_refusal_then_writer_opens(
    sync: SyncDb, db_path: Path, read_only_dir: Path, clock: FakeClock
) -> None:
    sync.close()
    read_only_dir.chmod(0o555)
    cat = Catalog(settings_for(db_path), now=clock)
    with pytest.raises(DatabaseNotFound):
        cat.answer().load("loans")
    read_only_dir.chmod(0o755)
    writer = SyncDb(db_path)
    read_only_dir.chmod(0o555)
    assert len(cat.answer().load("loans").items) == 2
    writer.close()


def _v1(path: Path) -> None:
    """A file the sync made at db_schema 1 and has not migrated yet."""
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    for statement in db._V1.split(";\n"):
        if statement.strip():
            conn.execute(statement)
    db.set_meta(conn, "db_schema", "1", NOW)
    conn.execute("INSERT INTO sync_state(collection, success_at) VALUES ('loans', ?)", (NOW,))
    conn.close()


def test_an_older_schema_is_refused_in_words_until_the_sync_migrates(
    db_path: Path, clock: FakeClock
) -> None:
    _v1(db_path)
    cat = Catalog(settings_for(db_path), now=clock)

    with pytest.raises(DatabaseSchema) as caught:
        cat.answer()
    assert f"schema 1, this server reads schemas {db.MIN_READ_SCHEMA} to {db.SCHEMA_VERSION}" \
        in str(caught.value)
    assert "start trove-sync" in str(caught.value)

    # The sync of this version migrates the file; the same Catalog then answers.
    db.open_writer(db_path).close()
    assert cat.answer().state("loans")["success_at"] == NOW


def test_a_newer_schema_with_no_word_of_its_readers_is_refused_in_words(
    cat: Catalog, sync: SyncDb
) -> None:
    db.set_meta(sync.conn, "db_schema", str(db.SCHEMA_VERSION + 1), NOW)
    sync.conn.execute("DELETE FROM sync_meta WHERE key = 'db_read_schema'")

    with pytest.raises(DatabaseSchema) as caught:
        cat.answer()
    assert f"schema {db.SCHEMA_VERSION + 1}, this server reads" in str(caught.value)
    assert "update the server" in str(caught.value)


def test_a_newer_schema_that_only_adds_to_what_this_server_reads_is_read(
    cat: Catalog, sync: SyncDb
) -> None:
    # Its writer says a reader of this version reads it.
    db.set_meta(sync.conn, "db_schema", str(db.SCHEMA_VERSION + 1), NOW)
    db.set_meta(sync.conn, "db_read_schema", str(db.SCHEMA_VERSION), NOW)

    assert cat.answer().names


def test_a_newer_schema_that_changes_what_this_server_reads_is_refused(
    cat: Catalog, sync: SyncDb
) -> None:
    db.set_meta(sync.conn, "db_schema", str(db.SCHEMA_VERSION + 1), NOW)
    db.set_meta(sync.conn, "db_read_schema", str(db.SCHEMA_VERSION + 1), NOW)

    with pytest.raises(DatabaseSchema) as caught:
        cat.answer()
    assert "update the server" in str(caught.value)


def test_the_check_of_a_reader_at_schema_5_takes_a_file_of_schema_6(
    db_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # This code, set to schema 5: a reader that has the `db_read_schema` check and
    # knows V6 only adds a column. The servers of schema 5 running now have no such check.
    db.open_writer(db_path).close()
    monkeypatch.setattr(db, "SCHEMA_VERSION", 5)

    cat = Catalog(settings_for(db_path), now=clock)

    assert cat.answer().names
    assert cat.answer().writes(None, None, None, 10) == []


def test_a_file_of_schema_6_has_no_bodies_to_read_and_is_refused_until_the_sync_migrates(
    db_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # read_body reads `bodies` (schema 7): the sync is rolled out first.
    with monkeypatch.context() as m:
        m.setattr(db, "SCHEMA_VERSION", 6)
        db.open_writer(db_path).close()
    cat = Catalog(settings_for(db_path), now=clock)

    with pytest.raises(DatabaseSchema) as caught:
        cat.answer()
    assert "schema 6" in str(caught.value)

    db.open_writer(db_path).close()
    assert cat.answer().names


def test_a_file_of_schema_8_has_no_counts_of_bodies_and_is_refused_until_the_sync_migrates(
    db_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # status reads bodies_pending and the rest (schema 9): the sync is rolled out first.
    with monkeypatch.context() as m:
        m.setattr(db, "SCHEMA_VERSION", 8)
        db.open_writer(db_path).close()
    cat = Catalog(settings_for(db_path), now=clock)

    with pytest.raises(DatabaseSchema) as caught:
        cat.answer()
    assert "schema 8" in str(caught.value)

    db.open_writer(db_path).close()
    assert cat.answer().names


def test_a_reader_of_schema_8_reads_a_file_of_schema_9(
    db_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # V9 only adds columns a reader of 8 does not ask for.
    db.open_writer(db_path).close()
    monkeypatch.setattr(db, "SCHEMA_VERSION", 8)
    monkeypatch.setattr(db, "MIN_READ_SCHEMA", 7)

    assert Catalog(settings_for(db_path), now=clock).answer().names


def test_a_file_older_than_this_server_reads_is_refused_until_the_sync_migrates(
    db_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as m:
        m.setattr(db, "SCHEMA_VERSION", db.MIN_READ_SCHEMA - 1)
        db.open_writer(db_path).close()

    with pytest.raises(DatabaseSchema) as caught:
        Catalog(settings_for(db_path), now=clock).answer()
    assert "start trove-sync" in str(caught.value)


def test_a_file_that_is_not_a_database_is_refused_in_words(db_path: Path, clock: FakeClock) -> None:
    db_path.write_bytes(b"not a database at all, just bytes" * 200)
    cat = Catalog(settings_for(db_path), now=clock)

    with pytest.raises(DatabaseUnreadable) as caught:
        cat.answer()
    assert str(db_path) in str(caught.value)
    assert isinstance(caught.value, TroveError)


class _FailingConnection:
    """The reader's connection raising `error` on every query from now on."""

    def __init__(self, real: sqlite3.Connection, error: Exception) -> None:
        self._real = real
        self._error = error

    def execute(self, *args: object) -> sqlite3.Cursor:
        raise self._error

    def __getattr__(self, name: str) -> object:
        return getattr(self._real, name)


@pytest.mark.parametrize("code", ["SQLITE_BUSY", "SQLITE_LOCKED", "SQLITE_BUSY_SNAPSHOT"])
def test_a_busy_database_is_a_refusal_to_ask_again(cat: Catalog, code: str) -> None:
    cat.answer()
    busy = sqlite3.OperationalError("database is locked")
    busy.sqlite_errorname = code
    cat._conn = _FailingConnection(cat._conn, busy)  # type: ignore[arg-type,assignment]

    with pytest.raises(DatabaseBusy) as caught:
        cat.answer()
    assert "busy" in str(caught.value)
    assert "ask again" in str(caught.value)
    assert not isinstance(caught.value, DatabaseUnreadable)


def test_a_misuse_of_sqlite_is_not_dressed_as_an_unreadable_file(cat: Catalog) -> None:
    """ProgrammingError is a bug of this code: it goes out as it is."""
    cat.answer()
    cat._conn = _FailingConnection(  # type: ignore[assignment]
        cat._conn, sqlite3.ProgrammingError("Cannot operate on a closed database.")  # type: ignore[arg-type]
    )

    with pytest.raises(sqlite3.ProgrammingError):
        cat.answer()


def test_refusal_names_sqlite_reason_only_for_the_known_codes() -> None:
    assert catalog_module.NOT_HELD == frozenset({
        "SQLITE_READONLY_DIRECTORY",
        "SQLITE_CANTOPEN",
        "SQLITE_READONLY_RECOVERY",
        "SQLITE_READONLY_CANTINIT",
    })


# --- schema map ----------------------------------------------------------------


def test_schema_map() -> None:
    schema = {"properties": {
        "Name": {"id": "aaaa", "name": "Name", "type": "title"},
        "Due": {"id": "bbbb", "name": "Due", "type": "date"},
    }}
    sm = SchemaMap.from_json(json.dumps(schema), None)
    assert sm.name_of("bbbb") == "Due"
    assert sm.name_of("zzzz") is None
    assert sm.id_of("Due") == "bbbb"
    assert sm.id_of("Nope") is None
    assert sm.type_of("aaaa") == "title"
    assert sm.type_of("zzzz") is None
    assert sm.title_name() == "Name"
    assert sm.names() == {"aaaa": "Name", "bbbb": "Due"}


@pytest.mark.parametrize("text", ["{", "[]", '{"properties": []}',
                                  '{"properties": {"X": {"id": "x", "type": "date"}}}'])
def test_schema_map_refuses_what_it_cannot_read(text: str) -> None:
    with pytest.raises(ValueError):
        SchemaMap.from_json(text, None)


def test_freshness_is_a_value() -> None:
    fresh = Freshness(None, None, True, "w", None, None, None, None)
    assert fresh.envelope()["stale"] is True


@pytest.mark.parametrize("raises", [False, True])
def test_a_snapshot_keeps_what_ended_and_rolls_back_what_raised(
    tmp_path: Path, raises: bool
) -> None:
    """The one frame of the catalog's snapshots (`answer`, a collection's reload,
    a condition on the body): ended, its transaction is committed; raised, rolled
    back, and the error goes through."""
    conn = sqlite3.connect(tmp_path / "snapshot.db", isolation_level=None)
    try:
        conn.execute("CREATE TABLE example_db (n INTEGER)")
        try:
            with catalog_module._snapshot(conn):
                assert conn.in_transaction
                conn.execute("INSERT INTO example_db VALUES (1)")
                if raises:
                    raise ValueError("a read failed")
        except ValueError:
            assert raises
        assert not conn.in_transaction
        kept = conn.execute("SELECT count(*) FROM example_db").fetchone()[0]
        assert kept == (0 if raises else 1)
    finally:
        conn.close()
