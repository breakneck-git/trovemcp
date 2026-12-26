from typing import Any

import pytest

from trove.config import Collection
from trove.errors import BadCondition
from trove.query import condition_fields, run_query
from trove.write_base import Refused

ITEMS: list[dict[str, Any]] = [
    {"id": "a", "Name": "Sharpen the saw", "Stage": "In progress", "Labels": ["tools"]},
    {"id": "b", "Name": "Count the widgets", "Stage": "Not started", "Labels": []},
    {"id": "c", "Name": "Fold the paper", "Stage": "Done", "Labels": ["paper", "tools"]},
]


def test_a_plain_value_matches_equality() -> None:
    result = run_query(ITEMS, where={"Stage": "Done"})

    assert [i["id"] for i in result.items] == ["c"]
    assert result.count == 1


def test_the_count_is_of_everything_that_matched_not_of_what_was_returned() -> None:
    result = run_query(ITEMS, limit=1)

    assert result.count == 3
    assert result.returned == 1
    assert [i["id"] for i in result.items] == ["a"]


def test_a_limit_of_zero_returns_no_rows_and_still_counts_all_that_matched() -> None:
    result = run_query(ITEMS, where={"Stage": {"in": ["Done", "In progress"]}}, limit=0)

    assert result.items == []
    assert result.count == 2
    assert result.returned == 0


def test_in_matches_any_of_several_values() -> None:
    result = run_query(ITEMS, where={"Stage": {"in": ["Done", "In progress"]}})

    assert [i["id"] for i in result.items] == ["a", "c"]


def test_contains_is_a_substring_on_text_and_membership_on_a_list() -> None:
    assert [i["id"] for i in run_query(ITEMS, where={"Name": {"contains": "saw"}}).items] == ["a"]
    assert [i["id"] for i in run_query(ITEMS, where={"Labels": {"contains": "tools"}}).items] == ["a", "c"]


def test_contains_on_text_ignores_case() -> None:
    assert [i["id"] for i in run_query(ITEMS, where={"Name": {"contains": "SAW"}}).items] == ["a"]


def test_exists_separates_empty_from_filled() -> None:
    assert [i["id"] for i in run_query(ITEMS, where={"Labels": {"exists": True}}).items] == ["a", "c"]
    assert [i["id"] for i in run_query(ITEMS, where={"Labels": {"exists": False}}).items] == ["b"]


def test_fields_narrows_what_comes_back_but_keeps_the_identity() -> None:
    result = run_query(ITEMS, fields=["Name"], limit=1)

    assert result.items[0] == {"id": "a", "Name": "Sharpen the saw"}


def test_fields_keep_the_version_of_a_page() -> None:
    items = [{**item, "version": f"v-{item['id']}"} for item in ITEMS]

    result = run_query(items, fields=["Name"], limit=1)

    assert result.items[0] == {"id": "a", "version": "v-a", "Name": "Sharpen the saw"}


def test_sorting_and_offset_walk_the_same_order() -> None:
    first = run_query(ITEMS, sort="Name", limit=1)
    second = run_query(ITEMS, sort="Name", limit=1, offset=1)

    assert first.items[0]["Name"] == "Count the widgets"
    assert second.items[0]["Name"] == "Fold the paper"


DATED: list[dict[str, Any]] = [
    {"id": "a", "target": {"start": "2026-01-10"}},
    {"id": "b", "target": {"start": "2026-03-01"}},
    {"id": "c", "target": None},
]


def test_a_date_range_reads_the_date_through_the_collections_rule() -> None:
    loans = Collection(name="loans", date_fields={"target": "start"})

    before = run_query(DATED, where={"target": {"before": "2026-02-01"}}, collection=loans)
    after = run_query(DATED, where={"target": {"after": "2026-02-01"}}, collection=loans)

    assert [i["id"] for i in before.items] == ["a"]
    assert [i["id"] for i in after.items] == ["b"]


def test_an_item_without_a_date_falls_outside_every_range() -> None:
    loans = Collection(name="loans", date_fields={"target": "start"})

    result = run_query(DATED, where={"target": {"after": "1970-01-01"}}, collection=loans)

    assert [i["id"] for i in result.items] == ["a", "b"]


@pytest.mark.parametrize("plain", ["2026-01-15", 20260115, True, ["2026-01-15"]])
def test_a_plain_value_on_a_date_field_is_refused_with_the_operators_to_use(plain) -> None:
    loans = Collection(name="loans", date_fields={"target": "start"})

    with pytest.raises(BadCondition, match="after.*before") as raised:
        run_query(DATED, where={"target": plain}, collection=loans)

    assert "target" in str(raised.value)


def test_a_plain_value_on_a_date_field_is_refused_before_any_row() -> None:
    loans = Collection(name="loans", date_fields={"target": "start"})

    with pytest.raises(BadCondition, match="after.*before"):
        run_query([], where={"target": "2026-01-15"}, collection=loans)


def test_equality_on_a_date_field_still_asks_for_no_date_and_for_a_plain_time() -> None:
    loans = Collection(name="loans", date_fields={"target": "start", "created": ""})
    items: list[dict[str, Any]] = [{"id": "a", "target": None, "created": "2026-01-15T08:00:00.000Z"},
             {"id": "b", "target": {"start": "2026-01-15"}, "created": "2026-01-16T08:00:00.000Z"}]

    none = run_query(items, where={"target": None}, collection=loans)
    plain = run_query(items, where={"created": "2026-01-15T08:00:00.000Z"}, collection=loans)

    assert [i["id"] for i in none.items] == ["a"]
    assert [i["id"] for i in plain.items] == ["a"]


@pytest.mark.parametrize(
    "test",
    [{"eq": "2026-01-15"}, {"in": ["2026-01-15"]}, {"in": [None, "2026-01-15"]},
     {"contains": "2026"}],
)
def test_an_operator_that_never_matches_a_date_is_refused_with_the_ones_to_use(test) -> None:
    loans = Collection(name="loans", date_fields={"target": "start"})

    for rows in (DATED, []):
        with pytest.raises(BadCondition, match="after.*before"):
            run_query(rows, where={"target": test}, collection=loans)


@pytest.mark.parametrize(
    ("field", "test"),
    [("target", {"eq": None}), ("target", {"in": [None]}), ("target", {"exists": True}),
     ("created", {"eq": "2026-01-15T08:00:00.000Z"}),
     ("created", {"in": ["2026-01-15T08:00:00.000Z"]}), ("created", {"contains": "2026-01"})],
)
def test_no_date_and_a_plain_time_are_still_asked_by_equality(field, test) -> None:
    loans = Collection(name="loans", date_fields={"target": "start", "created": ""})
    items: list[dict[str, Any]] = [
        {"id": "a", "target": None, "created": "2026-01-15T08:00:00.000Z"},
        {"id": "b", "target": {"start": "2026-01-15"}, "created": "2025-12-31T08:00:00.000Z"},
    ]

    found = run_query(items, where={field: test}, collection=loans)

    # Only `exists` asks for the items that do have a date.
    assert [i["id"] for i in found.items] == (["b"] if "exists" in test else ["a"])
    assert run_query([], where={field: test}, collection=loans).items == []


def test_an_unknown_operator_names_the_ones_that_exist() -> None:
    with pytest.raises(BadCondition) as raised:
        run_query(ITEMS, where={"Stage": {"startswith": "Do"}})

    assert "startswith" in str(raised.value)
    assert "contains" in str(raised.value)


def test_sorting_a_date_field_uses_the_date_and_not_the_object_around_it() -> None:
    loans = Collection(name="loans", date_fields={"target": "start"})
    rows = [
        {"id": "late", "target": {"end": "2027-01-15", "start": "2027-01-01"}},
        {"id": "soon", "target": {"end": None, "start": "2026-01-01"}},
    ]

    result = run_query(rows, sort="target", collection=loans)

    assert [i["id"] for i in result.items] == ["soon", "late"]


def test_sorting_a_date_field_with_offsets_orders_by_the_moment_and_not_the_text() -> None:
    loans = Collection(name="loans", date_fields={"target": "start"})
    rows = [
        # 22:00Z on the 21st, but its text sorts after the other one
        {"id": "earlier", "target": {"start": "2026-10-22T01:00:00+03:00"}},
        # 04:30Z on the 22nd
        {"id": "later", "target": {"start": "2026-10-21T23:30:00-05:00"}},
    ]

    result = run_query(rows, sort="target", collection=loans)

    assert [i["id"] for i in result.items] == ["earlier", "later"]
    reverse = run_query(rows, sort="target", order="desc", collection=loans)
    assert [i["id"] for i in reverse.items] == ["later", "earlier"]


def test_sorting_dates_of_every_form_orders_them_by_the_moment_both_ways() -> None:
    loans = Collection(name="loans", date_fields={"target": "start"})
    rows: list[dict[str, Any]] = [
        {"id": "none", "target": None},
        {"id": "day", "target": {"start": "2026-10-22"}},  # 00:00Z
        {"id": "zulu", "target": {"start": "2026-10-21T21:30:00Z"}},
        {"id": "naive", "target": {"start": "2026-10-21T23:30:00"}},  # the calendar is UTC
        {"id": "east", "target": {"start": "2026-10-22T01:00:00+03:00"}},  # 22:00Z on the 21st
        {"id": "empty", "target": {"start": ""}},
        {"id": "nokey"},
    ]

    asc = [i["id"] for i in run_query(rows, sort="target", collection=loans).items]
    desc = [i["id"] for i in run_query(rows, sort="target", order="desc", collection=loans).items]

    assert asc[:4] == ["zulu", "east", "naive", "day"]
    assert desc[:4] == ["day", "naive", "east", "zulu"]
    assert set(asc[4:]) == set(desc[4:]) == {"none", "empty", "nokey"}


def test_sorting_can_run_the_other_way() -> None:
    result = run_query(ITEMS, sort="Name", order="desc", limit=1)

    assert result.items[0]["Name"] == "Sharpen the saw"


def test_in_with_a_string_is_refused_rather_than_matched_as_a_substring() -> None:
    """`{"in": "Done"}` would quietly match "Do", which is not what was asked."""
    with pytest.raises(BadCondition):
        run_query([{"Stage": "Do"}], where={"Stage": {"in": "Done"}})


def test_a_negative_limit_is_refused_rather_than_counted_from_the_end() -> None:
    with pytest.raises(Refused, match="^invalid_value: limit is 0 or more, not -1$"):
        run_query([{"id": "a"}, {"id": "b"}], limit=-1)


def test_a_negative_offset_is_refused_rather_than_counted_from_the_end() -> None:
    with pytest.raises(Refused, match="^invalid_value: offset is 0 or more, not -1$"):
        run_query([{"id": "a"}, {"id": "b"}], offset=-1)


def test_a_bad_operand_is_reported_against_the_field_it_was_written_for() -> None:
    with pytest.raises(BadCondition) as raised:
        run_query([{"Stage": "x"}], where={"Stage": {"in": "Done"}})

    assert "'Stage'" in str(raised.value)


def test_desc_puts_empty_last() -> None:
    items = [{"id": str(n), "n": n} for n in (3, None, 1, 2)]

    result = run_query(items, sort="n", order="desc")

    assert [i["n"] for i in result.items] == [3, 2, 1, None]


def test_asc_puts_empty_last() -> None:
    items = [{"id": str(n), "n": n} for n in (3, None, 1, 2)]

    result = run_query(items, sort="n", order="asc")

    assert [i["n"] for i in result.items] == [1, 2, 3, None]


@pytest.mark.parametrize("order", ["asc", "desc"])
def test_an_empty_string_sorts_last_like_a_missing_value(order: str) -> None:
    items = [{"id": str(n), "t": n} for n in ("b", "", "a", None)]

    result = run_query(items, sort="t", order=order)

    expected = ["a", "b"] if order == "asc" else ["b", "a"]
    assert [i["t"] for i in result.items[:2]] == expected
    assert [i["t"] for i in result.items[2:]] in (["", None], [None, ""])


@pytest.mark.parametrize("order", ["asc", "desc"])
def test_an_empty_relation_sorts_last_like_a_missing_value(order: str) -> None:
    items = [
        {"id": "1", "rel": ["x"]},
        {"id": "2", "rel": []},
        {"id": "3", "rel": ["a"]},
    ]

    result = run_query(items, sort="rel", order=order)

    expected = ["3", "1"] if order == "asc" else ["1", "3"]
    assert [i["id"] for i in result.items] == expected + ["2"]


@pytest.mark.parametrize("operand", ["false", "true", 0, 1, None])
def test_exists_string_false_refused(operand) -> None:
    """`"false"` is truthy, so it would have meant `true` without a word."""
    with pytest.raises(BadCondition) as raised:
        run_query(ITEMS, where={"Labels": {"exists": operand}})

    assert "true or false" in str(raised.value)
    assert "'Labels'" in str(raised.value)


def test_exists_false_matches_only_empty() -> None:
    items: list[dict[str, Any]] = [
        {"id": "a", "v": None},
        {"id": "b", "v": ""},
        {"id": "c", "v": []},
        {"id": "d", "v": {}},
        {"id": "e", "v": "x"},
        {"id": "f"},
    ]

    result = run_query(items, where={"v": {"exists": False}})

    assert [i["id"] for i in result.items] == ["a", "b", "c", "d", "f"]


# --- the whole of `where` is checked before any row is looked at ---


@pytest.mark.parametrize(
    ("where", "words"),
    [
        ({"Labels": {"exists": "false"}}, "true or false"),
        ({"Labels": {"exists": 1}}, "true or false"),
        ({"Labels": {"nosuchop": 1}}, "unknown operator"),
        ({"Stage": {"in": "Done"}}, "list of values"),
        ({"Stage": {"before": "2026-01-01"}}, "date rules"),
    ],
)
@pytest.mark.parametrize("rows", [[], ITEMS])
def test_a_bad_condition_is_refused_whatever_the_rows(where, words, rows) -> None:
    with pytest.raises(BadCondition) as raised:
        run_query(rows, where=where)

    assert words in str(raised.value)


def test_a_bad_condition_behind_one_that_matches_nothing_is_still_refused() -> None:
    """`all()` stops at the first false: the second condition was never looked at."""
    where = {"Stage": "no such status", "Labels": {"exists": "false"}}

    with pytest.raises(BadCondition) as raised:
        run_query(ITEMS, where=where)

    assert "'Labels'" in str(raised.value)


def test_a_bad_operator_behind_one_that_matches_nothing_is_still_refused() -> None:
    where = {"Stage": "no such status", "Labels": {"nosuchop": 1}}

    with pytest.raises(BadCondition, match="unknown operator"):
        run_query(ITEMS, where=where)


@pytest.mark.parametrize("operator", ["before", "after"])
@pytest.mark.parametrize("operand", [20260201, None, ["2026-02-01"], True])
def test_a_date_operand_that_is_not_text_is_refused_on_rows_with_dates(operator, operand) -> None:
    """Rows with a date would otherwise be compared to a number and raise a TypeError."""
    loans = Collection(name="loans", date_fields={"target": "start"})

    with pytest.raises(BadCondition) as raised:
        run_query(DATED, where={"target": {operator: operand}}, collection=loans)

    assert "'target'" in str(raised.value)
    assert "date as text" in str(raised.value)


# --- not, not_in and any_of ------------------------------------------------------


def _ids(result) -> list[str]:
    return [i["id"] for i in result.items]


def test_not_keeps_what_differs_and_what_has_no_value_at_all() -> None:
    items = [*ITEMS, {"id": "d", "Name": "No status"}]

    assert _ids(run_query(items, where={"Stage": {"not": "Done"}})) == ["a", "b", "d"]


def test_not_on_a_list_means_does_not_contain() -> None:
    assert _ids(run_query(ITEMS, where={"Labels": {"not": "tools"}})) == ["b"]


def test_not_in_keeps_what_is_outside_the_list() -> None:
    items = [*ITEMS, {"id": "d", "Name": "No status"}]

    assert _ids(run_query(items, where={"Stage": {"not_in": ["Done", "In progress"]}})) == ["b", "d"]


def test_not_in_on_a_list_means_none_of_its_elements_is_among_them() -> None:
    assert _ids(run_query(ITEMS, where={"Labels": {"not_in": ["paper", "x"]}})) == ["a", "b"]


@pytest.mark.parametrize("operand", ["Done", None, 3])
def test_not_in_refuses_what_is_not_a_list_before_any_row(operand) -> None:
    with pytest.raises(BadCondition, match="not_in expects a list"):
        run_query([], where={"Stage": {"not_in": operand}})


def test_any_of_matches_an_item_that_satisfies_any_one_alternative() -> None:
    where = {"any_of": [{"Stage": "Done"}, {"Name": {"contains": "saw"}}]}

    assert _ids(run_query(ITEMS, where=where)) == ["a", "c"]


def test_inside_one_alternative_the_conditions_are_all_required() -> None:
    where = {"any_of": [{"Stage": "Done", "Labels": {"contains": "paper"}}, {"Stage": "Not started"}]}

    assert _ids(run_query(ITEMS, where=where)) == ["b", "c"]


def test_any_of_is_one_more_condition_beside_the_others() -> None:
    where = {"Labels": {"contains": "tools"}, "any_of": [{"Stage": "Done"}, {"Stage": "Not started"}]}

    assert _ids(run_query(ITEMS, where=where)) == ["c"]


def test_any_of_nests() -> None:
    where = {"any_of": [{"Stage": "Done"}, {"any_of": [{"Name": {"contains": "widgets"}}]}]}

    assert _ids(run_query(ITEMS, where=where)) == ["b", "c"]


@pytest.mark.parametrize(
    ("any_of", "match"),
    [
        ([], "any_of.*empty"),
        ("Stage", "any_of expects a list"),
        ({"Stage": "Done"}, "any_of expects a list"),
        (["Stage"], r"any_of\[0\].*condition"),
        ([{}], r"any_of\[0\].*empty"),
    ],
)
def test_any_of_in_a_form_that_cannot_be_read_is_refused_before_any_row(any_of, match) -> None:
    with pytest.raises(BadCondition, match=match):
        run_query([], where={"any_of": any_of})


@pytest.mark.parametrize(
    "bad",
    [{"nosuchop": 1}, {"exists": "false"}, {"in": "Done"}, {"not_in": "Done"}],
)
def test_a_bad_condition_inside_any_of_is_refused_though_an_earlier_alternative_matches(bad) -> None:
    where = {"any_of": [{"Stage": "Done"}, {"Labels": bad}]}

    for rows in (ITEMS, []):
        with pytest.raises(BadCondition, match="Labels"):
            run_query(rows, where=where)


@pytest.mark.parametrize(
    "test",
    [{"not": "2026-01-15"}, {"not_in": ["2026-01-15"]}, {"not_in": [None, "2026-01-15"]}],
)
def test_not_and_not_in_on_a_date_field_are_refused_like_eq_and_in(test) -> None:
    loans = Collection(name="loans", date_fields={"target": "start"})

    for where in ({"target": test}, {"any_of": [{"target": test}]}):
        for rows in (DATED, []):
            with pytest.raises(BadCondition, match="after.*before"):
                run_query(rows, where=where, collection=loans)


def test_not_null_on_a_date_field_asks_for_items_that_have_a_date() -> None:
    loans = Collection(name="loans", date_fields={"target": "start"})

    assert _ids(run_query(DATED, where={"target": {"not": None}}, collection=loans)) == ["a", "b"]
    assert _ids(run_query(DATED, where={"target": {"not_in": [None]}}, collection=loans)) == ["a", "b"]


def test_a_plain_value_on_a_date_field_inside_any_of_is_refused() -> None:
    loans = Collection(name="loans", date_fields={"target": "start"})

    with pytest.raises(BadCondition, match="after.*before"):
        run_query([], where={"any_of": [{"target": "2026-01-15"}]}, collection=loans)


def test_condition_fields_names_every_field_a_condition_touches() -> None:
    where = {"a": 1, "any_of": [{"b": {"not": 2}}, {"any_of": [{"c": 3}], "a": 4}]}

    assert condition_fields(where) == ["a", "b", "c"]


def test_condition_fields_does_not_trip_over_a_form_run_query_will_refuse() -> None:
    assert condition_fields({"any_of": "x"}) == []
    assert condition_fields({"any_of": ["x", {"f": 1}]}) == ["f"]


def test_in_on_a_list_means_at_least_one_element_is_among_the_values() -> None:
    assert _ids(run_query(ITEMS, where={"Labels": {"in": ["paper", "x"]}})) == ["c"]
    assert _ids(run_query(ITEMS, where={"Labels": {"in": ["tools", "paper"]}})) == ["a", "c"]
    assert _ids(run_query(ITEMS, where={"Labels": {"in": ["x"]}})) == []


def test_in_and_not_in_split_a_list_field_between_them() -> None:
    wanted = ["paper", "x"]
    inside = _ids(run_query(ITEMS, where={"Labels": {"in": wanted}}))
    outside = _ids(run_query(ITEMS, where={"Labels": {"not_in": wanted}}))

    assert sorted(inside + outside) == ["a", "b", "c"]
    assert not set(inside) & set(outside)


def test_in_on_a_nested_list_looks_at_the_leaves() -> None:
    items = [{"id": "n", "Labels": [["deep"], "shallow"]}]

    assert _ids(run_query(items, where={"Labels": {"in": ["deep"]}})) == ["n"]


def test_in_on_a_list_still_matches_a_list_that_is_itself_among_the_values() -> None:
    assert _ids(run_query(ITEMS, where={"Labels": {"in": [["paper", "tools"]]}})) == ["c"]
    assert _ids(run_query(ITEMS, where={"Labels": {"in": [[]]}})) == ["b"]


# --- a lone value on a field that holds a list ----------------------------------


@pytest.mark.parametrize("test", ["tools", {"eq": "tools"}])
def test_a_lone_value_on_a_list_field_is_refused_with_contains_to_use(test) -> None:
    with pytest.raises(BadCondition, match="Labels.*contains"):
        run_query(ITEMS, where={"Labels": test})


def test_null_on_a_list_field_is_refused_with_exists_to_use() -> None:
    with pytest.raises(BadCondition, match="Labels.*exists"):
        run_query(ITEMS, where={"Labels": None})


def test_a_lone_value_on_a_list_field_is_refused_inside_any_of_and_behind_a_failing_condition() -> None:
    with pytest.raises(BadCondition, match="Labels.*contains"):
        run_query(ITEMS, where={"any_of": [{"Labels": "tools"}, {"Stage": "Done"}]})
    with pytest.raises(BadCondition, match="Labels.*contains"):
        run_query(ITEMS, where={"Stage": "no such status", "Labels": "tools"})


def test_a_list_against_a_list_field_and_contains_and_exists_still_answer() -> None:
    assert [i["id"] for i in run_query(ITEMS, where={"Labels": ["tools"]}).items] == ["a"]
    assert [i["id"] for i in run_query(ITEMS, where={"Labels": {"contains": "paper"}}).items] == ["c"]
    assert [i["id"] for i in run_query(ITEMS, where={"Labels": {"exists": False}}).items] == ["b"]


def test_a_lone_value_on_a_field_holding_no_list_is_not_refused() -> None:
    assert run_query(ITEMS, where={"Name": "Fold the paper"}).count == 1
    assert run_query([], where={"Labels": "tools"}).count == 0


class _CountingText(str):
    """An operand that counts how often it is casefolded."""

    folds = 0

    def casefold(self) -> str:
        type(self).folds += 1
        return super().casefold()


def test_a_long_contains_operand_is_folded_once_per_query_not_once_per_item() -> None:
    items = [{"id": str(n), "Name": f"Item {n} of the long list"} for n in range(500)]
    operand = _CountingText("OF THE LONG " * 50)
    where = {"Name": {"contains": operand}}
    _CountingText.folds = 0

    first = run_query(items, where=where)
    after_one = _CountingText.folds
    again = run_query(items, where=where)

    assert first.count == again.count == 0
    assert after_one == 1
    assert _CountingText.folds == 2  # one per query: nothing outlives it
    assert type(where["Name"]["contains"]) is _CountingText  # the caller's condition is as sent


def test_the_query_module_keeps_no_cache_of_operands() -> None:
    import trove.query as module

    assert not [name for name, value in vars(module).items() if hasattr(value, "cache_info")]


def test_an_operand_inside_any_of_is_folded_once_per_query_too() -> None:
    items = [{"id": str(n), "Name": f"Item {n} of the long list"} for n in range(500)]
    operand = _CountingText("OF THE LONG")
    where: dict[str, Any] = {
        "any_of": [{"Name": {"contains": operand}}, {"Name": {"contains": "nothing"}}]}
    _CountingText.folds = 0

    result = run_query(items, where=where)

    assert result.count == 500
    assert _CountingText.folds == 1
    assert type(where["any_of"][0]["Name"]["contains"]) is _CountingText


# --- true is not 1, nor false 0 ------------------------------------------------------

MIXED: list[dict[str, Any]] = [
    {"id": "a", "Flag": True}, {"id": "b", "Flag": 1}, {"id": "c", "Flag": False},
    {"id": "d", "Flag": 0}, {"id": "e", "Flag": None},
]


@pytest.mark.parametrize("listed", [False, True], ids=["alone", "in a list"])
@pytest.mark.parametrize(("test", "found"), [
    (True, "a"), (1, "b"), (False, "c"), (0, "d"), ({"in": [True, 0]}, "ad"), ({"not": True}, "bcde"),
    ({"not_in": [1, False]}, "ade"), ({"exists": True}, "abcd"), ({"exists": False}, "e"),
], ids=str)
def test_true_and_false_are_told_from_1_and_0_where_a_field_holds_both(
    test: Any, found: str, listed: bool
) -> None:
    items: list[dict[str, Any]] = [{**item, "Flag": [] if item["Flag"] is None else [item["Flag"]]}
                                   for item in MIXED] if listed else MIXED
    if listed and not isinstance(test, dict):
        test = {"contains": test}
    kept = run_query(items, {"Flag": test}).items

    assert "".join(item["id"] for item in kept) == found
    assert all(item in items for item in kept)  # as they are: nothing of the comparing is left


def test_a_list_with_true_is_not_the_same_list_with_1() -> None:
    items: list[dict[str, Any]] = [
        {"id": "a", "Flags": [True, "x"]}, {"id": "b", "Flags": [1, "x"]},
        {"id": "c", "Flags": [[False], [2]]}, {"id": "d", "Flags": [[0], [2]]}]

    def found(test: Any) -> list[str]:
        return [item["id"] for item in run_query(items, {"Flags": test}).items]

    assert found([True, "x"]) == ["a"] and found([1, "x"]) == ["b"]
    assert found({"not": [[False], [2]]}) == ["a", "b", "d"]
    assert found({"in": [[[0], [2]], [True, "x"]]}) == ["a", "d"]
