"""A collection's schema as the MCP side reads it: property id <-> name and type.

The sync keeps the data source object from the API in `data_sources.schema_json`;
pages are keyed by property id, answers by name. The id is what
stays when a column is renamed, so every role in trove.toml is an id and is
turned into a name here.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from trove.config import Collection
from trove.flatten import PAGE_KEYS
from trove.settings import Source, bare, encoded_prop_id


def property_name(key: str, prop: Mapping[str, Any]) -> str:
    """The name of a property in a schema of the API, where `key` is what the
    table holds `prop` under: the key is the name, the object's own `name` says
    the same when present, and an absent or null one says nothing."""
    return prop.get("name") or key


def with_name(key: str, prop: Mapping[str, Any]) -> dict[str, Any]:
    """The schema entry held under `key`, its `name` filled by `property_name`."""
    return {**prop, "name": property_name(key, prop)}


def relation_target(prop: Mapping[str, Any]) -> str | None:
    """The data source a relation of the schema points at, by id as the API spells it;
    None for a property that is no relation, or one the API does not say it of."""
    body = prop.get("relation") if prop.get("type") == "relation" else None
    target = body.get("data_source_id") if isinstance(body, Mapping) else None
    return target if isinstance(target, str) else None


def rollup_shows(prop: Mapping[str, Any]) -> tuple[str, str] | None:
    """The relation a rollup of the schema reads through and the property of the related
    page it shows, by id as the API spells them there; None for a property that is no
    rollup, one of another function than `show_original`, which gives something else than
    the values of that property, or one the API does not say both ids of."""
    body = prop.get("rollup") if prop.get("type") == "rollup" else None
    if not isinstance(body, Mapping) or body.get("function") != "show_original":
        return None
    through, shown = body.get("relation_property_id"), body.get("rollup_property_id")
    return (through, shown) if isinstance(through, str) and isinstance(shown, str) else None


@dataclass(frozen=True)
class _Property:
    pid: str
    name: str
    kind: str
    # `relation_target` of a relation.
    target: str | None = None
    # `rollup_shows` of a rollup.
    shows: tuple[str, str] | None = None


class SchemaMap:
    def __init__(self, properties: list[_Property], previous: list[_Property]) -> None:
        self._by_id = {p.pid: p for p in properties}
        self._by_name = {p.name: p for p in properties}
        # The journal of former names, oldest first: it only feeds hints.
        self._previous = {p.name: p for p in previous}
        titles = [p.name for p in properties if p.kind == "title"]
        if len(titles) != 1:
            raise ValueError(f"the schema has {len(titles)} title properties, not one")
        self._title = titles[0]

    @classmethod
    def from_json(cls, schema_json: str, prev_json: str | None) -> SchemaMap:
        """ValueError for a schema that cannot be read: the collection is then
        unavailable, the others are not."""
        previous: list[_Property] = []
        if prev_json:
            try:
                previous = _properties(prev_json)
            except ValueError:
                # Only a hint is lost; the current schema is what the answer is made of.
                pass
        return cls(_properties(schema_json), previous)

    def name_of(self, pid: str) -> str | None:
        prop = self._by_id.get(pid)
        return prop.name if prop else None

    def id_of(self, name: str) -> str | None:
        prop = self._by_name.get(name)
        return prop.pid if prop else None

    def type_of(self, pid: str) -> str | None:
        prop = self._by_id.get(pid)
        return prop.kind if prop else None

    def target_of(self, pid: str) -> str | None:
        """The data source the relation points at (`relation_target`)."""
        prop = self._by_id.get(pid)
        return prop.target if prop else None

    def target_said(self, said: str) -> str | None:
        """`target_of` the relation a rollup names as `said`: the ids inside a rollup are
        decoded, those the properties are keyed by are encoded. It is not looked for as it is
        said: that finds only another property, whose key reads as this id (`%3Ab`, keyed
        `%253Ab`, beside `:b`, keyed `%3Ab`)."""
        return self.target_of(encoded_prop_id(said))

    def rollups(self) -> dict[str, tuple[str, str]]:
        """`rollup_shows` of each rollup it says that of, by property id."""
        return {pid: prop.shows for pid, prop in self._by_id.items() if prop.shows is not None}

    def renamed(self, old_name: str) -> str | None:
        """The current name of the property that was once called `old_name` (same
        id); None if it is gone or was not renamed, or there is no such hint."""
        prop = self._previous.get(old_name)
        current = self._by_id.get(prop.pid) if prop else None
        return current.name if current and current.name != old_name else None

    def former_name(self, pid: str) -> str | None:
        """The last name the property gave up, as the journal keeps it."""
        names = [prop.name for prop in self._previous.values() if prop.pid == pid]
        return names[-1] if names else None

    def title_name(self) -> str:
        """The name of the property of type `title`; every data source has one."""
        return self._title

    def names(self) -> dict[str, str]:
        return {pid: prop.name for pid, prop in self._by_id.items()}


def _properties(text: str) -> list[_Property]:
    try:
        schema: Any = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"schema_json is not JSON: {exc}") from None
    props = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(props, dict):
        raise ValueError("schema_json has no properties table")  # noqa: TRY004
    out = []
    for name, prop in props.items():
        if not isinstance(prop, dict):
            raise ValueError(f"schema property {name!r} is not an object")  # noqa: TRY004
        pid, kind = prop.get("id"), prop.get("type")
        if not isinstance(pid, str) or not isinstance(kind, str):
            raise ValueError(f"schema property {name!r} has no id or no type")  # noqa: TRY004
        out.append(_Property(pid=pid, name=property_name(name, prop), kind=kind,
                             target=relation_target(prop), shows=rollup_shows(prop)))
    return out


def rollup_sources(sm: SchemaMap, schemas: Mapping[str, SchemaMap]) -> dict[str, str]:
    """The data source each rollup of `sm` that shows a relation leads into, bare, by
    property id, whether Trove syncs it or not.

    It is one step: the rollup's relation gives a database, whose schema gives the relation
    shown and with it the data source that one points at. `schemas` are by bare data source
    id; a rollup that leads out of them is left out, and so is one that shows another rollup.
    """
    led: dict[str, str] = {}
    for pid, (through, shown) in sm.rollups().items():
        between = schemas.get(bare(sm.target_said(through) or ""))
        end = between.target_said(shown) if between else None
        if end:
            led[pid] = bare(end)
    return led


def rollup_targets(
    sm: SchemaMap, schemas: Mapping[str, SchemaMap], targets: Mapping[str, str]
) -> dict[str, str]:
    """The collection each rollup leads into (`rollup_sources`), by property id; `targets`
    as in `resolve`, and one that leads out of them is left out."""
    return {pid: targets[end] for pid, end in rollup_sources(sm, schemas).items()
            if end in targets}


# The key of a condition on the text of the page's body (`query.body_texts`): no
# field of an item, and in a condition it is the body, whatever property bears
# the name.
BODY = "body"

# Where a date lies in the value of each type that is one: under a key of an object,
# or, for "", the value is its text (`domain.date_of`).
_DATE_KEYS = {"date": "start", "created_time": "", "last_edited_time": ""}
# What each role of trove.toml can stand on: the types of the schema it reads.
_DATES = frozenset(_DATE_KEYS)
_RELATIONS = frozenset({"relation", "rollup"})
# The types whose value may be a text that is a date, such as a title `2026-10-21`: the
# schema does not say so, the values do. A rollup gives a number, an object or a list.
DATES_BY_VALUE = frozenset({"title", "rich_text", "select", "formula"})
MAYBE_DATES = _DATES | DATES_BY_VALUE


def _date_key(kind: str | None, declared: str) -> str:
    """Where a date of the type `kind` is read, `declared` being what trove.toml says:
    the end of a date where it says so; a time is its own text, whatever it says."""
    key = _DATE_KEYS.get(kind or "", declared)
    return (declared or key) if key else key


_GONE = "field deleted"
_RETYPED = "type changed"
# What a full pass leaves in full_error when the window field cannot cut; the
# server reads them back to keep the window line while the window stands still.
WINDOW_FIELD = "window field"
WINDOW_FIELD_GONE = f"{WINDOW_FIELD} deleted"
WINDOW_FIELD_RETYPED = f"{WINDOW_FIELD}: {_RETYPED}"
WINDOW_LINE = "window:"


def window_line(sm: SchemaMap, pid: str, *, gone: bool) -> str:
    """The `degraded` line for a window field that cannot cut."""
    if not gone:
        return f"{WINDOW_LINE} {_RETYPED}"
    name = sm.name_of(pid) or sm.former_name(pid) or pid
    return f"{WINDOW_LINE} field {name} deleted"


def resolve(
    source: Source, sm: SchemaMap, targets: Mapping[str, str] = MappingProxyType({}),
    rollups: Mapping[str, str] = MappingProxyType({}),
) -> tuple[Collection, list[str]]:
    """The collection's roles turned from property ids into names.

    A date or a relation trove.toml does not declare is read from the schema, field by
    field: a date by the type of the property (`_DATE_KEYS`), a relation by the data
    source it points at, when `targets` has it (bare id -> collection), and a rollup that
    shows a relation by `rollups` (`rollup_targets`). A declared one stands as declared.
    Any other rollup and a formula are neither, since the schema does not say what they
    give. The page's own times are dates too. What is read adds no line.

    A role on an id the schema lacks, or on one of a type the role cannot read,
    is switched off, and its line goes in the list: the answer says what it
    does not do instead of failing. The window is a role too.
    """
    lines: list[str] = []

    def named(pid: str | None, label: str, types: frozenset[str], tail: str) -> str | None:
        if pid is None:
            return None
        if pid in PAGE_KEYS:
            return pid
        kind = sm.type_of(pid)
        if kind is None:
            lines.append(f"{label}: {_GONE} ({tail})")
        elif kind not in types:
            lines.append(f"{label}: {_RETYPED} ({tail})")
        else:
            return sm.name_of(pid)
        return None

    dates = {
        n: _date_key(p if p in PAGE_KEYS else sm.type_of(p), kind)
        for p, kind in source.date_fields.items()
        if (n := named(p, "dates", _DATES, "the field is not read as a date")) is not None
    }
    read = {
        name: _DATE_KEYS[kind] for pid, name in sm.names().items()
        if (kind := sm.type_of(pid)) in _DATE_KEYS and name not in PAGE_KEYS
    }
    # A property named as a key of the page is shadowed by it and gives it no role: of
    # those keys the page's own times alone are dates.
    read.update((key, _DATE_KEYS[key]) for key in PAGE_KEYS & _DATES)
    relations = {
        n: target for p, target in source.relations.items()
        if (n := named(p, "relations", _RELATIONS, "the relation is not followed")) is not None
    }
    # A declared target stands over the one of the schema.
    for pid, name in sm.names().items():
        target = targets.get(bare(sm.target_of(pid) or "")) or rollups.get(pid)
        if target is not None and name not in PAGE_KEYS:
            relations.setdefault(name, target)
    if source.window_field is not None:
        kind = sm.type_of(source.window_field)
        if kind != "date":
            lines.append(window_line(sm, source.window_field, gone=kind is None))

    collection = Collection(
        name=source.name,
        title_field=sm.title_name(),
        date_fields={**read, **dates},
        relations=relations,
    )
    # Several fields of one role can give the same line: say it once.
    return collection, list(dict.fromkeys(lines))
