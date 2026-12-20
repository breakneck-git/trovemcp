"""The sync's writeback: the date a page was finished with.

After a whole full pass, the `primary` host fills the date `[sources.writeback]`
names (`completed_field`) on every page of that source closed by its status
(`status_field` in `closed_status`) whose date is empty: the page's
`last_edited_time`, by one PATCH. It is the sync's own step, not a write through
the daemon: a system edit made by passes, kept out of the agents' journal,
and with no revert.

Every candidate is read by GET first, and only one still closed and still
without the date is written; so a PATCH whose answer was lost, or a date someone
set meanwhile, is never written over. A PATCH Notion put off with a 429 goes again
only after the same look. At most `writeback_max_per_pass` pages are
read a pass; the rest wait for the next. A refusal of one page (400, 403, 404 and
the other 4xx Notion answers about the page itself) passes that page over and
the rest are written; any other failure ends the writeback of the pass, of every
source: 401 or 429 would answer every page alike, and so would a 5xx, a broken
connection or a PATCH Notion did not say landed; 408 and 409 are of the moment, and wait for the next pass.
Refusals alike in a row are told from one that answers every page as the other
reads one by one tell them (`notion.PageRefusals`): by a live page read by GET.
That probe says a read is served, not a PATCH: a PATCH every page refuses alike
is passed over page by page, counted in the row's `error` with the first named.

A page written is read back by GET and into the database before the export,
as the daemon does with its own writes (`passes.write_through`). A page is read, written
and read back in one turn of the daemon's writes (`NotionClient.write_turn`); a
write through the daemon that waits goes before the next page.

Each source written to leaves a `sync_runs` row of kind `writeback`:
`pages_read` the pages read by GET, `pages_upserted` the dates written,
`gone_unchecked` the candidates left unwritten, over the quota, refused or after a
failure, `pages_refused` the pages whose `last_edited_time` is no time: read before
the PATCH (never written) or read back after it (written, its row as it was); a
failure is the row's `ok = 0` and `error`, and stops neither the pass nor the export.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Callable
from typing import Any

from trove import db
from trove.errors import TroveError
from trove.notion import NotionClient, NotionHTTPError, PageRefusals
from trove.settings import Settings, Source
from trove.sources import known
from trove.sync import pages, passes, write
from trove.sync.write_journal import notion_error

log = logging.getLogger("trove.sync")

# Why the turn of writes is held while a page is written back: a write kept waiting
# says so.
WRITING_BACK = "the sync's write-back of a page"


def run(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    at: str,
    stop: threading.Event | None = None,
) -> None:
    """Fill the date of the closed pages of every source that names one."""
    if settings.host.role != "primary":
        return
    left = settings.sync.writeback_max_per_pass
    failed = False
    for source in known(conn, settings):
        if source.writeback_field is None:
            continue
        candidates = _candidates(conn, source)
        refusals = PageRefusals(passes.live_page_probe(conn, client, source, exclude=candidates))
        counters = write.RunCounters()
        before = client.stats()
        refused: list[str] = []  # "page <id>: <what Notion said>", in order
        stopped: str | None = None
        for page_id in candidates:
            if failed or left <= 0 or (stop is not None and stop.is_set()):
                counters.gone_unchecked += 1
                continue
            left -= 1
            try:
                counters.pages_upserted += _fill(conn, client, settings, source, page_id, counters)
                refusals.read()
            except pages.EditTimeRefused as exc:
                pages.refused(exc, counters)  # no date to write: the page is passed over
            except TroveError as exc:
                said = notion_error(exc) if isinstance(exc, NotionHTTPError) else str(exc)
                if refusals.for_the_page(exc, page_id):
                    refused.append(f"page {page_id}: {said}")
                    counters.gone_unchecked += 1
                else:
                    stopped = f"stopped at page {page_id}: {said}"
                    failed = True
                log.warning("writeback of %s: page %s: %s", source.name, page_id, said)
            counters.pages_read += 1
        parts = ([f"{len(refused)} refused, the first {refused[0]}"] if refused else []) + (
            [stopped] if stopped else [])
        error = "; ".join(parts) or None
        after = client.stats()
        counters.requests = after.requests - before.requests
        counters.http_429 = after.http_429 - before.http_429
        with write.transaction(conn):
            write.write_run(conn, "writeback", source.name, at, db.utc_now(),
                            error is None, error, counters)


def _candidates(conn: sqlite3.Connection, source: Source) -> list[str]:
    """The live pages of the source its status closes and whose date is empty, as
    the database holds them."""
    out = []
    for row in conn.execute(
        "SELECT id, props_json FROM pages WHERE data_source_id = ? AND gone_at IS NULL "
        "ORDER BY id",
        (source.data_source_id,),
    ):
        if _closed_without_date(json.loads(row["props_json"]), source):
            out.append(row["id"])
    return out


def _closed_without_date(props: dict[str, Any], source: Source) -> bool:
    status = props.get(source.status_field or "") or {}
    name = (status.get(status.get("type") or "") or {}).get("name")
    date = (props.get(source.writeback_field or "") or {}).get("date")
    return name in source.closed_status and not date


class _NotACandidate(Exception):
    """The page as read now is open, dated or in the trash: left as it is."""


def _fill(
    conn: sqlite3.Connection, client: NotionClient, settings: Settings, source: Source,
    page_id: str, counters: write.RunCounters,
) -> int:
    """1 when the date was written, 0 when the GET shows the page is no candidate.
    A page written is read back into the database; one that cannot be read back,
    or whose way into the database fails, keeps its old row until the next full
    pass: the date is written all the same; one read back with no edit time is
    counted refused in `counters`."""

    def candidate() -> dict:
        page = client.get_page(page_id)
        props = {p.get("id"): p for p in (page.get("properties") or {}).values()}
        if pages.flagged_gone(page) or not _closed_without_date(props, source):
            raise _NotACandidate
        return page

    # Its turn among the daemon's writes, from the look to the row in the database:
    # one of them in between would be written over.
    with client.write_turn.background(WRITING_BACK):
        return _write_date(conn, client, settings, source, page_id, counters, candidate)


def _write_date(
    conn: sqlite3.Connection, client: NotionClient, settings: Settings, source: Source,
    page_id: str, counters: write.RunCounters, candidate: Callable[[], dict],
) -> int:
    """`_fill`, the turn taken."""
    try:
        page = candidate()
        pages.edited_at(page)  # the date written is this text: EditTimeRefused before any PATCH
        with client.before_repeat(candidate):
            client.patch_page(page_id, {"properties": {
                source.writeback_field: {"date": {"start": page["last_edited_time"]}}}})
    except _NotACandidate:
        return 0
    try:
        fresh = client.get_page(page_id)
        stored = conn.execute("SELECT * FROM pages WHERE id = ?", (page_id,)).fetchone()
        passes.write_through(conn, client, settings, source, write.stored_schema(conn, source),
                             fresh, client.received_at(), stored, counters)
    except TroveError as exc:
        log.warning("writeback of %s: %s written, not read back: %s", source.name, page_id, exc)
    return 1
