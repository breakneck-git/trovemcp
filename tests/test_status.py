"""inspect_sync: the sync's own tables, as the server reads them.

Every id and value here is invented.
"""

from __future__ import annotations

from datetime import UTC, datetime
from functools import partial

import pytest
from db_fixtures import NOW, NOW_DT, SCHEMAS, SyncDb, schema, settings_for

from trove import db
from trove.catalog import Catalog
from trove.notion import SOURCE_NOT_FOUND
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

    report = tools.inspect_sync()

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

    assert tools.inspect_sync()["problems"] == ["members: relations: field deleted (the relation is not followed)"]


def test_status_names_a_collection_the_sync_has_not_registered(
    tools: Tools, sync_db: SyncDb
) -> None:
    sync_db.conn.execute("DELETE FROM sync_state WHERE collection = 'branches'")

    report = tools.inspect_sync()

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

    report = tools.inspect_sync()

    assert report["problems"] == [
        f"loans: no full pass has passed since {NOW}, one is due every 15 minutes",
        (f"pages: no full pass has passed since {NOW}, one is due every 1440 minutes, "
         f"the last failed: {failed}"),
    ]
    assert (f"loans: no full pass has passed since {NOW}, one is due every 15 minutes"
            in report["freshness"]["warning"])
    pages = tools.describe()["collections"][db.PAGES]["freshness"]
    assert pages["warning"].endswith(
        f"no full pass has passed since {NOW}, one is due every 1440 minutes, "
        f"the last failed: {failed}")


REFUSED_SOURCE = ["it is in the trash in Notion", "Notion answered 404 (object_not_found)",
                  "Notion answered 404", "Notion answered 403 (restricted_resource)"]
OF_THE_PASS = ["Notion is unavailable: network error (URLError)",
               "Notion answered 400 (validation_error)", "window field deleted"]


def _at(clock: str) -> str:
    return f"2026-10-18T{clock}:00.000Z"


def _full_failed(sync_db: SyncDb, clock: str, error: str) -> None:
    """A full pass of loans begun at `clock` that failed, in the state and in the journal."""
    write.record_full(sync_db.conn, "loans", _at(clock), error)
    write.write_run(sync_db.conn, "full", "loans", _at(clock), _at(clock), False, error,
                    write.RunCounters())


def _edits_read(sync_db: SyncDb, clock: str, *, wrote: bool = True) -> None:
    """A pass of the edits of loans that passed at `clock`; one that wrote nothing goes to
    the one row of its hour, which begins with the hour and ends with the last of them."""
    sync_db.succeed("loans", _at(clock))
    if wrote:
        write.write_run(sync_db.conn, "incremental", "loans", _at(clock), _at(clock), True,
                        None, write.RunCounters())
        return
    hour = write.hour_of(_at(clock))
    write.add_to_hour(sync_db.conn, "incremental_idle", "loans", hour, write.RunCounters())
    sync_db.conn.execute(
        "UPDATE sync_runs SET finished_at = ? WHERE kind = 'incremental_idle' "
        "AND collection = 'loans' AND started_at = ?", (_at(clock), hour))


def _loans_problems(sync_db: SyncDb, clock: str) -> list[str]:
    """What `inspect_sync` says at `clock` of loans, whose last full pass passed at NOW
    (08:00)."""
    catalog = Catalog(settings_for(sync_db.path),
                      now=lambda: datetime.fromisoformat(_at(clock)))
    return [line for line in catalog.problems() if line.startswith("loans:")]


OVERDUE = f"loans: no full pass has passed since {NOW}, one is due every 15 minutes"


@pytest.mark.parametrize("failed", REFUSED_SOURCE)
def test_a_refusal_of_the_source_that_is_over_makes_no_full_pass_late(
    sync_db: SyncDb, failed: str
) -> None:
    """The source answers since 10:01, after two hours: its full pass is due from then on,
    and late twice its period after."""
    for clock in ("08:15", "09:00", "10:00"):
        _full_failed(sync_db, clock, failed)
    _edits_read(sync_db, "10:01")
    assert _loans_problems(sync_db, "10:01") == []
    _edits_read(sync_db, "10:31")
    assert _loans_problems(sync_db, "10:31") == []
    _edits_read(sync_db, "10:32")
    assert _loans_problems(sync_db, "10:32") == [f"{OVERDUE}, the last failed: {failed}"]


def _full_error(sync_db: SyncDb, clock: str) -> str | None:
    """`freshness.full_error` of an answer over loans at `clock`."""
    catalog = Catalog(settings_for(sync_db.path),
                      now=lambda: datetime.fromisoformat(_at(clock)))
    return catalog.answer().freshness(["loans"]).full_error


@pytest.mark.parametrize("failed", REFUSED_SOURCE)
def test_a_refusal_of_the_source_that_is_over_is_no_full_error(
    sync_db: SyncDb, failed: str
) -> None:
    """The next full pass may be hours away. `sync_state` keeps what the last one ended with."""
    _full_failed(sync_db, "10:00", failed)
    assert _full_error(sync_db, "10:00") == f"loans: {failed}"
    _edits_read(sync_db, "10:01")

    assert _full_error(sync_db, "10:01") is None
    state = Tools(Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)).inspect_sync()
    assert state["sync_state"]["loans"]["full_error"] == failed

    # Refused again, though the edits are read: it is the full pass that is refused.
    _full_failed(sync_db, "10:15", failed)
    _edits_read(sync_db, "10:16")
    assert _full_error(sync_db, "10:16") == f"loans: {failed}"


@pytest.mark.parametrize("wrote", [True, False], ids=["edits", "no edits"])
def test_a_full_pass_refused_time_after_time_is_a_full_error_though_the_edits_are_read(
    sync_db: SyncDb, wrote: bool
) -> None:
    """After the first refusal alone it may be over. With no edits the journal does not tell
    whether a pass had passed before the second."""
    failed = "Notion answered 403 (restricted_resource)"
    said = []
    for refused, read in (("09:05", "09:06"), ("09:20", "09:21"), ("09:35", "09:36"),
                          ("09:50", "09:51"), ("10:05", "10:06"), ("10:20", "10:21")):
        _full_failed(sync_db, refused, failed)
        _edits_read(sync_db, read, wrote=wrote)
        said.append(_full_error(sync_db, read))

    assert said == [None] + [f"loans: {failed}"] * 5


def test_an_edit_does_not_hide_a_full_pass_refused_time_after_time(sync_db: SyncDb) -> None:
    """The passes before it, which found none, may have passed between the refusals."""
    failed = "Notion answered 403 (restricted_resource)"
    for refused, read in (("09:05", "09:06"), ("09:20", "09:21")):
        _full_failed(sync_db, refused, failed)
        _edits_read(sync_db, read, wrote=False)
    _edits_read(sync_db, "09:25")
    _edits_read(sync_db, "09:26", wrote=False)

    assert _full_error(sync_db, "09:26") == f"loans: {failed}"


@pytest.mark.parametrize("wrote", [True, False], ids=["edits", "no edits"])
def test_a_refusal_that_goes_on_is_told_though_the_clock_was_set_back(
    sync_db: SyncDb, wrote: bool
) -> None:
    """A pass passed between the refusals, whose starts are not in their order."""
    failed = REFUSED_SOURCE[0]
    _full_failed(sync_db, "10:35", failed)
    _edits_read(sync_db, "10:36", wrote=wrote)
    _full_failed(sync_db, "09:50", failed)
    _edits_read(sync_db, "09:51", wrote=wrote)

    assert _full_error(sync_db, "09:51") == f"loans: {failed}"


@pytest.mark.parametrize("first", ["edits", "no edits"])
@pytest.mark.parametrize(("refused", "back"), [
    (("09:35", "09:50"), ("10:10", "10:11", "10:12")),
    (("09:05", "09:20"), ("09:30", "09:31", "09:32")),
], ids=["in the next hour", "in the same hour"])
def test_a_refusal_of_two_full_passes_that_is_over_is_no_full_error(
    sync_db: SyncDb, refused: tuple[str, ...], back: tuple[str, ...], first: str
) -> None:
    """No pass passed between them, and it stays so with each pass that finds no edits."""
    for clock in refused:
        _full_failed(sync_db, clock, REFUSED_SOURCE[0])
    said = []
    for n, clock in enumerate(back):
        _edits_read(sync_db, clock, wrote=first == "edits" and n == 0)
        said.append(_full_error(sync_db, clock))

    assert said == [None] * 3


@pytest.mark.parametrize(("refused", "told"), [(("09:05",), False), (("09:05", "09:20"), True)],
                         ids=["once", "twice"])
def test_a_pass_with_no_edits_in_the_hour_before_two_refusals_leaves_open_whether_they_are_over(
    sync_db: SyncDb, refused: tuple[str, ...], told: bool
) -> None:
    """The hour has one row for them all: whether one passed between the refusals too, it
    does not tell, and a refusal that goes on is not to be hidden."""
    failed = REFUSED_SOURCE[0]
    _edits_read(sync_db, "09:02", wrote=False)
    for clock in refused:
        _full_failed(sync_db, clock, failed)
    _edits_read(sync_db, "09:31", wrote=False)

    assert _full_error(sync_db, "09:31") == (f"loans: {failed}" if told else None)


@pytest.mark.parametrize("failed", OF_THE_PASS)
def test_a_failure_of_the_full_pass_is_told_though_the_edits_are_read(
    sync_db: SyncDb, failed: str
) -> None:
    _full_failed(sync_db, "10:00", failed)
    _edits_read(sync_db, "10:01")

    assert _full_error(sync_db, "10:01") == f"loans: {failed}"


@pytest.mark.parametrize(("wrote", "late_at"), [(True, "10:01"), (False, "10:17")],
                         ids=["edits", "no edits"])
def test_a_full_pass_refused_time_after_time_is_late_though_the_edits_are_read(
    sync_db: SyncDb, wrote: bool, late_at: str
) -> None:
    """A full pass alone asks for the data source: refused that, it never passes, while the
    passes between go through. Each refusal is no new start. The row of an hour with no
    edits tells the last pass of it alone, so the start is that late."""
    failed = "Notion answered 403 (restricted_resource)"
    said = {}
    for refused, read in (("09:15", "09:16"), ("09:30", "09:31"), ("09:45", "09:46"),
                          ("10:00", "10:01"), ("10:15", "10:17"), ("10:30", "10:31")):
        _full_failed(sync_db, refused, failed)
        said[refused] = _loans_problems(sync_db, refused)
        _edits_read(sync_db, read, wrote=wrote)
        said[read] = _loans_problems(sync_db, read)

    assert said == {clock: [f"{OVERDUE}, the last failed: {failed}"] if clock >= late_at else []
                    for clock in said}


@pytest.mark.parametrize("failed", REFUSED_SOURCE)
def test_a_refusal_no_pass_has_passed_since_is_the_cause_of_a_late_full_pass(
    sync_db: SyncDb, failed: str
) -> None:
    _edits_read(sync_db, "09:59")
    _full_failed(sync_db, "10:00", failed)
    assert _loans_problems(sync_db, "10:00") == [f"{OVERDUE}, the last failed: {failed}"]


def test_a_database_twice_in_the_trash_is_named_for_it_until_its_next_full_pass(
    sync_db: SyncDb
) -> None:
    """With no full pass that passed between the two stays, the time counts from its first
    return: a full pass is late indeed, and the next that passes takes the cause away."""
    failed = REFUSED_SOURCE[0]
    said = {}
    for refused, back in ((("09:00", "09:15"), "09:16"), (("09:30", "09:45"), "09:50")):
        for clock in refused:
            _full_failed(sync_db, clock, failed)
        _edits_read(sync_db, back)
        said[back] = _loans_problems(sync_db, back)
    assert said == {"09:16": [], "09:50": [f"{OVERDUE}, the last failed: {failed}"]}

    write.record_full(sync_db.conn, "loans", _at("10:00"), None)
    assert _loans_problems(sync_db, "10:00") == []


@pytest.mark.parametrize("status", [403, 404])
def test_a_source_that_refuses_now_is_named_without_the_journal(
    sync_db: SyncDb, status: int
) -> None:
    """The edits were read for a while between two refusals. Many collections may be refused
    at once, and the journal is one for all: it is not read for them."""
    failed = f"Notion answered {status}"
    _full_failed(sync_db, "09:15", failed)
    _edits_read(sync_db, "09:16")
    _full_failed(sync_db, "09:30", failed)
    write.record_source_http(sync_db.conn, "loans", status)
    catalog = Catalog(settings_for(sync_db.path),
                      now=lambda: datetime.fromisoformat(_at("09:30")))
    asked: list[str] = []
    catalog._connection().set_trace_callback(asked.append)

    late = (f"no full pass has passed since {NOW}, one is due every 15 minutes, "
            f"the last failed: {failed}")
    assert late in (catalog.answer().freshness(["loans"]).warning or "")
    # One answered 404 is gone, which is told instead.
    told = late if status == 403 else (
        f"Notion does not give the data source: {failed}; {SOURCE_NOT_FOUND}")
    assert f"loans: {told}" in catalog.problems()
    of_loans = "FROM sync_runs WHERE kind = 'full' AND collection = 'loans'"
    assert not [sql for sql in asked if of_loans in sql]

    # The source itself is refused to the full pass alone: the edits are read again.
    write.record_source_http(sync_db.conn, "loans", None)
    _edits_read(sync_db, "09:31")
    assert not [line for line in catalog.problems() if line.startswith("loans:")]
    assert [sql for sql in asked if of_loans in sql]


def test_a_full_pass_failing_now_by_the_network_now_by_a_refusal_is_late_in_the_end(
    sync_db: SyncDb
) -> None:
    """The last failure tells: after one of the network the pass is due from the last good
    one, after a refusal from the first pass of the edits since the first refusal, so what
    is said may come and go. Once the later of the two is over it is said after either."""
    network, refused = OF_THE_PASS[0], REFUSED_SOURCE[1]
    said = {}
    for failed_at, error, read in (("08:15", network, "08:16"), ("08:35", network, "08:36"),
                                   ("08:45", refused, "08:46"), ("09:00", network, "09:01"),
                                   ("09:15", refused, "09:16"), ("09:30", refused, "09:31"),
                                   ("09:45", network, "09:46")):
        _full_failed(sync_db, failed_at, error)
        _edits_read(sync_db, read)
        said[read] = _loans_problems(sync_db, read)

    assert said == {"08:16": [], "08:36": [f"{OVERDUE}, the last failed: {network}"],
                    "08:46": [], "09:01": [f"{OVERDUE}, the last failed: {network}"],
                    "09:16": [], "09:31": [f"{OVERDUE}, the last failed: {refused}"],
                    "09:46": [f"{OVERDUE}, the last failed: {network}"]}


@pytest.mark.parametrize("failed", OF_THE_PASS)
def test_any_other_failure_stays_the_cause_of_a_late_full_pass(
    sync_db: SyncDb, failed: str
) -> None:
    """A pass of the edits that passes proves nothing of what a full pass meets."""
    _full_failed(sync_db, "10:00", failed)
    _edits_read(sync_db, "10:01")
    assert _loans_problems(sync_db, "10:01") == [f"{OVERDUE}, the last failed: {failed}"]


def test_a_failed_pass_of_the_edits_is_no_answer_of_a_refused_source(sync_db: SyncDb) -> None:
    """The source has not answered till 10:01, so the full pass is due from then on."""
    failed = REFUSED_SOURCE[1]
    _full_failed(sync_db, "09:00", failed)
    for clock in ("09:01", "09:30"):
        write.write_run(sync_db.conn, "incremental", "loans", _at(clock), _at(clock), False,
                        failed, write.RunCounters())
    _edits_read(sync_db, "10:01")
    assert _loans_problems(sync_db, "10:01") == []


def test_the_freshness_of_an_answer_names_a_late_full_pass_when_status_does(
    sync_db: SyncDb
) -> None:
    _full_failed(sync_db, "10:00", REFUSED_SOURCE[1])
    for clock, late in (("10:01", False), ("10:32", True)):
        _edits_read(sync_db, clock)
        catalog = Catalog(settings_for(sync_db.path),
                          now=partial(datetime.fromisoformat, _at(clock)))
        warning = catalog.answer().freshness(["loans"]).warning or ""
        assert ("no full pass" in warning) is late, clock


@pytest.mark.parametrize(("clock", "late"), [("08:31", False), ("08:32", True)])
def test_a_source_that_never_had_a_full_pass_is_named_once_it_is_late(
    sync_db: SyncDb, clock: str, late: bool
) -> None:
    failed = "Notion answered 404 (object_not_found)"
    sync_db.conn.execute(
        "UPDATE sync_state SET full_success_at = NULL WHERE collection = 'loans'")
    _full_failed(sync_db, "08:00", failed)
    _edits_read(sync_db, "08:01")
    _edits_read(sync_db, clock)
    assert _loans_problems(sync_db, clock) == (
        [f"loans: no full pass has passed yet, the last failed: {failed}"] if late else [])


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
