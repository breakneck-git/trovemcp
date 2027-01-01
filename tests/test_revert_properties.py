"""The revert of a write of a page whose properties are not those the write left: one was
added to the collection since, or left it (deleted, or a relation to a database the
integration lost access to).

- A revert that puts values back, or takes the page out of the trash, goes on: the write
  did not touch that property, nor does the revert.
- One that sends the page to the trash goes on only past a property that came empty: any
  other would go with what the write never saw.
- An edit in a property that was there and is there stops both, as it always did.

Notion is the fake on 127.0.0.1; every id and value is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from daemon import (
    DS_MAIN,
    MAIN,
    NOW,
    P1,
    P4,
    Daemon,
    main_schema,
    page_id,
    read_at_most,
    text,
)
from fake_notion import FakeNotion
from test_write_cut_synced import MANY, _start

from trove.catalog import Catalog
from trove.sync import page_values, passes

TARGET = page_id(77)
GONE = (" is not among the properties of the page now: it was deleted, or it links to a "
        "database the integration has no access to; nothing was written")
STAGES: dict[str, Any] = {
    "options": [{"id": "st-b", "name": "Doing", "color": "blue"},
                {"id": "st-a", "name": "Waiting", "color": "gray"},
                {"id": "st-c", "name": "Idea", "color": "gray"}],
    "groups": [{"id": "g2", "name": "In progress", "color": "blue", "option_ids": ["st-b"]},
               {"id": "g1", "name": "To-do", "color": "gray", "option_ids": ["st-a", "st-c"]}],
}


def _props(fake: FakeNotion, pid: str = P1) -> dict[str, Any]:
    props: dict[str, Any] = fake.page(pid)["properties"]
    return props


def _update(daemon: Daemon, **values: Any) -> int:
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       properties=values)
    assert done["ok"] is True, done
    return int(done["write_id"])


def _created(daemon: Daemon) -> tuple[str, int]:
    done = daemon.call(op="create_page", profile="wide", parent={"collection": "example_db"},
                       properties={"Name": "Made"})
    assert done["ok"] is True, done
    return done["id"], done["write_id"]


def _trashed(daemon: Daemon) -> tuple[str, int]:
    done = daemon.call(op="trash_page", profile="wide", page_id=P1,
                       expected_version=daemon.version(P1))
    assert done["ok"] is True, done
    return P1, done["write_id"]


def _restored(daemon: Daemon) -> tuple[str, int]:
    _trashed(daemon)
    done = daemon.call(op="restore_page", profile="wide", page_id=P1)
    assert done["ok"] is True, done
    return P1, done["write_id"]


def _brought_back(daemon: Daemon) -> tuple[str, int]:
    """The revert of a trash_page, itself a write that has a revert."""
    _pid, write = _trashed(daemon)
    done = daemon.revert(write, profile="wide")
    assert done["ok"] is True, done
    return P1, done["write_id"]


TRASHES = pytest.mark.parametrize("made", [_created, _restored, _brought_back])


def _reverted(daemon: Daemon, fake: FakeNotion, write: int, profile: str = "editor") -> dict:
    """The answer of the revert, which its `dry_run` told."""
    sent = len(fake.patches())
    told = daemon.revert(write, profile=profile, dry_run=True)
    assert len(fake.patches()) == sent
    answer = daemon.revert(write, profile=profile)
    assert (told["ok"], told.get("code"), told.get("error")) == (
        answer["ok"], answer.get("code"), answer.get("error"))
    if not answer["ok"]:
        assert len(fake.patches()) == sent, answer
    return answer


def _refused(answer: dict, words: str) -> None:
    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert words in answer["error"], answer


# -- a revert that puts values back --


@pytest.mark.parametrize("name", ["Owner", "Site"])
def test_a_property_that_left_does_not_stop_the_revert_of_values(
    daemon: Daemon, fake: FakeNotion, name: str
) -> None:
    write = _update(daemon, Amount=5)
    del _props(fake)[name]

    answer = _reverted(daemon, fake, write)

    assert answer["ok"] is True, answer
    assert _props(fake)["Amount"]["number"] == 1
    assert answer["version"] == daemon.version(P1)


@pytest.mark.parametrize("prop", [
    {"id": "enew", "type": "rich_text", "rich_text": []},
    {"id": "enew", "type": "rich_text", "rich_text": text("by hand")},
    {"id": "enew", "type": "place", "place": {"lat": 1}},
])
def test_a_property_that_came_does_not_stop_the_revert_of_values_and_keeps_its_value(
    daemon: Daemon, fake: FakeNotion, prop: dict
) -> None:
    write = _update(daemon, Amount=5)
    _props(fake)["New"] = prop

    answer = _reverted(daemon, fake, write)

    assert answer["ok"] is True, answer
    assert _props(fake)["Amount"]["number"] == 1
    assert _props(fake)["New"] == prop


def test_a_revert_is_reverted_past_a_property_that_left(
    daemon: Daemon, fake: FakeNotion
) -> None:
    back = daemon.revert(_update(daemon, Amount=5))
    assert back["ok"] is True, back
    del _props(fake)["Owner"]

    answer = _reverted(daemon, fake, back["write_id"])

    assert answer["ok"] is True, answer
    assert _props(fake)["Amount"]["number"] == 5


def _leaves(fake: FakeNotion) -> None:
    del _props(fake)["Owner"]


def _comes(fake: FakeNotion) -> None:
    _props(fake)["New"] = {"id": "enew", "type": "number", "number": None}


@pytest.mark.parametrize("change", [_leaves, _comes])
@pytest.mark.parametrize("name, value", [("Done", {"checkbox": True}), ("Amount", {"number": 9})])
def test_an_edit_beside_a_property_that_left_or_came_stops_the_revert(
    daemon: Daemon, fake: FakeNotion, change: Callable[[FakeNotion], None], name: str, value: dict
) -> None:
    """The refusal names the property edited, not the one that left or came."""
    write = _update(daemon, Amount=5)
    change(fake)
    _props(fake)[name].update(value)

    _refused(_reverted(daemon, fake, write), f"changed after it was read: {name}; ")


def test_an_edit_past_the_25th_of_a_list_beside_a_property_that_left_stops_the_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _start(daemon, fake)
    done = daemon.call(profile="editor", page_id=P4, expected_version=version,
                       properties={"Done": True})
    assert done["ok"] is True, done
    del _props(fake, P4)["Site"]
    _props(fake, P4)["Owner"]["relation"].append({"id": TARGET})

    _refused(_reverted(daemon, fake, done["write_id"]), "Owner")


def test_a_long_list_as_it_was_does_not_stop_the_revert_past_a_property_that_left(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _start(daemon, fake)
    done = daemon.call(profile="editor", page_id=P4, expected_version=version,
                       properties={"Done": True})
    assert done["ok"] is True, done
    del _props(fake, P4)["Site"]

    assert _reverted(daemon, fake, done["write_id"])["ok"] is True


@pytest.mark.parametrize("grown", [False, True], ids=["as it was", "past what Trove reads"])
@pytest.mark.parametrize("undone", ["update_page", "trash_page"])
def test_a_list_not_read_after_the_write_does_not_stop_the_revert_past_a_property_that_came(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, undone: str, grown: bool
) -> None:
    """The revert does not touch the list: values put back, or the page out of the trash."""
    read_at_most(daemon, monkeypatch, 1)
    fake.cut_long_lists()
    owner = _props(fake)["Owner"]
    owner["relation"] = [{"id": page_id(n)} for n in range(200, 230)]
    fake.fail(f"/properties/{owner['id']}", 404, times=500, method="GET")
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, NOW)
    write = _update(daemon, Amount=5) if undone == "update_page" else _trashed(daemon)[1]
    if grown:
        fake.clear_failures()
        owner["relation"] += [{"id": page_id(n)} for n in range(300, 400)]
    _comes(fake)

    answer = _reverted(daemon, fake, write, "editor" if undone == "update_page" else "wide")

    assert answer["ok"] is True, answer


@pytest.mark.parametrize("synced", [False, True])
def test_the_property_to_put_back_that_left_is_named_and_nothing_is_sent(
    daemon: Daemon, fake: FakeNotion, synced: bool
) -> None:
    """Named by its id where the schema Trove holds lacks it already."""
    write = _update(daemon, Amount=5)
    del _props(fake)["Amount"]
    if synced:
        fake.set_schema(DS_MAIN, {k: v for k, v in main_schema().items() if k != "Amount"})
        passes.refresh_schema(daemon.conn, daemon.client, MAIN, NOW)

    _refused(_reverted(daemon, fake, write), ("property eamt" if synced else "Amount") + GONE)


def test_the_property_to_put_back_that_is_of_another_type_is_named_and_nothing_is_sent(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write = _update(daemon, Amount=5)
    _props(fake)["Amount"] = {"id": "eamt", "type": "formula",
                              "formula": {"type": "number", "number": 5}}

    _refused(_reverted(daemon, fake, write),
             "Amount was of type number and is of type formula now; nothing was written")


def test_an_edit_made_between_the_look_and_the_repeat_stops_the_revert_past_what_left(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Every later look is held to the page the first one found."""
    write = _update(daemon, Amount=5)
    del _props(fake)["Owner"]
    sent = len(fake.patches())

    def edited() -> None:
        _props(fake)["Site"]["url"] = "https://example.com/by-hand"

    fake.fail(f"/v1/pages/{P1}$", 429, times=1, method="PATCH", retry_after="0", then=edited)

    answer = daemon.revert(write)

    _refused(answer, "Site")
    assert _props(fake)["Amount"]["number"] == 5
    assert len(fake.patches()) == sent + 1  # the one the 429 answered


@pytest.mark.parametrize("change", [_leaves, _comes])
def test_a_row_that_does_not_say_what_properties_there_were_is_a_conflict(
    daemon: Daemon, fake: FakeNotion, change: Callable[[FakeNotion], None]
) -> None:
    """The row of an older version."""
    write = _update(daemon, Amount=5)
    _forget(daemon, write)
    change(fake)

    _refused(_reverted(daemon, fake, write), "")


def _forget(daemon: Daemon, write: int) -> None:
    (held,) = [json.loads(r["after_json"]) for r in daemon.writes() if r["id"] == write]
    del held["fields"]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(held), write))


# -- a revert that takes the page out of the trash --


@pytest.mark.parametrize("change", [_leaves, _comes, lambda fake: _props(fake).update(
    New={"id": "enew", "type": "relation", "relation": [{"id": TARGET}], "has_more": False})])
def test_a_page_comes_back_from_the_trash_past_a_property_that_left_or_came(
    daemon: Daemon, fake: FakeNotion, change: Callable[[FakeNotion], None]
) -> None:
    _pid, write = _trashed(daemon)
    change(fake)

    answer = _reverted(daemon, fake, write, "wide")

    assert answer["ok"] is True, answer
    assert fake.page(P1)["in_trash"] is False


def test_an_edit_in_the_trash_beside_a_property_that_left_stops_the_way_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _pid, write = _trashed(daemon)
    _leaves(fake)
    _props(fake)["Done"]["checkbox"] = True

    _refused(_reverted(daemon, fake, write, "wide"), "changed after it was read: Done; ")
    assert fake.page(P1)["in_trash"] is True


# -- a revert that sends the page to the trash --


@pytest.mark.parametrize("kind, value", [
    ("number", None), ("select", None), ("url", None), ("rich_text", []), ("relation", []),
    ("multi_select", []), ("files", []), ("people", []), ("checkbox", False), ("status", None),
    ("status", {"id": "st-a", "name": "Waiting", "color": "gray"}),
    ("verification", {"state": "unverified", "verified_by": None, "date": None}),
])
def test_a_page_goes_to_the_trash_past_a_property_that_came_empty(
    daemon: Daemon, fake: FakeNotion, kind: str, value: Any
) -> None:
    """A status with the first option of its group "To-do" is one nobody set: Notion
    gives it to every page. Trove did not read the schema with that status yet."""
    pid, write = _created(daemon)
    fake.set_schema(DS_MAIN, main_schema() | {
        "New": {"id": "enew", "name": "New", "type": kind,
                kind: STAGES if kind == "status" else {}}})
    _props(fake, pid)["New"] = {"id": "enew", "type": kind, kind: value}

    answer = _reverted(daemon, fake, write, "wide")

    assert answer["ok"] is True, answer
    assert fake.page(pid)["in_trash"] is True


def test_a_page_made_with_a_long_list_goes_to_the_trash_past_a_property_that_came_empty(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The row marks the whole list, not the 25 members a page shows."""
    fake.cut_long_lists()
    done = daemon.call(op="create_page", profile="wide", parent={"collection": "example_db"},
                       properties={"Name": "Made", "Owner": MANY})
    assert done["ok"] is True, done
    _props(fake, done["id"])["New"] = {"id": "enew", "type": "number", "number": None}

    assert _reverted(daemon, fake, done["write_id"], "wide")["ok"] is True


def test_a_status_that_came_with_the_default_its_schema_names_is_empty(
    daemon: Daemon, fake: FakeNotion
) -> None:
    pid, write = _created(daemon)
    fake.set_schema(DS_MAIN, main_schema() | {
        "New": {"id": "enew", "name": "New", "type": "status",
                "status": {**STAGES, "default_option": "Idea"}}})
    _props(fake, pid)["New"] = {"id": "enew", "type": "status", "status": STAGES["options"][1]}
    _refused(_reverted(daemon, fake, write, "wide"), "New")

    _props(fake, pid)["New"]["status"] = STAGES["options"][2]
    assert _reverted(daemon, fake, write, "wide")["ok"] is True


@pytest.mark.parametrize("kind, value", [
    ("number", 0), ("number", 7), ("checkbox", True), ("rich_text", text("by hand")),
    ("relation", [{"id": TARGET}]), ("place", {"lat": 1}),
    ("status", {"id": "st-c", "name": "Idea", "color": "gray"}),
    ("status", {"id": "st-b", "name": "Doing", "color": "blue"}),
    ("verification", {"state": "verified", "verified_by": None, "date": None}),
    ("verification", {"state": "unverified", "verified_by": None,
                      "date": {"start": "2026-10-01", "end": None}}),
    ("verification", {"state": "unverified", "verified_by": {"object": "user", "id": TARGET},
                      "date": None}),
])
def test_a_page_does_not_go_to_the_trash_with_a_value_that_came_since(
    daemon: Daemon, fake: FakeNotion, kind: str, value: Any
) -> None:
    pid, write = _created(daemon)
    fake.set_schema(DS_MAIN, main_schema() | {
        "New": {"id": "enew", "name": "New", "type": kind,
                kind: STAGES if kind == "status" else {}}})
    _props(fake, pid)["New"] = {"id": "enew", "type": kind, kind: value}

    _refused(_reverted(daemon, fake, write, "wide"), "changed after it was read: New; ")
    assert not fake.page(pid).get("in_trash")


@pytest.mark.parametrize("kind", ["verification", "status"])
@pytest.mark.parametrize("value", ["unverified", ["x"], 7], ids=["text", "list", "number"])
def test_a_verification_or_a_status_that_is_no_object_is_not_taken_for_empty(
    kind: str, value: Any
) -> None:
    """Told by the rule alone: the version of a page takes no such value yet."""
    assert page_values._empty({"type": kind, kind: value}, {}) is False


@TRASHES
def test_each_write_whose_revert_trashes_goes_by_what_came_since(
    daemon: Daemon, fake: FakeNotion, made: Callable[[Daemon], tuple[str, int]]
) -> None:
    pid, write = made(daemon)
    new: dict[str, Any] = {"id": "enew", "type": "number", "number": 7}
    _props(fake, pid)["New"] = new
    _refused(_reverted(daemon, fake, write, "wide"), "changed after it was read: New; ")

    new["number"] = None
    assert _reverted(daemon, fake, write, "wide")["ok"] is True
    assert fake.page(pid)["in_trash"] is True


@TRASHES
def test_a_page_does_not_go_to_the_trash_once_a_property_left(
    daemon: Daemon, fake: FakeNotion, made: Callable[[Daemon], tuple[str, int]]
) -> None:
    pid, write = made(daemon)
    del _props(fake, pid)["Owner"]

    _refused(_reverted(daemon, fake, write, "wide"), "changed after it was read: Owner; ")
    assert not fake.page(pid).get("in_trash")


# -- the journal as answered --


@pytest.mark.parametrize("made", [lambda d: (P1, _update(d, Amount=5)), _created, _trashed,
                                  _restored, _brought_back])
def test_the_journal_as_answered_does_not_show_what_tells_the_properties(
    daemon: Daemon, made: Callable[[Daemon], tuple[str, int]]
) -> None:
    _pid, write = made(daemon)
    (kept,) = [json.loads(r["after_json"]) for r in daemon.writes() if r["id"] == write]
    # Every property a write can change, and no other: not Total, a formula, nor Sum.
    assert set(kept["fields"]) == {"enam", "eamt", "edue", "edon", "eown", "ests", "etag",
                                   "enot", "efil", "eurl", "ewho"}
    assert {len(mark) for mark in kept["fields"].values()} == {16}

    catalog = Catalog(daemon.settings, now=lambda: datetime.now(UTC))
    (row,) = catalog.answer().writes(None, None, None, 1, row_id=write)

    # Nor a template that was not asked for.
    assert row["after"] == {k: v for k, v in kept.items()
                            if k != "fields" and (k, v) != ("template", None)}


# -- a property that left, and what else happens to the page --


def test_people_edited_past_the_25th_beside_a_property_that_left_stop_the_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _start(daemon, fake)
    done = daemon.call(profile="editor", page_id=P4, expected_version=version,
                       properties={"Done": True})
    assert done["ok"] is True, done
    del _props(fake, P4)["Site"]
    _props(fake, P4)["Who"]["people"].append({"object": "user", "id": page_id(499)})

    answer = daemon.revert(done["write_id"])

    assert answer["ok"] is False and "Who" in answer["error"], answer


def test_a_revert_goes_again_after_a_429_past_a_property_that_left(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write = _update(daemon, Amount=5)
    del _props(fake)["Owner"]
    fake.fail(f"/v1/pages/{P1}$", 429, times=1, method="PATCH", retry_after="0")

    answer = daemon.revert(write)

    assert answer["ok"] is True, answer
    assert _props(fake)["Amount"]["number"] == 1


def test_a_page_comes_back_after_a_429_past_a_property_that_left(
    daemon: Daemon, fake: FakeNotion
) -> None:
    pid, write = _trashed(daemon)
    _leaves(fake)
    fake.fail(f"/v1/pages/{pid}$", 429, times=1, method="PATCH", retry_after="0")

    answer = daemon.revert(write, profile="wide")

    assert answer["ok"] is True, answer
    assert not fake.page(pid).get("in_trash")


def test_a_property_that_left_as_the_page_came_back_does_not_stop_the_revert(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row of the restore keeps the properties of the page as the PATCH answered it."""
    _trashed(daemon)
    real = daemon.client.patch_page

    def patch(page_id: str, request: dict) -> dict:
        _leaves(fake)
        return real(page_id, request)

    monkeypatch.setattr(daemon.client, "patch_page", patch)
    done = daemon.call(op="restore_page", profile="wide", page_id=P1)
    monkeypatch.undo()
    assert done["ok"] is True, done
    _comes(fake)

    answer = daemon.revert(done["write_id"], profile="wide")

    assert answer["ok"] is True, answer
