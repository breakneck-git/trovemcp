"""API property objects become the flat form the database stores and MCP answers with."""

from __future__ import annotations

from typing import Any

import pytest

from trove.errors import TroveError, UnknownType
from trove.flatten import PageMeta, answered_after, capped, flatten_page, flatten_value

A = "00000000-0000-4000-8000-0000000000a1"
B = "00000000-0000-4000-8000-0000000000b1"
C = "00000000-0000-4000-8000-0000000000c1"
U1 = "00000000-0000-4000-8000-0000000000d1"
U2 = "00000000-0000-4000-8000-0000000000d2"
PAGE = "00000000-0000-4000-8000-000000000f01"


def text(plain: str) -> dict:
    return {"type": "text", "plain_text": plain, "text": {"content": plain}}


CASES: list[tuple[str, dict[str, Any], Any]] = [
    ("title", {"type": "title", "title": [text("Buy "), text("milk")]}, "Buy milk"),
    ("title-empty", {"type": "title", "title": []}, ""),
    ("rich_text", {"type": "rich_text", "rich_text": [text("a"), text("b")]}, "ab"),
    ("number", {"type": "number", "number": 3.5}, 3.5),
    ("number-null", {"type": "number", "number": None}, None),
    ("select", {"type": "select", "select": {"name": "High", "color": "red"}}, "High"),
    ("select-null", {"type": "select", "select": None}, None),
    (
        "multi_select",
        {"type": "multi_select", "multi_select": [{"name": "b"}, {"name": "a"}]},
        ["a", "b"],
    ),
    ("status", {"type": "status", "status": {"name": "Done"}}, "Done"),
    ("status-null", {"type": "status", "status": None}, None),
    (
        "date",
        {"type": "date", "date": {"start": "2026-10-17", "end": None, "time_zone": None}},
        {"start": "2026-10-17", "end": None, "time_zone": None},
    ),
    ("date-null", {"type": "date", "date": None}, None),
    ("checkbox", {"type": "checkbox", "checkbox": True}, True),
    ("url", {"type": "url", "url": "https://example.test/x"}, "https://example.test/x"),
    ("email", {"type": "email", "email": "someone@example.test"}, "someone@example.test"),
    ("phone_number", {"type": "phone_number", "phone_number": "+000"}, "+000"),
    ("relation", {"type": "relation", "relation": [{"id": B}, {"id": A}]}, [A, B]),
    ("people", {"type": "people", "people": [{"id": U2}, {"id": U1}]}, [U1, U2]),
    (
        "files",
        {
            "type": "files",
            "files": [
                {"name": "a.txt", "type": "external", "external": {"url": "https://example.test/a"}},
                {"name": "b.txt", "type": "file", "file": {"url": "https://example.test/b"}},
            ],
        },
        [
            {"name": "a.txt", "url": "https://example.test/a"},
            # A file Notion hosts: its signed link is not given out.
            {"name": "b.txt", "url": None},
        ],
    ),
    (
        "created_time",
        {"type": "created_time", "created_time": "2026-10-17T07:30:00.000Z"},
        "2026-10-17T07:30:00.000Z",
    ),
    (
        "last_edited_time",
        {"type": "last_edited_time", "last_edited_time": "2026-10-17T08:00:00.000Z"},
        "2026-10-17T08:00:00.000Z",
    ),
    ("created_by", {"type": "created_by", "created_by": {"id": U1}}, U1),
    ("last_edited_by", {"type": "last_edited_by", "last_edited_by": {"id": U2}}, U2),
    ("formula-string", {"type": "formula", "formula": {"type": "string", "string": "x"}}, "x"),
    ("formula-number", {"type": "formula", "formula": {"type": "number", "number": 2}}, 2),
    ("rollup-number", {"type": "rollup", "rollup": {"type": "number", "number": 7}}, 7),
    (
        "rollup-date",
        {"type": "rollup", "rollup": {"type": "date", "date": {"start": "2026-10-17"}}},
        {"start": "2026-10-17"},
    ),
    ("rollup-incomplete", {"type": "rollup", "rollup": {"type": "incomplete", "incomplete": {}}}, None),
    ("unique_id", {"type": "unique_id", "unique_id": {"prefix": "T", "number": 5}}, {"prefix": "T", "number": 5}),
    ("verification", {"type": "verification", "verification": {"state": "verified"}}, {"state": "verified"}),
    ("place", {"type": "place", "place": {"lat": 1.0, "lon": 2.0}}, {"lat": 1.0, "lon": 2.0}),
    ("button", {"type": "button", "button": {}}, None),
]


@pytest.mark.parametrize("prop,expected", [(c[1], c[2]) for c in CASES], ids=[c[0] for c in CASES])
def test_flatten_matches_the_table(prop: dict, expected: Any) -> None:
    assert flatten_value(prop) == expected


def test_rollup_of_relations_nests() -> None:
    prop = {
        "type": "rollup",
        "rollup": {
            "type": "array",
            "array": [
                {"type": "relation", "relation": [{"id": A}]},
                {"type": "relation", "relation": [{"id": B}]},
            ],
        },
    }
    assert flatten_value(prop) == [[A], [B]]


def test_relation_sorted() -> None:
    prop = {"type": "relation", "relation": [{"id": C}, {"id": A}, {"id": B}]}
    assert flatten_value(prop) == [A, B, C]


def test_flatten_page_drops_ids_not_in_schema() -> None:
    meta = PageMeta(
        id=PAGE,
        url="https://example.test/page",
        created_time="2026-10-17T07:30:00.000Z",
        last_edited_time="2026-10-17T08:00:00.000Z",
        in_trash=False,
        version="abc",
    )
    row_props: dict[str, Any] = {
        "p1": {"type": "title", "title": [text("Hello")]},
        "p2": {"type": "number", "number": 1},
        "props_json": {"type": "rich_text", "rich_text": [text("junk")]},
    }
    flat = flatten_page(row_props, meta, {"p1": "Name", "p2": "Count"})
    assert flat == {
        "id": PAGE,
        "url": "https://example.test/page",
        "created_time": "2026-10-17T07:30:00.000Z",
        "last_edited_time": "2026-10-17T08:00:00.000Z",
        "archived": False,
        "version": "abc",
        "Name": "Hello",
        "Count": 1,
    }
    assert list(flat)[:6] == [
        "id", "url", "created_time", "last_edited_time", "archived", "version",
    ]


def test_flatten_page_keeps_system_keys_over_properties_of_the_same_name() -> None:
    meta = PageMeta(
        id=PAGE,
        url="https://example.test/page",
        created_time="2026-10-17T07:30:00.000Z",
        last_edited_time="2026-10-17T08:00:00.000Z",
        in_trash=False,
        version="abc",
    )
    row_props = {
        f"p{n}": {"type": "rich_text", "rich_text": [text("shadow")]}
        for n in range(6)
    }
    names = dict(zip(row_props, ["id", "url", "created_time", "last_edited_time", "archived", "version"]))
    flat = flatten_page(row_props, meta, names)
    assert flat == {
        "id": PAGE,
        "url": "https://example.test/page",
        "created_time": "2026-10-17T07:30:00.000Z",
        "last_edited_time": "2026-10-17T08:00:00.000Z",
        "archived": False,
        "version": "abc",
    }


def test_stripped_file_element_flattens_to_no_url() -> None:
    prop = {"type": "files", "files": [{"name": "a.txt", "type": "file", "file": {}}]}
    assert flatten_value(prop) == [{"name": "a.txt", "url": None}]


def test_unknown_type_raises_unknown_type() -> None:
    with pytest.raises(UnknownType) as caught:
        flatten_value({"type": "hologram", "hologram": {}})
    assert caught.value.type == "hologram"
    assert "hologram" in str(caught.value)
    assert isinstance(caught.value, TroveError)


def _mentions(kind: str, n: int) -> list[dict]:
    return [
        {"type": "mention", "mention": {"type": kind, kind: {"id": f"{i:032d}"}}}
        for i in range(n)
    ]


@pytest.mark.parametrize(
    "prop,expected",
    [
        ({"type": "relation", "relation": [{"id": A}], "has_more": True}, True),
        ({"type": "relation", "relation": [{"id": A}], "has_more": False}, False),
        ({"type": "relation", "relation": [{"id": str(i)} for i in range(24)]}, False),
        ({"type": "relation", "relation": [{"id": str(i)} for i in range(25)]}, True),
        # an explicit has_more wins over the count
        ({"type": "relation", "relation": [{"id": str(i)} for i in range(25)], "has_more": False}, False),
        ({"type": "people", "people": [{"id": str(i)} for i in range(24)]}, False),
        ({"type": "people", "people": [{"id": str(i)} for i in range(25)]}, True),
        ({"type": "rich_text", "rich_text": _mentions("page", 24)}, False),
        ({"type": "rich_text", "rich_text": _mentions("page", 25)}, True),
        ({"type": "title", "title": _mentions("user", 25)}, True),
        ({"type": "rich_text", "rich_text": _mentions("date", 25)}, False),
        ({"type": "select", "select": None}, False),
    ],
    ids=[
        "relation-has-more", "relation-no-more", "relation-24", "relation-25",
        "relation-flag-beats-count", "people-24", "people-25", "text-24-page",
        "text-25-page", "title-25-user", "text-25-date-not-counted", "select",
    ],
)
def test_capped(prop: dict, expected: bool) -> None:
    assert capped(prop) is expected


@pytest.mark.parametrize(("kept", "told"), [
    ({"left_as": "a mark", "fields": {"enam": "a mark"}, "above": ["a page"], "written": 2},
     {"written": 2}),
    ({"left_as": "a mark", "above": ["a page"]}, None),  # as with nothing in the row
    ({}, {}),
    (["above"], ["above"]),
])
def test_the_after_of_a_write_is_answered_without_what_trove_alone_reads(
    kept: object, told: object
) -> None:
    assert answered_after(kept) == told
