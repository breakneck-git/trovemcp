"""The sync database: schema, writer, read-only reader.

Every id and value here is invented.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import NOW as SYNCED_AT
from db_fixtures import SyncDb, host_settings, page_id

from trove import db, sources
from trove.errors import DatabaseNotFound, DatabaseUnfit, TroveError
from trove.settings import Settings
from trove.sync import write

README = Path(__file__).resolve().parents[1] / "README.md"
NOW = "2026-10-17T07:30:00.000Z"
SOURCE = "00000000-0000-4000-8000-0000000000d1"

SPEC_COLUMNS = {
    "data_sources": [
        "id", "collection", "title", "schema_json", "schema_at", "schema_prev_json",
    ],
    "pages": [
        "id", "data_source_id", "props_json", "version", "last_edited_time",
        "created_time", "synced_at", "gone_at", "incomplete_json", "fetched_at",
        "icon_json", "parent_json",
    ],
    "sync_state": [
        "collection", "attempt_at", "attempt_kind", "attempt_error", "success_at",
        "full_success_at", "full_error", "pages_live", "window_start", "data_rev",
        "attempt_http", "full_error_at", "bodies_pending", "bodies_first_done_at",
        "bodies_sweep_at",
    ],
    "sync_runs": [
        "id", "kind", "collection", "started_at", "finished_at", "ok", "error",
        "requests", "http_429", "pages_read", "pages_upserted", "pages_gone",
        "gone_refuted", "gone_unchecked", "pages_pruned", "rel_seen", "rel_moved", "rel_reread", "rel_deferred",
        "seen_lag_max_s", "pages_refused",
    ],
    "sync_meta": ["key", "value", "updated_at"],
    "writes": [
        "id", "created_at", "finished_at", "profile", "profiles_sha", "caller", "op",
        "target_kind", "target_id", "collection", "idempotency_key", "request_hash",
        "state", "reason", "before_json", "after_json", "version_before", "version_after",
        "notion_request_id", "reverted_by", "reverts", "peer_uid",
    ],
    "bodies": [
        "page_id", "markdown", "body_version", "lossless", "render_rev", "page_edited_at",
        "synced_at", "too_large", "error",
    ],
    "body_queue": ["page_id", "reason", "queued_at", "not_before", "attempts", "last_error"],
}


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "trove.db"


def test_tables_and_columns_match_spec(db_path: Path) -> None:
    conn = db.open_writer(db_path)
    for table, expected in SPEC_COLUMNS.items():
        got = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
        assert got == expected, table


def test_writer_enables_wal(db_path: Path) -> None:
    conn = db.open_writer(db_path)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_reader_waits_for_a_busy_database(db_path: Path) -> None:
    db.open_writer(db_path).close()
    reader = db.open_reader(db_path)
    assert reader.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_migrate_is_idempotent(db_path: Path) -> None:
    db.open_writer(db_path).close()
    conn = db.open_writer(db_path)
    row = conn.execute("SELECT value FROM sync_meta WHERE key='db_schema'").fetchone()
    assert row[0] == "13"
    assert db.migrate(conn) == db.SCHEMA_VERSION == 13


def test_a_new_database_is_said_in_the_log_with_what_went_with_one_before(
    db_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db.open_writer(db_path).close()
    assert "the database is new" in caplog.text and "journal of writes" in caplog.text
    caplog.clear()
    db.open_writer(db_path).close()
    assert "new" not in caplog.text


def test_reader_cannot_write(db_path: Path) -> None:
    db.open_writer(db_path).close()
    reader = db.open_reader(db_path)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        reader.execute(
            "INSERT INTO sync_meta(key, value, updated_at) VALUES ('x', 'y', 'z')"
        )


def test_reader_sees_writer_commits(db_path: Path) -> None:
    writer = db.open_writer(db_path)
    reader = db.open_reader(db_path)
    before = reader.execute("PRAGMA data_version").fetchone()[0]
    assert reader.execute("SELECT count(*) FROM data_sources WHERE id != 'pages'").fetchone()[0] == 0

    writer.execute(
        "INSERT INTO data_sources(id, collection) VALUES (?, 'widgets')", (SOURCE,)
    )

    assert reader.execute("PRAGMA data_version").fetchone()[0] != before
    row = reader.execute("SELECT collection FROM data_sources WHERE id=?", (SOURCE,))
    assert row.fetchone()[0] == "widgets"


def test_reader_missing_file_is_loud(db_path: Path) -> None:
    with pytest.raises(DatabaseNotFound) as caught:
        db.open_reader(db_path)
    assert isinstance(caught.value, TroveError)
    assert str(db_path) in str(caught.value)
    assert not db_path.exists()


def test_meta_rejects_unknown_key(db_path: Path) -> None:
    conn = db.open_writer(db_path)
    with pytest.raises(ValueError):
        db.set_meta(conn, "token", "not-a-real-secret", NOW)
    db.set_meta(conn, "host", "testhost", NOW)
    row = conn.execute(
        "SELECT value, updated_at FROM sync_meta WHERE key='host'"
    ).fetchone()
    assert tuple(row) == ("testhost", NOW)


# -- further cases ----------------------------------------------------------

PLAN_DDL = """
CREATE TABLE data_sources(id TEXT PRIMARY KEY, collection TEXT NOT NULL UNIQUE,
  title TEXT, schema_json TEXT, schema_at TEXT, schema_prev_json TEXT);
CREATE TABLE pages(id TEXT PRIMARY KEY,
  data_source_id TEXT NOT NULL REFERENCES data_sources(id),
  props_json TEXT NOT NULL, version TEXT NOT NULL, last_edited_time TEXT NOT NULL,
  created_time TEXT NOT NULL, synced_at TEXT NOT NULL, gone_at TEXT,
  incomplete_json TEXT, fetched_at TEXT, icon_json TEXT, parent_json TEXT);
CREATE INDEX pages_by_source ON pages(data_source_id);
CREATE TABLE sync_state(collection TEXT PRIMARY KEY, attempt_at TEXT,
  attempt_kind TEXT, attempt_error TEXT, success_at TEXT, full_success_at TEXT,
  full_error TEXT, pages_live INTEGER NOT NULL DEFAULT 0, window_start TEXT,
  data_rev INTEGER NOT NULL DEFAULT 0, attempt_http INTEGER, full_error_at TEXT,
  bodies_pending INTEGER, bodies_first_done_at TEXT, bodies_sweep_at TEXT);
CREATE TABLE sync_runs(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, collection TEXT,
  started_at TEXT NOT NULL, finished_at TEXT, ok INTEGER NOT NULL DEFAULT 0, error TEXT,
  requests INTEGER NOT NULL DEFAULT 0, http_429 INTEGER NOT NULL DEFAULT 0,
  pages_read INTEGER NOT NULL DEFAULT 0, pages_upserted INTEGER NOT NULL DEFAULT 0,
  pages_gone INTEGER NOT NULL DEFAULT 0, gone_refuted INTEGER NOT NULL DEFAULT 0,
  gone_unchecked INTEGER NOT NULL DEFAULT 0, pages_pruned INTEGER NOT NULL DEFAULT 0,
  rel_seen INTEGER NOT NULL DEFAULT 0, rel_moved INTEGER NOT NULL DEFAULT 0,
  rel_reread INTEGER NOT NULL DEFAULT 0, rel_deferred INTEGER NOT NULL DEFAULT 0,
  seen_lag_max_s REAL, pages_refused INTEGER NOT NULL DEFAULT 0);
CREATE INDEX sync_runs_by_start ON sync_runs(started_at);
CREATE TABLE sync_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE writes(id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, finished_at TEXT,
  profile TEXT, profiles_sha TEXT, caller TEXT, op TEXT NOT NULL,
  target_kind TEXT, target_id TEXT, collection TEXT,
  idempotency_key TEXT UNIQUE, request_hash TEXT,
  state TEXT NOT NULL
    CHECK (state IN ('pending', 'done', 'refused', 'failed', 'unknown', 'dry_run')),
  reason TEXT, before_json TEXT, after_json TEXT,
  version_before TEXT, version_after TEXT,
  notion_request_id TEXT, reverted_by INTEGER REFERENCES writes(id), reverts INTEGER REFERENCES writes(id),
  peer_uid INTEGER);
CREATE INDEX writes_by_target ON writes(target_id);
CREATE INDEX writes_by_created ON writes(created_at);
CREATE TABLE bodies(page_id TEXT PRIMARY KEY, markdown TEXT, body_version TEXT,
  lossless INTEGER, render_rev INTEGER NOT NULL, page_edited_at TEXT NOT NULL,
  synced_at TEXT NOT NULL, too_large TEXT, error TEXT);
CREATE TABLE body_queue(page_id TEXT PRIMARY KEY,
  reason TEXT NOT NULL
    CHECK (reason IN ('first', 'edited', 'same_minute', 'refresh', 'sweep', 'render')),
  queued_at TEXT NOT NULL, not_before TEXT, attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT);
"""


def _squash(sql: str) -> str:
    return " ".join(sql.split())


def test_stored_ddl_equals_the_plan(db_path: Path) -> None:
    conn = db.open_writer(db_path)
    stored = {
        row[0]: _squash(row[1])
        for row in conn.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL")
    }
    planned = {}
    for statement in PLAN_DDL.split(";\n"):
        if statement.strip():
            made = re.search(r"CREATE (?:TABLE|INDEX) (\w+)", statement)
            assert made, statement
            planned[made.group(1)] = _squash(statement)
    assert stored == planned


def test_writer_refuses_a_database_newer_than_the_code(db_path: Path) -> None:
    db.open_writer(db_path).close()
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE sync_meta SET value=? WHERE key='db_schema'", (str(db.SCHEMA_VERSION + 1),)
    )
    raw.commit()
    raw.close()
    with pytest.raises(DatabaseUnfit, match="newer"):
        db.open_writer(db_path)


def test_v5_database_gets_the_row_a_revert_reverts_keeping_its_writes(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A database the code of schema 5 left, with a write and the revert of it.
    with monkeypatch.context() as m:
        m.setattr(db, "SCHEMA_VERSION", 5)
        old = db.open_writer(db_path)
    assert "reverts" not in [r[1] for r in old.execute("PRAGMA table_info(writes)")]
    old.execute("INSERT INTO writes(id, created_at, op, state) VALUES (1, ?, 'update_page', "
                "'done')", (NOW,))
    old.execute("INSERT INTO writes(id, created_at, op, state) VALUES (2, ?, 'revert', "
                "'done')", (NOW,))
    old.execute("UPDATE writes SET reverted_by = 2 WHERE id = 1")
    old.commit()
    old.close()

    conn = db.open_writer(db_path)

    assert conn.execute("SELECT value FROM sync_meta WHERE key='db_schema'").fetchone()[0] == "13"
    assert [tuple(r) for r in conn.execute("SELECT id, reverted_by, reverts FROM writes")] == [
        (1, 2, None), (2, None, None)]
    # Opened again: nothing more to do, no error.
    conn.close()
    assert db.migrate(db.open_writer(db_path)) == 13


def test_v1_database_migrates_to_the_current_version_keeping_its_rows(db_path: Path) -> None:
    # A database the code of schema 1 left: its DDL, its meta, rows in every table.
    raw = sqlite3.connect(db_path)
    v1 = (
        PLAN_DDL.replace(", attempt_http INTEGER", "").replace(", full_error_at TEXT", "")
        .replace(",\n  bodies_pending INTEGER, bodies_first_done_at TEXT, bodies_sweep_at TEXT", "")
        .replace(", fetched_at TEXT, icon_json TEXT, parent_json TEXT", "")
        .replace(", pages_refused INTEGER NOT NULL DEFAULT 0", "")
        .split("CREATE TABLE writes")[0]
    )
    assert "attempt_http" not in v1 and "fetched_at" not in v1 and "writes" not in v1
    assert "pages_refused" not in v1
    raw.executescript(v1)
    raw.executescript(f"""
        INSERT INTO sync_meta VALUES ('db_schema', '1', '{NOW}');
        INSERT INTO data_sources(id, collection) VALUES ('{SOURCE}', 'loans');
        INSERT INTO pages(id, data_source_id, props_json, version, last_edited_time,
          created_time, synced_at) VALUES ('p1', '{SOURCE}', '{{}}', 'v', '{NOW}', '{NOW}', '{NOW}');
        INSERT INTO sync_state(collection, attempt_at, attempt_error, pages_live, data_rev)
          VALUES ('loans', '{NOW}', 'Notion answered 404 (object_not_found)', 1, 7);
        INSERT INTO sync_runs(kind, collection, started_at, ok) VALUES ('full', 'loans', '{NOW}', 1);
    """)
    raw.commit()
    raw.close()

    conn = db.open_writer(db_path)

    row = conn.execute("SELECT value FROM sync_meta WHERE key='db_schema'").fetchone()
    assert row[0] == str(db.SCHEMA_VERSION)
    state = dict(conn.execute("SELECT * FROM sync_state WHERE collection = 'loans'").fetchone())
    assert state == {
        "collection": "loans", "attempt_at": NOW, "attempt_kind": None,
        "attempt_error": "Notion answered 404 (object_not_found)", "success_at": None,
        "full_success_at": None, "full_error": None, "pages_live": 1, "window_start": None,
        "data_rev": 7, "attempt_http": None, "full_error_at": None,
        "bodies_pending": None, "bodies_first_done_at": None, "bodies_sweep_at": None,
    }
    assert [tuple(r) for r in conn.execute("SELECT id FROM pages")] == [("p1",)]
    assert [tuple(r) for r in conn.execute("SELECT collection FROM data_sources WHERE id != 'pages'")] == [("loans",)]
    assert conn.execute("SELECT count(*) FROM sync_runs").fetchone()[0] == 1
    # The migrated file is the same as a new one.
    fresh = db.open_writer(db_path.with_name("fresh.db"))
    for table in ("sync_state", "sync_runs"):
        sql = "SELECT sql FROM sqlite_master WHERE name = ?"
        stored = conn.execute(sql, (table,)).fetchone()[0]
        assert _squash(stored) == _squash(fresh.execute(sql, (table,)).fetchone()[0]), table
    assert conn.execute("SELECT pages_refused FROM sync_runs").fetchone()[0] == 0


def test_utc_now_has_the_database_format() -> None:
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", db.utc_now())


@pytest.mark.parametrize("name", ["a#b.db", "a?b.db", "%41.db", "sp ace.db"])
def test_reader_opens_exactly_the_file_it_is_given(tmp_path: Path, name: str) -> None:
    path = tmp_path / name
    writer = db.open_writer(path)
    writer.execute(
        "INSERT INTO data_sources(id, collection) VALUES (?, 'widgets')", (SOURCE,)
    )
    before = sorted(p.name for p in tmp_path.iterdir())

    reader = db.open_reader(path)

    assert reader.execute("SELECT collection FROM data_sources WHERE id != 'pages'").fetchone()[0] == "widgets"
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        reader.execute("DELETE FROM data_sources")
    assert sorted(p.name for p in tmp_path.iterdir()) == before


def test_two_processes_can_create_the_same_database(tmp_path: Path) -> None:
    # A round is cheap, and a writer that does not wait for the other fails only in some.
    paths = [str(tmp_path / f"new{round_}.db") for round_ in range(40)]
    script = str(Path(__file__).with_name("database_creator.py"))
    ends = socket.socketpair()
    procs = []
    try:
        for end in ends:
            procs.append(subprocess.Popen(
                [sys.executable, script, str(end.fileno()), *paths], pass_fds=[end.fileno()],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
            # The child's copy is the only one left: when it dies the other is told.
            end.close()
        # A process that fails ends, and ends the other: the time is only for one that hangs.
        said = [proc.communicate(timeout=120) for proc in procs]
    finally:
        for end in ends:
            end.close()
        for proc in procs:
            proc.kill()
            proc.communicate()
    want = [str(db.SCHEMA_VERSION)] * len(paths)
    assert [out.split() for out, _ in said] == [want, want], "\n".join(err for _, err in said)


def test_a_migration_with_a_trigger_body_runs_whole(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A trigger body has its own ';' before END: it is one statement, not two.
    v_next = """
CREATE TABLE audit(page TEXT NOT NULL);
CREATE TRIGGER pages_audit AFTER INSERT ON pages BEGIN
  INSERT INTO audit(page) VALUES (new.id);
END;
CREATE INDEX audit_by_page ON audit(page); CREATE INDEX audit_by_page2 ON audit(page);
"""
    monkeypatch.setattr(db, "SCHEMA_VERSION", db.SCHEMA_VERSION + 1)
    monkeypatch.setitem(db._MIGRATIONS, db.SCHEMA_VERSION, v_next)

    conn = db.open_writer(db_path)

    conn.execute("INSERT INTO data_sources(id, collection) VALUES (?, 'loans')", (SOURCE,))
    conn.execute(
        "INSERT INTO pages(id, data_source_id, props_json, version, last_edited_time,"
        " created_time, synced_at) VALUES ('p1', ?, '{}', 'v', ?, ?, ?)",
        (SOURCE, NOW, NOW, NOW),
    )
    assert [tuple(r) for r in conn.execute("SELECT page FROM audit")] == [("p1",)]
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE name LIKE '%audit%'")}
    assert names == {"audit", "pages_audit", "audit_by_page", "audit_by_page2"}


def test_a_migration_ending_in_an_incomplete_statement_is_refused_whole(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The trigger lost its END: the text after the last complete ';' must not
    # be dropped in silence, and nothing of the migration may stay applied.
    v_next = """
CREATE TABLE audit(page TEXT NOT NULL);
CREATE TRIGGER pages_audit AFTER INSERT ON pages BEGIN
  INSERT INTO audit(page) VALUES (new.id);
"""
    db.open_writer(db_path).close()
    monkeypatch.setattr(db, "SCHEMA_VERSION", db.SCHEMA_VERSION + 1)
    monkeypatch.setitem(db._MIGRATIONS, db.SCHEMA_VERSION, v_next)

    with pytest.raises(ValueError, match="incomplete statement.*CREATE TRIGGER pages_audit"):
        db.open_writer(db_path)

    raw = sqlite3.connect(db_path)
    try:
        version = raw.execute("SELECT value FROM sync_meta WHERE key='db_schema'").fetchone()
        audit = raw.execute("SELECT name FROM sqlite_master WHERE name LIKE '%audit%'").fetchall()
    finally:
        raw.close()
    assert version == (str(db.SCHEMA_VERSION - 1),)  # the version before the refused one
    assert audit == []


def _spy_connections(monkeypatch: pytest.MonkeyPatch) -> list[sqlite3.Connection]:
    opened: list[sqlite3.Connection] = []
    real = sqlite3.connect

    def connect(*args, **kwargs):
        conn = real(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    return opened


def _is_closed(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute("SELECT 1")
    except sqlite3.ProgrammingError:
        return True
    return False


def test_writer_closes_its_connection_when_migrate_fails(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.open_writer(db_path).close()
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE sync_meta SET value=? WHERE key='db_schema'", (str(db.SCHEMA_VERSION + 1),)
    )
    raw.commit()
    raw.close()
    opened = _spy_connections(monkeypatch)

    with pytest.raises(DatabaseUnfit, match="newer"):
        db.open_writer(db_path)

    assert opened and all(_is_closed(conn) for conn in opened)


def test_writer_refuses_a_file_that_stays_out_of_wal(monkeypatch: pytest.MonkeyPatch) -> None:
    # An in-memory database answers `memory` to the switch, as a filesystem
    # without shared memory answers `delete`: the writer must not go on.
    opened = _spy_connections(monkeypatch)

    with pytest.raises(DatabaseUnfit, match="WAL.*memory"):
        db.open_writer(Path(":memory:"))

    assert len(opened) == 1
    assert _is_closed(opened[0])


# The MCP server reads under an account that may not write into the database's
# directory: 0550 here stands for that account.
@pytest.fixture
def read_only_dir(db_path: Path) -> Iterator[Callable[[], None]]:
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    folder = db_path.parent

    def lock() -> None:
        folder.chmod(0o550)

    yield lock
    folder.chmod(0o750)


def _header_mode(path: Path) -> int:
    """Byte 18 of the file header: 1 is rollback journal, 2 is WAL."""
    with open(path, "rb") as file:
        return file.read(19)[18]


def _db_files(path: Path) -> list[str]:
    return sorted(p.name for p in path.parent.iterdir())


def _writer_with_a_row(path: Path) -> sqlite3.Connection:
    writer = db.open_writer(path)
    writer.execute("INSERT INTO data_sources(id, collection) VALUES (?, 'widgets')", (SOURCE,))
    return writer


def test_closed_writer_leaves_a_file_a_reader_opens_without_writing_the_directory(
    db_path: Path, read_only_dir: Callable[[], None], caplog: pytest.LogCaptureFixture
) -> None:
    writer = _writer_with_a_row(db_path)

    with caplog.at_level(logging.INFO, logger="trove.db"):
        db.close_writer(writer, db_path)
    read_only_dir()

    reader = db.open_reader(db_path)
    assert reader.execute("SELECT collection FROM data_sources WHERE id != 'pages'").fetchone()[0] == "widgets"
    assert _db_files(db_path) == ["trove.db"]
    assert _header_mode(db_path) == 1
    assert "left in rollback mode" in caplog.text


def test_closing_writer_keeps_wal_at_once_while_a_reader_holds_the_file(
    db_path: Path, read_only_dir: Callable[[], None], caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writer = _writer_with_a_row(db_path)
    reader = db.open_reader(db_path)
    reader.execute("SELECT count(*) FROM data_sources WHERE id != 'pages'").fetchone()

    def slept(seconds: float) -> None:
        raise AssertionError(f"the close slept {seconds} s")

    asked: list[str] = []
    writer.set_trace_callback(asked.append)
    with caplog.at_level(logging.INFO, logger="trove.db"), monkeypatch.context() as patch:
        patch.setattr("time.sleep", slept)
        db.close_writer(writer, db_path)

    # Asked for once: SQLite refuses it with no wait of its own, and it is not tried again
    # until the reader leaves, as the switch to WAL is until another writer does.
    assert [sql for sql in asked if "journal_mode" in sql] == ["PRAGMA journal_mode=DELETE"]
    assert _db_files(db_path) == ["trove.db", "trove.db-shm", "trove.db-wal"]
    assert "kept WAL: a reader holds it" in caplog.text
    reader.close()
    read_only_dir()
    again = db.open_reader(db_path)
    assert again.execute("SELECT collection FROM data_sources WHERE id != 'pages'").fetchone()[0] == "widgets"


def test_reader_left_open_over_a_stop_sees_rows_after_the_writer_returns_to_wal(
    db_path: Path, read_only_dir: Callable[[], None]
) -> None:
    db.close_writer(_writer_with_a_row(db_path), db_path)
    read_only_dir()
    reader = db.open_reader(db_path)
    assert reader.execute("SELECT count(*) FROM data_sources WHERE id != 'pages'").fetchone()[0] == 1

    db_path.parent.chmod(0o750)
    writer = db.open_writer(db_path)
    assert writer.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    writer.execute(
        "INSERT INTO data_sources(id, collection) VALUES (?, 'gadgets')",
        ("00000000-0000-4000-8000-0000000000d2",),
    )
    read_only_dir()

    assert reader.execute("SELECT count(*) FROM data_sources WHERE id != 'pages'").fetchone()[0] == 2
    db_path.parent.chmod(0o750)
    writer.close()


def test_repair_turns_a_wal_header_without_its_files_into_rollback(
    db_path: Path, read_only_dir: Callable[[], None]
) -> None:
    # A plain close by the last connection removes -wal and -shm but keeps the
    # WAL header: the state a reader leaving mid-switch puts close_writer in.
    _writer_with_a_row(db_path).close()
    assert _db_files(db_path) == ["trove.db"]
    assert _header_mode(db_path) == 2

    db._repair_wal_header(db_path)

    assert _db_files(db_path) == ["trove.db"]
    assert _header_mode(db_path) == 1
    read_only_dir()
    reader = db.open_reader(db_path)
    assert reader.execute("SELECT collection FROM data_sources WHERE id != 'pages'").fetchone()[0] == "widgets"


def test_closing_writer_mid_transaction_raises_and_still_leaves_a_readable_file(
    db_path: Path, read_only_dir: Callable[[], None], caplog: pytest.LogCaptureFixture
) -> None:
    # The switch fails on the open transaction, not on a reader; close() then
    # ends it as the last connection and keeps the WAL header. (A transaction
    # that already wrote gets no error: SQLite answers `wal` and stays.)
    writer = _writer_with_a_row(db_path)
    writer.execute("BEGIN IMMEDIATE")

    with (
        caplog.at_level(logging.INFO, logger="trove.db"),
        pytest.raises(sqlite3.OperationalError, match="within a transaction"),
    ):
        db.close_writer(writer, db_path)

    assert _db_files(db_path) == ["trove.db"]
    assert _header_mode(db_path) == 1
    assert "left in rollback mode" in caplog.text
    read_only_dir()
    reader = db.open_reader(db_path)
    assert reader.execute("SELECT collection FROM data_sources WHERE id != 'pages'").fetchone()[0] == "widgets"


def _duplicate(writer: sqlite3.Connection, method: str) -> None:
    """Insert the row of `_writer_with_a_row` again, through one of the three
    statement methods: each fails on the primary key."""
    insert = "INSERT INTO data_sources(id, collection) VALUES (?, 'widgets')"
    if method == "execute":
        writer.execute(insert, (SOURCE,))
    elif method == "executemany":
        writer.executemany(insert, [(SOURCE,)])
    else:
        writer.executescript(insert.replace("?", f"'{SOURCE}'"))


STATEMENT_METHODS = ["execute", "executemany", "executescript"]


@pytest.mark.parametrize("method", STATEMENT_METHODS)
def test_closing_writer_while_a_failed_statement_unwinds_leaves_a_readable_file(
    db_path: Path, read_only_dir: Callable[[], None], method: str
) -> None:
    # The writer is closed from a `finally` the error passes through, inside a
    # transaction, so the switch to rollback fails and only the repair after
    # close() leaves the file right.
    writer = _writer_with_a_row(db_path)
    writer.execute("BEGIN IMMEDIATE")

    with pytest.raises(sqlite3.Error) as raised:
        try:
            _duplicate(writer, method)
        finally:
            db.close_writer(writer, db_path)

    error = raised.value.__context__ or raised.value
    assert isinstance(error, sqlite3.IntegrityError)
    assert _db_files(db_path) == ["trove.db"]
    assert _header_mode(db_path) == 1
    read_only_dir()
    reader = db.open_reader(db_path)
    assert reader.execute("SELECT collection FROM data_sources WHERE id != 'pages'").fetchone()[0] == "widgets"


@pytest.mark.parametrize("method", STATEMENT_METHODS)
def test_a_cursor_that_fails_to_close_leaves_the_error_of_the_statement(
    db_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    writer = _writer_with_a_row(db_path)

    def refuse(cursor: sqlite3.Cursor) -> None:
        raise sqlite3.ProgrammingError("close refused")

    monkeypatch.setattr(db._WriterCursor, "close", refuse)

    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        _duplicate(writer, method)
    writer.close()


def test_closing_writer_mid_transaction_that_wrote_still_leaves_a_readable_file(
    db_path: Path, read_only_dir: Callable[[], None], caplog: pytest.LogCaptureFixture
) -> None:
    # A transaction that already wrote: the switch raises nothing and answers
    # `wal` (SQLite 3.49.1), close() ends the transaction as the last
    # connection and keeps the WAL header without -wal. Only the repair after
    # it leaves rollback mode; the uncommitted row is gone.
    writer = _writer_with_a_row(db_path)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute(
        "INSERT INTO data_sources(id, collection) VALUES (?, 'gadgets')",
        ("00000000-0000-4000-8000-0000000000d2",),
    )
    assert writer.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "wal"

    with caplog.at_level(logging.INFO, logger="trove.db"):
        db.close_writer(writer, db_path)

    assert _db_files(db_path) == ["trove.db"]
    assert _header_mode(db_path) == 1
    assert "left in rollback mode" in caplog.text
    read_only_dir()
    reader = db.open_reader(db_path)
    rows = reader.execute("SELECT collection FROM data_sources WHERE id != 'pages'").fetchall()
    assert [row[0] for row in rows] == ["widgets"]


class _ReaderLeavesDuringSwitch(sqlite3.Connection):
    """A writer whose reader closes right after the switch to rollback failed."""

    reader: sqlite3.Connection | None = None
    switch_failed = False

    def execute(self, sql, *args):
        try:
            return super().execute(sql, *args)
        except sqlite3.OperationalError:
            if sql == "PRAGMA journal_mode=DELETE":
                self.switch_failed = True
            raise
        finally:
            if sql == "PRAGMA journal_mode=DELETE" and self.reader is not None:
                self.reader.close()


def test_closing_writer_repairs_the_file_when_the_reader_leaves_mid_switch(
    db_path: Path, read_only_dir: Callable[[], None]
) -> None:
    _writer_with_a_row(db_path).close()
    writer = sqlite3.connect(db_path, factory=_ReaderLeavesDuringSwitch, isolation_level=None)
    assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    writer.reader = db.open_reader(db_path)
    writer.reader.execute("SELECT count(*) FROM data_sources WHERE id != 'pages'").fetchone()

    db.close_writer(writer, db_path)

    assert writer.switch_failed
    assert _db_files(db_path) == ["trove.db"]
    assert _header_mode(db_path) == 1
    read_only_dir()
    reader = db.open_reader(db_path)
    assert reader.execute("SELECT collection FROM data_sources WHERE id != 'pages'").fetchone()[0] == "widgets"


def test_the_writer_says_the_oldest_schema_a_reader_reads_the_file_with(
    db_path: Path,
) -> None:
    # V6 only adds a column a reader of 5 does not ask for, V7 tables it does not
    # read, V8 a column of sync_state only the sync reads, V9 columns of it a
    # reader of 5 does not ask for, V10 a column of sync_runs read by `SELECT *`,
    # V11 a column of writes read by `SELECT *`, V12 the ids of its targets spelled
    # as the API spells them, V13 columns of pages a reader before does not select.
    conn = db.open_writer(db_path)
    meta = dict(conn.execute("SELECT key, value FROM sync_meta").fetchall())
    assert (meta["db_schema"], meta["db_read_schema"]) == ("13", "5")
    assert db.reader_needs(13) == 5
    assert db.reader_needs(10) == 5 and db.reader_needs(9) == 5 and db.reader_needs(8) == 5 and db.reader_needs(7) == 5
    assert db.reader_needs(12) == 5 and db.reader_needs(11) == 5
    assert db.reader_needs(6) == 5 and db.reader_needs(5) == 5


def test_a_file_at_the_current_schema_without_the_word_gets_it_when_opened(
    db_path: Path,
) -> None:
    db.open_writer(db_path).close()
    raw = sqlite3.connect(db_path)
    raw.execute("DELETE FROM sync_meta WHERE key = 'db_read_schema'")
    raw.commit()
    raw.close()

    conn = db.open_writer(db_path)

    row = conn.execute("SELECT value FROM sync_meta WHERE key = 'db_read_schema'").fetchone()
    assert row[0] == "5"


def test_the_word_for_readers_comes_in_the_same_transaction_as_the_schema(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A reader between the migration and anything after it sees both or neither.
    with monkeypatch.context() as m:
        m.setattr(db, "SCHEMA_VERSION", 5)
        db.open_writer(db_path).close()
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.execute("DELETE FROM sync_meta WHERE key = 'db_read_schema'")  # a writer before the mark

    assert db._migrate_one(conn) == 6

    meta = dict(conn.execute("SELECT key, value FROM sync_meta").fetchall())
    assert (meta["db_schema"], meta["db_read_schema"]) == ("6", "5")


def test_a_writer_overtaken_by_a_newer_one_leaves_its_word_for_readers_alone(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Writer A, code N (VN only adds), ends its migrations; before it says what
    # readers need, writer B, code N+1 (it renames a column), takes the file to N+1.
    db.open_writer(db_path).close()
    a_at, b_at = db.SCHEMA_VERSION + 1, db.SCHEMA_VERSION + 2
    monkeypatch.setattr(db, "SCHEMA_VERSION", a_at)
    monkeypatch.setitem(db._MIGRATIONS, a_at, "ALTER TABLE writes ADD COLUMN extra TEXT;")
    monkeypatch.setattr(db, "_ADDITIVE", db._ADDITIVE | {a_at})
    real_locked = db.locked
    overtaken: list[bool] = []

    def writer_b() -> None:
        b = sqlite3.connect(db_path, isolation_level=None)
        b.execute("BEGIN IMMEDIATE")
        b.execute("ALTER TABLE writes RENAME COLUMN extra TO renamed")
        b.execute("UPDATE sync_meta SET value = ? WHERE key IN ('db_schema', 'db_read_schema')",
                  (str(b_at),))
        b.execute("COMMIT")
        b.close()

    @contextlib.contextmanager
    def locked(conn: sqlite3.Connection) -> Iterator[None]:
        # The model a file is told by (`_is_ahead_of_its_version`) says no version.
        at = conn.execute("SELECT value FROM sync_meta WHERE key = 'db_schema'").fetchone()
        if at is not None and at[0] == str(a_at) and not overtaken:
            overtaken.append(True)
            writer_b()
        with real_locked(conn):
            yield

    monkeypatch.setattr(db, "locked", locked)

    with pytest.raises(DatabaseUnfit, match="newer than this code"):
        db.open_writer(db_path)

    raw = sqlite3.connect(db_path)
    meta = dict(raw.execute("SELECT key, value FROM sync_meta").fetchall())
    assert (meta["db_schema"], meta["db_read_schema"]) == (str(b_at), str(b_at))


# -- who may read the file -----------------------------------------------------------


def _others(path: Path) -> int:
    return path.stat().st_mode & 0o007


def test_a_new_database_and_its_wal_files_are_not_readable_by_others(tmp_path: Path) -> None:
    """The database holds the workspace's data: under the usual umask 022 it would
    come out 0644, readable by every account on the machine."""
    path = tmp_path / "trove.db"
    old = os.umask(0o022)
    try:
        conn = db.open_writer(path)
        try:
            conn.execute("CREATE TABLE probe (a)")
            files = [path, Path(f"{path}-wal"), Path(f"{path}-shm")]
            assert all(f.exists() for f in files)
            assert [_others(f) for f in files] == [0, 0, 0]
        finally:
            conn.close()
    finally:
        os.umask(old)


def test_an_existing_database_readable_by_others_is_closed_to_them(tmp_path: Path) -> None:
    path = tmp_path / "trove.db"
    db.open_writer(path).close()
    path.chmod(0o644)

    db.open_writer(path).close()

    assert path.stat().st_mode & 0o777 == 0o640


def _of_another(path: Path, *, wal: bool = False, script: str = "") -> sqlite3.Connection:
    """The database of another program, open; what it committed last is in its -wal."""
    conn = sqlite3.connect(path, isolation_level=None)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(script or "CREATE TABLE contacts (name TEXT);"
                       "INSERT INTO contacts VALUES ('Someone Invented');")
    return conn


def _closed(path: Path) -> None:
    _of_another(path).close()


def _closed_in_wal(path: Path) -> None:
    _of_another(path, wal=True).close()


def _killed_in_wal(path: Path) -> None:
    """Its last commits are in the -wal alone, which nobody holds open."""
    made = path.with_name("made.db")
    conn = _of_another(made, wal=True)
    for end in ("", "-wal"):
        path.with_name(path.name + end).write_bytes(
            made.with_name(made.name + end).read_bytes())
    conn.close()
    made.unlink()
    assert path.with_name(path.name + "-wal").stat().st_size > 0


def _with_a_table_of_our_name(path: Path) -> None:
    _of_another(path, script="CREATE TABLE sync_meta (id INTEGER, at TEXT);").close()


@pytest.mark.parametrize(
    "made", [_closed, _closed_in_wal, _killed_in_wal, _with_a_table_of_our_name])
def test_the_database_of_another_program_is_refused_and_not_touched(
    db_path: Path, made: Callable[[Path], None]
) -> None:
    made(db_path)
    db_path.chmod(0o644)
    before = _files_beside(db_path)

    for _ in range(2):
        with pytest.raises(DatabaseUnfit, match="another program"):
            db.open_writer(db_path)

    after = _files_beside(db_path)
    if made is _killed_in_wal:
        # What it holds is in the -wal, and SQLite reads that by an index of its own.
        after.pop(db_path.name + "-shm")
    assert after == before
    assert db_path.stat().st_mode & 0o777 == 0o644


def _files_beside(path: Path) -> dict[str, bytes]:
    return {file.name: file.read_bytes() for file in path.parent.glob(path.name + "*")}


def _with_a_schema_of_its_own(path: Path, version: str, more: str = "") -> None:
    _of_another(path, script=f"CREATE TABLE sync_meta (key TEXT PRIMARY KEY, value{more});"
                f"INSERT INTO sync_meta(key, value) VALUES ('db_schema', {version});").close()


@pytest.mark.parametrize("version", ["'spring'", "NULL", "x'00ff'", "0", "-1", "9e999"])
def test_a_sync_meta_whose_schema_is_no_version_of_ours_is_of_another_program(
    db_path: Path, version: str
) -> None:
    _with_a_schema_of_its_own(db_path, version)
    before = db_path.read_bytes()

    with pytest.raises(DatabaseUnfit, match="another program"):
        db.open_writer(db_path)

    assert db_path.read_bytes() == before


@pytest.mark.parametrize("more", [
    "", ", updated_at TEXT", ", updated_at TEXT); CREATE TABLE pages (id TEXT"],
    ids=["two columns", "our columns", "our columns and pages"])
@pytest.mark.parametrize("version", ["'1'", "'5'", "13", "'14'"])
def test_a_schema_that_could_be_ours_does_not_make_a_database_ours(
    db_path: Path, version: str, more: str
) -> None:
    """Another program may keep its own `sync_meta (key, value)` and number its schema."""
    _with_a_schema_of_its_own(db_path, version, more)
    db_path.chmod(0o644)
    before = _files_beside(db_path)

    with pytest.raises(DatabaseUnfit, match="another program"):
        db.open_writer(db_path)

    assert _files_beside(db_path) == before
    assert db_path.stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("damage, named", [
    *((f"UPDATE sync_meta SET value = {value} WHERE key = 'db_schema'", "`db_schema`")
      for value in ("'spring'", "''", "x'00ff'", "'0'", "'-1'",
                    # Versions, but older than the tables: a migration would run again.
                    "'1'", "'3'", "'4'", "'5 '", "'9'", "'12'")),
    ("DELETE FROM sync_meta WHERE key = 'db_schema'", "`db_schema`"),
    *((f"DROP TABLE {table}", f"`{table}`")
      for table in ("data_sources", "pages", "sync_state", "sync_runs", "sync_meta"))])
def test_a_damaged_database_of_ours_is_not_said_to_be_of_another_program(
    db_path: Path, damage: str, named: str
) -> None:
    """The advice to name a new file would leave the journal of writes in the old one."""
    db.close_writer(db.open_writer(db_path), db_path)
    raw = sqlite3.connect(db_path)
    raw.execute(damage)
    raw.commit()
    raw.close()
    before = _files_beside(db_path)

    with pytest.raises(DatabaseUnfit) as refusal:
        db.open_writer(db_path)

    said = str(refusal.value)
    assert "it is damaged" in said and named in said and "do not delete it" in said
    assert '"A damaged database"' in said and "## A damaged database\n" in README.read_text()
    assert "another program" not in said and "new one" not in said
    assert _files_beside(db_path) == before


def _left_by_the_schema_before(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as older:
        older.setattr(db, "SCHEMA_VERSION", db.SCHEMA_VERSION - 1)
        db.close_writer(db.open_writer(path), path)


def test_a_database_another_writer_migrates_at_that_moment_is_not_damaged(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its columns are looked at, and only then its version: the other way round, those of
    the new version would be found under the old one."""
    _left_by_the_schema_before(db_path, monkeypatch)
    look, looks = db._columns, []

    def as_another_migrates(conn: sqlite3.Connection) -> set[tuple[str, str]]:
        looks.append(conn)
        if len(looks) == 1:
            db.close_writer(db.open_writer(db_path), db_path)
        return look(conn)

    monkeypatch.setattr(db, "_columns", as_another_migrates)

    conn = db.open_writer(db_path)

    assert looks and db._current_version(conn) == db.SCHEMA_VERSION
    conn.close()


def test_a_virtual_table_of_a_module_sqlite_lacks_does_not_keep_the_database_from_migrating(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The index of the bodies is one, and the sync may run on a SQLite without it."""
    _left_by_the_schema_before(db_path, monkeypatch)
    raw = sqlite3.connect(db_path)
    raw.execute("PRAGMA writable_schema = ON")
    raw.execute("INSERT INTO sqlite_master(type, name, tbl_name, rootpage, sql) VALUES "
                "('table', 'words', 'words', 0, 'CREATE VIRTUAL TABLE words USING lacking(text)')")
    raw.commit()
    raw.close()

    conn = db.open_writer(db_path)

    assert db._current_version(conn) == db.SCHEMA_VERSION
    with pytest.raises(sqlite3.OperationalError, match="no such module: lacking"):
        conn.execute("SELECT * FROM words")
    conn.close()


def _a_text(path: Path) -> None:
    path.write_text("a list of invented contacts\n" * 100)


def _with_a_hot_journal(path: Path) -> None:
    """Its program was killed in a transaction that had begun to write the file."""
    made = path.with_name("made.db")
    conn = _of_another(made)
    conn.execute("PRAGMA cache_size = 1")
    conn.execute("PRAGMA cache_spill = 1")
    conn.execute("BEGIN IMMEDIATE")
    conn.executemany("INSERT INTO contacts VALUES (?)", [("x" * 3000,)] * 50)
    for end in ("", "-journal"):
        path.with_name(path.name + end).write_bytes(
            made.with_name(made.name + end).read_bytes())
    conn.execute("ROLLBACK")
    conn.close()
    made.unlink()


@pytest.mark.parametrize(("made", "error"), [
    (_a_text, sqlite3.DatabaseError), (_with_a_hot_journal, DatabaseUnfit)])
def test_a_file_the_writer_itself_refuses_keeps_its_mode(
    db_path: Path, made: Callable[[Path], None], error: type[Exception]
) -> None:
    """The read-only look cannot read these, so it is the writer's that refuses."""
    made(db_path)
    db_path.chmod(0o644)

    with pytest.raises(error):
        db.open_writer(db_path)

    assert db_path.stat().st_mode & 0o777 == 0o644


def test_a_database_another_program_keeps_locked_keeps_its_mode(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect = sqlite3.connect

    class Hasty(db.WriterConnection):
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            return super().execute(sql.replace("busy_timeout=5000", "busy_timeout=0"), parameters)

    def hasty(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        return connect(*args, **{**kwargs, "factory": Hasty})

    held = _of_another(db_path)
    held.execute("BEGIN EXCLUSIVE")
    db_path.chmod(0o644)
    monkeypatch.setattr(sqlite3, "connect", hasty)
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            db.open_writer(db_path)
        assert db_path.stat().st_mode & 0o777 == 0o644
    finally:
        held.close()


def _nothing(path: Path) -> None:
    path.write_bytes(b"")


def _no_tables(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA user_version = 0")
    conn.execute("VACUUM")
    conn.close()


@pytest.mark.parametrize("made", [_nothing, _no_tables])
def test_a_file_with_nothing_in_it_becomes_the_database(
    db_path: Path, made: Callable[[Path], None]
) -> None:
    made(db_path)

    conn = db.open_writer(db_path)

    assert db.migrate(conn) == db.SCHEMA_VERSION
    conn.close()


def test_an_in_memory_database_leaves_no_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)

    with pytest.raises(DatabaseUnfit, match="WAL"):
        db.open_writer(Path(":memory:"))

    assert list(tmp_path.iterdir()) == []


def _settings(path: Path) -> Settings:
    return host_settings(path=path)


def test_threads_sharing_the_writer_each_read_the_collections_whole(db_path: Path) -> None:
    """The daemon's sync loop and its write calls read the collections over one
    connection, with the same statement, at once."""
    writer = db.open_writer(db_path)
    with db.transaction(writer):
        for n in range(12):
            writer.execute(
                "INSERT INTO data_sources(id, collection) VALUES (?, ?)",
                (f"{SOURCE[:-2]}{n:02d}", f"example_db_{n:02d}"),
            )
    settings = _settings(db_path)
    whole = sources.names(writer, settings)
    wrong: list[str] = []

    def read() -> None:
        for _ in range(1500):
            try:
                got = sources.names(writer, settings)
            except Exception as exc:  # noqa: BLE001 - whatever breaks is the failure to report
                wrong.append(repr(exc))
                return
            if got != whole:
                wrong.append(f"{len(got)} names of {len(whole)}")
                return

    threads = [threading.Thread(target=read) for _ in range(4)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        writer.close()

    assert wrong == []


@pytest.mark.parametrize("through_cursor", [False, True])
def test_the_rows_of_a_statement_are_those_of_the_moment_it_ran(
    db_path: Path, through_cursor: bool
) -> None:
    """Rows read later come from no statement still open on the shared connection:
    nothing another thread does in between is seen in them, or disturbs them."""
    writer = db.open_writer(db_path)
    try:
        with db.transaction(writer):
            for n in range(3):
                writer.execute("INSERT INTO data_sources(id, collection) VALUES (?, ?)",
                               (f"{SOURCE[:-1]}{n}", f"example_db_{n}"))
        sql = "SELECT title FROM data_sources WHERE collection LIKE 'example_db%' ORDER BY rowid"
        held = writer.cursor().execute(sql) if through_cursor else writer.execute(sql)
        writer.execute("UPDATE data_sources SET title = 'after'")

        assert [row["title"] for row in held] == [None] * 3
    finally:
        writer.close()


def test_a_v6_file_gets_the_body_tables_once_and_a_reader_of_6_still_reads_it(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as m:
        m.setattr(db, "SCHEMA_VERSION", 6)
        old = db.open_writer(db_path)
    old.execute("INSERT INTO data_sources(id, collection) VALUES (?, 'widgets')", (SOURCE,))
    old.execute("INSERT INTO pages(id, data_source_id, props_json, version, last_edited_time, "
                "created_time, synced_at) VALUES ('p1', ?, '{}', 'v', ?, ?, ?)",
                (SOURCE, NOW, NOW, NOW))
    old.commit()
    old.close()

    def state() -> tuple[list, list]:
        conn = db.open_writer(db_path)
        try:
            ddl = sorted(tuple(r) for r in conn.execute("SELECT name, sql FROM sqlite_master"))
            rows = [tuple(r) for r in conn.execute("SELECT id FROM pages")]
            meta = conn.execute("SELECT value FROM sync_meta WHERE key IN "
                                "('db_schema', 'db_read_schema') ORDER BY key").fetchall()
            return ddl, rows + [tuple(r) for r in meta]
        finally:
            conn.close()

    first = state()
    assert first == state()
    assert ("p1",) in first[1] and ("5",) in first[1] and (str(db.SCHEMA_VERSION),) in first[1]
    assert {"bodies", "body_queue"} <= {name for name, _sql in first[0]}
    with monkeypatch.context() as m:
        m.setattr(db, "SCHEMA_VERSION", 6)
        m.setattr(db, "MIN_READ_SCHEMA", 5)  # a reader of 6 read files from 5 on
        assert db.readable(7, 5)


# -- V12: the journal's targets as the API spells an id -------------------------------

VIEW = "00000000-0000-4000-a000-000000000001"
TARGETS = [
    (1, "update_view", "0000000000004000A000000000000001"),  # no dashes, upper case
    (2, "update_page", "00000000-0000-4000-A000-000000000002"),  # upper case
    (3, "update_page", "{00000000-0000-4000-a000-000000000003}"),  # in braces
    (4, "update_page", "00000000-0000-4000-a000-000000000004"),  # as the API spells it
    (5, "create_page", None),
    (6, "update_page", "not an id"),
]


def _v11_with_targets(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A file the code of schema 11 left, the journal's targets spelled as each
    request spelled them."""
    with monkeypatch.context() as m:
        m.setattr(db, "SCHEMA_VERSION", 11)
        old = db.open_writer(db_path)
    for row_id, op, target in TARGETS:
        old.execute("INSERT INTO writes(id, created_at, op, state, target_id) "
                    "VALUES (?, ?, ?, 'done', ?)", (row_id, NOW, op, target))
    old.commit()
    old.close()


def _run(path: Path, sql: str) -> None:
    raw = sqlite3.connect(path)
    try:
        raw.execute(sql)
        raw.commit()
    finally:
        raw.close()


def _targets(path: Path) -> tuple[str, list[tuple]]:
    raw = sqlite3.connect(path)
    try:
        version = raw.execute("SELECT value FROM sync_meta WHERE key='db_schema'").fetchone()[0]
        rows = [tuple(r) for r in raw.execute("SELECT id, target_id FROM writes ORDER BY id")]
    finally:
        raw.close()
    return version, rows


def test_a_v11_file_has_the_targets_of_its_journal_spelled_as_the_api_spells_them(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _v11_with_targets(db_path, monkeypatch)

    conn = db.open_writer(db_path)

    assert _targets(db_path) == ("13", [
        (1, VIEW),
        (2, "00000000-0000-4000-a000-000000000002"),
        (3, "00000000-0000-4000-a000-000000000003"),
        (4, "00000000-0000-4000-a000-000000000004"),
        (5, None),
        (6, "not an id"),
    ])
    sql = "SELECT id FROM writes WHERE target_id = ?"
    assert [r[0] for r in conn.execute(sql, (VIEW,))] == [1]
    plan = [row[-1] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, (VIEW,))]
    assert any("INDEX writes_by_target" in step for step in plan), plan


def test_a_v11_file_with_a_target_that_is_no_utf8_is_migrated(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daemon would start on the file no more. The rows beside it are spelled anew."""
    _v11_with_targets(db_path, monkeypatch)
    raw = sqlite3.connect(db_path)
    raw.execute("UPDATE writes SET target_id = CAST(x'41ff' AS TEXT) WHERE id = 1")
    raw.commit()
    raw.close()

    conn = db.open_writer(db_path)

    rows = conn.execute("SELECT hex(target_id), typeof(target_id) FROM writes ORDER BY id")
    held, spelled = rows.fetchall()[:2]
    assert tuple(held) == ("41FF", "text")
    assert bytes.fromhex(spelled[0]).decode() == "00000000-0000-4000-a000-000000000002"
    conn.close()


def test_the_targets_of_the_journal_are_spelled_once(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _v11_with_targets(db_path, monkeypatch)
    db.open_writer(db_path).close()
    migrated = _targets(db_path)

    conn = db.open_writer(db_path)
    before = conn.total_changes
    assert db.migrate(conn) == 13
    assert db._canonical_targets(conn) == 0
    assert conn.total_changes == before
    conn.close()
    assert _targets(db_path) == migrated


def test_a_v12_migration_broken_halfway_leaves_the_file_at_11_and_the_next_start_ends_it(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Broken off at the second row it writes, whichever that is, one written already."""
    _v11_with_targets(db_path, monkeypatch)
    before = _targets(db_path)
    spelled = [f"00000000-0000-4000-a000-{n:012}" for n in (1, 2, 3)]
    assert not {target for _id, target in before[1]} & set(spelled)
    _run(db_path, "CREATE TRIGGER stop BEFORE UPDATE ON writes WHEN EXISTS "
                  f"(SELECT 1 FROM writes WHERE target_id IN {tuple(spelled)}) "
                  "BEGIN SELECT RAISE(ABORT, 'the disk went away'); END")

    with pytest.raises(sqlite3.IntegrityError, match="the disk went away"):
        db.open_writer(db_path)
    assert _targets(db_path) == ("11", before[1])

    _run(db_path, "DROP TRIGGER stop")
    db.open_writer(db_path).close()
    assert _targets(db_path)[0] == "13"
    assert _targets(db_path)[1][:3] == list(enumerate(spelled, 1))


def test_the_code_of_schema_11_reads_a_file_at_12(monkeypatch: pytest.MonkeyPatch) -> None:
    assert 12 in db._ADDITIVE
    with monkeypatch.context() as m:
        m.setattr(db, "SCHEMA_VERSION", 11)
        m.setattr(db, "MIN_READ_SCHEMA", 9)  # that code's own
        assert db.readable(12, db.reader_needs(12))


def test_the_code_of_schema_12_reads_a_file_at_13_and_this_code_none_before_13(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.open_writer(db_path).close()
    raw = sqlite3.connect(db_path)
    needs = raw.execute("SELECT value FROM sync_meta WHERE key='db_read_schema'").fetchone()[0]
    raw.close()

    # This code reads the icon and parent of each page: a file before 13 has neither.
    assert 13 in db._ADDITIVE and db.MIN_READ_SCHEMA == 13
    assert not db.readable(12, None) and db.readable(13, int(needs))
    with monkeypatch.context() as m:
        m.setattr(db, "SCHEMA_VERSION", 12)
        m.setattr(db, "MIN_READ_SCHEMA", 9)  # that code's own
        assert db.readable(13, int(needs))


def test_the_times_of_pages_are_read_for_those_asked_alone(sync_db: SyncDb) -> None:
    """A collection may hold many pages and few go: the rest are not looked at."""
    loans = sync_db.sources["loans"]
    asked = [page_id(11), page_id(12), page_id(1), page_id(999)]
    sync_db.gone("loans", [page_id(12)])

    def work() -> int:
        """The steps SQLite takes to read the times."""
        steps = 0

        def step() -> None:
            nonlocal steps
            steps += 1

        sync_db.conn.set_progress_handler(step, 1)
        try:
            # Of the live pages of the collection: 12 is gone, 1 a member, 999 nowhere.
            assert write.read_times(sync_db.conn, loans, asked) == {page_id(11): SYNCED_AT}
            assert write.read_times(sync_db.conn, loans, []) == {}
        finally:
            sync_db.conn.set_progress_handler(None, 0)
        return steps

    few = work()
    for n in range(200, 400):
        sync_db.put("loans", n, Name=f"Loan {n}")
    assert work() < 2 * few
