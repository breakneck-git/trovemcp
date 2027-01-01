"""What test modules share beside the daemon: the API version, a client of the fake
Notion, an empty fake, a port nobody listens on, a clock a test moves, a reader of
bodies already under way and a round of it, the warning of a write less one kind of it, what a file is known
by and the `sqlite3` programs there are."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from fake_notion import FakeNotion

from trove.notion import NotionClient
from trove.settings import Settings, Source, SyncSettings
from trove.sync import bodies

NOTION_VERSION = SyncSettings().notion_version
# A port of 127.0.0.1 that refuses every connection. Nobody listens there, and the system
# gives none below 1024 to a process that asks for a free one: a port found free and let go
# may be another test's by the time it is called. One held and not listened on will not do:
# macOS leaves the connection unanswered.
REFUSED_PORT = 1


def warned_beside_cuts(answer: dict[str, Any]) -> str:
    """The warning of the answer to a write, less what it says of a character Notion leaves
    out of a text, which it says of any write that sends one (`test_write_body_warning`)."""
    return re.sub(r"(^|; | )((body|cell) line \d+: U\+[^;]*: not kept, [^;]* out of a text"
                  r"|and \d+ more such changes)", "", answer.get("warning", ""))


def sqlite3_programs() -> list[str]:
    """Each `sqlite3` of this system, once: those in `PATH`, in its order, and that of the
    system itself."""
    named = [shutil.which("sqlite3", path=place)
             for place in (*os.get_exec_path(), "/usr/bin") if place]
    found: dict[Path, str] = {}
    for one in filter(None, named):
        found.setdefault(Path(one).resolve(), one)
    return list(found.values())


def aged(worker: bodies.Worker) -> bodies.Worker:
    """`worker` as in a process an interval old: its bucket of body requests full,
    where a new process starts it empty."""
    worker._carried = worker._cap()
    return worker


def body_reader(conn: sqlite3.Connection, fake: FakeNotion, settings: Settings) -> bodies.Worker:
    """The reader of bodies of a database whose bodies the test needs kept. It waits for the
    fake as long as a machine under load takes: at the limits of the product three slow
    answers in a row end its round with no body kept and no word of it."""
    client = NotionClient("synthetic-token-0000", version=NOTION_VERSION, base_url=fake.base_url,
                          sleep=lambda s: None, timeout_s=120, request_s=120)
    return aged(bodies.Worker(conn, client, settings,
                              lambda: datetime(2026, 10, 18, 8, 1, tzinfo=UTC)))


def bodies_read(worker: bodies.Worker, conn: sqlite3.Connection, *pages: str) -> None:
    """A start of the sync and one round of its queue, and each of `pages` has its body kept
    after it: a test of what is answered from a copy says so here where there is none."""
    worker.start()
    worker.drain(60, threading.Event())
    kept = {row[0] for row in conn.execute("SELECT page_id FROM bodies")}
    assert kept.issuperset(pages), f"the sync kept no body of {set(pages) - kept}"


def client_for(
    fake: FakeNotion, *, token: str = "t", sleep: Callable[[float], object] = lambda s: None,
    clock: Callable[[], float] = time.monotonic, token_env: str | None = None,
) -> NotionClient:
    """A client of the fake that does not wait."""
    return NotionClient(token, version=NOTION_VERSION, base_url=fake.base_url, sleep=sleep,
                        clock=clock, token_env=token_env)


def link_hash(shown: dict[str, Any]) -> str:
    """What a row of the journal is to know a file Notion hosts by: the hash of the path of
    its link. `shown`: an element of a files property, or what a block with a file shows."""
    return hashlib.sha256(urlsplit(shown["file"]["url"]).path.encode()).hexdigest()


@pytest.fixture(name="fake")
def empty_fake() -> Iterator[FakeNotion]:
    """A fake Notion with nothing in it, in place of the seeded `fake`."""
    with FakeNotion() as fake:
        yield fake


class FakeClock:
    """Wall time that `sleep` and `advance` move, plus `step` seconds on every reading.

    `stop` is set once `stop_after` sleeps have been taken, so a runner ends there.
    """

    def __init__(self, start: datetime, step: float = 0.0, stop_after: int | None = None) -> None:
        self.now = start
        self.step = step
        self.sleeps: list[float] = []
        self.stop = threading.Event()
        self.stop_after = stop_after

    def seconds(self) -> float:
        """The clock of a client on this time; reading it moves nothing."""
        return self.now.timestamp()

    def __call__(self) -> datetime:
        moment = self.now
        self.now += timedelta(seconds=self.step)
        return moment

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.advance(seconds)
        if self.stop_after is not None and len(self.sleeps) >= self.stop_after:
            self.stop.set()

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def source_of(settings: Settings, name: str) -> Source:
    """The [[sources]] entry of that name."""
    return next(source for source in settings.sources if source.name == name)
