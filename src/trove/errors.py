"""Failures the agent is meant to read.

A traceback tells the agent nothing it can act on. Every failure here names
what was wrong and, where there is a choice, what the valid choices were.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from pathlib import Path


class TroveError(Exception):
    """Base for every failure the server reports to the caller."""


class UnknownCollection(TroveError):
    """`declared`: the relations trove.toml says lead into it, `(collection, field)`: the
    name is then most likely not the caller's, who asked about one of them."""

    def __init__(
        self, name: str, available: list[str], declared: Iterable[tuple[str, str]] = ()
    ) -> None:
        said = f"unknown collection {name!r}; available: {', '.join(sorted(available))}"
        if where := ", and ".join(f"of {holder}, for {field}" for holder, field in declared):
            said += (f"; trove.toml names it in [sources.relations] {where}: name there a "
                     "collection Trove syncs")
        super().__init__(said)
        self.name = name
        self.available = available


class CollectionUnavailable(TroveError):
    """A collection is configured but cannot be read right now."""

    def __init__(self, name: str, reason: str) -> None:
        super().__init__(f"collection {name!r} cannot be read: {reason}")
        self.name = name
        self.reason = reason


class NothingRegistered(TroveError):
    """The config names collections, and the sync has registered none of them yet.
    `search_failure`: that of its last search for databases, so it did run."""

    def __init__(self, names: list[str], search_failure: str | None = None) -> None:
        why = (
            f"{search_failure}; put that right and start trove-sync again"
            if search_failure else
            "it has not run on this database, or its first pass has not ended; start "
            "trove-sync, or wait for that pass"
        )
        super().__init__(
            "the sync has not registered any of the collections the config names yet "
            f"({', '.join(names)}): {why}, then ask again"
        )
        self.names = names


class UnknownType(TroveError):
    """A Notion property type the flattener has no rule for."""

    def __init__(self, type: str | None) -> None:
        super().__init__(f"unknown Notion property type: {type!r}")
        self.type = type


class BadCondition(TroveError):
    # What the refusal opens with; `{!r}` is the field.
    _LEAD = "condition on {!r}"

    def __init__(self, field: str, detail: str, *, lacks: str | None = None) -> None:
        """`lacks`: the collection whose schema, as the copy has it, holds no such field;
        None for a refusal of anything else."""
        super().__init__(f"{self._LEAD.format(field)}: {detail}")
        self.lacks = lacks


class BadSort(BadCondition):
    """A field asked to be sorted by that cannot be."""

    _LEAD = "sort by {!r}"


class BadGroupBy(BadCondition):
    """A field asked to group by that cannot be."""

    _LEAD = "group_by {!r}"


class BadValueField(BadCondition):
    """A value_field that cannot be."""

    _LEAD = "value_field {!r}"


class BadShown(BadCondition):
    """A name in `fields`, those asked back, that cannot be."""

    _LEAD = "fields: {!r}"


class ConfigNotFound(TroveError):
    def __init__(self, looked_in: list[str]) -> None:
        super().__init__(
            "no trove config found; set TROVE_CONFIG or put trove.toml in: "
            + ", ".join(looked_in)
        )
        self.looked_in = looked_in


class ConfigInvalid(TroveError):
    """The config was found but cannot be read as trove.toml."""

    def __init__(self, path: str, reason: str) -> None:
        super().__init__(f"config {path} is not usable: {reason}")
        self.path = path
        self.reason = reason


class DatabaseNotFound(TroveError):
    def __init__(self, path: Path | str) -> None:
        super().__init__(
            f"sync database {path} does not exist; run trove-sync first, it creates it"
        )
        self.path = str(path)


class DatabaseNotHeld(DatabaseNotFound):
    """The file is there, but the sync does not hold it open and the reader may
    not create its -wal / -shm."""

    def __init__(self, path: Path | str, code: str | None) -> None:
        TroveError.__init__(
            self,
            f"sync database {path} is there, but the sync does not hold it open "
            f"({code}); start the sync, then ask again",
        )
        self.path = str(path)
        self.code = code


class DatabaseNotReadable(TroveError):
    """The system does not let this account at the file."""

    def __init__(self, path: Path | str) -> None:
        super().__init__(
            f"sync database {path} cannot be opened: this account has no right to read it, "
            "or to search a directory above it; put the rights right, then ask again"
        )
        self.path = str(path)


# What to do about a damaged database, in the words of the sync and of the server alike.
KEEP_DAMAGED = ("do not delete it, the journal of writes is nowhere else; what to do is in "
                'Trove\'s README, "A damaged database"')


# Of a key of `sync_meta`, `db_schema` say, in the words of the sync and of the server alike.
NO_VERSION = "in its table `sync_meta` is no version of a Trove database"


def _words_of_sqlite(exc: BaseException) -> str | None:
    """What SQLite itself says of a failure; None for any other error, whose text may quote
    what is in the database. So does one of Python's own `sqlite3` module, of the same types:
    it has no code of SQLite."""
    if isinstance(exc, sqlite3.Error) and getattr(exc, "sqlite_errorcode", None) is not None:
        return str(exc)
    return None


def without_values(exc: Exception) -> str:
    """What to say of a failure that none of our own errors names: the words of SQLite, and
    of any other its kind alone."""
    return _words_of_sqlite(exc) or f"internal error: {type(exc).__name__}"


def kind_without_values(exc: BaseException) -> str:
    """As `without_values`, where the kind is told of an error of SQLite too."""
    said = _words_of_sqlite(exc)
    return f"{type(exc).__name__}: {said}" if said else type(exc).__name__


class DatabaseUnfit(TroveError):
    """The writer was given a file it does not go on with, though SQLite opens it."""


class DatabaseNotOpened(TroveError):
    """The sync cannot begin on its database. `pathless`: the words for the answers, whose
    readers may not know the machine."""

    def __init__(self, path: Path | str, why: str) -> None:
        super().__init__(f"the database {path} cannot be opened: {why}")
        self.path = str(path)
        self.pathless = f"the database cannot be opened: {why}"


class DatabaseTaken(TroveError):
    """Another `trove-sync` is at work on the database."""

    def __init__(self, path: Path | str, pid: int | None) -> None:
        who = "another trove-sync" if pid is None else f"another trove-sync (pid {pid})"
        super().__init__(f"{who} is at work on {path}; stop it first")
        self.path = str(path)
        self.pid = pid


class DatabaseLockGone(TroveError):
    """The file of the sync's lock is there no more, or is another's: it holds nobody off."""

    def __init__(self, path: Path | str, lock: Path) -> None:
        super().__init__(f"its lock file {lock} is gone, and another trove-sync may be at work "
                         f"on {path}: start this one again, and it takes the lock or says so")
        self.path = str(path)


class SocketNotTaken(TroveError):
    """The sync cannot take writes on its socket: `why`, of its file `lock` where one is
    given. `pathless`: as of `DatabaseNotOpened`."""

    def __init__(self, path: Path | str, why: str, *, lock: Path | None = None) -> None:
        of_lock = "" if lock is None else f"its lock file {lock}: "
        super().__init__(f"the write socket {path} cannot be taken: {of_lock}{why}")
        self.path = str(path)
        self.pathless = ("the write socket cannot be taken: "
                         f"{'' if lock is None else 'its lock file: '}{why}")


class DatabaseSchema(TroveError):
    """The file's `db_schema` is not one this server reads."""

    def __init__(self, path: Path | str, found: int, lowest: int, highest: int) -> None:
        remedy = (
            "start trove-sync of this version, it migrates the file, then ask again"
            if found < lowest
            else "the sync is newer than this server: update the server"
        )
        super().__init__(
            f"sync database {path} has schema {found}, this server reads schemas "
            f"{lowest} to {highest}; {remedy}"
        )
        self.path = str(path)
        self.found = found
        self.lowest = lowest
        self.highest = highest


class DatabaseBusy(TroveError):
    """SQLite found the file busy or locked past the wait: a moment, not a fault."""

    def __init__(self, path: Path | str, code: str) -> None:
        super().__init__(f"sync database {path} is busy ({code}); ask again in a moment")
        self.path = str(path)
        self.code = code


class DatabaseUnreadable(TroveError):
    """SQLite refused a read for a reason other than the sync not holding the file.
    `sync`: that the sync failed, and why, where it left word: the cause may be there.
    `damaged`: what SQLite read is no page of a database, or no database at all."""

    def __init__(self, path: Path | str, detail: str, sync: str | None = None, *,
                 damaged: bool = False) -> None:
        super().__init__(f"sync database {path} cannot be read: {detail}"
                         + (f"; it is damaged: {KEEP_DAMAGED}" if damaged else "")
                         + (f"; {sync}" if sync else ""))
        self.path = str(path)
        self.detail = detail
