"""Pages outside databases: the pass of the pseudo-collection `pages`.

Search lists every page shared with the integration, those of data sources too,
last edited first; a page whose parent is a page, a block or the workspace
goes into `pages`, its one property the title. A pass reads down to the mark of
the last one, less `overlap_s`: one search as a rule. Search gives no complete
inventory, so being absent from it proves nothing: once a day a sweep reads
the whole list and asks Notion by id about each live page it did not meet
(`passes.mark_confirmed_gone`): gone on 404 / 403, a trash flag, or a parent that is a
data source now.

A page under a page that went goes with it: Notion may still list it and serve it
live by id, its own flags clear. Every pass takes, for each live page it meets or
reads by id, the page it stands under (`_Met.parents`); once the pages that went are
marked, those under one of them, at any depth, are marked too (`_gone_under`). A
page met under one already marked is not written again, so a pass after leaves it
as it was; when the page above comes back, the next pass that meets it writes it.
A page under a block (a column, a toggle) is not followed up to its page.

Search may give so many pages and no more, those of data sources counted
(`ResultLimit`). A sweep cut there has read the last edited ones, and searches again
from the other end, the first edited first, up to where the first search ended
(`_gap`). Where the second goes past that time, having given pages of it, the two met and
the sweep is whole, like one that was not cut. Where it does not, cut as well or ended
of itself, pages between may be unread: it is no failure, and the passes after it go on
from its start, but it is not whole either, and `full_error` names the gap, or says that
whether the two met is not known, until a sweep is. The pages it did not meet are asked
about by id like any other. A pass between sweeps that is cut before it reached the mark
goes on as a sweep: it has read all that the first search of one gives.

A partial page in the search (an id and no more) is read by id.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime

from trove import db
from trove.flatten import strip_volatile
from trove.notion import (
    NotionClient,
    NotionHTTPError,
    NotionIncomplete,
    PageRefusals,
    ResultLimit,
)
from trove.settings import Settings, Source
from trove.sync import passes, relations, write
from trove.sync.pages import (
    EditTimeRefused,
    by_id,
    edited_at,
    flagged_gone,
    parent_page,
    refused,
)
from trove.sync.write import RunCounters
from trove.version import page_version

log = logging.getLogger("trove.sync.outside")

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

    Recorded as a full pass when it sweeps, one that became a sweep on the way too,
    else as an incremental one; an exception partway, in either search, is recorded
    and raised again, the marks left where they were. A sweep whose two searches did
    not meet moves `success_at` alone, the gap in `full_error` and the journal.
    """
    sweep = _sweep_due(conn, source, now)
    since: datetime | None = None
    if not sweep:
        try:
            since = datetime.fromisoformat(
                passes._since(conn, source, settings.sync.overlap_s, now))
        except passes.NoBaseline:
            # No sweep has passed yet and the last failed within a day: nothing to
            # read from until the next is due. Its error stays in full_error.
            return RunCounters()
    write.ensure_source(conn, source, None)
    write.record_attempt(conn, source.name, "full" if sweep else "incremental", now, None)
    counters = RunCounters()
    before = client.stats()

    def finish(error: str | None, newest_read: bool = False) -> None:
        if sweep:
            passes._finish(conn, client, source, now, counters, before, error,
                           attempt_failed=not newest_read, newest_read=newest_read)
        else:
            passes._finish_incremental(conn, client, source, now, counters, before, error)

    try:
        met = _Met()
        gap: str | None = None
        first = _read(conn, client, settings, source, now, counters, met, until=since)
        if first.cut:
            if not sweep:
                # Short of the mark: the edits between are unread. A sweep from here on,
                # and the attempt is one.
                sweep = True
                write.record_attempt(conn, source.name, "full", now, None)
            second = _read(conn, client, settings, source, now, counters, met,
                           until=first.last, oldest_first=True)
            gap = _gap(first, second)
        if sweep:
            live = {
                row[0] for row in conn.execute(
                    "SELECT id FROM pages WHERE data_source_id = ? AND gone_at IS NULL",
                    (source.data_source_id,),
                )
            }
            passes.mark_confirmed_gone(
                conn, client, source, live - met.outside, now, settings.sync.gone_check_max,
                counters, parents=met.parents,
            )
        counters.pages_gone += write.mark_gone(conn, source, _gone_under(conn, met.parents), now)
    except BaseException as exc:
        finish(passes.describe(exc))
        raise
    if gap is None:
        finish(None)
    else:
        finish(passes.describe(NotionIncomplete(gap)), newest_read=True)
    return counters


def _sweep_due(conn: sqlite3.Connection, source: Source, now: str) -> bool:
    """A day after the last sweep, passed or failed: one that was not whole
    leaves `full_success_at` and shows in `full_error`, and is not tried on every
    tick (it costs a whole listing each time).

    The last sweep is the last written to the journal (its `full_success_at`
    once the journal has dropped it), not the one stamped latest. Stamped after
    `now`, it ran while the clock was ahead: when is not known, and a sweep is
    due; that one is the last after it, and the day counts from it."""
    row = conn.execute(
        "SELECT started_at FROM sync_runs WHERE collection = ? AND kind = 'full'"
        " ORDER BY id DESC LIMIT 1",
        (source.name,),
    ).fetchone() or conn.execute(
        "SELECT full_success_at FROM sync_state WHERE collection = ?", (source.name,)
    ).fetchone()
    if row is None or row[0] is None:
        return True
    elapsed = (datetime.fromisoformat(now) - datetime.fromisoformat(row[0])).total_seconds()
    return elapsed >= SWEEP_S or elapsed < 0


@dataclass
class _Met:
    """The pages a pass has met, over both its searches."""

    all: set[str] = field(default_factory=set)
    # Those of them that are live and outside databases.
    outside: set[str] = field(default_factory=set)
    # The page each live one stands under, if it stands under a page.
    parents: dict[str, str] = field(default_factory=dict)


def _gone_under(conn: sqlite3.Connection, parents: dict[str, str]) -> set[str]:
    """The pages of `parents` under a page marked gone, in any collection, at any
    depth: under one of them in turn."""
    ids = sorted(set(parents.values()))
    gone = {
        row[0]
        for start in range(0, len(ids), 500)
        for row in conn.execute(
            "SELECT id FROM pages WHERE gone_at IS NOT NULL AND id IN "
            f"({', '.join('?' * len(ids[start:start + 500]))})",
            ids[start:start + 500],
        )
    }
    under: set[str] = set()
    grew = True
    while grew:
        found = {page for page, parent in parents.items()
                 if page not in under and (parent in gone or parent in under)}
        under |= found
        grew = bool(found)
    return under


@dataclass
class _Search:
    """How a search went: the last edit time it gave, whether its edit times came in
    order, and what ended it: the result limit (`cut`), a page past the time it was to
    go to (`past`), or neither, the end of the list."""

    last: datetime | None = None
    ordered: bool = True
    cut: bool = False
    past: bool = False


def _gap(first: _Search, second: _Search) -> str | None:
    """What two searches from both ends left unread; None when they met: the second
    gave pages of the edit time the first ended at, and went past it. That time itself
    is no proof, for the first may have left pages of it out, and neither is the end of
    the second search: the pages newer than that time were to come before it. Nor is any
    time of a search whose pages did not come in order. One that went past that time and
    gave no page of it does not tell either: the page the first ended at may have been
    changed between the two, or been left out, and others with it."""
    if first.last is None or not first.ordered or not second.ordered:
        return "cut at the result limit, its pages not in the order of last_edited_time"
    if second.past:
        if second.last == first.last:
            return None
        return (
            "cut at the result limit, and the search from the other end gave none of the "
            f"pages last edited at {db.stamp(first.last)}, where the first ended: they may have "
            "been changed between the two, so whether the two met is not known"
        )
    since = db.stamp(second.last) if second.last is not None else "the first edit"
    if not second.cut:
        return (
            "cut at the result limit, and the search from the other end ended before the two "
            f"met: pages last edited from {since} to {db.stamp(first.last)} may be unread"
        )
    return (
        "cut at the result limit from both ends, the pages last edited between "
        f"{since} and {db.stamp(first.last)} are not read"
    )


def _read(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    source: Source,
    now: str,
    counters: RunCounters,
    met: _Met,
    *,
    until: datetime | None,
    oldest_first: bool = False,
) -> _Search:
    """Write the pages outside databases one search lists, as far as the edit time
    `until` when given, the pages of that time too; those met go into `met`, and one
    that is there already is passed by."""
    search = _Search()
    # Written an answer at a time, as a pass over a collection writes its listing.
    answer = passes.Answer(conn, source, now, settings.keeps_bodies(source), counters)
    pages = answer.read(client.iter_search_pages(oldest_first=oldest_first))
    refusals = PageRefusals(passes.live_page_probe(conn, client, source))
    while True:
        try:
            _seq, fetched_at, found = next(pages)
        except StopIteration:
            return search
        except ResultLimit:
            search.cut = True
            return search
        page = found
        listed = "properties" in found and "parent" in found
        if not listed:
            try:
                page = client.get_page(found["id"])
            except NotionHTTPError as exc:
                if exc.status in passes.GONE_STATUSES:
                    refusals.read()
                    continue  # gone between the search and the read
                if not refusals.for_the_page(exc, found["id"]):
                    raise
                # Refused for the page itself, and on every read: the pages after
                # it are read all the same. It is passed over, and said.
                log.warning("%s: %s: page %s is not read: %s",
                            source.name, now, found["id"], exc)
                continue
            refusals.read()
            fetched_at = client.received_at() or fetched_at
        edited: datetime | None = None
        refusal: EditTimeRefused | None = None
        try:
            edited = edited_at(page)
        except EditTimeRefused as exc:
            refusal = exc  # no time to stop the search at: it goes on
        # The time of a page read by id may be later than the one search placed it by:
        # it tells nothing of the order, nor that a search of the oldest came so far.
        if (
            edited is not None and until is not None and (listed or not oldest_first)
            and (edited > until if oldest_first else edited < until)
        ):
            search.past = True  # the rest: the other search's, or an earlier pass's
            answer.write()
            return search
        if edited is not None and listed:
            if search.last is not None and (
                edited < search.last if oldest_first else edited > search.last
            ):
                search.ordered = False
            search.last = edited
        if page["id"] in met.all:
            continue
        met.all.add(page["id"])
        counters.pages_read += 1
        if (page.get("parent") or {}).get("type") not in passes._ELSEWHERE:
            continue  # a page of a data source is its collection's
        if flagged_gone(page):
            continue
        parent = parent_page(page)
        if parent is not None:
            met.parents[page["id"]] = parent
            if parent not in met.outside and _marked_gone(conn, parent):
                continue  # under a page that went: `_gone_under` marks it
        met.outside.add(page["id"])
        if refusal is not None:
            refused(refusal, counters)
            continue
        # `version` is taken from the page as listed, before any field is completed,
        # as a pass over a collection takes it (`passes._write_listing`).
        version = page_version(strip_volatile(by_id(page["properties"])))
        if write.unchanged(conn, source, page, version, settings.sync.relation_page_limit):
            continue
        props, incomplete = relations.complete(client, page, settings.sync.relation_page_limit)
        answer.rows.append(write.Row(page, strip_volatile(props), version, incomplete, fetched_at))


def _marked_gone(conn: sqlite3.Connection, page_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM pages WHERE id = ? AND gone_at IS NOT NULL", (page_id,)
    ).fetchone() is not None
