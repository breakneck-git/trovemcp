"""Blocks edited while a write of a body other than `delete_blocks` waits to send a
request again: `replace_body`, the `revert` of an `append_body`, `update_block`.

The rule is that of `test_delete_blocks_repeat`, whose faults and edits these are: a
block still to trash that is not as it was read is left as it is, and the write stops.
The row of a `replace_body` stopped so keeps no version of the body: a `revert` of it
would write the body before over the edit.

Profile `editor` holds `write` on `example_db`. Notion is the fake on 127.0.0.1;
every id and text is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest
from daemon import P1, P2, Daemon
from fake_notion import FakeNotion
from test_body import block
from test_delete_blocks_repeat import (
    EDITED,
    FAULTS,
    Fault,
    _edit,
    _in_body,
    _lands_in_the_look,
    _lose,
    _move_away,
    _paragraphs,
    _said,
    _wait,
)
from test_read_body import _put


def _body_gets(daemon: Daemon) -> int:
    return sum(m == "GET" and p.startswith(f"/v1/blocks/{P1}") for m, p in daemon.since_mark())


def _changes(daemon: Daemon) -> list[tuple[str, str]]:
    """The requests since the mark that are not reads."""
    return [(m, p) for m, p in daemon.since_mark() if m != "GET"]


# -- replace_body -------------------------------------------------------------------


def _replace(daemon: Daemon, markdown: str = "new") -> dict:
    return daemon.call(op="replace_body", page_id=P1, profile="editor", markdown=markdown,
                       expected_body_version=daemon.read_ok()["body_version"])


def _assert_half_replaced(daemon: Daemon, fake: FakeNotion, answer: dict, *, written: int,
                          trashed: int, fault: Fault = _wait) -> None:
    """Stopped part way on a change; its revert writes nothing over it. After an answer
    lost, the request may land yet."""
    lost = fault is _lose
    assert answer["code"] == ("outcome_unknown" if lost else "partial_write"), answer
    assert answer["error"].endswith("read the body before writing it again"), answer
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"], row["version_after"]) == (
        *(("unknown", "outcome_unknown") if lost else ("failed", "version_conflict")),
        "unknown"), row
    after = json.loads(row["after_json"])
    assert (after["written"], after["trashed"]) == (written, trashed), after
    before = [_said(b) for b in fake._children[P1]]
    daemon.mark = len(fake.requests)

    back = daemon.call(op="revert", profile="editor", write_id=answer["write_id"])

    assert back["code"] == ("version_conflict" if lost else "invalid_value"), back
    assert ("someone edited it since" if lost else
            f"replace_body with 'before' of write {answer['write_id']} (tool list_writes), any "
            "edit of the body carried over") in back["error"], back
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
    _assert_half_replaced(daemon, fake, answer, written=1, trashed=1, fault=fault)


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
    version = daemon.read_ok()["body_version"]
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
    # Nobody edited the body: not said of anyone.
    refused = daemon.revert(answer["write_id"])
    assert "is partly written" in refused["error"], refused
    assert "made in Notion" not in refused["error"]


# -- the revert of an append_body ------------------------------------------------------


def _appended(daemon: Daemon, fake: FakeNotion, count: int) -> tuple[int, list[dict]]:
    """An append of `count` paragraphs after one: its row, its blocks as the fake
    holds them."""
    _paragraphs(fake, 1)
    answer = daemon.call(op="append_body", page_id=P1, profile="editor",
                         markdown="\n\n".join(f"new {n}" for n in range(count)),
                         expected_body_version=daemon.read_ok()["body_version"])
    assert answer["ok"] is True, answer
    return answer["write_id"], list(fake._children[P1][1:])


def _assert_revert_stopped(daemon: Daemon, fake: FakeNotion, write_id: int, answer: dict,
                           trashed: list[dict], left: list[dict], fault: Fault = _wait) -> None:
    """Stopped on a change, its row keeps what is left; a revert again sends nothing."""
    lost = fault is _lose
    assert answer["code"] == ("outcome_unknown" if lost else "partial_write" if trashed
                              else "version_conflict"), answer
    assert "nothing was written" not in answer["error"], answer
    by_hand = (
        "to trash by hand what the revert left: read_body, then delete_blocks, with its "
        "body_version, those nobody edited since, themselves or a block inside them, of the "
        f"append's blocks not yet trashed: {', '.join(b['id'] for b in left)}")
    assert answer["error"].endswith(by_hand), answer
    row = daemon.writes()[-1]
    assert (row["op"], row["state"], row["reason"]) == (
        "revert", *(("unknown", "outcome_unknown") if lost
                    else ("failed", "version_conflict"))), row
    after = json.loads(row["after_json"])
    assert (after["trashed"], after["left"]) == (len(trashed), [b["id"] for b in left]), after
    daemon.mark = len(fake.requests)

    again = daemon.revert(write_id)

    assert again["code"] == "version_conflict", again
    assert again["error"].endswith(by_hand), again
    assert _changes(daemon) == []


@FAULTS
@pytest.mark.parametrize("edited", [0, 1], ids=["the block sent", "the block after it"])
def test_an_appended_block_edited_as_its_revert_waits_is_not_trashed(
    daemon: Daemon, fake: FakeNotion, edited: int, fault: Fault
) -> None:
    write_id, made = _appended(daemon, fake, 2)
    fault(fake, made[0]["id"], lambda: _edit(made[edited]))

    answer = daemon.revert(write_id)

    _assert_revert_stopped(daemon, fake, write_id, answer, [], made, fault)
    assert fake.deletes() == [made[0]["id"]]
    assert _said(fake._children[P1][1 + edited]) == EDITED


def test_an_appended_block_edited_once_another_is_in_the_trash_is_not_trashed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, made = _appended(daemon, fake, 3)
    _wait(fake, made[1]["id"], lambda: _edit(made[2]))

    answer = daemon.revert(write_id)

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

    answer = daemon.revert(write_id)

    assert answer["ok"] is True, answer
    assert [_said(b) for b in fake._children[P1]] == ["p0"]
    assert _body_gets(daemon) == 2 + 2 * waits


def test_a_lost_trash_of_the_last_appended_block_that_lands_during_the_look_is_done(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, made = _appended(daemon, fake, 2)
    _lands_in_the_look(fake, made[1]["id"])

    answer = daemon.revert(write_id)

    assert answer["ok"] is True, answer
    assert (answer["trashed"], answer["left"]) == (2, [])
    assert answer["body_version"] == daemon.read_ok()["body_version"]
    assert fake.deletes() == [b["id"] for b in made]


def test_a_lost_trash_of_an_appended_block_that_lands_during_the_look_leaves_the_next(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Nobody else changed the body: a revert again takes up what is left."""
    write_id, made = _appended(daemon, fake, 2)
    _lands_in_the_look(fake, made[0]["id"])

    answer = daemon.revert(write_id)

    assert answer["code"] == "partial_write", answer
    assert json.loads(daemon.writes()[-1]["after_json"])["left"] == [made[1]["id"]]
    assert fake.deletes() == [made[0]["id"]]
    again = daemon.revert(write_id)
    assert (again["ok"], again.get("left")) == (True, []), again
    assert [_said(b) for b in fake._children[P1]] == ["p0"]


# -- a block moved to another page, an equal one left in its place --------------------------


def _assert_left_there(daemon: Daemon, fake: FakeNotion, answer: dict, moved: dict,
                       said: str, fault: Fault = _wait) -> None:
    """The body reads as it did: only the id tells that the block is elsewhere."""
    lost = fault is _lose
    assert answer.get("code") == ("outcome_unknown" if lost else "version_conflict"), answer
    assert f"block {moved['id']} is no longer in the body" in answer["error"], answer
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"]) == (
        ("unknown", "outcome_unknown") if lost else ("failed", "version_conflict")), row
    assert fake._children[P2][-1]["id"] == moved["id"]
    assert _said(fake._children[P2][-1]) == said


@FAULTS
def test_an_old_block_moved_away_is_not_trashed_by_a_replace(
    daemon: Daemon, fake: FakeNotion, fault: Fault
) -> None:
    """An empty markdown: the first request is a DELETE."""
    old = _paragraphs(fake, 2)
    _put(fake, P2, [block("paragraph", "there")])
    fault(fake, old[0]["id"], lambda: _move_away(fake, old[0], copied=True))

    answer = _replace(daemon, "")

    _assert_left_there(daemon, fake, answer, old[0], "p0", fault)
    assert fake.deletes() == [old[0]["id"]]


def test_an_old_block_moved_away_stops_a_replace_before_its_first_append(
    daemon: Daemon, fake: FakeNotion
) -> None:
    old = _paragraphs(fake, 2)
    _put(fake, P2, [block("paragraph", "there")])
    fake.fail(f"^/v1/blocks/{P1}/children$", 429, 1, method="PATCH", code="rate_limited",
              retry_after="30", then=lambda: _move_away(fake, old[1], copied=True))

    answer = _replace(daemon)

    _assert_left_there(daemon, fake, answer, old[1], "p1")
    assert [_said(b) for b in fake._children[P1]] == ["p0", "p1"]


@FAULTS
def test_an_appended_block_moved_away_is_not_trashed_by_its_revert(
    daemon: Daemon, fake: FakeNotion, fault: Fault
) -> None:
    write_id, made = _appended(daemon, fake, 2)
    _put(fake, P2, [block("paragraph", "there")])
    fault(fake, made[0]["id"], lambda: _move_away(fake, made[0], copied=True))

    answer = daemon.revert(write_id)

    _assert_left_there(daemon, fake, answer, made[0], "new 0", fault)
    assert fake.deletes() == [made[0]["id"]]


@pytest.mark.parametrize("reverted", [False, True], ids=["update_block", "its revert"])
def test_a_block_moved_away_is_not_written_over(
    daemon: Daemon, fake: FakeNotion, reverted: bool
) -> None:
    _p0, held = _paragraphs(fake, 2)
    _put(fake, P2, [block("paragraph", "there")])

    def update() -> dict:
        return daemon.call(op="update_block", page_id=P1, profile="editor",
                           block_id=held["id"], markdown="mine",
                           expected_body_version=daemon.read_ok()["body_version"])

    done = update() if reverted else {}
    said = _said(held)
    fake.fail(f"^/v1/blocks/{held['id']}$", 429, 1, method="PATCH", code="rate_limited",
              retry_after="30", then=lambda: _move_away(fake, held, copied=True))

    answer = daemon.revert(done["write_id"]) if reverted else update()

    _assert_left_there(daemon, fake, answer, held, said)
    _assert_nothing_written(answer)


def _assert_nothing_written(answer: dict) -> None:
    """What an update_block stopped before it landed says: the next step, and nothing
    of a trash it does not send to or of a count of blocks."""
    assert "nothing was written" in answer["error"], answer
    assert "read it again with read_body" in answer["error"]
    assert "trash" not in answer["error"] and " blocks were " not in answer["error"]


def _swap(fake: FakeNotion, one: dict, other: dict) -> None:
    """Two blocks change places and texts: the body reads, and its version is, as before."""
    held = fake._children[P1]
    at, to = held.index(one), held.index(other)
    held[at], held[to] = other, one
    one["paragraph"], other["paragraph"] = other["paragraph"], one["paragraph"]


@pytest.mark.parametrize("change", [_swap, lambda _fake, _p0, held: _edit(held)],
                         ids=["swapped with another", "edited"])
def test_an_update_stopped_by_a_change_says_nothing_was_written(
    daemon: Daemon, fake: FakeNotion, change: Callable[[FakeNotion, dict, dict], object]
) -> None:
    p0, held = _paragraphs(fake, 2)
    fake.fail(f"^/v1/blocks/{held['id']}$", 429, 1, method="PATCH", code="rate_limited",
              retry_after="30", then=lambda: change(fake, p0, held))

    answer = daemon.call(op="update_block", page_id=P1, profile="editor", block_id=held["id"],
                         markdown="mine", expected_body_version=daemon.read_ok()["body_version"])

    assert answer.get("code") == "version_conflict", answer
    assert len(fake.block_updates()) == 1
    assert "mine" not in [_said(b) for b in fake._children[P1]]
    _assert_nothing_written(answer)


def test_an_old_block_swapped_with_another_is_not_trashed_by_a_replace(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """With nothing landed yet, and the body at the same version: told by the block."""
    old = _paragraphs(fake, 2)
    _wait(fake, old[0]["id"], lambda: _swap(fake, *old))

    answer = _replace(daemon, "")

    assert answer.get("code") == "version_conflict", answer
    assert f"block {old[0]['id']} has changed" in answer["error"]
    assert "is not sent to the trash" in answer["error"]
    assert fake.deletes() == [old[0]["id"]] and len(fake._children[P1]) == 2
