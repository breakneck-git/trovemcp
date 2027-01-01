"""A request of a `revert` that Notion carries out only later, its daemon stopped or its answer
lost: nobody having edited the body, the ways back stay as they were, whatever was asked before it
landed. Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion, _Rejected
from test_body import block
from test_read_body import _put
from test_revert_edited_by_hand import _refused, _write
from test_revert_of_a_reverted_revert import OPS, _follow, _reverted
from test_revert_replace_in_place import _row

from trove.sync import write_journal

NEW = "".join(f"new {n}\n\n" for n in range(8))


def _written(daemon: Daemon, fake: FakeNotion, op: str) -> str:
    """Write 1; the body before it."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    before = daemon.read_ok()["markdown"]
    assert _write(daemon, op, markdown=NEW)["write_id"] == 1
    return before


def _stopped_on_the_way(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
                        row: int, nth: int) -> tuple[Any, ...]:
    """`revert` of `row`, its daemon stopped with the `nth` of its requests that change a block
    on the way: that request."""
    real, held = fake._route, list[tuple[Any, ...]]()
    seen = 0
    journal = sqlite3.connect(":memory:", check_same_thread=False)

    def route(method: str, path: str, query: Any, body: Any) -> Any:
        nonlocal seen
        if method in ("DELETE", "PATCH") and "/blocks/" in path and not held:
            seen += 1
            if seen == nth:
                held.append((method, path, query, body))
                file = sqlite3.connect(daemon.conn.execute("PRAGMA database_list").fetchone()[2])
                file.backup(journal)
                file.close()
        if held:
            raise _Rejected(502, "bad_gateway", "its daemon stopped")
        return real(method, path, query, body)

    with monkeypatch.context() as going:
        going.setattr(fake, "_route", route)
        daemon.revert(row)
    journal.backup(daemon.conn)  # as the rows stood when the daemon stopped
    journal.close()
    write_journal.close_stopped(daemon.conn)
    fake.clear_failures()
    (late,) = held
    return late


def _journal(daemon: Daemon, upto: int) -> list[tuple[Any, ...]]:
    return [tuple(row) for row in daemon.conn.execute(
        "SELECT * FROM writes WHERE id <= ? ORDER BY id", (upto,))]


ASKED = pytest.mark.parametrize("asked", [False, True], ids=["none asked", "a middle one asked"])


@ASKED
@OPS
def test_the_last_trash_of_a_stopped_revert_lands_after_an_earlier_call_was_refused(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, asked: bool
) -> None:
    before = _written(daemon, fake, op)
    middle = _reverted(daemon, fake, monkeypatch, 1, "left")
    by = _reverted(daemon, fake, monkeypatch, 1, "left")
    left = json.loads(_row(daemon, by)["after_json"])["left"]
    late = _stopped_on_the_way(daemon, fake, monkeypatch, 1, len(left))
    rows = _journal(daemon, 4)
    if asked:
        assert daemon.revert(middle)["ok"] is False
        assert _journal(daemon, 4) == rows  # how it ended, the next revert of the write says
    fake._route(*late)

    answer = daemon.revert(1)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert daemon.read_ok()["markdown"] == before


@ASKED
def test_what_a_stopped_revert_wrote_anew_lands_after_an_earlier_call_was_refused(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, asked: bool
) -> None:
    _written(daemon, fake, "append_body")
    middle = _reverted(daemon, fake, monkeypatch, 1, "left")
    _reverted(daemon, fake, monkeypatch, 1, "left")
    done = _reverted(daemon, fake, monkeypatch, 1, "done")
    late = _stopped_on_the_way(daemon, fake, monkeypatch, done, 1)
    rows = _journal(daemon, 5)
    if asked:
        assert daemon.revert(middle)["ok"] is False
        assert _journal(daemon, 5) == rows
    fake._route(*late)

    answer = daemon.revert(done)

    assert answer["ok"] is True, answer


@OPS
def test_a_revert_stopped_with_the_body_written_back_is_named_by_the_one_it_reverts(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The journal holds it as unknown still, and a revert of it is refused."""
    before = _written(daemon, fake, op)
    done = _reverted(daemon, fake, monkeypatch, _reverted(daemon, fake, monkeypatch, 1, "left"),
                     "done")
    late = _stopped_on_the_way(daemon, fake, monkeypatch, done, 2)
    assert late[0] == "DELETE" and _row(daemon, 4)["state"] == write_journal.UNKNOWN

    said = _refused(daemon, fake, 1, "invalid_value")

    _follow(daemon, said, 1)
    assert daemon.read_ok()["markdown"] == before


@OPS
def test_a_trash_that_lands_as_the_next_revert_sends_it_again_is_no_edit(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Notion says to that one that there is no such block: it is in the trash by then."""
    before = _written(daemon, fake, op)
    real, held = fake._route, list[tuple[Any, ...]]()

    def lost(method: str, path: str, query: Any, body: Any) -> Any:
        if method == "DELETE" and not held:
            held.append((method, path, query, body))
        if held:
            raise _Rejected(502, "bad_gateway", "no answer")
        return real(method, path, query, body)

    def lands(method: str, path: str, query: Any, body: Any) -> Any:
        if held and (method, path) == held[0][:2]:
            real(*held.pop())
        return real(method, path, query, body)

    with monkeypatch.context() as going:
        going.setattr(fake, "_route", lost)
        assert daemon.revert(1)["ok"] is False
        fake.clear_failures()
        going.setattr(fake, "_route", lands)
        between = daemon.revert(1)
    assert not held, between

    answer = between if between["ok"] else daemon.revert(1)

    assert answer["ok"] is True and answer["left"] == [], (between, answer)
    assert daemon.read_ok()["markdown"] == before
