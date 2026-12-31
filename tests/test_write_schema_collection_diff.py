"""`collection_diff` of the answer of a schema change: the title and the icon of the
collection as they were and as the change left them.

`diff` names properties only; a property may itself be named `title`, `icon` or
`collection_diff`, so what is the collection's own has its own key.

The daemon is that of `daemon.py`, the profiles those of
`test_write_admin`. Every id, name and value is invented.
"""

from __future__ import annotations

from typing import Any

import pytest
from daemon import DS_MAIN, Daemon
from fake_notion import FakeNotion, database_of
from test_write_admin import (
    SOURCE,
    admin_daemon,  # noqa: F401 - fixture
    answer_patch_as,
    schema_call,
    source_patches,
    words,
)
from test_write_place_repeat import _wait_out

TITLE = {"op": "set_title", "title": "Ours"}
ICON = {"op": "set_icon", "icon": "🌱"}
DB_MAIN = database_of(DS_MAIN)
CACTUS = {"type": "emoji", "emoji": "🌵"}


def done(answer: dict) -> dict:
    assert answer["ok"] is True, answer
    return answer


def rename(old: str, new: str) -> dict:
    return {"op": "rename_property", "property": old, "name": new}


def revert(d: Daemon, answer: dict, **request: object) -> dict:
    return done(d.call(op="revert", profile="owner", write_id=answer["write_id"], **request))


# -- what the call changed, and only that -------------------------------------------


def test_the_title_and_the_icon_a_change_set_are_shown_as_they_were_and_are(
    daemon: Daemon,
) -> None:
    answer = done(schema_call(daemon, [TITLE, ICON]))

    assert answer["collection_diff"] == {"title": ["", "Ours"], "icon": [None, "🌱"]}
    assert answer["diff"] == {}


@pytest.mark.parametrize(("change", "shown"), [
    (TITLE, {"title": ["", "Ours"]}),
    (ICON, {"icon": [None, "🌱"]}),
], ids=["title", "icon"])
def test_only_what_the_change_set_is_shown(daemon: Daemon, change: dict, shown: dict) -> None:
    answer = done(schema_call(daemon, [change]))

    assert answer["collection_diff"] == shown


def test_a_change_of_properties_alone_shows_none_of_the_collection_s_own(
    daemon: Daemon,
) -> None:
    answer = done(schema_call(daemon, [rename("Notes", "Remarks")]))

    assert answer["collection_diff"] == {}
    old, now = answer["diff"]["Notes"]
    assert (old["name"], now["name"]) == ("Notes", "Remarks")


# -- a property under the name of a key ---------------------------------------------


def test_a_property_named_title_and_the_title_are_both_shown(daemon: Daemon) -> None:
    done(schema_call(daemon, [rename("Notes", "title")]))

    answer = done(schema_call(daemon, [rename("title", "Weight"), TITLE]))

    old, now = answer["diff"]["title"]
    assert (old["name"], now["name"]) == ("title", "Weight")
    assert answer["collection_diff"] == {"title": ["", "Ours"]}


def test_a_property_named_icon_and_the_icon_are_both_shown(daemon: Daemon) -> None:
    done(schema_call(daemon, [rename("Notes", "icon")]))

    answer = done(schema_call(daemon, [rename("icon", "Weight"), ICON]))

    old, now = answer["diff"]["icon"]
    assert (old["name"], now["name"]) == ("icon", "Weight")
    assert answer["collection_diff"] == {"icon": [None, "🌱"]}


def test_properties_named_title_and_icon_and_both_of_the_collection_s_own_are_four(
    daemon: Daemon,
) -> None:
    done(schema_call(daemon, [rename("Notes", "title"), rename("Site", "icon")]))

    answer = done(schema_call(daemon, [
        rename("title", "Weight"), rename("icon", "Height"), TITLE, ICON]))

    assert {key: (old["name"], now["name"]) for key, (old, now) in answer["diff"].items()} == {
        "title": ("title", "Weight"), "icon": ("icon", "Height")}
    assert answer["collection_diff"] == {"title": ["", "Ours"], "icon": [None, "🌱"]}


def test_a_property_named_collection_diff_is_in_the_diff(daemon: Daemon) -> None:
    done(schema_call(daemon, [rename("Notes", "collection_diff")]))

    answer = done(schema_call(daemon, [rename("collection_diff", "Weight")]))

    old, now = answer["diff"]["collection_diff"]
    assert (old["name"], now["name"]) == ("collection_diff", "Weight")
    assert answer["collection_diff"] == {}


# -- the icon in its forms ----------------------------------------------------------


EXTERNAL = {"type": "external", "external": {"url": "https://example.com/a.png"}}
CUSTOM = {"type": "custom_emoji",
          "custom_emoji": {"id": "00000000-0000-4000-8000-0000000000e1", "name": "a",
                           "url": "https://example.com/e.png"}}
HOSTED = {"type": "file", "file": {"url": "https://files.example.com/a.png?sig=1",
                                   "expiry_time": "2026-10-17T08:00:00.000Z"}}


@pytest.mark.parametrize(("held", "was"), [
    (CACTUS, "🌵"),
    (EXTERNAL, EXTERNAL),
    (CUSTOM, CUSTOM),
    (HOSTED, {"type": "file", "file": {}}),
], ids=["emoji", "external", "custom emoji", "hosted by Notion"])
def test_an_icon_cleared_is_shown_as_it_was_without_a_signed_link(
    daemon: Daemon, fake: FakeNotion, held: dict, was: Any
) -> None:
    fake.source(DS_MAIN)["icon"] = held

    answer = done(schema_call(daemon, [{"op": "set_icon", "icon": None}]))

    assert answer["collection_diff"] == {"icon": [was, None]}


# -- what was before, and what was left ---------------------------------------------


@pytest.mark.parametrize(("change", "key", "edited", "shown"), [
    (TITLE, "title", words("Edited"), ["Edited", "Ours"]),
    (ICON, "icon", CACTUS, ["🌵", "🌱"]),
], ids=["title", "icon"])
def test_what_someone_set_while_the_client_waited_is_what_was_before(
    daemon: Daemon, fake: FakeNotion, change: dict, key: str, edited: object, shown: list
) -> None:
    _wait_out(fake, "PATCH", lambda: fake.source(DS_MAIN).update({key: edited}))

    answer = done(schema_call(daemon, [change]))

    assert answer["collection_diff"] == {key: shown}
    assert len(source_patches(fake)) == 2


def test_what_an_answer_does_not_give_is_shown_as_sent(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer_patch_as(fake, {"object": "data_source", "id": DS_MAIN,
                           "properties": fake.source(DS_MAIN)["properties"]})

    answer = done(schema_call(daemon, [TITLE, ICON]))

    assert answer["collection_diff"] == {"title": ["", "Ours"], "icon": [None, "🌱"]}


def test_what_an_answer_gives_otherwise_than_sent_is_shown_as_the_answer_gives_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer_patch_as(fake, {"object": "data_source", "id": DS_MAIN,
                           "properties": fake.source(DS_MAIN)["properties"],
                           "title": words("Theirs"), "icon": CACTUS})

    answer = done(schema_call(daemon, [TITLE, ICON]))

    assert answer["collection_diff"] == {"title": ["", "Theirs"], "icon": [None, "🌵"]}
    assert source_patches(fake) == [{
        "title": [{"type": "text", "text": {"content": "Ours"}}],
        "icon": {"type": "emoji", "emoji": "🌱"}}]


def test_a_change_found_by_a_read_after_a_lost_answer_is_shown_beside_its_warning(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(SOURCE, 502, 1, method="PATCH", applied=True)

    answer = done(schema_call(daemon, [TITLE, ICON]))

    assert answer["collection_diff"] == {"title": ["", "Ours"], "icon": [None, "🌱"]}
    assert "warning" in answer and answer["schema_hash"] is None


# -- revert, dry_run, the destructive change, the database --------------------------


def test_a_revert_shows_what_the_write_left_and_what_it_put_back(daemon: Daemon) -> None:
    first = done(schema_call(daemon, [TITLE, ICON]))

    back = revert(daemon, first)

    assert back["collection_diff"] == {"title": ["Ours", ""], "icon": ["🌱", None]}
    assert back["diff"] == {}

    again = revert(daemon, back)

    assert again["collection_diff"] == {"title": ["", "Ours"], "icon": [None, "🌱"]}


def test_a_dry_run_shows_no_collection_diff(daemon: Daemon, fake: FakeNotion) -> None:
    dry = done(schema_call(daemon, [TITLE], dry_run=True))

    assert "collection_diff" not in dry and "diff" not in dry
    assert dry["notion_request"] == {
        "method": "PATCH", "path": f"/v1/data_sources/{DS_MAIN}",
        "body": {"title": [{"type": "text", "text": {"content": "Ours"}}]}}

    first = done(schema_call(daemon, [TITLE]))
    dry = revert(daemon, first, dry_run=True)

    assert "collection_diff" not in dry and "diff" not in dry
    assert dry["notion_request"]["body"] == {"title": []}
    assert len(source_patches(fake)) == 1


def test_a_destructive_change_shows_an_empty_collection_diff(daemon: Daemon) -> None:
    answer = done(schema_call(daemon, [{"op": "delete_property", "property": "Site"}],
                              op="update_schema_destructive"))

    assert answer["collection_diff"] == {}
    assert answer["lost_files"] == {}
    assert answer["diff"]["Site"][1] is None


def test_update_database_shows_its_title_and_icon_in_its_diff_as_before(
    daemon: Daemon,
) -> None:
    """Notion calls a database of an empty title `New database`."""
    answer = done(daemon.call(op="update_database", profile="owner",
                              collection="example_db", title="Examples", icon="🗂"))

    assert answer["diff"] == {"title": ["New database", "Examples"], "icon": [None, "🗂"]}
    assert "collection_diff" not in answer


# -- a custom emoji renamed while the answer was lost -------------------------------


@pytest.mark.parametrize("told", [{"name": "b"}, {"url": "https://example.com/b.png"}],
                         ids=["name", "url"])
@pytest.mark.parametrize("applied", [False, True], ids=["did not land", "landed"])
@pytest.mark.parametrize("op", ["update_schema", "update_database"])
def test_a_custom_emoji_renamed_as_the_answer_was_lost_is_the_same_icon(
    daemon: Daemon, fake: FakeNotion, op: str, applied: bool, told: dict
) -> None:
    """The write over it is known not to have landed, for it is the icon from before; the
    revert that put it back is done, for it is the icon sent."""
    def write() -> dict:
        if op == "update_schema":
            return schema_call(daemon, [ICON])
        return daemon.call(op=op, profile="owner", collection="example_db", icon="🌱")

    emoji: Any = CUSTOM["custom_emoji"]
    held = fake.source(DS_MAIN) if op == "update_schema" else fake.database(DB_MAIN)
    held["icon"] = fake.custom_emoji(emoji["id"], name="a", url=emoji["url"])
    first = done(write()) if applied else {}
    fake.fail(SOURCE if op == "update_schema" else f"^/v1/databases/{DB_MAIN}$", 502, 1,
              method="PATCH", applied=applied, then=lambda: fake.custom_emoji(emoji["id"], **told))

    answer = revert(daemon, first) if applied else write()

    if not applied:
        assert answer["code"] == "notion_error" and "did not land" in answer["error"], answer
    now = fake.source(DS_MAIN) if op == "update_schema" else fake.database(DB_MAIN)
    assert now["icon"] == {"type": "custom_emoji", "custom_emoji": {**emoji, **told}}
