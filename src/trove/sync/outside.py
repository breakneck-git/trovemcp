"""Pages outside databases: the pass of the pseudo-collection `pages`.

Search lists every page shared with the integration, those of data sources too,
last edited first; a page whose parent is a page, a block or the workspace
goes into `pages`, its one property the title. A pass reads down to the mark of
the last one, less `overlap_s`: one search as a rule. Search gives no complete
inventory, so being absent from it proves nothing: once a day a sweep reads
the whole list and asks Notion by id about each live page it did not meet
(`passes._confirmed_gone`): gone on 404 / 403, a trash flag, or a parent that is a
data source now.

A partial page in the search (an id and no more) is read by id.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from trove.flatten import strip_volatile
from trove.notion import NotionClient, NotionHTTPError
from trove.settings import Settings, Source
from trove.sync import passes, write
from trove.sync.pages import by_id, flagged_gone
from trove.sync.write import RunCounters
from trove.version import page_version

# The whole sweep: once a day, not every full pass (the request budget is the sync's).
SWEEP_S = 86400


def outside_pass(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    source: Source,
    now: str,
) -> RunCounters:
    """Read the pages outside databases edited since the mark, or, once a day, all
    of them and those that went; `now` is the start of the pass.

    Recorded as a full pass when it sweeps, else as an incremental one; an
    exception partway is recorded and raised again, the marks left where they were.
    """
    sweep = _sweep_due(conn, source, now)
    since = None
    if not sweep:
        try:
            since = passes._since(conn, source, settings.sync.overlap_s, now)
        except passes.NoBaseline:
            # No sweep has passed yet and the last failed within a day: nothing to
            # read from until the next is due. Its error stays in full_error.
            return RunCounters()
    write.ensure_source(conn, source, None)
    write.record_attempt(conn, source.name, "full" if sweep else "incremental", now, None)
    counters = RunCounters()
    before = client.stats()

    def finish(error: str | None) -> None:
        if sweep:
            passes._finish(conn, client, source, now, counters, before, error)
        else:
            passes._finish_incremental(conn, client, source, now, counters, before, error)

    try:
        seen = _read(conn, client, settings, source, now, since, counters)
        if sweep:
            live = {
                row[0] for row in conn.execute(
                    "SELECT id FROM pages WHERE data_source_id = ? AND gone_at IS NULL",
                    (source.data_source_id,),
                )
            }
            gone, _cut = passes._confirmed_gone(
                client, source, live - seen, now, settings.sync.gone_check_max, counters
            )
            counters.pages_gone = write.mark_gone(conn, source, gone, now)
    except BaseException as exc:
        finish(passes.describe(exc))
        raise
    finish(None)
    return counters


def _sweep_due(conn: sqlite3.Connection, source: Source, now: str) -> bool:
    """A day after the last sweep, passed or failed: one cut short leaves
    `full_success_at` and shows in `full_error`, and is not tried on every tick
    (a cut search costs a whole listing each time)."""
    row = conn.execute(
        "SELECT max(at) FROM ("
        " SELECT full_success_at AS at FROM sync_state WHERE collection = ?"
        " UNION ALL"
        " SELECT max(started_at) FROM sync_runs WHERE collection = ? AND kind = 'full')",
        (source.name, source.name),
    ).fetchone()
    if row is None or row[0] is None:
        return True
    swept = datetime.fromisoformat(row[0])
    elapsed = (datetime.fromisoformat(now) - swept).total_seconds()
    # A sweep after `now` was stamped while the clock was ahead: when it ran is
    # not known, and it is due.
    return elapsed >= SWEEP_S or elapsed < 0


def _read(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    source: Source,
    now: str,
    since: str | None,
    counters: RunCounters,
) -> set[str]:
    """Write the pages outside databases search lists, down to `since` when given;
    the ids of those met."""
    seen: set[str] = set()
    for fetched_at, found in client.iter_search_pages():
        page = found
        if "properties" not in found or "parent" not in found:
            try:
                page = client.get_page(found["id"])
            except NotionHTTPError as exc:
                if exc.status in passes.GONE_STATUSES:
                    continue  # gone between the search and the read
                raise
            fetched_at = client.received_at() or fetched_at
        if since is not None and page["last_edited_time"] < since:
            break  # newest first: the rest were read by an earlier pass
        counters.pages_read += 1
        if (page.get("parent") or {}).get("type") not in passes._ELSEWHERE:
            continue  # a page of a data source is its collection's
        if flagged_gone(page):
            continue
        seen.add(page["id"])
        props = strip_volatile(by_id(page["properties"]))
        version = page_version(props)
        if write.unchanged(conn, source, page, version, settings.sync.relation_page_limit):
            write.touch_page(conn, page["id"], now)
            continue
        result = write.upsert_page(
            conn, source, page, props, version, None, now, fetched_at=fetched_at
        )
        counters.pages_upserted += result.changed
    return seen
