"""status: the sync's own tables, as the server reads them.

Every id and value here is invented.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from db_fixtures import NOW, NOW_DT, SCHEMAS, SyncDb, schema, settings_for

from trove import db
from trove.catalog import Catalog
from trove.server import Tools
from trove.sync import write

LATER = "2026-10-18T08:05:00.000Z"


@pytest.fixture
def tools(sync_db: SyncDb) -> Tools:
    return Tools(Catalog(settings_for(sync_db.path), now=lambda: NOW_DT))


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
    del gone["properties"]["Loans"]
    write.store_schema(sync_db.conn, sync_db.sources["members"], gone, LATER)

    assert tools.status()["problems"] == ["members: relations: field deleted (the relation is not followed)"]


def test_status_names_a_collection_the_sync_has_not_registered(
    tools: Tools, sync_db: SyncDb
) -> None:
    sync_db.conn.execute("DELETE FROM sync_state WHERE collection = 'branches'")

    report = tools.status()

    assert "no sync_state row" in report["sync_state"]["branches"]["broken"]
    assert report["sync_state"]["loans"]["success_at"] == NOW
    assert report["freshness"]["success_at"] == NOW


def test_status_names_a_full_pass_overdue_while_the_edits_come_in(sync_db: SyncDb) -> None:
    """Incremental passes go on, the full one does not pass: the pages that went and the
    values a changed schema left are not read. Twice the time a full pass is due in."""
    failed = "Notion is unavailable: network error (URLError)"
    # The pages are swept once a day: two days and more of incremental passes.
    write.record_full(sync_db.conn, db.PAGES, "2026-10-19T09:00:00.000Z", failed)
    sync_db.succeed(db.PAGES, "2026-10-20T08:01:00.000Z")
    # A database every 15 minutes (`full_interval_s`): 31 minutes of them.
    sync_db.succeed("loans", "2026-10-18T08:31:00.000Z")
    # One within twice its period is no problem.
    sync_db.succeed("members", "2026-10-18T08:29:00.000Z")
    later = datetime(2026, 10, 20, 8, 2, tzinfo=UTC)
    tools = Tools(Catalog(settings_for(sync_db.path), now=lambda: later))

    report = tools.status()

    assert report["problems"] == [
        f"loans: no full pass has passed since {NOW}, one is due every 15 minutes",
        f"pages: no full pass has passed since {NOW}, one is due every 1440 minutes: {failed}",
    ]
    assert (f"loans: no full pass has passed since {NOW}, one is due every 15 minutes"
            in report["freshness"]["warning"])
    pages = tools.describe()["collections"][db.PAGES]["freshness"]
    assert pages["warning"].endswith(
        f"no full pass has passed since {NOW}, one is due every 1440 minutes: {failed}")


REFUSED_SOURCE = ["it is in the trash in Notion", "Notion answered 404 (object_not_found)",
                  "Notion answered 404", "Notion answered 403 (restricted_resource)"]
OF_THE_PASS = ["Notion is unavailable: network error (URLError)",
               "Notion answered 400 (validation_error)", "window field deleted"]


def _loans_problems(sync_db: SyncDb, failed: str, read_at: str) -> list[str]:
    """What `status` says of loans, last read whole at NOW (08:00), its full pass of 10:00
    failed for `failed`, and a pass of the edits passed at `read_at`."""
    write.record_full(sync_db.conn, "loans", "2026-10-18T10:00:00.000Z", failed)
    sync_db.succeed("loans", read_at)
    catalog = Catalog(settings_for(sync_db.path),
                      now=lambda: datetime.fromisoformat(read_at))
    return [line for line in catalog.problems() if line.startswith("loans:")]


OVERDUE = f"loans: no full pass has passed since {NOW}, one is due every 15 minutes"


@pytest.mark.parametrize("failed", REFUSED_SOURCE)
def test_a_refusal_of_the_source_that_is_over_is_not_the_cause_of_a_late_full_pass(
    sync_db: SyncDb, failed: str
) -> None:
    """The source answered since. Its full pass is due from the refusal on: late by twice
    its period, it is named with no cause."""
    assert _loans_problems(sync_db, failed, "2026-10-18T10:01:00.000Z") == []
    assert _loans_problems(sync_db, failed, "2026-10-18T10:30:00.000Z") == []
    assert _loans_problems(sync_db, failed, "2026-10-18T10:31:00.000Z") == [OVERDUE]


@pytest.mark.parametrize("failed", REFUSED_SOURCE)
def test_a_refusal_no_pass_has_passed_since_is_the_cause_of_a_late_full_pass(
    sync_db: SyncDb, failed: str
) -> None:
    assert _loans_problems(sync_db, failed, "2026-10-18T09:59:00.000Z") == [
        f"{OVERDUE}: {failed}"]


@pytest.mark.parametrize("failed", OF_THE_PASS)
def test_any_other_failure_stays_the_cause_of_a_late_full_pass(
    sync_db: SyncDb, failed: str
) -> None:
    """A pass of the edits that passes proves nothing of what a full pass meets."""
    assert _loans_problems(sync_db, failed, "2026-10-18T10:01:00.000Z") == [
        f"{OVERDUE}: {failed}"]


def test_a_full_pass_a_new_process_has_not_got_to_is_named_once_it_is_late(
    sync_db: SyncDb
) -> None:
    """A process catches up on the edits first and tries the full pass after; one that
    has not ended a full pass twice its period after its start is late all the same.
    The time is given after a stop asked for: the crash is test_sync_runner's."""
    write.record_process_stop(sync_db.conn, "2026-10-18T08:10:00.000Z")
    write.record_process_start(sync_db.conn, "2026-10-18T09:00:00.000Z")
    sync_db.succeed("loans", "2026-10-18T09:00:00.000Z")

    def problems(now: datetime) -> list[str]:
        catalog = Catalog(settings_for(sync_db.path), now=lambda: now)
        return [line for line in catalog.problems() if line.startswith("loans:")]

    assert problems(datetime(2026, 10, 18, 9, 29, tzinfo=UTC)) == []
    assert problems(datetime(2026, 10, 18, 9, 30, tzinfo=UTC)) == [
        f"loans: no full pass has passed since {NOW}, one is due every 15 minutes"]
