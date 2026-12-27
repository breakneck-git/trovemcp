"""The kept body of a page Notion still fills from a template, where the wait for it is not
begun by `apply_template`: a page `create_page` made from one, and a page that goes to the
trash and comes back meanwhile.

Notion fills the body after it answers. Read before, the copy is kept as it was then, and the
page need not be marked edited since: nothing but the weekly sweep would read it again.

The daemon is that of `daemon.py`, the bodies read by the sync's own worker, its clock put
forward; Notion is the fake on 127.0.0.1. Every id and text is invented.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from daemon import DS_MAIN, MAIN, P1, PROFILES, Daemon
from fake_notion import FakeNotion
from support import aged
from test_body import block
from test_conflict_body_copy import _keep, _queue

from trove import db
from trove.settings import BodySettings
from trove.sync import bodies, passes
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
    passes.full_pass(d.conn, d.client, d.settings, MAIN, db.utc_now())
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


def test_the_body_of_a_page_a_killed_create_made_waits_for_the_template_too(
    daemons: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    """Killed once the page was in the database, before its row was ended."""
    d = daemons[0]
    answer = _create(d)
    page_id = _done(answer)
    with d.conn:
        d.conn.execute("UPDATE writes SET state = 'pending', finished_at = NULL, "
                       "version_after = NULL WHERE id = ?", (answer["write_id"],))
        d.conn.execute("UPDATE body_queue SET reason = 'edited', not_before = NULL")

    d.close()
    daemons.append(_daemon(short_dir, fake))

    assert daemons[-1].writes()[0]["reason"] == "daemon_stopped"
    _filled_and_read(daemons[-1], fake, page_id)


# -- a page that goes to the trash and comes back ------------------------------------


def _applied(d: Daemon) -> None:
    answer = d.call(op="apply_template", profile="whole", page_id=P1, template="default")
    assert answer["ok"] is True, answer


def _by_the_tools(d: Daemon, fake: FakeNotion, *, trashed: bool) -> None:
    _done(d.call(op="trash_page" if trashed else "restore_page", profile="whole", page_id=P1))


def _by_a_pass(d: Daemon, fake: FakeNotion, *, trashed: bool) -> None:
    fake.page(P1)["in_trash"] = trashed
    passes.full_pass(d.conn, d.client, d.settings, MAIN, db.utc_now())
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

    assert _queue(daemon)[P1]["not_before"] == until
    _filled_and_read(daemon, fake, P1)


@pytest.mark.parametrize("reason, attempts, wait_s", [
    ("refresh", 0, -1), ("refresh", 2, 30), ("edited", 2, 30), ("same_minute", 0, 30)])
def test_a_page_in_the_trash_keeps_no_queuing_but_a_wait_for_a_template_that_is_not_over(
    daemon: Daemon, fake: FakeNotion, reason: str, attempts: int, wait_s: float
) -> None:
    _applied(daemon)
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE body_queue SET reason = ?, attempts = ?, not_before = ?",
            (reason, attempts, db.stamp(db.now_utc() + timedelta(seconds=wait_s))))

    _by_the_tools(daemon, fake, trashed=True)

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
