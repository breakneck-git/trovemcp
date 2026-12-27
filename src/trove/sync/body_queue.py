"""The queue of pages whose body the sync is to read (`body_queue`).

Its one writer is the sync process (the daemon's writes are in it): a page written with
a new `last_edited_time` is queued in the transaction that writes it (`edited`); the
pages with no body that a start or the end of a full pass finds, or that move in from a
collection that keeps none, are queued `first`; a body written through the daemon, or
found by a write it refused at another version than the copy's (`behind`), or that a
write a daemon was stopped in may have changed (`write_journal.close_stopped`), is queued
`refresh`, and so is that of a page whose page or database under it a write made, moved, sent
to the trash, brought back or gave another title (`write_journal.Journal.under`); a body read
a week ago is queued `sweep`, one made by an older render `render`, as is one kept too large
under other bounds of a read (`bounds`);
`sync/bodies.py` takes them off once read. A page gone, out of the window or in a
collection that keeps no bodies, moved there too, takes its body and its queuing with it
(`gone`, `forget`, `forget_unkept`), but for the wait for a template of a page gone, which may
come back before that is over. How the queue of each collection stands goes to
`sync_state` at each start and round of the worker (`count`), so `inspect_sync`
says it between two rounds as the last one left it.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable

from trove import body, body_held, body_search
from trove.write_base import LINK_MAX, TEXT_OBJECTS_MAX

# The indexes of `ensure`: the name, the column, and which rows of the queue it holds.
_INDEXES = (
    ("body_queue_by_error", "last_error", "last_error IS NOT NULL"),
    ("body_queue_refresh", "queued_at", "reason = 'refresh'"),
    ("body_queue_failed", "not_before", "attempts > 0"),
)


def ensure(conn: sqlite3.Connection) -> None:
    """The indexes `release` finds the held bodies by, for each page written, and the
    worker the bodies written through the daemon and the failed ones due for another try,
    before each body it reads (`bodies.Worker._next`); without them each of these reads
    the whole queue, which on a first sync holds every page. Inside the caller's
    transaction, at each start of the sync, [bodies] on or not: `release` runs in both.
    They are no migration and `db_schema` does not count them: the version before opens
    the file, and keeps the indexes with every row it writes, as any SQLite does."""
    for name, column, held in _INDEXES:
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS {name} ON body_queue({column}) WHERE {held}")


# A queuing that waits for Notion to fill the body from a template: `refresh` alone is given
# a time to wait for with no failure (`refresh`, `bodies.Worker._store`). A page edited, or
# written again, waits on: the request that applied the template is an edit too, and a body
# read before Notion has filled it would be kept as it was then.
_FILLING = ("body_queue.reason = 'refresh' AND body_queue.attempts = 0 "
            "AND body_queue.not_before IS NOT NULL")


def edited(conn: sqlite3.Connection, page_id: str, now: str) -> None:
    """Queue the page as edited, inside the caller's transaction. One already
    queued is queued anew: a failed read waiting for its next try is tried
    again at once, its count back at 0, and its `queued_at` changes, so a read
    of it under way when this lands is not kept and does not take it off the
    queue (`bodies.Worker._store`). One that waits for a template (`_FILLING`) keeps its
    reason and its wait."""
    conn.execute(
        "INSERT INTO body_queue(page_id, reason, queued_at) VALUES (?, 'edited', ?) "
        "ON CONFLICT(page_id) DO UPDATE SET "
        f"reason = CASE WHEN {_FILLING} THEN body_queue.reason ELSE excluded.reason END, "
        f"not_before = CASE WHEN {_FILLING} THEN body_queue.not_before END, "
        "queued_at = excluded.queued_at, attempts = 0, last_error = NULL",
        (page_id, now),
    )


def refresh(conn: sqlite3.Connection, page_id: str, now: str,
            not_before: str | None = None) -> None:
    """Queue the page to be read first, its body written through the daemon, or
    changed by what the daemon wrote of a page or a database under it, not before
    `not_before` when one is given: inside the caller's transaction, and only when the
    sync keeps its body (a row of `bodies` or of the queue), so a collection that keeps
    none gets no row.
    Like `edited`, a queuing already there is made anew, but one that waits for a template
    (`_FILLING`) waits on, to the later of the two times. The wait after a read that failed
    (`attempts`) goes."""
    conn.execute(
        "INSERT INTO body_queue(page_id, reason, queued_at, not_before) "
        "SELECT ?, 'refresh', ?, ? WHERE EXISTS (SELECT 1 FROM bodies WHERE page_id = ?) "
        "OR EXISTS (SELECT 1 FROM body_queue WHERE page_id = ?) "
        "ON CONFLICT(page_id) DO UPDATE SET reason = excluded.reason, "
        f"queued_at = excluded.queued_at, not_before = CASE WHEN {_FILLING} "
        "THEN max(ifnull(excluded.not_before, ''), body_queue.not_before) "
        "ELSE excluded.not_before END, attempts = 0, last_error = NULL",
        (page_id, now, not_before, page_id, page_id),
    )


# A queuing of these only checks a copy that may well be the body as it is: `read_body`
# answers from it (`catalog._BEHIND` are the others).
_CHECKED = ("first", "sweep", "render")


def behind(conn: sqlite3.Connection, page_id: str, version: str, now: str) -> None:
    """Queue the page to be read first when the copy kept of its body is not at
    `version`, the one Notion was just read at: `read_body` then answers live until the
    copy is read anew. Inside the caller's transaction. A copy at that version queues
    nothing, and neither does a page with no copy that is not queued. A page already
    queued as behind, or for its first read, keeps its queuing and its wait (a template
    Notion still fills, a read that failed), but for `queued_at`: a read of it under way,
    begun before the body was at `version` maybe, is not kept and does not take it off
    the queue (`bodies.Worker._store`)."""
    conn.execute(
        "UPDATE body_queue SET queued_at = ? WHERE page_id = ? AND NOT EXISTS "
        "(SELECT 1 FROM bodies WHERE page_id = body_queue.page_id AND body_version IS ?)",
        (now, page_id, version),
    )
    conn.execute(
        "INSERT INTO body_queue(page_id, reason, queued_at) "
        "SELECT page_id, 'refresh', ? FROM bodies "
        "WHERE page_id = ? AND body_version IS NOT ? "
        "ON CONFLICT(page_id) DO UPDATE SET reason = excluded.reason, "
        "queued_at = excluded.queued_at, not_before = NULL, attempts = 0, last_error = NULL "
        f"WHERE body_queue.reason IN ({', '.join('?' * len(_CHECKED))})",
        (now, page_id, version, *_CHECKED),
    )


def release(conn: sqlite3.Connection, page_id: str, database_id: str | None = None) -> None:
    """The bodies held for `page_id` in the trash (`body_held.held`, or in the
    words it said before) tried again at once, their count back at 0: the page is
    written live. So are those held for `database_id`, the database it is a row of: a
    row is live only where its database is. Inside the caller's transaction; run again,
    it changes none. Run for every page written: found by the index `ensure` makes."""
    held = [body_held.held(page_id), body_held.held_before(page_id)]
    if database_id is not None:
        held.append(body_held.held(body_held.database(database_id)))
    conn.execute(
        "UPDATE body_queue SET not_before = NULL, attempts = 0 "
        f"WHERE last_error IN ({', '.join('?' * len(held))})", held)


def first(conn: sqlite3.Connection, data_source_ids: Iterable[str], now: str,
          page_id: str | None = None) -> int:
    """Queue every live page of these data sources, or `page_id` alone of them, that has
    no body and is not queued yet; how many. Inside the caller's transaction; run
    again, it adds none."""
    ids = list(data_source_ids)
    if not ids:
        return 0
    alone = "p.id = ? AND " if page_id is not None else ""
    cursor = conn.execute(
        "INSERT OR IGNORE INTO body_queue(page_id, reason, queued_at) "
        f"SELECT p.id, 'first', ? FROM pages p WHERE {alone}p.gone_at IS NULL "
        f"AND p.data_source_id IN ({', '.join('?' * len(ids))}) "
        "AND NOT EXISTS (SELECT 1 FROM bodies WHERE page_id = p.id)",
        (now, *([page_id] if page_id is not None else []), *ids),
    )
    return cursor.rowcount


def gone(conn: sqlite3.Connection, page_ids: Iterable[str], now: str) -> None:
    """Drop the pages' bodies and queuings, inside the caller's transaction that marks them
    gone; a page back is queued `edited` anew. One that waits for a template (`_FILLING`) at
    `now` waits on, back before that is over: Notion fills it all the same. Its `queued_at`
    changes, so a read of it under way is not kept."""
    page_ids = list(page_ids)
    waiting = {page_id for page_id in page_ids if conn.execute(
        f"UPDATE body_queue SET queued_at = ? WHERE page_id = ? AND {_FILLING} "
        "AND not_before > ?", (now, page_id, now)).rowcount}
    _drop(conn, page_ids, [page_id for page_id in page_ids if page_id not in waiting])


def forget(conn: sqlite3.Connection, page_ids: Iterable[str]) -> None:
    """Drop the pages' bodies and queuings, inside the caller's transaction that
    deletes them, or moves them where no bodies are kept, before their rows leave
    `pages`."""
    page_ids = list(page_ids)
    _drop(conn, page_ids, page_ids)


def _drop(conn: sqlite3.Connection, bodies: list[str], queued: list[str]) -> None:
    body_search.drop(conn, bodies)
    conn.executemany("DELETE FROM bodies WHERE page_id = ?", [(p,) for p in bodies])
    conn.executemany("DELETE FROM body_queue WHERE page_id = ?", [(p,) for p in queued])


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
    moves no `last_edited_time` (`bodies.SWEEP_S`) and a lost queuing; run again, it adds
    none."""
    ids = list(data_source_ids)
    conn.execute(
        "INSERT OR IGNORE INTO body_queue(page_id, reason, queued_at) "
        "SELECT b.page_id, 'sweep', ? FROM bodies b JOIN pages p ON p.id = b.page_id "
        "WHERE b.synced_at < ? AND p.gone_at IS NULL "
        f"AND p.data_source_id IN ({', '.join('?' * len(ids))})",
        (now, before, *ids),
    )
    # `inspect_sync`: when the sweep last queued a body of the collection.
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
    `inspect_sync`: how many of its pages are queued (`bodies_pending`), and once no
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


# What stands in a markdown of version 4 of `body.render` that 5 may write, or tell, otherwise;
# more than that is no error, and costs a read. Each with a sign it holds, looked for first:
# a start looks at every body kept. In any body: a numbered item, whose version and
# `lossless` hold where its list starts; a block with nothing to read, which may hold such an
# item out of sight (those named hold no blocks, or none that are read); a line of `:-:`,
# which 5 escapes.
_ANYWHERE = (
    ("1.", re.compile(r"1\.(?: |$)", re.MULTILINE)),
    ("<!-- notion:", re.compile(
        rf"<!-- notion:(?!(?:{'|'.join(sorted(body.MEDIA | {'child_page', 'child_database'}))}) )"
    )),
    (":-", re.compile(r"(?:^|(?<=[\s>\[*~])):-+:?(?=[\s<\]*~]|$)", re.MULTILINE)),
)
# In one that is not lossless: a sign that may stand for no mark; a quote that begins with a
# block, which 0.3 held for not carried.
_NOT_LOSSLESS = (
    ("*", re.compile(r"\*")),
    ("~~", re.compile("~~")),
    (">\n", re.compile(r"^([ >]*>)\n\1$", re.MULTILINE)),
)
# In a lossless one, what 0.3 held for carried: a link Notion does not take, by its scheme or
# its length; a block deeper than `DEPTH_MAX`, two signs a level.
_LOSSLESS = (
    ("](", re.compile(
        r"\]\((?:<?(?i:file|javascript|vbscript|data):"
        rf"|<(?:[^<>\n\\]|\\.){{{LINK_MAX // 2}}}|[^\s()<>]{{{LINK_MAX // 2}}})")),
    (" ", re.compile(rf"^[ >]{{{2 * body.DEPTH_MAX}}}", re.MULTILINE)),
)
_FENCE = re.compile(r"^[ >]*`{3,}([^`\n]+)$", re.MULTILINE)
# Where one text of a block may end and the next begin, and the signs of a body none of whose
# blocks takes the bytes of a write, each six of them at the most.
_SEAM = re.compile(r"\*+|~~|`+|\[|\]\(")
_SEAMS = ("*", "~~", "`", "[", "](")
_SMALL = 75_000


def _may_move(markdown: str | None, lossless: int | None) -> bool:
    """Whether version 5 of `body.render` may write a body version 4 wrote so otherwise, or
    give it another version or `lossless`: this version, 0.4.0 and 0.3 are looked at."""
    if markdown is None:
        return False
    if any(sign in markdown and said.search(markdown)
           for sign, said in _ANYWHERE + (_LOSSLESS if lossless else _NOT_LOSSLESS)):
        return True
    if not lossless:
        return False
    return (len(markdown) > _SMALL
            or ("```" in markdown
                and any(named not in body.LANGUAGES for named in _FENCE.findall(markdown)))
            or _many_texts(markdown))


def _many_texts(markdown: str) -> bool:
    """Whether a block of it may be of more texts than a write takes, one of them 2000 signs
    at the most."""
    most = TEXT_OBJECTS_MAX - 10
    return (sum(map(markdown.count, _SEAMS)) + len(markdown) // 1000 > most
            and any(len(_SEAM.findall(block)) + len(block) // 1000 > most
                    for block in markdown.split("\n\n")))


def unmoved(conn: sqlite3.Connection) -> None:
    """Mark as made by version 5 of `body.render` the bodies of version 4 that it writes the
    same (`_may_move`), so that `render`, run next, does not have them read from Notion
    again. Inside the caller's transaction; run again, it changes none. A body it marks
    keeps its text, and SQLite writes only the page of the file that holds the number, not
    the text."""
    same = [(page_id,) for page_id, markdown, lossless in conn.execute(
        "SELECT page_id, markdown, lossless FROM bodies WHERE render_rev = 4")
        if not _may_move(markdown, lossless)]
    conn.executemany("UPDATE bodies SET render_rev = 5 WHERE page_id = ?", same)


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
    than these (or none said, kept before they were written down with it, or what
    is said cannot be read), not queued yet: under these it may be read whole.
    Inside the caller's transaction; run again, it adds none."""
    said = "IIF(json_valid(too_large), json_extract(too_large, '$.{}'), NULL)".format
    conn.execute(
        "INSERT OR IGNORE INTO body_queue(page_id, reason, queued_at) "
        "SELECT page_id, 'render', ? FROM bodies WHERE too_large IS NOT NULL "
        f"AND (IFNULL({said('blocks_max')}, -1) != ? OR IFNULL({said('gets_max')}, -1) != ?)",
        (now, blocks_max, gets_max),
    )
