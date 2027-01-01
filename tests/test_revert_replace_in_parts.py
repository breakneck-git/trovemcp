"""The revert of a `replace_body` whose old blocks are not all in the body: the
body before is written whole at the end and read back, then the blocks that
stood before it go to the trash, as many as one call holds; what a call leaves,
a revert of the same write again takes up. No block goes to the trash before the
body before stands written and the row of the revert says so. The revert of
such a revert, done or not, brings back the body the first of its calls found.
A revert broken off: `test_revert_replace_broken_off.py`.
Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import _append, priced
from test_body import block
from test_read_body import _put
from test_revert_replace_in_place import (
    _moved_away,
    _replace,
    _row,
    _to_the_end,
)

from trove import write_protocol
from trove.sync.write_journal import LANDED_THEN_FAILED


def _replaced(daemon: Daemon, fake: FakeNotion, old: int, new: int) -> tuple[int, str, str]:
    """A replace of `old` blocks by `new`, done: its write id, the markdown
    before it and after."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(old)])
    before = daemon.read_ok()["markdown"]
    done = _replace(daemon, "".join(f"new {n}\n\n" for n in range(new)))
    assert done["ok"] is True, done
    return done["write_id"], before, daemon.read_ok()["markdown"]


def test_a_replace_by_more_blocks_than_a_call_trashes_is_reverted_over_two_calls(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The prices of a live workspace, on a clock that stands still.
    priced(monkeypatch, 100, get=0.77, patch=2.5, delete=0.85)
    write_id, before, _after = _replaced(daemon, fake, old=102, new=155)
    new = fake.block_ids(P1)
    trashed = len(fake.deletes())

    answers = _to_the_end(daemon, write_id)

    # Eight reads, one of them the page once more, and two appends leave the first call time
    # for 104 trashes.
    assert [(a["written"], a["trashed"], len(a["left"])) for a in answers] == [
        (102, 104, 51), (0, 51, 0)]
    assert answers[0]["left"] == new[104:]
    assert fake.deletes()[trashed:] == new
    assert daemon.read_ok()["markdown"] == before
    first, last = (_row(daemon, a["write_id"]) for a in answers)
    assert json.loads(first["after_json"]) == {
        "written": 102, "of": 102, "copied": True, "left": new[104:], "trashed": 104,
        "of_old": 104, "written_ids": fake.block_ids(P1)}
    assert _row(daemon, write_id)["reverted_by"] == last["id"]


def test_a_replace_that_failed_among_its_trashes_is_reverted_to_the_blocks_in_their_order(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(4)])
    before = daemon.read_ok()["markdown"]
    stood = fake.block_ids(P1)
    # The read before (2), the page once more, an append, four trashes and the read after (2).
    priced(monkeypatch, 10)
    fake.fail(f"/v1/blocks/{stood[2]}$", 400, 1, method="DELETE")
    failed = _replace(daemon, "new 0\n\nnew 1\n\nnew 2\n")
    assert failed["code"] == "partial_write", failed
    there = fake.block_ids(P1)
    assert there[:2] == stood[2:] and len(there) == 5

    answers = _to_the_end(daemon, failed["write_id"])

    # The read (2), the page once more, the append and the read after it (2) leave time for
    # four.
    assert [(a["written"], a["trashed"], a["left"]) for a in answers] == [
        (4, 4, there[4:]), (0, 1, [])]
    assert daemon.read_ok()["markdown"] == before == "old 0\n\nold 1\n\nold 2\n\nold 3\n"
    assert not set(fake.block_ids(P1)) & set(there)


def test_no_block_goes_to_the_trash_before_the_body_before_is_written_read_and_journaled(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, _before, _after = _replaced(daemon, fake, old=3, new=2)
    new = fake.block_ids(P1)
    rows: list[dict] = []

    def at_a_trash() -> None:
        with closing(sqlite3.connect(daemon.root / "t.db")) as conn:
            conn.row_factory = sqlite3.Row
            rows.append(dict(conn.execute(
                "SELECT * FROM writes ORDER BY id DESC LIMIT 1").fetchone()))

    fake.slow("DELETE", at_a_trash)
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    sent = daemon.sent(writes_only=False)
    methods = [method for method, _path in sent]
    first = methods.index("DELETE")
    assert "PATCH" not in methods[first:]
    # The body is read between the last append and the first trash.
    assert sent[first - 1] == ("GET", f"/v1/blocks/{P1}/children?page_size=100"), sent
    assert methods[first - 3] == "PATCH", sent
    # As the first trash is sent the row holds what a revert again goes by.
    row = rows[0]
    assert row["id"] == answer["write_id"] and row["state"] == "pending", row
    after = json.loads(row["after_json"])
    assert after.pop("as_read")["id"] == new[-1]  # for a stop at the last
    assert after == {
        "written": 3, "of": 3, "copied": True, "left": new, "trashed": 0, "of_old": 2,
        "written_ids": fake.block_ids(P1)}
    with_both = row["version_after"]
    assert with_both is not None and with_both != answer["body_version"]


def _edited(fake: FakeNotion, block_id: str) -> dict:
    """Someone writes other words into a block of the top level of the page: the
    block's paragraph as it was, to put back."""
    held = next(b for b in fake._children[P1] if b["id"] == block_id)
    was = held["paragraph"]
    held["paragraph"] = block("paragraph", "edited")["paragraph"]
    return was


def test_an_edit_before_the_body_before_is_read_back_sends_no_block_to_the_trash(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, _before, _after = _replaced(daemon, fake, old=3, new=2)
    new = fake.block_ids(P1)
    trashed = fake.deletes()
    fake.slow("PATCH", lambda: _edited(fake, new[1]))

    answer = daemon.revert(write_id)

    assert answer["code"] == "partial_write", answer
    assert "3 of 3 blocks were written" in answer["error"], answer
    assert fake.deletes() == trashed
    assert fake.block_ids(P1)[:2] == new and len(fake.block_ids(P1)) == 5
    row = _row(daemon, answer["write_id"])
    assert (row["state"], row["version_after"]) == ("failed", "unknown")
    assert json.loads(row["after_json"]) == {
        "written": 3, "of": 3, "copied": False, "trashed": 0, "of_old": 2,
        "written_ids": fake.block_ids(P1)[2:]}


def test_a_block_moved_away_while_the_body_before_is_written_sends_no_block_to_the_trash(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """One like it stands in its place: the body read back reads as the one that
    leaves, but the block is not in it, and its id would be trashed on a page the
    profile may hold nothing of."""
    write_id, _before, _after = _replaced(daemon, fake, old=3, new=2)
    new = fake.block_ids(P1)
    trashed = fake.deletes()
    copies: list[str] = []
    fake.slow("PATCH", lambda: copies.append(_moved_away(fake, new[1])))

    answer = daemon.revert(write_id)

    assert answer["code"] == "partial_write", answer
    assert new[1] in answer["error"] and "nothing was written" not in answer["error"], answer
    assert fake.deletes() == trashed
    assert fake.block_ids(P1)[:2] == [new[0], *copies] and len(fake.block_ids(P1)) == 5
    row = _row(daemon, answer["write_id"])
    assert (row["state"], row["version_after"]) == ("failed", "unknown")
    assert json.loads(row["after_json"])["copied"] is False


def test_a_replace_is_reverted_anew_though_a_revert_failed_before_its_revert_was_reverted(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revert leaves two blocks; the next fails at its first trash; then the
    first is reverted. The one that failed is as stale as the one reverted: what
    it left to trash is in the body no more."""
    write_id, before, after = _replaced(daemon, fake, old=2, new=5)
    new = fake.block_ids(P1)
    priced(monkeypatch, 9)
    first = daemon.revert(write_id)
    assert first["ok"] is True and first["left"] == new[3:], first
    fake.fail(f"/v1/blocks/{new[3]}$", 400, 1, method="DELETE")
    failed = daemon.revert(write_id)
    assert failed["code"] == "notion_error", failed
    assert _row(daemon, failed["write_id"])["version_after"] == first["body_version"]
    priced(monkeypatch, 100)
    _to_the_end(daemon, first["write_id"])
    assert daemon.read_ok()["markdown"] == after
    assert _row(daemon, first["write_id"])["reverted_by"] is not None

    _to_the_end(daemon, write_id)

    assert daemon.read_ok()["markdown"] == before


def test_a_revert_that_wrote_nothing_of_the_body_before_holds_back_no_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, before, _after = _replaced(daemon, fake, old=3, new=2)
    fake.fail(f"/v1/blocks/{P1}/children", 400, 1, method="PATCH")
    refused = daemon.revert(write_id)
    assert refused["code"] == "notion_error", refused
    assert json.loads(_row(daemon, refused["write_id"])["after_json"]) == {
        "written": 0, "of": 3, "copied": False, "trashed": 0, "of_old": 2}

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert daemon.read_ok()["markdown"] == before


def test_an_edit_between_the_parts_of_the_revert_is_a_version_conflict_that_names_the_rest(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _before, _after = _replaced(daemon, fake, old=2, new=5)
    new = fake.block_ids(P1)
    # The read (2), the page once more, an append, the read after (2), three trashes.
    priced(monkeypatch, 9)
    first = daemon.revert(write_id)
    assert first["ok"] is True and first["left"] == new[3:], first
    assert _append(daemon, "later")["ok"] is True
    sent = fake.deletes()

    answer = daemon.revert(write_id)

    assert answer["code"] == "version_conflict", answer
    assert answer["error"].endswith(
        f"the replace's blocks not yet trashed: {', '.join(new[3:])}"), answer
    assert fake.deletes() == sent


def test_a_trash_refused_after_the_body_before_was_written_says_all_that_landed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, before, _after = _replaced(daemon, fake, old=3, new=3)
    new = fake.block_ids(P1)
    fake.fail(f"/v1/blocks/{new[1]}$", 400, 1, method="DELETE")

    failed = daemon.revert(write_id)

    assert failed["code"] == "partial_write", failed
    assert ("3 of 3 blocks were written, 1 of the 3 blocks were trashed, 2 of the replace's "
            f"left ({new[1]}, {new[2]}): Notion refuses the trash of block {new[1]}: trash it "
            f"in Notion, then revert write {write_id} again to trash them"
            ) in failed["error"], failed

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and (answer["written"], answer["trashed"]) == (0, 2), answer
    assert daemon.read_ok()["markdown"] == before


def test_a_revert_that_lost_the_answer_to_the_body_before_is_not_to_be_called_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Which blocks that request made is not known: the next would be refused, and the first
    says so."""
    write_id, _before, _after = _replaced(daemon, fake, old=3, new=3)
    fake.fail(f"^/v1/blocks/{P1}/children$", 502, 1, method="PATCH", applied=True)

    lost = daemon.revert(write_id)

    assert lost["code"] == "outcome_unknown", lost
    assert f"'before' of write {write_id}" in lost["error"], lost
    assert f"revert write {write_id} again" not in lost["error"], lost
    again = daemon.revert(write_id)
    assert again["code"] == "invalid_value", again
    assert f"'before' of write {write_id}" in again["error"], again


def test_a_dry_run_says_what_the_call_would_write_trash_and_leave(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _before, after = _replaced(daemon, fake, old=2, new=5)
    priced(monkeypatch, 9)
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="revert", profile="editor", write_id=write_id, dry_run=True)

    assert answer["ok"] is True and answer["dry_run"] is True, answer
    assert (answer["blocks"], answer["trash"], answer["left"]) == (2, 3, 2)
    assert list(answer) == ["ok", "dry_run", "write_id", "blocks", "trash", "left"]
    assert {method for method, _path in daemon.sent(writes_only=False)} == {"GET"}
    assert daemon.read_ok()["markdown"] == after


def test_a_call_that_only_writes_the_body_before_leaves_every_block_for_the_next(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, before, _after = _replaced(daemon, fake, old=2, new=3)
    new = fake.block_ids(P1)
    # The read (2), the page once more, an append, the read after (2): no trash.
    priced(monkeypatch, 6)

    first = daemon.revert(write_id)

    assert first["ok"] is True, first
    assert (first["written"], first["trashed"], first["left"]) == (2, 0, new)
    assert _row(daemon, write_id)["reverted_by"] is None

    rest = _to_the_end(daemon, write_id)

    assert [(a["written"], a["trashed"]) for a in rest] == [(0, 3)]
    assert daemon.read_ok()["markdown"] == before


# -- the revert of a revert ---------------------------------------------------------


def test_a_call_that_holds_the_write_and_no_trash_at_all_still_writes_the_body_before(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not one trash would fit in a call even with nothing written: the body before
    is written all the same, and every block is left for the next."""
    write_id, before, after = _replaced(daemon, fake, old=2, new=3)
    new = fake.block_ids(P1)
    # The read (2), the page once more, an append, the read after it (2).
    priced(monkeypatch, 6, delete=4)

    first = daemon.revert(write_id)

    assert first["ok"] is True, first
    assert (first["written"], first["trashed"], first["left"]) == (2, 0, new)
    assert daemon.read_ok()["markdown"] == f"{after}\n{before}"
    priced(monkeypatch, 100)
    assert [(a["written"], a["trashed"]) for a in _to_the_end(daemon, write_id)] == [(0, 3)]
    assert daemon.read_ok()["markdown"] == before


def test_the_revert_of_a_revert_made_in_two_calls_brings_the_whole_replace_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, before, after = _replaced(daemon, fake, old=2, new=5)
    priced(monkeypatch, 8)
    parts = _to_the_end(daemon, write_id)
    assert len(parts) == 2 and daemon.read_ok()["markdown"] == before

    again = _to_the_end(daemon, parts[-1]["write_id"])

    assert daemon.read_ok()["markdown"] == after
    assert _row(daemon, parts[-1]["write_id"])["reverted_by"] == again[-1]["write_id"]


def test_the_revert_of_a_revert_not_yet_done_brings_the_whole_replace_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _before, after = _replaced(daemon, fake, old=2, new=5)
    priced(monkeypatch, 9)
    first = daemon.revert(write_id)
    assert first["ok"] is True and len(first["left"]) == 2, first

    _to_the_end(daemon, first["write_id"])

    assert daemon.read_ok()["markdown"] == after
    # The replace stands as it left the body: its revert starts anew.
    priced(monkeypatch, 100)
    back = daemon.revert(write_id)
    assert back["ok"] is True and (back["written"], back["left"]) == (2, []), back


def test_the_revert_of_a_revert_that_trashed_nothing_yet_trashes_only_the_body_written_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _before, after = _replaced(daemon, fake, old=2, new=3)
    new = fake.block_ids(P1)
    priced(monkeypatch, 6)
    first = daemon.revert(write_id)
    assert first["ok"] is True and first["left"] == new, first
    daemon.mark = len(fake.requests)

    back = _to_the_end(daemon, first["write_id"])

    assert all(a["written"] == 0 for a in back), back
    assert "PATCH" not in {method for method, _path in daemon.sent(writes_only=False)}
    assert fake.block_ids(P1) == new  # the blocks of the replace, their ids as they were
    assert daemon.read_ok()["markdown"] == after


def test_the_revert_of_the_revert_of_an_append_made_in_two_calls_brings_all_of_it_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "a\n\nb\n\nc\n\nd\n\ne\n")
    after = daemon.read_ok()["markdown"]
    priced(monkeypatch, 6)  # the read before (2), the page once more and three trashes
    parts = _to_the_end(daemon, done["write_id"])
    assert [a["trashed"] for a in parts] == [3, 2]
    assert daemon.read_ok()["markdown"] == "kept\n"
    kept = fake.block_ids(P1)
    priced(monkeypatch, 100)

    again = daemon.revert(parts[-1]["write_id"])

    # The blocks both calls took out come back, by one append; "kept" stays.
    assert again["ok"] is True and again["written"] == 5, again
    assert "trashed" not in again and fake.block_ids(P1)[:1] == kept
    assert daemon.read_ok()["markdown"] == after == "kept\n\na\n\nb\n\nc\n\nd\n\ne\n"


def test_the_revert_of_the_revert_of_an_append_goes_back_past_a_call_that_kept_no_left(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first of the two calls was journaled before what a revert leaves was
    kept in its row. It moved the body all the same: the body before the revert
    is the one that call found, not the one the last of them did."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "a\n\nb\n\nc\n\nd\n\ne\n")
    after = daemon.read_ok()["markdown"]
    priced(monkeypatch, 6)  # the read before (2), the page once more and three trashes
    parts = _to_the_end(daemon, done["write_id"])
    assert [a["trashed"] for a in parts] == [3, 2]
    progress = json.loads(_row(daemon, parts[0]["write_id"])["after_json"])
    del progress["left"]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(progress), parts[0]["write_id"]))
    priced(monkeypatch, 100)

    again = daemon.revert(parts[-1]["write_id"])

    assert again["ok"] is True and again["written"] == 5, again
    assert daemon.read_ok()["markdown"] == after == "kept\n\na\n\nb\n\nc\n\nd\n\ne\n"


def test_an_append_whose_revert_was_reverted_with_no_block_moved_is_still_reverted_by_its_ids(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revert of the append ran out of its seconds before its first trash,
    and the revert of that one found every block standing: it wrote none and
    trashed none. The blocks of the append are the ones it made, so its revert
    still goes by their ids: one moved away, an equal one in its place, stops
    it, and the one in its place is not sent to the trash."""
    _put(fake, P1, [])
    done = _append(daemon, "a\n\nb\n\nc\n")
    made = fake.block_ids(P1)
    clock = priced(monkeypatch, 5)
    gets: list[float] = []

    def get_takes() -> None:
        # The page is read where it is, in time; the read of the body takes all.
        gets.append(clock.now)
        clock.now += 5 if len(gets) == 2 else 0

    fake.slow("GET", get_takes)
    first = daemon.revert(done["write_id"])
    assert first["ok"] is True and (first["trashed"], first["left"]) == (0, made), first
    undone = daemon.revert(first["write_id"])
    assert undone["ok"] is True, undone
    assert (undone["written"], undone["trashed"], undone["left"]) == (0, 0, [])
    assert _row(daemon, first["write_id"])["reverted_by"] == undone["write_id"]
    assert fake.block_ids(P1) == made and fake.deletes() == []
    other = _moved_away(fake, made[1])

    again = daemon.revert(done["write_id"])

    assert again["ok"] is False and again["code"] == "version_conflict", again
    assert f"block {made[1]} is no longer in the body" in again["error"]
    assert fake.deletes() == []
    assert fake.block_ids(P1) == [made[0], other, made[2]]


def test_an_append_written_anew_by_a_revert_further_down_is_reverted_by_the_body_before(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revert of the append trashed none, and the revert of that one moved no
    block; the revert of that last one, made by a version that wrote the body
    anew there, left a row that says so, and the blocks of the append are gone
    with their ids. The revert of the append goes by the body before it, and
    trashes the blocks that stand for them now."""
    _put(fake, P1, [])
    done = _append(daemon, "a\n\nb\n\nc\n")
    made = fake.block_ids(P1)
    first = _unappend_out_of_time(daemon, fake, monkeypatch, done["write_id"])
    assert first["left"] == made
    second = daemon.revert(first["write_id"])
    assert second["ok"] is True and (second["written"], second["trashed"]) == (0, 0), second
    third = daemon.revert(second["write_id"])
    assert third["ok"] is True, third
    # As that version left the page and the row: the same body in other blocks.
    _put(fake, P1, [block("paragraph", text) for text in "abc"])
    anew = fake.block_ids(P1)
    assert len(anew) == 3 and not set(anew) & set(made)
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET after_json = ? WHERE id = ?",
            (json.dumps({"written": 3, "of": 3, "copied": True, "left": [], "trashed": 3,
                         "of_old": 3}), third["write_id"]))

    again = daemon.revert(done["write_id"])

    assert again["ok"] is True, again
    assert (again["written"], again["trashed"], again["left"]) == (0, 3, [])
    assert fake.block_ids(P1) == []


def test_an_append_written_anew_by_a_revert_that_broke_once_sent_is_reverted_by_the_body_before(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As above, but the revert further down, made by a version that wrote the
    body anew there, broke once it had sent a request: its row says nothing of
    what it wrote, only that. The blocks of the append may be others all the
    same, and its revert goes by the body before it."""
    _put(fake, P1, [])
    done = _append(daemon, "a\n\nb\n\nc\n")
    made = fake.block_ids(P1)
    first = _unappend_out_of_time(daemon, fake, monkeypatch, done["write_id"])
    assert first["left"] == made
    second = daemon.revert(first["write_id"])
    assert second["ok"] is True and (second["written"], second["trashed"]) == (0, 0), second
    third = daemon.revert(second["write_id"])
    assert third["ok"] is True, third
    # As that version left the page and the rows: the same body in other blocks.
    _put(fake, P1, [block("paragraph", text) for text in "abc"])
    anew = fake.block_ids(P1)
    assert len(anew) == 3 and not set(anew) & set(made)
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET state = 'failed', reason = ?, after_json = ? WHERE id = ?",
            (f"{LANDED_THEN_FAILED}: RuntimeError", json.dumps({"written": 0, "of": 3}),
             third["write_id"]))
        daemon.conn.execute(
            "UPDATE writes SET reverted_by = NULL WHERE id = ?", (second["write_id"],))

    again = daemon.revert(done["write_id"])

    assert again["ok"] is True, again
    assert (again["written"], again["trashed"], again["left"]) == (0, 3, [])
    assert fake.block_ids(P1) == []


def _unappend_out_of_time(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
                          write_id: int) -> dict:
    """The answer of a revert of append `write_id` that ran out of its seconds
    before its first trash; the calls after it have all the time they need."""
    clock = priced(monkeypatch, 5)
    gets: list[float] = []

    def get_takes() -> None:
        # The page is read where it is, in time; the read of the body takes all.
        gets.append(clock.now)
        clock.now += 5 if len(gets) == 2 else 0

    fake.slow("GET", get_takes)
    first = daemon.revert(write_id)
    assert first["ok"] is True and first["trashed"] == 0, first
    fake.slow("GET", lambda: None)
    priced(monkeypatch, 60)
    return first


def test_the_reverts_of_a_revert_that_moved_no_block_move_none_however_far_down(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revert of the append trashed none. Each revert down the chain from it
    undoes a call that left the body as it found it: nothing is written, nothing
    goes to the trash, and the blocks of the append keep their ids."""
    _put(fake, P1, [])
    done = _append(daemon, "a\n\nb\n\nc\n")
    made = fake.block_ids(P1)
    last = _unappend_out_of_time(daemon, fake, monkeypatch, done["write_id"])
    assert last["left"] == made
    daemon.mark = len(fake.requests)

    for _ in range(4):
        last = daemon.revert(last["write_id"])
        assert last["ok"] is True, last
        assert (last["written"], last["trashed"], last["left"]) == (0, 0, [])

    assert fake.block_ids(P1) == made and fake.deletes() == []
    assert "PATCH" not in {method for method, _path in daemon.sent(writes_only=False)}


def test_the_revert_of_a_revert_of_an_append_that_trashed_none_leaves_the_blocks_before_it(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A block stood before the append, and the revert of the append trashed
    none: its revert finds the body as that call left it, the block before the
    append and the append's, and moves none of them."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "a\n\nb\n\nc\n")
    there = fake.block_ids(P1)
    first = _unappend_out_of_time(daemon, fake, monkeypatch, done["write_id"])
    assert first["left"] == there[1:]

    undone = daemon.revert(first["write_id"])

    assert undone["ok"] is True, undone
    assert (undone["written"], undone["trashed"], undone["left"]) == (0, 0, [])
    assert fake.block_ids(P1) == there and fake.deletes() == []


def test_the_revert_of_a_call_that_trashed_none_after_one_that_did_brings_the_body_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first call of the revert of an append trashed one of its blocks, the
    second ran out of time before its first trash. The second moved no block, but
    the body it found is not the one before the revert: its revert writes that
    body back and trashes what stands, and does not answer that nothing is to do."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "a\n\nb\n\nc\n")
    before = daemon.read_ok()["markdown"]
    there = fake.block_ids(P1)
    # The read (2), the page once more and one trash: the read after is not counted with the
    # trashes.
    priced(monkeypatch, 4)
    first = daemon.revert(done["write_id"])
    assert first["ok"] is True and (first["trashed"], first["left"]) == (1, there[2:]), first
    second = _unappend_out_of_time(daemon, fake, monkeypatch, done["write_id"])
    assert second["left"] == there[2:] and fake.deletes() == there[1:2]

    undone = daemon.revert(second["write_id"])

    assert undone["ok"] is True, undone
    assert (undone["written"], undone["trashed"], undone["left"]) == (4, 3, [])
    assert daemon.read_ok()["markdown"] == before == "kept\n\na\n\nb\n\nc\n"
    assert not set(fake.block_ids(P1)) & set(there)


def test_an_append_whose_revert_was_only_begun_to_be_reverted_is_still_reverted_by_its_ids(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revert of the append trashed one of its blocks. The revert of that one
    wrote the body before back and trashed nothing yet, and was reverted itself:
    the blocks of the append still to trash stand as they were, and the revert of
    the append was never reverted. It goes on by their ids, and writes none: its
    dry run says nothing of blocks written."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "a\n\nb\n\nc\n")
    there = fake.block_ids(P1)
    priced(monkeypatch, 4)  # the read (2), the page once more and one trash
    first = daemon.revert(done["write_id"])
    assert first["ok"] is True and (first["trashed"], first["left"]) == (1, there[2:]), first
    # The read (2), the page once more, an append, the read after (2): no trash.
    priced(monkeypatch, 6)
    second = daemon.revert(first["write_id"])
    assert second["ok"] is True and (second["written"], second["trashed"]) == (4, 0), second
    priced(monkeypatch, 100)
    _to_the_end(daemon, second["write_id"])
    assert fake.block_ids(P1) == [there[0], *there[2:]]
    assert _row(daemon, first["write_id"])["reverted_by"] is None

    said = daemon.call(op="revert", profile="editor", write_id=done["write_id"], dry_run=True)

    assert said["ok"] is True and (said["trash"], said["left"]) == (2, 0), said
    assert "blocks" not in said, said
    answer = daemon.revert(done["write_id"])
    assert answer["ok"] is True and (answer["trashed"], answer["left"]) == (2, []), answer
    assert daemon.read_ok()["markdown"] == "kept\n"


# -- what one call holds --------------------------------------------------------------


def test_a_revert_that_one_call_held_whole_is_not_too_large_now(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A body with blocks under blocks, replaced by one alike. The revert that
    wrote the body before and trashed the new one in one call, read after, filled
    the call to the second; the blocks under those to trash are not read twice,
    so it still fits, and what it sends is what it was priced at."""
    _put(fake, P1, [block("bulleted_list_item", "old", children=[
        block("bulleted_list_item", "under", children=[
            block("bulleted_list_item", "deep")])])])
    before = daemon.read_ok()["markdown"]
    done = _replace(daemon, "- new\n  - under\n    - deep\n      - deeper\n")
    assert done["ok"] is True, done
    # The body read (5), the page once more, an append, a trash, and the body before read
    # after (4).
    priced(monkeypatch, 12)
    daemon.mark = len(fake.requests)

    answer = daemon.revert(done["write_id"])

    assert answer["ok"] is True and answer["left"] == [], answer
    methods = [method for method, _path in daemon.sent(writes_only=False, prefix="/v1/blocks/")]
    assert daemon.read_ok()["markdown"] == before
    assert write_protocol.call_seconds(
        methods.count("GET"), methods.count("PATCH"), methods.count("DELETE")) <= 12 - 1  # but the page
    # Its children as first read: the block to trash is not read under again.
    assert methods.count("GET") == 5 + 4
