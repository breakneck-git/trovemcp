"""Which refusal of a revert is said where several fit its row: the first, always the same.

The rows are written by hand, as a journal may hold them; no request goes to Notion.
Every id, name and value is invented.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion

from trove.sync.write_journal import LANDED_THEN_FAILED, PAST_KEEP, UNSENT

BROKE = f"{LANDED_THEN_FAILED}: synthetic"
GONE = {PAST_KEEP: "2026-11-01T00:00:00.000Z"}
PARTLY = {"written": 1, "of": 2}
TRASHED = {"trashed_ids": ["00000000-0000-4000-8000-0000000000b1"],
           "left": ["00000000-0000-4000-8000-0000000000b2"]}
FILE = {"name": "a.txt"}
BEFORE = json.dumps("one\n")


def _row(daemon: Daemon, op: str = "update_page", state: str = "done",
         after: dict | None = None, **more: Any) -> int:
    held = {"created_at": "2026-10-01T00:00:00.000Z", "op": op, "state": state,
            "target_kind": "page", "target_id": P1, "after_json": json.dumps(after), **more}
    with daemon.conn:
        made = daemon.conn.execute(
            f"INSERT INTO writes({', '.join(held)}) VALUES ({', '.join('?' * len(held))})",
            tuple(held.values())).lastrowid
    assert made is not None
    return made


# The row, and the start of what is said of it; {id}: the row, {by}: a write done after it.
SAID: dict[str, tuple[dict[str, Any], str]] = {
    "unknown, its bodies gone": (
        {"state": "unknown", "after": GONE}, "write {id} is unknown: it may"),
    "unknown, reverted": (
        {"state": "unknown", "reverted_by": True}, "write {id} is unknown: it may"),
    "a file unknown, its bodies gone": (
        {"op": "attach_file", "state": "unknown", "after": {**FILE, **GONE}},
        "write {id} is unknown: it may or may not have landed; attach_file the same file again"),
    "a file unsent, reverted": (
        {"op": "attach_file", "state": "unknown", "after": {**FILE, UNSENT: True},
         "reverted_by": True},
        "write {id} put nothing on the page"),
    "a file that broke once sent": (
        {"op": "attach_file", "state": "failed", "reason": BROKE, "after": FILE},
        "write {id} is unknown: it may or may not have landed; attach_file the same file again"),
    "a file that broke once sent, its bodies gone": (
        {"op": "attach_file", "state": "failed", "reason": BROKE, "after": GONE},
        "journal row {id} past writes_keep_days"),
    "its bodies gone, reverted": (
        {"after": GONE, "reverted_by": True}, "journal row {id} past writes_keep_days"),
    "its bodies gone, failed": (
        {"state": "failed", "after": GONE}, "journal row {id} past writes_keep_days"),
    "its bodies gone, files lost": (
        {"op": "update_page_destructive", "after": GONE},
        "journal row {id} past writes_keep_days"),
    "partly trashed, its bodies gone": (
        {"op": "delete_blocks", "state": "failed", "reason": BROKE, "after": GONE},
        "journal row {id} past writes_keep_days"),
    "partly written, its bodies gone": (
        {"op": "append_body", "state": "failed", "reason": BROKE, "after": GONE},
        "journal row {id} past writes_keep_days"),
    "partly trashed, reverted": (
        {"op": "delete_blocks", "state": "failed", "after": TRASHED, "reverted_by": True},
        "write {id} sent blocks to the trash and failed part way"),
    "partly trashed, broke once sent": (
        {"op": "delete_blocks", "state": "failed", "after": TRASHED, "reason": BROKE},
        "write {id} sent blocks to the trash and failed part way"),
    "partly written, reverted": (
        {"op": "append_body", "state": "failed", "after": PARTLY, "reverted_by": True,
         "before_json": BEFORE},
        "write {id} is partly written: read_body, then replace_body"),
    "partly written, broke once sent": (
        {"op": "replace_body", "state": "failed", "after": PARTLY, "reason": BROKE,
         "before_json": BEFORE},
        "write {id} is partly written: read_body, then replace_body"),
    "partly written, its body known, reverted": (
        {"op": "append_body", "state": "failed", "after": PARTLY, "version_after": "v",
         "reverted_by": True}, "write {id} is already reverted by write {by}"),
    "failed once sent, reverted": (
        {"state": "failed", "reason": BROKE, "reverted_by": True},
        "write {id} landed in Notion, but the daemon failed after it"),
    "failed once sent, files lost": (
        {"op": "update_page_destructive", "state": "failed", "reason": BROKE},
        "write {id} landed in Notion, but the daemon failed after it"),
    "pending, reverted": (
        {"state": "pending", "reverted_by": True}, "write {id} is pending: it may still land"),
    "failed, reverted": (
        {"state": "failed", "reverted_by": True}, "write {id} is failed: it did not land"),
    "failed, files lost": (
        {"op": "update_page_destructive", "state": "failed"},
        "write {id} is failed: it did not land"),
    "reverted, files lost": (
        {"op": "update_page_destructive", "reverted_by": True},
        "write {id} is already reverted by write {by}"),
    "reverted, the body erased": (
        {"op": "apply_template_destructive", "reverted_by": True},
        "write {id} is already reverted by write {by}"),
    "files lost, of no page": (
        {"op": "update_page_destructive", "target_kind": "database"},
        "write {id} replaced files Notion hosts"),
    "the body erased, of no page": (
        {"op": "apply_template_destructive", "target_id": None},
        "write {id} erased the body of the page"),
    "no revert, no page": (
        {"op": "apply_template", "target_id": None}, "write {id} (apply_template) has no revert"),
    "made, not held, no level asked": (
        {"op": "create_page", "target_id": "00000000-0000-4000-8000-00000000dead"},
        "write {id} made page 00000000-0000-4000-8000-00000000dead, but the page is not in Trove"),
}


@pytest.mark.parametrize("case", SAID)
def test_the_first_refusal_that_fits_the_row_is_said(
    daemon: Daemon, fake: FakeNotion, case: str
) -> None:
    row, said = SAID[case]
    by = _row(daemon)
    if row.get("reverted_by"):
        row = {**row, "reverted_by": by}
    write_id = _row(daemon, **row)
    before = len(daemon.requests())

    answer = daemon.revert(write_id, profile="wide")

    assert answer["ok"] is False, answer
    assert answer["error"].partition(": ")[2].startswith(said.format(id=write_id, by=by)), answer
    assert len(daemon.requests()) == before


def test_the_revert_of_a_file_taken_off_is_refused_before_its_page_is_looked_for(
    daemon: Daemon,
) -> None:
    nowhere = "00000000-0000-4000-8000-00000000dead"
    put = _row(daemon, "attach_file", target_id=nowhere)
    off = _row(daemon, "revert", reverts=put, target_id=nowhere)

    answer = daemon.revert(off, profile="wide")

    assert f"write {off} took a file off the page" in answer["error"], answer


def test_a_revert_of_a_delete_that_stopped_part_way_is_refused_as_the_delete_is(
    daemon: Daemon,
) -> None:
    deleted = _row(daemon, "delete_blocks", after=GONE)
    stopped = _row(daemon, "revert", "unknown", reverts=deleted)

    answer = daemon.revert(stopped, profile="wide")

    assert f"journal row {deleted} past writes_keep_days" in answer["error"], answer
