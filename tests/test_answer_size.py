"""How large an answer of `query` and of `list_writes` grows.

`query` lists items up to `limit`, and stops sooner when the items grow past
`ANSWER_CHARS_MAX` characters as JSON: then it says so, `cut: "chars"`, and
where to page on, `next_offset`. The first item comes whatever its size. A cut
by `limit` reads as before. `search` keeps its own `limit` and is not cut.

`list_writes` lists each row's `before` and `after` up to `WRITE_VALUE_CHARS_MAX`
characters of JSON; a longer one is `null` with `<key>_cut` and `<key>_chars`,
and the row asked for by `id` carries it whole. The rows stop past
`ANSWER_CHARS_MAX` as well, saying `cut` and `next_before_id`.

The database is the synthetic file of `db_fixtures`; every name is invented.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from db_fixtures import NOW_DT, SyncDb, page_id, settings_for
from support import empty_fake  # noqa: F401 - fixture
from test_body_search import Bodies, kept, kept_settings  # noqa: F401 - fixtures

from trove.catalog import PARSED_CHARS_MAX, Catalog
from trove.server import Tools
from trove.version import canonical_json
from trove.write_base import Refused
from trove.write_protocol import ANSWER_CHARS_MAX, WRITE_VALUE_CHARS_MAX

# A title long enough that a few of them pass the bound of an answer.
LONG = ANSWER_CHARS_MAX // 4


def tools_for(sync_db: SyncDb) -> Tools:
    return Tools(Catalog(settings_for(sync_db.path), now=lambda: NOW_DT))


def search_tools(sync_db: SyncDb) -> Tools:
    """Tools over the file with bodies kept for loans, as `search` needs them."""
    return Tools(Catalog(kept_settings(sync_db), now=lambda: NOW_DT))


def size(answer: dict[str, Any]) -> int:
    return len(json.dumps(answer, ensure_ascii=False))


def long_loans(sync_db: SyncDb, count: int, chars: int = LONG) -> list[str]:
    """`count` loans after the fixture's own, each titled with `chars` characters."""
    return [sync_db.put("loans", 100 + n, Name=f"{n:03d}" + "w" * chars, Status="Open")
            for n in range(count)]


# -- query ---------------------------------------------------------------------


def test_a_query_past_the_bound_of_characters_stops_and_says_where_to_page_on(
    sync_db: SyncDb,
) -> None:
    long_loans(sync_db, 8)
    tools = tools_for(sync_db)

    first = tools.query("loans", sort="Name", limit=1000)

    assert first["count"] == 10
    assert first["cut"] == "chars"
    assert 0 < first["returned"] < 10
    assert first["returned"] == len(first["items"])
    assert first["next_offset"] == first["returned"]
    assert size(first) < ANSWER_CHARS_MAX + 10_000

    seen = [item["id"] for item in first["items"]]
    offset = first["next_offset"]
    # A page for each item at most: an offset that never ends fails, and hangs nothing.
    for _ in range(first["count"]):
        if offset is None:
            break
        page = tools.query("loans", sort="Name", limit=1000, offset=offset)
        seen += [item["id"] for item in page["items"]]
        offset = page.get("next_offset")
    assert offset is None
    assert len(seen) == len(set(seen)) == 10


def test_a_query_cut_by_its_limit_alone_says_nothing_of_characters(sync_db: SyncDb) -> None:
    long_loans(sync_db, 2, chars=100)

    answer = tools_for(sync_db).query("loans", limit=2)

    assert answer["count"] == 4
    assert answer["returned"] == 2
    assert "cut" not in answer
    assert "next_offset" not in answer


def test_an_item_larger_than_the_bound_comes_alone(sync_db: SyncDb) -> None:
    long_loans(sync_db, 2, chars=ANSWER_CHARS_MAX * 2)

    answer = tools_for(sync_db).query("loans", sort="Name", limit=10, offset=1)

    assert answer["returned"] == 1
    assert len(answer["items"]) == 1
    assert answer["cut"] == "chars"
    assert answer["next_offset"] == 2


def test_search_keeps_its_own_limit_and_is_not_cut(
    kept: Bodies, sync_db: SyncDb,  # noqa: F811 - the fixture
) -> None:
    pages = long_loans(sync_db, 8)
    sync_db.succeed_all()
    for page in pages:
        kept.put(page, "oil the hinge")
    kept.read()

    answer = search_tools(sync_db).search("hinge", limit=1000)

    assert answer["count"] == answer["returned"] == 8
    assert size(answer) > ANSWER_CHARS_MAX
    assert "cut" not in answer


# -- writes --------------------------------------------------------------------


def journal(sync_db: SyncDb, before: Any, after: Any, n: int = 1) -> list[int]:
    """`n` done writes to loan 11, holding `before` and `after`; their ids, oldest first."""
    ids: list[int] = []
    for _ in range(n):
        cursor = sync_db.conn.execute(
            "INSERT INTO writes(created_at, op, target_kind, target_id, state, "
            "before_json, after_json) VALUES ('2026-10-18T07:00:00.000Z', 'update_page', "
            "'page', ?, 'done', ?, ?)",
            (page_id(11), canonical_json(before), canonical_json(after)))
        assert cursor.lastrowid is not None
        ids.append(cursor.lastrowid)
    sync_db.conn.commit()
    return ids


BIG = {"p001": {"type": "title", "title": [{"plain_text": "v" * (WRITE_VALUE_CHARS_MAX * 3)}]}}
SMALL = {"p002": {"type": "status", "status": {"name": "Open"}}}


def test_a_long_before_is_left_out_of_the_list_and_says_how_long(sync_db: SyncDb) -> None:
    journal(sync_db, BIG, SMALL)

    row = tools_for(sync_db).list_writes()["writes"][0]

    assert row["before"] is None
    assert row["before_cut"] is True
    assert row["before_chars"] == len(json.dumps(BIG))
    assert row["after"] == SMALL
    assert "after_cut" not in row


def test_what_the_list_does_not_show_does_not_count_against_the_bound(
    sync_db: SyncDb,
) -> None:
    """A row keeps for Trove each property of the page as the write left it, and a row an
    older version wrote may hold the signed link of a file: neither is answered."""
    held = {f"p{n:03}": "f" * 20 for n in range(100)}
    icon = {"type": "file", "file": {"url": "https://example.test/" + "s" * 3000}}
    journal(sync_db, {"icon": icon}, {**SMALL, "fields": held})

    row = tools_for(sync_db).list_writes()["writes"][0]

    assert row["before"] == {"icon": {"type": "file", "file": {}}}
    assert row["after"] == SMALL
    assert not {"before_cut", "after_cut", "before_chars", "after_chars"} & set(row)


def test_a_long_after_says_how_long_what_it_would_show_is(sync_db: SyncDb) -> None:
    journal(sync_db, SMALL, {**BIG, "fields": {"p001": "f" * 100}})

    row = tools_for(sync_db).list_writes()["writes"][0]

    assert row["after"] is None
    assert row["after_cut"] is True
    assert row["after_chars"] == len(json.dumps(BIG))


def sized(chars: int, letter: str) -> dict[str, str]:
    """An object of `chars` characters of JSON as answered, filled with `letter`."""
    return {"text": letter * (chars - len(json.dumps({"text": ""})))}


@pytest.mark.parametrize("letter", ["v", "ж"], ids=["latin", "not escaped as answered"])
def test_a_value_of_exactly_the_bound_is_shown_and_one_longer_is_not(
    sync_db: SyncDb, letter: str
) -> None:
    exact = sized(WRITE_VALUE_CHARS_MAX, letter)
    journal(sync_db, exact, sized(WRITE_VALUE_CHARS_MAX + 1, letter))

    row = tools_for(sync_db).list_writes()["writes"][0]

    assert row["before"] == exact
    assert (row["after"], row["after_chars"]) == (None, WRITE_VALUE_CHARS_MAX + 1)


def test_a_stored_text_past_the_bound_of_reading_is_left_out_unread(sync_db: SyncDb) -> None:
    """What it would show is short, but is not looked for: the length told is of the text
    as the row holds it. One of exactly the bound is read, and measured as ever."""
    def held(chars: int) -> dict[str, Any]:
        rest = len(canonical_json({**SMALL, "fields": {"text": ""}}))
        return {**SMALL, "fields": {"text": "f" * (chars - rest)}}

    past, at = held(PARSED_CHARS_MAX + 1), held(PARSED_CHARS_MAX)
    assert (len(canonical_json(past)), len(canonical_json(at))) == (PARSED_CHARS_MAX + 1,
                                                                    PARSED_CHARS_MAX)
    [one, two] = [journal(sync_db, SMALL, after)[0] for after in (past, at)]

    rows = {row["id"]: row for row in tools_for(sync_db).list_writes()["writes"]}

    assert rows[one]["after"] is None
    assert (rows[one]["after_cut"], rows[one]["after_chars"]) == (True, PARSED_CHARS_MAX + 1)
    assert rows[two]["after"] == SMALL
    whole = tools_for(sync_db).list_writes(id=one)["writes"][0]
    assert whole["after"] == SMALL


def test_the_row_asked_for_by_id_comes_whole(sync_db: SyncDb) -> None:
    [one, two] = journal(sync_db, BIG, SMALL, n=2)

    answer = tools_for(sync_db).list_writes(id=one)

    assert answer["count"] == 1
    assert [row["id"] for row in answer["writes"]] == [one]
    assert answer["writes"][0]["before"] == BIG
    assert "before_cut" not in answer["writes"][0]
    assert two != one


@pytest.mark.parametrize("more", [0, WRITE_VALUE_CHARS_MAX, PARSED_CHARS_MAX],
                         ids=["short", "long", "too long to read"])
@pytest.mark.parametrize("spoiled", [
    '{"p002": {"type": "sta', "[" * 50_000, '{"p002": "\\ud800"}', '{"icon": {"type": ["file"]}}',
    '{"cover": {"type": {"file": 1}}}',
], ids=["cut short", "too deep", "half a character", "a file whose type is a list",
        "a file whose type is an object"])
def test_a_row_that_cannot_be_read_comes_without_what_it_held(
    sync_db: SyncDb, spoiled: str, more: int
) -> None:
    """The rows beside it come as ever."""
    spoiled = spoiled[0] + " " * more + spoiled[1:]
    [older, one, newer] = journal(sync_db, SMALL, SMALL, n=3)
    sync_db.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?", (spoiled, one))
    sync_db.conn.commit()

    listed = tools_for(sync_db).list_writes()["writes"]
    (alone,) = tools_for(sync_db).list_writes(id=one)["writes"]

    assert [(row["id"], row.get("before")) for row in listed if row["id"] != one] == [
        (newer, SMALL), (older, SMALL)]
    [there] = [row for row in listed if row["id"] == one]
    if len(spoiled) > PARSED_CHARS_MAX:  # left out unread
        assert (there["before"], there["before_chars"]) == (None, len(spoiled))
    else:
        assert "before" not in there and "before_cut" not in there
    assert "before" not in alone and alone["after"] == SMALL
    assert alone["op"] == "update_page" and alone["state"] == "done"


def test_an_id_with_no_row_is_an_empty_list(sync_db: SyncDb) -> None:
    journal(sync_db, SMALL, SMALL)

    answer = tools_for(sync_db).list_writes(id=999)

    assert answer["count"] == 0
    assert answer["writes"] == []


def test_id_and_before_id_together_are_refused(sync_db: SyncDb) -> None:
    with pytest.raises(Refused) as caught:
        tools_for(sync_db).list_writes(id=1, before_id=2)
    assert caught.value.code == "invalid_value"


def test_an_id_no_row_has_is_refused_by_the_tool_that_gives_the_ids(sync_db: SyncDb) -> None:
    with pytest.raises(Refused, match=": id is the id of a row of `list_writes`, 1 or more, not 0$"):
        tools_for(sync_db).list_writes(id=0)


def test_writes_past_the_bound_of_characters_stop_and_page_on_by_before_id(
    sync_db: SyncDb,
) -> None:
    half = {"p001": {"type": "title", "title": [
        {"plain_text": "h" * (WRITE_VALUE_CHARS_MAX - 200)}]}}
    ids = journal(sync_db, half, half, n=60)
    tools = tools_for(sync_db)

    first = tools.list_writes(limit=100)

    assert first["cut"] == "chars"
    assert 0 < first["count"] < 60
    assert size(first) < ANSWER_CHARS_MAX + 10_000
    assert first["next_before_id"] == first["writes"][-1]["id"]

    seen = [row["id"] for row in first["writes"]]
    before_id = first["next_before_id"]
    for _ in ids:
        if before_id is None:
            break
        page = tools.list_writes(limit=100, before_id=before_id)
        seen += [row["id"] for row in page["writes"]]
        before_id = page.get("next_before_id")
    assert before_id is None
    assert seen == sorted(ids, reverse=True)


def test_writes_under_the_bound_say_nothing_of_characters(sync_db: SyncDb) -> None:
    journal(sync_db, SMALL, SMALL, n=3)

    answer = tools_for(sync_db).list_writes(limit=2)

    assert answer["count"] == 2
    assert "cut" not in answer
    assert "next_before_id" not in answer
