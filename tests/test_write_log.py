"""The lines a write leaves in the daemon's log go under one name, `trove.sync.write`:
whoever watches the log filters by it, whichever module of the write path wrote them.

Every id, name and value is invented.
"""

from __future__ import annotations

import logging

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


def test_a_revert_whose_row_cannot_be_read(
    daemon: Daemon, caplog: pytest.LogCaptureFixture
) -> None:
    write_id = _update(daemon)["write_id"]
    with daemon.conn:  # a text SQLite cannot decode: a row damaged on disk
        daemon.conn.execute("UPDATE writes SET reason = CAST(x'ff' AS TEXT) WHERE id = ?",
                            (write_id,))
    with caplog.at_level(logging.INFO):
        assert daemon.revert(write_id, profile="editor")["code"] == "internal_error"
    assert _names(caplog, f"which turns the revert of write {write_id} takes is not known") == [
        (LOGGER, logging.WARNING)]
