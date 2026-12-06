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
from test_append_body import priced, stopped_revert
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

from trove.sync import body_read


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
    # The item's one child is read in one request when it comes back.
    assert json.loads(row["after_json"]) == {"trashed_ids": gone, "left": [],
                                             "reads": {gone[0]: 1}}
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


def test_a_revert_an_earlier_daemon_left_pending_before_its_first_request_holds_back_no_revert(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """Nothing of the delete came out of the trash under the stopped revert:
    its row ends failed, and the next revert brings every block back."""
    _inner, blocks = _body(fake)
    before = _read(daemon)["markdown"]
    gone = [blocks[1]["id"], blocks[3]["id"]]
    done = _delete(daemon, gone)
    assert done["ok"] is True, done
    stopped = stopped_revert(daemon, done["write_id"])

    undone = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert undone["ok"] is True and undone["restored"] == 2, undone
    assert _restores(fake) == gone
    assert _read(daemon)["markdown"] == before
    row = next(r for r in daemon.writes() if r["id"] == stopped)
    assert (row["state"], row["reason"], row["version_after"]) == ("failed", "not_landed", None)


def test_a_revert_an_earlier_daemon_left_pending_after_a_restore_is_refused(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """A block of the delete is in the body again under the stopped revert:
    the body may have moved, and the revert is refused as before."""
    _inner, blocks = _body(fake)
    gone = [blocks[0]["id"], blocks[2]["id"], blocks[4]["id"]]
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

    assert answer["code"] == "invalid_value", answer
    assert f"by write {failed['write_id']}" in answer["error"], answer
    # The first restored, the second's refused by Notion; none sent since.
    assert _restores(fake) == gone[:2]
    row = next(r for r in daemon.writes() if r["id"] == failed["write_id"])
    assert (row["state"], row["version_after"]) == ("unknown", "unknown")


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
    # Reading the body before, 2 requests, and 12 trashes at 1 s; no read after.
    priced(monkeypatch, 13, get=1, delete=1)

    answer = _delete(daemon, [b["id"] for b in blocks], expected_body_version=version)

    assert answer["code"] == "body_too_large" and "12" in answer["error"], answer
    assert fake.deletes() == []
    fits = _delete(daemon, [b["id"] for b in blocks[:10]], expected_body_version=version)
    assert fits["ok"] is True, fits


def _gets_after_the_last_delete(daemon: Daemon) -> list[str]:  # noqa: F811
    sent = daemon.since_mark()
    last = max(n for n, (method, _path) in enumerate(sent) if method == "DELETE")
    return [path for method, path in sent[last + 1:] if method == "GET"]


def test_a_delete_on_a_body_two_reads_of_which_pass_one_call_reads_none_after(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """Twenty items, each with a child: 22 requests to read. Read before and
    after, a DELETE does not fit 30 s; read only before, it does, and the
    version kept is the one read_body gives."""
    items = [block("bulleted_list_item", f"item {n}",
                   children=[block("bulleted_list_item", f"under {n}")]) for n in range(20)]
    _put(fake, P1, items)
    version = _read(daemon)["body_version"]
    priced(monkeypatch, 30)
    daemon.mark = len(fake.requests)

    answer = _delete(daemon, [items[3]["id"]], expected_body_version=version)

    assert answer["ok"] is True, answer
    assert _gets_after_the_last_delete(daemon) == []
    assert answer["body_version"] == _row(daemon)["version_after"] \
        == _read(daemon)["body_version"]


def test_a_delete_below_the_top_level_keeps_the_version_read_body_gives(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    kept, gone = block("bulleted_list_item", "kept"), block("bulleted_list_item", "gone")
    blocks = [block("paragraph", "p0"),
              block("bulleted_list_item", "item", children=[kept, gone])]
    _put(fake, P1, blocks)
    daemon.mark = len(fake.requests)

    answer = _delete(daemon, [gone["id"]])

    assert answer["ok"] is True, answer
    assert _gets_after_the_last_delete(daemon) == []
    assert _row(daemon)["version_after"] == _read(daemon)["body_version"]


def test_a_delete_of_the_last_child_of_a_block_reads_the_body_after(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """Whether Notion says the block has children once the last one is in the
    trash is not known here: the body after is read, not reckoned."""
    inner, _blocks = _body(fake)
    daemon.mark = len(fake.requests)

    answer = _delete(daemon, [inner["id"]])

    assert answer["ok"] is True, answer
    assert _gets_after_the_last_delete(daemon) != []
    assert _row(daemon)["version_after"] == _read(daemon)["body_version"]


def _deep(fake: FakeNotion) -> dict:  # noqa: F811
    """A body of two paragraphs and an item between them with three children,
    each with one of its own: reading the item's children takes 4 requests."""
    item = block("bulleted_list_item", "item", children=[
        block("bulleted_list_item", f"c{n}", children=[block("bulleted_list_item", f"g{n}")])
        for n in range(3)])
    _put(fake, P1, [block("paragraph", "p0"), item, block("paragraph", "p2")])
    return item


def test_a_delete_keeps_the_reads_of_the_children_of_each_block_it_trashes(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    item = _deep(fake)
    plain = fake.block_ids(P1)[0]

    done = _delete(daemon, [plain, item["id"]])

    assert done["ok"] is True, done
    assert json.loads(_row(daemon)["after_json"])["reads"] == {item["id"]: 4}


def test_the_revert_of_a_delete_counts_the_reads_of_the_children_it_brings_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    item = _deep(fake)
    done = _delete(daemon, [item["id"]])
    assert done["ok"] is True, done
    # Read before (2), one PATCH, read after (2, and 4 for the item's children):
    # 9 requests at 1 s. Without the children, 5.
    priced(monkeypatch, 8)

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["code"] == "body_too_large", answer
    assert _restores(fake) == []
    priced(monkeypatch, 9)
    undone = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert undone["ok"] is True, undone
    assert undone["body_version"] == _read(daemon)["body_version"]


def test_the_revert_of_a_delete_whose_body_after_takes_more_reads_than_a_call_is_refused(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch  # noqa: F811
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
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    item = _deep(fake)
    done = _delete(daemon, [item["id"]])
    row = _row(daemon)
    with daemon.conn:  # a row of a delete written before `reads` was kept
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?", (json.dumps(
            {"trashed_ids": [item["id"]], "left": []}), row["id"]))
    priced(monkeypatch, 5)

    undone = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert undone["ok"] is True, undone
    assert _restores(fake) == [item["id"]]


# -- (j) the profile ----------------------------------------------------------------------


def test_a_profile_without_write_on_the_collection_is_forbidden(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _inner, blocks = _body(fake)

    answer = _delete(daemon, [blocks[0]["id"]], profile="bystander")

    assert answer["code"] == "forbidden", answer
    assert fake.deletes() == []
