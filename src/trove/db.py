"""The sync database: SQLite in WAL mode, one writer, read-only readers.

Only the sync daemon writes here, by one connection that its sync loop and its
write socket share: every statement, run to its last row, and every transaction on
it holds the connection's lock, so a statement of one thread never lands inside
another's open transaction nor stays open beside another's. The MCP server opens the file read-only. SQLite on
the sync host (the daemon's uv-managed Python) is 3.49.1, so nothing
newer than 3.49 may be used, and JSON is stored as TEXT.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from typing import Any, Self

from trove.errors import (
    KEEP_DAMAGED,
    NO_VERSION,
    DatabaseNotFound,
    DatabaseNotReadable,
    DatabaseUnfit,
)

log = logging.getLogger("trove.db")

SCHEMA_VERSION: int = 13
# The oldest schema this code reads: an older file the sync must migrate first.
# A migration that only adds, whose addition the reader then reads, raises it
# to that schema: a bump decides both this and `_ADDITIVE`.
MIN_READ_SCHEMA: int = 13

# The pseudo-collection of pages outside databases: its name, and
# the id of its `data_sources` row, which no Notion id can be.
PAGES = "pages"

# How long a connection waits for one that holds the file locked, seconds.
BUSY_S = 5

# How often the pseudo-collection `pages` is swept whole (`sync/outside.py`): once a
# day, not every full pass, for a sweep reads every page shared with the integration.
SWEEP_S = 86400

# The key of `sync_meta` that holds the data sources confirmed gone, a JSON object: id
# as `data_sources` has it -> when it was confirmed (`GONE_AT`).
GONE_KEY = "sources.gone"

# The only keys sync_meta accepts. A secret has no key to be stored under.
META_KEYS = frozenset(
    {
        "db_schema",
        "db_read_schema",
        "sync_version",
        "host",
        "process_started_at",
        # When the sync made this database in place of one it had worked on before, gone
        # or emptied since.
        "made_anew_at",
        # When the process last stopped on being asked to; "" while it runs, and
        # left as it was when it ended any other way.
        "process_stopped_at",
        # The `process_stopped_at` the process found at its start: "" when the
        # one before it ended any other way than on being asked to (or there was none).
        "previous_stopped_at",
        "timezone",
        # The last row of the journal `writes` the scrub of signed links went
        # through (`write_journal.scrub_signed_links`).
        "journal.scrubbed_through",
        # The `process_started_at` of the last process that keeps no more of a person
        # than `flatten.PERSON_KEYS` (`sync/people.py`).
        "people.kept_by",
        # How the index of the text of page bodies stands (`body_search`): the version
        # of the text, the process that keeps it, how far it is built.
        "body_index",
        GONE_KEY,
    }
)

# `kind` of sync_runs has no CHECK: later versions add values without a migration.
_V1 = """
CREATE TABLE data_sources(id TEXT PRIMARY KEY, collection TEXT NOT NULL UNIQUE,
  title TEXT, schema_json TEXT, schema_at TEXT, schema_prev_json TEXT);
CREATE TABLE pages(id TEXT PRIMARY KEY,
  data_source_id TEXT NOT NULL REFERENCES data_sources(id),
  props_json TEXT NOT NULL, version TEXT NOT NULL, last_edited_time TEXT NOT NULL,
  created_time TEXT NOT NULL, synced_at TEXT NOT NULL, gone_at TEXT,
  incomplete_json TEXT);
CREATE INDEX pages_by_source ON pages(data_source_id);
CREATE TABLE sync_state(collection TEXT PRIMARY KEY, attempt_at TEXT,
  attempt_kind TEXT, attempt_error TEXT, success_at TEXT, full_success_at TEXT,
  full_error TEXT, pages_live INTEGER NOT NULL DEFAULT 0, window_start TEXT,
  data_rev INTEGER NOT NULL DEFAULT 0);
CREATE TABLE sync_runs(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, collection TEXT,
  started_at TEXT NOT NULL, finished_at TEXT, ok INTEGER NOT NULL DEFAULT 0, error TEXT,
  requests INTEGER NOT NULL DEFAULT 0, http_429 INTEGER NOT NULL DEFAULT 0,
  pages_read INTEGER NOT NULL DEFAULT 0, pages_upserted INTEGER NOT NULL DEFAULT 0,
  pages_gone INTEGER NOT NULL DEFAULT 0, gone_refuted INTEGER NOT NULL DEFAULT 0,
  gone_unchecked INTEGER NOT NULL DEFAULT 0, pages_pruned INTEGER NOT NULL DEFAULT 0,
  rel_seen INTEGER NOT NULL DEFAULT 0, rel_moved INTEGER NOT NULL DEFAULT 0,
  rel_reread INTEGER NOT NULL DEFAULT 0, rel_deferred INTEGER NOT NULL DEFAULT 0,
  seen_lag_max_s REAL);
CREATE INDEX sync_runs_by_start ON sync_runs(started_at);
CREATE TABLE sync_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
"""

# The HTTP status Notion gave the data source itself, GET or query: 403 / 404 mean
# it is removed or unshared. Rows of a v1 file get NULL.
_V2 = """
ALTER TABLE sync_state ADD COLUMN attempt_http INTEGER;
"""

# The journal of writes through the daemon: one row a call,
# refusals and dry runs included; only the daemon writes it. `pages.fetched_at`
# is when the API answer a row was made from came: an upsert from an older
# answer is skipped. Rows of a v2 file get NULL and take any upsert.
_V3 = """
CREATE TABLE writes(id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, finished_at TEXT,
  profile TEXT, profiles_sha TEXT, caller TEXT, op TEXT NOT NULL,
  target_kind TEXT, target_id TEXT, collection TEXT,
  idempotency_key TEXT UNIQUE, request_hash TEXT,
  state TEXT NOT NULL CHECK (state IN ('pending', 'done', 'refused', 'failed', 'dry_run')),
  reason TEXT, before_json TEXT, after_json TEXT,
  version_before TEXT, version_after TEXT,
  notion_request_id TEXT, reverted_by INTEGER REFERENCES writes(id));
CREATE INDEX writes_by_target ON writes(target_id);
CREATE INDEX writes_by_created ON writes(created_at);
ALTER TABLE pages ADD COLUMN fetched_at TEXT;
"""

# A write whose outcome nobody can tell is `unknown`.
# SQLite cannot change a CHECK in place: the table is built again and the rows
# copied, ids and all. The old one is renamed out first, so the new table's DDL
# is the plain one a fresh file gets.
_V4 = """
ALTER TABLE writes RENAME TO writes_v3;
DROP INDEX writes_by_target;
DROP INDEX writes_by_created;
CREATE TABLE writes(id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, finished_at TEXT,
  profile TEXT, profiles_sha TEXT, caller TEXT, op TEXT NOT NULL,
  target_kind TEXT, target_id TEXT, collection TEXT,
  idempotency_key TEXT UNIQUE, request_hash TEXT,
  state TEXT NOT NULL
    CHECK (state IN ('pending', 'done', 'refused', 'failed', 'unknown', 'dry_run')),
  reason TEXT, before_json TEXT, after_json TEXT,
  version_before TEXT, version_after TEXT,
  notion_request_id TEXT, reverted_by INTEGER REFERENCES writes(id));
INSERT INTO writes SELECT * FROM writes_v3;
DROP TABLE writes_v3;
CREATE INDEX writes_by_target ON writes(target_id);
CREATE INDEX writes_by_created ON writes(created_at);
"""

_PAGES_TITLE = "Pages outside databases"
_PAGES_SCHEMA = json.dumps({
    "object": "data_source", "id": PAGES,
    "title": [{"type": "text", "plain_text": _PAGES_TITLE, "text": {"content": _PAGES_TITLE}}],
    "properties": {"title": {"id": "title", "name": "title", "type": "title", "title": {}}},
})

# Pages outside databases are a collection of their own: their
# rows need a `data_sources` row to point at. One stored under the name before (an
# override could take any name then) moves aside, its marks and its passes with it:
# a pass of it is no sweep of the pages. A sync_state row and passes of that name
# left without their data source go, so the pages start unmarked and unswept.
_V5 = f"""
UPDATE sync_state SET collection = 'pages_' || (
  SELECT substr(replace(id, '-', ''), -8) FROM data_sources WHERE collection = '{PAGES}')
WHERE collection = '{PAGES}'
  AND EXISTS (SELECT 1 FROM data_sources WHERE collection = '{PAGES}');
UPDATE sync_runs SET collection = 'pages_' || (
  SELECT substr(replace(id, '-', ''), -8) FROM data_sources WHERE collection = '{PAGES}')
WHERE collection = '{PAGES}'
  AND EXISTS (SELECT 1 FROM data_sources WHERE collection = '{PAGES}');
UPDATE data_sources SET collection = 'pages_' || substr(replace(id, '-', ''), -8)
WHERE collection = '{PAGES}';
DELETE FROM sync_state WHERE collection = '{PAGES}';
DELETE FROM sync_runs WHERE collection = '{PAGES}';
INSERT INTO data_sources(id, collection, title, schema_json)
  VALUES ('{PAGES}', '{PAGES}', '{_PAGES_TITLE}', '{_PAGES_SCHEMA}');
INSERT INTO sync_state(collection) VALUES ('{PAGES}');
"""

# The row a revert reverts, written when its row opens: a revert that fails
# part way is no less tied to it than one done, which `reverted_by` marks.
_V6 = """
ALTER TABLE writes ADD COLUMN reverts INTEGER REFERENCES writes(id);
"""

# Bodies of pages, kept by the sync (`sync/bodies.py`): the markdown `read_body`
# would answer, and the queue of pages whose body is to be read. No key points at
# `pages`: the sync deletes the rows of a page pruned or gone itself
# (`sync/body_queue.py` `forget`).
_V7 = """
CREATE TABLE bodies(page_id TEXT PRIMARY KEY, markdown TEXT, body_version TEXT,
  lossless INTEGER, render_rev INTEGER NOT NULL, page_edited_at TEXT NOT NULL,
  synced_at TEXT NOT NULL, too_large TEXT, error TEXT);
CREATE TABLE body_queue(page_id TEXT PRIMARY KEY,
  reason TEXT NOT NULL
    CHECK (reason IN ('first', 'edited', 'same_minute', 'refresh', 'sweep', 'render')),
  queued_at TEXT NOT NULL, not_before TEXT, attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT);
"""

# When the last full pass of the collection that failed began (a stop is no
# failure): a collection behind its schema whose full pass failed since the
# change pushes no full tick (`PUSHES_FULL`). Only the sync reads it.
_V8 = """
ALTER TABLE sync_state ADD COLUMN full_error_at TEXT;
"""

# How the bodies of a collection stand, for `inspect_sync`; written by the sync's
# worker of bodies alone (`sync/body_queue.py` `count`): how many of its pages
# are queued, when none was left to read a first time, when the sweep last
# queued any. NULL in a collection whose bodies were never queued.
_V9 = """
ALTER TABLE sync_state ADD COLUMN bodies_pending INTEGER;
ALTER TABLE sync_state ADD COLUMN bodies_first_done_at TEXT;
ALTER TABLE sync_state ADD COLUMN bodies_sweep_at TEXT;
"""

# The pages a run did not write, their `last_edited_time` being no time.
_V10 = """
ALTER TABLE sync_runs ADD COLUMN pages_refused INTEGER NOT NULL DEFAULT 0;
"""

# The uid of the account that connected to the write socket, as the kernel
# told it; NULL in rows written before, and when the kernel did not say.
_V11 = """
ALTER TABLE writes ADD COLUMN peer_uid INTEGER;
"""

# How many rows of the journal `_canonical_targets` writes in one statement.
_V12_BATCH = 1000


def _canonical_targets(conn: sqlite3.Connection) -> int:
    """V12: the `target_id` of each row of the journal as the API spells an id
    (`settings.canonical_or_same`), however the request spelled it, as rows are written
    since: `list_writes` finds a target by it through `writes_by_target`. Text that is
    no id, or no text at all (`rows_read`), stays as it is. How many rows it changed; inside the
    caller's transaction."""
    from trove import settings  # settings reads `PAGES` from here

    rows = rows_read(conn, "SELECT id, target_id FROM writes WHERE target_id IS NOT NULL")
    changes = [(spelled, row_id) for row_id, target in rows if isinstance(target, str)
               and (spelled := settings.canonical_or_same(target)) != target]
    for batch in _chunks(changes, _V12_BATCH):
        conn.executemany("UPDATE writes SET target_id = ? WHERE id = ?", batch)
    return len(changes)


# The page's own icon and parent as the sync last listed it, in the one form the
# answer gives (`flatten.page_icon`, `flatten.page_parent`): no signed link. SQL
# NULL is "not read yet" (a row written before, or from an answer that lacked the
# key); JSON null in `icon_json` is "no icon". A row the sync lists again fills them.
_V13 = """
ALTER TABLE pages ADD COLUMN icon_json TEXT;
ALTER TABLE pages ADD COLUMN parent_json TEXT;
"""


def _chunks(items: list, size: int) -> Iterator[list]:
    it = iter(items)
    while batch := list(islice(it, size)):
        yield batch


# MIGRATIONS[n] takes a database at version n-1 to version n: statements, or a step
# that reads what is there.
_MIGRATIONS: dict[int, str | Callable[[sqlite3.Connection], object]] = {
    1: _V1, 2: _V2, 3: _V3, 4: _V4, 5: _V5, 6: _V6, 7: _V7, 8: _V8, 9: _V9, 10: _V10,
    11: _V11, 12: _canonical_targets, 13: _V13}
# The migrations a reader of the version before reads the file after as well:
# they only add what that reader does not ask for, or change no meaning (V12 spells
# ids as the API does: a reader before compares them without dashes, in lower case;
# V13 adds columns of `pages` a reader before does not select).
_ADDITIVE = frozenset({6, 7, 8, 9, 10, 11, 12, 13})


def reader_needs(version: int) -> int:
    """The oldest schema a reader must know to read a file at `version`. The
    writer says it in the file (`db_read_schema`): a reader older than this
    code cannot know which migrations after it only add."""
    while version in _ADDITIVE:
        version -= 1
    return version


def readable(found: int, needs: int | None) -> bool:
    """A file at schema `found`, its writer's `db_read_schema` `needs` (None
    from a writer before it: the schema itself), is one this code reads."""
    return MIN_READ_SCHEMA <= found and (found if needs is None else needs) <= SCHEMA_VERSION


# A collection is behind its schema when the schema changed after
# the start of its last successful full pass: values read under the schema
# before (a property added holds nothing, one renamed or retyped the old value)
# wait for the next full pass. Strict: a full pass that read the change itself
# stamps it with its own start. A collection with no schema (the pages) is never
# behind; one with a schema and no full pass yet is. Expressions over a row of
# `sync_state`, for the reader's freshness and the sync's choice of pass alike;
# stamps sort as text.
SCHEMA_AT = ("(SELECT schema_at FROM data_sources "
             "WHERE data_sources.collection = sync_state.collection)")
BEHIND_SCHEMA = f"COALESCE({SCHEMA_AT} > COALESCE(sync_state.full_success_at, ''), 0)"
# Behind its schema and asking the next tick to be a full pass: not when a full
# pass of it failed since the change (any error but a stop marks it, 403 / 404
# too; a source Notion refuses the runner leaves out on its own,
# `Runner._pushes_full`). The kind of pass is the tick's: without this, a collection
# whose full pass keeps failing would have every collection read in full every
# tick. It stays behind, served stale; a newer change, or the full pass due by
# `full_interval_s`, reads it again.
PUSHES_FULL = (f"({BEHIND_SCHEMA} AND NOT "
               f"COALESCE(sync_state.full_error_at >= {SCHEMA_AT}, 0))")


# A run of a search for databases that ended, over a row of `sync_runs`: one cut short by a
# stop says nothing of how the search goes. Its parameter is the error of a stop
# (`notion.STOPPED`). The last of them is the last written, whatever its time: the clock
# may go back.
SEARCH_ENDED = "kind = 'discover' AND (ok OR instr(error, ?) = 0)"

# The last run that failed with an error, and whether one has gone well since: the last
# are the last written, as above. The row of an hour with no edits, though, is written with
# its first pass and only its end moves with the next, so that one is told by its end
# (found by the index of the starts: it begins with the hour). A row of the bodies says
# nothing: it counts their requests, and is `ok` where Notion refused them too.
_GONE_WELL_SINCE = """
SELECT EXISTS (SELECT 1 FROM sync_runs r WHERE r.id > failed.id AND r.ok AND r.kind != 'bodies')
  OR EXISTS (SELECT 1 FROM sync_runs r WHERE r.kind = 'incremental_idle'
             AND r.started_at >= substr(failed.started_at, 1, 13)
             AND r.finished_at > failed.finished_at)
FROM (SELECT id, started_at, finished_at FROM sync_runs
      WHERE NOT ok AND instr(error, ?) ORDER BY id DESC LIMIT 1) AS failed"""


def gone_well_since(conn: sqlite3.Connection, error: str) -> bool:
    """Whether a pass or a search for databases has gone well since the last that failed
    with `error`. One no longer in the journal has: a full pass that went well drops the
    old rows (`write.prune_runs`)."""
    row = conn.execute(_GONE_WELL_SINCE, (error,)).fetchone()
    return row is None or bool(row[0])


def pushes_full(conn: sqlite3.Connection) -> set[str]:
    """The collections behind their schema that ask for a full pass (`PUSHES_FULL`)."""
    return {row[0] for row in conn.execute(
        f"SELECT collection FROM sync_state WHERE {PUSHES_FULL}")}


# When the data source of a collection was confirmed gone, in the trash or out of the
# integration's reach (`sync/runner.py` `Runner._confirm_gone`), while Notion's last
# answer of it is still a 404; NULL for any other. An expression over a row of
# `sync_state`, for the reader and the sync alike: a confirmed one is left out of the
# freshness of the whole, and asked for by a full pass alone. A record that cannot be read
# names none.
GONE_AT = ("(SELECT g.value FROM data_sources d, "
           f"json_each((SELECT value FROM sync_meta WHERE key = '{GONE_KEY}' "
           "AND json_valid(value))) g "
           "WHERE d.collection = sync_state.collection AND g.key = d.id "
           "AND sync_state.attempt_http = 404)")


def gone(conn: sqlite3.Connection) -> set[str]:
    """The collections whose data source is confirmed gone (`GONE_AT`)."""
    return {row[0] for row in conn.execute(
        f"SELECT collection FROM sync_state WHERE {GONE_AT} IS NOT NULL")}


def now_utc() -> datetime:
    """Now, an aware moment in UTC: the clock the server and the sync read."""
    return datetime.now(UTC)


def utc_now() -> str:
    """Now in the database's time format: UTC ISO-8601, milliseconds, `Z`."""
    return stamp(now_utc())


def stamp(moment: datetime) -> str:
    """An aware moment in the database's time format, which sorts as text."""
    moment = moment.astimezone(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


class _WriterCursor(sqlite3.Cursor):
    """A cursor of the writer: a statement runs to its last row under the
    connection's lock, and the rows are handed out from what it returned.

    A statement left open to be fetched later is not one thread's own: the
    connection keeps it by its SQL, and another thread running the same text
    resets it under the reader, which then gets NULL columns, rows twice or none.
    """

    _rows: Iterator[Any] = iter(())

    def execute(self, sql: str, parameters: Any = (), /) -> Self:
        with self._lock():
            self._rows = iter(())
            super().execute(sql, parameters)
            rows: list[Any] = []
            while (row := super().fetchone()) is not None:
                rows.append(row)
            self._rows = iter(rows)
        return self

    def executemany(self, sql: str, seq_of_parameters: Iterable[Any], /) -> Self:
        with self._lock():
            self._rows = iter(())
            return super().executemany(sql, seq_of_parameters)

    def executescript(self, sql_script: str, /) -> sqlite3.Cursor:
        with self._lock():
            self._rows = iter(())
            return super().executescript(sql_script)

    def _lock(self) -> threading.RLock:
        connection = self.connection
        assert isinstance(connection, WriterConnection)
        return connection.lock

    def fetchone(self) -> Any:
        return next(self._rows, None)

    def fetchmany(self, size: int | None = None) -> list[Any]:
        return list(islice(self._rows, self.arraysize if size is None else size))

    def fetchall(self) -> list[Any]:
        return list(self._rows)

    def __next__(self) -> Any:
        return next(self._rows)


class WriterConnection(sqlite3.Connection):
    """The writer's connection, shared by the daemon's threads.

    `lock` is reentrant: a transaction holds it from BEGIN to COMMIT (`locked`),
    and each statement takes it again (`_WriterCursor`), so one thread's statement
    waits for another thread's transaction to end instead of joining it."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.lock = threading.RLock()

    def cursor(self, factory: Any = _WriterCursor) -> Any:
        return super().cursor(factory)

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        with self._cursor_closed_on_error() as cursor:
            return cursor.execute(sql, parameters)

    def executemany(self, sql: str, parameters: Iterable[Any], /) -> sqlite3.Cursor:
        with self._cursor_closed_on_error() as cursor:
            return cursor.executemany(sql, parameters)

    def executescript(self, sql_script: str, /) -> sqlite3.Cursor:
        with self._cursor_closed_on_error() as cursor:
            return cursor.executescript(sql_script)

    @contextmanager
    def _cursor_closed_on_error(self) -> Iterator[sqlite3.Cursor]:
        """A new cursor under the lock, closed if its statement raises.

        The traceback holds the cursor, and on Python 3.11 close() of the
        connection does not close the file while a failed statement is alive.
        The lock covers the close: it resets a statement the threads share.
        """
        with self.lock:
            cursor = self.cursor()
            try:
                yield cursor
            except BaseException:
                # What leaves here is the statement's error, not the close's.
                with suppress(sqlite3.Error):
                    cursor.close()
                raise


@contextmanager
def locked(conn: sqlite3.Connection) -> Iterator[None]:
    """Hold the writer's lock; a connection without one (a reader) needs none."""
    lock = getattr(conn, "lock", None)
    if lock is None:
        yield
        return
    with lock:
        yield


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """One write transaction, rolled back on any exception.

    An interrupt may land right after BEGIN or right after COMMIT: BEGIN sits
    inside the `try`, and ROLLBACK runs only while a transaction is open, so the
    interrupt itself is what leaves here and no transaction stays open. The
    writer's lock is held throughout: the daemon's other thread waits.
    """
    with locked(conn):
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def rows_read(conn: sqlite3.Connection, sql: str, args: tuple[Any, ...] = ()) \
        -> list[sqlite3.Row]:
    """The rows `sql` finds, a text whose bytes are no UTF-8 as those bytes, where SQLite would
    fail the statement for it: the one way the journal of writes is read, for one spoiled row is
    to stop neither a start nor a call that only passes it by. Every reader of a row takes bytes
    for a text that cannot be read (`version.read_json`, `write_journal.moment_of`). What else
    fails the statement is raised. The writer's lock is held: no other thread gets bytes."""
    def text(held: bytes) -> str | bytes:
        try:
            return held.decode()
        except UnicodeDecodeError:
            return held

    with locked(conn):
        was, conn.text_factory = conn.text_factory, text
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.text_factory = was


def _close_to_others(path: Path) -> int | None:
    """Make `path` 0640 if it is missing, else take away the bits of others: the mode
    it had, where that took some."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
    except FileExistsError:
        mode = stat.S_IMODE(os.stat(path).st_mode)
        if mode & 0o007:
            os.chmod(path, mode & ~0o007)
            return mode
        return None
    os.close(fd)
    return None


# The tables a file of ours is told by, whatever its `db_schema` says: the first migration
# makes them in one transaction, and every file since has them. Were a later one to take
# one out, this code would call that file damaged, not newer than itself.
_OURS = frozenset({"data_sources", "pages", "sync_state", "sync_runs", "sync_meta"})
# Those another program may well have under the same name: they do not make a file ours.
_COMMON_NAMES = frozenset({"pages", "sync_meta"})


def _refuse_unfit(conn: sqlite3.Connection) -> None:
    """DatabaseUnfit for a file that holds something and no table that is ours alone, and
    for one of ours that lost a table of `_OURS` or its version, or whose version is older
    than its tables: a new file in its place would be without its journal of writes."""
    if conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is None:
        return
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not tables & (_OURS - _COMMON_NAMES):
        raise DatabaseUnfit("it is the database of another program: it holds tables, and "
                            "not those of a Trove database; name another file, or a new one")
    lost = ", ".join(f"`{name}`" for name in sorted(_OURS - tables))
    if lost:
        raise _damaged(f"these tables of a Trove database are not in it: {lost}")
    version = _current_version(conn)
    if version < 1:
        raise _damaged(f"`db_schema` {NO_VERSION}")
    if version < SCHEMA_VERSION and _is_ahead_of_its_version(conn):
        raise _damaged(f"`db_schema` in its table `sync_meta` says {version}, and its tables are "
                       "of a later version")


def _is_ahead_of_its_version(conn: sqlite3.Connection) -> bool:
    """Whether the file has a column that a migration after its version makes: that
    migration would fail on it."""
    held = _columns(conn)
    # Read after the columns: another writer may be migrating the file.
    version = _current_version(conn)
    model = sqlite3.connect(":memory:", isolation_level=None)
    try:
        for step in range(1, version + 1):
            _apply(model, step)
        then = _columns(model)
        for step in range(version + 1, SCHEMA_VERSION + 1):
            _apply(model, step)
        return not held.isdisjoint(_columns(model) - then)
    finally:
        model.close()


def _columns(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    """The columns of the tables, those of a virtual one left out: SQLite may lack its module."""
    return {(table, column) for table, column in conn.execute(
        "SELECT t.name, c.name FROM sqlite_master t, pragma_table_info(t.name) c "
        "WHERE t.type = 'table' AND t.rootpage > 0")}


def _damaged(how: str) -> DatabaseUnfit:
    return DatabaseUnfit(f"it is damaged: {how}; {KEEP_DAMAGED}")


def _refuse_unfit_unopened(path: Path) -> None:
    """`_refuse_unfit` before the writer opens the file: a writer's close moves into
    it what its -wal holds, and a read-only one leaves both as they are. What cannot be
    read so (a journal to roll back, a lock) is asked again of the writer.

    A file left in WAL mode with nothing in a -wal is whole by itself, and is read as one
    that does not change: any other reader makes a -wal and a -shm and leaves them, of
    this account, where the other program may have no right to write them. With a -wal
    that holds something there is no other way, and the -shm is used, or made."""
    wal = path.with_name(path.name + "-wal")
    try:
        whole = _header_mode(path) == _WAL and not (wal.exists() and wal.stat().st_size)
        conn = open_reader(path, immutable=whole)
        try:
            _refuse_unfit(conn)
        finally:
            conn.close()
    except (sqlite3.Error, OSError, DatabaseNotReadable):
        return


def open_writer(path: Path) -> WriterConnection:
    """Open for writing, creating and migrating the file if needed.

    Transactions are explicit (`isolation_level=None`): the caller issues
    BEGIN / COMMIT itself, inside `locked` when other threads share the
    connection. Any thread may use it (`check_same_thread=False`).

    The file is never readable by others: a new one is made with at most 0640
    (the umask may take more), and an existing one loses the bits of others.
    SQLite gives the WAL and shared-memory files the mode of the database.

    The database of another program is refused (DatabaseUnfit), and so is a damaged one
    of ours (`_refuse_unfit`), the file as it was, but for a journal its program left to
    roll back: SQLite does that as it opens the file. A file that cannot be told for ours
    (locked, no database) keeps its mode too.
    """
    if str(path) == ":memory:":  # no file: nothing to close
        conn = _connect_writer(path)
    else:
        mode = _close_to_others(path)
        try:
            _refuse_unfit_unopened(path)
            conn = _connect_writer(path)
        except BaseException:
            if mode is not None:
                os.chmod(path, mode)
            raise
    try:
        _enable_wal(conn)
        conn.execute("PRAGMA foreign_keys=ON")
        migrate(conn)
        # A file with no right to write it opens all the same when it was left in WAL
        # mode, and is refused at the first page written: let that be here. The number
        # is not used, and 0 is what it is.
        conn.execute("PRAGMA user_version = 0")
    except BaseException:
        conn.close()
        raise
    return conn


def _connect_writer(path: Path) -> WriterConnection:
    """The writer's connection to a file that is ours, or has nothing in it."""
    conn = sqlite3.connect(
        path, isolation_level=None, check_same_thread=False, factory=WriterConnection
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={BUSY_S * 1000}")
        _refuse_unfit(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _enable_wal(conn: sqlite3.Connection) -> None:
    """Switch to WAL, waiting out another new writer doing the same.

    The switch needs a lock the other writer holds while it creates the file,
    and SQLite reports it busy at once instead of running the busy handler, so
    busy_timeout does not cover it; retry here until the same deadline.
    A file system without shared memory leaves the old mode in place and says
    so only in the answer: refuse then, readers rely on WAL.
    """
    deadline = time.monotonic() + BUSY_S
    while True:
        try:
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            break
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() > deadline:
                raise
            time.sleep(0.01)
    if str(mode).lower() != "wal":
        raise DatabaseUnfit(f"the database did not switch to WAL: journal_mode is {mode}")


# Byte 18 of the file header: the journal mode the file was last left in.
_ROLLBACK = 1
_WAL = 2


def close_writer(conn: sqlite3.Connection, path: Path) -> None:
    """Close the writer, leaving the file in rollback mode when nobody reads it.

    A WAL file whose -wal and -shm the last close removed cannot be opened by a
    reader without write access to the directory: it has to create
    -shm. So switch to rollback first. A reader holding the file makes the
    switch fail at once; then -wal and -shm stay with that reader and it is
    left so. Afterwards either the header says rollback and the database is
    the only file, or -wal and -shm are in place.

    A transaction left open is ended by the close, uncommitted writes lost.
    One that has not written makes the switch fail ("within a transaction"):
    that is raised, but only after the file is put right. One that has written
    makes no error at all: SQLite answers `wal` and stays (3.49.1), the close
    keeps the WAL header without -wal, and the repair after it switches.
    """
    path = Path(path)
    try:
        _close_in_rollback(conn)
    finally:
        _repair_wal_header(path)
        if _header_mode(path) == _ROLLBACK:
            log.info("%s: left in rollback mode", path)
        else:
            log.info("%s: kept WAL: a reader holds it", path)


def _repair_wal_header(path: Path) -> None:
    """Switch a WAL file whose -wal is gone to rollback, up to 3 times.

    A reader that left between a failed switch and close() makes that close
    the last one: it removes -wal and -shm and keeps the WAL header. Each try
    opens anew; one that finds a reader back leaves -wal behind and ends it.
    """
    wal = path.with_name(path.name + "-wal")
    for _ in range(3):
        if _header_mode(path) != _WAL or wal.exists():
            return
        _close_in_rollback(sqlite3.connect(path, isolation_level=None))


def _close_in_rollback(conn: sqlite3.Connection) -> None:
    """Try the switch to rollback without waiting, then close in any case.

    A reader holding the file makes the switch fail with `locked` at once,
    without the busy handler; that failure is the expected one and is dropped.
    """
    try:
        conn.execute("PRAGMA busy_timeout=0")
        try:
            conn.execute("PRAGMA journal_mode=DELETE")
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) and "busy" not in str(exc):
                raise
    finally:
        conn.close()


def _header_mode(path: Path) -> int | None:
    """Byte 18 of the file header (1 rollback, 2 WAL); None without a header."""
    try:
        with open(path, "rb") as file:
            header = file.read(19)
    except FileNotFoundError:
        return None
    return header[18] if len(header) == 19 else None


def check_there(path: Path) -> None:
    """DatabaseNotFound for no file at `path`; DatabaseNotReadable for one this account
    has no right to read, or to look for."""
    try:
        found = stat.S_ISREG(os.stat(path).st_mode)
    except PermissionError:
        raise DatabaseNotReadable(path) from None
    except OSError:
        found = False
    if not found:
        raise DatabaseNotFound(path)
    if not os.access(path, os.R_OK):
        raise DatabaseNotReadable(path)


def open_reader(path: Path, *, immutable: bool = False) -> sqlite3.Connection:
    """Open an existing database read-only; one that is not there, or not to be read
    by this account, is an error (`check_there`). `immutable`: the file alone, with no
    lock and no look at a -wal, for one that nobody changes meanwhile."""
    path = Path(path)
    check_there(path)
    # as_uri() escapes '#', '?' and '%', which would otherwise end or alter the path.
    uri = path.resolve().as_uri() + "?mode=ro" + ("&immutable=1" if immutable else "")
    # The MCP server reads from worker threads; the caller serialises the use.
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={BUSY_S * 1000}")
    return conn


def meta_of(conn: sqlite3.Connection, *keys: str) -> dict[str, str]:
    """What `sync_meta` holds under `keys`, those it has; {} for a file without the table.
    Read with fetchall, so no statement is left holding a snapshot."""
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_meta'"
    ).fetchall():
        return {}
    marks = ", ".join("?" * len(keys))
    return dict(conn.execute(
        f"SELECT key, value FROM sync_meta WHERE key IN ({marks})", keys).fetchall())


def last_start(conn: sqlite3.Connection) -> str | None:
    """When the last process of the sync began on this database; None where none did."""
    row = conn.execute(
        "SELECT value FROM sync_meta WHERE key = 'process_started_at'").fetchone()
    return None if row is None else row[0]


def _current_version(conn: sqlite3.Connection) -> int:
    """`db_schema` of the file, 0 for one that has none, or one that is no number, which
    `_refuse_unfit` lets by in an empty file alone."""
    try:
        return int(meta_of(conn, "db_schema").get("db_schema", 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def migrate(conn: sqlite3.Connection) -> int:
    """Apply migrations up to SCHEMA_VERSION; return the resulting version."""
    found = version = _check_not_newer(_current_version(conn))
    while version < SCHEMA_VERSION:
        version = _migrate_one(conn)
    _stamp_readers(conn)
    if found == 0:
        log.warning("the database is new: everything is read from Notion anew. If there was "
                    "one here before, its journal of writes is gone with it, and what was "
                    "written before now cannot be reverted")
    return version


def _stamp_readers(conn: sqlite3.Connection) -> None:
    """Say what readers need in a file migrated before the word was kept. Under
    the write lock, from the schema the file is at now: a newer writer may have
    migrated it since, and then this one stops, its word left alone."""
    with transaction(conn):
        needs = str(reader_needs(_check_not_newer(_current_version(conn))))
        held = conn.execute(
            "SELECT value FROM sync_meta WHERE key = 'db_read_schema'").fetchone()
        if held is None or held[0] != needs:
            set_meta(conn, "db_read_schema", needs, utc_now())


def _migrate_one(conn: sqlite3.Connection) -> int:
    """Take the file one version up, in one transaction; the version it is at after."""
    with transaction(conn):
        # Read again under the lock: another writer may have migrated meanwhile.
        version = _check_not_newer(_current_version(conn))
        if version < SCHEMA_VERSION:
            version += 1
            _apply(conn, version)
            set_meta(conn, "db_schema", str(version), utc_now())
            set_meta(conn, "db_read_schema", str(reader_needs(version)), utc_now())
    return version


def _apply(conn: sqlite3.Connection, version: int) -> None:
    """The migration to `version`, inside the caller's transaction."""
    step = _MIGRATIONS[version]
    if isinstance(step, str):
        # executescript would COMMIT first; run statements one by one.
        for statement in _statements(step):
            conn.execute(statement)
    else:
        step(conn)


def _statements(script: str) -> list[str]:
    """Split a script into statements, keeping a trigger body whole.

    A ';' ends a statement only where SQLite agrees the text so far is
    complete, so the ';' inside BEGIN ... END or a string does not.
    """
    statements: list[str] = []
    pending = ""
    for piece in script.split(";"):
        pending += piece + ";"
        if sqlite3.complete_statement(pending):
            if pending.strip() != ";":
                statements.append(pending.strip())
            pending = ""
    # Text left over never completed (a trigger without END): fail, do not drop it.
    if pending[:-1].strip():
        raise ValueError(f"migration ends with an incomplete statement: {pending[:-1].strip()!r}")
    return statements


def _check_not_newer(version: int) -> int:
    if version > SCHEMA_VERSION:
        raise DatabaseUnfit(
            f"database schema {version} is newer than this code ({SCHEMA_VERSION})"
        )
    return version


def set_meta(conn: sqlite3.Connection, key: str, value: str, now: str) -> None:
    if key not in META_KEYS:
        raise ValueError(
            f"sync_meta key {key!r} is not allowed; allowed: {', '.join(sorted(META_KEYS))}"
        )
    conn.execute(
        "INSERT INTO sync_meta(key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value, now),
    )
