"""The sync's writes: the pages of one listing answer per transaction, `gone_at`, the
state and the journal.

Every change to a collection's data moves its `data_rev` and recounts
`pages_live` in the same transaction, so a reader that takes both in one
read transaction never sees half a write. A page's `synced_at` is when the sync last
wrote its row: a page a pass lists as it is stored is not written, and keeps it, with
its `fetched_at`, the time of the answer the row was made from. A page read by id, by
the daemon or for the other side of a relation, is written each time.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

from trove import body_search, db
from trove.flatten import capped, page_icon, page_parent, strip_file, strip_people
from trove.notion import BROUGHT_BACK, IN_TRASH, STOPPED, RequestStats
from trove.schema_map import property_name
from trove.settings import Source
from trove.sync import body_queue
from trove.version import canonical_json, object_of


@dataclass
class RunCounters:
    """The counters of one `sync_runs` row."""

    requests: int = 0
    http_429: int = 0
    pages_read: int = 0
    # Pages whose stored data changed (new, edited, revived or moved here).
    pages_upserted: int = 0
    pages_gone: int = 0
    # Pages missing from the listing that Notion still serves as live.
    gone_refuted: int = 0
    # Candidates left unread: over the per-pass limit or after a failed read.
    gone_unchecked: int = 0
    pages_pruned: int = 0
    rel_seen: int = 0
    rel_moved: int = 0
    rel_reread: int = 0
    rel_deferred: int = 0
    seen_lag_max_s: float | None = None
    # Pages not written: their `last_edited_time` is no time (`pages.edited_at`).
    pages_refused: int = 0

    def charge(self, before: RequestStats, after: RequestStats) -> None:
        """The requests and 429 answers of the pass: what the client counted from
        `before` to `after`."""
        self.requests = after.requests - before.requests
        self.http_429 = after.http_429 - before.http_429


@dataclass(frozen=True)
class Upsert:
    changed: bool
    revived: bool


@dataclass(frozen=True)
class Row:
    """One page to write, all its fields already read: `props` keyed by property id,
    through `strip_volatile`; `fetched_at`, when the API answer it comes from came."""

    page: dict
    props: dict
    version: str
    incomplete: dict | None
    fetched_at: str


# One write transaction of the sync: the database's own (`db.transaction`).
transaction = db.transaction


def ensure_source(conn: sqlite3.Connection, source: Source, title: str | None) -> None:
    """The `data_sources` row and the `sync_state` row of a collection.

    A title of None keeps the one already stored. A data source stored under
    another name is renamed, its `sync_state` row with it: its marks stay. The
    name must be free (`free_name`). With both rows as asked, nothing is written:
    every pass calls this."""
    with transaction(conn):
        row = conn.execute(
            "SELECT collection, title, EXISTS ("
            "  SELECT 1 FROM sync_state s WHERE s.collection = d.collection) AS has_state "
            "FROM data_sources d WHERE id = ?", (source.data_source_id,)
        ).fetchone()
        if (row is not None and row["collection"] == source.name and row["has_state"]
                and title in (None, row["title"])):
            return
        if row is not None and row["collection"] != source.name:
            # A state row of the new name belongs to no data source (the name is
            # free): the renamed one's marks are the ones that count.
            conn.execute("DELETE FROM sync_state WHERE collection = ?", (source.name,))
            conn.execute(
                "UPDATE sync_state SET collection = ? WHERE collection = ?",
                (source.name, row["collection"]),
            )
        conn.execute(
            "INSERT INTO data_sources(id, collection, title) VALUES (?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET collection=excluded.collection, "
            "title=COALESCE(excluded.title, title)",
            (source.data_source_id, source.name, title),
        )
        conn.execute(
            "INSERT INTO sync_state(collection) VALUES (?) ON CONFLICT(collection) DO NOTHING",
            (source.name,),
        )


def store_schema(conn: sqlite3.Connection, source: Source, schema: dict, at: str) -> bool:
    """Keep the data source's schema as read at `at`; whether its properties changed.

    A change of properties adds the names it took away to the journal of former
    names in `schema_prev_json` (`_former_names`), stamps `schema_at` and moves
    `data_rev`. A change of the rest (title, description) is kept as the schema but
    moves none of those, and the same schema again writes nothing (`_kept_schema`).
    """
    return change_schema(conn, source, lambda _held: schema, at)


def change_schema(
    conn: sqlite3.Connection, source: Source, change: Callable[[dict | None], dict | None],
    at: str,
) -> bool:
    """Keep what `change` makes of the schema held now (None: none is held, or none that
    can be read), which it does not change in place, read and written in one transaction,
    as `store_schema` keeps a schema; nothing when it makes None. Whether the properties
    changed."""
    with transaction(conn):
        row = conn.execute(
            "SELECT schema_json, schema_prev_json FROM data_sources WHERE id = ?",
            (source.data_source_id,),
        ).fetchone()
        old = object_of(row["schema_json"]) if row is not None else None
        made = change(old)
        if made is None:
            return False
        schema = _kept_schema(made)
        if old is not None and old.get("properties") == schema.get("properties"):
            if old != schema:
                conn.execute(
                    "UPDATE data_sources SET schema_json = ? WHERE id = ?",
                    (canonical_json(schema), source.data_source_id),
                )
            return False
        prev = _former_names(
            row["schema_prev_json"] if row is not None else None,
            old.get("properties") if old is not None else None,
            schema.get("properties"),
        )
        conn.execute(
            "UPDATE data_sources SET schema_prev_json = ?, schema_json = ?, schema_at = ? "
            "WHERE id = ?",
            (prev, canonical_json(schema), at, source.data_source_id),
        )
        _touch_state(conn, source.data_source_id)
    return True


def schemas_not_ahead(conn: sqlite3.Connection, now: str) -> None:
    """Take a schema that changed after `now`, while the clock was ahead, for one that changed
    `now`: every full pass would be from before it until the clock is there again, and each
    tick a full one. Looked for first: an update that finds no row takes the lock of a writer
    all the same, and would wait for that of another program at every tick."""
    if conn.execute("SELECT 1 FROM data_sources WHERE schema_at > ? LIMIT 1",
                    (now,)).fetchone() is None:
        return
    with transaction(conn):
        conn.execute("UPDATE data_sources SET schema_at = ? WHERE schema_at > ?", (now, now))


def _kept_schema(made: dict) -> dict:
    """A data source as the database keeps it: without what Notion makes anew for each
    answer, the `request_id` and the signed link of an icon or a cover it hosts, and with
    no more of a person, whom a title or a description may mention, than Trove keeps."""
    kept = {key: value for key, value in strip_people(made).items() if key != "request_id"}
    return {**kept, **{key: strip_file(kept[key]) for key in ("icon", "cover") if key in kept}}


def _former_names(prev_json: str | None, old: Any, new: Any) -> str | None:
    """The journal of former names after a change of properties from `old` to `new`.

    `{"properties": {former name: {id, name, type}}}`, in the order the names were
    given up: a select gains options whenever a page is written with a new value,
    so a hint kept only from the schema before the last change would not live long.
    A property whose id is gone or whose name changed adds its old name
    at the end; a name the new schema has leaves the journal. An unreadable journal
    starts anew. None when nothing is left.
    """
    table = (object_of(prev_json) or {}).get("properties")
    # A whole schema kept before the journal reads the same way: every entry has
    # id, name and type, the rest (a select's options) is dropped; names still in
    # use leave it below. An entry without a string id or type is dropped too: the
    # MCP side would not read the journal at all with it.
    journal = {
        name: {"id": entry.get("id"), "name": property_name(name, entry), "type": entry.get("type")}
        for name, entry in (table.items() if isinstance(table, dict) else ())
        if isinstance(entry, dict)
        and isinstance(entry.get("id"), str) and isinstance(entry.get("type"), str)
    }
    old = old if isinstance(old, dict) else {}
    new = new if isinstance(new, dict) else {}
    names_now = {
        prop.get("id"): property_name(name, prop)
        for name, prop in new.items() if isinstance(prop, dict)
    }
    for name, prop in old.items():
        if not isinstance(prop, dict):
            continue
        former = property_name(name, prop)
        if names_now.get(prop.get("id")) != former:
            journal.pop(former, None)
            journal[former] = {"id": prop.get("id"), "name": former, "type": prop.get("type")}
    for name, prop in new.items():
        journal.pop(property_name(name, prop) if isinstance(prop, dict) else name, None)
    if not journal:
        return None
    # Not _dumps: the order of the entries is the order of the changes.
    return json.dumps({"properties": journal}, ensure_ascii=False, separators=(",", ":"))


def schema_held(conn: sqlite3.Connection, source: Source) -> dict | None:
    """The collection's schema as last stored, empty if none was read yet or it cannot be
    read; None where the sync has not met the collection."""
    row = conn.execute(
        "SELECT schema_json FROM data_sources WHERE id = ?", (source.data_source_id,)
    ).fetchone()
    return None if row is None else object_of(row["schema_json"]) or {}


def stored_schema(conn: sqlite3.Connection, source: Source) -> dict:
    """The collection's schema as last stored; empty if none was read yet, or it cannot be
    read."""
    return schema_held(conn, source) or {}


def live_ids(conn: sqlite3.Connection, source: Source) -> set[str]:
    """The ids of the pages of the collection that are not gone."""
    return {page_id for (page_id,) in conn.execute(
        "SELECT id FROM pages WHERE data_source_id = ? AND gone_at IS NULL",
        (source.data_source_id,))}


def _touch_state(conn: sqlite3.Connection, data_source_id: str) -> None:
    """data_rev + 1 and a fresh pages_live for the collection; inside a transaction."""
    conn.execute(
        "UPDATE sync_state SET data_rev = data_rev + 1, pages_live = ("
        "  SELECT count(*) FROM pages WHERE data_source_id = :ds AND gone_at IS NULL"
        ") WHERE collection = (SELECT collection FROM data_sources WHERE id = :ds)",
        {"ds": data_source_id},
    )


def upsert_pages(
    conn: sqlite3.Connection,
    source: Source,
    rows: Sequence[Row],
    now: str,
    *,
    keep_body: bool = False,
    skip_equal: bool = False,
    held: Mapping[str, str | None] | None = None,
) -> list[Upsert]:
    """Write the pages of one listing answer in one transaction, each as `_upsert_row`
    writes it, in order: a page given twice is left as the last. Each collection whose
    data changed (this one, and one a page moved here from) has `data_rev` moved once.
    Nothing is read from Notion here: the rows come whole. With nothing to write, no
    transaction is begun. With `skip_equal`, a page the row holds as it came is not
    written. With `held`, neither is one whose row was written while Notion was asked
    about it (`_as_held`)."""
    if not rows:
        return []
    touched: set[str] = set()
    with transaction(conn):
        results = [_upsert_row(conn, source, row, now, keep_body, touched, skip_equal)
                   if _as_held(conn, row.page["id"], held)
                   else Upsert(changed=False, revived=False)
                   for row in rows]
        for data_source_id in sorted(touched):
            _touch_state(conn, data_source_id)
    return results


def read_later(held: str | None, fetched_at: str) -> bool:
    """Whether a row whose answer came at `held` was made from a later answer than the
    one that came at `fetched_at`. Asked inside the transaction that writes.

    A `held` after the time now says nothing: the host's clock was ahead when the row
    was read and has been set back since. When it was read is not known, and no answer
    is held off by it; the next row written has a time of the clock as it is."""
    return held is not None and fetched_at < held <= db.utc_now()


def _upsert_row(
    conn: sqlite3.Connection,
    source: Source,
    row: Row,
    now: str,
    keep_body: bool,
    touched: set[str],
    skip_equal: bool,
) -> Upsert:
    """Write one page and clear its `gone_at`, inside a transaction; the collections
    whose data it changed go into `touched`. With `keep_body`
    (`Settings.keeps_bodies`), a page new, back, or at a new `last_edited_time` has
    its body queued; one that moved here from a collection that keeps none, which
    leaves its edit time as it was, is queued for its first. Moved to a collection that
    keeps no bodies, it takes none along.

    A row already made from a later answer (`read_later`) stays as it is: a pass that
    listed the page before a write through the daemon must not put the old values back.
    An equal time writes: the same answer again. A later `last_edited_time` writes
    whatever the times: Notion's clock, not this host's, says the answer is newer,
    and a host clock set back must not keep an edit out until the next full pass.
    Not over a gone mark: `mark_gone` moves no `last_edited_time`, and an older
    answer must not bring back a page later found gone.
    An earlier `last_edited_time` in an answer that came earlier too is not written over
    a live row, whatever the clock says now: both clocks say the answer is the older one.

    With `skip_equal`, a live row that holds all the page came with is left as it is, its
    `synced_at` and `fetched_at` too. Not one with no `fetched_at`, of an old version, nor
    one with a later time than the answer's, of a clock that was ahead: written, it gets
    a right one. Without `skip_equal` an equal row is written for its new `fetched_at`:
    by it `mark_gone` knows a page written while it was checked.
    """
    page, fetched_at = row.page, row.fetched_at
    props_json = canonical_json(row.props)
    incomplete_json = canonical_json(row.incomplete) if row.incomplete is not None else None
    old = conn.execute(
        "SELECT data_source_id, props_json, version, last_edited_time, gone_at, "
        "incomplete_json, icon_json, parent_json, fetched_at, created_time "
        "FROM pages WHERE id = ?",
        (page["id"],),
    ).fetchone()
    if old is not None:
        gone = old["gone_at"] is not None
        later = read_later(old["fetched_at"], fetched_at)
        if later and (gone or page["last_edited_time"] <= old["last_edited_time"]):
            return Upsert(changed=False, revived=False)
        if (not gone and old["fetched_at"] is not None and fetched_at < old["fetched_at"]
                and page["last_edited_time"] < old["last_edited_time"]):
            return Upsert(changed=False, revived=False)
    # A key the answer lacks says nothing of it: what the row holds stays.
    icon_json, parent_json = (
        listed if listed is not None or old is None else old[column]
        for listed, column in zip(_shown_json(page), ("icon_json", "parent_json"), strict=True)
    )
    new = (
        source.data_source_id,
        props_json,
        row.version,
        page["last_edited_time"],
        None,
        incomplete_json,
        icon_json,
        parent_json,
    )
    changed = old is None or tuple(old)[:8] != new
    if (skip_equal and old is not None and not changed
            and old["created_time"] == page["created_time"]
            and old["fetched_at"] is not None and old["fetched_at"] <= fetched_at):
        return Upsert(changed=False, revived=False)
    revived = old is not None and old["gone_at"] is not None
    conn.execute(
        "INSERT INTO pages(id, data_source_id, props_json, version, last_edited_time, "
        "created_time, synced_at, gone_at, incomplete_json, icon_json, parent_json, "
        "fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET data_source_id=excluded.data_source_id, "
        "props_json=excluded.props_json, version=excluded.version, "
        "last_edited_time=excluded.last_edited_time, created_time=excluded.created_time, "
        "synced_at=excluded.synced_at, gone_at=NULL, incomplete_json=excluded.incomplete_json, "
        "icon_json=excluded.icon_json, parent_json=excluded.parent_json, "
        "fetched_at=excluded.fetched_at",
        (
            page["id"],
            source.data_source_id,
            props_json,
            row.version,
            page["last_edited_time"],
            page["created_time"],
            now,
            incomplete_json,
            icon_json,
            parent_json,
            fetched_at,
        ),
    )
    edited = (old is None or old["gone_at"] is not None
              or old["last_edited_time"] != page["last_edited_time"])
    moved = old is not None and old["data_source_id"] != source.data_source_id
    if keep_body and (edited or moved):
        # write_journal reads this module: imported here, not at the top.
        from trove.sync.write_journal import filling_until

        filling = filling_until(conn, page["id"])
        if edited or filling is not None:
            body_queue.edited(conn, page["id"], now, filling)
        else:
            body_queue.first(conn, [source.data_source_id], now, page_id=page["id"])
    elif moved:
        body_queue.forget(conn, [page["id"]])
    if old is not None and old["props_json"] != props_json:
        # The title is in the index with the body: kept in step with it.
        body_search.retitle(conn, page["id"], old["props_json"], props_json)
    if changed:
        # Live, it may be back from the trash: the bodies held for it are read.
        from trove.sync.pages import parent_database

        body_queue.release(conn, page["id"], parent_database(page))
        touched.add(source.data_source_id)
        if old is not None and old["data_source_id"] != source.data_source_id:
            # The page moved here: the collection it left changed as well.
            touched.add(old["data_source_id"])
    if revived:
        # The pages that went with it, under it, are met only in the whole list; the
        # note counts from the answer that showed it back.
        note_sweep(conn, fetched_at)
    return Upsert(changed=changed, revived=revived)


# Notes that the next pass of the pages outside databases must read the whole list
# (sweep), once its wait after the last is over (`outside._note_due`): a page was marked
# gone and written live again; or a row of a collection was marked gone — the pages
# under a row are in `pages`, and those that went with it (a row in the trash) are met
# only by a sweep (`outside.outside_pass`), not by the incremental pass: their edit
# times are as they were; or a page under a row of a wiki database left the window of its
# collection, and is one of the pages from then on; or Trove itself put in the trash, or took
# out of it, a page outside databases, a database, or blocks that hold either
# (`write_journal.sweep_after`, `body_write.then_queued`). A table of the writer's connection
# alone (TEMP), no part of the file. A note is due `SEARCH_LAG_S` after the change: search
# lists the pages that came back or went with it only some seconds later, and a sweep
# before would not meet them. Each note is numbered: a sweep takes off only those due
# when it began to read the whole list and made before it, not one a write made while it
# read (the writer's lock is held for a transaction, not a pass), and only once it has
# read the list; one that failed on its way leaves them. A process that stops between
# the note and the pass loses it (a restart of the daemon). The next one makes it anew where
# a write of Trove's asked for it, by the journal (`write_journal.sweep_after_start`); of what
# a pass found, the daily sweep is left, a day at most.
_SWEEP = ("CREATE TEMP TABLE IF NOT EXISTS sweep_needed("
          "n INTEGER PRIMARY KEY AUTOINCREMENT, due_at TEXT NOT NULL)")
# How long after a change search lists the pages under it: 17-20 s measured, three
# times that. Notion is not known to promise a bound on the lag of its index; a page
# search lists later still is met by the daily sweep.
SEARCH_LAG_S = 60


# Parents that are never a data source: a page under one is met in the pages outside
# databases, unless it is under a row of a wiki database.
ELSEWHERE = ("page_id", "workspace", "block_id")


def note_sweep(conn: sqlite3.Connection, at: str) -> None:
    """Say that a pass of the pages outside databases must sweep once search lists
    what changed at `at`, inside the caller's transaction."""
    due = db.stamp(datetime.fromisoformat(at) + timedelta(seconds=SEARCH_LAG_S))
    conn.execute(_SWEEP)
    conn.execute("INSERT INTO temp.sweep_needed(due_at) VALUES (?)", (due,))


def sweep_needed(conn: sqlite3.Connection, now: str) -> int | None:
    """The number of the last note that a sweep is needed (`note_sweep`) due at `now`
    and not taken off by a sweep (`swept`); None when there is none."""
    conn.execute(_SWEEP)
    row = conn.execute("SELECT max(n) FROM temp.sweep_needed WHERE " + _DUE,
                       (_stamped(now),)).fetchone()
    return None if row[0] is None else int(row[0])


def swept(conn: sqlite3.Connection, upto: int | None, now: str) -> None:
    """A sweep of the pages outside databases that began to read the whole list at
    `now`, when `upto` was the last note due (`sweep_needed`): those notes are met.
    None: no note is taken off."""
    if upto is None:
        return
    with transaction(conn):
        conn.execute(_SWEEP)
        conn.execute("DELETE FROM temp.sweep_needed WHERE n <= ? AND " + _DUE,
                     (upto, _stamped(now)))


# Which notes a sweep that begins at a time meets: one condition for the pass that
# asks for a sweep and for the sweep that takes the notes off.
_DUE = "due_at <= ?"


def _stamped(moment: str) -> str:
    """A time in the database's format, that sorts as text against `due_at`."""
    return db.stamp(datetime.fromisoformat(moment))


def unchanged(
    conn: sqlite3.Connection, source: Source, page: dict, version: str, limit: int
) -> bool:
    """Whether the collection already holds this live page at `version` and its
    `last_edited_time`: a repeat of what was read, nothing to complete.
    A page with a field left cut by a failure is not: it is completed again. One
    cut only by the request limit is, unless `limit` is above the one it was cut
    at: another try would meet the same limit. Nor is one whose icon or parent
    the row does not hold as listed (`_shown_json`): not read yet, or changed
    with no edit to the page; a key the listing lacks could not fill it. Nor one whose
    properties or cut fields cannot be read: the pages outside databases have no other
    pass that would write them anew."""
    row = conn.execute(
        "SELECT incomplete_json, props_json, icon_json, parent_json FROM pages "
        "WHERE id = ? AND data_source_id = ? "
        "AND version = ? AND last_edited_time = ? AND gone_at IS NULL",
        (page["id"], source.data_source_id, version, page["last_edited_time"]),
    ).fetchone()
    if row is None:
        return False
    shown = (row["icon_json"], row["parent_json"])
    if any(listed is not None and listed != kept
           for listed, kept in zip(_shown_json(page), shown, strict=True)):
        return False
    held = object_of(row["props_json"])
    cut = object_of(row["incomplete_json"]) if row["incomplete_json"] else {}
    if held is None or cut is None or _held_as_listed(page, held, cut):
        return False
    return all(isinstance(c, dict) and c.get("limit", 0) >= limit for c in cut.values())


def _shown_json(page: dict) -> tuple[str | None, str | None]:
    """The page's icon and parent as `icon_json` and `parent_json` keep them
    (`page_icon`, `page_parent`); None for a key the API answer lacks."""
    icon = canonical_json(page_icon(page["icon"])) if "icon" in page else None
    parent = canonical_json(page_parent(page["parent"])) if "parent" in page else None
    return icon, parent


def _held_as_listed(page: dict, held: dict, cut: dict) -> bool:
    """Whether the row holds (`held`) a field the listing gives cut (`capped`) as that
    slice, though it does not say it is cut: a page outside databases was once written so,
    not completed."""
    # pages reads this module: imported here, not at the top.
    from trove.sync.pages import props_as_read

    listed = props_as_read(page)
    return any(held.get(pid) == prop for pid, prop in listed.items()
               if capped(prop) and pid not in cut)


def read_times(
    conn: sqlite3.Connection, source: Source, ids: Collection[str]
) -> dict[str, str | None]:
    """The `fetched_at` of each live row of the collection among `ids`, by page
    (`mark_gone`)."""
    # The + keeps SQLite off the index of the collection, which it takes otherwise and
    # reads every row of: the rows are found by id.
    return {row["id"]: row["fetched_at"] for row in conn.execute(
        "SELECT id, fetched_at FROM pages WHERE id IN (SELECT value FROM json_each(?)) "
        "AND +data_source_id = ? AND gone_at IS NULL",
        (json.dumps(list(ids)), source.data_source_id))}


def _as_held(
    conn: sqlite3.Connection, page_id: str, held: Mapping[str, str | None] | None
) -> bool:
    """Whether the row of the page is the one `held` tells of: the `fetched_at` of each
    row before Notion was asked about it (`read_times`). Another one now, or a row `held`
    lacks, was written while the check ran, before the answer or after it: what the check
    found is not of that row, and the next check asks again. No clock is asked, so one set
    back meanwhile does not matter. True with no `held`. Asked inside the transaction that
    writes."""
    if held is None:
        return True
    row = conn.execute("SELECT fetched_at FROM pages WHERE id = ?", (page_id,)).fetchone()
    return row is not None and page_id in held and row["fetched_at"] == held[page_id]


def mark_gone(
    conn: sqlite3.Connection,
    source: Source,
    ids: Collection[str],
    at: str,
    *,
    fetched_at: str | None = None,
    held: Mapping[str, str | None] | None = None,
) -> int:
    """Set `gone_at` on the collection's live pages among `ids`, their bodies
    dropped; how many were set.

    With `fetched_at` — when the answer that showed the page gone came — the row
    takes that time too, by the rule of `read_later`: an older
    answer, of a pass that read the page live before, cannot bring it back; a
    row made from a later answer stays as it is.

    With `held` in place of that rule, a row written while Notion was asked about it
    stays as it is (`_as_held`).

    A row of a collection set gone has the next pass of the pages outside databases
    sweep (`note_sweep`): the pages under it may have gone with it. The note counts from
    `fetched_at`, when given: a long pass began well before the answer. A page outside
    databases set gone does not, for the sweep itself sets those: a write of Trove's that
    trashes one asks for the sweep on its own (`write_journal.sweep_after`)."""
    with transaction(conn):
        gone = []
        for page_id in ids:
            row = conn.execute(
                "SELECT fetched_at FROM pages "
                "WHERE id = ? AND data_source_id = ? AND gone_at IS NULL",
                (page_id, source.data_source_id),
            ).fetchone()
            if row is None:
                continue
            if not _as_held(conn, page_id, held):
                continue
            if held is None and fetched_at is not None and read_later(
                    row["fetched_at"], fetched_at):
                continue
            conn.execute(
                "UPDATE pages SET gone_at = ?, fetched_at = COALESCE(?, fetched_at) "
                "WHERE id = ?", (at, fetched_at, page_id))
            gone.append(page_id)
        body_queue.forget(conn, gone)
        count = len(gone)
        if count:
            _touch_state(conn, source.data_source_id)
            if source.data_source_id != db.PAGES:
                # Rows went: the pages under one in the trash go with it. Those under
                # pages are met in the pass that marks the pages above.
                note_sweep(conn, fetched_at or at)
    return count


def start_of(props: dict, field_id: str, tz: tzinfo) -> datetime | None:
    """When a page's date `field_id` starts; None if it is empty or cannot be read.

    A bare date is local midnight of that date in `tz`; a date-time with an
    offset is taken as it is, one without an offset as local time in `tz`.
    """
    prop = props.get(field_id)
    value = prop.get("date") if isinstance(prop, dict) else None
    text = value.get("start") if isinstance(value, dict) else None
    if not isinstance(text, str):
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=tz)


def prune_window(
    conn: sqlite3.Connection, source: Source, field_id: str, start: datetime, tz: tzinfo,
    at: str,
) -> int:
    """Delete the collection's rows whose `field_id` starts before `start`, in the pass
    begun at `at`; how many went.

    Leaving the window is not a deletion: the rows go without `gone_at`.
    A row whose date is empty or unreadable has no age and stays. The
    window's start is recorded in `sync_state.window_start` either way.
    """
    with transaction(conn):
        old = []
        for page_id, props_json in conn.execute(
            "SELECT id, props_json FROM pages WHERE data_source_id = ?",
            (source.data_source_id,),
        ).fetchall():
            moment = start_of(object_of(props_json) or {}, field_id, tz)
            if moment is not None and moment < start:
                old.append(page_id)
        conn.execute(
            "UPDATE sync_state SET window_start = ? WHERE collection = ?",
            (db.stamp(start), source.name),
        )
        return _delete(conn, source, old, at)


def clear_window(conn: sqlite3.Connection, collection: str) -> None:
    """The collection was read whole: no window bounds what the database holds."""
    conn.execute("UPDATE sync_state SET window_start = NULL WHERE collection = ?", (collection,))


def prune_ids(
    conn: sqlite3.Connection, source: Source, ids: Collection[str], at: str,
    *, held: Mapping[str, str | None] | None = None,
) -> int:
    """Delete the collection's rows among `ids` that left its window, in the pass begun
    at `at`; how many went.

    For a page Notion still serves, read by id, whose date is now before the
    window: like `prune_window`, no `gone_at`. With `held`, a row written while Notion
    was asked about it stays (`_as_held`): its date may be in the window again.
    """
    with transaction(conn):
        return _delete(conn, source, [i for i in ids if _as_held(conn, i, held)], at)


def _delete(conn: sqlite3.Connection, source: Source, ids: Collection[str], at: str) -> int:
    """Delete the collection's rows among `ids`, their bodies with them; inside
    a transaction. The bodies go first: their index rows are found by the
    pages' own.

    With a live page under a row of a wiki database among them, the next pass of the
    pages outside databases sweeps (`note_sweep`, from `at`): it is one of them now, and
    no edit of it tells that. Not for the rows of those pages themselves: one cut there
    was moved into a database, before its window."""
    rows = [row for page_id in dict.fromkeys(ids) if (row := conn.execute(
        "SELECT id, gone_at, parent_json FROM pages WHERE id = ? AND data_source_id = ?",
        (page_id, source.data_source_id),
    ).fetchone()) is not None]
    if source.data_source_id != db.PAGES and any(
            row["gone_at"] is None
            and (object_of(row["parent_json"]) or {}).get("type") in ELSEWHERE for row in rows):
        note_sweep(conn, at)
    deleted = [row["id"] for row in rows]
    body_queue.forget(conn, deleted)
    for page_id in deleted:
        conn.execute("DELETE FROM pages WHERE id = ?", (page_id,))
    count = len(deleted)
    if count:
        _touch_state(conn, source.data_source_id)
    return count


def stamp_taken(conn: sqlite3.Connection, collection: str, stamp: str) -> bool:
    """Whether a pass of `collection` stamped `stamp` would be taken for one before
    it: the stamp is its `success_at` now, or that of a run in the journal."""
    row = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM sync_state WHERE collection = ? AND success_at = ?)"
        " OR EXISTS (SELECT 1 FROM sync_runs WHERE collection = ? AND started_at = ?)",
        (collection, stamp, collection, stamp),
    ).fetchone()
    return bool(row[0])


def record_process_start(conn: sqlite3.Connection, at: str) -> None:
    """The process started at `at`: it is no longer stopped. Whether the one before
    it stopped on being asked to is kept (`previous_stopped_at`)."""
    row = conn.execute(
        "SELECT value FROM sync_meta WHERE key = 'process_stopped_at'").fetchone()
    db.set_meta(conn, "previous_stopped_at", row[0] if row else "", at)
    db.set_meta(conn, "process_started_at", at, at)
    db.set_meta(conn, "process_stopped_at", "", at)


def record_process_stop(conn: sqlite3.Connection, at: str) -> None:
    """The process stopped at `at` on being asked to, not by a failure."""
    db.set_meta(conn, "process_stopped_at", at, at)


def begin_attempt(conn: sqlite3.Connection, collection: str, kind: str, at: str) -> None:
    """An attempt begins at `at`. `attempt_error` stays that of the last attempt that
    ended, until this one ends (`record_attempt`): while Notion is out of reach, a
    reader between two failures is told of the first. A process killed in the attempt
    leaves it as it is, and the marks of success with it."""
    conn.execute(
        "UPDATE sync_state SET attempt_at = ?, attempt_kind = ? WHERE collection = ?",
        (at, kind, collection),
    )


def record_attempt(
    conn: sqlite3.Connection, collection: str, kind: str, at: str, error: str | None
) -> None:
    """The attempt begun at `at` ended: with `error`, or well (None). A stop
    (`STOPPED`) is no failure of it, and is recorded only where there is no error to
    keep, as in `record_full`: started again, the sync still says what failed."""
    conn.execute(
        "UPDATE sync_state SET attempt_at = ?, attempt_kind = ?, attempt_error = "
        + ("COALESCE(attempt_error, ?) " if error == STOPPED else "? ")
        + "WHERE collection = ?",
        (at, kind, error, collection),
    )


def record_source_http(conn: sqlite3.Connection, collection: str, status: int | None) -> None:
    """What the data source itself answered: 404 when it is removed or unshared
    (gone), 403 when Notion refuses it for now, None once a GET or query of it
    succeeds. The same again writes nothing: a question may ask for a GET of it."""
    conn.execute(
        "UPDATE sync_state SET attempt_http = ? WHERE collection = ? AND attempt_http IS NOT ?",
        (status, collection, status),
    )


# How many times Trove itself took each data source out of the trash (`brought_back`): what
# a pass was told of it before the last of them is no word of it now (`confirm_gone`). A
# count, not a time: the clock may go back. `back` is 0 once Trove put it in the trash
# again (`trashed_again`). A table of the writer's connection alone (TEMP), as
# `sweep_needed`: the passes and the writes share it, and a pass outlives no process.
_RETURNS = ("CREATE TEMP TABLE IF NOT EXISTS returns("
            "data_source_id TEXT PRIMARY KEY, times INTEGER NOT NULL, "
            "back INTEGER NOT NULL DEFAULT 1)")


def returns(conn: sqlite3.Connection) -> dict[str, int]:
    """data source id -> how many times Trove brought it back, in this process."""
    conn.execute(_RETURNS)
    return {row[0]: row[1] for row in conn.execute(
        "SELECT data_source_id, times FROM temp.returns")}


def confirm_gone(conn: sqlite3.Connection, source: Source, at: str,
                 before: Mapping[str, int]) -> None:
    """Record that the data source was confirmed gone at `at` (`db.GONE_AT`); one
    recorded already keeps the time it has. Not one Trove brought back since `before`
    (`returns`), taken ahead of all that proves it gone."""
    ds_id = source.data_source_id
    with transaction(conn):
        if returns(conn).get(ds_id) != before.get(ds_id):
            return
        held = _confirmed(conn)
        if ds_id not in held:
            db.set_meta(conn, db.GONE_KEY, json.dumps({**held, ds_id: at}), at)


def forget_gone(conn: sqlite3.Connection, ds_id: str) -> None:
    """Take back that the data source `ds_id` was confirmed gone, if it was.

    What is recorded is read before the lock, which every pass that is answered would
    take for nothing. Two threads write it, that of the passes and that of the writes
    (a database brought back): the read decides only whether to take the lock, under
    which it is read anew and written, so neither loses what the other recorded."""
    if ds_id not in _confirmed(conn):
        return
    with transaction(conn):
        _forget(conn, {ds_id})


def brought_back(conn: sqlite3.Connection, ds_id: str) -> None:
    """Trove took the data source `ds_id` out of the trash: it is not confirmed gone, nor
    is it by the pass under way, if any (`confirm_gone`), and what the last pass said of
    the trash is over (`BROUGHT_BACK`)."""
    with transaction(conn):
        conn.execute(_RETURNS)
        conn.execute("INSERT INTO temp.returns(data_source_id, times) VALUES (?, 1) "
                     "ON CONFLICT(data_source_id) DO UPDATE SET times = times + 1, back = 1",
                     (ds_id,))
        _forget(conn, {ds_id})
        _say_instead(conn, ds_id, IN_TRASH, BROUGHT_BACK)


def trashed_again(conn: sqlite3.Connection, ds_id: str) -> None:
    """Trove put the data source `ds_id` in the trash: where it had brought it back and no
    pass has ended since, it is said to be in the trash as before."""
    with transaction(conn):
        conn.execute(_RETURNS)
        conn.execute("UPDATE temp.returns SET back = 0 WHERE data_source_id = ?", (ds_id,))
        _say_instead(conn, ds_id, BROUGHT_BACK, IN_TRASH)


def told_of_the_trash(conn: sqlite3.Connection, ds_id: str, before: Mapping[str, int]) -> None:
    """A pass ended on the answer that the data source `ds_id` is in the trash. Where Trove
    brought it back since `before` (`returns`), the answer may be older than that, and
    what the pass recorded says so (`BROUGHT_BACK`); the next one asks anew."""
    if returns(conn).get(ds_id) == before.get(ds_id):
        return
    with transaction(conn):
        if conn.execute("SELECT back FROM temp.returns WHERE data_source_id = ?",
                        (ds_id,)).fetchone()[0]:
            _say_instead(conn, ds_id, IN_TRASH, BROUGHT_BACK)


def _say_instead(conn: sqlite3.Connection, ds_id: str, old: str, new: str) -> None:
    """Put `new` for `old` as the error of the last attempt, inside the caller's
    transaction. Not as that of the last full pass, which did fail for it."""
    conn.execute(
        "UPDATE sync_state SET attempt_error = ? WHERE attempt_error = ? AND collection = "
        "(SELECT collection FROM data_sources WHERE id = ?)", (new, old, ds_id))


def forget_outlived(conn: sqlite3.Connection) -> None:
    """Take back that a data source was confirmed gone where a pass has read it since;
    inside the caller's transaction, at the start of the process. A pass of this version
    takes it back itself (`forget_gone`); one of a version older than the record does not,
    and the next 404 would be taken for one of a data source confirmed gone long ago."""
    held = _confirmed(conn)
    _forget(conn, {ds_id for ds_id, read_at in conn.execute(
        "SELECT d.id, max(COALESCE(s.success_at, ''), COALESCE(s.full_success_at, '')) "
        "FROM data_sources d JOIN sync_state s ON s.collection = d.collection")
        if ds_id in held and read_at > held[ds_id]})


def _forget(conn: sqlite3.Connection, ds_ids: Collection[str]) -> None:
    """Take `ds_ids` out of the data sources recorded as confirmed gone, inside the
    caller's transaction."""
    held = _confirmed(conn)
    kept = {ds_id: at for ds_id, at in held.items() if ds_id not in ds_ids}
    if kept != held:
        db.set_meta(conn, db.GONE_KEY, json.dumps(kept), db.utc_now())


def _confirmed(conn: sqlite3.Connection) -> dict[str, str]:
    """data source id -> when it was confirmed gone, as recorded; none where the record
    cannot be read: each is confirmed anew by its next full pass."""
    row = conn.execute("SELECT value FROM sync_meta WHERE key = ?", (db.GONE_KEY,)).fetchone()
    held = (object_of(row[0]) or {}) if row is not None else {}
    return {ds_id: at for ds_id, at in held.items() if isinstance(at, str)}


def record_full(conn: sqlite3.Connection, collection: str, at: str, error: str | None) -> None:
    """A full pass ended: success moves `full_success_at`, an error only sets
    `full_error` and `full_error_at` (when the failed pass began). A stop
    (`STOPPED`) is no failure of the pass: it is recorded only where there is no
    error to keep, and leaves `full_error_at` as it was, so a collection behind
    its schema still asks for a full pass (`db.PUSHES_FULL`)."""
    if error is None:
        conn.execute(
            "UPDATE sync_state SET full_success_at = ?, full_error = NULL WHERE collection = ?",
            (at, collection),
        )
    elif error == STOPPED:
        conn.execute(
            "UPDATE sync_state SET full_error = COALESCE(full_error, ?) WHERE collection = ?",
            (error, collection),
        )
    else:
        conn.execute(
            "UPDATE sync_state SET full_error = ?, full_error_at = ? WHERE collection = ?",
            (error, at, collection),
        )


def record_success(conn: sqlite3.Connection, collection: str, at: str) -> None:
    """An incremental pass read the whole collection: `success_at` moves to its start."""
    conn.execute("UPDATE sync_state SET success_at = ? WHERE collection = ?", (at, collection))


def record_idle(conn: sqlite3.Connection, collection: str, at: str, c: RunCounters) -> None:
    """The incremental pass begun at `at` ended well and wrote no row: its marks, and its
    counters in the hour's row; inside the caller's transaction."""
    record_attempt(conn, collection, "incremental", at, None)
    record_success(conn, collection, at)
    add_to_hour(conn, "incremental_idle", collection, hour_of(at), c)


_COUNTERS = [f.name for f in fields(RunCounters)]
# Summed into the hour's idle row; seen_lag_max_s is a maximum, not a sum.
_SUMMED = [name for name in _COUNTERS if name != "seen_lag_max_s"]


def hour_of(moment: str) -> str:
    """The start of the UTC hour `moment` falls in, in the database's time format."""
    utc = datetime.fromisoformat(moment).astimezone(UTC)
    return db.stamp(utc.replace(minute=0, second=0, microsecond=0))


def add_to_hour(conn: sqlite3.Connection, kind: str, collection: str, hour: str,
                c: RunCounters) -> None:
    """Add counters to the collection's row of `kind` of `hour`; the row is made
    by the first of the hour. A pass that changed nothing goes to
    `incremental_idle`, the requests spent on bodies to `bodies`."""
    row = conn.execute(
        "SELECT id FROM sync_runs WHERE kind = ? AND collection = ? AND started_at = ?",
        (kind, collection, hour),
    ).fetchone()
    if row is None:
        write_run(conn, kind, collection, hour, db.utc_now(), True, None, c)
        return
    added = ", ".join(f"{name} = {name} + ?" for name in _SUMMED)
    conn.execute(
        f"UPDATE sync_runs SET {added}, finished_at = ? WHERE id = ?",
        (*(getattr(c, name) for name in _SUMMED), db.utc_now(), row["id"]),
    )


def write_run(
    conn: sqlite3.Connection,
    kind: str,
    collection: str | None,
    started_at: str,
    finished_at: str,
    ok: bool,
    error: str | None,
    c: RunCounters,
) -> None:
    columns = ["kind", "collection", "started_at", "finished_at", "ok", "error", *_COUNTERS]
    conn.execute(
        f"INSERT INTO sync_runs({', '.join(columns)}) "
        f"VALUES ({', '.join('?' * len(columns))})",
        (kind, collection, started_at, finished_at, int(ok), error,
         *(getattr(c, name) for name in _COUNTERS)),
    )


def prune_runs(conn: sqlite3.Connection, older_than: str) -> int:
    """Delete journal rows started before `older_than`; how many went. The last full pass
    of each collection that passed stays, however old: it tells how many pages that pass
    could not confirm as deleted (`Answer.degraded`). So does the last search for databases
    that ended: a failed one is told of until another goes through
    (`Answer.search_failure`)."""
    return conn.execute(
        "DELETE FROM sync_runs WHERE started_at < ? AND NOT (kind = 'full' AND EXISTS ("
        "SELECT 1 FROM sync_state s WHERE s.collection = sync_runs.collection "
        "AND s.full_success_at = sync_runs.started_at)) AND id IS NOT ("
        f"SELECT id FROM sync_runs WHERE {db.SEARCH_ENDED} ORDER BY id DESC LIMIT 1)",
        (older_than, STOPPED)).rowcount
