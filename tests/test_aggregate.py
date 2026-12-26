from datetime import UTC, date, timedelta, timezone
from typing import Any

import pytest

from trove.aggregate import aggregate
from trove.config import Collection
from trove.domain import Calendar
from trove.errors import BadCondition
from trove.write_base import Refused

ITEMS: list[dict[str, Any]] = [
    {"id": "a", "Stage": "Done", "Branch": [["d1"]], "Weight": 30},
    {"id": "b", "Stage": "Done", "Branch": [["d1"], ["d2"]], "Weight": 20},
    {"id": "c", "Stage": "Not started", "Branch": [], "Weight": 5},
]

NAMES = {"d1": "Alpha", "d2": "Beta"}


def _resolve(value):
    def leaves(v):
        if isinstance(v, str):
            return [v]
        if isinstance(v, list):
            return [x for e in v for x in leaves(e)]
        return []

    return [NAMES[i] for i in leaves(value) if i in NAMES]


def test_counting_by_a_plain_field() -> None:
    result = aggregate(ITEMS, group_by="Stage")

    assert result.groups == [{"key": "Done", "value": 2}, {"key": "Not started", "value": 1}]


def test_a_relation_group_is_keyed_by_name_not_by_id() -> None:
    result = aggregate(ITEMS, group_by="Branch", resolve=_resolve)

    assert result.groups == [{"key": "Alpha", "value": 2}, {"key": "Beta", "value": 1}]


def test_an_item_in_two_groups_is_counted_in_both() -> None:
    result = aggregate(ITEMS, group_by="Branch", resolve=_resolve)

    # item b belongs to Alpha and Beta, so the group totals exceed the item count
    assert sum(g["value"] for g in result.groups) == 3
    assert result.item_count == 3


def test_items_with_no_value_are_a_group_of_their_own() -> None:
    result = aggregate(ITEMS, group_by="Branch", resolve=_resolve, include_empty=True)

    assert {"key": None, "value": 1} in result.groups


def test_summing_a_numeric_field() -> None:
    result = aggregate(ITEMS, group_by="Stage", metric="sum", value_field="Weight")

    assert result.groups == [{"key": "Done", "value": 50}, {"key": "Not started", "value": 5}]


def test_groups_come_back_largest_first() -> None:
    result = aggregate(ITEMS, group_by="Stage")

    assert [g["value"] for g in result.groups] == sorted(
        [g["value"] for g in result.groups], reverse=True
    )


def test_items_with_nothing_to_group_by_are_counted_even_when_not_shown() -> None:
    result = aggregate(ITEMS, group_by="Branch", resolve=_resolve)

    # item c has no branch: it is out of the groups but not out of the answer
    assert result.without_value == 1
    assert all(g["key"] is not None for g in result.groups)


def test_empty_texts_in_a_list_are_no_group_as_one_alone_is_none() -> None:
    """A rollup gives the text of each page it reads, the empty ones too."""
    items: list[dict[str, Any]] = [
        {"id": "a", "Note": ["", ""]}, {"id": "b", "Note": ""},
        {"id": "c", "Note": ["", "late"]}, {"id": "d", "Note": ["late"]}]

    shown = aggregate(items, group_by="Note")
    assert (shown.groups, shown.without_value) == ([{"key": "late", "value": 2}], 2)

    # An empty one beside others is in the group of nothing, as a number missing there is.
    whole = aggregate(items, group_by="Note", include_empty=True)
    assert whole.groups == [{"key": None, "value": 3}, {"key": "late", "value": 2}]
    numbers: list[dict[str, Any]] = [{"id": "c", "Fee": [None, 5]}, {"id": "d", "Fee": [5]}]
    assert aggregate(numbers, group_by="Fee", include_empty=True).groups == [
        {"key": 5, "value": 2}, {"key": None, "value": 1}]


def test_that_count_is_zero_when_every_item_has_a_value() -> None:
    result = aggregate(ITEMS, group_by="Stage")

    assert result.without_value == 0


def test_a_relation_that_points_nowhere_is_not_counted_as_no_relation_at_all() -> None:
    """An id whose target is gone and an empty field are different failures."""
    items: list[dict[str, Any]] = [
        {"Member": []},
        {"Member": ["id-that-is-not-there"]},
        {"Member": ["id-that-is"]},
    ]

    result = aggregate(
        items,
        group_by="Member",
        resolve=lambda value: ["Real"] if value == ["id-that-is"] else [],
    )

    assert result.without_value == 1
    assert result.unresolved == 1
    assert result.groups == [{"key": "Real", "value": 1}]


def test_a_list_of_dates_is_refused_without_advice_to_declare_it() -> None:
    # A rollup of dates is a list of date objects; declaring the field in date_fields
    # would not make it groupable, so the refusal must not say it would.
    items = [{"id": "a", "Due": [{"start": "2026-10-20", "end": None, "time_zone": None}]}]

    with pytest.raises(BadCondition) as refusal:
        aggregate(items, group_by="Due")

    assert "date_fields" not in str(refusal.value)


def test_a_list_of_lists_is_refused_rather_than_failing_on_a_hash() -> None:
    with pytest.raises(BadCondition):
        aggregate([{"id": "a", "Labels": [["x"]]}], group_by="Labels")


def test_a_date_object_of_a_field_that_is_no_date_is_refused() -> None:
    items = [{"id": "a", "Due": {"start": "2026-10-20", "end": None, "time_zone": None}}]

    with pytest.raises(BadCondition, match="not a date property"):
        aggregate(items, group_by="Due")


# --- bucket: a date field grouped by day, week, month, quarter, weekday or hour -----

PLUS_2 = Calendar(zone=timezone(timedelta(hours=2)), today=date(2026, 10, 21))
DATES = Collection(name="loans", date_fields={"due": "start", "made": ""})


def _stamps(*moments: str, field: str = "made") -> list[dict]:
    return [{"id": f"i{n}", field: moment} for n, moment in enumerate(moments)]


def _bucketed(items, bucket, calendar=PLUS_2, **more):
    group_by = more.pop("group_by", "made")
    return aggregate(items, group_by=group_by, bucket=bucket, collection=DATES,
                     calendar=calendar, **more)


def _keys(result) -> list:
    return [(group["key"], group["value"]) for group in result.groups]


def test_a_day_is_the_day_in_the_calendars_zone_and_the_midnight_goes_to_the_next() -> None:
    items = _stamps("2026-10-21T23:30:00+02:00", "2026-10-22T00:30:00+02:00",
                    "2026-10-21T23:30:00Z", "2026-10-21")

    assert _keys(_bucketed(items, "day")) == [("2026-10-21", 2), ("2026-10-22", 2)]


def test_a_week_is_named_by_its_monday_and_survives_the_new_year() -> None:
    items = _stamps("2026-12-28", "2026-12-31", "2027-01-01T01:00:00+02:00", "2027-01-03",
                    "2027-01-04")

    assert _keys(_bucketed(items, "week")) == [("2026-12-28", 4), ("2027-01-04", 1)]


def test_a_week_that_begins_on_sunday_night_utc_begins_on_monday_in_the_zone() -> None:
    items = _stamps("2026-10-18T22:30:00Z", "2026-10-18T21:30:00Z")  # Mon 00:30 / Sun 23:30 at +02

    assert _keys(_bucketed(items, "week")) == [("2026-10-12", 1), ("2026-10-19", 1)]


def test_a_month_and_a_quarter_are_read_in_the_zone() -> None:
    items = _stamps("2026-10-31T22:00:00Z", "2026-10-31T19:00:00Z", "2026-12-31T22:30:00Z",
                    "2026-07-01", "2026-06-30")

    assert _keys(_bucketed(items, "month")) == [
        ("2026-06", 1), ("2026-07", 1), ("2026-10", 1), ("2026-11", 1), ("2027-01", 1)]
    assert _keys(_bucketed(items, "quarter")) == [
        ("2026-Q2", 1), ("2026-Q3", 1), ("2026-Q4", 2), ("2027-Q1", 1)]


def test_a_weekday_is_a_number_with_monday_as_one() -> None:
    items = _stamps("2026-10-19", "2026-10-25", "2026-10-25T22:30:00Z")  # 2nd Sunday is Mon at +02

    assert _keys(_bucketed(items, "weekday")) == [(1, 2), (7, 1)]


def test_an_hour_is_the_wall_clock_hour_and_lists_in_numeric_order() -> None:
    items = _stamps("2026-10-21T23:30:00Z", "2026-10-21T08:15:00+02:00",
                    "2026-10-21T10:00:00+02:00", "2026-10-21T23:30:00")

    assert _keys(_bucketed(items, "hour")) == [(1, 1), (8, 1), (10, 1), (23, 1)]


def test_a_date_with_no_time_has_no_hour_and_counts_as_without_value() -> None:
    result = _bucketed(_stamps("2026-10-21", "2026-10-21T08:15:00+02:00"), "hour")

    assert _keys(result) == [(8, 1)]
    assert result.without_value == 1


def test_the_zone_is_the_calendars() -> None:
    utc = Calendar(zone=UTC, today=date(2026, 10, 21))

    assert _keys(_bucketed(_stamps("2026-10-21T23:30:00Z"), "day", calendar=utc)) == [
        ("2026-10-21", 1)]


def test_a_missing_unreadable_or_off_calendar_date_is_without_value() -> None:
    items = [{"id": "none", "due": None}, {"id": "junk", "due": {"start": "someday"}},
             {"id": "edge", "due": {"start": "9999-12-31T23:00:00-05:00"}},
             {"id": "ok", "due": {"start": "2026-10-21"}}]

    result = _bucketed(items, "day", group_by="due")

    assert _keys(result) == [("2026-10-21", 1)]
    assert result.without_value == 3
    assert result.item_count == 4


def test_empty_dates_are_listed_last_when_asked_for() -> None:
    items = [*_stamps("2026-10-21"), {"id": "none", "made": None}]

    assert _keys(_bucketed(items, "day", include_empty=True)) == [("2026-10-21", 1), (None, 1)]


def test_buckets_can_be_measured_with_a_metric() -> None:
    items = [{"id": "a", "made": "2026-10-21", "n": 2}, {"id": "b", "made": "2026-10-21", "n": 5},
             {"id": "c", "made": "2026-10-22", "n": 1}]

    result = _bucketed(items, "day", metric="sum", value_field="n")

    assert _keys(result) == [("2026-10-21", 7), ("2026-10-22", 1)]


def test_without_a_bucket_a_date_field_is_still_grouped_on_its_text() -> None:
    result = aggregate(_stamps("2026-10-21T23:30:00Z"), group_by="made", collection=DATES)

    assert _keys(result) == [("2026-10-21T23:30:00Z", 1)]


@pytest.mark.parametrize("group_by", ["Stage", "Branch", "id"])
def test_a_bucket_on_a_field_that_is_not_a_date_is_refused_before_any_row(group_by) -> None:
    with pytest.raises(BadCondition, match=f"'{group_by}'.*not a date"):
        aggregate([], group_by=group_by, bucket="day", collection=DATES, calendar=PLUS_2)


def test_a_bucket_without_the_collections_date_rules_is_refused() -> None:
    with pytest.raises(BadCondition, match="date"):
        aggregate([], group_by="made", bucket="day", calendar=PLUS_2)


@pytest.mark.parametrize("bucket", ["year", "Day", "", 3])
def test_an_unknown_bucket_names_the_known_ones(bucket) -> None:
    with pytest.raises(BadCondition) as raised:
        aggregate([], group_by="made", bucket=bucket, collection=DATES, calendar=PLUS_2)

    for known in ("day", "week", "month", "quarter", "weekday", "hour"):
        assert known in str(raised.value)


# --- two axes and the averages ------------------------------------------------------

PAIRS: list[dict[str, Any]] = [
    {"id": "a", "Stage": "Done", "team": "x", "n": 2},
    {"id": "b", "Stage": "Done", "team": "y", "n": 4},
    {"id": "c", "Stage": "Open", "team": "x", "n": 9},
    {"id": "d", "Stage": "Open", "team": "x"},
    {"id": "e", "Stage": "Open", "team": None, "n": 1},
]


def test_two_fields_make_one_group_per_pair_each_with_both_keys() -> None:
    result = aggregate(PAIRS, group_by=["Stage", "team"])

    assert result.group_by == ["Stage", "team"]
    assert result.groups == [
        {"key": {"Stage": "Open", "team": "x"}, "value": 2},
        {"key": {"Stage": "Done", "team": "x"}, "value": 1},
        {"key": {"Stage": "Done", "team": "y"}, "value": 1},
    ]
    assert result.item_count == 5
    assert result.without_value == 1  # e has no team: it belongs to no complete pair


def test_a_list_of_one_field_has_the_pair_shape_and_a_string_keeps_the_old_one() -> None:
    listed = aggregate(PAIRS, group_by=["Stage"])
    plain = aggregate(PAIRS, group_by="Stage")

    assert listed.groups == [{"key": {"Stage": "Open"}, "value": 3}, {"key": {"Stage": "Done"}, "value": 2}]
    assert plain.groups == [{"key": "Open", "value": 3}, {"key": "Done", "value": 2}]


def test_an_item_with_several_values_in_one_field_is_in_each_pair_it_makes() -> None:
    items = [{"id": "m", "tags": ["p", "q"], "team": "x"}, {"id": "n", "tags": ["p"], "team": "x"}]

    result = aggregate(items, group_by=["tags", "team"])

    assert result.groups == [
        {"key": {"tags": "p", "team": "x"}, "value": 2},
        {"key": {"tags": "q", "team": "x"}, "value": 1},
    ]
    assert result.item_count == 2


def test_a_relation_axis_is_keyed_by_name_beside_a_plain_one() -> None:
    result = aggregate(ITEMS, group_by=["Stage", "Branch"], resolve={"Branch": _resolve})

    assert result.groups == [
        {"key": {"Stage": "Done", "Branch": "Alpha"}, "value": 2},
        {"key": {"Stage": "Done", "Branch": "Beta"}, "value": 1},
    ]
    assert result.without_value == 1  # c has no branch at all
    assert result.unresolved == 0


def test_an_item_naming_something_the_database_lacks_is_unresolved_not_empty() -> None:
    items: list[dict[str, Any]] = [{"id": "z", "Stage": "Done", "Branch": [["gone"]]}, {"id": "y", "Stage": "Done", "Branch": []}]

    result = aggregate(items, group_by=["Stage", "Branch"], resolve={"Branch": _resolve})

    assert (result.without_value, result.unresolved) == (1, 1)
    assert result.groups == []


def test_empty_pairs_are_listed_when_asked_for() -> None:
    result = aggregate(PAIRS, group_by=["Stage", "team"], include_empty=True)

    assert {"key": {"Stage": "Open", "team": None}, "value": 1} in result.groups


EMPTY_AND_LOST: list[dict[str, Any]] = [
    {"id": "a", "Stage": "Done", "Branch": [["d1"]]},
    {"id": "b", "Stage": "Done", "Branch": []},
    {"id": "c", "Stage": "Open", "Branch": [["gone"]]},
    {"id": "d", "Stage": None, "Branch": [["d1"]]},
]


def test_an_empty_link_and_a_lost_one_are_one_group_when_asked_for() -> None:
    result = aggregate(EMPTY_AND_LOST, group_by="Branch", resolve=_resolve, include_empty=True)

    assert result.groups == [{"key": None, "value": 2}, {"key": "Alpha", "value": 2}]
    assert (result.without_value, result.unresolved) == (1, 1)


def test_in_a_pair_null_stands_for_the_empty_field_alone() -> None:
    result = aggregate(EMPTY_AND_LOST, group_by=["Stage", "Branch"],
                       resolve={"Branch": _resolve}, include_empty=True)

    keys = [(group["key"]["Stage"], group["key"]["Branch"]) for group in result.groups]
    assert set(keys) == {("Done", "Alpha"), ("Done", None), (None, "Alpha"), ("Open", None)}
    assert [group["value"] for group in result.groups] == [1, 1, 1, 1]
    assert (result.without_value, result.unresolved) == (2, 1)


def test_the_bucket_cuts_the_date_field_of_the_pair_and_lists_in_calendar_order() -> None:
    items = [
        {"id": "a", "Stage": "Done", "made": "2026-10-22"},
        {"id": "b", "Stage": "Open", "made": "2026-10-21"},
        {"id": "c", "Stage": "Done", "made": "2026-10-21T23:30:00Z"},
        {"id": "d", "Stage": "Done", "made": None},
    ]

    result = _bucketed(items, "day", group_by=["Stage", "made"])

    assert result.groups == [
        {"key": {"Stage": "Open", "made": "2026-10-21"}, "value": 1},
        {"key": {"Stage": "Done", "made": "2026-10-22"}, "value": 2},
    ]
    assert result.without_value == 1
    assert result.bucket == "day"


@pytest.mark.parametrize(
    ("group_by", "match"),
    [
        (["Stage", "team", "n"], "at most two"),
        ([], "at least one"),
        (["Stage", "Stage"], "twice"),
        (["Stage", 3], "field names"),
        ([["Stage"]], "field names"),
    ],
)
def test_a_list_that_is_not_one_or_two_distinct_fields_is_refused_before_any_row(group_by, match) -> None:
    with pytest.raises(Refused, match=f"^invalid_value: group_by .*{match}"):
        aggregate([], group_by=group_by)


def test_a_bucket_with_two_date_fields_is_ambiguous_and_with_none_is_refused() -> None:
    with pytest.raises(BadCondition, match="ambiguous"):
        aggregate([], group_by=["made", "due"], bucket="day", collection=DATES, calendar=PLUS_2)
    with pytest.raises(BadCondition, match="'Stage'.*not a date"):
        aggregate([], group_by=["Stage", "team"], bucket="day", collection=DATES, calendar=PLUS_2)


def test_average_and_median_count_only_the_numbers_a_group_has() -> None:
    avg = aggregate(PAIRS, group_by="Stage", metric="avg", value_field="n")
    median = aggregate(PAIRS, group_by="Stage", metric="median", value_field="n")

    # Done 2, 4 · Open 9 and 1: d has no n and is not a zero.
    assert {g["key"]: g["value"] for g in avg.groups} == {"Done": 3.0, "Open": 5.0}
    assert {g["key"]: g["value"] for g in median.groups} == {"Done": 3.0, "Open": 5.0}


def test_the_median_of_an_odd_count_is_the_middle_one() -> None:
    items = [{"id": str(n), "g": "a", "n": n} for n in (1, 2, 100)]

    assert aggregate(items, group_by="g", metric="median", value_field="n").groups[0]["value"] == 2
    assert aggregate(items, group_by="g", metric="avg", value_field="n").groups[0]["value"] == pytest.approx(103 / 3)


def test_a_group_with_no_number_has_a_null_average_and_median() -> None:
    items: list[dict[str, Any]] = [{"id": "a", "g": "x", "n": None}, {"id": "b", "g": "x"}, {"id": "c", "g": "y", "n": 4}]

    for metric in ("avg", "median"):
        values = {g["key"]: g["value"] for g in aggregate(items, group_by="g", metric=metric, value_field="n").groups}
        assert values == {"x": None, "y": 4}


def test_average_works_over_the_pairs_too() -> None:
    result = aggregate(PAIRS, group_by=["Stage", "team"], metric="avg", value_field="n")

    assert {tuple(g["key"].values()): g["value"] for g in result.groups} == {
        ("Done", "x"): 2.0, ("Done", "y"): 4.0, ("Open", "x"): 9.0}


@pytest.mark.parametrize("metric", ["avg", "median"])
def test_average_and_median_need_a_value_field(metric) -> None:
    with pytest.raises(Exception, match="value_field"):
        aggregate([], group_by="g", metric=metric)


@pytest.mark.parametrize("metric", ["avg", "median"])
@pytest.mark.parametrize("bad", ["12", True, [1, 2], {"a": 1}])
def test_average_and_median_of_a_value_that_is_not_a_number_are_refused(metric, bad) -> None:
    items = [{"id": "a", "g": "x", "n": 1}, {"id": "b", "g": "x", "n": bad}]

    with pytest.raises(BadCondition, match="'n'.*number"):
        aggregate(items, group_by="g", metric=metric, value_field="n")


def test_an_unknown_metric_is_refused_even_when_there_is_nothing_to_group() -> None:
    with pytest.raises(Exception, match="avg.*median"):
        aggregate([], group_by="g", metric="mode", value_field="n")


def test_a_pair_whose_second_field_holds_numbers_and_text_still_lists() -> None:
    """A field that changed type keeps both kinds of value; they must not be compared."""
    items = [{"id": "a", "made": "2026-10-21", "p": 3}, {"id": "b", "made": "2026-10-21", "p": "3"},
             {"id": "c", "made": "2026-10-21", "p": None}, {"id": "d", "made": "2026-10-22", "p": 3.5}]

    result = _bucketed(items, "day", group_by=["made", "p"], include_empty=True)

    assert [group["key"]["made"] for group in result.groups] == ["2026-10-21"] * 3 + ["2026-10-22"]
    assert sum(group["value"] for group in result.groups) == 4


def test_a_pair_lists_an_int_and_a_float_in_one_numeric_order() -> None:
    """2 and 2.5 are one kind of value, so 2 comes before 2.5 and not after it."""
    items = [{"id": "a", "made": "2026-10-21", "p": 2.5}, {"id": "b", "made": "2026-10-21", "p": 2},
             {"id": "c", "made": "2026-10-21", "p": 3}, {"id": "d", "made": "2026-10-21", "p": 1.5}]

    result = _bucketed(items, "day", group_by=["made", "p"])

    assert [group["key"]["p"] for group in result.groups] == [1.5, 2, 2.5, 3]


def test_a_string_group_by_is_answered_as_a_string_and_a_list_as_a_list() -> None:
    assert aggregate(PAIRS, group_by="Stage").group_by == "Stage"
    assert aggregate(PAIRS, group_by=["Stage"]).group_by == ["Stage"]
    assert aggregate(PAIRS, group_by=("Stage", "team")).group_by == ["Stage", "team"]


def test_in_a_pair_a_lost_reference_outweighs_a_missing_value() -> None:
    items = [{"id": "z", "Stage": None, "Branch": [["gone"]]}]

    result = aggregate(items, group_by=["Stage", "Branch"], resolve={"Branch": _resolve})

    assert (result.without_value, result.unresolved) == (0, 1)


def test_an_item_with_a_held_link_and_a_lost_one_is_in_its_group_and_counted_apart() -> None:
    items = [
        {"id": "a", "Branch": [["d1"], ["gone"]]},
        {"id": "b", "Branch": [["d1"]]},
    ]

    result = aggregate(items, group_by="Branch", resolve=_resolve)

    assert result.groups == [{"key": "Alpha", "value": 2}]
    assert (result.without_value, result.unresolved) == (0, 0)
    assert result.partly_unresolved == 1


def test_two_lost_links_of_one_item_are_one_item_partly_unresolved() -> None:
    items = [{"id": "a", "Branch": [["d1"], ["gone"], ["also gone"]]}]

    assert aggregate(items, group_by="Branch", resolve=_resolve).partly_unresolved == 1


def test_no_lost_link_leaves_partly_unresolved_at_zero() -> None:
    assert aggregate(ITEMS, group_by="Branch", resolve=_resolve).partly_unresolved == 0


def test_an_item_lost_on_one_axis_is_not_also_partly_unresolved_for_another() -> None:
    items = [{"id": "a", "Branch": [["d1"], ["gone"]], "Team": [["gone"]]}]

    result = aggregate(
        items, group_by=["Branch", "Team"], resolve={"Branch": _resolve, "Team": _resolve}
    )

    assert (result.unresolved, result.partly_unresolved) == (1, 0)


def test_an_item_in_several_groups_of_one_relation_is_not_counted_in_several_groups() -> None:
    # `counted_in_several_groups` is for a path; a relation's several ids are its own business.
    result = aggregate(ITEMS, group_by="Branch", resolve=_resolve)

    assert result.groups == [{"key": "Alpha", "value": 2}, {"key": "Beta", "value": 1}]
    assert result.counted_in_several_groups == 0


# A rollup shows a value once for each page it is read from: the same one several times.
ROLLED: list[dict[str, Any]] = [
    {"id": "a", "Rates": ["Open", "Open", "Done"], "Fee": 10},
    {"id": "b", "Rates": ["Open"], "Fee": 1},
    {"id": "c", "Rates": [], "Fee": 100},
]


@pytest.mark.parametrize(("metric", "opened"), [("count", 2), ("sum", 11), ("avg", 5.5)])
def test_an_item_is_in_a_group_once_however_often_it_holds_the_value(
    metric: str, opened: float
) -> None:
    value_field = None if metric == "count" else "Fee"

    result = aggregate(ROLLED, group_by="Rates", metric=metric, value_field=value_field)

    values = {g["key"]: g["value"] for g in result.groups}
    assert values == {"Open": opened, "Done": 1 if metric == "count" else 10}
    assert (result.item_count, result.without_value) == (3, 1)


def test_an_item_is_in_a_pair_of_groups_once_however_often_it_holds_the_value() -> None:
    items = [{**item, "Stage": ["Early", "Early"]} for item in ROLLED[:2]]

    result = aggregate(items, group_by=["Rates", "Stage"])

    assert {(g["key"]["Rates"], g["key"]["Stage"]): g["value"] for g in result.groups} == {
        ("Open", "Early"): 2, ("Done", "Early"): 1}


def test_a_list_of_nothing_but_empty_values_is_no_value() -> None:
    result = aggregate([{"id": "a", "Rates": [None, None]}], group_by="Rates")

    assert (result.groups, result.without_value) == ([], 1)


@pytest.mark.parametrize("asked, opens", [
    ({"group_by": "Stage", "metric": "sum", "value_field": "Name"}, "value_field 'Name': sum needs a number"),
    ({"group_by": "Made"}, "group_by 'Made': the field holds a date"),
    ({"group_by": "Parts"}, "group_by 'Parts': the field's value is composite"),
    ({"group_by": "Stage", "bucket": "day"}, "group_by 'Stage': bucket day needs a date field"),
    ({"group_by": "Stage", "bucket": "decade"}, "group_by 'Stage': unknown bucket"),
    ({"group_by": ["Due", "Start"], "bucket": "day"}, "group_by 'Start': bucket day is ambiguous"),
])
def test_a_refusal_opens_with_the_argument_that_named_the_field(
    asked: dict[str, Any], opens: str
) -> None:
    items = [{"id": "a", "Name": "Drill", "Stage": "Done", "Made": {"start": "2026-10-21"},
              "Parts": [{"n": 1}]}]
    spec = Collection(name="example_db", date_fields={"Due": "start", "Start": "start"})

    with pytest.raises(BadCondition) as refused:
        aggregate(items, collection=spec, **asked)

    assert str(refused.value).startswith(opens)


# --- true is not 1, nor false 0 ------------------------------------------------------


@pytest.mark.parametrize("listed", [False, True], ids=["alone", "in a list"])
def test_true_and_1_are_groups_of_their_own_and_so_are_false_and_0(listed: bool) -> None:
    items = [{"id": str(n), "Flag": [value] if listed else value, "Stage": "Open"}
             for n, value in enumerate([1, True, True, True, 0, 0, False, 1.0])]

    one = aggregate(items, "Flag").groups
    pairs = aggregate(items, ["Stage", "Flag"]).groups

    assert [(repr(each["key"]), each["value"]) for each in one] == [
        ("True", 3), ("0", 2), ("1", 2), ("False", 1)]
    assert [(repr(each["key"]["Flag"]), each["value"]) for each in pairs] == [
        ("True", 3), ("0", 2), ("1", 2), ("False", 1)]


def test_an_item_with_both_true_and_1_is_in_both_groups() -> None:
    groups = aggregate([{"id": "a", "Flags": [1, True, 1, True]}], "Flags").groups

    assert [(repr(each["key"]), each["value"]) for each in groups] == [("1", 1), ("True", 1)]
