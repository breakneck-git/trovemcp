"""The shape of the sync database, and the block that an answer made of the pages of a
collection carries about it."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from trove.api_limits import LIMITS
from trove.catalog import Answer, Loaded
from trove.db import PAGES
from trove.domain import outside_entry
from trove.errors import CollectionUnavailable
from trove.flatten import CAP, Person
from trove.schema_map import relation_target
from trove.settings import bare
from trove.write_base import OPTION_KINDS

_JSON_TYPES = {
    dict: "object",
    list: "array",
    str: "string",
    bool: "boolean",
    int: "number",
    float: "number",
    type(None): "null",
}

WINDOW_NOTE = "records dated before window_start may be missing from the database"


def describe(answer: Answer) -> dict[str, Any]:
    collections: dict[str, Any] = {}
    by_source = {
        bare(answer.configured_source_id(name)): name
        for name in answer.names if name != PAGES
    }
    for name in answer.names:
        try:
            loaded = answer.load(name)
            block = about(answer, name, loaded.items)
        except CollectionUnavailable as exc:
            collections[name] = {"broken": exc.reason}
            continue
        collections[name] = {
            "broken": None,
            "count": len(loaded.items),
            "fields": _fields(loaded.items),
            # `pages` is not a data source: it has no Notion id.
            "data_source_id": None if name == PAGES else answer.data_source_id(name),
            "properties": _properties(answer, name, by_source),
            # What update_schema takes as expected_schema_hash.
            "schema_hash": answer.schema_hash(name),
            **block,
        }
    # What no profile gets from the Notion API.
    return {"collections": collections, "api_limits": dict(LIMITS)}


def about(
    answer: Answer,
    name: str,
    items: list[dict[str, Any]],
    conditioned: Iterable[str] = (),
    candidates: list[dict[str, Any]] | None = None,
    body_asked: bool = False,
    shown: Iterable[str] = (),
) -> dict[str, Any]:
    """What a caller needs in order to judge an answer from this collection.

    It travels with each such answer rather than living only in `describe`: a count
    taken through a field the sync could not read whole is wrong in a way that
    looks right, and an agent that never called `describe` has no way to suspect
    it. `items` are the pages the answer is made of; `conditioned`, `candidates`
    and `shown` as for `truncation`, `body_asked` and `shown` as for
    `Answer.degraded`.
    """
    answer.load(name)  # reads its state anew if it is behind: coverage comes from it
    coverage = answer.coverage(name)
    block: dict[str, Any] = {
        "collection": name,
        "coverage": coverage,
        "truncated": truncation(answer, name, items, conditioned, candidates, shown),
        "degraded": answer.degraded(name, body_asked, shown),
    }
    if coverage == "window":
        block["window_start"] = answer.window_start(name)
        block["window_note"] = WINDOW_NOTE
    outside = outside_window(answer, name, items, conditioned, candidates)
    if outside is not None:
        block["outside_window"] = outside
    # Taken last: the reads above may have reread the collection, and this
    # answer then reports the stamps of that reread.
    block["freshness"] = answer.freshness([name]).envelope()
    return block


def truncation(
    answer: Answer,
    name: str,
    items: list[dict[str, Any]],
    conditioned: Iterable[str] = (),
    candidates: list[dict[str, Any]] | None = None,
    shown: Iterable[str] = (),
) -> dict[str, Any] | None:
    """The fields the sync could not read whole (`incomplete_json`) that the
    answer rests on: those of `items`, the pages it is made of, and each field of
    `conditioned` — what it selected or counted the pages by — that is cut on any
    of `candidates`, the pages it selected from. A page whose cut field would
    have matched is not among `items`, and only this says it may be missing.

    One place builds this block, because it travels with every answer that reads
    a collection and drifting copies of it would each say something slightly
    different. A relation that is merely 25 long is whole: the sync read it to
    the end, and only a field it could not finish is named here.

    A cut field is usually rescued by the other side of the relation. Not when
    that side is a windowed collection: there neither side is whole, and
    the answer says so.

    A key of the page itself asked in `shown`, the names in `fields`, that the
    sync has not read yet for one of `items` (`Loaded.shown`) is named too.
    """
    loaded = answer.load(name)
    incomplete = loaded.incomplete
    wanted = set(shown)
    asked_keys = [key for key in answer.page_keys_shown(name) if key in wanted]
    cut: list[str] = []
    for item in items:
        for field in sorted(incomplete.get(item.get("id", ""), ())):
            if field not in cut:
                cut.append(field)
        read = loaded.shown.get(item.get("id", ""), {})
        cut += [key for key in asked_keys if key not in read and key not in cut]
    asked = set(conditioned)
    for item in candidates or ():
        for field in sorted(incomplete.get(item.get("id", ""), set()) & asked):
            if field not in cut:
                cut.append(field)
    if not cut:
        return None
    block: dict[str, Any] = {"fields": cut, "limit": CAP}
    relations = answer.collection(name).relations
    windowed = [
        field for field in cut
        if field in relations and answer.coverage(relations[field]) == "window"
    ]
    if windowed:
        block["no_complete_side"] = windowed
    return block


def outside_window(
    answer: Answer, name: str, items: list[dict[str, Any]],
    conditioned: Iterable[str] = (), candidates: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any] | None] | None:
    """Ids a relation of `items` holds into a windowed collection that are not in
    the database: entries older than the window, not missing ones. None
    when the collection has no relation into a window; a field's None when the
    windowed collection cannot be read, so which ids are outside is not known.

    A field of `conditioned` is looked at on `candidates` too, as by `truncation`: a page
    whose entry is older than the window is not selected by the title of that entry, and
    only this says it may be missing.

    A field is `{"count": all of them, "ids": the first OUTSIDE_SAMPLE, "truncated":
    whether ids is fewer than count}`."""
    relations = answer.collection(name).relations
    into = {field: target for field, target in relations.items()
            if answer.coverage(target) == "window"}
    if not into:
        return None
    asked = set(conditioned)
    marked: dict[str, dict[str, Any] | None] = {}
    for field, target in into.items():
        try:
            held = {item["id"] for item in answer.load(target).items}
        except CollectionUnavailable:
            marked[field] = None
            continue
        found: dict[str, None] = {}
        for item in (candidates or items) if field in asked else items:
            for leaf in _leaves(item.get(field)):
                if isinstance(leaf, str) and leaf not in held:
                    found[leaf] = None
        ids = list(found)
        marked[field] = outside_entry(ids)
    return marked


def people_of(held: Iterable[tuple[Loaded, str, Iterable[Any]]]) -> dict[str, Any]:
    """The key `people` of an answer: the name and the type of each person whose id is
    among the values the answer gives, by id; no key when there is none. The values stay
    ids. `held` is those values: a collection, a field of it, what the answer has of it."""
    found: dict[str, Person] = {}
    for loaded, field, values in held:
        if field not in loaded.people_fields:
            continue
        for value in values:
            for leaf in _leaves(value):
                if isinstance(leaf, str) and (person := loaded.people.get(leaf)) is not None:
                    found[leaf] = person.over(found.get(leaf))
    if not found:
        return {}
    return {"people": {who: {"name": person.name, "type": person.type}
                       for who, person in found.items()}}


def people_in(loaded: Loaded, items: list[dict[str, Any]]) -> dict[str, Any]:
    """`people_of` the items of one collection, as the answer lists them."""
    return people_of((loaded, field, (item.get(field) for item in items))
                     for field in sorted(loaded.people_fields))


def _leaves(value: Any) -> list[Any]:
    if isinstance(value, list):
        return [leaf for element in value for leaf in _leaves(element)]
    return [value]


def _fields(items: list[dict[str, Any]]) -> dict[str, str]:
    """Field name to JSON type, taken from the first item that has the field set.

    A field whose every value is null is reported as null rather than dropped:
    the agent should learn it exists, not discover it by accident.
    """
    fields: dict[str, str] = {}
    for item in items:
        for key, value in item.items():
            kind = _JSON_TYPES.get(type(value), "unknown")
            if key not in fields or fields[key] == "null":
                fields[key] = kind
    return fields


def _properties(
    answer: Answer, name: str, by_source: dict[str, str]
) -> dict[str, dict[str, Any]]:
    """What a writer needs of each stored property: its Notion type, the option names
    of a select, multi_select or status, and where a relation points: the Trove
    collection of the target data source (`by_source`, by bare id), else its id. A
    rollup that shows a relation has the collection it is followed into, if any."""
    followed = answer.collection(name).relations
    out: dict[str, dict[str, Any]] = {}
    for prop_name, prop in answer.stored_properties(name).items():
        kind = prop["type"]
        body = prop.get(kind)
        entry: dict[str, Any] = {"type": kind}
        if isinstance(body, dict):
            if kind in OPTION_KINDS:
                options = body.get("options")
                entry["options"] = [
                    o["name"] for o in options if isinstance(o, dict) and "name" in o
                ] if isinstance(options, list) else []
            elif (target := relation_target(prop)) is not None:
                entry["target"] = by_source.get(bare(target), target)
            elif kind == "rollup" and prop_name in followed:
                entry["target"] = followed[prop_name]
        out[prop_name] = entry
    return out
