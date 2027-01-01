"""The kept body of a page Notion still fills from a template, where the wait for it is not
begun by `apply_template`: a page `create_page` made from one, a page that goes to the
trash and comes back meanwhile, and a page met by a pass whose wait was never queued: the
journal of writes tells of the template then.

Notion fills the body after it answers. Read before, the copy is kept as it was then, and the
page need not be marked edited since: nothing but the weekly sweep would read it again.

The daemon is that of `daemon.py`, the bodies read by the sync's own worker, its clock put
forward; Notion is the fake on 127.0.0.1. Every id and text is invented.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from daemon import DS_MAIN, DS_OTHER, MAIN, P1, P2, PROFILES, Daemon
from fake_notion import FakeNotion
from support import aged
from test_body import block
from test_conflict_body_copy import _keep, _queue

from trove import db
from trove.settings import BodySettings
from trove.sync import bodies, body_write, passes, write, write_journal
from trove.sync.write_journal import TEMPLATE_FILL_S

WHOLE = PROFILES + '\n[profiles.whole]\nadmin = ["*"]\n'
KEY = "from-a-template"


def _daemon(root: Path, fake: FakeNotion, *, keeps: bool = True) -> Daemon:
    d = Daemon(root, fake, bodies=keeps)
    d.profiles_path.write_text(WHOLE)
    return d


@pytest.fixture
def daemons(short_dir: Path, fake: FakeNotion) -> Iterator[list[Daemon]]:
    """The daemons started on one database, the last one live; the bodies are read, none is
    queued."""
    started = [_daemon(short_dir, fake)]
    _keep(started[0])
    yield started
    started[-1].close()


@pytest.fixture
def daemon(daemons: list[Daemon]) -> Daemon:
    return daemons[0]


class _Sync:
    """The worker of the bodies, `ahead` seconds from now by its clock."""

    def __init__(self, d: Daemon) -> None:
        self.ahead = 0.0
        self.worker = aged(bodies.Worker(
            d.conn, d.client, replace(d.settings, bodies=BodySettings(enabled=True, rpm=6000)),
            lambda: datetime.now(UTC) + timedelta(seconds=self.ahead)))
        self.worker.start()

    def read(self, ahead: float) -> None:
        self.ahead = ahead
        self.worker.drain(60, threading.Event())


def _copy(d: Daemon, page_id: str) -> str | None:
    row = d.conn.execute("SELECT markdown FROM bodies WHERE page_id = ?", (page_id,)).fetchone()
    return None if row is None else row[0]


def _create(d: Daemon, **more: object) -> dict:
    return d.call(op="create_page", profile="whole", parent={"collection": MAIN.name},
                  properties={"Name": "New"}, **{"template": "default", **more})


def _done(answer: dict) -> str:
    """The page of a write that is done."""
    assert answer["ok"] is True, answer
    page_id: str = answer["page"]["id"]
    return page_id


def _minute_over(d: Daemon, fake: FakeNotion, page_id: str) -> None:
    """The minute of the page's last edit is over: its body is read once, not again for a
    second edit in that minute (`same_minute`)."""
    edited = db.stamp(db.now_utc() - timedelta(minutes=2))
    fake.page(page_id)["last_edited_time"] = edited
    with d.conn:
        d.conn.execute("UPDATE pages SET last_edited_time = ? WHERE id = ?", (edited, page_id))


def _filled_and_read(d: Daemon, fake: FakeNotion, page_id: str) -> None:
    """The sync reads the queued bodies before Notion fills the one of the page, and after:
    the copy it is left with holds what the template gave."""
    _minute_over(d, fake, page_id)
    sync = _Sync(d)
    sync.read(0)
    sync.read(TEMPLATE_FILL_S - 5)
    fake._children.setdefault(page_id, []).append(block("paragraph", "FILLED"))
    sync.read(TEMPLATE_FILL_S + 1)
    assert "FILLED" in (_copy(d, page_id) or ""), _queue(d)
    assert page_id not in _queue(d)


# -- create_page ---------------------------------------------------------------------


def _at_once(d: Daemon, fake: FakeNotion) -> str:
    return _done(_create(d))


def _after_a_429(d: Daemon, fake: FakeNotion) -> str:
    fake.fail("^/v1/pages$", 429, times=1, method="POST", code="rate_limited", retry_after="1")
    return _done(_create(d))


def _answer_lost(d: Daemon, fake: FakeNotion) -> str:
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    return _done(_create(d, idempotency_key=KEY))


def _found_by_a_retry(d: Daemon, fake: FakeNotion) -> str:
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=3)
    lost = _create(d, idempotency_key=KEY)
    assert lost["code"] == "outcome_unknown", lost
    return _done(_create(d, idempotency_key=KEY))


def _met_by_a_pass(d: Daemon, fake: FakeNotion) -> str:
    """The sync found the page and read its body, empty yet, before the retry found it."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=3)
    assert _create(d, idempotency_key=KEY)["code"] == "outcome_unknown"
    (made,) = fake.children
    fake.page(made)["last_edited_time"] = db.stamp(db.now_utc() - timedelta(minutes=2))
    _pass(d)
    _Sync(d).read(0)
    assert _copy(d, made) == "" and made not in _queue(d)
    return _done(_create(d, idempotency_key=KEY))


@pytest.mark.parametrize(
    "made", [_at_once, _after_a_429, _answer_lost, _found_by_a_retry, _met_by_a_pass])
def test_the_body_of_a_page_made_from_a_template_is_read_once_notion_had_time_to_fill_it(
    daemon: Daemon, fake: FakeNotion, made: Callable[[Daemon, FakeNotion], str]
) -> None:
    page_id = made(daemon, fake)

    assert len(fake.posts()) == 1 + (made is _after_a_429)
    _filled_and_read(daemon, fake, page_id)


def _lost_a_minute_ago(d: Daemon, fake: FakeNotion, **more: object) -> None:
    """A create whose answer was lost, so long ago that a page it made would be listed."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=3)
    assert _create(d, idempotency_key=KEY, **more)["code"] == "outcome_unknown"
    lost = db.stamp(db.now_utc() - timedelta(seconds=TEMPLATE_FILL_S + 10))
    with d.conn:
        d.conn.execute("UPDATE writes SET created_at = ?, finished_at = ?", (lost, lost))


def test_a_page_found_for_another_request_waits_where_it_was_asked_from_a_template(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _lost_a_minute_ago(daemon, fake)

    answer = _create(daemon, idempotency_key=KEY, template=None, body="other")

    assert answer["input_differed"] is True, answer
    _filled_and_read(daemon, fake, _done(answer))


def test_a_page_found_for_another_request_is_read_at_once_where_it_was_asked_from_none(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _lost_a_minute_ago(daemon, fake, template=None, body="said")

    answer = _create(daemon, idempotency_key=KEY)

    assert answer["input_differed"] is True, answer
    _Sync(daemon).read(0)
    assert "said" in (_copy(daemon, _done(answer)) or "")


def _busy(monkeypatch: pytest.MonkeyPatch, where: object, name: str) -> None:
    def locked(*_args: object, **_more: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(where, name, locked)


def _pass(d: Daemon) -> None:
    passes.full_pass(d.conn, d.client, d.settings, MAIN, db.utc_now())


@pytest.mark.parametrize("key", [None, KEY])
def test_the_wait_is_queued_with_the_page(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    """Another process holds the database once the page is in it."""
    with monkeypatch.context() as patched:
        _busy(patched, body_write, "queue_refresh")
        page_id = _done(_create(daemon, idempotency_key=key))

    _filled_and_read(daemon, fake, page_id)


@pytest.mark.parametrize("key", [None, KEY])
def test_a_page_a_busy_database_did_not_take_waits_once_a_pass_finds_it(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    with monkeypatch.context() as patched:
        _busy(patched, write, "upsert_pages")
        assert _create(daemon, idempotency_key=key)["code"] == "outcome_unknown"
    (made,) = fake.children
    assert made not in _queue(daemon)

    _pass(daemon)

    _filled_and_read(daemon, fake, made)


def test_a_template_applied_while_the_database_was_busy_is_waited_for_once_a_pass_finds_the_edit(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patched:
        _busy(patched, body_write, "queue_refresh")
        _applied(daemon)
    assert _queue(daemon) == {}
    fake.page(P1)["last_edited_time"] = db.stamp(db.now_utc() + timedelta(minutes=1))

    _pass(daemon)

    _filled_and_read(daemon, fake, P1)


def test_a_wait_begun_by_a_pass_is_not_ended_by_a_write_of_the_body(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patched:
        _busy(patched, body_write, "queue_refresh")
        _applied(daemon)
    fake.page(P1)["last_edited_time"] = db.stamp(db.now_utc() + timedelta(minutes=1))
    _pass(daemon)

    answer = daemon.call(op="append_body", profile="whole", page_id=P1, markdown="more",
                         expected_body_version=daemon.read_ok(P1)["body_version"])

    assert answer["ok"] is True, answer
    _filled_and_read(daemon, fake, P1)


@pytest.mark.parametrize("queued", [None, "edited", "first"])
def test_a_body_found_changed_by_a_refused_write_waits_for_the_template_too(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, queued: str | None
) -> None:
    """The wait was not queued with the template, and Notion filled a part of the body since:
    the copy is behind, and what is there now is not all of it yet. A page queued for something
    else, with no wait, is no exception."""
    with monkeypatch.context() as patched:
        _busy(patched, body_write, "queue_refresh")
        _applied(daemon)
    if queued is not None:
        with daemon.conn:
            daemon.conn.execute("INSERT INTO body_queue(page_id, reason, queued_at) "
                                "VALUES (?, ?, ?)", (P1, queued, db.utc_now()))
    before = daemon.conn.execute("SELECT body_version FROM bodies WHERE page_id = ?",
                                 (P1,)).fetchone()[0]
    fake._children.setdefault(P1, []).append(block("paragraph", "half"))

    answer = daemon.call(op="append_body", profile="whole", page_id=P1, markdown="more",
                         expected_body_version=before)

    assert answer["code"] == "version_conflict", answer
    _filled_and_read(daemon, fake, P1)


@pytest.mark.parametrize("template", [True, False])
def test_a_body_found_changed_by_a_refused_write_is_waited_for_no_less_than_before(
    daemon: Daemon, fake: FakeNotion, template: bool
) -> None:
    """A read that failed waits for its next try, longer than Notion has to fill a template."""
    if template:
        _applied(daemon)
    later = db.stamp(db.now_utc() + timedelta(seconds=TEMPLATE_FILL_S * 5))
    with daemon.conn:
        daemon.conn.execute("DELETE FROM body_queue")
        daemon.conn.execute(
            "INSERT INTO body_queue(page_id, reason, queued_at, not_before, attempts) "
            "VALUES (?, 'edited', ?, ?, 3)", (P1, db.utc_now(), later))

    with db.transaction(daemon.conn):
        write_journal.read_behind(daemon.conn, P1, "another")

    assert (_queue(daemon)[P1]["not_before"], _queue(daemon)[P1]["attempts"]) == (later, 3)


def test_the_later_of_two_waits_for_a_template_is_waited_out(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """One queued before, and one the journal tells of when a pass finds the page edited."""
    _applied(daemon)
    with daemon.conn:
        daemon.conn.execute("UPDATE body_queue SET not_before = ?",
                            (db.stamp(db.now_utc() + timedelta(seconds=5)),))
    fake.page(P1)["last_edited_time"] = db.stamp(db.now_utc() + timedelta(minutes=1))

    _pass(daemon)

    _filled_and_read(daemon, fake, P1)


def _trimmed_by_an_older_daemon(d: Daemon) -> None:
    """The row as the daemon of 0.4.0 left it past `[sync] writes_keep_days`: it went by the
    start of a write alone, and took the bodies of one begun long ago that had ended just now."""
    now = db.now_utc()
    with d.conn:
        d.conn.execute(
            "UPDATE writes SET created_at = ?, before_json = NULL, after_json = json_object(?, ?)",
            (db.stamp(now - timedelta(days=9)), write_journal.PAST_KEEP, db.stamp(now)))


def _spoiled(held: str | bytes | None) -> Callable[[Daemon], None]:
    def spoil(d: Daemon) -> None:
        with d.conn:
            d.conn.execute("UPDATE writes SET after_json = ?", (held,))
    return spoil


def _no_utf8(d: Daemon) -> None:
    """The bytes of the text are no UTF-8, whatever else can be read of it."""
    with d.conn:
        d.conn.execute("UPDATE writes SET after_json = CAST(? AS TEXT)",
                       (b'{"template": null, "n": "\xff"}',))


@pytest.mark.parametrize("lost", [
    _trimmed_by_an_older_daemon,
    *map(_spoiled, ("{", "[]", "null", None, '{"n": "\\ud800"}', b"{}")), _no_utf8],
    ids=["trimmed by an older daemon", "no JSON", "a list", "null", "nothing",
         "half a character", "a BLOB", "no UTF-8"])
def test_a_page_made_from_a_template_waits_where_its_row_does_not_say_so_any_more(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    lost: Callable[[Daemon], None]
) -> None:
    """Which template, or none, only the row says: where it does not, the wait is the safe
    side."""
    with monkeypatch.context() as patched:
        _busy(patched, body_write, "queue_refresh")
        page_id = _done(_create(daemon))
    with daemon.conn:
        daemon.conn.execute("DELETE FROM body_queue")
    lost(daemon)
    fake.page(page_id)["last_edited_time"] = db.stamp(db.now_utc() + timedelta(minutes=1))

    _pass(daemon)

    _filled_and_read(daemon, fake, page_id)


@pytest.mark.parametrize("ago_s, waits", [(TEMPLATE_FILL_S - 20, True), (TEMPLATE_FILL_S + 20, False),
                                          (-3600, True)])
def test_a_page_edited_waits_for_no_longer_than_notion_has_to_fill_it(
    daemon: Daemon, fake: FakeNotion, ago_s: int, waits: bool
) -> None:
    """From the end of the write; from now for one that ended later than now, by a clock set
    back since."""
    _applied(daemon)
    now = db.now_utc()
    with daemon.conn:
        daemon.conn.execute("DELETE FROM body_queue")
        daemon.conn.execute("UPDATE writes SET finished_at = ?",
                            (db.stamp(now - timedelta(seconds=ago_s)),))
    fake.page(P1)["last_edited_time"] = db.stamp(now + timedelta(minutes=1))

    _pass(daemon)

    until = _queue(daemon)[P1]["not_before"]
    assert (until is not None) is waits
    assert until is None or until <= db.stamp(db.now_utc() + timedelta(seconds=TEMPLATE_FILL_S))


@pytest.mark.parametrize("ended", ["soon", "2999-01-01T00:00:00", b"\xff"],
                         ids=["a word", "no zone", "no UTF-8"])
@pytest.mark.parametrize("another", [False, True])
def test_a_write_whose_end_cannot_be_read_puts_off_no_body_and_stops_no_pass(
    daemon: Daemon, fake: FakeNotion, ended: str | bytes, another: bool
) -> None:
    """Of the writes of the same page the others count as they do."""
    _applied(daemon)
    with daemon.conn:
        daemon.conn.execute("DELETE FROM body_queue")
        daemon.conn.execute("UPDATE writes SET finished_at = CAST(? AS TEXT)", (ended,))
    if another:
        _applied(daemon)
        with daemon.conn:
            daemon.conn.execute("DELETE FROM body_queue")
    fake.page(P1)["last_edited_time"] = db.stamp(db.now_utc() + timedelta(minutes=1))

    _pass(daemon)

    assert (_queue(daemon)[P1]["not_before"] is not None) is another
    # What the next reader of the database is given is as before: text, or an error.
    with pytest.raises(sqlite3.OperationalError, match="UTF-8"):
        daemon.conn.execute("SELECT CAST(x'ff' AS TEXT)").fetchone()


def test_a_database_that_fails_as_the_journal_is_read_fails_the_pass(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Only what a row holds is passed by."""
    fake.page(P1)["last_edited_time"] = db.stamp(db.now_utc() + timedelta(minutes=1))
    with daemon.conn:
        daemon.conn.execute("ALTER TABLE writes RENAME TO away")
    try:
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            _pass(daemon)
    finally:
        with daemon.conn:
            daemon.conn.execute("ALTER TABLE away RENAME TO writes")


@pytest.mark.parametrize("ended", ["refused", "failed", "dry_run"])
def test_a_page_edited_does_not_wait_for_a_template_that_was_not_applied(
    daemon: Daemon, fake: FakeNotion, ended: str
) -> None:
    _applied(daemon)
    with daemon.conn:
        daemon.conn.execute("DELETE FROM body_queue")
        daemon.conn.execute("UPDATE writes SET state = ?", (ended,))
    fake.page(P1)["last_edited_time"] = db.stamp(db.now_utc() + timedelta(minutes=1))

    _pass(daemon)

    assert _queue(daemon)[P1]["not_before"] is None


def test_a_write_sent_again_and_under_way_yet_counts_from_now(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Its row says when it was sent again, long ago, not that it ended."""
    _applied(daemon)
    long_ago = db.stamp(db.now_utc() - timedelta(seconds=TEMPLATE_FILL_S * 3))
    with daemon.conn:
        daemon.conn.execute("DELETE FROM body_queue")
        daemon.conn.execute("UPDATE writes SET state = 'pending', finished_at = ?", (long_ago,))
    fake.page(P1)["last_edited_time"] = db.stamp(db.now_utc() + timedelta(minutes=1))

    _pass(daemon)

    assert _queue(daemon)[P1]["not_before"] > db.utc_now()


@pytest.mark.parametrize("older_first", [True, False])
def test_of_two_templates_the_later_is_waited_for(
    daemon: Daemon, fake: FakeNotion, older_first: bool
) -> None:
    for _ in range(2):
        _applied(daemon)
    now = db.now_utc()
    ends = [db.stamp(now - timedelta(seconds=ago)) for ago in (TEMPLATE_FILL_S - 15, 5)]
    with daemon.conn:
        daemon.conn.execute("DELETE FROM body_queue")
        for write_id, end in zip((1, 2), ends if older_first else ends[::-1], strict=True):
            assert daemon.conn.execute("UPDATE writes SET finished_at = ? WHERE id = ?",
                                       (end, write_id)).rowcount == 1
    fake.page(P1)["last_edited_time"] = db.stamp(now + timedelta(minutes=1))

    _pass(daemon)

    assert _queue(daemon)[P1]["not_before"] == db.stamp(
        now + timedelta(seconds=TEMPLATE_FILL_S - 5))


def test_a_template_put_in_place_of_the_body_is_waited_for_once_a_pass_finds_the_edit(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patched:
        _busy(patched, body_write, "queue_refresh")
        _applied(daemon, "apply_template_destructive",
                 expected_body_version=daemon.read_ok(P1)["body_version"])
    assert _queue(daemon) == {}
    fake.page(P1)["last_edited_time"] = db.stamp(db.now_utc() + timedelta(minutes=1))

    _pass(daemon)

    _filled_and_read(daemon, fake, P1)


# -- the clock of the host set back --------------------------------------------------


def _clock_set_back(d: Daemon, by_s: float) -> None:
    """The host's clock goes back once the template was applied: what was written before is
    that much later by it."""
    with d.conn:
        for table, column in (("writes", "finished_at"), ("body_queue", "not_before")):
            for rowid, at in d.conn.execute(f"SELECT rowid, {column} FROM {table}").fetchall():
                later = db.stamp(datetime.fromisoformat(at) + timedelta(seconds=by_s))
                d.conn.execute(f"UPDATE {table} SET {column} = ? WHERE rowid = ?", (later, rowid))


def _nothing(d: Daemon, fake: FakeNotion) -> None:
    pass


def _edited(d: Daemon, fake: FakeNotion) -> None:
    fake.page(P1)["last_edited_time"] = db.stamp(db.now_utc() + timedelta(minutes=1))
    _pass(d)


def _appended(d: Daemon, fake: FakeNotion) -> None:
    answer = d.call(op="append_body", profile="whole", page_id=P1, markdown="more",
                    expected_body_version=d.read_ok(P1)["body_version"])
    assert answer["ok"] is True, answer


@pytest.mark.parametrize("since", [_nothing, _edited, _appended])
@pytest.mark.parametrize("by_s", [30, 600, 10**8])
def test_a_wait_begun_before_the_clock_was_set_back_is_a_minute_from_now(
    daemon: Daemon, fake: FakeNotion, by_s: float, since: Callable[[Daemon, FakeNotion], None]
) -> None:
    """Not over at once, before Notion filled the body, nor as long as the clock went back."""
    _applied(daemon)
    _clock_set_back(daemon, by_s)

    since(daemon, fake)

    _minute_over(daemon, fake, P1)
    sync = _Sync(daemon)
    sync.read(0)
    sync.read(TEMPLATE_FILL_S - 5)
    fake._children.setdefault(P1, []).append(block("paragraph", "FILLED"))
    sync.read(TEMPLATE_FILL_S * 2 + 1)
    assert "FILLED" in (_copy(daemon, P1) or ""), _queue(daemon)
    assert P1 not in _queue(daemon)


@pytest.mark.parametrize("reason, attempts", [("refresh", 1), ("same_minute", 0)])
def test_what_waits_for_no_template_is_read_at_once_after_the_clock_was_set_back(
    daemon: Daemon, fake: FakeNotion, reason: str, attempts: int
) -> None:
    """A read that failed, and a page edited in the minute it was read."""
    _minute_over(daemon, fake, P1)
    with daemon.conn:
        daemon.conn.execute(
            "INSERT INTO body_queue(page_id, reason, queued_at, not_before, attempts) "
            "VALUES (?, ?, ?, ?, ?)", (P1, reason, db.utc_now(), db.stamp(
                db.now_utc() + timedelta(days=1)), attempts))

    _Sync(daemon).read(0)

    assert P1 not in _queue(daemon)


# ------------------------------------------------------------------------------------


@pytest.mark.parametrize("ago_s, waits", [(TEMPLATE_FILL_S - 20, True), (TEMPLATE_FILL_S + 20, False)])
def test_a_page_moved_to_where_bodies_are_kept_waits_for_its_template(
    daemon: Daemon, fake: FakeNotion, ago_s: int, waits: bool
) -> None:
    """From a collection that keeps none, so with no body and no queuing; its edit time as it
    was, as a move leaves it."""
    _applied(daemon)
    end = db.stamp(db.now_utc() - timedelta(seconds=ago_s))
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET finished_at = ?", (end,))
        daemon.conn.execute("DELETE FROM body_queue")
        daemon.conn.execute("DELETE FROM bodies WHERE page_id = ?", (P1,))
        daemon.conn.execute(
            "UPDATE pages SET data_source_id = ?, last_edited_time = ? WHERE id = ?",
            (DS_OTHER, fake.page(P1)["last_edited_time"], P1))

    _pass(daemon)

    assert (_queue(daemon)[P1]["not_before"] is not None) is waits


def _turned_on(daemons: list[Daemon], short_dir: Path, fake: FakeNotion) -> None:
    """`[bodies]` turned on and the daemon started again, before any pass (`_Sync` keeps
    bodies, and `Daemon` makes a pass of its own)."""
    daemons[-1].close()
    daemons.append(_daemon(short_dir, fake, keeps=False))
    _Sync(daemons[-1])


def _queuing_lost(daemons: list[Daemon], short_dir: Path, fake: FakeNotion) -> None:
    """A page met by a full pass with no body and no queuing."""
    daemons[-1].close()
    daemons.append(_daemon(short_dir, fake))
    _pass(daemons[-1])


@pytest.mark.parametrize("found", [_turned_on, _queuing_lost])
@pytest.mark.parametrize("template", ["default", None])
def test_a_first_body_waits_where_notion_still_fills_it(
    short_dir: Path, fake: FakeNotion, found: Callable[..., None], template: str | None
) -> None:
    daemons = [_daemon(short_dir, fake, keeps=False)]
    try:
        page_id = _done(_create(daemons[0], template=template))
        other = _done(_create(daemons[0], template=None, body="said"))
        assert _queue(daemons[0]) == {}

        found(daemons, short_dir, fake)

        queue = _queue(daemons[-1])
        assert (queue[page_id]["not_before"] is not None) is (template is not None), queue
        assert (queue[other]["reason"], queue[other]["not_before"]) == ("first", None)
        _Sync(daemons[-1])
        assert _queue(daemons[-1]) == queue  # queued once
        if template is not None:
            sync = _Sync(daemons[-1])
            _minute_over(daemons[-1], fake, page_id)
            sync.read(0)
            assert _copy(daemons[-1], page_id) is None
            fake._children.setdefault(page_id, []).append(block("paragraph", "FILLED"))
            sync.read(TEMPLATE_FILL_S + 1)
            assert "FILLED" in (_copy(daemons[-1], page_id) or "")
    finally:
        daemons[-1].close()


def test_a_first_body_asks_nothing_of_a_template_filled_long_ago(daemon: Daemon) -> None:
    """The whole journal is behind such a queuing, under the lock of the writer: the pages of
    writes whose minute is over cost no statement each, those of one on its way do."""
    def asked(ended_s: float | None) -> int:
        ended = None if ended_s is None else db.stamp(db.now_utc() - timedelta(seconds=ended_s))
        with daemon.conn:
            daemon.conn.execute("UPDATE writes SET finished_at = ?, state = ?",
                                (ended, "pending" if ended is None else "done"))
            daemon.conn.execute("DELETE FROM body_queue")
            daemon.conn.execute("DELETE FROM bodies")
        said: list[str] = []
        daemon.conn.set_trace_callback(said.append)
        try:
            with db.transaction(daemon.conn):
                write_journal.queue_first(daemon.conn, [DS_MAIN], db.utc_now())
        finally:
            daemon.conn.set_trace_callback(None)
        return sum("FROM writes" in sql for sql in said)

    pages = [_done(_create(daemon)) for _ in range(3)]

    assert asked(TEMPLATE_FILL_S + 20) == 1
    assert not any(_queue(daemon)[page]["not_before"] for page in pages)
    for ended_s in (TEMPLATE_FILL_S - 20, None):
        assert asked(ended_s) > 1
        assert all(_queue(daemon)[page]["not_before"] for page in pages)


def test_the_body_of_a_page_made_from_no_template_is_read_at_once(
    daemon: Daemon, fake: FakeNotion
) -> None:
    page_id = _done(_create(daemon, template=None, body="said"))

    _Sync(daemon).read(0)

    assert "said" in (_copy(daemon, page_id) or "")


def test_a_dry_run_and_a_retry_of_a_create_that_is_done_queue_nothing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    assert _create(daemon, dry_run=True)["ok"] is True
    assert _queue(daemon) == {}
    page_id = _done(_create(daemon, idempotency_key=KEY))
    waits = _queue(daemon)
    assert set(waits) == {page_id}

    assert _create(daemon, idempotency_key=KEY)["created"] is False
    assert _create(daemon, idempotency_key=KEY, dry_run=True)["ok"] is True

    assert _queue(daemon) == waits


def test_a_page_made_where_no_bodies_are_kept_is_not_queued(
    short_dir: Path, fake: FakeNotion
) -> None:
    d = _daemon(short_dir, fake, keeps=False)
    try:
        _done(_create(d))
        assert _queue(d) == {}
    finally:
        d.close()


def _killed(d: Daemon, answer: dict, *, stored: bool) -> str:
    """The daemon stopped before the row of the create was ended, once the page was in the
    database (`stored`) or before."""
    page_id = _done(answer)
    with d.conn:
        d.conn.execute("UPDATE writes SET state = 'pending', finished_at = NULL, "
                       "version_after = NULL WHERE id = ?", (answer["write_id"],))
        if stored:
            d.conn.execute("UPDATE body_queue SET reason = 'edited', not_before = NULL")
        else:
            d.conn.execute("DELETE FROM body_queue")
            d.conn.execute("DELETE FROM pages WHERE id = ?", (page_id,))
    d.close()
    return page_id


@pytest.mark.parametrize("stored", [True, False])
def test_the_body_of_a_page_a_killed_create_made_waits_for_the_template_too(
    daemons: list[Daemon], short_dir: Path, fake: FakeNotion, stored: bool
) -> None:
    page_id = _killed(daemons[0], _create(daemons[0]), stored=stored)

    daemons.append(_daemon(short_dir, fake))

    assert daemons[-1].writes()[0]["reason"] == "daemon_stopped"
    if not stored:
        _pass(daemons[-1])
    _filled_and_read(daemons[-1], fake, page_id)


def test_a_killed_create_whose_row_is_no_utf8_stops_no_start_and_waits(
    daemons: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    page_id = _done(_create(daemons[0]))
    _no_utf8(daemons[0])
    _killed(daemons[0], {"ok": True, "page": {"id": page_id}, "write_id": 1}, stored=True)

    daemons.append(_daemon(short_dir, fake))

    _filled_and_read(daemons[-1], fake, page_id)


@pytest.mark.parametrize("stored", [True, False])
def test_the_body_of_a_page_a_killed_create_made_from_no_template_is_read_at_once(
    daemons: list[Daemon], short_dir: Path, fake: FakeNotion, stored: bool
) -> None:
    page_id = _killed(daemons[0], _create(daemons[0], template=None, body="said"), stored=stored)

    daemons.append(_daemon(short_dir, fake))

    if not stored:
        _pass(daemons[-1])
    _Sync(daemons[-1]).read(0)
    assert "said" in (_copy(daemons[-1], page_id) or "")


# -- a page that goes to the trash and comes back ------------------------------------


def _applied(d: Daemon, op: str = "apply_template", **more: object) -> None:
    answer = d.call(op=op, profile="whole", page_id=P1, template="default", **more)
    assert answer["ok"] is True, answer


def _by_the_tools(d: Daemon, fake: FakeNotion, *, trashed: bool) -> None:
    _done(d.call(op="trash_page" if trashed else "restore_page", profile="whole", page_id=P1))


def _by_a_pass(d: Daemon, fake: FakeNotion, *, trashed: bool) -> None:
    fake.page(P1)["in_trash"] = trashed
    _pass(d)
    gone = d.row(P1)["gone_at"]
    assert (gone is not None) is trashed


@pytest.mark.parametrize("moved", [_by_the_tools, _by_a_pass])
def test_a_page_back_from_the_trash_waits_for_its_template_on(
    daemon: Daemon, fake: FakeNotion, moved: Callable[..., None]
) -> None:
    _applied(daemon)
    until = _queue(daemon)[P1]["not_before"]
    sync = _Sync(daemon)

    moved(daemon, fake, trashed=True)
    assert _copy(daemon, P1) is None
    sync.read(TEMPLATE_FILL_S + 1)
    assert _copy(daemon, P1) is None  # a page in the trash is not read
    moved(daemon, fake, trashed=False)

    assert _queue(daemon)[P1]["not_before"] <= until  # not begun anew
    _filled_and_read(daemon, fake, P1)


def test_a_page_back_from_the_trash_waits_on_where_the_daemon_was_started_again_meanwhile(
    daemons: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    _applied(daemons[0])
    _by_the_tools(daemons[0], fake, trashed=True)
    daemons[0].close()
    daemons.append(_daemon(short_dir, fake))
    _Sync(daemons[-1])

    _by_the_tools(daemons[-1], fake, trashed=False)

    _filled_and_read(daemons[-1], fake, P1)


def test_pages_in_the_trash_keep_no_body_and_no_queuing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """One that waits for a template neither: none is left of a page that does not come back."""
    _applied(daemon)
    assert daemon.call(op="append_body", profile="whole", page_id=P2, markdown="more",
                       expected_body_version=daemon.read_ok(P2)["body_version"])["ok"] is True
    for page_id in (P1, P2):
        assert _copy(daemon, page_id) is not None and page_id in _queue(daemon)
        fake.page(page_id)["in_trash"] = True

    _pass(daemon)

    assert [_copy(daemon, page_id) for page_id in (P1, P2)] == [None, None]
    assert _queue(daemon) == {}


def test_a_body_read_as_its_page_goes_to_the_trash_is_not_kept(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clock of the read is ahead: by that of the write the wait is not over."""
    _applied(daemon)
    sync = _Sync(daemon)
    store = sync.worker._store

    def trashed_first(*args: Any) -> None:
        _by_the_tools(daemon, fake, trashed=True)
        store(*args)

    monkeypatch.setattr(sync.worker, "_store", trashed_first)

    sync.read(TEMPLATE_FILL_S + 1)

    assert daemon.row(P1)["gone_at"] is not None
    assert _copy(daemon, P1) is None
