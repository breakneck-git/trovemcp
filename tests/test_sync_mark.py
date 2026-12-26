"""What the answers say of a sync that is gone, from the file it keeps beside the database.

The cases of a process start `trove-sync` itself. Every id and value here is invented.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import NOW, NOW_DT, SyncDb, settings_for
from support import FakeClock, client_for
from test_catalog import _FailingConnection
from test_second_sync import STILL, ran, started, syncing
from test_server_stdio import _call, _payload
from test_sync_runner import DS_A, process_env, runner_fake  # noqa: F401 - fixture
from test_sync_runner import settings_for as runner_settings

from trove import db, sync_mark
from trove.catalog import Catalog
from trove.errors import DatabaseUnreadable
from trove.sync import write_journal
from trove.sync.runner import Runner

GONE = ("the sync is not running, and was not asked to stop: its log, or the service manager, "
        "may say why")
BEFORE = "2026-10-18T07:59:00.000Z"
STAMP = r"\d{4}-\d\d-\d\dT[\d:.]+Z"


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


def made_anew(at: str) -> str:
    return (f"the database was made anew at {at}, for the one before was gone or empty: the "
            "journal of writes began again, and no write before that can be reverted, unless "
            "you put the journal back (Trove's README, \"A damaged database\")")


@pytest.mark.parametrize("lost", ["gone", "empty"])
def test_a_database_made_anew_is_told_by_every_process_since(
    tmp_path: Path, fake, lost: str
) -> None:
    path = tmp_path / "t.db"
    env = process_env(tmp_path, fake.base_url, STILL)
    with syncing(env, path):
        first = started(path)
        assert told(env)["problems"] == []
    for end in ("", "-wal", "-shm"):
        path.with_name(path.name + end).unlink()
    if lost == "empty":
        path.touch()

    with syncing(env, path):
        anew = started(path)
        assert anew > first
        assert told(env) == {"warning": None, "stale": False, "problems": [made_anew(anew)]}
    with syncing(env, path):
        started(path, after=anew)
        assert told(env)["problems"] == [made_anew(anew)]


def _began(path: Path, fake, now: datetime = NOW_DT, *, dies: bool = False) -> str | None:
    """A process of the sync began at `now`, and died before or after it wrote that in the
    database: since when that is said to be new."""
    clock = FakeClock(now)
    keeper = sync_mark.Keeper(path, db.stamp(now))
    with closing(db.open_writer(path)) as conn:
        if not dies:
            Runner(conn, client_for(fake), runner_settings(), clock=clock, sleep=clock.sleep,
                   keeper=keeper).start()
        row = conn.execute("SELECT value FROM sync_meta WHERE key = 'made_anew_at'").fetchone()
    keeper.close()
    return row and row[0]


def test_a_first_database_is_not_said_to_be_made_anew(tmp_path: Path, fake) -> None:
    """Nor where the first process died before it wrote anything in it."""
    path = tmp_path / "t.db"

    assert _began(path, fake, dies=True) is None
    assert _began(path, fake) is None
    assert _began(path, fake) is None


def test_a_database_made_anew_is_told_though_the_process_that_made_it_died(
    tmp_path: Path, fake
) -> None:
    path = tmp_path / "t.db"
    _began(path, fake)
    path.unlink()
    later = NOW_DT + timedelta(minutes=5)

    assert _began(path, fake, dies=True) is None
    assert _began(path, fake, later) == db.stamp(later)


def test_a_database_made_anew_is_told_for_seven_days(sync_db: SyncDb) -> None:
    db.set_meta(sync_db.conn, "made_anew_at", NOW, NOW)

    def problems(after: timedelta) -> list[str]:
        answer = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT + after).answer()
        return [line for line in answer.problems() if "made anew" in line]

    assert problems(timedelta(days=7) - timedelta(seconds=1)) == [made_anew(NOW)]
    assert problems(timedelta(days=7)) == []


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


# trove-sync whose pause, where the bodies are read, ends as {error}, the passes before it
# made.
_FAILS_IN_THE_PAUSE = """
import sqlite3
from trove.sync import bodies, runner

def drain(*_):
    raise {error}

bodies.Worker.drain = drain
runner.main()
"""
FULL = "database or disk is full"


def fails_in_the_pause(env: dict[str, str], error: str) -> None:
    ended = ran(env, code=_FAILS_IN_THE_PAUSE.format(error=error))
    assert ended.returncode == 1, ended.stderr


def said_once(env: dict[str, str], wanted: str | None) -> bool:
    """Whether the answers come to say `wanted` of the sync within 30 s."""
    deadline = time.monotonic() + 30
    while (said := told(env))["warning"] != wanted and time.monotonic() < deadline:
        time.sleep(0.1)
    return said == {"warning": wanted, "stale": False, "problems": [wanted] if wanted else []}


def test_a_sync_that_fails_after_its_passes_is_told_with_the_reason_until_a_whole_round(
    tmp_path: Path, fake
) -> None:
    """The passes go through at every start, so that they end nothing; the time is that of
    the first failure."""
    path = tmp_path / "t.db"
    env = process_env(tmp_path, fake.base_url)
    full = f"sqlite3.OperationalError({FULL!r})"
    fails_in_the_pause(env, full)
    first = told(env)
    assert re.fullmatch(rf"the sync has failed since {STAMP}: {FULL}; it is not running",
                        first["warning"])
    assert (first["stale"], first["problems"]) == (False, [first["warning"]])

    fails_in_the_pause(env, full)
    assert told(env) == first

    fails_in_the_pause(env, "sqlite3.OperationalError('disk I/O error')")
    assert told(env)["warning"] == first["warning"].replace(
        FULL, f"{FULL}; the last time: disk I/O error")

    with syncing(env, path):
        assert said_once(env, None)


def test_an_error_nobody_foresaw_is_told_by_its_kind_alone(tmp_path: Path, fake) -> None:
    """Its text may quote what is in the database."""
    env = process_env(tmp_path, fake.base_url)
    fails_in_the_pause(env, "ValueError('Example title')")

    assert told(env)["warning"].endswith(": internal error: ValueError; it is not running")
    assert b"Example title" not in state_of(tmp_path / "t.db").read_bytes()


def test_a_database_another_program_keeps_locked_is_told_as_the_reason(
    tmp_path: Path, fake
) -> None:
    path = tmp_path / "t.db"
    env = process_env(tmp_path, fake.base_url)
    with syncing(env, path) as sync, closing(sqlite3.connect(path)) as other:
        other.isolation_level = None
        other.execute("BEGIN IMMEDIATE")
        assert sync.wait(timeout=30) == 1
        other.execute("ROLLBACK")

        said = told(env)

    assert said["warning"].endswith(": database is locked; it is not running")
    assert (said["stale"], said["problems"]) == (False, [said["warning"]])


def _smash_the_journal(path: Path) -> None:
    """Bytes of no meaning over one leaf of the table `writes`."""
    conn = db.open_writer(path)
    with db.transaction(conn):
        conn.executemany(
            "INSERT INTO writes(created_at, op, state, before_json) "
            "VALUES (?, 'update_page', 'done', ?)", [(NOW, '{"mark": "journal"}')] * 2000)
        conn.execute("DELETE FROM sync_meta WHERE key = ?", (write_journal.SCRUBBED_THROUGH,))
    db.close_writer(conn, path)
    raw = bytearray(path.read_bytes())
    size = int.from_bytes(raw[16:18], "big")
    leaves = [at for at in range(size, len(raw), size)  # 0x0d: a leaf of a table
              if raw[at] == 0x0D and b'{"mark": "journal"}' in raw[at:at + size]]
    middle = leaves[len(leaves) // 2]
    raw[middle:middle + size] = b"\xa5" * size
    path.write_bytes(raw)


def test_a_damaged_journal_of_writes_is_told_by_the_answers_that_do_not_read_it(
    tmp_path: Path, fake
) -> None:
    path = tmp_path / "t.db"
    env = process_env(tmp_path, fake.base_url, STILL)
    fake.source(DS_A)["properties"]["Name"] = {
        "id": "title", "name": "Name", "type": "title", "title": {}}
    with syncing(env, path) as sync:
        sync.terminate()
        assert sync.wait(timeout=30) == 0
    _smash_the_journal(path)
    assert ran(env).returncode == 1

    answer = _payload(_call(Path(env["TROVE_CONFIG"]), "query", {"collection": "loans"},
                            TROVE_DB=env["TROVE_DB"])[1])

    assert answer["count"] == 1
    assert answer["freshness"]["warning"].endswith(
        ": database disk image is malformed; it is not running")


def _failed(sync_db: SyncDb, *whys: str) -> sync_mark.Keeper:
    """The state of a sync that ended for each of `whys` in turn, and is there again."""
    db.set_meta(sync_db.conn, "process_started_at", NOW, NOW)
    for why in whys:
        keeper = sync_mark.Keeper(sync_db.path, NOW)
        keeper.failed(NOW, why)
        keeper.close()
    return sync_mark.Keeper(sync_db.path, NOW)


def test_a_sync_started_again_is_said_to_have_failed_until_a_round_went_through(
    sync_db: SyncDb
) -> None:
    keeper = _failed(sync_db, FULL)
    keeper.recorded(NOW)
    line = (f"the sync has failed since {NOW}: {FULL}; it was started again and has not gone "
            "through a round yet")
    assert _said(sync_db) == (line, [line])

    keeper.went_round()

    assert _said(sync_db) == (None, [])
    keeper.close()


@pytest.mark.parametrize(("pauses", "over"), [(1, False), (2, True)])
def test_a_round_a_stop_cut_short_does_not_end_the_failure(
    tmp_path: Path, fake, pauses: int, over: bool
) -> None:
    """The stop comes in the last of the pauses."""
    path = tmp_path / "t.db"
    clock = FakeClock(NOW_DT, stop_after=pauses)
    before = sync_mark.Keeper(path, NOW)
    before.failed(NOW, FULL)
    before.close()
    keeper = sync_mark.Keeper(path, NOW)
    with closing(db.open_writer(path)) as conn:
        runner = Runner(conn, client_for(fake), runner_settings(), clock=clock,
                        sleep=clock.sleep, keeper=keeper)
        runner.start()
        runner.run(clock.stop)
    keeper.close()

    found = sync_mark.seen(path)
    assert found is not None and (found[0].failure() is None) == over


@pytest.mark.parametrize("letter", ["ж", "\U0001f600", "\x01", "\udcff"],
                         ids=["cyrillic", "emoji", "control", "no character"])
def test_a_long_reason_is_cut_and_the_state_keeps_its_size(
    sync_db: SyncDb, letter: str
) -> None:
    _failed(sync_db, letter * 900, "disk I/O error " + letter * 900).close()

    file = state_of(sync_db.path)
    assert file.stat().st_size == 4096
    warning = _said(sync_db)[0]
    assert warning is not None and "; the last time: disk I/O error " in warning
    assert len(warning) < 800


def test_a_database_not_read_is_refused_with_what_the_sync_failed_of(sync_db: SyncDb) -> None:
    """A full disk may keep the database from its readers too: SQLite says then only that
    it cannot read."""
    catalog = _catalog(sync_db)
    catalog.answer()
    _failed(sync_db, FULL).close()
    broken = sqlite3.OperationalError("disk I/O error")
    catalog._conn = _FailingConnection(catalog._conn, broken)  # type: ignore[arg-type,assignment]

    with pytest.raises(DatabaseUnreadable) as caught:
        catalog.answer()

    assert str(caught.value) == (
        f"sync database {sync_db.path} cannot be read: disk I/O error; the sync has failed "
        f"since {NOW}: {FULL}")
