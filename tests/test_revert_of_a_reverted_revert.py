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
from test_append_body import journaled_revert, stopped_revert
from test_body import block
from test_read_body import _put
from test_revert_append_put_back import _past_keep
from test_revert_by_hand_walked import (
    BUT_THEIRS,
    LIST_WAY,
    NEW,
    _broken_revert,
    _edit,
    _someone_adds,
    _walk,
)
from test_revert_edited_by_hand import _refused, _write
from test_revert_replace_broken_off import APPENDS
from test_revert_replace_in_place import _moved_away, _row
from test_revert_taken_up import _stopped_at, _unknown
from test_write_place_repeat import _going_on

from trove import write_protocol
from trove.sync.body_revert import ITS_LAST
from trove.sync.body_trashed import as_read
from trove.sync.body_write import LEFT_AS
from trove.sync.write_journal import STOPPED, UNSENT, landed_then_failed
from trove.version import canonical_json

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


# The reverts of a write, each by the row it reverts (1: the write) and how it ended, the last of
# them not one to revert: refused at its first request, or stopped once it had trashed all.
NOT_TO_REVERT = [((1, "left"), (2, "done"), (3, "left"), (3, "broken at once")),
                 ((1, "left"), (2, "done"), (3, "left"), (3, "left"), (3, "broken at once"),
                  (3, "broken at once")),
                 ((1, "left"), (1, "broken at once"), (2, "left")),
                 ((1, "broken"), (1, "broken at once"), (2, "broken")),
                 ((1, "left"), (2, "done"), (3, "stopped at its end")),
                 ((1, "left"), (2, "done"), (3, "left"), (3, "stopped at its end")),
                 ((1, "left"), (2, "left"), (3, "done"), (4, "stopped at its end")),
                 ((1, "left"), (2, "stopped at its end")),
                 ((1, "left"), (2, "left"), (3, "stopped at its end"))]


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
        elif ended.startswith("broken"):
            fake.fail("^/v1/blocks/[^/]+$", 400, 1, method="DELETE",
                      after=int(ended == "broken"), code="validation_error")
        elif ended == "unread":  # the body before written back whole, and no read after it
            fake.fail(APPENDS, 500, 9, method="GET", after=1)
        answer = daemon.revert(write_id)
    if ended == "unread":
        fake.clear_failures()
        row = _row(daemon, answer["write_id"])
        assert row["version_after"] == "unknown" and LEFT_AS in json.loads(row["after_json"]), row
    if ended == "lost":
        fake.clear_failures()
        assert answer["code"] == "outcome_unknown", answer
        assert daemon.read_ok()["body_version"] in \
            json.loads(_row(daemon, answer["write_id"])["after_json"])["versions"], answer
    assert answer["ok"] is (ended in ("left", "done", "stopped at its end")), answer
    if answer["ok"]:
        assert bool(answer.get("left")) is (ended == "left"), answer
    if ended == "stopped at its end":
        # Its row as it stood before it was closed, no more of it than how the last block it
        # trashed was read.
        kept = {"as_read": as_read(daemon.client.get_block(fake.deletes()[-1]))} \
            if answer.get("trashed") else None
        with daemon.conn:
            daemon.conn.execute(
                "UPDATE writes SET state = 'pending', after_json = ?, version_after = NULL, "
                "finished_at = NULL WHERE id = ?",
                (kept and canonical_json(kept), answer["write_id"]))
            daemon.conn.execute("UPDATE writes SET reverted_by = NULL WHERE reverted_by = ?",
                                (answer["write_id"],))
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
    """What `said`, the refusal of the revert of `write_id`, says to revert, done to the letter:
    that one is the last of them, or is said to be undone with the last."""
    one = rf"(?:write \d+|{ITS_LAST})"
    way = re.search(rf"; nothing was written: revert ({one}(?:, then {one})*), (each )?again until "
                    r"its answer names no block in 'left'(?:; that undoes write (\d+) as well)?$",
                    said)
    assert way is not None, said
    named = way[1].split(", then ")
    assert named[0] != ITS_LAST and bool(way[2]) is (len(named) > 1), said
    assert (way[3] or named[-1].removeprefix("write ")) == str(write_id), said
    answer: dict = {}
    for name in named:
        row = answer["write_id"] if name == ITS_LAST else int(name.removeprefix("write "))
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


@OPS
@pytest.mark.parametrize("reverts", NOT_TO_REVERT, ids=lambda reverts: ", ".join(
    f"{ended} of {row}" for row, ended in reverts))
def test_no_revert_that_has_none_of_its_own_is_named(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str,
    reverts: tuple[tuple[int, str], ...]
) -> None:
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(5)])
    before = daemon.read_ok()["markdown"]
    write_id = _write(daemon, op, markdown="\n\n".join(f"new {n}" for n in range(8)))["write_id"]
    assert write_id == 1
    for row, ended in reverts:
        _reverted(daemon, fake, monkeypatch, row, ended)

    answer = daemon.revert(write_id)

    if not answer["ok"]:
        assert answer["code"] == "invalid_value" and "changed" not in answer["error"], answer
        _follow(daemon, answer["error"], write_id)
    assert daemon.read_ok()["markdown"] == before


def _new_beside_the_old(daemon: Daemon, fake: FakeNotion) -> int:
    """A replace that trashed none of the old blocks: its row does not name those it wrote."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    read = daemon.read_ok()
    fake.fail("^/v1/blocks/[^/]+$", 400, 1, method="DELETE", code="validation_error")
    wrote = daemon.call(op="replace_body", profile="editor", page_id=P1, markdown=NEW,
                        expected_body_version=read["body_version"])
    assert wrote["code"] == "partial_write", wrote
    return int(wrote["write_id"])


@OPS
@pytest.mark.parametrize("last", ["left", "broken"])
def test_a_revert_refused_at_its_first_trash_is_passed_over_by_all_that_go_on_from_the_reverts(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, last: str
) -> None:
    """It only had blocks to trash, no body to write back: an append on an empty page, or a
    replace that trashed none of the old blocks. The way named does not end at the blocks it
    had left, which the reverts after it wrote anew."""
    if op == "replace_body":
        write_id = _new_beside_the_old(daemon, fake)
        before = "old 0\n\nold 1\n\nold 2\n"
    else:
        write_id, before = _write(daemon, op, markdown=NEW)["write_id"], ""
    by = _reverted(daemon, fake, monkeypatch, write_id, "left")
    back = _reverted(daemon, fake, monkeypatch, by, "done")
    _reverted(daemon, fake, monkeypatch, write_id, "broken at once")
    _reverted(daemon, fake, monkeypatch, back, last)

    _follow(daemon, _refused(daemon, fake, write_id, "invalid_value"), write_id)

    assert daemon.read_ok()["markdown"] == before


def test_the_blocks_a_replace_wrote_anew_are_named_as_a_revert_refused_since_had_them_left(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its blocks are others than it wrote, and that revert found those that stand now."""
    write_id = _new_beside_the_old(daemon, fake)
    by = _reverted(daemon, fake, monkeypatch, write_id, "left")
    _reverted(daemon, fake, monkeypatch, by, "done")
    refused = _reverted(daemon, fake, monkeypatch, write_id, "broken at once")
    left = json.loads(_row(daemon, refused)["after_json"])["left"]
    assert left and set(left) < set(fake.block_ids(P1))
    _put(fake, P1, [*fake._children[P1], block("paragraph", "theirs")])

    said = _refused(daemon, fake, write_id, "version_conflict")

    assert said.endswith(f"not yet trashed: {', '.join(left)}"), said


@OPS
def test_what_a_revert_found_left_after_a_trash_of_unknown_outcome_is_named_exactly(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """It was refused at its first trash, but had read the body before: the block whose trash had
    no answer was gone by then."""
    write_id = _new_beside_the_old(daemon, fake) if op == "replace_body" \
        else _write(daemon, op, markdown=NEW)["write_id"]
    made = fake.block_ids(P1)[-4:]
    _stopped_at(daemon, fake, "DELETE", made[1], landed=True)
    _unknown(daemon, daemon.revert(write_id))
    _going_on(daemon, fake)
    _reverted(daemon, fake, monkeypatch, write_id, "broken at once")
    _put(fake, P1, [*fake._children[P1], block("paragraph", "theirs")])

    said = _refused(daemon, fake, write_id, "version_conflict")

    assert "may be in the trash already" not in said, said
    assert said.endswith(f"not yet trashed: {', '.join(made[2:])}"), said


@OPS
@pytest.mark.parametrize("held", ["as read", "unknown", None, b"\xff\xfe{"])
def test_a_revert_refused_at_its_first_trash_after_one_of_unknown_outcome_is_gone_on_from(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str,
    held: str | bytes | None
) -> None:
    """From the body that one read, or from the body as it is where its row holds no version, or
    one that cannot be read."""
    write_id = _new_beside_the_old(daemon, fake) if op == "replace_body" \
        else _write(daemon, op, markdown=NEW)["write_id"]
    made = fake.block_ids(P1)[-4:]
    _stopped_at(daemon, fake, "DELETE", made[1], landed=True)
    _unknown(daemon, daemon.revert(write_id))
    _going_on(daemon, fake)
    by = _reverted(daemon, fake, monkeypatch, write_id, "broken at once")
    if held != "as read":
        with daemon.conn:
            daemon.conn.execute("UPDATE writes SET version_after = ? WHERE id = ?", (held, by))

    answer = daemon.revert(write_id)

    assert answer["ok"] is True, answer
    assert not set(made) & set(fake.block_ids(P1)), answer


def _lost_then_refused(daemon: Daemon, fake: FakeNotion, op: str, *,
                       landed: bool = False) -> tuple[int, list[str]]:
    """A write, a revert of it that lost the answer to its second request, which has not `landed`
    yet, or has, and one refused at its first: it had read the body after that. The write, and the
    blocks its revert has still to carry back."""
    if op == "delete_blocks":
        _put(fake, P1, [block("paragraph", f"old {n}") for n in range(5)])
        going = fake.block_ids(P1)[2:]
        write_id = _write(daemon, op, block_ids=going)["write_id"]
    else:
        write_id = _new_beside_the_old(daemon, fake) if op == "replace_body" \
            else _write(daemon, op, markdown=NEW)["write_id"]
        going = fake.block_ids(P1)[-4:]
    sent = "PATCH" if op == "delete_blocks" else "DELETE"
    _stopped_at(daemon, fake, sent, going[1], landed=landed)
    _unknown(daemon, daemon.revert(write_id))
    _going_on(daemon, fake)
    fake.fail("^/v1/blocks/[^/]+$", 400, 1, method=sent, code="validation_error")
    assert daemon.revert(write_id)["code"] == "notion_error"
    fake.clear_failures()
    return write_id, going[1 + landed:]


def _lands(daemon: Daemon, fake: FakeNotion, op: str, block_id: str) -> None:
    """The request whose answer was lost reaches Notion."""
    if op == "delete_blocks":
        daemon.client.update_block(block_id, {"in_trash": False})
    else:
        fake._trash_block(block_id)


@pytest.mark.parametrize("late", [True, False], ids=["lands", "never lands"])
@pytest.mark.parametrize("op", ["append_body", "replace_body", "delete_blocks"])
def test_a_request_of_a_revert_that_lands_after_the_next_was_refused_is_no_edit(
    daemon: Daemon, fake: FakeNotion, op: str, late: bool
) -> None:
    write_id, left = _lost_then_refused(daemon, fake, op)
    if late:
        _lands(daemon, fake, op, left[0])

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    there = fake.block_ids(P1)
    assert len(there) == 5 and there[-2:] == left if op == "delete_blocks" \
        else not set(left) & set(there), answer


@pytest.mark.parametrize("late", [True, False], ids=["lands", "never lands"])
@OPS
def test_a_block_whose_trash_may_land_after_the_next_revert_was_refused_is_named_as_that(
    daemon: Daemon, fake: FakeNotion, op: str, late: bool
) -> None:
    """Someone edited the body since."""
    write_id, left = _lost_then_refused(daemon, fake, op)
    if late:
        _lands(daemon, fake, op, left[0])
    _put(fake, P1, [*fake._children[P1], block("paragraph", "theirs")])

    said = _refused(daemon, fake, write_id, "version_conflict")

    assert "the first of these may be in the trash already" in said, said
    assert said.endswith(f"not yet trashed: {', '.join(left)}"), said


def test_an_edit_in_a_block_brought_back_is_kept_where_the_next_revert_was_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """That one read the body with the block back: as it read it, the body stands no more."""
    write_id, left = _lost_then_refused(daemon, fake, "delete_blocks", landed=True)
    _edit(fake, "itself")
    stood = fake.block_ids(P1)

    said = _refused(daemon, fake, write_id, "version_conflict")

    assert said.endswith("the delete's blocks to carry back (the first may have landed already): "
                         f"{', '.join([stood[-1], *left])}"), said
    assert fake.block_ids(P1) == stood


def test_a_replace_one_revert_of_which_says_not_what_it_did_is_not_told_by_the_blocks_of_another(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one before it, refused at its first trash, had all of them left: the one after it has
    trashed some of those."""
    write_id = _new_beside_the_old(daemon, fake)
    made = fake.block_ids(P1)[3:]
    _reverted(daemon, fake, monkeypatch, write_id, "broken at once")
    by = _reverted(daemon, fake, monkeypatch, write_id, "left")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = '{}' WHERE id = ?", (by,))

    said = _refused(daemon, fake, write_id)

    assert not any(block_id in said for block_id in made), said
    assert f"'before' of write {write_id} " in said, said


def test_a_body_put_back_by_hand_since_blocks_were_left_is_reverted_by_the_blocks_it_has(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revert refused at its first trash had others left: the one right after it, of the write
    made anew, took one of those away, and someone has put the same text back."""
    _put(fake, P1, [])
    write_id = _write(daemon, "replace_body", markdown=NEW)["write_id"]
    wrote = daemon.read_ok()["markdown"]
    by = _reverted(daemon, fake, monkeypatch, write_id, "left")
    anew = _reverted(daemon, fake, monkeypatch, by, "done")
    _reverted(daemon, fake, monkeypatch, write_id, "broken at once")
    _reverted(daemon, fake, monkeypatch, anew, "broken")
    fake.put_children(P1, [block("paragraph", f"new {n}") for n in range(4)])
    assert daemon.read_ok()["markdown"] == wrote

    answer = daemon.revert(write_id)

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == ""


def test_what_was_written_anew_is_told_by_the_first_call_of_the_revert_that_was_undone(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The later call of it was reverted, and the body edited since: the blocks that wrote have
    their text in the row of the first call, which the later one went on from."""
    write_id = _new_beside_the_old(daemon, fake)
    first = _reverted(daemon, fake, monkeypatch, write_id, "left")
    second = _reverted(daemon, fake, monkeypatch, write_id, "done")
    anew = _reverted(daemon, fake, monkeypatch, second, "done")
    _edit(fake, "added")

    said = _refused(daemon, fake, anew)

    assert (f"any that a revert wrote among them ('written_ids' in 'after' of write {anew} names "
            f"them (list_writes id={anew}); their text is in 'before' of write {first})") in said, said


@pytest.mark.parametrize("version", [None, b"\xff\xfe{"], ids=["no version", "spoiled"])
def test_a_revert_stopped_after_one_refused_at_its_first_trash_names_the_blocks_left(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, version: bytes | None
) -> None:
    """The one stopped had sent the first of them to the trash."""
    write_id = _new_beside_the_old(daemon, fake)
    left = fake.block_ids(P1)[3:]
    _reverted(daemon, fake, monkeypatch, write_id, "broken at once")
    fake._children[P1] = [b for b in fake._children[P1] if b["id"] != left[0]]
    journaled_revert(daemon, write_id, "unknown", reason=STOPPED, version_after=version)

    said = _refused(daemon, fake, write_id, "invalid_value")

    assert "which was stopped before or while it sent to the trash the blocks of the replace" \
        in said, said
    assert (f"not yet trashed: {', '.join(left[1:])}; whether someone edited block {left[0]}"
            ) in said, said


def _refused_then_stopped_and_closed(daemon: Daemon, fake: FakeNotion,
                                     monkeypatch: pytest.MonkeyPatch) -> tuple[int, list[str]]:
    """A replace with a revert refused at its first trash, and one after it whose daemon stopped
    with nothing landed, closed by a call since: the replace, and the blocks both left."""
    write_id = _new_beside_the_old(daemon, fake)
    left = fake.block_ids(P1)[3:]
    _reverted(daemon, fake, monkeypatch, write_id, "broken at once")
    stopped = stopped_revert(daemon, write_id)
    looked = daemon.call(op="revert", profile="editor", write_id=write_id, dry_run=True)
    assert looked["ok"] is True and looked["trash"] == len(left), looked
    row = _row(daemon, stopped)
    assert row["reason"] == "not_landed" and json.loads(row["after_json"]) == {"left": left}, row
    return write_id, left


def test_the_blocks_left_are_named_after_a_revert_stopped_with_nothing_landed(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its row keeps the blocks and no body it ended at; that of the replace names none."""
    write_id, left = _refused_then_stopped_and_closed(daemon, fake, monkeypatch)
    _edit(fake, "added")

    said = _refused(daemon, fake, write_id, "version_conflict")

    assert said.endswith(f"not yet trashed: {', '.join(left)}"), said


def test_a_revert_stopped_after_one_stopped_with_nothing_landed_names_the_blocks_left(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second of the two had sent the first of them to the trash."""
    write_id, left = _refused_then_stopped_and_closed(daemon, fake, monkeypatch)
    stopped_revert(daemon, write_id)
    fake._children[P1] = [b for b in fake._children[P1] if b["id"] != left[0]]

    said = _refused(daemon, fake, write_id, "invalid_value")

    assert (f"not yet trashed: {', '.join(left[1:])}; whether someone edited block {left[0]}"
            ) in said, said


@pytest.mark.parametrize("calls", [1, 2], ids=["in one call", "in two"])
@OPS
def test_a_revert_after_one_refused_and_a_late_trash_is_reverted_to_all_the_write_left(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, calls: int
) -> None:
    """The trash of a revert whose daemon stopped lands after the one refused had read the body:
    the row of that one alone holds the body with that block in it."""
    if op == "replace_body":
        write_id = _new_beside_the_old(daemon, fake)
        going = fake.block_ids(P1)[3:]
    else:
        _put(fake, P1, [block("paragraph", "old")])
        write_id = _write(daemon, op, markdown=NEW)["write_id"]
        going = fake.block_ids(P1)[1:]
    wrote = daemon.read_ok()["markdown"]
    stopped_revert(daemon, write_id)
    refused = _reverted(daemon, fake, monkeypatch, write_id, "broken at once")
    fake._trash_block(going[0])
    if calls == 2:
        _reverted(daemon, fake, monkeypatch, write_id, "left")
    undone = _reverted(daemon, fake, monkeypatch, write_id, "done")
    theirs = block("paragraph", "theirs")
    fake._children[P1].append(theirs)

    said = _refused(daemon, fake, undone, "version_conflict")

    assert f"'before' of write {refused} (tool" in said, said
    fake._children[P1].remove(theirs)
    back = daemon.revert(undone)
    assert back["ok"] is True and not back.get("left"), back
    assert daemon.read_ok()["markdown"] == wrote


def test_a_stopped_revert_whose_reason_was_lost_may_have_trashed_the_first_of_those_left(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Those are the ones of the revert before it, refused at its first trash."""
    write_id = _write(daemon, "append_body", markdown=NEW)["write_id"]
    _reverted(daemon, fake, monkeypatch, write_id, "broken at once")
    by = journaled_revert(daemon, write_id, "unknown", reason=None)

    said = _refused(daemon, fake, write_id, "invalid_value")

    assert f"was reverted in part by write {by}, which was stopped before or while" in said, said
    assert said.endswith(f"not yet trashed: {', '.join(fake.block_ids(P1))}"), said


@OPS
@pytest.mark.parametrize(("first", "maybe"), [
    ("none", False), ("stopped unsent", False), ("stopped", True), ("its answer lost", True)])
def test_the_first_block_left_is_said_to_be_gone_maybe_only_where_a_trash_of_it_had_no_answer(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, first: str,
    maybe: bool
) -> None:
    """The last revert was refused by an answer: its own trash did not land. That of the `first`,
    of the same block, may land yet."""
    write_id = _new_beside_the_old(daemon, fake) if op == "replace_body" \
        else _write(daemon, op, markdown=NEW)["write_id"]
    made = fake.block_ids(P1)[-4:]
    if first.startswith("stopped"):
        journaled_revert(daemon, write_id, "pending", after_json=json.dumps(
            {UNSENT: True}) if first == "stopped unsent" else None)
    elif first != "none":
        _stopped_at(daemon, fake, "DELETE", made[0], landed=False)
        _unknown(daemon, daemon.revert(write_id))
        _going_on(daemon, fake)
    _reverted(daemon, fake, monkeypatch, write_id, "broken at once")
    _edit(fake, "added")

    said = _refused(daemon, fake, write_id, "version_conflict")

    assert ("the first of these may be in the trash already" in said) is maybe, said
    assert said.endswith(f"not yet trashed: {', '.join(made)}"), said


def test_a_revert_stopped_before_any_request_of_it_went_wrote_no_block_of_the_write_anew(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The blocks of the append stand as it made them: they are trashed, and those before it
    stay, their ids as they were."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    stood = fake.block_ids(P1)
    write_id = _write(daemon, "append_body", markdown=NEW)["write_id"]
    with monkeypatch.context() as no_time:
        no_time.setattr(write_protocol, "trashes_max", lambda: 0)
        none = daemon.revert(write_id)
    assert none["ok"] is True and len(none["left"]) == 4, none
    back = daemon.revert(none["write_id"])
    assert back["ok"] is True, back
    journaled_revert(daemon, back["write_id"], "unknown", reason=STOPPED,
                     after_json=json.dumps({UNSENT: True}))

    answer = daemon.revert(write_id)

    assert answer["ok"] is True, answer
    assert fake.block_ids(P1) == stood


@OPS
def test_after_the_revert_of_the_revert_carried_to_its_end_that_of_the_write_starts_anew(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    rows, before = _all_reverted(daemon, fake, monkeypatch, op, ("done",))

    answer = daemon.revert(rows[0])

    assert answer["ok"] is True and not answer["left"], answer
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

    # Where the last one broke off at a trash, its row holds the versions it can have left.
    assert CHANGED in said or f"the body has changed since write {rows[-1]}, " in said, said
    assert "to trash by hand what the revert left" not in said, said
    assert "outcome is not known" not in said, said
    _walk(daemon, fake, said, rows[0], NEW)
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
    _walk(daemon, fake, said, rows[0], NEW)
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{before}"


@OPS
@pytest.mark.parametrize("ended", ["done", "lost", "unread"])
def test_a_body_edited_since_the_last_revert_is_queued_to_be_read_anew_with_no_error_logged(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, op: str, ended: str
) -> None:
    """The words of the refusal are looked for in rows set aside: the body is not."""
    rows, _before = _all_reverted(daemon, fake, monkeypatch, op, ("done", ended))
    _edit(fake, "added")
    caplog.clear()

    _refused(daemon, fake, rows[0])

    assert not [r for r in caplog.records if r.exc_info], caplog.text


@OPS
def test_a_last_revert_whose_body_is_read_for_the_words_alone_is_named_itself(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The version that read tells is kept in rows set aside: by the journal that one ended, and
    has a revert of its own."""
    rows, before = _all_reverted(daemon, fake, monkeypatch, op, ("done", "unread"))

    said = _refused(daemon, fake, rows[0], "invalid_value")

    _follow(daemon, said, rows[0])
    assert daemon.read_ok()["markdown"] == before
    assert f"revert write {rows[-1]}, then " in said and ITS_LAST not in said, said


@OPS
def test_a_body_notion_does_not_give_to_tell_what_the_last_revert_left_is_said_as_that(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    rows, _before = _all_reverted(daemon, fake, monkeypatch, op, ("done", "unread"))
    fake.fail(f"/v1/blocks/{P1}$", 500, 9, method="GET", after=1)

    answer = daemon.revert(rows[0])

    assert answer["code"] == "notion_error", answer


@OPS
def test_a_block_moved_away_with_one_like_it_in_its_place_is_an_edit(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The body reads as the revert of the revert left it, but that would not go on either."""
    rows, before = _all_reverted(daemon, fake, monkeypatch, op, ("left",))
    _moved_away(fake, fake.block_ids(P1)[0])

    said = _refused(daemon, fake, rows[0])

    assert "is no longer in the body, though the body reads as it was left" in said, said
    _walk(daemon, fake, said, rows[0], NEW)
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
        assert stopped == rows[1] + 1
        with daemon.conn:  # as the row stood while it wrote that body
            daemon.conn.execute(
                "UPDATE writes SET state = 'pending', after_json = NULL, version_after = NULL "
                "WHERE id = ?", (stopped,))

    last = tuple(_row(daemon, rows[1] + 1))

    said = _refused(daemon, fake, rows[0], "invalid_value")

    assert "changed" not in said and "the body it left is not known" in said, said
    assert tuple(_row(daemon, rows[1] + 1)) == last  # its own next call says how it ended
    _walk(daemon, fake, said, rows[0], NEW)
    assert daemon.read_ok()["markdown"] == before


@OPS
def test_a_revert_the_daemon_broke_in_once_a_request_went_may_have_moved_the_body(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    rows, _before = _all_reverted(daemon, fake, monkeypatch, op, ("done", "left"))
    left = json.loads(_row(daemon, rows[-1])["after_json"])["left"]
    with daemon.conn:  # as the row is closed where the call broke at its first trash
        daemon.conn.execute(
            "UPDATE writes SET state = 'failed', reason = ?, version_after = 'unknown', "
            "after_json = ? WHERE id = ?",
            (landed_then_failed(OSError()), json.dumps({"left": left, "trashed": 0, "written": 0}), rows[-1]))

    said = _refused(daemon, fake, rows[0], "invalid_value")

    assert "changed" not in said and "the body it left is not known" in said, said


@OPS
@pytest.mark.parametrize("below", [(), ("done",)], ids=["the first", "the second"])
@pytest.mark.parametrize("edited", [False, True], ids=["no edit", "an edit"])
def test_after_a_trash_of_unknown_outcome_the_body_as_read_now_tells_whether_it_was_edited(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, edited: bool,
    below: tuple[str, ...]
) -> None:
    """The answer to a trash of the last revert was lost, and no body was read after."""
    rows, before = _all_reverted(daemon, fake, monkeypatch, op, below)
    _stopped_at(daemon, fake, "DELETE", fake.block_ids(P1)[1], landed=True)
    lost = _unknown(daemon, daemon.revert(rows[-1]))
    _going_on(daemon, fake)
    if edited:
        _edit(fake, "added")

    said = _refused(daemon, fake, rows[0], "version_conflict" if edited else "invalid_value")

    if edited:
        assert f"the body has changed since write {lost['id']}, whose outcome is not known, and " \
            in said, said
        assert "to trash by hand what the revert left" not in said, said
        _walk(daemon, fake, said, rows[0], NEW)
    else:
        _follow(daemon, said, rows[0])
    assert daemon.read_ok()["markdown"] == ("theirs\n\n" if edited else "") + before


@OPS
@pytest.mark.parametrize("edited", [False, True], ids=["no edit", "an edit"])
def test_a_body_not_read_after_the_last_revert_is_told_by_what_its_row_keeps(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, edited: bool
) -> None:
    """That revert has one of its own, which goes on from that body: it alone is named, and not
    the one it reverts, whose revert would write both bodies once more."""
    rows, before = _all_reverted(daemon, fake, monkeypatch, op, ("done", "unread"))
    if edited:
        _edit(fake, "added")

    said = _refused(daemon, fake, rows[0], "version_conflict" if edited else "invalid_value")

    if edited:
        assert f"the body has changed since write {rows[-1]}, and the reverts of write " in said, said
        _walk(daemon, fake, said, rows[0], NEW)
    else:
        assert f"revert write {rows[-1]}, then write {rows[0]}, each again" in said, said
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


def test_a_revert_stopped_at_its_end_is_told_with_the_first_call_it_undid_past_the_keep(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The body it left is the one the write left, though no row of its reverts holds that."""
    rows, before = _all_reverted(daemon, fake, monkeypatch, "replace_body", (),
                                 new="\n\n".join(f"new {n}" for n in range(8)))
    second = _reverted(daemon, fake, monkeypatch, rows[0], "left")
    _reverted(daemon, fake, monkeypatch, second, "stopped at its end")
    _past_keep(daemon, rows[1])

    _follow(daemon, _refused(daemon, fake, rows[0], "invalid_value"), rows[0])

    assert daemon.read_ok()["markdown"] == before


def test_the_way_by_hand_of_a_later_call_is_by_the_body_the_first_found(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows, _before = _all_reverted(daemon, fake, monkeypatch, "replace_body", ())
    second = _reverted(daemon, fake, monkeypatch, rows[0], "done")
    _reverted(daemon, fake, monkeypatch, _reverted(daemon, fake, monkeypatch, second, "left"),
              "left")
    _edit(fake, "added")

    said = _refused(daemon, fake, second)

    assert f"the body before is in 'before' of write {rows[1]} " in said, said


@OPS
def test_a_body_not_read_to_tell_whether_it_was_edited_is_said_as_that(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    rows, _before = _all_reverted(daemon, fake, monkeypatch, op, ())
    _stopped_at(daemon, fake, "DELETE", fake.block_ids(P1)[1], landed=True)
    _unknown(daemon, daemon.revert(rows[1]))
    _going_on(daemon, fake)
    # The call reads the body once: what tells the edit and what the last revert left are of it.
    fake.fail(APPENDS, 400, 9, method="GET", code="validation_error")

    said = _refused(daemon, fake, rows[0], "notion_error")

    assert "changed" not in said and "in turn" not in said, said


def test_a_body_before_lost_is_not_named_as_the_way_where_the_revert_left_the_body_unknown(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "old")])
    write_id = _write(daemon, "replace_body", markdown=NEW)["write_id"]
    fake.fail(APPENDS, 502, 1, method="PATCH", applied=True)
    assert daemon.revert(write_id)["ok"] is False
    fake.clear_failures()
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?",
                            (json.dumps(None), write_id))

    said = _refused(daemon, fake, write_id, "invalid_value")

    assert "from the page history in Notion" in said and "in 'before' of" not in said, said


@OPS
def test_a_revert_whose_own_the_journal_holds_no_row_of_is_told_the_way_by_hand(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    rows, _before = _all_reverted(daemon, fake, monkeypatch, op, ("done", "left"))
    daemon.conn.execute("PRAGMA foreign_keys = OFF")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET reverted_by = 999 WHERE id = ?", (rows[1],))

    said = _refused(daemon, fake, rows[0], "invalid_value")

    assert "by write 999, and the journal holds no row of that one" in said, said
    assert f"the body before is in 'before' of write {rows[0]} " in said, said


@OPS
def test_a_revert_whose_own_is_of_a_write_after_it_is_told_the_way_by_hand(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """No write leaves such rows, that revert one another: they name no revert to go by."""
    rows, _before = _all_reverted(daemon, fake, monkeypatch, op, ("done", "done"))
    daemon.conn.execute("PRAGMA foreign_keys = OFF")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET reverts = ? WHERE id = ?", (rows[3], rows[2]))

    said = _refused(daemon, fake, rows[0], "invalid_value")

    assert (f"by write {rows[3]}, and the journal names below that one a revert made before the "
            "write it reverts") in said, said
    assert f"the body before is in 'before' of write {rows[0]} " in said, said


@OPS
def test_a_revert_of_the_last_to_move_the_body_made_before_that_one_is_told_the_way_by_hand(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Such a row is no way down either where the reverts do not undo one another in a ring."""
    rows, _before = _all_reverted(daemon, fake, monkeypatch, op, ("done",))
    again = _reverted(daemon, fake, monkeypatch, rows[0], "left")
    last = _reverted(daemon, fake, monkeypatch, again, "left")
    daemon.conn.execute("PRAGMA foreign_keys = OFF")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET reverts = ? WHERE id = ?", (last, rows[2]))

    said = _refused(daemon, fake, rows[0], "invalid_value")

    assert (f"by write {last}, and the journal names below that one a revert made before the "
            "write it reverts") in said, said
    assert f"the body before is in 'before' of write {rows[0]} " in said, said


def test_with_no_revert_of_the_revert_that_moved_the_body_an_edit_is_told_as_after_that_one(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    write_id = _write(daemon, "replace_body", markdown=NEW)["write_id"]
    by = _reverted(daemon, fake, monkeypatch, write_id, "broken at once")
    _reverted(daemon, fake, monkeypatch, by, "broken at once")
    _edit(fake, "added")

    said = _refused(daemon, fake, write_id)

    assert "to trash by hand what the revert left" in said, said
