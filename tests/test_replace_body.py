"""`replace_body` through the sync daemon:
the markdown appended at the end, then each block of the top level before it
to the trash by `DELETE /v1/blocks/{id}`, its children with it.
Its revert writes the markdown before back at the end, at the version the
write left, then trashes the blocks before it (`test_revert_replace_in_parts`).
Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from support import aged
from test_append_body import priced
from test_body import block, other, text
from test_read_body import _put

from trove import body_search, db
from trove.settings import BodySettings
from trove.sync import bodies, body_queue, body_read, body_write, page_values

OLD = "old\n\n- item\n\n  - under\n"


def _old(fake: FakeNotion) -> list[dict]:
    blocks = [block("paragraph", "old"),
              block("bulleted_list_item", "item",
                    children=[block("bulleted_list_item", "under")])]
    _put(fake, P1, blocks)
    return blocks


def _replace(daemon: Daemon, markdown: str, **extra: object) -> dict:
    if "expected_body_version" not in extra:
        extra["expected_body_version"] = daemon.read_ok()["body_version"]
    return daemon.call(op="replace_body", profile="editor", page_id=P1, markdown=markdown,
                       **extra)


def _rows(daemon: Daemon) -> list[dict]:
    return [r for r in daemon.writes() if r["op"] in ("replace_body", "append_body", "revert")]


def test_the_new_body_is_written_and_the_old_blocks_go_to_the_trash(
    daemon: Daemon, fake: FakeNotion
) -> None:
    old = _old(fake)
    assert daemon.read_ok()["markdown"] == OLD

    answer = _replace(daemon, "new\n\n- x\n")

    after = daemon.read_ok()
    assert after["markdown"] == "new\n\n- x\n"
    assert answer == {"ok": True, "write_id": answer["write_id"], "written": 2,
                      "trashed": 2, "body_version": after["body_version"]}
    # The top level only: the item's child goes with it.
    assert fake.deletes() == [b["id"] for b in old]
    (append,) = fake.appends()
    assert append[1]["position"] == {"type": "end"}
    (row,) = _rows(daemon)
    assert json.loads(row["before_json"]) == OLD
    assert json.loads(row["after_json"]) == {"written": 2, "of": 2, "trashed": 2, "of_old": 2,
                                             "written_ids": fake.block_ids(P1)}
    assert row["version_after"] == after["body_version"]


def test_a_table_is_refused_by_its_line_and_the_body_stays(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _old(fake)

    answer = _replace(daemon, "new\n\n| a | b |\n| --- | --- |\n| 1 | 2 |\n")

    assert answer["code"] == "invalid_value", answer
    assert "line 3" in answer["error"] and "table" in answer["error"], answer
    assert fake.appends() == [] and fake.deletes() == []


def test_an_empty_markdown_empties_the_body(daemon: Daemon, fake: FakeNotion) -> None:
    _old(fake)

    answer = _replace(daemon, "")

    assert answer["ok"] is True and answer["written"] == 0, answer
    assert daemon.read_ok()["markdown"] == ""
    assert fake.appends() == []


def test_a_replace_of_an_empty_body_by_none_says_that_it_trashed_none(
    daemon: Daemon, fake: FakeNotion
) -> None:
    assert daemon.read_ok()["markdown"] == ""

    answer = _replace(daemon, "")

    assert answer["ok"] is True, answer
    assert (answer["written"], answer["trashed"]) == (0, 0), answer
    assert fake.appends() == [] and fake.deletes() == []


def test_a_replace_of_an_empty_body_by_text_says_that_it_trashed_none(
    daemon: Daemon, fake: FakeNotion
) -> None:
    assert daemon.read_ok()["markdown"] == ""

    answer = _replace(daemon, "new")

    assert answer["ok"] is True, answer
    assert (answer["written"], answer["trashed"]) == (1, 0), answer
    assert fake.deletes() == []


def test_a_body_markdown_does_not_carry_all_of_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "kept"), other("child_page", {"title": "Sub"})])

    answer = _replace(daemon, "new")

    assert answer["code"] == "invalid_value" and "append_body" in answer["error"], answer
    assert fake.appends() == [] and fake.deletes() == []


@pytest.mark.parametrize("kind", ["toggle", "callout"])
def test_a_body_read_body_renders_only_for_reading_is_refused(
    daemon: Daemon, fake: FakeNotion, kind: str
) -> None:
    _put(fake, P1, [block(kind, "shown", children=[block("paragraph", "inside")])])
    read = daemon.read_ok()
    assert "shown" in read["markdown"] and "inside" in read["markdown"]
    assert read["lossless"] is False

    answer = _replace(daemon, read["markdown"])

    assert answer["code"] == "invalid_value" and "append_body" in answer["error"], answer
    assert fake.appends() == [] and fake.deletes() == []


def test_a_body_changed_since_it_was_read_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = daemon.read_ok()["body_version"]
    _old(fake)

    answer = _replace(daemon, "new", expected_body_version=version)

    assert answer["code"] == "version_conflict", answer
    assert fake.appends() == [] and fake.deletes() == []


def test_replace_body_takes_no_position(daemon: Daemon, fake: FakeNotion) -> None:
    answer = _replace(daemon, "new", position="start")

    assert answer["code"] == "invalid_value" and "position" in answer["error"], answer


def test_a_page_in_the_trash_is_not_written(daemon: Daemon, fake: FakeNotion) -> None:
    version = daemon.read_ok()["body_version"]
    assert daemon.call(op="trash_page", profile="wide", page_id=P1)["ok"] is True

    answer = _replace(daemon, "x", expected_body_version=version)

    assert answer["code"] == "body_not_kept" and "trash" in answer["error"], answer
    assert fake.appends() == [] and fake.deletes() == []


def test_a_dry_run_says_what_it_would_trash(daemon: Daemon, fake: FakeNotion) -> None:
    _old(fake)

    answer = _replace(daemon, "new", dry_run=True)

    assert list(answer) == ["ok", "dry_run", "write_id", "blocks", "trash", "notion_request"]
    assert answer["ok"] is True and answer["trash"] == 2 and answer["blocks"] == 1, answer
    assert fake.appends() == [] and fake.deletes() == []


# -- revert -----------------------------------------------------------------------


def test_the_revert_of_a_replace_writes_the_body_back_and_its_revert_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _old(fake)
    done = _replace(daemon, "new")

    back = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert back["ok"] is True, back
    assert daemon.read_ok()["markdown"] == OLD
    rows = _rows(daemon)
    assert rows[0]["reverted_by"] == rows[1]["id"]
    assert json.loads(rows[1]["before_json"]) == "new\n"
    again = daemon.call(op="revert", profile="editor", write_id=back["write_id"])
    assert again["ok"] is True, again
    assert daemon.read_ok()["markdown"] == "new\n"


def test_a_revert_after_the_body_changed_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _old(fake)
    done = _replace(daemon, "new")
    later = daemon.call(op="append_body", profile="editor", page_id=P1, markdown="later",
                        expected_body_version=daemon.read_ok()["body_version"])
    assert later["ok"] is True, later

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["code"] == "version_conflict", answer
    assert daemon.read_ok()["markdown"] == "new\n\nlater\n"


def test_a_body_write_that_failed_part_way_is_reverted_by_its_version_after(
    daemon: Daemon, fake: FakeNotion
) -> None:
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[1]['id']}$", 400, 1, method="DELETE")
    failed = _replace(daemon, "new")
    assert failed["code"] == "partial_write", failed

    back = daemon.call(op="revert", profile="editor", write_id=failed["write_id"])

    assert back["ok"] is True, back
    assert daemon.read_ok()["markdown"] == OLD


def test_a_body_emptied_that_failed_among_its_trashes_is_reverted_by_its_version_after(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """No block written: the row says that it landed by the trash alone."""
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[1]['id']}$", 400, 1, method="DELETE")
    failed = _replace(daemon, "")
    assert failed["code"] == "partial_write", failed
    (row,) = _rows(daemon)
    assert json.loads(row["after_json"]) == {"written": 0, "of": 0, "trashed": 1, "of_old": 2}
    assert daemon.read_ok()["markdown"] == "- item\n\n  - under\n"

    back = daemon.call(op="revert", profile="editor", write_id=failed["write_id"])

    assert back["ok"] is True, back
    assert daemon.read_ok()["markdown"] == OLD


def test_a_revert_that_failed_part_way_is_reverted_to_the_body_before_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    # The revert of a replace appends the old body, then fails to trash the new
    # one; its own revert finds what it carried out by `reverts`.
    _old(fake)
    done = _replace(daemon, "new")
    new_block = fake.block_ids(P1)[0]
    fake.fail(f"/v1/blocks/{new_block}$", 400, 1, method="DELETE")
    failed = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert failed["code"] == "partial_write", failed
    assert daemon.read_ok()["markdown"] == "new\n\n" + OLD

    back = daemon.call(op="revert", profile="editor", write_id=failed["write_id"])

    assert back["ok"] is True, back
    assert daemon.read_ok()["markdown"] == "new\n"
    rows = _rows(daemon)
    assert [r["reverts"] for r in rows] == [None, rows[0]["id"], rows[1]["id"]]


def test_a_revert_done_before_reverts_was_kept_is_found_by_reverted_by(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _old(fake)
    done = _replace(daemon, "new")
    back = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    # A row of schema 5: no `reverts`; its link is the reverted row's `reverted_by`.
    daemon.conn.execute("UPDATE writes SET reverts = NULL WHERE id = ?", (back["write_id"],))
    daemon.conn.commit()

    again = daemon.call(op="revert", profile="editor", write_id=back["write_id"])

    assert again["ok"] is True, again
    assert daemon.read_ok()["markdown"] == "new\n"


def test_a_body_write_that_failed_part_way_its_body_not_read_then_an_edit_says_how_to_undo_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[1]['id']}$", 400, 1, method="DELETE")
    fake.fail(f"/v1/blocks/{P1}/children", 500, 99, method="GET", after=2)
    failed = _replace(daemon, "new")
    assert _rows(daemon)[0]["version_after"] == "unknown", failed
    fake.clear_failures()
    fake.put_children(P1, [*fake._children[P1], block("paragraph", "mine")])

    answer = daemon.call(op="revert", profile="editor", write_id=failed["write_id"])

    assert answer["code"] == "version_conflict", answer
    assert f"the body is not the one write {failed['write_id']} left" in answer["error"]
    assert f"the body before is in 'before' of write {failed['write_id']}" in answer["error"]


def test_a_body_write_that_failed_part_way_its_body_not_read_then_is_reverted(
    daemon: Daemon, fake: FakeNotion
) -> None:
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[1]['id']}$", 400, 1, method="DELETE")
    fake.fail(f"/v1/blocks/{P1}/children", 500, 99, method="GET", after=2)
    failed = _replace(daemon, "new")
    fake.clear_failures()

    answer = daemon.call(op="revert", profile="editor", write_id=failed["write_id"])

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == OLD


def test_a_body_write_that_failed_before_it_wrote_has_nothing_to_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _old(fake)
    fake.fail(f"/v1/blocks/{P1}/children", 400, 1, method="PATCH")
    failed = _replace(daemon, "new")
    assert failed["code"] == "notion_error", failed

    answer = daemon.call(op="revert", profile="editor", write_id=failed["write_id"])

    assert answer["code"] == "invalid_value" and "nothing to revert" in answer["error"], answer


def test_a_revert_needs_write_on_the_collection(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _old(fake)
    done = _replace(daemon, "new")

    answer = daemon.call(op="revert", profile="bystander", write_id=done["write_id"])

    assert answer["code"] == "forbidden", answer


# -- a lost answer, a failure in the middle -----------------------------------------


def test_a_lost_answer_to_a_trash_that_landed_is_done_and_not_sent_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[0]['id']}$", 502, 1, method="DELETE", applied=True)

    answer = _replace(daemon, "new")

    assert answer["ok"] is True, answer
    assert fake.deletes() == [b["id"] for b in old]
    assert daemon.read_ok()["markdown"] == "new\n"


def test_a_lost_answer_to_a_trash_that_did_not_land_is_sent_once_more(
    daemon: Daemon, fake: FakeNotion
) -> None:
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[0]['id']}$", 502, 1, method="DELETE")

    answer = _replace(daemon, "new")

    assert answer["ok"] is True, answer
    assert fake.deletes() == [old[0]["id"], old[0]["id"], old[1]["id"]]
    assert daemon.read_ok()["markdown"] == "new\n"


def test_a_refused_trash_again_of_a_block_now_in_the_trash_is_done(
    daemon: Daemon, fake: FakeNotion
) -> None:
    # The read after the lost answer lagged; the DELETE once more meets the
    # block in the trash and is refused.
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[0]['id']}$", 502, 1, method="DELETE")
    fake.fail(f"/v1/blocks/{old[0]['id']}$", 400, 1, method="DELETE", applied=True)

    answer = _replace(daemon, "new")

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == "new\n"


def test_a_refused_trash_again_of_a_block_not_in_the_trash_is_unknown(
    daemon: Daemon, fake: FakeNotion
) -> None:
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[0]['id']}$", 502, 1, method="DELETE")
    fake.fail(f"/v1/blocks/{old[0]['id']}$", 400, 1, method="DELETE")

    answer = _replace(daemon, "new")

    assert answer["code"] == "outcome_unknown" and "HTTP 400" in answer["error"], answer
    assert "at least 0 of 2 old ones trashed" in answer["error"]


def test_a_lost_answer_and_a_failed_read_is_unknown(
    daemon: Daemon, fake: FakeNotion
) -> None:
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[0]['id']}$", 502, 1, method="DELETE", applied=True)
    fake.fail(f"/v1/blocks/{old[0]['id']}$", 500, 9, method="GET")

    answer = _replace(daemon, "new")

    assert answer["code"] == "outcome_unknown", answer
    assert "at least 1 of 1 blocks were written, at least 0 of 2 old ones" in answer["error"]
    assert _rows(daemon)[0]["state"] == "unknown"


def test_a_failure_while_trashing_says_how_far_it_went(
    daemon: Daemon, fake: FakeNotion
) -> None:
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[1]['id']}$", 400, 1, method="DELETE")

    answer = _replace(daemon, "new")

    assert answer["code"] == "partial_write", answer
    assert "1 of 1 blocks were written, 1 of 2 old ones trashed" in answer["error"]
    (row,) = _rows(daemon)
    assert row["state"] == "failed"
    assert json.loads(row["after_json"]) == {"written": 1, "of": 1, "trashed": 1, "of_old": 2,
                                             "written_ids": fake.block_ids(P1)[1:]}
    assert daemon.read_ok()["markdown"] == "- item\n\n  - under\n\nnew\n"
    # A refusal with no lost answer before it is not looked into.
    assert ("GET", f"/v1/blocks/{old[1]['id']}") not in [r[:2] for r in fake.requests]


def test_a_refusal_with_no_code_or_words_says_its_status_alone(
    daemon: Daemon, fake: FakeNotion
) -> None:
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[1]['id']}$", 400, 1, method="DELETE", raw=b"<html>no</html>")

    answer = _replace(daemon, "new")

    assert answer["error"].startswith("partial_write: HTTP 400; 1 of 1 blocks"), answer


@pytest.mark.parametrize(("budget", "lands"), [(8, False), (9, True)])
def test_a_replace_whose_requests_pass_one_call_is_refused_before_any_write(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    budget: int, lands: bool,
) -> None:
    # The read before: the page, its top level, the item's children (3); the page once more;
    # one append; two old blocks to the trash; the read after: the page, its top level (2).
    _old(fake)
    priced(monkeypatch, budget)

    answer = _replace(daemon, "a\n\nb\n")

    if lands:
        assert answer["ok"] is True, answer
        return
    assert answer["code"] == "body_too_large" and "9 requests" in answer["error"], answer
    # A replace is not told to append less, or that append_body refuses a piece.
    assert answer["error"].endswith("one call has 8 s; nothing was written"), answer
    assert (fake.appends(), fake.deletes()) == ([], [])


def test_a_replace_of_a_body_one_call_does_not_read_is_told_nothing_of_append_body(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _old(fake)
    version = daemon.read_ok()["body_version"]
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 1)  # the body takes three

    answer = _replace(daemon, "a\n", expected_body_version=version)

    assert answer["code"] == "body_too_large", answer
    assert answer["error"].endswith("no more is read at once"), answer
    assert "append_body refuses" not in answer["error"], answer
    assert (fake.appends(), fake.deletes()) == ([], [])


def test_a_replace_by_more_than_a_thousand_blocks_is_told_nothing_of_a_smaller_piece(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _old(fake)

    answer = _replace(daemon, "\n\n".join(f"p{n}" for n in range(1001)))

    assert answer["code"] == "body_too_large", answer
    assert answer["error"].endswith(
        "the markdown makes 1001 blocks; replace_body writes at most 1000 in one call"), answer
    assert (fake.appends(), fake.deletes()) == ([], [])


@pytest.mark.parametrize(("seconds", "lands"), [(16, False), (17, True)])
def test_a_replace_weighs_each_request_at_its_price(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    seconds: int, lands: bool,
) -> None:
    # The read before (3 GETs), the page once more, one PATCH, two DELETEs, the read after
    # (2 GETs): 9 requests, 6 + 3 + 2 * 4 = 17 s at a GET of 1 s, a PATCH of 3, a DELETE of 4.
    _old(fake)
    priced(monkeypatch, seconds, patch=3.0, delete=4.0)

    answer = _replace(daemon, "a\n\nb\n")

    if lands:
        assert answer["ok"] is True, answer
        return
    assert answer["code"] == "body_too_large", answer
    assert "9 requests" in answer["error"] and "17 s" in answer["error"], answer
    assert (fake.appends(), fake.deletes()) == ([], [])


def test_a_replace_of_140_blocks_by_one_passes_what_one_call_holds(
    daemon: Daemon, fake: FakeNotion
) -> None:
    # At the real prices: a DELETE costs about 0.7 s live, and 140 of them
    # do not fit in one call.
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(140)])

    answer = _replace(daemon, "new")

    assert answer["code"] == "body_too_large", answer
    assert (fake.appends(), fake.deletes()) == ([], [])


# -- a write that touches the body queues the sync's copy to be read anew -------------


def _kept(daemon: Daemon) -> None:
    """The sync keeps a body of P1, read and taken off its queue."""
    daemon.conn.execute(
        "INSERT INTO bodies(page_id, markdown, body_version, lossless, render_rev, "
        "page_edited_at, synced_at) VALUES (?, 'old', 'v0', 1, 1, "
        "'2026-01-01T00:00:00.000Z', '2026-01-01T00:00:00.000Z')", (P1,))


def _queued(daemon: Daemon) -> dict[str, dict]:
    return {r["page_id"]: dict(r) for r in daemon.conn.execute("SELECT * FROM body_queue")}


@pytest.mark.parametrize("op", ["replace_body", "append_body"])
def test_a_body_written_queues_the_kept_copy_to_be_read_first(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    _old(fake)
    _kept(daemon)

    answer = daemon.call(op=op, profile="editor", page_id=P1, markdown="new\n",
                         expected_body_version=daemon.read_ok()["body_version"])

    assert answer["ok"] is True, answer
    entry = _queued(daemon)[P1]
    assert (entry["reason"], entry["not_before"], entry["attempts"]) == ("refresh", None, 0)


def test_a_revert_of_a_body_queues_the_kept_copy_too(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _old(fake)
    write_id = _replace(daemon, "new\n")["write_id"]
    _kept(daemon)

    answer = daemon.call(op="revert", profile="editor", write_id=write_id)

    assert answer["ok"] is True, answer
    assert _queued(daemon)[P1]["reason"] == "refresh"


def test_a_template_applied_queues_the_kept_copy_too(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _kept(daemon)

    answer = daemon.call(op="apply_template", profile="editor", page_id=P1, template="default")

    assert answer["ok"] is True, answer
    assert _queued(daemon)[P1]["reason"] == "refresh"


def test_a_template_applied_again_has_the_whole_wait_anew(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _kept(daemon)
    for _ in range(2):
        answer = daemon.call(op="apply_template", profile="editor", page_id=P1,
                             template="default")
        assert answer["ok"] is True, answer

    first, second = (datetime.fromisoformat(row["finished_at"]) for row in daemon.writes())
    waits_till = datetime.fromisoformat(_queued(daemon)[P1]["not_before"])
    assert first < second and waits_till == second + timedelta(seconds=60)


def test_a_body_the_sync_does_not_keep_is_not_queued(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _old(fake)

    assert _replace(daemon, "new\n")["ok"] is True

    assert _queued(daemon) == {}


def test_a_dry_run_queues_nothing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _old(fake)
    _kept(daemon)

    assert _replace(daemon, "new\n", dry_run=True)["dry_run"] is True

    assert _queued(daemon) == {}


@pytest.mark.parametrize(("reason", "attempts", "error"), [
    ("first", 2, "HTTP 404"), ("refresh", 2, "HTTP 404"), ("same_minute", 0, None)])
def test_a_body_queued_but_not_yet_read_is_queued_anew_at_once(
    daemon: Daemon, fake: FakeNotion, reason: str, attempts: int, error: str | None
) -> None:
    _old(fake)
    daemon.conn.execute(
        "INSERT INTO body_queue(page_id, reason, queued_at, not_before, attempts, last_error) "
        "VALUES (?, ?, '2026-01-01T00:00:00.000Z', '9999-01-01T00:00:00.000Z', ?, ?)",
        (P1, reason, attempts, error))

    assert _replace(daemon, "new\n")["ok"] is True

    entry = _queued(daemon)[P1]
    assert (entry["reason"], entry["not_before"], entry["attempts"], entry["last_error"]) == (
        "refresh", None, 0, None)


def test_a_write_that_fails_part_way_queues_the_kept_copy_too(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _old(fake)
    _kept(daemon)
    fake.fail(r"/v1/blocks/[^/]+$", 400, 1, method="DELETE")  # the first old block stays

    answer = _replace(daemon, "new\n")

    assert answer["ok"] is False, answer
    assert _queued(daemon)[P1]["reason"] == "refresh"


def test_a_template_whose_answer_was_lost_queues_the_kept_copy_too(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _kept(daemon)
    fake.fail(f"/v1/pages/{P1}$", 502, 1, method="PATCH", applied=True)

    answer = daemon.call(op="apply_template", profile="editor", page_id=P1, template="default")

    assert answer["ok"] is False and answer["code"] == "outcome_unknown", answer
    assert _queued(daemon)[P1]["reason"] == "refresh"


# -- a read of the sync that meets a body write is no copy of the body --------------


def _worker(daemon: Daemon) -> bodies.Worker:
    """The sync's reader of bodies beside the daemon's writes, as `trove-sync` has
    it: the same connection and client, the host's clock."""
    settings = replace(daemon.settings, bodies=BodySettings(enabled=True, rpm=6000))
    worker = aged(bodies.Worker(daemon.conn, daemon.client, settings, lambda: datetime.now(UTC)))
    worker.start()
    return worker


def _copy(daemon: Daemon) -> str | None:
    row = daemon.conn.execute("SELECT markdown FROM bodies WHERE page_id = ?", (P1,)).fetchone()
    return None if row is None else row[0]


def test_a_body_read_by_the_sync_half_way_through_a_replace_is_not_kept(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _old(fake)
    _kept(daemon)
    worker = _worker(daemon)
    # The index is whole before the call: the build of it waits for a call to end, and
    # here the round is in the call's own thread.
    while body_search.building(daemon.conn):
        worker.drain(0, threading.Event())
    real = body_write.Writer.trash_old

    def trash_old(self: body_write.Writer) -> None:
        # The new body appended, the old one not yet in the trash: the sync reads
        # the page now, the old body and the new one in it.
        worker.drain(60, threading.Event())
        real(self)

    monkeypatch.setattr(body_write.Writer, "trash_old", trash_old)

    answer = _replace(daemon, "new\n")

    assert answer["ok"] is True, answer
    assert _copy(daemon) == "old"  # the copy before, not the half
    assert _queued(daemon)[P1]["reason"] == "refresh"
    worker.drain(60, threading.Event())
    assert _copy(daemon) == "new\n"
    assert P1 not in _queued(daemon)


@pytest.mark.parametrize("attempts", [0, 2])
@pytest.mark.parametrize(
    "reason", ["first", "edited", "same_minute", "refresh", "sweep", "render"])
def test_a_body_whose_read_met_a_write_that_queued_nothing_is_read_after_a_minute(
    daemon: Daemon, fake: FakeNotion, reason: str, attempts: int
) -> None:
    """A write refused before its request, say. What the page is queued for stays."""
    _old(fake)
    _kept(daemon)
    ahead = [0.0]
    settings = replace(daemon.settings, bodies=BodySettings(enabled=True, rpm=6000))
    worker = aged(bodies.Worker(daemon.conn, daemon.client, settings,
                                lambda: datetime.now(UTC) + timedelta(seconds=ahead[0])))
    worker.start()
    with daemon.conn:
        daemon.conn.execute("DELETE FROM body_queue")
        daemon.conn.execute(
            "INSERT INTO body_queue(page_id, reason, queued_at, attempts) VALUES (?, ?, ?, ?)",
            (P1, reason, db.utc_now(), attempts))
        daemon.conn.execute(
            "INSERT INTO writes(created_at, op, target_kind, target_id, state) "
            "VALUES (?, 'replace_body', 'page', ?, 'pending')", (db.utc_now(), P1))

    worker.drain(60, threading.Event())

    entry = _queued(daemon)[P1]
    assert (entry["reason"], entry["attempts"]) == (reason, attempts)
    assert entry["not_before"] > db.stamp(datetime.now(UTC) + timedelta(seconds=50))
    assert _copy(daemon) == "old"
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = 'refused'")
    ahead[0] = 61
    worker.drain(60, threading.Event())
    assert _copy(daemon) == OLD and P1 not in _queued(daemon)


def test_a_body_read_by_the_sync_across_the_end_of_a_write_is_not_kept(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _old(fake)
    _kept(daemon)
    worker = _worker(daemon)
    with daemon.conn:
        body_queue.refresh(daemon.conn, P1, db.utc_now())
    real = body_read.Reader.page
    written: list[dict] = []
    sync_read = threading.get_ident()

    def page(self: body_read.Reader, block_id: str, cursor: str | None):
        answer = real(self, block_id, cursor)
        if threading.get_ident() == sync_read and not written:
            # The sync's read has its first answer; a whole replace lands before
            # its next request.
            written.append({})
            written[0] = _replace(daemon, "new\n")
        return answer

    monkeypatch.setattr(body_read.Reader, "page", page)
    kept: list[str | None] = []
    put = body_search.put

    def kept_put(conn: sqlite3.Connection, pid: str, text: str | None) -> None:
        if pid == P1:
            kept.append(text)
        put(conn, pid, text)

    monkeypatch.setattr(body_search, "put", kept_put)
    worker.drain(60, threading.Event())

    assert written[0]["ok"] is True, written
    # The read across the write was never the copy: it was dropped and read anew.
    assert kept == ["new\n"] and _copy(daemon) == "new\n"
    assert P1 not in _queued(daemon)


def test_a_write_left_pending_by_an_earlier_process_holds_no_body_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _old(fake)
    _kept(daemon)
    with daemon.conn:
        daemon.conn.execute(
            "INSERT INTO writes(created_at, op, target_kind, target_id, state) "
            "VALUES ('2026-01-01T00:00:00.000Z', 'replace_body', 'page', ?, 'pending')", (P1,))
        body_queue.refresh(daemon.conn, P1, db.utc_now())
    worker = _worker(daemon)

    worker.drain(60, threading.Event())

    assert _copy(daemon) == OLD
    assert P1 not in _queued(daemon)


def test_a_write_that_breaks_on_a_bug_ends_failed_and_holds_no_body_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _old(fake)
    _kept(daemon)
    worker = _worker(daemon)

    def broken(*_args: object, **_kwargs: object) -> None:
        raise TypeError("a bug of ours")

    # The check of the page's long lists, before the PATCH is sent.
    monkeypatch.setattr(page_values, "check_cut", broken)
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Amount": 42})

    assert answer["code"] == "internal_error", answer
    assert fake.patches() == []

    (row,) = [r for r in daemon.writes() if r["op"] == "update_page"]
    assert (row["state"], row["reason"]) == ("failed", "TypeError")
    with daemon.conn:
        body_queue.refresh(daemon.conn, P1, db.utc_now())
    worker.drain(60, threading.Event())
    assert _copy(daemon) == OLD


def test_a_template_applied_has_the_body_read_only_once_notion_had_time_to_fill_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _old(fake)
    _kept(daemon)
    ahead = [0.0]
    settings = replace(daemon.settings, bodies=BodySettings(enabled=True, rpm=6000))
    worker = aged(bodies.Worker(daemon.conn, daemon.client, settings,
                                lambda: datetime.now(UTC) + timedelta(seconds=ahead[0])))
    worker.start()

    answer = daemon.call(op="apply_template", profile="editor", page_id=P1, template="default")
    assert answer["ok"] is True, answer
    worker.drain(30, threading.Event())

    assert _copy(daemon) == "old"  # Notion fills the template after it answers
    assert _queued(daemon)[P1]["reason"] == "refresh"
    ahead[0] = 61
    worker.drain(30, threading.Event())
    assert _copy(daemon) == OLD
    assert P1 not in _queued(daemon)


@pytest.mark.parametrize("markdown", ["> - item\n", "> # head\n", "- >\n  > - item\n"],
                         ids=["item", "heading", "in an item"])
def test_a_quote_that_begins_with_a_block_under_it_is_reverted(
    daemon: Daemon, fake: FakeNotion, markdown: str
) -> None:
    """A quote with no text of its own: what stands under it is read back as it was."""
    _old(fake)
    done = _replace(daemon, markdown)
    read = daemon.read_ok()
    assert read["lossless"] is True, read

    back = daemon.revert(done["write_id"])
    again = daemon.revert(back["write_id"])

    assert back["ok"] is True, back
    assert again["ok"] is True, again
    assert daemon.read_ok()["body_version"] == read["body_version"]


def test_a_quote_that_begins_with_a_paragraph_under_it_is_not_written_over(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Its markdown would be read as the text of the quote."""
    _put(fake, P1, [block("quote", "", children=[block("paragraph", "under")])])
    assert daemon.read_ok()["lossless"] is False

    assert _replace(daemon, "new")["code"] == "invalid_value"
    assert daemon.sent() == []


def _of_runs(count: int) -> dict:
    """A paragraph of `count` texts, bold and plain in turn."""
    return block("paragraph", *(text(f"t{i}", bold=bool(i % 2)) for i in range(count)))


@pytest.mark.parametrize("old", [
    pytest.param(lambda: _of_runs(101), id="101 texts"),
    pytest.param(lambda: block("paragraph", "字" * 170_000), id="more than 500 KB"),
    pytest.param(lambda: block("code", "x" * 200_001, language="go", caption=[]), id="code"),
])
@pytest.mark.parametrize("op", ["replace_body", "update_block"])
def test_a_block_of_more_text_than_one_write_carries_is_not_written_over(
    daemon: Daemon, fake: FakeNotion, op: str, old: Callable[[], dict]
) -> None:
    """A person's block may hold more than a write does: its revert would be refused."""
    held = old()
    _put(fake, P1, [held])
    read = daemon.read_ok()
    assert read["lossless"] is False
    new = "```go\nnew\n```" if held["type"] == "code" else "new"

    answer = _replace(daemon, new) if op == "replace_body" else daemon.call(
        op=op, profile="editor", page_id=P1, block_id=held["id"], markdown=new,
        expected_body_version=read["body_version"])

    assert answer["code"] == "invalid_value", answer
    assert "more text in one block than one write carries" in answer["error"]
    assert daemon.sent() == []


@pytest.mark.parametrize("old", [
    pytest.param(lambda: _of_runs(100), id="100 texts"),
    pytest.param(lambda: block("paragraph", "x" * 200_000), id="200 000 signs"),
    pytest.param(lambda: block("paragraph", "\n".join(["x"] * 150)), id="150 lines"),
])
def test_a_block_of_as_much_text_as_one_write_carries_is_replaced_and_put_back(
    daemon: Daemon, fake: FakeNotion, old: Callable[[], dict]
) -> None:
    _put(fake, P1, [old()])
    read = daemon.read_ok()
    assert read["lossless"] is True

    done = _replace(daemon, "new")
    back = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert back["ok"] is True, back
    assert daemon.read_ok()["body_version"] == read["body_version"]
