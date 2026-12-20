"""`[sync] timezone` as a zone name: days are cut by the offset of the date itself.

Europe/Athens is +02:00 in winter and +03:00 in summer; in 2026 it changes at 01:00Z
on 29 March (03:00 becomes 04:00) and on 25 October (04:00 becomes 03:00). Notion is
the fake on 127.0.0.1. Every id and value is invented.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from db_fixtures import SyncDb, build_for_readers, settings_for
from fake_notion import FakeNotion
from support import NOTION_VERSION

from trove import db
from trove.aggregate import aggregate
from trove.catalog import Catalog
from trove.config import Collection, Scenarios
from trove.domain import Calendar
from trove.notion import NotionClient
from trove.query import run_query
from trove.server import Tools
from trove.settings import Host, Settings, Source, SyncSettings, zone_of
from trove.sync import passes
from trove.sync.export import exporter_for

ATHENS = "Europe/Athens"
LOG = Collection(name="log", date_fields={"made": ""})


def stamps(*moments: str) -> list[dict]:
    return [{"id": moment, "made": moment} for moment in moments]


def calendar() -> Calendar:
    return Calendar(zone=zone_of(ATHENS), today=date(2026, 7, 1))


def ids(items: list[dict], where: dict) -> list[str]:
    result = run_query(items, where=where, collection=LOG, calendar=calendar())
    return [item["id"] for item in result.items]


def buckets(bucket: str, *moments: str) -> dict:
    result = aggregate(stamps(*moments), group_by="made", bucket=bucket, collection=LOG,
                       calendar=calendar())
    return {group["key"]: group["value"] for group in result.groups}


# --- a stored time is read by the offset of its own date ---------------------------


def test_the_same_utc_time_falls_on_another_day_in_summer_than_in_winter() -> None:
    """21:30Z is 23:30 in winter and 00:30 of the next day in summer."""
    winter, summer = "2026-01-10T21:30:00Z", "2026-07-10T21:30:00Z"

    assert buckets("day", winter, summer) == {"2026-01-10": 1, "2026-07-11": 1}
    assert ids(stamps(winter, summer), {"made": {"on_or_before": "2026-01-10"}}) == [winter]
    assert ids(stamps(winter, summer), {"made": {"on_or_after": "2026-07-11"}}) == [summer]


def test_half_past_eleven_utc_is_the_next_day_all_year() -> None:
    winter, summer = "2026-01-10T23:30:00Z", "2026-07-10T23:30:00Z"

    assert buckets("day", winter, summer) == {"2026-01-11": 1, "2026-07-11": 1}
    assert buckets("hour", winter, summer) == {1: 1, 2: 1}


def test_a_week_begins_at_local_midnight_before_and_after_the_change() -> None:
    # Monday 19 October begins at 21:00Z in summer time, Monday 26 October at 22:00Z.
    assert buckets("week", "2026-10-18T21:30:00Z", "2026-10-25T21:30:00Z",
                   "2026-10-25T22:30:00Z") == {"2026-10-19": 2, "2026-10-26": 1}


def test_the_hour_that_comes_twice_is_one_bucket_and_the_missing_hour_is_none() -> None:
    assert buckets("hour", "2026-10-25T00:30:00Z", "2026-10-25T01:30:00Z") == {3: 2}
    assert buckets("hour", "2026-03-29T00:30:00Z", "2026-03-29T01:30:00Z") == {2: 1, 4: 1}


def test_the_two_hours_of_the_same_name_stay_two_instants() -> None:
    first, second = "2026-10-25T00:30:00Z", "2026-10-25T01:30:00Z"

    # 03:30 with no offset is the first of the two.
    assert ids(stamps(first, second), {"made": {"on_or_before": "2026-10-25T03:30"}}) == [first]
    assert ids(stamps(first, second), {"made": {"after": "2026-10-25T03:30"}}) == [second]


def test_a_time_in_the_hour_that_is_not_there_compares_as_an_instant() -> None:
    """03:30 on 29 March is read with the offset before the change: 01:30Z, which is
    04:30, after 04:10. A bound without an offset answers as the same one with it."""
    missing = "2026-03-29T03:30:00"

    assert ids(stamps(missing), {"made": {"after": "2026-03-29T04:10:00+03:00"}}) == [missing]
    assert ids(stamps(missing), {"made": {"after": "2026-03-29T04:10:00"}}) == [missing]


@pytest.mark.parametrize("edge", ["9999-12-31T23:00:00-05:00", "0001-01-01T00:00:00+05:00"])
def test_a_time_at_the_edge_of_the_calendar_has_no_day_and_does_not_fail(edge: str) -> None:
    usual = "2026-07-01T09:00:00Z"
    assert ids(stamps(edge, usual), {"made": {"on_or_after": "1970-01-01"}}) == [usual]
    assert buckets("day", edge, usual) == {"2026-07-01": 1}


# --- today -------------------------------------------------------------------------


@pytest.fixture
def tools_at(sync_db: SyncDb) -> Iterator[Callable[[datetime], Tools]]:
    made: list[Catalog] = []

    def at(moment: datetime) -> Tools:
        made.append(Catalog(settings_for(sync_db.path, timezone=ATHENS), now=lambda: moment))
        return Tools(made[-1], Scenarios())

    yield at
    for cat in made:
        cat.close()


@pytest.mark.parametrize(("now", "today"), [
    (datetime(2026, 1, 10, 21, 30, tzinfo=UTC), "2026-01-10"),
    (datetime(2026, 7, 10, 21, 30, tzinfo=UTC), "2026-07-11"),
    (datetime(2026, 10, 24, 21, 30, tzinfo=UTC), "2026-10-25"),
    (datetime(2026, 10, 25, 21, 30, tzinfo=UTC), "2026-10-25"),
])
def test_today_is_the_date_there_at_that_moment(tools_at, now: datetime, today: str) -> None:
    assert tools_at(now).briefing()["today"] == today


# The one loan with a target date has 2026-10-20.
def test_day_words_count_calendar_days_across_the_change(tools_at) -> None:
    """It is 26 October 00:30 there; six days back is the 20th, though the 25th had 25
    hours."""
    tools = tools_at(datetime(2026, 10, 25, 22, 30, tzinfo=UTC))

    def count(where: dict) -> int:
        return tools.query("loans", where={"Due": where})["count"]

    assert count({"on_or_after": "today-6d"}) == 1
    assert count({"on_or_after": "today-5d"}) == 0


# --- the window of a source with window_days ---------------------------------------

DS = "00000000-0000-4000-8000-0000000000e1"
START = "strt"
ENTRIES = Source(name="checkins", data_source_id=DS, window_field=START, window_days=7)


def window_settings(zone: str) -> Settings:
    return Settings(
        sync=SyncSettings(timezone=zone),
        host=Host(name="test", role="primary", db_path=Path("unused.db"),
                  incremental_interval_s=30),
        sources=(ENTRIES,),
    )


@pytest.mark.parametrize(("zone", "now", "start"), [
    # Today is past the change, the first day kept is before it.
    (ATHENS, "2026-10-28T07:00:00Z", "2026-10-21T00:00:00+03:00"),
    (ATHENS, "2026-04-01T07:00:00Z", "2026-03-25T00:00:00+02:00"),
    # Today is the day of the change, then the first day kept is.
    (ATHENS, "2026-10-25T07:00:00Z", "2026-10-18T00:00:00+03:00"),
    (ATHENS, "2026-11-01T07:00:00Z", "2026-10-25T00:00:00+03:00"),
    (ATHENS, "2026-04-05T07:00:00Z", "2026-03-29T00:00:00+02:00"),
    # Midnight that is not there: the day begins at 01:00-03:00, the same instant.
    ("America/Santiago", "2026-09-13T12:00:00Z", "2026-09-06T00:00:00-04:00"),
    # Midnight that comes twice: the first one.
    ("America/Havana", "2026-11-08T12:00:00Z", "2026-11-01T00:00:00-04:00"),
])
def test_the_window_starts_at_the_local_midnight_of_its_first_day(
    zone: str, now: str, start: str
) -> None:
    window = passes.window_of(window_settings(zone), ENTRIES, now)

    assert window is not None
    assert passes.window_filter(START, window[1])["or"][0]["date"]["on_or_after"] == start


def entry(n: int, start: str) -> dict:
    return {
        "id": f"00000000-0000-4000-8000-{n:012d}",
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": "2026-10-16T10:00:00.000Z",
        "properties": {
            "Name": {"id": "title", "type": "title", "title": []},
            "Start": {"id": START, "type": "date",
                      "date": {"start": start, "end": None, "time_zone": None}},
        },
    }


@pytest.fixture
def fake() -> Iterator[FakeNotion]:
    with FakeNotion() as fake:
        fake.add_source(DS, {"title": [], "properties": {
            "Name": {"id": "title", "name": "Name", "type": "title", "title": {}},
            "Start": {"id": START, "name": "Start", "type": "date", "date": {}}}})
        yield fake


@pytest.fixture
def conn(tmp_path: Path):
    conn = db.open_writer(tmp_path / "trove.db")
    yield conn
    conn.close()


def run_full(fake: FakeNotion, conn, zone: str, now: str) -> passes.FullCounters:
    client = NotionClient("t", version=NOTION_VERSION, base_url=fake.base_url,
                          sleep=lambda s: None)
    return passes.full_pass(conn, client, window_settings(zone), ENTRIES, now)


def state(conn, column: str):
    return conn.execute(
        f"SELECT {column} FROM sync_state WHERE collection = 'checkins'").fetchone()[0]


def test_the_window_cuts_by_the_offset_of_its_first_day_not_of_today(fake, conn) -> None:
    """The window of 28 October (+02:00) begins on the 21st at 00:00+03:00, 21:00Z."""
    kept = ["2026-10-21", "2026-10-21T00:30:00", "2026-10-20T21:30:00.000Z"]
    cut = ["2026-10-20", "2026-10-20T23:30:00", "2026-10-20T20:30:00.000Z"]
    for n, start in enumerate([*kept, *cut], 1):
        fake.put_page(DS, entry(n, start))
    run_full(fake, conn, ATHENS, "2026-10-21T07:00:00.000Z")
    assert conn.execute("SELECT count(*) FROM pages").fetchone()[0] == 6

    run_full(fake, conn, ATHENS, "2026-10-28T07:00:00.000Z")

    left = {int(row[0][-12:]) for row in conn.execute("SELECT id FROM pages")}
    assert left == {1, 2, 3}
    assert state(conn, "window_start") == "2026-10-20T21:00:00.000Z"


# --- from an offset to the name of the zone ----------------------------------------


@pytest.mark.parametrize("then", ["+03:00", ATHENS])  # the first changes nothing
def test_changing_the_offset_to_a_name_writes_no_page_again(fake, conn, then: str) -> None:
    for n, start in enumerate(["2026-10-14", "2026-10-15T23:30:00.000Z"], 1):
        fake.put_page(DS, entry(n, start))
    run_full(fake, conn, "+03:00", "2026-10-17T07:00:00.000Z")

    def stored() -> list[dict]:
        """The rows but for when they were read, which every pass moves."""
        rows = [dict(row) for row in conn.execute("SELECT * FROM pages ORDER BY id")]
        read_at = ("synced_at", "fetched_at")
        return [{k: v for k, v in row.items() if k not in read_at} for row in rows]

    before, rev_before = stored(), state(conn, "data_rev")
    assert len(before) == 2

    counters = run_full(fake, conn, then, "2026-10-17T07:15:00.000Z")

    assert stored() == before
    assert state(conn, "data_rev") == rev_before
    assert (counters.pages_pruned, counters.pages_gone) == (0, 0)


def test_changing_the_offset_to_a_name_leaves_the_export_byte_for_byte(tmp_path: Path) -> None:
    sync = build_for_readers(tmp_path / "trove.db")
    sets = []
    for n, zone in enumerate(("+03:00", ATHENS)):
        out = tmp_path / f"export-{n}"
        out.mkdir()
        plain = settings_for(sync.path, timezone=zone)
        exporter = exporter_for(
            sync.conn,
            dataclasses.replace(plain, host=dataclasses.replace(plain.host, export_dir=out)),
            clock=lambda: datetime(2026, 10, 18, 8, 0, tzinfo=UTC),
        )
        assert exporter is not None
        assert exporter.export() is True
        exporter.close()
        sets.append({p.name: p.read_bytes() for p in out.glob("*.json")})
    sync.close()

    assert sets[0] and sets[0] == sets[1]
