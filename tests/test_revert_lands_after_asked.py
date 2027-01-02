"""A request of a `revert` that Notion carries out only later, its daemon stopped or its answer
lost: nobody having edited the body, the ways back stay as they were, whatever was asked before it
landed. Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from typing import Any

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion, _Rejected
from test_append_body import journaled_revert
from test_body import block
from test_read_body import _put
from test_revert_by_hand_walked import _edit, _walk
from test_revert_edited_by_hand import _refused, _write
from test_revert_of_a_reverted_revert import OPS, _follow, _reverted
from test_revert_replace_in_place import _row
from test_write_moved_then_trashed import ANOTHER_PAGE, _moved

from trove.sync import write_journal

NEW = "".join(f"new {n}\n\n" for n in range(8))


def _written(daemon: Daemon, fake: FakeNotion, op: str, markdown: str = NEW) -> str:
    """Write 1, of `markdown`; the body before it."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    before = daemon.read_ok()["markdown"]
    assert _write(daemon, op, markdown=markdown)["write_id"] == 1
    return before


def _stopped_on_the_way(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
                        row: int, nth: int,
                        call: Callable[[], object] | None = None) -> tuple[Any, ...]:
    """`revert` of `row`, or another `call`, its daemon stopped with the `nth` of its requests that
    change a block on the way: that request."""
    real, held = fake._route, list[tuple[Any, ...]]()
    seen = 0
    journal = sqlite3.connect(":memory:", check_same_thread=False)

    def route(method: str, path: str, query: Any, body: Any) -> Any:
        nonlocal seen
        if method in ("DELETE", "PATCH") and "/blocks/" in path and not held:
            seen += 1
            if seen == nth:
                held.append((method, path, query, body))
                file = sqlite3.connect(daemon.conn.execute("PRAGMA database_list").fetchone()[2])
                file.backup(journal)
                file.close()
        if held:
            raise _Rejected(502, "bad_gateway", "its daemon stopped")
        return real(method, path, query, body)

    with monkeypatch.context() as going:
        going.setattr(fake, "_route", route)
        daemon.revert(row) if call is None else call()
    journal.backup(daemon.conn)  # as the rows stood when the daemon stopped
    journal.close()
    write_journal.close_stopped(daemon.conn)
    fake.clear_failures()
    (late,) = held
    return late


def _journal(daemon: Daemon, upto: int) -> list[tuple[Any, ...]]:
    return [tuple(row) for row in daemon.conn.execute(
        "SELECT * FROM writes WHERE id <= ? ORDER BY id", (upto,))]


ASKED = pytest.mark.parametrize("asked", [False, True], ids=["none asked", "a middle one asked"])


@ASKED
@OPS
def test_the_last_trash_of_a_stopped_revert_lands_after_an_earlier_call_was_refused(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, asked: bool
) -> None:
    before = _written(daemon, fake, op)
    middle = _reverted(daemon, fake, monkeypatch, 1, "left")
    by = _reverted(daemon, fake, monkeypatch, 1, "left")
    left = json.loads(_row(daemon, by)["after_json"])["left"]
    late = _stopped_on_the_way(daemon, fake, monkeypatch, 1, len(left))
    rows = _journal(daemon, 4)
    if asked:
        assert daemon.revert(middle)["ok"] is False
        assert _journal(daemon, 4) == rows  # how it ended, the next revert of the write says
    fake._route(*late)

    answer = daemon.revert(1)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert daemon.read_ok()["markdown"] == before


@ASKED
def test_what_a_stopped_revert_wrote_anew_lands_after_an_earlier_call_was_refused(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, asked: bool
) -> None:
    _written(daemon, fake, "append_body")
    middle = _reverted(daemon, fake, monkeypatch, 1, "left")
    _reverted(daemon, fake, monkeypatch, 1, "left")
    done = _reverted(daemon, fake, monkeypatch, 1, "done")
    late = _stopped_on_the_way(daemon, fake, monkeypatch, done, 1)
    rows = _journal(daemon, 5)
    if asked:
        assert daemon.revert(middle)["ok"] is False
        assert _journal(daemon, 5) == rows
    fake._route(*late)

    answer = daemon.revert(done)

    assert answer["ok"] is True, answer


@OPS
def test_a_revert_stopped_with_the_body_written_back_is_named_by_the_one_it_reverts(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The journal holds it as unknown still, and a revert of it is refused."""
    before = _written(daemon, fake, op)
    done = _reverted(daemon, fake, monkeypatch, _reverted(daemon, fake, monkeypatch, 1, "left"),
                     "done")
    late = _stopped_on_the_way(daemon, fake, monkeypatch, done, 2)
    assert late[0] == "DELETE" and _row(daemon, 4)["state"] == write_journal.UNKNOWN

    said = _refused(daemon, fake, 1, "invalid_value")

    _follow(daemon, said, 1)
    assert daemon.read_ok()["markdown"] == before


@OPS
def test_a_trash_that_lands_as_the_next_revert_sends_it_again_is_no_edit(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Notion refuses that one: the block is in the trash by then."""
    before = _written(daemon, fake, op)
    real, held = fake._route, list[tuple[Any, ...]]()

    def lost(method: str, path: str, query: Any, body: Any) -> Any:
        if method == "DELETE" and not held:
            held.append((method, path, query, body))
        if held:
            raise _Rejected(502, "bad_gateway", "no answer")
        return real(method, path, query, body)

    def lands(method: str, path: str, query: Any, body: Any) -> Any:
        if held and (method, path) == held[0][:2]:
            real(*held.pop())
        return real(method, path, query, body)

    with monkeypatch.context() as going:
        going.setattr(fake, "_route", lost)
        assert daemon.revert(1)["ok"] is False
        fake.clear_failures()
        going.setattr(fake, "_route", lands)
        between = daemon.revert(1)
    assert not held, between

    answer = between if between["ok"] else daemon.revert(1)

    assert answer["ok"] is True and answer["left"] == [], (between, answer)
    assert daemon.read_ok()["markdown"] == before


# What an answer says of blocks a request of an earlier revert may write yet.
TWICE = "a second time"


def _lost_on_the_way(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
                     row: int, lost: str = "PATCH") -> tuple[Any, ...]:
    """`revert` of `row`, the answer to its first request `lost` and that request not
    carried out yet, its daemon going on: that request."""
    real, held = fake._route, list[tuple[Any, ...]]()

    def route(method: str, path: str, query: Any, body: Any) -> Any:
        if method == lost:
            held.append((method, path, query, body))
            raise _Rejected(502, "bad_gateway", "no answer")
        return real(method, path, query, body)

    with monkeypatch.context() as going:
        going.setattr(fake, "_route", route)
        assert daemon.revert(row)["code"] == "outcome_unknown"
    return held[0]


@pytest.mark.parametrize("how", ["stopped", "lost"])
@pytest.mark.parametrize("op, calls", [("replace_body", 1), ("replace_body", 2), ("revert", 1)],
                         ids=["replace", "replace in two calls", "revert"])
def test_a_revert_after_one_whose_text_may_land_yet_says_so(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, calls: int,
    how: str
) -> None:
    """The body is as it was, and that request puts its blocks in it once more."""
    before = _written(daemon, fake, "replace_body" if op == "replace_body" else "append_body")
    row = 1
    if op == "revert":
        before = daemon.read_ok()["markdown"]
        row = _reverted(daemon, fake, monkeypatch, 1, "done")
    late = _stopped_on_the_way(daemon, fake, monkeypatch, row, 1) if how == "stopped" \
        else _lost_on_the_way(daemon, fake, monkeypatch, row)
    assert late[0] == "PATCH"
    by = _row(daemon, row + 1)["id"]
    if calls == 2:
        _reverted(daemon, fake, monkeypatch, row, "left")

    answer = daemon.revert(row)

    assert answer["ok"] is True and daemon.read_ok()["markdown"] == before, answer
    fake._route(*late)
    assert daemon.read_ok()["markdown"] != before
    assert f"write {by}" in answer["warning"] and TWICE in answer["warning"], answer
    assert "read_body before the next write" in answer["warning"], answer


@pytest.mark.parametrize("how", ["refused", "nothing sent", "at a trash", "all written"])
def test_a_revert_after_one_whose_text_cannot_land_any_more_says_nothing(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    before = _written(daemon, fake, "append_body" if how == "at a trash" else "replace_body")
    if how == "refused":
        fake.fail("/children$", 400, 1, method="PATCH")
        assert daemon.revert(1)["ok"] is False
    elif how == "nothing sent":
        journaled_revert(daemon, 1, "unknown", reason="daemon_stopped",
                         after_json=json.dumps({write_journal.UNSENT: True}),
                         version_before=_row(daemon, 1)["version_after"])
    else:
        late = _stopped_on_the_way(daemon, fake, monkeypatch, 1, 1 if how == "at a trash" else 2)
        assert late[0] == "DELETE"

    answer = daemon.revert(1)

    assert answer["ok"] is True and "warning" not in answer, answer
    assert daemon.read_ok()["markdown"] == before


@OPS
@pytest.mark.parametrize("reverts, asked", [
    (((1, "left"), (1, "lost"), (2, "left")), 1),
    (((1, "left"), (1, "lost"), (2, "left"), (4, "left")), 1),
    (((1, "left"), (1, "lost"), (2, "left"), (4, "done")), 1),
    (((1, "left"), (1, "done"), (3, "done"), (4, "left"), (2, "left")), 4)],
    ids=lambda case: str(case) if isinstance(case, int) else
    ", ".join(f"{ended} of {row}" for row, ended in case))
def test_what_the_reverts_of_an_earlier_call_wrote_since_is_no_edit(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str,
    reverts: tuple[tuple[int, str], ...], asked: int
) -> None:
    """The body stood as the earlier call had left it, a trash after that not carried out or what
    it took put back and taken again, and that call was reverted: the refusal names the way past
    what that wrote."""
    _written(daemon, fake, op)
    stood = {1: "old 0\n\nold 1\n\nold 2\n"}
    for row, ended in reverts:
        stood[len(stood) + 1] = daemon.read_ok()["markdown"]
        if ended == "lost":
            _lost_on_the_way(daemon, fake, monkeypatch, row, "DELETE")
        else:
            _reverted(daemon, fake, monkeypatch, row, ended)

    said = _refused(daemon, fake, asked, "invalid_value")

    assert "has changed" not in said, said  # nobody edited it
    if "by hand" in said or "'before' of write" in said:
        _walk(daemon, fake, said, asked, NEW)
    else:
        _follow(daemon, said, asked)
    assert daemon.read_ok()["markdown"] == stood[asked]


MAY_BE_GONE = "the first of these may be in the trash already"


@OPS
@pytest.mark.parametrize("edit", ["none", "added"])
def test_a_lost_trash_that_lands_as_the_next_revert_is_told_to_wait_is_no_edit(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, edit: str
) -> None:
    """The body is read anew before that request is sent again: what the one before it took is
    the revert's own."""
    before = _written(daemon, fake, op)
    late = _lost_on_the_way(daemon, fake, monkeypatch, 1, "DELETE")

    def lands() -> None:
        fake._route(*late)
        _edit(fake, edit)

    fake.fail(late[1], 429, 1, method="DELETE", code="rate_limited", retry_after="0", then=lands)
    answer = daemon.revert(1)

    if edit == "none":
        assert answer["ok"] is True and answer["left"] == [], answer
        assert daemon.read_ok()["markdown"] == before
        return
    assert answer["code"] == "version_conflict" and MAY_BE_GONE in answer["error"], answer
    assert _row(daemon, answer["write_id"])["state"] == "failed"


NESTED = "".join(f"- new {n}\n    - under {n}\n" for n in range(3))
ITEMS = "".join(f"- new {n}\n" for n in range(3))  # one reads the same with a block put in it


@OPS
@pytest.mark.parametrize("markdown, edit, told", [
    (NEW, "changed", "someone edited"), (NEW, "inside", "someone edited"),
    (ITEMS, "inside", "someone edited"),
    (NESTED, "changed", "someone edited"), (NESTED, "inside", "whether someone edited"),
    (NESTED, "none", "whether someone edited")],
    ids=["its text", "put in it", "put in an item", "its text, with blocks in it",
         "changed in it", "none, with blocks in it"])
def test_an_edit_of_the_block_itself_before_its_lost_trash_lands_is_told(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, markdown: str,
    edit: str, told: str
) -> None:
    """The body without that block reads the same: the edit went to the trash with it. Notion
    does not list the blocks in it there: an edit of those, or that there was none, is not
    known. The revert goes on."""
    before = _written(daemon, fake, op, markdown)
    late = _lost_on_the_way(daemon, fake, monkeypatch, 1, "DELETE")
    gone = late[1].rsplit("/", 1)[1]

    def lands() -> None:
        _edit(fake, edit, fake.block_ids(P1).index(gone))
        fake._route(*late)

    fake.fail(late[1] + "$", 429, 1, method="DELETE", code="rate_limited", retry_after="0",
              then=lands)
    answer = daemon.revert(1)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert answer["warning"].startswith(f"{told} block {gone}"), answer
    assert daemon.read_ok()["markdown"] == before


@OPS
def test_a_block_moved_away_as_the_next_revert_is_told_to_wait_is_not_taken_for_trashed(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The body reads as it does with that block in the trash."""
    _written(daemon, fake, op)
    late = _lost_on_the_way(daemon, fake, monkeypatch, 1, "DELETE")
    gone = late[1].rsplit("/", 1)[1]
    others = [b for b in fake.block_ids(P1) if b != gone]
    fake.fail(late[1], 429, 1, method="DELETE", code="rate_limited", retry_after="0",
              then=lambda: _moved(fake, gone, ANOTHER_PAGE, trashed=False))

    answer = daemon.revert(1)

    assert answer["code"] == "version_conflict" and gone in answer["error"], answer
    assert "went to the trash" not in answer["error"], answer
    assert fake.block_ids(P1) == others and gone not in fake._trashed_blocks


@OPS
@pytest.mark.parametrize("edit", ["changed", "added", "inside"])
def test_an_edit_made_once_the_answer_to_a_trash_was_lost_is_refused_with_nothing_sent(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, edit: str
) -> None:
    _written(daemon, fake, op)
    late = _lost_on_the_way(daemon, fake, monkeypatch, 1, "DELETE")
    _edit(fake, edit, fake.block_ids(P1).index(late[1].rsplit("/", 1)[1]))
    stood, sent = fake.block_ids(P1), len(daemon.sent())

    answer = daemon.revert(1)

    assert answer["code"] == "version_conflict" and MAY_BE_GONE in answer["error"], answer
    assert fake.block_ids(P1) == stood and len(daemon.sent()) == sent


@OPS
def test_a_trash_sent_as_the_daemon_broke_may_be_done_by_the_next_refusal(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    _written(daemon, fake, op)
    _reverted(daemon, fake, monkeypatch, 1, "left")
    with monkeypatch.context() as broken:
        real, sent = daemon.client.delete_block, list[str]()

        def breaks(block_id: str) -> Any:
            sent.append(block_id)
            real(block_id)
            if len(sent) == 2:
                raise ZeroDivisionError

        broken.setattr(daemon.client, "delete_block", breaks)
        broke = daemon.revert(1)
    assert write_journal.broke_once_sent(_row(daemon, broke["write_id"])), broke
    left = json.loads(_row(daemon, broke["write_id"])["after_json"])["left"]
    assert left[0] not in fake.block_ids(P1)

    answer = daemon.revert(1)

    assert answer["ok"] is False and left[0] in answer["error"], answer
    assert MAY_BE_GONE in answer["error"], answer


def _stops(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, row: int, how: str,
           method: str) -> None:
    """`revert` of `row`, whose first request, a `method`, is on its way yet: its daemon stopped
    then, or its answer lost."""
    late = _stopped_on_the_way(daemon, fake, monkeypatch, row, 1) if how == "stopped" \
        else _lost_on_the_way(daemon, fake, monkeypatch, row, method)
    assert late[0] == method


@pytest.mark.parametrize("what", ["text", "trash"])
def test_a_revert_after_two_stopped_says_whether_the_text_of_the_first_may_land(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """The second did all there was to do, and its row does not say what: the body tells."""
    before, row = _written(daemon, fake, "append_body"), 1
    if what == "text":
        before = daemon.read_ok()["markdown"]
        row = _reverted(daemon, fake, monkeypatch, 1, "done")
    late = _stopped_on_the_way(daemon, fake, monkeypatch, row, 1)
    assert late[0] == ("PATCH" if what == "text" else "DELETE")
    _reverted(daemon, fake, monkeypatch, row, "stopped at its end")

    answer = daemon.revert(row)

    assert answer["ok"] is True and daemon.read_ok()["markdown"] == before, answer
    if what == "trash":
        assert "warning" not in answer, answer
        return
    assert f"write {row + 1}" in answer["warning"] and TWICE in answer["warning"], answer
    fake._route(*late)
    assert daemon.read_ok()["markdown"].count("new 0") == 2


def test_reverts_of_an_update_block_that_were_stopped_are_not_said_to_have_sent_blocks(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Their rows read as those of reverts that wrote a body: a text longer than the one found."""
    blocks = [block("paragraph", "a long text"), block("paragraph", "another")]
    _put(fake, P1, blocks)
    done = daemon.call(op="update_block", profile="wide", page_id=P1, block_id=blocks[0]["id"],
                       markdown="x", expected_body_version=daemon.read_ok()["body_version"])
    assert done["ok"] is True, done
    for _ in range(2):
        late = _stopped_on_the_way(daemon, fake, monkeypatch, 1, 1)
        assert late[0] == "PATCH"
    answer = daemon.revert(1)
    assert answer["ok"] is True and "warning" not in answer, answer

    assert daemon.revert(1)["error"].endswith(
        f"already reverted by write {answer['write_id']}; revert that one to do it again")


@OPS
def test_a_block_trashed_on_the_page_it_was_moved_to_is_told(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The lost trash of it found it there: someone moved it as the next revert waited."""
    before = _written(daemon, fake, op)
    late = _lost_on_the_way(daemon, fake, monkeypatch, 1, "DELETE")
    gone = late[1].rsplit("/", 1)[1]

    def lands() -> None:
        _moved(fake, gone, ANOTHER_PAGE, trashed=False)
        fake._route(*late)

    fake.fail(late[1], 429, 1, method="DELETE", code="rate_limited", retry_after="0", then=lands)
    answer = daemon.revert(1)

    assert fake._trashed_from[gone] == ANOTHER_PAGE
    assert answer["ok"] is True and answer["left"] == [], answer
    assert answer["warning"].startswith(f"someone moved block {gone} to another place"), answer
    assert daemon.read_ok()["markdown"] == before


@OPS
def test_a_refusal_after_a_revert_stopped_part_way_says_the_first_block_left_may_be_gone(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The daemon stopped with its second trash on the way, which lands after that refusal."""
    _written(daemon, fake, op)
    wrote = fake.block_ids(P1)[3 if op == "append_body" else 0:]
    # The revert of the replace writes the body before first.
    late = _stopped_on_the_way(daemon, fake, monkeypatch, 1, 2 if op == "append_body" else 3)
    left = [b for b in fake.block_ids(P1) if b in wrote]
    assert late[:2] == ("DELETE", f"/v1/blocks/{left[0]}") and left == wrote[1:], late

    answer = daemon.revert(1)

    assert answer["code"] == "invalid_value" and ", ".join(left) in answer["error"], answer
    assert MAY_BE_GONE in answer["error"], answer
    fake._route(*late)
    assert left[0] in fake._trashed_blocks


@pytest.mark.parametrize("how", ["lost", "stopped"])
def test_no_block_is_said_to_be_in_the_trash_where_it_was_text_that_was_on_its_way(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    _written(daemon, fake, "replace_body")
    _stops(daemon, fake, monkeypatch, 1, how, "PATCH")
    by = _reverted(daemon, fake, monkeypatch, 1, "left")
    left = json.loads(_row(daemon, by)["after_json"])["left"]
    assert left and left[0] not in fake.deletes()
    _edit(fake, "added")

    answer = daemon.revert(1)

    assert answer["code"] == "version_conflict" and left[0] in answer["error"], answer
    assert MAY_BE_GONE not in answer["error"], answer


@pytest.mark.parametrize("how", ["lost", "stopped"])
@pytest.mark.parametrize("edit", ["none", "added"])
def test_the_trash_of_an_old_block_sent_before_any_text_is_told_for_what_it_was(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, edit: str, how: str
) -> None:
    """A replace lost the answer to its last trash; its revert sends that first, and only then
    writes: neither a block of the replace nor text was on its way."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    was, last = daemon.read_ok(), fake.block_ids(P1)[-1]
    fake.fail(f"^/v1/blocks/{last}$", 502, 2, method="DELETE")
    lost = daemon.call(op="replace_body", page_id=P1, profile="editor", markdown=NEW,
                       expected_body_version=was["body_version"])
    assert lost["code"] == "outcome_unknown" and last in fake.block_ids(P1), lost
    _stops(daemon, fake, monkeypatch, 1, how, "DELETE")
    _reverted(daemon, fake, monkeypatch, 1, "left")
    _edit(fake, edit)

    answer = daemon.revert(1)

    if edit == "none":
        assert answer["ok"] is True and "warning" not in answer, answer
        assert daemon.read_ok()["markdown"] == was["markdown"]
        return
    assert answer["code"] == "version_conflict" and "not yet trashed" in answer["error"], answer
    assert MAY_BE_GONE not in answer["error"], answer


@OPS
@pytest.mark.parametrize("edit", ["trashed", "an equal one in its place"])
def test_an_edit_met_at_the_trash_after_the_lost_one_is_told_of_that(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, edit: str
) -> None:
    """The lost trash was sent again and answered: the first of the blocks named is another, and
    it is not taken for gone by that one, though the body reads as with the one before it gone."""
    _written(daemon, fake, op, "same\n\n" * 4)
    late = _lost_on_the_way(daemon, fake, monkeypatch, 1, "DELETE")
    gone = late[1].rsplit("/", 1)[1]
    after = fake.block_ids(P1)[fake.block_ids(P1).index(gone) + 1]

    def edited() -> None:
        at = fake.block_ids(P1).index(after)
        fake._trash_block(after)
        if edit != "trashed":
            fake._children[P1].insert(at, block("paragraph", "same"))

    fake.fail(f"/blocks/{after}$", 429, 1, method="DELETE", code="rate_limited", retry_after="0",
              then=edited)
    answer = daemon.revert(1)

    assert gone in fake._trashed_blocks
    assert answer["code"] == "partial_write", answer
    assert f"block {after} is no longer in the body" in answer["error"], answer
    assert MAY_BE_GONE not in answer["error"], answer


def test_a_dry_run_says_what_its_revert_will_of_text_that_may_land_twice(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It writes none itself: it says what is to be there twice once the revert is made."""
    _written(daemon, fake, "replace_body")
    _lost_on_the_way(daemon, fake, monkeypatch, 1)
    _reverted(daemon, fake, monkeypatch, 1, "left")

    dry = daemon.revert(1, dry_run=True)

    assert dry["ok"] is True and TWICE in dry["warning"], dry
    assert daemon.revert(1)["warning"] == dry["warning"]


@OPS
def test_a_block_someone_trashed_as_a_revert_waits_is_an_edit_where_no_trash_was_lost(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    _written(daemon, fake, op)
    by = _reverted(daemon, fake, monkeypatch, 1, "left")
    first = json.loads(_row(daemon, by)["after_json"])["left"][0]
    fake.fail(f"/blocks/{first}$", 429, 1, method="DELETE", code="rate_limited", retry_after="0",
              then=lambda: fake._trash_block(first))

    answer = daemon.revert(1)

    assert answer["code"] == "version_conflict" and first in answer["error"], answer
    assert MAY_BE_GONE not in answer["error"], answer


@OPS
def test_an_equal_block_in_the_place_of_the_next_is_told_with_the_first_that_may_be_gone(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The body reads as the revert before left it, its trash of the first not carried out."""
    _written(daemon, fake, op)
    late = _lost_on_the_way(daemon, fake, monkeypatch, 1, "DELETE")
    at = fake.block_ids(P1).index(late[1].rsplit("/", 1)[1]) + 1
    second = fake.block_ids(P1)[at]
    fake._trash_block(second)
    fake._children[P1].insert(at, block("paragraph", "new 1"))

    answer = daemon.revert(1)

    assert answer["code"] == "version_conflict", answer
    assert f"block {second} is no longer in the body" in answer["error"], answer
    assert MAY_BE_GONE in answer["error"], answer


@OPS
def test_a_lost_trash_sent_again_and_answered_is_not_told_of_the_next_block(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The row of the revert that lost it says that it may land yet, of a block gone since."""
    _written(daemon, fake, op)
    _lost_on_the_way(daemon, fake, monkeypatch, 1, "DELETE")
    by = _reverted(daemon, fake, monkeypatch, 1, "left")
    left = json.loads(_row(daemon, by)["after_json"])["left"]
    _edit(fake, "added")

    answer = daemon.revert(1)

    assert answer["code"] == "version_conflict" and left[0] in answer["error"], answer
    assert MAY_BE_GONE not in answer["error"], answer
