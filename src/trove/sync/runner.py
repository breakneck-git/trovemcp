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

A configuration with [write] has the process take writes on its socket too, in
a thread of its own, on the same writer connection and the same client
(`writes.py`).

With `[sync] quiet_interval_s` a tick comes that long after the last one, once a full one
is due, or in the next round after one that Notion did not serve whole or after a body it
did not serve (`_due`), and the rounds of the loop between them only read bodies and wait.
What nobody asks for is not asked of Notion meanwhile: a question over data older than
`incremental_interval_s` has its collections checked first (`asks.py`), by one pass of
their edits each, made by this same loop: in its pauses, which a question wakes, between
two requests of the bodies and between two collections of a tick. Not in a pass: a
question that comes in a long one gets the data there are. A question over a field the
copy does not know has the schema of its collection read the same way, with the key or
without (`Runner._check_schema`).
"""

from __future__ import annotations

import logging
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from types import FrameType
from typing import Literal, NamedTuple
from urllib.parse import urlsplit

from trove import body_search, db, sources
from trove.cli import answer_flags
from trove.config import find_config
from trove.errors import (
    ConfigInvalid,
    DatabaseLockGone,
    DatabaseNotOpened,
    DatabaseTaken,
    DatabaseUnfit,
    SocketNotTaken,
    TroveError,
    without_values,
)
from trove.notion import (
    API_URL,
    GONE,
    LOOPBACK,
    REFUSED,
    NotionClient,
    NotionHTTPError,
    NotionIncomplete,
    NotionUnavailable,
    RateLimited,
    SourceInTrash,
    advised,
)
from trove.profiles import ProfileStore
from trove.settings import Settings, Source, bare, load_settings, token
from trove.sync import (
    accounts,
    bodies,
    body_queue,
    db_lock,
    discover,
    outside,
    passes,
    people,
    write,
    write_journal,
)
from trove.sync.asks import Asks
from trove.sync.idle_ends import IdleEnds
from trove.sync.write_socket import Peer, Place, WriteServer, kernel_peer
from trove.sync.writes import WriteService
from trove.sync_mark import Keeper
from trove.tool_names import INSPECT_SYNC

log = logging.getLogger("trove.sync")

Kind = Literal["full", "incremental"]
# What 0.3.2 and older kept in `sync_meta` and nothing here reads: taken out at the start,
# or `inspect_sync` would go on showing it. Gone back to, they write their own anew.
_LEFT_BY_OLDER = ("role", "integration", "writeback.last_page", "export.last_at",
                  "export.last_error", "heartbeat.withheld_since")


class Backoff:
    """The host's interval between ticks, slowed by 429s.

    A 429 takes the interval to twice the current one, at least `floor_s` and at
    most `cap_s`, but never under `base_s`; `recover_s` after the last 429 it is
    back at `base_s`. Times are seconds on any one clock.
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

    def quiet(self, now: float) -> bool:
        """Whether the interval since the last 429 is not over: no question has Notion
        asked meanwhile. `active` lasts longer, until the interval is back at its base."""
        return self._last_429 is not None and 0 <= now - self._last_429 < self._current

    def on_429(self, now: float, *, counted: bool = False) -> None:
        """A 429 at `now`; `counted` says that the interval has grown for its round
        already, and only the recovery counts anew."""
        if not counted:
            self._current = max(
                self._base_s, min(self._cap_s, max(self._floor_s, 2 * self._current)))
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


class _Failing(NamedTuple):
    """The last error of a collection whose passes fail: as it is recorded, its own text, how
    many times it came again since it was logged, and the failed ticks in a row."""

    error: str
    text: str
    repeats: int
    ticks: int


class _Outcome(NamedTuple):
    """What came of a pass: whether the edits of the collection were read, and whether it
    failed for Notion not serving it then: the network, a 5xx or a 429."""

    read: bool
    unserved: bool = False


class _Waiting(TroveError):
    """The failure of a pass that waits for the next full tick, in the words it was
    first said in: the log tells one error from another by them. `edits_read`: the pass
    of edits of this tick went through before it."""

    def __init__(self, error: str, *, edits_read: bool = False) -> None:
        super().__init__(error)
        self.edits_read = edits_read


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


class Runner:
    """Ticks over every collection of `settings`, one at a time.

    `clock` is wall time (an aware datetime); `sleep(seconds)` waits between
    ticks, and by default is the stop event's wait, so a stop ends it at once.
    `asks` are the questions that wait for a check: with them it is theirs (`Asks.wait`),
    and who sets the stop closes them too. `keeper` is told once the database says when
    this process began, and of each round gone through, its pause with the bodies included
    (`sync_mark.py`).
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        client: NotionClient,
        settings: Settings,
        *,
        clock: Callable[[], datetime] = db.now_utc,
        sleep: Callable[[float], None] | None = None,
        asks: Asks | None = None,
        keeper: Keeper | None = None,
    ) -> None:
        self._keeper = keeper
        self._conn = conn
        self._client = client
        self._settings = settings
        self._clock = clock
        self._stop = threading.Event()
        self._sleep: Callable[[float], object] = sleep or (
            asks.wait if asks is not None else lambda seconds: self._stop.wait(seconds))
        sync = settings.sync
        self.backoff = Backoff(
            settings.host.incremental_interval_s,
            sync.backoff_floor_s,
            sync.backoff_cap_s,
            sync.backoff_recover_s,
        )
        self._asks = asks
        # When a check of a collection last failed: it is not tried again for an interval.
        self._unchecked: dict[str, datetime] = {}
        # When the schema of a collection was last read for a question, and whether it was.
        self._schemas: dict[str, tuple[datetime, bool]] = {}
        # The round of the loop: the last request before it, and whether the interval has
        # grown for it already (`_slow`).
        self._round = client.seq
        self._slowed = False
        self._ticks = 0
        self._last_tick: datetime | None = None  # when it began
        self._unserved = False  # whether Notion did not serve a pass of it (`_Outcome`)
        self._last_full: datetime | None = None
        self._incremental: dict[str, _Incremental] = {}
        self._failing: dict[str, _Failing] = {}
        # (source, kind of pass) -> the error of such a pass that would come again at
        # once (`_full_pass`, `_incremental_pass`): while it waits, the pass is not tried
        # again before the next full tick. That of a full pass stays until one goes
        # through, whatever fails meanwhile: the source is not read whole before. In
        # memory alone: after a restart one full tick finds it out anew.
        self._held: dict[tuple[str, Kind], _Held] = {}
        # The sources this process has begun a full pass of: one still with no mark is
        # read whole again by its own pass (`NoBaseline`), not by a full tick of all.
        self._tried: set[str] = set()
        # The ends of the passes of this tick that found nothing to write, recorded
        # together: at the end of it, or an interval after the first of them (`tick`).
        self._idle = IdleEnds(conn, settings.host.incremental_interval_s, clock)
        self._bodies = bodies.Worker(
            conn, client, settings, clock,
            asked=lambda: asks is not None and asks.waiting, answer=self._answer_asks)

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
            "timezone": self._settings.sync.timezone,
        }
        with write.transaction(self._conn):
            for key, value in meta.items():
                db.set_meta(self._conn, key, value, now)
            self._conn.executemany("DELETE FROM sync_meta WHERE key = ?",
                                   [(key,) for key in _LEFT_BY_OLDER])
            body_queue.ensure(self._conn)
            body_search.claim(self._conn, now)
            people.claim(self._conn, now)
            write.forget_outlived(self._conn)
            before = db.last_start(self._conn)
            if self._keeper is not None and self._keeper.had_database and before is None:
                db.set_meta(self._conn, "made_anew_at", now, now)
            write.record_process_start(self._conn, now)
        if self._keeper is not None:
            self._keeper.recorded(now, before)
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
                log.warning("%s: schema not read at start: %s", source.name,
                            advised(str(exc), exc))
        if self._settings.bodies.enabled:
            queued = self._bodies.start()
            if queued:
                log.info("%d pages queued for their bodies to be read", queued)

    # -- one tick -----------------------------------------------------------

    def tick(self) -> Kind:
        """One pass over every collection; which kind it was. A full one begins by
        discovering the data sources; an incremental one leaves out those confirmed
        gone (`_confirm_gone`), which a full one asks for again.

        A stop asked for between two collections ends the tick there. The ends of the
        passes that found nothing to write are recorded together, an interval after the
        first of them or at the end of the tick, however it ends (`idle_ends.py`).
        """
        now = self._last_tick = self._clock()
        write.schemas_not_ahead(self._conn, db.stamp(now))
        kind = self._choose(now)
        in_backoff = self.backoff.active
        whole = True
        answered = unserved = False
        found: frozenset[str] | None = None
        skipped: set[str] = set()
        # Ahead of the search too: it is part of what proves a data source gone.
        returns = write.returns(self._conn)
        if kind == "full":
            found = discover.discover(self._conn, self._client, self._settings, db.stamp(now))
        else:
            skipped = db.gone(self._conn)
        try:
            for source in sources.known(self._conn, self._settings):
                if not self._answer_asks():
                    self._rest(self._wait_left())
                if self._stop.is_set():
                    whole = False
                    break
                if source.name in skipped:
                    continue
                done = self._one_pass(source, kind, returns, in_backoff=in_backoff, found=found)
                answered = answered or done.read
                unserved = unserved or done.unserved
        finally:
            self._idle.record()
        self._ticks += 1
        # A pass that went through had its answers of Notion: one is enough, for a
        # source may always fail on its own, or be said to for its full pass while its
        # edits are read. A tick of none says that it is down.
        self._bodies.notion_answers = answered
        self._unserved = unserved
        if kind == "full" and whole:
            self._last_full = now
        if kind == "full" and whole and not self._stop.is_set():
            self._trim_journal(db.stamp(now))  # last: nothing of the tick writes after
        return kind

    def _one_pass(self, source: Source, kind: Kind, returns: Mapping[str, int], *,
                  in_backoff: bool, found: frozenset[str] | None = None) -> _Outcome:
        """The pass of `source` in a tick of `kind`, or for a question. `returns` and
        `found`: as `_confirm_gone` has them. What failed is recorded and logged, and stops
        no other collection; a failure of the database or no memory left is raised."""
        missing = self._answered_gone(source.name)
        started = self._clock()
        at = self._pass_stamp(source.name, started)
        try:
            if sources.is_pages(source):
                outside.outside_pass(self._conn, self._client, self._settings, source, at,
                                     self._idle)
            elif kind == "full":
                self._full_pass(source, at)
            else:
                self._incremental_pass(source, started, at, in_backoff)
        except TroveError as exc:
            # The pass has recorded it in sync_state and sync_runs.
            self._failed(source.name, self._kind_of(source.name, at, kind), exc)
            if isinstance(exc, SourceInTrash):
                write.told_of_the_trash(self._conn, source.data_source_id, returns)
            self._confirm_gone(source, exc, at, missing, found, returns)
            return _Outcome(isinstance(exc, _Waiting) and exc.edits_read,
                           unserved=isinstance(exc, (NotionUnavailable, RateLimited)))
        except (sqlite3.Error, MemoryError):
            # Everyone's, not the collection's: it ends the process.
            raise
        except Exception as exc:  # noqa: BLE001 - recorded and logged, see below
            # A bug of ours or an answer of a shape we do not expect: the pass
            # has recorded it as it does any error, `_failed` logs it with its
            # traceback; the other collections go on.
            self._failed(source.name, self._kind_of(source.name, at, kind), exc)
            return _Outcome(False)
        self._passed(source.name)
        self._journal_full(source.name, at, started)
        return _Outcome(True)

    # -- the questions ------------------------------------------------------

    def _answer_asks(self) -> bool:
        """Check the collections the questions wait for, one after another; false where
        Notion asked to wait meanwhile: the caller sends nothing before that is over
        (`_wait_left`)."""
        clean = True
        while (self._asks is not None and not self._stop.is_set()
               and (ask := self._asks.first()) is not None):
            mark, checked = self._client.seq, False
            name, schema = ask
            try:
                checked = self._check_schema(name) if schema else self._check(name)
                if self._client.saw_429_since(mark):
                    self._slow(self._clock())
                    clean = False
            finally:
                self._asks.settle(ask, checked)
        return clean

    def _check(self, name: str) -> bool:
        """Have the edits of the collection read, unless a pass younger than the interval
        has; whether they are. Not one that has no such pass (the pages outside databases,
        a collection gone or never read whole), nor one whose check has just failed, nor
        any for a while after a 429 (`Backoff.quiet`) or before the wait it asked for is
        over, which may be longer."""
        source = self._asked_of(name)
        if source is None:
            return False
        self._idle.record()  # what is said of the last pass to the one who asks
        now = self._clock()
        young = timedelta(seconds=self._settings.host.incremental_interval_s)
        mark = passes.success_mark(self._conn, source, db.stamp(now))
        if mark is None:
            return False
        if now - mark < young:
            return True
        failed = self._unchecked.get(source.name)
        if (failed is not None and timedelta(0) <= now - failed < young
                or self._told_to_wait(now)):
            return False
        # A 429 is not waited out here: the question has the data there are at once.
        with self._client.raising_429():
            read = self._one_pass(source, "incremental", write.returns(self._conn),
                                  in_backoff=self.backoff.active).read
        self._idle.record()
        if not read:
            self._unchecked[source.name] = self._clock()
        return read

    def _check_schema(self, name: str) -> bool:
        """Read the schema of the collection, then check its edits (`_check`), for a
        question over a field the copy does not know: Notion may have it since. Whether
        the schema is read; once an interval at most, however that went, or each misspelt
        name would be a request. A schema that changed has the next tick a full one."""
        source = self._asked_of(name)
        if source is None:
            return False
        now = self._clock()
        at, read = self._schemas.get(source.name, (None, False))
        if at is not None and timedelta(0) <= now - at < timedelta(
                seconds=self._settings.host.incremental_interval_s):
            return read
        if self._told_to_wait(now):
            return False
        self._schemas[source.name] = (now, False)
        try:
            with self._client.raising_429():
                passes.refresh_schema(self._conn, self._client, source, db.stamp(now))
        except TroveError as exc:
            log.warning("%s: schema not read for a question: %s", source.name,
                        advised(str(exc), exc))
            return False
        except (sqlite3.Error, MemoryError):
            raise  # everyone's, as in `_one_pass`
        except Exception as exc:  # logged; the sync goes on, as in `_one_pass`
            log.error("%s: schema not read for a question", source.name, exc_info=exc)
            return False
        self._schemas[source.name] = (now, True)
        self._check(name)
        return True

    def _asked_of(self, name: str) -> Source | None:
        """The collection a question is of; None for one nothing is asked of Notion for:
        the pages outside databases, one not known or confirmed gone."""
        source = sources.named(self._conn, self._settings, name)
        if source is None or sources.is_pages(source) or source.name in db.gone(self._conn):
            return None
        return source

    def _told_to_wait(self, now: datetime) -> bool:
        """Whether a 429 still keeps the questions from Notion."""
        return self.backoff.quiet(now.timestamp()) or self._wait_left() > 0

    def _wait_left(self) -> float:
        """What is left of the wait Notion asked for, in whichever round of the loop: one
        a write of the daemon met in the last holds this one too."""
        return self._client.wait_left_since(0)

    def _slow(self, now: datetime) -> None:
        """A 429 came: the interval grows, once in a round of the loop."""
        self.backoff.on_429(now.timestamp(), counted=self._slowed)
        self._slowed = True

    def _rest(self, seconds: float) -> None:
        """Sleep that long, or to a stop. The questions that come meanwhile are answered,
        and make it no longer, but for a wait Notion asked for in one of them."""
        if self._asks is None:
            self._sleep(seconds)
            return
        stretch = bodies.Stretch(seconds, self._clock, self._clock())
        while not self._stop.is_set():
            if not self._answer_asks():
                stretch = bodies.Stretch(max(stretch.left(), self._wait_left()), self._clock,
                                         self._clock())
            if (left := stretch.left()) <= 0:
                return
            self._sleep(left)

    def _answered_gone(self, collection: str) -> bool:
        """Whether Notion's last answer of the data source itself is a 404 (`GONE`)."""
        row = self._conn.execute(
            "SELECT attempt_http FROM sync_state WHERE collection = ?", (collection,)).fetchone()
        return row is not None and row[0] in GONE

    def _confirm_gone(self, source: Source, exc: TroveError, at: str, missing: bool,
                      found: frozenset[str] | None, returns: Mapping[str, int]) -> None:
        """Record that a data source is gone (`db.GONE_AT`) where the pass of it stamped
        `at`, failed with `exc`, proves it: Notion says that it is in the trash; or it
        answered 404 before the pass (`missing`) and in it, and the search of this tick
        ended without it (`found`, None when none did). The answer in the pass is told by
        `exc`: the 404 kept in `sync_state` outlives a 429, a 5xx and a lost connection.
        One Trove brought back since the tick began (`returns`, `write.returns` then) is
        not: what proves it gone may be older than that.

        Never one named in [[sources]]: it is there by the user's word, and stays told
        of as failing; nor the pages, which are no data source."""
        key = bare(source.data_source_id)
        if sources.is_pages(source) or key in {
                bare(s.data_source_id) for s in self._settings.sources}:
            return
        refused = isinstance(exc, NotionHTTPError) and exc.status in GONE
        absent = found is not None and key not in found
        if isinstance(exc, SourceInTrash) or (missing and refused and absent):
            write.confirm_gone(self._conn, source, at, returns)

    def _trim_journal(self, now: str) -> None:
        """[sync] writes_keep_days: once a full tick, however many collections it read."""
        keep = self._settings.sync.writes_keep_days
        if keep is None:
            return
        older_than = db.stamp(datetime.fromisoformat(now) - timedelta(days=keep))
        if write_journal.trim_past_keep(self._conn, older_than, now):
            # The file does not shrink (no VACUUM); its WAL is given back.
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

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

    def _failed(self, source: str, kind: Kind, exc: Exception) -> None:
        """Warn of a failed pass once per error: a source Notion keeps refusing fails
        every tick the same way, and a line a tick is thousands a day. The repeats are
        counted and said with the next line of that source (a changed error, or its
        recovery); the attempts themselves stay in `sync_runs`. An error that is no
        TroveError is a bug or an answer we do not expect: logged as an error, with
        its traceback, where alone its text is; one of another text is another error."""
        error = passes.describe(exc)
        text = error if isinstance(exc, TroveError) else str(exc)
        last = self._failing.get(source)
        # Raised again by `_raise_held`, it has the words it was recorded in, not its text.
        if last is not None and last.error == error and text in (error, last.text):
            self._failing[source] = last._replace(repeats=last.repeats + 1, ticks=last.ticks + 1)
            return
        repeated = (f" (the previous one repeated {last.repeats} more times)"
                    if last and last.repeats else "")
        if isinstance(exc, TroveError):
            log.warning("%s: %s pass failed: %s%s", source, kind, advised(error, exc), repeated)
        else:
            log.error("%s: %s pass failed: %s%s", source, kind, error, repeated, exc_info=exc)
        self._failing[source] = _Failing(error, text, 0, (last.ticks if last else 0) + 1)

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
            log.info("%s: recovered after %d failed ticks", source, last.ticks)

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
        self._idle.record()  # a full pass may take long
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
                ends=self._idle,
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
        self._raise_held(source, "full", edits_read=True)

    def _raise_held(self, source: Source, kind: Kind, *, waiting: bool = False,
                    edits_read: bool = False) -> None:
        """Raise the error held of such a pass of the source, with `waiting` only while
        the pass waits: a new exception each time, for one raised again gathers a
        traceback a tick. `edits_read`: as `_Waiting` has it."""
        held = self._held.get((source.name, kind))
        if held is not None and (held.waits or not waiting):
            raise _Waiting(held.error, edits_read=edits_read)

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

    def run(self, stop: threading.Event, still_held: Callable[[], None] = lambda: None) -> None:
        """Tick until `stop` is set, pausing between ticks as the backoff says;
        then mark the stop (`process_stopped_at`). An exception ends it unmarked:
        that is no stop on purpose. So does one of `still_held`, asked before each
        round, and before the mark, which would be taken for another's, whether the
        database is still this sync's alone (`db_lock.held`)."""
        self._stop = stop
        while not stop.is_set():
            still_held()
            self._round, self._slowed = self._client.seq, False
            began = self._clock()
            if self._due(began):
                self.tick()
            ended = self._clock()
            took = max(0.0, (ended - began).total_seconds())
            if self._client.saw_429_since(self._round):
                self._slow(ended)
                asked = self._wait_left()
                pause = max(self.backoff.interval() - took, asked)
            else:
                self.backoff.on_clean(ended.timestamp())
                asked = 0.0
                pause = max(0.0, self.backoff.interval() - took)
            if stop.is_set():
                break
            if asked > 0 and self._bodies.enabled:
                # No body is asked for while Notion asks to wait.
                self._rest(asked)
                if stop.is_set():
                    break
                pause -= asked
            self._pause(pause, stop, began=began)
            if self._keeper is not None and not stop.is_set():
                self._keeper.went_round()
        still_held()
        with write.transaction(self._conn):
            write.record_process_stop(self._conn, db.stamp(self._clock()))

    def _due(self, now: datetime) -> bool:
        """Whether a round of the loop begun at `now` has a tick: every one, but with
        `[sync] quiet_interval_s` one that long after the last tick, a full one, one
        after a tick that Notion did not serve whole, or one that tells whether Notion is
        down where the bodies cannot (`bodies.Worker.in_doubt`). A clock set back to before
        the last puts none off."""
        quiet = self._settings.sync.quiet_interval_s
        if (quiet is None or self._last_tick is None or self._unserved
                or self._bodies.in_doubt):
            return True
        return (not 0 <= (now - self._last_tick).total_seconds() < quiet
                or self._choose(now) == "full")

    def _pause(self, pause: float, stop: threading.Event, *, began: datetime) -> None:
        """The `pause` seconds before the next round of the loop, the bodies read in them.
        The last one began at `began`.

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
                self._slow(now)
                asked = self._client.wait_left_since(mark)
                since = max(0.0, (now - began).total_seconds())
                left = max(left, asked, self.backoff.interval() - since)
            if not self._bodies.enabled or left <= interval:
                self._rest(left)
                return
            to_fill = interval - (self._clock() - stretched).total_seconds()
            nap = min(left, max(0.0, to_fill, asked))
            self._rest(nap)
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


def _stop_on_signals(stop: threading.Event, asks: Asks | None = None) -> None:
    """Set `stop` on SIGTERM or SIGINT, from a thread of its own, and let go of those who
    wait on `asks`.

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
        if asks is not None:
            asks.close()

    # The pipe first: a signal the empty handler takes before it would be lost.
    # Until the handlers are in, SIGTERM ends the process as by default.
    threading.Thread(target=wait_for_a_signal, name="trove-sync-stop", daemon=True).start()
    signal.set_wakeup_fd(write_end, warn_on_full_buffer=False)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)


def main() -> None:
    """`trove-sync`: run the sync trove.toml describes until SIGTERM or SIGINT; of a file
    with [hosts], the one TROVE_HOST names, or the only one there is.

    A signal cuts short the pause a 429 asked for and sends no more requests:
    the pass under way ends as failed, its attempt with the error, and the
    writer is closed well inside launchd's ExitTimeOut.

    It ends with 2, and one line of why, when its config, its database or its write
    socket does not let it begin, another `trove-sync` on either included, when its
    SQLite cannot build the index of bodies that `[bodies]` asks for, or when its lock
    file was deleted as it worked; with 1 and a traceback when SQLite fails (damage, a
    full disk), at the start too.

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
        if settings.bodies.enabled:
            body_search.require_support()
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
    if os.environ.get("TROVE_HEARTBEAT_URL", "").strip():
        # Never the URL itself: it holds the token of a monitor.
        log.warning("TROVE_HEARTBEAT_URL does nothing any more, and no monitor is told how "
                    f"the sync does: let a script of yours ask `{INSPECT_SYNC}`, and launchd or "
                    "systemd whether trove-sync runs (README, Watching the sync), then unset it")

    stop = threading.Event()
    asks = Asks() if settings.write is not None else None
    _stop_on_signals(stop, asks)

    client = NotionClient(
        secret,
        version=settings.sync.notion_version,
        base_url=url or API_URL,
        rps=settings.sync.rps,
        stop=stop,
        token_env=settings.host.token_env,
    )
    try:
        _check_place(settings.host.db_path)
        with db_lock.held(settings.host.db_path) as still_held:
            keeper = Keeper(settings.host.db_path, db.utc_now())
            try:
                _sync(settings, client, stop, writers, peer, asks, still_held, keeper)
            except DatabaseLockGone:
                raise  # not told: the answers are of the one that may be at work by now
            except Exception as exc:
                keeper.failed(db.utc_now(), _why(exc))
                raise
            finally:
                keeper.close()
    except (DatabaseTaken, DatabaseNotOpened, DatabaseLockGone, SocketNotTaken) as exc:
        print(f"trove-sync: {exc}", file=sys.stderr)
        sys.exit(2)


def _why(exc: Exception) -> str:
    """Why the sync ended, for the file of its state, and so for the answers: with no path
    of this machine, and nothing of what is in the database."""
    if isinstance(exc, (DatabaseNotOpened, SocketNotTaken)):
        return exc.pathless
    return without_values(exc)


def _check_place(path: Path) -> None:
    """DatabaseNotOpened for a directory at `path`, and for a symbolic link to no file: the
    system and SQLite name neither. So for a file of two names, whose lock and -wal, each
    beside the name it was opened by, do not keep two syncs apart: the second takes the
    file for a new one. Before the lock, whose file would be left beside them.
    What else is wrong with the path is said by what meets it."""
    try:
        there = os.stat(path)
    except FileNotFoundError:
        if path.is_symlink():
            raise DatabaseNotOpened(
                path, f"it is a symbolic link, and there is no file at {os.path.realpath(path)}: "
                      "put the file back there, or, for a new database, an empty one") from None
        return
    except OSError:
        return
    if stat.S_ISDIR(there.st_mode):
        raise DatabaseNotOpened(path, "it is a directory: name a file in it")
    if there.st_nlink > 1:
        raise DatabaseNotOpened(
            path, "its file has another name too (a hard link), and a sync by each would not "
                  f"see the other: leave it the name {os.path.realpath(path)} alone, by "
                  'README, "One sync on a database"')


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
        # Its text names the path again.
        raise DatabaseNotOpened(path, exc.strerror or type(exc).__name__) from exc
    except sqlite3.Error as exc:
        # The low byte is the primary code, the rest says which kind of it.
        if getattr(exc, "sqlite_errorcode", 0) & 0xFF in _NOT_LET_IN:
            raise DatabaseNotOpened(path, str(exc)) from exc
        raise


def _sync(settings: Settings, client: NotionClient, stop: threading.Event,
          writers: accounts.Accounts, peer: Peer | None, asks: Asks | None = None,
          still_held: Callable[[], None] = lambda: None,
          keeper: Keeper | None = None) -> None:
    """Open the database and run the sync on it, with the socket for writes where
    there is a [write], until `stop`; the database closed at the end, however it ends."""
    # The place of the socket before anything is written: an older daemon, which takes no
    # lock on the database, is met there, and writes on once this one is refused.
    place = Place(settings.write.socket) if settings.write is not None else None
    conn: db.WriterConnection | None = None
    server: WriteServer | None = None
    try:
        conn = _open(settings.host.db_path)
        if keeper is not None:
            keeper.shown_as(settings.host.db_path)  # a new database is there only now
        # Rows an older daemon wrote, before anything else writes the journal.
        scrubbed = write_journal.scrub_signed_links(conn, stop)
        if scrubbed:
            log.info("journal: signed links of files Notion hosts taken out of %d rows",
                     scrubbed)
        scrubbed = people.scrub(conn, stop, exclude=settings.sync.exclude)
        if scrubbed:
            log.info("what is not kept of a person taken out of %d rows", scrubbed)
        if stop.is_set():
            # Rows may be left: no start is recorded (`people.claim`), the next goes on.
            return
        runner = Runner(conn, client, settings, asks=asks, keeper=keeper)
        runner.start()
        if settings.write is not None:
            profiles = ProfileStore(
                settings.write.profiles, lambda: sources.names(conn, settings)
            )
            server = WriteServer(
                settings.write.socket,
                WriteService(conn, client, settings, profiles, accounts=writers, asks=asks),
                peer=peer,
                place=place,
            )
            server.start()
        runner.run(stop, still_held)
    finally:
        # Nobody answers the questions any more, however the runner ended.
        if asks is not None:
            asks.close()
        # The socket first: a write under way ends before the writer closes.
        if server is not None:
            server.close()
        elif place is not None:
            place.release()
        if conn is not None:
            db.close_writer(conn, settings.host.db_path)
