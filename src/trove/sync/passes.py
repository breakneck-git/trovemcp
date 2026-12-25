"""Passes over one collection.

A full pass lists the whole collection, writes the pages of each listing answer
in one transaction (`Answer`) and only then — after a listing that came back whole
and without an error — reads the pages it did not see by id and marks gone those
Notion confirms deleted: a page missing because of a failure cannot be told from a
deleted one, so a failed pass marks nothing. One it finds moved to another collection
the sync reads goes there with what was read (`_Checked.moved`).

A windowed collection is listed only from the start of its window, rows
without the window's date included; older rows are cut without `gone_at`, and only
rows inside the window can be marked gone.

Every full pass reads the schema first. A windowed collection whose window
field is gone or no longer a date is not listed at all: nothing is cut or marked
gone and the window stands still until the field is back.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo

from trove import db, sources
from trove.errors import TroveError
from trove.notion import (
    CLOCK_AHEAD_OK_S,
    GONE,
    REFUSED,
    NotionClient,
    NotionHTTPError,
    NotionIncomplete,
    NotionUnavailable,
    PageRefusals,
    RateLimited,
    RequestStats,
    SourceInTrash,
    Stopped,
    refused_for_the_page,
)
from trove.schema_map import WINDOW_FIELD_GONE, WINDOW_FIELD_RETYPED
from trove.settings import EDIT_TIME_STEP_S, Settings, Source, bare, zone_of
from trove.sync import body_queue, relations, write
from trove.sync.idle_ends import Attempt, IdleEnds
from trove.sync.pages import (
    EditTimeRefused,
    before_window,
    database_now,
    edited_at,
    flagged_gone,
    refused,
    seen_of,
)
from trove.sync.write import RunCounters
from trove.version import page_version

log = logging.getLogger("trove.sync.passes")


def _before(moment: str | datetime, span: timedelta) -> str:
    """`span` before `moment`, in the database's time format."""
    if isinstance(moment, str):
        moment = datetime.fromisoformat(moment)
    return db.stamp(moment.astimezone(UTC) - span)


def window_start(now: datetime, tz: tzinfo, days: int) -> datetime:
    """Local midnight of today in `tz`, `days` days back: today's unfinished day is in.

    The zone is the configured one, never the host's.
    """
    midnight = now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight - timedelta(days=days)


def window_filter(field_id: str, start: datetime) -> dict:
    """The window as a query filter: the date from `start` on, or no date at all."""
    return {
        "or": [
            {"property": field_id, "date": {"on_or_after": start.isoformat()}},
            {"property": field_id, "date": {"is_empty": True}},
        ]
    }


def refresh_schema(
    conn: sqlite3.Connection, client: NotionClient, source: Source, now: str
) -> bool:
    """Read the data source's schema and keep it, its title too; whether its
    properties changed. A failed read keeps the title stored before.

    One that says the data source is in the trash is a refusal (`SourceInTrash`): its
    rows are a 404, so an answer taken for a success would clear the mark they set."""
    try:
        schema = client.get_data_source(source.data_source_id)
        if schema.get("in_trash") is True:
            raise SourceInTrash()
    except NotionHTTPError as exc:
        _mark_source(conn, source, exc)
        raise
    _mark_source(conn, source, None)
    write.ensure_source(conn, source, title_text(schema))
    return write.store_schema(conn, source, schema, now)


def schema_read_again(conn: sqlite3.Connection, client: NotionClient, source: Source) -> bool:
    """The schema of a data source a write just changed, read again into the
    database at once, so that describe gives its hash before the next pass:
    whether it was. A read that fails leaves it to that pass."""
    try:
        refresh_schema(conn, client, source, db.utc_now())
    except (NotionHTTPError, NotionUnavailable, NotionIncomplete, RateLimited, Stopped):
        return False
    return True


def title_text(schema: dict) -> str:
    """The data source's title as plain text; an untitled one is ""."""
    return "".join(part.get("plain_text") or "" for part in schema.get("title") or [])


def _mark_source(
    conn: sqlite3.Connection, source: Source, refused: NotionHTTPError | None
) -> None:
    """Keep what the data source itself answered, GET or query: a refusal
    (`REFUSED`) marks it, a 404 removed or unshared and a 403 refused for now, and a
    successful answer clears the mark. Any other refusal says nothing of the data
    source and leaves the mark as it is."""
    if refused is None:
        write.record_source_http(conn, source.name, None)
    elif refused.status in REFUSED:
        write.record_source_http(conn, source.name, refused.status)


def _query(
    conn: sqlite3.Connection, client: NotionClient, source: Source, flt: dict | None
) -> Iterator[tuple[int, str, dict]]:
    """`client.iter_query_at`, keeping the data source's mark by the query's answers.

    The mark is cleared once, by the first answer that came back; an empty
    listing clears it when it ends. A data source confirmed gone is no longer then.
    """
    pages = client.iter_query_at(source.data_source_id, filter=flt)
    answered = False

    def clear() -> None:
        _mark_source(conn, source, None)
        write.forget_gone(conn, source.data_source_id)

    while True:
        try:
            item = next(pages)
        except StopIteration:
            break
        except NotionHTTPError as exc:
            _mark_source(conn, source, exc)
            raise
        if not answered:
            clear()
            answered = True
        yield item
    if not answered:
        clear()


class Answer:
    """The pages of one listing answer, gathered whole before any is written, then
    written in one transaction (`write.upsert_pages`): no request while it is open,
    and an interrupt while the answer is gathered leaves none of it."""

    def __init__(self, conn: sqlite3.Connection, source: Source, now: str,
                 keep_body: bool, counters: RunCounters, attempt: Attempt | None = None) -> None:
        self._conn, self._source, self._now = conn, source, now
        self._attempt = attempt
        self._keep_body, self._counters = keep_body, counters
        self._seq: int | None = None
        self.rows: list[write.Row] = []

    def read(self, items: Iterator[tuple[int, str, dict]]) -> Iterator[tuple[int, str, dict]]:
        """The items of a listing, `(seq, ...)`, as they come; the answer gathered so
        far is written when an item of the next request comes, when the listing ends,
        and before a failure of the listing, which comes only after a whole answer.
        Not when the reader stops early: it calls `write` itself."""
        while True:
            try:
                item = next(items)
            except StopIteration:
                break
            except Exception:
                self.write()  # the listing's failure, not a write's: that one is not tried again
                raise
            if item[0] != self._seq:
                self.write()
                self._seq = item[0]
            yield item
        self.write()

    def write(self) -> None:
        """Write what is gathered, but for the pages stored as they came, and begin
        anew. The attempt, where one was given, is recorded to begin before that."""
        if self.rows and self._attempt is not None:
            self._attempt.begin()
        results = write.upsert_pages(self._conn, self._source, self.rows, self._now,
                                     keep_body=self._keep_body, skip_equal=True)
        self._counters.pages_upserted += sum(result.changed for result in results)
        self.rows = []


def window_usable(schema: dict, field_id: str) -> str | None:
    """None when the window field is in the schema as a date; else why it cannot cut.

    Ids are compared as they are: settings hold them in the API's encoded form,
    the form the filter and the window's cut look them up by.
    """
    for prop in (schema.get("properties") or {}).values():
        if isinstance(prop, dict) and prop.get("id") == field_id:
            return None if prop.get("type") == "date" else WINDOW_FIELD_RETYPED
    return WINDOW_FIELD_GONE


def incremental_filter(
    source: Source, schema: dict, since: str, start: datetime | None
) -> dict:
    """The query filter of an incremental pass: pages edited from `since` on.

    A windowed collection also asks for its window from `start`, which the
    caller takes from the same window as the full pass; when the window field
    cannot be filtered on, only the edit time is asked for.
    """
    edited = {"timestamp": "last_edited_time", "last_edited_time": {"on_or_after": since}}
    if source.window_field is None:
        return edited
    if start is None:
        raise ValueError(f"{source.name} is windowed: the window's start is required")
    if window_usable(schema, source.window_field) is not None:
        return edited
    return {"and": [edited, window_filter(source.window_field, start)]}


class _WindowUnusable(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


_Window = tuple[str, datetime, tzinfo]


def window_of(settings: Settings, source: Source, now: str) -> _Window | None:
    """The window's date field, start and zone; None for a collection kept whole."""
    if source.window_field is None or source.window_days is None:
        return None
    tz = zone_of(settings.sync.timezone)
    start = window_start(datetime.fromisoformat(now), tz, source.window_days)
    return source.window_field, start, tz


def windows_of(conn: sqlite3.Connection, settings: Settings, now: str) -> dict[str, _Window]:
    """The window of each windowed collection by name, as of `now`."""
    return {
        s.name: w
        for s in sources.known(conn, settings)
        if (w := window_of(settings, s, now)) is not None
    }


@dataclass
class FullCounters(RunCounters):
    """The counters of a full pass, and why its window could not cut, if so: such a
    pass ends without an error, and has listed nothing or not to the end."""

    window_unusable: str | None = None


def full_pass(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    source: Source,
    now: str,
) -> FullCounters:
    """Read the schema, list the whole collection and write it; `now` is the
    start of the pass.

    An exception partway, an interrupt included, is recorded (attempt,
    `full_error`, a failed run) and raised again; what was read before it stays
    written, `gone_at` is untouched. A window field that cannot cut is no
    exception: the pass stops before listing, or where Notion refused the
    filter, records the reason as `full_error` alone and returns it
    (`FullCounters.window_unusable`).
    """
    write.ensure_source(conn, source, None)
    write.begin_attempt(conn, source.name, "full", now)
    counters = FullCounters()
    before = client.stats()
    error: str | None
    try:
        refresh_schema(conn, client, source, now)
        window = window_of(settings, source, now)
        if window is not None:
            _check_window(conn, source, window[0])
        try:
            seen = _list(conn, client, settings, source, now, window, counters)
        except NotionHTTPError as exc:
            # A filter on a field that went after the schema was read: read the
            # schema again, and if the field is still fine the error stands.
            if window is None or exc.code != "validation_error":
                raise
            refresh_schema(conn, client, source, now)
            _check_window(conn, source, window[0])
            raise
        if window is not None:
            # Leaving the window is not a deletion. The rows older than it
            # are cut before `live` is taken, so every row left in it is either
            # in the window or without a date: only those meet the listing.
            counters.pages_pruned = write.prune_window(conn, source, *window, now)
        live = {
            row[0]
            for row in conn.execute(
                "SELECT id FROM pages WHERE data_source_id = ? AND gone_at IS NULL",
                (source.data_source_id,),
            )
        }
        mark_confirmed_gone(
            conn, client, settings, source, live - seen, now, settings.sync.gone_check_max,
            counters, window,
        )
    except _WindowUnusable as exc:
        # Not a failure to reach Notion: the attempt stays clean, the full pass
        # did not run.
        error, attempt_failed = exc.reason, False
        counters.window_unusable = exc.reason
    except BaseException as exc:
        # BaseException too: an interrupted pass must not be left looking clean,
        # since the attempt row holds the outcome of the attempt before it.
        finish_pass(conn, client, settings, source, now, counters, before, describe(exc))
        raise
    else:
        error, attempt_failed = None, True
    try:
        finish_pass(conn, client, settings, source, now, counters, before, error, attempt_failed)
    except BaseException as exc:
        # An end that committed stands, though the process was interrupted
        # right after it; one rolled back makes the pass a failure.
        if not _full_ended(conn, source, now):
            finish_pass(conn, client, settings, source, now, counters, before, describe(exc))
        raise
    write.prune_runs(conn, _before(now, timedelta(days=settings.sync.runs_keep_days)))
    return counters


def describe(exc: BaseException) -> str:
    """An exception as the attempt and the journal record it. Ours say what went
    wrong in their text; any other is named by its type too: a KeyError's text
    alone is the missing key."""
    text = str(exc)
    if isinstance(exc, TroveError):
        return text or type(exc).__name__
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


class NoBaseline(Exception):
    """No pass of the collection has succeeded yet, or none at a time before this
    one (the clock went back): an incremental pass has no edit time to ask from,
    and the caller runs a full pass instead."""

    def __init__(self, collection: str) -> None:
        super().__init__(f"{collection}: no successful pass yet")
        self.collection = collection


def incremental_pass(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    source: Source,
    started_at: str,
    *,
    baseline_ok: bool = False,
    ends: IdleEnds | None = None,
) -> RunCounters:
    """List the pages edited since the last successful pass, less the overlap,
    and write them; `started_at` is the start of the pass.

    The bound is the later of `success_at` and `full_success_at`; with neither
    there is NoBaseline and nothing is asked; a mark after the start of the pass
    is not taken (`read_since`). A windowed collection asks only
    for its window, as the full pass does, unless the stored schema says the
    window field cannot be filtered on; a filter Notion refuses as invalid has
    the schema read again and the listing asked once more. Nothing is marked gone and
    no listed page is cut: deletions and the window's cut are the full pass's;
    only a page of the other side of a relation, read by id with its
    date now before the window, is cut on the spot.

    A page written with a changed relation has the pages that left or joined it
    read by id at the end of the pass: Notion moves their side of the relation
    without moving their edit time (`relations.reread_reverse`). A listing
    that fails partway has them read too before its error is raised, since the
    next pass takes the pages already written for repeats. Where they could not be
    read (the database failed, Notion was out of reach or limiting, the sync
    stopped), a page listed again as stored but written after the last pass that
    ended well has every page on the other side of its relations read
    (`relations.sides`), within `reverse_reread_max`.

    `baseline_ok` is the scheduler's word that the pass runs on the base
    interval without a gap and outside a 429 backoff: only then does it write
    `seen_lag_max_s`; otherwise NULL, so catching up never reads as lag.

    Only a pass that read the whole listing moves `success_at`. An exception
    partway is recorded (attempt, a failed run) and raised again; what was
    written before it stays. A pass that changed no page writes no row of its
    own: its counters go to the hour's `incremental_idle` row. The end of one that
    wrote nothing at all is left to `ends`, which records it with others; without it,
    it is recorded at once. That the attempt began is recorded before the first rows
    are written, and not at all where there are none, but after a long silence
    (`Attempt.begin_after`).
    """
    since = read_since(conn, client, source, settings.sync.overlap_s, started_at)
    attempt = Attempt(conn, ends or IdleEnds(conn), source.name, started_at)
    attempt.begin_after(settings.sync.stale_after_minutes)
    counters = RunCounters()
    reverse = _Reverse()
    lag_from = datetime.fromisoformat(started_at) if baseline_ok else None
    before = client.stats()
    try:
        try:
            _incremental_listing(
                conn, client, settings, source, started_at, since, counters, reverse, lag_from,
                attempt,
            )
        except Exception as exc:
            # The pages A written before the failure are stored with their new
            # relation and the next pass takes them for repeats: their other
            # side is read now. Not when Notion is out of reach or
            # limiting, or the sync is stopping — then each B counts as
            # deferred — and not at all when the database itself failed. The
            # error stands.
            if not isinstance(exc, sqlite3.Error):
                _other_side(
                    conn, client, settings, started_at, reverse, counters, attempt,
                    read=not isinstance(exc, (RateLimited, NotionUnavailable, Stopped)),
                )
            raise
        # A's data is read whole by now: a B that fails is deferred, never an
        # error of this pass.
        _other_side(conn, client, settings, started_at, reverse, counters, attempt, read=True)
    except BaseException as exc:
        finish_incremental(
            conn, client, source, started_at, counters, before, describe(exc), attempt
        )
        raise
    try:
        finish_incremental(conn, client, source, started_at, counters, before, None, attempt)
    except BaseException as exc:
        # An end that committed, or is kept to be, stands, though the process was
        # interrupted right after it; one rolled back makes the pass a failure.
        if not _incremental_ended(conn, source, started_at, attempt.ends):
            finish_incremental(
                conn, client, source, started_at, counters, before, describe(exc), attempt
            )
        raise
    return counters


def _incremental_listing(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    source: Source,
    started_at: str,
    since: str,
    counters: RunCounters,
    reverse: _Reverse,
    lag_from: datetime | None,
    attempt: Attempt,
) -> None:
    """List and write the pages edited from `since` on, as incremental_pass says."""
    window = window_of(settings, source, started_at)
    start = window[1] if window is not None else None
    flt = incremental_filter(source, write.stored_schema(conn, source), since, start)
    read_before = counters.pages_read
    try:
        write_listing(
            conn, client, settings, source, started_at, flt, counters,
            repeats=True, reverse=reverse, lag_from=lag_from, attempt=attempt,
        )
    except NotionHTTPError as exc:
        # A window field that went after the schema was read: read it again,
        # and if the field can no longer filter, ask by the edit time alone,
        # once. The same filter again means the error stands.
        if window is None or exc.code != "validation_error":
            raise
        refresh_schema(conn, client, source, started_at)
        again = incremental_filter(source, write.stored_schema(conn, source), since, start)
        if again == flt:
            raise
        # The repeat asks by the edit time alone, which takes in every page the
        # refused query would have listed: those already read are listed again,
        # and counting them twice would make `pages_read` more than the pages
        # there are. What was written stays written; only the count starts over.
        counters.pages_read = read_before
        write_listing(
            conn, client, settings, source, started_at, again, counters,
            repeats=True, reverse=reverse, lag_from=lag_from, attempt=attempt,
        )


def _other_side(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    started_at: str,
    reverse: _Reverse,
    counters: RunCounters,
    attempt: Attempt,
    *,
    read: bool,
) -> None:
    """Read the other side of the relations the pass changed into `counters`: the
    Bs of its own differences first, then, as far as `reverse_reread_max` goes, the
    Bs of the pages it marked (`_Reverse.mark`), found in one look through the
    database."""
    if read and (reverse.pending or reverse.marked):
        attempt.begin()  # what is read is written page by page
    windows = windows_of(conn, settings, started_at)
    then: dict[str, int] = {}
    if read and reverse.marked:
        for page_id, others in relations.sides(conn, reverse.marked).items():
            for b in others:
                then[b] = max(then.get(b, 0), reverse.marked[page_id])
    other_side = relations.reread_reverse(
        conn, client, settings, reverse.pending, reverse.read_at, started_at,
        windows=windows, read=read, then=then,
    )
    counters.rel_reread = other_side.rel_reread
    counters.rel_moved = other_side.rel_moved
    # A page marked but not looked into waits with its Bs, counted once.
    counters.rel_deferred = other_side.rel_deferred + reverse.over + (
        0 if read else len(reverse.marked))
    counters.pages_refused += other_side.pages_refused
    counters.pages_pruned = other_side.pages_pruned


def read_since(
    conn: sqlite3.Connection, client: NotionClient, source: Source, overlap_s: float,
    started_at: str,
) -> str:
    """The incremental pass's lower bound: the later success mark less the overlap, and
    less as much as the host's clock is ahead of Notion's (`NotionClient.clock_ahead_s`).
    The marks are of the host's clock, and stay so; the edits Notion compares the bound
    with are dated by its own. Not by as little as the overlap covers: Notion dates an edit
    by the start of its minute, so what covers it is the overlap past that minute, and no
    more than `CLOCK_AHEAD_OK_S` is left to it.

    A mark after `started_at`, the start of this pass, was taken while the clock
    was ahead: what it read is from an earlier time than it says, and a bound
    from it would skip the edits in between. It is not used; with no other mark
    there is NoBaseline, and the collection is read whole."""
    mark = success_mark(conn, source, started_at)
    if mark is None:
        raise NoBaseline(source.name)
    ahead = client.clock_ahead_s()
    if ahead <= min(CLOCK_AHEAD_OK_S, overlap_s - EDIT_TIME_STEP_S):
        ahead = 0.0
    return _before(mark, timedelta(seconds=overlap_s + ahead))


def success_mark(conn: sqlite3.Connection, source: Source, started_at: str) -> datetime | None:
    """The later of `success_at` and `full_success_at` not after `started_at`: the
    start of the last pass that ended well. None when there is none."""
    row = conn.execute(
        "SELECT success_at, full_success_at FROM sync_state WHERE collection = ?",
        (source.name,),
    ).fetchone()
    start = datetime.fromisoformat(started_at)
    marks = [m for m in (datetime.fromisoformat(mark) for mark in (row or ()) if mark)
             if m <= start]
    return max(marks) if marks else None


def _written_since(
    conn: sqlite3.Connection, page_id: str, mark: datetime | None, now: str
) -> bool:
    """Whether the page was written after `mark` by a pass before the one begun at
    `now`: by a pass that did not end well, or by a write since the last that did."""
    found = conn.execute("SELECT synced_at FROM pages WHERE id = ?", (page_id,)).fetchone()
    if found is None or found["synced_at"] is None:
        return False
    synced = datetime.fromisoformat(found["synced_at"])
    return (mark is None or synced > mark) and synced < datetime.fromisoformat(now)


def finish_incremental(
    conn: sqlite3.Connection,
    client: NotionClient,
    source: Source,
    started_at: str,
    counters: RunCounters,
    before: RequestStats,
    error: str | None,
    attempt: Attempt,
) -> None:
    """Record the end of an incremental pass in one transaction, those kept before it
    first; one that went well and wrote nothing is kept itself (`IdleEnds`)."""
    counters.charge(before, client.stats())
    if error is None and attempt.begun is None:
        attempt.ends.add(source.name, started_at, counters)
        return
    with attempt.ends.recorded():
        if error is None and counters.pages_upserted == 0:
            write.record_idle(conn, source.name, started_at, counters)
            return
        write.record_attempt(conn, source.name, "incremental", started_at, error)
        if error is None:
            write.record_success(conn, source.name, started_at)
        write.write_run(
            conn, "incremental", source.name, started_at, db.utc_now(),
            error is None, error, counters,
        )


def _incremental_ended(conn: sqlite3.Connection, source: Source, started_at: str,
                       ends: IdleEnds) -> bool:
    """Whether the clean end of the incremental pass begun at `started_at` committed, or
    is kept in `ends`.

    Read from the database: an interrupt can land between COMMIT and any flag.
    """
    if ends.holds(source.name, started_at):
        return True
    row = conn.execute(
        "SELECT success_at FROM sync_state WHERE collection = ?", (source.name,)
    ).fetchone()
    return row is not None and row[0] == started_at


def _full_ended(conn: sqlite3.Connection, source: Source, now: str) -> bool:
    """Whether the end of the full pass begun at `now` committed: its journal row is
    there. Not by `full_success_at`, which an end with a window unusable leaves."""
    row = conn.execute(
        "SELECT 1 FROM sync_runs WHERE kind = 'full' AND collection = ? AND started_at = ?",
        (source.name, now),
    ).fetchone()
    return row is not None


def _check_window(conn: sqlite3.Connection, source: Source, field_id: str) -> None:
    """Raise _WindowUnusable when the stored schema says the window cannot cut."""
    reason = window_usable(write.stored_schema(conn, source), field_id)
    if reason is not None:
        raise _WindowUnusable(reason)


def _list(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    source: Source,
    now: str,
    window: _Window | None,
    counters: RunCounters,
) -> set[str]:
    """List the collection, or its window, and write what changed; the ids seen."""
    flt = window_filter(window[0], window[1]) if window is not None else None
    return write_listing(conn, client, settings, source, now, flt, counters, repeats=False)


def write_listing(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    source: Source,
    now: str,
    flt: dict | None,
    counters: RunCounters,
    *,
    repeats: bool,
    reverse: _Reverse | None = None,
    lag_from: datetime | None = None,
    attempt: Attempt | None = None,
) -> set[str]:
    """Write every page the query lists that is not stored as it came
    (`write.upsert_pages`, `skip_equal`); the ids seen.

    With `repeats`, a page stored at the same `version` and `last_edited_time`
    is passed over before that: its cut fields are not read again, and what moves
    neither, the name of a person in it, is not looked at.
    With `reverse`, the request that brought each page is noted, and so are the
    pages on the other side of each relation that changed. With `lag_from`, the
    pass's start, `seen_lag_max_s` takes the largest `lag_from − last_edited_time`
    of the pages listed at a version other than the stored one. `attempt` is recorded
    to begin before the first rows are written; None for a pass that has recorded it.
    """
    seen: set[str] = set()
    schema = write.stored_schema(conn, source) if reverse is not None else {}
    # A collection with no relation has no other side: its pages are not marked.
    mark = success_mark(conn, source, now) if reverse is not None else None
    related = relations.has_relation(schema)
    answer = Answer(conn, source, now, settings.keeps_bodies(source), counters, attempt)
    for seq, fetched_at, page in answer.read(_query(conn, client, source, flt)):
        counters.pages_read += 1
        seen.add(page["id"])
        if reverse is not None:
            reverse.read_at[page["id"]] = max(reverse.read_at.get(page["id"], 0), seq)
        try:
            edited = edited_at(page)
        except EditTimeRefused as exc:
            refused(exc, counters)  # seen all the same: Notion served it live
            continue
        version = relations.listed_version(page)
        if repeats and write.unchanged(
            conn, source, page, version, settings.sync.relation_page_limit
        ):
            if reverse is not None and related and _written_since(conn, page["id"], mark, now):
                # Written by a pass that failed before reading its other side, or
                # since: there is no difference left to show which B moved, so
                # every B of the page is to be read again (`_other_side`).
                reverse.mark(page["id"], seq, settings.sync.reverse_reread_max)
            continue
        if lag_from is not None and _stored_version(conn, page["id"]) != version:
            lag = (lag_from - edited).total_seconds()
            if counters.seen_lag_max_s is None or lag > counters.seen_lag_max_s:
                counters.seen_lag_max_s = lag
        row = relations.row_of(
            client, page, fetched_at, settings.sync.relation_page_limit, version)
        if reverse is not None:
            old, old_cut = _stored(conn, page["id"])
            moved = relations.diff(old, row.props, schema, row.incomplete, old_cut)
            counters.rel_seen += bool(moved)
            for b in moved:
                reverse.pending[b] = max(reverse.pending.get(b, 0), seq)
        answer.rows.append(row)
    return seen


@dataclass
class _Reverse:
    """What an incremental pass gathers for the other side of a relation:
    page B → number of the request that brought the latest A pointing at it,
    each listed page → number of the request that brought it, and each page
    written since the last pass that ended well and listed as stored → number
    of the request that brought it, at most `reverse_reread_max` of them; those
    past it are counted in `over`."""

    pending: dict[str, int] = field(default_factory=dict)
    read_at: dict[str, int] = field(default_factory=dict)
    marked: dict[str, int] = field(default_factory=dict)
    over: int = 0

    def mark(self, page_id: str, seq: int, limit: int) -> None:
        if page_id in self.marked or len(self.marked) < limit:
            self.marked[page_id] = max(self.marked.get(page_id, 0), seq)
        else:
            self.over += 1


def _stored_version(conn: sqlite3.Connection, page_id: str) -> str | None:
    """The page's stored `version`; None for a new page."""
    found = conn.execute("SELECT version FROM pages WHERE id = ?", (page_id,)).fetchone()
    return found["version"] if found is not None else None


def _stored(
    conn: sqlite3.Connection, page_id: str
) -> tuple[dict | None, dict | None]:
    """The page's stored properties and cut fields; (None, None) for a new page."""
    found = conn.execute(
        "SELECT props_json, incomplete_json FROM pages WHERE id = ?", (page_id,)
    ).fetchone()
    if found is None:
        return None, None
    cut = found["incomplete_json"]
    return json.loads(found["props_json"]), json.loads(cut) if cut else None


ELSEWHERE = write.ELSEWHERE


def left_source(page: dict, source: Source, database_id: str | None = None) -> bool | None:
    """Whether the page now lives outside `source`; None if `parent` is unreadable.
    A page outside databases left `pages` when a data source took it in, or a
    database: Notion names the parent of a row of a wiki database by the database.
    A row of a collection left it for a database other than `database_id`, the one
    its data source is in (`relations.database_of`); of a row in that one, or where it is not
    given, such a parent does not tell."""
    parent = page.get("parent")
    if not isinstance(parent, dict):
        return None
    kind = parent.get("type")
    if sources.is_pages(source):
        if kind in ("data_source_id", "database_id"):
            return True
        return False if kind in ELSEWHERE else None
    if kind in ELSEWHERE:
        return True
    if kind == "data_source_id":
        ds_id = parent.get("data_source_id")
        if isinstance(ds_id, str) and ds_id:
            return bare(ds_id) != bare(source.data_source_id)
    if kind == "database_id" and database_id is not None:
        db_id = parent.get("database_id")
        if isinstance(db_id, str) and db_id and bare(db_id) != bare(database_id):
            return True
    return None


@dataclass
class _Checked:
    """What the reads by id found of the pages missing from a listing."""

    gone: list[str] = field(default_factory=list)
    # When the first answer that showed one gone came.
    gone_seen_at: str | None = None
    # Live, but before the window: of their collection, or of the one they moved to.
    left_window: list[str] = field(default_factory=list)
    # Moved to another collection the sync reads, by its name: the rows to write there.
    moved: dict[str, tuple[Source, list[write.Row]]] = field(default_factory=dict)


def mark_confirmed_gone(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    source: Source,
    candidates: set[str],
    now: str,
    limit: int,
    counters: RunCounters,
    window: _Window | None = None,
    read: dict[str, dict] | None = None,
) -> None:
    """Set `gone_at` on the candidates Notion confirms deleted (`_confirmed_gone`),
    counted in `pages_gone`; write those that moved to another collection the sync reads
    into it, counted in `pages_upserted`; and cut the live ones before the window of
    their collection, counted in `pages_pruned`. `read`, when given, takes what
    was read of each candidate (`seen_of`), of one that is no page now too
    (`no_page_now`); one refused otherwise, a 403 too, or left unread has no entry.

    The marks are dated by the first answer that showed a page gone. A row written
    while the check ran, a page the daemon restored, is not the one the check asked
    about and stays as it is (`write._as_held`)."""
    held = write.read_times(conn, source, candidates)
    found = _confirmed_gone(
        conn, client, settings, source, candidates, now, limit, counters, window,
        probe=live_page_probe(conn, client, source, exclude=candidates), read=read,
    )
    for home, rows in found.moved.values():
        written = write.upsert_pages(
            conn, home, rows, now, keep_body=settings.keeps_bodies(home), held=held)
        counters.pages_upserted += sum(result.changed for result in written)
    counters.pages_gone = write.mark_gone(
        conn, source, found.gone, now, fetched_at=found.gone_seen_at, held=held)
    counters.pages_pruned += write.prune_ids(
        conn, source, found.left_window, now, held=held)


def no_page_now(client: NotionClient, page_id: str, exc: NotionHTTPError) -> dict | None:
    """What the read by id Notion refused with `exc` tells of a page that is one no
    more (`seen_of`): nothing of one it answers 404 for (`GONE`), the deletion flags and
    the parent of one that is a database now (`database_now`). None when it does not
    tell that the page is no more.

    A block refused for itself, a 404 too, does not tell; a read that fails for a
    reason that is not the page's own is raised, as the same failure of the read of the
    page."""
    if exc.status in GONE:
        return {}
    try:
        block = database_now(client.get_block, page_id, exc)
    except NotionHTTPError as of_block:
        if refused_for_the_page(of_block):
            return None
        raise
    return None if block is None else seen_of(block)


# The most of the pages a pass reads by id one after another that Notion may answer with a
# 5xx: it reads no more after the last. Each costs every try of a request, and so many are
# no trouble of a page or two.
UNSERVED_MAX = 5


@dataclass(frozen=True)
class ById:
    """What a read of a page by id told (`read_by_id`): the page; or what is told of one
    that is a page no more (`no_page_now`); or the refusal of that page alone. None of
    them (`failed`): the read failed for a reason that is not known to be the page's own,
    and the pages after it are not to be read now; `unserved` tells the one that may be,
    a 5xx for the page or its block, from the rest."""

    page: dict | None = None
    went: dict | None = None
    refused: NotionHTTPError | None = None
    # The requests it counts for: the read, and that of the block (`no_page_now`).
    cost: int = 1
    unserved: bool = False

    @property
    def failed(self) -> bool:
        return self.page is None and self.went is None and self.refused is None


def read_by_id(client: NotionClient, page_id: str, refusals: PageRefusals) -> ById:
    """Read one of several pages by id. A refusal is the page's own until `refusals` tells
    that it answers every page; a 5xx, the network, 429, a token refused with 401, a 408
    or 409 of the moment never are."""
    try:
        page = client.get_page(page_id)
    except NotionHTTPError as exc:
        sent = client.stats().requests
        try:
            went = no_page_now(client, page_id, exc)
        except (NotionHTTPError, NotionUnavailable, RateLimited) as of_block:
            return ById(unserved=_unserved(of_block))
        cost = 1 + client.stats().requests - sent
        if went is not None:
            refusals.read()
            return ById(went=went, cost=cost)
        return ById(refused=exc if refusals.for_the_page(exc, page_id) else None, cost=cost)
    except (NotionUnavailable, RateLimited) as exc:
        return ById(unserved=_unserved(exc))
    refusals.read()
    return ById(page=page)


def _unserved(exc: Exception) -> bool:
    """Whether Notion answered with a 5xx."""
    return isinstance(exc, NotionUnavailable) and exc.status is not None


def in_turn(ids: Iterable[str], now: str) -> list[str]:
    """The ids in an order that changes with the start of the pass: read up to a limit, no
    page holds a place for good."""
    return sorted(ids, key=lambda i: hashlib.sha256((now + i).encode()).hexdigest())


def _confirmed_gone(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    source: Source,
    candidates: set[str],
    now: str,
    limit: int,
    counters: RunCounters,
    window: _Window | None = None,
    *,
    probe: Callable[[set[str]], bool] | None = None,
    read: dict[str, dict] | None = None,
) -> _Checked:
    """The candidates Notion itself confirms deleted from `source`, read by id, those
    that moved to another collection, and those that are live but before the window.

    A listing has no guaranteed order and may skip a page, so being absent from
    it proves nothing. Gone: 404, a trash or archive flag, or a parent that
    is not this collection (`left_source`) nor any other the sync reads
    (`relations.home_of`; one confirmed gone it does not read); a parent of unknown
    shape is not. A page of another collection the sync reads is taken over there
    (`_take_over`), whether that was read whole or not: its next full pass may fail, or
    have ended before the move. Gone too: a page that
    is a database now, turned into a wiki one with its id kept, which Notion refuses
    to give as a page (`no_page_now`). A 403 is not:
    Notion gives it when the token lacks a permission, on the page or on every
    page, or the workspace is past a limit, and a page not shared is a 404.
    A live page of a windowed collection whose date, as read by id, is now
    before the window left it: it is cut, not refuted and not gone.
    At most `limit` are read, in an order that changes with the start of the
    pass, so no candidate holds a place for good; the rest, and everything
    after a read that fails for a reason that is not the page's own (the
    network, 429, a token refused with 401, a 408 or 409 of the moment), wait for
    the next full pass. So does a page Notion answers with a 5xx, which it may do for that
    page for good, but those after it are read, until `UNSERVED_MAX` were not served.
    A page Notion refuses for itself (another 4xx, 403 too) is not gone either; it stays
    unchecked, is logged, and the candidates after it are read, unless refusals alike
    come in a row: then they answer every page (`PageRefusals`), and the rest wait as well.
    """
    order = in_turn(candidates, now)
    found = _Checked()
    database_id = relations.database_of(conn, source)
    not_read = db.gone(conn)
    synced = [s for s in sources.known(conn, settings) if s.name not in not_read]
    windows = windows_of(conn, settings, now)
    # Counted down as each is read, so an interrupt partway leaves the true count.
    counters.gone_unchecked = len(order)
    refusals = PageRefusals(probe)
    unserved = 0
    for page_id in order[:limit]:
        told = read_by_id(client, page_id, refusals)
        if told.failed:
            unserved += told.unserved
            if not told.unserved or unserved == UNSERVED_MAX:
                break
            continue
        if told.refused is not None:
            # Refused for the page itself, and on every read: not gone, and no
            # reason to leave the rest unread. It stays unchecked, and is said.
            log.warning("%s: %s: page %s is not read to see whether it is gone: %s",
                        source.name, now, page_id, told.refused)
            continue
        fetched_at = client.received_at() or now
        page = told.page
        if page is None:
            found.gone.append(page_id)
            found.gone_seen_at = found.gone_seen_at or fetched_at
            counters.gone_unchecked -= 1
            if read is not None and told.went is not None:
                read[page_id] = told.went
            continue
        if read is not None:
            read[page_id] = seen_of(page)
        left = not flagged_gone(page) and left_source(page, source, database_id)
        if left and (homes := relations.home_of(conn, page, synced)):
            if not _take_over(conn, client, settings, homes, windows, page, fetched_at,
                              counters, found):
                continue  # it stays where it is, unchecked
        elif left or flagged_gone(page):
            found.gone.append(page_id)
            found.gone_seen_at = found.gone_seen_at or fetched_at
        elif window is not None and before_window(page, *window):
            found.left_window.append(page_id)
        else:
            counters.gone_refuted += 1
        counters.gone_unchecked -= 1
    return found


def _take_over(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    homes: tuple[Source, ...],
    windows: Mapping[str, _Window],
    page: dict,
    fetched_at: str,
    counters: RunCounters,
    found: _Checked,
) -> bool:
    """Put a live page that moved to one of `homes` among those `found` moved, or, where
    its date is before the window of that collection, among those to cut; a window that
    cannot cut (`window_usable`) cuts nothing. False, the page left where it is, for one
    that may be in several, or whose edit time cannot be read."""
    if len(homes) > 1:
        return False
    try:
        edited_at(page)
    except EditTimeRefused as exc:
        refused(exc, counters)
        return False
    (home,) = homes
    window = windows.get(home.name)
    if window is not None and before_window(page, *window) and window_usable(
            write.stored_schema(conn, home), window[0]) is None:
        found.left_window.append(page["id"])
        return True
    _, rows = found.moved.setdefault(home.name, (home, []))
    rows.append(relations.row_of(client, page, fetched_at, settings.sync.relation_page_limit))
    return True


def live_page_probe(
    conn: sqlite3.Connection, client: NotionClient, source: Source, exclude: Iterable[str] = ()
) -> Callable[[set[str]], bool]:
    """The probe of a `PageRefusals`: read by id the live page of `source` the sync
    wrote last, other than those refused and `exclude`; whether Notion serves
    requests. That it is no page now (`no_page_now`: a 404, or a database, which takes
    a read of it as a block) is an answer about that page: served; a 403 is none.
    False when there is none to read, or its read fails for any other reason."""
    skip = set(exclude)

    def probe(refused: set[str]) -> bool:
        not_these = skip | refused
        found = conn.execute(
            "SELECT id FROM pages WHERE data_source_id = ? AND gone_at IS NULL "
            "ORDER BY synced_at DESC, id LIMIT ?",
            (source.data_source_id, len(not_these) + 1),
        ).fetchall()
        known = next((row[0] for row in found if row[0] not in not_these), None)
        if known is None:
            return False
        try:
            try:
                client.get_page(known)
            except NotionHTTPError as exc:
                return no_page_now(client, known, exc) is not None
        except TroveError:
            return False
        return True

    return probe


def finish_pass(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    source: Source,
    now: str,
    counters: RunCounters,
    before: RequestStats,
    error: str | None,
    attempt_failed: bool = True,
    newest_read: bool = False,
) -> None:
    """Record the end of a full pass; `attempt_failed=False` keeps `error` off the attempt,
    `newest_read` moves `success_at` though the pass is not whole: the next incremental
    one goes on from here. One that went through queues the pages it left with no body
    where the collection keeps bodies: a queuing lost for any reason is found here."""
    counters.charge(before, client.stats())
    # One transaction: the state never says a pass ended that the journal lacks.
    with write.transaction(conn):
        if error is None and settings.keeps_bodies(source):
            body_queue.first(conn, [source.data_source_id], now)
        write.record_attempt(
            conn, source.name, "full", now, error if attempt_failed else None
        )
        write.record_full(conn, source.name, now, error)
        if newest_read:
            write.record_success(conn, source.name, now)
        if error is None and source.coverage == "full":
            # A window taken off the config bounds the database until here.
            write.clear_window(conn, source.name)
        write.write_run(
            conn, "full", source.name, now, db.utc_now(), error is None, error, counters
        )


def write_through(
    conn: sqlite3.Connection,
    client: NotionClient,
    settings: Settings,
    source: Source,
    schema: dict,
    page: dict,
    fetched_at: str | None,
    stored: sqlite3.Row | None,
) -> tuple[str, dict] | None:
    """A page just read back after a write into the database, then the other side of
    each relation that moved: what the daemon does with a page it wrote. `stored` is the
    row Trove held before, None for a new page. The version of what was written, its
    lists whole (`page_version`), and those left cut (`relations.complete`), taken
    before the other sides are read, so no later row can stand in for them; None for a
    page not written: its edit time is no time (`pages.edited_at`)."""
    try:
        edited_at(page)
    except EditTimeRefused as exc:
        refused(exc, None)
        return None
    now = db.utc_now()
    row = relations.row_of(
        client, page, fetched_at or now, settings.sync.relation_page_limit)
    write.upsert_pages(conn, source, [row], now, keep_body=settings.keeps_bodies(source))
    old = json.loads(stored["props_json"]) if stored is not None else {}
    old_cut = (
        json.loads(stored["incomplete_json"])
        if stored is not None and stored["incomplete_json"] else None
    )
    moved = relations.diff(old, row.props, schema, row.incomplete, old_cut)
    if moved:
        relations.reread_reverse(
            conn, client, settings, {b: 0 for b in moved}, {}, now,
            windows=windows_of(conn, settings, now),
        )
    cut = row.incomplete or {}
    return page_version(row.props, cut), cut
