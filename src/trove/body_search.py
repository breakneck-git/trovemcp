"""The index of the text of kept page bodies (`body_search`).

One row per page whose body the sync keeps with text: its rowid is the page's
rowid in `pages`, its text the page's title and body markdown, casefolded. An
FTS5 table with the trigram tokenizer, case-sensitive over casefolded text, finds
a casefolded substring of 3 characters or more: the same as `contains` on a
field (`query._contains`), with no second rule. Contentless: the text is kept
once, in `bodies`.

The sync is its one writer. It builds the index at its start, and only with
[bodies] on (`ensure`): not every SQLite has trigram and `contentless_delete`
(3.43), and one without them must not stop a sync that keeps no bodies. A body
written or dropped, or its page's properties written, changes its index row in
the same transaction (`put`, `drop`, `retitle`), whether bodies are on or not,
so long as the index is there. No migration makes it, and `db_schema` does not count it: a reader asks
`sqlite_master` (`exists`).

The index stands on the rowids of `pages`, whose key is `id TEXT`, not an
INTEGER PRIMARY KEY: SQLite keeps those rowids through updates, but a VACUUM
or a rebuild of `pages` may renumber them and leave the index pointing at
other pages. Trove runs neither; whatever does must drop `body_search` with
it, and the next start of the sync with bodies on builds it anew from `bodies`.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable

from trove.errors import TroveError
from trove.flatten import flatten_value

TABLE = "body_search"
_TOKENIZE = "trigram case_sensitive 1"


class BodyIndexUnsupported(TroveError):
    """The host's SQLite cannot build the index of page bodies."""


def exists(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (TABLE,)
    ).fetchone() is not None


def ensure(conn: sqlite3.Connection) -> None:
    """Build the index if it is not there, with every kept body of a live page
    in it; inside the caller's transaction, so a start that fails part way
    leaves none, and one run again adds none. BodyIndexUnsupported when this
    SQLite has no FTS5, trigram or `contentless_delete`."""
    if exists(conn):
        return
    try:
        conn.execute(
            f"CREATE VIRTUAL TABLE {TABLE} USING fts5(text, content='', "
            f"contentless_delete=1, tokenize='{_TOKENIZE}')"
        )
    except sqlite3.OperationalError as exc:
        raise BodyIndexUnsupported(
            f"[bodies] is on, and SQLite {sqlite3.sqlite_version} cannot build the index of "
            f"page bodies (FTS5 with trigram and contentless_delete, SQLite 3.43 or later): "
            f"{exc}"
        ) from None
    rows = conn.execute(
        "SELECT p.rowid, p.props_json, b.markdown FROM bodies b JOIN pages p ON p.id = b.page_id "
        "WHERE p.gone_at IS NULL AND b.markdown IS NOT NULL"
    ).fetchall()
    for rowid, props_json, markdown in rows:
        _insert(conn, rowid, props_json, markdown)


def put(conn: sqlite3.Connection, page_id: str, markdown: str | None) -> None:
    """The page's index row anew for its body `markdown` (None: no text, no
    row); inside the caller's transaction that writes the body."""
    if not exists(conn):
        return
    row = conn.execute("SELECT rowid, props_json FROM pages WHERE id = ?", (page_id,)).fetchone()
    if row is None:
        return
    conn.execute(f"DELETE FROM {TABLE} WHERE rowid = ?", (row[0],))
    if markdown is not None:
        _insert(conn, row[0], row[1], markdown)


def retitle(conn: sqlite3.Connection, page_id: str) -> None:
    """The page's index row anew for its properties as now written, its kept
    body as it is; inside the caller's transaction that writes the page. A
    title changed is found by its new words at once, not once the body is
    read again, which may fail for long or wait out the minute of the edit."""
    if not exists(conn):
        return
    row = conn.execute("SELECT markdown FROM bodies WHERE page_id = ?", (page_id,)).fetchone()
    if row is not None and row[0] is not None:
        put(conn, page_id, row[0])


def drop(conn: sqlite3.Connection, page_ids: Iterable[str]) -> None:
    """Take the pages out of the index, inside the caller's transaction that
    drops their bodies; before their rows leave `pages`."""
    if not exists(conn):
        return
    for page_id in page_ids:
        conn.execute(f"DELETE FROM {TABLE} WHERE rowid = (SELECT rowid FROM pages WHERE id = ?)",
                     (page_id,))


def phrase(text: str) -> str:
    """The MATCH expression for `text` as a substring, case aside."""
    return '"' + text.casefold().replace('"', '""') + '"'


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


def _insert(conn: sqlite3.Connection, rowid: int, props_json: str, markdown: str) -> None:
    conn.execute(f"INSERT INTO {TABLE}(rowid, text) VALUES (?, ?)",
                 (rowid, f"{_title(props_json)}\n{markdown}".casefold()))


def _title(props_json: str) -> str:
    """The page's title as text: its one property of type title."""
    for prop in json.loads(props_json).values():
        if isinstance(prop, dict) and prop.get("type") == "title":
            value = flatten_value(prop)
            return value if isinstance(value, str) else ""
    return ""
