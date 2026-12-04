"""A collection whose schema changed after its last whole read is behind it.

Its values were read under the schema before: a property added holds nothing
yet, one renamed or retyped holds the old value. Until a full pass reads them
again the collection is served stale, and the sync reads it in full at the next
tick, whether it noticed the change itself or another process wrote it
(update_schema through the write daemon), restarted between the two or not.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fake_notion import FakeNotion
from test_sync_runner import FakeClock
from test_write_admin import PROFILES_4, schema_call
from test_write_daemon import (  # noqa: F401 - fixtures
    Daemon,
    fake,
    short_dir,
)

from trove import db
from trove.catalog import Catalog
from trove.config import Scenarios
from trove.server import Tools
from trove.sync import passes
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
