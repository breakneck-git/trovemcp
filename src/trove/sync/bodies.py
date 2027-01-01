"""Bodies of pages kept in the database: the queue worked between ticks.

When [bodies] is on, the sync reads the body of each queued page
(`body_queue`) in a stretch after each tick of properties, and no more than
`[bodies] rpm` requests a minute go to it. The requests are a bucket filled at
rpm, never fuller than one `incremental_interval_s` of them (`_bucket`); the
stretch is the pause before the next tick, and at least the time the bucket
takes at `[sync] rps` (`due`): a tick longer than the interval leaves no pause,
and the bodies still get their share. A pause longer than the interval, as after
a 429, is several stretches an interval apart, the bucket filled anew for each
(`Runner._pause`). So properties wait for bodies at most
that long and one request more, but for a body read empty: its page and the pages
and databases above are read whether they are in the trash, up to `body_read.ABOVE_MAX`
requests past the stretch. A request that meets a 429 ends the round, and slows
the sync as one of a tick does (`Runner._pause`).
A new process starts with the bucket empty.
The body is read and rendered as
`read_body` reads and renders it — the children of the page level by level by
`body_read.Reader`, `body.render` — so a stored body and a live one of the same
tree are the same bytes. The page itself is not asked for: the sync knows it
is a page.

A read writes its row of `bodies` and takes the page off the queue in one
transaction. A body past `body_read.TREE_*` is a row with no text and `too_large`,
the bounds it was read under in it: a start under others reads it anew. A read
that fails writes no part of the body: the old one stays, the queue keeps the page
with its error and a time before which it is not tried again. A 5xx left after the
client's tries, an answer that is no JSON or one that does not come in time
(`NotionUnavailable.reached`) is such a failure where a pass of the last tick went
through (`Worker.notion_answers`), and the round goes on with the next page: a page Notion
never gives would hold all the others. One on another page, not failed before,
with no body read to its end since may be an outage begun after the passes
(`Worker._down`): it ends the round and leaves that page's queuing as it was, and
each round after asks for one page not asked yet, until Notion answers for a body or
none is left to ask for while the passes go through. It was no outage then, and each
of these pages takes the failure it had (`Worker._blame`): left as they were, all of
them would be asked again for each that failed. A tick with no pass gone through after
it says that it was one, and none of them takes it. With `[sync] quiet_interval_s` an outage
between two ticks that meets only pages that failed before, or the one page queued, brings no
tick to tell it: each try in it counts, so they may wait past its end, `UNSERVED_CAP_S` at
most. A read that failed so begins anew at
its next try, `UNSERVED_CAP_S` later at most: under a page put in the trash meanwhile
Notion gives the rest of it empty, and the two parts would make no body the page ever
had. The same where no pass went through is Notion's own, and like a 429 or a stop ends
the round and leaves the queue as it was. So does a connection that fails, the first time:
it may be the network. A second time on the same page, with no request of its body answered
more, is such a failure too, for a page not failed before only with a tick gone through in
between (`Worker._cuts`), which it calls for (`Worker.in_doubt`). A page that failed so is
failed again by the first cut of its next try, and the round goes on, where as many requests of
its body were answered as then: the place tells the page from the network. Cut off elsewhere it
is read on from there, as one cut off for the first time. A page that does not answer in
time takes the client's tries of 10 s each: a round begins none once its stretch is
over, so the next tick waits for one such page at most. A body is
read request by request, and a pause that ends under way leaves it for the next. A
read that met a write of the page through the daemon — queued anew while it was
read, or a write still under way when it ends — is no copy: Notion may have
answered part of it before the write and part after; the old copy stays and the
page is read again.

Notion gives the body of a page under one in the trash empty, and serves the page
itself in the trash too, its parent as it was. A body read empty is checked
unless an empty copy of the page as it is stands before it (`Worker._emptied`):
the page and the pages above it are read by id, and where some are in the trash
the read is not kept, the copy before (if any) stays, and the page waits as a
failed read does, its error `body_held.held` naming the topmost of them, a database
whose rows went with it too, until that page, or a row of that database, is written
back live (`body_queue.release`). A page that goes to the trash while its body is read gives
nothing under a block that has children, and one there itself no body at all (404):
`body_read.Reader.listed` looks at the trash itself then, and the read ends the same way, but
that its page and those above are read within the stretch.

The requests a round sends for the bodies of a collection, and how many of its
bodies it finished, are added to the collection's `sync_runs` row of kind
`bodies` of the hour the round began in: requests a body (Z13), and the 429s
they met. A request is counted when sent,
in the round that sent it; a body is counted in the round that finished it.

A body is stamped with when Notion read it (the Date of its first answer less
the round trip); read in the minute of the page's last edit, it is read again
after that minute (`same_minute`): Notion's `last_edited_time` is to the minute.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import NamedTuple

from trove import body, body_held, body_search, db, sources
from trove.notion import REQUEST_S, NotionClient
from trove.settings import EDIT_TIME_STEP_S, Settings
from trove.sync import body_queue, body_read, pages, passes, write
from trove.sync.body_read import Reader
from trove.sync.write_journal import Failed, queue_first
from trove.write_base import (
    Refused,
)

log = logging.getLogger("trove.sync.bodies")

# A failed read waits this long before its next try, doubled with each failure
# up to the cap.
RETRY_BASE_S = 60
RETRY_CAP_S = 6 * 3600
# The cap where Notion did not serve the read (`NotionUnavailable.reached`): it may be
# an outage of bodies alone, which the passes do not tell, and that ends.
UNSERVED_CAP_S = 30 * 60
# The longest a page that failed so many times (the index) may be put off, a little over:
# from the last on it is the cap. By `RETRY_CAP_S`, also where Notion did not serve the read:
# the queue does not say by which cap a page waits. `Worker._due` compares with these times,
# reckoned once a query: reckoned for each row they were most of its time.
_PUT_OFF_S = [min(RETRY_CAP_S, RETRY_BASE_S << n) + RETRY_BASE_S
              for n in range((RETRY_CAP_S // RETRY_BASE_S).bit_length() + 1)]
_PUT_OFF_TO = (f"CASE min(q.attempts, {len(_PUT_OFF_S) - 1}) "
               + " ".join(f"WHEN {n} THEN ?" for n in range(len(_PUT_OFF_S))) + " END")
# After a read that failed no failed body is tried again for this many times as long as
# that read took: all the tries again take a quarter of the time at most, however many
# bodies fail and however long each takes, and the rest is for the bodies not failed.
# A cut that is not held against the page (`Worker._cuts`) is not counted and ends its round:
# the first of a page, one at another place than it failed at, and the first after a restart
# or an outage cost the others what was left of a round besides.
RETRY_REST = 3
# The longest one try of a request takes, the wait before it is sent again with it. The
# clock may say more of it, the host asleep meanwhile: no more is counted (`Worker._took`).
TRY_MAX_S = REQUEST_S + 1
# A body is read again this long after it was last read (`sweep`): not every change of it
# moves the `last_edited_time` of the page. Seen live: a block deleted through the API moves
# none, nor does one brought back, a paragraph of the top level or in a toggle, a copy of a
# synced block; nor a page under it that goes to the trash, comes back or is moved, nor a page
# or a database under it renamed (a page made there does). An edit of a nested block moves it.
# So does a block of the top level a person deletes in the app; one in a toggle was not
# tried. An edit of a synced block moves that of the page of the original, not of the page
# that holds a copy: of that one only `body_version` is behind till then, for the text of a
# synced block, the original or a copy, is not rendered (`body.to_read`).
SWEEP_S = 7 * 24 * 3600
# The bodies due for that are looked for no more often than this: each look reads the
# whole of `bodies`, its text too, in a transaction that keeps every other write waiting.
SWEEP_EVERY_S = 3600
# While a call through the daemon is under way, the build of the index looks this often
# whether it is over (`Worker._index`).
CALL_LOOK_S = 0.05
# A body read before the end of the minute of its `last_edited_time` is read
# again after it.
SAME_MINUTE_S = EDIT_TIME_STEP_S
# The least taken off an answer's Date for when Notion read the body: the Date
# is to the second, and the read began before it was stamped.
MIN_LEAD_S = 2
# A Date further than this from the host's clock is not taken for when Notion
# read the body: the host's clock is.
MAX_SKEW_S = 300
# The reasons a page is queued for that its `last_edited_time` may not show: a
# body written through the daemon (its pages row not read since), a second edit
# in the minute of the last (`same_minute`).
_UNSEEN_BY_EDIT_TIME = ("refresh", "same_minute")


def _edit_time(page_id: str, text: str) -> datetime | None:
    """A page's `last_edited_time` as the sync stored it, read by the sync's one
    rule (`pages.edited_at`); None when it is no time with a zone, as a row
    stored before that rule may hold."""
    try:
        return pages.edited_at({"id": page_id, "last_edited_time": text})
    except pages.EditTimeRefused:
        return None


def _moment(text: str) -> datetime:
    """A time of the database (`db.stamp`) or of Notion, as a datetime."""
    return datetime.fromisoformat(text)


# A queued page (id, `queued_at`, `last_edited_time`, attempts) and its collection.
_Item = tuple[tuple[str, str, str, int], str]


class Stretch:
    """The seconds left of a stretch, or of a pause of the runner, by the host's clock. It
    is read before every request, and time between two readings that goes back counts as
    none: the clock set back leaves no more than was left."""

    def __init__(self, seconds: float, clock: Callable[[], datetime], began: datetime) -> None:
        self._left = seconds
        self._clock = clock
        self._read = began

    def left(self) -> float:
        now = self._clock()
        self._left -= max(0.0, (now - self._read).total_seconds())
        self._read = now
        return max(0.0, self._left)


class _Reading:
    """One body under way: its queue row, its collection, its reader and where
    the read is."""

    def __init__(self, item: tuple[str, str, str, int], collection: str, reader: Reader,
                 began: str) -> None:
        self.item = item
        self.collection = collection
        self.reader = reader
        self.began = began
        # A request of the tree got no answer: the steps send it again.
        self.cut = False
        # The page was looked for in the trash, listed empty, and is out of it.
        self.looked = False
        self.start()
        # The seconds its requests took of the time of the bodies (`Worker._took`).
        self.took = 0.0

    def start(self) -> None:
        """The read from its first listing on."""
        self.steps = self.reader.steps(self.item[0])
        next(self.steps)  # to just before the first request: none is sent


class _Unserved(NamedTuple):
    """A read Notion did not serve, not written down as the page's failure yet."""

    queued_at: str
    error: str
    at: datetime


class _Cut(NamedTuple):
    """A read whose connection failed: not held against the page yet, or `failed`."""

    queued_at: str
    answered: int  # its requests answered by then (`_answered`)
    told: bool  # the next one is the page's failure: a tick went through since, or needs not
    failed: bool = False  # it was the page's failure: the body is read from the start again


def _answered(reading: _Reading) -> int:
    """The requests of this body answered so far, those of the look for the trash with them."""
    return reading.reader.gets - reading.reader.unanswered


class Worker:
    """Reads queued bodies within the budget of `[bodies] rpm`, request by
    request: a body that takes more than a round's budget or pause is read on
    in the next round."""

    def __init__(self, conn: sqlite3.Connection, client: NotionClient, settings: Settings,
                 clock: Callable[[], datetime], *,
                 asked: Callable[[], bool] = lambda: False,
                 answer: Callable[[], bool] = lambda: True) -> None:
        self._conn = conn
        self._client = client
        self._settings = settings
        self._clock = clock
        # Whether a question waits for a check, and the runner's answer to it, false where
        # Notion asked to wait in it (`Runner._answer_asks`): between two requests of the
        # bodies, or two batches of their index.
        self._asked, self._answer = asked, answer
        # The body being read when a pause ended, read on in the next.
        self._reading: _Reading | None = None
        # The pages Notion failed to give since a body was last read to its end, or refused:
        # the first of them failed, another says that Notion may be down (`_read`), and its
        # failure waits here until that is known (`_blame`); None where there is none to
        # write down: it is, or the passes met the outage too (`drain`). None is asked for
        # again before that. In memory alone: after a restart each is asked
        # for again, and the next one is again failed itself.
        self._down: dict[str, _Unserved | None] = {}
        # The rest of the tries again (`RETRY_REST`): when a read last failed, and the
        # seconds from then on without one. In memory alone: a restart costs one try more.
        self._rested = clock()
        self._rest_s = 0.0
        # Whether a try again failed since a body not failed was last taken: one of those
        # is next (`_next`). Kept from tick to tick: where one failed read takes the whole
        # bucket, the rest is over by the next one. In memory alone, as the rest is.
        self._others_next = False
        # The pages whose connection failed while the passes went through, by id: the last
        # time, kept when it was the page's failure too. In memory alone: a restart costs one
        # more such try.
        self._cuts: dict[str, _Cut] = {}
        self._notion_answers = False
        # The requests in the bucket when it was last filled (`_bucket`), and
        # when. A new process starts with it empty: restarts in a row send no
        # more than rpm. Below zero, what a round spent over its budget, owed by
        # the rounds after.
        self._carried = 0.0
        self._filled = clock()
        # What is left of the time to the next look for the bodies due for the weekly check
        # (`_sweep`); None in a new process, whose first round looks.
        self._sweep_in: Stretch | None = None
        # A write journaled `pending` before this is one an earlier process left:
        # no write of this one is under way under it (`_written`).
        self._born = db.utc_now()

    def start(self) -> int:
        """Drop the bodies of pages no longer kept (a collection turned to
        `bodies = false`, or left out) and queue `first` the pages of the
        collections that keep bodies and have none yet; how many. The index of
        their text is begun where none can be gone on with (`body_search.ensure`),
        and the rounds build it (`drain`)."""
        keeping = self._keeping()
        now = db.stamp(self._clock())
        with db.transaction(self._conn):
            body_queue.forget_unkept(self._conn, keeping)
            body_search.ensure(self._conn, now)
            body_queue.unmoved(self._conn)
            body_queue.render(self._conn, body.RENDER_REV, now)
            body_queue.bounds(self._conn, body_read.TREE_BLOCKS_MAX,
                              body_read.TREE_GETS_MAX, now)
            queued = queue_first(self._conn, keeping, now)
            body_queue.count(self._conn, keeping, now)
            return queued

    @property
    def enabled(self) -> bool:
        """Whether bodies are kept at all ([bodies] on)."""
        return self._settings.bodies.enabled

    @property
    def notion_answers(self) -> bool:
        """Whether Notion answers, as the passes of the last tick found it: the runner
        says so after each (`Runner.tick`). Unless it does, no such failure is a page's own."""
        return self._notion_answers

    @notion_answers.setter
    def notion_answers(self, answers: bool) -> None:
        self._notion_answers = answers
        self._cuts = {page_id: cut._replace(told=True)
                      for page_id, cut in self._cuts.items()} if answers else {}

    @property
    def in_doubt(self) -> bool:
        """Whether Notion may be down since the last tick: it failed to give a body, and
        none was read since, or the connection failed on a page not failed before. The
        passes of the next tick tell (`notion_answers`)."""
        if not all(cut.told for cut in self._cuts.values()):
            return True
        return bool(self._down) and bool(self._down_in(self._there(self._keeping())))

    def _cap(self) -> float:
        """The most requests the bucket holds: those of one interval at rpm, and
        never less than one, so any rpm reads in the end."""
        return max(1.0, self._settings.bodies.rpm * self._settings.host.incremental_interval_s
                   / 60)

    def _bucket(self, now: datetime) -> float:
        """The requests the bodies may send at `now`: those left or owed when the
        bucket was last filled and rpm of them a minute since, no more than
        `_cap`."""
        earned = self._settings.bodies.rpm * max(0.0, (now - self._filled).total_seconds()) / 60
        return min(self._carried + earned, self._cap())

    def due(self) -> float:
        """The seconds the requests in the bucket take at `[sync] rps`: the least
        stretch the bodies get after a tick. None owed or with bodies off, 0."""
        if not self.enabled:
            return 0.0
        return max(0.0, self._bucket(self._clock())) / self._settings.sync.rps

    def drain(self, seconds: float, stop: threading.Event) -> float:
        """Read queued bodies for at most `seconds` and the requests in the
        bucket (`_bucket`); the seconds of the stretch left. What a round leaves
        unspent stays in the bucket, but a round with nothing to read (or no
        answer from Notion) keeps no more than one request: an idle queue saves
        no burst for later. What a round spent over its budget (the pages above
        a body read empty are read past it, `_in_trash`) is carried as a debt,
        and the rounds after read nothing until it is paid. A body still being
        read when either runs out is left between two requests and read on from
        there in the next round, before any other, unless its queuing changed
        meanwhile: a body longer than a round is still read whole. So is one read while a
        question waits for a check, which goes between two requests. The client's
        repeats of a request are paid from the budget too: they are sent as it is.

        The index of the bodies' text, while it is being built, comes first
        (`_index`) and may take the whole stretch. It sends no request, and the bucket
        is read after it: the requests earned meanwhile are there."""
        began = self._clock()
        stretch = Stretch(seconds, self._clock, began)
        if not self.enabled:
            return seconds
        if body_search.building(self._conn):
            if not self._index(stretch, stop):
                return stretch.left()  # no body is asked for while Notion asks to wait
            began = self._clock()
        budget = self._bucket(began)
        # Spent, unless the round ends with some left or owed.
        self._carried, self._filled = 0.0, began
        if not self.notion_answers:  # down for the passes too: no page's own failure
            self._down = dict.fromkeys(self._down)
        idle = False
        keeping = self._keeping()
        there = self._there(keeping)
        self._sweep(keeping, began)
        spent_by: dict[str, write.RunCounters] = {}
        batch: list[str] = []
        while budget >= 1 and not stop.is_set() and stretch.left() > 0:
            if self._asked() and not self._answer():
                break  # no body is asked for while Notion asks to wait
            if self._reading is not None and not self._still_queued(self._reading):
                self._reading = None  # gone, or queued anew: read anew if at all
            if self._reading is None:
                found = self._next(there, batch, int(budget))
                if found is None:
                    idle = True
                    break
                reader = Reader(self._client, body_read.TREE_GETS_MAX, resumable=True)
                self._reading = _Reading(*found, reader, db.stamp(self._clock()))
            reading = self._reading
            spent, repeats = reading.reader.gets, self._client.pauses()
            met_429 = self._client.stats().http_429
            # The wait a 429 asks for is the runner's (`Runner._pause`): waited
            # out in here, it would hold the next tick once for each retry.
            with self._client.raising_429():
                outcome = self._read(reading, stretch, spent + budget, stop)
            budget -= reading.reader.gets - spent + self._client.pauses() - repeats
            counters = spent_by.setdefault(reading.collection, write.RunCounters())
            counters.requests += reading.reader.gets - spent
            counters.http_429 += self._client.stats().http_429 - met_429
            counters.pages_read += outcome is True
            if outcome is None:
                if self._asked() and not reading.cut:
                    continue  # it made way for a question, and is read on after it
                break  # the round ended under way: the body is read on next round
            self._reading = None
            if not outcome:
                idle = True  # Notion could not be reached: nothing read meanwhile
                break
        self._carried = min(budget, 1.0) if idle else budget
        hour = write.hour_of(db.stamp(began))
        with db.transaction(self._conn):
            body_queue.count(self._conn, keeping, db.stamp(self._clock()))
            # A collection is here only when a body of it was read on: a
            # round that read none writes no row.
            for collection, counters in spent_by.items():
                write.add_to_hour(self._conn, "bodies", collection, hour, counters)
        return stretch.left()

    def _sweep(self, keeping: list[str], now: datetime) -> None:
        """Queue the bodies due for the weekly check (`body_queue.sweep`), unless that was
        done less than `SWEEP_EVERY_S` ago, as the rounds count it: a clock set back puts off
        no look."""
        if self._sweep_in is not None and self._sweep_in.left() > 0:
            return
        with db.transaction(self._conn):
            body_queue.sweep(self._conn, keeping, db.stamp(now - timedelta(seconds=SWEEP_S)),
                             db.stamp(now))
        self._sweep_in = Stretch(SWEEP_EVERY_S, self._clock, now)

    def _index(self, stretch: Stretch, stop: threading.Event) -> bool:
        """Build the index of the bodies' text on (`body_search.build`), each batch a
        transaction of its own, until it is whole, the stretch is over or a stop is
        asked for. One batch at least: with no pause left between ticks it ends too.

        A batch holds the database for seconds, and a call through the daemon asks it
        some ten times: none begins while a call is under way, but for the first, at the
        end of the stretch. So a call waits for the batch it found and one more a stretch
        at most, and calls without a break do not keep the build from its end. A question
        that waits for a check waits for the batch it found. False where Notion asked to
        wait in one."""
        built = False
        while body_search.building(self._conn) and not stop.is_set():
            if self._asked() and not self._answer():
                return False
            while self._client.calls_under_way() and stretch.left() > 0:
                if stop.wait(CALL_LOOK_S):
                    return True
            if built and stretch.left() <= 0:
                return True
            with db.transaction(self._conn):
                body_search.build(self._conn, db.stamp(self._clock()))
            built = True
        return True

    def _still_queued(self, reading: _Reading) -> bool:
        """Whether the page is queued as it was when its read began."""
        page_id, queued_at = reading.item[:2]
        return self._conn.execute(
            "SELECT 1 FROM body_queue WHERE page_id = ? AND queued_at = ?", (page_id, queued_at)
        ).fetchone() is not None

    def _keeping(self) -> list[str]:
        """The data sources whose bodies are kept."""
        return [s.data_source_id for s in sources.known(self._conn, self._settings)
                if self._settings.keeps_bodies(s)]

    def _there(self, keeping: list[str]) -> list[str]:
        """Those of `keeping` not confirmed gone (`db.gone`): the bodies of one that is
        stay kept and queued, and are not asked for until it is back."""
        gone = db.gone(self._conn)
        return [s.data_source_id for s in sources.known(self._conn, self._settings)
                if s.data_source_id in keeping and s.name not in gone]

    def _next(self, keeping: list[str], batch: list[str], most: int) -> _Item | None:
        """The page to read next: (id, `queued_at`, `last_edited_time`, attempts)
        and its collection; None when none is due.

        A body written through the daemon comes first, then a failed one due for another
        try, the longest due first, unless they rest (`RETRY_REST`): by the freshest edit
        the same few would take every try there is. After a try again that failed too, one
        of the others goes before them, where there is any (`_others_next`): no two fail in
        a row while a body not failed waits. The others are taken from `batch`,
        the pages due and not failed in their order, at most `most` of them, filled anew once it is
        empty: to put the whole queue in order for each body would cost more than the
        read of it where the queue is long. The row of each is read again when its turn
        comes: one gone or put off meanwhile is passed by. One edited meanwhile waits for
        the next batch, unless it is in this one."""
        if not keeping:
            return None
        now = self._clock()
        body_queue.clock_set_back(self._conn, db.stamp(now + timedelta(seconds=_PUT_OFF_S[0])),
                                  db.stamp(now + timedelta(seconds=RETRY_BASE_S)))
        # Each by its own index: `+` keeps the plan off that of the pages of a data source.
        first = self._due(keeping, "AND q.reason = 'refresh' AND q.attempts = 0 ORDER BY "
                          "p.last_edited_time DESC, q.page_id LIMIT 1")
        if not first and not self._others_next:
            first = self._again(keeping)
        if first:
            return first[0]
        while True:
            if not batch:
                batch += [item[0][0] for item in self._due(
                    # The edited, freshest first; then the ones only checked (`sweep`,
                    # `render`), the longest unread first.
                    keeping, "AND q.attempts = 0 ORDER BY q.reason IN ('sweep', 'render'), "
                    "CASE WHEN q.reason IN ('sweep', 'render') THEN b.synced_at END, "
                    "p.last_edited_time DESC, q.page_id LIMIT ?", most)]
                if not batch:
                    again = self._again(keeping)
                    # Each page of `_down` was asked, and is from the first again, though
                    # the failed ones due leave no round without a read. One of a collection
                    # away waits as it is, with those not asked of there.
                    self._blame(self._down_in(keeping))
                    return next(iter(again), None)
            found = self._due(keeping, "AND q.attempts = 0 AND q.page_id = ?", batch.pop(0))
            if found:
                self._others_next = False
                return found[0]

    def _again(self, keeping: list[str]) -> list[_Item]:
        """The failed body due for another try the longest; none while they rest."""
        if self._resting() > 0:
            return []
        return self._due(keeping, "AND q.attempts > 0 ORDER BY q.not_before LIMIT 1")

    def _resting(self) -> float:
        """The seconds left with no failed body tried again. A clock set back to before
        the rest began ends it."""
        since = (self._clock() - self._rested).total_seconds()
        return max(0.0, self._rest_s - since) if since >= 0 else 0.0

    def _rest(self, reading: _Reading) -> None:
        """This read failed now: no failed body is tried again for `RETRY_REST` times as
        long as it took, nor before a longer rest under way is over."""
        self._rest_s = max(self._resting(), RETRY_REST * reading.took)
        self._rested = self._clock()

    def _tries(self, reading: _Reading) -> int:
        """The requests sent for this body, the client's repeats with them."""
        return reading.reader.gets + self._client.pauses()

    def _took(self, reading: _Reading, began: datetime, tries: int) -> float:
        """The seconds of the bodies' time that went on the requests of this body since
        `began`, when `_tries` was `tries`: those by the clock, at most `TRY_MAX_S` a try,
        or those rpm earns as many requests in, whichever is more."""
        sent = self._tries(reading) - tries
        elapsed = max(0.0, (self._clock() - began).total_seconds())
        return max(min(elapsed, sent * TRY_MAX_S), sent * 60 / self._settings.bodies.rpm)

    def _own(self, reading: _Reading, failed: Failed) -> bool:
        """Whether a request Notion did not serve is the page's failure, not Notion's: the
        passes of the last tick went through, and it got there or its connection failed
        again (`_cut_before`)."""
        if not self.notion_answers:
            return False
        cut = self._cut_before(reading)
        return failed.reached or (failed.cut_off and cut is not None and cut.told)

    def _cut_before(self, reading: _Reading) -> _Cut | None:
        """The failed connection of this page as it is queued, at the place its read is at
        now: None where the read got further since or, begun anew after a cut that `failed`,
        is at any other place."""
        cut = self._cuts.get(reading.item[0])
        if cut is None or cut.queued_at != reading.item[1]:
            return None
        answered = _answered(reading)
        moved = answered != cut.answered if cut.failed else answered > cut.answered
        return None if moved else cut

    def _due(self, keeping: list[str], rest: str, *given: object) -> list[_Item]:
        """The queued pages of these data sources that may be read now, those `rest` of
        the query leaves, in its order. One put off for longer than any wait of a page with
        as many failures (`_PUT_OFF_S`), was put off by a clock since set back: it may be
        read now too, but for one that may wait for a template (`body_queue.clock_set_back`,
        in `_next`). One such a clock put off for less waits its time out: `RETRY_CAP_S`
        and a minute at most, one with `UNSERVED_CAP_S` too."""
        now = self._clock()
        return [((row[0], row[1], row[2], row[3]), row[4]) for row in self._conn.execute(
            "SELECT q.page_id, q.queued_at, p.last_edited_time, q.attempts, d.collection "
            "FROM body_queue q JOIN pages p ON p.id = q.page_id "
            "JOIN data_sources d ON d.id = p.data_source_id "
            "LEFT JOIN bodies b ON b.page_id = q.page_id "
            "WHERE p.gone_at IS NULL AND (q.not_before IS NULL OR q.not_before <= ? "
            f"OR q.not_before > {_PUT_OFF_TO}) "
            f"AND +p.data_source_id IN ({', '.join('?' * len(keeping))}) "
            f"AND q.page_id NOT IN (SELECT value FROM json_each(?)) {rest}",
            (db.stamp(now), *(db.stamp(now + timedelta(seconds=s)) for s in _PUT_OFF_S),
             *keeping, json.dumps(sorted(self._down)), *given))]

    def _read(self, reading: _Reading, stretch: Stretch, gets: float,
              stop: threading.Event) -> bool | None:
        """Read on one body until it is read, the pause ends, its reader has
        sent `gets` requests, a stop is asked for or a question waits, and write
        what came of it; whether Notion could be reached, None when the read was left under way."""
        page_id, queued_at, _edited_at, attempts = reading.item
        reader = reading.reader
        try:
            tree = self._walk(reading, stretch, gets, stop)
            if tree is None:
                return None
            rendered, trashed = body.render(tree), None
            if not reading.looked and self._emptied(reading, rendered.markdown):
                trashed = self._in_trash(reading)
                if trashed is None and not tree:
                    # By the rule of `body_read.whole`, but request by request.
                    reading.looked = True
                    reading.start()
                    tree = self._walk(reading, stretch, gets, stop)
                    if tree is None:
                        return None
                    rendered = body.render(tree)
        except Refused as exc:
            if exc.code != "body_too_large":
                self._unexpected(reading, exc)
            else:
                # The bounds it was read under go with it: other bounds, read anew.
                too_large = json.dumps({"blocks": reader.blocks,
                                        "gets": _answered(reading),
                                        "blocks_max": body_read.TREE_BLOCKS_MAX,
                                        "gets_max": reader.gets_max})
                self._store(reading, (None, None, None), too_large)
        except Failed as exc:
            if self._own(reading, exc):
                if exc.cut_off:  # cut off there again, it fails at once (`_cut_before`)
                    self._cuts[page_id] = _Cut(queued_at, _answered(reading), True, failed=True)
                else:
                    self._cuts.pop(page_id, None)
                if attempts == 0:  # one that failed before says nothing of Notion
                    if self._down.keys() - {page_id}:
                        self._down[page_id] = _Unserved(queued_at, exc.message, self._clock())
                        self._rest(reading)
                        log.warning("body of %s not read, nor that of a page before it: "
                                    "Notion is taken for down: %s", page_id, exc.message)
                        return False
                    self._down[page_id] = None
                self._failed(reading, exc.message, UNSERVED_CAP_S)
                return True
            if not exc.answered:
                # The connection failed, a 429, a stop, or a request Notion did not
                # serve while no pass of the last tick went through: the body is not
                # to blame, and the next one would meet the same. The round ends
                # and the queue stays as it was; a request of the tree is sent
                # again in the next round, what was read before it kept
                # (`_walk`). An answer Notion left incomplete is the body's: it
                # waits its turn like a refusal.
                if (exc.cut_off and self.notion_answers
                        and self._cut_before(reading) is None):
                    # One that failed before asks for no tick: it says nothing of Notion.
                    self._cuts[page_id] = _Cut(queued_at, _answered(reading), attempts > 0)
                return None if reading.cut else False
            self._failed(reading, exc.kept, said=exc.message)
        except (sqlite3.Error, MemoryError):
            raise  # everyone's, not this body's: it ends the process
        except Exception as exc:  # noqa: BLE001 - recorded and logged by _unexpected
            self._unexpected(reading, exc)
        else:
            if trashed is not None:
                self._failed(reading, body_held.held(trashed))
            else:
                self._store(reading, (rendered.markdown, rendered.version,
                                      int(rendered.lossless)), None)
        self._cuts.pop(page_id, None)
        self._blame(list(self._down))
        return True

    def _emptied(self, reading: _Reading, markdown: str) -> bool:
        """Whether a body read empty may be one Notion gives under a page in the
        trash: it would take the place of a body with text, of none at all (a
        page read for the first time), or of an empty copy the page may have
        outgrown — its `last_edited_time` is no longer the one the copy was read
        at, or it is queued for what that time may not show (a body written
        through the daemon, a second edit in the minute of the last). An empty
        copy of the page as it was is no news, and asks nothing of the trash."""
        if markdown:
            return False
        page_id, queued_at, edited_at, _attempts = reading.item
        row = self._conn.execute(
            "SELECT b.markdown, b.page_edited_at, q.reason FROM bodies b "
            "LEFT JOIN body_queue q ON q.page_id = b.page_id AND q.queued_at = ? "
            "WHERE b.page_id = ?", (queued_at, page_id)).fetchone()
        return (row is None or row[0] != "" or row[1] != edited_at
                or row[2] in _UNSEEN_BY_EDIT_TIME)

    def _in_trash(self, reading: _Reading) -> str | None:
        """What `body_read.in_trash` finds of the page, read by the body's reader."""
        began, tries = self._clock(), self._tries(reading)
        try:
            return body_read.in_trash(self._client, reading.reader, reading.item[0])
        finally:
            reading.took += self._took(reading, began, tries)

    def _walk(self, reading: _Reading, stretch: Stretch, gets: float,
              stop: threading.Event) -> list[dict] | None:
        """The body's tree, read on request by request; None when the pause
        ends, the reader has sent `gets` requests, a stop is asked for or a question waits
        for a check first.
        Each step is one request; the first is not checked: the round's own
        check let it through. A request that got no answer is raised as its
        `Failed`, the steps left to send it again (`cut`)."""
        try:
            reading.cut = False
            failed = self._step(reading)
            while failed is None and (not stop.is_set() and stretch.left() > 0
                                      and reading.reader.gets + 1 <= gets
                                      and not self._asked()):
                failed = self._step(reading)
            if failed is not None:
                reading.cut = True
                raise failed
        except StopIteration as done:
            tree: list[dict] = done.value
            return tree
        return None

    def _step(self, reading: _Reading) -> Failed | None:
        """The next request of the tree, its time counted to the read, unless it got no
        answer for no fault of the page: it is sent again."""
        began, tries = self._clock(), self._tries(reading)
        failed = None
        try:
            failed = next(reading.steps)
        finally:
            if failed is None or self._own(reading, failed):
                reading.took += self._took(reading, began, tries)
        return failed

    def _store(self, reading: _Reading, text: tuple, too_large: str | None) -> None:
        """Write the body and take the page off the queue. A read that met a
        write of the page through the daemon is no copy of the body: Notion may
        have answered part of it before the write and part after. One queued
        anew while it was read (the daemon queues `refresh` at the end of a body
        write, `edited` after a page write) is dropped and read again, the first
        at once, the second with the next batch (`_next`);
        one with a write of the page still under way is dropped and waits
        `RETRY_BASE_S`, or the end of the write, which queues it anew. A page
        taken off the queue meanwhile — gone, out of the window — gets no body.

        A body read in the minute of the page's last edit is read again once
        that minute is over (`same_minute`): Notion gives `last_edited_time`
        to the minute, so a second edit in it would leave the page as it was
        and the body never read again."""
        page_id, queued_at, edited_at, _attempts = reading.item
        synced, lead = self._synced_at(reading)
        edited = _edit_time(page_id, edited_at)
        if edited is None:
            # No minute to wait out: the body is read and done.
            log.warning("page %s: last_edited_time %r is no time with a zone; its body "
                        "is not read again after the minute of the edit", page_id, edited_at)
        due = edited + timedelta(seconds=SAME_MINUTE_S) if edited is not None else synced
        with db.transaction(self._conn):
            if self._conn.execute(
                "SELECT 1 FROM body_queue WHERE page_id = ? AND queued_at = ?",
                (page_id, queued_at),
            ).fetchone() is None:
                return  # gone, or queued anew: read anew if at all
            if self._written(page_id):
                self._conn.execute(
                    "UPDATE body_queue SET not_before = ? "
                    "WHERE page_id = ? AND queued_at = ?",
                    (db.stamp(self._clock() + timedelta(seconds=RETRY_BASE_S)), page_id,
                     queued_at))
                return
            self._keep(page_id, text, edited_at, db.stamp(synced), too_large)
            if synced < due:
                # Not before the minute is over by Notion's clock, counted on
                # the host's from now.
                # Never longer than the minute and the lead: an edit time
                # ahead of the clocks waits no more than that.
                wait = min(due - synced, timedelta(seconds=SAME_MINUTE_S + lead))
                not_before = db.stamp(self._clock() + wait)
                self._conn.execute(
                    "UPDATE body_queue SET reason = 'same_minute', not_before = ?, "
                    "attempts = 0, last_error = NULL WHERE page_id = ? AND queued_at = ?",
                    (not_before, page_id, queued_at))
            else:
                self._conn.execute("DELETE FROM body_queue WHERE page_id = ? AND queued_at = ?",
                                   (page_id, queued_at))

    def _keep(self, page_id: str, text: tuple, edited_at: str, synced_at: str,
              too_large: str | None) -> None:
        """The page's row of `bodies` and of the index of their text, inside the caller's
        transaction. Most reads find the text that is kept (an edit of a property, the
        weekly check): then only what is said of the read is written, for the text and its
        index are many times that."""
        markdown, version, lossless = text
        kept = self._conn.execute(
            "SELECT markdown FROM bodies WHERE page_id = ?", (page_id,)).fetchone()
        if (kept is not None and kept[0] == markdown
                and body_search.holds(self._conn, page_id, markdown is not None)):
            self._conn.execute(
                "UPDATE bodies SET body_version = ?, lossless = ?, render_rev = ?, "
                "page_edited_at = ?, synced_at = ?, too_large = ?, error = NULL "
                "WHERE page_id = ?",
                (version, lossless, body.RENDER_REV, edited_at, synced_at, too_large, page_id))
            return
        self._conn.execute(
            "INSERT OR REPLACE INTO bodies(page_id, markdown, body_version, lossless, "
            "render_rev, page_edited_at, synced_at, too_large, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (page_id, *text, body.RENDER_REV, edited_at, synced_at, too_large))
        body_search.put(self._conn, page_id, markdown)

    def _written(self, page_id: str) -> bool:
        """Whether a write of the page through the daemon is under way: journaled
        `pending` by this process (one an earlier process left pending is no
        write under way)."""
        return self._conn.execute(
            "SELECT 1 FROM writes WHERE target_id = ? AND state = 'pending' "
            "AND created_at >= ?", (page_id, self._born),
        ).fetchone() is not None

    def _synced_at(self, reading: _Reading) -> tuple[datetime, float]:
        """When Notion read the body, and the seconds taken off for it: the
        Date of its first answer less the round trip, never less than
        `MIN_LEAD_S`. With no Date, one without a zone, or one further than
        `MAX_SKEW_S` from the host's clock when the read began (a cached
        answer, say), the host's clock then, less `MIN_LEAD_S`."""
        began = _moment(reading.began)
        answer = reading.reader.first_answer
        said = None if answer is None else answer.moment()
        if (answer is None or said is None
                or abs((said - began).total_seconds()) > MAX_SKEW_S):
            return began - timedelta(seconds=MIN_LEAD_S), MIN_LEAD_S
        lead = max(answer.rtt_s, MIN_LEAD_S)
        return said - timedelta(seconds=lead), lead

    def _unexpected(self, reading: _Reading, exc: Exception) -> None:
        """A bug of ours or a block of a shape we do not expect: logged with its
        traceback and tried again later, as a failed read; the other bodies go on."""
        log.error("body of %s not read", reading.item[0], exc_info=exc)
        self._failed(reading, passes.describe(exc))

    def _down_in(self, data_source_ids: list[str]) -> list[str]:
        """The pages of `_down` in these data sources."""
        if not self._down:
            return []
        return [row[0] for row in self._conn.execute(
            "SELECT id FROM pages WHERE id IN (SELECT value FROM json_each(?)) "
            f"AND +data_source_id IN ({', '.join('?' * len(data_source_ids))})",
            (json.dumps(list(self._down)), *data_source_ids))]

    def _blame(self, page_ids: list[str]) -> None:
        """Take these pages off `_down` and write down their failures, all at once: Notion
        was not down, so each is the page's own."""
        waiting = [(page_id, unserved) for page_id in page_ids
                   if (unserved := self._down[page_id]) is not None]
        if waiting:
            with db.transaction(self._conn):
                for page_id, unserved in waiting:
                    self._put_off(page_id, unserved.queued_at, 0, unserved.error,
                                  UNSERVED_CAP_S, unserved.at, unserved.error)
        for page_id in page_ids:
            del self._down[page_id]

    def _failed(self, reading: _Reading, error: str, cap_s: int = RETRY_CAP_S, *,
                said: str | None = None) -> None:
        """The read of a body failed with `error`; `said`: as the log says it, where that
        is more."""
        page_id, queued_at, _edited_at, attempts = reading.item
        self._rest(reading)
        if attempts > 0:
            self._others_next = True
        with db.transaction(self._conn):
            self._put_off(page_id, queued_at, attempts, error, cap_s, self._clock(),
                          said or error)

    def _put_off(self, page_id: str, queued_at: str, attempts: int, error: str,
                 cap_s: int, at: datetime, said: str) -> None:
        """Write down that a read of the page failed `at` then with `error`, `said` in the
        log, inside the caller's transaction: it waits from there for its next try. Only
        the queuing that was read takes the failure: a page queued anew since is tried
        again at once, its body's error as it was."""
        not_before = db.stamp(at + timedelta(seconds=min(cap_s, RETRY_BASE_S * 2 ** attempts)))
        log.warning("body of %s not read (try %d, next after %s): %s",
                    page_id, attempts + 1, not_before, said)
        if self._conn.execute(
            "UPDATE body_queue SET attempts = attempts + 1, last_error = ?, not_before = ? "
            "WHERE page_id = ? AND queued_at = ?", (error, not_before, page_id, queued_at),
        ).rowcount:
            self._conn.execute("UPDATE bodies SET error = ? WHERE page_id = ?",
                               (error, page_id))
