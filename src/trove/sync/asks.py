"""The questions that wait for a collection to be checked.

A question over a field the copy does not know asks for the schema of its collection to be
read first (the operation `check` of the write socket). With `[sync] quiet_interval_s` the
passes come rarely, and one over data older than `incremental_interval_s` asks for the edits
of its collections. The thread of its connection only asks and waits here
(`Asks.check`): the one thread that reads Notion for the sync and writes what it read is
the runner's, which takes the collections asked for one at a time (`first`, `settle`) and
is woken in its pauses by them (`wait`).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable

from trove.write_protocol import CHECK_WAIT_S

# What is asked for: a collection, and whether its schema is to be read too. A question for
# the schema does not share the check of one that is not: that may be under way already.
_Ask = tuple[str, bool]


class _Asked:
    """A collection asked for: since when, and whether it was checked, None till it is
    known."""

    def __init__(self, since: float) -> None:
        self.since = since
        self.checked: bool | None = None


class Asks:
    """The collections asked for and not checked yet, in the order they were first asked
    for. Questions that come meanwhile share one check of each."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._changed = threading.Condition()
        self._asked: dict[_Ask, _Asked] = {}
        self._closed = False

    # -- the thread of a question ---------------------------------------------

    def check(self, names: Iterable[str], *, schema: bool = False) -> list[str]:
        """Those of `names` that were checked, with `schema` their schemas read, once each
        is known to be or not, or `CHECK_WAIT_S` later. A question that comes while a
        collection has waited longer than that does not wait: the runner is in a full pass,
        or Notion is silent. What it asks for is checked all the same, once the runner is
        free, for the next one."""
        now = self._clock()
        with self._changed:
            if self._closed:
                return []
            behind = any(now - asked.since > CHECK_WAIT_S for asked in self._asked.values())
            mine = {name: self._asked.setdefault((name, schema), _Asked(now))
                    for name in names}
            self._changed.notify_all()
            if not behind:
                self._changed.wait_for(
                    lambda: self._closed or all(a.checked is not None for a in mine.values()),
                    CHECK_WAIT_S)
            return [name for name, asked in mine.items() if asked.checked]

    def close(self) -> None:
        """The sync stops: nobody waits any more, neither a question nor the runner."""
        with self._changed:
            self._closed = True
            self._changed.notify_all()

    # -- the runner's thread --------------------------------------------------

    @property
    def waiting(self) -> bool:
        """Whether a collection is asked for."""
        with self._changed:
            return bool(self._asked)

    def first(self) -> _Ask | None:
        """The collection asked for first, and whether its schema is; None where there is
        none."""
        with self._changed:
            return next(iter(self._asked), None)

    def settle(self, ask: _Ask, checked: bool) -> None:
        """Tell those who wait for what `first` gave whether it was checked."""
        with self._changed:
            self._asked.pop(ask).checked = checked
            self._changed.notify_all()

    def wait(self, seconds: float) -> None:
        """Wait until a collection is asked for or the sync stops, `seconds` at most."""
        with self._changed:
            self._changed.wait_for(lambda: self._closed or self._asked, seconds)
