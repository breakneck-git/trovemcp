"""The `revert` of a `revert` the body has moved on from by later reverts, of the same write or of
one above it, nobody having edited it: the refusal names those to revert, and done word for word
they bring back the body that the one asked had found. Notion is the fake on 127.0.0.1; every id
and text is invented.
"""

from __future__ import annotations

import json

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_body import block
from test_read_body import _put
from test_revert_append_put_back import _past_keep
from test_revert_by_hand_walked import LIST_WAY, _edit, _walk
from test_revert_edited_by_hand import _refused, _write
from test_revert_of_a_reverted_revert import CHANGED, OPS, _follow, _reverted
from test_revert_replace_in_place import _row
from test_revert_taken_up import _stopped_at, _unknown
from test_write_place_repeat import _going_on

from trove.sync.body_revert import NOT_KNOWN

Reverts = tuple[tuple[int, str], ...]
OLD = [f"old {n}" for n in range(5)]
NEW = "\n\n".join(f"new {n}" for n in range(8)) + "\n"

# The reverts of a write, each by the row it reverts (1: the write) and how it ended, and the
# row asked: calls of one revert after it, or reverts of a write above it, moved the body since.
MOVED_ON: list[tuple[Reverts, int]] = [
    (((1, "broken"), (1, "done")), 2),
    (((1, "broken"), (1, "left")), 2),
    (((1, "left"), (1, "broken")), 2),
    (((1, "left"), (1, "left"), (1, "done")), 2),
    (((1, "left"), (1, "left"), (1, "done")), 3),
    (((1, "left"), (1, "left"), (1, "left")), 2),
    # The later call was reverted in part.
    (((1, "broken"), (1, "left"), (3, "left")), 2),
    (((1, "broken"), (1, "left"), (3, "broken")), 2),
    # The later call, or what reverted it, was stopped once all was done.
    (((1, "left"), (1, "stopped at its end")), 2),
    (((1, "left"), (1, "left"), (3, "stopped at its end")), 2),
    # The later call ended the revert of the first, and was reverted in part.
    (((1, "left"), (2, "left"), (2, "done"), (4, "broken")), 3),
    # The revert asked was done, and the write reverted anew.
    (((1, "left"), (2, "done"), (1, "broken")), 3),
    (((1, "left"), (2, "done"), (1, "done")), 3),
    (((1, "left"), (2, "done"), (1, "left"), (1, "left")), 3),
    (((1, "left"), (2, "done"), (1, "left"), (4, "broken")), 3),
    (((1, "left"), (2, "left"), (2, "done"), (1, "left")), 3),
    (((1, "left"), (2, "left"), (2, "done"), (1, "left")), 4),
    (((1, "left"), (2, "left"), (3, "done"), (2, "done"), (1, "left")), 5),
    (((1, "left"), (2, "left"), (2, "done"), (1, "stopped at its end")), 3),
    # The call that took up the one asked stands on what undid the first of them.
    (((1, "done"), (2, "done"), (3, "broken"), (3, "done")), 4),
    (((1, "stopped at its end"), (1, "done"), (3, "left"), (3, "done"),
      (5, "stopped at its end")), 4),
    # The later call was reverted to its end, and that undone again since, in part or whole.
    (((1, "broken"), (1, "done"), (3, "done"), (4, "left")), 2),
    (((1, "left"), (1, "done"), (3, "done"), (4, "broken")), 2),
    (((1, "left"), (1, "left"), (1, "done"), (4, "done"), (5, "left")), 3),
    (((1, "broken"), (1, "done"), (3, "done"), (4, "done")), 2),
    (((1, "broken"), (1, "done"), (3, "done"), (4, "done"), (5, "done"), (6, "left")), 2),
]


def _asked(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str,
           reverts: Reverts, new: str = NEW) -> list[str]:
    """The write and its `reverts`: the body before the write, and as each left it, by row."""
    _put(fake, P1, [block("paragraph", text) for text in OLD])
    bodies = [daemon.read_ok()["markdown"]]
    assert _write(daemon, op, markdown=new)["write_id"] == 1
    bodies.append(daemon.read_ok()["markdown"])
    for row, ended in reverts:
        assert _reverted(daemon, fake, monkeypatch, row, ended) == len(bodies)
        bodies.append(daemon.read_ok()["markdown"])
    return bodies


@OPS
@pytest.mark.parametrize(("reverts", "asked"), MOVED_ON, ids=lambda case: str(case) if isinstance(
    case, int) else ", ".join(f"{ended} of {row}" for row, ended in case))
def test_what_moved_the_body_on_is_named_and_ends_at_the_body_the_revert_asked_had_found(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, reverts: Reverts,
    asked: int
) -> None:
    bodies = _asked(daemon, fake, monkeypatch, op, reverts)

    said = _refused(daemon, fake, asked, "invalid_value")

    assert "has changed" not in said and "by hand" not in said, said  # nobody edited it
    assert (f"reverts made since write {asked} have moved the body on" in said) is (
        f"; that undoes write {asked} as well" in said), said
    _follow(daemon, said, asked)
    assert daemon.read_ok()["markdown"] == bodies[reverts[asked - 2][0]]


@OPS
@pytest.mark.parametrize("what", ["added", "changed"])
@pytest.mark.parametrize(("reverts", "asked"), [
    (((1, "broken"), (1, "done")), 2), (((1, "broken"), (1, "left")), 2),
    (((1, "left"), (2, "done"), (1, "broken")), 3)], ids=["done", "left", "above"])
def test_an_edit_since_is_told_the_way_by_the_body_the_revert_asked_had_found_and_is_kept(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, what: str,
    reverts: Reverts, asked: int
) -> None:
    bodies = _asked(daemon, fake, monkeypatch, op, reverts)
    _edit(fake, what)

    said = _refused(daemon, fake, asked)

    assert CHANGED in said, said
    _walk(daemon, fake, said, asked, f"{bodies[0]}\n{NEW}")
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{bodies[reverts[asked - 2][0]]}"


@OPS
@pytest.mark.parametrize("edited", [False, True], ids=["no edit", "an edit"])
@pytest.mark.parametrize(("reverts", "by"), [
    (((1, "broken"), (1, "done"), (3, "done")), 4),
    (((1, "left"), (1, "left"), (1, "done"), (4, "done")), 5),
    (((1, "broken"), (1, "left"), (3, "done"), (1, "left"), (5, "done")), 4),
    (((1, "broken"), (1, "done"), (3, "done"), (4, "done"), (5, "done")), 4)],
    ids=["two calls", "three calls", "and the write reverted anew", "that undone and put back"])
def test_a_call_whose_later_one_was_reverted_to_the_end_is_told_as_reverted_with_it(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, reverts: Reverts,
    by: int, edited: bool
) -> None:
    bodies = _asked(daemon, fake, monkeypatch, op, reverts)
    assert bodies[by] == bodies[1]  # what the revert of write 2 would have brought back
    if edited:
        _edit(fake, "added")

    said = _refused(daemon, fake, 2, "invalid_value")

    assert f"write 2 is already reverted by write {by}, " in said and "changed" not in said, said
    if not edited:  # and the write it names to do both again does
        again = daemon.revert(int(said.split("nothing was written: revert write ")[1].split()[0]))
        assert again["ok"] is True and daemon.read_ok()["markdown"] == bodies[by - 1], (said, again)


def test_a_call_reverted_in_part_after_a_later_one_was_to_the_end_is_not_told_as_reverted(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reverts of the later call left the body once more as the call asked had, and its own
    revert went on from there."""
    bodies = _asked(daemon, fake, monkeypatch, "append_body", (
        (1, "done"), (2, "done"), (3, "left"), (3, "done"), (5, "done"), (6, "left"), (4, "left"),
        (8, "broken at once")),
        "new 0\n\nnew 1\n\nnew 2\n\nnew 3\n")

    _follow(daemon, _refused(daemon, fake, 4, "invalid_value"), 4)

    assert daemon.read_ok()["markdown"] == bodies[3]


@OPS
def test_an_edit_after_the_revert_of_the_call_asked_was_begun_is_told_by_what_that_one_left(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """It was begun after a later call was reverted to its end: the one asked is undone in part."""
    _asked(daemon, fake, monkeypatch, op, (
        (1, "done"), (2, "done"), (3, "left"), (3, "done"), (5, "done"), (6, "left"), (4, "left")),
        "new 0\n\nnew 1\n\nnew 2\n\nnew 3\n")
    left = json.loads(_row(daemon, 8)["after_json"])["left"]
    _edit(fake, "added")

    said = _refused(daemon, fake, 4, "version_conflict")

    assert left and said.endswith(f"not yet trashed: {', '.join(left)}"), said


def test_a_stopped_revert_of_a_write_put_back_anew_is_not_said_to_leave_the_blocks_it_made_first(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Those are in the trash: others stand in their place."""
    bodies = _asked(daemon, fake, monkeypatch, "append_body", (
        (1, "left"), (2, "done"), (1, "left")))
    made = json.loads(_row(daemon, 1)["after_json"])["made"]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = 'pending', finished_at = NULL, after_json = "
                            "NULL, version_after = NULL WHERE id = 4")
    _refused(daemon, fake, 3, "invalid_value")

    said = _refused(daemon, fake, 1, "invalid_value")

    assert not [block_id for block_id in made if block_id in said], said
    _walk(daemon, fake, said, 1, f"{bodies[0]}\n{NEW}")
    assert daemon.read_ok()["markdown"] == bodies[0]


def test_after_a_later_call_was_put_back_with_its_answer_lost_the_body_is_said_to_be_not_known(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The blocks of the append are back in the body, but the journal does not hold that."""
    _asked(daemon, fake, monkeypatch, "append_body", ((1, "left"), (1, "done")))
    fake.fail("/children$", 502, 1, method="PATCH", applied=True,
              then=lambda: fake.fail("/children$", 500, 9, method="GET"))
    lost = daemon.revert(3)
    fake.clear_failures()
    assert lost["code"] == "outcome_unknown", lost

    said = _refused(daemon, fake, 2, "invalid_value")

    assert f"have moved the body on, the last by write {lost['write_id']}, and " in said, said
    assert "has changed" not in said, said


def test_the_start_of_a_list_set_after_a_call_put_back_with_its_answer_lost_is_told_as_that(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The blocks of the append did not come back: but for that start the body is as it was."""
    _asked(daemon, fake, monkeypatch, "append_body", ())
    _put(fake, P1, [block("numbered_list_item", "old"), *fake._children[P1][1:]])
    write_id = _write(daemon, "append_body", markdown=NEW)["write_id"]
    first = _reverted(daemon, fake, monkeypatch, write_id, "left")
    last = _reverted(daemon, fake, monkeypatch, write_id, "done")
    fake.fail("/children$", 502, 1, method="PATCH",
              then=lambda: fake.fail("/children$", 500, 9, method="GET"))
    assert daemon.revert(last)["code"] == "outcome_unknown"
    fake.clear_failures()
    fake._children[P1][0]["numbered_list_item"]["list_start_index"] = 4

    said = _refused(daemon, fake, first, "version_conflict")

    assert LIST_WAY in said and NOT_KNOWN not in said, said


def test_a_call_of_a_revert_ended_by_another_since_is_not_told_to_be_reached_by_reverts(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Write 5 was reverted, but not by write 7 alone: the body is not put back as it found it."""
    new = "new 0\n\nnew 1\n\nnew 2\n\nnew 3\n"
    bodies = _asked(daemon, fake, monkeypatch, "append_body", (
        (1, "stopped at its end"), (1, "done"), (3, "left"), (4, "left"), (5, "stopped at its end"),
        (5, "done"), (4, "done")), new)

    said = _refused(daemon, fake, 7, "invalid_value")

    assert "none of them leads back" in said, said
    _walk(daemon, fake, said, 6, f"{bodies[0]}\n{new}")
    assert daemon.read_ok()["markdown"] == bodies[5]


@OPS
@pytest.mark.parametrize("kept", [True, False], ids=["kept", "a call past the keep"])
@pytest.mark.parametrize("edited", [False, True], ids=["no edit", "an edit"])
def test_with_the_body_the_reverts_do_not_lead_back_to_the_way_is_by_hand(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, edited: bool,
    kept: bool
) -> None:
    """The revert asked undid one that had begun to undo the first call; the second call then took
    up what the first left, and the revert of it brings back the body before both."""
    bodies = _asked(daemon, fake, monkeypatch, op, (
        (1, "left"), (2, "broken at once"), (3, "done"), (1, "done")))
    if not kept:  # it was done: that it moved the body its state tells
        _past_keep(daemon, 2)
    if edited:
        _edit(fake, "added")

    said = _refused(daemon, fake, 4, "invalid_value")

    assert "none of them leads back" in said and "has changed" not in said, said
    _walk(daemon, fake, said, 4, f"{bodies[0]}\n{NEW}")
    assert daemon.read_ok()["markdown"] == ("theirs\n\n" if edited else "") + bodies[3]


@OPS
@pytest.mark.parametrize("edited", [False, True], ids=["no edit", "an edit"])
def test_after_a_later_call_of_unknown_outcome_the_body_as_read_now_tells_whether_it_was_edited(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, edited: bool
) -> None:
    bodies = _asked(daemon, fake, monkeypatch, op, ((1, "left"),))
    left = json.loads(_row(daemon, 2)["after_json"])["left"]
    _stopped_at(daemon, fake, "DELETE", left[1], landed=True)
    lost = _unknown(daemon, daemon.revert(1))
    _going_on(daemon, fake)
    if edited:
        _edit(fake, "added")

    said = _refused(daemon, fake, 2, "version_conflict" if edited else "invalid_value")

    if edited:
        assert f"the body has changed since write {lost['id']}, " in said, said
        _walk(daemon, fake, said, 2, f"{bodies[0]}\n{NEW}")
    else:
        _follow(daemon, said, 2)
    assert daemon.read_ok()["markdown"] == ("theirs\n\n" if edited else "") + bodies[1]
