"""The database fails under a call of the write socket, and the daemon lives on.

The caller is answered with a code, never left with a closed connection: nothing was
written where no request that writes went to Notion, `outcome_unknown` where one did.
The database is full as SQLite has it (`max_page_count`). Every id, name and value
is invented.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion

from trove.notion import NotionClient, Stopped
from trove.sync import body_read

LONG = "a synthetic sentence. " * 80


@pytest.fixture(name="full")
def _full(daemon: Daemon) -> Iterator[Callable[[], None]]:
    """`full()`: from now on the database takes not one page more, and the pages of
    `writes` have no room for a row."""

    def fill() -> None:
        daemon.conn.execute("PRAGMA max_page_count = 1")  # as many as it has: no fewer
        for reason in (LONG, ""):
            with pytest.raises(sqlite3.OperationalError, match="full"):
                while True:
                    daemon.conn.execute(
                        "INSERT INTO writes(created_at, op, state, reason) "
                        "VALUES ('2026-10-01T00:00:00.000Z', 'filler', 'done', ?)", (reason,))

    yield fill
    daemon.conn.execute("PRAGMA max_page_count = 1000000")


def _update(daemon: Daemon, **extra: Any) -> dict:
    return daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       properties={"Notes": LONG, "Amount": 7}, **extra)


def _once_sent(monkeypatch: pytest.MonkeyPatch, then: Callable[[], None]) -> None:
    """`then` right after the first request that writes was answered."""
    real = NotionClient._send
    left = [then]

    def send(self: NotionClient, method: str, path: str, body: dict | None,
             attempt: int, write: bool = False) -> dict:
        answer = real(self, method, path, body, attempt, write)
        if write and left:
            left.pop()()
        return answer

    monkeypatch.setattr(NotionClient, "_send", send)


def test_a_write_on_a_full_disk_says_that_nothing_went_to_notion(
    daemon: Daemon, full: Callable[[], None]
) -> None:
    full()

    answer = _update(daemon)

    assert answer["code"] == "internal_error", answer
    assert "database or disk is full" in answer["error"], answer
    assert answer["error"].endswith("nothing was written"), answer
    assert daemon.sent() == []


def test_a_write_whose_disk_filled_once_it_was_sent_may_have_landed(
    daemon: Daemon, fake: FakeNotion, full: Callable[[], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    _once_sent(monkeypatch, full)

    answer = _update(daemon)

    assert answer["code"] == "outcome_unknown", answer
    assert "database or disk is full" in answer["error"], answer
    assert "may have landed" in answer["error"], answer
    assert "nothing was written" not in answer["error"], answer
    assert len(daemon.sent()) == 1
    assert fake.page(P1)["properties"]["Amount"]["number"] == 7


def test_the_daemon_writes_again_once_there_is_room(
    daemon: Daemon, full: Callable[[], None]
) -> None:
    full()
    assert _update(daemon)["ok"] is False
    daemon.conn.execute("PRAGMA max_page_count = 1000000")

    assert _update(daemon)["ok"] is True


def test_a_read_the_database_fails_is_answered_as_one_that_read_nothing(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object, **_kwargs: object) -> dict:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(body_read, "read_body_asked", broken)

    answer = daemon.call(op="read_body", page_id=P1)

    assert answer["code"] == "sync_down", answer
    assert "disk I/O error" in answer["error"] and "nothing was read" in answer["error"], answer


def test_a_write_a_stop_ends_before_it_was_sent_is_told_that_nothing_was_written(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stopped(*_args: object, **_kwargs: object) -> dict:
        raise Stopped()

    monkeypatch.setattr(daemon.service, "_journaled", stopped)

    answer = _update(daemon)

    assert answer["code"] == "sync_down", answer
    assert answer["error"].endswith("nothing was written"), answer
