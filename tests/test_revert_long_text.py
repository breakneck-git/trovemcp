"""The revert of a write puts back a text that Notion gives in one object longer than an
object of a write may be: it goes in objects of 2000 UTF-16 units, each with the marks and
the link of the whole.

Notion makes one object of those of the same marks in the title of a page, so a title of
over 2000 units written by Trove is read back so. A rich text property keeps them apart as
sent, but was seen to hold a longer one that Trove did not write. The title of a collection,
and the title and the description of a database, were not seen to hold one.

Every id, name and value is invented.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from daemon import DS_MAIN, Daemon, text
from fake_notion import FakeNotion, database_of
from test_write_admin import admin_daemon, schema_call  # noqa: F401
from test_write_cut_characters import FLAG
from test_write_lost_formatting import (
    PROPS,
    flatten,
    held,
    hold,
    linked,
    lose,
    mention,
    revert,
)

from trove.write_base import TEXT_CHUNK, TEXT_OBJECTS_MAX, units

LONG = {
    "2001 signs": text("x" * 2001),
    "5000 signs": text("x" * 5000),
    "in bold": text("x" * 5000, bold=True),
    "a link": linked("x" * 2001, "https://example.com/a"),
    "emoji": text("x" + "\U0001f331" * 1500),
    "a flag at the cut": text("x" * 1995 + FLAG + "y" * 10),
    "beside other marks and a mention": [
        *text("see "), *text("x" * 2001, italic=True), *mention("Some page"), *text("end")],
}


def sent(fake: FakeNotion, prop: str) -> list[dict]:
    """The text the last PATCH of the page asked for."""
    rich: list[dict] = fake.patches()[-1][1]["properties"][
        {"Name": "enam", "Notes": "enot"}[prop]][PROPS[prop]]
    return rich


def whole(rich: list[dict]) -> list[tuple[Any, ...]]:
    """The text with its marks and links, whatever objects it is cut in."""
    out: list[tuple[Any, ...]] = []
    for item in rich:
        words = item["text"]["content"] if item["type"] == "text" else item["mention"]
        told = (item["type"], item["annotations"], (item.get("text") or {}).get("link"))
        if out and item["type"] == "text" and out[-1][1:] == told:
            out[-1] = (out[-1][0] + words, *told)
        else:
            out.append((words, *told))
    return out


@pytest.mark.parametrize("signs", [2000, 2001, 5000])
def test_a_long_title_trove_wrote_is_put_back(
        daemon: Daemon, fake: FakeNotion, signs: int) -> None:
    said = ("word " * 1000)[:signs - 1] + "z"
    assert flatten(daemon, "Name", said)["ok"]
    assert held(fake, "Name") == text(said)  # one object, as Notion gives it
    done = flatten(daemon, "Name", "short")

    answer = revert(daemon, done)

    assert answer["ok"], answer
    assert held(fake, "Name") == text(said)


@pytest.mark.parametrize("what", LONG)
@pytest.mark.parametrize("prop", PROPS)
def test_a_long_object_of_text_is_put_back_with_its_marks_and_its_link(
        daemon: Daemon, fake: FakeNotion, prop: str, what: str) -> None:
    before = LONG[what]
    hold(daemon, fake, prop, before)
    done = flatten(daemon, prop, "short")

    answer = revert(daemon, done)

    assert answer["ok"], answer
    assert whole(held(fake, prop)) == whole(before)
    assert max(units(item["text"]["content"]) for item in sent(fake, prop)
               if item["type"] == "text") <= TEXT_CHUNK


@pytest.mark.parametrize("landed", [True, False], ids=["landed", "not landed"])
@pytest.mark.parametrize("prop", PROPS)
def test_a_long_text_put_back_is_known_after_a_lost_answer(
        daemon: Daemon, fake: FakeNotion, prop: str, landed: bool) -> None:
    before = LONG["in bold"]
    hold(daemon, fake, prop, before)
    done = flatten(daemon, prop, "short")
    lose(fake, landed=landed)

    answer = revert(daemon, done)

    assert answer["ok"], answer
    assert whole(held(fake, prop)) == whole(before)
    assert daemon.writes()[-1]["state"] == "done"
    assert len(fake.patches()) == (2 if landed else 3)


@pytest.mark.parametrize("dry_run", [False, True], ids=["revert", "dry run"])
@pytest.mark.parametrize("prop", PROPS)
def test_a_text_of_too_many_objects_once_cut_is_refused_before_it_is_sent(
        daemon: Daemon, fake: FakeNotion, prop: str, dry_run: bool) -> None:
    before = [item for n in range(TEXT_OBJECTS_MAX)
              for item in text("x" * (2001 if n == 50 else 3), bold=bool(n % 2))]
    hold(daemon, fake, prop, before)
    done = flatten(daemon, prop, "short")

    answer = daemon.revert(done["write_id"], dry_run=dry_run)

    assert answer["code"] == "invalid_value", answer
    assert f"{prop}: 2298 characters in 101 text objects; one write carries at most 200000" \
        in answer["error"]
    assert len(fake.patches()) == 1


def test_a_revert_of_that_revert_writes_the_text_again(
        daemon: Daemon, fake: FakeNotion) -> None:
    hold(daemon, fake, "Name", LONG["5000 signs"])
    back = revert(daemon, flatten(daemon, "Name", "short"))

    answer = revert(daemon, back)

    assert answer["ok"], answer
    assert held(fake, "Name") == text("short")
    again = revert(daemon, answer)
    assert again["ok"], again
    assert whole(held(fake, "Name")) == whole(LONG["5000 signs"])


def test_a_long_title_of_a_collection_is_put_back(
        daemon: Daemon, fake: FakeNotion) -> None:
    before = text("x" * 2001, bold=True)
    fake.source(DS_MAIN)["title"] = copy.deepcopy(before)
    done = schema_call(daemon, [{"op": "set_title", "title": "Ours"}])
    assert done["ok"], done

    answer = daemon.revert(done["write_id"], "owner")

    assert answer["ok"], answer
    assert whole(fake.source(DS_MAIN)["title"]) == whole(before)


@pytest.mark.parametrize("key", ["title", "description"])
def test_a_long_title_or_description_of_a_database_is_put_back(
        daemon: Daemon, fake: FakeNotion, key: str) -> None:
    before = text("x" * 2001, bold=True)
    fake.database(database_of(DS_MAIN))[key] = copy.deepcopy(before)
    done = daemon.call(op="update_database", profile="owner", collection="example_db",
                      **{key: "Ours"})
    assert done["ok"], done

    answer = daemon.revert(done["write_id"], "owner")

    assert answer["ok"], answer
    assert whole(fake.database(database_of(DS_MAIN))[key]) == whole(before)
