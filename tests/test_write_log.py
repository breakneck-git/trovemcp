"""The lines a write leaves in the daemon's log go under one name, `trove.sync.write`:
whoever watches the log filters by it, whichever module of the write path wrote them.

Every id, name and value is invented.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

import pytest
from daemon import P1, P2, Daemon
from fake_notion import FakeNotion
from test_write_move import MOVE, move_daemon, to_other  # noqa: F401 - fixtures

LOGGER = "trove.sync.write"


def _update(daemon: Daemon) -> dict:
    return daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       properties={"Amount": 9})


def _names(caplog: pytest.LogCaptureFixture, words: str) -> list[tuple[str, int]]:
    return [(r.name, r.levelno) for r in caplog.records if words in r.getMessage()]


def test_a_write_landed_though_its_answer_was_lost(
    daemon: Daemon, fake: FakeNotion, caplog: pytest.LogCaptureFixture
) -> None:
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", applied=True)
    with caplog.at_level(logging.INFO):
        assert _update(daemon)["ok"] is True
    assert _names(caplog, "the write landed though its answer was lost") == [
        (LOGGER, logging.INFO)]


def test_a_write_sent_once_more(
    daemon: Daemon, fake: FakeNotion, caplog: pytest.LogCaptureFixture
) -> None:
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH")
    with caplog.at_level(logging.INFO):
        assert _update(daemon)["ok"] is True
    assert _names(caplog, "the write did not land when last read") == [(LOGGER, logging.INFO)]


def test_a_page_written_but_not_read_back(
    daemon: Daemon, fake: FakeNotion, caplog: pytest.LogCaptureFixture
) -> None:
    fake.fail(f"/v1/pages/{P1}$", 500, times=3, method="GET", after=1)
    with caplog.at_level(logging.INFO):
        assert _update(daemon)["db_fresh"] is False
    assert _names(caplog, "written, but not read back") == [(LOGGER, logging.WARNING)]


def test_a_move_landed_though_its_answer_was_lost(
    daemon: Daemon, fake: FakeNotion, caplog: pytest.LogCaptureFixture
) -> None:
    fake.fail(f"{MOVE}$", 503, times=1, method="POST", applied=True)
    with caplog.at_level(logging.INFO):
        assert to_other(daemon)["ok"] is True
    assert _names(caplog, f"{P2}: the move landed though its answer was lost") == [
        (LOGGER, logging.INFO)]


def test_a_revert_whose_row_holds_a_text_that_cannot_be_read(
    daemon: Daemon, caplog: pytest.LogCaptureFixture
) -> None:
    """It is refused in words; the turns it takes are told by the rest of the row."""
    write_id = _update(daemon)["write_id"]
    with daemon.conn:  # a text SQLite cannot decode
        daemon.conn.execute("UPDATE writes SET reason = CAST(x'ff' AS TEXT) WHERE id = ?",
                            (write_id,))
    with caplog.at_level(logging.INFO):
        answer = daemon.revert(write_id, profile="editor")
    assert answer["code"] == "invalid_value", answer
    assert "the reason of its journal row cannot be read; nothing was written" in answer["error"]
    assert _names(caplog, "is not known") == []


def _smash_what_it_held(conn: sqlite3.Connection, path: Path, write_id: int) -> None:
    """Bytes of no meaning over the pages of the file that hold the rest of a long row."""
    mark = "held before "
    with conn:
        conn.execute("UPDATE writes SET before_json = ? WHERE id = ?",
                     (json.dumps(mark * 3000), write_id))
    assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    raw = bytearray(path.read_bytes())
    size = int.from_bytes(raw[16:18], "big")
    held = [at for at in range(size, len(raw), size)  # but for its leaf, where the row begins
            if raw[at] != 0x0D and mark.encode() * 2 in raw[at:at + size]]
    assert len(held) > 2
    for at in held:
        raw[at:at + size] = b"\xa5" * size
    path.write_bytes(raw)
    conn.execute("PRAGMA shrink_memory")  # the pages as they were are kept in memory


def test_a_revert_whose_row_is_damaged_on_the_disk(
    daemon: Daemon, caplog: pytest.LogCaptureFixture
) -> None:
    write_id = _update(daemon)["write_id"]
    _smash_what_it_held(daemon.conn, daemon.root / "t.db", write_id)
    with caplog.at_level(logging.INFO):
        assert daemon.revert(write_id, profile="editor")["code"] == "internal_error"
    assert _names(caplog, f"which turns the revert of write {write_id} takes is not known") == [
        (LOGGER, logging.WARNING)]
