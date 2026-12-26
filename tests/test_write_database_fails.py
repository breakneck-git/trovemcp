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
from failing_database import FailingDatabase
from fake_notion import FakeNotion
from test_write_create import age, create

from trove.notion import NotionClient, Stopped
from trove.sync import body_read
from trove.write_protocol import SECOND_PAGE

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


def test_a_create_the_database_fails_once_sent_names_its_row_and_the_second_page(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    fails = FailingDatabase(monkeypatch)
    _once_sent(monkeypatch, lambda: fails.at(1))

    answer = create(daemon, properties={"Name": "Made by us"})

    (row,) = daemon.writes()
    assert answer["code"] == "outcome_unknown", answer
    assert answer["write_id"] == row["id"]
    assert f"write {row['id']} may have landed: {SECOND_PAGE}" in answer["error"], answer


@pytest.mark.parametrize("name", ["Draft", "Draft again"])  # the same request, another
def test_a_retry_with_a_key_never_says_only_that_nothing_was_written(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """The first request with the key lost its answer: it may have made its page. The
    retry fails at each statement in turn, before a request of its own went."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    first = create(daemon, properties={"Name": "Draft"}, idempotency_key="k-lost")
    assert first["code"] == "outcome_unknown", first
    age(daemon, first["write_id"], 3600)
    daemon.mark = len(fake.requests)
    fails = FailingDatabase(monkeypatch)
    taken_up = []

    for n in range(1, 100):
        fails.at(n)
        answer = create(daemon, properties={"Name": name}, idempotency_key="k-lost")
        fails.mend()
        if fake.posts()[1:]:
            break
        assert answer["ok"] is False, answer
        taken_up.append(answer["code"] == "outcome_unknown")
        if taken_up[-1]:
            assert answer["write_id"] == first["write_id"], answer
            assert f"write {first['write_id']} may have landed" in answer["error"], answer
        else:
            assert answer["code"] == "internal_error" and answer["write_id"] is None, answer
            assert answer["error"].endswith(
                "nothing was written by this call; an earlier one with its idempotency_key "
                "may have landed: retry with the same key"), answer
        if name != "Draft" and _row(daemon, first["write_id"])["state"] == "failed":
            break  # it did not land, and the key is free

    assert True in taken_up and False in taken_up


def test_a_retry_with_a_key_that_failed_once_has_a_row_and_says_the_same(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    FailingDatabase(monkeypatch).at(3, once=True)  # past the names of the collections, read twice

    answer = create(daemon, properties={"Name": "Draft"}, idempotency_key="k-lost")

    (row,) = daemon.writes()
    assert answer["code"] == "internal_error" and answer["write_id"] == row["id"], answer
    assert (row["state"], row["idempotency_key"]) == ("failed", None)
    assert answer["error"].endswith("may have landed: retry with the same key"), answer


def test_a_call_with_a_key_that_failed_past_its_own_row_names_no_earlier_one(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It has a row of its own once the key was looked for: no earlier call held it."""
    def broken(*_args: object) -> dict:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(NotionClient, "create_page", broken)

    answer = create(daemon, properties={"Name": "Draft"}, idempotency_key="k-own")

    (row,) = daemon.writes()
    assert answer["code"] == "internal_error" and answer["write_id"] == row["id"], answer
    assert row["idempotency_key"] == "k-own" and daemon.sent() == []
    assert answer["error"].endswith("; nothing was written"), answer


def _row(daemon: Daemon, write_id: int) -> dict:
    return next(r for r in daemon.writes() if r["id"] == write_id)
