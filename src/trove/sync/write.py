"""The sync's writes: one page per transaction, `gone_at`, the state and the journal.

Every change to a collection's data moves its `data_rev` and recounts
`pages_live` in the same transaction, so a reader that takes both in one
read transaction never sees half a write. Moving only `synced_at` changes no data
and leaves `data_rev` alone.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Collection
from dataclasses import astuple, dataclass, fields
from datetime import datetime, timezone, tzinfo
from typing import Any

from trove import db
from trove.notion import STOPPED
from trove.settings import Source
from trove.sync import body_queue

log = logging.getLogger("trove.sync.write")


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


@dataclass(frozen=True)
class Upsert:
    changed: bool
    revived: bool


# One write transaction of the sync: the database's own (`db.transaction`).
transaction = db.transaction


def _dumps(value: Any) -> str:
    # Canonical, so an unchanged page serialises to the same text every time.
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def ensure_source(conn: sqlite3.Connection, source: Source, title: str | None) -> None:
    """The `data_sources` row and the `sync_state` row of a collection.

    A title of None keeps the one already stored. A data source stored under
    another name is renamed, its `sync_state` row with it: its marks stay. The
    name must be free (`free_name`)."""
    with transaction(conn):
        row = conn.execute(
            "SELECT collection FROM data_sources WHERE id = ?", (source.data_source_id,)
        ).fetchone()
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
    `data_rev`; the same properties again write nothing. A change of the
    rest (title, description) is kept as the schema but moves none of those.
    """
    with transaction(conn):
        row = conn.execute(
            "SELECT schema_json, schema_prev_json FROM data_sources WHERE id = ?",
            (source.data_source_id,),
        ).fetchone()
        old = row["schema_json"] if row is not None else None
        if old is not None and json.loads(old).get("properties") == schema.get("properties"):
            if json.loads(old) != schema:
                conn.execute(
                    "UPDATE data_sources SET schema_json = ? WHERE id = ?",
                    (_dumps(schema), source.data_source_id),
                )
            return False
        prev = _former_names(
            row["schema_prev_json"] if row is not None else None,
            json.loads(old).get("properties") if old is not None else None,
            schema.get("properties"),
        )
        conn.execute(
            "UPDATE data_sources SET schema_prev_json = ?, schema_json = ?, schema_at = ? "
            "WHERE id = ?",
            (prev, _dumps(schema), at, source.data_source_id),
        )
        _touch_state(conn, source.data_source_id)
    return True


def _former_names(prev_json: str | None, old: Any, new: Any) -> str | None:
    """The journal of former names after a change of properties from `old` to `new`.

    `{"properties": {former name: {id, name, type}}}`, in the order the names were
    given up: a select gains options whenever a page is written with a new value,
    so a hint kept only from the schema before the last change would not live long.
    A property whose id is gone or whose name changed adds its old name
    at the end; a name the new schema has leaves the journal. An unreadable journal
    starts anew. None when nothing is left.
    """
    try:
        loaded = json.loads(prev_json) if prev_json else None
    except json.JSONDecodeError:
        loaded = None
    table = loaded.get("properties") if isinstance(loaded, dict) else None
    # A whole schema kept before the journal reads the same way: every entry has
    # id, name and type, the rest (a select's options) is dropped; names still in
    # use leave it below. An entry without a string id or type is dropped too: the
    # MCP side would not read the journal at all with it.
    journal = {
        name: {"id": entry.get("id"), "name": entry.get("name", name), "type": entry.get("type")}
        for name, entry in (table.items() if isinstance(table, dict) else ())
        if isinstance(entry, dict)
        and isinstance(entry.get("id"), str) and isinstance(entry.get("type"), str)
    }
    old = old if isinstance(old, dict) else {}
    new = new if isinstance(new, dict) else {}
    names_now = {
        prop.get("id"): prop.get("name", name)
        for name, prop in new.items() if isinstance(prop, dict)
    }
    for name, prop in old.items():
        if not isinstance(prop, dict):
            continue
        former = prop.get("name", name)
        if names_now.get(prop.get("id")) != former:
            journal.pop(former, None)
            journal[former] = {"id": prop.get("id"), "name": former, "type": prop.get("type")}
    for name, prop in new.items():
        journal.pop(prop.get("name", name) if isinstance(prop, dict) else name, None)
    if not journal:
        return None
    # Not _dumps: the order of the entries is the order of the changes.
    return json.dumps({"properties": journal}, ensure_ascii=False, separators=(",", ":"))


def stored_schema(conn: sqlite3.Connection, source: Source) -> dict:
    """The collection's schema as last stored; empty if none was read yet."""
    row = conn.execute(
        "SELECT schema_json FROM data_sources WHERE id = ?", (source.data_source_id,)
    ).fetchone()
    return json.loads(row["schema_json"]) if row is not None and row["schema_json"] else {}


def _touch_state(conn: sqlite3.Connection, data_source_id: str) -> None:
    """data_rev + 1 and a fresh pages_live for the collection; inside a transaction."""
    conn.execute(
        "UPDATE sync_state SET data_rev = data_rev + 1, pages_live = ("
        "  SELECT count(*) FROM pages WHERE data_source_id = :ds AND gone_at IS NULL"
        ") WHERE collection = (SELECT collection FROM data_sources WHERE id = :ds)",
        {"ds": data_source_id},
    )


def upsert_page(
    conn: sqlite3.Connection,
    source: Source,
    page: dict,
    props: dict,
    version: str,
    incomplete: dict | None,
    now: str,
    *,
    fetched_at: str | None = None,
    keep_body: bool = False,
) -> Upsert:
    """Write one page in its own transaction and clear its `gone_at`; with
    `keep_body` (`Settings.keeps_bodies`), a page new, back, or at a new
    `last_edited_time` has its body queued in the same transaction.

    `props` is keyed by property id, already through `strip_volatile`.
    `fetched_at` is when the API answer the page comes from came, `now` if not
    given. A row already made from a later answer stays as it is: a pass that
    listed the page before a write through the daemon must not put the old
    values back. An equal time writes: the same answer again. A page whose
    `last_edited_time` is no time with a zone is not written (`edit_time`).
    """
    if not edit_time(page.get("last_edited_time")):
        # Every reader of the row takes the time for one (the order of the
        # bodies, an edit in the minute of a read): a page that says none is
        # not stored.
        log.warning("page %s not stored: its last_edited_time %r is no time with a zone",
                    page.get("id"), page.get("last_edited_time"))
        return Upsert(changed=False, revived=False)
    fetched_at = fetched_at if fetched_at is not None else now
    props_json = _dumps(props)
    incomplete_json = _dumps(incomplete) if incomplete is not None else None
    with transaction(conn):
        old = conn.execute(
            "SELECT data_source_id, props_json, version, last_edited_time, gone_at, "
            "incomplete_json, fetched_at FROM pages WHERE id = ?",
            (page["id"],),
        ).fetchone()
        if old is not None and old["fetched_at"] is not None and fetched_at < old["fetched_at"]:
            return Upsert(changed=False, revived=False)
        new = (
            source.data_source_id,
            props_json,
            version,
            page["last_edited_time"],
            None,
            incomplete_json,
        )
        changed = old is None or tuple(old)[:6] != new
        revived = old is not None and old["gone_at"] is not None
        conn.execute(
            "INSERT INTO pages(id, data_source_id, props_json, version, last_edited_time, "
            "created_time, synced_at, gone_at, incomplete_json, fetched_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET data_source_id=excluded.data_source_id, "
            "props_json=excluded.props_json, version=excluded.version, "
            "last_edited_time=excluded.last_edited_time, created_time=excluded.created_time, "
            "synced_at=excluded.synced_at, gone_at=NULL, incomplete_json=excluded.incomplete_json, "
            "fetched_at=excluded.fetched_at",
            (
                page["id"],
                source.data_source_id,
                props_json,
                version,
                page["last_edited_time"],
                page["created_time"],
                now,
                incomplete_json,
                fetched_at,
            ),
        )
        if keep_body and (old is None or old["gone_at"] is not None
                              or old["last_edited_time"] != page["last_edited_time"]):
            body_queue.edited(conn, page["id"], now)
        if changed:
            _touch_state(conn, source.data_source_id)
            if old is not None and old["data_source_id"] != source.data_source_id:
                # The page moved here: the collection it left changed as well.
                _touch_state(conn, old["data_source_id"])
    return Upsert(changed=changed, revived=revived)


def edit_time(value: Any) -> bool:
    """Whether `value` is a time with a zone, as Notion gives `last_edited_time`."""
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def unchanged(
    conn: sqlite3.Connection, source: Source, page: dict, version: str, limit: int
) -> bool:
    """Whether the collection already holds this live page at `version` and its
    `last_edited_time`: a repeat of what was read, nothing to complete.
    A page with a field left cut by a failure is not: it is completed again. One
    cut only by the request limit is, unless `limit` is above the one it was cut
    at: another try would meet the same limit."""
    row = conn.execute(
        "SELECT incomplete_json FROM pages WHERE id = ? AND data_source_id = ? "
        "AND version = ? AND last_edited_time = ? AND gone_at IS NULL",
        (page["id"], source.data_source_id, version, page["last_edited_time"]),
    ).fetchone()
    if row is None:
        return False
    if row["incomplete_json"] is None:
        return True
    cut = json.loads(row["incomplete_json"])
    return all(isinstance(c, dict) and c.get("limit", 0) >= limit for c in cut.values())


def touch_page(conn: sqlite3.Connection, page_id: str, now: str) -> None:
    """Move only the page's `synced_at`: no data changed, `data_rev` stays."""
    with transaction(conn):
        conn.execute("UPDATE pages SET synced_at = ? WHERE id = ?", (now, page_id))


def mark_gone(
    conn: sqlite3.Connection,
    source: Source,
    ids: Collection[str],
    at: str,
    *,
    fetched_at: str | None = None,
) -> int:
    """Set `gone_at` on the collection's live pages among `ids`, their bodies
    dropped; how many were set.

    With `fetched_at` — when the answer that showed the page gone came — the row
    takes that time too, by the rule of `upsert_page`: an older
    answer, of a pass that read the page live before, cannot bring it back; a
    row made from a later answer stays as it is."""
    with transaction(conn):
        gone = []
        for page_id in ids:
            if fetched_at is None:
                set_ = conn.execute(
                    "UPDATE pages SET gone_at = ? "
                    "WHERE id = ? AND data_source_id = ? AND gone_at IS NULL",
                    (at, page_id, source.data_source_id),
                ).rowcount
            else:
                set_ = conn.execute(
                    "UPDATE pages SET gone_at = ?, fetched_at = ? "
                    "WHERE id = ? AND data_source_id = ? AND gone_at IS NULL "
                    "AND (fetched_at IS NULL OR fetched_at <= ?)",
                    (at, fetched_at, page_id, source.data_source_id, fetched_at),
                ).rowcount
            if set_:
                gone.append(page_id)
        body_queue.forget(conn, gone)
        count = len(gone)
        if count:
            _touch_state(conn, source.data_source_id)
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


def _stamp(moment: datetime) -> str:
    """A moment in the database's time format: UTC, milliseconds, `Z`."""
    utc = moment.astimezone(timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def prune_window(
    conn: sqlite3.Connection, source: Source, field_id: str, start: datetime, tz: tzinfo
) -> int:
    """Delete the collection's rows whose `field_id` starts before `start`; how many went.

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
            moment = start_of(json.loads(props_json), field_id, tz)
            if moment is not None and moment < start:
                old.append(page_id)
        conn.execute(
            "UPDATE sync_state SET window_start = ? WHERE collection = ?",
            (_stamp(start), source.name),
        )
        return _delete(conn, source, old)


def prune_ids(conn: sqlite3.Connection, source: Source, ids: Collection[str]) -> int:
    """Delete the collection's rows among `ids` that left its window; how many went.

    For a page Notion still serves, read by id, whose date is now before the
    window: like `prune_window`, no `gone_at`.
    """
    with transaction(conn):
        return _delete(conn, source, ids)


def _delete(conn: sqlite3.Connection, source: Source, ids: Collection[str]) -> int:
    """Delete the collection's rows among `ids`, their bodies with them; inside
    a transaction."""
    deleted = [page_id for page_id in ids if conn.execute(
        "DELETE FROM pages WHERE id = ? AND data_source_id = ?",
        (page_id, source.data_source_id),
    ).rowcount]
    body_queue.forget(conn, deleted)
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
    """The process started at `at`: it is no longer stopped."""
    db.set_meta(conn, "process_started_at", at, at)
    db.set_meta(conn, "process_stopped_at", "", at)


def record_process_stop(conn: sqlite3.Connection, at: str) -> None:
    """The process stopped at `at` on being asked to, not by a failure."""
    db.set_meta(conn, "process_stopped_at", at, at)


def record_attempt(
    conn: sqlite3.Connection, collection: str, kind: str, at: str, error: str | None
) -> None:
    conn.execute(
        "UPDATE sync_state SET attempt_at = ?, attempt_kind = ?, attempt_error = ? "
        "WHERE collection = ?",
        (at, kind, error, collection),
    )


def record_source_http(conn: sqlite3.Connection, collection: str, status: int | None) -> None:
    """What the data source itself answered: 403 / 404 when it is removed or
    unshared, None once a GET or query of it succeeds."""
    conn.execute(
        "UPDATE sync_state SET attempt_http = ? WHERE collection = ?", (status, collection)
    )


def record_full(conn: sqlite3.Connection, collection: str, at: str, error: str | None) -> None:
    """A full pass ended: success moves `full_success_at`, an error only sets
    `full_error`. A stop (`STOPPED`) is no failure of the pass: it is recorded
    only where there is no error to keep."""
    if error is None:
        conn.execute(
            "UPDATE sync_state SET full_success_at = ?, full_error = NULL WHERE collection = ?",
            (at, collection),
        )
    else:
        conn.execute(
            "UPDATE sync_state SET full_error = "
            "CASE WHEN ? THEN COALESCE(full_error, ?) ELSE ? END WHERE collection = ?",
            (error == STOPPED, error, error, collection),
        )


def record_success(conn: sqlite3.Connection, collection: str, at: str) -> None:
    """An incremental pass read the whole collection: `success_at` moves to its start."""
    conn.execute("UPDATE sync_state SET success_at = ? WHERE collection = ?", (at, collection))


_COUNTERS = [f.name for f in fields(RunCounters)]
# Summed into the hour's idle row; seen_lag_max_s is a maximum, not a sum.
_SUMMED = [name for name in _COUNTERS if name != "seen_lag_max_s"]


def hour_of(moment: str) -> str:
    """The start of the UTC hour `moment` falls in, in the database's time format."""
    utc = datetime.fromisoformat(moment).astimezone(timezone.utc)
    return _stamp(utc.replace(minute=0, second=0, microsecond=0))


def add_idle(conn: sqlite3.Connection, collection: str, hour: str, c: RunCounters) -> None:
    """Add a pass that changed nothing to the collection's `incremental_idle` row of
    `hour`; the row is made by the first such pass of the hour."""
    row = conn.execute(
        "SELECT id FROM sync_runs WHERE kind = 'incremental_idle' AND collection = ? "
        "AND started_at = ?",
        (collection, hour),
    ).fetchone()
    if row is None:
        write_run(conn, "incremental_idle", collection, hour, db.utc_now(), True, None, c)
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
        (kind, collection, started_at, finished_at, int(ok), error, *astuple(c)),
    )


def prune_runs(conn: sqlite3.Connection, older_than: str) -> int:
    """Delete journal rows started before `older_than`; how many went."""
    return conn.execute("DELETE FROM sync_runs WHERE started_at < ?", (older_than,)).rowcount
