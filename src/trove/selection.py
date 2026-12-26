"""Select the items of one collection and describe them: the one way `query`
and `aggregate` read a collection.

Each answers with its items or groups and the collection's block (`about`):
what a reader needs to judge the answer, the notes of the paths a condition
went through, and the collections it read beyond its own.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from trove.aggregate import AggregateResult, aggregate, group_fields
from trove.catalog import BODY_REBUILT, Answer, BodyMatches, Loaded
from trove.describe import about, people_of
from trove.domain import Calendar
from trove.join import (
    Narrowed,
    Notes,
    Ordering,
    annotate,
    cut_fields,
    group_view,
    narrow,
    ordering,
)
from trove.naming import folded
from trove.query import (
    QueryResult,
    body_texts,
    condition_fields,
    part_of_time,
    run_query,
    with_bodies,
)


@dataclass(frozen=True)
class Queried:
    """The items of a query, the collection's block, the collections read
    beyond it, the fields asked that are of a type nobody reads, and how many
    pages a condition on the body could not look into (None: no such
    condition) or judged by the text of before an edit. `loaded` is the
    collection the items are of: it names their people once it is known which
    of them the answer lists (`answers.listed`)."""

    result: QueryResult
    block: dict[str, Any]
    read: list[str]
    left_out: dict[str, str | None]
    body_unread: int | None
    body_behind: int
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


@dataclass(frozen=True)
class _Selected:
    """The pages of a collection a condition keeps, and what the answer must say of it."""

    narrowed: Narrowed
    # The pages it chose from, and their fields it stands on (`cut_fields`).
    candidates: list[dict[str, Any]]
    conditioned: list[str]
    # None without a condition on the body (`Queried.body_unread`).
    body_unread: int | None
    body_behind: int
    # Whether the index of bodies is current (`Answer.body_matches`).
    current: bool
    # What to say of the times it looks for a part of (`_in_utc`).
    times: list[str]

    def block(self, answer: Answer, collection: str, pages: list[dict[str, Any]],
              *notes: Notes, shown: Iterable[str] = (), sort: str | None = None) -> dict[str, Any]:
        """The collection's block (`about`) of an answer made of `pages`, those kept or some
        of them; `notes` are of what was read beside the condition's. The order by `sort`
        stands on every page kept, whichever the answer returns."""
        rests: Mapping[str, list[dict[str, Any]]] = {
            **({sort: self.narrowed.items} if sort else {}),
            **dict.fromkeys(self.conditioned, self.candidates)}
        block = about(answer, collection, pages, rests,
                      body_asked=self.body_unread is not None, shown=shown)
        annotate(block, self.narrowed.notes, *notes)
        if not self.current:
            block["degraded"] = [*block["degraded"], BODY_REBUILT]
        if self.body_unread:
            block["degraded"] = [*block["degraded"], (
                f"body_unread: {self.body_unread} pages with no body text kept (not read yet, or "
                "past read_body's limits) match no body condition")]
        if self.body_behind:
            block["degraded"] = [*block["degraded"], (
                f"body_behind: {self.body_behind} pages edited since their body was read are "
                "searched by the text of before")]
        block["degraded"] = [*block["degraded"], *self.times]
        return block


def _selected(
    answer: Answer, collection: str, where: dict[str, Any], calendar: Calendar,
    fields: Iterable[str] = (), **checked: Any,
) -> _Selected:
    """What `where` keeps of the collection; `fields` and `checked` are the other names the
    caller asked for, checked with it (`Answer.check_condition`)."""
    # A condition on the body becomes one on the ids of the pages whose body
    # holds the text; a page whose body is not read matches none, and is counted.
    asked = where
    texts = body_texts(where)
    matches = answer.body_matches(collection, texts) if texts else None
    if matches is not None:
        where = with_bodies(where, matches.found)
    answer.check_condition(collection, where, fields, **checked)
    conditioned = cut_fields(answer, collection, condition_fields(where))
    candidates = answer.load(collection).comparable(where, conditioned)
    narrowed = narrow(answer, collection, candidates, where, calendar)
    unread = None if matches is None else _bodies_unread(
        answer, collection, candidates, asked, matches, narrowed.items, calendar)
    behind = 0 if matches is None else _bodies_behind(
        answer, collection, candidates, asked, matches, calendar)
    return _Selected(narrowed, candidates, conditioned, unread, behind,
                     matches is None or matches.current,
                     _in_utc(answer, collection, where, calendar))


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
    # A field of a type nobody reads is left out of the fields, and said: the
    # rest are answered. In a condition or a sort it is still refused.
    left_out = {name: answer.field_problem(collection, name)
                for name in fields or [] if name in loaded.unsupported}
    shown = None if fields is None else [name for name in fields if name not in left_out]
    selected = _selected(answer, collection, where, calendar, shown=shown or [], sort=sort)
    narrowed = selected.narrowed
    by_name = ordering(answer, collection, narrowed, sort) if sort else Ordering()
    result = run_query(
        narrowed.items, fields=shown, sort=sort, order=order,
        limit=limit, offset=offset, collection=spec, calendar=calendar,
        sort_keys=by_name.keys,
    )
    returned = {item.get("id") for item in result.items}
    pages = [item for item in loaded.items if item["id"] in returned]
    keys = [key for key in answer.page_keys_shown(collection) if key in (shown or ())]
    for item in result.items if keys else ():
        held = loaded.shown.get(item["id"], {})
        item.update({key: held[key] for key in keys if key in held})
    block = selected.block(
        answer, collection, pages, by_name.notes, shown=shown or (), sort=sort)
    return Queried(result, block, narrowed.read, left_out, selected.body_unread,
                   selected.body_behind, loaded)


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
    selected = _selected(answer, collection, where, calendar,
                         [value_field] if value_field else [], grouped=fields)
    items = selected.narrowed.items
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
    block = selected.block(answer, collection, items, grouped.notes)
    held = []
    for field in fields:
        keys = [group["key"] if isinstance(group_by, str) else group["key"][field]
                for group in result.groups]
        path = answer.path(collection, field)
        held.append((loaded, field, keys) if path is None
                    else (answer.load(path.collection), path.last, keys))
    block.update(people_of(held))
    return Aggregated(result, block, selected.narrowed.read + grouped.read, list(targets.values()))


def _in_utc(
    answer: Answer, collection: str, where: dict[str, Any], calendar: Calendar
) -> list[str]:
    """For each time of the page that `where` looks for a part of: that its text is in UTC,
    where the sync timezone is another. Not of the end of a path, where no day is compared
    otherwise."""
    looked = [field for field in condition_fields(where)
              if answer.path(collection, field) is None
              and part_of_time(where, field, answer.kind(collection, field))]
    if not looked or calendar.is_utc():
        return []
    return [f"{field}: contains looks in the text of the time, which is in UTC; for a day of "
            f"the sync timezone ({calendar.zone}) use on_or_after and on_or_before"
            for field in looked]


def _bodies_behind(
    answer: Answer, collection: str, items: list[dict[str, Any]], where: dict[str, Any],
    matches: BodyMatches, calendar: Calendar,
) -> int:
    """For a condition on the body (`body_behind`): of how many pages kept with the text of
    before an edit that text decides whether the condition keeps them. One it keeps, or
    leaves out, whatever the body holds is not counted: for another field, or by its title,
    which the database has as it is now."""
    behind = [item for item in items if item["id"] in matches.behind]
    if not behind:
        return 0
    title = answer.collection(collection).title_field
    titles = {item["id"]: folded(item.get(title) or "") for item in behind}

    def kept(holding: dict[str, frozenset[str]]) -> int:
        return len(_narrowed_again(answer, collection, behind, where, holding, calendar))

    # `contains` alone is asked of a body, so a page kept without the text is kept with it.
    return (kept(dict.fromkeys(matches.found, frozenset(titles)))
            - kept({text: frozenset(page for page, held in titles.items() if folded(text) in held)
                    for text in matches.found}))


def _bodies_unread(
    answer: Answer, collection: str, items: list[dict[str, Any]], where: dict[str, Any],
    matches: BodyMatches, kept: list[dict[str, Any]], calendar: Calendar,
) -> int:
    """For a condition on the body (`body_unread`): how many pages with no
    body text kept would the condition keep if their body held the text — the
    rest of it holds for them, and only the body is not there to look into.
    A page the condition keeps already (`kept`, by another alternative) is
    answered, not missed."""
    answered = {item["id"] for item in kept}
    unread = [item for item in items
              if item["id"] not in matches.read and item["id"] not in answered]
    if not unread:
        return 0
    holding = dict.fromkeys(matches.found, frozenset(item["id"] for item in unread))
    return len(_narrowed_again(answer, collection, unread, where, holding, calendar))


def _narrowed_again(
    answer: Answer, collection: str, some: list[dict[str, Any]], where: dict[str, Any],
    holding: dict[str, frozenset[str]], calendar: Calendar,
) -> list[dict[str, Any]]:
    """Which of `some` pages the condition keeps, were the body of those in `holding` to hold
    its text. What a field may be compared with is judged by all the pages, not by these
    alone: the caller has put the same condition to them, with other pages for the body."""
    return narrow(answer, collection, some, with_bodies(where, holding), calendar,
                  judged=True).items
