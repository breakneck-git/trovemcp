"""The `revert` of a write of a body whose own reverts were reverted since, in part or whole: it
does not go on from what they left, and says which of them to revert first. What it says is done
here word for word, to the body before the write, there once. Notion is the fake on 127.0.0.1;
every id and text is invented.
"""

from __future__ import annotations

import json
import re

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import stopped_revert
from test_revert_append_put_back import _past_keep
from test_revert_by_hand_walked import (
    BUT_THEIRS,
    LIST_WAY,
    NEW,
    _broken_revert,
    _edit,
    _someone_adds,
    _walk_the_chain,
)
from test_revert_edited_by_hand import _refused, _write
from test_revert_replace_broken_off import APPENDS
from test_revert_replace_in_place import _moved_away, _row
from test_revert_taken_up import _stopped_at, _unknown
from test_write_place_repeat import _going_on

from trove import write_protocol

OPS = pytest.mark.parametrize("op", ["append_body", "replace_body"])
CHANGED = "the body has changed since it was read"
# How the revert of the broken off revert of the write ended, how the revert of that one did,
# and so on down.
BELOW = [("left",), ("broken",), ("broken at once",), ("lost",),
         ("left", "left"), ("left", "broken"), ("left", "done"),
         ("broken", "left"), ("broken", "done"),
         ("done", "left"), ("done", "broken"), ("done", "done"),
         ("left", "left", "left"), ("left", "done", "left"),
         ("done", "left", "left"), ("done", "done", "left"),
         ("done", "left", "left", "left"), ("done", "left", "left", "done"),
         ("done", "done", "done", "left"), ("done", "done", "done", "done")]


def _reverted(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, write_id: int,
              ended: str) -> int:
    """The row of a revert of `write_id` that ended so."""
    with monkeypatch.context() as one_call:
        if ended == "left":
            one_call.setattr(write_protocol, "trashes_max", lambda: 2)
        elif ended == "lost":  # the answer to its second trash, which landed
            gone = f"/v1/blocks/{fake.block_ids(P1)[1]}$"
            fake.fail(gone, 502, 1, method="DELETE", applied=True)
            fake.fail(gone, 500, 9, method="GET")
        elif ended != "done":
            fake.fail("^/v1/blocks/[^/]+$", 400, 1, method="DELETE",
                      after=int(ended == "broken"), code="validation_error")
        answer = daemon.revert(write_id)
    if ended == "lost":
        fake.clear_failures()
        assert answer["code"] == "outcome_unknown", answer
        assert _row(daemon, answer["write_id"])["version_after"] == \
            daemon.read_ok()["body_version"], answer
    assert answer["ok"] is (ended in ("left", "done")), answer
    if answer["ok"]:
        assert bool(answer["left"]) is (ended == "left"), answer
    return int(answer["write_id"])


def _all_reverted(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str,
                  below: tuple[str, ...], broken: str = "trashes",
                  new: str = NEW) -> tuple[list[int], str]:
    """A write of a body, its revert broken off, and the reverts `below` that one: their rows,
    and the body before the write."""
    write_id, by, before = _broken_revert(daemon, fake, op, broken, new,
                                          old=3 if broken == "trashes" else 102)
    rows = [write_id, by]
    for ended in below:
        rows.append(_reverted(daemon, fake, monkeypatch, rows[-1], ended))
    return rows, before


def _follow(daemon: Daemon, said: str, write_id: int) -> None:
    """What `said` says to revert, done to the letter, `write_id` the last."""
    way = re.search(r"; nothing was written: revert ((?:write \d+, then )+write \d+), each again "
                    r"until its answer names no block in 'left'$", said)
    assert way is not None, said
    named = [int(row) for row in re.findall(r"\d+", way[1])]
    assert named[-1] == write_id, said
    for row in named:
        for _call in range(9):
            answer = daemon.revert(row)
            assert answer["ok"] is True, (row, said, answer)
            if not answer.get("left"):
                break


@OPS
@pytest.mark.parametrize("below", BELOW, ids=", ".join)
def test_the_reverts_to_revert_first_are_named_and_end_at_the_body_before(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str,
    below: tuple[str, ...]
) -> None:
    rows, before = _all_reverted(daemon, fake, monkeypatch, op, below)

    said = _refused(daemon, fake, rows[0], "invalid_value")

    assert "changed" not in said and "by hand" not in said, said  # nobody edited it
    _follow(daemon, said, rows[0])
    assert daemon.read_ok()["markdown"] == before


def test_the_revert_of_a_revert_in_the_middle_is_told_the_same(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows, _before = _all_reverted(daemon, fake, monkeypatch, "replace_body", ("left", "left"))

    _follow(daemon, _refused(daemon, fake, rows[1], "invalid_value"), rows[1])

    assert daemon.read_ok()["markdown"] == NEW


def test_a_revert_reverted_that_wrote_a_part_of_the_body_before_is_told_the_same(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows, before = _all_reverted(daemon, fake, monkeypatch, "replace_body", ("left",), "appends")

    _follow(daemon, _refused(daemon, fake, rows[0], "invalid_value"), rows[0])

    assert daemon.read_ok()["markdown"] == before


@OPS
@pytest.mark.parametrize("what", ["added", "changed"])
@pytest.mark.parametrize("below", [("left",), ("broken",), ("left", "left"), ("left", "done"),
                                   ("done", "left"), ("done", "done")], ids=", ".join)
def test_an_edit_since_is_told_the_way_by_the_body_before_the_write_and_is_kept(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, what: str,
    below: tuple[str, ...]
) -> None:
    rows, before = _all_reverted(daemon, fake, monkeypatch, op, below)
    _edit(fake, what)

    said = _refused(daemon, fake, rows[0])

    assert CHANGED in said and "to trash by hand what the revert left" not in said, said
    _walk_the_chain(daemon, fake, said, rows[0], NEW)
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{before}"


@OPS
def test_an_edit_among_the_trashes_of_the_revert_of_the_revert_is_kept(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """That revert reads no body after its trashes: it is done, some left."""
    rows, before = _all_reverted(daemon, fake, monkeypatch, op, ())
    with monkeypatch.context() as one_call:
        one_call.setattr(write_protocol, "trashes_max", lambda: 2)
        anew = _someone_adds(daemon, fake, lambda: daemon.revert(rows[1]), "DELETE 0")
    assert anew["ok"] is True and anew["left"], anew

    said = _refused(daemon, fake, rows[0])

    assert CHANGED in said, said
    _walk_the_chain(daemon, fake, said, rows[0], NEW)
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{before}"


@OPS
def test_a_block_moved_away_with_one_like_it_in_its_place_is_an_edit(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The body reads as the revert of the revert left it, but that would not go on either."""
    rows, before = _all_reverted(daemon, fake, monkeypatch, op, ("left",))
    _moved_away(fake, fake.block_ids(P1)[0])

    said = _refused(daemon, fake, rows[0])

    assert "is no longer in the body, though the body reads as it was left" in said, said
    _walk_the_chain(daemon, fake, said, rows[0], NEW)
    assert daemon.read_ok()["markdown"] == before


@OPS
@pytest.mark.parametrize("moved", [False, True], ids=["alone", "beside a block moved away"])
@pytest.mark.parametrize("ended", ["left", "lost"])
def test_the_start_of_a_list_set_since_is_told_where_the_reverts_go_on_with_it_set_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, ended: str,
    moved: bool
) -> None:
    new = "new 0\n\nnew 1\n\n1. new 2\n\nnew 3\n"
    rows, before = _all_reverted(daemon, fake, monkeypatch, op, (ended,), new=new)
    listed = next(b for b in fake._children[P1] if b["type"] == "numbered_list_item")
    listed["numbered_list_item"]["list_start_index"] = 4
    if moved:
        left = json.loads(_row(daemon, rows[-1])["after_json"])["left"]
        _moved_away(fake, next(i for i in left[1:] if i != listed["id"]))

    said = _refused(daemon, fake, rows[0])

    assert (LIST_WAY in said) is not moved, said
    assert (BUT_THEIRS.format(rows[0]) in said) is moved, said
    if not moved:
        del listed["numbered_list_item"]["list_start_index"]
        _follow(daemon, _refused(daemon, fake, rows[0], "invalid_value"), rows[0])
        assert daemon.read_ok()["markdown"] == before


@OPS
@pytest.mark.parametrize("how", ["its own end", "its daemon stopped"])
def test_with_the_body_the_last_revert_left_not_known_nobody_is_said_to_have_edited_it(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, how: str
) -> None:
    rows, before = _all_reverted(daemon, fake, monkeypatch, op, ())
    if how == "its own end":
        fake.fail(APPENDS, 502, 1, method="PATCH", applied=True)
        assert daemon.revert(rows[1])["code"] in ("outcome_unknown", "partial_write")
        fake.clear_failures()
    else:
        stopped = _reverted(daemon, fake, monkeypatch, rows[1], "left")
        with daemon.conn:  # as the row stood while it wrote that body
            daemon.conn.execute(
                "UPDATE writes SET state = 'pending', after_json = NULL, version_after = NULL "
                "WHERE id = ?", (stopped,))

    said = _refused(daemon, fake, rows[0], "invalid_value")

    assert "changed" not in said and "the body it left is not known" in said, said
    if how == "its daemon stopped":
        assert _row(daemon, stopped)["state"] == "unknown"
    _walk_the_chain(daemon, fake, said, rows[0], NEW)
    assert daemon.read_ok()["markdown"] == before


@OPS
@pytest.mark.parametrize("edited", [False, True], ids=["no edit", "an edit"])
def test_after_a_trash_of_unknown_outcome_the_body_as_read_now_tells_whether_it_was_edited(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, edited: bool
) -> None:
    """The answer to a trash of the revert of the revert was lost, and no body was read after."""
    rows, before = _all_reverted(daemon, fake, monkeypatch, op, ())
    _stopped_at(daemon, fake, "DELETE", fake.block_ids(P1)[1], landed=True)
    lost = _unknown(daemon, daemon.revert(rows[1]))
    _going_on(daemon, fake)
    if edited:
        _edit(fake, "added")

    said = _refused(daemon, fake, rows[0], "version_conflict" if edited else "invalid_value")

    if edited:
        assert f"the body has changed since write {lost['id']}, " in said, said
        assert "to trash by hand what the revert left" not in said, said
        _walk_the_chain(daemon, fake, said, rows[0], NEW)
    else:
        _follow(daemon, said, rows[0])
    assert daemon.read_ok()["markdown"] == ("theirs\n\n" if edited else "") + before


def test_a_revert_of_the_revert_stopped_before_it_moved_anything_is_passed_over(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows, before = _all_reverted(daemon, fake, monkeypatch, "append_body", ())
    stopped_revert(daemon, rows[1])

    assert daemon.revert(rows[0])["ok"] is True
    assert daemon.read_ok()["markdown"] == before


@OPS
def test_a_body_put_back_by_hand_as_the_write_left_it_is_reverted(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Whatever the reverts did, the body is the one the revert of the write goes by."""
    rows, before = _all_reverted(daemon, fake, monkeypatch, op, ("done", "left"))
    left = daemon.read_ok()["markdown"]
    _write(daemon, "replace_body",
           markdown=NEW if op == "replace_body" else f"{before}\n{NEW}")
    assert daemon.read_ok()["markdown"] != left

    answer = daemon.revert(rows[0])

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == before


HISTORY = "; nothing was written: put the body back by hand from the page history in Notion"


@OPS
@pytest.mark.parametrize("edited", [False, True], ids=["no edit", "an edit"])
def test_with_the_body_before_the_write_lost_the_way_is_the_page_history(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, edited: bool
) -> None:
    """The reverts named would end at the write, whose own would have no body to put back."""
    rows, _before = _all_reverted(daemon, fake, monkeypatch, op, ("left",))
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?",
                            (json.dumps(None), rows[0]))
    if edited:
        _edit(fake, "added")

    said = _refused(daemon, fake, rows[0], "version_conflict" if edited else "invalid_value")

    assert said.endswith(HISTORY) and (CHANGED in said) is edited, said


def test_with_the_first_call_of_the_revert_asked_past_the_keep_the_way_is_the_page_history(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The later call holds a body the first had changed: no row has the one to put back."""
    rows, _before = _all_reverted(daemon, fake, monkeypatch, "replace_body", ())
    second = _reverted(daemon, fake, monkeypatch, rows[0], "done")
    _reverted(daemon, fake, monkeypatch, _reverted(daemon, fake, monkeypatch, second, "left"),
              "left")
    _past_keep(daemon, rows[1])

    said = _refused(daemon, fake, second, "invalid_value")

    assert said.endswith(HISTORY) and "changed" not in said, said
    assert "is past writes_keep_days" in said, said
