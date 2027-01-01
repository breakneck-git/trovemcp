"""`delete_blocks`: blocks of a page's body, at any depth, sent to Notion's
trash by `DELETE /v1/blocks/{id}`, their children with them, in one call and
one row of the journal, against the `body_version` the caller read; its revert
takes them out of the trash (`PATCH /v1/blocks/{id} {"in_trash": false}`).
Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
from functools import partial

import pytest
from daemon import P1, P2, Daemon
from fake_notion import FakeNotion
from test_append_body import gets_after_the_last_delete, priced, stopped_revert
from test_body import block
from test_delete_blocks_own_content import FULL
from test_read_body import _put

from trove.sync import body_read

# What is said first of blocks whose place was not read.
SEE = ("see that none of them stands on another page now (brought back, it would be there twice), "
       "then ")
HISTORY = "bring back from the page history in Notion what is left of the delete"


def _delete(daemon: Daemon, block_ids: object, **extra: object) -> dict:
    if "expected_body_version" not in extra:
        extra["expected_body_version"] = daemon.read_ok()["body_version"]
    extra.setdefault("profile", "editor")
    return daemon.call(op="delete_blocks", page_id=P1, block_ids=block_ids, **extra)


def _row(daemon: Daemon, op: str = "delete_blocks") -> dict:
    rows = [r for r in daemon.writes() if r["op"] == op]
    assert len(rows) == 1, rows
    return rows[0]


def _restores(fake: FakeNotion) -> list[str]:
    return [block_id for block_id, sent in fake.block_updates() if sent == {"in_trash": False}]


def _body(fake: FakeNotion) -> tuple[dict, list[dict]]:
    """A body of five blocks at the top level, the second with children."""
    inner = block("bulleted_list_item", "inner")
    blocks = [block("paragraph", "p0"),
              block("bulleted_list_item", "item", children=[inner]),
              block("paragraph", "p2"), block("paragraph", "p3"), block("paragraph", "p4")]
    _put(fake, P1, blocks)
    return inner, blocks


# -- (f) k blocks to the trash, and back --------------------------------------------


def test_the_blocks_go_to_the_trash_and_the_revert_brings_them_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _inner, blocks = _body(fake)
    before = daemon.read_ok()
    gone = [blocks[3]["id"], blocks[4]["id"]]

    answer = _delete(daemon, gone)

    after = daemon.read_ok()
    assert after["markdown"] == "p0\n\n- item\n\n  - inner\n\np2\n"
    assert answer == {"ok": True, "write_id": answer["write_id"], "trashed": 2, "left": [],
                      "body_version": after["body_version"], "revertible": True}
    assert fake.deletes() == gone
    row = _row(daemon)
    assert row["state"] == "done" and row["target_id"] == P1
    # The children of the parent of each block from the first trashed on, as
    # they stood before, and the one right before them.
    assert json.loads(row["after_json"]) == {
        "trashed_ids": gone, "left": [], "siblings": {P1: gone},
        "stood_after": {P1: blocks[2]["id"]}, "own": []}
    assert json.loads(row["before_json"]) == before["markdown"]

    undone = daemon.call(op="revert", profile="editor", write_id=answer["write_id"])

    assert undone["ok"] is True, undone
    restored = daemon.read_ok()
    assert restored["markdown"] == before["markdown"]
    assert restored["body_version"] == before["body_version"] == undone["body_version"]
    assert _restores(fake) == gone
    assert _row(daemon, "revert")["reverts"] == answer["write_id"]


def test_a_block_below_the_top_level_goes_alone(
    daemon: Daemon, fake: FakeNotion
) -> None:
    inner, _blocks = _body(fake)

    answer = _delete(daemon, [inner["id"]])

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == "p0\n\n- item\n\np2\n\np3\n\np4\n"


def test_a_dry_run_sends_nothing(daemon: Daemon, fake: FakeNotion) -> None:
    _inner, blocks = _body(fake)

    answer = _delete(daemon, [blocks[0]["id"]], dry_run=True)

    assert list(answer) == ["ok", "dry_run", "write_id", "trash", "revertible"]
    assert answer == {"ok": True, "dry_run": True, "write_id": answer["write_id"],
                      "trash": 1, "revertible": False}, answer
    assert fake.deletes() == []


def test_a_lost_answer_to_a_trash_that_landed_is_not_sent_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _inner, blocks = _body(fake)
    fake.fail(rf"^/v1/blocks/{blocks[0]['id']}$", 502, 1, method="DELETE", applied=True)

    answer = _delete(daemon, [blocks[0]["id"]])

    assert answer["ok"] is True, answer
    assert fake.deletes() == [blocks[0]["id"]]


def test_a_lost_answer_to_a_restore_that_landed_is_done(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _inner, blocks = _body(fake)
    before = daemon.read_ok()["markdown"]
    done = _delete(daemon, [blocks[4]["id"]])
    fake.fail(rf"^/v1/blocks/{blocks[4]['id']}$", 502, 1, method="PATCH", applied=True)

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert _restores(fake) == [blocks[4]["id"]]
    assert daemon.read_ok()["markdown"] == before


def test_a_lost_answer_to_a_restore_that_did_not_land_is_sent_once_more(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _inner, blocks = _body(fake)
    before = daemon.read_ok()["markdown"]
    done = _delete(daemon, [blocks[4]["id"]])
    fake.fail(rf"^/v1/blocks/{blocks[4]['id']}$", 502, 1, method="PATCH")

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert _restores(fake) == [blocks[4]["id"]] * 2
    assert daemon.read_ok()["markdown"] == before
    assert _row(daemon, "revert")["state"] == "done"


def test_a_restore_whose_answer_is_lost_twice_is_unknown(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _inner, blocks = _body(fake)
    done = _delete(daemon, [blocks[4]["id"]])
    fake.fail(rf"^/v1/blocks/{blocks[4]['id']}$", 502, 2, method="PATCH")

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["code"] == "outcome_unknown", answer
    assert _restores(fake) == [blocks[4]["id"]] * 2
    assert _row(daemon, "revert")["state"] == "unknown"


def test_a_lost_restore_of_a_block_that_cannot_be_read_says_it_was_a_restore(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _inner, blocks = _body(fake)
    done = _delete(daemon, [blocks[4]["id"]])
    fake.fail(rf"^/v1/blocks/{blocks[4]['id']}$", 502, 1, method="PATCH")
    fake.fail(rf"^/v1/blocks/{blocks[4]['id']}$", 400, 1, method="GET",
              code="validation_error", after=1)  # the look before the restore goes through

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["code"] == "outcome_unknown", answer
    assert (f"the answer to taking block {blocks[4]['id']} out of the trash was lost"
            in answer["error"]), answer
    assert "the trash of block" not in answer["error"], answer


def test_a_delete_reverted_whole_says_to_delete_the_blocks_again_not_to_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _inner, blocks = _body(fake)
    done = _delete(daemon, [blocks[4]["id"]])
    undone = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert undone["ok"] is True, undone

    again = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert again["code"] == "invalid_value", again
    assert again["error"].endswith(
        f"already reverted by write {undone['write_id']}; to trash the blocks again, "
        "delete_blocks them"), again


# -- refused, nothing sent ---------------------------------------------------------


@pytest.mark.parametrize(("ids", "says"), [
    ([], "1 to"),
    ("one", "list"),
    (["not an id"], "id of a block"),
    ("twice", "twice"),
    ("nested", "inside"),
    ("theirs", "not a block of the body"),
])
def test_what_delete_blocks_does_not_take_is_refused(
    daemon: Daemon, fake: FakeNotion, ids: object, says: str
) -> None:
    inner, blocks = _body(fake)
    theirs = block("paragraph", "theirs")
    _put(fake, P2, [theirs])
    asked = {"twice": [blocks[0]["id"], blocks[0]["id"]],
             "nested": [blocks[1]["id"], inner["id"]],
             "theirs": [theirs["id"]]}.get(ids, ids) if isinstance(ids, str) else ids

    answer = _delete(daemon, asked)

    assert answer["code"] == "invalid_value" and says in answer["error"], answer
    assert fake.deletes() == []


def test_a_body_changed_since_it_was_read_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _inner, blocks = _body(fake)
    version = daemon.read_ok()["body_version"]
    _put(fake, P1, [*blocks, block("paragraph", "someone else's")])

    answer = _delete(daemon, [blocks[0]["id"]], expected_body_version=version)

    assert answer["code"] == "version_conflict", answer
    assert fake.deletes() == []


# -- (g) a failure in the middle -----------------------------------------------------


def test_a_failure_in_the_middle_keeps_what_is_left_and_the_revert_restores_what_went(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _inner, blocks = _body(fake)
    before = daemon.read_ok()
    # The last block first: what went before the failure stood at the end.
    ids = [blocks[4]["id"], blocks[3]["id"], blocks[2]["id"]]
    fake.fail(rf"^/v1/blocks/{ids[1]}$", 400, 1, method="DELETE", code="validation_error")
    version = before["body_version"]

    answer = _delete(daemon, ids, expected_body_version=version)

    assert answer["code"] == "partial_write", answer
    assert ids[1] in answer["error"] and ids[2] in answer["error"], answer
    row = _row(daemon)
    assert row["state"] == "failed"
    assert json.loads(row["after_json"]) == {
        "trashed_ids": ids[:1], "left": ids[1:], "siblings": {P1: ids[::-1]},
        "stood_after": {P1: blocks[1]["id"]}, "own": []}
    assert row["version_after"] == daemon.read_ok()["body_version"]
    # The same call again meets the body it changed.
    again = _delete(daemon, ids, expected_body_version=version)
    assert again["code"] == "version_conflict", again

    undone = daemon.call(op="revert", profile="editor", write_id=row["id"])

    assert undone["ok"] is True, undone
    assert _restores(fake) == ids[:1]
    assert daemon.read_ok()["markdown"] == before["markdown"]


def test_a_failure_in_the_middle_whose_body_after_is_not_known_is_not_reverted(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _inner, blocks = _body(fake)
    ids = [blocks[0]["id"], blocks[2]["id"]]
    fake.fail(rf"^/v1/blocks/{ids[1]}$", 400, 1, method="DELETE", code="validation_error")
    _delete(daemon, ids)
    row = _row(daemon)
    daemon.conn.execute("UPDATE writes SET version_after = 'unknown' WHERE id = ?", (row["id"],))
    daemon.conn.commit()

    answer = daemon.call(op="revert", profile="editor", write_id=row["id"])

    assert answer["code"] == "invalid_value", answer
    assert ids[0] in answer["error"] and ids[1] in answer["error"], answer
    # Whether a read of it failed the row does not tell: only that it is not known.
    assert "failed part way, and the body it left is not known: " in answer["error"], answer
    assert "could not be read" not in answer["error"], answer
    # Notion's trash gives a block back to no one by hand: the page's history does.
    assert "page history" in answer["error"] and "trash by hand" not in answer["error"]
    assert _restores(fake) == []


def test_where_the_blocks_stood_is_in_the_journal_before_the_first_goes_to_the_trash(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """All that is known of them once the daemon is killed in the middle."""
    _inner, blocks = _body(fake)
    version = daemon.read_ok()["body_version"]
    rows: list[dict] = []
    fake.slow("DELETE", lambda: rows.append(daemon.writes()[-1]))

    done = _delete(daemon, [blocks[4]["id"]], expected_body_version=version)

    assert done["ok"] is True, done
    assert rows[0]["state"] == "pending", rows[0]
    assert "siblings" in json.loads(rows[0]["after_json"] or "{}"), rows[0]


def test_a_delete_says_that_no_request_of_it_went_up_to_the_first_and_not_as_it_goes(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Killed on its first DELETE, it must not pass for one that sent nothing."""
    _inner, blocks = _body(fake)
    version = daemon.read_ok()["body_version"]
    said: list[tuple[str, bool]] = []

    def look(method: str) -> None:
        # The page is read once before the row is opened.
        said.extend((method, "unsent" in json.loads(row["after_json"]))
                    for row in daemon.writes())

    for method in ("GET", "DELETE"):
        fake.slow(method, partial(look, method))

    done = _delete(daemon, [b["id"] for b in blocks[3:]], expected_body_version=version)

    assert done["ok"] is True, done
    first = said.index(("DELETE", False))
    assert first > 0 and set(said[:first]) == {("GET", True)}, said
    assert not any(unsent for _method, unsent in said[first:]), said


def test_the_revert_of_a_refused_delete_does_not_say_that_it_trashed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _inner, blocks = _body(fake)
    refused = _delete(daemon, [blocks[4]["id"]], profile="bystander")
    assert refused["code"] == "forbidden", refused

    answer = daemon.revert(refused["write_id"])

    assert "nothing to revert" in answer["error"], answer
    assert "sent blocks to the trash" not in answer["error"], answer


@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize("by", ["the delete again", "the failed revert"])
def test_a_revert_that_failed_part_way_is_taken_up_and_every_block_comes_back(
    daemon: Daemon, fake: FakeNotion, lost: bool, by: str
) -> None:
    _inner, blocks = _body(fake)
    before = daemon.read_ok()["markdown"]
    ids = [blocks[2]["id"], blocks[3]["id"], blocks[4]["id"]]
    done = _delete(daemon, ids)
    assert done["ok"] is True, done
    # The second restore fails: refused, or its answer lost twice with the block
    # still trashed.
    if lost:
        fake.fail(rf"^/v1/blocks/{ids[1]}$", 502, 2, method="PATCH")
    else:
        fake.fail(rf"^/v1/blocks/{ids[1]}$", 400, 1, method="PATCH", code="validation_error")

    failed = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert failed["ok"] is False, failed
    assert f"revert write {done['write_id']} again" in failed["error"], failed
    restore = _row(daemon, "revert")
    assert restore["state"] == ("unknown" if lost else "failed")
    assert json.loads(restore["after_json"]) == {"restored_ids": ids[:1], "left": ids[1:]}
    assert daemon.read_ok()["markdown"] != before

    again = done["write_id"] if by == "the delete again" else restore["id"]
    undone = daemon.call(op="revert", profile="editor", write_id=again)

    assert undone["ok"] is True, undone
    assert undone["restored"] == 2, undone
    # Only what was left is sent: the block restored first is not sent again.
    assert _restores(fake) == [ids[0], *[ids[1]] * (3 if lost else 2), ids[2]]
    assert daemon.read_ok()["markdown"] == before
    rows = [r for r in daemon.writes() if r["op"] == "revert"]
    assert [r["reverts"] for r in rows] == [done["write_id"]] * 2
    # Once every block is back, a revert again sends nothing.
    for write_id in (done["write_id"], restore["id"], rows[-1]["id"]):
        sent = len(_restores(fake))
        refused = daemon.call(op="revert", profile="editor", write_id=write_id)
        assert refused["ok"] is False, refused
        assert len(_restores(fake)) == sent
        assert fake.deletes() == ids


def test_a_block_brought_back_by_a_request_whose_answer_was_lost_is_not_counted_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The restore of the second landed, its answer was lost and the block could not be
    read: the next revert brings back the third alone and counts it alone."""
    _inner, blocks = _body(fake)
    before = daemon.read_ok()["markdown"]
    ids = [b["id"] for b in blocks[2:]]
    done = _delete(daemon, ids)
    assert done["ok"] is True, done
    fake.fail(rf"^/v1/blocks/{ids[1]}$", 502, 1, method="PATCH", applied=True)
    fake.fail(rf"^/v1/blocks/{ids[1]}$", 400, 1, method="GET", code="validation_error",
              after=1)  # the look before the restores goes through
    lost = daemon.revert(done["write_id"])
    assert lost["code"] == "outcome_unknown", lost
    assert fake.block_ids(P1)[-2:] == ids[:2]
    sent = len(_restores(fake))

    answer = daemon.revert(done["write_id"])

    assert answer["ok"] is True, answer
    assert (answer["restored"], answer["left"]) == (1, []), answer
    assert _restores(fake)[sent:] == ids[2:]
    assert daemon.read_ok()["markdown"] == before


def test_a_revert_an_earlier_daemon_left_pending_before_its_first_request_holds_back_no_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Nothing of the delete came out of the trash under the stopped revert:
    its row ends failed, and the next revert brings every block back."""
    _inner, blocks = _body(fake)
    before = daemon.read_ok()["markdown"]
    gone = [blocks[3]["id"], blocks[4]["id"]]
    done = _delete(daemon, gone)
    assert done["ok"] is True, done
    stopped = stopped_revert(daemon, done["write_id"])

    undone = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert undone["ok"] is True and undone["restored"] == 2, undone
    assert _restores(fake) == gone
    assert daemon.read_ok()["markdown"] == before
    row = next(r for r in daemon.writes() if r["id"] == stopped)
    assert (row["state"], row["reason"], row["version_after"]) == ("failed", "not_landed", None)
    # The row says what it left to restore: all the delete trashed.
    assert json.loads(row["after_json"]) == {"left": gone}


def test_a_dry_run_revert_closes_a_revert_an_earlier_daemon_left_pending_and_sends_nothing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The stopped revert is closed as a real call would close it: what the
    journal says of a process gone holds for a dry run too; nothing is sent."""
    _inner, blocks = _body(fake)
    gone = [blocks[3]["id"], blocks[4]["id"]]
    done = _delete(daemon, gone)
    assert done["ok"] is True, done
    stopped = stopped_revert(daemon, done["write_id"])

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"],
                         dry_run=True)

    assert answer == {"ok": True, "dry_run": True, "write_id": answer["write_id"],
                      "restore": 2}, answer
    assert list(answer) == ["ok", "dry_run", "write_id", "restore"]
    assert _restores(fake) == []
    row = next(r for r in daemon.writes() if r["id"] == stopped)
    assert (row["state"], row["reason"], row["version_after"]) == ("failed", "not_landed", None)
    mine = next(r for r in daemon.writes() if r["id"] == answer["write_id"])
    assert mine["state"] == "dry_run"


def test_a_revert_an_earlier_daemon_left_pending_after_a_restore_goes_on(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A block of the delete is in the body again under the stopped revert:
    its row is closed unknown, and the next revert reads the body: the rest of
    it as the delete left it, the block back the first to restore, at the end
    of its parent, the revert brings back the others."""
    _inner, blocks = _body(fake)
    before = daemon.read_ok()["markdown"]
    gone = [blocks[2]["id"], blocks[3]["id"], blocks[4]["id"]]
    done = _delete(daemon, gone)
    assert done["ok"] is True, done
    # The stopped revert brought the first block back before its daemon stopped.
    fake.fail(rf"^/v1/blocks/{gone[1]}$", 400, 1, method="PATCH", code="validation_error")
    failed = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert failed["ok"] is False, failed
    with daemon.conn:  # as the row stands while the call is under way
        daemon.conn.execute(
            "UPDATE writes SET state = 'pending', reason = NULL, after_json = NULL, "
            "version_after = NULL, finished_at = NULL WHERE id = ?", (failed["write_id"],))

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is True and answer["restored"] == 2, answer
    # The first restored, the second's refused by Notion; then the two left.
    assert _restores(fake) == [*gone[:2], *gone[1:]]
    assert daemon.read_ok()["markdown"] == before
    row = next(r for r in daemon.writes() if r["id"] == failed["write_id"])
    assert (row["state"], row["version_after"]) == ("unknown", "unknown")


def test_a_stopped_revert_of_a_delete_is_not_passed_where_the_body_reads_as_before_the_delete(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The revert stopped read the body the delete left and restored none; blocks
    that read as those trashed were typed anew since, and the body reads as the
    one before the delete. None of the delete's blocks being in the body is
    where its revert begins, not where it ends: the revert after is no done
    revert with nothing restored, and the delete is not reverted."""
    _inner, blocks = _body(fake)
    before = daemon.read_ok()
    gone = [blocks[3]["id"], blocks[4]["id"]]
    done = _delete(daemon, gone)
    assert done["ok"] is True, done
    fake.fail(r"^/v1/blocks/[^/]+$", 400, 1, method="PATCH", code="validation_error")
    failed = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert failed["ok"] is False, failed
    with daemon.conn:  # as the row stands while the call is under way
        daemon.conn.execute(
            "UPDATE writes SET state = 'pending', reason = NULL, after_json = NULL, "
            "version_after = NULL, finished_at = NULL WHERE id = ?", (failed["write_id"],))
    stopped = next(r for r in daemon.writes() if r["id"] == failed["write_id"])
    assert stopped["before_json"] is not None, stopped
    assert stopped["version_before"] == _row(daemon)["version_after"], stopped
    assert fake.block_ids(P1) == [b["id"] for b in blocks[:3]]  # none came back
    fake._children[P1].extend([block("paragraph", "p3"), block("paragraph", "p4")])
    assert daemon.read_ok()["body_version"] == before["body_version"]
    sent = len(fake.block_updates())

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["code"] == "version_conflict", answer
    row = next(r for r in daemon.writes() if r["id"] == failed["write_id"])
    assert (row["state"], row["version_after"]) == ("unknown", "unknown"), row
    assert _row(daemon)["reverted_by"] is None
    assert len(fake.block_updates()) == sent
    assert all(block_id not in fake.block_ids(P1) for block_id in gone)


def test_the_revert_of_a_restore_made_in_part_is_refused_and_restores_nothing(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revert ended `done` by the clock with blocks left: asked to revert that one,
    the daemon does not go on with it."""
    clock = priced(monkeypatch, 11)
    blocks = [block("paragraph", f"p{n}") for n in range(10)]
    _put(fake, P1, blocks)
    done = _delete(daemon, [b["id"] for b in blocks[7:]])
    fake.slow("GET", lambda: setattr(clock, "now", clock.now + 1))
    fake.slow("PATCH", lambda: setattr(clock, "now", clock.now + 3.75))
    part = daemon.revert(done["write_id"])
    assert part["ok"] is True and part["left"], part
    sent = len(fake.block_updates())

    answer = daemon.revert(part["write_id"])

    assert answer["code"] == "invalid_value", answer
    assert "took blocks out of the trash" in answer["error"], answer
    assert len(fake.block_updates()) == sent


def test_the_revert_of_a_restore_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _inner, blocks = _body(fake)
    done = _delete(daemon, [blocks[4]["id"]])
    undone = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert undone["ok"] is True, undone

    answer = daemon.call(op="revert", profile="editor", write_id=undone["write_id"])

    assert answer["code"] == "invalid_value" and "delete_blocks" in answer["error"], answer
    assert fake.deletes() == [blocks[4]["id"]]


# -- (h) where a block comes back -------------------------------------------------------
#
# Notion takes a block out of the trash to the end of its parent's children, not
# where it stood (live 06.12: A B C D, B and C trashed, revert: A D B C). A revert
# brings back only blocks that stood at the end of their parent.


def _abcd(fake: FakeNotion) -> list[dict]:
    blocks = [block("paragraph", name) for name in "ABCD"]
    _put(fake, P1, blocks)
    return blocks


def test_notion_brings_a_block_out_of_the_trash_to_the_end_of_its_parent(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The fake as Notion did live: what a revert of a delete in the middle
    would make of the body."""
    blocks = _abcd(fake)
    for b in blocks[1:3]:
        daemon.client.delete_block(b["id"])
    for b in blocks[1:3]:
        daemon.client.update_block(b["id"], {"in_trash": False})

    assert daemon.read_ok()["markdown"] == "A\n\nD\n\nB\n\nC\n"


def test_a_delete_in_the_middle_is_not_revertible_and_its_revert_leaves_the_blocks_trashed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    blocks = _abcd(fake)
    gone = [blocks[1]["id"], blocks[2]["id"]]
    assert _delete(daemon, gone, dry_run=True)["revertible"] is False

    done = _delete(daemon, gone)

    assert done["ok"] is True and done["revertible"] is False, done
    daemon.mark = len(fake.requests)
    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["code"] == "invalid_value", answer
    assert "end of their parent" in answer["error"], answer
    assert "page history in Notion" in answer["error"], answer
    # Refused after the read of where the page is, before any request of the body.
    assert daemon.since_mark() == [("GET", f"/v1/pages/{P1}")]
    assert _restores(fake) == []
    assert daemon.read_ok()["markdown"] == "A\n\nD\n"


def test_a_delete_of_blocks_apart_under_one_parent_is_not_revertible(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """B and D of A B C D: D stood last, but C, kept, stood between them;
    brought back to the end, B would stand after C."""
    blocks = _abcd(fake)
    gone = [blocks[1]["id"], blocks[3]["id"]]

    done = _delete(daemon, gone)

    assert done["ok"] is True and done["revertible"] is False, done
    assert daemon.read_ok()["markdown"] == "A\n\nC\n"
    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert answer["code"] == "invalid_value", answer
    assert "end of their parent" in answer["error"], answer
    assert _restores(fake) == []
    assert daemon.read_ok()["markdown"] == "A\n\nC\n"


@pytest.mark.parametrize("order", ["as they stood", "the last first"])
def test_a_delete_of_the_last_blocks_comes_back_in_the_order_they_stood(
    daemon: Daemon, fake: FakeNotion, order: str
) -> None:
    blocks = _abcd(fake)
    gone = [blocks[2]["id"], blocks[3]["id"]]
    done = _delete(daemon, gone if order == "as they stood" else gone[::-1])
    assert done["ok"] is True and done["revertible"] is True, done

    undone = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert undone["ok"] is True, undone
    assert _restores(fake) == gone
    assert daemon.read_ok()["markdown"] == "A\n\nB\n\nC\n\nD\n"


def test_a_block_added_to_the_parent_after_the_delete_holds_back_every_restore(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Brought to the end of the parent, the blocks would stand after the new
    one: the revert meets a body changed since the delete and sends nothing."""
    _inner, blocks = _body(fake)
    done = _delete(daemon, [blocks[3]["id"], blocks[4]["id"]])
    assert done["ok"] is True and done["revertible"] is True, done
    _put(fake, P1, [*blocks[:3], block("paragraph", "someone else's")])

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["code"] == "version_conflict", answer
    assert _restores(fake) == []
    assert daemon.read_ok()["markdown"] == "p0\n\n- item\n\n  - inner\n\np2\n\nsomeone else's\n"


def test_blocks_at_the_end_of_each_of_two_parents_come_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    kept, gone = block("bulleted_list_item", "kept"), block("bulleted_list_item", "gone")
    blocks = [block("bulleted_list_item", "item", children=[kept, gone]),
              block("paragraph", "p1"), block("paragraph", "p2")]
    _put(fake, P1, blocks)
    before = daemon.read_ok()["markdown"]
    done = _delete(daemon, [gone["id"], blocks[2]["id"]])
    assert done["ok"] is True and done["revertible"] is True, done
    assert json.loads(_row(daemon)["after_json"])["siblings"] == {
        blocks[0]["id"]: [gone["id"]], P1: [blocks[2]["id"]]}

    undone = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert undone["ok"] is True, undone
    assert daemon.read_ok()["markdown"] == before


def test_a_delete_at_the_end_of_one_parent_and_in_the_middle_of_another_is_not_revertible(
    daemon: Daemon, fake: FakeNotion
) -> None:
    gone, kept = block("bulleted_list_item", "gone"), block("bulleted_list_item", "kept")
    blocks = [block("bulleted_list_item", "item", children=[gone, kept]),
              block("paragraph", "p1")]
    _put(fake, P1, blocks)

    done = _delete(daemon, [gone["id"], blocks[1]["id"]])

    assert done["ok"] is True and done["revertible"] is False, done
    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert answer["code"] == "invalid_value", answer
    assert _restores(fake) == []


def test_a_failure_that_leaves_a_block_after_those_trashed_is_not_reverted(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """C went, D did not: C would come back after D."""
    blocks = _abcd(fake)
    ids = [blocks[2]["id"], blocks[3]["id"]]
    fake.fail(rf"^/v1/blocks/{ids[1]}$", 400, 1, method="DELETE", code="validation_error")
    assert _delete(daemon, ids)["code"] == "partial_write"

    answer = daemon.call(op="revert", profile="editor", write_id=_row(daemon)["id"])

    assert answer["code"] == "invalid_value" and "end of their parent" in answer["error"], answer
    assert _restores(fake) == []
    assert daemon.read_ok()["markdown"] == "A\n\nB\n\nD\n"


def test_the_revert_of_a_delete_journaled_without_the_siblings_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    blocks = _abcd(fake)
    done = _delete(daemon, [blocks[3]["id"]])
    with daemon.conn:  # a row of a delete written before `siblings` was kept
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?", (json.dumps(
            {"trashed_ids": [blocks[3]["id"]], "left": []}), done["write_id"]))
    daemon.profiles_path.write_text(FULL)  # nor was `own`: its revert is at admin

    answer = daemon.call(op="revert", profile="full", write_id=done["write_id"])

    assert answer["code"] == "invalid_value", answer
    assert "where its blocks stood" in answer["error"], answer
    assert f"they stay in the trash: {SEE}{HISTORY}: {blocks[3]['id']}" in answer["error"], answer
    assert _restores(fake) == []


# -- (i) the budget of one call ---------------------------------------------------------


def test_more_trashes_than_one_call_holds_is_refused_before_the_first(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocks = [block("paragraph", f"p{n}") for n in range(12)]
    _put(fake, P1, blocks)
    version = daemon.read_ok()["body_version"]
    # Reading the body before, 2 requests, the page once more, and 12 trashes at 1 s; no
    # read after.
    priced(monkeypatch, 14, get=1, delete=1)

    answer = _delete(daemon, [b["id"] for b in blocks], expected_body_version=version)

    assert answer["code"] == "body_too_large" and "12" in answer["error"], answer
    assert fake.deletes() == []
    fits = _delete(daemon, [b["id"] for b in blocks[:10]], expected_body_version=version)
    assert fits["ok"] is True, fits


def test_a_delete_on_a_body_two_reads_of_which_pass_one_call_reads_none_after(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Twenty items, each with a child: 22 requests to read. Read before and
    after, a DELETE does not fit 30 s; read only before, it does, and the
    version kept is the one read_body gives."""
    items = [block("bulleted_list_item", f"item {n}",
                   children=[block("bulleted_list_item", f"under {n}")]) for n in range(20)]
    _put(fake, P1, items)
    version = daemon.read_ok()["body_version"]
    priced(monkeypatch, 30)
    daemon.mark = len(fake.requests)

    answer = _delete(daemon, [items[3]["id"]], expected_body_version=version)

    assert answer["ok"] is True, answer
    assert gets_after_the_last_delete(daemon) == []
    assert answer["body_version"] == _row(daemon)["version_after"] \
        == daemon.read_ok()["body_version"]


def test_a_delete_below_the_top_level_keeps_the_version_read_body_gives(
    daemon: Daemon, fake: FakeNotion
) -> None:
    kept, gone = block("bulleted_list_item", "kept"), block("bulleted_list_item", "gone")
    blocks = [block("paragraph", "p0"),
              block("bulleted_list_item", "item", children=[kept, gone])]
    _put(fake, P1, blocks)
    daemon.mark = len(fake.requests)

    answer = _delete(daemon, [gone["id"]])

    assert answer["ok"] is True, answer
    assert gets_after_the_last_delete(daemon) == []
    assert _row(daemon)["version_after"] == daemon.read_ok()["body_version"]


def test_a_delete_of_the_last_child_of_a_block_reads_the_body_after(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Whether Notion says the block has children once the last one is in the
    trash is not known here: the body after is read, not reckoned."""
    inner, _blocks = _body(fake)
    daemon.mark = len(fake.requests)

    answer = _delete(daemon, [inner["id"]])

    assert answer["ok"] is True, answer
    assert gets_after_the_last_delete(daemon) != []
    assert _row(daemon)["version_after"] == daemon.read_ok()["body_version"]


def test_a_delete_that_empties_a_block_counts_the_read_after_it(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read before (the page, its children, the item's), the page once more, a DELETE, and
    the body read after (the page, its children): 7 requests at 1 s."""
    inner, _blocks = _body(fake)
    version = daemon.read_ok()["body_version"]
    priced(monkeypatch, 6)

    answer = _delete(daemon, [inner["id"]], expected_body_version=version)

    assert answer["code"] == "body_too_large", answer
    assert fake.deletes() == []


def _deep(fake: FakeNotion) -> dict:
    """A body of two paragraphs and an item after them with three children,
    each with one of its own: reading the item's children takes 4 requests."""
    item = block("bulleted_list_item", "item", children=[
        block("bulleted_list_item", f"c{n}", children=[block("bulleted_list_item", f"g{n}")])
        for n in range(3)])
    _put(fake, P1, [block("paragraph", "p0"), block("paragraph", "p1"), item])
    return item


def test_a_delete_keeps_the_reads_of_the_children_of_each_block_it_trashes(
    daemon: Daemon, fake: FakeNotion
) -> None:
    item = _deep(fake)
    plain = fake.block_ids(P1)[0]

    done = _delete(daemon, [plain, item["id"]])

    assert done["ok"] is True, done
    assert json.loads(_row(daemon)["after_json"])["reads"] == {item["id"]: 4}


@pytest.mark.parametrize(("holds", "read"), [(5, False), (9, False), (10, True)])
def test_the_revert_of_a_delete_counts_the_reads_of_the_children_it_brings_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, holds: int, read: bool
) -> None:
    """In the price of the read of the body after alone: where that does not fit in the call
    it is left out, and the block is back all the same."""
    item = _deep(fake)
    done = _delete(daemon, [item["id"]])
    assert done["ok"] is True, done
    # Read before (2), the page once more, one PATCH, read after (2, and 4 for the item's
    # children): 10 requests at 1 s. Without the read after, 5: the read of the block in the
    # trash is counted then.
    priced(monkeypatch, 4)

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["code"] == "body_too_large", answer
    assert _restores(fake) == []
    priced(monkeypatch, holds)
    asked = len(fake.requests)
    undone = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    after = [m for m, *_ in fake.requests[asked:]]
    assert undone["ok"] is True, undone
    assert len(after) - 1 - after.index("PATCH") == (6 if read else 0), after
    assert undone["body_version"] == (daemon.read_ok()["body_version"] if read else None)
    assert ("read_body before writing the body again" in undone.get("warning", "")) != read


def test_the_revert_of_a_delete_whose_body_after_takes_more_reads_than_a_call_is_refused(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = _deep(fake)
    done = _delete(daemon, [item["id"]])
    assert done["ok"] is True, done
    # The body after takes 6 requests to read: more than a call reads.
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 5)

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["code"] == "body_too_large", answer
    assert _restores(fake) == []


def test_the_revert_of_a_delete_journaled_without_its_reads_is_priced_as_before(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = _deep(fake)
    done = _delete(daemon, [item["id"]])
    row = _row(daemon)
    progress = json.loads(row["after_json"])
    with daemon.conn:  # a row of a delete written before `reads` was kept
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?", (json.dumps(
            {"trashed_ids": [item["id"]], "left": [], "siblings": progress["siblings"]}),
            row["id"]))
    daemon.profiles_path.write_text(FULL)  # nor was `own`: its revert is at admin
    priced(monkeypatch, 6)

    undone = daemon.call(op="revert", profile="full", write_id=done["write_id"])

    assert undone["ok"] is True, undone
    assert _restores(fake) == [item["id"]]


def test_deletes_slower_than_their_price_stop_by_the_clock_and_a_call_again_trashes_the_rest(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each DELETE takes longer than its price: the call sends none that would
    end past the seconds of one call, names those it left, and a call again
    with them and the body_version it gave trashes them."""
    clock = priced(monkeypatch, 12)  # a read 1 s, a DELETE 1 s
    blocks = [block("paragraph", f"p{n}") for n in range(10)]
    _put(fake, P1, blocks)
    gone = [b["id"] for b in blocks[1:9]]  # the page, two reads, the page, eight DELETEs: 12 s
    version = daemon.read_ok()["body_version"]
    ended: list[float] = []

    def get_takes() -> None:
        clock.now += 1

    def delete_takes() -> None:
        clock.now += 1.25
        ended.append(clock.now)

    fake.slow("GET", get_takes)
    fake.slow("DELETE", delete_takes)

    answer = _delete(daemon, gone, expected_body_version=version)

    # Read by 4 s, DELETEs end at 5.25 ... 11.5: a seventh would end past 12.
    assert ended == [5.25, 6.5, 7.75, 9.0, 10.25, 11.5], ended
    assert answer["ok"] is True and answer["trashed"] == 6, answer
    assert answer["left"] == gone[6:], answer
    assert fake.deletes() == gone[:6]
    after = daemon.read_ok()
    assert after["markdown"] == "p0\n\np7\n\np8\n\np9\n"
    assert answer["body_version"] == after["body_version"]
    progress = json.loads(_row(daemon)["after_json"])
    assert (progress["trashed_ids"], progress["left"]) == (gone[:6], gone[6:])

    again = _delete(daemon, answer["left"], expected_body_version=answer["body_version"])

    assert again["ok"] is True and again["trashed"] == 2 and again["left"] == [], again
    assert fake.deletes() == gone
    assert daemon.read_ok()["markdown"] == "p0\n\np9\n"


def test_a_delete_that_ends_right_at_the_seconds_of_one_call_is_sent(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each request takes just its price: the last DELETE ends right at the
    seconds of one call, not past them, and is sent."""
    clock = priced(monkeypatch, 12)  # a read 1 s, a DELETE 1 s
    blocks = [block("paragraph", f"p{n}") for n in range(9)]
    _put(fake, P1, blocks)
    gone = [b["id"] for b in blocks[1:]]  # the page, two reads, the page, eight DELETEs: 12 s
    version = daemon.read_ok()["body_version"]
    ended: list[float] = []

    def get_takes() -> None:
        clock.now += 1

    def delete_takes() -> None:
        clock.now += 1
        ended.append(clock.now)

    fake.slow("GET", get_takes)
    fake.slow("DELETE", delete_takes)

    answer = _delete(daemon, gone, expected_body_version=version)

    assert ended == [5, 6, 7, 8, 9, 10, 11, 12], ended
    assert answer["ok"] is True and answer["trashed"] == 8 and answer["left"] == [], answer
    assert fake.deletes() == gone


def test_restores_slower_than_their_price_stop_by_the_clock_and_a_revert_again_restores_the_rest(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each PATCH out of the trash takes longer than its price: the revert sends
    none that would end past the seconds of one call, names those it left, and
    a revert again takes them out of the trash."""
    clock = priced(monkeypatch, 15)  # a read 1 s, a PATCH 1 s; the page read first
    blocks = [block("paragraph", f"p{n}") for n in range(10)]
    _put(fake, P1, blocks)
    gone = [b["id"] for b in blocks[7:]]
    done = _delete(daemon, gone)
    assert done["ok"] is True and done["revertible"] is True, done
    ended: list[float] = []

    def get_takes() -> None:
        clock.now += 1

    def patch_takes() -> None:
        clock.now += 3.75
        ended.append(clock.now)

    fake.slow("GET", get_takes)
    fake.slow("PATCH", patch_takes)
    start = clock.now

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    # The body read by 3 s, the three blocks by 6 and the page once more by 7, PATCHes end at
    # 10.75 and 14.5: a third would end past 15.
    assert [t - start for t in ended] == [10.75, 14.5], ended
    assert answer["ok"] is True and answer["restored"] == 2, answer
    assert answer["left"] == gone[2:], answer
    assert _restores(fake) == gone[:2]

    again = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert again["ok"] is True and again["restored"] == 1 and again["left"] == [], again
    assert _restores(fake) == gone
    assert daemon.read_ok()["markdown"] == "".join(f"p{n}\n\n" for n in range(10))[:-1]


def test_a_delete_whose_restores_alone_fill_a_call_is_reverted_by_calls_made_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reads of the blocks before the first is restored are in no price: the most blocks
    whose restores fit in a call are not refused, and each call brings back what it can."""
    clock = priced(monkeypatch, 11)  # a read 1 s, a PATCH 1 s
    blocks = [block("paragraph", f"p{n}") for n in range(10)]
    _put(fake, P1, blocks)
    gone = [b["id"] for b in blocks[4:]]
    done = _delete(daemon, gone)
    assert done["ok"] is True and done["trashed"] == 6, done

    def takes() -> None:
        clock.now += 1

    fake.slow("GET", takes)
    fake.slow("PATCH", takes)
    left = gone
    while left:
        answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
        assert answer["ok"] is True and answer["restored"] > 0, answer
        left = answer["left"]

    assert _restores(fake) == gone
    assert daemon.read_ok()["markdown"] == "".join(f"p{n}\n\n" for n in range(10))[:-1]


# -- (j) the profile ----------------------------------------------------------------------


def test_a_profile_without_write_on_the_collection_is_forbidden(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _inner, blocks = _body(fake)

    answer = _delete(daemon, [blocks[0]["id"]], profile="bystander")

    assert answer["code"] == "forbidden", answer
    assert fake.deletes() == []
