"""The revert of a `replace_body` in two phases (the body before written at the
end, then the blocks before it to the trash), broken off: Notion refuses a
request, an answer is lost, the daemon stops. A revert of the same write again
goes on wherever the row of the one broken off tells what it left and at which
version; where it does not, it is refused with the way by hand, and nothing is
sent. Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import (
    _append,
    refused_past_a_stopped_revert,
    reverted_past_a_stopped_revert,
    someone_adds_a_paragraph,
    stopped_revert,
)
from test_body import block
from test_delete_blocks import _delete
from test_read_body import _put
from test_revert_replace_in_parts import _edited, _replaced
from test_revert_replace_in_place import (
    _moved_away,
    _replace,
    _row,
    _stopped_before_the_trash,
    _to_the_end,
)
from test_revert_taken_up import LANDS, _stopped_at, _unknown
from test_write_place_repeat import _going_on, _wait_out

from trove.sync.body_trashed import as_read
from trove.sync.write_journal import LANDED_THEN_FAILED, STOPPED
from trove.version import canonical_json

APPENDS = f"^/v1/blocks/{P1}/children$"


def _after(daemon: Daemon, write_id: int) -> dict:
    return json.loads(_row(daemon, write_id)["after_json"])


def _by_hand(answer: dict, write_id: int, by: int) -> None:
    """The refusal that leaves the body before write `write_id` to the caller,
    revert `by` of it not telling what it left."""
    assert answer["code"] == "invalid_value", answer
    assert f"by write {by}" in answer["error"], answer
    assert f"'before' of write {write_id}" in answer["error"], answer
    assert "append_body" in answer["error"] and "delete_blocks" in answer["error"], answer


# -- broken off while the body before is written ---------------------------------------


def test_a_revert_refused_at_its_second_append_is_gone_on_with_by_the_body_before_anew(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The body before goes in two appends and Notion refuses the second: the
    blocks of the first stand at the end, and the row says at which version. A
    revert again writes the body before whole after them and trashes all that
    stood before it, they among it."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(102)])
    before = daemon.read_ok()["markdown"]
    done = _replace(daemon, "new\n")
    assert done["ok"] is True, done
    fake.fail(APPENDS, 400, 1, method="PATCH", after=1)
    stopped = daemon.revert(done["write_id"])
    assert stopped["code"] == "partial_write", stopped
    with_a_part = fake.block_ids(P1)
    assert len(with_a_part) == 101
    row = _row(daemon, stopped["write_id"])
    assert row["version_after"] == daemon.read_ok()["body_version"]
    assert json.loads(row["after_json"])["copied"] is False
    trashed = len(fake.deletes())

    answers = _to_the_end(daemon, done["write_id"])

    assert answers[0]["written"] == 102, answers[0]
    assert fake.deletes()[trashed:] == with_a_part
    assert daemon.read_ok()["markdown"] == before
    assert len(fake.block_ids(P1)) == 102  # none of the body before stands twice
    assert _row(daemon, done["write_id"])["reverted_by"] == answers[-1]["write_id"]


def test_an_append_of_the_body_before_whose_lost_answer_did_not_land_is_sent_anew(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, before, _after_it = _replaced(daemon, fake, old=3, new=2)
    version = daemon.read_ok()["body_version"]
    fake.fail(APPENDS, 502, 1, method="PATCH")
    lost = daemon.revert(write_id)
    assert lost["code"] == "outcome_unknown", lost
    row = _row(daemon, lost["write_id"])
    assert (row["state"], row["version_after"]) == ("unknown", version), row

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and (answer["written"], answer["left"]) == (3, []), answer
    assert daemon.read_ok()["markdown"] == before


def test_an_append_of_the_body_before_that_landed_with_its_answer_lost_is_left_to_the_caller(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The body read after is not the one the revert knows it left: its version
    is not known, and no revert goes on from a body it cannot tell."""
    write_id, _before, _after_it = _replaced(daemon, fake, old=3, new=2)
    new = fake.block_ids(P1)
    fake.fail(APPENDS, 502, 1, method="PATCH", applied=True)
    lost = daemon.revert(write_id)
    assert lost["code"] == "outcome_unknown", lost
    row = _row(daemon, lost["write_id"])
    assert (row["state"], row["version_after"]) == ("unknown", "unknown"), row
    assert len(fake.block_ids(P1)) == 5
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    _by_hand(answer, write_id, lost["write_id"])
    assert daemon.sent(writes_only=False, prefix="/v1/blocks/") == []
    assert daemon.sent() == []
    assert fake.block_ids(P1)[:2] == new  # the blocks of the replace, not trashed


def test_a_revert_stopped_by_an_edit_before_it_wrote_anything_holds_back_no_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Its first append is rate limited and someone edits the body meanwhile:
    nothing of it is sent again. It moved nothing: the edit undone, a revert
    again starts from the replace, not from that row."""
    write_id, before, _after_it = _replaced(daemon, fake, old=3, new=2)
    new = fake.block_ids(P1)
    as_it_was = dict(fake._children[P1][1]["paragraph"])
    _wait_out(fake, "PATCH", lambda: _edited(fake, new[1]))
    changed = daemon.revert(write_id)
    assert changed["code"] == "version_conflict", changed
    row = _row(daemon, changed["write_id"])
    assert (row["state"], row["version_after"]) == ("failed", "unknown"), row
    assert json.loads(row["after_json"]) == {
        "written": 0, "of": 3, "copied": False, "trashed": 0, "of_old": 2}
    fake._children[P1][1]["paragraph"] = as_it_was

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and (answer["written"], answer["left"]) == (3, []), answer
    assert daemon.read_ok()["markdown"] == before


def test_a_revert_whose_daemon_broke_once_a_request_was_sent_is_not_passed_over(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Its row counts no block written, but a request of it was sent before the
    daemon broke, and the row says so: it may have moved the body."""
    write_id, _before, _after_it = _replaced(daemon, fake, old=3, new=2)
    fake.fail(APPENDS, 400, 1, method="PATCH")
    refused = daemon.revert(write_id)
    assert refused["code"] == "notion_error", refused
    with daemon.conn:  # the row as a daemon that broke at that request leaves it
        daemon.conn.execute(
            "UPDATE writes SET reason = ?, version_after = NULL WHERE id = ?",
            (f"{LANDED_THEN_FAILED}: KeyboardInterrupt", refused["write_id"]))
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    _by_hand(answer, write_id, refused["write_id"])
    assert daemon.sent(writes_only=False, prefix="/v1/blocks/") == []
    assert daemon.sent() == []


# -- an answer lost, a request held back, among the trashes ----------------------------


@LANDS
def test_a_trash_of_the_revert_whose_answer_was_lost_is_gone_on_from(
    daemon: Daemon, fake: FakeNotion, landed: bool
) -> None:
    write_id, before, _after_it = _replaced(daemon, fake, old=3, new=3)
    new = fake.block_ids(P1)
    _stopped_at(daemon, fake, "DELETE", new[1], landed)
    row = _unknown(daemon, daemon.revert(write_id))
    kept = json.loads(row["after_json"])
    assert (kept["copied"], kept["left"], len(kept["versions"])) == (True, new[1:], 2), kept
    _going_on(daemon, fake)
    assert (new[1] in fake.block_ids(P1)) is not landed
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert (answer["written"], answer["trashed"]) == (0, 1 if landed else 2), answer
    assert "PATCH" not in {method for method, _path in daemon.sent(writes_only=False)}
    assert daemon.read_ok()["markdown"] == before
    assert _row(daemon, write_id)["reverted_by"] == answer["write_id"]


def test_a_block_edited_while_its_trash_waits_out_a_rate_limit_is_not_trashed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, _before, _after_it = _replaced(daemon, fake, old=3, new=3)
    new = fake.block_ids(P1)
    fake.fail(f"^/v1/blocks/{new[1]}$", 429, 1, method="DELETE", code="rate_limited",
              retry_after="30", then=lambda: _edited(fake, new[1]))

    answer = daemon.revert(write_id)

    assert answer["code"] == "partial_write", answer
    assert f"block {new[1]} has changed since the body was read" in answer["error"], answer
    assert fake.deletes()[-2:] == new[:2]  # the second sent once, and not again
    assert fake.block_ids(P1)[:2] == new[1:]
    assert daemon.read_ok()["markdown"].startswith("edited\n\nnew 2\n\nold 0\n")
    assert _after(daemon, answer["write_id"])["left"] == new[1:]


# -- the daemon stopped ----------------------------------------------------------------


def _written_back(daemon: Daemon, fake: FakeNotion,
                  monkeypatch: pytest.MonkeyPatch) -> tuple[int, int, list[str], str]:
    """A replace and a revert of it that wrote the body before back and trashed
    none: the ids of the two writes, the blocks left to trash, the markdown before
    the replace."""
    from test_append_body import priced

    write_id, before, _after_it = _replaced(daemon, fake, old=2, new=3)
    new = fake.block_ids(P1)
    # The read (2), the page once more, an append, the read after (2): no trash.
    priced(monkeypatch, 6)
    first = daemon.revert(write_id)
    assert first["ok"] is True and first["left"] == new, first
    priced(monkeypatch, 100)
    return write_id, first["write_id"], new, before


def _left_open(daemon: Daemon, write_id: int, how: str, *, journaled: bool = True) -> dict:
    """The row of a write as a process killed in the middle of it leaves it
    (`pending`), or as the next daemon closes it at its start (`closed`);
    `journaled`: with what it kept before its first trash, how the last of the blocks it
    left was read among it, for it was to trash them all; else killed before that. What it kept
    but for that, which the row does not keep once closed, in the row given back."""
    state, reason = ("pending", None) if how == "pending" else ("unknown", STOPPED)
    row = _row(daemon, write_id)
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET state = ?, reason = ?, finished_at = NULL WHERE id = ?",
            (state, reason, write_id))
        if not journaled:
            daemon.conn.execute(
                "UPDATE writes SET after_json = NULL, version_after = NULL WHERE id = ?",
                (write_id,))
            return _row(daemon, write_id)
        kept = json.loads(row["after_json"])
        daemon.conn.execute(
            "UPDATE writes SET after_json = ? WHERE id = ?",
            (canonical_json({**kept, "as_read": as_read(
                daemon.client.get_block(kept["left"][-1]))}), write_id))
    return {**_row(daemon, write_id), "after_json": row["after_json"]}


HOW = pytest.mark.parametrize("how", ["pending", "closed"])


def _stopped_among_its_trashes(answer: dict, by: int) -> None:
    """The refusal of a revert again after revert `by`, stopped once it had the
    body before written back: it says where that one stopped, and not that a body
    could not be read."""
    assert answer["code"] == "invalid_value", answer
    assert f"by write {by}, which was stopped before or while it sent" in answer["error"], answer
    assert "could not be read" not in answer["error"], answer


@HOW
def test_a_revert_stopped_between_the_body_before_and_its_first_trash_is_gone_on_with(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    write_id, stopped, new, before = _written_back(daemon, fake, monkeypatch)
    kept = _left_open(daemon, stopped, how)
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert (answer["written"], answer["trashed"]) == (0, 3), answer
    assert "PATCH" not in {method for method, _path in daemon.sent(writes_only=False)}
    assert fake.deletes()[-3:] == new
    assert daemon.read_ok()["markdown"] == before
    row = _row(daemon, stopped)
    # Its own: the body before stands written, and these were still to trash.
    assert (row["after_json"], row["version_after"]) == (
        kept["after_json"], kept["version_after"]), row
    assert row["state"] == "failed" and row["finished_at"] is not None, row
    assert row["reason"] == STOPPED, row


@HOW
def test_a_revert_stopped_after_its_first_trash_is_refused_with_the_blocks_it_left(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    write_id, stopped, new, before = _written_back(daemon, fake, monkeypatch)
    kept = _left_open(daemon, stopped, how)
    fake._trash_block(new[0])  # the one trash that landed before the daemon stopped

    # Refused now, the body read to see what the stop left: only the blocks still
    # in it are named. And after, with no body read: all it had left. Of either the
    # first may be gone: its trash may have been on its way. The row does not say how
    # the one that is gone was read.
    for named in (new[1:], new):
        daemon.mark = len(fake.requests)
        answer = daemon.revert(write_id)

        _stopped_among_its_trashes(answer, stopped)
        assert (f"of the replace's blocks not yet trashed: {', '.join(named)}; "
                f"whether someone edited block {new[0]}, or a block in it") in answer["error"], \
            answer
        assert "may be in the trash already" in answer["error"], answer
        assert {method for method, _path in daemon.sent(writes_only=False)} <= {"GET"}
        row = _row(daemon, stopped)
        assert (row["state"], row["version_after"]) == ("unknown", "unknown"), row
        after = json.loads(row["after_json"])
        assert after.pop("as_read")["id"] == new[0]
        assert after == json.loads(kept["after_json"])
    assert fake.block_ids(P1)[:2] == new[1:]
    # The way the first refusal names leads to the body before.
    trashed = _delete(daemon, new[1:])
    assert trashed["ok"] is True, trashed
    assert daemon.read_ok()["markdown"] == before


@HOW
def test_the_trash_of_a_revert_stopped_with_the_body_before_back_may_land_after_the_next(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The next one found each of the blocks, and its own trash was refused: the first of them is
    said to be gone maybe, once someone edited the body."""
    write_id, stopped, new, _before = _written_back(daemon, fake, monkeypatch)
    _left_open(daemon, stopped, how)
    fake.fail("^/v1/blocks/[^/]+$", 400, 1, method="DELETE", code="validation_error")
    assert daemon.revert(write_id)["code"] == "notion_error"
    fake.clear_failures()
    someone_adds_a_paragraph(fake)

    answer = daemon.revert(write_id)

    assert answer["code"] == "version_conflict", answer
    assert "the first of these may be in the trash already" in answer["error"], answer
    assert answer["error"].endswith(f"not yet trashed: {', '.join(new)}"), answer


def _stopped_after_its_last_trash(daemon: Daemon, fake: FakeNotion,
                                  monkeypatch: pytest.MonkeyPatch, how: str,
                                  ) -> tuple[int, int, dict, str, str]:
    """A replace and a revert of it stopped once it had the body before written
    back and the last of the blocks before it trashed: the ids of the two writes,
    what the row of the revert kept, the markdown before the replace and after."""
    after = "".join(f"new {n}\n\n" for n in range(3)).rstrip("\n") + "\n"
    write_id, stopped, new, before = _written_back(daemon, fake, monkeypatch)
    kept = json.loads(_left_open(daemon, stopped, how)["after_json"])
    for block_id in new:
        fake._trash_block(block_id)
    return write_id, stopped, kept, before, after


@HOW
def test_a_revert_stopped_after_its_last_trash_is_closed_and_the_replace_reverted(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The daemon stopped once the revert had trashed all it had to: the body
    tells so, none of those blocks being in it. The revert after it closes that
    row and is done itself, with nothing to trash; reverted, it brings back the
    body the replace left."""
    write_id, stopped, kept, before, after = _stopped_after_its_last_trash(
        daemon, fake, monkeypatch, how)
    sent = fake.deletes()
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    reverted_past_a_stopped_revert(daemon, write_id, stopped, kept, answer)
    assert kept["copied"] is True and kept["left"], kept
    assert {method for method, _path in daemon.sent(writes_only=False)} == {"GET"}
    assert fake.deletes() == sent
    assert daemon.read_ok()["markdown"] == before
    stood = fake.block_ids(P1)
    back = daemon.revert(answer["write_id"])
    assert back["ok"] is True, back
    gone = back["trashed"]
    while back["left"]:
        back = daemon.revert(answer["write_id"])
        assert back["ok"] is True, back
        gone += back["trashed"]
    assert daemon.read_ok()["markdown"] == after
    # Only the blocks of the body before the replace, read then, go to the trash.
    assert gone == len(stood) == 2, (gone, stood)
    assert fake.deletes() == [*sent, *stood]


@HOW
def test_a_revert_stopped_after_its_last_trash_is_refused_once_the_body_was_edited(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """None of the blocks it had to trash is in the body, and a paragraph of
    someone else is: the body is not the one before the replace. The revert
    after is refused, and the row of the one stopped keeps what was its own."""
    write_id, stopped, kept, before, _after_it = _stopped_after_its_last_trash(
        daemon, fake, monkeypatch, how)
    theirs = someone_adds_a_paragraph(fake)
    sent = fake.deletes()

    answer = daemon.revert(write_id)

    refused_past_a_stopped_revert(daemon, fake, write_id, stopped, answer, sent)
    assert json.loads(_row(daemon, stopped)["after_json"]) == kept
    assert theirs in fake.block_ids(P1)
    assert daemon.read_ok()["markdown"] == before + "\ntheirs\n"


def test_a_revert_stopped_after_its_last_trash_whose_row_keeps_no_body_before_is_refused(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, stopped, _kept, before, _after_it = _stopped_after_its_last_trash(
        daemon, fake, monkeypatch, "pending")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET before_json = NULL WHERE id = ?", (stopped,))
    sent = fake.deletes()

    answer = daemon.revert(write_id)

    refused_past_a_stopped_revert(daemon, fake, write_id, stopped, answer, sent)
    assert daemon.read_ok()["markdown"] == before


@HOW
def test_a_dry_run_past_a_revert_stopped_after_its_last_trash_reverts_nothing(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    write_id, stopped, kept, before, _after_it = _stopped_after_its_last_trash(
        daemon, fake, monkeypatch, how)

    dry = daemon.call(op="revert", profile="editor", write_id=write_id, dry_run=True)

    assert dry["ok"] is True and dry["dry_run"] is True, dry
    assert (dry["blocks"], dry["trash"], dry["left"]) == (0, 0, 0), dry
    assert _row(daemon, write_id)["reverted_by"] is None
    answer = daemon.revert(write_id)
    reverted_past_a_stopped_revert(daemon, write_id, stopped, kept, answer)
    assert daemon.read_ok()["markdown"] == before


@HOW
def test_a_revert_that_fails_once_it_closed_the_one_stopped_is_done_by_the_call_after(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The row of the revert stopped is closed by the first read of the body, and
    the call fails at its own read: the call after finds the row closed, reads
    nothing for it, and comes to the same."""
    write_id, stopped, kept, before, _after_it = _stopped_after_its_last_trash(
        daemon, fake, monkeypatch, how)
    fake.fail(rf"^/v1/blocks/{P1}/children", 404, 2, method="GET", after=1)

    failed = daemon.revert(write_id)

    assert failed["code"] == "notion_error", failed
    closed = _row(daemon, stopped)
    assert (closed["state"], closed["reason"]) == ("failed", STOPPED), closed
    assert _row(daemon, write_id)["reverted_by"] is None
    answer = daemon.revert(write_id)
    reverted_past_a_stopped_revert(daemon, write_id, stopped, kept, answer)
    assert _row(daemon, stopped)["version_after"] == closed["version_after"]
    assert daemon.read_ok()["markdown"] == before


def test_an_edit_after_a_revert_stopped_after_its_last_trash_was_closed_names_no_block(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The body changed between the call that closed the row and the one after:
    a version_conflict as any, which says that nothing is left to trash, and not
    a list of no blocks."""
    write_id, stopped, _kept, _before, _after_it = _stopped_after_its_last_trash(
        daemon, fake, monkeypatch, "closed")
    fake.fail(rf"^/v1/blocks/{P1}/children", 404, 2, method="GET", after=1)
    assert daemon.revert(write_id)["code"] == "notion_error"
    assert _row(daemon, stopped)["state"] == "failed"
    _edited(fake, fake.block_ids(P1)[0])
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    assert answer["code"] == "version_conflict", answer
    assert answer["error"].endswith("the revert left none of the replace's blocks to trash: "
                                    "nothing is to trash by hand"), answer
    assert "not yet trashed" not in answer["error"], answer
    assert {method for method, _path in daemon.sent(writes_only=False)} == {"GET"}
    assert _row(daemon, write_id)["reverted_by"] is None


def test_a_revert_that_ended_by_itself_with_the_body_it_left_not_known_is_not_said_stopped(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It wrote the body before back, trashed a block and ended: its row says
    what it left to trash. Only the body it left is not known: no daemon stopped
    it, and none of the blocks it left is in the trash."""
    from test_append_body import priced

    write_id, before, _after_it = _replaced(daemon, fake, old=2, new=3)
    new = fake.block_ids(P1)
    # The read (2), the page once more, an append, the read after (2), one trash.
    priced(monkeypatch, 7)
    first = daemon.revert(write_id)
    assert first["ok"] is True and first["left"] == new[1:], first
    priced(monkeypatch, 100)
    with daemon.conn:  # the body after could not be read
        daemon.conn.execute("UPDATE writes SET version_after = 'unknown' WHERE id = ?",
                            (first["write_id"],))
    sent = fake.deletes()

    answer = daemon.revert(write_id)

    assert answer["code"] == "invalid_value", answer
    assert (f"by write {first['write_id']}, and the body it left is not known: "
            ) in answer["error"], answer
    assert "stopped" not in answer["error"], answer
    assert "may be in the trash already" not in answer["error"], answer
    assert answer["error"].endswith(
        f"of the replace's blocks not yet trashed: {', '.join(new[1:])}"), answer
    assert fake.deletes() == sent
    trashed = _delete(daemon, new[1:])
    assert trashed["ok"] is True, trashed
    assert daemon.read_ok()["markdown"] == before


@HOW
def test_a_block_left_by_a_revert_stopped_moved_away_with_one_like_it_in_its_place(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The body reads as the revert stopped left it, at the version its row
    keeps, but a block it had to trash is another's now: the revert is not gone
    on with from a body its blocks are not all in, and nothing is trashed."""
    write_id, stopped, new, _before = _written_back(daemon, fake, monkeypatch)
    kept = _left_open(daemon, stopped, how)
    copy = _moved_away(fake, new[1])
    assert daemon.read_ok()["body_version"] == kept["version_after"]  # it reads the same
    sent = fake.deletes()

    answer = daemon.revert(write_id)

    _stopped_among_its_trashes(answer, stopped)
    assert answer["error"].endswith(
        f"of the replace's blocks not yet trashed: {new[0]}, {new[2]}"), answer
    assert fake.deletes() == sent
    assert fake.block_ids(P1)[:3] == [new[0], copy, new[2]]
    row = _row(daemon, stopped)
    assert (row["state"], row["version_after"]) == ("unknown", "unknown"), row


@HOW
def test_a_revert_that_only_trashed_stopped_after_a_trash_is_not_said_to_have_written(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The old blocks all stood, and the revert had only the new ones to trash:
    killed after some of them, its row keeps nothing, and the refusal of the next
    does not say that it was writing the body before back."""
    from test_append_body import priced

    write_id, stood, new, _before = _stopped_before_the_trash(daemon, fake, old=2, new=5)
    priced(monkeypatch, 6)
    first = daemon.revert(write_id)
    assert first["ok"] is True and first["left"] == new[3:], first
    priced(monkeypatch, 100)
    _left_open(daemon, first["write_id"], how, journaled=False)

    for _ in range(2):
        daemon.mark = len(fake.requests)
        answer = daemon.revert(write_id)

        _by_hand(answer, write_id, first["write_id"])
        assert "stopped under way" in answer["error"], answer
        assert "its row keeps nothing of what it did" in answer["error"], answer
        assert "stopped before it had the body before written back" not in answer["error"]
        assert {method for method, _path in daemon.sent(writes_only=False)} <= {"GET"}
    assert fake.block_ids(P1) == [*stood, *new[3:]]


@HOW
def test_a_revert_stopped_while_it_wrote_the_body_before_is_left_to_the_caller(
    daemon: Daemon, fake: FakeNotion, how: str
) -> None:
    """Killed among the appends of the body before, its row keeps nothing: a part
    of that body stands at the end, and no version of it is known."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(102)])
    done = _replace(daemon, "new\n")
    assert done["ok"] is True, done
    fake.fail(APPENDS, 400, 1, method="PATCH", after=1)
    stopped = daemon.revert(done["write_id"])["write_id"]
    assert len(fake.block_ids(P1)) == 101
    _left_open(daemon, stopped, how, journaled=False)

    for _ in range(2):
        daemon.mark = len(fake.requests)
        answer = daemon.revert(done["write_id"])

        _by_hand(answer, done["write_id"], stopped)
        assert {method for method, _path in daemon.sent(writes_only=False)} <= {"GET"}
        row = _row(daemon, stopped)
        assert (row["state"], row["version_after"]) == ("unknown", "unknown"), row
    assert len(fake.block_ids(P1)) == 101


def test_a_revert_of_a_replace_stopped_before_its_first_request_holds_back_no_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, before, _after_it = _replaced(daemon, fake, old=3, new=2)
    stopped = stopped_revert(daemon, write_id)

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert daemon.read_ok()["markdown"] == before
    row = _row(daemon, stopped)
    assert (row["state"], row["reason"], row["version_after"]) == ("failed", "not_landed", None)


def test_a_revert_stopped_before_its_first_request_after_one_broken_off_holds_back_none(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A revert refused at its second append left a part of the body before, at a
    version its row keeps; the next was stopped before it sent anything. The body
    is as the first left it: a revert again goes on from that one."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(102)])
    before = daemon.read_ok()["markdown"]
    done = _replace(daemon, "new\n")
    fake.fail(APPENDS, 400, 1, method="PATCH", after=1)
    assert daemon.revert(done["write_id"])["code"] == "partial_write"
    stopped = stopped_revert(daemon, done["write_id"])

    _to_the_end(daemon, done["write_id"])

    assert daemon.read_ok()["markdown"] == before
    row = _row(daemon, stopped)
    assert (row["state"], row["reason"]) == ("failed", "not_landed"), row


# -- a part of the body before at the end, and someone's edit --------------------------


def test_a_part_of_the_body_before_left_at_the_end_then_an_edit_names_the_part_and_the_way(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A revert refused at its second append left the first hundred blocks of the
    body before at the end, at a version its row keeps; then someone edits the
    body. No revert goes on from it, and the refusal says of the part, and how
    the body before is put back by hand, the part trashed on the way."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(102)])
    before = daemon.read_ok()["markdown"]
    done = _replace(daemon, "new\n")
    assert done["ok"] is True, done
    fake.fail(APPENDS, 400, 1, method="PATCH", after=1)
    stopped = daemon.revert(done["write_id"])
    assert stopped["code"] == "partial_write", stopped
    with_a_part = fake.block_ids(P1)
    assert len(with_a_part) == 101
    _edited(fake, with_a_part[0])

    for _ in range(2):
        daemon.mark = len(fake.requests)
        answer = daemon.revert(done["write_id"])

        assert answer["code"] == "version_conflict", answer
        assert "nothing was written" in answer["error"], answer
        assert (f"write {stopped['write_id']}, a revert of write {done['write_id']} broken "
                "off, left a part of the body before at the end of the page"
                ) in answer["error"], answer
        assert f"'before' of write {done['write_id']} (tool list_writes)" in answer["error"], answer
        assert "append_body it at the end" in answer["error"], answer
        assert "then delete_blocks the blocks that stood before it" in answer["error"], answer
        assert {method for method, _path in daemon.sent(writes_only=False)} <= {"GET"}
    assert fake.block_ids(P1) == with_a_part
    # The way it names leads to the body before, the part gone with the rest.
    appended = daemon.call(op="append_body", profile="editor", page_id=P1, markdown=before,
                           expected_body_version=daemon.read_ok()["body_version"])
    assert appended["ok"] is True, appended
    trashed = _delete(daemon, with_a_part)
    assert trashed["ok"] is True, trashed
    assert daemon.read_ok()["markdown"] == before


def test_the_body_before_written_whole_and_not_read_back_then_an_edit_is_not_called_a_part(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Every append of the body before landed, and the read of it back failed: all
    of that body stands at the end, at a version the row keeps. The refusal after
    an edit says so, not that a part of it does."""
    write_id, _before, _after_it = _replaced(daemon, fake, old=3, new=2)
    fake.fail(APPENDS, 400, 1, method="GET", after=1)  # the read back
    stopped = daemon.revert(write_id)
    assert stopped["code"] == "partial_write", stopped
    row = _row(daemon, stopped["write_id"])
    progress = json.loads(row["after_json"])
    assert (progress["written"], progress["of"], progress["copied"]) == (3, 3, False)
    assert row["version_after"] == daemon.read_ok()["body_version"]
    there = fake.block_ids(P1)
    _edited(fake, there[0])

    answer = daemon.revert(write_id)

    assert answer["code"] == "version_conflict", answer
    assert (f"write {stopped['write_id']}, a revert of write {write_id} broken off, left "
            "all of the body before at the end of the page, to trash with the blocks that "
            "stood before it: ") in answer["error"], answer
    assert "a part of the body before" not in answer["error"], answer
    assert fake.block_ids(P1) == there and len(there) == 5


def test_a_revert_of_an_append_stopped_before_its_first_trash_then_an_edit_is_not_said_to_have_sent(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Its daemon stopped before it sent anything, and someone edited the body;
    its row, journaled before rows said whether a request went, does not say
    so: the body is not as the append left it, so the revert may have moved it. The
    refusal does not say that it was stopped while it sent blocks to the trash:
    before it sent the first, or while."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "a\n\nb\n")
    assert done["ok"] is True, done
    kept, *made = fake.block_ids(P1)
    stopped = stopped_revert(daemon, done["write_id"])
    _edited(fake, kept)

    answer = daemon.revert(done["write_id"])

    assert answer["code"] == "invalid_value", answer
    assert (f"by write {stopped}, which was stopped before or while it sent to the trash "
            "the blocks of the append: ") in answer["error"], answer
    assert answer["error"].endswith(
        f"of the append's blocks not yet trashed: {', '.join(made)}"), answer
    assert fake.deletes() == [] and fake.block_ids(P1) == [kept, *made]


def test_an_edit_after_a_revert_broken_off_that_wrote_nothing_names_no_part(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, _before, _after_it = _replaced(daemon, fake, old=3, new=2)
    fake.fail(APPENDS, 502, 1, method="PATCH")  # lost, and it did not land
    assert daemon.revert(write_id)["code"] == "outcome_unknown"
    _edited(fake, fake.block_ids(P1)[0])

    answer = daemon.revert(write_id)

    assert answer["code"] == "version_conflict", answer
    assert "a part of the body before" not in answer["error"], answer


# -- stopped once it had only trashed, the blocks before the replace all standing ------


def _only_trashed_them_all(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
                           how: str) -> tuple[int, int, list[str], str, str]:
    """A replace whose old blocks all stand and a revert of it, which had only
    the new ones to trash, stopped after the last of them, its row keeping
    nothing of what it did: the ids of the two writes, those of the old blocks,
    the markdown before the replace and the one it left."""
    from test_append_body import priced

    write_id, stood, new, before = _stopped_before_the_trash(daemon, fake, old=2, new=5)
    after = daemon.read_ok()["markdown"]
    priced(monkeypatch, 6)  # the read before (2), the page once more and three DELETEs
    first = daemon.revert(write_id)
    assert first["ok"] is True and first["left"] == new[3:], first
    priced(monkeypatch, 100)
    _left_open(daemon, first["write_id"], how, journaled=False)
    for block_id in new[3:]:  # the trashes that landed before the daemon stopped
        fake._trash_block(block_id)
    assert fake.block_ids(P1) == stood
    return write_id, first["write_id"], stood, before, after


def _left_to_the_caller(daemon: Daemon, write_id: int, stopped: int, answer: dict) -> None:
    """Revert `stopped` of replace `write_id`, stopped with nothing kept in its
    row, is not passed: `answer`, that of the revert after it, is the refusal
    with the way by hand, the row is closed with its body after not known, and
    the replace is not reverted."""
    _by_hand(answer, write_id, stopped)
    assert "stopped under way" in answer["error"], answer
    row = _row(daemon, stopped)
    assert (row["state"], row["reason"], row["version_after"]) == (
        "unknown", "outcome_unknown", "unknown"), row
    assert json.loads(row["after_json"]) == {"copied": False}, row
    assert _row(daemon, write_id)["reverted_by"] is None


@HOW
def test_a_revert_that_only_trashed_stopped_after_its_last_trash_is_closed_and_the_replace_reverted(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The old blocks all stood, the revert had only the new ones to trash and
    was killed after the last: its row keeps nothing, and the body tells, being
    the one before the replace. The revert after it closes that row, with no
    block left and no word of a body written back, and is done itself with
    nothing to trash."""
    write_id, stopped, stood, before, _after_it = _only_trashed_them_all(
        daemon, fake, monkeypatch, how)
    sent = fake.deletes()
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    reverted_past_a_stopped_revert(daemon, write_id, stopped, {}, answer)
    assert {method for method, _path in daemon.sent(writes_only=False)} == {"GET"}
    assert fake.deletes() == sent
    assert fake.block_ids(P1) == stood  # the blocks before, their ids as they were
    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("held", ["[1]", '"text"'])
def test_a_row_of_a_stopped_revert_that_keeps_no_object_is_read_as_one_that_keeps_nothing(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    write_id, stopped, stood, before, _after_it = _only_trashed_them_all(
        daemon, fake, monkeypatch, "pending")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?", (held, stopped))

    answer = daemon.revert(write_id)

    reverted_past_a_stopped_revert(daemon, write_id, stopped, {}, answer)
    assert fake.block_ids(P1) == stood
    assert daemon.read_ok()["markdown"] == before


def test_a_revert_past_one_that_only_trashed_and_stopped_after_its_last_trash_is_reverted(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reverted, the revert that was done with nothing to trash brings back the
    body the replace left: the one the first revert of the replace read."""
    write_id, _stopped, stood, _before, after = _only_trashed_them_all(
        daemon, fake, monkeypatch, "pending")
    answer = daemon.revert(write_id)
    assert answer["ok"] is True, answer
    sent = fake.deletes()

    back = daemon.revert(answer["write_id"])
    assert back["ok"] is True, back
    gone = back["trashed"]
    while back["left"]:
        back = daemon.revert(answer["write_id"])
        assert back["ok"] is True, back
        gone += back["trashed"]

    assert daemon.read_ok()["markdown"] == after
    # Only the blocks of the body before the replace, read then, go to the trash.
    assert gone == len(stood) == 2, (gone, stood)
    assert fake.deletes() == [*sent, *stood]


@HOW
def test_a_revert_that_only_trashed_stopped_after_its_last_trash_is_refused_once_the_body_was_edited(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """None of the new blocks is in the body, and a paragraph of someone else is:
    the body is not the one before the replace, and nothing in the row tells what
    the revert stopped did. Refused as before, the paragraph where it was."""
    write_id, stopped, stood, before, _after_it = _only_trashed_them_all(
        daemon, fake, monkeypatch, how)
    theirs = someone_adds_a_paragraph(fake)
    sent = fake.deletes()
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    _left_to_the_caller(daemon, write_id, stopped, answer)
    assert {method for method, _path in daemon.sent(writes_only=False)} <= {"GET"}
    assert fake.deletes() == sent
    assert fake.block_ids(P1) == [*stood, theirs]
    assert daemon.read_ok()["markdown"] == before + "\ntheirs\n"


def test_a_revert_of_a_replace_stopped_before_it_read_is_not_passed_with_the_blocks_gone_by_hand(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The row of the revert stopped keeps no body before it: it read none. The
    new blocks trashed by hand, the body is the one before the replace; the
    revert after is refused all the same, for a revert of it would have no body
    to bring back."""
    write_id, stood, new, before = _stopped_before_the_trash(daemon, fake, old=2, new=5)
    stopped = stopped_revert(daemon, write_id)
    for block_id in new:
        fake._trash_block(block_id)
    assert daemon.read_ok()["markdown"] == before
    sent = fake.deletes()

    answer = daemon.revert(write_id)

    _left_to_the_caller(daemon, write_id, stopped, answer)
    assert fake.deletes() == sent and fake.block_ids(P1) == stood


def test_a_revert_that_only_trashed_stopped_after_its_last_trash_with_no_body_before_is_refused(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The version it read at is the one the replace left, but the row holds no
    body before it: a revert of the one after would have none to bring back."""
    write_id, stopped, stood, before, _after_it = _only_trashed_them_all(
        daemon, fake, monkeypatch, "pending")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET before_json = NULL WHERE id = ?", (stopped,))
    sent = fake.deletes()

    answer = daemon.revert(write_id)

    _left_to_the_caller(daemon, write_id, stopped, answer)
    assert fake.deletes() == sent and fake.block_ids(P1) == stood
    assert daemon.read_ok()["markdown"] == before


def test_a_revert_that_only_trashed_and_read_a_body_at_another_version_is_not_passed(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The body before is kept in the row before its version is looked at: the
    revert stopped read a body that was not the one the replace left. That body
    is not what a revert of the revert after would bring back: refused."""
    write_id, stopped, stood, before, _after_it = _only_trashed_them_all(
        daemon, fake, monkeypatch, "pending")
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET before_json = ?, version_before = 'of another body' "
            "WHERE id = ?", (json.dumps(before + "\nelse\n"), stopped))
    sent = fake.deletes()

    answer = daemon.revert(write_id)

    _left_to_the_caller(daemon, write_id, stopped, answer)
    assert fake.deletes() == sent and fake.block_ids(P1) == stood
    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize(("how", "spoiled"), [
    ("pending", False), ("closed", False), ("pending", True)])
def test_a_revert_of_a_replace_that_left_no_block_stopped_once_the_body_before_stood_is_passed(
    daemon: Daemon, fake: FakeNotion, how: str, spoiled: bool
) -> None:
    """The replace left an empty body: its revert had the body before to write
    back and no block to trash, and was killed once that body stood, before its
    row kept that it did. The row keeps nothing of what it did, and the body
    tells, being the one before the replace. The revert after it closes that row
    and is done itself, nothing written and nothing trashed; reverted, it trashes
    the blocks the one stopped wrote, and the body is empty again. So it is where the row of
    the replace lost the body before (`spoiled`): its version tells, and none is to write."""
    write_id, before, after = _replaced(daemon, fake, old=2, new=0)
    assert after == "" and fake.block_ids(P1) == []
    first = daemon.revert(write_id)
    assert first["ok"] is True and first["written"] == 2, first
    stopped = first["write_id"]
    _left_open(daemon, stopped, how, journaled=False)
    with daemon.conn:  # as the rows stand while that call is under way
        daemon.conn.execute("UPDATE writes SET reverted_by = NULL WHERE id = ?", (write_id,))
    if spoiled:
        daemon.spoiled(write_id, "before_json")
    stood = fake.block_ids(P1)
    sent = fake.deletes()
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    reverted_past_a_stopped_revert(daemon, write_id, stopped, {}, answer)
    assert answer["written"] == 0, answer
    assert {method for method, _path in daemon.sent(writes_only=False)} == {"GET"}
    assert fake.deletes() == sent
    assert fake.block_ids(P1) == stood and len(stood) == 2
    assert daemon.read_ok()["markdown"] == before
    back = daemon.revert(answer["write_id"])
    assert back["ok"] is True and back["left"] == [], back
    assert (back["written"], back["trashed"]) == (0, 2), back
    # Only the blocks of the body before the replace, written back, go to the trash.
    assert fake.deletes() == [*sent, *stood]
    assert fake.block_ids(P1) == [] and daemon.read_ok()["markdown"] == ""
