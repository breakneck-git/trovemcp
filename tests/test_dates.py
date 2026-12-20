"""Date operands and what a stored date is compared as.

"Today" is a calendar handed in, never the clock: the same test gives the same
answer on any day. Every id and value here is invented.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from db_fixtures import SyncDb, settings_for

from trove.catalog import Catalog
from trove.config import Collection, Scenarios
from trove.domain import Calendar
from trove.errors import BadCondition
from trove.query import run_query
from trove.server import Tools

PLUS_2 = timezone(timedelta(hours=2))
LOANS = Collection(name="loans", date_fields={"target": "start", "created": ""})


def calendar(today: str) -> Calendar:
    return Calendar(zone=PLUS_2, today=date.fromisoformat(today))


def days(first: str, last: str) -> list[dict]:
    """One item per day, `d` + the day of the month, with the date as a target."""
    start, end = date.fromisoformat(first), date.fromisoformat(last)
    return [
        {"id": f"d{(start + timedelta(n)).day}", "target": {"start": str(start + timedelta(n))}}
        for n in range((end - start).days + 1)
    ]


def ids(items: list[dict], where: dict, today: str = "2026-10-21") -> list[str]:
    result = run_query(items, where=where, collection=LOANS, calendar=calendar(today))
    return [item["id"] for item in result.items]


OCTOBER = days("2026-10-14", "2026-10-28")


# --- the day words ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("bound", "today", "expected"),
    [
        ("today", "2026-10-21", "2026-10-21"),
        ("today+0d", "2026-10-21", "2026-10-21"),
        ("today+7d", "2026-10-21", "2026-10-28"),
        ("today-7d", "2026-10-21", "2026-10-14"),
        ("today+10d", "2026-10-25", "2026-11-04"),
        ("today-30d", "2026-03-01", "2026-01-30"),
        # Wednesday, a Sunday and a Monday: the week starts on Monday.
        ("start_of_week", "2026-10-21", "2026-10-19"),
        ("start_of_week", "2026-10-25", "2026-10-19"),
        ("start_of_week", "2026-10-19", "2026-10-19"),
        ("start_of_week", "2026-11-01", "2026-10-26"),
        ("start_of_month", "2026-11-18", "2026-11-01"),
        ("start_of_quarter", "2026-11-18", "2026-10-01"),
        ("start_of_quarter", "2026-12-31", "2026-10-01"),
        ("start_of_quarter", "2026-01-01", "2026-01-01"),
        ("start_of_quarter", "2026-05-09", "2026-04-01"),
        ("start_of_quarter", "2026-08-09", "2026-07-01"),
    ],
)
def test_a_day_word_means_a_day_counted_from_the_calendars_today(bound, today, expected) -> None:
    """The first day on or after the word is the day it stands for, and the word and
    that date select the same items."""
    items = days("2026-01-01", "2026-12-31")
    by_word = run_query(items, where={"target": {"on_or_after": bound}},
                        collection=LOANS, calendar=calendar(today))
    by_date = run_query(items, where={"target": {"on_or_after": expected}},
                        collection=LOANS, calendar=calendar(today))

    assert by_word.count == by_date.count
    assert by_word.items[0]["target"] == {"start": expected}


@pytest.mark.parametrize(
    "bound",
    ["tomorrow", "today+7", "today + 7d", "today+7days", "Today", "start_of_year",
     "start_of_week+1d", "2026-13-01", "2026-10", "next week", ""],
)
def test_a_word_that_is_neither_a_date_nor_a_day_word_is_refused_before_any_row(bound) -> None:
    """Compared as text it would answer something plausible, and wrong."""
    with pytest.raises(BadCondition) as raised:
        run_query([], where={"target": {"after": bound}}, collection=LOANS,
                  calendar=calendar("2026-10-21"))

    assert "'target'" in str(raised.value)
    assert "today" in str(raised.value) and "start_of_week" in str(raised.value)


def test_a_day_word_without_a_calendar_is_refused() -> None:
    with pytest.raises(BadCondition, match="today"):
        run_query(OCTOBER, where={"target": {"after": "today"}}, collection=LOANS)


def test_a_day_word_works_inside_any_of_and_is_refused_there_when_wrong() -> None:
    where = {"any_of": [{"target": {"before": "today-5d"}}, {"target": {"after": "today+5d"}}]}

    assert ids(OCTOBER, where) == ["d14", "d15", "d27", "d28"]
    with pytest.raises(BadCondition, match="tomorrow"):
        ids([], {"any_of": [{"target": {"after": "tomorrow"}}]})


# --- the four comparisons ---------------------------------------------------------


def test_before_and_after_stay_strict_and_the_on_or_forms_include_the_day() -> None:
    assert ids(OCTOBER, {"target": {"before": "2026-10-16"}}) == ["d14", "d15"]
    assert ids(OCTOBER, {"target": {"on_or_before": "2026-10-16"}}) == ["d14", "d15", "d16"]
    assert ids(OCTOBER, {"target": {"after": "2026-10-26"}}) == ["d27", "d28"]
    assert ids(OCTOBER, {"target": {"on_or_after": "2026-10-26"}}) == ["d26", "d27", "d28"]


def test_a_range_is_two_operators_on_one_field() -> None:
    where = {"target": {"on_or_after": "start_of_week", "before": "today+3d"}}

    assert ids(OCTOBER, where) == ["d19", "d20", "d21", "d22", "d23"]


@pytest.mark.parametrize("operator", ["on_or_before", "on_or_after"])
@pytest.mark.parametrize("operand", [20261021, None, ["2026-10-21"], True])
def test_the_inclusive_forms_refuse_a_bound_that_is_not_text(operator, operand) -> None:
    with pytest.raises(BadCondition, match="date as text"):
        ids([], {"target": {operator: operand}})


def test_the_inclusive_forms_are_known_operators_and_a_nearby_name_is_not() -> None:
    with pytest.raises(BadCondition) as raised:
        ids([], {"target": {"on_or_afterr": "2026-10-21"}})

    assert "on_or_after" in str(raised.value) and "on_or_before" in str(raised.value)


def test_an_item_without_a_date_is_outside_the_inclusive_forms_too() -> None:
    items = [*OCTOBER, {"id": "none", "target": None}]

    dated = [item["id"] for item in OCTOBER]
    assert ids(items, {"target": {"on_or_before": "2099-01-01"}}) == dated
    assert ids(items, {"target": {"on_or_after": "1970-01-01"}}) == dated


# --- a stored time is a day in the calendar's zone ---------------------------------

LATE = "2026-10-21T23:30:00+02:00"
EARLY = "2026-10-22T00:30:00+02:00"
LATE_UTC = "2026-10-21T23:30:00Z"  # 01:30 on the 22nd in +02


def stamped() -> list[dict]:
    return [
        {"id": "late", "created": LATE},
        {"id": "early", "created": EARLY},
        {"id": "utc", "created": LATE_UTC},
        {"id": "milli", "created": "2026-10-21T21:59:59.999Z"},  # 23:59:59 on the 21st
        {"id": "plain", "created": "2026-10-21"},
    ]


def test_half_past_eleven_and_half_past_midnight_in_the_zone_are_different_days() -> None:
    assert ids(stamped(), {"created": {"on_or_before": "2026-10-21"}}) == [
        "late", "milli", "plain"]
    assert ids(stamped(), {"created": {"on_or_after": "2026-10-22"}}) == ["early", "utc"]


def test_a_time_in_utc_is_the_next_day_where_the_zone_is_two_hours_ahead() -> None:
    assert ids(stamped(), {"created": {"after": "2026-10-21"}}) == ["early", "utc"]
    assert ids(stamped(), {"created": {"before": "2026-10-22"}}) == ["late", "milli", "plain"]


def test_the_zone_is_the_calendars_not_the_machines() -> None:
    """In UTC all five are the 21st: 23:30Z is its last half hour, 00:30+02 is 22:30Z."""
    in_utc = Calendar(zone=UTC, today=date(2026, 10, 21))

    def pick(test: dict) -> list[str]:
        result = run_query(stamped(), where={"created": test}, collection=LOANS, calendar=in_utc)
        return [item["id"] for item in result.items]

    assert pick({"on_or_after": "2026-10-22"}) == []
    assert pick({"on_or_before": "2026-10-21"}) == ["late", "early", "utc", "milli", "plain"]


def test_a_time_with_no_offset_is_read_in_the_calendars_zone() -> None:
    items = [{"id": "naive", "created": "2026-10-21T23:30:00"}]

    assert ids(items, {"created": {"on_or_before": "2026-10-21"}}) == ["naive"]


def test_a_bound_with_a_time_compares_instants_not_days() -> None:
    bound = "2026-10-21T22:00:00Z"  # midnight on the 22nd in +02

    assert ids(stamped(), {"created": {"before": bound}}) == ["late", "milli", "plain"]
    assert ids(stamped(), {"created": {"on_or_after": bound}}) == ["early", "utc"]


def test_a_stored_text_that_is_no_date_is_outside_every_range() -> None:
    items = [{"id": "junk", "created": "someday"}, {"id": "ok", "created": "2026-10-21"}]

    assert ids(items, {"created": {"on_or_after": "1970-01-01"}}) == ["ok"]


# --- the one implementation of today ----------------------------------------------


@pytest.fixture
def clock_tools(sync_db: SyncDb) -> Iterator[Callable[[datetime], Tools]]:
    made: list[Catalog] = []

    def at(moment: datetime) -> Tools:
        cat = Catalog(settings_for(sync_db.path, timezone="+02:00"), now=lambda: moment)
        made.append(cat)
        return Tools(cat, Scenarios())

    yield at
    for cat in made:
        cat.close()


# The one loan with a target date has 2026-10-20.
def test_query_reads_today_from_the_sync_timezone_not_from_utc(clock_tools) -> None:
    """23:00Z on the 20th is 01:00 on the 21st at +02:00, where the target date is past."""
    tools = clock_tools(datetime(2026, 10, 20, 23, 0, tzinfo=UTC))

    assert tools.query("loans", where={"Due": {"before": "today"}})["count"] == 1
    assert tools.query("loans", where={"Due": {"on_or_after": "today"}})["count"] == 0


def test_the_minute_before_that_it_is_still_the_day_of_the_deadline(clock_tools) -> None:
    tools = clock_tools(datetime(2026, 10, 20, 21, 59, tzinfo=UTC))

    assert tools.query("loans", where={"Due": {"before": "today"}})["count"] == 0
    assert tools.query("loans", where={"Due": {"on_or_before": "today"}})["count"] == 1


def test_aggregate_counts_by_the_same_today(clock_tools) -> None:
    tools = clock_tools(datetime(2026, 10, 20, 23, 0, tzinfo=UTC))

    past = tools.aggregate("loans", "Status", where={"Due": {"on_or_before": "today"}})
    coming = tools.aggregate("loans", "Status", where={"Due": {"on_or_after": "today"}})

    assert (past["item_count"], coming["item_count"]) == (1, 0)


def test_the_briefing_without_a_date_is_the_same_today_as_a_query(clock_tools) -> None:
    tools = clock_tools(datetime(2026, 3, 9, 23, 0, tzinfo=UTC))

    assert tools.briefing()["today"] == "2026-03-10"


def test_a_briefing_section_can_use_a_day_word(sync_db: SyncDb) -> None:
    section = {"title": "soon", "collection": "loans",
               "where": {"Due": {"on_or_after": "today", "before": "today+3d"}}}
    cat = Catalog(settings_for(sync_db.path), now=lambda: datetime(2026, 10, 18, 8, 0, tzinfo=UTC))

    got = Tools(cat, Scenarios(briefing_sections=(section,))).briefing("2026-10-19")

    assert got["sections"][0]["count"] == 1
    cat.close()


@pytest.mark.parametrize("group_by", [None, "Status"])
def test_a_briefing_section_counts_from_the_day_the_briefing_is_for(
    sync_db: SyncDb, group_by: str | None
) -> None:
    """The briefing for another day than the clock's reads its day words from that
    day: the one loan due 2026-10-20 is coming on the 19th and past on the 25th."""
    section = {"title": "coming", "collection": "loans", "where": {"Due": {"on_or_after": "today"}},
               **({"group_by": group_by} if group_by else {})}
    cat = Catalog(settings_for(sync_db.path), now=lambda: datetime(2026, 10, 19, 8, 0, tzinfo=UTC))
    tools = Tools(cat, Scenarios(briefing_sections=(section,)))
    counted = "item_count" if group_by else "count"

    assert tools.briefing("2026-10-19")["sections"][0][counted] == 1
    assert tools.briefing("2026-10-25")["sections"][0][counted] == 0
    cat.close()


def test_a_briefing_date_that_is_no_date_is_refused(clock_tools) -> None:
    with pytest.raises(BadCondition, match="today"):
        clock_tools(datetime(2026, 10, 20, tzinfo=UTC)).briefing("tomorrow")


# --- a day count that no calendar holds is a refused condition, not a crash --------

HUGE = ["today+99999999d", "today-9999999999d", "today+" + "9" * 5000 + "d"]


@pytest.mark.parametrize("bound", HUGE)
def test_a_day_count_beyond_the_calendar_is_refused_before_any_row(bound) -> None:
    with pytest.raises(BadCondition, match="'target'.*outside the calendar"):
        run_query([], where={"target": {"after": bound}}, collection=LOANS,
                  calendar=calendar("2026-10-21"))


@pytest.mark.parametrize("bound", HUGE)
def test_a_day_count_beyond_the_calendar_is_refused_by_the_tools(clock_tools, bound) -> None:
    tools = clock_tools(datetime(2026, 10, 20, 21, 0, tzinfo=UTC))

    with pytest.raises(BadCondition, match="outside the calendar"):
        tools.query("loans", where={"Due": {"after": bound}})
    with pytest.raises(BadCondition, match="outside the calendar"):
        tools.aggregate("loans", "Status", where={"Due": {"before": bound}})


def test_a_briefing_section_with_such_a_day_count_is_broken_and_the_rest_answers(
    sync_db: SyncDb,
) -> None:
    sections = (
        {"title": "absurd", "collection": "loans",
         "where": {"Due": {"after": "today+99999999d"}}},
        {"title": "fine", "collection": "loans", "where": {"Name": "Drill"}},
    )
    cat = Catalog(settings_for(sync_db.path), now=lambda: datetime(2026, 10, 18, 8, 0, tzinfo=UTC))

    absurd, fine = Tools(cat, Scenarios(briefing_sections=sections)).briefing("2026-10-19")["sections"]

    assert "outside the calendar" in absurd["broken"]
    assert fine["count"] == 1
    cat.close()


def test_a_bound_with_a_time_and_no_offset_is_read_in_the_calendars_zone_not_utc() -> None:
    """09:00 at +02:00 is 07:00Z, the very instant of the stored time."""
    items = [{"id": "same", "created": "2026-10-21T07:00:00Z"}]

    assert ids(items, {"created": {"on_or_after": "2026-10-21T09:00"}}) == ["same"]
    assert ids(items, {"created": {"on_or_before": "2026-10-21T09:00"}}) == ["same"]
    assert ids(items, {"created": {"after": "2026-10-21T09:00"}}) == []
    assert ids(items, {"created": {"before": "2026-10-21T09:00"}}) == []


# --- a stored time at the edge of the calendar is no day, not a crash --------------


@pytest.mark.parametrize("edge", ["9999-12-31T23:00:00-05:00", "0001-01-01T00:00:00+05:00"])
@pytest.mark.parametrize("operator", ["before", "after", "on_or_before", "on_or_after"])
def test_a_stored_time_that_has_no_day_in_the_zone_is_outside_every_range(edge, operator) -> None:
    """Moving it into the zone leaves the calendar: the item is outside, and the
    rows around it still answer."""
    items = [{"id": "edge", "created": edge}, {"id": "ok", "created": "2026-10-21"}]

    assert "edge" not in ids(items, {"created": {operator: "2026-10-21"}})
    assert ids(items, {"created": {"on_or_after": "2026-10-21"}}) == ["ok"]


def test_a_stored_time_at_the_edge_is_still_an_instant_against_a_bound_with_a_time() -> None:
    """No day is needed to say that the year 9999 is after today."""
    items = [{"id": "far", "created": "9999-12-31T23:00:00-05:00"},
             {"id": "first", "created": "0001-01-01T00:00:00+05:00"}]

    assert ids(items, {"created": {"after": "2026-10-21T09:00:00+02:00"}}) == ["far"]
    assert ids(items, {"created": {"before": "2026-10-21T09:00:00+02:00"}}) == ["first"]


def test_a_stored_time_with_no_offset_against_a_bound_with_a_time_is_read_in_the_zone() -> None:
    """23:30 at +02:00 is 21:30Z: a bound at that instant is equal, not 2 hours off."""
    items = [{"id": "naive", "created": "2026-10-21T23:30:00"}]
    bound = "2026-10-21T21:30:00Z"

    assert ids(items, {"created": {"on_or_after": bound}}) == ["naive"]
    assert ids(items, {"created": {"on_or_before": bound}}) == ["naive"]
    assert ids(items, {"created": {"after": bound}}) == []
    assert ids(items, {"created": {"before": bound}}) == []
