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
from test_revert_append_put_back import _past_keep
from test_revert_edited_by_hand import _before, _refused, _write
from test_revert_replace_broken_off import APPENDS
from test_revert_replace_in_place import _replace, _row, _stopped_before_the_trash

from trove import write_protocol
from trove.sync.write_journal import LANDED_THEN_FAILED, Journal

BUT_THEIRS = (
    "but none that someone else edited, itself or a block inside it, or added once write {} "
    "began, in several calls if there are many; ")
# What tells the blocks the first write wrote, one that made any: their ids, or a row that holds
# their text, or nothing in the journal.
SAME_TEXT = ("; only the page history in Notion tells one from a block someone added with the "
             "same text")
NAMES = (r"'(?:made|written_ids)' in 'after' of write \d+(?: and of write \d+)* names them "
         r"\(list_writes id=\d+(?:, id=\d+)*\)")
OF_THE_FIRST = (
    r"(?:any that write (?P<first>\d+) itself wrote among them \((?:(?P<made>'made' in 'after' of "
    r"it names them)(?:, their text is in 'before' of write \d+)?(?P<but>, but for those of a "
    r"request whose answer its row does not hold: the journal does not hold the text of these, only "
    r"the page history in Notion tells one from a block someone added, and one in doubt stays)?|"
    rf"(?P<ids>{NAMES})|(?:{NAMES}; )?their text is in 'before' of write "
    rf"(?P<found>\d+)(?:{SAME_TEXT})?|(?P<lost>the journal does not "
    r"hold their text: only the page history in Notion tells one from a block someone added, and "
    r"one in doubt stays))\), )?")
# What tells the blocks a revert wrote, where one may have: the rows that name them, and those
# that hold their text.
OF_A_REVERT = re.compile(
    r"\(read_body with_ids names them\), " + OF_THE_FIRST +
    rf"(?:any that a revert wrote among them \((?P<named>{NAMES}(?: and {NAMES})*"
    r"(?:, but for those of (?P<unnamed>write \d+(?: and of write \d+)*))?; )?(?:their text is "
    r"in 'before' of (?P<rows>write \d+(?: and of write \d+)*)(?P<some>, but for some whose text "
    rf"the journal no longer holds)?|the journal no longer holds their text)(?:{SAME_TEXT})?\), )?"
    r"but none that ")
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
        kind = now[at]["type"]
        now[at] = {**now[at], kind: {
            **now[at][kind], "rich_text": theirs["paragraph"]["rich_text"]}}
    elif what == "added":
        at += 1
        now.insert(at, theirs)
    else:
        now[at] = {**now[at], "has_children": True}
        fake.put_children(now[at]["id"], [theirs])
    fake.put_children(P1, now)
    return str(now[at]["id"])


def _told_by(said: str) -> list[int]:
    """The writes `said` names for the text of what a revert wrote; none: it speaks of no such."""
    told = OF_A_REVERT.search(said)
    assert told is not None, said
    return [int(row) for row in re.findall(r"\d+", told["rows"] or "")]


def _walk(daemon: Daemon, fake: FakeNotion, said: str, row: int, wrote: str) -> None:
    """The way `said` names to the body before that the row `row` holds, done to the letter: that
    body at the end, in pieces, then all that stood before it to the trash but what someone else
    edited or added since the first write of the page began. What a caller goes by who made none
    of the writes is `said` alone: a block is no one else's where its text, and that of each block
    inside it, is in the body before the first write, or in 'before' of a write named for it. What
    that write `wrote` only the page history tells, and it is asked for where `said` names it, or
    for how a block the journal names by its id stood."""
    since = daemon.writes()[0]["id"]
    assert f"'before' of write {row} (tool list_writes)" in said, said
    assert BUT_THEIRS.format(since) in said, said
    told = OF_A_REVERT.search(said)
    assert told is not None and told["first"] in (None, str(since)), said
    rows = [since, *_told_by(said), *([int(told["found"])] if told["found"] else [])]
    key = "made" if told["made"] else "written_ids"
    made = json.loads(_row(daemon, since)["after_json"])[key] if told["made"] or told["ids"] else []

    def texts(*bodies: str) -> set[str]:
        return {text.strip() for body in bodies for text in body.split("\n\n")}

    ours = texts(*(_before(daemon, n) for n in rows), *([wrote] if told["lost"] or told["but"] else []))

    def no_one_elses(held: dict, known: set[str]) -> bool:
        return held["paragraph"]["rich_text"][0]["plain_text"] in known \
            and all(no_one_elses(b, known) for b in fake._children.get(held["id"], []))

    gone = [b["id"] for b in fake._children[P1]
            if no_one_elses(b, texts(wrote) if b["id"] in made else ours)]
    parts = _before(daemon, row).split("\n\n")
    for at in range(0, len(parts), 60):
        _write(daemon, "append_body", markdown="\n\n".join(parts[at:at + 60]) + "\n")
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
    if how == "after it":
        fake.fail(APPENDS, 400, 1, method="PATCH", after=1, code="validation_error",
                  then=lambda: fake.fail("/children$", 400, 1, method="GET"))
    else:
        fake.fail(APPENDS, 429, 1, method="PATCH", after=1,
                  then=lambda: _edit(fake, what))
    broken = daemon.revert(write_id)
    assert broken["code"] == "partial_write", broken
    if how == "after it":
        _edit(fake, what)
    assert daemon.read_ok()["markdown"].count("old 0\n") == 1  # the part it wrote stands

    if told == "by the next" and what == "none":
        # It reads the body the one before could not, finds it as that one left it, and goes on.
        assert daemon.revert(write_id)["ok"] is True
    else:
        # The body as read is held to what the row keeps of the one left (`left_as`); an edit
        # among the requests was there by then, and the row keeps nothing to tell it by.
        code = "version_conflict" if how == "after it" else "invalid_value"
        said = broken["error"] if told == "by itself" \
            else _refused(daemon, fake, write_id, code)
        assert _told_by(said) == [write_id], said
        _walk(daemon, fake, said, write_id, "new 0\n\nnew 1\n")
    _back_once(daemon, fake, before, what)


@pytest.mark.parametrize("what", EDITS)
def test_a_part_of_the_body_before_beside_an_edit_goes_and_the_edit_stays(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    write_id, before = _long_replaced(daemon, fake)
    fake.fail(APPENDS, 400, 1, method="PATCH", after=1, code="validation_error")
    assert daemon.revert(write_id)["code"] == "partial_write"
    _edit(fake, what)

    said = _refused(daemon, fake, write_id)

    assert "left a part of the body before at the end of the page" in said, said
    assert "replace_body" not in said, said
    _walk(daemon, fake, said, write_id, "new 0\n\nnew 1\n")
    _back_once(daemon, fake, before, what)


NEW = "new 0\n\nnew 1\n\nnew 2\n\nnew 3\n"


def _broken_revert(daemon: Daemon, fake: FakeNotion, op: str, broken: str,
                   new: str = NEW, old: int = 102) -> tuple[int, int, str]:
    """A write of a body (`new`) and its revert broken off among the requests `broken`: their rows, and
    the body before the write, of `old` blocks."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(old)])
    before = daemon.read_ok()["markdown"]
    write_id = _write(daemon, op, markdown=new)["write_id"]
    path, method, landed = {"trashes": ("^/v1/blocks/[^/]+$", "DELETE", 2),
                            "appends": (APPENDS, "PATCH", 1)}[broken]
    fake.fail(path, 400, 1, method=method, after=landed, code="validation_error")
    first = daemon.revert(write_id)
    assert first["code"] == "partial_write", first
    return write_id, first["write_id"], before


@pytest.mark.parametrize(("op", "broken", "then"), [
    ("append_body", "trashes", "done"), ("replace_body", "trashes", "done"),
    ("replace_body", "appends", "done"), ("replace_body", "appends", "broken off"),
    ("replace_body", "appends", "left unknown")])
def test_what_a_revert_of_a_revert_wrote_anew_is_no_edit_of_someone(
    daemon: Daemon, fake: FakeNotion, op: str, broken: str, then: str
) -> None:
    """The blocks of the write stand twice over: those it wrote, and those written anew."""
    write_id, by, before = _broken_revert(daemon, fake, op, broken)
    if then == "broken off":
        fake.fail("^/v1/blocks/[^/]+$", 400, 1, method="DELETE", code="validation_error")
    elif then == "left unknown":
        fake.fail(APPENDS, 502, 1, method="PATCH", applied=True)
    anew = daemon.revert(by)
    assert anew["ok"] is (then == "done"), anew
    left_at = _row(daemon, anew["write_id"])["version_after"]
    assert left_at is not None and (left_at == "unknown") is (then == "left unknown"), left_at
    _edit(fake, "added")

    # With the body it left not known, whether anyone edited it is not known either.
    said = _refused(daemon, fake, write_id,
                    "invalid_value" if then == "left unknown" else "version_conflict")

    _walk(daemon, fake, said, write_id, NEW)
    now = daemon.read_ok()["markdown"]
    assert now == f"theirs\n\n{before}", now


@pytest.mark.parametrize("asked", ["the first", "the last"])
def test_what_a_later_revert_of_the_write_wrote_is_no_edit_of_someone(
    daemon: Daemon, fake: FakeNotion, asked: str
) -> None:
    """The revert broken off is reverted after the write was reverted again: the body before
    the write, written by the later one, is to go."""
    write_id, first, _body = _broken_revert(daemon, fake, "replace_body", "appends")
    last = daemon.revert(write_id)
    assert last["ok"] is True and last["left"] == [], last
    _edit(fake, "added")

    said = _refused(daemon, fake, first if asked == "the first" else last["write_id"])

    _walk(daemon, fake, said, first, NEW)
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{NEW}"


@pytest.mark.parametrize("known", [True, False], ids=["a part of it stands", "not known"])
def test_the_way_of_a_later_call_of_a_revert_is_by_the_body_the_first_found(
    daemon: Daemon, fake: FakeNotion, known: bool
) -> None:
    """The write reverted in two calls, and the revert of the second broken off: the row of the
    second holds a body the first had moved."""
    long = "\n\n".join(f"new {n}" for n in range(102)) + "\n"
    write_id, first, _body = _broken_revert(daemon, fake, "replace_body", "trashes", long)
    second = daemon.revert(write_id)
    assert second["ok"] is True and second["left"] == [], second
    fake.fail(APPENDS, 400, 1, method="PATCH", after=1, code="validation_error",
              then=(lambda: None) if known
              else lambda: fake.fail("/children$", 400, 1, method="GET"))
    part = daemon.revert(second["write_id"])
    assert part["code"] == "partial_write", part
    _edit(fake, "added")

    said = _refused(daemon, fake, second["write_id"])

    assert f"write {part['write_id']}, " in said, said
    assert "left a part of the body before at the end of the page" in said, said
    assert _told_by(said) == [write_id, first], said
    _walk(daemon, fake, said, first, long)
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{long}"


@pytest.mark.parametrize("ended_as", ["failed", "done"])
@pytest.mark.parametrize("write", ["done", "broken off"])
def test_an_edit_that_ended_a_revert_is_left_where_it_stands(
    daemon: Daemon, fake: FakeNotion, write: str, ended_as: str
) -> None:
    """The revert knows the version it left, that of a body without the edit it ended at. One
    of an older process that read the edit after its last request is done, that body not known."""
    _put(fake, P1, [block("paragraph", "old 0"), block("paragraph", "old 1")])
    if write == "broken off":
        fake.fail("^/v1/blocks/[^/]+$", 400, 1, method="DELETE", after=1,
                  code="validation_error")
    replaced = _replace(daemon, NEW)
    assert replaced["ok"] is (write == "done"), replaced
    write_id = replaced["write_id"]
    stood = daemon.read_ok()["markdown"]

    def someone() -> None:
        _edit(fake, "changed")
        _edit(fake, "added")

    fake.fail("^/v1/blocks/[^/]+$", 429, 1, method="DELETE", after=1, then=someone)
    ended = daemon.revert(write_id)
    assert ended["code"] == "partial_write", ended
    by = ended["write_id"]
    assert _row(daemon, by)["version_after"] not in (None, "unknown")
    if ended_as == "done":
        with daemon.conn:
            daemon.conn.execute("UPDATE writes SET state = 'done', version_after = 'unknown' "
                                "WHERE id = ?", (by,))

    _walk(daemon, fake, _refused(daemon, fake, by), by, NEW)

    assert daemon.read_ok()["markdown"] == f"theirs\n\ntheirs\n\n{stood}"


def _someone_adds(daemon: Daemon, fake: FakeNotion, call: Callable[[], dict], place: str,
                  ) -> dict:
    """The answer of `call`, a block added near the end of the page at its request `place`: a
    method and how many like it go before, a read being one after the first PATCH."""
    method, nth = place.split()
    seen = {"PATCH": 0, "DELETE": 0, "GET": 0}

    def met(which: str) -> Callable[[], None]:
        def then() -> None:
            seen[which] += which != "GET" or seen["PATCH"] > 0
            if which == method and seen[which] == int(nth) + 1:
                seen[which] += 1
                _edit(fake, "added", len(fake.block_ids(P1)) - 2)
        return then

    for which in seen:
        fake.slow(which, met(which))
    answer = call()
    for which in seen:
        fake.slow(which, lambda: None)
    assert "theirs" in daemon.read_ok()["markdown"], answer
    return answer


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
@pytest.mark.parametrize(("held", "asked"), [
    (None, "the write"), (None, "that revert"), (2, "that revert")],
    ids=["the write", "that revert", "that revert with some left"])
def test_an_edit_among_the_trashes_of_a_revert_that_wrote_first_is_left_where_it_stands(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, asked: str,
    held: int | None
) -> None:
    """The write reverted, the revert broken off, and that one reverted: it writes the blocks of
    the write anew, and reads no body after its trashes, among which the edit was made."""
    write_id, by, before = _broken_revert(daemon, fake, op, "trashes")
    stood = daemon.read_ok()["markdown"]
    with monkeypatch.context() as one_call:
        if held is not None:
            one_call.setattr(write_protocol, "trashes_max", lambda: held)
        anew = _someone_adds(daemon, fake, lambda: daemon.revert(by), "DELETE 1")
    assert anew["ok"] is True and bool(anew["left"]) is (held is not None), anew
    row, back = (write_id, before) if asked == "the write" else (anew["write_id"], stood)

    said = _refused(daemon, fake, row)

    _walk(daemon, fake, said, row, NEW)
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{back}"


@pytest.mark.parametrize("place", ["PATCH 0", "DELETE 0", "DELETE 2", "GET 0"])
def test_an_edit_among_the_requests_of_a_replace_is_left_where_it_stands(
    daemon: Daemon, fake: FakeNotion, place: str
) -> None:
    """The block stood in the body as the write ended, and is none of its own."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(102)])
    before = daemon.read_ok()["markdown"]
    version = daemon.read_ok()["body_version"]
    made = _someone_adds(daemon, fake, lambda: daemon.call(
        op="replace_body", profile="editor", page_id=P1, markdown=NEW,
        expected_body_version=version), place)

    said = _refused(daemon, fake, made["write_id"])

    _walk(daemon, fake, said, made["write_id"], NEW)
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{before}"


def test_an_edit_a_revert_that_only_trashed_did_not_see_is_left_where_it_stands(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The last call of the revert reads no body after its trashes, among which it was made."""
    write_id, first, _body = _broken_revert(daemon, fake, "replace_body", "trashes")
    last = _someone_adds(daemon, fake, lambda: daemon.revert(write_id), "DELETE 0")
    assert last["ok"] is True and last["left"] == [], last

    _walk(daemon, fake, _refused(daemon, fake, last["write_id"]), first, NEW)

    assert daemon.read_ok()["markdown"] == f"theirs\n\n{NEW}"


OPS = pytest.mark.parametrize("op", ["append_body", "replace_body"])


@pytest.mark.parametrize("what", EDITS)
@pytest.mark.parametrize(("op", "told"), [
    ("append_body", "made"), ("replace_body", "found"), ("replace_body", "ids"),
    ("replace_body", "lost")])
def test_what_the_write_itself_wrote_is_told_to_one_who_did_not_make_it(
    daemon: Daemon, fake: FakeNotion, op: str, told: str, what: str
) -> None:
    """By the ids of its blocks; by the row of a revert that found the body as the write left it;
    or by no row, the body edited before any revert of a write whose row keeps no ids, as one of
    an older version. An edit in one of them keeps it."""
    if told in ("ids", "lost"):
        _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
        before = daemon.read_ok()["markdown"]
        write_id = _write(daemon, op, markdown=NEW)["write_id"]
        if told == "lost":
            with daemon.conn:
                daemon.conn.execute("UPDATE writes SET after_json = json_remove(after_json, "
                                    "'$.written_ids') WHERE id = ?", (write_id,))
    else:
        write_id, by, before = _broken_revert(daemon, fake, op, "trashes", old=3)
        assert daemon.revert(by)["ok"] is True
    theirs = _edit(fake, what, len(fake.block_ids(P1)) - 2)

    said = _refused(daemon, fake, write_id)

    way = OF_A_REVERT.search(said)
    assert way is not None and way["first"] == str(write_id) and way[told], said
    _walk(daemon, fake, said, write_id, NEW)
    assert fake.block_ids(P1)[0] == theirs
    now = daemon.read_ok()["markdown"]
    assert now.endswith(before) and len(fake.block_ids(P1)) == 1 + len(before.split("\n\n")), now


def test_nothing_is_said_of_what_a_write_that_wrote_no_block_wrote(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    before = daemon.read_ok()["markdown"]
    write_id = _write(daemon, "replace_body", markdown="")["write_id"]
    fake.put_children(P1, [block("paragraph", "theirs")])

    said = _refused(daemon, fake, write_id)

    assert OF_A_REVERT.search(said) and "itself wrote" not in said, said
    _walk(daemon, fake, said, write_id, "")
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{before}"


def _replaced_not_knowing(daemon: Daemon, fake: FakeNotion, ended: str, markdown: str) -> str:
    """Write 1, a replace of three blocks that does not know the body it left: that was not read
    after it (`unread`), or its first trash had no answer. The body before."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    was = daemon.read_ok()
    if ended == "unread":
        fake.fail("/children$", 401, 99, method="GET", after=1)
    else:
        fake.fail("^/v1/blocks/[^/]+$", 502, 1, method="DELETE", applied=True,
                  then=lambda: fake.fail("^/v1/blocks/", 500, 99, method="GET"))
    daemon.call(op="replace_body", profile="editor", page_id=P1, markdown=markdown,
                expected_body_version=was["body_version"])
    fake.clear_failures()
    row = _row(daemon, 1)
    assert row["version_after"] == "unknown", row
    return str(was["markdown"])


@pytest.mark.parametrize("what", EDITS)
@pytest.mark.parametrize("ended", ["unread", "its trash not answered"])
def test_the_text_of_a_write_that_did_not_know_its_body_is_told_by_the_revert_that_read_it(
    daemon: Daemon, fake: FakeNotion, ended: str, what: str
) -> None:
    before = _replaced_not_knowing(daemon, fake, ended, NEW)
    fake.fail("^/v1/blocks/[^/]+$", 400, 1, method="DELETE", after=2, code="validation_error")
    first = daemon.revert(1)
    assert first["code"] == "partial_write", first
    assert daemon.revert(first["write_id"])["ok"] is True
    theirs = _edit(fake, what, len(fake.block_ids(P1)) - 2)

    said = _refused(daemon, fake, 1)

    way = OF_A_REVERT.search(said)
    assert way is not None and way["found"] == str(first["write_id"]), said
    _walk(daemon, fake, said, 1, NEW)
    assert fake.block_ids(P1)[0] == theirs
    now = daemon.read_ok()["markdown"]
    assert now.endswith(before) and len(fake.block_ids(P1)) == 1 + len(before.split("\n\n")), now


def test_nothing_is_said_of_what_an_empty_replace_whose_trash_was_not_answered_wrote(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Its outcome is not known, but that is of a trash: it wrote no block."""
    before = _replaced_not_knowing(daemon, fake, "its trash not answered", "")
    fake.put_children(P1, [block("paragraph", "theirs")])

    said = _refused(daemon, fake, 1)

    assert OF_A_REVERT.search(said) and "itself wrote" not in said, said
    _walk(daemon, fake, said, 1, "")
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{before}"


@pytest.mark.parametrize("since", ["refused before", "another write"])
@pytest.mark.parametrize(("op", "reverts"), [
    ("replace_body", False), ("append_body", True), ("replace_body", True)])
def test_an_edit_a_later_row_of_the_journal_holds_is_someones_still(
    daemon: Daemon, fake: FakeNotion, op: str, reverts: bool, since: str
) -> None:
    """A revert refused, and a write that followed the edit, found it in the body: it is in
    'before' of theirs. The refusal names the rows that hold what a revert wrote, and with no
    such revert says nothing of one."""
    if reverts:
        write_id, by, before = _broken_revert(daemon, fake, op, "trashes")
        assert daemon.revert(by)["ok"] is True
    else:
        _put(fake, P1, [block("paragraph", "old 0"), block("paragraph", "old 1")])
        before = daemon.read_ok()["markdown"]
        write_id = _write(daemon, op, markdown=NEW)["write_id"]
    _edit(fake, "added")
    if since == "refused before":
        _refused(daemon, fake, write_id)
    else:
        _write(daemon, "append_body", markdown="later\n")

    said = _refused(daemon, fake, write_id)

    assert ("a revert wrote" in said) is reverts, said
    # The revert of the append only trashed; that of the replace wrote the body before too.
    assert _told_by(said) == ([] if not reverts else [by] if op == "append_body"
                              else [write_id, by]), said
    _walk(daemon, fake, said, write_id, NEW)
    later = "" if since == "refused before" else "later\n\n"
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{later}{before}"


def test_a_revert_that_lost_the_answer_to_a_trash_is_not_said_to_have_written(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A replace whose old blocks all stood, reverted in two calls, each of which only trashed;
    the first of them is reverted."""
    write_id, _stood, _new, _body = _stopped_before_the_trash(daemon, fake, old=2, new=4)
    both = daemon.read_ok()["markdown"]
    fake.fail("^/v1/blocks/[^/]+$", 400, 1, method="DELETE", after=2, code="validation_error")
    first = daemon.revert(write_id)["write_id"]
    stood = daemon.read_ok()["markdown"]
    fake.fail("^/v1/blocks/[^/]+$", 502, 1, method="DELETE",
              then=lambda: fake.fail("/v1/blocks/", 500, 9, method="GET"))
    lost = daemon.revert(write_id)
    fake.clear_failures()
    assert lost["code"] == "outcome_unknown", lost
    assert "versions" in json.loads(_row(daemon, lost["write_id"])["after_json"]), lost
    assert daemon.read_ok()["markdown"] == stood
    _edit(fake, "added")

    said = _refused(daemon, fake, first)

    assert "a revert wrote" not in said, said
    _walk(daemon, fake, said, first, both)
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{both}"


@pytest.mark.parametrize("told", ["by itself", "by the next"])
@pytest.mark.parametrize(("op", "asked"), [
    ("replace_body", "the write"), ("append_body", "its revert"), ("replace_body", "its revert")])
def test_what_the_refused_revert_wrote_itself_is_told_by_its_text(
    daemon: Daemon, fake: FakeNotion, op: str, asked: str, told: str
) -> None:
    """It wrote the body before back whole and met the edit as it read that."""
    if asked == "the write":
        _put(fake, P1, [block("paragraph", "old 0"), block("paragraph", "old 1")])
        before = daemon.read_ok()["markdown"]
        row = _write(daemon, op, markdown=NEW)["write_id"]
    else:
        row = _broken_revert(daemon, fake, op, "trashes", old=3)[1]
        before = _before(daemon, row)
    answer = _someone_adds(daemon, fake, lambda: daemon.revert(row), "GET 0")
    assert answer["code"] == "partial_write", answer

    said = answer["error"] if told == "by itself" else _refused(
        daemon, fake, row, "invalid_value")

    assert row in _told_by(said), said
    _walk(daemon, fake, said, row, NEW)
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{before}"


@pytest.mark.parametrize(("op", "asked"), [
    ("replace_body", "the write"), ("append_body", "its revert"), ("replace_body", "its revert")])
@pytest.mark.parametrize("how", ["its daemon stopped", "its answer lost"])
def test_what_a_revert_may_have_written_that_its_row_does_not_say_is_told_by_its_text(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, asked: str,
    how: str
) -> None:
    """Nor does the row say that it sent nothing."""
    if asked == "the write":
        row, before = _long_replaced(daemon, fake, NEW)
    else:
        row = _broken_revert(daemon, fake, op, "trashes",
                             "\n\n".join(f"new {n}" for n in range(102)) + "\n")[1]
        before = _before(daemon, row)
    if how == "its daemon stopped":
        fake.fail(APPENDS, 400, 1, method="PATCH", after=1, code="validation_error")
        with monkeypatch.context() as gone:
            gone.setattr(Journal, "end", lambda *_, **__: 1 / 0)  # the row is ended by no one
            stopped = daemon.revert(row)
        assert _row(daemon, stopped["write_id"])["state"] == "pending", stopped
    else:
        fake.fail(APPENDS, 502, 1, method="PATCH", applied=True)
        lost = daemon.revert(row)
        assert json.loads(_row(daemon, lost["write_id"])["after_json"])["written"] == 0, lost
    _edit(fake, "added")

    said = str(daemon.revert(row)["error"])

    assert "the body it left is not known" in said and row in _told_by(said), said
    _walk(daemon, fake, said, row, "\n\n".join(f"new {n}" for n in range(102)))
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{before}"


def test_a_body_a_revert_put_in_an_empty_one_as_its_daemon_stopped_is_told_by_its_text(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its row says that it left nothing to trash, not that it wrote."""
    _put(fake, P1, [block("paragraph", "old 0"), block("paragraph", "old 1")])
    write_id = _replace(daemon, "")["write_id"]
    update = Journal.update

    def stops(journal: Journal, **kept: str) -> None:
        assert '"copied":true' not in kept.get("after_json", ""), "the daemon stops"
        update(journal, **kept)

    with monkeypatch.context() as gone:
        gone.setattr(Journal, "update", stops)
        gone.setattr(Journal, "end", lambda *_, **__: 1 / 0)
        stopped = daemon.revert(write_id)["write_id"]
    last = daemon.revert(write_id)
    assert last["ok"] is True and last["written"] == 0, last
    assert _row(daemon, stopped)["reason"] == "daemon_stopped"
    _edit(fake, "added")

    assert _told_by(_refused(daemon, fake, last["write_id"])) == [write_id]


@pytest.mark.parametrize("held", ["none", "some", "that of a later call"])
def test_what_a_revert_wrote_whose_text_is_no_longer_held_is_said_to_be_so(
    daemon: Daemon, fake: FakeNotion, held: str
) -> None:
    """The later call of a revert found a body the first had moved: it holds not all of it."""
    write_id, by, _before_it = _broken_revert(daemon, fake, "replace_body", "trashes", old=3)
    undone = by if held != "that of a later call" else daemon.revert(write_id)["write_id"]
    last = daemon.revert(undone)["write_id"]
    _past_keep(daemon, write_id, by)
    told = []
    some = held == "some"
    if some:
        fake.fail("^/v1/blocks/[^/]+$", 400, 1, method="DELETE", after=1, code="validation_error")
        told = [last, daemon.revert(last)["write_id"]]
        last = daemon.revert(told[-1])["write_id"]
    _edit(fake, "added")

    said = _refused(daemon, fake, last)

    assert _told_by(said) == told, said
    assert ("the journal no longer holds their text; " in said) is not some, said
    assert (", but for some whose text the journal no longer holds; " in said) is some, said


def test_what_only_a_revert_past_the_keep_wrote_is_said_to_be_held_no_longer(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It trashed nothing, so its own revert wrote nothing: that left some of its blocks."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    write_id = _replace(daemon, NEW)["write_id"]
    fake.fail("^/v1/blocks/[^/]+$", 400, 1, method="DELETE", code="validation_error")
    by = daemon.revert(write_id)["write_id"]
    with monkeypatch.context() as one_call:
        one_call.setattr(write_protocol, "trashes_max", lambda: 2)
        last = daemon.revert(by)
    assert last["left"], last
    assert json.loads(_row(daemon, last["write_id"])["after_json"])["written"] == 0, last
    _past_keep(daemon, write_id, by)
    _edit(fake, "added")

    said = _refused(daemon, fake, last["write_id"])

    assert _told_by(said) == [] and "the journal no longer holds their text; " in said, said


@pytest.mark.parametrize(("ended", "trimmed"), [
    ("dry_run", "now"), ("refused", "now"), ("failed", "now"),
    ("dry_run", "by 0.4.0"), ("refused", "by 0.4.0")])
def test_a_revert_past_the_keep_that_sent_nothing_is_not_said_to_have_written(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, ended: str, trimmed: str
) -> None:
    """No text of it is missing from the journal: there never was any. The revert that did it
    wrote none either, for the replace had sent none of the old blocks to the trash. The trim of
    0.4.0 left no word that nothing was sent."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    fake.fail("^/v1/blocks/[^/]+$", 400, 1, method="DELETE", code="validation_error")
    write_id = _replace(daemon, NEW)["write_id"]
    with monkeypatch.context() as short:
        if ended == "refused":
            short.setattr(write_protocol, "CALL_SECONDS_MAX", 0)
        elif ended == "failed":
            fake.fail("^/v1/blocks/", 404, 1, method="GET", code="object_not_found")
        idle = daemon.revert(write_id, dry_run=ended == "dry_run")
    row = _row(daemon, idle["write_id"])
    assert (row["state"], row["after_json"]) == (ended, '{"unsent":true}'), idle
    done = daemon.revert(write_id)
    assert done["ok"] is True and done["written"] == 0, done
    _past_keep(daemon, idle["write_id"])
    if trimmed == "by 0.4.0":
        with daemon.conn:
            daemon.conn.execute("UPDATE writes SET after_json = json_remove(after_json, "
                                "'$.unsent') WHERE id = ?", (idle["write_id"],))
    _edit(fake, "added")

    said = _refused(daemon, fake, done["write_id"])

    assert OF_A_REVERT.search(said) and "a revert wrote" not in said, said


def test_what_a_revert_wrote_as_its_daemon_broke_is_told_by_its_text(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Its row says that a request landed, and counts none."""
    write_id, by, _body = _broken_revert(daemon, fake, "replace_body", "trashes", old=3)
    before = _before(daemon, by)
    anew = daemon.revert(by)
    assert anew["ok"] is True and anew["written"], anew
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET state = 'failed', reason = ?, after_json = ? WHERE id = ?",
            (f"{LANDED_THEN_FAILED}: SystemExit", json.dumps({"written": 0, "of": 5}),
             anew["write_id"]))
        daemon.conn.execute("UPDATE writes SET reverted_by = NULL WHERE id = ?", (by,))
    _edit(fake, "added")

    said = _refused(daemon, fake, by)

    assert _told_by(said) == [write_id, by], said
    _walk(daemon, fake, said, by, NEW)
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{before}"


def test_a_revert_of_a_write_whose_row_went_meanwhile_is_not_told_by_its_text(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """No row says what the revert wrote back then: only its own body before is spoken of."""
    write_id, _before_it = _long_replaced(daemon, fake, NEW)
    by = daemon.revert(write_id)["write_id"]
    daemon.conn.execute("PRAGMA foreign_keys = OFF")
    _edit(fake, "added")

    def gone() -> None:
        with daemon.conn:
            daemon.conn.execute("DELETE FROM writes WHERE id = ?", (write_id,))

    fake.slow("GET", gone)

    said = _refused(daemon, fake, by)

    assert "a revert wrote" not in said and f"added once write {by} began" in said, said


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

    said = _edited_at_the_repeat(daemon, fake, write_id, APPENDS,
                                 lambda: _edit(fake, "changed"))

    assert (f"0 of 102 blocks were written: write {part['write_id']}, a revert of write "
            f"{write_id} broken off, left a part of the body before at the end of the page"
            ) in said, said
    _walk(daemon, fake, said, write_id, "new 0\n\nnew 1\n")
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
        assert "may be in the trash already" not in said, said  # no answer was lost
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


def test_the_start_of_a_list_is_told_beside_a_block_a_lost_trash_took(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The first of the blocks left to trash is in the trash, though its answer was lost: it is
    not one gone from the body, and with the list set back the revert goes on."""
    _put(fake, P1, [block("paragraph", "a")])
    write_id = _write(daemon, "append_body", markdown="new 0\n\nnew 1\n\n1. new 2\n")["write_id"]
    made = fake.block_ids(P1)[1:]
    fake.fail(f"/v1/blocks/{made[1]}$", 502, 1, method="DELETE", applied=True)
    fake.fail(f"/v1/blocks/{made[1]}$", 500, 9, method="GET")
    lost = daemon.revert(write_id)
    fake.clear_failures()
    after = json.loads(_row(daemon, lost["write_id"])["after_json"])
    assert (lost["code"], after["left"], fake.block_ids(P1)[1:]) == (
        "outcome_unknown", made[1:], made[2:]), lost
    listed = fake._children[P1][1]["numbered_list_item"]
    listed["list_start_index"] = 4

    said = _refused(daemon, fake, write_id)

    assert said.endswith(f"{LIST_WAY}nothing was written"), said
    del listed["list_start_index"]
    assert daemon.revert(write_id)["ok"] is True
    assert daemon.read_ok()["markdown"] == "a\n"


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
    del after["made"], after["made_whole"]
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
