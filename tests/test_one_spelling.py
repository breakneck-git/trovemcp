"""A letter typed as one character or as two is one letter to a condition and to a search.

`é` is U+00E9, or `e` with a mark after it (NFC and NFD): one text to who reads it, and
which of them a page holds nobody sees. Whichever it is and whichever is asked for, the
page is found, and a negation leaves it out. An answer gives the text as Notion holds it.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable
from typing import Any

import pytest
from db_fixtures import SyncDb, page_id
from support import empty_fake  # noqa: F401 - fixture
from test_body_index import Host, host  # noqa: F401 - fixture
from test_body_search import DRILL, LADDER, SAW, Bodies, kept, tools_for  # noqa: F401 - fixture
from test_people_answers import ADA, BEN_H, person

from trove import body
from trove.server import Tools
from trove.write_base import Refused

Spelling = Callable[[str], str]


def one(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def two(text: str) -> str:
    return unicodedata.normalize("NFD", text)


@pytest.fixture(params=[(one, two), (two, one), (two, two)],
                ids=["held as one", "held as two", "both as two"])
def spelled(request: pytest.FixtureRequest) -> Any:
    """How a page holds a text, and how it is asked for."""
    return request.param


@pytest.fixture(params=["café", "ёлка"])
def word(request: pytest.FixtureRequest) -> Any:
    return request.param


@pytest.fixture
def named(sync_db: SyncDb, word: str, spelled: tuple[Spelling, Spelling]) -> Tools:
    """Loan 11 has the word in its title, a tag, the name of its member and of its owner,
    loan 12 in none; checkin 41 points at the first and 42 at the second."""
    held = spelled[0](word)
    sync_db.extra = {"loans": {"Marks": ("p301", "multi_select"), "Owner": ("p302", "people")}}
    sync_db.register(["loans"])
    sync_db.put("members", 1, Name=held)
    sync_db.put("members", 2, Name="Amos")
    sync_db.put("loans", 11, Name=held, Marks=sorted([held, "жук"]), Member=[page_id(1)],
                Owner=[person(ADA, held)])
    sync_db.put("loans", 12, Name="Saw", Marks=["жук"], Member=[page_id(2)], Owner=[BEN_H])
    sync_db.put("checkins", 41, Visit="A", Start="2026-10-17", Loan=[page_id(11)])
    sync_db.put("checkins", 42, Visit="B", Start="2026-10-17", Loan=[page_id(12)])
    sync_db.succeed_all()
    return tools_for(sync_db)


def found(tools: Tools, collection: str, where: dict[str, Any]) -> set[str]:
    """Of the two loans and the two checkins, those the condition finds."""
    only = {"any_of": [{"id": page_id(n)} for n in (11, 12, 41, 42)]}
    return {item["id"] for item in tools.query(collection, where={**where, **only})["items"]}


@pytest.mark.parametrize("collection, field, with_it, without", [
    ("loans", "Name", 11, 12), ("loans", "Member", 11, 12), ("loans", "Owner", 11, 12),
    ("checkins", "Loan", 41, 42), ("checkins", "Loan.Name", 41, 42),
    ("checkins", "Loan.Member", 41, 42), ("checkins", "Loan.Owner", 41, 42),
])
def test_a_text_is_found_however_its_letters_are_typed(
    named: Tools, word: str, spelled: tuple[Spelling, Spelling], collection: str, field: str,
    with_it: int, without: int,
) -> None:
    asked = spelled[1](word)
    for test in (asked, {"eq": asked}, {"in": ["none", asked]}, {"contains": asked.upper()}):
        assert found(named, collection, {field: test}) == {page_id(with_it)}, test
    for test in ({"not": asked}, {"not_in": [asked]}):
        assert found(named, collection, {field: test}) == {page_id(without)}, test


def test_a_tag_is_found_however_its_letters_are_typed(
    named: Tools, word: str, spelled: tuple[Spelling, Spelling]
) -> None:
    asked = spelled[1](word)
    for test in ({"contains": asked}, [asked, "жук"], ["жук", asked], {"in": [["жук", asked]]}):
        assert found(named, "loans", {"Marks": test}) == {page_id(11)}, test
    assert found(named, "loans", {"Marks": {"not": [asked, "жук"]}}) == {page_id(12)}
    assert found(named, "checkins", {"Loan.Marks": {"contains": asked}}) == {page_id(41)}
    assert found(named, "checkins", {"Loan.Marks": {"not": asked}}) == {page_id(42)}


def test_a_letter_is_not_found_by_the_letter_without_its_mark(sync_db: SyncDb) -> None:
    """`e` was a part of `é` where a page held it as two characters, and of no other."""
    sync_db.put("loans", 11, Name=two("é"))
    sync_db.succeed_all()
    tools = tools_for(sync_db)
    assert page_id(11) not in found(tools, "loans", {"Name": {"contains": "e"}})
    assert page_id(11) in found(tools, "loans", {"Name": {"contains": "é"}})


def test_an_answer_gives_a_text_as_the_page_holds_it(
    named: Tools, word: str, spelled: tuple[Spelling, Spelling]
) -> None:
    held, where = spelled[0](word), {"Name": spelled[0](word)}
    (item,) = named.query("loans", where=where)["items"]
    assert (item["Name"], item["Marks"]) == (held, sorted([held, "жук"]))
    for group_by in ("Name", "Member", "Marks"):
        assert held in [g["key"] for g in named.aggregate("loans", group_by, where=where)["groups"]]


# --- the body -----------------------------------------------------------------------


def test_a_body_is_found_however_its_letters_are_typed(
    kept: Bodies, sync_db: SyncDb, word: str, spelled: tuple[Spelling, Spelling],  # noqa: F811
) -> None:
    held, asked = spelled[0](word), spelled[1](word)
    sync_db.put("loans", 12, Name=f"Of {held}", Status="Open")
    kept.put(DRILL, f"the {held} by the door")
    kept.put(SAW, "a blade")
    kept.put(LADDER, "rungs")
    kept.read()
    tools = tools_for(sync_db)

    for text in (asked, asked.upper()):
        where = {"body": {"contains": text}}
        assert {i["id"] for i in tools.query("loans", where=where)["items"]} == {DRILL, SAW}
        assert tools.aggregate("loans", "Name", where=where)["item_count"] == 2
        fragments = {i["id"]: i["fragment"] for i in tools.search(text)["items"]}
        assert fragments == {DRILL: one(f"the {word} by the door"), SAW: None}


def test_a_text_for_the_body_is_as_long_as_it_is_read(
    kept: Bodies, sync_db: SyncDb  # noqa: F811
) -> None:
    """Two letters typed as four characters are two, and the index finds three and more."""
    kept.put(DRILL, "йё")
    kept.read()
    tools = tools_for(sync_db)
    asks: list[Callable[[str], Any]] = [
        lambda text: tools.query("loans", where={"body": {"contains": text}}), tools.search]
    for ask in asks:
        with pytest.raises(Refused, match="2$") as refused:
            ask(two("йё"))
        assert refused.value.code == "invalid_value"
        assert ask(two("йёж")) is not None


def test_an_index_of_0_4_0_is_built_again_and_finds_both(
    host: Host, monkeypatch: pytest.MonkeyPatch, spelled: tuple[Spelling, Spelling],  # noqa: F811
) -> None:
    """It held a text as the page does; until it is built again an answer says so."""
    page, held, asked = page_id(11), spelled[0]("ёлка"), spelled[1]("ёлка")
    host.kept.put(page, held)
    with monkeypatch.context() as patch:
        patch.setattr(body, "TEXT_REV", 1)
        host.start()
        host.drain()
        (rowid,) = host.conn.execute("SELECT rowid FROM pages WHERE id = ?", (page,)).fetchone()
        host.conn.execute("DELETE FROM body_search WHERE rowid = ?", (rowid,))
        host.conn.execute("INSERT INTO body_search(rowid, text) VALUES (?, ?)", (rowid, held))
        assert not host.rebuilding()
    assert host.rebuilding()

    host.start()
    host.drain()

    assert not host.rebuilding()
    assert host.found(asked) == {page}
