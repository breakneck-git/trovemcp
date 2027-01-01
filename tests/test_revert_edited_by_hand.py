"""What the refused `revert` of a write of a body says to do by hand where someone edited the
body since: the one way that is there, which keeps the edit, and the row that holds the text it
goes by. Each way is taken here word for word. Notion is the fake on 127.0.0.1; every id and
text is invented.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import _append, journaled_revert, priced
from test_body import block
from test_body_after_failed_write import DEEP
from test_delete_blocks import HISTORY, SEE
from test_read_body import _put
from test_revert_append_put_back import _past_keep, _undone
from test_revert_replace_broken_off import APPENDS
from test_revert_replace_in_parts import _replaced
from test_revert_replace_in_place import _replace, _row, _to_the_end

KEPT_NO_MORE = "past writes_keep_days"


def _callout() -> dict[str, Any]:
    return block("callout", "note", icon={"type": "emoji", "emoji": "\N{ELECTRIC LIGHT BULB}"})


def _theirs(fake: FakeNotion, theirs: dict[str, Any] | None = None) -> str:
    """Someone's block at the end of the body: its id."""
    fake.put_children(P1, [*fake._children[P1], theirs or block("paragraph", "theirs")])
    return fake.block_ids(P1)[-1]


def _write(daemon: Daemon, op: str, **asked: Any) -> dict[str, Any]:
    answer = daemon.call(op=op, profile="editor", page_id=P1,
                         expected_body_version=daemon.read_ok()["body_version"], **asked)
    assert answer["ok"] is True, answer
    return answer


def _before(daemon: Daemon, write_id: int) -> str:
    text = json.loads(_row(daemon, write_id)["before_json"])
    assert isinstance(text, str)
    return text


def _refused(daemon: Daemon, fake: FakeNotion, write_id: int,
             code: str = "version_conflict") -> str:
    """The revert of `write_id` is refused, nothing sent: what it says."""
    daemon.mark = len(fake.requests)
    answer = daemon.revert(write_id)
    assert answer["ok"] is False and answer["code"] == code, answer
    assert daemon.sent() == []
    return str(answer["error"])


# -- a delete_blocks and an update_block -------------------------------------------------


@pytest.mark.parametrize("stopped", [False, True], ids=["the delete", "its revert stopped"])
def test_the_refused_revert_of_a_delete_names_the_blocks_to_bring_back(
    daemon: Daemon, fake: FakeNotion, stopped: bool
) -> None:
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    gone = fake.block_ids(P1)[1:]
    write_id = _write(daemon, "delete_blocks", block_ids=gone)["write_id"]
    if stopped:
        fake.fail("^/v1/blocks/[^/]+$", 400, 1, method="PATCH", after=1)
        half = daemon.revert(write_id)
        assert half["code"] == "partial_write", half
        write_id, gone = half["write_id"], [i for i in gone if i not in fake.block_ids(P1)]
        assert len(gone) == 1
    _theirs(fake)

    said = _refused(daemon, fake, write_id)

    assert said.endswith("nothing was written: read_body, then "
                         f"{SEE}{HISTORY}: {', '.join(gone)}"), said


@pytest.mark.parametrize("again", [False, True], ids=["the update", "its revert"])
def test_the_refused_revert_of_an_update_of_a_block_names_the_row_of_its_text(
    daemon: Daemon, fake: FakeNotion, again: bool
) -> None:
    _put(fake, P1, [block("paragraph", "old"), block("paragraph", "beside")])
    block_id = fake.block_ids(P1)[0]
    write_id = _write(daemon, "update_block", block_id=block_id, markdown="new\n")["write_id"]
    if again:
        write_id = daemon.revert(write_id)["write_id"]
    _theirs(fake)

    said = _refused(daemon, fake, write_id)

    assert said.endswith(
        f"nothing was written: read_body, then update_block block {block_id} with 'before' of "
        f"write {write_id} (tool list_writes), any edit of it carried over into it; where the "
        "body holds that block no more, append_body that text where it stood, or, where that was "
        "inside another block, add it there by hand in Notion"), said
    _write(daemon, "update_block", block_id=block_id, markdown=_before(daemon, write_id))
    assert daemon.read_ok()["markdown"] == f"{'new' if again else 'old'}\n\nbeside\n\ntheirs\n"


# -- only the start of a list was set ----------------------------------------------------


@pytest.mark.parametrize("op", ["replace_body", "update_block", "delete_blocks"])
def test_a_list_counted_from_elsewhere_since_is_told_the_one_way_that_goes(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    _put(fake, P1, [block("numbered_list_item", "one"), block("paragraph", "a"),
                    block("paragraph", "b")])
    before, last = daemon.read_ok()["markdown"], fake.block_ids(P1)[-1]
    asked: dict[str, dict[str, Any]] = {
        "replace_body": {"markdown": "1. one\n"},
        "update_block": {"block_id": last, "markdown": "new\n"},
        "delete_blocks": {"block_ids": [last]}}
    write_id = _write(daemon, op, **asked[op])["write_id"]
    listed = fake._children[P1][0]["numbered_list_item"]
    listed["list_start_index"] = 4

    said = _refused(daemon, fake, write_id)

    assert said.endswith("which did not hold it; set the list to start at 1 in numbers in "
                         "Notion, call again, and set it back; nothing was written"), said
    del listed["list_start_index"]
    assert daemon.revert(write_id)["ok"] is True
    assert daemon.read_ok()["markdown"] == before


# -- a body `replace_body` does not write ------------------------------------------------


def _in_pieces(said: str, write_id: int) -> None:
    """The way in pieces after a replace, no revert having written a block."""
    assert (f"read_body, then replace_body with 'before' of write {write_id} (tool list_writes), "
            "any edit of the body carried over into it; where replace_body refuses that, "
            "append_body 'before' at the end, in pieces if it is long, then delete_blocks the "
            "blocks that stood before it (read_body with_ids names them), any that write "
            f"{write_id} itself wrote among them ('written_ids' in 'after' of write {write_id} "
            f"names them (list_writes id={write_id})), "
            "but none that someone else edited, itself or a block inside it, or added once write "
            f"{write_id} began, in several calls if there are many; "
            "where append_body refuses even the smallest piece") in said, said


@pytest.mark.parametrize("why", ["long", "not carried"])
def test_the_way_in_pieces_keeps_the_edit_where_replace_body_refuses_the_body(
    daemon: Daemon, fake: FakeNotion, why: str
) -> None:
    if why == "long":
        write_id, before, _after = _replaced(daemon, fake, old=102, new=2)
        theirs = _theirs(fake)
    else:
        write_id, before, _after = _replaced(daemon, fake, old=3, new=2)
        theirs = _theirs(fake, _callout())

    said = _refused(daemon, fake, write_id)

    _in_pieces(said, write_id)
    if why == "not carried":
        assert _replace(daemon, f"{before}\ntheirs\n")["code"] == "invalid_value"
    stood = [i for i in fake.block_ids(P1) if i != theirs]
    parts = _before(daemon, write_id).split("\n\n")
    for at in range(0, len(parts), 60):
        _write(daemon, "append_body", markdown="\n\n".join(parts[at:at + 60]) + "\n")
    _write(daemon, "delete_blocks", block_ids=stood)
    assert fake.block_ids(P1)[0] == theirs
    assert daemon.read_ok()["markdown"].endswith(before)
    assert len(fake.block_ids(P1)) == 1 + len(parts)


def test_the_way_in_pieces_for_a_later_call_of_a_revert_leaves_only_the_edit(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The row of the first call holds the body; what the later one wrote is to go too."""
    write_id, _before_it, after = _replaced(daemon, fake, old=102, new=2)
    fake.fail(APPENDS, 400, 1, method="PATCH", after=1, code="validation_error")
    first = daemon.revert(write_id)
    assert first["code"] == "partial_write", first
    second = daemon.revert(write_id)
    assert second["ok"] is True and second["left"] == [], second
    theirs = _theirs(fake)

    said = _refused(daemon, fake, second["write_id"])

    assert f"replace_body with 'before' of write {first['write_id']} (tool list_writes)" in said, said
    assert ("any that a revert wrote among them ('written_ids' in 'after' of write "
            f"{first['write_id']} and of write {second['write_id']} names them (list_writes "
            f"id={first['write_id']}, id={second['write_id']}); their text is in 'before' of write "
            f"{write_id}), but none") in said, said
    assert f"or added once write {write_id} began, in several calls" in said, said
    gone = [i for i in fake.block_ids(P1) if i != theirs]
    _write(daemon, "append_body", markdown=_before(daemon, first["write_id"]))
    for at in range(0, len(gone), 60):
        _write(daemon, "delete_blocks", block_ids=gone[at:at + 60])
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{after}"


@pytest.mark.parametrize("beside", ["a paragraph", "a callout"])
def test_the_blocks_of_an_append_taken_out_are_put_back_by_an_append(
    daemon: Daemon, fake: FakeNotion, beside: str
) -> None:
    """The text before holds a block markdown does not carry in other words: `replace_body`
    refuses the body, and to put all of that text back would lose the block."""
    stands = _callout() if beside == "a callout" else block("paragraph", "stands")
    done, undone, ids = _undone(daemon, fake, [stands], "end")
    theirs = _theirs(fake)

    said = _refused(daemon, fake, undone["write_id"])

    assert said.endswith(
        "nothing was written: read_body, then append_body, where they stood, those blocks of "
        f"write {done['write_id']} that the body holds no more: 'before' of write "
        f"{undone['write_id']} (tool list_writes) has them"), said
    text = _before(daemon, undone["write_id"]).split("\n\n", 1)[1]
    _write(daemon, "append_body", markdown=text)
    assert fake.block_ids(P1)[:2] == [*ids, theirs] and len(fake.block_ids(P1)) == 5


# -- the row that holds the body before --------------------------------------------------


def _in_two_calls(daemon: Daemon, fake: FakeNotion, known: bool) -> tuple[int, list[int]]:
    """A replace whose revert was broken off twice, a part of the body before written by each;
    the body the second left is `known`, or was edited before it was read."""
    _put(fake, P1, [block("paragraph", "old")])
    assert _append(daemon, DEEP)["ok"] is True
    done = _replace(daemon, "new\n")
    calls = []
    for edited in (False, not known):
        fake.fail("/children$", 400, 1, method="PATCH", after=1, code="validation_error",
                  then=(lambda: fake.put_children(P1, fake._children[P1][:-1])) if edited
                  else lambda: None)
        broken = daemon.revert(done["write_id"])
        assert broken["code"] == "partial_write", broken
        calls.append(broken["write_id"])
    return done["write_id"], calls


@pytest.mark.parametrize("state", ["failed", "done"])
def test_a_body_left_unknown_whose_first_row_is_past_the_keep_names_no_row_for_it(
    daemon: Daemon, fake: FakeNotion, state: str
) -> None:
    """The row of the second call holds a body the first had written to already."""
    write_id, (first, second) = _in_two_calls(daemon, fake, known=False)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = ?, version_after = 'unknown' WHERE id = ?",
                            (state, second))
    _past_keep(daemon, first)
    _theirs(fake)

    said = _refused(daemon, fake, second,
                    "invalid_value" if state == "failed" else "version_conflict")

    assert "'before' of write" not in said, said
    assert said.endswith(
        f"write {second} is one of the reverts that took write {write_id} out in parts, and the "
        f"journal row of the first is {KEPT_NO_MORE}: the body write {write_id} left is no longer "
        "kept; read_body, and bring it back from the page history in Notion"), said


def test_a_call_of_a_revert_gone_on_from_since_names_the_first_of_its_calls(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _before_it, after = _replaced(daemon, fake, old=2, new=12)
    priced(monkeypatch, 8)
    calls = []
    while _row(daemon, write_id)["reverted_by"] is None:
        answer = daemon.revert(write_id)
        assert answer["ok"] is True, answer
        calls.append(answer["write_id"])
    priced(monkeypatch, 100)
    assert len(calls) >= 3
    _theirs(fake)

    said = _refused(daemon, fake, calls[1])

    assert KEPT_NO_MORE not in said, said
    assert f"the body before is in 'before' of write {calls[0]} (tool list_writes)" in said, said
    assert _before(daemon, calls[0]) == after


def test_a_call_of_a_revert_reverted_since_whose_first_is_past_the_keep_says_so(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _before_it, _after = _replaced(daemon, fake, old=2, new=12)
    priced(monkeypatch, 8)
    calls = [answer["write_id"] for answer in _to_the_end(daemon, write_id)]
    priced(monkeypatch, 100)
    assert len(calls) >= 3
    assert daemon.revert(calls[-1])["ok"] is True
    _past_keep(daemon, calls[0])
    _theirs(fake)

    said = _refused(daemon, fake, calls[1], "invalid_value")

    assert (f"write {calls[1]} is one of the reverts that took write {write_id} out in parts, and "
            f"the journal row of the first is {KEPT_NO_MORE}") in said, said


def test_a_first_call_that_holds_another_body_is_not_said_to_be_past_the_keep(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, (first, second) = _in_two_calls(daemon, fake, known=True)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET version_before = 'x' WHERE id = ?", (first,))

    said = _refused(daemon, fake, second, "invalid_value")

    assert KEPT_NO_MORE not in said, said
    assert (f"write {second} is one of the reverts that took write {write_id} out in parts, and "
            f"no journal row of theirs holds the body write {write_id} left") in said, said


def _put_back_and_reverted_anew(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> tuple[int, list[int], list[int], str]:
    """A replace whose revert was itself reverted after two of its calls, and which was then
    reverted in several calls more: the write, the rows of the two and of those, and the body
    the write left."""
    write_id, _before_it, after = _replaced(daemon, fake, old=2, new=12)
    priced(monkeypatch, 8)
    calls = [daemon.revert(write_id) for _ in range(2)]
    assert all(answer["ok"] and answer["left"] for answer in calls), calls
    priced(monkeypatch, 100)
    assert daemon.revert(calls[-1]["write_id"])["ok"] is True
    assert daemon.read_ok()["markdown"] == after
    priced(monkeypatch, 8)
    anew = [answer["write_id"] for answer in _to_the_end(daemon, write_id)]
    priced(monkeypatch, 100)
    assert len(anew) >= 3
    return write_id, [answer["write_id"] for answer in calls], anew, after


def test_a_revert_made_in_parts_again_begins_from_its_own_first_call(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The calls before the write was put back count for nothing: of them the first is past the
    keep here, and the second holds a body the first had moved."""
    _write_id, calls, anew, after = _put_back_and_reverted_anew(daemon, fake, monkeypatch)
    _past_keep(daemon, calls[0])

    answer = daemon.revert(anew[-1])

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == after


def test_a_call_of_a_revert_goes_on_from_the_one_before_it_though_that_was_reverted_since(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first call is reverted by the write right after the second: the body it left was
    brought back by hand. The second read a body the first had moved."""
    write_id, _before_it, after = _replaced(daemon, fake, old=2, new=12)
    priced(monkeypatch, 8)
    first = daemon.revert(write_id)
    left = list(fake._children[P1])
    second = daemon.revert(write_id)
    assert first["left"] and second["left"], (first, second)
    priced(monkeypatch, 100)
    fake.put_children(P1, left)
    undone = daemon.revert(first["write_id"])
    assert (undone["ok"], undone["write_id"]) == (True, second["write_id"] + 1), undone

    said = _refused(daemon, fake, second["write_id"])

    assert f"replace_body with 'before' of write {first['write_id']} " in said, said
    assert _before(daemon, first["write_id"]) == after


@pytest.mark.parametrize("trimmed", ["before it was put back", "after the call"])
def test_a_body_no_row_holds_is_not_said_to_be_past_the_keep_for_a_call_of_another_revert(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, trimmed: str
) -> None:
    """The calls of one revert say nothing of the body another begins from; nor does a call
    after the one asked, past the keep before it by a clock set back."""
    write_id, calls, anew, _after = _put_back_and_reverted_anew(daemon, fake, monkeypatch)
    _past_keep(daemon, calls[0] if trimmed == "before it was put back" else anew[2])
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET version_before = 'x' WHERE id = ?", (anew[0],))

    said = _refused(daemon, fake, anew[1], "invalid_value")

    assert KEPT_NO_MORE not in said, said
    assert f"no journal row of theirs holds the body write {write_id} left" in said, said


def test_a_revert_that_wrote_blocks_too_is_not_told_as_one_that_only_took_some_out(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The row of an older process, which wrote the whole body back in one call: its blocks are
    others now, and to append those of the write again would leave these beside them."""
    _put(fake, P1, [block("paragraph", "stands")])
    write_id = _append(daemon, "a\n\nb\n")["write_id"]
    held, left_by_append = daemon.read_ok()["markdown"], _row(daemon, write_id)["version_after"]
    _put(fake, P1, [block("paragraph", "stands")])
    by = journaled_revert(
        daemon, write_id, "done", before_json=json.dumps(held), version_before=left_by_append,
        after_json=json.dumps({"written": 1, "of": 1, "trashed": 3, "of_old": 3}),
        version_after=daemon.read_ok()["body_version"])
    _theirs(fake)

    said = _refused(daemon, fake, by)

    assert f"replace_body with 'before' of write {by} (tool list_writes)" in said, said
    assert "where they stood" not in said, said


# -- a refusal of another kind -----------------------------------------------------------


@pytest.mark.parametrize("unknown", [False, True], ids=["replace", "put back unknown"])
def test_a_body_that_could_not_be_read_is_not_said_to_be_edited(
    daemon: Daemon, fake: FakeNotion, unknown: bool
) -> None:
    if unknown:
        _done, undone, _ids = _undone(daemon, fake, [block("paragraph", "one")], "end")
        write_id = undone["write_id"]
        fake.fail(APPENDS, 502, 1, method="PATCH", applied=True)
        assert daemon.revert(write_id)["code"] == "outcome_unknown"
    else:
        write_id = _replaced(daemon, fake, old=3, new=2)[0]
    fake.fail("/children$", 400, 1, method="GET")

    said = _refused(daemon, fake, write_id, "notion_error")

    assert "carried over" not in said and "may have been changed" not in said, said
