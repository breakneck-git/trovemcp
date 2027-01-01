"""Blocks edited while a `delete_blocks` waits to send a DELETE again.

The client sends a DELETE again after the pause a 429 asks for, and the daemon once
more after an answer lost. Before that the body is read anew: while nothing of the
call landed it must be the body read at `expected_body_version`; once a block is in
the trash, each block still to trash must be as it was read, at any depth of it. One
changed meanwhile is not sent, nor is any after it. A DELETE whose answer was lost
may land during that very look: it is then counted, and the call says so.

Profile `editor` holds `write` on `example_db`. Notion is the fake on 127.0.0.1;
every id and text is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest
from daemon import DS_OTHER, P1, P2, Daemon
from fake_notion import FakeNotion
from test_append_body import priced
from test_body import block, text
from test_delete_blocks_own_content import _own
from test_read_body import _put

EDITED = "edited in Notion meanwhile"
Fault = Callable[[FakeNotion, str, Callable[[], object]], None]


def _wait(fake: FakeNotion, block_id: str, then: Callable[[], object]) -> None:
    """The DELETE of the block is rate limited once; `then` runs in the pause."""
    fake.fail(f"^/v1/blocks/{block_id}$", 429, 1, method="DELETE", code="rate_limited",
              retry_after="30", then=then)


def _lose(fake: FakeNotion, block_id: str, then: Callable[[], object]) -> None:
    """The answer to the DELETE of the block is lost, the DELETE not carried out."""
    fake.fail(f"^/v1/blocks/{block_id}$", 500, 1, method="DELETE", then=then)


FAULTS = pytest.mark.parametrize("fault", [_wait, _lose], ids=["429", "lost answer"])


def _edit(held: dict) -> None:
    """Someone edits the text of a block in Notion: same block, same id."""
    held[held["type"]]["rich_text"] = [text(EDITED)]


def _said(held: dict) -> str:
    said: str = held[held["type"]]["rich_text"][0]["plain_text"]
    return said


def _move_away(fake: FakeNotion, moved: dict, *, copied: bool) -> None:
    """Someone moves a block of P1 to the end of P2: same block, same id. `copied`: an
    equal block of another id is left where it stood, and the body reads the same."""
    here = fake._children[P1]
    here[here.index(moved):here.index(moved) + 1] = (
        [block(moved["type"], _said(moved))] if copied else [])
    fake._children[P2].append(moved)


def _paragraphs(fake: FakeNotion, count: int) -> list[dict]:
    """The body of P1 made `count` paragraphs; the blocks as the fake holds them."""
    _put(fake, P1, [block("paragraph", f"p{n}") for n in range(count)])
    return list(fake._children[P1])


def _delete(daemon: Daemon, blocks: list[dict]) -> dict:
    return daemon.call(op="delete_blocks", page_id=P1, profile="editor",
                       block_ids=[b["id"] for b in blocks],
                       expected_body_version=daemon.read_ok()["body_version"])


def _in_body(fake: FakeNotion) -> list[str]:
    return [b["id"] for b in fake._children[P1]]


def _assert_stopped(daemon: Daemon, answer: dict, trashed: list[dict], left: list[dict],
                    fault: Fault | None = None) -> None:
    """The call ended on a body changed: what landed, what did not, what to do next. With an
    answer lost by then (`fault`), the request it was of may land yet."""
    lost = fault is _lose
    assert answer["ok"] is False, answer
    assert answer["code"] == ("outcome_unknown" if lost else
                              "partial_write" if trashed else "version_conflict"), answer
    assert f"{'; at least' if lost else ';'} {len(trashed)} of the " \
        f"{len(trashed) + len(left)} blocks were trashed" in answer["error"], answer
    assert answer["error"].endswith("read the body before writing it again"), answer
    assert "nothing was written" not in answer["error"], answer
    row = daemon.writes()[-1]
    assert (row["op"], row["state"], row["reason"]) == (
        "delete_blocks", *(("unknown", "outcome_unknown") if lost
                           else ("failed", "version_conflict"))), row
    after = json.loads(row["after_json"])
    assert after["trashed_ids"] == [b["id"] for b in trashed]
    assert after["left"] == [b["id"] for b in left]


# -- nothing landed yet: the body is the one read -----------------------------------


@FAULTS
@pytest.mark.parametrize("kind", ["child_page", "child_database"])
def test_a_sub_page_or_database_put_in_the_block_meanwhile_is_not_trashed(
    daemon: Daemon, fake: FakeNotion, kind: str, fault: Fault
) -> None:
    holder = block("toggle", "holder", children=[block("paragraph", "inside")])
    _put(fake, P1, [block("paragraph", "p0"), holder])
    fault(fake, holder["id"], lambda: fake._children[holder["id"]].append(_own(kind)))

    answer = _delete(daemon, [holder])

    _assert_stopped(daemon, answer, [], [holder], fault)
    assert fake.deletes() == [holder["id"]]
    assert holder["id"] in _in_body(fake)
    back = daemon.call(op="revert", profile="editor", write_id=answer["write_id"])
    assert back["code"] == "invalid_value", back  # nothing of it to bring back


@FAULTS
@pytest.mark.parametrize("edited", [0, 1], ids=["the block sent", "the block after it"])
def test_a_block_edited_meanwhile_is_not_trashed(
    daemon: Daemon, fake: FakeNotion, edited: int, fault: Fault
) -> None:
    """The block after it goes by its first request, with no look of its own."""
    _p0, *named = _paragraphs(fake, 3)
    fault(fake, named[0]["id"], lambda: _edit(named[edited]))

    answer = _delete(daemon, named)

    _assert_stopped(daemon, answer, [], named, fault)
    assert fake.deletes() == [named[0]["id"]]
    assert _said(fake._children[P1][1 + edited]) == EDITED


# -- part of it landed: the blocks still to trash are as read ---------------------------


@FAULTS
@pytest.mark.parametrize("edited", [1, 2], ids=["the block sent", "the block after it"])
def test_a_block_edited_once_another_is_in_the_trash_is_not_trashed(
    daemon: Daemon, fake: FakeNotion, edited: int, fault: Fault
) -> None:
    _p0, *named = _paragraphs(fake, 4)
    fault(fake, named[1]["id"], lambda: _edit(named[edited]))

    answer = _delete(daemon, named)

    _assert_stopped(daemon, answer, named[:1], named[1:], fault)
    assert f"block {named[edited]['id']} has changed" in answer["error"], answer
    assert fake.deletes() == [named[0]["id"], named[1]["id"]]
    assert _said(fake._children[P1][edited]) == EDITED


def test_a_block_edited_deep_inside_once_another_is_in_the_trash_is_not_trashed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    deep = block("paragraph", "deep")
    first = block("paragraph", "p0")
    holder = block("toggle", "outer", children=[block("toggle", "inner", children=[deep])])
    _put(fake, P1, [first, holder])
    inner = fake._children[holder["id"]][0]["id"]
    _wait(fake, holder["id"], lambda: _edit(fake._children[inner][0]))

    answer = _delete(daemon, [first, holder])

    _assert_stopped(daemon, answer, [first], [holder])
    assert fake.deletes() == [first["id"], holder["id"]]


def test_a_block_not_named_edited_once_another_is_in_the_trash_stops_nothing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    beside, *named = _paragraphs(fake, 3)
    _wait(fake, named[1]["id"], lambda: _edit(beside))

    answer = _delete(daemon, named)

    assert answer["ok"] is True, answer
    assert fake.deletes() == [named[0]["id"], named[1]["id"], named[1]["id"]]
    assert [_said(b) for b in fake._children[P1]] == [EDITED]


def test_the_next_step_is_to_read_the_body_though_the_blocks_trashed_could_come_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The block trashed stood last in its parent: a revert would bring it back where it
    stood, but for the edit beside, which makes the body not the one this write left."""
    inside = [block("paragraph", "in0"), block("paragraph", "in1")]
    last = block("paragraph", "last")
    _put(fake, P1, [block("toggle", "holder", children=inside), last])
    _wait(fake, last["id"], lambda: _edit(fake._children[P1][1]))

    answer = _delete(daemon, [inside[1], last])

    _assert_stopped(daemon, answer, [inside[1]], [last])
    back = daemon.call(op="revert", profile="editor", write_id=answer["write_id"])
    assert back["code"] == "version_conflict", back


def test_the_last_children_of_a_block_edited_leave_the_version_after_unknown(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The body after such a delete is read, not reckoned: read here it would hold the
    edit, and the row would call it the body this write left."""
    named = [block("paragraph", "in0"), block("paragraph", "in1")]
    holder = block("toggle", "holder", children=named)
    _put(fake, P1, [holder])
    _wait(fake, named[1]["id"], lambda: _edit(fake._children[holder["id"]][0]))

    answer = _delete(daemon, named)

    _assert_stopped(daemon, answer, named[:1], named[1:])
    assert daemon.writes()[-1]["version_after"] == "unknown"


# -- either way -----------------------------------------------------------------------


@FAULTS
@pytest.mark.parametrize("copied", [False, True], ids=["moved", "a copy left"])
@pytest.mark.parametrize("landed", [0, 1], ids=["nothing landed", "one landed"])
def test_a_block_moved_to_another_page_meanwhile_is_not_trashed(
    daemon: Daemon, fake: FakeNotion, landed: int, copied: bool, fault: Fault
) -> None:
    _p0, *named = _paragraphs(fake, 3)
    _put(fake, P2, [block("paragraph", "there")])
    moved = named[landed]
    fault(fake, moved["id"], lambda: _move_away(fake, moved, copied=copied))

    answer = _delete(daemon, named)

    _assert_stopped(daemon, answer, named[:landed], named[landed:], fault)
    assert fake.deletes() == [b["id"] for b in named[:landed + 1]]
    assert fake._children[P2][-1]["id"] == moved["id"]


@FAULTS
def test_the_block_after_the_one_sent_moved_away_is_not_trashed(
    daemon: Daemon, fake: FakeNotion, fault: Fault
) -> None:
    """It would go by its first request, with no look of its own."""
    _p0, *named = _paragraphs(fake, 3)
    _put(fake, P2, [block("paragraph", "there")])
    fault(fake, named[0]["id"], lambda: _move_away(fake, named[1], copied=True))

    answer = _delete(daemon, named)

    _assert_stopped(daemon, answer, [], named, fault)
    assert f"block {named[1]['id']} is no longer in the body" in answer["error"], answer
    assert fake._children[P2][-1]["id"] == named[1]["id"]


@pytest.mark.parametrize("sent_again", [None, 0, 1], ids=["no 429", "first", "second"])
def test_blocks_not_edited_are_trashed_after_one_more_read_of_the_body(
    daemon: Daemon, fake: FakeNotion, sent_again: int | None
) -> None:
    _p0, *named = _paragraphs(fake, 3)
    if sent_again is not None:
        _wait(fake, named[sent_again]["id"], lambda: None)
    version = daemon.read_ok()["body_version"]
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="delete_blocks", page_id=P1, profile="editor",
                         block_ids=[b["id"] for b in named], expected_body_version=version)

    assert answer["ok"] is True, answer
    repeats = sent_again is not None
    assert len(fake.deletes()) == 2 + repeats
    # Two requests a read of the body: the page as a block, and its children.
    reads = [p for m, p in daemon.since_mark() if m == "GET" and p.startswith("/v1/blocks/")]
    assert len(reads) == 2 + 2 * repeats


# -- a DELETE that lands late, during the look ----------------------------------------


def _lands_in_the_look(fake: FakeNotion, block_id: str,
                       meanwhile: Callable[[], object] = lambda: None) -> None:
    """The answer to the DELETE of the block is lost, and the DELETE lands past the
    read of the block, as the look before the repeat begins: at its read of the page."""
    lost: list[bool] = []
    _lose(fake, block_id, lambda: lost.append(True))

    def land() -> None:
        if lost and fake.requests[-1][1].startswith("/v1/pages/"):
            lost.clear()
            fake._trash_block(block_id)
            meanwhile()

    fake.slow("GET", land)


def test_a_lost_delete_that_lands_during_the_look_is_done(
    daemon: Daemon, fake: FakeNotion
) -> None:
    p0, named = _paragraphs(fake, 2)
    _lands_in_the_look(fake, named["id"])

    answer = _delete(daemon, [named])

    assert answer["ok"] is True, answer
    assert (answer["trashed"], answer["left"]) == (1, [])
    assert answer["body_version"] == daemon.read_ok()["body_version"]
    assert fake.deletes() == [named["id"]]
    assert _in_body(fake) == [p0["id"]]
    assert daemon.writes()[-1]["state"] == "done"


@pytest.mark.parametrize("landed", [0, 1], ids=["the first", "the second"])
def test_a_lost_delete_that_lands_during_the_look_is_counted_and_the_next_not_sent(
    daemon: Daemon, fake: FakeNotion, landed: int
) -> None:
    _p0, *named = _paragraphs(fake, 4)
    _lands_in_the_look(fake, named[landed]["id"])

    answer = _delete(daemon, named)

    _assert_stopped(daemon, answer, named[:landed + 1], named[landed + 1:])
    assert fake.deletes() == [b["id"] for b in named[:landed + 1]]


def test_a_lost_delete_that_lands_as_the_page_is_moved_away_is_done(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Whatever the look refuses the repeat for, the place of the page too."""
    _p0, named = _paragraphs(fake, 2)
    _lands_in_the_look(fake, named["id"], lambda: fake.set_parent(
        P1, {"type": "data_source_id", "data_source_id": DS_OTHER}))

    answer = _delete(daemon, [named])

    assert answer["ok"] is True, answer
    assert fake.deletes() == [named["id"]]


# -- the seconds of one call --------------------------------------------------------


def _delete_three(daemon: Daemon, fake: FakeNotion) -> tuple[dict, list[str]]:
    _p0, *named = _paragraphs(fake, 4)
    return {"op": "delete_blocks", "page_id": P1, "block_ids": [b["id"] for b in named],
            "expected_body_version": daemon.read_ok()["body_version"]}, [b["id"] for b in named]


def _revert_an_append(daemon: Daemon, fake: FakeNotion) -> tuple[dict, list[str]]:
    _paragraphs(fake, 1)
    done = daemon.call(op="append_body", page_id=P1, profile="editor", markdown="a\n\nb\n\nc",
                       expected_body_version=daemon.read_ok()["body_version"])
    return {"op": "revert", "write_id": done["write_id"]}, _in_body(fake)[1:]


def _revert_a_delete(daemon: Daemon, fake: FakeNotion) -> tuple[dict, list[str]]:
    asked, named = _delete_three(daemon, fake)
    done = daemon.call(profile="editor", **asked)
    return {"op": "revert", "write_id": done["write_id"]}, named


# The write, its method, the last second its repeat may wait till: the look at the page
# (1 s) and, but for a restore, at the body (2 s) come first, then the request (1 s).
STOPPED_BY_THE_CLOCK = pytest.mark.parametrize("what, method, until", [
    (_delete_three, "DELETE", 26), (_revert_an_append, "DELETE", 26),
    (_revert_a_delete, "PATCH", 28),
], ids=["delete_blocks", "revert of an append_body", "revert of a delete_blocks"])


@STOPPED_BY_THE_CLOCK
@pytest.mark.parametrize("late", [0, 1], ids=["in time", "late"])
def test_a_request_is_not_sent_again_past_the_seconds_of_one_call(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    what: Callable[[Daemon, FakeNotion], tuple[dict, list[str]]], method: str, until: int,
    late: int,
) -> None:
    """The second block is answered a 429: sent again only where the look before it and
    the request end within the call; else it is left, with those after it."""
    asked, named = what(daemon, fake)
    clock = priced(monkeypatch, 30)
    ended: list[float] = []

    def takes(sent: str) -> Callable[[], None]:
        def passes() -> None:
            clock.now += 1
            if sent != "GET":
                ended.append(clock.now)
        return passes

    for sent in ("GET", method):
        fake.slow(sent, takes(sent))
    # The page and the body read by 3 s, of a restore each block by 6 too, and the page once
    # more; then the first block, and a second after it the 429.
    first = 8 if method == "PATCH" else 5
    daemon.client._sleep = lambda s: setattr(clock, "now", clock.now + (s if s >= 1 else 0))
    fake.fail(f"^/v1/blocks/{named[1]}$", 429, 1, method=method, code="rate_limited",
              retry_after=str(until - first - 1 + late))

    answer = daemon.call(profile="editor", **asked)

    assert answer["ok"] is True, answer
    assert answer["left"] == named[1 if late else 2:], answer
    assert ended == [first, first + 1, *([] if late else [30])], ended
    assert answer["body_version"] == daemon.read_ok()["body_version"]
    assert daemon.writes()[-1]["state"] == "done"

    if late:
        again = daemon.call(profile="editor", **({**asked, "block_ids": answer["left"],
                            "expected_body_version": answer["body_version"]}
                            if "block_ids" in asked else asked))
        assert again["ok"] is True and again["left"] == [], again


def test_a_lost_delete_is_not_sent_again_past_the_seconds_of_one_call(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The block is read once more: still in the body, it is left, and may go there yet."""
    asked, named = _delete_three(daemon, fake)
    clock = priced(monkeypatch, 30)

    def lost() -> None:
        clock.now = 27.5

    _lose(fake, named[1], lost)

    answer = daemon.call(profile="editor", **asked)

    assert answer.get("code") == "outcome_unknown", answer
    assert f"at least 1 of the 3 blocks were trashed, 2 left ({', '.join(named[1:])})" \
        in answer["error"], answer
    assert fake.deletes() == named[:2]


@pytest.mark.parametrize("what, method", [
    (_delete_three, "DELETE"), (_revert_an_append, "DELETE"), (_revert_a_delete, "PATCH"),
], ids=["delete_blocks", "revert of an append_body", "revert of a delete_blocks"])
def test_a_request_lost_at_the_end_of_the_call_is_not_said_to_have_written_nothing(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    what: Callable[[Daemon, FakeNotion], tuple[dict, list[str]]], method: str,
) -> None:
    """No time is left to send it again, and whether it landed cannot be read: it may have.
    It is no edit of a block either."""
    asked, named = what(daemon, fake)
    clock = priced(monkeypatch, 30)
    fake.fail(f"^/v1/blocks/{named[1]}$", 500, 1, method=method,
              then=lambda: setattr(clock, "now", 29.5))
    # Read once after the lost answer, as it was, and once before a restore; the read past
    # the look fails.
    fake.fail(f"^/v1/blocks/{named[1]}$", 400, 99, method="GET",
              after=2 if method == "PATCH" else 1)

    answer = daemon.call(profile="editor", **asked)

    assert answer.get("code") == "outcome_unknown", answer
    assert "nothing was written" not in answer["error"], answer["error"]
    assert "edit" not in answer["error"], answer["error"]
    assert "the call has no time left for it" in answer["error"], answer["error"]
    assert [r[1] for r in fake.requests if r[0] == method][-1].endswith(named[1])


def test_a_lost_delete_that_landed_by_the_end_of_the_call_is_counted(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked, named = _delete_three(daemon, fake)
    clock = priced(monkeypatch, 30)
    _lands_in_the_look(fake, named[1], lambda: setattr(clock, "now", 27.5))

    answer = daemon.call(profile="editor", **asked)

    assert answer["ok"] is True and answer["left"] == named[2:], answer
    assert fake.deletes() == named[:2]
    assert answer["body_version"] == daemon.read_ok()["body_version"]
