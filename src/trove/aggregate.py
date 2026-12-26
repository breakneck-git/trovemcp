"""Grouping a whole collection into an answer.

The shape of a corpus is a property of all of it at once, not of a page of results,
and it collapses into a handful of rows that an agent can actually read.
"""

from __future__ import annotations

import itertools
import statistics
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from trove.config import Collection
from trove.domain import BUCKETS, Calendar, Reached, apart, bucket_of, date_of
from trove.errors import BadGroupBy, BadValueField, TroveError
from trove.flatten import leaves
from trove.write_base import Refused


@dataclass(frozen=True)
class AggregateResult:
    """Group totals, plus how many items went into them.

    The numbers can differ on purpose. An item belonging to several groups is
    counted in each, so group totals may exceed `item_count`; an item with
    nothing to group by belongs to no group at all, and `without_value` is
    what keeps it from vanishing from the answer.

    `unresolved` counts a third case, and it is not the second one: the field
    holds a reference and the reference leads nowhere. Merged into
    `without_value` it read as "these items have no author", when the truth
    is "these items name an author the database does not hold".

    `counted_in_several_groups` counts the items that a path put in more than one group
    of its axis (a review of a manuscript with two authors): the reason group totals exceed
    `item_count`. It is not in the answer when it is 0.

    `partly_unresolved` counts a fourth: an item that has a reference leading nowhere
    beside one that leads somewhere. It stays in the groups of the ones that lead
    somewhere, and is counted here too, so a lost link is not invisible; an item in
    `unresolved` is not counted again. It is not in the answer when it is 0.

    With two fields a group is a pair, and its key says both: `{"key": {"Imprint":
    "Greywether", "Stage": "Editing"}, "value": 3}`. An item with nothing in either field,
    or naming something the database lacks, belongs to no complete pair and is
    counted in `without_value` or `unresolved` (the latter wins when both apply).
    """

    group_by: str | list[str]
    metric: str
    item_count: int
    without_value: int
    unresolved: int
    groups: list[dict[str, Any]]
    bucket: str | None = None
    partly_unresolved: int = 0
    counted_in_several_groups: int = 0


class BadAggregate(TroveError):
    pass


METRICS = ("count", "sum", "min", "max", "avg", "median")
# The metrics of numbers: all but count.
_OF_NUMBERS = ("sum", "min", "max", "avg", "median")


def group_fields(group_by: Any) -> list[str]:
    """The fields to group by, from a name or a list of one or two distinct names."""
    if isinstance(group_by, str):
        return [group_by]
    if not isinstance(group_by, (list, tuple)):
        raise Refused("invalid_value", "group_by takes a field name or a list of field names")
    if not group_by:
        raise Refused("invalid_value", "group_by needs at least one field")
    if not all(isinstance(field, str) for field in group_by):
        raise Refused("invalid_value", "group_by takes field names, as text")
    if len(group_by) > 2:
        raise Refused("invalid_value", f"group_by takes at most two fields, got {len(group_by)}")
    if len(set(group_by)) < len(group_by):
        raise Refused("invalid_value", f"group_by names {group_by[0]} twice")
    return list(group_by)


def aggregate(
    items: list[dict[str, Any]],
    group_by: str | list[str] | tuple[str, ...],
    metric: str = "count",
    value_field: str | None = None,
    resolve: Callable[[Any], list[str]] | dict[str, Callable[[Any], list[str]]] | None = None,
    include_empty: bool = False,
    collection: Collection | None = None,
    bucket: str | None = None,
    calendar: Calendar | None = None,
) -> AggregateResult:
    """Group by one field (a name) or two (a list), and measure each group.

    `resolve` turns a relation's value into names: one function for a single
    field, or a map of field to function for several.
    """
    if metric not in METRICS:
        raise BadAggregate(f"unknown metric {metric!r}; known: {', '.join(METRICS)}")
    if metric != "count" and value_field is None:
        raise BadAggregate(f"metric {metric!r} needs a value_field to work on")
    if metric == "count" and value_field is not None:
        raise BadAggregate(
            "count counts the items of a group and takes no value_field: leave it out, or "
            f"name a metric that reads {value_field}, such as sum")
    fields = group_fields(group_by)
    cut = _check_bucket(fields, bucket, collection) if bucket is not None else None
    if metric in _OF_NUMBERS and value_field is not None:
        _check_numbers(items, metric, value_field)
    resolvers = [resolve.get(field) if isinstance(resolve, dict) else resolve for field in fields]

    # By what a group is told from the others by (`apart`): its key, and the values in it.
    buckets: dict[tuple[Any, ...], tuple[tuple[Any, ...], list[Any]]] = {}
    without_value = 0
    unresolved = 0
    partly = 0
    several = 0
    for item in items:
        axes: list[list[Any]] = []
        missing = lost = half = spread = flagged = False
        for field, resolver in zip(fields, resolvers):
            raw = _group_value(item, field, collection, bucket if field == cut else None, calendar)
            keys = _keys(raw, resolver)
            if keys == [None]:
                # A path that met a link to a page the database lacks says so itself.
                if (resolver is not None and _held(raw)) or getattr(raw, "lost", False):
                    lost = True
                else:
                    missing = True
            elif _loses_a_link(raw, resolver):
                half = True
            spread = spread or (isinstance(raw, Reached) and len(keys) > 1)
            for key in keys:
                _check_groupable(field, key, in_list=isinstance(raw, list))
                flagged = flagged or key is True or key is False
            axes.append(keys)
        unresolved += lost
        without_value += missing and not lost
        partly += half and not lost
        several += spread
        for combo in itertools.product(*axes):
            if None in combo and not include_empty:
                continue
            mark = apart(combo) if flagged else combo  # one with no true or false is itself
            group = buckets.get(mark)
            if group is None:
                group = buckets[mark] = (combo, [])
            group[1].append(_value(item, value_field))

    if cut is not None:
        # A series is read in calendar order, not by size: the cut axis first.
        first = fields.index(cut)
        ordered = sorted(buckets.values(), key=lambda b: tuple(
            _series_key(k) for k in (b[0][first], *b[0][:first], *b[0][first + 1:])
        ))
    else:
        ordered = sorted(
            buckets.values(),
            key=lambda b: (-_rank(_apply(metric, b[1])), "|".join(_label(k) for k in b[0])),
        )
    groups = [
        {
            "key": combo[0] if isinstance(group_by, str) else dict(zip(fields, combo)),
            "value": _apply(metric, values),
        }
        for combo, values in ordered
    ]
    return AggregateResult(
        group_by=group_by if isinstance(group_by, str) else fields,
        metric=metric,
        item_count=len(items),
        without_value=without_value,
        unresolved=unresolved,
        groups=groups,
        bucket=bucket,
        partly_unresolved=partly,
        counted_in_several_groups=several,
    )


def _series_key(key: Any) -> tuple[bool, str, Any]:
    """Empty last; values of one kind in their own order, kinds apart — a field that
    changed type holds a number and a text in the same column, which cannot be
    compared."""
    kind = "number" if isinstance(key, (int, float)) and not isinstance(key, bool) else type(key).__name__
    return (key is None, kind, 0 if key is None else key)


def _check_bucket(fields: list[str], bucket: Any, collection: Collection | None) -> str:
    """A bucket cuts one date; the field it cuts is the date among the fields."""
    if bucket not in BUCKETS:
        raise BadGroupBy(fields[0], f"unknown bucket {bucket!r}; known: {', '.join(BUCKETS)}")
    dates = [f for f in fields if collection is not None and f in collection.date_fields]
    if not dates:
        names = ", ".join(fields)
        raise BadGroupBy(
            fields[0],
            f"bucket {bucket} needs a date field and {names} {'is' if len(fields) == 1 else 'are'} "
            "not a date (a date property, or a time a page was created or last edited)",
        )
    if len(dates) > 1:
        raise BadGroupBy(
            dates[1],
            f"bucket {bucket} is ambiguous: {dates[0]} and {dates[1]} are both dates; "
            "group by one of them",
        )
    return dates[0]


def _check_numbers(items: list[dict[str, Any]], metric: str, value_field: str) -> None:
    """A metric of numbers over text or a date would be a silent 0 (sum) or null;
    refuse it before grouping."""
    for item in items:
        value = item.get(value_field)
        if value in (None, "", []):
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise BadValueField(
                value_field,
                f"{metric} needs a number and {value_field} holds {type(value).__name__} "
                f"({str(value)[:30]!r})",
            )


def _group_value(
    item: dict[str, Any],
    group_by: str,
    collection: Collection | None,
    bucket: str | None = None,
    calendar: Calendar | None = None,
) -> Any:
    """What an item is grouped by: for a date field the date itself as text,
    read by the rule the collection declares, as `query` orders and filters it —
    or, with a bucket, the bucket of the calendar that date falls in.

    A stored date is an object, which cannot be a group key; an empty one is
    an item with no value, like any other empty field.
    """
    if collection is not None and group_by in collection.date_fields:
        if group_by in collection.joined:
            # A date at the end of a path: one date per page the path reaches.
            reached = item.get(group_by)
            if reached is None:
                reached = Reached()
            held = [d for d in reached if isinstance(d, str)]
            days = [bucket_of(d, bucket, calendar) if bucket else d for d in held]
            return Reached(
                list(dict.fromkeys(day for day in days if day is not None)),
                lost=getattr(reached, "lost", False),
            )
        stored = date_of(item, group_by, collection)
        if bucket and stored is not None:
            return bucket_of(stored, bucket, calendar)
        return None if bucket else stored
    return item.get(group_by)


def _check_groupable(group_by: str, key: Any, in_list: bool) -> None:
    """BadCondition for a value that cannot be a group, rather than a TypeError.

    A date object is here from a field that is no date by the schema: a formula or a
    rollup, or a column turned into another type whose page is not read again yet.
    """
    if isinstance(key, dict) and "start" in key and not in_list:
        raise BadGroupBy(
            group_by,
            "the field holds a date but is not a date property; it cannot be grouped by",
        )
    if isinstance(key, (dict, list)):
        raise BadGroupBy(group_by, "the field's value is composite; it cannot be grouped by")


def _loses_a_link(raw: Any, resolve: Callable[[Any], list[str]] | None) -> bool:
    """Whether a value that leads somewhere also holds a reference that leads nowhere:
    a path says so itself, a relation is asked about each of its ids."""
    if getattr(raw, "lost", False):
        return True
    if resolve is None:
        return False
    held = list(dict.fromkeys(_held(raw)))
    return len(held) > 1 and any(not resolve(leaf) for leaf in held)


def _held(value: Any) -> list[Any]:
    """The references a field holds, however deeply nested; none for one left empty."""
    return [leaf for leaf in leaves(value) if leaf not in ("", None)]


def _keys(value: Any, resolve: Callable[[Any], list[str]] | None) -> list[Any]:
    """Which groups one item belongs to.

    A relation holds several ids, so an item can land in several groups, in each
    once: a rollup gives the same value for each page it reads it from. An
    item with nothing there belongs to the group of items with nothing there; an
    empty text is nothing, in a list too. At the end of a path it is something: the
    page a relation there leads to, which has no title (join.py leaves out the texts).
    """
    if resolve is not None:
        names: list[Any] = resolve(value)
        return names or [None]
    if isinstance(value, list):
        once: list[Any] = []
        compared: list[Any] = []  # not a dict's keys: a composite value is refused after
        for one in value:
            one = None if one == "" and not isinstance(value, Reached) else one
            mark = one if isinstance(one, str) else apart(one)  # a text is no true or false
            if mark not in compared:
                compared.append(mark)
                once.append(one)
        return once or [None]
    return [None if value == "" else value]


def _value(item: dict[str, Any], value_field: str | None) -> Any:
    return item.get(value_field) if value_field else 1


def _apply(metric: str, values: list[Any]) -> Any:
    numbers = [v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if metric == "count":
        return len(values)
    if metric == "sum":
        return sum(numbers)
    if metric == "min":
        return min(numbers) if numbers else None
    if metric == "max":
        return max(numbers) if numbers else None
    if metric == "avg":
        return sum(numbers) / len(numbers) if numbers else None
    if metric == "median":
        return statistics.median(numbers) if numbers else None
    raise BadAggregate(f"unknown metric {metric!r}; known: {', '.join(METRICS)}")


def _rank(value: Any) -> float:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _label(key: Any) -> str:
    return "" if key is None else str(key)
