"""A write refused `version_conflict` for the body, and the `read_body` after it.

The sync keeps the page's body and has not seen the edit made in Notion since: its
copy looks current. The write reads the body live and is refused; the refusal says to
read the body again, and that read gives the body as it is now, with the version a
write goes through at, not the copy the refused write was made from.

The server is a real process over stdio, the daemon that of `daemon.py`, the bodies read
by the sync's own worker; Notion is the fake on 127.0.0.1. Every id and text is invented.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from daemon import MAIN, P1, Daemon
from fake_notion import FakeNotion
from support import aged
from test_body import block
from test_read_body import _put
from test_revert_taken_up import _unappend_stopped, _undelete_stopped
from test_server_write import (
    CALLER,
    TEMPLATE,
    Session,
    _config,
    _payload,
    _refusal,
    _session,
)

from trove import db
from trove.catalog import _BEHIND
from trove.settings import BodySettings
from trove.sync import bodies, body_queue


def _worker(daemon: Daemon) -> bodies.Worker:
    """The sync's reader of bodies, its clock ahead of the Date of Notion's answers by
    more than `MAX_SKEW_S`, however slow the answers: its own clock then says when a body
    was read, past the minute of the edit."""
    ahead = timedelta(seconds=bodies.MAX_SKEW_S + 60)
    worker = aged(bodies.Worker(
        daemon.conn, daemon.client,
        replace(daemon.settings, bodies=BodySettings(enabled=True, rpm=600)),
        lambda: datetime.now(UTC) + ahead))
    worker.start()
    return worker


def _drain(daemon: Daemon) -> None:
    """The sync reads the queued bodies, as between two ticks."""
    _worker(daemon).drain(60, threading.Event())


def _begun(daemon: Daemon, fake: FakeNotion) -> bodies.Worker:
    """The worker of the sync, its read of the page's body cut after the top level was
    read: it is to go on from there in the next round."""
    worker, stop = _worker(daemon), threading.Event()
    mark = len(fake.requests)

    def passes() -> None:
        if any(p.startswith(f"/v1/blocks/{P1}/children")
               for _m, p, _b, _h in fake.requests[mark:]):
            stop.set()

    fake.slow("GET", passes)
    worker.drain(60, stop)
    fake.slow("GET", lambda: None)
    assert stop.is_set() and P1 in _queue(daemon)  # cut on the way
    return worker


def _nested(fake: FakeNotion) -> None:
    """A body of two levels: more than one listing to read it."""
    _put(fake, P1, [block("paragraph", "top"),
                    block("bulleted_list_item", "item", children=[block("paragraph", "in")])])


def _keep(daemon: Daemon) -> None:
    """The sync keeps the body of every page as it is now, its last pass just made."""
    _drain(daemon)
    now = db.utc_now()
    daemon.conn.execute(
        "UPDATE sync_state SET attempt_at = ?, success_at = ?, full_success_at = ?",
        (now, now, now))
    assert _queue(daemon) == {}


def _queue(daemon: Daemon) -> dict[str, dict]:
    return {r["page_id"]: dict(r) for r in daemon.conn.execute("SELECT * FROM body_queue")}


def _copy(daemon: Daemon) -> str:
    """The `body_version` of the sync's copy of the page's body."""
    return str(daemon.conn.execute(
        "SELECT body_version FROM bodies WHERE page_id = ?", (P1,)).fetchone()[0])


def _edit(fake: FakeNotion, said: str = "EDITED") -> None:
    """Someone adds a paragraph in Notion; no pass of the sync sees it."""
    fake._children[P1].append(block("paragraph", said))


def _client(daemon: Daemon, body: Callable[[Session], Any]) -> Any:
    config = _config(daemon)
    config.write_text(config.read_text() + "\n[bodies]\nenabled = true\n")
    return _session(config, body, TROVE_PROFILE="wide", TROVE_CALLER=CALLER)


def _three(fake: FakeNotion) -> list[str]:
    """A body of three paragraphs, and a template of the page's collection."""
    fake.put_loose_page({"id": TEMPLATE, "last_edited_time": "2026-11-01T00:00:00.000Z",
                         "properties": {}})
    fake.put_templates(MAIN.data_source_id, [{"id": TEMPLATE, "name": "Template",
                                              "is_default": False}])
    blocks = [block("paragraph", f"p{n}") for n in range(3)]
    _put(fake, P1, blocks)
    return [b["id"] for b in blocks]


# -- a write at the version of the copy ---------------------------------------------


WRITES: dict[str, Callable[[list[str]], dict[str, Any]]] = {
    "append_body": lambda ids: {"markdown": "more"},
    "replace_body": lambda ids: {"markdown": "all new"},
    "update_block": lambda ids: {"block_id": ids[0], "markdown": "other"},
    "delete_blocks": lambda ids: {"block_ids": [ids[2]]},
    "apply_template_destructive": lambda ids: {"template": TEMPLATE},
}


@pytest.mark.parametrize("dry_run", [False, True], ids=["written", "dry_run"])
@pytest.mark.parametrize("op", WRITES)
def test_read_body_after_a_version_conflict_gives_the_body_a_write_goes_through_at(
    daemon: Daemon, fake: FakeNotion, op: str, dry_run: bool
) -> None:
    args = WRITES[op](_three(fake))
    _keep(daemon)

    async def body(s: Session) -> None:
        old = _payload(await s.call("read_body", page_id=P1))
        assert old["source"] == "db", old
        _edit(fake)

        refused = _refusal(await s.call(
            op, page_id=P1, expected_body_version=old["body_version"], dry_run=dry_run, **args))
        assert refused.startswith("version_conflict: "), refused

        now = _payload(await s.call("read_body", page_id=P1))
        assert now["source"] == "live" and "EDITED" in now["markdown"], now
        assert now["body_version"] != old["body_version"]
        done = _payload(await s.call(
            op, page_id=P1, expected_body_version=now["body_version"], **args))
        assert done["ok"] is True, done

    _client(daemon, body)


# -- a revert, whose version is of the journal ---------------------------------------


def _wrote(op: str) -> Callable[[Daemon, FakeNotion], int]:
    def write(daemon: Daemon, fake: FakeNotion) -> int:
        ids = _three(fake)
        answer = daemon.call(op=op, page_id=P1, profile="wide",
                             expected_body_version=daemon.read_ok()["body_version"],
                             **WRITES[op](ids))
        assert answer["ok"] is True, answer
        return int(answer["write_id"])

    return write


def _replace_unknown(daemon: Daemon, fake: FakeNotion) -> int:
    """A replace_body that lost both answers to its last trash."""
    _put(fake, P1, [block("paragraph", "old")])
    [old] = fake.block_ids(P1)
    fake.fail(rf"^/v1/blocks/{old}$", 502, 2, method="DELETE")
    answer = daemon.call(op="replace_body", page_id=P1, profile="wide", markdown="all new",
                         expected_body_version=daemon.read_ok()["body_version"])
    assert answer["code"] == "outcome_unknown", answer
    return int(answer["write_id"])


REVERTS: dict[str, Callable[[Daemon, FakeNotion], int]] = {
    **{op: _wrote(op) for op in ("append_body", "replace_body", "update_block",
                                 "delete_blocks")},
    # Reverts whose answer was lost, the body after them not read: the next one
    # looks where the first can have left it.
    "append_body, a revert unknown": lambda d, f: _unappend_stopped(d, f, True)[0],
    "delete_blocks, a revert unknown": lambda d, f: _undelete_stopped(d, f, True)[0],
    # The write itself, told by the body it can have left.
    "replace_body, unknown": _replace_unknown,
}


@pytest.mark.parametrize("done", REVERTS)
def test_read_body_after_a_revert_refused_for_the_body_gives_it_as_it_is(
    daemon: Daemon, fake: FakeNotion, done: str
) -> None:
    write_id = REVERTS[done](daemon, fake)
    _keep(daemon)

    async def body(s: Session) -> None:
        assert _payload(await s.call("read_body", page_id=P1))["source"] == "db"
        _edit(fake)

        refused = _refusal(await s.call("revert", write_id=write_id))
        assert refused.startswith("version_conflict: "), refused

        now = _payload(await s.call("read_body", page_id=P1))
        assert now["source"] == "live" and "EDITED" in now["markdown"], now
        done = _payload(await s.call("append_body", page_id=P1, markdown="more",
                                     expected_body_version=now["body_version"]))
        assert done["ok"] is True, done

    _client(daemon, body)


def test_read_body_after_a_revert_of_a_create_refused_for_the_body_gives_it_as_it_is(
    daemon: Daemon, fake: FakeNotion
) -> None:
    made = daemon.call(op="create_page", profile="wide", parent={"collection": "example_db"},
                       properties={"Name": "Made"}, body="One.")
    assert made["ok"] is True, made
    page = made["id"]
    _keep(daemon)
    fake._children[page].append(block("paragraph", "EDITED"))

    async def body(s: Session) -> tuple[dict, str, dict]:
        return (_payload(await s.call("read_body", page_id=page)),
                _refusal(await s.call("revert", write_id=made["write_id"])),
                _payload(await s.call("read_body", page_id=page)))

    old, refused, now = _client(daemon, body)

    assert old["source"] == "db" and "EDITED" not in old["markdown"], old
    assert refused.startswith("version_conflict: ") and "body" in refused, refused
    assert now["source"] == "live" and "EDITED" in now["markdown"], now


# -- what the refusal queues ---------------------------------------------------------


def _refused(daemon: Daemon, version: str = "not the version") -> None:
    answer = daemon.call(op="append_body", page_id=P1, profile="wide", markdown="more",
                         expected_body_version=version)
    assert answer["code"] == "version_conflict", answer


def test_a_wrong_version_of_a_body_the_copy_holds_as_it_is_queues_nothing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The copy is the body Notion has: read again, it would be the same."""
    _three(fake)
    _keep(daemon)

    _refused(daemon)
    _refused(daemon)

    assert _queue(daemon) == {}


def test_a_copy_behind_is_queued_once_and_read_once(daemon: Daemon, fake: FakeNotion) -> None:
    _three(fake)
    _keep(daemon)
    old = _copy(daemon)
    _edit(fake)

    _refused(daemon, old)
    first = _queue(daemon)
    assert first[P1]["reason"] == "refresh" and first[P1]["not_before"] is None
    _refused(daemon, old)
    again = _queue(daemon)
    assert again.keys() == first.keys()
    assert {**again[P1], "queued_at": None} == {**first[P1], "queued_at": None}

    _drain(daemon)
    assert _queue(daemon) == {}
    assert _copy(daemon) == daemon.read_ok()["body_version"] != old
    _refused(daemon, old)
    assert _queue(daemon) == {}


@pytest.mark.parametrize("reason", ["first", "sweep", "render", *_BEHIND])
def test_only_a_queuing_that_leaves_the_copy_current_is_made_anew(
    daemon: Daemon, fake: FakeNotion, reason: str
) -> None:
    """One that says the body is behind keeps its wait: a template Notion still fills,
    a read that failed."""
    _three(fake)
    _keep(daemon)
    wait = "9999-01-01T00:00:00.000Z"
    daemon.conn.execute(
        "INSERT INTO body_queue(page_id, reason, queued_at, not_before, attempts) "
        "VALUES (?, ?, '2026-01-01T00:00:00.000Z', ?, 2)", (P1, reason, wait))
    _edit(fake)

    _refused(daemon)

    entry = _queue(daemon)[P1]
    assert (entry["reason"], entry["not_before"], entry["attempts"]) == (
        (reason, wait, 2) if reason in _BEHIND else ("refresh", None, 0))
    assert entry["queued_at"] > "2026-01-01T00:00:00.000Z"  # a read under way is not kept


# -- a read of the body under way when the write is refused ---------------------------


@pytest.mark.parametrize("copy", [True, False], ids=["a copy", "no copy"])
@pytest.mark.parametrize("reason", [*body_queue._CHECKED, *_BEHIND])
def test_a_read_begun_before_the_edit_a_write_was_refused_for_is_not_kept(
    daemon: Daemon, fake: FakeNotion, reason: str, copy: bool
) -> None:
    """Whatever the page is queued for, its copy kept or not read yet: the next read
    gives the body a write goes through at, with no second conflict."""
    _nested(fake)
    _keep(daemon)
    old = _copy(daemon)
    if not copy:
        daemon.conn.execute("DELETE FROM bodies WHERE page_id = ?", (P1,))
    daemon.conn.execute("INSERT INTO body_queue(page_id, reason, queued_at) "
                        "VALUES (?, ?, '2026-01-01T00:00:00.000Z')", (P1, reason))
    worker = _begun(daemon, fake)
    _edit(fake)
    _refused(daemon, old)
    assert P1 in _queue(daemon)

    worker.drain(60, threading.Event())

    assert _queue(daemon) == {}
    assert _copy(daemon) != old

    async def body(s: Session) -> None:
        now = _payload(await s.call("read_body", page_id=P1))
        assert now["source"] == "db" and "EDITED" in now["markdown"], now
        done = _payload(await s.call("append_body", page_id=P1, markdown="more",
                                     expected_body_version=now["body_version"]))
        assert done["ok"] is True, done

    _client(daemon, body)


@pytest.mark.parametrize("reason", [*body_queue._CHECKED, *_BEHIND])
def test_a_page_queued_whose_copy_is_the_body_as_it_is_keeps_its_queuing_whole(
    daemon: Daemon, fake: FakeNotion, reason: str
) -> None:
    """A read of it under way is kept: it would be read twice for nothing."""
    _nested(fake)
    _keep(daemon)
    daemon.conn.execute("INSERT INTO body_queue(page_id, reason, queued_at) "
                        "VALUES (?, ?, '2026-01-01T00:00:00.000Z')", (P1, reason))
    before = _queue(daemon)

    _refused(daemon)

    assert _queue(daemon) == before


def test_a_first_read_that_waits_keeps_its_wait(daemon: Daemon, fake: FakeNotion) -> None:
    _nested(fake)
    _keep(daemon)
    daemon.conn.execute("DELETE FROM bodies WHERE page_id = ?", (P1,))
    wait = "9999-01-01T00:00:00.000Z"
    daemon.conn.execute(
        "INSERT INTO body_queue(page_id, reason, queued_at, not_before, attempts, last_error) "
        "VALUES (?, 'first', '2026-01-01T00:00:00.000Z', ?, 3, 'refused')", (P1, wait))

    _refused(daemon)
    _refused(daemon)

    entry = _queue(daemon)[P1]
    assert (entry["reason"], entry["not_before"], entry["attempts"], entry["last_error"]) == (
        "first", wait, 3, "refused")


def test_a_conflict_on_a_page_whose_body_the_sync_does_not_keep_queues_nothing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _three(fake)

    _refused(daemon)

    assert _queue(daemon) == {}


def test_a_conflict_is_answered_as_one_though_the_copy_could_not_be_queued(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _three(fake)
    _keep(daemon)
    _edit(fake)

    def locked(*_args: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(body_queue, "behind", locked)

    _refused(daemon, _copy(daemon))

    assert daemon.writes()[-1]["reason"] == "version_conflict"
    assert [r for r in caplog.records if "could not be queued" in r.getMessage()]


def test_with_the_daemon_down_after_a_conflict_the_copy_is_answered_as_stale(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _three(fake)
    _keep(daemon)
    _edit(fake)
    _refused(daemon, _copy(daemon))
    daemon.server.close()

    async def body(s: Session) -> dict:
        return _payload(await s.call("read_body", page_id=P1))

    answer = _client(daemon, body)

    assert (answer["source"], answer["body_stale"]) == ("db", True), answer
    assert "may be behind Notion" in answer["warning"]
