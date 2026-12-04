"""Bodies of pages kept in the database: the queue worked between ticks.

When [bodies] is on, the sync reads the body of each queued page
(`body_queue`) in the pause after a tick of properties: properties come first,
a body is read only in the time left before the next tick, and no more than
`[bodies] rpm` requests a minute go to it. The body is read and rendered as
`read_body` reads and renders it — the children of the page level by level by
`body_read.Reader`, `body.render` — so a stored body and a live one of the same
tree are the same bytes. The page itself is not asked for: the sync knows it
is a page.

A read writes its row of `bodies` and takes the page off the queue in one
transaction. A body past `read_body`'s limits is a row with no text and
`too_large`. A read that fails writes no part of the body: the old one stays,
the queue keeps the page with its error and a time before which it is not
tried again. A read that gets no answer at all (network, 429, a stop) ends the
round and leaves the queue as it was.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime, timedelta

from trove import body, db, sources
from trove.notion import NotionClient
from trove.settings import Settings
from trove.sync import body_queue, passes
from trove.sync.body_read import Reader
from trove.sync.write_journal import Failed
from trove.write_values import Refused

log = logging.getLogger("trove.sync.bodies")

# A failed read waits this long before its next try, doubled with each failure
# up to the cap.
RETRY_BASE_S = 60
RETRY_CAP_S = 6 * 3600


class _Reading:
    """One body under way: its queue row, its reader and where the read is."""

    def __init__(self, item: tuple[str, str, str, int], reader: Reader, began: str) -> None:
        self.item = item
        self.reader = reader
        self.began = began
        self.steps = reader.steps(item[0])


class Worker:
    """Reads queued bodies within the budget of `[bodies] rpm`. A body's
    requests are known only once it is read: one that takes more than the
    budget left is owed by the next round."""

    def __init__(self, conn: sqlite3.Connection, client: NotionClient, settings: Settings,
                 clock: Callable[[], datetime]) -> None:
        self._conn = conn
        self._client = client
        self._settings = settings
        self._clock = clock
        self._owed = 0.0
        # The body being read when a pause ended, read on in the next.
        self._reading: _Reading | None = None

    def start(self) -> int:
        """Drop the bodies of pages no longer kept (a collection turned to
        `bodies = false`, or left out) and queue `first` the pages of the
        collections that keep bodies and have none yet; how many."""
        keeping = self._keeping()
        with db.transaction(self._conn):
            body_queue.forget_unkept(self._conn, keeping)
            return body_queue.first(self._conn, keeping, db.stamp(self._clock()))

    def drain(self, seconds: float, stop: threading.Event) -> float:
        """Read queued bodies for at most `seconds`, spending at most
        `rpm × seconds / 60` requests less what earlier rounds overspent; the
        seconds of the pause left. A body still being read when the pause ends
        is left between two requests and read on from there in the next round,
        before any other: the properties wait for no body longer than one
        request."""
        deadline = self._clock() + timedelta(seconds=seconds)
        if not self._settings.bodies.enabled:
            return seconds
        budget = self._settings.bodies.rpm * seconds / 60 - self._owed
        keeping = self._keeping()
        while budget >= 1 and not stop.is_set() and self._clock() < deadline:
            if self._reading is None:
                item = self._next(keeping)
                if item is None:
                    break
                self._reading = _Reading(item, Reader(self._client), db.stamp(self._clock()))
            reading = self._reading
            spent = reading.reader.gets
            outcome = self._read(reading, deadline, stop)
            budget -= reading.reader.gets - spent
            if outcome is None:
                break  # the pause ended under way: the body is read on next round
            self._reading = None
            if not outcome:
                break
        self._owed = max(0.0, -budget)
        return max(0.0, (deadline - self._clock()).total_seconds())

    def _keeping(self) -> list[str]:
        """The data sources whose bodies are kept."""
        return [s.data_source_id for s in sources.known(self._conn, self._settings)
                if self._settings.keeps_bodies(s)]

    def _next(self, keeping: list[str]) -> tuple[str, str, str, int] | None:
        """The page to read next: (id, `queued_at`, `last_edited_time`, attempts),
        the most recently edited first; None when none is due."""
        if not keeping:
            return None
        row = self._conn.execute(
            "SELECT q.page_id, q.queued_at, p.last_edited_time, q.attempts "
            "FROM body_queue q JOIN pages p ON p.id = q.page_id "
            "WHERE p.gone_at IS NULL AND (q.not_before IS NULL OR q.not_before <= ?) "
            f"AND p.data_source_id IN ({', '.join('?' * len(keeping))}) "
            "ORDER BY q.reason = 'refresh' DESC, p.last_edited_time DESC, q.page_id LIMIT 1",
            (db.stamp(self._clock()), *keeping),
        ).fetchone()
        return None if row is None else (row[0], row[1], row[2], row[3])

    def _read(self, reading: _Reading, deadline: datetime, stop: threading.Event
              ) -> bool | None:
        """Read on one body until it is read, the pause ends or a stop is asked
        for, and write what came of it; whether Notion could be reached, None
        when the read was left under way."""
        page_id, queued_at, edited_at, attempts = reading.item
        reader = reading.reader
        try:
            tree = self._walk(reading, deadline, stop)
            if tree is None:
                return None
            rendered = body.render(tree)
        except Refused as exc:
            if exc.code != "body_too_large":
                self._unexpected(page_id, queued_at, attempts, exc)
            else:
                too_large = json.dumps({"blocks": reader.blocks, "gets": reader.gets})
                self._store(page_id, queued_at, (None, None, None), edited_at, reading.began,
                            too_large)
        except Failed as exc:
            if not exc.answered:
                # No answer came at all (network, 429, a stop): the body is not
                # to blame, and the next one would meet the same. The round ends
                # and the queue stays as it was. An answer Notion left
                # incomplete is the body's: it waits its turn like a refusal.
                return False
            self._failed(page_id, queued_at, attempts, exc.message)
        except (sqlite3.Error, MemoryError):
            raise  # everyone's, not this body's: it ends the process
        except Exception as exc:
            self._unexpected(page_id, queued_at, attempts, exc)
        else:
            self._store(page_id, queued_at,
                        (rendered.markdown, rendered.version, int(rendered.lossless)),
                        edited_at, reading.began, None)
        return True

    def _walk(self, reading: _Reading, deadline: datetime, stop: threading.Event
              ) -> list[dict] | None:
        """The body's tree, read on request by request; None when the pause
        ends or a stop is asked for first. The first request is not checked:
        the round's own check let it through."""
        try:
            next(reading.steps)
            while not stop.is_set() and self._clock() < deadline:
                next(reading.steps)
        except StopIteration as done:
            tree: list[dict] = done.value
            return tree
        return None

    def _store(self, page_id: str, queued_at: str, text: tuple, edited_at: str, now: str,
               too_large: str | None) -> None:
        """Write the body and take the page off the queue, unless it was queued
        anew while it was read: then it is read again. A page taken off the
        queue meanwhile — gone, out of the window — gets no body."""
        with db.transaction(self._conn):
            if self._conn.execute(
                "SELECT 1 FROM body_queue WHERE page_id = ?", (page_id,)
            ).fetchone() is None:
                return
            self._conn.execute(
                "INSERT OR REPLACE INTO bodies(page_id, markdown, body_version, lossless, "
                "render_rev, page_edited_at, synced_at, too_large, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                (page_id, *text, body.RENDER_REV, edited_at, now, too_large),
            )
            self._conn.execute(
                "DELETE FROM body_queue WHERE page_id = ? AND queued_at = ?", (page_id, queued_at))

    def _unexpected(self, page_id: str, queued_at: str, attempts: int,
                    exc: Exception) -> None:
        """A bug of ours or a block of a shape we do not expect: logged with its
        traceback and tried again later, as a failed read; the other bodies go on."""
        log.error("body of %s not read", page_id, exc_info=exc)
        self._failed(page_id, queued_at, attempts, passes.describe(exc))

    def _failed(self, page_id: str, queued_at: str, attempts: int, error: str) -> None:
        wait = min(RETRY_CAP_S, RETRY_BASE_S * 2 ** attempts)
        not_before = db.stamp(self._clock() + timedelta(seconds=wait))
        log.warning("body of %s not read (try %d, next after %s): %s",
                    page_id, attempts + 1, not_before, error)
        with db.transaction(self._conn):
            # Only the queuing that was read takes the failure: a page queued
            # anew while it was read is tried again at once, its body's error
            # as it was.
            if self._conn.execute(
                "UPDATE body_queue SET attempts = attempts + 1, last_error = ?, not_before = ? "
                "WHERE page_id = ? AND queued_at = ?", (error, not_before, page_id, queued_at),
            ).rowcount:
                self._conn.execute("UPDATE bodies SET error = ? WHERE page_id = ?",
                                   (error, page_id))
