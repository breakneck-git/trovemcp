"""A title or a rich text whose write lost its answer, told by its marks and its links
as well as by its words.

A text of the same words may differ in its formatting alone: the write that only takes
the bold off, or puts it back, has not landed where the words are there and the bold is
not as sent. What Notion itself makes of a text it keeps (the pieces it is cut in, the
form of an address, the name a mention shows) is no difference.

Every id, name and value is invented.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from fake_notion import FakeNotion
from test_write_daemon import DS_MAIN, MAIN, NOW, P1, Daemon, main_page, page_id, text
from test_write_trash_window import assert_unknown

from trove.sync import passes

PROPS = {"Name": "title", "Notes": "rich_text"}
TARGET = f"^/v1/pages/{P1}$"


def linked(words: str, url: str) -> list[dict]:
    (item,) = text(words)
    return [{**item, "text": {"content": words, "link": {"url": url}}, "href": url}]


def mention(shown: str) -> list[dict]:
    (item,) = text(shown)
    del item["text"]
    return [{**item, "type": "mention",
             "mention": {"type": "page", "page": {"id": page_id(300)}}}]


def page_link(shown: str) -> list[dict]:
    """A mention of a page as Notion answers: the address beside what was sent."""
    return [{**item, "href": "https://www.example.com/" + page_id(300).replace("-", "")}
            for item in mention(shown)]


def person(name: str) -> list[dict]:
    """A mention of a person: Notion gives the name in the object too."""
    return [{**item, "mention": {"type": "user", "user": {
        "object": "user", "id": page_id(301), "name": name}}} for item in mention(f"@{name}")]


FORMATTED = {
    "bold": text("same", bold=True),
    "code": text("same", code=True),
    "a colour": text("same", color="red"),
    "a link": linked("same", "https://example.com/a"),
    "a part in bold": [*text("sa"), *text("me", bold=True)],
}


def hold(d: Daemon, fake: FakeNotion, prop: str, rich: list[dict]) -> None:
    """P1 with `rich` in `prop`, in Notion and in Trove."""
    page = main_page(1)
    page["properties"][prop][PROPS[prop]] = copy.deepcopy(rich)
    fake.put_page(DS_MAIN, page)
    passes.full_pass(d.conn, d.client, d.settings, MAIN, NOW)


def held(fake: FakeNotion, prop: str) -> list[dict]:
    rich: list[dict] = fake.page(P1)["properties"][prop][PROPS[prop]]
    return rich


def flatten(d: Daemon, prop: str, words: str = "same") -> dict:
    """`words` written as plain text over what the property holds."""
    return d.call(profile="editor", page_id=P1, expected_version=d.version(P1),
                  properties={prop: words}, allow_flatten=True)


def revert(d: Daemon, done: dict) -> dict:
    assert done["ok"], done
    return d.call(op="revert", profile="editor", write_id=done["write_id"])


def lose(fake: FakeNotion, *, landed: bool) -> None:
    """The answer to the next PATCH is lost, the write in Notion or not."""
    fake.fail(TARGET, 502, times=1, method="PATCH", applied=landed)


def once_patched(fake: FakeNotion, prop: str, rich: list[dict], *, patches: int) -> None:
    """Notion holds `rich` in `prop` from the first read after that many PATCHes."""
    def put() -> None:
        if len(fake.patches()) == patches:
            fake.page(P1)["properties"][prop][PROPS[prop]] = copy.deepcopy(rich)

    fake.slow("GET", put)


@pytest.mark.parametrize("what", FORMATTED)
@pytest.mark.parametrize("prop", PROPS)
def test_formatting_not_taken_off_by_a_write_that_did_not_land_is_taken_off_by_the_next(
        daemon: Daemon, fake: FakeNotion, prop: str, what: str) -> None:
    hold(daemon, fake, prop, FORMATTED[what])
    lose(fake, landed=False)

    answer = flatten(daemon, prop)

    assert answer["ok"], answer
    assert held(fake, prop) == text("same")
    assert len(fake.patches()) == 2


@pytest.mark.parametrize("what", FORMATTED)
@pytest.mark.parametrize("prop", PROPS)
def test_formatting_not_put_back_by_a_revert_that_did_not_land_is_put_back_by_the_next(
        daemon: Daemon, fake: FakeNotion, prop: str, what: str) -> None:
    hold(daemon, fake, prop, FORMATTED[what])
    done = flatten(daemon, prop)
    lose(fake, landed=False)

    answer = revert(daemon, done)

    assert answer["ok"], answer
    assert held(fake, prop) == FORMATTED[what]
    assert len(fake.patches()) == 3


@pytest.mark.parametrize("prop", PROPS)
def test_a_plain_text_that_landed_is_not_sent_again(
        daemon: Daemon, fake: FakeNotion, prop: str) -> None:
    hold(daemon, fake, prop, FORMATTED["bold"])
    lose(fake, landed=True)

    answer = flatten(daemon, prop)

    assert answer["ok"], answer
    assert held(fake, prop) == text("same")
    assert len(fake.patches()) == 1


# What a revert puts back, and what Notion holds once it landed, where it is not that.
KEPT: dict[str, tuple[list[dict], list[dict] | None]] = {
    "text, a link and code": (
        [*text("see "), *linked("there", "https://example.com/a"), *text(" or "),
         *text("run()", code=True)], None),
    "an address in another form": (
        linked("there", "HTTPS://Example.com"), linked("there", "https://example.com/")),
    "pieces made one": ([*text("sa"), *text("me")], text("same")),
    "a mention of a page renamed since": (
        [*text("by "), *mention("Old name")], [*text("by "), *mention("New name")]),
    "a mention with the address of a page renamed since": (
        [*text("by "), *page_link("Old name")], [*text("by "), *page_link("New name")]),
    "a mention of a person renamed since": (
        [*text("by "), *person("Old Name")], [*text("by "), *person("New Name")]),
}


@pytest.mark.parametrize("what", KEPT)
@pytest.mark.parametrize("prop", PROPS)
def test_a_formatted_text_that_landed_is_not_sent_again(
        daemon: Daemon, fake: FakeNotion, prop: str, what: str) -> None:
    before, kept = KEPT[what]
    hold(daemon, fake, prop, before)
    done = flatten(daemon, prop, "other")
    lose(fake, landed=True)
    once_patched(fake, prop, kept or before, patches=2)

    answer = revert(daemon, done)

    assert answer["ok"], answer
    assert daemon.writes()[-1]["state"] == "done"
    assert len(fake.patches()) == 2


@pytest.mark.parametrize("theirs", [
    text("Ours", bold=True), linked("Ours", "https://example.com/a")], ids=["bold", "a link"])
@pytest.mark.parametrize("prop", PROPS)
def test_the_words_sent_formatted_by_someone_leave_the_outcome_unknown(
        daemon: Daemon, fake: FakeNotion, prop: str, theirs: list[dict]) -> None:
    """Not as it was nor as sent: written over, their formatting would be lost."""
    lose(fake, landed=True)
    once_patched(fake, prop, theirs, patches=1)

    answer: dict[str, Any] = flatten(daemon, prop, "Ours")

    assert_unknown(daemon, answer)
    assert held(fake, prop) == theirs
    assert len(fake.patches()) == 1
