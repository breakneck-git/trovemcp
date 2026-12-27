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
import threading
from collections.abc import Callable
from functools import partial
from typing import Any

from trove import db
from trove.flatten import strip_people, strip_record
from trove.sync.rewrite import SPOILED_WRITE, rewrite

KEY = "people.kept_by"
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


def scrub(conn: sqlite3.Connection, stop: threading.Event | None = None) -> int:
    """Take what Trove does not keep of a person out of the rows; how many changed.
    The versions of the pages stay as they are: they go by the ids of people. A
    collection with a row changed has its `data_rev` moved, for a server that holds it
    in memory. Run again, or after a stop between two batches, it ends the same: with
    `stop` set, not all may be done, and `claim` is not to follow. The daemon runs it
    before it writes anything else. A text that cannot be read is dropped from a write
    (`SPOILED_WRITE`), and left in a page or a collection, which the next full pass reads anew."""
    marks = dict(conn.execute("SELECT key, value FROM sync_meta WHERE key IN (?, ?)",
                              (KEY, "process_started_at")).fetchall())
    if KEY in marks and marks[KEY] == marks.get("process_started_at"):
        return 0
    return sum(rewrite(conn, table, columns,
                       " OR ".join(f"instr({c}, '\"user\"')" for c in columns), strip,
                       partial(_read_anew, conn, table), stop=stop,
                       spoiled=SPOILED_WRITE if table == "writes" else None)
               for table, columns, strip in _HELD)


def _read_anew(conn: sqlite3.Connection, table: str, changed: list[int], _through: int) -> None:
    """Move the `data_rev` of the collections the pages `changed` are of. No page came or
    went: `pages_live` stands, and is not counted again."""
    if table == "pages" and changed:
        conn.execute(
            "UPDATE sync_state SET data_rev = data_rev + 1 WHERE collection IN "
            "(SELECT collection FROM data_sources WHERE id IN (SELECT data_source_id "
            "FROM pages WHERE rowid IN (SELECT value FROM json_each(?))))",
            (json.dumps(changed),))
