"""A collection whose schema changed after its last whole read is behind it.

Its values were read under the schema before: a property added holds nothing
yet, one renamed or retyped holds the old value. Until a full pass reads them
again the collection is served stale, and the sync reads it in full at the next
tick, whether it noticed the change itself or another process wrote it
(update_schema through the write daemon), restarted between the two or not.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fake_notion import FakeNotion
from test_sync_runner import FakeClock
from test_write_admin import PROFILES_4, schema_call
from test_write_daemon import (  # noqa: F401 - fixtures
    TOKEN,
    Daemon,
    fake,
    short_dir,
)

from trove import db
from trove.catalog import Catalog
from trove.config import Scenarios
from trove.notion import STOPPED, NotionClient, Stopped
from trove.server import Tools
from trove.sync import passes, write
from trove.sync.runner import Runner

ADDED = [{"op": "add_property", "name": "Size", "type": "number", "config": {}}]


@pytest.fixture
def daemon(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:  # noqa: F811
    d = Daemon(short_dir, fake)
    d.profiles_path.write_text(PROFILES_4)
    yield d
    d.close()


def freshness(d: Daemon) -> dict[str, Any]:
    # update_schema stamps the change with the wall clock: read as of now.
    tools = Tools(Catalog(d.settings, now=lambda: datetime.now(UTC)), Scenarios())
    return tools.query("example_db")["freshness"]


def lagging(fresh: dict[str, Any]) -> bool:
    return "values are read again by the next full pass" in (fresh["warning"] or "")


def runner(d: Daemon, clock: FakeClock) -> Runner:
    return Runner(d.conn, d.client, d.settings, clock=clock, sleep=clock.sleep)


def settled(d: Daemon) -> tuple[Runner, FakeClock]:
    """A sync that has run a while before now: past its first full tick, its
    next one incremental."""
    clock = FakeClock(start=datetime.now(UTC) - timedelta(minutes=5))
    sync = runner(d, clock)
    sync.start()
    assert sync.tick() == "incremental"  # after downtime: the marks first
    clock.advance(60)
    assert sync.tick() == "full"
    clock.advance(60)
    assert sync.tick() == "incremental"
    return sync, clock


def now_on(clock: FakeClock) -> None:
    """The sync's clock past the wall clock's change of the schema."""
    clock.now = datetime.now(UTC) + timedelta(seconds=1)


def test_a_collection_whose_schema_changed_is_stale_until_a_full_pass(daemon: Daemon) -> None:
    sync, clock = settled(daemon)
    fresh = freshness(daemon)
    assert fresh["stale"] is False and not lagging(fresh)

    assert schema_call(daemon, ADDED)["ok"] is True

    fresh = freshness(daemon)
    assert fresh["stale"] is True
    schema_at = daemon.conn.execute(
        "SELECT schema_at FROM data_sources WHERE collection = 'example_db'").fetchone()[0]
    assert fresh["warning"] == (
        f"schema changed at {schema_at}; values are read again by the next full pass")

    now_on(clock)
    assert sync.tick() == "full"
    fresh = freshness(daemon)
    assert fresh["stale"] is False and not lagging(fresh)
    clock.advance(60)
    assert sync.tick() == "incremental"


def test_a_restart_between_the_change_and_the_tick_still_reads_in_full(daemon: Daemon) -> None:
    _, clock = settled(daemon)

    assert schema_call(daemon, ADDED)["ok"] is True

    # The new process reads the same schema at its start: it notices no change.
    now_on(clock)
    again = runner(daemon, clock)
    again.start()
    assert again.tick() == "full"
    assert not lagging(freshness(daemon))


def test_a_full_pass_that_noticed_the_change_itself_leaves_the_collection_current(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    settled(daemon)
    source = daemon.settings.sources[0]
    live = fake.source(source.data_source_id)["properties"]
    fake.set_schema(source.data_source_id,
                    {**live, "Size": {"id": "esiz", "name": "Size", "type": "number",
                                      "number": {"format": "number"}}})
    at = db.utc_now()
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, source, at)

    assert daemon.conn.execute(
        "SELECT schema_at FROM data_sources WHERE collection = 'example_db'").fetchone()[0] == at
    assert not lagging(freshness(daemon))


# -- a full pass that fails ----------------------------------------------------
# The kind of pass is one for the tick: a collection behind its schema whose
# full pass fails (an error not 403 / 404, so its mark does not move) would
# otherwise have every tick read every collection in full. It stays stale; the
# next full pass comes when something new asks for one.



def query_of(d: Daemon) -> str:
    return rf"/data_sources/{d.settings.sources[0].data_source_id}/query$"


def full_error(d: Daemon) -> str | None:
    return d.conn.execute(
        "SELECT full_error FROM sync_state WHERE collection = 'example_db'").fetchone()[0]


def test_a_full_pass_that_failed_after_the_change_pushes_no_full_tick_again(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    sync, clock = settled(daemon)
    assert schema_call(daemon, ADDED)["ok"] is True
    now_on(clock)
    fake.fail(query_of(daemon), 400, times=1, code="validation_error")
    assert sync.tick() == "full"
    assert full_error(daemon) is not None

    clock.advance(60)
    assert sync.tick() == "incremental"
    clock.advance(60)
    assert sync.tick() == "incremental"
    fresh = freshness(daemon)
    assert fresh["stale"] is True and lagging(fresh)


def test_a_full_pass_stopped_after_the_change_leaves_the_next_tick_full(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _, clock = settled(daemon)
    assert schema_call(daemon, ADDED)["ok"] is True
    now_on(clock)
    stop = threading.Event()
    stopping = NotionClient(TOKEN, version="2026-03-11", base_url=fake.base_url,
                            sleep=stop.wait, stop=stop)
    fake.fail(query_of(daemon), 429, times=1, retry_after="30", then=stop.set)
    with pytest.raises(Stopped):
        passes.full_pass(daemon.conn, stopping, daemon.settings, daemon.settings.sources[0],
                         write._stamp(clock.now))
    assert full_error(daemon) == STOPPED

    clock.advance(60)
    again = runner(daemon, clock)
    again.start()
    assert again.tick() == "full"
    assert not lagging(freshness(daemon))


def test_a_new_change_after_a_failed_full_pass_reads_in_full_again(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    sync, clock = settled(daemon)
    assert schema_call(daemon, ADDED)["ok"] is True
    # The failed pass a moment after the change by the wall clock, which stamps
    # the next change too: that one comes after it.
    clock.now = datetime.now(UTC) + timedelta(milliseconds=1)
    fake.fail(query_of(daemon), 400, times=1, code="validation_error")
    assert sync.tick() == "full"
    failed_at = daemon.conn.execute(
        "SELECT full_error_at FROM sync_state WHERE collection = 'example_db'").fetchone()[0]
    clock.advance(60)
    assert sync.tick() == "incremental"

    while db.utc_now() <= failed_at:
        pass  # a millisecond at most
    more = [{"op": "add_property", "name": "Weight", "type": "number", "config": {}}]
    assert schema_call(daemon, more)["ok"] is True
    clock.advance(60)
    assert sync.tick() == "full"
    assert not lagging(freshness(daemon))


def test_a_failed_full_pass_does_not_hold_back_the_planned_one(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    sync, clock = settled(daemon)
    assert schema_call(daemon, ADDED)["ok"] is True
    now_on(clock)
    fake.fail(query_of(daemon), 400, times=1, code="validation_error")
    assert sync.tick() == "full"
    clock.advance(60)
    assert sync.tick() == "incremental"

    clock.advance(daemon.settings.sync.full_interval_s)
    assert sync.tick() == "full"
    assert not lagging(freshness(daemon))
