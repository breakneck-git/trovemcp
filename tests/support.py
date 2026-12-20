"""What test modules share beside the daemon: the API version, a client of the fake
Notion, an empty fake and a clock a test moves."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta

import pytest
from fake_notion import FakeNotion

from trove.notion import NotionClient
from trove.settings import SyncSettings

NOTION_VERSION = SyncSettings().notion_version


def client_for(
    fake: FakeNotion, *, token: str = "t", sleep: Callable[[float], object] = lambda s: None
) -> NotionClient:
    """A client of the fake that does not wait."""
    return NotionClient(token, version=NOTION_VERSION, base_url=fake.base_url, sleep=sleep)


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
