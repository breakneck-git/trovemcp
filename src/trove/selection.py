"""Select the items of one collection and describe them: the one way `query`
and `aggregate` read a collection.

Each answers with its items or groups and the collection's block (`about`):
what a reader needs to judge the answer, the notes of the paths a condition
went through, and the collections it read beyond its own.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from trove.aggregate import AggregateResult, aggregate, group_fields
from trove.catalog import BODY_REBUILT, Answer, Loaded
from trove.describe import about, people_of
from trove.domain import Calendar
from trove.join import annotate, cut_fields, group_view, narrow
from trove.query import (
    QueryResult,
    body_texts,
    condition_fields,
    run_query,
    with_bodies,
)


@dataclass(frozen=True)
class Queried:
    """The items of a query, the collection's block, the collections read
    beyond it, the fields asked that are of a type nobody reads, and how many
    pages a condition on the body could not look into (None: no such
    condition). `loaded` is the collection the items are of: it names their people
    once it is known which of them the answer lists (`answers.listed`)."""

    result: QueryResult
    block: dict[str, Any]
    read: list[str]
    left_out: dict[str, str | None]
    body_unread: int | None
    loaded: Loaded


@dataclass(frozen=True)
class Aggregated:
    """The groups of an aggregate, the collection's block, with the people the groups
    are keyed by (`people_of`), the collections read
    beyond it by the condition and the grouping, and those whose titles name
    the groups of a relation."""

    result: AggregateResult
    block: dict[str, Any]
    read: list[str]
    targets: list[str]


def queried(
    answer: Answer,
    collection: str,
    where: dict[str, Any],
    *,
    fields: list[str] | None,
    sort: str | None,
    limit: int | None,
    calendar: Calendar,
    order: str = "asc",
    offset: int = 0,
) -> Queried:
    spec = answer.collection(collection)
    loaded = answer.load(collection)
    # A condition on the body becomes one on the ids of the pages whose body
    # holds the text; a page whose body is not read matches none, and is counted.
    asked = where
    texts = body_texts(where)
    found: dict[str, frozenset[str]] = {}
    read: frozenset[str] | None = None
    current = True
    if texts:
        found, read, current = answer.body_matches(collection, texts)
        where = with_bodies(where, found)
    # A field of a type nobody reads is left out of the fields, and said: the
    # rest are answered. In a condition or a sort it is still refused.
    left_out = {name: answer.field_problem(collection, name)
                for name in fields or [] if name in loaded.unsupported}
    shown = None if fields is None else [name for name in fields if name not in left_out]
    answer.check_condition(collection, where, shown=shown or [], sort=sort)
    conditioned = cut_fields(answer, collection, condition_fields(where))
    items = loaded.comparable(where, conditioned)
    narrowed = narrow(answer, collection, items, where, calendar)
    result = run_query(
        narrowed.items, fields=shown, sort=sort, order=order,
        limit=limit, offset=offset, collection=spec, calendar=calendar,
    )
    returned = {item.get("id") for item in result.items}
    pages = [item for item in loaded.items if item["id"] in returned]
    keys = [key for key in answer.page_keys_shown(collection) if key in (shown or ())]
    for item in result.items if keys else ():
        held = loaded.shown.get(item["id"], {})
        item.update({key: held[key] for key in keys if key in held})
    block = about(answer, collection, pages, conditioned, items, body_asked=read is not None,
                  shown=shown or ())
    annotate(block, narrowed.notes)
    if not current:
        block["degraded"] = [*block["degraded"], BODY_REBUILT]
    unread = None
    if read is not None:
        unread = _bodies_unread(answer, collection, items, asked, found, read,
                                narrowed.items, calendar)
        if unread:
            block["degraded"] = [*block["degraded"], (
                f"body_unread: {unread} pages with no body text kept (not read yet, or "
                "past read_body's limits) match no body condition")]
    return Queried(result, block, narrowed.read, left_out, unread, loaded)


def aggregated(
    answer: Answer,
    collection: str,
    where: dict[str, Any],
    group_by: str | list[str],
    *,
    calendar: Calendar,
    metric: str = "count",
    value_field: str | None = None,
    include_empty: bool = False,
    bucket: str | None = None,
) -> Aggregated:
    spec = answer.collection(collection)
    loaded = answer.load(collection)
    fields = group_fields(group_by)
    answer.check_condition(
        collection, where, [value_field] if value_field else [], grouped=fields
    )
    conditioned = cut_fields(answer, collection, condition_fields(where))
    candidates = loaded.comparable(where, conditioned)
    narrowed = narrow(answer, collection, candidates, where, calendar)
    items = narrowed.items
    grouped = group_view(answer, collection, items, fields)
    targets = {field: spec.relations[field] for field in fields if field in spec.relations}
    result = aggregate(
        grouped.items,
        group_by=group_by,
        metric=metric,
        value_field=value_field,
        resolve={field: named for field in fields
                 if (named := answer.group_names(collection, field)) is not None},
        include_empty=include_empty,
        collection=grouped.collection,
        bucket=bucket,
        calendar=calendar,
    )
    block = about(answer, collection, items, conditioned, candidates)
    annotate(block, narrowed.notes, grouped.notes)
    held = []
    for field in fields:
        keys = [group["key"] if isinstance(group_by, str) else group["key"][field]
                for group in result.groups]
        path = answer.path(collection, field)
        held.append((loaded, field, keys) if path is None
                    else (answer.load(path.collection), path.last, keys))
    block.update(people_of(held))
    return Aggregated(result, block, narrowed.read + grouped.read, list(targets.values()))


def _bodies_unread(
    answer: Answer, collection: str, items: list[dict[str, Any]], where: dict[str, Any],
    found: dict[str, frozenset[str]], read: frozenset[str], kept: list[dict[str, Any]],
    calendar: Calendar,
) -> int:
    """For a condition on the body (`body_unread`): how many pages with no
    body text kept would the condition keep if their body held the text — the
    rest of it holds for them, and only the body is not there to look into.
    A page the condition keeps already (`kept`, by another alternative) is
    answered, not missed."""
    answered = {item["id"] for item in kept}
    unread = frozenset(item["id"] for item in items
                       if item["id"] not in read and item["id"] not in answered)
    if not unread:
        return 0
    widened = with_bodies(where, {text: ids | unread for text, ids in found.items()})
    widened_kept = narrow(answer, collection, items, widened, calendar).items
    return sum(1 for item in widened_kept if item["id"] in unread)
