"""Pages outside databases: the pass of the pseudo-collection `pages`.

Search lists every page shared with the integration, those of data sources too,
last edited first; a page whose parent is a page, a block or the workspace
goes into `pages`, its one property the title. Not one a collection the sync reads
holds live under the same parent: a query of a wiki database gives the pages under its
rows too, with the properties of the wiki, and there they stay (`_of_a_wiki`).
A pass reads down to the mark of the last one, less `overlap_s`: one search as a rule.
Search gives no complete inventory, so being absent from it proves nothing: once a day a sweep reads
the whole list (one the network or Notion broke on its way is tried again after
`full_interval_s`, doubled for each such failure in a row, a day at most; any that
failed while none has passed yet, an hour at most) and asks Notion by id about each live page it did not meet
(`passes.mark_confirmed_gone`): gone on 404, a trash flag, a parent that is a
data source or a database the sync does not read, or a page that is a database now,
turned into a wiki one with its id kept (`passes.no_page_now`); a page moved into a
database the sync reads goes to the collection of that.

A page under a page in the trash goes with it: Notion carries in_trash down to the
pages under a page in the trash, a grandchild too, and to those under a row of a
database (measured, read by id), so a page read by id out of the trash has none
above it in it and nothing above it is read; the pages above one search listed are
climbed, as search's flags were not measured; a page under a block is not followed
up (below). What tells is the trash flag of the page above, as read in the
pass, not that the page above is marked gone: one Notion answers 404
for, one moved into a database left out or one turned into one is marked gone too, and
the pages under it stay
(`_Trash`). A page met under one marked gone is held to the end of the reads, then
written if the page above is not in the trash after all (it came back, or went for
another reason), and is no candidate for the sweep's reads by id; where that is not
known, for the page above cannot be read now, the page met is read by id itself
(`_read_held`). Once the pages
that went are marked, the live pages read in the pass that stand under a page in
the trash, at any depth, are marked too, in the same pass; a pass after leaves
them as they are. A page under a block (a column, a toggle) is not followed up to
its page. A page marked gone and written live again, here or in a collection (a
row the pages under it went with), a row of a collection marked gone, and what Trove itself
trashed or took out of the trash with pages under it, have the
next pass due for it
sweep (`write.sweep_needed`): the pages that went or come back with it, their edit
times as they were, are met only in the whole list. Not sooner than search lists them (`write.SEARCH_LAG_S`
after the change: a sweep before would not meet them, and would take the note off),
nor than `full_interval_s` after the last sweep, and
longer after sweeps that failed (`_note_due`): rows that go on every tick do not
have the whole list read on every tick.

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
from collections.abc import Callable, Container
from dataclasses import dataclass, field
from datetime import datetime

from trove import db, sources
from trove.errors import TroveError
from trove.notion import (
    GONE,
    STOPPED,
    TOKEN_REFUSED,
    NotionClient,
    NotionHTTPError,
    NotionIncomplete,
    NotionUnavailable,
    PageRefusals,
    RateLimited,
    ResultLimit,
    token_refused,
)
from trove.settings import Settings, Source
from trove.sync import passes, relations, write
from trove.sync.idle_ends import Attempt, IdleEnds
from trove.sync.pages import (
    EditTimeRefused,
    edited_at,
    flagged_gone,
    parent_page,
    refused,
    seen_of,
    under_held,
)
from trove.sync.write import RunCounters

log = logging.getLogger("trove.sync.outside")

# The longest wait after a failed sweep while none has passed yet: the pages are not
# read at all till one does.
FIRST_SWEEP_MAX_S = 3600
# The sweeps in a row `_sweep_due` reads at most: as many doublings take
# `full_interval_s` past a day.
_ROW_MAX = 24


def outside_pass(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    source: Source,
    now: str,
    ends: IdleEnds | None = None,
) -> RunCounters:
    """Read the pages outside databases edited since the mark, or, once a day, all
    of them and those that went; `now` is the start of the pass.

    Recorded as a full pass when it sweeps, one that became a sweep on the way too,
    else as an incremental one; an exception partway, in either search, is recorded
    and raised again, the marks left where they were. A sweep whose two searches did
    not meet, or that left held pages unread and brought none of them (`_read_held`),
    moves `success_at` alone, why in `full_error` and the journal. The end
    of one that wrote nothing is left to `ends`, as in `passes.incremental_pass`.
    """
    # The notes that a sweep is needed (`write.sweep_needed`) that the whole list read
    # here meets.
    noted = write.sweep_needed(conn, now)
    sweep = _sweep_due(conn, settings, source, now) or (
        noted is not None and _note_due(conn, settings, source, now))
    since: datetime | None = None
    if not sweep:
        try:
            since = datetime.fromisoformat(
                passes.read_since(conn, client, source, settings.sync.overlap_s, now))
        except passes.NoBaseline:
            # No sweep has passed yet and the last failed: nothing to read from
            # until the next is due (`_sweep_due`). Its error stays in full_error, and is
            # this tick's failure too: the pages are not read.
            raise NoSweepYet(conn, source, settings.host.token_env) from None
    write.ensure_source(conn, source, None)
    attempt = Attempt(conn, ends or IdleEnds(conn), source.name, now)
    if sweep:
        attempt.begin("full")
    else:
        attempt.begin_after(settings.sync.stale_after_minutes)
    counters = RunCounters()
    before = client.stats()

    def finish(error: str | None, newest_read: bool = False) -> None:
        if sweep:
            # What came back is met once the whole list is read, one with a gap too:
            # the pages in it are asked about by id, and a sweep again would leave the
            # same gap. A sweep that failed on its way may not have met them: the note
            # stays for the next.
            if error is None or newest_read:
                write.swept(conn, noted, now)
            passes.finish_pass(conn, client, settings, source, now, counters, before, error,
                               attempt_failed=not newest_read, newest_read=newest_read)
        else:
            passes.finish_incremental(conn, client, source, now, counters, before, error,
                                      attempt)

    try:
        met = _Met()
        gap: str | None = None
        first = _read(conn, client, settings, source, now, counters, met, attempt, until=since)
        if first.cut:
            if not sweep:
                # Short of the mark: the edits between are unread. A sweep from here on,
                # and the attempt is one.
                sweep = True
                attempt.begin("full")
            second = _read(conn, client, settings, source, now, counters, met, attempt,
                           until=first.last, oldest_first=True)
            gap = _gap(first, second)
        trash = _Trash(conn, client, source, met, settings.sync.gone_check_max)
        unread = _write_held(conn, client, settings, source, now, counters, met, trash, attempt)
        if sweep:
            candidates = write.live_ids(conn, source) - met.outside - met.held.keys()
            sent = client.stats().requests
            asked_at = client.received_at() or now  # before the first of the reads
            read: dict[str, dict] = {}
            passes.mark_confirmed_gone(
                conn, client, settings, source, candidates, now, max(trash.left, 0),
                counters, read=read,
            )
            met.seen.update(read)
            met.by_id.update(read)
            met.read_at.update(dict.fromkeys(read, asked_at))
            trash.left -= client.stats().requests - sent  # one budget for both
            trash.forget()  # the reads by id may have found a page above in the trash
        # `trash` reads by id what it has not seen, and adds it: a copy is walked.
        # A page the sweep read live by id (`by_id`) stands under none, so none
        # it counted refuted is marked gone here.
        under = {i for i, seen in list(met.seen.items())
                 if not flagged_gone(seen) and trash.under(i)}
        if under:
            attempt.begin()
        counters.pages_gone += _mark_under(conn, source, met, under, now)
    except BaseException as exc:
        finish(passes.describe(exc))
        raise
    # Why a sweep is not whole; the pages left unread first, for `_read_list`.
    short = [why for why in (unread if sweep else None, gap) if why is not None]
    if not short:
        finish(None)
    else:
        finish(passes.describe(NotionIncomplete("; ".join(short))), newest_read=True)
    return counters


def _mark_under(
    conn: sqlite3.Connection, source: Source, met: _Met, under: set[str], now: str
) -> int:
    """Mark gone the pages of `under`, those the pass read under a page in the trash; how
    many were. One the daemon has written since, or that stands under a page it has (a
    page taken out from under the trash, one above it restored), stays as it is: what the
    pass read is older than the row. It may be gone all the same, so the next pass sweeps."""
    with db.locked(conn):  # no write of the daemon between the check and the marks
        written = {i: at for i in under if (at := _written_since(conn, met, i)) is not None}
        count = write.mark_gone(conn, source, under - written.keys(), now)
        if written:
            with write.transaction(conn):
                write.note_sweep(conn, max(written.values()))
    return count


def _written_since(conn: sqlite3.Connection, met: _Met, page_id: str) -> str | None:
    """When the answer came that a live row of the page, or of one above it up to the one
    in the trash, was made from, if later than the pass read that page."""
    above: str | None = page_id
    passed: set[str] = set()
    while above is not None and above not in passed:
        passed.add(above)
        seen = met.seen.get(above)
        if seen is None:
            return None
        row = conn.execute(
            "SELECT fetched_at FROM pages WHERE id = ? AND gone_at IS NULL", (above,)
        ).fetchone()
        if row is not None and write.read_later(row[0], met.read_at[above]):
            return row[0]
        above = None if flagged_gone(seen) else parent_page(seen)
    return None


class NoSweepYet(TroveError):
    """The pages outside databases have nothing to read from: no sweep has passed
    yet, and the last failed. Raised by a pass that waits for the next sweep, which
    asks nothing of Notion and records nothing: the failure is the last sweep's. `advice`:
    what to do where that is a token Notion still does not accept (`notion.advised`);
    `token_env` as there."""

    def __init__(self, conn: sqlite3.Connection, source: Source,
                 token_env: str | None) -> None:
        row = conn.execute(
            "SELECT full_error FROM sync_state WHERE collection = ?", (source.name,)
        ).fetchone()
        why = f": {row[0]}" if row and row[0] else ""
        super().__init__(f"{source.name}: no sweep has passed yet, the next is not due"
                         f" yet; the last failed{why}")
        refused = TOKEN_REFUSED in why and not db.gone_well_since(conn, TOKEN_REFUSED)
        self.advice = token_refused(token_env) if refused else None


def _sweep_due(conn: sqlite3.Connection, settings: Settings, source: Source, now: str) -> bool:
    """A day after the last sweep that read the list, whole or not: one that was not
    whole leaves `full_success_at` and shows in `full_error`, and is not tried on every
    tick (it costs a whole listing each time). A sweep that failed on its way for a
    cause of the moment (the network, 5xx, 429, a stop: `_passing`) read no list: the next
    is due `full_interval_s` after it, as a full pass of a database is, and twice as long
    after each one before it in a row that the network, 5xx or 429 broke, up to a day
    or `full_interval_s`, the longer (`_backed_off`): a stop breaks the row.
    While no sweep has passed yet (no mark to read the pages from, `passes.read_since`),
    the pages are not read at all: a sweep that failed for any cause, a refusal too,
    is tried again the same way, up to `FIRST_SWEEP_MAX_S` in place of a day.

    The last sweep is the last written to the journal (its `full_success_at`
    once the journal has dropped it), not the one stamped latest. Stamped after
    `now`, it ran while the clock was ahead: when is not known, and a sweep is
    due; that one is the last after it, and the time counts from it."""
    rows = _sweeps(conn, source)
    if not rows or rows[0][0] is None:
        return True
    started, ok, error = rows[0]
    if not ok and passes.success_mark(conn, source, now) is None:
        wait = _backed_off(settings.sync.full_interval_s, rows, FIRST_SWEEP_MAX_S,
                           lambda _error: True)
    elif not ok and _passing(error):
        wait = _backed_off(settings.sync.full_interval_s, rows, db.SWEEP_S, _passing)
    else:
        wait = db.SWEEP_S
    return _waited(started, wait, now)


def _note_due(conn: sqlite3.Connection, settings: Settings, source: Source, now: str) -> bool:
    """Whether a note that a sweep is needed (`write.sweep_needed`) may have one now:
    `full_interval_s` after the last sweep, when it read the list (whole or with a gap,
    `_read_list`). Each sweep reads the whole list, so rows that go on every tick do
    not have one on every tick: the note waits. After a sweep that failed, or that left
    held pages unread and brought none of them (`_read_held`), the wait is
    doubled for each such one before it in a row, whatever the cause, up to
    a day (`_backed_off`): a note is no cause to read the list on every tick while
    Notion refuses it, or pages of it for as long as it does. A stop ends the row."""
    rows = _sweeps(conn, source)
    if not rows or rows[0][0] is None:
        return True
    interval = settings.sync.full_interval_s
    if rows[0][1] or _read_list(rows[0][2]):
        wait = interval
    else:
        wait = _backed_off(interval, rows, db.SWEEP_S, lambda error: not _read_list(error))
    return _waited(rows[0][0], wait, now)


def _sweeps(conn: sqlite3.Connection, source: Source) -> list[tuple[str, int, str | None]]:
    """The last sweeps, the latest first: when each started, whether it passed, and its
    error; once the journal has dropped them all, the last that passed, from the state."""
    return conn.execute(
        "SELECT started_at, ok, error FROM sync_runs WHERE collection = ? AND kind = 'full'"
        " ORDER BY id DESC LIMIT ?",
        (source.name, _ROW_MAX),
    ).fetchall() or conn.execute(
        "SELECT full_success_at, 1, NULL FROM sync_state WHERE collection = ?", (source.name,)
    ).fetchall()


def list_read_at(conn: sqlite3.Connection, source: Source) -> str | None:
    """When the last sweep that read the whole list (`_read_list`) began; None when there is
    none among the last ones: the next that is due reads it whatever was written since."""
    return next((started for started, ok, error in _sweeps(conn, source)
                 if started is not None and (ok or _read_list(error))), None)


def _waited(started: str, wait: float, now: str) -> bool:
    """Whether `wait` has passed since `started`; when `started` is after `now`, the
    clock was ahead, and when is not known: it has."""
    elapsed = (datetime.fromisoformat(now) - datetime.fromisoformat(started)).total_seconds()
    return elapsed >= wait or elapsed < 0


def _read_list(error: str | None) -> bool:
    """Whether a sweep that recorded `error` read the list: it passed, or its two
    searches did not meet (`_gap`) and nothing else was wrong with it: not one that left
    held pages unread and brought none, which another sweep soon would not either."""
    return error is None or error.startswith(_GAP)


def _backed_off(
    interval_s: float, rows: list[tuple[str, int, str | None]], cap_s: float,
    counted: Callable[[str | None], bool],
) -> float:
    """The wait after the sweeps of `rows`, the latest first, the first of them failed:
    `interval_s`, doubled for each sweep before it in a row that failed too for a cause
    `counted` takes, `cap_s` at most, or `interval_s` where that is longer. A stop is no
    failure of Notion's: after one the wait is `interval_s`, and the row ends at one."""
    if rows[0][2] == STOPPED:
        return interval_s
    row = 0
    for _started, ok, error in rows[1:]:
        if ok or error == STOPPED or not counted(error):
            break
        row += 1
    return min(interval_s * 2 ** row, max(interval_s, cap_s))


def _passing(error: str | None) -> bool:
    """Whether a pass ended for a cause of the moment, by the error it recorded: the
    network, 5xx, 429, or a stop of the process (with a restart every day, a sweep a
    day after a stop would never come)."""
    return error is not None and (
        error == STOPPED or error.startswith((NotionUnavailable.PREFIX, RateLimited.PREFIX)))


@dataclass
class _Met:
    """The pages a pass has met, over both its searches."""

    all: set[str] = field(default_factory=set)
    # Those of them that are live and outside databases.
    outside: set[str] = field(default_factory=set)
    # What the pass read of each page outside databases, listed or by id: its
    # deletion flags and parent, of one that is no page now too (`passes.no_page_now`).
    seen: dict[str, dict] = field(default_factory=dict)
    # When the answer each of `seen` was read from came, or a time before it.
    read_at: dict[str, str] = field(default_factory=dict)
    # Those of `seen` read by id, not as search listed them.
    by_id: set[str] = field(default_factory=set)
    # The live ones met under a page marked gone, held to the end of the reads:
    # the page, when it was fetched, and why its edit time cannot be read.
    held: dict[str, tuple[dict, str, EditTimeRefused | None]] = field(default_factory=dict)


class _Trash:
    """Whether a page is in the trash, or under a page that is, by what the pass
    read (`met.seen`): a page it did not read is read by id when it is marked gone,
    at most once a pass; one live in the database is not in the trash. None: not
    known. Notion serves a page under one in the trash in the trash too, so a page
    read by id out of it (`met.by_id`) stands under none: what is above it is not
    read.

    The reads by id share the sweep's `gone_check_max` (`left`), the read of a page
    as a block (`passes.no_page_now`) too; past it a page not read is not known. A
    read refused for the page alone leaves that page not known; one that fails for a
    reason not the page's own (5xx, the network, 429, 401, refusals alike in a row, as
    `PageRefusals` tells) leaves every page not
    read after it in the pass not known too, with no request."""

    def __init__(self, conn: sqlite3.Connection, client: NotionClient, source: Source,
                 met: _Met, left: int) -> None:
        self._conn, self._client = conn, client
        self._seen, self._by_id, self._read_at = met.seen, met.by_id, met.read_at
        self.left = left
        self._stopped = False
        self._refusals = PageRefusals(passes.live_page_probe(conn, client, source))
        self._known: dict[str, bool | None] = {}

    def forget(self) -> None:
        """Answer again from `seen`, which has grown: what was known stays read."""
        self._known = {}

    def under(self, page_id: str) -> bool | None:
        """Whether a page of `seen` stands under a page in the trash, at any depth."""
        seen = self._seen.get(page_id)
        if seen is None or (page_id in self._by_id and not flagged_gone(seen)):
            return False
        parent = parent_page(seen)
        return False if parent is None else self.trashed(parent)

    def trashed(self, page_id: str) -> bool | None:
        if page_id in self._known:
            return self._known[page_id]
        self._known[page_id] = False  # a loop of parents ends here
        if page_id not in self._seen:
            if not _marked_gone(self._conn, page_id):
                return False
            asked_at = self._client.received_at() or ""
            found = self._read(page_id)
            if found is None:
                self._known[page_id] = None
                return None
            self._seen[page_id] = found
            self._read_at[page_id] = asked_at
            self._by_id.add(page_id)
        known = flagged_gone(self._seen[page_id]) or self.under(page_id)
        self._known[page_id] = known
        return known

    def _read(self, page_id: str) -> dict | None:
        """What a read by id tells (`seen_of`), of one that is no page now too
        (`passes.no_page_now`): one that is a database is in the trash where the
        database is, one gone is not. None when it tells nothing."""
        if self._stopped or self.left <= 0:
            return None
        told = passes.read_by_id(self._client, page_id, self._refusals)
        self.left -= told.cost
        self._stopped = told.failed
        return told.went if told.page is None else seen_of(told.page)


def _write_held(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    source: Source,
    now: str,
    counters: RunCounters,
    met: _Met,
    trash: _Trash,
    attempt: Attempt,
) -> str | None:
    """Write the held pages whose page above is not in the trash after all; the
    others stay held, and those of them that are live are marked gone with the rest.
    Of a page whose page above is not known to be there or not, its own read by id tells
    (`_read_held`, whose answer this gives)."""
    answer = passes.Answer(conn, source, now, settings.keeps_bodies(source), counters, attempt)
    unknown = []
    for page_id, (page, fetched_at, refusal) in list(met.held.items()):
        under = trash.under(page_id)
        if under is None:
            unknown.append(page_id)
        if under is not False:
            continue
        del met.held[page_id]
        _take(conn, client, settings, source, counters, met, answer, page, fetched_at, refusal)
    unread = _read_held(conn, client, settings, source, now, counters, met, unknown, answer)
    answer.write()
    return unread


# The most held pages a pass reads by id. Not `gone_check_max`, which bounds the reads that
# confirm deletions and may be 0: a page left out here is in no answer.
HELD_READS_MAX = 25
# How the reason begins that a sweep brought none of the held pages left (`_read_held`).
_UNREAD = "new or edited pages are not read, for neither they nor the page above can be read by id"


def _read_held(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    source: Source,
    now: str,
    counters: RunCounters,
    met: _Met,
    unknown: list[str],
    answer: passes.Answer,
) -> str | None:
    """Read by id the held pages of `unknown`, not known to be under a page in the trash
    or not, and take the live ones: Notion serves a page under one in the trash in the
    trash too, so none of them is. Only a page the database does not hold as it came, and
    not one marked gone there: what is not known brings nothing back.

    A page Notion answers with a 5xx keeps none after it from being read, for it may do so
    for good, up to `passes.UNSERVED_MAX` of them; 429, the network or a refusal of every page
    ends the reads. So a page served again comes with the next sweep, for as long as fewer
    than that many are not served, no more than `HELD_READS_MAX` are to be read, and nothing
    ends the reads; else when its turn comes (`passes.in_turn`), which may take any time.

    Where Notion fails, or past either limit, the pages left are in no answer and no
    pass between sweeps will list them again: the next pass due for it sweeps
    (`write.note_sweep`). Not for a page Notion refuses for itself, which would have the
    whole list read again and again for as long as it does: that one is said.

    Then too the pages left may be such as no sweep brings, for as long as Notion does not
    give them: when none of those read gave a row to write, the answer is why, and a sweep
    that hears it is not whole, so the next waits twice as long (`_note_due`). A read alone
    is no page brought: one in the trash, or with no edit time, gives no row in any sweep.
    None when nothing was left, or a row was given: the next sweep brings more."""
    limit = settings.sync.relation_page_limit
    todo = []
    for page_id in unknown:
        page, _fetched_at, refusal = met.held[page_id]
        if _marked_gone(conn, page_id):
            continue
        if refusal is not None:
            refused(refusal, counters)
        elif not write.unchanged(conn, source, page, relations.listed_version(page), limit):
            todo.append(page_id)
    refusals = PageRefusals(passes.live_page_probe(conn, client, source))
    rows = len(answer.rows)
    failed_at, unserved = None, 0
    for n, page_id in enumerate(passes.in_turn(todo, now)):
        told = passes.read_by_id(client, page_id, refusals) if n < HELD_READS_MAX else None
        fetched_at = client.received_at() or now
        if told is None or told.failed:
            failed_at = failed_at or fetched_at
            if told is None or not told.unserved:
                break
            unserved += 1
            if unserved == passes.UNSERVED_MAX:
                break
            continue
        if told.refused is not None:
            log.warning("%s: %s: page %s is not read, nor is the page above it: %s",
                        source.name, now, page_id, told.refused)
            continue
        del met.held[page_id]
        now_read = told.page
        met.seen[page_id] = seen_of(now_read) if now_read is not None else told.went or {}
        met.read_at[page_id] = fetched_at
        met.by_id.add(page_id)
        if now_read is None or flagged_gone(now_read) or not _outside(now_read):
            continue
        refusal = None
        try:
            edited_at(now_read)
        except EditTimeRefused as exc:
            refusal = exc
        _take(conn, client, settings, source, counters, met, answer, now_read, fetched_at,
              refusal)
    if failed_at is None:
        return None
    with write.transaction(conn):
        write.note_sweep(conn, failed_at)
    if len(answer.rows) > rows:
        return None
    left = [i for i in todo if i in met.held]
    return f"{_UNREAD}: {len(left)}, {min(left)} among them"


@dataclass
class _Search:
    """How a search went: the last edit time it gave, whether its edit times came in
    order, and what ended it: the result limit (`cut`), a page past the time it was to
    go to (`past`), or neither, the end of the list."""

    last: datetime | None = None
    ordered: bool = True
    cut: bool = False
    past: bool = False


# How the reason of each gap (`_gap`) begins, and the error of a sweep with one.
_CUT = "cut at the result limit"
_GAP = str(NotionIncomplete(_CUT))


def _gap(first: _Search, second: _Search) -> str | None:
    """What two searches from both ends left unread; None when they met: the second
    gave pages of the edit time the first ended at, and went past it. That time itself
    is no proof, for the first may have left pages of it out, and neither is the end of
    the second search: the pages newer than that time were to come before it. Nor is any
    time of a search whose pages did not come in order. One that went past that time and
    gave no page of it does not tell either: the page the first ended at may have been
    changed between the two, or been left out, and others with it."""
    if first.last is None or not first.ordered or not second.ordered:
        return f"{_CUT}, its pages not in the order of last_edited_time"
    if second.past:
        if second.last == first.last:
            return None
        return (
            f"{_CUT}, and the search from the other end gave none of the "
            f"pages last edited at {db.stamp(first.last)}, where the first ended: they may have "
            "been changed between the two, so whether the two met is not known"
        )
    since = db.stamp(second.last) if second.last is not None else "the first edit"
    if not second.cut:
        return (
            f"{_CUT}, and the search from the other end ended before the two "
            f"met: pages last edited from {since} to {db.stamp(first.last)} may be unread"
        )
    return (
        f"{_CUT} from both ends, the pages last edited between "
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
    attempt: Attempt,
    *,
    until: datetime | None,
    oldest_first: bool = False,
) -> _Search:
    """Write the pages outside databases one search lists, as far as the edit time
    `until` when given, the pages of that time too; those met go into `met`, and one
    that is there already is passed by."""
    search = _Search()
    # Written an answer at a time, as a pass over a collection writes its listing.
    answer = passes.Answer(conn, source, now, settings.keeps_bodies(source), counters, attempt)
    pages = answer.read(client.iter_search_pages(oldest_first=oldest_first))
    refusals = PageRefusals(passes.live_page_probe(conn, client, source))
    gone = db.gone(conn)
    synced = {s.data_source_id for s in sources.known(conn, settings)
              if not sources.is_pages(s) and s.name not in gone}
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
                if exc.status in GONE:
                    refusals.read()
                    continue  # gone between the search and the read
                if not refusals.for_the_page(exc, found["id"]):
                    raise
                # Refused for the page itself, and on every read: the pages after
                # it are read all the same. It is passed over, and said. Not asked
                # whether it is a database now (`passes.no_page_now`), a request that
                # changes nothing here: not met, it is a candidate of the sweep's
                # check by id, which asks.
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
        if not _outside(page):
            continue  # a page of a data source is its collection's
        met.seen[page["id"]] = seen_of(page)
        met.read_at[page["id"]] = fetched_at
        if not listed:
            met.by_id.add(page["id"])
        if flagged_gone(page) or _of_a_wiki(conn, page, synced):
            continue
        parent = parent_page(page)
        if parent is not None and parent not in met.outside and _marked_gone(conn, parent):
            met.held[page["id"]] = (page, fetched_at, refusal)  # `_write_held` decides
            continue
        _take(conn, client, settings, source, counters, met, answer, page, fetched_at, refusal)


def _take(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    source: Source,
    counters: RunCounters,
    met: _Met,
    answer: passes.Answer,
    page: dict,
    fetched_at: str,
    refusal: EditTimeRefused | None,
) -> None:
    """A live page outside databases: met, and gathered into `answer` unless the
    collection holds it as it is."""
    met.outside.add(page["id"])
    if refusal is not None:
        refused(refusal, counters)
        return
    version = relations.listed_version(page)
    if write.unchanged(conn, source, page, version, settings.sync.relation_page_limit):
        return
    answer.rows.append(
        relations.row_of(client, page, fetched_at, settings.sync.relation_page_limit, version))


def _outside(page: dict) -> bool:
    """Whether the page's parent is no data source or database."""
    return (page.get("parent") or {}).get("type") in write.ELSEWHERE


def _of_a_wiki(conn: sqlite3.Connection, page: dict, synced: Container[str]) -> bool:
    """Whether a collection of `synced` data sources holds the page, whose parent is no
    data source, live where Notion has it now: a page under a row of a wiki database. One
    moved since, a row of any database put under a page, is one of the pages. `synced`
    leaves out the data sources confirmed gone alone: while Notion refuses the wiki (403,
    or 404 for one of [[sources]], never confirmed), the page is answered as its rows are,
    and is not taken to the pages and back, its body read anew, with each refusal."""
    row = conn.execute(
        "SELECT data_source_id, parent_json FROM pages WHERE id = ? AND gone_at IS NULL",
        (page["id"],),
    ).fetchone()
    return row is not None and row[0] in synced and under_held(page, row[1])


def _marked_gone(conn: sqlite3.Connection, page_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM pages WHERE id = ? AND gone_at IS NOT NULL", (page_id,)
    ).fetchone() is not None
