"""A reader's account reads the live sync database and cannot write to it.

The write ban on the MCP is file permissions, not an instruction. This is run by
hand on the sync host, as a reader, against the daemon's database. The sync's
account and the readers' group are the deployment's, so they are given too:

    TROVE_LIVE_DB=/path/to/trove.db TROVE_SYNC_USER=<sync account> \
    TROVE_READER_GROUP=<readers' group> \
    uv run pytest -m host tests/test_readonly_account.py

Without any of the three the tests are skipped.

The ordinary run skips it (`conftest.py`), so a full run and CI never touch the live
file. Nothing here may change that file whatever the outcome: a write is only ever
tried inside a transaction that is rolled back, and a test that finds it succeeded
fails. It prints no value of `sync_meta`, only its keys.
"""

from __future__ import annotations

import grp
import os
import pwd
import sqlite3
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

from trove import db

pytestmark = pytest.mark.host



@pytest.fixture(scope="module")
def accounts() -> tuple[str, str]:
    """(the sync's account, the readers' group), as the deployment named them."""
    sync_user = os.environ.get("TROVE_SYNC_USER")
    readers = os.environ.get("TROVE_READER_GROUP")
    if not sync_user or not readers:
        pytest.skip("TROVE_SYNC_USER and TROVE_READER_GROUP are not both set")
    return sync_user, readers


@pytest.fixture(scope="module")
def live_db() -> Path:
    where = os.environ.get("TROVE_LIVE_DB")
    if not where:
        pytest.skip("TROVE_LIVE_DB is not set: no live sync database to check")
    path = Path(where)
    if not path.is_file():
        pytest.skip(f"TROVE_LIVE_DB {path} is not a file")
    return path


@pytest.fixture
def writer_attempt(live_db: Path) -> Iterator[sqlite3.Connection]:
    """A connection asking for write access to the live file; nothing it does
    outlives the test: an open transaction is rolled back before it closes."""
    conn = sqlite3.connect(f"{live_db.resolve().as_uri()}?mode=rw", uri=True, isolation_level=None)
    try:
        yield conn
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()


def test_the_account_is_a_reader_not_the_sync(
    accounts: tuple[str, str],
) -> None:
    sync_user, readers_group = accounts
    assert pwd.getpwuid(os.getuid()).pw_name != sync_user, "run as a reader, not as the sync"
    readers = grp.getgrnam(readers_group).gr_gid
    assert readers in os.getgroups(), f"the account is not in the {readers_group} group"


def test_file_is_0640_and_directory_0750_owned_by_the_sync(
    live_db: Path, accounts: tuple[str, str]
) -> None:
    sync_user, readers_group = accounts
    file_stat = live_db.stat()
    folder_stat = live_db.parent.stat()

    assert stat.S_IMODE(file_stat.st_mode) == 0o640
    assert stat.S_IMODE(folder_stat.st_mode) == 0o750
    for owned in (file_stat, folder_stat):
        assert pwd.getpwuid(owned.st_uid).pw_name == sync_user
        assert grp.getgrgid(owned.st_gid).gr_name == readers_group


def test_the_os_gives_this_account_no_write_to_the_file_or_the_directory(live_db: Path) -> None:
    assert os.access(live_db, os.R_OK)
    assert not os.access(live_db, os.W_OK)
    assert not os.access(live_db.parent, os.W_OK)
    with pytest.raises(PermissionError):
        # Opening for update writes nothing: it is refused, or closed unused.
        live_db.open("r+b").close()


def test_read_only_open_reads_sync_meta(live_db: Path) -> None:
    conn = db.open_reader(live_db)
    try:
        keys = {row["key"] for row in conn.execute("SELECT key FROM sync_meta")}
    finally:
        conn.close()

    assert keys, "sync_meta is empty"
    # What a version before wrote and this one does not stays in a live database.
    assert keys <= db.META_KEYS | {
        "role", "writeback.last_page", "export.last_at", "export.last_error"}
    assert {"db_schema", "host"} <= keys


def test_a_write_is_refused(writer_attempt: sqlite3.Connection) -> None:
    """SQLite lets BEGIN IMMEDIATE through on a read-only file (checked on 0444 copies
    in both journal modes); the refusal comes with the first statement that writes."""
    writer_attempt.execute("BEGIN IMMEDIATE")
    try:
        writer_attempt.execute(
            "INSERT INTO sync_meta(key, value, updated_at) VALUES ('trove_probe', 'x', 'x')"
        )
    except sqlite3.OperationalError as exc:
        assert "readonly" in str(exc).lower() or "permission" in str(exc).lower()
    else:
        writer_attempt.execute("ROLLBACK")
        pytest.fail("INSERT succeeded on the live database: the account can write")
