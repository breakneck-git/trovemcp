"""Rows of an older `trove-sync` brought to what Trove keeps now, a batch at a time.

Each batch is read and written in one transaction. A daemon of 0.3.2 or older takes no
lock on the database, so one may be writing beside this process: a row it changes
between a read and a write of ours would be put back as it was read.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Sequence
from typing import Any

from trove.sync import write
from trove.version import canonical_json

# The rows one transaction goes through: how long another process waits to write.
BATCH = 500


def rewrite(conn: sqlite3.Connection, table: str, columns: Sequence[str], where: str,
            keep: Callable[[Any], Any], then: Callable[[list[int], int], None],
            after: int = 0, stop: threading.Event | None = None) -> int:
    """Leave the JSON `columns` of the rows of `table` past the rowid `after`, those that
    `where` picks, as `keep` makes them; how many rows changed. `then` is called in the
    transaction of each batch with the rowids it changed and the last it went through.
    `stop` set ends it between two batches, and the caller asks it whether all the rows
    were gone through. After a stop of any kind, the batches before it stand."""
    changed = 0
    while stop is None or not stop.is_set():
        with write.transaction(conn):
            through = conn.execute(
                f"SELECT MAX(rowid) FROM (SELECT rowid FROM {table} WHERE rowid > ? "
                "ORDER BY rowid LIMIT ?)", (after, BATCH)).fetchone()[0]
            if through is None:
                return changed
            updates = []
            for row_id, *texts in conn.execute(
                    f"SELECT rowid, {', '.join(columns)} FROM {table} "
                    f"WHERE rowid > ? AND rowid <= ? AND ({where})", (after, through)):
                kept = [text and _kept(text, keep) for text in texts]
                if kept != texts:
                    updates.append((*kept, row_id))
            conn.executemany(
                f"UPDATE {table} SET {', '.join(f'{c} = ?' for c in columns)} "
                "WHERE rowid = ?", updates)
            then([row[-1] for row in updates], through)
        changed += len(updates)
        after = through
    return changed


def _kept(text: str, keep: Callable[[Any], Any]) -> str:
    """The JSON `text` as `keep` leaves it; the same text where that changes nothing."""
    value = json.loads(text)
    kept = keep(value)
    return text if kept == value else canonical_json(kept)
