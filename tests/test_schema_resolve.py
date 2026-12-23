"""`resolve` keeps a role on the types it can read and switches it off on any other.

Pure: a schema and a source, no database. Every id and name here is invented.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import pytest

from trove.flatten import PAGE_KEYS
from trove.schema_map import SchemaMap, resolve
from trove.settings import Source

# (role as the source names it, its value naming the field "pp", a type it stands on)
ROLES: list[tuple[str, Any, str]] = [
    ("archived_fields", ("pp",), "checkbox"),
    ("archived_fields", ("pp",), "formula"),
    ("archived_rollup", "pp", "rollup"),
    ("status_field", "pp", "status"),
    ("status_field", "pp", "select"),
    ("date_fields", {"pp": "start"}, "date"),
    ("date_fields", {"pp": "start"}, "created_time"),
    ("date_fields", {"pp": "start"}, "last_edited_time"),
    ("relations", {"pp": "loans"}, "relation"),
    ("relations", {"pp": "loans"}, "rollup"),
]


# A neighbouring type that a role must still refuse: the lists are not widened.
NEIGHBOURS: list[tuple[str, Any, str]] = [
    ("archived_fields", ("pp",), "rollup"),
    ("archived_rollup", "pp", "formula"),
    ("archived_rollup", "pp", "relation"),
    ("status_field", "pp", "checkbox"),
    ("date_fields", {"pp": "start"}, "rich_text"),
    ("relations", {"pp": "loans"}, "formula"),
]


def schema_with(kind: str | None) -> SchemaMap:
    props: dict[str, Any] = {"Name": {"id": "tt", "name": "Name", "type": "title"}}
    if kind is not None:
        props["Field"] = {"id": "pp", "name": "Field", "type": kind}
    return SchemaMap.from_json(json.dumps({"properties": props}), None)


def source(role: str, value: Any) -> Source:
    return Source(name="x", data_source_id="d", **{role: value})


def kept(collection: Any, role: str) -> Any:
    """What the role holds of the schema's properties: the page's own times are dates
    whatever they are."""
    value = getattr(collection, role)
    if isinstance(value, Mapping):
        return {name: how for name, how in value.items() if name not in PAGE_KEYS}
    return value


@pytest.mark.parametrize(("role", "value", "kind"), ROLES)
def test_role_stands_on_each_of_its_types(role: str, value: Any, kind: str) -> None:
    collection, lines = resolve(source(role, value), schema_with(kind))
    assert lines == []
    got = kept(collection, role)
    assert got == "Field" or "Field" in got


@pytest.mark.parametrize(("declared", "kind", "read"), [
    ("start", "date", "start"), ("end", "date", "end"), ("", "date", "start"),
    ("", "created_time", ""), ("start", "created_time", ""), ("end", "last_edited_time", ""),
])
def test_a_date_is_read_as_its_type_holds_it_whatever_is_declared(
    declared: str, kind: str, read: str
) -> None:
    """A time is its own text, with no start or end; a date is never a text."""
    collection, _ = resolve(source("date_fields", {"pp": declared}), schema_with(kind))
    assert collection.date_fields["Field"] == read


def test_the_own_time_of_a_page_is_read_as_text_whatever_is_declared() -> None:
    collection, _ = resolve(source("date_fields", {"created_time": "start"}), schema_with(None))
    assert collection.date_fields["created_time"] == ""


@pytest.mark.parametrize(("role", "value", "kind"), NEIGHBOURS)
def test_role_refuses_a_neighbouring_type(role: str, value: Any, kind: str) -> None:
    collection, lines = resolve(source(role, value), schema_with(kind))
    assert len(lines) == 1
    assert "type changed" in lines[0]
    assert not kept(collection, role)


@pytest.mark.parametrize(("role", "value"), [(r, v) for r, v, _ in ROLES])
def test_role_goes_off_on_another_type(role: str, value: Any) -> None:
    collection, lines = resolve(source(role, value), schema_with("button"))
    assert len(lines) == 1
    assert "type changed" in lines[0]
    assert not kept(collection, role)


def test_several_fields_of_one_role_say_it_once() -> None:
    gone = Source(name="x", data_source_id="d", archived_fields=("g1", "g2"))
    _, lines = resolve(gone, schema_with(None))
    assert lines == ["archive: field deleted (archive is not filtered)"]
