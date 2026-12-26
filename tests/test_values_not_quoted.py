"""An error met as the database is read may quote what is in it: Python's `sqlite3` module
does, for a text that is no UTF-8. No answer repeats it, nor what the sync records of the
failure, which the answers are made of. The log has it whole.

The words of SQLite itself quote nothing, and are told. Every value is invented.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import page_id
from support import FakeClock
from test_second_sync import _writing, ran, syncing
from test_server_stdio import _calls
from test_sync_runner import (  # noqa: F401 - fixture
    CONFIG,
    DS_A,
    T0,
    loan,
    make_runner,
    process_env,
    runner_fake,
)

from trove.sync import write

VALUE = "Example title"


def _no_text_in(path: Path, table: str, column: str, where: str) -> None:
    """One byte lost of a value: no UTF-8 any more, which Python's module refuses to read."""
    with closing(sqlite3.connect(path, timeout=20)) as conn, conn:
        assert conn.execute(
            f"UPDATE {table} SET {column} = CAST(? AS TEXT) WHERE {where}",
            (json.dumps({"Name": VALUE}).encode() + b"\xff",)).rowcount == 1


def _answers(env: dict[str, str], *calls: tuple[str, dict[str, Any]], **more: str) -> list[str]:
    _names, results = _calls(
        Path(env["TROVE_CONFIG"]), list(calls), {"TROVE_DB": env["TROVE_DB"], **more})
    return [" ".join(part.text for part in result.content) for result in results]


def _recorded(path: Path) -> list[tuple]:
    """What the sync wrote down of its failures."""
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(
            "SELECT attempt_error FROM sync_state WHERE attempt_error IS NOT NULL UNION ALL "
            "SELECT error FROM sync_runs WHERE error IS NOT NULL").fetchall()


def test_a_page_a_pass_cannot_read_is_not_quoted(tmp_path: Path, fake) -> None:
    """The kept row of a page in the trash is damaged, and the page is restored in Notion."""
    fake.put_page(DS_A, loan(5))
    path = tmp_path / "t.db"
    env = process_env(tmp_path, fake.base_url, CONFIG)
    with syncing(env, path) as sync:
        sync.terminate()
        assert sync.wait(timeout=30) == 0
    page = f"id = '{page_id(5)}'"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(f"UPDATE pages SET gone_at = '2026-10-17T07:00:00.000Z' WHERE {page}")
    _no_text_in(path, "pages", "props_json", page)

    ended = ran(env)

    assert ended.returncode == 1 and VALUE in ended.stderr
    assert ("OperationalError",) in _recorded(path) and VALUE not in str(_recorded(path))
    asked, listed = _answers(env, ("inspect_sync", {}), ("query", {"collection": "loans"}))
    assert "OperationalError" in asked and VALUE not in asked + listed


def test_what_a_write_cannot_read_is_not_quoted(tmp_path: Path, short_dir: Path, fake) -> None:
    path = tmp_path / "t.db"
    env = process_env(tmp_path, fake.base_url, _writing(tmp_path, short_dir / "w.sock"))
    page = loan(1)["id"]
    with syncing(env, path):
        until = time.monotonic() + 30
        while not (short_dir / "w.sock").exists() and time.monotonic() < until:
            time.sleep(0.05)
        with closing(sqlite3.connect(path, timeout=20)) as conn, conn:
            (version,) = conn.execute("SELECT version FROM pages").fetchone()
            conn.execute("INSERT INTO writes(id, created_at, op, state, collection, target_kind, "
                         "target_id, profile) VALUES (7, '2026-10-17T07:00:00.000Z', "
                         "'update_page', 'done', 'loans', 'page', ?, 'editor')", (page,))
        _no_text_in(path, "writes", "before_json", "id = 7")
        _no_text_in(path, "pages", "props_json", f"id = '{page}'")

        said = _answers(
            env, ("revert", {"write_id": 7}),
            ("update_page", {"page_id": page, "properties": {"Fee": 5},
                             "expected_version": version}), TROVE_PROFILE="editor")

    for answer in said:
        assert "internal error: OperationalError; nothing was written" in answer
        assert VALUE not in answer


def test_an_error_of_another_kind_is_recorded_by_its_kind_and_logged_whole(
    conn, fake, caplog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One that says something else is logged again, though it is recorded alike."""
    clock = FakeClock(T0)
    runner = make_runner(conn, fake, clock)
    runner.start()
    assert runner.tick() == "full"
    real, quoted = write.upsert_pages, VALUE

    def broken(conn, source, *args, **kwargs):
        if source.name == "loans":
            raise KeyError(quoted)
        return real(conn, source, *args, **kwargs)

    monkeypatch.setattr(write, "upsert_pages", broken)
    caplog.set_level(logging.ERROR, logger="trove.sync")
    for quoted in (VALUE, VALUE, "Another title"):
        fake.put_page(DS_A, loan(1, edited=clock.now.strftime("%Y-%m-%dT%H:%M:00.000Z")))
        clock.advance(15)
        assert runner.tick() == "incremental"

    recorded = {row[0] for row in conn.execute(
        "SELECT attempt_error FROM sync_state WHERE collection = 'loans' UNION ALL "
        "SELECT error FROM sync_runs WHERE ok = 0")}
    assert recorded == {"KeyError"}
    assert [str(r.exc_info[1]) for r in caplog.records if r.exc_info] == [
        repr(VALUE), repr("Another title")]
