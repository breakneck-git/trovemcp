"""The answer of `query` as the MCP tool and the export both give it.

One `Answer` of the catalog, the items of one collection and the envelope of
the oldest collection they touched: `Tools.query` answers with it, and the
export writes it to a file, so the readers' contract is one. Nothing here
loads the MCP server: the sync daemon imports this module.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from trove.catalog import Answer, Catalog, Loaded
from trove.db import PAGES
from trove.describe import people_in
from trove.errors import CollectionUnavailable, NothingRegistered
from trove.selection import queried
from trove.write_base import Refused

# The most characters of JSON the items of one answer of query, or the rows of one
# of writes, take: past it the answer stops sooner than its limit and says where
# to page on. The first item comes whatever its size.
ANSWER_CHARS_MAX = 100_000
# The most items one answer of query or search lists: past it, page with offset.
LIMIT_MAX = 1000


def query(
    catalog: Catalog,
    collection: str,
    where: dict[str, Any] | None = None,
    fields: list[str] | None = None,
    sort: str | None = None,
    order: str = "asc",
    limit: int | None = 50,
    offset: int = 0,
    state: str = "any",
    answer_chars: int | None = ANSWER_CHARS_MAX,
) -> dict[str, Any]:
    """`answer_chars` None answers every item up to `limit`: the export's
    file is the whole collection."""
    check_limit(limit, 0)
    answer = catalog.answer()
    found = query_one(answer, collection, where or {}, fields, sort, order, limit,
                      offset, state)
    return wrap(answer, found.touched,
                {**found.payload,
                 **listed(found.payload["items"], offset, answer_chars, found.loaded)})


def query_one(
    answer: Answer,
    collection: str,
    where: dict[str, Any],
    fields: list[str] | None,
    sort: str | None,
    order: str,
    limit: int | None,
    offset: int,
    state: str,
) -> Queried:
    """`query` of one collection, before the envelope."""
    found = queried(answer, collection, where, fields=fields, sort=sort, limit=limit,
                    calendar=answer.calendar(), order=order, offset=offset, state=state)
    return Queried(touched(answer, [found.block]) + found.read, {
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
    stands, and a lag of its search must not mark every answer stale."""
    held = []
    for name in answer.names:
        try:
            answer.state(name)
        except CollectionUnavailable:
            continue
        held.append(name)
    if answer.names and not held:
        raise NothingRegistered(answer.names)
    return [name for name in held if name != PAGES] or held


def touched(answer: Answer, blocks: Iterable[dict[str, Any]]) -> list[str]:
    """The collections behind these collection blocks: each block's own, and the
    windowed one its `outside_window` read. A block that is `broken` touched none."""
    names: list[str] = []
    for block in blocks:
        if "broken" in block:
            continue
        names.append(block["collection"])
        relations = answer.collection(block["collection"]).relations
        # A key that is a path (join.Notes) is read through collections in `joined_with`
        # or the answer's own `read`.
        names += [relations[field] for field, ids in (block.get("outside_window") or {}).items()
                  if ids is not None and field in relations]
        names += block.get("joined_with") or []
    return names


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


def wrap(answer: Answer, touched: list[str], payload: dict[str, Any]) -> dict[str, Any]:
    """The answer under the envelope of the oldest collection it touched."""
    names = list(dict.fromkeys(touched))
    envelope = answer.freshness(names).envelope()
    return {"freshness": envelope, **{k: v for k, v in payload.items() if k != "freshness"}}


def check_limit(limit: int | None, least: int, most: int = LIMIT_MAX) -> None:
    """Refused `invalid_value` unless `limit` is from `least` to `most`: the one
    refusal of a limit in every tool. None, every item, is asked only inside
    Trove (the export): the tools take no null."""
    if limit is None:
        return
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


def listed(
    items: list[dict[str, Any]], offset: int, chars: int | None, loaded: Loaded
) -> dict[str, Any]:
    """`items` of the collection `loaded`, which begin at `offset` of all that matched, as
    an answer gives them: as many as fit in `chars` (`within`), the people in those
    (`people_in`) and, where some items do not fit, `cut` and the offset to page on with."""
    kept = within(items, chars)
    return {"returned": kept, "items": items[:kept], **people_in(loaded, items[:kept]),
            **({"cut": "chars", "next_offset": offset + kept} if kept < len(items) else {})}


def as_json(payload: dict[str, Any]) -> str:
    """One answer as the tools send it: JSON, the text as it is."""
    return json.dumps(payload, ensure_ascii=False)
