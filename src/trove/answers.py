"""The answer of `query`, and what the answers of the other tools share with it.

One `Answer` of the catalog, the items of one collection and the envelope of
the oldest collection they touched.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Generic, Protocol, TypeVar

from trove.catalog import Answer, Catalog, Loaded
from trove.db import PAGES
from trove.describe import people_in
from trove.errors import BadCondition, CollectionUnavailable, NothingRegistered
from trove.selection import queried
from trove.write_base import Refused
from trove.write_protocol import CHECK_COLLECTIONS_MAX

# The most characters of JSON the items of one answer of query, or the rows of one
# of list_writes, take: past it the answer stops sooner than its limit and says where
# to page on. The first item comes whatever its size.
ANSWER_CHARS_MAX = 100_000
# The most items one answer of query or search lists: past it, page with offset.
LIMIT_MAX = 1000

# What a tool reads of the copy (`checked`).
_T = TypeVar("_T")


class Check(Protocol):
    """Which of the collections the daemon has checked (`Access.check`)."""

    def __call__(self, collections: list[str], *, schema: bool = False) -> list[str]: ...


def nobody(collections: list[str], *, schema: bool = False) -> list[str]:
    """No daemon to check anything."""
    return []


def query(
    catalog: Catalog,
    collection: str,
    where: dict[str, Any] | None = None,
    fields: list[str] | None = None,
    sort: str | None = None,
    order: str = "asc",
    limit: int = 50,
    offset: int = 0,
    *,
    check: Check = nobody,
) -> dict[str, Any]:
    check_limit(limit, 0)

    def read(answer: Answer) -> tuple[list[str], dict[str, Any]]:
        found = query_one(answer, collection, where or {}, fields, sort, order, limit, offset)
        return found.touched, {**found.payload,
                               **listed(found.payload["items"], offset, found.loaded)}

    return checked(catalog, check, read).wrap()


@dataclass(frozen=True)
class Checked(Generic[_T]):
    """What was read of the copy: from which answer of the catalog, the collections it
    is of, and whether some of them should have been checked first and were not."""

    answer: Answer
    touched: list[str]
    read: _T
    unchecked: bool

    def wrap(self: Checked[dict[str, Any]]) -> dict[str, Any]:
        """What was read as the answer of a tool (`wrap`)."""
        return wrap(self.answer, self.touched, self.read, unchecked=self.unchecked)


def checked(
    catalog: Catalog,
    check: Check,
    read: Callable[[Answer], tuple[list[str], _T]],
    *,
    ask: bool = True,
) -> Checked[_T]:
    """What `read` gives of the copy, and the collections it is of. Where the data of some
    are due a check (`Answer.to_check`), `check` has the daemon read their edits and
    `read` is given the copy once more: one round, whatever comes of it. With `ask` false,
    or more collections than one check takes, none is made and what was read stands.

    Where `read` refuses a field for the copy knows none of that name, Notion may have it
    since: the schema of its collection is read in that round, then its edits, however
    young the copy is, with `[sync] quiet_interval_s` or without. The refusal stands where it
    was not, as where there is no `[write]` to ask through.
    That the schema was read says nothing of the edits: the data are checked if they are
    young after it."""
    answer = catalog.answer()
    done: list[str] = []
    again = False
    try:
        touched, found = read(answer)
    except BadCondition as exc:
        if exc.lacks is None or not ask or not check([exc.lacks], schema=True):
            raise
        again = True
    else:
        # The pages outside databases have no pass of edits a question could wait for.
        old = [name for name in answer.to_check(touched) if name != PAGES]
        if ask and old and len(set(touched)) <= CHECK_COLLECTIONS_MAX:
            done = check(old)
            again = bool(done)
    if again:
        answer = catalog.answer()
        touched, found = read(answer)
    return Checked(answer, touched, found, not set(answer.to_check(touched)) <= set(done))


def query_one(
    answer: Answer,
    collection: str,
    where: dict[str, Any],
    fields: list[str] | None,
    sort: str | None,
    order: str,
    limit: int | None,
    offset: int,
) -> Queried:
    """`query` of one collection, before the envelope; every item with `limit` None."""
    found = queried(answer, collection, where, fields=fields, sort=sort, limit=limit,
                    calendar=answer.calendar(), order=order, offset=offset)
    return Queried(touched(answer, found.block) + found.read, {
        **own_freshness(found.block),
        "count": found.result.count,
        "returned": found.result.returned,
        "items": found.result.items,
        **({"fields_not_returned": found.left_out} if found.left_out else {}),
    }, found.body_unread, found.loaded)


def registered(answer: Answer) -> list[str]:
    """The collections the sync has a `sync_state` row for; one without is named
    in its own block, and the envelope is of the rest. None at all is a refusal
    that says so (`NothingRegistered`).

    `pages` is not among them while any other is: its own block says how it
    stands, and a lag of its search must not mark every answer stale. Nor is a
    collection confirmed gone (`db.GONE_AT`) while any other is, `pages` included: no
    pass will make it fresh again, and `problems` names it."""
    held, there = [], []
    for name in answer.names:
        try:
            state = answer.state(name)
        except CollectionUnavailable:
            continue
        held.append(name)
        if state["gone_at"] is None:
            there.append(name)
    if answer.names and not held:
        raise NothingRegistered(answer.names, answer.search_failure())
    return [name for name in there if name != PAGES] or there or held


def touched(answer: Answer, block: dict[str, Any]) -> list[str]:
    """The collections behind a collection block: its own, and the windowed ones its
    `outside_window` read."""
    relations = answer.collection(block["collection"]).relations
    # A key that is a path (join.Notes) is read through collections in the answer's
    # own `read`.
    return [block["collection"],
            *(relations[field] for field, ids in (block.get("outside_window") or {}).items()
              if ids is not None and field in relations)]


@dataclass(frozen=True)
class Queried:
    """`query` of one collection: the collections it read, its answer before
    the envelope, how many pages a condition on the body could not look
    into (None: no such condition), and the collection as it was read."""

    touched: list[str]
    payload: dict[str, Any]
    body_unread: int | None
    loaded: Loaded


def own_freshness(block: dict[str, Any]) -> dict[str, Any]:
    """A collection block for the top level of an answer: query and aggregate answer
    with it there, where `freshness` is the oldest the answer touched, so the
    collection's own goes as `collection_freshness`."""
    out = dict(block)
    out["collection_freshness"] = out.pop("freshness")
    return out


def wrap(answer: Answer, touched: list[str], payload: dict[str, Any], *,
         unchecked: bool = False) -> dict[str, Any]:
    """The answer under the envelope of the oldest collection it touched; `checked: false`
    in it where a check was due and was not made (`Checked`)."""
    names = list(dict.fromkeys(touched))
    envelope = answer.freshness(names).envelope() | ({"checked": False} if unchecked else {})
    return {"freshness": envelope, **{k: v for k, v in payload.items() if k != "freshness"}}


def check_limit(limit: int, least: int, most: int = LIMIT_MAX) -> None:
    """Refused `invalid_value` unless `limit` is from `least` to `most`: the one
    refusal of a limit in every tool."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not least <= limit <= most:
        raise Refused("invalid_value", f"limit is from {least} to {most}, not {limit!r}")


def within(items: list[dict[str, Any]], chars: int | None) -> int:
    """How many of `items`, from the first, fit in `chars` characters of JSON;
    the first always does. None: every one."""
    if chars is None:
        return len(items)
    total = 0
    for n, item in enumerate(items):
        total += len(as_json(item)) + 2
        if n and total > chars:
            return n
    return len(items)


def listed(items: list[dict[str, Any]], offset: int, loaded: Loaded) -> dict[str, Any]:
    """`items` of the collection `loaded`, which begin at `offset` of all that matched, as
    an answer gives them: as many as fit in it (`within`), the people in those
    (`people_in`) and, where some items do not fit, `cut` and the offset to page on with."""
    kept = within(items, ANSWER_CHARS_MAX)
    return {"returned": kept, "items": items[:kept], **people_in(loaded, items[:kept]),
            **({"cut": "chars", "next_offset": offset + kept} if kept < len(items) else {})}


def as_json(payload: dict[str, Any]) -> str:
    """One answer as the tools send it: JSON, the text as it is."""
    return json.dumps(payload, ensure_ascii=False)
