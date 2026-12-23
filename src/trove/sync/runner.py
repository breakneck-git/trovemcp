"""The sync process of one host: `trove-sync`.

One process at a time on a database (`db_lock.py`), one loop, one writer
connection open for the whole life of the process. Each tick is one pass over
every collection, full or incremental, and the next tick never starts before the
current one ends. A full pass comes every
`full_interval_s`, when a collection has no mark yet and this process has not
tried to read it whole, or when a schema changed at start; after a start with marks the first tick is incremental, so the time
the host was down is caught up first, and the full pass follows.

A 429 slows the host: the pause is at least what is left of the wait Notion asked
for, part or all of which the client may have waited in the pass, and the interval
doubles from the floor up to the cap and comes back after `recover_s` without
a 429. One met by a body request, read between ticks, does the same; a tick and
the pause after it double the interval once, however many they met. The passes
swallow some 429s, so the runner asks the client whether one came, rather than
waiting for an exception.

A collection that fails does not stop the tick: its pass has already recorded
the error. That holds for an error that is no TroveError too (an answer of a
shape we do not expect, a bug of ours): it is recorded the same way and logged
as an error with its traceback, and the next collection goes on. A database
failure does stop it, and so does running out of memory: they are everyone's,
and the process exits for its supervisor to restart. An interrupt is no
Exception and is not caught.

A collection whose pass would fail the same way on every tick holds up no other:
that kind of pass of it waits for the next full tick, and the collection counts as
failed until it is read whole, whatever else fails meanwhile (`Runner._held`). So
wait a pass whose listing Notion does not give whole (`NotionIncomplete`), and a full
pass whose request Notion refuses as invalid (400) or whose window field cannot cut.
A collection with a mark still gets its edits while its full pass waits.
One with no mark whose first full pass failed otherwise (5xx, the network, 401) is
read whole again by itself on every tick, the rest going on by their edits.

A pass is stamped with the time it began, made later by a millisecond while a
pass of its collection before it holds that stamp (`_pass_stamp`): the stamp is
how the end of a pass is told from another's, so no two share one, though the
clock went back.

A full pass that went to the end is followed by the writeback of the dates of
closed pages (`writeback.py`), then by the Trove export of a host
that names an `export_dir` (`export.py`); one a stop cut short is
followed by neither.

A configuration with [write] has the process take writes on its socket too, in
a thread of its own, on the same writer connection and the same client
(`writes.py`).
"""

from __future__ import annotations

import logging
import os
import signal
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from types import FrameType
from typing import Literal, Protocol
from urllib.parse import urlsplit

from trove import body_search, db, sources
from trove.cli import answer_flags
from trove.config import find_config
from trove.errors import (
    ConfigInvalid,
    DatabaseNotOpened,
    DatabaseTaken,
    DatabaseUnfit,
    SocketNotTaken,
    TroveError,
)
from trove.notion import (
    API_URL,
    LOOPBACK,
    REFUSED,
    NotionClient,
    NotionHTTPError,
    NotionIncomplete,
)
from trove.profiles import ProfileStore
from trove.settings import Settings, Source, load_settings, token
from trove.sync import (
    accounts,
    bodies,
    body_queue,
    db_lock,
    discover,
    export,
    heartbeat,
    outside,
    passes,
    people,
    write,
    write_journal,
    writeback,
)
from trove.sync.write_socket import Peer, Place, WriteServer, kernel_peer
from trove.sync.writes import WriteService

log = logging.getLogger("trove.sync")

Kind = Literal["full", "incremental"]


class Backoff:
    """The host's interval between ticks, slowed by 429s.

    A 429 takes the interval to twice the current one, at least `floor_s` and at
    most `cap_s`; `recover_s` after the last 429 it is back at `base_s`. Times
    are seconds on any one clock.
    """

    def __init__(self, base_s: float, floor_s: float, cap_s: float, recover_s: float) -> None:
        self._base_s = base_s
        self._floor_s = floor_s
        self._cap_s = cap_s
        self._recover_s = recover_s
        self._current = base_s
        self._last_429: float | None = None

    @property
    def active(self) -> bool:
        """Whether a 429 still holds the host off its base interval."""
        return self._last_429 is not None

    def interval(self) -> float:
        return self._current

    def on_429(self, now: float, *, counted: bool = False) -> None:
        """A 429 at `now`; `counted` says that the interval has grown for its round
        already, and only the recovery counts anew."""
        if not counted:
            self._current = min(self._cap_s, max(self._floor_s, 2 * self._current))
        self._last_429 = now

    def on_clean(self, now: float) -> None:
        if self._last_429 is not None and now - self._last_429 >= self._recover_s:
            self._current = self._base_s
            self._last_429 = None


@dataclass(frozen=True)
class _Incremental:
    """The last incremental pass of a collection in this process."""

    started: datetime
    ok: bool


@dataclass(frozen=True)
class _Held:
    """The error of a pass that would fail the same way again, and whether the pass
    waits for the next full tick; one tried since that failed otherwise does not, and
    the error is that of the last try."""

    error: str
    waits: bool = True


class _Waiting(TroveError):
    """The failure of a pass that waits for the next full tick, in the words it was
    first said in: the log and the heartbeat tell one error from another by them."""


def _fails_alike(exc: TroveError) -> bool:
    """Whether a full pass that failed so would fail the same way at once: its listing
    is not given whole, or a request of it is invalid (400). The third such failure, a
    window that cannot cut, is no exception (`passes.FullCounters.window_unusable`)."""
    return isinstance(exc, NotionIncomplete) or (
        isinstance(exc, NotionHTTPError) and exc.status == 400
    )


def sync_version() -> str:
    """TROVE_SYNC_VERSION, else the short git sha of the package's checkout,
    else "unknown"."""
    named = os.environ.get("TROVE_SYNC_VERSION")
    if named:
        return named
    try:
        head = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).resolve().parent,
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    sha = head.stdout.strip()
    return sha if head.returncode == 0 and sha else "unknown"


class Exports(Protocol):
    """What the runner asks of an exporter (`export.Exporter`): an export after
    a round, and a close when it stops."""

    def export(self) -> bool: ...

    def close(self) -> None: ...


class Runner:
    """Ticks over every collection of `settings`, one at a time.

    `clock` is wall time (an aware datetime); `sleep(seconds)` waits between
    ticks, and by default is the stop event's wait, so a stop ends it at once.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        client: NotionClient,
        settings: Settings,
        *,
        clock: Callable[[], datetime] = db.now_utc,
        sleep: Callable[[float], None] | None = None,
        exporter: Exports | None = None,
        heartbeat_url: str | None = None,
    ) -> None:
        self._conn = conn
        self._heartbeat_url = heartbeat_url
        self._exporter = exporter
        self._client = client
        self._settings = settings
        self._clock = clock
        self._sleep = sleep
        self._stop = threading.Event()
        sync = settings.sync
        self.backoff = Backoff(
            settings.host.incremental_interval_s,
            sync.backoff_floor_s,
            sync.backoff_cap_s,
            sync.backoff_recover_s,
        )
        self._ticks = 0
        self._last_full: datetime | None = None
        self._incremental: dict[str, _Incremental] = {}
        # source -> (its error as last logged, failed ticks since then, all failed ticks)
        self._failing: dict[str, tuple[str, int, int]] = {}
        # (source, kind of pass) -> the error of such a pass that would come again at
        # once (`_full_pass`, `_incremental_pass`): while it waits, the pass is not tried
        # again before the next full tick. That of a full pass stays until one goes
        # through, whatever fails meanwhile: the source is not read whole before. In
        # memory alone: after a restart one full tick finds it out anew.
        self._held: dict[tuple[str, Kind], _Held] = {}
        # The sources this process has begun a full pass of: one still with no mark is
        # read whole again by its own pass (`NoBaseline`), not by a full tick of all.
        self._tried: set[str] = set()
        # The last heartbeat sent: when, and whether it said up.
        self._beaten: tuple[datetime, bool] | None = None
        self._bodies = bodies.Worker(conn, client, settings, clock)

    # -- start --------------------------------------------------------------

    def start(self) -> None:
        """Write `sync_meta`, register the [[sources]] overrides, discover the data
        sources and read the schema of every collection.

        A schema that cannot be read now waits for the next full pass, which
        reads it again; a changed one makes the first tick a full one. A newly
        discovered collection has no mark: the first tick is a full one then too.
        """
        host = self._settings.host
        now = db.stamp(self._clock())
        meta = {
            "db_schema": str(db.SCHEMA_VERSION),
            "sync_version": sync_version(),
            "host": host.name,
            "role": host.role,
            "integration": host.integration,
            "timezone": self._settings.sync.timezone,
        }
        with write.transaction(self._conn):
            for key, value in meta.items():
                db.set_meta(self._conn, key, value, now)
            body_queue.ensure(self._conn)
            body_search.claim(self._conn, now)
            people.claim(self._conn, now)
            write.record_process_start(self._conn, now)
        discover.register(self._conn, self._settings)
        discover.discover(self._conn, self._client, self._settings, now)
        known = sources.known(self._conn, self._settings)
        for name, pid, target in sources.unknown_targets(known):
            log.warning(
                "%s: relation %s names %r, which is no collection: it is not followed",
                name, pid, target,
            )
        for source in known:
            write.ensure_source(self._conn, source, None)
            if sources.is_pages(source):
                continue  # its schema is the title alone, set by the database
            try:
                passes.refresh_schema(self._conn, self._client, source, now)
            except TroveError as exc:
                log.warning("%s: schema not read at start: %s", source.name, exc)
        if self._settings.bodies.enabled:
            queued = self._bodies.start()
            if queued:
                log.info("%d pages queued for their bodies to be read", queued)

    # -- one tick -----------------------------------------------------------

    def tick(self) -> Kind:
        """One pass over every collection; which kind it was. A full one begins by
        discovering the data sources.

        A stop asked for between two collections ends the tick there.
        """
        now = self._clock()
        kind = self._choose(now)
        in_backoff = self.backoff.active
        whole = True
        failures: list[tuple[str, str]] = []
        passed = False
        if kind == "full":
            discover.discover(self._conn, self._client, self._settings, db.stamp(now))
        # A failure until the next search goes through, in the ticks that make none too:
        # with no collection known, nothing else tells of a token that does not work.
        undiscovered = discover.last_error(self._conn)
        if undiscovered is not None:
            failures.append(("discovery of data sources", undiscovered))
        for source in sources.known(self._conn, self._settings):
            if self._stop.is_set():
                whole = False
                break
            started = self._clock()
            at = self._pass_stamp(source.name, started)
            try:
                if sources.is_pages(source):
                    outside.outside_pass(self._conn, self._client, self._settings, source, at)
                elif kind == "full":
                    self._full_pass(source, at)
                else:
                    self._incremental_pass(source, started, at, in_backoff)
            except TroveError as exc:
                # The pass has recorded it in sync_state and sync_runs.
                self._failed(source.name, self._kind_of(source.name, at, kind), exc)
                failures.append((source.name, str(exc)))
            except (sqlite3.Error, MemoryError):
                # Everyone's, not the collection's: it ends the process.
                raise
            except Exception as exc:  # noqa: BLE001 - recorded and logged, see below
                # A bug of ours or an answer of a shape we do not expect: the pass
                # has recorded it as it does any error, `_failed` logs it with its
                # traceback; the other collections go on.
                self._failed(source.name, self._kind_of(source.name, at, kind), exc)
                failures.append((source.name, passes.describe(exc)))
            else:
                passed = True
                self._passed(source.name)
                self._journal_full(source.name, at, started)
        self._ticks += 1
        # A pass that went through had its answers of Notion: one is enough, for a
        # source may always fail on its own. A tick of none says that it is down.
        self._bodies.notion_answers = passed
        if kind == "full" and whole:
            self._last_full = now
            if not self._stop.is_set():
                # Before the export, so that it carries the dates written.
                failures.extend(self._writeback())
            if self._exporter is not None and not self._stop.is_set():
                self._exporter.export()
        if whole and not self._stop.is_set():
            # Whatever failed in it: what Notion refuses for good would withhold it for
            # good, and a database that fails ends the process before this.
            if kind == "full" and write.up_withheld(self._conn):
                with write.transaction(self._conn):
                    write.release_up(self._conn, db.stamp(now))
            self._beat(failures)
        if kind == "full" and whole and not self._stop.is_set():
            self._trim_journal(db.stamp(now))  # last: nothing of the tick writes after
        return kind

    def _trim_journal(self, now: str) -> None:
        """[sync] writes_keep_days: once a full tick, however many collections it read."""
        keep = self._settings.sync.writes_keep_days
        if keep is None:
            return
        older_than = db.stamp(datetime.fromisoformat(now) - timedelta(days=keep))
        if write_journal.trim_past_keep(self._conn, older_than, now):
            # The file does not shrink (no VACUUM); its WAL is given back.
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def _writeback(self) -> list[tuple[str, str]]:
        """Fill the dates of closed pages; the failure the heartbeat is to tell, if
        any. Its failures of Notion are its own to journal. One of another kind
        (a bug of ours, an answer of a shape we do not expect) is logged with its
        traceback and goes where a failed pass goes, a `sync_runs` row of kind
        `writeback` that `status` shows, and the heartbeat's failures; it keeps
        neither the export nor the next tick from going."""
        at = db.stamp(self._clock())
        try:
            writeback.run(self._conn, self._client, self._settings, at, self._stop)
        except (sqlite3.Error, MemoryError):
            # Everyone's, not the writeback's: it ends the process.
            raise
        except Exception as exc:
            log.exception("writeback failed")
            error = passes.describe(exc)
            with write.transaction(self._conn):
                write.write_run(self._conn, "writeback", None, at, db.utc_now(), False, error,
                                write.RunCounters())
            return [("writeback", error)]
        return []

    def _pass_stamp(self, collection: str, moment: datetime) -> str:
        """The stamp of a pass of `collection` begun at `moment`: its time, made
        later by a millisecond at a time while a pass before it holds it. A pass is
        told by its stamp (an incremental one ended when `success_at` is its stamp,
        a full one when its `sync_runs` row is there): after the clock went back, a
        stamp taken twice would take a pass that did not end for one that did. It
        stays the time the pass began, never ahead of it by more than those
        milliseconds: the marks the incremental bound and the age are read from
        are times."""
        while write.stamp_taken(self._conn, collection, stamp := db.stamp(moment)):
            moment += timedelta(milliseconds=1)
        return stamp

    def _beat(self, failures: list[tuple[str, str]]) -> None:
        """Tell the monitor how the tick went: up when no collection failed, the
        last search for data sources went through and the last export passed the
        contract gate (`export.last_error` empty).

        The first after a start and a change between up and down go at once; the
        same state again, once `heartbeat_interval_s` has passed since the last, or
        when the clock went back past it, which says nothing of when it was.

        After a process that ended on no one's asking (its database failed, say) `up`
        is not said before a full tick has gone to its end: the passes of a start read the
        edits alone, and may go through in a damaged database at every start of a
        process that then ends again. Neither up nor down is known: nothing is sent."""
        if not self._heartbeat_url:
            return
        row = self._conn.execute(
            "SELECT value FROM sync_meta WHERE key = ?", (export.ERROR_KEY,)
        ).fetchone()
        up, why = heartbeat.verdict(failures, (row[0] if row else "") or "")
        if up and write.up_withheld(self._conn):
            return
        now = self._clock()
        if self._beaten is not None:
            at, was_up = self._beaten
            interval = self._settings.sync.heartbeat_interval_s
            if was_up == up and 0 <= (now - at).total_seconds() < interval:
                return
        # One the monitor did not take (a GET still running, an error, no answer in
        # time) is not sent: the next tick tries again.
        if heartbeat.send(self._heartbeat_url, up, why):
            self._beaten = (now, up)

    def close(self) -> None:
        """Close what the runner reads by besides the writer: the export's reader, which
        would keep the writer's close from leaving the file in rollback mode."""
        if self._exporter is not None:
            self._exporter.close()

    def _failed(self, source: str, kind: Kind, exc: Exception) -> None:
        """Warn of a failed pass once per error: a source Notion keeps refusing fails
        every tick the same way, and a line a tick is thousands a day. The repeats are
        counted and said with the next line of that source (a changed error, or its
        recovery); the attempts themselves stay in `sync_runs`. An error that is no
        TroveError is a bug or an answer we do not expect: logged as an error, with
        its traceback."""
        error = passes.describe(exc)
        last = self._failing.get(source)
        if last is not None and last[0] == error:
            self._failing[source] = (error, last[1] + 1, last[2] + 1)
            return
        repeated = f" (the previous one repeated {last[1]} more times)" if last and last[1] else ""
        if isinstance(exc, TroveError):
            log.warning("%s: %s pass failed: %s%s", source, kind, error, repeated)
        else:
            log.error("%s: %s pass failed: %s%s", source, kind, error, repeated, exc_info=exc)
        self._failing[source] = (error, 0, (last[2] if last else 0) + 1)

    def _kind_of(self, source: str, at: str, tick: Kind) -> Kind:
        """The kind of the pass of `source` stamped `at`, as its journal row says:
        the pages keep a rhythm of their own, and a pass with no mark is read whole
        in an incremental tick. The tick's kind for a pass that wrote no row."""
        row = self._conn.execute(
            "SELECT kind FROM sync_runs WHERE collection = ? AND started_at = ?"
            " ORDER BY id DESC LIMIT 1", (source, at)).fetchone()
        if row is None:
            return tick
        return "full" if row[0] == "full" else "incremental"

    def _journal_full(self, source: str, at: str, started: datetime) -> None:
        """Say that a full pass of `source` stamped `at` ended, if one did: how long it
        took and the requests it made, or, for one that ended not whole without an
        error raised (a sweep of the pages with a gap), why."""
        row = self._conn.execute(
            "SELECT ok, error, requests FROM sync_runs"
            " WHERE collection = ? AND started_at = ? AND kind = 'full'"
            " ORDER BY id DESC LIMIT 1", (source, at)).fetchone()
        if row is None:
            return
        ok, error, requests = row
        if ok:
            took = (self._clock() - started).total_seconds()
            log.info("%s: full pass done in %.1f s, %d requests", source, took, requests)
        else:
            log.warning("%s: full pass ended not whole: %s", source, error)

    def _passed(self, source: str) -> None:
        last = self._failing.pop(source, None)
        if last is not None:
            log.info("%s: recovered after %d failed ticks", source, last[2])

    def _choose(self, now: datetime) -> Kind:
        if self._pushes_full() or not self._every_source_has_a_mark():
            return "full"
        if self._ticks == 0:
            # After downtime: catch up from the marks first.
            return "incremental"
        if self._last_full is None:
            return "full"
        since_full = (now - self._last_full).total_seconds()
        # Below zero: the clock went back past the last full pass, which says
        # nothing of when it ran.
        if since_full >= self._settings.sync.full_interval_s or since_full < 0:
            return "full"
        return "incremental"

    def _pushes_full(self) -> bool:
        """Whether a collection's schema changed after its last full pass began
        and no full pass of it failed since (`db.PUSHES_FULL`): noticed by this
        process or another (update_schema), before a restart or after it. A
        source Notion refuses is left out, as in `_every_source_has_a_mark`: its
        full pass is tried each tick anyway."""
        behind = db.pushes_full(self._conn) - self._refused()
        return any(
            source.name in behind
            for source in sources.known(self._conn, self._settings)
            if not sources.is_pages(source)
        )

    def _refused(self) -> set[str]:
        """The sources Notion refused (`REFUSED`) on their last attempt."""
        return {row[0] for row in self._conn.execute(
            "SELECT collection FROM sync_state "
            f"WHERE attempt_http IN ({', '.join('?' * len(REFUSED))})",
            REFUSED)}

    def _every_source_has_a_mark(self) -> bool:
        """Whether every source has a mark to go on from, or needs no full tick to get
        one: Notion refused it on its last attempt (`REFUSED`: not shared with the
        integration, removed, or the token lacks a permission for it), or this process
        has tried to read it whole (`_tried`). Such a source, failing for good, would
        hold every tick full; it is tried each tick by its own full pass (`NoBaseline`)
        instead, unless that waits for the next full tick (`_held`), and the rest keep
        their rhythm."""
        settled = {
            row[0]
            for row in self._conn.execute(
                "SELECT collection FROM sync_state "
                "WHERE success_at IS NOT NULL OR full_success_at IS NOT NULL"
            )
        } | self._refused() | self._tried
        return all(
            source.name in settled
            for source in sources.known(self._conn, self._settings)
            # The pages keep a rhythm of their own (`outside.outside_pass`).
            if not sources.is_pages(source)
        )

    def _full_pass(self, source: Source, at: str) -> None:
        key: tuple[str, Kind] = (source.name, "full")
        self._tried.add(source.name)
        held = self._held.get(key)
        if held is not None:
            # Tried now. If it fails otherwise, the source stays failed, yet with no mark
            # to go on from it is tried again at once, as after any such failure.
            self._held[key] = replace(held, waits=False)
        # Tried again too, by the next tick: from a new mark if this pass gives one.
        self._held.pop((source.name, "incremental"), None)
        try:
            done = passes.full_pass(self._conn, self._client, self._settings, source, at)
        except Exception as exc:
            if isinstance(exc, TroveError) and _fails_alike(exc):
                self._held[key] = _Held(passes.describe(exc))
            elif held is not None:
                self._held[key] = _Held(passes.describe(exc), waits=False)
            raise
        if done.window_unusable is not None:
            self._held[key] = _Held(done.window_unusable)
            self._raise_held(source, "full")
        self._held.pop(key, None)

    def _incremental_pass(
        self, source: Source, started: datetime, at: str, in_backoff: bool
    ) -> None:
        self._raise_held(source, "incremental")
        ok = False
        try:
            passes.incremental_pass(
                self._conn, self._client, self._settings, source, at,
                baseline_ok=self._baseline_ok(source.name, started, in_backoff),
            )
            ok = True
        except NotionIncomplete as exc:
            # A whole listing a try. A 400 costs one request, so it does not wait.
            self._held[source.name, "incremental"] = _Held(passes.describe(exc))
            raise
        except passes.NoBaseline:
            # Not a failure: nothing to go from, so the collection is read whole.
            self._raise_held(source, "full", waiting=True)
            self._full_pass(source, at)
            return
        finally:
            self._incremental[source.name] = _Incremental(started, ok)
        # The edits are in; a collection not read whole has still not recovered.
        self._raise_held(source, "full")

    def _raise_held(self, source: Source, kind: Kind, *, waiting: bool = False) -> None:
        """Raise the error held of such a pass of the source, with `waiting` only while
        the pass waits: a new exception each time, for one raised again gathers a
        traceback a tick."""
        held = self._held.get((source.name, kind))
        if held is not None and (held.waits or not waiting):
            raise _Waiting(held.error)

    def _baseline_ok(self, collection: str, started: datetime, in_backoff: bool) -> bool:
        """Whether the pass runs on the base interval without a gap.

        Only when the collection's previous incremental pass in this process
        succeeded and began at most twice the base interval ago, and no 429
        backoff held at the start of the tick.
        """
        last = self._incremental.get(collection)
        if in_backoff or last is None or not last.ok:
            return False
        gap = timedelta(seconds=2 * self._settings.host.incremental_interval_s)
        return last.started >= started - gap

    # -- the loop -----------------------------------------------------------

    def run(self, stop: threading.Event) -> None:
        """Tick until `stop` is set, pausing between ticks as the backoff says;
        then mark the stop (`process_stopped_at`). An exception ends it unmarked:
        that is no stop on purpose."""
        self._stop = stop
        sleep = self._sleep or (lambda seconds: stop.wait(seconds))
        while not stop.is_set():
            mark = self._client.seq
            began = self._clock()
            self.tick()
            ended = self._clock()
            took = max(0.0, (ended - began).total_seconds())
            slowed = self._client.saw_429_since(mark)
            if slowed:
                self.backoff.on_429(ended.timestamp())
                asked = self._client.wait_left_since(mark)
                pause = max(self.backoff.interval() - took, asked)
            else:
                self.backoff.on_clean(ended.timestamp())
                asked = 0.0
                pause = max(0.0, self.backoff.interval() - took)
            if stop.is_set():
                break
            if asked > 0 and self._bodies.enabled:
                # No body is asked for while Notion asks to wait.
                sleep(asked)
                if stop.is_set():
                    break
                pause -= asked
            self._pause(pause, sleep, stop, began=began, slowed=slowed)
        with write.transaction(self._conn):
            write.record_process_stop(self._conn, db.stamp(self._clock()))

    def _pause(
        self, pause: float, sleep: Callable[[float], object], stop: threading.Event,
        *, began: datetime, slowed: bool,
    ) -> None:
        """The `pause` seconds before the next tick, the bodies read in them. The
        last tick began at `began`; `slowed`: it met a 429.

        The bodies' stretch is the pause, and at least the time their bucket
        takes, so a tick longer than the interval leaves them some
        (`bodies.Worker.due`). Time they leave unspent past the pause is not
        slept: the next tick comes at once.

        The bucket holds one interval of requests, so a pause longer than that,
        as after a 429, is cut into stretches that begin an interval apart: each
        finds the bucket full again, and the bodies go on at rpm.

        A 429 met in a stretch ends it and slows the sync as one of the tick does:
        the interval grows, once for the tick and its pause together, and the pause
        lasts to the end of it, counted from `began`. Neither the next stretch nor
        the next tick begins before the wait Notion asked for is over, so a 429 late
        in a pause makes it longer by up to that wait (`RETRY_AFTER_MAX_S`)."""
        interval = self._settings.host.incremental_interval_s
        stretch = max(pause, self._bodies.due())
        while True:
            mark, stretched = self._client.seq, self._clock()
            left = max(0.0, self._bodies.drain(stretch, stop) - (stretch - pause))
            asked = 0.0
            if self._bodies.enabled and self._client.saw_429_since(mark):
                now = self._clock()
                self.backoff.on_429(now.timestamp(), counted=slowed)
                slowed = True
                asked = self._client.wait_left_since(mark)
                since = max(0.0, (now - began).total_seconds())
                left = max(left, asked, self.backoff.interval() - since)
            if not self._bodies.enabled or left <= interval:
                sleep(left)
                return
            to_fill = interval - (self._clock() - stretched).total_seconds()
            nap = min(left, max(0.0, to_fill, asked))
            sleep(nap)
            pause = stretch = left - nap
            if stop.is_set() or pause <= 0:
                return


def _notion_url() -> str | None:
    """TROVE_NOTION_URL, for a fake Notion on this machine; None when unset or
    empty. Any host but loopback is refused, so the token never travels
    elsewhere by it; the host is taken by urllib.parse, not by substring."""
    url = os.environ.get("TROVE_NOTION_URL")
    if not url:
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        host = None
    else:
        if parts.scheme not in ("http", "https"):
            host = None
    if host not in LOOPBACK:
        raise ConfigInvalid(
            "TROVE_NOTION_URL",
            "only an http(s) loopback address (127.0.0.1, ::1, localhost) is allowed",
        )
    return url


def _stop_on_signals(stop: threading.Event) -> None:
    """Set `stop` on SIGTERM or SIGINT, from a thread of its own.

    Not from the handler: it runs in the main thread, which may be inside
    `stop.wait` holding the event's lock, not reentrant, and would wait for
    itself until launchd's SIGKILL. The handler does nothing; the signal's
    number goes to a pipe by the wakeup fd, and a thread reading it sets `stop`.
    Call from the main thread.
    """
    read_end, write_end = os.pipe()
    os.set_blocking(write_end, False)

    def on_signal(_signum: int, _frame: FrameType | None) -> None:
        pass

    stopping = {signal.SIGTERM.value, signal.SIGINT.value}

    def wait_for_a_signal() -> None:
        # The wakeup fd carries the number of any signal with a handler.
        while not stopping & set(os.read(read_end, 64)):
            pass
        stop.set()

    # The pipe first: a signal the empty handler takes before it would be lost.
    # Until the handlers are in, SIGTERM ends the process as by default.
    threading.Thread(target=wait_for_a_signal, name="trove-sync-stop", daemon=True).start()
    signal.set_wakeup_fd(write_end, warn_on_full_buffer=False)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)


def main() -> None:
    """`trove-sync`: run the sync of one host of trove.toml until SIGTERM or SIGINT:
    the one TROVE_HOST names, or the only one there is.

    A signal cuts short the pause a 429 asked for and sends no more requests:
    the pass under way ends as failed, its attempt with the error, and the
    writer is closed well inside launchd's ExitTimeOut.

    It ends with 2, and one line of why, when its config, its database or its write
    socket does not let it begin, another `trove-sync` on either included; with 1 and a
    traceback when SQLite fails (damage, a full disk), at the start too.

    TROVE_NOTION_URL is for tests only: it points the process at a fake Notion
    on loopback instead of the API.
    """
    answer_flags("The sync: reads Notion into the local database, until SIGTERM or SIGINT.")
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    try:
        config = find_config()
        settings = load_settings(config)
        secret = token(settings.host)
        url = _notion_url()
        # A system that cannot tell who connected takes no writes: said before
        # anything starts, not after the sync has run a while.
        peer = (kernel_peer(settings.write.socket)
                if settings.write is not None else None)
        # So does a [write.accounts] naming an account this system does not know.
        writers = accounts.resolve(
            settings.write.accounts if settings.write is not None else None, str(config)
        )
    except TroveError as exc:
        print(f"trove-sync: {exc}", file=sys.stderr)
        sys.exit(2)

    stop = threading.Event()
    _stop_on_signals(stop)

    client = NotionClient(
        secret,
        version=settings.sync.notion_version,
        base_url=url or API_URL,
        rps=settings.sync.rps,
        stop=stop,
    )
    heartbeat_url = heartbeat.url_from(os.environ)
    try:
        with db_lock.held(settings.host.db_path):
            _sync(settings, client, stop, writers, peer, heartbeat_url)
    except DatabaseTaken as exc:
        # The monitor is not told: the sync it watches is at work.
        print(f"trove-sync: {exc}", file=sys.stderr)
        sys.exit(2)
    except DatabaseNotOpened as exc:
        print(f"trove-sync: {exc}", file=sys.stderr)
        heartbeat.send(heartbeat_url, False, f"database: {exc.why}")
        sys.exit(2)
    except SocketNotTaken as exc:
        print(f"trove-sync: {exc}", file=sys.stderr)
        heartbeat.send(heartbeat_url, False, f"write socket: {exc.why}")
        sys.exit(2)
    except sqlite3.Error as exc:
        # It ends the process, and a supervisor starts it again: the monitor is told.
        heartbeat.send(heartbeat_url, False, f"database: {passes.describe(exc)}")
        raise


# What SQLite answers when it is not let at the file; any other error of its own is a
# failure of the database, not of the way to it. No test has PERM: SQLite gives it when
# the system answers EPERM to a lock on the file, which no mode of a file brings about.
_NOT_LET_IN = (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_PERM)


def _open(path: Path) -> db.WriterConnection:
    """The writer of the database at `path`; DatabaseNotOpened when it is not to be
    had: no right to the file or its directory, a newer schema, no WAL."""
    try:
        return db.open_writer(path)
    except DatabaseUnfit as exc:
        raise DatabaseNotOpened(path, str(exc)) from exc
    except OSError as exc:
        # Its text holds the path, which the monitor is not to have.
        raise DatabaseNotOpened(path, exc.strerror or type(exc).__name__) from exc
    except sqlite3.Error as exc:
        # The low byte is the primary code, the rest says which kind of it.
        if getattr(exc, "sqlite_errorcode", 0) & 0xFF in _NOT_LET_IN:
            raise DatabaseNotOpened(path, str(exc)) from exc
        raise


def _sync(settings: Settings, client: NotionClient, stop: threading.Event,
          writers: accounts.Accounts, peer: Peer | None, heartbeat_url: str | None) -> None:
    """Open the database and run the sync on it, with the socket for writes where
    there is a [write], until `stop`; the database closed at the end, however it ends."""
    # The place of the socket before anything is written: an older daemon, which takes no
    # lock on the database, is met there, and writes on once this one is refused.
    place = Place(settings.write.socket) if settings.write is not None else None
    conn: db.WriterConnection | None = None
    runner: Runner | None = None
    server: WriteServer | None = None
    try:
        conn = _open(settings.host.db_path)
        # Rows an older daemon wrote, before anything else writes the journal.
        scrubbed = write_journal.scrub_signed_links(conn, stop)
        if scrubbed:
            log.info("journal: signed links of files Notion hosts taken out of %d rows",
                     scrubbed)
        scrubbed = people.scrub(conn, stop)
        if scrubbed:
            log.info("what is not kept of a person taken out of %d rows", scrubbed)
        if stop.is_set():
            # Rows may be left: no start is recorded (`people.claim`), the next goes on.
            return
        runner = Runner(
            conn, client, settings,
            exporter=export.exporter_for(conn, settings, clock=db.now_utc),
            heartbeat_url=heartbeat_url,
        )
        runner.start()
        if settings.write is not None:
            profiles = ProfileStore(
                settings.write.profiles, lambda: sources.names(conn, settings)
            )
            server = WriteServer(
                settings.write.socket,
                WriteService(conn, client, settings, profiles, accounts=writers),
                peer=peer,
                place=place,
            )
            server.start()
        runner.run(stop)
    finally:
        # The socket first: a write under way ends before the writer closes.
        if server is not None:
            server.close()
        elif place is not None:
            place.release()
        if runner is not None:
            runner.close()
        if conn is not None:
            db.close_writer(conn, settings.host.db_path)
