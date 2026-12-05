"""`delete_blocks`: blocks of a page's body, at any depth, sent to Notion's
trash by `DELETE /v1/blocks/{id}`, their children with them, in one call and
one row of the journal, against the `body_version` the caller read; its revert
takes them out of the trash (`PATCH /v1/blocks/{id} {"in_trash": false}`).
Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json

import pytest
from fake_notion import FakeNotion
from test_append_body import priced
from test_body import block
from test_read_body import _put
from test_write_daemon import (  # noqa: F401 - fixtures
    P1,
    P2,
    Daemon,
    daemon,
    fake,
    short_dir,
)


def _read(daemon: Daemon) -> dict:  # noqa: F811
    answer = daemon.call(op="read_body", page_id=P1)
    assert answer["ok"] is True, answer
    return answer


def _delete(daemon: Daemon, block_ids: object, **extra: object) -> dict:  # noqa: F811
    if "expected_body_version" not in extra:
        extra["expected_body_version"] = _read(daemon)["body_version"]
    extra.setdefault("profile", "editor")
    return daemon.call(op="delete_blocks", page_id=P1, block_ids=block_ids, **extra)


def _row(daemon: Daemon, op: str = "delete_blocks") -> dict:  # noqa: F811
    rows = [r for r in daemon.writes() if r["op"] == op]
    assert len(rows) == 1, rows
    return rows[0]


def _restores(fake: FakeNotion) -> list[str]:  # noqa: F811
    return [block_id for block_id, sent in fake.block_updates() if sent == {"in_trash": False}]


def _body(fake: FakeNotion) -> tuple[dict, list[dict]]:  # noqa: F811
    """A body of five blocks at the top level, the second with children."""
    inner = block("bulleted_list_item", "inner")
    blocks = [block("paragraph", "p0"),
              block("bulleted_list_item", "item", children=[inner]),
              block("paragraph", "p2"), block("paragraph", "p3"), block("paragraph", "p4")]
    _put(fake, P1, blocks)
    return inner, blocks


# -- (f) k blocks to the trash, and back --------------------------------------------


def test_the_blocks_go_to_the_trash_and_the_revert_brings_them_back(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _inner, blocks = _body(fake)
    before = _read(daemon)
    gone = [blocks[1]["id"], blocks[3]["id"]]

    answer = _delete(daemon, gone)

    after = _read(daemon)
    assert after["markdown"] == "p0\n\np2\n\np4\n"
    assert answer == {"ok": True, "write_id": answer["write_id"], "trashed": 2,
                      "body_version": after["body_version"]}
    assert fake.deletes() == gone
    row = _row(daemon)
    assert row["state"] == "done" and row["target_id"] == P1
    assert json.loads(row["after_json"]) == {"trashed_ids": gone, "left": []}
    assert json.loads(row["before_json"]) == before["markdown"]

    undone = daemon.call(op="revert", profile="editor", write_id=answer["write_id"])

    assert undone["ok"] is True, undone
    restored = _read(daemon)
    assert restored["markdown"] == before["markdown"]
    assert restored["body_version"] == before["body_version"] == undone["body_version"]
    assert _restores(fake) == gone
    assert _row(daemon, "revert")["reverts"] == answer["write_id"]


def test_a_block_below_the_top_level_goes_alone(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    inner, _blocks = _body(fake)

    answer = _delete(daemon, [inner["id"]])

    assert answer["ok"] is True, answer
    assert _read(daemon)["markdown"] == "p0\n\n- item\n\np2\n\np3\n\np4\n"


def test_a_dry_run_sends_nothing(daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    _inner, blocks = _body(fake)

    answer = _delete(daemon, [blocks[0]["id"]], dry_run=True)

    assert answer == {"ok": True, "dry_run": True, "write_id": answer["write_id"],
                      "trash": 1}, answer
    assert fake.deletes() == []


def test_a_lost_answer_to_a_trash_that_landed_is_not_sent_again(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _inner, blocks = _body(fake)
    fake.fail(rf"^/v1/blocks/{blocks[0]['id']}$", 502, 1, method="DELETE", applied=True)

    answer = _delete(daemon, [blocks[0]["id"]])

    assert answer["ok"] is True, answer
    assert fake.deletes() == [blocks[0]["id"]]


def test_a_lost_answer_to_a_restore_that_landed_is_done(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _inner, blocks = _body(fake)
    before = _read(daemon)["markdown"]
    done = _delete(daemon, [blocks[2]["id"]])
    fake.fail(rf"^/v1/blocks/{blocks[2]['id']}$", 502, 1, method="PATCH", applied=True)

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert _restores(fake) == [blocks[2]["id"]]
    assert _read(daemon)["markdown"] == before


def test_a_lost_answer_to_a_restore_that_did_not_land_is_sent_once_more(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _inner, blocks = _body(fake)
    before = _read(daemon)["markdown"]
    done = _delete(daemon, [blocks[2]["id"]])
    fake.fail(rf"^/v1/blocks/{blocks[2]['id']}$", 502, 1, method="PATCH")

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert _restores(fake) == [blocks[2]["id"]] * 2
    assert _read(daemon)["markdown"] == before
    assert _row(daemon, "revert")["state"] == "done"


def test_a_restore_whose_answer_is_lost_twice_is_unknown(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _inner, blocks = _body(fake)
    done = _delete(daemon, [blocks[2]["id"]])
    fake.fail(rf"^/v1/blocks/{blocks[2]['id']}$", 502, 2, method="PATCH")

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["code"] == "outcome_unknown", answer
    assert _restores(fake) == [blocks[2]["id"]] * 2
    assert _row(daemon, "revert")["state"] == "unknown"


def test_a_delete_reverted_whole_says_to_delete_the_blocks_again_not_to_revert(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _inner, blocks = _body(fake)
    done = _delete(daemon, [blocks[2]["id"]])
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
    daemon: Daemon, fake: FakeNotion, ids: object, says: str  # noqa: F811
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
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _inner, blocks = _body(fake)
    version = _read(daemon)["body_version"]
    _put(fake, P1, [*blocks, block("paragraph", "someone else's")])

    answer = _delete(daemon, [blocks[0]["id"]], expected_body_version=version)

    assert answer["code"] == "version_conflict", answer
    assert fake.deletes() == []


# -- (g) a failure in the middle -----------------------------------------------------


def test_a_failure_in_the_middle_keeps_what_is_left_and_the_revert_restores_what_went(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _inner, blocks = _body(fake)
    before = _read(daemon)
    ids = [blocks[0]["id"], blocks[2]["id"], blocks[4]["id"]]
    fake.fail(rf"^/v1/blocks/{ids[1]}$", 400, 1, method="DELETE", code="validation_error")
    version = before["body_version"]

    answer = _delete(daemon, ids, expected_body_version=version)

    assert answer["code"] == "notion_error", answer
    assert ids[1] in answer["error"] and ids[2] in answer["error"], answer
    row = _row(daemon)
    assert row["state"] == "failed"
    assert json.loads(row["after_json"]) == {"trashed_ids": ids[:1], "left": ids[1:]}
    assert row["version_after"] == _read(daemon)["body_version"]
    # The same call again meets the body it changed.
    again = _delete(daemon, ids, expected_body_version=version)
    assert again["code"] == "version_conflict", again

    undone = daemon.call(op="revert", profile="editor", write_id=row["id"])

    assert undone["ok"] is True, undone
    assert _restores(fake) == ids[:1]
    assert _read(daemon)["markdown"] == before["markdown"]


def test_a_failure_in_the_middle_whose_body_after_is_not_known_is_not_reverted(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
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
    # Notion's trash gives a block back to no one by hand: the page's history does.
    assert "page history" in answer["error"] and "trash by hand" not in answer["error"]
    assert _restores(fake) == []


@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize("by", ["the delete again", "the failed revert"])
def test_a_revert_that_failed_part_way_is_taken_up_and_every_block_comes_back(
    daemon: Daemon, fake: FakeNotion, lost: bool, by: str  # noqa: F811
) -> None:
    _inner, blocks = _body(fake)
    before = _read(daemon)["markdown"]
    ids = [blocks[0]["id"], blocks[2]["id"], blocks[4]["id"]]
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
    assert _read(daemon)["markdown"] != before

    again = done["write_id"] if by == "the delete again" else restore["id"]
    undone = daemon.call(op="revert", profile="editor", write_id=again)

    assert undone["ok"] is True, undone
    assert undone["restored"] == 2, undone
    # Only what was left is sent: the block restored first is not sent again.
    assert _restores(fake) == [ids[0], *[ids[1]] * (3 if lost else 2), ids[2]]
    assert _read(daemon)["markdown"] == before
    rows = [r for r in daemon.writes() if r["op"] == "revert"]
    assert [r["reverts"] for r in rows] == [done["write_id"]] * 2
    # Once every block is back, a revert again sends nothing.
    for write_id in (done["write_id"], restore["id"], rows[-1]["id"]):
        sent = len(_restores(fake))
        refused = daemon.call(op="revert", profile="editor", write_id=write_id)
        assert refused["ok"] is False, refused
        assert len(_restores(fake)) == sent
        assert fake.deletes() == ids


def test_the_revert_of_a_restore_is_refused(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _inner, blocks = _body(fake)
    done = _delete(daemon, [blocks[0]["id"]])
    undone = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert undone["ok"] is True, undone

    answer = daemon.call(op="revert", profile="editor", write_id=undone["write_id"])

    assert answer["code"] == "invalid_value" and "delete_blocks" in answer["error"], answer
    assert fake.deletes() == [blocks[0]["id"]]


# -- (i) the budget of one call ---------------------------------------------------------


def test_more_trashes_than_one_call_holds_is_refused_before_the_first(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    blocks = [block("paragraph", f"p{n}") for n in range(12)]
    _put(fake, P1, blocks)
    version = _read(daemon)["body_version"]
    # Reading the body before and after, 2 requests each, and 12 trashes at 1 s.
    priced(monkeypatch, 15, get=1, delete=1)

    answer = _delete(daemon, [b["id"] for b in blocks], expected_body_version=version)

    assert answer["code"] == "body_too_large" and "12" in answer["error"], answer
    assert fake.deletes() == []
    fits = _delete(daemon, [b["id"] for b in blocks[:10]], expected_body_version=version)
    assert fits["ok"] is True, fits


# -- (j) the profile ----------------------------------------------------------------------


def test_a_profile_without_write_on_the_collection_is_forbidden(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _inner, blocks = _body(fake)

    answer = _delete(daemon, [blocks[0]["id"]], profile="bystander")

    assert answer["code"] == "forbidden", answer
    assert fake.deletes() == []
