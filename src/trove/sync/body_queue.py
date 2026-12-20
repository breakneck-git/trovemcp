"""The queue of pages whose body the sync is to read (`body_queue`).

Its one writer is the sync process (the daemon's writes are in it): a page written with a new `last_edited_time` is
queued in the transaction that writes it (`edited`); the pages a start finds
with no body are queued `first`; a body written through the daemon is queued `refresh`;
a body read a week ago is queued `sweep`, one made by an older render
`render`, as is one kept too large under other bounds of a read (`bounds`);
`sync/bodies.py` takes them off once read. A page gone, out
of the window or of a collection that keeps no bodies takes its body and its
queuing with it (`forget`, `forget_unkept`). How the queue of each collection
stands goes to `sync_state` at each start and round of the worker (`count`), so
`status` says it between two rounds as the last one left it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from trove import body_search


def edited(conn: sqlite3.Connection, page_id: str, now: str) -> None:
    """Queue the page as edited, inside the caller's transaction. One already
    queued is queued anew: a failed read waiting for its next try is tried
    again at once, its count back at 0, and its `queued_at` changes, so a read
    of it under way when this lands is not kept and does not take it off the
    queue (`bodies.Worker._store`)."""
    conn.execute(
        "INSERT INTO body_queue(page_id, reason, queued_at) VALUES (?, 'edited', ?) "
        "ON CONFLICT(page_id) DO UPDATE SET reason = excluded.reason, "
        "queued_at = excluded.queued_at, not_before = NULL, attempts = 0, last_error = NULL",
        (page_id, now),
    )


def refresh(conn: sqlite3.Connection, page_id: str, now: str,
            not_before: str | None = None) -> None:
    """Queue the page to be read first, its body written through the daemon,
    not before `not_before` when one is given: inside the caller's
    transaction, and only when the sync keeps its body (a row of `bodies` or of
    the queue), so a collection that keeps none gets no row. Like `edited`, a
    queuing already there is made anew."""
    conn.execute(
        "INSERT INTO body_queue(page_id, reason, queued_at, not_before) "
        "SELECT ?, 'refresh', ?, ? WHERE EXISTS (SELECT 1 FROM bodies WHERE page_id = ?) "
        "OR EXISTS (SELECT 1 FROM body_queue WHERE page_id = ?) "
        "ON CONFLICT(page_id) DO UPDATE SET reason = excluded.reason, "
        "queued_at = excluded.queued_at, not_before = excluded.not_before, attempts = 0, "
        "last_error = NULL",
        (page_id, now, not_before, page_id, page_id),
    )


# What the error of a held body says, after the page it names (`held`); found by
# `read_body` too, which answers the copy kept rather than the empty body live.
HELD = ", the page or one above it, is in the trash: Notion gives the body empty"


def trashed(page_id: str) -> str:
    """What a body read empty is while `page_id`, the page or one above it, is
    in the trash (`body_read.in_trash`): said by `held`, and by a live
    `read_body` of a body the sync keeps no copy of."""
    return f"{page_id}{HELD}"


def held(page_id: str) -> str:
    """The error of a body read empty while `page_id`, the page or one above it,
    is in the trash (`bodies.Worker`): the read is kept nowhere, the copy before
    (if any) stays as it was, and the page stays queued, tried again as a
    failed read is, and at once when the page in the trash is written back live
    (`release`)."""
    return f"{trashed(page_id)}, and that read is not kept"


# The words `held` said before, still in the queue rows an earlier version held:
# `release` finds them too.
_HELD_BEFORE = ", and the body before is kept"


def release(conn: sqlite3.Connection, page_id: str) -> None:
    """The bodies held for `page_id` in the trash (`held`, or in the words it
    said before) tried again at once, their count back at 0: the page is
    written live. Inside the caller's transaction; run again, it changes none."""
    conn.execute(
        "UPDATE body_queue SET not_before = NULL, attempts = 0 WHERE last_error IN (?, ?)",
        (held(page_id), f"{trashed(page_id)}{_HELD_BEFORE}"),
    )


def first(conn: sqlite3.Connection, data_source_ids: Iterable[str], now: str) -> int:
    """Queue every live page of these data sources that has no body and is not
    queued yet; how many. Inside the caller's transaction; run again, it adds none."""
    ids = list(data_source_ids)
    if not ids:
        return 0
    cursor = conn.execute(
        "INSERT OR IGNORE INTO body_queue(page_id, reason, queued_at) "
        "SELECT id, 'first', ? FROM pages "
        f"WHERE gone_at IS NULL AND data_source_id IN ({', '.join('?' * len(ids))}) "
        "AND id NOT IN (SELECT page_id FROM bodies)",
        (now, *ids),
    )
    return cursor.rowcount


def forget(conn: sqlite3.Connection, page_ids: Iterable[str]) -> None:
    """Drop the pages' bodies and queuings, inside the caller's transaction that
    marks them gone or deletes them, before their rows leave `pages`; a page
    back is queued `edited` anew."""
    page_ids = list(page_ids)
    body_search.drop(conn, page_ids)
    for page_id in page_ids:
        conn.execute("DELETE FROM bodies WHERE page_id = ?", (page_id,))
        conn.execute("DELETE FROM body_queue WHERE page_id = ?", (page_id,))


def forget_unkept(conn: sqlite3.Connection, data_source_ids: Iterable[str]) -> None:
    """Drop every body and queuing but those of the live pages of these data
    sources, the ones whose bodies are kept; inside the caller's transaction."""
    ids = list(data_source_ids)
    live = ("SELECT id FROM pages WHERE gone_at IS NULL "
            f"AND data_source_id IN ({', '.join('?' * len(ids))})")
    body_search.drop(conn, [row[0] for row in conn.execute(
        f"SELECT page_id FROM bodies WHERE page_id NOT IN ({live})", ids)])
    for table in ("bodies", "body_queue"):
        conn.execute(f"DELETE FROM {table} WHERE page_id NOT IN ({live})", ids)


def sweep(conn: sqlite3.Connection, data_source_ids: Iterable[str], before: str,
          now: str) -> None:
    """Queue `sweep` every kept body of these data sources last read before
    `before`, not queued yet; inside the caller's transaction. It catches what
    moves no `last_edited_time` (an edit of a block below the top level) and a
    lost queuing; run again, it adds none."""
    ids = list(data_source_ids)
    conn.execute(
        "INSERT OR IGNORE INTO body_queue(page_id, reason, queued_at) "
        "SELECT b.page_id, 'sweep', ? FROM bodies b JOIN pages p ON p.id = b.page_id "
        "WHERE b.synced_at < ? AND p.gone_at IS NULL "
        f"AND p.data_source_id IN ({', '.join('?' * len(ids))})",
        (now, before, *ids),
    )
    # `status`: when the sweep last queued a body of the collection.
    conn.execute(
        "UPDATE sync_state SET bodies_sweep_at = ? WHERE collection IN ("
        f"SELECT d.collection {_QUEUED} AND q.reason = 'sweep' AND q.queued_at = ?)",
        (now, now),
    )


# The queued pages that are live, each with its collection's data source as `d`.
_QUEUED = ("FROM body_queue q JOIN pages p ON p.id = q.page_id "
           "JOIN data_sources d ON d.id = p.data_source_id WHERE p.gone_at IS NULL")


def count(conn: sqlite3.Connection, data_source_ids: Iterable[str], now: str) -> None:
    """Say in `sync_state` how the bodies of each collection stand, for
    `status`: how many of its pages are queued (`bodies_pending`), and once no
    page of it is left to read a first time, when that was first seen
    (`bodies_first_done_at`): a pass has listed the collection whole, and no
    live page of it is without a body (a page leaves the queue only with its
    body kept, so a read that failed is still to do). Before its first pass a
    fresh database has no page at all, and that is no first read done. A
    collection that keeps no bodies (not among these data sources) has none
    of the three. Inside the caller's transaction; run again, it writes the
    same."""
    ids = list(data_source_ids)
    kept = f"SELECT collection FROM data_sources WHERE id IN ({', '.join('?' * len(ids))})"
    conn.execute(
        "UPDATE sync_state SET "
        f"bodies_pending = (SELECT count(*) {_QUEUED} AND d.collection = sync_state.collection), "
        "bodies_first_done_at = COALESCE(bodies_first_done_at, CASE WHEN "
        "COALESCE(success_at, full_success_at) IS NOT NULL AND NOT EXISTS ("
        "SELECT 1 FROM pages p JOIN data_sources d ON d.id = p.data_source_id "
        "WHERE p.gone_at IS NULL AND d.collection = sync_state.collection "
        "AND p.id NOT IN (SELECT page_id FROM bodies)"
        f") THEN ? END) WHERE collection IN ({kept})",
        (now, *ids),
    )
    conn.execute(
        "UPDATE sync_state SET bodies_pending = NULL, bodies_first_done_at = NULL, "
        f"bodies_sweep_at = NULL WHERE collection NOT IN ({kept})",
        ids,
    )


def render(conn: sqlite3.Connection, render_rev: int, now: str) -> None:
    """Queue `render` every body made by another version of `body.render`, not
    queued yet; inside the caller's transaction; run again, it adds none."""
    conn.execute(
        "INSERT OR IGNORE INTO body_queue(page_id, reason, queued_at) "
        "SELECT page_id, 'render', ? FROM bodies WHERE render_rev != ?",
        (now, render_rev),
    )


def bounds(conn: sqlite3.Connection, blocks_max: int, gets_max: int, now: str) -> None:
    """Queue `render` every body kept too large under bounds of a read other
    than these (or none said, kept before they were written down with it), not
    queued yet: under these it may be read whole. Inside the caller's
    transaction; run again, it adds none."""
    conn.execute(
        "INSERT OR IGNORE INTO body_queue(page_id, reason, queued_at) "
        "SELECT page_id, 'render', ? FROM bodies WHERE too_large IS NOT NULL "
        "AND (IFNULL(json_extract(too_large, '$.blocks_max'), -1) != ? "
        "OR IFNULL(json_extract(too_large, '$.gets_max'), -1) != ?)",
        (now, blocks_max, gets_max),
    )
