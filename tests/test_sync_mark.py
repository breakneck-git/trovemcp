"""What the answers say of a sync that is gone, from the file it keeps beside the database.

The cases of a process start `trove-sync` itself. Every id and value here is invented.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import NOW, NOW_DT, SyncDb, settings_for
from test_second_sync import STILL, started, syncing
from test_server_stdio import _call, _payload
from test_sync_runner import process_env, runner_fake  # noqa: F401 - fixture

from trove import db, sync_mark
from trove.catalog import Catalog

GONE = ("the sync is not running, and was not asked to stop: its log, or the service manager, "
        "may say why")
BEFORE = "2026-10-18T07:59:00.000Z"


def state_of(path: Path) -> Path:
    return path.with_name(path.name + "-sync.state")


def told(env: dict[str, str]) -> dict[str, Any]:
    """What the server's `inspect_sync` says of the sync."""
    answer = _payload(
        _call(Path(env["TROVE_CONFIG"]), "inspect_sync", TROVE_DB=env["TROVE_DB"])[1])
    return {"warning": answer["freshness"]["warning"], "stale": answer["freshness"]["stale"],
            "problems": [line for line in answer["problems"] if line.startswith("the ")]}


@contextmanager
def looked_at(path: Path) -> Iterator[int]:
    """A reader that holds the state file of `path`, as each does for a moment."""
    fd = os.open(state_of(path), os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield fd
    finally:
        os.close(fd)


def test_a_killed_sync_is_told_at_once(tmp_path: Path, fake) -> None:
    env = process_env(tmp_path, fake.base_url, STILL)
    with syncing(env, tmp_path / "t.db") as sync:
        assert told(env) == {"warning": None, "stale": False, "problems": []}

        sync.send_signal(signal.SIGKILL)
        sync.wait(timeout=30)

        assert told(env) == {"warning": GONE, "stale": False, "problems": [GONE]}


def test_a_sync_asked_to_stop_is_said_to_have_stopped_as_before(tmp_path: Path, fake) -> None:
    env = process_env(tmp_path, fake.base_url, STILL)
    with syncing(env, tmp_path / "t.db") as sync:
        sync.terminate()
        assert sync.wait(timeout=30) == 0

        said = told(env)

    assert said["warning"].startswith("the sync was stopped at ") and ";" not in said["warning"]
    assert (said["stale"], said["problems"]) == (False, [])


@pytest.mark.parametrize(("mode", "wanted"), [(0o640, 0o640), (0o600, 0o600), (0o664, 0o640)])
def test_the_state_is_for_whoever_reads_the_database_and_no_wider(
    tmp_path: Path, fake, mode: int, wanted: int
) -> None:
    path = tmp_path / "t.db"
    db.open_writer(path).close()
    path.chmod(mode)
    others = [gid for gid in os.getgroups() if gid != path.stat().st_gid]
    if others:
        os.chown(path, -1, others[0])

    with syncing(process_env(tmp_path, fake.base_url, STILL), path):
        state = state_of(path).stat()

    assert (state.st_mode & 0o777, state.st_gid) == (wanted, path.stat().st_gid)


def test_a_new_database_has_a_state_of_its_mode(tmp_path: Path, fake) -> None:
    """The file is there before the database is."""
    path = tmp_path / "t.db"
    with syncing(process_env(tmp_path, fake.base_url, STILL), path):
        assert state_of(path).stat().st_mode & 0o777 == path.stat().st_mode & 0o640


def test_a_reader_that_looks_as_the_sync_starts_holds_nothing_up(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    sync_mark.Keeper(path, BEFORE).close()
    with looked_at(path) as fd:
        done = threading.Timer(0.2, fcntl.flock, (fd, fcntl.LOCK_UN))
        done.start()
        keeper = sync_mark.Keeper(path, NOW)
        done.join()

    found = sync_mark.seen(path)
    keeper.close()

    assert found is not None and found[0].process == NOW and found[1]


def test_a_reader_that_holds_the_state_leaves_the_sync_to_work_without_it(
    tmp_path: Path, fake
) -> None:
    """It writes nothing then: what the file says is of the process before."""
    path = tmp_path / "t.db"
    env = process_env(tmp_path, fake.base_url, STILL)
    with syncing(env, path) as first:
        mine = started(path)
        first.kill()
        first.wait(timeout=30)
    left = state_of(path).read_bytes()

    with looked_at(path), syncing(env, path) as second:
        started(path, after=mine)
        assert state_of(path).read_bytes() == left
        assert told(env)["warning"] is None
        second.kill()
        second.wait(timeout=30)

    assert state_of(path).read_bytes() == left
    assert told(env) == {"warning": None, "stale": False, "problems": []}


def _catalog(sync_db: SyncDb) -> Catalog:
    return Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)


def _said(sync_db: SyncDb) -> tuple[str | None, list[str]]:
    answer = _catalog(sync_db).answer()
    return answer.freshness(["loans"]).warning, answer.problems()


def _left(sync_db: SyncDb, process: str = NOW) -> dict[str, Any]:
    """The state of a sync that began at `process` and was killed; the database says NOW."""
    db.set_meta(sync_db.conn, "process_started_at", NOW, NOW)
    keeper = sync_mark.Keeper(sync_db.path, process)
    keeper.recorded(process)
    keeper.close()
    return json.loads(state_of(sync_db.path).read_bytes())


@pytest.mark.parametrize("state", [
    "none", "", "no json", "[]", "7", "{}", '{"process": 7}', "of another shape",
    "[" * 4000, "no text", "a directory"])
def test_with_no_state_to_read_the_answers_are_as_before(sync_db: SyncDb, state: str) -> None:
    whole = _left(sync_db)
    assert _said(sync_db) == (GONE, [GONE])
    file = state_of(sync_db.path)
    if state in ("none", "a directory"):
        file.unlink()
        if state == "a directory":
            file.mkdir()
    elif state == "no text":
        file.write_bytes(b"\xa5" * sync_mark.SIZE)
    elif state == "of another shape":
        file.write_text(json.dumps({**whole, "why": ["a", "list"]}))
    else:
        file.write_text(state)

    assert _said(sync_db) == (None, [])


def test_a_sync_of_a_version_that_keeps_no_state_is_not_said_to_be_gone(
    sync_db: SyncDb
) -> None:
    """It began after the process the file is of, as the database says."""
    _left(sync_db, BEFORE)

    assert _said(sync_db) == (None, [])


def test_a_sync_that_did_not_come_to_record_its_start_is_not_said_to_be_gone(
    sync_db: SyncDb
) -> None:
    """The database speaks of the process before it."""
    _left(sync_db, BEFORE)
    sync_mark.Keeper(sync_db.path, NOW).close()

    assert _said(sync_db) == (None, [])


def test_a_sync_that_stops_as_an_answer_is_made_is_not_said_to_be_gone(
    sync_db: SyncDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It writes that it stopped, and then lets go of the file."""
    db.set_meta(sync_db.conn, "process_started_at", NOW, NOW)
    answer = _catalog(sync_db).answer()
    real = sync_mark.seen

    def stopping(path: Path) -> object:
        db.set_meta(sync_db.conn, "process_stopped_at", "", NOW)
        keeper = sync_mark.Keeper(path, NOW)
        keeper.recorded(NOW)
        db.set_meta(sync_db.conn, "process_stopped_at", NOW, NOW)
        keeper.close()
        return real(path)

    monkeypatch.setattr(sync_mark, "seen", stopping)

    assert answer.problems() == []
    assert answer.freshness(["loans"]).warning == f"the sync was stopped at {NOW}"


def test_the_state_is_never_written_through_a_link(tmp_path: Path) -> None:
    """One put there by whoever may write in the directory would lead to any file."""
    other = tmp_path / "other"
    other.write_text("kept")
    other.chmod(0o604)
    state_of(tmp_path / "t.db").symlink_to(other)

    keeper = sync_mark.Keeper(tmp_path / "t.db", NOW)
    keeper.recorded(NOW)
    keeper.close()

    assert other.read_text() == "kept" and other.stat().st_mode & 0o777 == 0o604


def test_the_state_has_one_size_from_the_first(tmp_path: Path) -> None:
    """Written over in place, it needs no space a full disk does not have."""
    path = tmp_path / "t.db"
    keeper = sync_mark.Keeper(path, NOW)
    first = state_of(path).stat().st_size
    keeper.recorded(NOW)
    keeper.close()

    assert first == state_of(path).stat().st_size == 4096
