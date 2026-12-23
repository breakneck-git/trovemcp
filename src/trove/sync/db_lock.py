"""One `trove-sync` at a time on a database.

The lock is an `flock` on a file of its own beside the database, `<database>-sync.lock`.
Not on the database itself: on macOS SQLite's own locks meet an `flock` there, and
every reader would be told that the database is locked. The system drops the lock with
the process that took it, a `kill -9` included, so what matters is who holds it and
never that the file is there. The file stays: a sync that removed it could leave two
holding locks on two files of one name.

The file names its holder by pid, for the words of a refusal alone: nothing is decided
by it, and one that cannot be written or read stops nobody.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from trove.errors import DatabaseNotOpened, DatabaseTaken


def lock_path(database: Path) -> Path:
    """The lock file of `database`: the same one by whatever link it is reached."""
    return Path(os.path.realpath(database) + "-sync.lock")


@contextmanager
def held(database: Path) -> Iterator[None]:
    """Hold `database` against any other `trove-sync` until the block ends.

    DatabaseTaken when one holds it; DatabaseNotOpened when the lock cannot be had
    at all (no directory, no right to the file, a file system with no locks).
    """
    path = lock_path(database)
    try:
        # The owner's alone: a lock can be taken on a file merely readable, so
        # whoever reads it could keep the sync from starting.
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        raise _no_lock(database, path, exc) from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DatabaseTaken(database, _holder(fd)) from None
        except OSError as exc:
            raise _no_lock(database, path, exc) from exc
        _name(fd, str(os.getpid()))
        try:
            yield
        finally:
            _name(fd, "")
    finally:
        os.close(fd)


def _no_lock(database: Path, path: Path, exc: OSError) -> DatabaseNotOpened:
    why = exc.strerror or type(exc).__name__
    return DatabaseNotOpened(database, why, f"its lock file {path}: {why}")


def _name(fd: int, holder: str) -> None:
    with suppress(OSError):  # a full disk, say: the lock holds all the same
        os.ftruncate(fd, 0)
        os.pwrite(fd, holder.encode(), 0)


def _holder(fd: int) -> int | None:
    try:
        text = os.pread(fd, 32, 0)
    except OSError:
        return None
    return int(text) if text.isdigit() else None
