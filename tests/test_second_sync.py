"""One `trove-sync` at a time on a database, and one line when it cannot be opened.

Every case starts the process itself. A second sync on the same file is refused
before it touches it, and the first does not notice. The lock goes with
its process, however that ends, and readers never meet it. A damaged database ends the
sync at every start.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest
from daemon import ask
from db_fixtures import write_toml
from test_people_kept import MAIL, PERSON, SIGNED, dump, older_rows
from test_server_stdio import _call, _payload
from test_sync_runner import (  # noqa: F401 - fixture
    CONFIG,
    DS_A,
    loan,
    process_env,
    runner_fake,
    trove_sync,
    wait_for_runs,
)

from trove import body_search, db, sync_mark
from trove.errors import DatabaseLockGone, SocketNotTaken
from trove.notion import NotionClient
from trove.settings import load_settings
from trove.sync import (
    accounts,
    db_lock,
    people,
    runner,
    write_journal,
    write_socket,
    writes,
)
from trove.sync.write_socket import WriteServer

# One pass at the start and then nothing: what changes afterwards, another changed.
STILL = CONFIG.replace("incremental_interval_s = 1", "incremental_interval_s = 3600")
NOW = "2026-10-17T07:00:00.000Z"

not_root = pytest.mark.skipif(os.geteuid() == 0, reason="root is held by no mode of a file")


def ran(env: dict[str, str], *, until: Callable[[], bool] = lambda: False,
        code: str | None = None) -> subprocess.CompletedProcess[str]:
    """`trove-sync`, or the Python `code` that runs it, until it ends by itself, or is
    asked to once `until` holds."""
    command = [trove_sync()] if code is None else [sys.executable, "-c", code]
    proc = subprocess.Popen(command, env=env, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 30
        while proc.poll() is None and time.monotonic() < deadline and not until():
            time.sleep(0.05)
        proc.terminate()
        _out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    return subprocess.CompletedProcess(proc.args, proc.returncode, None, err)


def not_read_whole(path: Path) -> set[str]:
    """The collections the sync knows of and has made no full pass of yet."""
    reader = db.open_reader(path)
    try:
        return {row[0] for row in reader.execute(
            "SELECT collection FROM sync_state EXCEPT "
            "SELECT collection FROM sync_runs WHERE kind = 'full'")}
    finally:
        reader.close()


@contextmanager
def syncing(env: dict[str, str], path: Path, stderr: Any = subprocess.DEVNULL
            ) -> Iterator[subprocess.Popen]:
    """A `trove-sync` at work on `path`, the first full pass of every collection made;
    killed at the end."""
    proc = subprocess.Popen([trove_sync()], env=env, stderr=stderr)
    try:
        assert wait_for_runs(path, {"full"}) >= {"full"}
        deadline = time.monotonic() + 30
        while left := not_read_whole(path):
            assert time.monotonic() < deadline, f"no full pass of {left}"
            time.sleep(0.05)
        yield proc
    finally:
        proc.kill()
        proc.wait()


def lock_of(path: Path) -> Path:
    return path.with_name(path.name + "-sync.lock")


def pid_in(path: Path) -> str:
    """The pid the lock beside `path` names, once it names one."""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if lock_of(path).is_file() and (text := lock_of(path).read_text().strip()):
            return text
        time.sleep(0.05)
    raise AssertionError("the lock names nobody")


def meta(path: Path) -> list[tuple[str, str, str]]:
    reader = db.open_reader(path)
    try:
        return [tuple(row) for row in reader.execute(
            "SELECT key, value, updated_at FROM sync_meta ORDER BY key")]
    finally:
        reader.close()


def settled(path: Path) -> list[tuple[str, str, str]]:
    """`meta` once it has stood still for half a second."""
    deadline = time.monotonic() + 30
    seen = meta(path)
    while time.monotonic() < deadline:
        time.sleep(0.5)
        before, seen = seen, meta(path)
        if seen == before:
            return seen
    raise AssertionError("sync_meta goes on changing")


def status(env: dict[str, str]) -> dict[str, Any]:
    """The answer of the server's `inspect_sync`, but for the ages in it."""
    answer = _payload(
        _call(Path(env["TROVE_CONFIG"]), "inspect_sync", TROVE_DB=env["TROVE_DB"])[1])
    return {"sync_meta": answer["sync_meta"],
            "stopped_at": answer["freshness"]["stopped_at"],
            "warning": answer["freshness"]["warning"]}


def refused(env: dict[str, str]) -> str:
    """What `trove-sync` says as it ends with 2: one line, whatever it is."""
    ended = ran(env)
    assert ended.returncode == 2, ended.stderr
    assert ended.stderr.startswith("trove-sync: "), ended.stderr
    assert ended.stderr.count("\n") == 1, ended.stderr
    return ended.stderr


@pytest.mark.parametrize("by", ["path", "link"])
def test_a_second_sync_is_refused_and_leaves_no_trace(
    tmp_path: Path, fake, by: str
) -> None:
    path = tmp_path / "t.db"
    env = process_env(tmp_path, fake.base_url, STILL)
    second = dict(env)
    if by == "link":
        (tmp_path / "other").mkdir()
        link = tmp_path / "other" / "link.db"
        link.symlink_to(path)
        second["TROVE_DB"] = str(link)
    with syncing(env, path) as first:
        before = settled(path), status(env)

        why = refused(second)

        assert f"another trove-sync (pid {first.pid}) is at work on {second['TROVE_DB']}" in why
        assert first.poll() is None
        assert (settled(path), status(env)) == before


def test_a_second_sync_is_refused_though_the_lock_names_nobody(tmp_path: Path, fake) -> None:
    path = tmp_path / "t.db"
    env = process_env(tmp_path, fake.base_url, STILL)
    with syncing(env, path):
        for text in (b"", b"\xff no number"):
            lock_of(path).write_bytes(text)
            assert f"another trove-sync is at work on {path}" in refused(env)


def test_a_killed_sync_leaves_the_database_free(tmp_path: Path, fake) -> None:
    path = tmp_path / "t.db"
    env = process_env(tmp_path, fake.base_url, STILL)
    with syncing(env, path) as first:
        first.send_signal(signal.SIGKILL)
        first.wait(timeout=30)
        assert pid_in(path) == str(first.pid)  # nobody tidied up

        following = ran(env, until=lambda: pid_in(path) != str(first.pid))

    assert following.returncode == 0, following.stderr


def test_a_sync_asked_to_stop_is_followed_at_once(tmp_path: Path, fake) -> None:
    path = tmp_path / "t.db"
    env = process_env(tmp_path, fake.base_url, STILL)
    with syncing(env, path) as first:
        first.terminate()
        assert first.wait(timeout=30) == 0
        assert lock_of(path).read_bytes() == b""  # it names nobody who is gone

        following = ran(env, until=lambda: bool(pid_in(path)))

    assert following.returncode == 0, following.stderr


def started(path: Path, *, after: str = "") -> str:
    """When the last sync on `path` began, once that is not `after`."""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        at = {key: value for key, value, _ in meta(path)}["process_started_at"]
        if at != after:
            return at
        time.sleep(0.05)
    raise AssertionError("no other sync has begun")


@pytest.mark.parametrize("second_is", ["at work", "stopped"])
def test_a_sync_whose_lock_file_was_deleted_ends_before_its_next_round(
    tmp_path: Path, fake, second_is: str
) -> None:
    """Nothing keeps another out by then: it goes on alone, and when it has stopped, the
    first, started again, is not said to be."""
    path, log = tmp_path / "t.db", tmp_path / "first.log"
    env = process_env(tmp_path, fake.base_url, CONFIG.replace("_s = 1\n", "_s = 3\n"))
    with log.open("w") as said, syncing(env, path, said) as first:
        mine = started(path)
        lock_of(path).unlink()
        with syncing(env, path) as second:
            its = started(path, after=mine)
            if second_is == "stopped":
                second.terminate()
                assert second.wait(timeout=30) == 0
            assert first.wait(timeout=30) == 2
            if second_is == "at work":
                assert pid_in(path) == str(second.pid) and second.poll() is None
                assert f"another trove-sync (pid {second.pid}) is at work" in refused(env)
    last = log.read_text().splitlines()[-1]
    assert last.startswith("trove-sync: ") and f"lock file {lock_of(path)} is gone" in last
    assert "Traceback" not in log.read_text()
    if second_is == "stopped":
        with syncing(env, path):
            started(path, after=its)
            assert status(env)["stopped_at"] is None


def test_a_sync_whose_lock_file_was_deleted_does_not_say_that_the_sync_was_stopped(
    tmp_path: Path, fake
) -> None:
    """Asked to stop in its pause, with another at work: it says nothing of the other, in
    the database or in the file of the state they share."""
    path = tmp_path / "t.db"
    env = process_env(tmp_path, fake.base_url, STILL)
    with syncing(env, path) as first:
        mine = started(path)
        lock_of(path).unlink()
        with syncing(env, path) as second:
            started(path, after=mine)
            first.terminate()

            assert first.wait(timeout=30) == 2
            assert second.poll() is None
            assert {key: value for key, value, _ in meta(path)}["process_stopped_at"] == ""
            said = status(env)
            assert (said["stopped_at"], said["warning"]) == (None, None)
            found = sync_mark.seen(path)
            assert found is not None and found[0].failure() is None


def test_a_sync_stopped_with_its_lock_file_deleted_is_not_said_to_have_ended_unasked(
    tmp_path: Path, fake
) -> None:
    """It says nothing of the stop where another may be at work, so none knows of it."""
    path = tmp_path / "t.db"
    env = process_env(tmp_path, fake.base_url, STILL)
    with syncing(env, path) as sync:
        lock_of(path).unlink()
        sync.terminate()
        assert sync.wait(timeout=30) == 2

    assert status(env)["warning"] == (
        "the sync is not running, and left no word that it was stopped: its log, or the service "
        "manager, may say why")


def test_a_lock_is_lost_only_with_its_file(tmp_path: Path) -> None:
    """Not with a link set to another database since, nor by a look that fails."""
    link = tmp_path / "link.db"
    link.symlink_to(tmp_path / "t.db")
    with db_lock.held(link) as still_held:
        link.unlink()
        link.symlink_to(tmp_path / "other.db")
        still_held()
        if os.geteuid():
            tmp_path.chmod(0)
            try:
                still_held()
            finally:
                tmp_path.chmod(0o700)
        lock_of(tmp_path / "t.db").rename(tmp_path / "aside")
        for _ in range(2):
            with pytest.raises(DatabaseLockGone):
                still_held()
            lock_of(tmp_path / "t.db").touch()  # another's


def test_the_lock_is_its_owners_alone_and_a_reader_does_not_meet_it(tmp_path: Path, fake) -> None:
    """A lock can be taken on a file merely readable: a group that reads this one
    could hold it against the sync."""
    path = tmp_path / "t.db"
    env = process_env(tmp_path, fake.base_url, STILL)
    with syncing(env, path):
        assert lock_of(path).stat().st_mode & 0o777 == 0o600
        assert status(env)["sync_meta"]


def test_a_database_with_no_lock_beside_it_is_taken(tmp_path: Path, fake) -> None:
    """As 0.3.2 and those before it left theirs."""
    path = tmp_path / "t.db"
    db.open_writer(path).close()
    assert not lock_of(path).exists()

    with syncing(process_env(tmp_path, fake.base_url, STILL), path) as first:
        assert first.poll() is None
        assert pid_in(path) == str(first.pid)


def _made(root: Path) -> Path:
    (root / "d").mkdir()
    path = root / "d" / "t.db"
    db.open_writer(path).close()
    return path


def no_directory(root: Path) -> tuple[Path, str]:
    return root / "missing" / "t.db", "No such file or directory"


def a_file_for_a_directory(root: Path) -> tuple[Path, str]:
    (root / "file").write_text("")
    return root / "file" / "t.db", "Not a directory"


def no_right_to_the_file(root: Path) -> tuple[Path, str]:
    path = _made(root)
    path.chmod(0)
    return path, "unable to open database file"


def no_right_to_write_the_file(root: Path) -> tuple[Path, str]:
    """Left as a kill leaves it, in WAL mode: SQLite opens it all the same."""
    path = _made(root)
    assert db._header_mode(path) == db._WAL
    path.chmod(0o440)
    return path, "attempt to write a readonly database"


def no_right_to_write_a_file_closed_well(root: Path) -> tuple[Path, str]:
    path = _made(root)
    db.close_writer(db.open_writer(path), path)
    path.chmod(0o440)
    return path, "attempt to write a readonly database"


def a_closed_directory(root: Path) -> tuple[Path, str]:
    path = _made(root)
    path.parent.chmod(0o500)
    return path, "Permission denied"


def a_closed_directory_with_the_lock_in_it(root: Path) -> tuple[Path, str]:
    path = _made(root)
    lock_of(path).touch(0o600)
    path.parent.chmod(0o500)
    return path, "database"  # in which words, is SQLite's affair


def a_lock_with_no_right_to_it(root: Path) -> tuple[Path, str]:
    """As one that root made leaves the account of the service."""
    path = _made(root)
    lock_of(path).touch(0)
    return path, "Permission denied"


def a_newer_schema(root: Path) -> tuple[Path, str]:
    path = _made(root)
    raw = sqlite3.connect(path)
    db.set_meta(raw, "db_schema", str(db.SCHEMA_VERSION + 1), NOW)
    raw.commit()
    raw.close()
    return path, (f"database schema {db.SCHEMA_VERSION + 1} is newer than this code "
                  f"({db.SCHEMA_VERSION})")


def a_damaged_version(root: Path, version: str = "spring") -> tuple[Path, str]:
    path = _made(root)
    raw = sqlite3.connect(path)
    db.set_meta(raw, "db_schema", version, NOW)
    raw.commit()
    raw.close()
    return path, "do not delete it, the journal of writes is nowhere else"


def a_version_older_than_the_tables(root: Path) -> tuple[Path, str]:
    return a_damaged_version(root, "1")


def a_database_of_another_program(root: Path) -> tuple[Path, str]:
    path = root / "contacts.db"
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE contacts (name TEXT)")
    raw.close()
    return path, "it is the database of another program"


@pytest.mark.parametrize("broken", [
    no_directory, a_file_for_a_directory, a_newer_schema, a_damaged_version,
    a_version_older_than_the_tables,
    a_database_of_another_program,
    *(pytest.param(case, marks=not_root) for case in (
        no_right_to_the_file, no_right_to_write_the_file,
        no_right_to_write_a_file_closed_well, a_closed_directory,
        a_closed_directory_with_the_lock_in_it, a_lock_with_no_right_to_it)),
])
def test_a_database_that_cannot_be_opened_is_one_line(tmp_path: Path, fake, broken) -> None:
    env = process_env(tmp_path, fake.base_url)
    path, why = broken(tmp_path)
    env["TROVE_DB"] = str(path)
    try:
        line = refused(env)
    finally:
        if path.parent.is_dir():
            path.parent.chmod(0o700)

    assert str(path) in line and why in line
    if why == "Permission denied":
        assert str(lock_of(path)) in line  # the file to put right
    assert fake.requests == []


def a_directory(root: Path) -> tuple[Path, str]:
    (root / "place").mkdir(mode=0o755)
    return root / "place", "it is a directory: name a file in it"


def a_link_to_a_directory(root: Path) -> tuple[Path, str]:
    a_directory(root)
    (root / "link.db").symlink_to(root / "place")
    return root / "link.db", "it is a directory: name a file in it"


def a_link_to_no_file(root: Path) -> tuple[Path, str]:
    (root / "link.db").symlink_to(root / "gone.db")
    return root / "link.db", f"it is a symbolic link, and there is no file at {root / 'gone.db'}"


def a_link_into_no_directory(root: Path) -> tuple[Path, str]:
    """As one that leads to a volume not mounted."""
    target = root / "volume" / "t.db"
    (root / "link.db").symlink_to(target)
    return root / "link.db", f"it is a symbolic link, and there is no file at {target}"


def a_file_of_two_names(root: Path) -> tuple[Path, str]:
    """SQLite keeps a -wal by the name of the file: a sync by each does not see the other."""
    path = _made(root)
    (root / "other.db").hardlink_to(path)
    return root / "other.db", _leave_it(root / "other.db")


def a_link_to_a_file_of_two_names(root: Path) -> tuple[Path, str]:
    """The name to leave is the file's, not the link's."""
    named, why = a_file_of_two_names(root)
    (root / "link.db").symlink_to(named)
    return root / "link.db", why


def _leave_it(name: Path) -> str:
    """By any other name than the config's the next start would make a new database."""
    return ("its file has another name too (a hard link), and a sync by each would not see the "
            f"other: leave it the name {name} alone, by README, \"One sync on a database\"")


@pytest.mark.parametrize("broken", [
    a_directory, a_link_to_a_directory, a_link_to_no_file, a_link_into_no_directory,
    a_file_of_two_names, a_link_to_a_file_of_two_names])
def test_a_path_that_is_no_place_for_a_database_is_said_for_what_it_is_and_nothing_is_made(
    tmp_path: Path, fake, broken
) -> None:
    root = Path(os.path.realpath(tmp_path))
    env = process_env(root, fake.base_url)
    path, why = broken(root)
    env["TROVE_DB"] = str(path)

    def found() -> dict[Path, tuple[int, bytes | None]]:
        return {file: (file.lstat().st_mode, file.read_bytes() if file.is_file() else None)
                for file in root.rglob("*")}

    before = found()

    line = refused(env)

    assert f"the database {path} cannot be opened: {why}" in line
    assert found() == before
    assert fake.requests == []


def _smash_a_page_of_pages(path: Path) -> None:
    """Bytes of no meaning over one leaf in the middle of the table `pages`."""
    raw = bytearray(path.read_bytes())
    size = int.from_bytes(raw[16:18], "big")
    leaves = [at for at in range(size, len(raw), size)  # 0x0d: a leaf of a table
              if raw[at] == 0x0D and b"2026-10-01T09:00:00.000Z" in raw[at:at + size]]
    assert len(leaves) > 5
    middle = leaves[len(leaves) // 2]
    raw[middle:middle + size] = b"\xa5" * size
    path.write_bytes(raw)


def _smash_the_header(path: Path) -> None:
    path.write_bytes(b"\xa5" * 100 + path.read_bytes()[100:])


@pytest.mark.parametrize(("smash", "why"), [
    (_smash_a_page_of_pages, "database disk image is malformed"),
    (_smash_the_header, "file is not a database")])
def test_a_damaged_database_ends_the_sync_with_1_at_every_start(
    tmp_path: Path, fake, smash, why: str
) -> None:
    """Though the first pass, which reads the edits alone, may not meet the damage."""
    for n in range(10, 300):
        fake.put_page(DS_A, loan(n))
    env = process_env(tmp_path, fake.base_url)
    path = tmp_path / "t.db"
    whole = {"full", "incremental_idle"}
    assert ran(env, until=lambda: wait_for_runs(path, whole, 1) >= whole).returncode == 0
    smash(path)

    for _start in range(2):
        ended = ran(env)
        assert ended.returncode == 1, ended.stderr
        assert "Traceback" in ended.stderr and ended.stderr.splitlines()[-1].endswith(why)


_NO_LOCKS = """
import errno, fcntl, os

def flock(fd, how):
    raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))

fcntl.flock = flock
from trove.sync import runner
runner.main()
"""


def test_a_file_system_with_no_locks_is_refused(tmp_path: Path, fake) -> None:
    env = process_env(tmp_path, fake.base_url)
    path = tmp_path / "t.db"

    ended = subprocess.run([sys.executable, "-c", _NO_LOCKS], env=env,
                           capture_output=True, text=True, timeout=30, check=False)

    assert ended.returncode == 2, ended.stderr
    assert ended.stderr.count("\n") == 1 and str(lock_of(path)) in ended.stderr
    assert "not supported" in ended.stderr
    assert not path.exists()


_NO_TRIGRAM = """
from trove import body_search
from trove.sync import runner
body_search._TOKENIZE = "no_such_tokenizer"
runner.main()
"""


def _by_a_newer_sqlite(path: Path, *, whole: bool) -> None:
    """The index in the database at `path` becomes one the SQLite of this process cannot
    open, `whole` or part built from the text of another version. No older SQLite is at
    hand: an option none knows stands for `contentless_delete`, which one before 3.43
    does not know, and it refuses the table in the same way, whatever is asked of it."""
    conn = db.open_writer(path)
    if not whole:
        conn.execute(f"ALTER TABLE {body_search.TABLE} RENAME TO {body_search.NEXT}")
        db.set_meta(conn, body_search.KEY,
                    json.dumps({"rev": "of another version", "process": NOW, "upto": 0}), NOW)
    conn.execute("PRAGMA writable_schema = ON")
    conn.execute("UPDATE sqlite_master SET sql = replace(sql, 'contentless_delete', 'unheard_of') "
                 "WHERE sql LIKE 'CREATE VIRTUAL TABLE%'")
    db.close_writer(conn, path)
    with closing(sqlite3.connect(path)) as raw, pytest.raises(
            sqlite3.OperationalError, match="unheard_of"):
        raw.execute(f"SELECT rowid FROM {body_search.TABLE if whole else body_search.NEXT}")


@pytest.mark.parametrize("index", ["none", "whole", "part built"])
def test_a_sqlite_that_cannot_index_bodies_is_refused_in_one_line(
    tmp_path: Path, fake, index: str
) -> None:
    """As one before 3.43 answers, once `[bodies]` asks for the index; also where the
    sync has run on a newer one, and the index is there."""
    env = process_env(tmp_path, fake.base_url, "[bodies]\nenabled = true\n" + STILL)
    path = tmp_path / "t.db"
    before = None
    if index != "none":
        assert ran(env, until=lambda: "full" in wait_for_runs(path, {"full"})).returncode == 0
        _by_a_newer_sqlite(path, whole=index == "whole")
        before = path.read_bytes()

    ended = ran(env, code=_NO_TRIGRAM)

    assert ended.returncode == 2, ended.stderr
    assert ended.stderr.startswith("trove-sync: [bodies] is on, and SQLite "), ended.stderr
    assert ended.stderr.count("\n") == 1, ended.stderr
    assert "3.43 or later" in ended.stderr
    # In the words of SQLite: which of the three it lacks.
    assert ended.stderr.endswith("): no such tokenizer: no_such_tokenizer\n"), ended.stderr
    assert (path.read_bytes() if path.exists() else None) == before


def test_a_sqlite_that_cannot_index_bodies_does_for_a_sync_that_keeps_none(
    tmp_path: Path, fake
) -> None:
    env = process_env(tmp_path, fake.base_url, STILL)

    ended = ran(env, code=_NO_TRIGRAM,
                until=lambda: "full" in wait_for_runs(tmp_path / "t.db", {"full"}))

    assert ended.returncode == 0, ended.stderr


_FULL = """
from trove import body_search
from trove.sync import runner

ensure = body_search.ensure

def full(conn, now):
    conn.execute("PRAGMA max_page_count = 1")  # as many as it has: no fewer
    ensure(conn, now)

body_search.ensure = full
runner.main()
"""


def test_no_space_for_the_index_of_bodies_is_a_failure_not_a_refusal(
    tmp_path: Path, fake
) -> None:
    env = process_env(tmp_path, fake.base_url, "[bodies]\nenabled = true\n" + STILL)

    ended = subprocess.run([sys.executable, "-c", _FULL], env=env,
                           capture_output=True, text=True, timeout=30, check=False)

    assert ended.returncode == 1, ended.stderr
    assert "Traceback" in ended.stderr
    assert ended.stderr.splitlines()[-1].endswith("database or disk is full")
    assert "3.43" not in ended.stderr


def _writing(root: Path, socket_path: Path) -> str:
    profiles = root / "profiles.toml"
    profiles.write_text('[profiles.editor]\nwrite = ["loans"]\n')
    return STILL + write_toml(socket_path, profiles)


def refused_after_its_log(env: dict[str, str]) -> str:
    """As `refused`, by a sync that had opened its database: what it logged on the way
    comes before the one line."""
    ended = ran(env)
    assert ended.returncode == 2, ended.stderr
    assert "Traceback" not in ended.stderr
    *_log, line = ended.stderr.splitlines()
    assert line.startswith("trove-sync: "), ended.stderr
    return line


def test_a_socket_another_sync_takes_writes_on_is_refused_in_one_line(
    tmp_path: Path, short_dir: Path, fake
) -> None:
    """Two databases, each with its sync, and one `[write] socket` for both."""
    taken = short_dir / "w.sock"
    roots = [tmp_path / name for name in ("first", "second")]
    for root in roots:
        root.mkdir()
    mine, other = (process_env(root, fake.base_url, _writing(root, taken)) for root in roots)
    with syncing(mine, roots[0] / "t.db") as first:
        until = time.monotonic() + 30
        while not taken.exists() and time.monotonic() < until:
            time.sleep(0.05)

        line = refused_after_its_log(other)

        assert str(taken) in line and "another process takes writes on it" in line
        assert first.poll() is None
        answer = ask(taken, {"op": "none"})
        assert answer["code"] == "invalid_value"


def _older(path: Path) -> dict[str, list[tuple]]:
    """A database an older `trove-sync` left at `path`, the mark of a start in it, and
    all it holds."""
    conn = db.open_writer(path)
    older_rows(conn, [])
    db.set_meta(conn, "process_started_at", NOW, NOW)
    db.close_writer(conn, path)
    return _all(path)


def _all(path: Path) -> dict[str, list[tuple]]:
    raw = sqlite3.connect(path)
    try:
        return dump(raw)
    finally:
        raw.close()


@pytest.mark.parametrize("by", ["an older sync", "a sync with a lock", "a file"])
def test_a_start_refused_the_socket_changes_nothing_in_the_database(
    tmp_path: Path, short_dir: Path, fake, by: str
) -> None:
    """A sync of 0.3.2 or older takes no lock: one at work on the database is met at
    the socket. It writes on after the refusal, so the rows are not marked as clean."""
    path, taken = tmp_path / "t.db", short_dir / "w.sock"
    before = _older(path)
    assert MAIL in repr(before)
    lock = None
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as live:
        if by == "a file":
            taken.write_text("kept")
        elif by == "an older sync":
            live.bind(str(taken))
            live.listen()
        else:
            lock = db_lock.take(taken)
        try:
            line = refused_after_its_log(
                process_env(tmp_path, fake.base_url, _writing(tmp_path, taken)))
        finally:
            if lock is not None:
                db_lock.give_back(lock)

    assert "cannot be taken" in line
    assert _all(path) == before


@pytest.mark.parametrize("at", [
    (runner, "_open"), (people, "scrub"), (runner.Runner, "start"),
    (write_socket, "_Server"), (writes.WriteService, "open"), (runner.Runner, "run"),
], ids=lambda at: at[1])
def test_the_place_of_the_socket_is_given_back_however_the_start_ends(
    tmp_path: Path, short_dir: Path, fake, monkeypatch: pytest.MonkeyPatch,
    at: tuple[Any, str]
) -> None:
    taken = short_dir / "w.sock"
    for key, value in process_env(tmp_path, fake.base_url, _writing(tmp_path, taken)).items():
        if key.startswith("TROVE_"):
            monkeypatch.setenv(key, value)
    settings = load_settings(tmp_path / "trove.toml")

    def broken(*_args: Any, **_kwargs: Any) -> None:
        # The place is held by then: a second sync is refused.
        with pytest.raises(db_lock.Taken):
            db_lock.take(taken)
        raise RuntimeError("stopped here")

    monkeypatch.setattr(*at, broken)
    client = NotionClient("invented", version=settings.sync.notion_version,
                          base_url=fake.base_url, rps=1000)
    with pytest.raises(RuntimeError, match="stopped here"):
        runner._sync(settings, client, threading.Event(), accounts.resolve(None, "t"),
                     None)

    db_lock.give_back(db_lock.take(taken))
    assert not taken.exists()


_SLOWLY = """
import time
from trove.sync import people, rewrite, runner, write_journal

rewrite.BATCH = 1

def slowly(strip):
    def slow(value):
        time.sleep(0.05)
        return strip(value)
    return slow

if {links}:
    write_journal.strip_record = slowly(write_journal.strip_record)
else:
    people._HELD = tuple((t, c, slowly(strip)) for t, c, strip in people._HELD)
runner.main()
"""


@pytest.mark.parametrize("links", [True, False], ids=["signed links", "people"])
def test_a_sync_asked_to_stop_as_it_cleans_old_rows_ends_between_two_batches(
    tmp_path: Path, short_dir: Path, fake, links: bool
) -> None:
    """The rows cleaned by then stay so, nothing says that all are, and the next start
    goes on to the last."""
    path, taken = tmp_path / "t.db", short_dir / "w.sock"
    conn = db.open_writer(path)
    db.set_meta(conn, "process_started_at", NOW, NOW)
    held = json.dumps({"icon": SIGNED} if links else {"created_by": PERSON})
    old = SIGNED["file"]["url"] if links else MAIL
    with db.transaction(conn):
        conn.executemany(
            "INSERT INTO writes(created_at, op, state, before_json) "
            "VALUES (?, 'update_page', 'done', ?)", [(NOW, held)] * 200)
        if not links:  # the pass over the links takes the people of its rows out too
            db.set_meta(conn, write_journal.SCRUBBED_THROUGH, "200", NOW)
    db.close_writer(conn, path)

    def left() -> int:
        raw = sqlite3.connect(path)
        try:
            return raw.execute("SELECT count(*) FROM writes WHERE instr(before_json, ?)",
                               (old,)).fetchone()[0]
        finally:
            raw.close()

    env = process_env(tmp_path, fake.base_url, _writing(tmp_path, taken))
    proc = subprocess.Popen([sys.executable, "-c", _SLOWLY.format(links=links)], env=env,
                            stderr=subprocess.PIPE, text=True)
    try:
        until = time.monotonic() + 30
        while left() == 200 and time.monotonic() < until:
            time.sleep(0.02)
        proc.send_signal(signal.SIGTERM)
        _out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    assert proc.returncode == 0 and "Traceback" not in err, err
    assert 0 < left() < 200
    marks = {key: value for key, value, _at in meta(path)}
    assert people.KEY not in marks and marks["process_started_at"] == NOW
    assert fake.requests == []
    db_lock.give_back(db_lock.take(taken))
    assert not taken.exists()

    with syncing(env, path):
        assert left() == 0
        assert people.KEY in {key for key, _value, _at in meta(path)}


@pytest.mark.parametrize("left", ["a file", "no directory"])
def test_a_socket_that_cannot_be_made_is_refused_in_one_line(
    tmp_path: Path, short_dir: Path, fake, left: str
) -> None:
    path = short_dir / "w.sock"
    if left == "a file":
        path.write_text("kept")
    else:
        path = short_dir / "missing" / "w.sock"

    line = refused_after_its_log(process_env(tmp_path, fake.base_url, _writing(tmp_path, path)))

    assert str(path) in line
    if left == "a file":
        assert path.read_text() == "kept"


@not_root
def test_a_live_socket_this_account_may_not_connect_to_is_left_in_its_place(
    short_dir: Path
) -> None:
    path = short_dir / "w.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as live:
        live.bind(str(path))
        live.listen()
        path.chmod(0)

        for _ in range(2):  # the lock taken for the first is given back
            with pytest.raises(SocketNotTaken, match="Permission denied"):
                WriteServer(path, object())

        assert path.is_socket()


@pytest.mark.parametrize("alive", [True, False], ids=["at work", "dead since"])
def test_a_sync_with_no_lock_that_came_after_the_place_was_taken_is_met_at_the_bind(
    short_dir: Path, alive: bool
) -> None:
    """The place is taken, then the database is cleaned, which may take a minute: a sync
    of 0.3.2 or older may make a socket there meanwhile. At work, it is named and left
    as it is; dead since, what it left is no one's."""
    path = short_dir / "w.sock"
    place = write_socket.Place(path)
    service = type("S", (), {"handle": None})()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as older:
        older.bind(str(path))
        if alive:
            older.listen()
            with pytest.raises(SocketNotTaken, match="another process takes writes on it"):
                WriteServer(path, service, place=place)
            assert path.is_socket() and not place.held
            return
    WriteServer(path, service, place=place).close()
    assert not path.exists() and not place.held


def test_a_socket_a_dead_sync_left_is_taken(short_dir: Path) -> None:
    path = short_dir / "w.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as dead:
        dead.bind(str(path))

    WriteServer(path, type("S", (), {"handle": None})()).close()

    assert not path.exists()


def test_a_socket_removed_by_hand_does_not_stop_the_close(short_dir: Path) -> None:
    """The database is closed after it, and the place is free for the next."""
    path = short_dir / "w.sock"
    service = type("S", (), {"handle": None})()
    server = WriteServer(path, service)
    path.unlink()

    server.close()

    WriteServer(path, service).close()


def _at_the_unlink(monkeypatch: pytest.MonkeyPatch, path: Path, other: Callable[[], None]
                   ) -> None:
    """`other` right before the socket at `path` is removed, the first time it is."""
    real, left = Path.unlink, [other]

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self == path and left:
            left.pop()()
        real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)


@pytest.mark.parametrize("moment", ["a start", "a stop"])
def test_one_sync_alone_takes_the_socket_another_takes_or_leaves_right_now(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    """Of two syncs started at once on a socket a dead one left, the second to remove it
    removed the live one of the first; so did one that stopped as another started."""
    path = short_dir / "w.sock"
    service = type("S", (), {"handle": None, "open": lambda self: None})
    refusals: list[str] = []

    def another() -> None:
        try:
            WriteServer(path, service())
        except SocketNotTaken as exc:
            refusals.append(str(exc))

    if moment == "a start":
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as dead:
            dead.bind(str(path))
        _at_the_unlink(monkeypatch, path, another)
        server = WriteServer(path, service())
        assert path.is_socket()
        server.close()
    else:
        server = WriteServer(path, service())
        _at_the_unlink(monkeypatch, path, another)
        server.close()

    (refusal,) = refusals
    assert refusal == (f"the write socket {path} cannot be taken: another process takes "
                       "writes on it; give each sync a socket of its own")
    assert not path.exists()
    WriteServer(path, service()).close()  # given back


def test_a_sync_that_closed_its_socket_leaves_the_one_the_next_made(short_dir: Path) -> None:
    path = short_dir / "w.sock"
    service = type("S", (), {"handle": None})()
    first = WriteServer(path, service)
    first.close()
    second = WriteServer(path, service)

    first.close()

    assert path.is_socket()
    with pytest.raises(SocketNotTaken):
        WriteServer(path, service)
    second.close()


@not_root
def test_a_lock_of_the_socket_with_no_right_to_it_is_named(short_dir: Path) -> None:
    path = short_dir / "w.sock"
    lock = lock_of(path)
    lock.touch(mode=0)

    with pytest.raises(SocketNotTaken, match="Permission denied") as refused_:
        WriteServer(path, object())

    assert str(refused_.value) == (
        f"the write socket {path} cannot be taken: its lock file "
        f"{lock.resolve()}: Permission denied")
