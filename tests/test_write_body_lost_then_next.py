"""Blocks edited while a write of a body waits for the answer to a trash that landed.

The answer to a DELETE is lost, the block is read and is in the trash: done, and nothing is
sent again. The wait for that answer was a wait all the same: before the next DELETE the page
and the body are looked at anew, as after the pause of a 429, and a block changed meanwhile
is not sent (`NotionClient.pauses`).

Profile `editor` holds `write` on `example_db`. Notion is the fake on 127.0.0.1; every id
and text is invented.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from daemon import P1, P2, Daemon
from fake_notion import FakeNotion
from test_append_body import priced
from test_body_writes_repeat import _body_gets, _changes
from test_delete_blocks_repeat import (
    EDITED,
    _delete_three,
    _edit,
    _in_body,
    _move_away,
    _paragraphs,
    _revert_an_append,
    _said,
)
from test_read_body import _put

Asked = tuple[dict, list[str]]


def _replace_three(daemon: Daemon, fake: FakeNotion) -> Asked:
    going = [b["id"] for b in _paragraphs(fake, 3)]
    return {"op": "replace_body", "page_id": P1, "markdown": "new",
            "expected_body_version": daemon.read_ok()["body_version"]}, going


def _revert_a_replace(daemon: Daemon, fake: FakeNotion) -> Asked:
    _paragraphs(fake, 1)
    done = daemon.call(op="replace_body", page_id=P1, profile="editor", markdown="a\n\nb\n\nc",
                       expected_body_version=daemon.read_ok()["body_version"])
    return {"op": "revert", "write_id": done["write_id"]}, _in_body(fake)


# Each makes the body, and gives the call and the three blocks it is to send to the trash.
WRITES: dict[str, Callable[[Daemon, FakeNotion], Asked]] = {
    "delete_blocks": _delete_three,
    "replace_body": _replace_three,
    "revert of an append_body": _revert_an_append,
    "revert of a replace_body": _revert_a_replace,
}
EACH = pytest.mark.parametrize("what", WRITES)


def _lands_unanswered(fake: FakeNotion, block_id: str,
                      then: Callable[[], object] = lambda: None) -> None:
    """The DELETE of the block lands and its answer is lost; `then` runs before that."""
    fake.fail(f"^/v1/blocks/{block_id}$", 502, 1, method="DELETE", applied=True, then=then)


def _held(fake: FakeNotion, block_id: str) -> dict:
    return next(b for b in fake._children[P1] if b["id"] == block_id)


@EACH
@pytest.mark.parametrize("change", ["edited", "moved away"])
def test_a_block_changed_as_the_answer_to_the_trash_of_another_is_lost_is_not_trashed(
    daemon: Daemon, fake: FakeNotion, what: str, change: str
) -> None:
    _put(fake, P2, [])
    asked, going = WRITES[what](daemon, fake)
    theirs = _held(fake, going[1])
    _lands_unanswered(fake, going[0], lambda: _edit(theirs) if change == "edited"
                      else _move_away(fake, theirs, copied=True))
    before = len(fake.deletes())

    answer = daemon.call(profile="editor", **asked)

    assert answer["ok"] is False and answer["code"] == "partial_write", answer
    assert f"block {going[1]} " in answer["error"], answer
    # A revert says what the next one will: how to trash by hand those it left.
    whose = what.split()[-1].removesuffix("_body")
    assert answer["error"].endswith(
        f"themselves or a block inside them, of the {whose}'s blocks not yet trashed: "
        f"{', '.join(going[1:])}" if what.startswith("revert")
        else "read the body before writing it again"), answer
    assert fake.deletes()[before:] == going[:1] and going[0] in fake._trashed_blocks
    if change == "edited":
        assert _said(_held(fake, going[1])) == EDITED
    else:
        assert [b["id"] for b in fake._children[P2]] == [going[1]]


@EACH
@pytest.mark.parametrize("lost, looks", [(None, 0), (0, 1), (2, 0)],
                         ids=["no answer lost", "the first one's", "the last one's"])
def test_with_nothing_changed_the_write_is_done_after_one_more_look_where_one_is_due(
    daemon: Daemon, fake: FakeNotion, what: str, lost: int | None, looks: int
) -> None:
    """The block in the trash by the request whose answer was lost is no change of another's.
    No request follows the last one: nothing is looked at for it."""
    asked, going = WRITES[what](daemon, fake)
    if lost is not None:
        _lands_unanswered(fake, going[lost])
    daemon.mark = len(fake.requests)

    answer = daemon.call(profile="editor", **asked)

    assert answer["ok"] is True and "warning" not in answer, answer
    assert [p.rsplit("/", 1)[1] for m, p in _changes(daemon) if m == "DELETE"] == going
    assert not set(going) & set(_in_body(fake))
    # Before the first request, and after the last where it puts blocks in too.
    reads = {"delete_blocks": 1, "replace_body": 2, "revert of an append_body": 1,
             "revert of a replace_body": 2}[what]
    assert _body_gets(daemon) == 2 * (reads + looks)  # the page as a block, its children


@pytest.mark.parametrize("what", ["delete_blocks", "revert of an append_body"])
def test_with_no_time_left_to_look_the_blocks_after_a_lost_answer_are_left(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """There is time for the next DELETE alone, not for the look before it."""
    asked, going = WRITES[what](daemon, fake)
    clock = priced(monkeypatch, 30)
    _lands_unanswered(fake, going[0], lambda: setattr(clock, "now", 27.5))
    before = len(fake.deletes())

    answer = daemon.call(profile="editor", **asked)

    assert answer["ok"] is True and answer["left"] == going[1:], answer
    assert fake.deletes()[before:] == going[:1]
    assert answer["body_version"] == daemon.read_ok()["body_version"]
