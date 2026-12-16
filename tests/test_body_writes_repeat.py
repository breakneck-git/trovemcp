"""Blocks edited while a write of a body other than `delete_blocks` waits to send a
request again: `replace_body`, the `revert` of an `append_body`.

The rule is that of `test_delete_blocks_repeat`, whose faults and edits these are: a
block still to trash that is not as it was read is left as it is, and the write stops.
The row of a `replace_body` stopped so keeps no version of the body: a `revert` of it
would write the body before over the edit.

Profile `editor` holds `write` on `example_db`. Notion is the fake on 127.0.0.1;
every id and text is invented.
"""

from __future__ import annotations

import json

import pytest
from fake_notion import FakeNotion
from test_delete_blocks_own_content import _read
from test_delete_blocks_repeat import (
    EDITED,
    FAULTS,
    Fault,
    _edit,
    _in_body,
    _lands_in_the_look,
    _paragraphs,
    _said,
    _wait,
)
from test_write_daemon import P1, Daemon


def _body_gets(daemon: Daemon) -> int:
    return sum(m == "GET" and p.startswith(f"/v1/blocks/{P1}") for m, p in daemon.since_mark())


def _changes(daemon: Daemon) -> list[tuple[str, str]]:
    """The requests since the mark that are not reads."""
    return [(m, p) for m, p in daemon.since_mark() if m != "GET"]


# -- replace_body -------------------------------------------------------------------


def _replace(daemon: Daemon, markdown: str = "new") -> dict:
    return daemon.call(op="replace_body", page_id=P1, profile="editor", markdown=markdown,
                       expected_body_version=_read(daemon)["body_version"])


def _assert_half_replaced(daemon: Daemon, fake: FakeNotion, answer: dict, *, written: int,
                          trashed: int) -> None:
    """Stopped part way on a change; its revert writes nothing over it."""
    assert answer["code"] == "partial_write", answer
    assert answer["error"].endswith("read the body before writing it again"), answer
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"], row["version_after"]) == (
        "failed", "version_conflict", "unknown"), row
    after = json.loads(row["after_json"])
    assert (after["written"], after["trashed"]) == (written, trashed), after
    before = [_said(b) for b in fake._children[P1]]
    daemon.mark = len(fake.requests)

    back = daemon.call(op="revert", profile="editor", write_id=answer["write_id"])

    assert back["code"] == "invalid_value", back
    assert "this row's before_json, any edit of the body carried over" in back["error"], back
    assert _changes(daemon) == []
    assert [_said(b) for b in fake._children[P1]] == before


@FAULTS
@pytest.mark.parametrize("edited", [1, 2], ids=["the block sent", "the block after it"])
def test_an_old_block_edited_as_another_is_trashed_is_not_replaced(
    daemon: Daemon, fake: FakeNotion, edited: int, fault: Fault
) -> None:
    old = _paragraphs(fake, 3)
    fault(fake, old[1]["id"], lambda: _edit(old[edited]))

    answer = _replace(daemon)

    assert f"block {old[edited]['id']} has changed" in answer.get("error", ""), answer
    assert fake.deletes() == [old[0]["id"], old[1]["id"]]
    assert _in_body(fake)[:2] == [old[1]["id"], old[2]["id"]]
    assert _said(fake._children[P1][edited - 1]) == EDITED
    _assert_half_replaced(daemon, fake, answer, written=1, trashed=1)


def test_an_old_block_edited_as_the_new_ones_are_appended_is_not_replaced(
    daemon: Daemon, fake: FakeNotion
) -> None:
    (old,) = _paragraphs(fake, 1)
    fake.fail(f"^/v1/blocks/{P1}/children$", 429, 1, method="PATCH", code="rate_limited",
              retry_after="30", after=1, then=lambda: _edit(old))

    answer = _replace(daemon, "\n\n".join(f"line {n}" for n in range(120)))

    assert fake.deletes() == []
    assert _said(fake._children[P1][0]) == EDITED
    _assert_half_replaced(daemon, fake, answer, written=100, trashed=0)


@pytest.mark.parametrize("waits", [False, True], ids=["no 429", "429"])
def test_old_blocks_not_edited_are_replaced_after_one_more_read_of_the_body(
    daemon: Daemon, fake: FakeNotion, waits: bool
) -> None:
    old = _paragraphs(fake, 2)
    if waits:
        _wait(fake, old[1]["id"], lambda: None)
    version = _read(daemon)["body_version"]
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="replace_body", page_id=P1, profile="editor", markdown="new",
                         expected_body_version=version)

    assert answer["ok"] is True, answer
    assert [_said(b) for b in fake._children[P1]] == ["new"]
    # Two requests a read of the body: before, after, and before the repeat.
    assert _body_gets(daemon) == 4 + 2 * waits


def test_a_lost_trash_of_the_last_old_block_that_lands_during_the_look_is_done(
    daemon: Daemon, fake: FakeNotion
) -> None:
    old = _paragraphs(fake, 2)
    _lands_in_the_look(fake, old[1]["id"])

    answer = _replace(daemon)

    assert answer["ok"] is True, answer
    assert (answer["written"], answer["trashed"]) == (1, 2)
    assert fake.deletes() == [b["id"] for b in old]
    assert [_said(b) for b in fake._children[P1]] == ["new"]


def test_a_lost_trash_of_an_old_block_that_lands_during_the_look_stops_the_next(
    daemon: Daemon, fake: FakeNotion
) -> None:
    old = _paragraphs(fake, 3)
    _lands_in_the_look(fake, old[1]["id"])

    answer = _replace(daemon)

    assert fake.deletes() == [old[0]["id"], old[1]["id"]]
    # It is in the trash, by this very call: not said to be left out of it.
    assert f"block {old[1]['id']} is no longer in the body" in answer["error"], answer
    _assert_half_replaced(daemon, fake, answer, written=1, trashed=2)


# -- the revert of an append_body ------------------------------------------------------


def _appended(daemon: Daemon, fake: FakeNotion, count: int) -> tuple[int, list[dict]]:
    """An append of `count` paragraphs after one: its row, its blocks as the fake
    holds them."""
    _paragraphs(fake, 1)
    answer = daemon.call(op="append_body", page_id=P1, profile="editor",
                         markdown="\n\n".join(f"new {n}" for n in range(count)),
                         expected_body_version=_read(daemon)["body_version"])
    assert answer["ok"] is True, answer
    return answer["write_id"], list(fake._children[P1][1:])


def _revert(daemon: Daemon, write_id: int) -> dict:
    return daemon.call(op="revert", profile="editor", write_id=write_id)


def _assert_revert_stopped(daemon: Daemon, fake: FakeNotion, write_id: int, answer: dict,
                           trashed: list[dict], left: list[dict]) -> None:
    """Stopped on a change, its row keeps what is left; a revert again sends nothing."""
    assert answer["code"] == ("partial_write" if trashed else "version_conflict"), answer
    assert "nothing was written" not in answer["error"], answer
    assert answer["error"].endswith("read the body before writing it again"), answer
    row = daemon.writes()[-1]
    assert (row["op"], row["state"], row["reason"]) == (
        "revert", "failed", "version_conflict"), row
    after = json.loads(row["after_json"])
    assert (after["trashed"], after["left"]) == (len(trashed), [b["id"] for b in left]), after
    daemon.mark = len(fake.requests)

    again = _revert(daemon, write_id)

    assert again["code"] == "version_conflict", again
    assert all(b["id"] in again["error"] for b in left), again
    assert _changes(daemon) == []


@FAULTS
@pytest.mark.parametrize("edited", [0, 1], ids=["the block sent", "the block after it"])
def test_an_appended_block_edited_as_its_revert_waits_is_not_trashed(
    daemon: Daemon, fake: FakeNotion, edited: int, fault: Fault
) -> None:
    write_id, made = _appended(daemon, fake, 2)
    fault(fake, made[0]["id"], lambda: _edit(made[edited]))

    answer = _revert(daemon, write_id)

    _assert_revert_stopped(daemon, fake, write_id, answer, [], made)
    assert fake.deletes() == [made[0]["id"]]
    assert _said(fake._children[P1][1 + edited]) == EDITED


def test_an_appended_block_edited_once_another_is_in_the_trash_is_not_trashed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, made = _appended(daemon, fake, 3)
    _wait(fake, made[1]["id"], lambda: _edit(made[2]))

    answer = _revert(daemon, write_id)

    assert f"block {made[2]['id']} has changed" in answer.get("error", ""), answer
    _assert_revert_stopped(daemon, fake, write_id, answer, made[:1], made[1:])
    assert _said(fake._children[P1][2]) == EDITED


@pytest.mark.parametrize("waits", [False, True], ids=["no 429", "429"])
def test_appended_blocks_not_edited_are_trashed_after_one_more_read_of_the_body(
    daemon: Daemon, fake: FakeNotion, waits: bool
) -> None:
    write_id, made = _appended(daemon, fake, 2)
    if waits:
        _wait(fake, made[1]["id"], lambda: None)
    daemon.mark = len(fake.requests)

    answer = _revert(daemon, write_id)

    assert answer["ok"] is True, answer
    assert [_said(b) for b in fake._children[P1]] == ["p0"]
    assert _body_gets(daemon) == 2 + 2 * waits


def test_a_lost_trash_of_the_last_appended_block_that_lands_during_the_look_is_done(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, made = _appended(daemon, fake, 2)
    _lands_in_the_look(fake, made[1]["id"])

    answer = _revert(daemon, write_id)

    assert answer["ok"] is True, answer
    assert (answer["trashed"], answer["left"]) == (2, [])
    assert answer["body_version"] == _read(daemon)["body_version"]
    assert fake.deletes() == [b["id"] for b in made]


def test_a_lost_trash_of_an_appended_block_that_lands_during_the_look_leaves_the_next(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Nobody else changed the body: a revert again takes up what is left."""
    write_id, made = _appended(daemon, fake, 2)
    _lands_in_the_look(fake, made[0]["id"])

    answer = _revert(daemon, write_id)

    assert answer["code"] == "partial_write", answer
    assert json.loads(daemon.writes()[-1]["after_json"])["left"] == [made[1]["id"]]
    assert fake.deletes() == [made[0]["id"]]
    again = _revert(daemon, write_id)
    assert (again["ok"], again.get("left")) == (True, []), again
    assert [_said(b) for b in fake._children[P1]] == ["p0"]
