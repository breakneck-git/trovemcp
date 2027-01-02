"""A block a write sent to the trash, or a revert of a `delete_blocks` took out of it, with the
answer lost: not moved yet when it was read, and moved later, as the request landed once the
call had ended. However the call ended, it says that its outcome is not known, and a revert goes
on from the body with that block moved and from the body without.

Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from functools import partial

import pytest
from daemon import DS_OTHER, P1, Daemon
from fake_notion import FakeNotion
from test_append_body import Clock, _append, priced, stopped_revert
from test_body import block
from test_body_writes_repeat import _body_gets
from test_delete_blocks import HISTORY, SEE, _delete, _restores
from test_delete_blocks_own_content import _own
from test_delete_blocks_repeat import EDITED, _edit
from test_read_body import _put
from test_revert_replace_broken_off import _left_open
from test_write_body_budget import _each_read_a_second, _least, _wide
from test_write_body_lost_then_next import WRITES, _held
from test_write_killed_body import APPENDS, TEXT, _undone
from test_write_moved_then_trashed import (
    ANOTHER_PAGE,
    _follows,
    _moved,
    _slow_looks,
    _to_trash_there,
    _twenty,
)
from test_write_place_repeat import _going_on
from test_write_stopped import _row
from test_write_trash_window import break_reads

from trove import write_protocol

ENDS = ["no time to send it again", "not read after", "lost twice", "refused after", "page moved"]


def _page_moves(fake: FakeNotion) -> tuple[Callable[[], None], Callable[[], None]]:
    """What moves the page to another database, and what moves it back."""
    page = fake.page(P1)
    stood = copy.deepcopy(page["parent"])
    return (lambda: page.update(parent={**stood, "data_source_id": DS_OTHER}),
            lambda: page.update(parent=stood))


def _three(daemon: Daemon, fake: FakeNotion) -> tuple[int, list[str], str]:
    """The last three of four blocks deleted: the write, their ids and the body before."""
    blocks = [block("paragraph", f"p{n}") for n in range(4)]
    _put(fake, P1, blocks)
    gone = [b["id"] for b in blocks[1:]]
    before = daemon.read_ok()["markdown"]
    return _delete(daemon, gone)["write_id"], gone, before


@pytest.mark.parametrize("late", [False, True], ids=["never lands", "lands late"])
@pytest.mark.parametrize("at", [0, 1])
@pytest.mark.parametrize("end", ENDS)
def test_a_revert_goes_on_after_one_whose_lost_request_may_land_late(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, end: str, at: int,
    late: bool
) -> None:
    write_id, gone, before = _three(daemon, fake)
    path = rf"^/v1/blocks/{gone[at]}$"
    away, home = _page_moves(fake)
    fake.fail(path, 502, 2 if end == "lost twice" else 1, method="PATCH",
              then=away if end == "page moved" else None)
    if end == "no time to send it again":
        # Each block is read before the first is sent, and the lost one after.
        _slow_looks(fake, monkeypatch, [1, 1, 1, 27, 1])
    elif end == "not read after":
        fake.fail(path, 400, 1, method="GET", after=1)
    elif end == "refused after":
        fake.fail(path, 400, 1, method="PATCH", code="validation_error")

    first = daemon.revert(write_id)

    assert first["ok"] is False, first
    row = _row(daemon, first["write_id"])
    assert (first["code"], row["state"]) == ("outcome_unknown", "unknown"), first
    assert f"at least {at} of the 3 blocks were taken out of the trash" in first["error"]
    assert f"the answer to taking block {gone[at]} out of the trash was lost" in first["error"]
    assert end == "not read after" or (
        "the block was still in the trash when last read" in first["error"]), first
    assert "nothing was written" not in first["error"], first
    assert first["error"].endswith(
        f"revert write {write_id} again to take them out of the trash"), first
    fake.clear_failures()
    home()
    if late:
        fake._update_block(gone[at], {"in_trash": False})

    again = daemon.revert(write_id)

    assert again["ok"] is True and again["left"] == [], again
    assert again["restored"] == 3 - at - late, again
    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("applied", [False, True], ids=["sent again", "landed"])
def test_a_lost_answer_settled_since_leaves_the_blocks_after_it_for_a_revert_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, applied: bool
) -> None:
    write_id, gone = _twenty(daemon, fake)
    _slow_looks(fake, monkeypatch, [3])
    fake.fail(rf"^/v1/blocks/{gone[0]}$", 502, 1, method="PATCH", applied=applied)

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == gone[answer["restored"]:] != [], answer
    assert answer["restored"] > 0 and gone[0] not in fake._trashed_blocks, answer


Lost = tuple[Clock, Callable[[], None]]


def _loses(fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, block_id: str, end: str,
           edited: str | None = None) -> Lost:
    """The answer to the DELETE of the block is lost and the call ends as `end` says, the block
    not in the trash when it was read. The clock of the call, of 30 s, and what undoes the
    move of the page or the edit of the block `edited` that ended it."""
    clock = priced(monkeypatch, 30)
    path = rf"^/v1/blocks/{block_id}$"
    then: Callable[[], object] | None = None
    away, undo = _page_moves(fake)
    if end.startswith("no time"):
        def then() -> None:
            clock.now = 27.5
    elif end == "page moved":
        then = away
    elif end == "body edited":
        assert edited is not None
        held = _held(fake, edited)
        theirs = copy.deepcopy(held)
        then, undo = (lambda: _edit(held)), (lambda: held.update(theirs))
    fake.fail(path, 502, 2 if end == "lost twice" else 1, method="DELETE", then=then)
    if end == "not read after":
        fake.fail(path, 400, 1, method="GET")
    elif end == "refused after":
        fake.fail(path, 400, 1, method="DELETE", code="validation_error")
    return clock, undo


def _ended(fake: FakeNotion, lost: Lost, block_id: str, late: bool) -> None:
    """The call is over, what ended it undone; `late`: the DELETE of the block lands now."""
    clock, undo = lost
    fake.clear_failures()
    clock.now = 0
    undo()
    if late:
        fake._trash_block(block_id)


LATE = pytest.mark.parametrize("late", [False, True], ids=["never lands", "lands late"])
TRASH_ENDS = [*ENDS, "body edited"]


@LATE
@pytest.mark.parametrize("at", [0, 1])
@pytest.mark.parametrize("end", TRASH_ENDS)
def test_a_delete_whose_lost_request_may_land_late_is_reverted_by_what_went(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, end: str, at: int,
    late: bool
) -> None:
    blocks = [block("paragraph", f"p{n}") for n in range(4)]
    _put(fake, P1, blocks)
    gone = [b["id"] for b in reversed(blocks[1:])]  # the last first: any of them come back
    before = daemon.read_ok()["markdown"]
    lost = _loses(fake, monkeypatch, gone[at], end, edited=gone[2])

    first = _delete(daemon, gone)

    assert (first.get("code"), _row(daemon, first["write_id"])["state"]) == (
        "outcome_unknown", "unknown"), first
    assert f"at least {at} of the 3 blocks were trashed" in first["error"], first
    assert (f"the answer to the trash of block {gone[at]} was lost (HTTP 502" in first["error"]
            and (end == "not read after"
                 or "the block was not in the trash when last read" in first["error"])), first
    assert first["error"].endswith(
        f"revert write {first['write_id']} to take them out of the trash"
        if at and end != "body edited" else "read the body before writing it again"), first
    _ended(fake, lost, gone[at], late)

    again = daemon.revert(first["write_id"])

    if at + late:
        # The block still there is sent to the trash again, and comes back with the rest.
        assert (again["ok"], again.get("restored")) == (True, at + 1), again
    else:
        assert "did not land" in again["error"], again
    assert daemon.read_ok()["markdown"] == before


@LATE
@pytest.mark.parametrize("at", [0, 1])
@pytest.mark.parametrize("end", TRASH_ENDS)
@pytest.mark.parametrize("what", ["revert of an append_body", "revert of a replace_body"])
def test_a_revert_that_trashes_goes_on_after_one_whose_lost_request_may_land_late(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, what: str, end: str,
    at: int, late: bool
) -> None:
    asked, going = WRITES[what](daemon, fake)
    lost = _loses(fake, monkeypatch, going[at], end, edited=going[2])

    first = daemon.call(profile="editor", **asked)

    assert (first.get("code"), _row(daemon, first["write_id"])["state"]) == (
        "outcome_unknown", "unknown"), first
    assert f"at least {at} of the 3 blocks were trashed" in first["error"], first
    assert first["error"].endswith(
        f"not yet trashed: {', '.join(going[at:])}" if end == "body edited"
        else f"revert write {asked['write_id']} again to trash them"), first
    _ended(fake, lost, going[at], late)

    again = daemon.call(profile="editor", **asked)

    assert again["ok"] is True and again["left"] == [], again
    assert again["trashed"] == 3 - at - late, again
    assert not set(going) & set(fake.block_ids(P1))


FIRST_GONE = "the first of these may be in the trash already; "


@pytest.mark.parametrize("lands", ["never", "before the body is read", "once it is read",
                                   "as another goes"])
@pytest.mark.parametrize("at", [0, 1])
@pytest.mark.parametrize("what", ["revert of an append_body", "revert of a replace_body"])
def test_the_way_by_hand_after_an_edit_and_a_lost_answer_goes_whenever_that_request_lands(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, what: str, at: int,
    lands: str
) -> None:
    """The words of the refusal, done to the letter: of the blocks named, the one edited stays
    and the others go, and no block it names is one delete_blocks does not find."""
    asked, going = WRITES[what](daemon, fake)
    stay = [b for b in fake.block_ids(P1) if b not in going]
    _loses(fake, monkeypatch, going[at], "body edited", edited=going[2])

    said = daemon.call(profile="editor", **asked)["error"]

    fake.clear_failures()
    usual = daemon.call(profile="editor", **asked)["error"]
    assert said[said.index(FIRST_GONE):] == usual[usual.index(FIRST_GONE):]
    named = said.split("not yet trashed: ")[1].split(", ")
    assert named == going[at:]
    if lands.startswith("before"):
        fake._trash_block(going[at])
    for turn in range(2):
        version, there = daemon.read_ok()["body_version"], fake.block_ids(P1)
        if lands.startswith("once") and not turn:
            fake._trash_block(going[at])
        if lands.startswith("as") and not turn:
            fake.fail("^/v1/blocks/[^/]+$", 429, 1, retry_after="0", method="DELETE",
                      then=lambda: fake._trash_block(going[at]))
        ids = [b for b in named if b != going[2] and (b in there or b != named[0])]
        done = _delete(daemon, ids, expected_body_version=version) if ids else {"ok": True}
        if done["ok"]:
            break
        assert done["code"] == "version_conflict", done
    assert done["ok"] is True, done
    # A replace that was reverted wrote the body before anew: its blocks are not `stay`.
    assert not set(going[:2]) & set(fake.block_ids(P1)) and going[2] in fake.block_ids(P1)
    assert len(fake.block_ids(P1)) == 2 and (what.endswith("replace_body")
                                             or fake.block_ids(P1) == [*stay, going[2]])
    assert EDITED in daemon.read_ok()["markdown"]


def late_words(write_id: int, *block_ids: str) -> str:
    """What a revert of the delete says of the blocks it may send to the trash again, in full."""
    one = len(block_ids) == 1
    return (f"{'one more request' if one else 'more requests'} of write {write_id} may land yet, and send "
            f"block{'' if one else 's'} {' and '.join(block_ids)} to the trash: read_body before "
            f"the next write; if {'it' if one else 'one'} went there, bring it back from the page "
            "history in Notion")


def _delete_lost(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, at: int,
                 order: tuple[int, ...] = (3, 2, 1)) -> tuple[int, list[str], str]:
    """A delete of the blocks `order` of four, which lost the answer to its `at`-th DELETE, that
    block still in the body: the write, their ids and the body before."""
    blocks = [block("paragraph", f"p{n}") for n in range(4)]
    _put(fake, P1, blocks)
    gone = [blocks[n]["id"] for n in order]
    before = daemon.read_ok()["markdown"]
    lost = _loses(fake, monkeypatch, gone[at], "lost twice")
    first = _delete(daemon, gone)
    assert first.get("code") == "outcome_unknown", first
    assert first["error"].endswith(
        f"revert write {first['write_id']} to take them out of the trash" if at
        else "read the body before writing it again"), first
    _ended(fake, lost, gone[at], False)
    return first["write_id"], gone, before


@pytest.mark.parametrize("when", ["before it is sent again", "once the revert is over"])
@pytest.mark.parametrize("at", [1, 2])
def test_a_block_whose_trash_lands_during_the_revert_of_a_delete_is_brought_back_too(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, at: int, when: str
) -> None:
    """The revert sends that trash again first, and brings the block back with the others: a
    request that lands before then takes nothing away."""
    write_id, gone, before = _delete_lost(daemon, fake, monkeypatch, at)
    dry = daemon.revert(write_id, dry_run=True)
    assert (dry["ok"], dry.get("restore"), dry.get("left")) == (True, at + 1, None), dry
    assert gone[at] in fake.block_ids(P1)
    if when.startswith("before"):
        fake.fail(rf"^/v1/blocks/{gone[at]}$", 404, 1, method="DELETE", code="object_not_found",
                  then=lambda: fake._trash_block(gone[at]))
        met = daemon.revert(write_id)
        assert met["ok"] is False, met
        assert met["error"].endswith(
            f"revert write {write_id} again to take them out of the trash"), met
        fake.clear_failures()

    answer = daemon.revert(write_id)

    assert (answer["ok"], answer.get("restored"), answer.get("left")) == (True, at + 1, []), answer
    assert answer["warning"] == late_words(write_id, gone[at]), answer
    assert daemon.read_ok()["markdown"] == before
    row = _row(daemon, write_id)
    assert (row["state"], row["reverted_by"]) == (
        "done" if at == 2 else "failed", answer["write_id"])
    progress = json.loads(row["after_json"])
    assert (progress["trashed_ids"], progress["left"]) == (gone[:at + 1], gone[at + 1:])


def test_a_delete_whose_one_lost_request_has_not_landed_is_reverted_once_it_does(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, gone, before = _delete_lost(daemon, fake, monkeypatch, 0)
    sent = len(daemon.sent())
    for _ in range(2):
        answer = daemon.revert(write_id)
        assert answer.get("code") == "invalid_value", answer
        assert "did not land so far" in answer["error"] and gone[0] in answer["error"], answer
    assert len(daemon.sent()) == sent

    fake._trash_block(gone[0])

    assert daemon.revert(write_id)["ok"] is True
    assert daemon.read_ok()["markdown"] == before


def test_a_block_that_would_not_come_back_where_it_stood_is_not_sent_to_the_trash_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A block after it still stands: out of the trash it would go past that one. The rest is
    brought back, and the answer names it."""
    write_id, gone, before = _delete_lost(daemon, fake, monkeypatch, 1, order=(3, 1, 2))

    answer = daemon.revert(write_id)

    assert (answer["ok"], answer.get("restored")) == (True, 1), answer
    assert f"block {gone[1]}" in answer["warning"], answer
    assert "may go to the trash yet" in answer["warning"], answer
    assert "page history" in answer["warning"], answer
    assert fake.deletes().count(gone[1]) == 2 and daemon.read_ok()["markdown"] == before


def test_a_delete_reverted_but_for_a_block_that_stands_is_closed(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once all the others are back: until then the next call looks for that block again. In
    the trash after that, it comes back from the page history alone, as the warning says."""
    write_id, gone, _before = _delete_lost(daemon, fake, monkeypatch, 2)
    _puts(fake, gone[2], "child_page", "in it")()
    clock = priced(monkeypatch, 30)
    fake.slow("PATCH", lambda: setattr(clock, "now", 29.5))
    first = daemon.revert(write_id)
    assert (first["ok"], first.get("restored"), first.get("left")) == (True, 1, gone[:1]), first
    assert _row(daemon, write_id)["state"] == "unknown"
    clock.now = 0

    last = daemon.revert(write_id)

    assert (last["ok"], last.get("left")) == (True, []) and gone[2] in last["warning"], last
    row = _row(daemon, write_id)
    assert (row["state"], row["reverted_by"]) == ("failed", last["write_id"]), row
    assert gone[2] in json.loads(row["after_json"])["left"], row
    fake._trash_block(gone[2])
    sent = len(daemon.sent())
    for _ in range(2):
        again = daemon.revert(write_id)
        assert again.get("code") == "invalid_value", again
        assert f"already reverted by write {last['write_id']}" in again["error"], again
    assert len(daemon.sent()) == sent


@pytest.mark.parametrize("order, moved", [((2, 3), 0), ((2, 3), 1), ((3, 2), 1), ((3, 2), 0)])
def test_a_block_of_a_delete_of_no_known_outcome_moved_elsewhere_is_to_be_moved_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, order: tuple[int, int],
    moved: int
) -> None:
    """The last of the page, with the one before it in the trash, is to be trashed there too:
    that one would come back past it."""
    write_id, gone, before = _delete_lost(daemon, fake, monkeypatch, 1, order=order)
    fake._trash_block(gone[1])
    _moved(fake, gone[moved], ANOTHER_PAGE, trashed=False)
    sent = len(daemon.sent())

    answer = daemon.revert(write_id)

    assert answer.get("code") == "invalid_value" and len(daemon.sent()) == sent, answer
    assert f"block {gone[moved]} is on page {ANOTHER_PAGE}" in answer["error"], answer
    if (order, moved) == ((3, 2), 0):
        assert answer["error"].endswith(_to_trash_there(write_id)), answer
        _follows(fake, gone[moved])
    else:
        assert answer["error"].endswith(
            "move it back in Notion to where it stood, and then revert write "
            f"{write_id} again for the blocks left"), answer
        fake._children[P1].append(fake._children[ANOTHER_PAGE].pop())
    again = daemon.revert(write_id)
    assert (again["ok"], again.get("left")) == (True, []), again
    assert daemon.read_ok()["markdown"] == before


def test_a_block_of_a_delete_that_would_not_come_back_where_it_stood_is_not_to_be_moved_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A block after them stood there before the delete: moved back and trashed there, it is
    still not for a revert to bring back."""
    _put(fake, P1, [block("paragraph", f"p{n}") for n in range(4)])
    gone = fake.block_ids(P1)[1:3]
    lost = _loses(fake, monkeypatch, gone[1], "lost twice")
    write_id = _delete(daemon, gone)["write_id"]
    _ended(fake, lost, gone[1], True)
    _moved(fake, gone[1], ANOTHER_PAGE, trashed=False)

    answer = daemon.revert(write_id)

    assert answer.get("code") == "invalid_value", answer
    assert "move it back" not in answer["error"] and "page history" in answer["error"], answer


@pytest.mark.parametrize("moved", [0, 1])
def test_a_block_moved_elsewhere_while_another_of_the_delete_stands_is_to_be_moved_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, moved: int
) -> None:
    """The one that stands is the one whose trash may land yet."""
    write_id, gone, before = _delete_lost(daemon, fake, monkeypatch, 2)
    _moved(fake, gone[moved], ANOTHER_PAGE, trashed=False)

    answer = daemon.revert(write_id)

    assert answer.get("code") == "version_conflict", answer
    assert answer["error"].endswith(_to_trash_there(write_id)), answer
    _follows(fake, gone[moved])
    again = daemon.revert(write_id)
    assert (again["ok"], again.get("left")) == (True, []), again
    assert daemon.read_ok()["markdown"] == before


def test_a_block_moved_elsewhere_that_stood_before_the_one_that_stands_goes_back_before_it(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Moved back alone, it would stand between the block in the trash and the one to go there."""
    write_id, gone, before = _delete_lost(daemon, fake, monkeypatch, 2, order=(1, 2, 3))
    _moved(fake, gone[1], ANOTHER_PAGE, trashed=False)

    answer = daemon.revert(write_id)

    assert answer["error"].endswith(_to_trash_there(write_id)), answer
    _follows(fake, gone[1], at=1)
    again = daemon.revert(write_id)
    assert (again["ok"], again.get("restored"), again.get("left")) == (True, 3, []), again
    assert daemon.read_ok()["markdown"] == before


def test_the_one_block_of_a_delete_moved_elsewhere_leaves_nothing_to_revert(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, gone, _before = _delete_lost(daemon, fake, monkeypatch, 0)
    fake._trash_block(gone[0])
    _moved(fake, gone[0], ANOTHER_PAGE, trashed=False)

    answer = daemon.revert(write_id)

    assert answer["error"].endswith(
        "move it back in Notion, or trash it there; read_body before writing again"), answer


def test_a_delete_lost_at_the_last_of_the_blocks_after_those_trashed_is_reverted_whole(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The blocks in the trash alone would come back past the one that stands: they go back
    with it, once it is there."""
    write_id, _gone, before = _delete_lost(daemon, fake, monkeypatch, 2, order=(1, 2, 3))
    said = json.loads(_row(daemon, write_id)["after_json"])
    assert len(said["trashed_ids"]) == 2, said

    answer = daemon.revert(write_id)

    assert (answer["ok"], answer.get("restored"), answer.get("left")) == (True, 3, []), answer
    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("page", [1, 2], ids=["the page itself", "a block beside it"])
def test_a_block_of_a_delete_that_took_a_page_is_not_sent_to_the_trash_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, page: int
) -> None:
    """The level to revert the delete is not the one that trashes a page. The answer lost is
    that to the trash of the first of the two."""
    blocks = [block("paragraph", f"p{n}") for n in range(3)]
    blocks[page] = _own("child_page")
    _put(fake, P1, blocks)
    gone = [blocks[2]["id"], blocks[1]["id"]]
    lost = _loses(fake, monkeypatch, gone[1], "lost twice")
    first = _delete(daemon, gone, profile="wide")
    assert first.get("code") == "outcome_unknown", first
    _ended(fake, lost, gone[1], False)

    answer = daemon.revert(first["write_id"], profile="wide")

    assert (answer["ok"], answer.get("restored")) == (True, 1), answer
    assert f"block {gone[1]} stands in the body and may go to the trash yet" in answer["warning"]
    assert fake.deletes().count(gone[1]) == 2
    assert fake.block_ids(P1) == [b["id"] for b in blocks]


def test_the_trash_sent_again_is_in_the_price_of_the_revert_of_a_delete(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dry run tells what the call then does, where Notion takes longer for a read than
    reckoned too: the last one of the block in the trash, of `look` seconds, any other of one."""
    write_id, gone, before = _delete_lost(daemon, fake, monkeypatch, 1)

    def dry(holds: int, delete: int = 1, look: int = 1) -> dict:
        clock = priced(monkeypatch, holds, delete=delete)

        def passes(cost: int) -> None:
            mine = fake.requests[-1][:2] == ("GET", f"/v1/blocks/{gone[0]}")
            clock.now += look if mine else cost

        for method, cost in (("GET", 1), ("PATCH", 1), ("DELETE", delete)):
            fake.slow(method, partial(passes, cost))
        answer = daemon.revert(write_id, dry_run=True)
        clock.now = 0  # for the call after it
        return answer

    def least(delete: int) -> int:
        """With less, the other block is brought back, and that trash is not sent."""
        whole = next(n for n in range(3, 60) if "restore" in (
            answer := dry(n, delete)) and "stands in the body" not in answer.get("warning", ""))
        assert "may go to the trash yet" in dry(whole - 1, delete)["warning"]
        return whole

    holds = least(1)
    assert least(5) == holds + 4
    look = next(n for n in range(1, 60) if dry(holds, look=n).get("restore") == 1)
    assert dry(holds, look=look)["left"] == 1

    late = priced(monkeypatch, holds)  # the read of the page takes a second more than its price
    fake.slow("GET", lambda: setattr(late, "now", late.now + 1 + (late.now == 0)))
    held_up = daemon.revert(write_id)
    assert held_up.get("code") == "busy" and "call again" in held_up["error"], held_up

    assert dry(holds, look=look)["left"] == 1
    first = daemon.revert(write_id)

    assert (first["ok"], first.get("restored"), len(first["left"])) == (True, 1, 1), first
    dry(60)
    assert daemon.revert(write_id)["left"] == []
    assert daemon.read_ok()["markdown"] == before


@LATE
def test_the_trash_of_a_block_of_a_delete_lost_again_by_its_revert_is_taken_up_by_the_next(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    write_id, gone, before = _delete_lost(daemon, fake, monkeypatch, 1)
    lost = _loses(fake, monkeypatch, gone[1], "lost twice")
    first = daemon.revert(write_id)
    assert first.get("code") == "outcome_unknown", first
    assert f"the answer to the trash of block {gone[1]} was lost" in first["error"], first
    assert "0 of the 2 blocks were taken out of the trash" in first["error"], first
    assert first["error"].endswith(
        f"revert write {write_id} again to take them out of the trash"), first
    _ended(fake, lost, gone[1], late)

    again = daemon.revert(write_id)

    assert (again["ok"], again.get("restored"), again.get("left")) == (True, 2, []), again
    assert daemon.read_ok()["markdown"] == before


def test_a_revert_of_a_delete_with_time_for_the_trash_alone_leaves_the_rest_to_the_next(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, gone, before = _delete_lost(daemon, fake, monkeypatch, 1)
    clock = priced(monkeypatch, 30)
    fake.slow("DELETE", lambda: setattr(clock, "now", 29.5))

    first = daemon.revert(write_id)

    assert first["ok"] is True and first["restored"] == 0, first
    assert sorted(first["left"]) == sorted(gone[:2]), first
    clock.now = 0
    again = daemon.revert(write_id)
    assert (again["ok"], again.get("restored"), again.get("left")) == (True, 2, []), again
    assert daemon.read_ok()["markdown"] == before


def test_a_block_of_a_delete_edited_before_its_trash_is_sent_again_is_not_sent(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, gone, _before = _delete_lost(daemon, fake, monkeypatch, 1)
    held = _held(fake, gone[1])
    fake.fail(rf"^/v1/blocks/{gone[1]}$", 429, 1, retry_after="0", method="DELETE",
              then=lambda: _edit(held))

    answer = daemon.revert(write_id)

    assert answer.get("code") == "version_conflict", answer
    assert gone[1] not in fake._trashed_blocks


REFUSALS = pytest.mark.parametrize("status, code, final", [
    (400, "validation_error", True), (403, "restricted_resource", True),
    (404, "object_not_found", True), (429, "public_api_request_blocked", True),
    (429, "rate_limited", False), (503, "service_unavailable", False)])


@REFUSALS
@pytest.mark.parametrize("what", ["replace_body", "delete_blocks", "append_body"])
def test_a_trash_notion_refuses_each_time_is_to_be_made_by_hand(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, what: str, status: int,
    code: str, final: bool
) -> None:
    """Refused for good, the revert again would end so again: the block goes to the trash in
    Notion, and the revert goes on from there. Not so where Notion may take it the next time."""
    monkeypatch.setattr(daemon.client, "_sleep", lambda _s: None)
    if what == "replace_body":
        write_id, going, before = _replace_lost(daemon, fake, monkeypatch, "lost twice", 1, False)
        held, then = going[1], "to bring the body before back"
    elif what == "delete_blocks":
        write_id, going, before = _delete_lost(daemon, fake, monkeypatch, 1)
        held, then = going[1], "to take them out of the trash"
    else:
        asked, going = WRITES["revert of an append_body"](daemon, fake)
        write_id, held, then = asked["write_id"], going[0], "to trash them"
        before = daemon.read_ok()["markdown"].split("\n\n")[0] + "\n"
    fake.fail(rf"^/v1/blocks/{held}$", status, 99, method="DELETE", code=code,
              retry_after="0" if status == 429 else None)

    answer = daemon.revert(write_id)

    assert answer["ok"] is False, answer
    again = f"revert write {write_id} again {then}"
    by_hand = f"Notion refuses the trash of block {held}: trash it in Notion, then {again}"
    assert again in answer["error"] and (by_hand in answer["error"]) is final, answer
    for way in (f"'before' of write {write_id}",
                f"or added once write {write_id} began, in several"):
        assert (way in answer["error"]) is (final and what == "replace_body"), answer
    fake.clear_failures()
    fake._trash_block(held)
    after = daemon.revert(write_id)
    assert after["ok"] is True and after["left"] == [], after
    assert daemon.read_ok()["markdown"] == before


def _refused_once(daemon: Daemon, fake: FakeNotion, said: str, lost: bool) -> dict:
    """The answer of a revert of an append_body, the trash of its first block refused with 400
    and the words `said`, after an answer to it was `lost` or not, and that of the next one not
    taken for now."""
    asked, going = WRITES["revert of an append_body"](daemon, fake)
    path = rf"^/v1/blocks/{going[0]}$"
    if lost:
        fake.fail(path, 502, 1, method="DELETE")
    fake.fail(path, 400, 1, method="DELETE", then=lambda: fake._trash_block(going[0]),
              raw=json.dumps({"object": "error", "status": 400, "code": "validation_error",
                              "message": said}).encode())
    fake.fail(rf"^/v1/blocks/{going[1]}$", 429, 99, retry_after="0", method="DELETE")
    answer: dict = daemon.revert(asked["write_id"])
    assert answer["ok"] is False, answer
    assert answer["error"].endswith(f"revert write {asked['write_id']} again to trash them"), answer
    return answer


@pytest.mark.parametrize("lost", [False, True], ids=["none lost", "one lost before it"])
def test_a_trash_refused_for_the_block_is_there_already_is_not_to_be_made_by_hand(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    monkeypatch.setattr(daemon.client, "_sleep", lambda _s: None)
    said = "Can't edit block that is archived. You must unarchive the block before editing."
    answer = _refused_once(daemon, fake, said, lost)
    assert "Notion refuses" not in answer["error"], answer


def test_a_refusal_the_revert_went_past_is_not_said_of_the_next_failure(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first request had landed by then: the block is in the trash."""
    monkeypatch.setattr(daemon.client, "_sleep", lambda _s: None)
    answer = _refused_once(daemon, fake, "body failed validation", True)
    assert "at least" not in answer["error"] and "1 of the 3 blocks" in answer["error"], answer
    assert "Notion refuses" not in answer["error"], answer


@pytest.mark.parametrize("seen", ["refused", "by the look before a repeat"])
@pytest.mark.parametrize("at", [0, 1])
@pytest.mark.parametrize("what", ["revert of an append_body", "revert of a replace_body"])
def test_a_request_that_lands_as_the_revert_again_sends_its_own_does_not_hold_back_the_next(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, what: str, at: int,
    seen: str
) -> None:
    """The body was read with the block in it: the revert again meets it in the trash, by the
    refusal of Notion or as it looks at the body before it sends its own again, and goes on by
    itself."""
    asked, going = WRITES[what](daemon, fake)
    lost = _loses(fake, monkeypatch, going[at], "lost twice")
    assert daemon.call(profile="editor", **asked).get("code") == "outcome_unknown"
    _ended(fake, lost, going[at], False)
    path = rf"^/v1/blocks/{going[at]}$"
    if seen == "refused":
        fake.fail(path, 404, 1, method="DELETE", code="object_not_found",
                  then=lambda: fake._trash_block(going[at]))
    else:
        fake.fail(path, 429, 1, method="DELETE", code="rate_limited", retry_after="0",
                  then=lambda: fake._trash_block(going[at]))
    last = daemon.call(profile="editor", **asked)

    assert (last["ok"], last.get("trashed"), last.get("left")) == (True, 3 - at, []), last
    assert "warning" not in last, last
    assert daemon.read_ok()["markdown"] == "p0\n"  # as before the write
    assert not set(going) & set(fake.block_ids(P1))


@pytest.mark.parametrize("what", ["revert of an append_body", "revert of a replace_body"])
def test_an_edit_made_after_a_revert_whose_trash_was_refused_is_still_seen(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    asked, going = WRITES[what](daemon, fake)
    fake.fail(rf"^/v1/blocks/{going[1]}$", 400, 1, method="DELETE", code="validation_error")
    first = daemon.call(profile="editor", **asked)
    assert first.get("code") == "partial_write", first
    fake._children[P1].append(block("paragraph", "someone's"))
    sent = len(daemon.sent())

    for _ in range(2):
        again = daemon.call(profile="editor", **asked)
        assert again.get("code") == "version_conflict", again
        assert going[1] in again["error"] and "not known" not in again["error"], again
    assert len(daemon.sent()) == sent


@pytest.mark.parametrize("how", ["answer lost", "refused"])
def test_a_block_moved_away_after_a_revert_that_ended_at_its_trash_is_not_taken_for_trashed(
    daemon: Daemon, fake: FakeNotion, how: str
) -> None:
    """The body reads as it does with that block in the trash."""
    asked, going = WRITES["revert of an append_body"](daemon, fake)
    path = rf"^/v1/blocks/{going[0]}$"
    if how == "refused":
        fake.fail(path, 400, 1, method="DELETE", code="validation_error")
    else:
        fake.fail(path, 502, 2, method="DELETE")
    assert daemon.call(profile="editor", **asked)["ok"] is False
    fake.clear_failures()
    _moved(fake, going[0], ANOTHER_PAGE, trashed=False)
    sent = len(daemon.sent())

    again = daemon.call(profile="editor", **asked)

    assert again.get("code") == "version_conflict" and going[0] in again["error"], again
    assert len(daemon.sent()) == sent


def _replace_lost(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, end: str,
                  at: int, late: bool) -> tuple[int, list[str], str]:
    """A replace_body of three blocks that lost the answer to the DELETE of the `at`-th, and
    ended as `end` says: the write, the three and the body before."""
    asked, going = WRITES["replace_body"](daemon, fake)
    before = daemon.read_ok()["markdown"]
    lost = _loses(fake, monkeypatch, going[at], end, edited=going[2])

    answer = daemon.call(profile="editor", **asked)

    write_id = answer["write_id"]
    row = _row(daemon, write_id)
    assert (answer.get("code"), row["state"], row["version_after"]) == (
        "outcome_unknown", "unknown", "unknown"), answer
    assert f"at least {at} of 3 old ones trashed" in answer["error"], answer
    assert answer["error"].endswith(
        "read the body before writing it again" if end == "body edited"
        else f"revert write {write_id} to bring the body before back"), answer
    _ended(fake, lost, going[at], late)
    return write_id, going, before


@LATE
@pytest.mark.parametrize("at", [0, 1, 2])
@pytest.mark.parametrize("end", TRASH_ENDS[1:])
def test_a_replace_whose_lost_request_may_land_late_is_reverted(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, end: str, at: int,
    late: bool
) -> None:
    """The first of them lost, the others stay as they are; with one gone before it, the body
    before is written whole."""
    write_id, going, before = _replace_lost(daemon, fake, monkeypatch, end, at, late)
    kept, sent = [] if at else going[1:], len(daemon.sent())
    stood = [b for b in fake.block_ids(P1) if b not in kept]

    dry = daemon.revert(write_id, dry_run=True)
    assert (dry["ok"], dry.get("trash"), dry.get("left")) == (True, len(stood), 0), dry
    assert dry["blocks"] == 3 - len(kept), dry
    assert len(daemon.sent()) == sent

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert answer["trashed"] == len(stood), answer
    assert daemon.read_ok()["markdown"] == before
    assert not set(stood) & set(fake.block_ids(P1))
    assert fake.block_ids(P1)[3 - len(kept):] == kept
    row = _row(daemon, write_id)
    assert row["state"] == ("done" if at == 2 else "failed")
    assert json.loads(row["after_json"]) == {
        "written": 1, "of": 1, "trashed": at + 1, "of_old": 3,
        "written_ids": [b for b in stood if b not in going],
        **({} if at else {"first_lost": True})}


def _item(text: str, *children: dict) -> dict:
    return block("bulleted_list_item", text, children=list(children))


FIRST = {"nested": lambda: _item("a", _item("b", _item("c", _item("d")))),
          "numbered": lambda: block("numbered_list_item", "one"),
          "like the next": lambda: block("paragraph", "p1")}


def _first_lost(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, late: bool,
                first: dict | None = None, new: str = "n1\n\nn2\n\nn3",
                ) -> tuple[int, list[str], str]:
    """A replace_body of three blocks, the first of them `first`, that lost both answers to the
    trash of it: the write, the three and the body before."""
    _put(fake, P1, [first or block("paragraph", "p0"),
                    *(block("numbered_list_item" if first and "numbered_list_item" in first
                            else "paragraph", f"p{n}") for n in (1, 2))])
    going, read = fake.block_ids(P1), daemon.read_ok()
    lost = _loses(fake, monkeypatch, going[0], "lost twice")
    write_id = daemon.call(op="replace_body", profile="editor", page_id=P1, markdown=new,
                           expected_body_version=read["body_version"])["write_id"]
    assert _row(daemon, write_id)["state"] == "unknown"
    _ended(fake, lost, going[0], late)
    return write_id, going, read["markdown"]


def _replaced(daemon: Daemon, fake: FakeNotion) -> int:
    """A replace_body of a body whose copy takes several requests."""
    _put(fake, P1, [_item(f"p{n}", _item("x", _item("y", _item("z")))) for n in range(3)])
    write_id = daemon.call(op="replace_body", profile="editor", page_id=P1, markdown="n1\n\nn2",
                           expected_body_version=daemon.read_ok()["body_version"])["write_id"]
    assert isinstance(write_id, int)
    return write_id


def _part_written(daemon: Daemon, fake: FakeNotion, write_id: int) -> int:
    """The row of a revert of the write broken off with a part of the body before written."""
    fake.fail(r"^/v1/blocks/[^/]+/children$", 400, 1, method="PATCH", after=1,
              code="validation_error")
    part = daemon.revert(write_id)
    fake.clear_failures()
    assert part["code"] == "partial_write", part
    return int(part["write_id"])


@LATE
@pytest.mark.parametrize("kind", FIRST)
def test_a_copy_of_the_first_block_goes_in_its_place_before_a_new_one_is_trashed(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, kind: str, late: bool
) -> None:
    write_id, going, before = _first_lost(daemon, fake, monkeypatch, late, FIRST[kind]())
    news = fake.block_ids(P1)[-3:]
    mark = len(daemon.sent())

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert daemon.read_ok()["markdown"] == before
    assert fake.block_ids(P1)[1:] == going[1:]
    sent = daemon.sent()[mark:]
    trashes = [path.rsplit("/", 1)[1] for method, path in sent if method == "DELETE"]
    assert trashes == [*([] if late else going[:1]), *news]
    assert [m for m, _p in sent[len(trashes) - 3:-3]] == ["PATCH"] * (len(sent) - len(trashes))


@LATE
def test_the_new_blocks_one_call_does_not_trash_are_left_to_the_next(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    write_id, going, before = _first_lost(daemon, fake, monkeypatch, late)
    news = fake.block_ids(P1)[-3:]
    priced(monkeypatch, _least(daemon, monkeypatch, write_id) + 1)

    first = daemon.revert(write_id)

    assert first["ok"] is True and first["left"] and set(first["left"]) < set(news), first
    assert fake.block_ids(P1)[1:3] == going[1:]
    while (again := daemon.revert(write_id))["left"]:
        assert again["ok"] is True, again
    assert daemon.read_ok()["markdown"] == before and fake.block_ids(P1)[1:] == going[1:]


@LATE
@pytest.mark.parametrize("why", ["refused", "someone edits"])
def test_the_blocks_that_stay_do_so_after_a_revert_that_wrote_nothing(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, late: bool, why: str
) -> None:
    write_id, going, before = _first_lost(daemon, fake, monkeypatch, late)
    theirs = block("paragraph", "someone's")
    if why == "refused":
        fake.fail(rf"^/v1/blocks/{P1}/children$", 400, 1, method="PATCH", code="validation_error")
    else:
        fake.fail(rf"^/v1/blocks/{P1}/children$", 429, 1, retry_after="0", method="PATCH",
                  then=lambda: fake._children[P1].append(theirs))
    first = daemon.revert(write_id)
    assert first["ok"] is False and going[0] in fake._trashed_blocks, first
    if why == "someone edits":
        assert first["code"] == "version_conflict", first
        fake._children[P1].pop()

    again = daemon.revert(write_id)

    assert again["ok"] is True and again["left"] == [], again
    assert daemon.read_ok()["markdown"] == before and fake.block_ids(P1)[1:] == going[1:]


def test_a_copy_whose_answer_was_lost_leaves_every_block_that_stood(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _going, _before = _first_lost(daemon, fake, monkeypatch, False)
    stood = fake.block_ids(P1)[1:]
    fake.fail(rf"^/v1/blocks/{P1}/children$", 502, 1, method="PATCH", applied=True)

    first = daemon.revert(write_id)

    assert first["code"] == "outcome_unknown" and fake.block_ids(P1)[1:] == stood, first
    again = daemon.revert(write_id)
    assert again["code"] == "invalid_value" and fake.block_ids(P1)[1:] == stood, again
    for said in (first["error"], again["error"]):
        assert f"'before' of write {write_id}" in said and "append_body" in said, said


@pytest.mark.parametrize("edited", [False, True])
def test_a_part_of_the_copy_left_at_the_start_is_not_said_to_be_at_the_end(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, edited: bool
) -> None:
    """The first append landed, the one of what is deeper refused."""
    write_id, _going, before = _first_lost(daemon, fake, monkeypatch, True, FIRST["nested"]())
    fake.fail(r"^/v1/blocks/[^/]+/children$", 400, 1, method="PATCH", after=1,
              code="validation_error")
    first = daemon.revert(write_id)
    assert first["code"] == "partial_write", first
    assert "goes to the trash" not in first["error"], first
    assert "the blocks of it that stand are left as they are" in first["error"], first
    if edited:
        fake._children[P1].append(block("paragraph", "someone's"))

    again = daemon.revert(write_id)

    if edited:
        assert again["code"] == "version_conflict", again
        assert "at the end of the page" not in again["error"], again
        assert ("a part of the body before at the start of the page, to trash with the blocks "
                "that stood after it") in again["error"], again
    else:
        assert again["ok"] is True and again["left"] == [], again
        assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("fails", [(400, 1), (503, 9)], ids=["refused", "not served"])
def test_a_copy_left_at_the_start_and_not_read_back_is_not_written_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, fails: tuple[int, int]
) -> None:
    """The copy stands whole: the next revert only trashes the blocks of the replace."""
    write_id, going, before = _first_lost(daemon, fake, monkeypatch, True)
    news = fake.block_ids(P1)[-3:]
    fake.fail(rf"^/v1/blocks/{P1}/children", *fails, method="GET", after=1)
    first = daemon.revert(write_id)
    assert first["ok"] is False and len(fake.block_ids(P1)) == 6, first
    fake.clear_failures()
    stood, mark = fake.block_ids(P1), len(daemon.sent())
    dry = daemon.revert(write_id, dry_run=True)
    assert (dry["blocks"], dry["trash"], dry["left"]) == (0, 3, 0), dry

    again = daemon.revert(write_id)

    assert again["ok"] is True and again["left"] == [], again
    assert daemon.read_ok()["markdown"] == before
    assert fake.block_ids(P1) == [stood[0], *going[1:]]
    assert [(m, p.rsplit("/", 1)[1]) for m, p in daemon.sent()[mark:]] == [
        ("DELETE", b) for b in news]


@pytest.mark.parametrize("parts", [1, 2, 3])
@pytest.mark.parametrize("whole", [False, True], ids=["written now", "not read back"])
def test_parts_of_the_copy_left_at_the_start_leave_the_blocks_that_stay(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, parts: int, whole: bool
) -> None:
    """Each revert broken off leaves a part of its own at the start, the last one a copy
    that is not read back."""
    write_id, going, before = _first_lost(daemon, fake, monkeypatch, True, FIRST["nested"]())
    for n in range(1, parts + 1):
        fake.fail(r"^/v1/blocks/[^/]+/children$", 400, 1, method="PATCH", after=1,
                  code="validation_error")
        assert daemon.revert(write_id)["code"] == "partial_write"
        assert fake.block_ids(P1)[n:n + 2] == going[1:]
    if whole:
        fake.fail(rf"^/v1/blocks/{P1}/children", 400, 1, method="GET", after=1)
        assert daemon.revert(write_id)["code"] == "partial_write"
        fake.clear_failures()
    top, mark = fake.block_ids(P1)[0], len(daemon.sent())

    again = daemon.revert(write_id)

    assert again["ok"] is True and again["left"] == [], again
    assert daemon.read_ok()["markdown"] == before
    assert fake.block_ids(P1)[1:] == going[1:]
    assert (fake.block_ids(P1)[0] == top) is whole
    assert ("PATCH" in [m for m, _p in daemon.sent()[mark:]]) is not whole


@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("lost", [1, 2])
def test_a_part_of_the_copy_at_the_start_is_known_after_a_revert_that_wrote_nothing(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, edited: bool, lost: int
) -> None:
    """The first revert left the part, those after it lost the answer to their copy, which did
    not land: what stood before still keeps its ids."""
    write_id, going, before = _first_lost(daemon, fake, monkeypatch, True, FIRST["nested"]())
    fake.fail(r"^/v1/blocks/[^/]+/children$", 400, 1, method="PATCH", after=1,
              code="validation_error")
    part = daemon.revert(write_id)
    assert part["code"] == "partial_write", part
    stood = fake.block_ids(P1)
    for _ in range(lost):
        fake.fail(rf"^/v1/blocks/{P1}/children$", 502, 2, method="PATCH")
        nothing = daemon.revert(write_id)
        assert nothing["code"] == "outcome_unknown" and fake.block_ids(P1) == stood, nothing
        assert "the blocks of it that stand are left as they are" in nothing["error"], nothing
        fake.clear_failures()
    if edited:
        fake._children[P1].append(block("paragraph", "someone's"))

    again = daemon.revert(write_id)

    if edited:
        assert again["code"] == "version_conflict", again
        assert (f"write {part['write_id']}, a revert of write {write_id} broken off, left a part "
                "of the body before at the start of the page") in again["error"], again
        return
    assert again["ok"] is True and again["left"] == [], again
    assert daemon.read_ok()["markdown"] == before
    assert fake.block_ids(P1)[1:] == going[1:]


@pytest.mark.parametrize("nothing", ["refused", "its answer lost"])
def test_a_part_at_the_end_is_known_after_a_revert_that_wrote_nothing(
    daemon: Daemon, fake: FakeNotion, nothing: str
) -> None:
    write_id = _replaced(daemon, fake)
    parts = [_part_written(daemon, fake, write_id) for _ in range(2)]
    if nothing == "refused":
        fake.fail(r"^/v1/blocks/[^/]+/children$", 400, 1, method="PATCH", code="validation_error")
    else:
        fake.fail(r"^/v1/blocks/[^/]+/children$", 502, 2, method="PATCH")
    assert daemon.revert(write_id)["code"] in ("notion_error", "outcome_unknown")
    fake.clear_failures()
    fake._children[P1].append(block("paragraph", "someone's"))

    again = daemon.revert(write_id)

    assert again["code"] == "version_conflict", again
    assert (f"write {parts[-1]}, a revert of write {write_id} broken off, left a part of the body "
            "before at the end of the page") in again["error"], again


def test_all_of_the_body_before_is_said_to_stand_after_a_revert_that_wrote_nothing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The first revert wrote it whole and failed to read it back, the next lost the answer to
    its first request, which did not land."""
    write_id = _replaced(daemon, fake)
    fake.fail(rf"^/v1/blocks/{P1}/children$", 400, 1, method="GET", after=1)
    whole = daemon.revert(write_id)
    assert whole["code"] == "partial_write", whole
    fake.fail(r"^/v1/blocks/[^/]+/children$", 502, 2, method="PATCH")
    assert daemon.revert(write_id)["code"] == "outcome_unknown"
    fake.clear_failures()
    fake._children[P1].append(block("paragraph", "someone's"))

    again = daemon.revert(write_id)

    assert again["code"] == "version_conflict", again
    assert (f"write {whole['write_id']}, a revert of write {write_id} broken off, left all of the "
            "body before at the end of the page") in again["error"], again


def test_the_part_at_the_start_is_of_the_last_revert_that_wrote_some(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _going, _before = _first_lost(daemon, fake, monkeypatch, True, FIRST["nested"]())
    parts = [_part_written(daemon, fake, write_id) for _ in range(2)]
    fake.fail(rf"^/v1/blocks/{P1}/children$", 502, 2, method="PATCH")
    assert daemon.revert(write_id)["code"] == "outcome_unknown"
    fake.clear_failures()
    fake._children[P1].append(block("paragraph", "someone's"))

    again = daemon.revert(write_id)

    assert again["code"] == "version_conflict", again
    assert (f"write {parts[-1]}, a revert of write {write_id} broken off, left a part of the body "
            "before at the start of the page") in again["error"], again


def test_a_row_of_an_earlier_revert_that_cannot_be_read_does_not_stop_the_next(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last revert says all there is to know."""
    write_id, _going, before = _first_lost(daemon, fake, monkeypatch, True, FIRST["nested"]())
    first, _last = [_part_written(daemon, fake, write_id) for _ in range(2)]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            ('{"written": 1, "of', first))

    again = daemon.revert(write_id)

    assert again["ok"] is True, again
    assert daemon.read_ok()["markdown"] == before


def test_a_copy_written_whole_and_not_read_back_is_not_said_to_be_the_body_before(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All before the copy trashed by hand, as for a body written at the end, would lose the
    blocks that stay."""
    write_id, _going, _before = _first_lost(daemon, fake, monkeypatch, True)
    fake.fail(rf"^/v1/blocks/{P1}/children", 400, 1, method="GET", after=1)
    first = daemon.revert(write_id)
    assert first["ok"] is False, first
    fake._children[P1].append(block("paragraph", "someone's"))

    again = daemon.revert(write_id)

    assert again["code"] == "version_conflict", again
    assert "a part of the body before at the start of the page" in again["error"], again


@LATE
@pytest.mark.parametrize("lost", ["the first block", "a new one", "the last new one"])
def test_that_revert_that_loses_the_answer_to_a_trash_too_is_made_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, lost: str, late: bool
) -> None:
    write_id, going, before = _first_lost(daemon, fake, monkeypatch, False)
    news = fake.block_ids(P1)[-3:]
    block_id = {"the first block": going[0], "a new one": news[1],
                "the last new one": news[2]}[lost]
    ended = _loses(fake, monkeypatch, block_id, "lost twice")
    first = daemon.revert(write_id)
    assert first.get("code") == "outcome_unknown", first
    assert f"revert write {write_id} again" in first["error"], first
    _ended(fake, ended, block_id, late)

    again = daemon.revert(write_id)

    assert again["ok"] is True and again["left"] == [], again
    assert daemon.read_ok()["markdown"] == before and fake.block_ids(P1)[1:] == going[1:]


@LATE
@pytest.mark.parametrize("where", [0, 1, 3, 6], ids=["first", "one that stays", "new", "last"])
def test_an_edit_before_that_revert_is_seen_wherever_it_is(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, where: int, late: bool
) -> None:
    write_id, _going, _before = _first_lost(daemon, fake, monkeypatch, late)
    fake._children[P1].insert(where, block("paragraph", "someone's"))
    stood, sent = fake.block_ids(P1), len(daemon.sent())

    for _ in range(2):
        answer = daemon.revert(write_id)
        assert answer.get("code") == "version_conflict", answer
    assert len(daemon.sent()) == sent and fake.block_ids(P1) == stood


@LATE
def test_a_list_counted_from_elsewhere_before_that_revert_is_told_the_way_that_goes(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    write_id, _going, before = _first_lost(daemon, fake, monkeypatch, late, new="1. n1\n")
    listed = fake._children[P1][-1]["numbered_list_item"]
    listed["list_start_index"] = 4
    sent = len(daemon.sent())

    said = daemon.revert(write_id)

    assert said["code"] == "version_conflict", said
    assert said["error"].endswith(
        "which did not hold it; set the list to start at 1 in numbers in Notion, call again, and "
        "set it back; nothing was written"), said
    assert len(daemon.sent()) == sent
    del listed["list_start_index"]
    assert daemon.revert(write_id)["ok"] is True
    assert daemon.read_ok()["markdown"] == before


def test_a_list_counted_from_elsewhere_as_that_revert_sends_its_first_trash_again_is_told_so_too(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revert takes no body_version: it is not told to read the body and write against one."""
    write_id, going, before = _first_lost(daemon, fake, monkeypatch, False, new="1. n1\n")
    listed = fake._children[P1][-1]["numbered_list_item"]
    fake.fail(f"^/v1/blocks/{going[0]}$", 429, 1, method="DELETE", retry_after="0",
              then=lambda: listed.update(list_start_index=4))

    said = daemon.revert(write_id)

    assert said["code"] == "version_conflict", said
    assert "which did not hold it; set the list to start at 1 in numbers in Notion, call again" \
        in said["error"], said
    assert fake.block_ids(P1)[:3] == going
    del listed["list_start_index"]
    assert daemon.revert(write_id)["ok"] is True
    assert daemon.read_ok()["markdown"] == before


def test_that_revert_stopped_among_its_trashes_names_the_blocks_of_the_replace(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, going, _before = _first_lost(daemon, fake, monkeypatch, False)
    priced(monkeypatch, _least(daemon, monkeypatch, write_id))
    first = daemon.revert(write_id)
    left = first["left"]
    assert len(left) > 1, first
    _left_open(daemon, first["write_id"], "pending")
    fake._trash_block(left[0])

    answer = daemon.revert(write_id)

    assert answer["code"] == "invalid_value", answer
    assert "sent to the trash the blocks of the replace: " in answer["error"], answer
    assert (f"not yet trashed: {', '.join(left[1:])}; whether someone edited block {left[0]}"
            ) in answer["error"], answer
    assert fake.block_ids(P1)[1:3] == going[1:]


@LATE
def test_the_revert_of_that_revert_brings_the_new_text_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    write_id, _going, before = _first_lost(daemon, fake, monkeypatch, late)
    undone = daemon.revert(write_id)
    assert undone["ok"] is True, undone

    again = daemon.revert(undone["write_id"])

    assert again["ok"] is True and again["left"] == [], again
    assert daemon.read_ok()["markdown"] == "p1\n\np2\n\nn1\n\nn2\n\nn3\n"
    assert daemon.revert(again["write_id"])["ok"] is True
    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("left", [False, True], ids=["stopped at the copy", "with blocks left"])
def test_that_revert_goes_on_after_its_daemon_stopped(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, left: bool
) -> None:
    write_id, going, before = _first_lost(daemon, fake, monkeypatch, False)
    if left:
        priced(monkeypatch, _least(daemon, monkeypatch, write_id) + 1)
        assert daemon.revert(write_id)["left"]
    stopped_revert(daemon, write_id)

    again = daemon.revert(write_id)
    while again["ok"] and again["left"]:
        again = daemon.revert(write_id)

    assert again["ok"] is True, again
    assert daemon.read_ok()["markdown"] == before and fake.block_ids(P1)[1:] == going[1:]


def test_a_replace_that_lost_the_answer_to_its_text_has_no_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Whether the text stands is not known, nor which blocks are its own."""
    asked, _going = WRITES["replace_body"](daemon, fake)
    fake.fail(rf"^/v1/blocks/{P1}/children$", 502, 1, method="PATCH", applied=True)
    lost = daemon.call(profile="editor", **asked)
    assert lost.get("code") == "outcome_unknown", lost
    assert lost["error"].endswith("read the body before writing it again"), lost
    sent = len(daemon.sent())

    answer = daemon.revert(lost["write_id"])

    assert answer["code"] == "invalid_value" and "may or may not have landed" in answer["error"]
    assert len(daemon.sent()) == sent


def test_the_trash_sent_again_is_in_the_price_of_the_revert_of_a_replace(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, going, _before = _replace_lost(daemon, fake, monkeypatch, "lost twice", 1, False)
    stands = _least(daemon, monkeypatch, write_id)
    fake._trash_block(going[1])

    assert _least(daemon, monkeypatch, write_id) == stands - 1


@LATE
def test_the_revert_of_the_revert_of_a_replace_that_lost_an_answer_brings_the_new_text_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    write_id, _going, before = _replace_lost(daemon, fake, monkeypatch, "lost twice", 1, late)
    undone = daemon.revert(write_id)
    assert _row(daemon, write_id)["reverted_by"] == undone["write_id"], undone

    again = daemon.revert(undone["write_id"])

    assert again["ok"] is True, again
    # The body the write left once the block it lost the answer for was in the trash.
    assert daemon.read_ok()["markdown"] == before.split("\n\n")[2] + "\nnew\n"
    third = daemon.revert(again["write_id"])
    assert third["ok"] is True, third
    assert daemon.read_ok()["markdown"] == before


@LATE
def test_the_revert_of_a_replace_that_loses_the_answer_too_is_made_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    """Both answers to the trash of that block lost once more: nothing is written before it
    is known to be in the trash."""
    write_id, going, before = _replace_lost(daemon, fake, monkeypatch, "lost twice", 1, False)
    lost = _loses(fake, monkeypatch, going[1], "lost twice")
    first = daemon.revert(write_id)
    assert first.get("code") == "outcome_unknown", first
    assert first["error"].endswith(f"revert write {write_id} again to bring the body before back")
    assert fake.block_ids(P1)[:2] == going[1:] and len(fake.block_ids(P1)) == 3
    _ended(fake, lost, going[1], late)

    again = daemon.revert(write_id)

    assert again["ok"] is True and again["left"] == [], again
    assert daemon.read_ok()["markdown"] == before


@LATE
def test_the_revert_of_a_replace_that_lost_an_answer_goes_on_after_one_its_daemon_stopped_in(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    """Stopped as it sent the trash of that block again, which landed or not."""
    write_id, _going, before = _replace_lost(daemon, fake, monkeypatch, "lost twice", 1, late)
    stopped_revert(daemon, write_id)

    again = daemon.revert(write_id)

    assert again["ok"] is True and again["left"] == [], again
    assert daemon.read_ok()["markdown"] == before


def test_the_revert_of_a_replace_that_lost_an_answer_goes_on_from_one_that_wrote_a_part(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, going, before = _replace_lost(daemon, fake, monkeypatch, "lost twice", 0, False)
    fake.fail(rf"^/v1/blocks/{P1}/children$", 400, 1, method="PATCH", code="validation_error")
    first = daemon.revert(write_id)
    assert first["ok"] is False and going[0] in fake._trashed_blocks, first
    fake.clear_failures()

    again = daemon.revert(write_id)

    assert again["ok"] is True and again["left"] == [], again
    assert daemon.read_ok()["markdown"] == before


@LATE
def test_the_revert_of_a_replace_that_lost_an_answer_goes_on_after_one_of_its_own_was_lost(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    write_id, going, before = _replace_lost(daemon, fake, monkeypatch, "lost twice", 1, False)
    lost = _loses(fake, monkeypatch, going[2], "lost twice")
    first = daemon.revert(write_id)
    assert first.get("code") == "outcome_unknown", first
    assert "at least 1 of the 3 blocks were trashed" in first["error"], first
    _ended(fake, lost, going[2], late)

    again = daemon.revert(write_id)

    assert again["ok"] is True and again["left"] == [], again
    assert again["trashed"] == 2 - late, again
    assert daemon.read_ok()["markdown"] == before


@LATE
def test_an_edit_made_after_a_replace_that_lost_an_answer_is_not_erased_by_its_revert(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    write_id, _going, before = _replace_lost(daemon, fake, monkeypatch, "lost twice", 1, late)
    fake._children[P1].append(block("paragraph", "someone's"))
    sent = len(daemon.sent())

    for _ in range(2):
        answer = daemon.revert(write_id)
        assert answer.get("code") == "version_conflict", answer
        assert "nothing was written" in answer["error"], answer
    assert len(daemon.sent()) == sent

    fake._children[P1].pop()
    assert daemon.revert(write_id)["ok"] is True
    assert daemon.read_ok()["markdown"] == before


def test_an_edit_made_as_the_revert_of_a_replace_that_lost_an_answer_waits_is_not_erased(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, going, _before = _replace_lost(daemon, fake, monkeypatch, "lost twice", 1, False)
    held = _held(fake, going[1])
    fake.fail(rf"^/v1/blocks/{going[1]}$", 429, 1, retry_after="0", method="DELETE",
              then=lambda: _edit(held))

    answers = [daemon.revert(write_id) for _ in range(2)]

    for answer in answers:  # each names the way by hand that keeps the edit
        assert answer.get("code") == "version_conflict", answer
        assert f"'before' of write {write_id} (tool list_writes)" in answer["error"], answer
        assert f"or added once write {write_id} began, in several calls" in answer["error"], answer
        assert "read the body before writing it again" not in answer["error"], answer
    assert going[1] not in fake._trashed_blocks


@pytest.mark.parametrize("at", [0, 1, 2])
def test_an_edit_made_as_that_revert_waits_to_write_the_body_before_is_not_built_upon(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, at: int
) -> None:
    """A block added in the pause of a 429, that trash landed: the body before is not written
    over it, and the revert goes on once the block is away."""
    write_id, _going, before = _replace_lost(daemon, fake, monkeypatch, "lost twice", at, False)
    fake.fail(rf"^/v1/blocks/{P1}/children$", 429, 1, retry_after="0", method="PATCH",
              then=lambda: fake._children[P1].append(block("paragraph", "someone's")))

    first = daemon.revert(write_id)

    assert first.get("code") == "version_conflict", first
    row = _row(daemon, first["write_id"])
    assert (row["state"], json.loads(row["after_json"])["written"]) == ("failed", 0)
    stood = fake.block_ids(P1)
    assert daemon.read_ok()["markdown"].endswith("new\n\nsomeone's\n")
    for _ in range(2):
        again = daemon.revert(write_id)
        assert again.get("code") == "version_conflict", again
        assert fake.block_ids(P1) == stood

    fake._children[P1].pop()
    last = daemon.revert(write_id)
    assert last["ok"] is True and last["left"] == [], last
    assert daemon.read_ok()["markdown"] == before


def test_a_replace_by_the_same_text_that_lost_an_answer_is_closed_once_the_trash_landed(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The body reads as before it, but its blocks are those of the replace."""
    _put(fake, P1, [block("paragraph", "same")])
    [old], read = fake.block_ids(P1), daemon.read_ok()
    lost = _loses(fake, monkeypatch, old, "lost twice")
    write_id = daemon.call(op="replace_body", profile="editor", page_id=P1, markdown="same",
                           expected_body_version=read["body_version"])["write_id"]
    assert _row(daemon, write_id)["state"] == "unknown"
    _ended(fake, lost, old, True)

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert _row(daemon, write_id)["state"] == "done"
    assert daemon.read_ok()["markdown"] == read["markdown"]


def test_a_replace_that_left_the_body_reading_as_before_is_not_said_to_have_written_nothing(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two blocks alike replaced by one like them, the trash of the second lost."""
    _put(fake, P1, [block("paragraph", "same"), block("paragraph", "same")])
    going, read = fake.block_ids(P1), daemon.read_ok()
    lost = _loses(fake, monkeypatch, going[1], "lost twice")
    write_id = daemon.call(op="replace_body", profile="editor", page_id=P1, markdown="same",
                           expected_body_version=read["body_version"])["write_id"]
    _ended(fake, lost, going[1], False)
    sent = len(daemon.sent())

    answer = daemon.revert(write_id)

    assert answer.get("code") == "invalid_value" and len(daemon.sent()) == sent, answer
    assert "the body reads as it did before" in answer["error"], answer
    assert "nothing of it stands" not in answer["error"], answer

    fake._trash_block(going[1])
    assert daemon.revert(write_id)["ok"] is True
    assert daemon.read_ok()["markdown"] == read["markdown"]


def test_the_revert_of_a_replace_that_lost_an_answer_reads_the_body_once_before_it_writes(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _going, _before = _replace_lost(daemon, fake, monkeypatch, "lost twice", 1, False)
    daemon.mark = len(fake.requests)

    assert daemon.revert(write_id)["ok"] is True

    # Before the first request and once the body before is written; each reads the page as a
    # block and its children.
    assert _body_gets(daemon) == 4


def test_a_replace_by_nothing_whose_only_request_did_not_land_has_nothing_to_revert_yet(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked, going = WRITES["replace_body"](daemon, fake)
    before = daemon.read_ok()["markdown"]
    lost = _loses(fake, monkeypatch, going[0], "lost twice")
    write_id = daemon.call(profile="editor", **{**asked, "markdown": ""})["write_id"]
    assert _row(daemon, write_id)["state"] == "unknown"
    _ended(fake, lost, going[0], False)
    sent = len(daemon.sent())

    for _ in range(2):
        answer = daemon.revert(write_id)
        assert "the body reads as it did before" in answer["error"], answer
    assert len(daemon.sent()) == sent and daemon.read_ok()["markdown"] == before

    fake._trash_block(going[0])
    assert daemon.revert(write_id)["ok"] is True
    assert daemon.read_ok()["markdown"] == before


@LATE
@pytest.mark.parametrize("what", ["delete_blocks", "revert of an append_body"])
def test_an_edit_made_after_a_lost_request_that_may_land_late_is_still_seen(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, what: str, late: bool
) -> None:
    asked, going = WRITES[what](daemon, fake)
    lost = _loses(fake, monkeypatch, going[2], "no time to send it again")
    first = daemon.call(profile="editor", **asked)
    assert first.get("code") == "outcome_unknown", first
    _ended(fake, lost, going[2], late)
    fake._children[P1].append(block("paragraph", "someone's"))
    sent = len(daemon.sent())

    again = daemon.revert(first["write_id"] if what == "delete_blocks" else asked["write_id"])

    assert again["code"] == ("invalid_value" if what == "delete_blocks"
                             else "version_conflict"), again
    assert "someone edited the body" in again["error"] or "has changed" in again["error"], again
    assert len(daemon.sent()) == sent


@pytest.mark.parametrize("what", ["append_body", "delete_blocks"])
def test_a_body_that_takes_most_of_a_call_does_not_hold_back_the_revert_after_a_lost_answer(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """The body is read once to find what the revert before did and to go on from there: a
    call that holds a revert holds the one after an answer that was lost too."""
    write_id = _wide(daemon, what)
    holds = _least(daemon, monkeypatch, write_id)
    fake.fail(r"^/v1/blocks/[^/]+$", 502, 2,
              method="PATCH" if what == "delete_blocks" else "DELETE")
    _each_read_a_second(daemon, monkeypatch, 60)
    lost = daemon.revert(write_id, profile="wide")
    assert lost.get("code") == "outcome_unknown", lost
    _each_read_a_second(daemon, monkeypatch, holds)

    again = daemon.revert(write_id, profile="wide")

    assert again["ok"] is True and again["left"] == [], again


@pytest.mark.parametrize("toggles, gone, each_read", [
    (6, 34, 0.77), (20, 20, 0.77), (42, 1, 0.77), (6, 34, 0.3), (58, 1, 0.3)])
def test_a_body_of_many_reads_is_reverted_after_both_answers_were_lost(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, toggles: int, gone: int,
    each_read: float
) -> None:
    """Blocks with children, each a read, and the blocks deleted after them."""
    blocks = [block("toggle", f"t{n}", children=[block("paragraph", "u")])
              for n in range(toggles)] + [block("paragraph", f"p{n}") for n in range(gone + 1)]
    _put(fake, P1, blocks)
    ids = [b["id"] for b in blocks[-gone:]]
    before = daemon.read_ok()["markdown"]
    write_id = _delete(daemon, ids)["write_id"]
    monkeypatch.setattr(daemon.client, "_sleep", lambda _s: None)
    clock = priced(monkeypatch, 100, get=0.77, patch=2.5, delete=0.85)
    fake.slow("GET", lambda: setattr(clock, "now", clock.now + each_read))
    fake.slow("PATCH", lambda: setattr(clock, "now", clock.now + 2.5))
    fake.fail(rf"^/v1/blocks/{ids[0]}$", 502, 2, method="PATCH")
    first = daemon.revert(write_id)
    assert first.get("code") == "outcome_unknown", first
    fake.clear_failures()

    restored = 0
    while restored < gone:
        again = daemon.revert(write_id)
        assert again["ok"] is True and again["restored"] > 0, again
        restored += again["restored"]

    assert daemon.read_ok()["markdown"] == before


def _puts(fake: FakeNotion, block_id: str, kind: str, where: str) -> Callable[[], None]:
    """What puts a page or a database (`kind`) where the block of the body is, in it, or in a
    block in it, as a person does; called again, it takes that away."""
    held, theirs = _held(fake, block_id), copy.deepcopy(_held(fake, block_id))
    own = _own(kind)

    def puts() -> None:
        if held != theirs:
            held.clear()
            held.update(copy.deepcopy(theirs))
            fake._children.pop(block_id, None)
        elif where == "itself":
            held.pop("paragraph")
            held.update({k: v for k, v in own.items() if k != "id"})
        else:
            held["has_children"] = True
            inner = {**block("toggle", "inner"), "has_children": True}
            fake.put_children(block_id, [own if where == "in it" else inner])
            fake.put_children(inner["id"], [own])

    return puts


KINDS = pytest.mark.parametrize("kind", ["child_page", "child_database"])


@KINDS
@pytest.mark.parametrize("where", ["itself", "in it", "deeper"])
def test_a_block_of_a_delete_a_page_was_put_in_since_is_not_sent_to_the_trash_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, kind: str, where: str
) -> None:
    """Its trash would take a level the revert of the delete does not ask for."""
    write_id, gone, _before = _delete_lost(daemon, fake, monkeypatch, 1)
    stood = [*fake.block_ids(P1), gone[0]]
    _puts(fake, gone[1], kind, where)()
    says = f"block {gone[1]} stands in the body and may go to the trash yet"
    dry = daemon.revert(write_id, dry_run=True)
    assert (dry["ok"], dry.get("restore"), dry.get("left")) == (True, 1, None), dry
    assert says in dry["warning"] and _row(daemon, write_id)["state"] == "unknown", dry

    answer = daemon.revert(write_id)

    assert (answer["ok"], answer.get("restored"), answer.get("left")) == (True, 1, []), answer
    assert says in answer["warning"], answer
    assert fake.deletes().count(gone[1]) == 2 and fake.block_ids(P1) == stood


@KINDS
def test_blocks_that_would_come_back_past_one_a_page_was_put_in_wait_for_it_to_be_moved(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    write_id, gone, before = _delete_lost(daemon, fake, monkeypatch, 2, order=(1, 2, 3))
    puts = _puts(fake, gone[2], kind, "in it")
    puts()
    sent = len(daemon.sent())
    for dry_run in (True, False):
        refused = daemon.revert(write_id, dry_run=dry_run)
        assert refused.get("code") == "invalid_value", refused
        assert "did not stand at the end of their parent" in refused["error"], refused
        assert f"({gone[0]}, {gone[1]})" in refused["error"], refused
        assert f"they stay in the trash: {SEE}{HISTORY}" in refused["error"], refused
    assert len(daemon.sent()) == sent

    puts()
    answer = daemon.revert(write_id)

    assert (answer["ok"], answer.get("restored"), answer.get("left")) == (True, 3, []), answer
    assert answer["warning"] == late_words(write_id, gone[2]), answer
    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("change", ["child_page", "child_database", "moved"])
@pytest.mark.parametrize("waits", [False, True], ids=["as blocks are read", "as Notion waits"])
def test_a_change_of_a_block_after_the_body_was_read_is_seen_before_its_trash(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, change: str, waits: bool
) -> None:
    write_id, gone, _before = _delete_lost(daemon, fake, monkeypatch, 1)
    done: list[int] = []
    puts = partial(_moved, fake, gone[1], ANOTHER_PAGE, trashed=False) if change == "moved" \
        else _puts(fake, gone[1], change, "in it")

    def as_it_is_read() -> None:
        if fake.requests[-1][1] == f"/v1/blocks/{gone[0]}" and not done:
            done.append(1)
            puts()

    if waits:
        fake.fail(rf"^/v1/blocks/{gone[1]}$", 429, 1, retry_after="0", then=puts, method="DELETE")
    else:
        fake.slow("GET", as_it_is_read)
    sent = fake.deletes().count(gone[1])

    answer = daemon.revert(write_id)

    assert answer.get("code") == "version_conflict", answer
    assert gone[1] not in fake._trashed_blocks and gone[0] in fake._trashed_blocks
    assert fake.deletes().count(gone[1]) == sent + waits
    if change != "moved":
        again = daemon.revert(write_id)
        assert (again["ok"], again.get("restored")) == (True, 1), again
        assert gone[1] in again["warning"] and fake.deletes().count(gone[1]) == sent + waits


def test_a_block_with_blocks_in_it_is_sent_to_the_trash_again_and_comes_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocks = [block("paragraph", "p0"), _item("a", _item("b", _item("c"))), block("paragraph", "p")]
    _put(fake, P1, blocks)
    gone = [blocks[2]["id"], blocks[1]["id"]]
    before = daemon.read_ok()["markdown"]
    lost = _loses(fake, monkeypatch, gone[1], "lost twice")
    first = _delete(daemon, gone)
    assert first.get("code") == "outcome_unknown", first
    _ended(fake, lost, gone[1], False)

    answer = daemon.revert(first["write_id"])

    assert (answer["ok"], answer.get("restored")) == (True, 2), answer
    assert answer["warning"] == late_words(first["write_id"], gone[1]), answer
    assert daemon.read_ok()["markdown"] == before


@KINDS
@pytest.mark.parametrize("at", [0, 1])
def test_a_block_of_a_replace_a_page_was_put_in_since_is_not_sent_to_the_trash_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, at: int, kind: str
) -> None:
    write_id, going, _before = _replace_lost(daemon, fake, monkeypatch, "lost twice", at, False)
    _puts(fake, going[at], kind, "in it")()
    sent = len(daemon.sent())

    answer = daemon.revert(write_id)

    assert answer.get("code") == "version_conflict", answer
    assert len(daemon.sent()) == sent and going[at] in fake.block_ids(P1)


def _dear(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, toggles: int,
          went: int, each_read: float, onwards: bool = False) -> tuple[Clock, int, str]:
    """A delete of the last blocks of a body that lost the answer to its last DELETE, `went` in
    the trash before it, in a call of 100 s where each request takes the time it does; before
    them `toggles` blocks with children, each a read. `onwards`: the first of them first."""
    monkeypatch.setattr(daemon.client, "_sleep", lambda _s: None)
    blocks = [block("toggle", f"t{n}", children=[block("paragraph", "u")])
              for n in range(toggles)] + [block("paragraph", f"p{n}") for n in range(went + 2)]
    _put(fake, P1, blocks)
    gone = [b["id"] for b in blocks[-went - 1:]][::1 if onwards else -1]
    before = daemon.read_ok()["markdown"]
    fake.fail(rf"^/v1/blocks/{gone[-1]}$", 502, 2, method="DELETE")
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 300)  # the delete alone
    first = _delete(daemon, gone)
    assert first.get("code") == "outcome_unknown", first
    fake.clear_failures()
    clock = priced(monkeypatch, 100, get=0.77, patch=2.5, delete=0.85)
    for method, took in (("GET", each_read), ("PATCH", 2.5), ("DELETE", 0.85)):
        fake.slow(method, partial(lambda s: setattr(clock, "now", clock.now + s), took))
    return clock, first["write_id"], before


@pytest.mark.parametrize("toggles, went, each_read, late", [
    *((*case, late) for late in (False, True) for case in (
        (0, 34, 0.77), (20, 20, 0.77), (40, 1, 0.77), (40, 2, 0.77), (40, 5, 0.77), (0, 34, 0.3),
        (20, 20, 0.3))),
    (0, 34, 2.7, False), (0, 34, 3.5, False)])
def test_the_revert_of_a_delete_that_lost_an_answer_goes_on_with_each_call(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, toggles: int, went: int,
    each_read: float, late: bool
) -> None:
    """What tells whether the delete landed is read by each call while its last block stands:
    it leaves time to bring back a block at the least."""
    clock, write_id, before = _dear(daemon, fake, monkeypatch, toggles, went, each_read)
    lost = json.loads(_row(daemon, write_id)["after_json"])["may_go"]
    if late:
        fake._trash_block(lost)

    restored = compared = 0
    while restored <= went:
        clock.now = 0
        dry = daemon.revert(write_id, dry_run=True)
        clock.now = 0
        answer = daemon.revert(write_id)
        assert answer["ok"] is True and answer["restored"] > 0, answer
        assert answer.get("warning") == (
            None if lost in answer["left"] else late_words(write_id, lost)), answer
        if (dry["restore"], dry.get("left", 0)) == (answer["restored"], len(answer["left"])):
            assert dry.get("warning") == answer.get("warning"), dry
            compared += 1
        restored += answer["restored"]

    assert restored == went + 1 and daemon.read_ok()["markdown"] == before
    assert compared, "no dry run said how far its revert goes"


@pytest.mark.parametrize("onwards", [False, True], ids=["the last first", "the first first"])
def test_a_trash_the_call_has_no_price_for_is_not_sent_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, onwards: bool
) -> None:
    """The block in the trash alone comes back in one call; with that trash first it would not."""
    clock, write_id, before = _dear(daemon, fake, monkeypatch, 60, 1, 0.77, onwards)
    sent = len(daemon.sent())
    dry = daemon.revert(write_id, dry_run=True)
    clock.now = 0

    answer = daemon.revert(write_id)

    if onwards:  # past the block that stands
        assert dry.get("code") == answer.get("code") == "invalid_value", answer
        assert len(daemon.sent()) == sent
        return
    assert (dry["restore"], answer["ok"], answer.get("restored")) == (1, True, 1), answer
    assert "may go to the trash yet" in answer["warning"], answer
    assert daemon.read_ok()["markdown"] == before


@LATE
def test_the_revert_of_a_delete_that_lost_an_answer_reads_nothing_twice_before_it_writes(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    write_id, gone, _before = _delete_lost(daemon, fake, monkeypatch, 2)
    if late:
        fake._trash_block(gone[2])
    asked = len(fake.requests)

    answer = daemon.revert(write_id)

    assert answer["ok"] is True, answer
    read = [path for method, path, *_ in fake.requests[asked:asked + next(
        n for n, r in enumerate(fake.requests[asked:]) if r[0] != "GET")]]
    assert sum(path.startswith(f"/v1/blocks/{P1}/children") for path in read) == 1, read
    assert [read.count(f"/v1/blocks/{block_id}") for block_id in gone] == [1, 1, 1], read


# -- what the answers and the prices above go by ----------------------------------------


def test_a_delete_refused_part_way_whose_body_is_not_read_has_no_revert_and_says_so(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The body tells a revert how far a delete came only where the answer to a trash was
    lost. The version of the one that lost its last child cannot be reckoned."""
    monkeypatch.setattr(daemon.client, "_sleep", lambda _s: None)
    children = [block("paragraph", text) for text in "ab"]
    _put(fake, P1, [block("paragraph", "p"), block("toggle", "t", children=children)])
    gone = [children[1]["id"], children[0]["id"]]
    fake.fail(rf"^/v1/blocks/{gone[1]}$", 400, 1, method="DELETE", code="validation_error",
              then=lambda: fake.fail(r"/children$", 500, 60, method="GET"))

    first = _delete(daemon, gone)

    assert first.get("code") == "partial_write", first
    assert first["error"].endswith("read the body before writing it again"), first
    fake.clear_failures()
    again = daemon.revert(first["write_id"])
    assert again.get("code") == "invalid_value" and "is not known" in again["error"], again


def test_a_trash_there_was_no_time_to_send_again_leaves_the_delete_to_the_next_revert(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait Notion asked for took the call: that block still stands."""
    write_id, gone, before = _delete_lost(daemon, fake, monkeypatch, 1)
    clock = priced(monkeypatch, 30)
    monkeypatch.setattr(daemon.client, "_sleep", lambda _s: None)
    fake.fail(rf"^/v1/blocks/{gone[1]}$", 429, 1, method="DELETE", retry_after="1",
              then=lambda: setattr(clock, "now", 29.8))

    first = daemon.revert(write_id)

    assert first.get("code") == "busy" and _row(daemon, write_id)["state"] == "unknown", first
    clock.now = 0
    again = daemon.revert(write_id)
    assert (again["ok"], again.get("restored"), again.get("left")) == (True, 2, []), again
    assert daemon.read_ok()["markdown"] == before


def test_a_block_not_read_yet_is_not_brought_back_for_the_one_sent_to_the_trash_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There is time to read the first alone; the second was trashed on another page."""
    write_id, gone, _before = _delete_lost(daemon, fake, monkeypatch, 2, order=(1, 2, 3))
    _moved(fake, gone[1], ANOTHER_PAGE)
    _slow_looks(fake, monkeypatch, [14, 1])

    answer = daemon.revert(write_id)

    assert (answer["ok"], answer.get("restored"), answer.get("left")) == (
        True, 1, gone[1:]), answer
    assert _restores(fake) == gone[:1] and gone[1] in fake._trashed_blocks


def test_a_block_read_to_close_the_delete_takes_no_time_of_the_revert_a_second_time(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The call has 30 s: one read of a block, of 14 s, and no second one."""
    write_id, gone, before = _delete_lost(daemon, fake, monkeypatch, 1, order=(2, 3))
    fake._trash_block(gone[1])
    clock = _slow_looks(fake, monkeypatch, [14])

    answer = daemon.revert(write_id)

    assert (answer["ok"], answer.get("restored"), answer.get("left")) == (
        True, 1, gone[1:]), answer
    clock.now = 0
    assert daemon.revert(write_id)["left"] == [] and daemon.read_ok()["markdown"] == before


def test_the_reads_of_a_block_that_stays_are_not_in_the_price_of_the_others(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is read with the body, and not once more before a trash that is not sent."""
    def least(levels: int) -> int:
        held = block("paragraph", "u")
        for n in range(levels):
            held = _item(f"i{n}", held)
        blocks = [block("paragraph", "p0"), held, block("paragraph", "p2")]
        _put(fake, P1, blocks)
        gone = [blocks[2]["id"], held["id"]]
        lost = _loses(fake, monkeypatch, gone[1], "lost twice")
        first = _delete(daemon, gone)
        assert first.get("code") == "outcome_unknown", first
        _ended(fake, lost, gone[1], False)
        for holds in range(3, 60):
            priced(monkeypatch, holds)
            dry = daemon.revert(first["write_id"], dry_run=True)
            if dry["ok"]:
                assert dry["restore"] == 1 and "stands in the body" in dry["warning"], dry
                return holds
        raise AssertionError("no revert goes through")

    assert least(3) - least(0) == 3


def test_a_block_notion_does_not_give_any_more_is_not_taken_for_one_moved_away(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The trash whose answer was lost landed, and the block is gone from the trash too."""
    asked, going = WRITES["revert of an append_body"](daemon, fake)
    fake.fail(rf"^/v1/blocks/{going[0]}$", 502, 2, method="DELETE")
    assert daemon.call(profile="editor", **asked).get("code") == "outcome_unknown"
    fake.clear_failures()
    fake._trash_block(going[0])
    fake.fail(rf"^/v1/blocks/{going[0]}$", 404, 99, method="GET", code="object_not_found")

    again = daemon.call(profile="editor", **asked)

    assert (again["ok"], again.get("trashed"), again.get("left")) == (True, 2, []), again


def test_a_block_that_came_back_elsewhere_is_named_beside_the_one_that_stands(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, gone, _before = _delete_lost(daemon, fake, monkeypatch, 1)
    _puts(fake, gone[1], "child_page", "in it")()
    fake.slow("PATCH", lambda: _moved(fake, gone[0], ANOTHER_PAGE))

    answer = daemon.revert(write_id)

    assert answer["ok"] is True, answer
    assert f"block {gone[0]} came back on page {ANOTHER_PAGE}" in answer["warning"], answer
    assert f"block {gone[1]} stands in the body and may go" in answer["warning"], answer


def test_a_block_brought_back_by_hand_as_the_revert_reads_is_not_said_to_be_moved(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, gone, _before = _three(daemon, fake)

    def back() -> None:
        if fake.requests[-1][1] == f"/v1/blocks/{gone[0]}":
            fake._update_block(gone[1], {"in_trash": False})

    fake.slow("GET", back)

    answer = daemon.revert(write_id)

    assert answer.get("code") == "version_conflict" and _restores(fake) == [], answer
    assert f"block {gone[1]} is neither in the body nor in the trash" in answer["error"], answer
    assert "move it back" not in answer["error"], answer


def test_the_blocks_in_a_block_sent_to_the_trash_again_are_priced_once_for_each_read(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The body before, the block again before its trash, and the body after."""
    def least(levels: int) -> int:
        held = block("paragraph", "u")
        for n in range(levels):
            held = _item(f"i{n}", held)
        blocks = [block("paragraph", "p0"), held, block("paragraph", "p2")]
        _put(fake, P1, blocks)
        gone = [blocks[2]["id"], held["id"]]
        lost = _loses(fake, monkeypatch, gone[1], "lost twice")
        first = _delete(daemon, gone)
        assert first.get("code") == "outcome_unknown", first
        _ended(fake, lost, gone[1], False)
        for holds in range(3, 60):
            priced(monkeypatch, holds)
            dry = daemon.revert(first["write_id"], dry_run=True)
            if dry.get("restore") == 2 and "stands in the body" not in dry["warning"]:
                return holds
        raise AssertionError("no revert goes through")

    assert least(3) - least(0) == 3 * 3


def test_the_read_that_closes_an_append_is_not_counted_against_the_call_made_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next one finds the row closed: `busy`, and not a body too large for any call."""
    _put(fake, P1, [block("paragraph", "kept")])
    before = daemon.read_ok()["markdown"]
    write_id = _append(daemon, TEXT)["write_id"]
    holds = _least(daemon, monkeypatch, write_id)
    _each_read_a_second(daemon, monkeypatch, 600)
    _undone(daemon, write_id)
    fake.fail(APPENDS, 502, 1, method="PATCH", after=1,
              then=lambda: break_reads(daemon, fake, r"^/v1/blocks/", "stops"))
    lost = _append(daemon, TEXT)
    assert lost.get("code") == "outcome_unknown", lost
    _going_on(daemon, fake)
    _each_read_a_second(daemon, monkeypatch, holds)

    first = daemon.revert(lost["write_id"], profile="wide")

    assert first.get("code") == "busy" and "call again" in first["error"], first
    _each_read_a_second(daemon, monkeypatch, holds)
    assert daemon.revert(lost["write_id"], profile="wide")["ok"] is True
    _each_read_a_second(daemon, monkeypatch, 600)
    _undone(daemon, lost["write_id"])
    assert daemon.read_ok()["markdown"] == before
