"""The rows an older `trove-sync` wrote, brought to what Trove keeps of a person now
(`flatten.strip_people`): object, id, name and type.

Everything read from Notion is stripped on its way in, so only a process of an older
version leaves more. `KEY` of `sync_meta` holds the `process_started_at` of the last
process that strips. Where another process has started since, one that did not know the
key, before the first start of this version or after a downgrade, the start reads
every row again (`scrub`); else it reads none.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from typing import Any

from trove import db
from trove.flatten import strip_people, strip_record
from trove.sync import write
from trove.version import canonical_json

KEY = "people.kept_by"
# The rows of one transaction, and those held in memory at once.
BATCH = 500
# Each table that keeps objects of Notion: its columns, and how they are kept. The
# former names of a schema (`schema_prev_json`) hold none of a person, nor do the icon
# and the parent of a page; a body is kept as markdown.
_HELD: tuple[tuple[str, tuple[str, ...], Callable[[Any], Any]], ...] = (
    ("pages", ("props_json",), strip_people),
    ("data_sources", ("schema_json",), strip_people),
    ("writes", ("before_json", "after_json"), strip_record),
)


def claim(conn: sqlite3.Connection, process: str) -> None:
    """The rows are as this process keeps them, the one that starts at `process`.
    Inside the caller's transaction that writes `process_started_at`, after `scrub`."""
    db.set_meta(conn, KEY, process, process)


def scrub(conn: sqlite3.Connection) -> int:
    """Take what Trove does not keep of a person out of the rows; how many changed.
    The versions of the pages stay as they are: they go by the ids of people. A
    collection with a row changed has its `data_rev` moved, for a server that holds it
    in memory. Run again, or after a stop between two batches, it ends the same. The
    daemon runs it before it writes anything else."""
    marks = dict(conn.execute("SELECT key, value FROM sync_meta WHERE key IN (?, ?)",
                              (KEY, "process_started_at")).fetchall())
    if KEY in marks and marks[KEY] == marks.get("process_started_at"):
        return 0
    return sum(_scrub(conn, *held) for held in _HELD)


def _scrub(conn: sqlite3.Connection, table: str, columns: tuple[str, ...],
           strip: Callable[[Any], Any]) -> int:
    holding = " OR ".join(f"instr({c}, '\"user\"')" for c in columns)
    source = "data_source_id" if table == "pages" else "NULL"
    changed, after = 0, 0
    while True:
        rows = conn.execute(
            f"SELECT rowid, {source}, {', '.join(columns)} FROM {table} "
            f"WHERE rowid > ? AND ({holding}) ORDER BY rowid LIMIT ?", (after, BATCH)).fetchall()
        updates, touched = [], set()
        for row_id, of, *texts in rows:
            kept = [text and _kept(text, strip) for text in texts]
            if kept != texts:
                updates.append((*kept, row_id))
                touched.add(of)
        if updates:
            with write.transaction(conn):
                conn.executemany(
                    f"UPDATE {table} SET {', '.join(f'{c} = ?' for c in columns)} "
                    "WHERE rowid = ?", updates)
                # No page came or went: `pages_live` stands, and is not counted again.
                conn.executemany(
                    "UPDATE sync_state SET data_rev = data_rev + 1 WHERE collection = "
                    "(SELECT collection FROM data_sources WHERE id = ?)",
                    [(one,) for one in touched if one is not None])
        changed += len(updates)
        if len(rows) < BATCH:
            return changed
        after = rows[-1][0]


def _kept(text: str, strip: Callable[[Any], Any]) -> str:
    """The JSON `text` as `strip` leaves it; the same text where that changes nothing."""
    value = json.loads(text)
    kept = strip(value)
    return text if kept == value else canonical_json(kept)
