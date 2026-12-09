"""A writer's connection that is interrupted where a signal can land."""

from __future__ import annotations

import sqlite3
from typing import cast


class Interrupting:
    """The writer's connection, interrupted right after the `nth` run of `sql`
    returns: the moment a signal lands between two lines of Python. With
    `nth=0` it waits for `arm()`."""

    def __init__(self, conn: sqlite3.Connection, sql: str, nth: int = 1) -> None:
        self._conn, self._sql, self._left = conn, sql, nth

    def execute(self, sql: str, *args):
        cursor = self._conn.execute(sql, *args)
        if sql == self._sql and self._left > 0:
            self._left -= 1
            if self._left == 0:
                raise KeyboardInterrupt
        return cursor

    @property
    def connection(self) -> sqlite3.Connection:
        """This, to hand where a connection goes: it runs what the connection
        runs, and passes every other name through to it."""
        return cast(sqlite3.Connection, self)

    def arm(self) -> None:
        """Interrupt right after the next run of `sql`."""
        self._left = 1

    def __getattr__(self, name: str):
        return getattr(self._conn, name)
