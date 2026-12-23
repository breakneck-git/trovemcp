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
read a pass; the rest wait for the next, which goes on from the page after the last
one tried, through every source and round to the first again (`_from_the_last`): the
place is kept in the database, so a restart does not lose it.
A refusal of one page (400, 403, 404 and the other 4xx Notion answers about the
page itself) passes that page over and the rest are written; any other failure
ends the writeback of the pass, of every source: 401 or 429 would answer every
page alike, and so would a 5xx, a broken connection or a PATCH Notion did not say
landed; 408 and 409 are of the moment. The page it ended at has its turn again
once the others have had theirs.
Refusals alike in a row are told from one that answers every page as the other
reads one by one tell them (`notion.PageRefusals`): by a live page read by GET.
That probe says a read is served, not a PATCH: a PATCH every page refuses alike
is passed over page by page, counted in the row's `error` with the first named.

A page written is read back by GET and into the database before the export,
as the daemon does with its own writes (`passes.write_through`). A page is read, written
and read back in one turn of the daemon's writes (`NotionClient.write_turn`); a
write through the daemon that waits for it goes before the next page. Writes of
bodies have a turn of their own and go beside it.

Each source written to leaves a `sync_runs` row of kind `writeback`:
`pages_read` the pages read by GET, `pages_upserted` the dates written,
`gone_unchecked` the candidates left unwritten, over the quota, refused or after a
failure, `pages_refused` the pages whose `last_edited_time` is no time: read before
the PATCH (never written) or read back after it (written, its row as it was); a
failure is the row's `ok = 0` and `error`, and stops neither the pass nor the export.
A bug of ours met at a page goes out to the runner, the sources begun with their rows.
"""

from __future__ import annotations

import bisect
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

# The sync_meta key of the last page tried: "<data source id> <page id>".
LAST_PAGE = "writeback.last_page"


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
    given = [_Given(source, _candidates(conn, source), conn, client)
             for source in known(conn, settings) if source.writeback_field is not None]
    for one in given:
        if not one.waiting:
            one.record(conn, at)
    left = settings.sync.writeback_max_per_pass
    failed = False
    try:
        for one, page_id in _from_the_last(conn, given):
            one.waiting -= 1
            if failed or left <= 0 or (stop is not None and stop.is_set()):
                one.counters.gone_unchecked += 1
            else:
                left -= 1
                # Before the page is read: one that ends the process is passed too.
                with write.transaction(conn):
                    db.set_meta(conn, LAST_PAGE, f"{one.source.data_source_id} {page_id}",
                                db.utc_now())
                failed = not one.fill(conn, client, settings, page_id)
            if not one.waiting:
                one.record(conn, at)
    except Exception:
        _record_begun(conn, given, at)
        raise


def _record_begun(conn: sqlite3.Connection, given: list[_Given], at: str) -> None:
    """The rows of the sources a pass was at when it broke: their dates are written.
    A row that cannot be written is logged: what broke the pass is what is raised."""
    for one in given:
        if one.recorded or not one.counters.pages_read:
            continue
        one.counters.gone_unchecked += one.waiting
        try:
            one.record(conn, at)
        except Exception:
            log.exception("writeback of %s: its row not written", one.source.name)


class _Given:
    """What one source gives the writeback of a pass, and what comes of it."""

    def __init__(self, source: Source, candidates: list[str], conn: sqlite3.Connection,
                 client: NotionClient) -> None:
        self.source = source
        self.candidates = candidates
        self.waiting = len(candidates)  # those the pass has not come to
        self.recorded = False
        self.counters = write.RunCounters()
        self._refusals = PageRefusals(
            passes.live_page_probe(conn, client, source, exclude=candidates))
        self._refused: list[str] = []  # "page <id>: <what Notion said>", in order
        self._stopped: str | None = None

    def fill(self, conn: sqlite3.Connection, client: NotionClient, settings: Settings,
             page_id: str) -> bool:
        """Fill the date of one page; whether the next is to be tried."""
        source, counters = self.source, self.counters
        before = client.stats()
        try:
            counters.pages_upserted += _fill(conn, client, settings, source, page_id, counters)
            self._refusals.read()
        except pages.EditTimeRefused as exc:
            pages.refused(exc, counters)  # no date to write: the page is passed over
        except TroveError as exc:
            said = notion_error(exc) if isinstance(exc, NotionHTTPError) else str(exc)
            if self._refusals.for_the_page(exc, page_id):
                self._refused.append(f"page {page_id}: {said}")
                counters.gone_unchecked += 1
            else:
                self._stopped = f"stopped at page {page_id}: {said}"
            log.warning("writeback of %s: page %s: %s", source.name, page_id, said)
        except Exception as exc:
            # Not Notion's failure: the runner logs it (`run` lets it out).
            self._stopped = f"stopped at page {page_id}: {passes.describe(exc)}"
            raise
        finally:
            counters.pages_read += 1
            spent = write.RunCounters()
            spent.charge(before, client.stats())
            counters.requests += spent.requests
            counters.http_429 += spent.http_429
        return self._stopped is None

    def record(self, conn: sqlite3.Connection, at: str) -> None:
        """The source's row of the pass in `sync_runs`."""
        refused = self._refused
        parts = ([f"{len(refused)} refused, the first {refused[0]}"] if refused else []) + (
            [self._stopped] if self._stopped else [])
        error = "; ".join(parts) or None
        with write.transaction(conn):
            write.write_run(conn, "writeback", self.source.name, at, db.utc_now(),
                            error is None, error, self.counters)
        self.recorded = True


def _from_the_last(conn: sqlite3.Connection, given: list[_Given]) -> list[tuple[_Given, str]]:
    """The candidates of every source as one ring, by the ids of source and page,
    from the one after the last page tried (`LAST_PAGE`): a page that ends every
    pass, or pages refused past the quota, keep no other from its turn. The place
    is held by its ids, so it stands when that page or source is gone."""
    def place(it: tuple[_Given, str]) -> tuple[str, ...]:
        return it[0].source.data_source_id, it[1]

    ring = sorted(((one, page_id) for one in given for page_id in one.candidates), key=place)
    row = conn.execute("SELECT value FROM sync_meta WHERE key = ?", (LAST_PAGE,)).fetchone()
    if row is None:
        return ring
    start = bisect.bisect_right(ring, tuple(row[0].split(" ")), key=place)
    return ring[start:] + ring[:start]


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
