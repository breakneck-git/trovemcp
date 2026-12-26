"""The writer's connection, failing at a chosen statement of a call of the write socket."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing
from typing import Any

import pytest
from daemon import Daemon

from trove import db
from trove.sync.write_socket import CALL_THREAD

FULL = "database or disk is full"


def disk_full() -> sqlite3.OperationalError:
    """What SQLite raises where there is no room. One made by hand lacks the code by which its
    words are told from those of Python's module, which may quote a value."""
    with closing(sqlite3.connect(":memory:")) as small:
        small.execute("PRAGMA max_page_count = 1")
        with pytest.raises(sqlite3.OperationalError, match=FULL) as caught:
            small.execute("CREATE TABLE loans(id)")
        return caught.value


class FailingDatabase:
    """`at(n)`: the nth statement of the next calls fails, and every one after it until
    `mend()`, as on a disk that is full; with `once`, that one alone. Only the
    statements of calls count, not those of the test. A ROLLBACK is let through: SQLite
    undoes a transaction whatever the disk does."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._ran = 0
        self._at: int | None = None
        self._once = False
        real = db.WriterConnection.execute

        def execute(conn: db.WriterConnection, sql: str, parameters: Any = (), /
                    ) -> sqlite3.Cursor:
            if threading.current_thread().name == CALL_THREAD and sql != "ROLLBACK":
                self._ran += 1
                if self._at is not None and (
                        self._ran == self._at or self._ran > self._at and not self._once):
                    raise disk_full()
            return real(conn, sql, parameters)

        monkeypatch.setattr(db.WriterConnection, "execute", execute)

    def at(self, n: int, *, once: bool = False) -> None:
        self._ran, self._at, self._once = 0, n, once

    def mend(self) -> None:
        self._at = None


def assert_honest_at_every_step(daemon: Daemon, fails: FailingDatabase,
                                send: Callable[[], dict], held: Callable[[], object]) -> None:
    """The database fails at each statement of the call in turn: as long as no request
    that writes went, the answer says that nothing was written and Notion holds what it
    `held`; at the first statement after some did, that the write may have landed. The daemon
    is left with no transaction open."""
    before = held()
    for n in range(1, 100):
        fails.at(n)
        answer = send()
        fails.mend()
        assert not daemon.conn.in_transaction
        assert answer["ok"] is False, (n, answer)
        if daemon.sent():
            break
        assert answer["code"] == "internal_error", (n, answer)
        assert f"{FULL}; nothing was written" in answer["error"], (n, answer)
        assert held() == before, n
    assert n > 1 and daemon.sent()
    assert answer["code"] == "outcome_unknown", answer
    assert FULL in answer["error"] and "may have landed" in answer["error"], answer
    assert "nothing was written" not in answer["error"], answer
