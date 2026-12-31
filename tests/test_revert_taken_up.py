"""A revert of an `append_body` or a `delete_blocks` whose outcome is not known and
whose body after could not be read: the answer to its request about a block was
lost, and the daemon stopped at the read that followed. Its row stays `unknown`;
the next revert reads the body and takes up from it, where the body is one that
revert can have left.

- The revert of an append keeps in its row the version of the body with the block
  of the lost answer in it and without it (`versions`): a body at either goes on.
- The revert of a delete_blocks: the body without the blocks the delete trashed is
  the one the delete left, and the blocks out of the trash are the first of those
  to restore, at the end of their parent in that order.
- Else `version_conflict` with the blocks still to carry back; a body that cannot
  be read, `failed`; nothing sent either way.

Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import _append
from test_body import block
from test_delete_blocks import _body, _delete, _restores
from test_read_body import _put
from test_revert_replace_in_place import _stopped_before_the_trash
from test_write_place_repeat import _going_on
from test_write_trash_window import break_reads

LANDS = pytest.mark.parametrize("landed", [True, False], ids=["landed", "not_landed"])


def _row(daemon: Daemon, write_id: int) -> dict:
    return next(r for r in daemon.writes() if r["id"] == write_id)


def _stopped_at(daemon: Daemon, fake: FakeNotion, method: str, block_id: str,
                landed: bool) -> None:
    """The request of `method` about block `block_id` lands or not, its answer is
    lost, and the daemon stops at the next read of a block: whether it landed, and
    the body after, are not read."""
    fake.fail(rf"^/v1/blocks/{block_id}$", 502, 1, method=method, applied=landed,
              then=lambda: break_reads(daemon, fake, r"^/v1/blocks/", "stops"))


def _unknown(daemon: Daemon, answer: dict) -> dict:
    """The revert's row, closed `unknown` with no body after."""
    assert answer.get("code") == "outcome_unknown", answer
    row = _row(daemon, answer["write_id"])
    assert (row["state"], row["version_after"]) == ("unknown", "unknown"), row
    return row


# -- the revert of an append ---------------------------------------------------------


def _appended(daemon: Daemon, fake: FakeNotion) -> tuple[int, list[str]]:
    """An append of three blocks after one kept: its write id, the blocks it made."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "x\n\ny\n\nz\n")
    assert done["ok"] is True, done
    made = fake.block_ids(P1)[1:]
    assert len(made) == 3
    return done["write_id"], made


def _unappend_stopped(daemon: Daemon, fake: FakeNotion, landed: bool) -> tuple[int, list[str], dict]:
    write_id, made = _appended(daemon, fake)
    _stopped_at(daemon, fake, "DELETE", made[1], landed)
    row = _unknown(daemon, daemon.revert(write_id))
    _going_on(daemon, fake)
    return write_id, made, row


@LANDS
def test_the_revert_of_an_append_after_one_unknown_with_its_body_unread_goes_on(
    daemon: Daemon, fake: FakeNotion, landed: bool
) -> None:
    write_id, made, row = _unappend_stopped(daemon, fake, landed)
    assert fake.block_ids(P1)[1:] == (made[2:] if landed else made[1:])
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert daemon.read_ok()["markdown"] == "kept\n"
    # The block in the trash is not sent again; one not there is, once.
    assert fake.deletes() == ([made[0], made[1], made[2]] if landed
                              else [made[0], made[1], made[1], made[2]])
    assert _row(daemon, row["id"])["state"] == "unknown"  # the row before stays as it was
    assert _row(daemon, answer["write_id"])["state"] == "done"
    assert _row(daemon, write_id)["reverted_by"] == answer["write_id"]


def test_the_revert_of_an_append_keeps_both_versions_its_body_can_be_at(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _write_id, _made, row = _unappend_stopped(daemon, fake, landed=True)

    versions = json.loads(row["after_json"])["versions"]

    assert daemon.read_ok()["body_version"] in versions
    assert len(set(versions)) == 2


@LANDS
def test_the_revert_of_an_append_after_one_unknown_meets_a_body_changed_since(
    daemon: Daemon, fake: FakeNotion, landed: bool
) -> None:
    write_id, made, stopped = _unappend_stopped(daemon, fake, landed)
    daemon.client.delete_block(fake.block_ids(P1)[0])  # someone takes "kept" away
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    assert answer.get("code") == "version_conflict", answer
    assert all(block_id in answer["error"] for block_id in made[1:]), answer
    # Which revert left it so, and that one of the blocks named may be in the trash.
    assert (f"the body has changed since write {stopped['id']}, a revert of write {write_id} "
            "whose outcome is not known") in answer["error"], answer
    assert "the first of these may be in the trash already" in answer["error"], answer
    # And how they are trashed by hand, as every refusal that names them says it.
    assert answer["error"].endswith(
        "to trash by hand what the revert left: read_body, then delete_blocks, with its "
        "body_version, those nobody edited since, themselves or a block inside them, of the "
        "append's blocks not yet trashed: "
        + ", ".join(made[1:])), answer
    assert [m for m, _p in daemon.since_mark() if m != "GET"] == []  # nothing sent


@LANDS
def test_the_revert_of_a_replace_after_one_unknown_meets_a_body_changed_since(
    daemon: Daemon, fake: FakeNotion, landed: bool
) -> None:
    """The blocks before the replace all stand, so its revert only trashes those
    it made, as that of an append does: the refusal names them as the replace's."""
    write_id, stood, new, _before = _stopped_before_the_trash(daemon, fake, old=2, new=3)
    _stopped_at(daemon, fake, "DELETE", new[1], landed)
    _unknown(daemon, daemon.revert(write_id))
    _going_on(daemon, fake)
    daemon.client.delete_block(stood[0])  # someone takes a block away
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    assert answer.get("code") == "version_conflict", answer
    assert answer["error"].endswith(
        "those nobody edited since, themselves or a block inside them, of the replace's "
        "blocks not yet trashed: "
        + ", ".join(new[1:])), answer
    assert [m for m, _p in daemon.since_mark() if m != "GET"] == []  # nothing sent


def test_a_block_trashed_since_a_lost_trash_known_not_to_have_landed_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The body after the lost trash was read, the block still in it: that is the
    version the next revert goes on from, not the one with the trash landed."""
    write_id, made = _appended(daemon, fake)
    fake.fail(f"/v1/blocks/{made[1]}$", 502, 2, method="DELETE")
    fake.fail(f"/v1/blocks/{made[1]}$", 500, 9, method="GET")
    lost = daemon.revert(write_id)
    assert lost["code"] == "outcome_unknown", lost
    fake.clear_failures()
    row = _row(daemon, lost["write_id"])
    versions = json.loads(row["after_json"])["versions"]
    assert row["version_after"] == versions[0]
    daemon.client.delete_block(made[1])  # someone takes the block away
    assert daemon.read_ok()["body_version"] == versions[1]
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    assert answer.get("code") == "version_conflict", answer
    assert answer["error"].endswith(
        "of the append's blocks not yet trashed: " + ", ".join(made[1:])), answer
    assert daemon.sent() == []


def test_the_revert_of_an_append_after_one_unknown_whose_body_cannot_be_read_fails(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, _made, _row_before = _unappend_stopped(daemon, fake, landed=False)
    fake.fail(r"^/v1/blocks/", 400, 1, method="GET")
    daemon.mark = len(fake.requests)

    failed = daemon.revert(write_id)

    assert failed.get("code") == "notion_error", failed
    assert _row(daemon, failed["write_id"])["state"] == "failed"
    assert [m for m, _p in daemon.since_mark() if m != "GET"] == []

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert daemon.read_ok()["markdown"] == "kept\n"


def test_the_revert_of_an_append_after_one_unknown_kept_without_its_versions_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A row journaled before `versions` was kept: refused, as before."""
    write_id, _made, row = _unappend_stopped(daemon, fake, landed=True)
    progress = json.loads(row["after_json"])
    del progress["versions"]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(progress), row["id"]))
    sent = fake.deletes()

    answer = daemon.revert(write_id)

    assert answer.get("code") == "invalid_value", answer
    assert f"by write {row['id']}" in answer["error"], answer
    assert fake.deletes() == sent


def test_an_append_whose_own_outcome_is_unknown_still_has_no_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    fake.fail(rf"^/v1/blocks/{P1}/children$", 502, 1, method="PATCH", applied=True,
              then=lambda: break_reads(daemon, fake, r"^/v1/blocks/", "stops"))
    lost = _append(daemon, "x\n")
    assert lost.get("code") == "outcome_unknown", lost
    _going_on(daemon, fake)

    answer = daemon.revert(lost["write_id"])

    assert answer.get("code") == "invalid_value" and "unknown" in answer["error"], answer
    assert fake.deletes() == []


# -- the revert of a delete_blocks ---------------------------------------------------


def _deleted(daemon: Daemon, fake: FakeNotion) -> tuple[int, list[str], str]:
    """The last three blocks of a body of five to the trash: the write id, the
    blocks, the body before as markdown."""
    _inner, blocks = _body(fake)
    before = daemon.read_ok()["markdown"]
    gone = [b["id"] for b in blocks[2:]]
    done = _delete(daemon, gone)
    assert done["ok"] is True, done
    return done["write_id"], gone, before


def _undelete_stopped(daemon: Daemon, fake: FakeNotion,
                      landed: bool) -> tuple[int, list[str], str, dict]:
    write_id, gone, before = _deleted(daemon, fake)
    _stopped_at(daemon, fake, "PATCH", gone[1], landed)
    row = _unknown(daemon, daemon.revert(write_id))
    _going_on(daemon, fake)
    return write_id, gone, before, row


@LANDS
def test_the_revert_of_a_delete_after_one_unknown_with_its_body_unread_goes_on(
    daemon: Daemon, fake: FakeNotion, landed: bool
) -> None:
    write_id, gone, before, row = _undelete_stopped(daemon, fake, landed)
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert daemon.read_ok()["markdown"] == before
    # The block out of the trash is not sent again; one still in it is, once.
    assert _restores(fake) == ([gone[0], gone[1], gone[2]] if landed
                               else [gone[0], gone[1], gone[1], gone[2]])
    assert _row(daemon, row["id"])["state"] == "unknown"
    assert _row(daemon, answer["write_id"])["state"] == "done"


@LANDS
def test_the_revert_of_a_delete_after_one_unknown_meets_a_body_changed_since(
    daemon: Daemon, fake: FakeNotion, landed: bool
) -> None:
    write_id, gone, _before, _row_before = _undelete_stopped(daemon, fake, landed)
    daemon.client.delete_block(fake.block_ids(P1)[0])  # someone takes p0 away
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    assert answer.get("code") == "version_conflict", answer
    assert all(block_id in answer["error"] for block_id in (gone[2:] if landed else gone[1:])), answer
    assert [m for m, _p in daemon.since_mark() if m != "GET"] == []


def test_the_revert_of_a_delete_after_one_unknown_whose_body_cannot_be_read_fails(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, _gone, before, _row_before = _undelete_stopped(daemon, fake, landed=True)
    fake.fail(r"^/v1/blocks/", 400, 1, method="GET")
    daemon.mark = len(fake.requests)

    failed = daemon.revert(write_id)

    assert failed.get("code") == "notion_error", failed
    assert _row(daemon, failed["write_id"])["state"] == "failed"
    assert [m for m, _p in daemon.since_mark() if m != "GET"] == []

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert daemon.read_ok()["markdown"] == before


def test_the_revert_of_a_delete_whose_blocks_back_are_not_the_first_to_restore_is_a_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The third block is out of the trash, the second not: brought back now, the
    second would stand after the third."""
    write_id, gone, _before, _row_before = _undelete_stopped(daemon, fake, landed=False)
    daemon.client.update_block(gone[2], {"in_trash": False})
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    assert answer.get("code") == "version_conflict", answer
    assert [m for m, _p in daemon.since_mark() if m != "GET"] == []


def test_the_revert_of_a_delete_whose_blocks_back_stand_out_of_order_is_a_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The first two blocks are out of the trash, the first after the second."""
    write_id, gone, _before, _row_before = _undelete_stopped(daemon, fake, landed=True)
    daemon.client.delete_block(gone[0])
    daemon.client.update_block(gone[0], {"in_trash": False})
    assert fake.block_ids(P1)[-2:] == [gone[1], gone[0]]
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    assert answer.get("code") == "version_conflict", answer
    assert [m for m, _p in daemon.since_mark() if m != "GET"] == []


def _nested_stopped(daemon: Daemon, fake: FakeNotion,
                    landed: bool) -> tuple[int, list[str], str, str]:
    """The last two children of a block to the trash, and a revert of it stopped
    at the second: the write id, the children, the block, the body before."""
    children = [block("bulleted_list_item", name) for name in ("c0", "c1", "c2")]
    outer = block("bulleted_list_item", "outer", children=children)
    _put(fake, P1, [block("paragraph", "p0"), outer])
    before = daemon.read_ok()["markdown"]
    gone = [children[1]["id"], children[2]["id"]]
    done = _delete(daemon, gone)
    assert done["ok"] is True and done["revertible"] is True, done
    _stopped_at(daemon, fake, "PATCH", gone[1], landed)
    _unknown(daemon, daemon.revert(done["write_id"]))
    _going_on(daemon, fake)
    return done["write_id"], gone, outer["id"], before


@LANDS
def test_the_revert_of_a_delete_below_the_top_level_after_one_unknown_goes_on(
    daemon: Daemon, fake: FakeNotion, landed: bool
) -> None:
    write_id, gone, _outer, before = _nested_stopped(daemon, fake, landed)

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert daemon.read_ok()["markdown"] == before
    assert _restores(fake) == ([gone[0], gone[1]] if landed
                               else [gone[0], gone[1], gone[1]])


def test_the_revert_of_a_delete_whose_child_back_is_not_at_the_end_of_its_parent_is_a_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Both children are out of the trash, the first after the second."""
    write_id, gone, outer, _before = _nested_stopped(daemon, fake, landed=True)
    daemon.client.delete_block(gone[0])
    daemon.client.update_block(gone[0], {"in_trash": False})
    assert fake.block_ids(outer)[-2:] == [gone[1], gone[0]]
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    assert answer.get("code") == "version_conflict", answer
    assert [m for m, _p in daemon.since_mark() if m != "GET"] == []


def test_a_delete_whose_own_outcome_is_unknown_still_has_no_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _inner, blocks = _body(fake)
    fake.fail(rf"^/v1/blocks/{blocks[4]['id']}$", 502, 1, method="DELETE", applied=True,
              then=lambda: break_reads(daemon, fake, r"^/v1/blocks/", "stops"))
    lost = _delete(daemon, [blocks[4]["id"]])
    assert lost.get("code") == "outcome_unknown", lost
    _going_on(daemon, fake)

    answer = daemon.revert(lost["write_id"])

    assert answer.get("code") == "invalid_value" and "unknown" in answer["error"], answer
    assert _restores(fake) == []
