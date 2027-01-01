"""Completing the fields a page response cuts at 25.

A relation, a people list and the page/user mentions of a title or a rich text
come in a page response as at most 25 elements. Where `capped()` says the value
may be such a slice, the whole list is read through the property item endpoint,
cursor by cursor. A field that cannot be read whole keeps its slice and is named
in the second value, so the reader knows it is cut.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, tzinfo
from typing import Any

from trove.db import rows_read
from trove.flatten import capped, strip_volatile
from trove.notion import (
    NotionClient,
    NotionHTTPError,
    NotionIncomplete,
    NotionUnavailable,
    RateLimited,
    next_cursor,
)
from trove.settings import Settings, Source, bare
from trove.sources import is_pages, known
from trove.sync.pages import (
    EditTimeRefused,
    before_window,
    edited_at,
    flagged_gone,
    props_as_read,
    refused,
    under_held,
)
from trove.sync.write import (
    ELSEWHERE,
    Row,
    RunCounters,
    prune_ids,
    stored_schema,
    upsert_pages,
)
from trove.version import object_of, page_version

log = logging.getLogger("trove.sync")

_FAILURES = (NotionHTTPError, NotionUnavailable, RateLimited, NotionIncomplete)
Failure = NotionHTTPError | NotionUnavailable | RateLimited | NotionIncomplete


class _OverLimit(Exception):
    pass


def complete(
    client: NotionClient, page: dict, limit: int, failed: dict[str, Failure] | None = None
) -> tuple[dict[str, Any], dict[str, dict[str, int]] | None]:
    """A copy of the page's properties, keyed by property id, with every cut field whole.

    `limit` is the most property item requests one field may take. A field whose
    reading fails, after the client's own retries, or runs past `limit` keeps
    its slice and goes into the second value as `{"<pid>": {"known": n}}`, n
    being the elements kept; one field failing does not stop the others. A field
    cut by `limit` alone also says `"limit": limit`: another try with that limit
    would meet it again, which a failure's does not (`write.unchanged`). After a
    429 that outlasted the retries the page's remaining cut fields are not read
    at all: they keep their slices and go into the second value too. `failed`: filled with
    what the reading of each field failed on, by its id, that 429 for those not read after it.
    """
    props: dict[str, Any] = {prop["id"]: dict(prop) for prop in page["properties"].values()}
    incomplete: dict[str, dict[str, int]] = {}
    rate_limited: RateLimited | None = None
    for pid, prop in props.items():
        if not capped(prop):
            continue
        kind = prop["type"]
        try:
            if rate_limited is not None:
                raise rate_limited
            values = _read_all(client, page["id"], pid, kind, limit)
        except _OverLimit:
            incomplete[pid] = {"known": len(prop.get(kind) or []), "limit": limit}
            continue
        except _FAILURES as exc:
            if isinstance(exc, RateLimited):
                rate_limited = exc
            if failed is not None:
                failed[pid] = exc
            incomplete[pid] = {"known": len(prop.get(kind) or [])}
            continue
        if kind == "relation":
            prop["relation"] = [{"id": v["id"]} for v in values]
            prop["has_more"] = False
        else:
            prop[kind] = values
    return props, incomplete or None


def listed_version(page: dict) -> str:
    """The version of the page as it was read, before any field is completed: it
    comes out the same whether completing succeeds."""
    return page_version(props_as_read(page))


def row_of(
    client: NotionClient, page: dict, fetched_at: str, limit: int, version: str | None = None
) -> Row:
    """The page of an answer that came at `fetched_at` as the row to write, its cut fields
    read whole (`complete`), through `strip_volatile`. `version`, where it is known
    already, is its `listed_version`."""
    if version is None:
        version = listed_version(page)
    props, incomplete = complete(client, page, limit)
    return Row(page, strip_volatile(props), version, incomplete, fetched_at)


def _read_all(
    client: NotionClient, page_id: str, pid: str, kind: str, limit: int
) -> list[Any]:
    """Every element of one property: the `<kind>` value of each property item."""
    values: list[Any] = []
    cursor: str | None = None
    for _ in range(limit):
        answer = client.get_property_item(page_id, pid, start_cursor=cursor)
        results = answer.get("results")
        if not isinstance(results, list):
            # Not an empty field: an answer that cannot be read at all.
            raise NotionIncomplete("a property item list without results")
        for item in results:
            if not isinstance(item, dict) or kind not in item:
                raise NotionIncomplete(f"a property item without {kind}")
            values.append(item[kind])
        cursor = next_cursor(answer, cursor)
        if cursor is None:
            return values
    raise _OverLimit


def relation_ids(props: dict[str, Any], pid: str) -> set[str]:
    """The ids of the pages a relation property points to."""
    prop = props.get(pid) or {}
    return {x["id"] for x in prop.get("relation") or [] if x.get("id")}


def _relation_pids(schema: dict, *props: dict[str, Any]) -> set[str]:
    """The ids of the relation properties, by the schema or by the values themselves."""
    pids = {
        prop["id"]
        for prop in (schema.get("properties") or {}).values()
        if isinstance(prop, dict) and prop.get("type") == "relation" and prop.get("id")
    }
    for values in props:
        pids |= {pid for pid, prop in values.items()
                 if isinstance(prop, dict) and prop.get("type") == "relation"}
    return pids


def has_relation(schema: dict) -> bool:
    """Whether the schema has a relation property."""
    return bool(_relation_pids(schema))


def diff(
    old: dict[str, Any] | None,
    new: dict[str, Any],
    schema: dict,
    incomplete: dict | None,
    old_incomplete: dict | None = None,
) -> set[str]:
    """The ids that left or joined a relation of the page: whose other side moved.

    `old` and `new` are the page's properties keyed by property id, `incomplete`
    and `old_incomplete` the fields of each left cut. Of a cut field only
    what is known counts: an id missing from a cut list may be in its unread
    rest, so ids gone from it are not taken, nor ids new against a cut old list;
    the full pass reads the rest. No `old` (the page is new): nothing.
    """
    if old is None:
        return set()
    new_cut = set(incomplete or ())
    old_cut = set(old_incomplete or ())
    moved: set[str] = set()
    for pid in _relation_pids(schema, old, new):
        before, after = relation_ids(old, pid), relation_ids(new, pid)
        if pid not in old_cut:
            moved |= after - before
        if pid not in new_cut:
            moved |= before - after
    return moved


def sides(conn: sqlite3.Connection, page_ids: Iterable[str]) -> dict[str, set[str]]:
    """Every page on the other side of each page's relations as the database holds
    them: those its stored relations point to, and the live pages stored as holding
    its id, which take in those it left. What an earlier difference would have
    named when it is no longer there to take. One look through the pages for all."""
    ids = list(page_ids)
    out: dict[str, set[str]] = {page_id: set() for page_id in ids}
    if not ids:
        return out
    for page_id in ids:
        found = conn.execute("SELECT props_json FROM pages WHERE id = ?", (page_id,)).fetchone()
        props = (object_of(found[0]) or {}) if found is not None else {}
        for pid in _relation_pids({}, props):
            out[page_id] |= relation_ids(props, pid)
    needles = {page_id: json.dumps(page_id) for page_id in ids}
    holding = " OR ".join("instr(props_json, ?) > 0" for _ in ids)
    for other, props_json in conn.execute(
        f"SELECT id, props_json FROM pages WHERE gone_at IS NULL AND ({holding})",
        list(needles.values()),
    ):
        for page_id, needle in needles.items():
            if other != page_id and needle in props_json:
                out[page_id].add(other)
    return out


def linking(conn: sqlite3.Connection, source: Source, pid: str, page_id: str) -> list[str]:
    """The pages of `source` whose relation `pid` held `page_id` when the sync last read them, in
    the order of their ids. Those marked gone too, which keep what they held: of a page in the
    trash, this alone tells that another is linked to it, for Notion does not show it there. With
    them those whose row has the id in it and cannot be read: they may have held it, and no pass
    reads anew the row of a page in the trash."""
    return [other for other, props_json in rows_read(
        conn, "SELECT id, props_json FROM pages WHERE data_source_id = ? "
        "AND instr(props_json, ?) > 0 ORDER BY id", (source.data_source_id, page_id))
        if _may_hold(props_json, pid, page_id)]


def _may_hold(props_json: Any, pid: str, page_id: str) -> bool:
    """Whether the relation `pid` of a row, its text as `rows_read` gives it, holds `page_id`;
    True where the row, or that relation in it, cannot be read."""
    props = object_of(props_json)
    if props is None:
        return True
    if pid not in props:
        return False
    prop = props[pid]
    held = prop.get("relation") if isinstance(prop, dict) else None
    if not isinstance(held, list) or not all(
            isinstance(one, dict) and isinstance(one.get("id"), str) for one in held):
        return True
    return page_id in relation_ids(props, pid)


def database_of(conn: sqlite3.Connection, source: Source) -> str | None:
    """The database the data source of `source` is in, by its schema as last read;
    None where that does not say it."""
    parent = stored_schema(conn, source).get("parent")
    found = parent.get("database_id") if isinstance(parent, dict) else None
    return found if isinstance(found, str) and found else None


def home_of(
    conn: sqlite3.Connection, page: dict, synced: Sequence[Source]
) -> tuple[Source, ...]:
    """The collections of `synced` that may hold a page read by id, by its parent. None
    where the sync does not read the place, or the parent cannot be read. More than one
    for a row of a wiki database of several data sources synced: Notion names the parent
    of such a row by the database, and which of them has it is not known. Nor is it known
    of a row that went to a data source of that database the sync leaves out: it is taken
    to one that is synced, and may stay there."""
    parent = page.get("parent")
    if not isinstance(parent, dict):
        return ()
    kind = parent.get("type")
    if kind in ELSEWHERE:
        return tuple(s for s in synced if is_pages(s))
    named = parent.get(kind) if kind in ("data_source_id", "database_id") else None
    if not isinstance(named, str) or not named:
        return ()
    return tuple(
        s for s in synced if not is_pages(s) and bare(named) == bare(
            s.data_source_id if kind == "data_source_id" else database_of(conn, s) or ""))


def _source_of(
    conn: sqlite3.Connection, page: dict, synced: Sequence[Source], held: sqlite3.Row
) -> Source | None:
    """The synced collection the page read by id lives in; None if none or unreadable.
    Notion names it for a row, but not for a row of a wiki database, whose parent is the
    database, nor for a page under one, whose parent is the row: such a page is still in
    the collection that holds it live (`held`, its row in `pages`) while its parent is the
    same. One marked gone there is not brought back: the row it is under may have gone."""
    parent = page.get("parent")
    if not isinstance(parent, dict):
        return None
    if parent.get("type") == "data_source_id":
        return next(iter(home_of(conn, page, synced)), None)
    if held["gone_at"] is not None or not under_held(page, held["parent_json"]):
        return None
    # `pages` holds a page for its title alone: nothing there has a relation to read.
    return next((s for s in synced
                 if s.data_source_id == held["data_source_id"] and not is_pages(s)), None)


def reread_reverse(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    pending: dict[str, int],
    read_at: dict[str, int],
    now: str,
    *,
    windows: Mapping[str, tuple[str, datetime, tzinfo]] | None = None,
    read: bool = True,
    then: Mapping[str, int] | None = None,
) -> RunCounters:
    """Read by id and write the pages on the other side of a changed relation.

    `pending` maps each such page B to the number of the request that brought
    the latest page A pointing at it; `read_at` maps each page listed in this
    pass to the number of the request that brought it. Skipped: a B not in the
    database (out of the window, out of the collections) and a B listed by a
    request sent after A's answer, already read with the new relation. At most
    `reverse_reread_max` are read; the rest wait for the full pass. With
    `read=False` none is read: every B that would have been waits. `then`, like
    `pending`, holds Bs to read after those of `pending`, within the same limit.

    A B that Notion serves as trashed or archived, answers 404 or 403 for, or
    places outside the configured collections is not written: its row and
    `gone_at` stay as they are, deletions being the full pass's. A B
    whose read fails past the client's retries, or whose answer cannot be read,
    waits too, and never fails the pass of A. Each such B counts in
    `rel_deferred`. Only a failure of the database itself is raised.

    `windows` holds the window — date field, start, zone — of each windowed
    collection by name. A B of such a collection whose date, as read, is now
    before its window is cut, not written: it left the window, as the full
    pass would find; it counts in `pages_pruned`. One written since its row was looked
    up stays: its date may be in the window again.
    """
    counters = RunCounters()
    stored: dict[str, sqlite3.Row] = {}
    after = {b: seq for b, seq in (then or {}).items() if b not in pending}
    asked = {**pending, **after}
    for b in [*sorted(pending), *sorted(after)]:
        if read_at.get(b, 0) > asked[b]:
            continue
        found = conn.execute(
            "SELECT last_edited_time, data_source_id, parent_json, gone_at, fetched_at "
            "FROM pages WHERE id = ?", (b,)
        ).fetchone()
        if found is not None:
            stored[b] = found
    todo = list(stored)
    synced = known(conn, settings)
    limit = settings.sync.reverse_reread_max if read else 0
    counters.rel_deferred += max(0, len(todo) - limit)
    for i, b in enumerate(todo[:limit]):
        try:
            page = client.get_page(b)
            fetched_at = client.received_at() or now
            source = _source_of(conn, page, synced, stored[b])
            if source is None or flagged_gone(page):
                counters.rel_deferred += 1
                continue
            edited_at(page)
            moved = page["last_edited_time"] != stored[b]["last_edited_time"]
            window = (windows or {}).get(source.name)
            if window is not None and before_window(page, *window):
                counters.pages_pruned += prune_ids(
                    conn, source, [b], now, held={b: stored[b]["fetched_at"]})
            else:
                row = row_of(client, page, fetched_at, settings.sync.relation_page_limit)
                upsert_pages(conn, source, [row], now, keep_body=settings.keeps_bodies(source))
        except EditTimeRefused as exc:
            refused(exc, counters)  # neither written nor cut: B's row stays
            continue
        except RateLimited:
            # Past the client's retries: the rest would meet the same limit.
            counters.rel_deferred += min(limit, len(todo)) - i
            break
        except sqlite3.Error:
            raise
        except Exception:
            # Notion's failure or an answer of an unexpected shape: B's alone.
            log.warning("page %s on the other side of a relation not read again", b,
                        exc_info=True)
            counters.rel_deferred += 1
            continue
        counters.rel_reread += 1
        counters.rel_moved += moved
    return counters
