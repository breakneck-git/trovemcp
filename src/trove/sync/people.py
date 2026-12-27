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
from collections.abc import Callable, Collection
from functools import partial
from typing import Any

from trove import db
from trove.flatten import strip_people, strip_record
from trove.settings import bare
from trove.sync.rewrite import rewrite, spoiled_write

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


def scrub(conn: sqlite3.Connection, stop: threading.Event | None = None, *,
          exclude: Collection[str] = ()) -> int:
    """Take what Trove does not keep of a person out of the rows; how many changed.
    The versions of the pages stay as they are: they go by the ids of people. A
    collection with a row changed has its `data_rev` moved, for a server that holds it
    in memory. Run again, or after a stop between two batches, it ends the same: with
    `stop` set, not all may be done, and `claim` is not to follow. The daemon runs it
    before it writes anything else.

    A text that cannot be read may hold what is not kept too. It goes whole where nothing
    reads the row anew: from the journal of writes (`spoiled_write`), and from a page marked
    gone, or a page or the schema of a collection the sync leaves out (`exclude`, [sync]
    exclude), which are left empty: taken back into the sync, such a collection answers with
    no value for the page until a full pass of it. It stands in any other page or collection
    until a full pass that reads it writes it anew: left empty, a query would answer that the
    page has no value where it has one. So it does in a collection confirmed gone
    (`db.GONE_AT`), which each full pass asks for."""
    marks = dict(conn.execute("SELECT key, value FROM sync_meta WHERE key IN (?, ?)",
                              (KEY, "process_started_at")).fetchall())
    if KEY in marks and marks[KEY] == marks.get("process_started_at"):
        return 0
    excluded = {bare(ds_id) for ds_id in exclude}

    def not_read_anew(table: str, row_id: int) -> str | None:
        ds_id, gone_at = conn.execute(
            "SELECT data_source_id, gone_at FROM pages WHERE rowid = ?" if table == "pages"
            else "SELECT id, NULL FROM data_sources WHERE rowid = ?", (row_id,)).fetchone()
        return "{}" if gone_at is not None or bare(ds_id) in excluded else None

    return sum(rewrite(conn, table, columns,
                       " OR ".join(f"instr({c}, '\"user\"')" for c in columns), strip,
                       partial(_read_anew, conn, table), stop=stop,
                       spoiled=spoiled_write if table == "writes"
                       else partial(not_read_anew, table))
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
