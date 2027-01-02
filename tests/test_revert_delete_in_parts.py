"""The revert of a `delete_blocks` of more blocks than one call brings back: each call brings
back those it has the time to read and to take out of the trash, from the first, and leaves
the rest to the next. So for a delete whose outcome is not known, whose row is closed once each
of its blocks was read to be in the trash where it stood.

Notion is the fake on 127.0.0.1, each request at the time it takes on the clock of the test;
every id and text is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from daemon import NOW, PROFILES, Daemon, page_id, text
from daemon import P1 as PAGE
from fake_notion import FakeNotion
from test_append_body import Clock, journaled_revert, priced
from test_body import block
from test_conflict_body_copy import _copy, _drain, _keep, _queue
from test_delete_blocks import HISTORY, SEE, _delete, _restores
from test_delete_blocks_own_content import _own
from test_delete_blocks_repeat import _edit
from test_read_body import _put
from test_revert_lands_late import _dear, late_words
from test_write_body_lost_then_next import _held
from test_write_first_request import _pause
from test_write_killed_body import LANDS, _killed
from test_write_moved_then_trashed import ANOTHER_PAGE, _follows, _moved
from test_write_stopped import _row, started  # noqa: F401 - a fixture

from trove import db, sources, write_protocol
from trove.notion import LOOKS_MAX
from trove.sync import body_read, outside
from trove.sync.write_journal import UNSENT


def _timed(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
           get: float = 0.77) -> Clock:
    """A call of 100 s, the requests at the prices of the product, a read taking `get`."""
    monkeypatch.setattr(daemon.client, "_sleep", lambda _s: None)
    clock = priced(monkeypatch, 100, get=0.77, patch=2.5, delete=0.85)
    for method, took in (("GET", get), ("PATCH", 2.5), ("DELETE", 0.85)):
        fake.slow(method, partial(lambda s: setattr(clock, "now", clock.now + s), took))
    return clock


def _after(daemon: Daemon, write_id: int) -> dict[str, Any]:
    kept = json.loads(_row(daemon, write_id)["after_json"])
    assert isinstance(kept, dict)
    return kept


def _not_read(write_id: int, left: bool) -> str:
    again = f"revert write {write_id} again for the blocks left, and " if left else ""
    return ("one call has no time to read the body once more after the blocks are back, and its "
            f"body_version is not known: {again}read_body before writing the body again")


def _says_the_way(answer: dict[str, Any], fake: FakeNotion, gone: list[str]) -> None:
    """The refusal ends with those of `gone` still in the trash, and the way to them. None of
    them was read: someone may have moved one."""
    left = [b for b in gone if b in fake._trashed_blocks]
    assert left and answer["error"].endswith(f"{SEE}{HISTORY}: {', '.join(left)}"), answer


def _calls(daemon: Daemon, clock: Clock, write_id: int, gone: list[str],
           between: Callable[[int], object] = lambda _n: None, *,
           unread: bool | None = False, edited: bool = False, may_go: str | None = None,
           **extra: Any) -> list[dict]:
    """The revert called until nothing is left: each brings some of `gone` back, the first of
    those left, and its row says so. `between` runs after each, given its number. `unread`: the
    body is too large to be read after them too, and the answer says so; None: by some calls.
    `edited`: someone edited the body elsewhere, which the last answer tells. `may_go`: the block
    whose trash was sent once, with no answer, be it that the daemon stopped there. Each answer
    tells it, and each block whose trash was sent twice, its answer lost, once that one is back."""
    answers: list[dict] = []
    sent = daemon.fake.deletes()
    asked_twice = [b for b in dict.fromkeys(sent) if sent.count(b) > 1]
    left = gone
    while left:
        clock.now = 0
        answer = daemon.revert(write_id, **extra)
        assert answer["ok"] is True and answer["restored"] > 0, answer
        assert unread is None or (answer["body_version"] is None) == unread, answer
        if edited and not answer["left"]:
            told, last, _ = answer.pop("warning").partition(
                f"the body is not as it was before write {write_id}: ")
            assert last, told
            if told:
                answer["warning"] = told.removesuffix("; ")
        said = [] if answer["body_version"] else [_not_read(write_id, bool(answer["left"]))]
        late = [b for b in dict.fromkeys([*asked_twice, *([may_go] if may_go else [])])
                if b not in answer["left"]]
        if late:
            said.append(late_words(write_id, *late))
        assert answer.get("warning") == ("; ".join(said) or None), answer
        assert answer["left"] == left[answer["restored"]:], answer
        row = _row(daemon, answer["write_id"])
        assert (row["state"], row["reverts"], row["version_after"]) == (
            "done", write_id, answer["body_version"] or "unknown"), row
        assert _after(daemon, row["id"]) == {
            "restored_ids": left[:answer["restored"]], "left": answer["left"]}
        left = answer["left"]
        assert (_row(daemon, write_id)["reverted_by"] is None) == bool(left)
        answers.append(answer)
        if left:
            between(len(answers))
    return answers


# -- a delete that is done ---------------------------------------------------------------


@pytest.mark.parametrize(("many", "children"), [(39, 0), (100, 0), (110, 0), (55, 1)])
def test_a_delete_of_many_blocks_is_reverted_by_as_many_calls_as_it_takes(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, many: int, children: int
) -> None:
    clock = _timed(daemon, fake, monkeypatch)
    blocks = [block("paragraph", "stays"), *(
        block("toggle", f"p{n}", children=[block("paragraph", "in it")] * children)
        for n in range(many))]
    _put(fake, PAGE, blocks)
    before = daemon.read_ok()["markdown"]
    gone = [b["id"] for b in blocks[1:]]
    clock.now = 0
    done = _delete(daemon, gone)
    assert (done["ok"], done["left"]) == (True, []), done
    write_id = done["write_id"]
    clock.now = 0

    dry = daemon.revert(write_id, dry_run=True)
    answers = _calls(daemon, clock, write_id, gone)

    assert (dry["restore"], dry.get("left", 0)) == (
        answers[0]["restored"], len(answers[0]["left"])), dry
    assert 1 < len(answers) <= -(-many // 20), answers
    assert _row(daemon, write_id)["state"] == "done"
    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("ends", ["done", "its last answer lost", "stopped after one block"])
@pytest.mark.parametrize(("many", "stay", "goes"), [
    (1, 120, True), (1, 121, False), (2, 120, True), (2, 121, False)])
def test_a_delete_whose_revert_would_have_no_time_for_a_block_is_refused(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, many: int, stay: int,
    goes: bool, ends: str
) -> None:
    """The DELETEs take less than the block to look at and its PATCH: the delete has the time,
    and the revert would not, however many of the blocks went."""
    clock = _timed(daemon, fake, monkeypatch)
    blocks = [*(block("toggle", f"s{n}", children=[block("paragraph", "u")]) for n in range(stay)),
              *(block("paragraph", f"p{n}") for n in range(many))]
    _put(fake, PAGE, blocks)
    before = daemon.read_ok()["markdown"]
    gone = [b["id"] for b in blocks[stay:]]
    lost = {"done": None, "its last answer lost": gone[0], "stopped after one block": gone[-1]}[ends]
    if lost is not None:
        fake.fail(rf"^/v1/blocks/{lost}$", 502, 2, method="DELETE")
    clock.now = 0

    answer = _delete(daemon, gone[::-1])

    if not goes:
        assert answer["code"] == "body_too_large" and not daemon.sent(), answer
        assert "its revert would not" in answer["error"], answer
        assert "delete them in Notion; nothing was written" in answer["error"], answer
        clock.now = 0
        assert _delete(daemon, gone[::-1], dry_run=True)["code"] == "body_too_large"
        return
    if lost is not None:
        assert answer["code"] == "outcome_unknown", answer
        fake.clear_failures()
        fake._trash_block(lost)

    _calls(daemon, clock, answer["write_id"], [b for b in gone if b in fake._trashed_blocks],
           unread=None, may_go=lost)

    assert daemon.read_ok()["markdown"] == before


@LANDS
def test_a_delete_of_the_largest_body_it_takes_killed_part_way_is_reverted(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, landed: bool,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch
) -> None:
    """A body one more block of which has the delete refused: the revert of what went has the
    time to bring it back."""
    stay = [block("toggle", f"s{n}", children=[block("paragraph", "u")]) for n in range(120)]
    ends = [block("paragraph", text) for text in ("y", "z")]
    _put(fake, PAGE, [*stay, *ends])
    before = started[-1].read_ok()["markdown"]
    gone = [b["id"] for b in ends]
    d, write_id = _killed(started, short_dir, fake, "DELETE", r"^/v1/blocks/", 2, landed,
                          op="delete_blocks", block_ids=gone[::-1])
    clock = _timed(d, fake, monkeypatch)

    _calls(d, clock, write_id, gone if landed else gone[1:], unread=None,
           may_go=None if landed else gone[0], profile="wide")

    assert d.read_ok()["markdown"] == before


@pytest.mark.parametrize(("holds", "waited", "said"), [
    (4.9, 0.0, "this delete_blocks takes 4 requests"),
    (4.9, 0.5, "this delete_blocks takes 4 requests"),
    (5, 0.0, "its revert would not"),
    (5, 0.5, "its revert would not"),
])
def test_a_delete_refused_when_made_again_too_is_told_why_and_not_to_call_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, holds: float,
    waited: float, said: str
) -> None:
    """Each request takes 1 s: 5 with the read of where the page is, and its revert 6. A delete
    that does not fit itself is not said to; one whose revert does not is not `busy` for what
    this call waited."""
    blocks = [block("paragraph", "line"), block("paragraph", "last")]
    _put(fake, PAGE, blocks)
    version = daemon.read_ok()["body_version"]
    clock = priced(monkeypatch, holds)

    def takes() -> None:
        if fake.requests[-1][1].startswith("/v1/pages/"):
            clock.now += 1 + waited

    fake.slow("GET", takes)

    answer = _delete(daemon, [blocks[1]["id"]], expected_body_version=version)

    assert answer["code"] == "body_too_large" and said in answer["error"], answer
    assert "call again" not in answer["error"], answer
    assert fake.deletes() == []


def test_a_delete_that_fits_with_its_revert_is_busy_for_a_wait_alone(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each request takes 1 s: 5 with the read of where the page is, and its revert 6, all one
    call has. What this call waited is not of the next: that one goes, and its revert too."""
    blocks = [block("paragraph", "line"), block("paragraph", "last")]
    _put(fake, PAGE, blocks)
    read = daemon.read_ok()
    clock = priced(monkeypatch, 6)
    waited = 1.5

    def takes() -> None:
        if fake.requests[-1][1].startswith("/v1/pages/"):
            clock.now += 1 + waited

    fake.slow("GET", takes)
    gone = [blocks[1]["id"]]

    held_up = _delete(daemon, gone, expected_body_version=read["body_version"])

    assert held_up.get("code") == "busy" and "call again" in held_up["error"], held_up
    assert fake.deletes() == []
    waited = 0.0
    answer = _delete(daemon, gone, expected_body_version=read["body_version"])
    assert (answer["ok"], answer["trashed"], answer["revertible"]) == (True, 1, True), answer
    back = daemon.revert(answer["write_id"])
    assert back["ok"] is True, back
    assert daemon.read_ok()["markdown"] == read["markdown"]


def test_a_delete_no_revert_brings_back_is_not_refused_for_the_time_of_one(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The block does not stand at the end, where Notion would bring it back to: the delete is
    the last word on it whatever the size of the body."""
    _timed(daemon, fake, monkeypatch)
    blocks = [block("paragraph", "goes"), *(
        block("toggle", f"s{n}", children=[block("paragraph", "u")]) for n in range(121))]
    _put(fake, PAGE, blocks)
    gone = [blocks[0]["id"]]

    dry = _delete(daemon, gone, dry_run=True)
    answer = _delete(daemon, gone)

    assert (dry["ok"], dry["trash"], dry["revertible"]) == (True, 1, False), dry
    assert (answer["ok"], answer["trashed"], answer["revertible"]) == (True, 1, False), answer
    assert fake._trashed_blocks.keys() >= set(gone)


def test_a_call_that_brings_blocks_back_leaves_time_to_read_the_body_after_them(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What is in the blocks takes most of a call to read: the answer comes while it is still
    waited for."""
    clock = _timed(daemon, fake, monkeypatch)
    one = block("toggle", "deep", children=[
        block("toggle", f"t{n}", children=[block("paragraph", "u")]) for n in range(88)])
    blocks = [block("paragraph", "stays"), one, *(block("paragraph", f"p{n}") for n in range(40))]
    _put(fake, PAGE, blocks)
    before = daemon.read_ok()["markdown"]
    gone = [b["id"] for b in blocks[1:]]
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 200)  # the delete alone
    write_id = _delete(daemon, gone)["write_id"]
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 100)

    def in_time(_n: int = 0) -> None:
        waits = write_protocol.ANSWER_TIMEOUT_S - write_protocol.ANSWER_MARGIN_S
        assert clock.now <= waits + write_protocol.GET_COST_S

    answers = _calls(daemon, clock, write_id, gone, in_time, unread=None)

    assert answers[0]["body_version"] is not None  # it takes no more blocks than that leaves
    assert answers[-1]["body_version"] is None  # that block read twice is past one call
    in_time()
    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize(("stay", "many"), [(20, 45), (10, 60), (40, 40), (60, 30)])
def test_blocks_with_children_that_make_the_body_large_as_they_come_back_all_do(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, stay: int, many: int
) -> None:
    """Each is read by the next call, before and after: soon there is time for the one alone."""
    clock = _timed(daemon, fake, monkeypatch)
    blocks = [block("toggle", f"t{n}", children=[block("paragraph", "u")])
              for n in range(stay + many)]
    _put(fake, PAGE, blocks)
    before = daemon.read_ok()["markdown"]
    gone = [b["id"] for b in blocks[stay:]]
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 200)  # the delete alone
    write_id = _delete(daemon, gone)["write_id"]
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 100)

    answers = _calls(daemon, clock, write_id, gone, unread=None)

    assert answers[-1]["body_version"] is None and daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize(("stay", "goes"), [(119, True), (120, False)])
def test_a_delete_the_last_call_would_not_bring_back_whole_is_refused_by_the_first(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, stay: int, goes: bool
) -> None:
    """There is time to bring one block back; with it back, not for the other."""
    clock = _timed(daemon, fake, monkeypatch)
    blocks = [block("toggle", f"t{n}", children=[block("paragraph", "u")])
              for n in range(stay + 2)]
    _put(fake, PAGE, blocks)
    before = daemon.read_ok()["markdown"]
    gone = [b["id"] for b in blocks[stay:]]
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 300)  # the delete alone
    write_id = _delete(daemon, gone)["write_id"]
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 100)
    if goes:
        assert len(_calls(daemon, clock, write_id, gone, unread=True)) == 2
        assert daemon.read_ok()["markdown"] == before
        return
    clock.now, sent = 0, len(daemon.sent())

    answer = daemon.revert(write_id)

    assert answer.get("code") == "body_too_large", answer
    assert "nothing was written" in answer["error"], answer
    _says_the_way(answer, fake, gone)
    assert len(daemon.sent()) == sent


def test_a_delete_one_call_brings_back_whole_is_not_refused_for_a_call_after_it(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the first of them back there would be no time for the other."""
    clock = _timed(daemon, fake, monkeypatch)
    deep = block("toggle", "deep", children=[
        block("toggle", f"t{n}", children=[block("paragraph", "u")]) for n in range(125)])
    blocks = [block("paragraph", "stays"), deep, block("paragraph", "p")]
    _put(fake, PAGE, blocks)
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 200)  # the delete alone
    before = daemon.read_ok()["markdown"]
    gone = [b["id"] for b in blocks[1:]]
    write_id = _delete(daemon, gone)["write_id"]
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 100)

    assert len(_calls(daemon, clock, write_id, gone, unread=True)) == 1

    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 200)
    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize(("inside", "deep", "stay", "goes"), [
    (False, 119, 97, True), (False, 119, 98, False), (False, 118, 98, True),
    (True, 118, 98, True), (True, 118, 99, False), (True, 117, 99, True), (True, 116, 0, True),
    (True, 117, 0, False)])
def test_the_list_of_blocks_that_grows_past_a_page_is_in_the_price_of_the_last_call(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, inside: bool,
    deep: int, stay: int, goes: bool
) -> None:
    """Notion gives a hundred of them in one answer. With two of the three back beside the one
    that is `deep` and those that `stay`, the last call reads one answer or two.
    `inside`: they stood in a block beside it; left with none, it takes the
    first call two requests more, to tell it from a block of a page in the trash."""
    clock = _timed(daemon, fake, monkeypatch)
    held = block("toggle", "deep", children=[
        block("toggle", f"t{n}", children=[block("paragraph", "u")]) for n in range(deep)])
    listed = [block("paragraph", f"p{n}") for n in range(stay + 3)]
    blocks = [held, *([block("toggle", "holds", children=listed)] if inside else listed)]
    _put(fake, PAGE, blocks)
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 300)  # the delete alone
    before = daemon.read_ok()["markdown"]
    gone = [b["id"] for b in listed[-3:]]
    write_id = _delete(daemon, gone)["write_id"]
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 100)
    if goes:
        _calls(daemon, clock, write_id, gone, unread=True)
        monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 300)
        assert daemon.read_ok()["markdown"] == before
        return
    clock.now, sent = 0, len(daemon.sent())

    answer = daemon.revert(write_id)

    assert answer.get("code") == "body_too_large" and len(daemon.sent()) == sent, answer


@pytest.mark.parametrize(("deep", "nested", "goes"), [
    (116, 2, True), (116, 3, False), (115, 3, True)])
def test_the_block_a_delete_left_with_none_is_in_the_price_of_the_last_call(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, deep: int, nested: int,
    goes: bool
) -> None:
    """The first call reads that block empty, two requests more than the last, which finds some
    of its blocks back. What those hold, `nested` one in another, takes the last a request each:
    it is the dearer of the two from the third on."""
    clock = _timed(daemon, fake, monkeypatch)
    held = block("toggle", "deep", children=[
        block("toggle", f"t{n}", children=[block("paragraph", "u")]) for n in range(deep)])
    first = block("paragraph", "u")
    for n in range(nested):
        first = block("toggle", f"n{n}", children=[first])
    listed = [first, block("paragraph", "p1"), block("paragraph", "p2")]
    _put(fake, PAGE, [held, block("toggle", "holds", children=listed)])
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 300)  # the delete alone
    before = daemon.read_ok()["markdown"]
    gone = [b["id"] for b in listed]
    write_id = _delete(daemon, gone)["write_id"]
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 100)
    if goes:
        assert len(_calls(daemon, clock, write_id, gone, unread=True)) > 1
        monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 300)
        assert daemon.read_ok()["markdown"] == before
        return
    clock.now, sent = 0, len(daemon.sent())

    answer = daemon.revert(write_id)

    assert answer.get("code") == "body_too_large" and len(daemon.sent()) == sent, answer


@pytest.mark.parametrize(("inside", "deep", "stay", "unread"), [
    (False, 58, 96, False), (False, 58, 97, True), (True, 57, 97, False), (True, 57, 98, True)])
def test_the_list_of_blocks_that_grows_past_a_page_is_in_the_price_of_the_read_after(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, inside: bool,
    deep: int, stay: int, unread: bool
) -> None:
    """With the three back beside the one that is `deep` and those that `stay`, the body takes
    two answers more to read than before, of what the last of them holds, or three where the list
    goes past a page: one call has the time for the first alone. `inside`: they stood in a block
    beside it."""
    clock = _timed(daemon, fake, monkeypatch)
    held = block("toggle", "deep", children=[
        block("toggle", f"t{n}", children=[block("paragraph", "u")]) for n in range(deep)])
    listed = [*(block("paragraph", f"p{n}") for n in range(stay + 2)),
              block("toggle", "last", children=[
                  block("toggle", "inner", children=[block("paragraph", "u")])])]
    _put(fake, PAGE, [held, *([block("toggle", "holds", children=listed)] if inside else listed)])
    before = daemon.read_ok()["markdown"]
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 300)  # the delete alone
    gone = [b["id"] for b in listed[-3:]]
    write_id = _delete(daemon, gone)["write_id"]
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 100)

    assert len(_calls(daemon, clock, write_id, gone, unread=unread)) == 1

    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("known", [True, False], ids=["done", "its outcome not known"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_delete_one_call_brings_no_block_of_back_says_what_does(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, known: bool, dry_run: bool
) -> None:
    """The read of the body and the one block take more than a call: the next would be
    refused so too."""
    clock, write_id, _before = _dear(daemon, fake, monkeypatch, 123, 1, 0.77)
    gone = next(iter(_after(daemon, write_id)["siblings"].values()))
    fake._trash_block(_after(daemon, write_id)["may_go"])
    if known:
        with daemon.conn:
            daemon.conn.execute("UPDATE writes SET state = 'done', version_after = ? WHERE id = ?",
                                (daemon.read_ok()["body_version"], write_id))
            kept = _after(daemon, write_id)
            ids = [*kept.pop("trashed_ids"), *kept.pop("left")]
            kept.pop("may_go")
            daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?", (
                json.dumps({**kept, "trashed_ids": ids, "left": []}), write_id))
    sent = len(daemon.sent())
    for _ in range(2):
        clock.now = 0
        answer = daemon.revert(write_id, dry_run=dry_run)
        assert answer.get("code") == "body_too_large", answer
        assert "nothing was written" in answer["error"], answer
        _says_the_way(answer, fake, gone)
    assert len(daemon.sent()) == sent


def test_a_refusal_for_the_page_history_names_no_block_that_stands_in_the_body(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delete lost the answer to its last DELETE, and that block did not go."""
    _clock, write_id, _before = _dear(daemon, fake, monkeypatch, 122, 2, 0.77)
    stands = _after(daemon, write_id)["may_go"]
    assert stands in fake.block_ids(PAGE)

    answer = daemon.revert(write_id)

    assert answer.get("code") == "body_too_large" and stands not in answer["error"], answer
    _says_the_way(answer, fake, next(iter(_after(daemon, write_id)["siblings"].values())))


def test_a_body_too_large_to_be_read_once_is_refused_with_all_the_blocks_named(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, gone, _before = _three_gone(daemon, fake, monkeypatch)
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 1)  # the body takes two
    sent = len(daemon.sent())

    answer = daemon.revert(write_id)

    assert answer.get("code") == "body_too_large" and len(daemon.sent()) == sent, answer
    _says_the_way(answer, fake, gone)


def test_the_revert_of_a_part_of_a_revert_says_how_the_blocks_are_trashed_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _timed(daemon, fake, monkeypatch)
    blocks = [block("paragraph", f"p{n}") for n in range(61)]
    _put(fake, PAGE, blocks)
    gone = [b["id"] for b in blocks[1:]]
    write_id = _delete(daemon, gone)["write_id"]
    clock.now = 0
    part = daemon.revert(write_id)
    clock.now = 0

    answer = daemon.revert(part["write_id"])

    assert answer.get("code") == "invalid_value", answer
    assert "to trash them again, delete_blocks them" in answer["error"], answer
    _calls(daemon, clock, write_id, part["left"])


# -- the read of the body after ------------------------------------------------------------


def _three_gone(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
                ) -> tuple[int, list[str], str]:
    """The last three of four blocks deleted, in the order they stood, by a call long enough:
    the write, the blocks and the body before."""
    monkeypatch.setattr(daemon.client, "_sleep", lambda _s: None)
    blocks = [block("paragraph", f"p{n}") for n in range(4)]
    _put(fake, PAGE, blocks)
    before = daemon.read_ok()["markdown"]
    gone = [b["id"] for b in blocks[1:]]
    return _delete(daemon, gone)["write_id"], gone, before


def _after_the_last_patch(fake: FakeNotion, asked: int) -> list[str]:
    methods = [r[0] for r in fake.requests[asked:]]
    return methods[len(methods) - methods[::-1].index("PATCH"):]


def test_the_copy_of_a_body_not_read_after_a_revert_is_read_anew(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _gone, before = _three_gone(daemon, fake, monkeypatch)
    _keep(daemon)
    without = _copy(daemon)
    # The body, a block, the page and the PATCH; the body once more is 7.
    priced(monkeypatch, 5)
    asked = len(fake.requests)

    answer = daemon.revert(write_id)

    assert (answer["ok"], answer.get("restored"), answer.get("body_version", 0)) == (
        True, 3, None), answer
    assert _after_the_last_patch(fake, asked) == []
    assert _queue(daemon)[PAGE]["reason"] == "refresh"
    _drain(daemon)
    now = daemon.read_ok()
    assert _copy(daemon) == now["body_version"] != without and now["markdown"] == before


def test_a_revert_refused_part_way_with_no_time_to_read_the_body_is_gone_on_from(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, gone, before = _three_gone(daemon, fake, monkeypatch)
    clock = priced(monkeypatch, 5)
    fake.fail(rf"^/v1/blocks/{gone[1]}$", 400, 1, method="PATCH", code="validation_error")
    asked = len(fake.requests)

    first = daemon.revert(write_id)

    assert first.get("code") == "partial_write", first
    assert first["error"].endswith(
        f"revert write {write_id} again to take them out of the trash"), first
    assert _after_the_last_patch(fake, asked) == []
    row = _row(daemon, first["write_id"])
    assert (row["state"], row["version_after"]) == ("failed", "unknown"), row
    _calls(daemon, clock, write_id, gone[1:], unread=True)
    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize(("ends", "read"), [(158, True), (159, False)])
@pytest.mark.parametrize("refused", [False, True], ids=["all back", "refused part way"])
def test_the_body_is_not_read_after_a_slow_request_that_leaves_no_time_to_answer(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, ends: int, read: bool,
    refused: bool
) -> None:
    """Of the 160 s an answer is waited for, the read of this body takes two."""
    write_id, gone, before = _three_gone(daemon, fake, monkeypatch)
    clock = priced(monkeypatch, 100)
    if refused:
        fake.fail(rf"^/v1/blocks/{gone[2]}$", 400, 1, method="PATCH", code="validation_error")
    fake.slow("PATCH", lambda: setattr(
        clock, "now", ends if fake.requests[-1][1] == f"/v1/blocks/{gone[2]}" else 0))
    asked = len(fake.requests)

    answer = daemon.revert(write_id)

    assert answer["ok"] is not refused, answer
    assert bool(_after_the_last_patch(fake, asked)) == read, answer
    version = _row(daemon, answer["write_id"])["version_after"]
    assert (version == "unknown") != read
    if not refused:
        assert answer.get("warning") == (None if read else _not_read(write_id, False)), answer
        assert daemon.read_ok()["markdown"] == before
        return
    clock.now = 0
    fake.slow("PATCH", lambda: None)
    assert daemon.revert(write_id)["left"] == [] and daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("took", [63, 66, 80], ids=[
    "for the page before its PATCH", "for its PATCH", "at all"])
def test_the_body_is_not_read_after_where_that_would_leave_no_time_to_bring_a_block_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, took: int
) -> None:
    """It fits by the prices; the one read of the block took longer. The read after is to begin
    by the 69th second."""
    clock = _timed(daemon, fake, monkeypatch)
    deep = block("toggle", "deep", children=[
        block("toggle", f"t{n}", children=[block("paragraph", "u")]) for n in range(115)])
    _put(fake, PAGE, [block("paragraph", "stays"), deep])
    before = daemon.read_ok()["markdown"]
    clock.now = 0
    write_id = _delete(daemon, [deep["id"]])["write_id"]

    def passes() -> None:
        clock.now += took if fake.requests[-1][1] == f"/v1/blocks/{deep['id']}" else 0.77

    fake.slow("GET", passes)
    clock.now = 0
    dry = daemon.revert(write_id, dry_run=True)
    assert (dry.get("restore"), dry.get("warning")) == (1, _not_read(write_id, False)), dry

    _calls(daemon, clock, write_id, [deep["id"]], unread=True)

    fake.slow("GET", lambda: None)
    assert daemon.read_ok()["markdown"] == before


# -- a delete whose outcome is not known ---------------------------------------------------


@pytest.mark.parametrize(("stay", "went", "spare", "sent"), [
    (57, 1, 7.3, False), (20, 5, 12.3, False), (20, 5, 13.3, False), (20, 5, 13.8, True)])
def test_a_delete_that_lost_an_answer_comes_back_where_slow_reads_leave_no_time_for_its_trash(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, stay: int, went: int,
    spare: float, sent: bool
) -> None:
    """The reads of the body leave a call but `spare` seconds. The block that stands is `sent`
    to the trash again where the call has the time for it, though none for more, and is left
    where it stands where it has not: each call brings a block back or has trashed that one."""
    clock, write_id, before = _dear(
        daemon, fake, monkeypatch, stay, went, (100 - spare) / (stay + 2))
    stands = _after(daemon, write_id)["may_go"]
    restored = calls = 0
    while restored < went + sent:
        clock.now = 0
        answer = daemon.revert(write_id)
        calls += 1
        assert answer["ok"] is True, answer
        assert answer["restored"] > 0 or (calls == 1 and sent), answer
        assert (f"block {stands} stands in the body" in answer.get("warning", "")) != sent, answer
        restored += answer["restored"]

    assert answer["left"] == [] and _row(daemon, write_id)["reverted_by"] == answer["write_id"]
    assert (stands in _restores(fake)) == sent
    assert daemon.read_ok()["markdown"] == before


def test_blocks_the_one_that_stands_holds_back_are_not_brought_back_after_it(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It stood last, and slow reads leave no time for its trash: a call with faster ones has."""
    clock, write_id, before = _dear(
        daemon, fake, monkeypatch, 20, 5, (100 - 13.3) / 22, onwards=True)
    sent = len(daemon.sent())

    answer = daemon.revert(write_id)

    assert answer.get("code") == "busy" and len(daemon.sent()) == sent, answer
    clock.now = 0
    fake.slow("GET", lambda: setattr(clock, "now", clock.now + 0.77))
    again = daemon.revert(write_id)
    assert (again["ok"], again.get("restored"), again.get("left")) == (True, 6, []), again
    assert daemon.read_ok()["markdown"] == before


def _lost(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, many: int,
          each_read: float, stay: int = 1) -> tuple[Clock, int, str, list[str]]:
    """A delete of the last `many` blocks of the page that lost its last answer, all of them in
    the trash: the clock, the write, the body before and the blocks as they stood. Before them
    `stay` blocks with children."""
    clock, write_id, before = _dear(daemon, fake, monkeypatch, stay, many - 1, each_read)
    kept = _after(daemon, write_id)
    fake._trash_block(kept["may_go"])
    return clock, write_id, before, next(iter(kept["siblings"].values()))


@pytest.mark.parametrize(("many", "each_read"), [
    (39, 0.77), (100, 0.77), (110, 0.77), (35, 2.8), (100, 1.0)])
def test_a_delete_of_many_blocks_that_lost_an_answer_is_reverted_by_as_many_calls(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, many: int,
    each_read: float
) -> None:
    """The row says all along what was trashed; it is closed by the call that has read the
    last of the blocks."""
    clock, write_id, before, gone = _lost(daemon, fake, monkeypatch, many, each_read)

    def open_still(_n: int) -> None:
        row, kept = _row(daemon, write_id), _after(daemon, write_id)
        assert row["state"] == "unknown" or not set(gone) & set(fake._trashed_blocks), row
        assert sorted(kept["trashed_ids"]) == sorted(gone) and kept["left"] == [], kept

    answers = _calls(daemon, clock, write_id, gone, open_still)

    assert len(answers) > 1 and daemon.read_ok()["markdown"] == before
    row, kept = _row(daemon, write_id), _after(daemon, write_id)
    assert (row["state"], row["reverted_by"]) == ("done", answers[-1]["write_id"]), row
    assert sorted(kept["trashed_ids"]) == sorted(gone) and kept["left"] == [], kept
    assert _restores(fake) == gone


def test_the_one_block_a_call_has_the_time_to_look_at_is_the_first_to_come_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delete took the last block first, and was not told whether it landed: the look that
    tells it is at the block the revert brings back, there is no time for a second."""
    clock, write_id, before, gone = _lost(daemon, fake, monkeypatch, 2, 0.77, 120)

    assert len(_calls(daemon, clock, write_id, gone, unread=True)) == 2

    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("known", [True, False], ids=["done", "its outcome not known"])
def test_a_call_reads_no_block_it_has_no_time_to_bring_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, known: bool
) -> None:
    """Past the 28 read there is the time for one more and its PATCH, and none for the page read
    right before the first PATCH."""
    if known:
        clock = _timed(daemon, fake, monkeypatch)
        blocks = [*(block("toggle", f"s{n}", children=[block("paragraph", "u")])
                    for n in range(3)), *(block("paragraph", f"p{n}") for n in range(39))]
        _put(fake, PAGE, blocks)
        gone = [b["id"] for b in blocks[3:]]
        clock.now = 0
        write_id = _delete(daemon, gone)["write_id"]
    else:
        clock, write_id, _before, gone = _lost(daemon, fake, monkeypatch, 39, 0.77, 3)
    clock.now = 0
    asked = len(fake.requests)

    answer = daemon.revert(write_id)

    read = [path.rpartition("/")[2] for method, path, *_ in fake.requests[asked:]
            if method == "GET" and path.rpartition("/")[2] in gone]
    assert (answer["ok"], answer["restored"], read) == (True, 28, gone[:28]), answer


# -- between the calls ----------------------------------------------------------------------


KNOWN = pytest.mark.parametrize("known", [True, False], ids=["done", "its outcome not known"])
UNREAD = pytest.mark.parametrize("unread", [False, True], ids=["read after", "not read after"])


def _in_part(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, known: bool,
             unread: bool = False) -> tuple[Clock, int, str, list[str], list[str]]:
    """As `_lost`, of 60 blocks, or a delete of them that is `known` to be done, one revert of it
    made; last, the blocks that left. `unread`: of 45, on a page with no time for a second
    read."""
    many, stay = (45, 62) if unread else (60, 1)
    if known:
        clock = _timed(daemon, fake, monkeypatch)
        blocks = [*(block("toggle", f"t{n}", children=[block("paragraph", "u")])
                    for n in range(stay)), *(block("paragraph", f"p{n}") for n in range(many))]
        _put(fake, PAGE, blocks)
        before = daemon.read_ok()["markdown"]
        gone = [b["id"] for b in blocks[stay:]]
        clock.now = 0
        write_id = _delete(daemon, gone)["write_id"]
    else:
        clock, write_id, before, gone = _lost(daemon, fake, monkeypatch, many, 0.77, stay)
    clock.now = 0
    first = daemon.revert(write_id)
    assert (first["ok"], bool(first["restored"]), bool(first["left"])) == (True,) * 3, first
    assert (first["body_version"] is None) == unread, first
    return clock, write_id, before, gone, first["left"]


@KNOWN
@UNREAD
@pytest.mark.parametrize("which", [3, 45, -1], ids=["the next", "a later", "the last"])
def test_a_block_not_read_yet_that_someone_moved_is_named_and_the_revert_goes_on_once_it_is_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, known: bool, which: int,
    unread: bool
) -> None:
    clock, write_id, before, _gone, left = _in_part(daemon, fake, monkeypatch, known, unread)
    moved = left[min(which, len(left) - 2)]
    _moved(fake, moved, ANOTHER_PAGE, trashed=False)
    while True:
        clock.now, sent = 0, len(daemon.sent())
        answer = daemon.revert(write_id)
        if not answer["ok"]:
            break
        assert answer["restored"] > 0 and moved in answer["left"], answer
        left = answer["left"]
    assert f"block {moved} is on page {ANOTHER_PAGE}" in answer["error"], answer
    assert answer["error"].endswith(
        "move it back in Notion to where it stood, trash it there, and then revert write "
        f"{write_id} again for the blocks left"), answer
    assert len(daemon.sent()) == sent

    _follows(fake, moved)
    _calls(daemon, clock, write_id, left, unread=unread)

    assert daemon.read_ok()["markdown"] == before


@KNOWN
@UNREAD
@pytest.mark.parametrize("where", ["at the end", "elsewhere"])
def test_an_edit_between_the_calls_holds_the_next_until_it_is_undone(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, known: bool, where: str,
    unread: bool
) -> None:
    clock, write_id, before, _gone, left = _in_part(daemon, fake, monkeypatch, known, unread)
    listed = fake._children[PAGE]
    if where == "at the end":
        listed.append(block("paragraph", "a person's"))
        undo: Callable[[], object] = listed.pop
    else:
        held = _held(fake, listed[0]["id"])
        theirs = json.loads(json.dumps(held))
        _edit(held)
        undo = partial(held.update, theirs)
    sent = len(daemon.sent())
    for _ in range(3):
        clock.now = 0
        answer = daemon.revert(write_id)
        assert answer.get("code") == "version_conflict", answer
        assert (f"a revert of write {write_id} that did not read the body it left: read it "
                "again with read_body; nothing was written" if unread else
                "the body has changed since it was read") in answer["error"], answer
    assert len(daemon.sent()) == sent

    undo()
    _calls(daemon, clock, write_id, left, unread=unread)

    assert daemon.read_ok()["markdown"] == before


@KNOWN
@UNREAD
@pytest.mark.parametrize("landed", ["never", "late", "at once"])
def test_a_part_whose_answer_was_lost_is_gone_on_from(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, known: bool, landed: str,
    unread: bool
) -> None:
    clock, write_id, before, _gone, left = _in_part(daemon, fake, monkeypatch, known, unread)
    path = rf"^/v1/blocks/{left[2]}$"
    fake.fail(path, 502, 2, method="PATCH", applied=landed == "at once")
    if landed == "at once":
        fake.fail(path, 400, 1, method="GET", after=1)
    clock.now = 0
    lost = daemon.revert(write_id)
    assert lost.get("code") == "outcome_unknown", lost
    row = _row(daemon, lost["write_id"])
    assert (row["state"], _after(daemon, row["id"])) == (
        "unknown", {"restored_ids": left[:2], "left": left[2:]}), row
    assert _row(daemon, write_id)["state"] == ("done" if known else "unknown")
    fake.clear_failures()
    if landed == "late":
        fake._update_block(left[2], {"in_trash": False})

    _calls(daemon, clock, write_id, left[2 + (landed != "never"):], unread=unread)

    assert daemon.read_ok()["markdown"] == before
    assert _row(daemon, write_id)["state"] == "done"


@KNOWN
def test_a_part_whose_daemon_stopped_is_gone_on_from(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, known: bool
) -> None:
    clock, write_id, before, _gone, left = _in_part(daemon, fake, monkeypatch, known)
    stopped = journaled_revert(daemon, write_id, "pending", after_json="{}")
    for block_id in left[:2]:
        fake._update_block(block_id, {"in_trash": False})

    _calls(daemon, clock, write_id, left[2:])

    assert _row(daemon, stopped)["state"] == "unknown"
    assert daemon.read_ok()["markdown"] == before


def test_the_first_part_whose_daemon_stopped_is_gone_on_from(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row of the delete was told by that call, and may say `done` or not yet."""
    clock, write_id, before, gone = _lost(daemon, fake, monkeypatch, 60, 0.77)
    dry = daemon.revert(write_id, dry_run=True)
    assert dry["ok"] is True and _row(daemon, write_id)["state"] == "unknown", dry
    stopped = journaled_revert(daemon, write_id, "pending", after_json="{}")
    for block_id in gone[:2]:
        fake._update_block(block_id, {"in_trash": False})

    _calls(daemon, clock, write_id, gone[2:])

    assert _row(daemon, stopped)["state"] == "unknown"
    assert sorted(_after(daemon, write_id)["trashed_ids"]) == sorted(gone)
    assert daemon.read_ok()["markdown"] == before


def test_a_revert_stopped_before_its_first_request_leaves_the_delete_as_it_was(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An edit elsewhere in the body still does not matter to it."""
    clock, write_id, _before, gone = _lost(daemon, fake, monkeypatch, 60, 0.77)
    assert daemon.revert(write_id, dry_run=True)["ok"] is True
    journaled_revert(daemon, write_id, "pending", after_json=json.dumps({UNSENT: True}))
    _edit(_held(fake, fake.block_ids(PAGE)[0]))
    now = fake.block_ids(PAGE)

    _calls(daemon, clock, write_id, gone, edited=True)

    assert fake.block_ids(PAGE) == [*now, *gone]


def test_a_block_whose_trash_lands_between_the_calls_is_not_brought_back_past_the_others(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It stood before them, held a page, and was left where it stood by the first call."""
    clock, write_id, _before = _dear(daemon, fake, monkeypatch, 1, 59, 0.77)
    kept = _after(daemon, write_id)
    late, gone = kept["may_go"], next(iter(kept["siblings"].values()))
    held = _held(fake, late)
    held["has_children"] = True
    fake.put_children(late, [_own("child_page")])
    first = daemon.revert(write_id)
    assert (first["ok"], bool(first["left"])) == (True, True) and late in first["warning"], first
    fake._trash_block(late)
    sent, stood = len(daemon.sent()), fake.block_ids(PAGE)
    for _ in range(2):
        clock.now = 0
        answer = daemon.revert(write_id)
        assert answer.get("code") == "invalid_value", answer
        assert all(b in answer["error"] for b in [late, *first["left"]]), answer
        assert not any(b in answer["error"] for b in gone[1:1 + first["restored"]]), answer
        # Brought back so, it may go again: two requests to trash it had no answer.
        assert answer["error"].endswith(f"{HISTORY}; {late_words(write_id, late)}"), answer
    assert len(daemon.sent()) == sent and fake.block_ids(PAGE) == stood


# -- the look at the rights before the first block comes back -------------------------------


LOOSE, ABOVE = page_id(500), [page_id(600 + n) for n in range(16)]


def _far(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, known: bool,
         links: int, stay: int, went: int = 40, holds: bool = True
         ) -> tuple[Clock, int, list[str], str]:
    """A delete of a page in the body and of `went` blocks after it, by a profile that holds the
    level for that page `links` above the body: the reads up to there make a look at the place of
    the page due before the first block comes back. Before them `stay` blocks with children.
    Not `holds`: of the blocks alone, by a profile that holds every level there: no look is due."""
    under: dict = {"type": "workspace", "workspace": True}
    for pid in (*ABOVE[-links:], LOOSE):
        fake.put_loose_page({"id": pid, "last_edited_time": NOW, "properties": {"title": {
            "id": "title", "type": "title", "title": text("Loose")}}}, under)
        under = {"type": "page_id", "page_id": pid}
    pages = sources.named(daemon.conn, daemon.settings, db.PAGES)
    assert pages is not None
    outside.outside_pass(daemon.conn, daemon.client, daemon.settings, pages, NOW)
    daemon.profiles_path.write_text(PROFILES + f"""
[profiles.area]
write = ["page:{LOOSE if holds else ABOVE[-links]}"]
delete = ["page:{ABOVE[-links]}"]
""")
    toggles = [block("toggle", f"t{n}", children=[block("paragraph", "u")]) for n in range(stay)]
    own = _own("child_page")
    blocks = [*toggles, *([own] if holds else []),
              *(block("paragraph", f"p{n}") for n in range(went))]
    _put(fake, LOOSE, blocks)
    fake.put_loose_page({"id": own["id"], "last_edited_time": NOW, "properties": {"title": {
        "id": "title", "type": "title", "title": text("Sub")}}}, under)
    clock = _timed(daemon, fake, monkeypatch)
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 300)  # the delete alone
    before = daemon.read_ok(LOOSE)
    gone = [b["id"] for b in blocks[stay:]]
    clock.now = 0
    done = daemon.call(op="delete_blocks", page_id=LOOSE, block_ids=gone, profile="area",
                       expected_body_version=before["body_version"])
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 100)
    assert (done["ok"], done["left"]) == (True, []), done
    write_id = done["write_id"]
    if not known:
        with daemon.conn:
            daemon.conn.execute("UPDATE writes SET state = 'unknown', reason = 'outcome_unknown', "
                                "version_after = 'unknown' WHERE id = ?", (write_id,))
    return clock, write_id, gone, before["markdown"]


@KNOWN
@pytest.mark.parametrize(("links", "stay", "calls"), [(10, 30, 3), (2, 57, 3), (16, 57, 6)])
def test_the_look_at_the_pages_above_is_in_the_time_of_the_call(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, known: bool, links: int,
    stay: int, calls: int
) -> None:
    clock, write_id, gone, before = _far(daemon, fake, monkeypatch, known, links, stay)
    asked = len(fake.requests)

    answers = _calls(daemon, clock, write_id, gone, unread=None, profile="area")

    assert len(answers) == calls and daemon.read_ok(LOOSE)["markdown"] == before
    paths = [path for method, path, *_ in fake.requests[asked:]]
    first = next(n for n, r in enumerate(fake.requests[asked:]) if r[0] == "PATCH")
    body = max(n for n, path in enumerate(paths[:first]) if path.startswith(
        f"/v1/blocks/{LOOSE}/children"))
    assert f"/v1/pages/{LOOSE}" in paths[body:first], paths[body:first]


@KNOWN
@pytest.mark.parametrize(("links", "stay", "goes"), [
    (4, 112, True), (4, 113, False), (16, 89, True), (16, 90, False)])
def test_the_look_that_leaves_no_time_to_bring_a_block_back_is_in_the_price(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, known: bool, links: int,
    stay: int, goes: bool
) -> None:
    """A call brings a block back, or the first says that none will: never `ok` with none back,
    nor `busy`."""
    clock, write_id, gone, before = _far(daemon, fake, monkeypatch, known, links, stay, went=3)
    if goes:
        assert len(_calls(daemon, clock, write_id, gone, unread=True, profile="area")) == 4
        assert daemon.read_ok(LOOSE)["markdown"] == before
        return
    clock.now, sent = 0, len(daemon.sent())

    answer = daemon.revert(write_id, profile="area")

    assert answer.get("code") == "body_too_large", answer
    assert "the pages above it with it" in answer["error"], answer
    _says_the_way(answer, fake, gone)
    assert len(daemon.sent()) == sent, answer


@KNOWN
def test_blocks_read_in_the_trash_are_not_to_be_looked_for_on_another_page(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, known: bool
) -> None:
    """Reads faster than their price leave the time to read the blocks of a delete whose outcome
    is not known; one that is done is refused with none of them read."""
    clock, write_id, gone, _before = _far(daemon, fake, monkeypatch, known, 4, 124, went=3)
    _takes(fake, clock, "GET", 0.3)
    clock.now = 0

    answer = daemon.revert(write_id, profile="area")

    assert answer.get("code") == "body_too_large", answer
    assert answer["error"].endswith(f"{HISTORY}: {', '.join(gone)}"), answer
    assert (SEE in answer["error"]) == known, answer


def test_a_look_that_waits_every_time_ends_the_revert_with_nothing_sent(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _gone, before = _three_gone(daemon, fake, monkeypatch)
    _pause(fake, f"^/v1/blocks/{PAGE}/children")
    for n in range(LOOKS_MAX):  # the read of the page in each look, past that of the call
        _pause(fake, f"^/v1/pages/{PAGE}$", after=1 + n)
    sent = len(daemon.sent())

    answer = daemon.revert(write_id)

    assert answer.get("code") == "notion_error" and "waited" in answer["error"], answer
    assert len(daemon.sent()) == sent
    fake.clear_failures()
    assert daemon.revert(write_id)["left"] == [] and daemon.read_ok()["markdown"] == before


# -- requests at a pace that changes, or not --------------------------------------------------


def _takes(fake: FakeNotion, clock: Clock, method: str, took: float) -> None:
    fake.slow(method, lambda: setattr(clock, "now", clock.now + took))


def _with_children(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, stay: int,
                   many: int, get: float) -> tuple[Clock, int, list[str], str]:
    """A delete of the last `many` of blocks with a child each, `stay` before them, and then
    reads that take `get`."""
    clock = _timed(daemon, fake, monkeypatch, get)
    blocks = [block("toggle", f"t{n}", children=[block("paragraph", "u")])
              for n in range(stay + many)]
    _put(fake, PAGE, blocks)
    before = daemon.read_ok()["markdown"]
    gone = [b["id"] for b in blocks[stay:]]
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 300)  # the delete alone
    clock.now = 0
    write_id = _delete(daemon, gone)["write_id"]
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 100)
    return clock, write_id, gone, before


@pytest.mark.parametrize(("stay", "many", "get"), [(62, 60, 0.3), (104, 22, 0.3), (110, 15, 0.3)])
def test_a_revert_that_goes_at_an_even_pace_is_not_refused_for_a_pace_that_may_come(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, stay: int, many: int,
    get: float
) -> None:
    clock, write_id, gone, before = _with_children(daemon, fake, monkeypatch, stay, many, get)

    _calls(daemon, clock, write_id, gone, unread=None)

    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize(("stay", "many", "patch", "then"), [
    (62, 60, 2.5, 0.77), (104, 22, 5.0, 0.77)], ids=["between the calls", "part way"])
def test_a_later_call_notion_leaves_no_time_names_the_blocks_left_and_the_way(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, stay: int, many: int,
    patch: float, then: float
) -> None:
    """Notion slows down between the calls, or while the blocks come back: what is back stays,
    and nothing more is written."""
    clock, write_id, gone, before = _with_children(daemon, fake, monkeypatch, stay, many, 0.3)
    _takes(fake, clock, "PATCH", patch)
    clock.now = 0
    first = daemon.revert(write_id)
    assert first["ok"] is True and first["restored"] > 0 and first["left"], first
    _takes(fake, clock, "GET", then)
    while True:
        clock.now, sent, stood = 0, len(daemon.sent()), fake.block_ids(PAGE)
        answer = daemon.revert(write_id)
        if not answer["ok"]:
            break
        assert answer["restored"] > 0, answer

    assert answer["code"] == "body_too_large" and "nothing was written" in answer["error"], answer
    assert (len(daemon.sent()), fake.block_ids(PAGE)) == (sent, stood)
    assert set(gone[:first["restored"]]) <= set(stood)
    _says_the_way(answer, fake, gone)
    assert daemon.read_ok()["markdown"] != before


@KNOWN
@pytest.mark.parametrize("which", [1, 2], ids=["the first call", "the second"])
def test_a_look_that_a_wait_alone_asks_for_is_busy_and_not_too_large(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, known: bool, which: int
) -> None:
    """The call made again takes no such look, and brings blocks back."""
    clock, write_id, gone, before = _far(daemon, fake, monkeypatch, known, 16, 95, holds=False)
    if which == 2:
        clock.now = 0
        first = daemon.revert(write_id, profile="area")
        assert first["ok"] is True and first["restored"] > 0, first
        gone = first["left"]
    _pause(fake, f"^/v1/pages/{LOOSE}$")
    clock.now, sent = 0, len(daemon.sent())

    answer = daemon.revert(write_id, profile="area")

    assert answer.get("code") == "busy" and answer["error"].endswith("call again"), answer
    assert len(daemon.sent()) == sent
    _calls(daemon, clock, write_id, gone, unread=None, profile="area")
    assert daemon.read_ok(LOOSE)["markdown"] == before


@KNOWN
def test_blocks_come_back_unread_where_a_look_a_wait_asked_for_takes_the_time_of_the_read_after(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, known: bool
) -> None:
    clock, write_id, _gone, before = _far(daemon, fake, monkeypatch, known, 16, 50, holds=False)
    _pause(fake, f"^/v1/pages/{LOOSE}$")
    clock.now = 0

    first = daemon.revert(write_id, profile="area")

    assert first["ok"] is True and first["restored"] > 0, first
    assert first["body_version"] is None and "read_body" in first["warning"], first
    _calls(daemon, clock, write_id, first["left"], unread=None, profile="area")
    assert daemon.read_ok(LOOSE)["markdown"] == before


@KNOWN
def test_a_slow_look_that_a_wait_asked_for_brings_nothing_back_where_the_read_after_would_fit(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, known: bool
) -> None:
    """At its price the look leaves the time to read the body after: only what it took does not,
    and the call made again does without it."""
    stay = 35
    clock, write_id, gone, before = _far(daemon, fake, monkeypatch, known, 16, stay, holds=False)
    last = fake._children[LOOSE][stay - 1]["id"]
    _pause(fake, f"^/v1/blocks/{last}/children", lambda: _takes(fake, clock, "GET", 2.5))
    clock.now, sent = 0, len(daemon.sent())

    answer = daemon.revert(write_id, profile="area")

    assert answer.get("code") == "busy" and answer["error"].endswith("call again"), answer
    assert len(daemon.sent()) == sent
    _takes(fake, clock, "GET", 0.77)
    _calls(daemon, clock, write_id, gone, unread=None, profile="area")
    assert daemon.read_ok(LOOSE)["markdown"] == before


# -- a block brought back that is gone again ---------------------------------------------------


@pytest.mark.parametrize("lost", [False, True], ids=["done", "its outcome not known"])
def test_a_block_whose_trash_lands_once_it_is_back_is_named_with_those_left(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    """The DELETE whose answer was lost lands after a revert sent its own and brought the block
    back, that revert `lost` or done: none goes on, and the page history has them all."""
    clock, write_id, before = _dear(daemon, fake, monkeypatch, 1, 59, 0.77)
    kept = _after(daemon, write_id)
    late, gone = kept["may_go"], next(iter(kept["siblings"].values()))
    if lost:
        fake.fail(rf"^/v1/blocks/{gone[2]}$", 502, 2, method="PATCH")
    clock.now = 0
    first = daemon.revert(write_id)
    assert (first.get("code"), late in fake.block_ids(PAGE)) == (
        "outcome_unknown" if lost else None, True), first
    fake.clear_failures()
    left = _after(daemon, first["write_id"])["left"]
    assert left and late not in left, left
    stood = fake.block_ids(PAGE).index(late)
    fake._trash_block(late)
    sent = len(daemon.sent())
    for _ in range(2):
        clock.now = 0
        answer = daemon.revert(write_id)
        assert answer.get("code") == "version_conflict", answer
        assert f"block {late}, brought back by a revert before" in answer["error"], answer
        assert "nothing was written" in answer["error"], answer
        assert answer["error"].endswith(
            f"{SEE}bring back from the page history in Notion those of the delete's blocks that are "
            f"missing: {', '.join(b for b in gone if b in [late, *left])}"), answer
    assert len(daemon.sent()) == sent

    # Back where it stood, by a person: the revert goes on.
    fake._update_block(late, {"in_trash": False})
    listed = fake._children[PAGE]
    listed.insert(stood, listed.pop())
    _calls(daemon, clock, write_id, left)

    assert daemon.read_ok()["markdown"] == before


def test_a_block_a_person_brought_back_is_not_named_with_those_missing(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock, write_id, _before = _dear(daemon, fake, monkeypatch, 1, 59, 0.77)
    clock.now = 0
    first = daemon.revert(write_id)
    back = _after(daemon, first["write_id"])["restored_ids"][1]
    by_hand, left = first["left"][0], first["left"][1:]
    fake._trash_block(back)
    fake._update_block(by_hand, {"in_trash": False})
    clock.now = 0

    answer = daemon.revert(write_id)

    assert answer.get("code") == "version_conflict" and by_hand not in answer["error"], answer
    assert answer["error"].endswith(f"missing: {', '.join([back, *left])}"), answer


def test_a_delete_that_left_a_body_not_known_names_the_blocks_to_bring_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, gone, _before = _three_gone(daemon, fake, monkeypatch)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET version_after = 'unknown' WHERE id = ?",
                            (write_id,))

    answer = daemon.revert(write_id)

    assert answer.get("code") == "version_conflict", answer
    _says_the_way(answer, fake, gone)
