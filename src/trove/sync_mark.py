"""Whether `trove-sync` runs, and why it last failed: a file beside the database.

The database cannot say it: a sync that a full disk or a damaged file ends has nowhere in
it to write, and one that is killed writes nothing. So the sync holds `<database>-sync.state`
under an `flock` while it lives, which the system drops with the process, a `kill -9`
included, and writes there why it ended.

The file has one size from the first, and is written over in place: a disk that is full
takes that. It is no lock of anything. Who may work on the database is `sync/db_lock.py`'s
to say; what is wrong here costs a word in an answer, and stops nobody. It is read by whoever
reads the database, so it has its mode and its group.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
import time
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

SIZE = 4096
# The most characters of a reason that are kept: two of them fit in `SIZE`, whatever they are.
WHY_MAX = 300
# How long the sync waits for the readers that look at that moment: each lets go at once.
HOLD_WAIT_S = 1.0


@dataclass(frozen=True)
class Mark:
    """What the file says. `process`: when the last process began that came to write that in
    the database (`process_started_at`), or failed before. `recorded`: whether the last one
    came to write it. `had_database`: whether any
    process did, this one or one before it. `failed_at`, `why`: of the
    first failure since a process last went through a whole round, and `last_why` of the last
    one: started again and again, it may fail of what the first one led to."""

    process: str
    recorded: bool = False
    had_database: bool = False
    failed_at: str | None = None
    why: str | None = None
    last_why: str | None = None

    def failure(self) -> str | None:
        """The failure in words; None where there is none."""
        if self.why is None:
            return None
        last = f"; the last time: {self.last_why}" if self.last_why != self.why else ""
        return f"the sync has failed since {self.failed_at}: {self.why}{last}"


def mark_path(database: Path) -> Path:
    """The file of `database`: the same one by whatever link it is reached."""
    return Path(os.path.realpath(database) + "-sync.state")


def _parsed(text: bytes) -> Mark | None:
    try:
        said: Any = json.loads(text)
        mark = Mark(**said)
    except (ValueError, TypeError, RecursionError):
        return None
    whole = (isinstance(mark.process, str) and isinstance(mark.recorded, bool)
             and isinstance(mark.had_database, bool)
             and all(text is None or isinstance(text, str)
                     for text in (mark.failed_at, mark.why, mark.last_why)))
    return mark if whole else None


def seen(database: Path) -> tuple[Mark, bool] | None:
    """What the file says, and whether a sync holds it now; None where there is none to
    read: no sync of a version that writes it has run here, or the file is not whole."""
    try:
        fd = os.open(mark_path(database), os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            running = False
        except BlockingIOError:
            running = True
        mark = _parsed(os.pread(fd, SIZE, 0))
    except OSError:
        return None
    finally:
        os.close(fd)
    return None if mark is None else (mark, running)


def told(found: tuple[Mark, bool] | None, meta: dict[str, str]) -> str | None:
    """That the sync failed, or is gone with no stop on record, by what was `seen` and
    then read of `sync_meta`: a stop is written there before the file is let go. One asked to
    stop before it went through a round leaves the failure before it, told with the stop.
    None where it works, or was asked to stop with no failure, or nothing is known: a process
    of an older version, which keeps no such file, and one a reader kept from it, began after
    the one the file is of."""
    if found is None or found[0].process < meta.get("process_started_at", ""):
        return None
    mark, running = found
    # A process that did not record its start left the stop of the one before it there.
    stopped_at = meta.get("process_stopped_at") if mark.recorded else None
    if failure := mark.failure():
        if (mark.failed_at or "") >= mark.process:
            stopped_at = None  # it failed as it stopped, and no other was started since
        return (f"{failure}; " + (
            "it was started again and has not gone through a round yet" if running
            else f"it was started again, and was stopped at {stopped_at}" if stopped_at
            else "it is not running"))
    if running or not mark.recorded or stopped_at:
        return None
    # Not that it was not asked to: one that lost its lock file ends without a word of a stop.
    return ("the sync is not running, and left no word that it was stopped: its log, or the "
            "service manager, may say why")


class Keeper:
    """The file as the one sync of the database keeps it, `sync/db_lock.py` held. Nothing
    here raises for the file: a sync works without it, and one that could not hold it writes
    nothing there, for a file nobody holds says that its process is gone."""

    def __init__(self, database: Path, now: str) -> None:
        self._fd = self._held(mark_path(database))
        self._began = now
        # Of the process before until this one records its start: whether another came between
        # the two, and what is said here is over, the database alone knows.
        self._mark = replace(self._left() or Mark(now), recorded=False)
        self._write()
        self.shown_as(database)

    @staticmethod
    def _held(path: Path) -> int | None:
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError:
            return None
        there = os.fstat(fd)
        if not stat.S_ISREG(there.st_mode) or there.st_nlink != 1:
            os.close(fd)  # written over, a file of another name would be lost
            return None
        until = time.monotonic() + HOLD_WAIT_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except OSError as exc:
                if not isinstance(exc, BlockingIOError) or time.monotonic() > until:
                    os.close(fd)
                    return None
            time.sleep(0.01)

    def _left(self) -> Mark | None:
        """What the process before left; None where there was none, or it is not known."""
        if self._fd is None:
            return None
        try:
            return _parsed(os.pread(self._fd, SIZE, 0))
        except OSError:
            return None

    def shown_as(self, database: Path) -> None:
        """Give the file the group and the mode of the database, where there is one."""
        if self._fd is None:
            return
        with suppress(OSError):
            of = os.stat(database)
            if os.fstat(self._fd).st_gid != of.st_gid:
                os.fchown(self._fd, -1, of.st_gid)
            os.fchmod(self._fd, stat.S_IMODE(of.st_mode) & 0o640 | 0o600)

    @property
    def had_database(self) -> bool:
        """Whether the sync has worked on a database here before: one in which no process
        began is not that one."""
        return self._mark.had_database

    def recorded(self, process: str, before: str | None = None) -> None:
        """The database says now that the process began at `process`, and said `before` of the
        last one. Where that is later than the one that failed, it is not known to have failed."""
        if before is not None and self._mark.process < before:
            self._mark = replace(self._mark, failed_at=None, why=None, last_why=None)
        self._mark = replace(self._mark, process=process, recorded=True, had_database=True)
        self._write()

    def failed(self, now: str, why: str) -> None:
        """The process ends at `now` without being asked to, and `why`."""
        if not self._mark.recorded:
            self._mark = replace(self._mark, process=self._began)
        why = " ".join(why.split())[:WHY_MAX]
        if self._mark.why is None:
            self._mark = replace(self._mark, failed_at=now, why=why)
        self._mark = replace(self._mark, last_why=why)
        self._write()

    def went_round(self) -> None:
        """A whole round has gone through: what failed before is over."""
        if self._mark.why is not None:
            self._mark = replace(self._mark, failed_at=None, why=None, last_why=None)
            self._write()

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def _write(self) -> None:
        if self._fd is None:
            return
        text = json.dumps(asdict(self._mark), ensure_ascii=False).encode(errors="replace")
        with suppress(OSError):
            os.pwrite(self._fd, text.ljust(SIZE), 0)
