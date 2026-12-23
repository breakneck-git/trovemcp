"""The ends of the passes that found nothing to write, recorded in one transaction.

On a tick with nothing new every collection has a pass that lists no edit. Recorded each
by itself, their ends are as many commits of the same few pages of the database, all day
long. The runner keeps them instead (`IdleEnds`) and records them at the end of the tick,
or sooner: before the first rows a pass writes (`Attempt.begin`), at the beginning of one
after a long silence (`Attempt.begin_after`), before a full pass, with the end of a pass
that failed, and once the first of them has been kept for an interval of the ticks: with
many collections, or a Notion slow to answer, a tick takes minutes.

A process killed in a tick loses the ends kept so far, and nothing else: the next passes
read from the marks before them, and what they list again is stored as it is.

What is kept is what to write, never a row as it was read: the thread of the writes
changes other columns of `sync_state` meanwhile.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

from trove import db
from trove.sync import write


@dataclass(frozen=True)
class _End:
    collection: str
    started_at: str
    counters: write.RunCounters


class IdleEnds:
    """The ends kept, in the order the passes ended. An end that comes `keep_s` seconds or
    more after the first of them is recorded with them all; with none, each is recorded as
    it comes, for a pass that no tick follows."""

    def __init__(self, conn: sqlite3.Connection, keep_s: float = 0,
                 clock: Callable[[], datetime] = db.now_utc) -> None:
        self._conn = conn
        self._keep = timedelta(seconds=keep_s)
        self._clock = clock
        self._ends: list[_End] = []
        self._since = clock()  # when the first of them was kept

    def add(self, collection: str, started_at: str, counters: write.RunCounters) -> None:
        """The incremental pass of `collection` begun at `started_at` ended well and wrote
        no row. It is recorded now, with those kept, where the first of them has waited long
        enough. So is one that ends a failure: until then every answer says that the last
        attempt failed. An end that could not be recorded now is not kept: the caller
        records the pass as failed."""
        end = _End(collection, started_at, counters)
        now = self._clock()
        if not self._ends:
            self._since = now
        self._ends.append(end)
        # `abs`: the clock may go back.
        if abs(now - self._since) >= self._keep or self._failing(collection):
            try:
                self.record()
            except BaseException:
                if end in self._ends:
                    self._ends.remove(end)
                raise

    def holds(self, collection: str, started_at: str) -> bool:
        """Whether the end of that pass is kept, not recorded yet."""
        return any((e.collection, e.started_at) == (collection, started_at) for e in self._ends)

    def record(self) -> None:
        """Record the ends kept, if any."""
        if self._ends:
            with self.recorded():
                pass

    @contextmanager
    def recorded(self) -> Iterator[None]:
        """One transaction that records the ends kept, then what the caller writes in it."""
        with write.transaction(self._conn):
            for end in self._ends:
                self._write(end)
            yield
        self._ends.clear()

    def _write(self, end: _End) -> None:
        """One end; nothing where it is recorded already: an interrupt right after the
        COMMIT leaves it kept, and its counters are a sum. No two passes of a collection
        share a stamp (`Runner._pass_stamp`)."""
        ended = self._conn.execute(
            "SELECT 1 FROM sync_state WHERE collection = ? AND success_at = ?",
            (end.collection, end.started_at)).fetchone()
        if ended is not None:
            return
        write.record_idle(self._conn, end.collection, end.started_at, end.counters)

    def _failing(self, collection: str) -> bool:
        """Whether the last attempt recorded of the collection ended with an error."""
        return self._conn.execute(
            "SELECT 1 FROM sync_state WHERE collection = ? AND attempt_error IS NOT NULL",
            (collection,)).fetchone() is not None


class Attempt:
    """An attempt of a pass that may end with nothing written: its beginning is recorded
    only once there is something to write, for its end records the same, or at once after
    a long silence (`begin_after`)."""

    def __init__(self, conn: sqlite3.Connection, ends: IdleEnds, collection: str,
                 at: str) -> None:
        self._conn, self._collection, self._at = conn, collection, at
        self.ends = ends
        # The kind it was recorded to begin as; None before that.
        self.begun: str | None = None

    def begin_after(self, minutes: float) -> None:
        """Record that the attempt begins, now, where the last one recorded of the
        collection is older than half of `minutes`, or there is none. `minutes` is the age
        past which an answer says that no attempt is made (`[sync] stale_after_minutes`):
        a pass begun short of it may wait past it for Notion, and half is left for that. A
        longer wait after a shorter silence is still told as no attempt, until its end is
        recorded.

        Nothing is written while each tick begins sooner than half of `minutes` after the
        one before. With `stale_after_minutes` near twice `incremental_interval_s` or under
        it, the beginning is written on every tick: two commits for each collection, as the
        end of a pass whose beginning is recorded is written at once too, not kept."""
        row = self._conn.execute("SELECT attempt_at FROM sync_state WHERE collection = ?",
                                 (self._collection,)).fetchone()
        last = None if row is None else row[0]
        if last is None or (datetime.fromisoformat(self._at) - datetime.fromisoformat(last)
                            > timedelta(minutes=minutes / 2)):
            self.begin()

    def begin(self, kind: str | None = None) -> None:
        """Record that the attempt begins, with the ends kept: before the first rows it
        writes, and before a sweep (`kind` "full"), one the attempt became on its way too.
        Called again, it writes nothing."""
        kind = kind or self.begun or "incremental"
        if self.begun == kind:
            return
        with self.ends.recorded():
            write.begin_attempt(self._conn, self._collection, kind, self._at)
        self.begun = kind
