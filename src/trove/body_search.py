"""The index of the text of kept page bodies (`body_search`).

One row per page whose body the sync keeps with text: its rowid is the page's
rowid in `pages`, its text the page's title and the body as it is read, without the
signs of markdown (`body.visible`), `naming.folded`. An FTS5 table with the trigram
tokenizer, case-sensitive over folded text, finds a folded substring of 3
characters or more: the same as `contains` on a field (`query._contains`), with no
second rule. Contentless: the text is kept once, in `bodies`.

The sync is its one writer. It begins an index only with [bodies] on (`ensure`): not
every SQLite has trigram and `contentless_delete` (3.43), and one without them must
not stop a sync that keeps no bodies. A body written or dropped, or its page's
title changed, changes its index row in the same transaction (`put`, `drop`,
`retitle`), whether bodies are on or not, so long as the index is there. No
migration makes it, and `db_schema` does not count it: a reader asks
`sqlite_master` (`exists`).

The index is built from `bodies`, with no request to Notion, in batches between the
ticks of the sync (`build`), in a table of its own (`NEXT`) that takes the place of
`body_search` once it is whole. So `body_search` is always a whole index, this one or
the one before, and until the first is built there is none. How it stands is one key
of `sync_meta` (`KEY`), JSON of three:

- `rev`: the version of the text it is made of, `body.TEXT_REV`;
- `process`: the `process_started_at` of the sync that keeps it. Where another sync has
  started since, it is one that did not know the key, 0.3.1 or before, and wrote rows
  of markdown;
- `upto`: the rowid of `pages` the build has come to, null once the index is whole.
  Up to it a change of a body goes to `NEXT` too; what is past it is still to be built.

With no key, or one that does not agree, the index is to be built again (`claim`,
`ensure`): the one there answers meanwhile, and a reader says so (`current`).

The index stands on the rowids of `pages`, whose key is `id TEXT`, not an
INTEGER PRIMARY KEY: SQLite keeps those rowids through updates, but a VACUUM
or a rebuild of `pages` may renumber them and leave the index pointing at
other pages. Trove runs neither; whatever does must drop `body_search` and
`body_search_next` with it, and the next start of the sync with bodies on builds
the index anew from `bodies`.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from typing import Any

from trove import body, db
from trove.errors import TroveError
from trove.flatten import flatten_value
from trove.naming import folded
from trove.version import object_of

TABLE = "body_search"
NEXT = "body_search_next"
KEY = "body_index"
# The pages one batch of a build takes, and the characters of their markdown (a body
# longer than that is a batch by itself): a write of the daemon waits for one at most.
BATCH = 50
BATCH_CHARS = 1_000_000
_TOKENIZE = "trigram case_sensitive 1"
# The kept bodies that have a row in the index.
_INDEXED = ("FROM pages p JOIN bodies b ON b.page_id = p.id "
            "WHERE p.gone_at IS NULL AND b.markdown IS NOT NULL")


class BodyIndexUnsupported(TroveError):
    """The host's SQLite cannot build the index of page bodies."""


def require_support() -> None:
    """BodyIndexUnsupported when this SQLite has no FTS5, trigram or `contentless_delete`.

    For a sync with [bodies] on, before it opens its database: an index begun by a newer
    SQLite is there to be read, written and dropped, and this one refuses each. Asked of
    an empty database in memory, where nothing else can refuse the table: the error on the
    file does not tell, for SQLite has one code (SQLITE_ERROR) for a module, a tokenizer
    or an option it does not know and for a table left in the way."""
    with closing(sqlite3.connect(":memory:")) as conn:
        try:
            _create(conn)
        except sqlite3.OperationalError as exc:
            raise BodyIndexUnsupported(
                f"[bodies] is on, and SQLite {sqlite3.sqlite_version} cannot build the index "
                f"of page bodies (FTS5 with trigram and contentless_delete, SQLite 3.43 or "
                f"later): {exc}"
            ) from None


def exists(conn: sqlite3.Connection) -> bool:
    """Whether there is a whole index to search, this one or the one before."""
    return _there(conn, TABLE)


def current(conn: sqlite3.Connection) -> bool:
    """Whether the index is whole, of the text this code takes from a body, and kept
    by the sync that started last. One that is not is still searched, and an answer
    by it says so: read in one snapshot with the search."""
    state = _state(conn)
    return state is not None and _kept(conn, state) and state["upto"] is None


def claim(conn: sqlite3.Connection, process: str) -> None:
    """The index goes over to the process that starts at `process`, whole or part
    built; one it cannot go on with loses its key and what was built of it, for
    `ensure` to begin anew. Inside the caller's transaction that writes
    `process_started_at`, before it does: the one there is still that of the sync
    before. Whether [bodies] are on or not."""
    state = _state(conn)
    if state is not None and _usable(conn, state):
        _write_state(conn, process, state["upto"], process)
    else:
        _forget(conn)


def ensure(conn: sqlite3.Connection, now: str) -> None:
    """Begin to build the index (`build`) unless it is whole or being built; with no
    body kept to put in it, it is whole at once. Inside the caller's transaction, so
    a start that fails part way leaves it as it was."""
    state = _state(conn)
    if state is not None and _usable(conn, state):
        return
    _forget(conn)
    _create(conn)
    process = db.last_start(conn)
    _write_state(conn, process, 0, now)
    if conn.execute(f"SELECT 1 {_INDEXED} LIMIT 1").fetchone() is None:
        _finish(conn, process, now)


def building(conn: sqlite3.Connection) -> bool:
    """Whether an index is being built (`build`)."""
    state = _state(conn)
    return state is not None and state["upto"] is not None


def build(conn: sqlite3.Connection, now: str) -> None:
    """One batch more of the index being built or, with none left, that index in the
    place of the one before. Inside the caller's transaction: a process killed in it
    goes on from the batch before."""
    state = _state(conn)
    if state is None or state["upto"] is None:
        return
    rows: list[tuple[int, str, str]] = []
    chars = 0
    for row in conn.execute(
            f"SELECT p.rowid, p.props_json, b.markdown {_INDEXED} AND p.rowid > ? "
            "ORDER BY p.rowid LIMIT ?", (state["upto"], BATCH)):
        chars += len(row[2])
        if rows and chars > BATCH_CHARS:
            break
        rows.append(row)
    if not rows:
        _finish(conn, state["process"], now)
        return
    for rowid, props_json, markdown in rows:
        _insert(conn, [NEXT], rowid, props_json, markdown)
    _write_state(conn, state["process"], rows[-1][0], now)


def put(conn: sqlite3.Connection, page_id: str, markdown: str | None) -> None:
    """The page's index row anew for its body `markdown` (None: no text, no
    row); inside the caller's transaction that writes the body."""
    row = conn.execute("SELECT rowid, props_json FROM pages WHERE id = ?", (page_id,)).fetchone()
    if row is None:
        return
    tables = _tables(conn, row[0])
    for table in tables:
        conn.execute(f"DELETE FROM {table} WHERE rowid = ?", (row[0],))
    if markdown is not None and tables:
        _insert(conn, tables, row[0], row[1], markdown)


def holds(conn: sqlite3.Connection, page_id: str, text: bool) -> bool:
    """Whether the index has a row for the page where its body has text (`text`), and none
    where it has not: in the one being built too, where the build has gone past the page.
    The row itself cannot be read back: with the body and the title as they were (`put`,
    `retitle`), it is the one `put` would write."""
    row = conn.execute("SELECT rowid FROM pages WHERE id = ?", (page_id,)).fetchone()
    return row is not None and all(
        (conn.execute(f"SELECT 1 FROM {table} WHERE rowid = ?", (row[0],)).fetchone()
         is not None) is text
        for table in _tables(conn, row[0]))


def retitle(conn: sqlite3.Connection, page_id: str, before: str, now: str) -> None:
    """The page's index row anew where its title (`title`) is another in its properties
    `now`, as written, than in those `before`, its kept body as it is; inside the
    caller's transaction that writes the page. A title changed is found by its new
    words at once, not once the body is read again, which may fail for long or wait
    out the minute of the edit. So it is where the properties `before` do not tell the title:
    the index row may hold any. No other property is in the index, and to index a body
    again costs far more than to write its page. With no text kept of the page there is
    no row to change, and the properties are not parsed: every page written comes here,
    with bodies off too."""
    kept = "FROM bodies WHERE page_id = ? AND markdown IS NOT NULL"
    if conn.execute(f"SELECT 1 {kept}", (page_id,)).fetchone() is None:
        return
    was = title(before)
    if was is None or was != title(now):
        put(conn, page_id, conn.execute(f"SELECT markdown {kept}", (page_id,)).fetchone()[0])


def drop(conn: sqlite3.Connection, page_ids: Iterable[str]) -> None:
    """Take the pages out of the index, inside the caller's transaction that
    drops their bodies; before their rows leave `pages`."""
    for page_id in page_ids:
        put(conn, page_id, None)


def phrase(text: str) -> str:
    """The MATCH expression for `text` as a substring, case and spelling aside."""
    return '"' + folded(text).replace('"', '""') + '"'


def matching(conn: sqlite3.Connection, data_source_id: str, text: str) -> frozenset[str]:
    """The ids of the data source's pages whose title or body holds `text`."""
    return frozenset(row[0] for row in conn.execute(
        f"SELECT id FROM pages WHERE data_source_id = ? AND rowid IN "
        f"(SELECT rowid FROM {TABLE} WHERE {TABLE} MATCH ?)",
        (data_source_id, phrase(text))))


def read(conn: sqlite3.Connection, data_source_id: str) -> frozenset[str]:
    """The ids of the data source's pages whose body is kept with text: the
    ones a condition on the body can look into."""
    return frozenset(row[0] for row in conn.execute(
        "SELECT p.id FROM pages p JOIN bodies b ON b.page_id = p.id "
        "WHERE p.data_source_id = ? AND b.markdown IS NOT NULL", (data_source_id,)))


def _create(conn: sqlite3.Connection) -> None:
    conn.execute(f"CREATE VIRTUAL TABLE {NEXT} USING fts5(text, content='', "
                 f"contentless_delete=1, tokenize='{_TOKENIZE}')")


def _there(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone() is not None


def _tables(conn: sqlite3.Connection, rowid: int) -> list[str]:
    """The tables a change of the page's row goes to: the index searched, and the one
    being built where the build has gone past the page."""
    tables = [TABLE] if exists(conn) else []
    state = _state(conn)
    if state is not None and state["upto"] is not None and rowid <= state["upto"]:
        tables.append(NEXT)
    return tables


def _state(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """How the index stands (`_write_state`); None where that is not recorded, or cannot be
    read: the index is built anew then."""
    row = conn.execute("SELECT value FROM sync_meta WHERE key = ?", (KEY,)).fetchone()
    state = None if row is None else object_of(row[0])
    return state if state is not None and {"rev", "process", "upto"} <= state.keys() else None


def _write_state(conn: sqlite3.Connection, process: str | None, upto: int | None,
                 now: str) -> None:
    db.set_meta(conn, KEY, json.dumps(
        {"rev": body.TEXT_REV, "process": process, "upto": upto}), now)


def _kept(conn: sqlite3.Connection, state: dict[str, Any]) -> bool:
    """Whether the state is of the text this code takes and of the sync started last."""
    return state["rev"] == body.TEXT_REV and state["process"] == db.last_start(conn)


def _usable(conn: sqlite3.Connection, state: dict[str, Any]) -> bool:
    """Whether the sync can go on with the index as it stands, whole or part built."""
    return _kept(conn, state) and _there(conn, TABLE if state["upto"] is None else NEXT)


def _forget(conn: sqlite3.Connection) -> None:
    """Drop what was built of the next index, and the key; the one searched stays."""
    conn.execute(f"DROP TABLE IF EXISTS {NEXT}")
    conn.execute("DELETE FROM sync_meta WHERE key = ?", (KEY,))


def _finish(conn: sqlite3.Connection, process: str | None, now: str) -> None:
    """The index built takes the place of the one before, kept by `process`, whose build
    it is: where another sync has started meanwhile, it is not `current`."""
    conn.execute(f"DROP TABLE IF EXISTS {TABLE}")
    conn.execute(f"ALTER TABLE {NEXT} RENAME TO {TABLE}")
    _write_state(conn, process, None, now)


def _insert(conn: sqlite3.Connection, tables: Iterable[str], rowid: int, props_json: str,
            markdown: str) -> None:
    words = folded(f"{title(props_json) or ''}\n{body.visible(markdown)}")
    for table in tables:
        conn.execute(f"INSERT INTO {table}(rowid, text) VALUES (?, ?)", (rowid, words))


def title(props_json: str) -> str | None:
    """The page's title as text, as the index holds it: its one property of type title,
    whatever the id. None where the properties tell none, for they cannot be read or were
    emptied (`people.scrub`): the body is found by its own text then."""
    for prop in (object_of(props_json) or {}).values():
        if isinstance(prop, dict) and prop.get("type") == "title":
            value = flatten_value(prop)
            return value if isinstance(value, str) else ""
    return None
