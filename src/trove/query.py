"""Selecting from a collection.

Plain functions over lists of dictionaries: nothing here knows about files,
configuration or the protocol, which is what makes it cheap to test and cheap
to reason about.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Self

from trove.config import Collection
from trove.domain import (
    DATE_FORMS,
    Calendar,
    Reached,
    Reading,
    compare_date,
    date_of,
    instant_of,
    resolve_bound,
)
from trove.errors import BadCondition
from trove.schema_map import BODY
from trove.settings import canonical_id, canonical_or_same
from trove.write_base import (
    Refused,
)
from trove.write_values import (
    page_id_of,
)

__all__ = [
    "BODY_TEXT_MAX", "QueryResult", "body_texts", "condition_fields", "names_no_id",
    "range_on", "refuse_mistyped", "run_query", "undetermined_fields", "with_bodies", "with_linked_ids", "with_page_ids",
]

# The one key of a condition that is not a field: a list of conditions, any one of
# which is enough. A field of this name is shadowed by it.
ANY_OF = "any_of"


@dataclass(frozen=True)
class QueryResult:
    """What matched, and how much of it was handed back."""

    count: int
    items: list[dict[str, Any]]

    @property
    def returned(self) -> int:
        return len(self.items)


def run_query(
    items: list[dict[str, Any]],
    where: dict[str, Any] | None = None,
    fields: list[str] | None = None,
    sort: str | None = None,
    order: str = "asc",
    limit: int | None = None,
    offset: int = 0,
    collection: Collection | None = None,
    calendar: Calendar | None = None,
) -> QueryResult:
    if order not in ("asc", "desc"):
        raise BadCondition("order", f"expected asc or desc, got {order!r}")
    # Python would read either of these from the end of the list and answer
    # something plausible; the caller asked for something else entirely.
    if limit is not None and limit < 0:
        raise BadCondition("limit", f"cannot be negative, got {limit}")
    if offset < 0:
        raise BadCondition("offset", f"cannot be negative, got {offset}")
    # Every condition is looked at before any row: `all()` stops at the first one
    # that fails, so a bad one behind it — or no rows at all — would pass unseen.
    _validate(where or {}, collection, calendar)
    _refuse_on_rows(items, where or {}, collection)
    folded_where = _folding(where or {})
    matched = [item for item in items if _matches(item, folded_where, collection, calendar)]
    if sort:
        matched = _sorted(matched, sort, order, collection, calendar)
    count = len(matched)

    window = matched[offset:] if offset else matched
    if limit is not None:
        window = window[:limit]
    if fields is not None:
        window = [_project(item, fields) for item in window]
    return QueryResult(count=count, items=window)


# The least text a condition on the body looks for: the index of bodies
# (`body_search`) finds three characters and more, which make one trigram.
BODY_MIN_TEXT = 3
# The most: the index reads a text as a phrase of all its trigrams, one lookup
# each, in every collection searched, so the time of a search grows with the
# length of its text.
BODY_TEXT_MAX = 256


def body_texts(where: dict[str, Any], parameter: str | None = None) -> list[str]:
    """The texts the condition looks for in page bodies, `any_of` alternatives
    included, once each; BadCondition for a test on the body that is not
    `{"contains": text}`, Refused `invalid_value` for a text shorter than
    BODY_MIN_TEXT or longer than BODY_TEXT_MAX. A form `run_query` refuses
    otherwise is skipped: refusing it is its job. `parameter` is the name the
    caller gave the text under, when it did not write the condition itself."""
    found: list[str] = []
    _collect_texts(where, found, parameter)
    return found


def _collect_texts(where: Any, found: list[str], parameter: str | None) -> None:
    if not isinstance(where, dict):
        return
    for key, test in where.items():
        if key == ANY_OF:
            for alternative in test if isinstance(test, list) else ():
                _collect_texts(alternative, found, parameter)
        elif key == BODY:
            text = _body_text(test, parameter)
            if text not in found:
                found.append(text)


def _body_text(test: Any, parameter: str | None = None) -> str:
    if not isinstance(test, dict) or set(test) != {"contains"}:
        raise BadCondition(
            BODY,
            "body is the page body; only contains is accepted, "
            f"got {json.dumps(test, default=str)}",
        )
    text = test["contains"]
    if not isinstance(text, str):
        raise BadCondition(BODY, f"contains expects text, got {type(text).__name__}")
    if not BODY_MIN_TEXT <= len(text) <= BODY_TEXT_MAX:
        raise Refused("invalid_value", f"a body is searched for {BODY_MIN_TEXT} to "
                                       f"{BODY_TEXT_MAX} characters, "
                                       + (f"{parameter!r} has {len(text)}" if parameter
                                          else f"got {len(text)}"))
    return text


def with_bodies(where: object, found: dict[str, frozenset[str]]) -> Any:
    """The condition with each test on the body made a test on the id: the ids
    of the pages whose body holds the text, `found` by text (`body_texts`). The
    rest of each condition stays as it was, an `any_of` beside it with it."""
    if not isinstance(where, dict):
        return where
    out: dict[str, Any] = {}
    for key, test in where.items():
        if key == ANY_OF and isinstance(test, list):
            out[key] = [with_bodies(alternative, found) for alternative in test]
        elif key != BODY:
            out[key] = test
    if BODY not in where:
        return out
    # As an alternative of its own, so an `id` or `any_of` of the condition stays.
    on_id: dict[str, Any] = {"id": {"in": set(found[_body_text(where[BODY])])}}
    if ANY_OF in out:
        on_id[ANY_OF] = out.pop(ANY_OF)
    return {**out, ANY_OF: [on_id]}


def with_page_ids(where: Any) -> Any:
    """The condition with every id it compares `id` with spelled as the database
    holds it (`canonical_id`: the forms `read_body` takes), `any_of` alternatives
    included; Refused `invalid_value` for a value that is no id, which would
    match nothing or, negated, everything: a list where one id is compared is such
    a value. A copy. An unknown operator, and an `in` or `not_in` without a list,
    are left as they are for `run_query` to refuse."""
    return _on_field(where, "id", _id_test)


def with_linked_ids(
    where: Any, field: str, lists_as_written: bool = False
) -> tuple[Any, dict[str, list[str]]]:
    """For a field that holds ids of pages, a relation or a path ending in one:
    the condition, and `{id as the database holds it: the other spellings of it
    the condition compares the field with}`. Such a spelling stays in the
    condition, as the text may be the title of a page as well: the caller puts it
    beside the id it names. A list compared whole holds ids only, so there it is
    spelled as the database holds it; `lists_as_written` leaves it for a field whose
    list may be of titles (`_whole` spells it where it reads ids)."""
    others: dict[str, dict[str, None]] = {}

    def noted(value: Any) -> Any:
        if isinstance(value, list):
            return value if lists_as_written else _as_ids(value)
        found = canonical_id(value) if isinstance(value, str) else None
        if found is not None and found != value:
            others.setdefault(found, {})[value] = None
        return value

    def test_of(test: Any) -> Any:
        if not isinstance(test, dict):
            return noted(test)
        out = dict(test)
        for operator, operand in test.items():
            if operator in ("eq", "not", "contains"):
                out[operator] = noted(operand)
            elif operator in ("in", "not_in") and isinstance(operand, list):
                out[operator] = [noted(each) for each in operand]
        return out

    where = _on_field(where, field, test_of)
    return where, {found: list(spelled) for found, spelled in others.items()}


def _as_ids(values: list[Any]) -> list[Any]:
    """Every id among `values` spelled as the database holds it."""
    return [canonical_or_same(each) if isinstance(each, str) else each for each in values]


def _on_field(where: Any, field: str, change: Callable[[Any], Any]) -> Any:
    """A copy of the condition with `change` made to every test of `field`,
    `any_of` alternatives included."""
    if isinstance(where, list):
        return [_on_field(alternative, field, change) for alternative in where]
    if not isinstance(where, dict):
        return where
    out = dict(where)
    if ANY_OF in out:
        out[ANY_OF] = _on_field(out[ANY_OF], field, change)
    if field in out:
        out[field] = change(out[field])
    return out


def _id_test(test: Any) -> Any:
    if not isinstance(test, dict):
        return _page_id(test, several="in")
    out = dict(test)
    for operator, operand in test.items():
        if operator in ("eq", "not"):
            out[operator] = _page_id(operand, several="in" if operator == "eq" else "not_in")
        elif operator in ("in", "not_in") and isinstance(operand, (list, tuple, set)):
            out[operator] = type(operand)(_page_id(each) for each in operand)
    return out


def _page_id(value: Any, several: str | None = None) -> str:
    """`value` as the database spells the id (`page_id_of`); `several` is the
    operator that takes a list, named when a list was given for the one id."""
    if several and isinstance(value, list):
        return page_id_of(value, f'{value!r} is not a page id; for several ids use '
                                 f'{{"{several}": [...]}}')
    return page_id_of(value)


def condition_fields(where: dict[str, Any]) -> list[str]:
    """Every field a condition names, `any_of` alternatives included, once each.

    What looks at fields rather than at rows (the schema check, the type check, the
    report of a cut field) must see the ones inside an alternative too, or a
    condition moved into `any_of` would slip past all three. A form `run_query`
    refuses is skipped here: refusing it is not this function's job.
    """
    found: list[str] = []
    _collect_fields(where, found)
    return found


def _collect_fields(where: Any, found: list[str]) -> None:
    if not isinstance(where, dict):
        return
    for key, test in where.items():
        if key == ANY_OF:
            for alternative in test if isinstance(test, list) else ():
                _collect_fields(alternative, found)
        elif key not in found:
            found.append(key)


def range_on(where: Any, field: str) -> str | None:
    """The first date operator the condition compares `field` with, `any_of`
    alternatives included; None when there is none."""
    return next((operator for test in _tests_of(where, field) if isinstance(test, dict)
                 for operator in test if operator in _DATE_OPERATORS), None)


# What a field of each of these types is compared with, null aside: Python takes True for
# 1, and a value of any other type equals none, which looks like no such items.
_TAKES: dict[str, tuple[Callable[[Any], bool], str]] = {
    "number": (lambda v: isinstance(v, (int, float)) and not isinstance(v, bool), "a number"),
    "checkbox": (lambda v: isinstance(v, bool), "true or false"),
}


def refuse_mistyped(where: Any, field: str, kind: str | None, reached: bool) -> None:
    """BadCondition when the condition compares `field`, of the type `kind` in Notion,
    with a value of another type, or asks a part of a number or a checkbox. `reached`
    is for the end of a path: a set of values, which a list is compared with and
    `contains` asks for one of. An `in` or `not_in` without a list, and an operator
    unknown, are left for `run_query` to refuse."""
    if kind not in _TAKES:
        return
    fits, takes = _TAKES[kind]
    for test in _tests_of(where, field):
        for operator, operand in (test if isinstance(test, dict) else {"eq": test}).items():
            if operator == "contains" and not reached:
                raise BadCondition(
                    field,
                    f"{field} is of type {kind}, and contains looks for a part of a text; "
                    f"compare it with {takes}",
                )
            if operator in ("in", "not_in"):
                values = operand if isinstance(operand, (list, tuple, set)) else ()
            else:
                values = [operand] if operator in ("eq", "not", "contains") else ()
            for value in _leaves(list(values)) if reached else values:
                if value is not None and not fits(value):
                    raise BadCondition(
                        field, f"{field} is of type {kind} and takes {takes}, not {repr(value)[:60]}"
                    )


def names_no_id(where: Any, field: str) -> bool:
    """Whether the condition compares `field` with anything but page ids and null,
    `any_of` alternatives included: a name, where the field holds ids. An `in` or `not_in`
    without a list is left for `run_query` to refuse."""
    for test in _tests_of(where, field):
        operands = [test] if not isinstance(test, dict) else [
            operand for operator, operand in test.items()
            if operator in ("eq", "not", "contains")
            or (operator in ("in", "not_in") and isinstance(operand, list))
        ]
        if any(leaf is not None and not (isinstance(leaf, str) and canonical_id(leaf))
               for leaf in _leaves(operands)):
            return True
    return False


def _tests_of(where: Any, field: str) -> Iterator[Any]:
    """Every test the condition makes of `field`, `any_of` alternatives included."""
    if not isinstance(where, dict):
        return
    if field in where:
        yield where[field]
    alternatives = where.get(ANY_OF)
    for alternative in alternatives if isinstance(alternatives, list) else ():
        yield from _tests_of(alternative, field)


def _validate(
    where: dict[str, Any], collection: Collection | None, calendar: Calendar | None
) -> None:
    """Refuse a condition the operators cannot read, whatever the rows are."""
    for field, test in where.items():
        if field == ANY_OF:
            _validate_any_of(test, collection, calendar)
            continue
        # A stored date is an object, which no plain value equals nor contains: the
        # answer would be silently empty, and a start with a time would still miss.
        on_date = collection is not None and bool(collection.date_fields.get(field))
        if not isinstance(test, dict):
            if on_date and test is not None:
                _refuse_on_date(field, "equality")
            continue
        if not test:
            raise BadCondition(
                field,
                'an empty test would match every item; use {"exists": true} to ask whether '
                "there is a value, or leave the field out",
            )
        for operator, operand in test.items():
            if operator in _DATE_OPERATORS:
                if collection is None:
                    raise BadCondition(field, f"{operator} needs the collection's date rules")
                if not isinstance(operand, str):
                    raise BadCondition(
                        field, f"{operator} expects a date as text, got {operand!r}"
                    )
                _bound(field, operator, operand, calendar)
            elif operator not in _OPERATORS:
                raise BadCondition(
                    field, f"unknown operator {operator!r}; known: {_known()}"
                )
            elif operator == "exists":
                _exists(field, None, operand)
            elif operator == "in":
                _in(field, None, operand)
            elif operator == "not_in":
                _not_in(field, None, operand)
            elif operator == "contains" and operand == "":
                raise BadCondition(
                    field,
                    'contains "" says nothing to look for; use {"exists": true} to ask '
                    "whether there is a value",
                )
            if on_date and _cannot_select_by_date(operator, operand):
                _refuse_on_date(field, f"{operator!r}")


def _validate_any_of(
    operand: Any, collection: Collection | None, calendar: Calendar | None
) -> None:
    if not isinstance(operand, list):
        raise BadCondition(
            ANY_OF, f"{ANY_OF} expects a list of conditions, got {type(operand).__name__}"
        )
    if not operand:
        raise BadCondition(ANY_OF, f"{ANY_OF} is empty: no alternative, so nothing can match")
    for index, alternative in enumerate(operand):
        if not isinstance(alternative, dict):
            raise BadCondition(
                ANY_OF,
                f"{ANY_OF}[{index}] must be a condition, a map of field to test, "
                f"got {type(alternative).__name__}",
            )
        if not alternative:
            raise BadCondition(
                ANY_OF, f"{ANY_OF}[{index}] is empty: it would match every item"
            )
        _validate(alternative, collection, calendar)


def _refuse_on_rows(
    items: list[dict[str, Any]], where: dict[str, Any], collection: Collection | None
) -> None:
    """Refuse a test that a value the field holds cannot be put to: the answer would
    pass that item by, and look like "no such items".

    Like the date check this looks at every condition, `any_of` alternatives included,
    before any row is matched; it needs the rows, since only they say what a field holds.
    """
    for field, test in where.items():
        if field == ANY_OF:
            for alternative in test:
                _refuse_on_rows(items, alternative, collection)
            continue
        _refuse_lone_on_list(items, field, test, collection)
        _refuse_range_on_composite(items, field, test, collection)


def _refuse_lone_on_list(
    items: list[dict[str, Any]], field: str, test: Any, collection: Collection | None
) -> None:
    """Refuse a lone value (bare or `eq`) on a field that holds a list in any row: a
    list is never equal to one."""
    lone = test.get("eq", _NO_EQ) if isinstance(test, dict) else test
    if isinstance(lone, (list, dict)) or lone is _NO_EQ or _named(field, collection):
        return
    if _lists_in(items, field):
        hint = (
            '{"exists": false}' if lone in (None, "")
            else f'{{"contains": {json.dumps(lone)}}}'
        )
        raise BadCondition(
            field,
            f"{field} holds a list, which no lone value equals, so this would match "
            f"nothing. Use {hint} to ask whether it "
            f"{'is empty' if lone in (None, '') else 'includes it'}",
        )


def _refuse_range_on_composite(
    items: list[dict[str, Any]], field: str, test: Any, collection: Collection | None
) -> None:
    """Refuse a date operator on a field that is no date and holds an object or a list
    in any row, such as a date a formula or a rollup gives: `date_of` reads none there."""
    operator = range_on({field: test}, field)
    if operator is None or collection is None or field in collection.date_fields:
        return
    if any(isinstance(item.get(field), (dict, list)) for item in items):
        raise BadCondition(
            field,
            f"{field} is not a date property and on some pages holds an object or a list, "
            f"which {operator} cannot compare. A date that a formula or a rollup gives is not compared: "
            "compare the date property it is made from",
        )


_NO_EQ = object()


def _lists_in(items: list[dict[str, Any]], field: str) -> bool:
    return any(isinstance(item.get(field), list) for item in items)


def _cannot_select_by_date(operator: str, operand: Any) -> bool:
    """Operators that answer the same for every date: nothing (eq, in, contains) or
    everything (not, not_in) — either way the caller asked for a date and got none."""
    if operator in ("eq", "not"):
        return operand is not None
    if operator in ("in", "not_in"):
        return any(element is not None for element in operand)
    return operator == "contains"


def _refuse_on_date(field: str, what: str) -> None:
    raise BadCondition(
        field,
        f"{field} is a date; {what} on it does not select by date. "
        'Use {"after": "<date>"} and {"before": "<date>"} (or on_or_after, '
        'on_or_before) for a range, or null for items with no date',
    )


def _matches(
    item: dict[str, Any],
    where: dict[str, Any],
    collection: Collection | None,
    calendar: Calendar | None,
) -> bool:
    return all(
        _matches_one(item, field, test, collection, calendar) for field, test in where.items()
    )


def _matches_one(
    item: dict[str, Any],
    field: str,
    test: Any,
    collection: Collection | None,
    calendar: Calendar | None,
) -> bool:
    if field == ANY_OF:
        return any(_matches(item, alternative, collection, calendar) for alternative in test)
    value = item.get(field)
    named = _named(field, collection)
    if not isinstance(test, dict):
        return _same(value, test, named)

    for operator, operand in test.items():
        if operator in _DATE_OPERATORS:
            if not _compare_date(item, field, operator, operand, collection, calendar):
                return False
            continue
        check = _OPERATORS.get(operator)
        if check is None:
            raise BadCondition(field, f"unknown operator {operator!r}; known: {_known()}")
        if operator == "eq":
            if not _same(value, operand, named):
                return False
        elif not check(field, value, operand):
            return False
    return True


def undetermined_fields(
    item: dict[str, Any],
    where: dict[str, Any],
    collection: Collection | None = None,
    calendar: Calendar | None = None,
) -> list[str]:
    """For an item that satisfies `where`: the fields whose `not` or `not_in` it passed
    though a page a link leads to is unknown, so that it might not pass if the page were
    held. Empty when what is known is enough, as when any one alternative of `any_of`
    that the item satisfies needs no unknown page."""
    found: list[str] = []
    for field, test in where.items():
        if field == ANY_OF:
            doubts = [
                undetermined_fields(item, alternative, collection, calendar)
                for alternative in test
                if _matches(item, alternative, collection, calendar)
            ]
            if all(doubts):
                found.extend(name for each in doubts for name in each)
        elif isinstance(test, dict):
            negated = [test["not"]] if "not" in test else []
            negated.extend(test.get("not_in", ()))
            if any(_could_be(item.get(field), operand) for operand in negated):
                found.append(field)
    return list(dict.fromkeys(found))


def _could_be(value: Any, operand: Any) -> bool:
    """Whether a page `value` lacks could turn out to be what `operand` names."""
    if not isinstance(value, (Reading, Reached)) or not value.lost:
        return False
    # A path that does not end in a relation (`Reached`) has no empty value to find: it
    # leaves them out, and no id is empty. A relation's title may be.
    if operand == "" and isinstance(value, Reached):
        return False
    if value.ids_known:
        # The ids are all known; the title of a missing page is not. A list at the end of
        # a path may be of titles, so there anything but ids in it is in doubt.
        if isinstance(operand, list) and getattr(value, "untitled", None) is not None:
            return any(_may_be_title(each) for each in operand)
        return _may_be_title(operand)
    # Neither a path nor a title is ever null, so `not` null answers the same whatever is there.
    return operand is not None


def _may_be_title(operand: Any) -> bool:
    """Whether `operand` is anything but an id spelled as the database holds it."""
    return isinstance(operand, str) and canonical_id(operand) != operand


def _named(field: str, collection: Collection | None) -> bool:
    """A field whose list is read by what is in it: a relation (its ids and, followed, the
    titles of its pages, join.py) or the values of a path. A lone value on one means "is one
    of them", where on any other list it is refused (`_refuse_lone_on_list`)."""
    return collection is not None and (field in collection.relations or field in collection.joined)


def _same(value: Any, operand: Any, named: bool) -> bool:
    if named and isinstance(value, list) and not isinstance(operand, (list, dict)):
        return _is_empty(value) if operand is None else operand in _leaves(value)
    return _whole(value, operand)


def _whole(value: Any, operand: Any) -> bool:
    """The value compared whole, in order: as the database holds it, or, a list at the
    end of a path through relations, also by the titles there (`Reading.untitled`)."""
    if operand is None:
        # Null is no value, on text as on any field: an empty title is "", not null. Of a
        # `Reading` it is asked flat, as `exists` is: a rollup of relations that hold no page
        # is stored as a list for each, `[[]]`.
        return _is_empty(value)
    stored = _stored(value)
    untitled = getattr(value, "untitled", None)
    if untitled is None or not isinstance(operand, list):
        return stored == operand
    ids, titles = _as_ids(operand), len(value.texts)
    # The titles as written, or spelled as ids, which is how every list was read before.
    named = value.texts in (operand[:titles], ids[:titles]) and ids[titles:] == untitled
    return stored == ids or named


def _whole_among(value: Any, operands: Any) -> bool:
    """Whether any of `operands` is the value compared whole. An operand may hold many
    values and the items be many, so they are tried one by one only where `_whole` can
    answer otherwise than `==`: for lists, at the end of a path."""
    if getattr(value, "untitled", None) is None:
        return _stored(value) in operands
    return list in map(type, operands) and any(
        _whole(value, each) for each in operands if isinstance(each, list)
    )


def _stored(value: Any) -> Any:
    """The value as the database holds it."""
    return value.stored if isinstance(value, (Reading, Reached)) else value


_DATE_OPERATORS = ("before", "after", "on_or_before", "on_or_after")
# What a comparison of the stored date with the bound (-1, 0, 1) must be.
_ALLOWED = {
    "before": (-1,),
    "after": (1,),
    "on_or_before": (-1, 0),
    "on_or_after": (0, 1),
}


def _compare_date(
    item: dict[str, Any],
    field: str,
    operator: str,
    operand: str,
    collection: Collection | None,
    calendar: Calendar | None,
) -> bool:
    """Compare a stored date with a bound, as days or as instants (`compare_date`).

    An item with no date is outside every range rather than at one end of it:
    "no deadline" is not "a deadline in the distant past".
    """
    if collection is None:
        raise BadCondition(field, f"{operator} needs the collection's date rules")
    stored = date_of(item, field, collection)
    if stored is None:
        return False
    bound = _bound(field, operator, operand, calendar)
    return compare_date(stored, bound, calendar) in _ALLOWED[operator]


def _bound(
    field: str, operator: str, operand: str, calendar: Calendar | None
) -> date | datetime:
    """What a date operand stands for, or the reason it cannot be one.

    A day count too large for any calendar overflows `timedelta` or `date`; left to
    surface it would be a crash with no word of the condition.
    """
    try:
        bound = resolve_bound(operand, calendar)
    except (OverflowError, ValueError):
        raise BadCondition(
            field, f"{operator} {operand[:40]!r} is outside the calendar: no such day"
        ) from None
    if bound is None:
        raise BadCondition(field, _unreadable_bound(operator, operand, calendar))
    return bound


def _unreadable_bound(operator: str, operand: str, calendar: Calendar | None) -> str:
    note = "" if calendar else " (a day word needs today's date, which this query has none of)"
    return f"{operator} cannot read {operand!r}{note}; it takes {DATE_FORMS}"


def _contains(field: str, value: Any, operand: Any) -> bool:
    """Substring for text, membership for a list — including a nested one. A list read
    through a relation (join.py) also names the texts a part of which is enough."""
    if isinstance(value, str) and isinstance(operand, str):
        folded = operand.folded if isinstance(operand, _Folded) else operand.casefold()
        return folded in value.casefold()
    if isinstance(value, list):
        if operand in _leaves(value):
            return True
        return any(_contains(field, text, operand) for text in getattr(value, "texts", ()))
    return False


class _Folded(str):
    """A `contains` operand with its casefold, made once for the query: it is
    equal to the text it was made from, and travels in the condition beside it."""

    folded: str

    def __new__(cls, text: str) -> Self:
        made = super().__new__(cls, text)
        made.folded = text.casefold()
        return made


def _folding(where: Any) -> Any:
    """`where` with the text of every `contains` folded once, `any_of`
    alternatives included; a copy, the caller's condition is left as it is. An
    operand may be long and the items many."""
    if isinstance(where, list):
        return [_folding(part) for part in where]
    if not isinstance(where, dict):
        return where
    return {
        key: _folded_test(test) if key != ANY_OF else _folding(test)
        for key, test in where.items()
    }


def _folded_test(test: Any) -> Any:
    if not isinstance(test, dict):
        return test
    return {
        operator: _Folded(operand)
        if operator == "contains" and isinstance(operand, str) else operand
        for operator, operand in test.items()
    }


def _leaves(value: Any) -> list[Any]:
    if isinstance(value, list):
        return [leaf for element in value for leaf in _leaves(element)]
    return [value]


def _is_empty(value: Any) -> bool:
    """What `exists` and `sort` both call "no value"."""
    return value in (None, "", [], {})


def _exists(field: str, value: Any, operand: Any) -> bool:
    # "false" is truthy, so anything but a real bool would answer the opposite
    # of what was asked.
    if not isinstance(operand, bool):
        raise BadCondition(
            field, f"exists expects true or false, got {operand!r}"
        )
    return (not _is_empty(value)) is operand


def _not(field: str, value: Any, operand: Any) -> bool:
    """The opposite of `eq`: for a list, "no element is this value". It is not the
    opposite of `contains`, which on a relation or a path also takes a part of a title.

    Without the list rule a list would always differ from a lone value, and the filter
    would keep every item. An item with no value differs from anything but null.
    """
    if operand is None:
        return not _whole(value, operand)
    if isinstance(value, list) and not isinstance(operand, list):
        return operand not in _leaves(value)
    return not _whole(value, operand)


def _require_list(field: str, operator: str, operand: Any) -> None:
    if not isinstance(operand, (list, tuple, set)):
        raise BadCondition(
            field, f"{operator} expects a list of values, got {type(operand).__name__}"
        )


def _not_in(field: str, value: Any, operand: Any) -> bool:
    """The opposite of `in`: neither the value, nor, of a list, any element is among them."""
    _require_list(field, "not_in", operand)
    return not _in(field, value, operand)


def _in(field: str, value: Any, operand: Any) -> bool:
    """Membership in a list of alternatives.

    A bare string here would make `in` mean substring, which is `contains` —
    two operators doing the same thing under different names is how a filter
    comes back with the wrong rows and no complaint.

    For a list field one element among the alternatives is enough: a list is never
    equal to a lone value, so comparing the list itself alone would answer nothing,
    silently. An alternative that is a list is compared with the value whole. Null
    among them is no value, as it is alone.
    """
    _require_list(field, "in", operand)
    if None in operand and _whole(value, None):
        return True
    if isinstance(value, list):
        return _whole_among(value, operand) or any(
            leaf is not None and leaf in operand for leaf in _leaves(value)
        )
    return value in operand


# Every operator is handed the field name as well as the value, so a complaint
# about the condition names the field the caller wrote, not the operator.
_OPERATORS: dict[str, Callable[[str, Any, Any], bool]] = {
    "eq": lambda field, value, operand: value == operand,
    "in": _in,
    "not": _not,
    "not_in": _not_in,
    "contains": _contains,
    "exists": _exists,
}


def _known() -> str:
    return ", ".join(sorted([*_OPERATORS, *_DATE_OPERATORS]))


def _project(item: dict[str, Any], fields: list[str]) -> dict[str, Any]:
    """Keep the asked-for fields plus the id and the version, so a result stays
    traceable and says which state of the page it is."""
    kept: dict[str, Any] = {key: item[key] for key in ("id", "version") if key in item}
    kept.update({field: item[field] for field in fields if field in item})
    return kept


def _sortable(
    item: dict[str, Any],
    field: str,
    collection: Collection | None,
    calendar: Calendar | None,
) -> Any:
    """The value to order by, which for a date field is the moment it stands for.

    A stored date is an object, and comparing those as text orders by whatever
    key happens to serialise first — in one live workspace that is the *end* of
    the range, which puts the furthest-future deadline at the top of a list
    sorted by deadline. The text of a date is no better: 23:30 at -05:00 sorts
    before 01:00 at +03:00 on the next day, though it is the later moment — the
    filters compare moments, so the order does too. Text that is no date keeps
    its place among the texts.
    """
    if collection is not None and field in collection.date_fields:
        stored = date_of(item, field, collection)
        moment = instant_of(stored, calendar) if stored else None
        return stored if moment is None else moment
    return item.get(field)


def _sorted(
    items: list[dict[str, Any]],
    field: str,
    order: str,
    collection: Collection | None,
    calendar: Calendar | None,
) -> list[dict[str, Any]]:
    """Order by a field, with the items that have no value after the rest.

    `reverse=True` on the whole list would put the empties first; they are set
    apart before the sort so `desc` only reverses the values that exist.
    """
    keyed = [(_sort_key(_sortable(item, field, collection, calendar)), item) for item in items]
    filled = [pair for pair in keyed if pair[0][0] != _EMPTY]
    empty = [pair for pair in keyed if pair[0][0] == _EMPTY]
    filled.sort(key=lambda pair: pair[0], reverse=order == "desc")
    return [item for _, item in filled + empty]


_EMPTY = 2
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _sort_key(value: Any) -> tuple[int, Any]:
    """Order values of mixed types without blowing up, empties last."""
    if _is_empty(value):
        return (_EMPTY, "")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return (0, value)
    if isinstance(value, datetime):
        return (0, (value - _EPOCH).total_seconds())
    return (1, str(value))
