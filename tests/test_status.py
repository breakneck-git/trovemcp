"""status: the sync's own tables, as the server reads them.

Every id and value here is invented.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from db_fixtures import NOW, SCHEMAS, SyncDb, schema, settings_for

from trove import db
from trove.catalog import Catalog
from trove.config import Scenarios
from trove.server import Tools
from trove.sync import write

NOW_DT = datetime(2026, 10, 18, 8, 0, tzinfo=UTC)
LATER = "2026-10-18T08:05:00.000Z"


@pytest.fixture
def tools(sync_db: SyncDb) -> Tools:
    return Tools(Catalog(settings_for(sync_db.path), now=lambda: NOW_DT), Scenarios())


def _run(sync_db: SyncDb, n: int) -> None:
    started = f"2026-10-18T07:{n:02d}:00.000Z"
    write.write_run(sync_db.conn, "incremental", "loans", started, started, True, None,
                    write.RunCounters(pages_read=n))


def test_status_reads_sync_tables(tools: Tools, sync_db: SyncDb) -> None:
    for n in range(12):
        _run(sync_db, n)

    report = tools.status()

    assert set(report["sync_state"]) == set(SCHEMAS) | {db.PAGES}
    assert report["sync_state"]["loans"]["success_at"] == NOW
    assert report["sync_state"]["loans"]["pages_live"] == 2
    # The ten latest runs, newest first.
    assert [run["pages_read"] for run in report["sync_runs"]] == list(range(11, 1, -1))
    assert report["sync_meta"]["db_schema"] == str(db.SCHEMA_VERSION)
    assert report["problems"] == []
    assert report["freshness"]["success_at"] == NOW


def test_status_lists_what_degrades_answers(tools: Tools, sync_db: SyncDb) -> None:
    gone = schema("members")
    del gone["properties"]["Left"]
    write.store_schema(sync_db.conn, sync_db.sources["members"], gone, LATER)

    assert tools.status()["problems"] == ["members: archive: field deleted (archive is not filtered)"]


def test_status_names_a_collection_the_sync_has_not_registered(
    tools: Tools, sync_db: SyncDb
) -> None:
    sync_db.conn.execute("DELETE FROM sync_state WHERE collection = 'branches'")

    report = tools.status()

    assert "no sync_state row" in report["sync_state"]["branches"]["broken"]
    assert report["sync_state"]["loans"]["success_at"] == NOW
    assert report["freshness"]["success_at"] == NOW
