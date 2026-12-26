"""One `trove-sync` at a time on a database, and on a write socket.

The lock is an `flock` on a file of its own beside what it holds, `<database>-sync.lock`.
Not on the database itself: on macOS SQLite's own locks meet an `flock` there, and
every reader would be told that the database is locked. The system drops the lock with
the process that took it, a `kill -9` included, so what matters is who holds it and
never that the file is there. The file stays: a sync that removed it could leave two
holding locks on two files of one name. Where someone else removed it, the sync that held
it finds so before its next round and ends (`held`).

The file names its holder by pid, for the words of a refusal alone: nothing is decided
by it, and one that cannot be written or read stops nobody.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from trove.errors import DatabaseLockGone, DatabaseNotOpened, DatabaseTaken


class Taken(Exception):
    """Another process holds the lock: `pid`, where its file names it."""

    def __init__(self, pid: int | None) -> None:
        super().__init__(pid)
        self.pid = pid


def lock_path(held: Path) -> Path:
    """The lock file of `held`: the same one by whatever link it is reached."""
    return Path(os.path.realpath(held) + "-sync.lock")


def take(what: Path) -> int:
    """The lock of `what`, held until `give_back` of the number returned. `Taken` when
    another holds it, OSError when it cannot be had at all."""
    return _take(lock_path(what))


def _take(path: Path) -> int:
    # The owner's alone: a lock can be taken on a file merely readable, so
    # whoever reads it could keep the sync from starting.
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Taken(_holder(fd)) from None
        _name(fd, str(os.getpid()))
    except BaseException:
        os.close(fd)
        raise
    return fd


def give_back(lock: int) -> None:
    _name(lock, "")
    os.close(lock)


@contextmanager
def held(database: Path) -> Iterator[Callable[[], None]]:
    """Hold `database` against any other `trove-sync` until the block ends. What it gives
    is to be called now and then: DatabaseLockGone once the file locked is not the one in
    its place any more. The lock is not taken anew then: another sync may have come and
    gone, and what it wrote of itself is put right by a start alone.

    DatabaseTaken when one holds it; DatabaseNotOpened when the lock cannot be had
    at all (no directory, no right to the file, a file system with no locks).
    """
    path = lock_path(database)  # once: a link may be set to another file meanwhile
    try:
        lock = _take(path)
    except Taken as exc:
        raise DatabaseTaken(database, exc.pid) from None
    except OSError as exc:
        why = exc.strerror or type(exc).__name__
        raise DatabaseNotOpened(database, f"its lock file {path}: {why}") from exc

    def still_held() -> None:
        try:
            if os.path.samestat(os.stat(path), os.fstat(lock)):
                return
        except FileNotFoundError:
            pass
        except OSError:  # nothing is known of the file
            return
        raise DatabaseLockGone(database, path)

    try:
        yield still_held
    finally:
        give_back(lock)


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
