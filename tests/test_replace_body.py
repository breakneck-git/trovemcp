"""`replace_body` through the sync daemon:
the markdown appended at the end, then each block of the top level before it
to the trash by `DELETE /v1/blocks/{id}`, its children with it.
Its revert, and that of `append_body`, is `replace_body` with the markdown
before, at the version the write left. Notion is the fake on 127.0.0.1; every
id and text is invented.
"""

from __future__ import annotations

import json

import pytest
from fake_notion import FakeNotion
from test_body import block, other
from test_read_body import _put
from test_write_daemon import (  # noqa: F401 - fixtures
    P1,
    Daemon,
    daemon,
    fake,
    short_dir,
)

from trove.sync import body_read

OLD = "old\n\n- item\n\n  - under\n"


def _old(fake: FakeNotion) -> list[dict]:  # noqa: F811
    blocks = [block("paragraph", "old"),
              block("bulleted_list_item", "item",
                    children=[block("bulleted_list_item", "under")])]
    _put(fake, P1, blocks)
    return blocks


def _read(daemon: Daemon) -> dict:  # noqa: F811
    answer = daemon.call(op="read_body", page_id=P1)
    assert answer["ok"] is True, answer
    return answer


def _replace(daemon: Daemon, markdown: str, **extra: object) -> dict:  # noqa: F811
    if "expected_body_version" not in extra:
        extra["expected_body_version"] = _read(daemon)["body_version"]
    return daemon.call(op="replace_body", profile="editor", page_id=P1, markdown=markdown,
                       **extra)


def _rows(daemon: Daemon) -> list[dict]:  # noqa: F811
    return [r for r in daemon.writes() if r["op"] in ("replace_body", "append_body", "revert")]


def test_the_new_body_is_written_and_the_old_blocks_go_to_the_trash(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    old = _old(fake)
    assert _read(daemon)["markdown"] == OLD

    answer = _replace(daemon, "new\n\n- x\n")

    after = _read(daemon)
    assert after["markdown"] == "new\n\n- x\n"
    assert answer == {"ok": True, "write_id": answer["write_id"], "written": 2,
                      "trashed": 2, "body_version": after["body_version"]}
    # The top level only: the item's child goes with it.
    assert fake.deletes() == [b["id"] for b in old]
    (append,) = fake.appends()
    assert append[1]["position"] == {"type": "end"}
    (row,) = _rows(daemon)
    assert json.loads(row["before_json"]) == OLD
    assert json.loads(row["after_json"]) == {"written": 2, "of": 2, "trashed": 2, "of_old": 2}
    assert row["version_after"] == after["body_version"]


def test_an_empty_markdown_empties_the_body(daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    _old(fake)

    answer = _replace(daemon, "")

    assert answer["ok"] is True and answer["written"] == 0, answer
    assert _read(daemon)["markdown"] == ""
    assert fake.appends() == []


def test_a_body_markdown_does_not_carry_all_of_is_refused(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _put(fake, P1, [block("paragraph", "kept"), other("child_page", {"title": "Sub"})])

    answer = _replace(daemon, "new")

    assert answer["code"] == "invalid_value" and "append_body" in answer["error"], answer
    assert fake.appends() == [] and fake.deletes() == []


@pytest.mark.parametrize("kind", ["toggle", "callout"])
def test_a_body_read_body_renders_only_for_reading_is_refused(
    daemon: Daemon, fake: FakeNotion, kind: str  # noqa: F811
) -> None:
    _put(fake, P1, [block(kind, "shown", children=[block("paragraph", "inside")])])
    read = _read(daemon)
    assert "shown" in read["markdown"] and "inside" in read["markdown"]
    assert read["lossless"] is False

    answer = _replace(daemon, read["markdown"])

    assert answer["code"] == "invalid_value" and "append_body" in answer["error"], answer
    assert fake.appends() == [] and fake.deletes() == []


def test_a_body_changed_since_it_was_read_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    version = _read(daemon)["body_version"]
    _old(fake)

    answer = _replace(daemon, "new", expected_body_version=version)

    assert answer["code"] == "version_conflict", answer
    assert fake.appends() == [] and fake.deletes() == []


def test_replace_body_takes_no_position(daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    answer = _replace(daemon, "new", position="start")

    assert answer["code"] == "invalid_value" and "position" in answer["error"], answer


def test_a_page_in_the_trash_is_not_written(daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    version = _read(daemon)["body_version"]
    assert daemon.call(op="trash_page", profile="wide", page_id=P1)["ok"] is True

    answer = _replace(daemon, "x", expected_body_version=version)

    assert answer["code"] == "unknown_collection", answer
    assert fake.appends() == [] and fake.deletes() == []


def test_a_dry_run_says_what_it_would_trash(daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    _old(fake)

    answer = _replace(daemon, "new", dry_run=True)

    assert answer["ok"] is True and answer["trash"] == 2 and answer["blocks"] == 1, answer
    assert fake.appends() == [] and fake.deletes() == []


# -- revert -----------------------------------------------------------------------


def test_the_revert_of_a_replace_writes_the_body_back_and_its_revert_again(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _old(fake)
    done = _replace(daemon, "new")

    back = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert back["ok"] is True, back
    assert _read(daemon)["markdown"] == OLD
    rows = _rows(daemon)
    assert rows[0]["reverted_by"] == rows[1]["id"]
    assert json.loads(rows[1]["before_json"]) == "new\n"
    again = daemon.call(op="revert", profile="editor", write_id=back["write_id"])
    assert again["ok"] is True, again
    assert _read(daemon)["markdown"] == "new\n"


def test_a_revert_after_the_body_changed_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _old(fake)
    done = _replace(daemon, "new")
    later = daemon.call(op="append_body", profile="editor", page_id=P1, markdown="later",
                        expected_body_version=_read(daemon)["body_version"])
    assert later["ok"] is True, later

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["code"] == "version_conflict", answer
    assert _read(daemon)["markdown"] == "new\n\nlater\n"


def test_a_body_write_that_failed_part_way_is_reverted_by_its_version_after(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[1]['id']}$", 400, 1, method="DELETE")
    failed = _replace(daemon, "new")
    assert failed["code"] == "notion_error", failed

    back = daemon.call(op="revert", profile="editor", write_id=failed["write_id"])

    assert back["ok"] is True, back
    assert _read(daemon)["markdown"] == OLD


def test_a_revert_that_failed_part_way_is_reverted_to_the_body_before_it(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    # The revert of a replace appends the old body, then fails to trash the new
    # one; its own revert finds what it carried out by `reverts`.
    _old(fake)
    done = _replace(daemon, "new")
    new_block = fake.block_ids(P1)[0]
    fake.fail(f"/v1/blocks/{new_block}$", 400, 1, method="DELETE")
    failed = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert failed["code"] == "notion_error", failed
    assert _read(daemon)["markdown"] == "new\n\n" + OLD

    back = daemon.call(op="revert", profile="editor", write_id=failed["write_id"])

    assert back["ok"] is True, back
    assert _read(daemon)["markdown"] == "new\n"
    rows = _rows(daemon)
    assert [r["reverts"] for r in rows] == [None, rows[0]["id"], rows[1]["id"]]


def test_a_revert_done_before_reverts_was_kept_is_found_by_reverted_by(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _old(fake)
    done = _replace(daemon, "new")
    back = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    # A row of schema 5: no `reverts`; its link is the reverted row's `reverted_by`.
    daemon.conn.execute("UPDATE writes SET reverts = NULL WHERE id = ?", (back["write_id"],))
    daemon.conn.commit()

    again = daemon.call(op="revert", profile="editor", write_id=back["write_id"])

    assert again["ok"] is True, again
    assert _read(daemon)["markdown"] == "new\n"


def test_a_body_write_that_failed_part_way_and_left_no_version_says_how_to_undo_it(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[1]['id']}$", 400, 1, method="DELETE")
    fake.fail(f"/v1/blocks/{P1}/children", 500, 99, method="GET", after=2)
    failed = _replace(daemon, "new")
    assert _rows(daemon)[0]["version_after"] == "unknown", failed
    fake.clear_failures()

    answer = daemon.call(op="revert", profile="editor", write_id=failed["write_id"])

    assert answer["code"] == "invalid_value", answer
    assert "partly written: read_body, then replace_body with this row's before_json" \
        in answer["error"]


def test_a_body_write_that_failed_before_it_wrote_has_nothing_to_revert(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _old(fake)
    fake.fail(f"/v1/blocks/{P1}/children", 400, 1, method="PATCH")
    failed = _replace(daemon, "new")
    assert failed["code"] == "notion_error", failed

    answer = daemon.call(op="revert", profile="editor", write_id=failed["write_id"])

    assert answer["code"] == "invalid_value" and "nothing to revert" in answer["error"], answer


def test_a_revert_needs_write_on_the_collection(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _old(fake)
    done = _replace(daemon, "new")

    answer = daemon.call(op="revert", profile="bystander", write_id=done["write_id"])

    assert answer["code"] == "forbidden", answer


# -- a lost answer, a failure in the middle -----------------------------------------


def test_a_lost_answer_to_a_trash_that_landed_is_done_and_not_sent_again(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[0]['id']}$", 502, 1, method="DELETE", applied=True)

    answer = _replace(daemon, "new")

    assert answer["ok"] is True, answer
    assert fake.deletes() == [b["id"] for b in old]
    assert _read(daemon)["markdown"] == "new\n"


def test_a_lost_answer_to_a_trash_that_did_not_land_is_sent_once_more(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[0]['id']}$", 502, 1, method="DELETE")

    answer = _replace(daemon, "new")

    assert answer["ok"] is True, answer
    assert fake.deletes() == [old[0]["id"], old[0]["id"], old[1]["id"]]
    assert _read(daemon)["markdown"] == "new\n"


def test_a_refused_trash_again_of_a_block_now_in_the_trash_is_done(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    # The read after the lost answer lagged; the DELETE once more meets the
    # block in the trash and is refused.
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[0]['id']}$", 502, 1, method="DELETE")
    fake.fail(f"/v1/blocks/{old[0]['id']}$", 400, 1, method="DELETE", applied=True)

    answer = _replace(daemon, "new")

    assert answer["ok"] is True, answer
    assert _read(daemon)["markdown"] == "new\n"


def test_a_refused_trash_again_of_a_block_not_in_the_trash_fails(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[0]['id']}$", 502, 1, method="DELETE")
    fake.fail(f"/v1/blocks/{old[0]['id']}$", 400, 1, method="DELETE")

    answer = _replace(daemon, "new")

    assert answer["code"] == "notion_error" and "HTTP 400" in answer["error"], answer
    assert "0 of 2 old ones trashed" in answer["error"]


def test_a_lost_answer_and_a_failed_read_is_unknown(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[0]['id']}$", 502, 1, method="DELETE", applied=True)
    fake.fail(f"/v1/blocks/{old[0]['id']}$", 500, 9, method="GET")

    answer = _replace(daemon, "new")

    assert answer["code"] == "outcome_unknown", answer
    assert "at least 1 of 1 blocks were written, at least 0 of 2 old ones" in answer["error"]
    assert _rows(daemon)[0]["state"] == "unknown"


def test_a_failure_while_trashing_says_how_far_it_went(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[1]['id']}$", 400, 1, method="DELETE")

    answer = _replace(daemon, "new")

    assert answer["code"] == "notion_error", answer
    assert "1 of 1 blocks were written, 1 of 2 old ones trashed" in answer["error"]
    (row,) = _rows(daemon)
    assert row["state"] == "failed"
    assert json.loads(row["after_json"]) == {"written": 1, "of": 1, "trashed": 1, "of_old": 2}
    assert _read(daemon)["markdown"] == "- item\n\n  - under\n\nnew\n"
    # A refusal with no lost answer before it is not looked into.
    assert ("GET", f"/v1/blocks/{old[1]['id']}") not in [r[:2] for r in fake.requests]


def test_a_refusal_with_no_code_or_words_says_its_status_alone(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    old = _old(fake)
    fake.fail(f"/v1/blocks/{old[1]['id']}$", 400, 1, method="DELETE", raw=b"<html>no</html>")

    answer = _replace(daemon, "new")

    assert answer["error"].startswith("notion_error: HTTP 400; 1 of 1 blocks"), answer


@pytest.mark.parametrize(("budget", "lands"), [(7, False), (8, True)])
def test_a_replace_whose_requests_pass_one_call_is_refused_before_any_write(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    budget: int, lands: bool,
) -> None:
    # The read before: the page, its top level, the item's children (3); one
    # append; two old blocks to the trash; the read after: the page, its top level (2).
    _old(fake)
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", budget)

    answer = _replace(daemon, "a\n\nb\n")

    if lands:
        assert answer["ok"] is True, answer
        return
    assert answer["code"] == "body_too_large" and "8 requests" in answer["error"], answer
    assert (fake.appends(), fake.deletes()) == ([], [])


def test_a_replace_counts_only_the_new_body_against_what_read_body_reads(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    # The old blocks go to the trash: three of them and two new ones fit in 3.
    _old(fake)
    monkeypatch.setattr(body_read, "TREE_BLOCKS_MAX", 3)

    assert _replace(daemon, "- a\n\n  - a1\n- b\n\n  - b1\n")["code"] == "body_too_large"
    answer = _replace(daemon, "a\n\nb\n")

    assert answer["ok"] is True, answer
    assert _read(daemon)["markdown"] == "a\n\nb\n"


# -- a write that touches the body queues the sync's copy to be read anew -------------


def _kept(daemon: Daemon) -> None:  # noqa: F811
    """The sync keeps a body of P1, read and taken off its queue."""
    daemon.conn.execute(
        "INSERT INTO bodies(page_id, markdown, body_version, lossless, render_rev, "
        "page_edited_at, synced_at) VALUES (?, 'old', 'v0', 1, 1, "
        "'2026-01-01T00:00:00.000Z', '2026-01-01T00:00:00.000Z')", (P1,))


def _queued(daemon: Daemon) -> dict[str, dict]:  # noqa: F811
    return {r["page_id"]: dict(r) for r in daemon.conn.execute("SELECT * FROM body_queue")}


@pytest.mark.parametrize("op", ["replace_body", "append_body"])
def test_a_body_written_queues_the_kept_copy_to_be_read_first(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    _old(fake)
    _kept(daemon)

    answer = daemon.call(op=op, profile="editor", page_id=P1, markdown="new\n",
                         expected_body_version=_read(daemon)["body_version"])

    assert answer["ok"] is True, answer
    entry = _queued(daemon)[P1]
    assert (entry["reason"], entry["not_before"], entry["attempts"]) == ("refresh", None, 0)


def test_a_revert_of_a_body_queues_the_kept_copy_too(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _old(fake)
    write_id = _replace(daemon, "new\n")["write_id"]
    _kept(daemon)

    answer = daemon.call(op="revert", profile="editor", write_id=write_id)

    assert answer["ok"] is True, answer
    assert _queued(daemon)[P1]["reason"] == "refresh"


def test_a_template_applied_queues_the_kept_copy_too(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _kept(daemon)

    answer = daemon.call(op="apply_template", profile="editor", page_id=P1, template="default")

    assert answer["ok"] is True, answer
    assert _queued(daemon)[P1]["reason"] == "refresh"


def test_a_body_the_sync_does_not_keep_is_not_queued(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _old(fake)

    assert _replace(daemon, "new\n")["ok"] is True

    assert _queued(daemon) == {}


def test_a_dry_run_or_a_conflict_queues_nothing(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _old(fake)
    _kept(daemon)

    assert _replace(daemon, "new\n", dry_run=True)["dry_run"] is True
    assert _replace(daemon, "new\n", expected_body_version="stale")["ok"] is False

    assert _queued(daemon) == {}


def test_a_body_queued_but_not_yet_read_is_queued_anew_at_once(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _old(fake)
    daemon.conn.execute(
        "INSERT INTO body_queue(page_id, reason, queued_at, not_before, attempts, last_error) "
        "VALUES (?, 'first', '2026-01-01T00:00:00.000Z', '9999-01-01T00:00:00.000Z', 2, "
        "'HTTP 404')", (P1,))

    assert _replace(daemon, "new\n")["ok"] is True

    entry = _queued(daemon)[P1]
    assert (entry["reason"], entry["not_before"], entry["attempts"], entry["last_error"]) == (
        "refresh", None, 0, None)


def test_a_write_that_fails_part_way_queues_the_kept_copy_too(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _old(fake)
    _kept(daemon)
    fake.fail(r"/v1/blocks/[^/]+$", 400, 1, method="DELETE")  # the first old block stays

    answer = _replace(daemon, "new\n")

    assert answer["ok"] is False, answer
    assert _queued(daemon)[P1]["reason"] == "refresh"


def test_a_template_whose_answer_was_lost_queues_the_kept_copy_too(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _kept(daemon)
    fake.fail(f"/v1/pages/{P1}$", 502, 1, method="PATCH", applied=True)

    answer = daemon.call(op="apply_template", profile="editor", page_id=P1, template="default")

    assert answer["ok"] is False and answer["code"] == "outcome_unknown", answer
    assert _queued(daemon)[P1]["reason"] == "refresh"
