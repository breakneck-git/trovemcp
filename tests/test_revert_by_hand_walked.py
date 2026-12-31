"""The way by hand a refused `revert` of a write of a body names, taken word for word: the body
before the write is on the page once, and what someone edited meanwhile is there still, whether
the edit came before the revert, among its requests or after it. Notion is the fake on
127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import _append
from test_body import block
from test_read_body import _put
from test_revert_edited_by_hand import _before, _refused, _write
from test_revert_replace_broken_off import APPENDS
from test_revert_replace_in_place import _replace, _row, _stopped_before_the_trash

from trove import write_protocol

A_REVERT_S = "any that a revert wrote among them, "
THEIRS = "but none that someone edited, itself or a block inside it, or added since write {}, "
EDITS = ["changed", "added", "inside"]
LIST_WAY = ("which did not hold it; set the list to start at 1 in numbers in Notion, call again, "
            "and set it back; ")


def _edit(fake: FakeNotion, what: str, first: int = 0) -> str | None:
    """Someone's edit of the body, `what` it is, at the first of the blocks that stand from the
    place `first` on: the id of the block of the top level that holds it (None: no edit)."""
    if what == "none":
        return None
    now = list(fake._children[P1])
    theirs = block("paragraph", "theirs")
    at = first
    if what == "changed":
        now[at] = {**now[at], "paragraph": theirs["paragraph"]}
    elif what == "added":
        at += 1
        now.insert(at, theirs)
    else:
        now[at] = {**now[at], "has_children": True}
        fake.put_children(now[at]["id"], [theirs])
    fake.put_children(P1, now)
    return str(now[at]["id"])


def _walk(daemon: Daemon, fake: FakeNotion, said: str, write_id: int, theirs: str | None) -> None:
    """What `said` says of the body before write `write_id`, done to the letter: a block is
    left standing only where the words leave it."""
    named = f"the body before is in 'before' of write {write_id} (tool list_writes): "
    assert named in said, said
    way = said.split(named)[1]
    stood = fake.block_ids(P1)
    parts = _before(daemon, write_id).split("\n\n")
    for at in range(0, len(parts), 60):
        _write(daemon, "append_body", markdown="\n\n".join(parts[at:at + 60]) + "\n")
    gone = stood
    if THEIRS.format(write_id) in way:
        gone = [i for i in stood if i != theirs]
        if A_REVERT_S not in way:  # Added since too, by the words, and left to stand.
            gone = [i for i in gone if i in stood[:3]]
    for at in range(0, len(gone), 60):
        _write(daemon, "delete_blocks", block_ids=gone[at:at + 60])


def _long_replaced(daemon: Daemon, fake: FakeNotion,
                   new: str = "new 0\n\nnew 1\n") -> tuple[int, str]:
    """A replace of a body its revert writes back by two requests: the write, and that body."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(102)])
    before = daemon.read_ok()["markdown"]
    return _replace(daemon, new)["write_id"], before


def _back_once(daemon: Daemon, fake: FakeNotion, before: str, what: str) -> None:
    """The long body `before` stands at the end, once, and of the rest only the edit."""
    now = daemon.read_ok()["markdown"]
    assert now.endswith(before) and now.count("old 0\n") == 1, now
    assert ("theirs" in now) is (what != "none"), now
    assert len(fake.block_ids(P1)) == 102 + (what != "none")


@pytest.mark.parametrize(("how", "what"), [
    *(("among its requests", what) for what in EDITS),
    *(("after it", what) for what in [*EDITS, "none"])])
@pytest.mark.parametrize("told", ["by itself", "by the next"])
def test_the_body_left_unknown_by_a_revert_goes_back_once_with_the_edit_kept(
    daemon: Daemon, fake: FakeNotion, told: str, how: str, what: str
) -> None:
    """A revert that wrote a part of the body before and does not know what it left."""
    write_id, before = _long_replaced(daemon, fake)
    theirs: list[str | None] = []
    if how == "after it":
        fake.fail(APPENDS, 400, 1, method="PATCH", after=1, code="validation_error",
                  then=lambda: fake.fail("/children$", 400, 1, method="GET"))
    else:
        fake.fail(APPENDS, 429, 1, method="PATCH", after=1,
                  then=lambda: theirs.append(_edit(fake, what)))
    broken = daemon.revert(write_id)
    assert broken["code"] == "partial_write", broken
    if how == "after it":
        theirs.append(_edit(fake, what))
    assert daemon.read_ok()["markdown"].count("old 0\n") == 1  # the part it wrote stands

    said = broken["error"] if told == "by itself" \
        else _refused(daemon, fake, write_id, "invalid_value")

    _walk(daemon, fake, said, write_id, theirs[0])
    _back_once(daemon, fake, before, what)


@pytest.mark.parametrize("what", EDITS)
def test_a_part_of_the_body_before_beside_an_edit_goes_and_the_edit_stays(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    write_id, before = _long_replaced(daemon, fake)
    fake.fail(APPENDS, 400, 1, method="PATCH", after=1, code="validation_error")
    assert daemon.revert(write_id)["code"] == "partial_write"
    theirs = _edit(fake, what)

    said = _refused(daemon, fake, write_id)

    assert "left a part of the body before at the end of the page" in said, said
    assert "replace_body" not in said, said
    _walk(daemon, fake, said, write_id, theirs)
    _back_once(daemon, fake, before, what)


class _Wrote:
    """Which write put each block on the page, by a look after each."""

    def __init__(self, daemon: Daemon, fake: FakeNotion) -> None:
        self.daemon, self.fake = daemon, fake
        self.by: dict[str, int] = {}
        self.stood: dict[int, set[str]] = {}

    def after(self, answer: dict) -> int:
        write_id = int(answer["write_id"])
        self.stood[write_id] = set(self.fake.block_ids(P1))
        for block_id in self.stood[write_id]:
            self.by.setdefault(block_id, write_id)
        return write_id

    def walk(self, said: str, began: int, theirs: str) -> None:
        """What `said` says of the body before, which the row `began` holds, done to the letter:
        of what stands, all that stood once the write it counts from ended goes, and all that a
        revert wrote where the words say so."""
        assert f"'before' of write {began} (tool list_writes)" in said, said
        since = re.search(r"or added since write (\d+), in several calls", said)
        assert since is not None, said
        gone = [i for i in self.fake.block_ids(P1) if i in self.stood[int(since[1])]
                or A_REVERT_S in said and i != theirs and self.by.get(i, 0) > min(self.stood)]
        text = _before(self.daemon, began).split("\n\n")
        for at in range(0, len(text), 60):
            _write(self.daemon, "append_body", markdown="\n\n".join(text[at:at + 60]) + "\n")
        for at in range(0, len(gone), 60):
            _write(self.daemon, "delete_blocks", block_ids=gone[at:at + 60])


NEW = "new 0\n\nnew 1\n\nnew 2\n\nnew 3\n"


def _broken_revert(daemon: Daemon, fake: FakeNotion, wrote: _Wrote, op: str,
                   broken: str, new: str = NEW) -> tuple[int, int, str]:
    """A write of a body (`new`) and its revert broken off among the requests `broken`: their rows, and
    the body before the write."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(102)])
    before = daemon.read_ok()["markdown"]
    write_id = wrote.after(_write(daemon, op, markdown=new))
    path, method, landed = {"trashes": ("^/v1/blocks/[^/]+$", "DELETE", 2),
                            "appends": (APPENDS, "PATCH", 1)}[broken]
    fake.fail(path, 400, 1, method=method, after=landed, code="validation_error")
    first = daemon.revert(write_id)
    assert first["code"] == "partial_write", first
    return write_id, wrote.after(first), before


@pytest.mark.parametrize(("op", "broken", "then"), [
    ("append_body", "trashes", "done"), ("replace_body", "trashes", "done"),
    ("replace_body", "appends", "done"), ("replace_body", "appends", "broken off"),
    ("replace_body", "appends", "left unknown")])
def test_what_a_revert_of_a_revert_wrote_anew_is_no_edit_of_someone(
    daemon: Daemon, fake: FakeNotion, op: str, broken: str, then: str
) -> None:
    """The blocks of the write stand twice over: those it wrote, and those written anew."""
    wrote = _Wrote(daemon, fake)
    write_id, by, before = _broken_revert(daemon, fake, wrote, op, broken)
    if then == "broken off":
        fake.fail("^/v1/blocks/[^/]+$", 400, 1, method="DELETE", code="validation_error")
    elif then == "left unknown":
        fake.fail(APPENDS, 502, 1, method="PATCH", applied=True)
    anew = daemon.revert(by)
    assert anew["ok"] is (then == "done"), anew
    left_at = _row(daemon, wrote.after(anew))["version_after"]
    assert left_at is not None and (left_at == "unknown") is (then == "left unknown"), left_at
    theirs = _edit(fake, "added")
    assert theirs is not None

    wrote.walk(_refused(daemon, fake, write_id), write_id, theirs)

    now = daemon.read_ok()["markdown"]
    assert now == f"theirs\n\n{before}", now


@pytest.mark.parametrize("asked", ["the first", "the last"])
def test_what_a_later_revert_of_the_write_wrote_is_no_edit_of_someone(
    daemon: Daemon, fake: FakeNotion, asked: str
) -> None:
    """The revert broken off is reverted after the write was reverted again: the body before
    the write, written by the later one, is to go."""
    wrote = _Wrote(daemon, fake)
    write_id, first, _body = _broken_revert(daemon, fake, wrote, "replace_body", "appends")
    last = daemon.revert(write_id)
    assert last["ok"] is True and last["left"] == [], last
    wrote.after(last)
    theirs = _edit(fake, "added")
    assert theirs is not None

    said = _refused(daemon, fake, first if asked == "the first" else last["write_id"])

    wrote.walk(said, first, theirs)
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{NEW}"


@pytest.mark.parametrize("known", [True, False], ids=["a part of it stands", "not known"])
def test_the_way_of_a_later_call_of_a_revert_is_by_the_body_the_first_found(
    daemon: Daemon, fake: FakeNotion, known: bool
) -> None:
    """The write reverted in two calls, and the revert of the second broken off: the row of the
    second holds a body the first had moved."""
    wrote = _Wrote(daemon, fake)
    long = "\n\n".join(f"new {n}" for n in range(102)) + "\n"
    write_id, first, _body = _broken_revert(daemon, fake, wrote, "replace_body", "trashes", long)
    second = daemon.revert(write_id)
    assert second["ok"] is True and second["left"] == [], second
    wrote.after(second)
    fake.fail(APPENDS, 400, 1, method="PATCH", after=1, code="validation_error",
              then=(lambda: None) if known
              else lambda: fake.fail("/children$", 400, 1, method="GET"))
    part = daemon.revert(second["write_id"])
    assert part["code"] == "partial_write", part
    wrote.after(part)
    theirs = _edit(fake, "added")
    assert theirs is not None

    said = _refused(daemon, fake, second["write_id"],
                    "version_conflict" if known else "invalid_value")

    assert f"write {part['write_id']}, " in said, said
    assert ("left a part of the body before at the end of the page" in said) is known, said
    wrote.walk(said, first, theirs)
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{long}"


@pytest.mark.parametrize("ended_as", ["failed", "done"])
@pytest.mark.parametrize("write", ["done", "broken off"])
def test_an_edit_that_ended_a_revert_is_added_since_the_write_named(
    daemon: Daemon, fake: FakeNotion, write: str, ended_as: str
) -> None:
    """The revert knows the version it left, that of a body without the edit it ended at. One
    of an older process that read the edit after its last request is done, that body not known."""
    _put(fake, P1, [block("paragraph", "old 0"), block("paragraph", "old 1")])
    wrote = _Wrote(daemon, fake)
    if write == "broken off":
        fake.fail("^/v1/blocks/[^/]+$", 400, 1, method="DELETE", after=1,
                  code="validation_error")
    replaced = _replace(daemon, NEW)
    assert replaced["ok"] is (write == "done"), replaced
    write_id = wrote.after(replaced)
    stood = daemon.read_ok()["markdown"]
    theirs: list[str] = []

    def someone() -> None:
        _edit(fake, "changed")
        theirs.append(str(_edit(fake, "added")))

    fake.fail("^/v1/blocks/[^/]+$", 429, 1, method="DELETE", after=1, then=someone)
    ended = daemon.revert(write_id)
    assert ended["code"] == "partial_write", ended
    by = wrote.after(ended)
    assert _row(daemon, by)["version_after"] not in (None, "unknown")
    if ended_as == "done":
        with daemon.conn:
            daemon.conn.execute("UPDATE writes SET state = 'done', version_after = 'unknown' "
                                "WHERE id = ?", (by,))

    wrote.walk(_refused(daemon, fake, by), by, theirs[0])

    now = daemon.read_ok()["markdown"]
    assert now.count("theirs") >= 1 and now.endswith(f"\n\n{stood}"), now
    assert now.count("new 0") == 1 and now.count("old 0") == 0, now


def test_an_edit_a_revert_that_only_trashed_did_not_see_is_added_since_the_write_named(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The last call of the revert reads no body after its trashes, among which it was made."""
    wrote = _Wrote(daemon, fake)
    write_id, first, _body = _broken_revert(daemon, fake, wrote, "replace_body", "trashes")
    theirs: list[str] = []

    def someone() -> None:
        if not theirs:
            theirs.append(str(_edit(fake, "added", 50)))

    fake.slow("DELETE", someone)
    last = daemon.revert(write_id)
    assert last["ok"] is True and last["left"] == [] and theirs, last
    wrote.after(last)

    wrote.walk(_refused(daemon, fake, last["write_id"]), first, theirs[0])

    assert daemon.read_ok()["markdown"] == f"theirs\n\n{NEW}"


# -- the block of an update_block --------------------------------------------------------


def _updated(daemon: Daemon, fake: FakeNotion) -> tuple[int, str]:
    """An update of the second of three blocks: its write and the block."""
    _put(fake, P1, [block("paragraph", t) for t in ("above", "old", "below")])
    block_id = fake.block_ids(P1)[1]
    done = _write(daemon, "update_block", block_id=block_id, markdown="new\n")
    return done["write_id"], block_id


UPDATE_WAY = ("nothing was written: read_body, then update_block block {} with 'before' of write "
              "{} (tool list_writes), any edit of it carried over into it; where the body holds "
              "that block no more, append_body that text where it stood, or, where that was "
              "inside another block, add it there by hand in Notion")


def test_the_text_of_a_block_taken_out_since_goes_back_where_it_stood(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, block_id = _updated(daemon, fake)
    above, _, below = fake._children[P1]
    fake.put_children(P1, [above, below])

    said = _refused(daemon, fake, write_id)

    assert said.endswith(UPDATE_WAY.format(block_id, write_id)), said
    text = _before(daemon, write_id)
    refused = daemon.call(op="update_block", profile="editor", page_id=P1, block_id=block_id,
                          markdown=text, expected_body_version=daemon.read_ok()["body_version"])
    assert refused["code"] == "invalid_value", refused
    _write(daemon, "append_body", markdown=text, position={"after_block": above["id"]})
    assert daemon.read_ok()["markdown"] == "above\n\nold\n\nbelow\n"


# -- an edit between the read of the revert and the repeat of its first request ----------


def _edited_at_the_repeat(daemon: Daemon, fake: FakeNotion, write_id: int, path: str,
                          edit: Callable[[], object]) -> str:
    """What the revert of `write_id` says, its first request answered 429 as `edit` lands:
    nothing of it is written."""
    fake.fail(path, 429, 1, method="PATCH", then=edit)
    answer = daemon.revert(write_id)
    assert (answer["ok"], answer["code"]) == (False, "version_conflict"), answer
    return str(answer["error"])


@pytest.mark.parametrize("what", ["the block", "another", "taken out"])
def test_an_edit_met_at_the_repeat_of_the_revert_of_an_update_is_told_the_same_way(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    write_id, block_id = _updated(daemon, fake)

    def edit() -> None:
        now = list(fake._children[P1])
        if what == "taken out":
            del now[1]
        else:
            at = int(what == "the block")
            now[at] = {**now[at], "paragraph": block("paragraph", "theirs")["paragraph"]}
        fake.put_children(P1, now)

    said = _edited_at_the_repeat(daemon, fake, write_id, f"^/v1/blocks/{block_id}$", edit)

    assert said.endswith(UPDATE_WAY.format(block_id, write_id)), said
    assert _refused(daemon, fake, write_id).endswith(UPDATE_WAY.format(block_id, write_id))


@pytest.mark.parametrize("what", EDITS)
def test_an_edit_met_at_the_repeat_of_the_revert_of_a_replace_is_told_the_same_way(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    _put(fake, P1, [block("paragraph", "a"), block("paragraph", "b")])
    write_id = _replace(daemon, "new\n")["write_id"]

    said = _edited_at_the_repeat(daemon, fake, write_id, APPENDS, lambda: _edit(fake, what))

    way = f"read_body, then replace_body with 'before' of write {write_id} "
    assert f"0 of 2 blocks were written: {way}" in said, said
    usual = _refused(daemon, fake, write_id)
    assert said[said.index(way):] == usual[usual.index(way):]


def test_the_start_of_a_list_set_at_the_repeat_of_the_revert_is_told_the_one_way_that_goes(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "a"), block("paragraph", "b")])
    write_id = _replace(daemon, "1. new\n")["write_id"]
    listed = fake._children[P1][0]["numbered_list_item"]

    said = _edited_at_the_repeat(daemon, fake, write_id, APPENDS,
                                 lambda: listed.update(list_start_index=4))

    assert said.endswith(f"{LIST_WAY}0 of 2 blocks were written"), said
    del listed["list_start_index"]
    assert daemon.revert(write_id)["ok"] is True
    assert daemon.read_ok()["markdown"] == "a\n\nb\n"


def test_the_start_of_a_list_set_at_the_repeat_of_the_revert_of_an_update_is_told_so_too(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("numbered_list_item", "one"), block("paragraph", "old")])
    before, block_id = daemon.read_ok()["markdown"], fake.block_ids(P1)[1]
    write_id = _write(daemon, "update_block", block_id=block_id, markdown="new\n")["write_id"]
    listed = fake._children[P1][0]["numbered_list_item"]

    said = _edited_at_the_repeat(daemon, fake, write_id, f"/v1/blocks/{block_id}$",
                                 lambda: listed.update(list_start_index=4))

    assert said.endswith(f"{LIST_WAY}nothing was written"), said
    del listed["list_start_index"]
    assert daemon.revert(write_id)["ok"] is True
    assert daemon.read_ok()["markdown"] == before


def test_a_first_request_refused_with_the_body_unread_after_is_not_said_to_be_an_edit(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Nobody edited the body: the revert again goes, and no way by hand is named."""
    _put(fake, P1, [block("paragraph", "a"), block("paragraph", "b")])
    write_id = _replace(daemon, "new\n")["write_id"]
    fake.fail(APPENDS, 409, 1, method="PATCH",
              then=lambda: fake.fail("/children$", 400, 1, method="GET"))

    refused = daemon.revert(write_id)

    assert refused["ok"] is False, refused
    assert "0 of 2 blocks were written" in refused["error"], refused
    assert "replace_body" not in refused["error"], refused
    assert daemon.revert(write_id)["ok"] is True
    assert daemon.read_ok()["markdown"] == "a\n\nb\n"


def test_an_edit_met_at_the_repeat_beside_a_part_left_before_names_that_part(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, before = _long_replaced(daemon, fake)
    fake.fail(APPENDS, 400, 1, method="PATCH", after=1, code="validation_error")
    part = daemon.revert(write_id)
    assert part["code"] == "partial_write", part
    theirs: list[str | None] = []

    said = _edited_at_the_repeat(daemon, fake, write_id, APPENDS,
                                 lambda: theirs.append(_edit(fake, "changed")))

    assert (f"0 of 102 blocks were written: write {part['write_id']}, a revert of write "
            f"{write_id} broken off, left a part of the body before at the end of the page"
            ) in said, said
    _walk(daemon, fake, said, write_id, theirs[0])
    _back_once(daemon, fake, before, "changed")


def test_the_start_of_a_list_set_beside_a_part_left_before_is_told_the_one_way_that_goes(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, before = _long_replaced(daemon, fake, "1. new 0\n2. new 1\n")
    fake.fail(APPENDS, 400, 1, method="PATCH", after=1, code="validation_error")
    assert daemon.revert(write_id)["code"] == "partial_write"
    listed = fake._children[P1][0]["numbered_list_item"]
    listed["list_start_index"] = 4

    said = _refused(daemon, fake, write_id)

    assert said.endswith(f"{LIST_WAY}nothing was written"), said
    del listed["list_start_index"]
    assert daemon.revert(write_id)["ok"] is True
    _back_once(daemon, fake, before, "none")


# -- the blocks a revert has still to trash ----------------------------------------------


TO_TRASH = "to trash by hand what the revert left: "


def _trash_by_hand(daemon: Daemon, said: str, touched: str | None) -> list[str]:
    """What `said` says of the blocks left to trash, done to the letter: all it names go, but
    one that holds the edit (`touched`) where the words leave it. The blocks it names."""
    way, named = said.split(TO_TRASH)[1].split(": ")
    assert way.startswith("read_body, then delete_blocks, with its body_version, "), said
    ids = named.split(", ")
    gone = [i for i in ids if i != touched] \
        if "those nobody edited since, themselves or a block inside them, of" in way else ids
    _write(daemon, "delete_blocks", block_ids=gone)
    return ids


@pytest.mark.parametrize("taken", [0, 1], ids=["before the first trash", "after it"])
@pytest.mark.parametrize("what", EDITS)
@pytest.mark.parametrize("wrote", ["append", "replace", "replace stopped before its trashes"])
def test_an_edit_met_as_a_trash_of_a_revert_is_sent_again_is_told_as_the_next_tells_it(
    daemon: Daemon, fake: FakeNotion, wrote: str, what: str, taken: int
) -> None:
    """Of the blocks of the write, those someone edited stay, and all others go."""
    _put(fake, P1, [block("paragraph", "a"), block("paragraph", "b")])
    new, before = "new 0\n\nnew 1\n\nnew 2\n", ["a", "b"]
    if wrote == "append":
        write_id = _write(daemon, "append_body", markdown=new)["write_id"]
        made, at = fake.block_ids(P1)[2:], 2
    elif wrote != "replace":
        write_id, stood, made, _ = _stopped_before_the_trash(daemon, fake, old=2, new=3)
        at, before = len(stood), ["old 0", "old 1"]
    else:
        write_id = _replace(daemon, new)["write_id"]
        made, at = fake.block_ids(P1), 0
    theirs: list[str] = []
    fake.fail("^/v1/blocks/[^/]+$", 429, 1, method="DELETE", after=taken,
              then=lambda: theirs.append(str(_edit(fake, what, at))))

    answer = daemon.revert(write_id)

    if what == "added" and (taken or wrote == "replace"):
        # Part of the revert landed, and none of the blocks it has to trash holds the edit.
        assert answer["ok"] is True, answer
    else:
        assert answer["ok"] is False, answer
        said = answer["error"]
        way = said[said.index(TO_TRASH):]
        usual = _refused(daemon, fake, write_id)
        assert usual[usual.index(TO_TRASH):] == way
        assert _trash_by_hand(daemon, said, theirs[0]) == made[taken:]
    now = daemon.read_ok()["markdown"].split("\n\n")
    assert [part.strip() for part in now if "new" not in part and "theirs" not in part] \
        == before, now
    # What stands of the write is the block someone put theirs in.
    assert len(fake.block_ids(P1)) == 3 and "theirs" in "".join(now), now
    assert "".join(now).count("new") == (what == "inside"), now


def test_an_edit_met_by_a_revert_that_takes_many_calls_names_all_the_blocks_left(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Those left for the calls after too, not only those this call was to trash."""
    monkeypatch.setattr(write_protocol, "trashes_max", lambda: 40)
    _put(fake, P1, [block("paragraph", "a")])
    write_id = _write(daemon, "append_body",
                      markdown="\n\n".join(f"new {n}" for n in range(95)) + "\n")["write_id"]
    made = fake.block_ids(P1)[1:]
    assert daemon.revert(write_id, dry_run=True)["trash"] == 40
    theirs: list[str | None] = []
    fake.fail("^/v1/blocks/[^/]+$", 429, 1, method="DELETE",
              then=lambda: theirs.append(_edit(fake, "changed", 1)))

    answer = daemon.revert(write_id)

    assert (answer["ok"], answer["code"]) == (False, "version_conflict"), answer
    named = answer["error"].split("not yet trashed: ")[1].split(", ")
    assert len(made) == 95 and theirs == made[:1] and named == made


def test_a_body_unread_as_a_trash_of_a_revert_is_sent_again_is_not_said_to_be_an_edit(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Nobody edited the body: the revert again goes, and no way by hand is named."""
    _put(fake, P1, [block("paragraph", "a")])
    write_id = _write(daemon, "append_body", markdown="new 0\n\nnew 1\n")["write_id"]
    fake.fail("^/v1/blocks/[^/]+$", 429, 1, method="DELETE",
              then=lambda: fake.fail("/children$", 400, 1, method="GET"))

    refused = daemon.revert(write_id)

    assert refused["ok"] is False, refused
    assert refused["error"].endswith(f"revert write {write_id} again to trash them"), refused
    assert "by hand" not in refused["error"], refused
    assert daemon.revert(write_id)["ok"] is True
    assert daemon.read_ok()["markdown"] == "a\n"


@pytest.mark.parametrize("met", ["as a trash is sent again", "as the body is read"])
@pytest.mark.parametrize("wrote", ["append", "replace stopped before its trashes"])
def test_the_start_of_a_list_set_before_a_revert_that_only_trashes_is_told_the_one_way(
    daemon: Daemon, fake: FakeNotion, wrote: str, met: str
) -> None:
    items = [block("numbered_list_item", "old 0"), block("paragraph", "old 1")]
    _put(fake, P1, items)
    before = daemon.read_ok()["markdown"]
    if wrote == "append":
        write_id = _write(daemon, "append_body", markdown="new\n")["write_id"]
    else:
        fake.fail(f"/v1/blocks/{fake.block_ids(P1)[0]}$", 400, 1, method="DELETE")
        failed = _replace(daemon, "new\n")
        assert failed["code"] == "partial_write", failed
        write_id = failed["write_id"]
    listed = fake._children[P1][0]["numbered_list_item"]
    if met == "as the body is read":
        listed["list_start_index"] = 4
    else:
        fake.fail("^/v1/blocks/[^/]+$", 429, 1, method="DELETE",
                  then=lambda: listed.update(list_start_index=4))

    answers = [daemon.revert(write_id) for _ in range(2)]

    for answer in answers:
        assert (answer["ok"], answer["code"]) == (False, "version_conflict"), answer
        assert "read" not in answer["error"].split(LIST_WAY)[1], answer
    assert "old 0" in daemon.read_ok()["markdown"] and "new" in daemon.read_ok()["markdown"]
    del listed["list_start_index"]
    assert daemon.revert(write_id)["ok"] is True
    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside an edit"])
@pytest.mark.parametrize("wrote", ["append", "replace", "replace stopped before its trashes"])
def test_the_start_of_a_list_set_once_a_part_of_a_revert_landed_is_told_as_the_next_tells_it(
    daemon: Daemon, fake: FakeNotion, wrote: str, beside: bool
) -> None:
    """The list is among the blocks left to trash. The next revert names one way: to set the
    list back, or, where another block was edited too, to trash by hand."""
    _put(fake, P1, [block("paragraph", "a"), block("paragraph", "b")])
    before = daemon.read_ok()["markdown"]
    new = "new 0\n\n1. new 1\n\nnew 2\n"
    if wrote == "append":
        write_id = _write(daemon, "append_body", markdown=new)["write_id"]
    elif wrote == "replace":
        write_id = _replace(daemon, new)["write_id"]
    else:
        fake.fail(f"/v1/blocks/{fake.block_ids(P1)[0]}$", 400, 1, method="DELETE")
        failed = _replace(daemon, new)
        assert failed["code"] == "partial_write", failed
        write_id = failed["write_id"]
    listed = next(b for b in fake._children[P1] if b["type"] == "numbered_list_item")
    at = fake.block_ids(P1).index(listed["id"])

    def someone() -> None:
        listed["numbered_list_item"]["list_start_index"] = 4
        if beside:
            _edit(fake, "changed", fake.block_ids(P1).index(listed["id"]) + 1)

    fake.fail("^/v1/blocks/[^/]+$", 429, 1, method="DELETE", after=1, then=someone)

    own = daemon.revert(write_id)
    usual = _refused(daemon, fake, write_id)

    assert at >= 1 and (own["ok"], own["code"]) == (False, "partial_write"), own
    assert "1 of the 3 blocks were trashed" in own["error"], own
    assert "nothing was written" not in own["error"], own
    if not beside:
        stand = fake.block_ids(P1)
        left = ", ".join(stand[stand.index(listed["id"]):][:2])
        wrote_first = "2 of 2 blocks were written, " if wrote == "replace" else ""
        assert own["error"].endswith(
            f"{LIST_WAY}{wrote_first}1 of the 3 blocks were trashed, 2 of the "
            f"{wrote.split()[0]}'s left ({left})"), own
        assert usual.endswith(f"{LIST_WAY}nothing was written"), usual
    for said in (own["error"], usual):
        assert (LIST_WAY in said) is not beside and (TO_TRASH in said) is beside, said
    named = f"block {listed['id']} has changed since the body was read" in own["error"]
    assert named is beside, own
    if not beside:
        del listed["numbered_list_item"]["list_start_index"]
        assert daemon.revert(write_id)["ok"] is True
        assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("held", [4, 2], ids=["all in one call", "in two calls"])
@pytest.mark.parametrize("taken", [0, 1], ids=["before the first trash", "after it"])
@pytest.mark.parametrize("wrote", ["append", "replace stopped before its trashes"])
def test_the_start_of_a_list_is_not_said_to_be_set_back_with_a_block_to_trash_gone(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, wrote: str, taken: int,
    held: int
) -> None:
    """One like it stands in its place, so that the body but for the list is as it was left; a
    revert finds the blocks it trashes by their ids, and with the list set back would not go."""
    monkeypatch.setattr(write_protocol, "trashes_max", lambda: held)
    _put(fake, P1, [block("paragraph", "a"), block("paragraph", "b")])
    new = "new 0\n\n1. new 1\n\nnew 2\n\nnew 3\n"
    if wrote == "append":
        write_id = _write(daemon, "append_body", markdown=new)["write_id"]
    else:
        fake.fail(f"/v1/blocks/{fake.block_ids(P1)[0]}$", 400, 1, method="DELETE")
        failed = _replace(daemon, new)
        assert failed["code"] == "partial_write", failed
        write_id = failed["write_id"]
    texts = [json.dumps(b) for b in fake._children[P1]]
    made = [fake.block_ids(P1)[next(n for n, text in enumerate(texts) if f"new {k}" in text)]
            for k in range(4)]
    listed = next(b for b in fake._children[P1] if b["id"] == made[1])
    like = "00000000-0000-4000-8000-000000000777"

    def someone() -> None:
        listed["numbered_list_item"]["list_start_index"] = 4
        fake.put_children(P1, [{**b, "id": like} if b["id"] == made[2] else b
                               for b in fake._children[P1]])

    fake.fail("^/v1/blocks/[^/]+$", 429, 1, method="DELETE", after=taken, then=someone)

    own = daemon.revert(write_id)
    usual = _refused(daemon, fake, write_id)

    assert (own["ok"], own["code"]) == (False, "partial_write" if taken else "version_conflict")
    way = own["error"][own["error"].index(TO_TRASH):]
    for said in (own["error"], usual):
        assert said.endswith(way) and "set the list to start at 1" not in said, said
    left = way.split("not yet trashed: ")[1].split(", ")
    assert left == made[taken:], own
    del listed["numbered_list_item"]["list_start_index"]
    assert _refused(daemon, fake, write_id).endswith(way)
    listed["numbered_list_item"]["list_start_index"] = 4
    stand = fake.block_ids(P1)
    _write(daemon, "delete_blocks", block_ids=[i for i in left if i in stand and i != made[1]])
    assert fake.block_ids(P1) == [i for i in stand if i in (made[1], like) or i not in made]
    assert daemon.read_ok()["markdown"].count("new") == 2


@pytest.mark.parametrize(("op", "ends"), [
    ("replace_body", "0 of 1 blocks were written"), ("update_block", "nothing was written"),
    ("delete_blocks", "0 of the 1 blocks were trashed, 1 left ({})")])
def test_the_start_of_a_list_set_before_a_write_is_sent_again_is_told_with_no_step_after(
    daemon: Daemon, fake: FakeNotion, op: str, ends: str
) -> None:
    """A write that is no revert names the version it was read at: it is told both ways to go."""
    _put(fake, P1, [block("numbered_list_item", "a"), block("paragraph", "b")])
    listed, last = fake._children[P1][0]["numbered_list_item"], fake.block_ids(P1)[1]
    asked: dict[str, dict[str, object]] = {
        "replace_body": {"markdown": "new\n"},
        "update_block": {"block_id": last, "markdown": "new\n"},
        "delete_blocks": {"block_ids": [last]}}
    call = {"op": op, "profile": "editor", "page_id": P1, **asked[op],
            "expected_body_version": daemon.read_ok()["body_version"]}
    fake.fail("^/v1/blocks/", 429, 1, method="DELETE" if op == "delete_blocks" else "PATCH",
              then=lambda: listed.update(list_start_index=4))

    answer = daemon.call(**call)

    assert (answer["ok"], answer["code"]) == (False, "version_conflict"), answer
    assert answer["error"].endswith(
        "read it again with read_body and write against its body_version, or set the list to "
        "start at 1 in numbers in Notion, call again, and set it back; "
        + ends.format(last)), answer
    del listed["list_start_index"]
    assert daemon.call(**call)["ok"] is True


def test_the_start_of_a_list_set_among_the_requests_of_a_delete_is_an_edit_as_any(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The same delete called again is refused, for a block of it is in the trash: it is not
    said to go once the list is set back."""
    _put(fake, P1, [block("paragraph", "a"), block("numbered_list_item", "b"),
                    block("paragraph", "c")])
    listed = fake._children[P1][1]["numbered_list_item"]
    fake.fail("^/v1/blocks/[^/]+$", 429, 1, method="DELETE", after=1,
              then=lambda: listed.update(list_start_index=4))

    answer = daemon.call(op="delete_blocks", profile="editor", page_id=P1,
                         block_ids=fake.block_ids(P1)[:2],
                         expected_body_version=daemon.read_ok()["body_version"])

    assert (answer["ok"], answer["code"]) == (False, "partial_write"), answer
    assert "1 of the 2 blocks were trashed" in answer["error"], answer
    assert "has changed since the body was read" in answer["error"], answer
    assert "call again" not in answer["error"], answer


# -- the body before is lost -------------------------------------------------------------


@pytest.mark.parametrize("since", ["nothing", "an edit", "the start of a list set"])
def test_a_lost_body_before_beside_a_part_of_it_is_told_to_come_from_the_page_history(
    daemon: Daemon, fake: FakeNotion, since: str
) -> None:
    """An append journaled before the ids of its blocks were kept: its revert is by the body
    before, which no body the page may hold now brings back."""
    _put(fake, P1, [block("numbered_list_item", "one"),
                    *(block("paragraph", f"old {n}") for n in range(102))])
    write_id = _append(daemon, "new\n", position="start")["write_id"]
    after = json.loads(_row(daemon, write_id)["after_json"])
    del after["made"]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(after), write_id))
    fake.fail(APPENDS, 400, 1, method="PATCH", after=1, code="validation_error")
    part = daemon.revert(write_id)
    assert part["code"] == "partial_write", part
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?",
                            (json.dumps(None), write_id))
    if since == "an edit":
        _edit(fake, "added")
    elif since != "nothing":
        listed = next(b for b in fake._children[P1] if b["type"] == "numbered_list_item")
        listed["numbered_list_item"]["list_start_index"] = 4

    said = _refused(daemon, fake, write_id, "invalid_value")

    assert "set the list" not in said and "read it again" not in said, said
    assert said.endswith(
        f"this call wrote nothing, but write {part['write_id']}, a revert of write {write_id} "
        "broken off, left a part of that body at the end of the page: put the body back by hand "
        "from the page history in Notion"), said


def test_a_lost_body_before_beside_an_edit_is_told_to_come_from_the_page_history(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id = _stopped_before_the_trash(daemon, fake, old=3, new=2)[0]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?",
                            (json.dumps(None), write_id))
    _edit(fake, "added")

    said = _refused(daemon, fake, write_id)

    assert said.endswith("; nothing was written: put the body back by hand from the page history "
                         "in Notion"), said
