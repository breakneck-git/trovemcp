"""`version` hashes only what a writer could change."""

from __future__ import annotations

import copy
import json

import pytest

from trove.flatten import READ_ONLY_TYPES, strip_volatile
from trove.version import page_version, read_json, stored_version

A = "00000000-0000-4000-8000-0000000000a1"
B = "00000000-0000-4000-8000-0000000000b1"
C = "00000000-0000-4000-8000-0000000000c1"
U1 = "00000000-0000-4000-8000-0000000000d1"
U2 = "00000000-0000-4000-8000-0000000000d2"


PLAIN = {
    "bold": False, "italic": False, "strikethrough": False,
    "underline": False, "code": False, "color": "default",
}


def text(content: str) -> dict:
    return {
        "type": "text",
        "text": {"content": content, "link": None},
        "annotations": dict(PLAIN),
        "plain_text": content,
        "href": None,
    }


def user_mention(user_id: str, name: str) -> dict:
    return {
        "type": "mention",
        "mention": {"type": "user", "user": {"object": "user", "id": user_id, "name": name}},
        "annotations": dict(PLAIN),
        "plain_text": f"@{name}",
        "href": None,
    }


def props() -> dict:
    return {
        "t": {"id": "t", "type": "title", "title": [text("Hi")]},
        "rt": {
            "id": "rt",
            "type": "rich_text",
            "rich_text": [text("see "), user_mention(U1, "Ann")],
        },
        "s": {"id": "s", "type": "select", "select": {"id": "o1", "name": "High", "color": "red"}},
        "r": {"id": "r", "type": "relation", "relation": [{"id": A}, {"id": B}], "has_more": False},
        "m": {"id": "m", "type": "multi_select", "multi_select": [{"name": "a"}, {"name": "b"}]},
        "p": {
            "id": "p",
            "type": "people",
            "people": [
                {"object": "user", "id": U1, "name": "Ann", "avatar_url": "https://example.test/a1"},
                {"object": "user", "id": U2, "name": "Bob", "avatar_url": "https://example.test/b1"},
            ],
        },
        "f": {"id": "f", "type": "formula", "formula": {"type": "number", "number": 1}},
        "ro": {"id": "ro", "type": "rollup", "rollup": {"type": "number", "number": 1}},
        "le": {"id": "le", "type": "last_edited_time", "last_edited_time": "2026-10-17T08:00:00.000Z"},
        "u": {"id": "u", "type": "unique_id", "unique_id": {"prefix": "T", "number": 5}},
        "b": {"id": "b", "type": "button", "button": {}},
        "v": {
            "id": "v",
            "type": "verification",
            "verification": {
                "state": "verified",
                "date": {"start": "2026-10-01", "end": "2027-10-01"},
                "verified_by": {"id": U1, "name": "Ann"},
            },
        },
        "d": {"id": "d", "type": "date", "date": {"start": "2026-10-17", "end": None, "time_zone": None}},
        "fl": {
            "id": "fl",
            "type": "files",
            "files": [
                {
                    "name": "a.txt",
                    "type": "file",
                    "file": {"url": "https://example.test/signed-1", "expiry_time": "2026-10-17T09:00:00.000Z"},
                },
                {"name": "b.txt", "type": "external", "external": {"url": "https://example.test/b"}},
            ],
        },
    }


def test_read_only_types_is_n1_verbatim() -> None:
    assert READ_ONLY_TYPES == frozenset(
        {
            "formula",
            "rollup",
            "created_time",
            "created_by",
            "last_edited_time",
            "last_edited_by",
            "unique_id",
            "button",
        }
    )


def test_version_is_sha256_hex() -> None:
    v = page_version(props())
    assert len(v) == 64 and int(v, 16) >= 0


def test_version_ignores_read_only() -> None:
    base = page_version(props())
    changed = props()
    changed["f"]["formula"]["number"] = 99
    changed["ro"]["rollup"]["number"] = 99
    changed["le"]["last_edited_time"] = "2027-01-01T00:00:00.000Z"
    changed["u"]["unique_id"]["number"] = 6
    changed["b"]["button"] = {"label": "x"}
    assert page_version(changed) == base


def edit_select(p: dict) -> None:
    p["s"]["select"] = {"id": "o2", "name": "Low", "color": "red"}


def edit_verification(p: dict) -> None:
    p["v"]["verification"]["state"] = "unverified"


def edit_title_text(p: dict) -> None:
    p["t"]["title"][0]["text"]["content"] = "Bye"


def edit_annotations(p: dict) -> None:
    p["t"]["title"][0]["annotations"]["bold"] = True


def edit_mention_id(p: dict) -> None:
    p["rt"]["rich_text"][1]["mention"]["user"]["id"] = U2


def edit_relation(p: dict) -> None:
    p["r"]["relation"][0]["id"] = C


def edit_person(p: dict) -> None:
    p["p"]["people"][0]["id"] = C


def edit_date(p: dict) -> None:
    p["d"]["date"]["start"] = "2026-10-18"


@pytest.mark.parametrize(
    "edit",
    [edit_select, edit_verification, edit_title_text, edit_annotations,
     edit_mention_id, edit_relation, edit_person, edit_date],
)
def test_version_changes_on_writable(edit) -> None:
    base = page_version(props())
    changed = props()
    edit(changed)
    assert page_version(changed) != base


def test_version_ignores_derived() -> None:
    base = page_version(props())
    derived = props()
    derived["p"]["people"][0]["name"] = "Anna"
    derived["p"]["people"][0]["avatar_url"] = "https://example.test/a2"
    mention = derived["rt"]["rich_text"][1]
    mention["plain_text"] = "@Anna"
    mention["href"] = "https://example.test/u"
    mention["mention"]["user"]["name"] = "Anna"
    derived["s"]["select"] = {"id": "o1", "name": "Urgent", "color": "blue"}
    derived["v"]["verification"]["state"] = "expired"
    derived["v"]["verification"]["verified_by"]["name"] = "Anna"
    assert page_version(derived) == base


def test_version_capped_is_opaque() -> None:
    def relation(ids: list[str], has_more: bool) -> dict:
        return {"id": "r", "type": "relation", "relation": [{"id": i} for i in ids], "has_more": has_more}

    def people(ids: list[str]) -> dict:
        return {"id": "p", "type": "people", "people": [{"id": i} for i in ids]}

    ids = [f"00000000-0000-4000-8000-{n:012d}" for n in range(60)]
    assert page_version({"r": relation(ids[:25], True)}) == page_version({"r": relation(ids[30:55], True)})
    assert page_version({"p": people(ids[:25])}) == page_version({"p": people(ids[30:55])})
    assert page_version({"r": relation(ids[:2], False)}) != page_version({"r": relation(ids[1:3], False)})
    assert page_version({"p": people(ids[:24])}) != page_version({"p": people(ids[1:25])})


def test_version_ignores_file_url() -> None:
    base = page_version(props())
    refetched = props()
    refetched["fl"]["files"][0]["file"] = {
        "url": "https://example.test/signed-2",
        "expiry_time": "2026-10-17T10:00:00.000Z",
    }
    assert page_version(refetched) == base
    renamed = props()
    renamed["fl"]["files"][0]["name"] = "c.txt"
    assert page_version(renamed) != base


def test_version_changes_on_external_url() -> None:
    base = page_version(props())
    changed = props()
    changed["fl"]["files"][1]["external"]["url"] = "https://example.test/other"
    assert page_version(changed) != base


def test_strip_volatile_keeps_external_url() -> None:
    stripped = strip_volatile(props())
    assert stripped["fl"]["files"][0] == {"name": "a.txt", "type": "file", "file": {}}
    assert stripped["fl"]["files"][1] == {
        "name": "b.txt",
        "type": "external",
        "external": {"url": "https://example.test/b"},
    }


def test_strip_volatile_does_not_mutate_input() -> None:
    before = props()
    snapshot = copy.deepcopy(before)
    strip_volatile(before)
    assert before == snapshot


def test_version_stable_under_relation_order() -> None:
    base = page_version(props())
    shuffled = props()
    shuffled["r"]["relation"].reverse()
    shuffled["m"]["multi_select"].reverse()
    shuffled["p"]["people"].reverse()
    assert page_version(shuffled) == base


def test_version_stable_under_dict_key_order() -> None:
    base = page_version(props())
    original = props()
    reordered = {k: dict(reversed(list(v.items()))) for k, v in reversed(list(original.items()))}
    assert page_version(reordered) == base


def test_version_does_not_mutate_input() -> None:
    before = props()
    # Unsorted, so sorting in place instead of on a copy would show.
    before["r"]["relation"].reverse()
    before["m"]["multi_select"].reverse()
    before["p"]["people"].reverse()
    snapshot = copy.deepcopy(before)
    page_version(before)
    assert before == snapshot


def template_mention(value: dict) -> dict:
    return {
        "type": "mention",
        "mention": {"type": "template_mention", "template_mention": value},
        "annotations": dict(PLAIN),
        "plain_text": "@Today",
        "href": None,
    }


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ({"type": "template_mention_date", "template_mention_date": "today"},
         {"type": "template_mention_date", "template_mention_date": "now"}),
        ({"type": "template_mention_user", "template_mention_user": "me"},
         {"type": "template_mention_date", "template_mention_date": "now"}),
    ],
)
def test_version_changes_when_a_template_mention_changes(before: dict, after: dict) -> None:
    # today -> now is an edit a writer made; the mention has no id to tell them apart.
    def page(value: dict) -> dict:
        return {"rt": {"id": "rt", "type": "rich_text", "rich_text": [template_mention(value)]}}

    assert page_version(page(before)) != page_version(page(after))
    assert page_version(page(before)) == page_version(page(copy.deepcopy(before)))


def test_schema_hash_is_canonical() -> None:
    """The same properties in another key order hash alike; another value does not."""
    from trove.version import schema_hash

    a = {"Name": {"id": "a", "type": "title", "title": {}},
         "Size": {"id": "b", "type": "number", "number": {"format": "number"}}}
    b = {"Size": {"number": {"format": "number"}, "type": "number", "id": "b"},
         "Name": {"title": {}, "type": "title", "id": "a"}}
    assert schema_hash(a) == schema_hash(b)
    assert len(schema_hash(a)) == 64
    c = {**a, "Size": {"id": "b", "type": "number", "number": {"format": "percent"}}}
    assert schema_hash(c) != schema_hash(a)


def _who(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012x}"


def test_stored_version_of_a_text_of_more_mentions_than_a_page_shows_is_whole() -> None:
    # The sync stores the text whole; its column is the version of the page as
    # listed, the text cut to its first 25 mentions. A write reads the text whole.
    whole = {"rt": {"id": "rt", "type": "rich_text",
                    "rich_text": [user_mention(_who(i), "A") for i in range(30)]}}
    cut = copy.deepcopy(whole)
    cut["rt"]["rich_text"] = cut["rt"]["rich_text"][:25]
    column = page_version(cut)

    assert stored_version(whole, None) == page_version(whole, {}) != column


def test_stored_version_of_a_page_with_no_list_cut_is_that_of_the_page_as_listed() -> None:
    props = {"rel": {"id": "rel", "type": "relation", "relation": [{"id": A}]}}

    assert stored_version(props, None) == page_version(props)


def test_stored_version_of_a_list_not_read_whole_is_that_of_any_slice_of_it() -> None:
    def held(*ids: str) -> dict:
        return {"rel": {"id": "rel", "type": "relation", "relation": [{"id": i} for i in ids]}}

    cut = json.dumps({"rel": {"known": 1}})

    assert stored_version(held(A), cut) == stored_version(held(), cut) != \
        stored_version(held(A), None)


def test_a_text_that_could_not_be_read_whole_hashes_as_a_slice_of_any_members() -> None:
    def titled(first: int) -> dict:
        return {"rt": {"id": "rt", "type": "rich_text",
                       "rich_text": [user_mention(_who(first + i), "A") for i in range(25)]}}

    unread = {"rt": {"known": 25}}

    assert page_version(titled(0), unread) == page_version(titled(5), unread)
    assert page_version(titled(0), {}) != page_version(titled(5), {})


@pytest.mark.parametrize("half", ["d83d", "D83D", "d9aB", "daff", "dBff", "dc00", "ddFf", "dEad", "dfff"])
def test_half_of_a_character_is_not_read(half: str) -> None:
    """Either half, whatever the case of its digits: no database could take it back."""
    with pytest.raises(ValueError):
        read_json(f'{{"a": "\\u{half}"}}')


def test_a_whole_character_escaped_as_its_two_halves_is_read() -> None:
    assert read_json('{"a": "\\ud83d\\ude00"}') == {"a": "\N{GRINNING FACE}"}


@pytest.mark.parametrize("kept", [b'{"a": 1}', b"\xff"], ids=["JSON", "no text"])
def test_bytes_are_not_read(kept: bytes) -> None:
    with pytest.raises(ValueError):
        read_json(kept)
