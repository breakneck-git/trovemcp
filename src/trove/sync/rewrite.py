"""Rows of an older `trove-sync` brought to what Trove keeps now, a batch at a time.

Each batch is read and written in one transaction. A daemon of 0.3.2 or older takes no
lock on the database, so one may be writing beside this process: a row it changes
between a read and a write of ours would be put back as it was read.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable, Sequence
from typing import Any

from trove import db
from trove.sync import write
from trove.version import canonical_json, read_json

log = logging.getLogger("trove.sync.rewrite")

# The rows one transaction goes through: how long another process waits to write.
BATCH = 500


def spoiled_write(_row_id: int) -> str:
    """What is left of a text of the journal of writes that cannot be read (`rewrite`): it may
    hold what Trove does not keep, and every reader of a row takes this as saying nothing."""
    return "null"


def rewrite(conn: sqlite3.Connection, table: str, columns: Sequence[str], where: str,
            keep: Callable[[Any], Any], then: Callable[[list[int], int], None],
            after: int = 0, stop: threading.Event | None = None,
            spoiled: Callable[[int], str | None] = lambda _row_id: None) -> int:
    """Leave the JSON `columns` of the rows of `table` past the rowid `after`, those that
    `where` picks, as `keep` makes them; how many rows changed. `then` is called in the
    transaction of each batch with the rowids it changed and the last it went through.
    `stop` set ends it between two batches, and the caller asks it whether all the rows
    were gone through. After a stop of any kind, the batches before it stand. A text that
    cannot be read (`read_json`), or that `keep` cannot go through, is left as `spoiled` says
    by its rowid (None: as it is), and stops nothing: the daemon would start on it no more.
    `keep` calls itself for each level, so it gives up on a text about a thousand levels deep
    that could still be read as JSON: that one is left so too. Notion gives nothing as deep,
    nor does Trove write it."""

    def kept_of(row_id: int, text: str | bytes) -> str | bytes:
        try:
            return _kept(text, keep)
        except (ValueError, RecursionError):
            left = spoiled(row_id)
            log.warning("row %s of %s holds a text that cannot be read as JSON: %s", row_id, table,
                        "left as it is" if left is None else f"left as {left}")
            return text if left is None else left

    changed = 0
    while stop is None or not stop.is_set():
        with write.transaction(conn):
            through = conn.execute(
                f"SELECT MAX(rowid) FROM (SELECT rowid FROM {table} WHERE rowid > ? "
                "ORDER BY rowid LIMIT ?)", (after, BATCH)).fetchone()[0]
            if through is None:
                return changed
            updates = []
            for row_id, *texts in db.rows_read(
                    conn, f"SELECT rowid, {', '.join(columns)} FROM {table} "
                    f"WHERE rowid > ? AND rowid <= ? AND ({where})", (after, through)):
                kept = [text and kept_of(row_id, text) for text in texts]
                if kept != texts:
                    updates.append((*kept, row_id))
            conn.executemany(
                f"UPDATE {table} SET {', '.join(f'{c} = CAST(? AS TEXT)' for c in columns)} "
                "WHERE rowid = ?", updates)
            then([row[-1] for row in updates], through)
        changed += len(updates)
        after = through
    return changed


def _kept(text: str | bytes, keep: Callable[[Any], Any]) -> str | bytes:
    """The JSON `text` as `keep` leaves it; the same text where that changes nothing."""
    value = read_json(text)
    kept = keep(value)
    return text if kept == value else canonical_json(kept)
