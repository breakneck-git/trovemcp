"""What a refused `revert` says of the blocks it leaves to trash by hand: those of a request whose
answer was lost are in no row of the journal, and it says that they may stand there too; and a
`revert` that had only blocks to trash is not said to have written any. Each refusal is done to the
letter, and the page is looked at. Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import _append
from test_body import block
from test_read_body import _put
from test_revert_by_hand_walked import NEW
from test_revert_edited_by_hand import _before, _write
from test_revert_lands_after_asked import _stopped_on_the_way
from test_revert_names_written import (
    LONG,
    SAME_TEXT,
    TRASHES,
    UNANSWERED,
    _after,
    _broken_off_and_undone,
    _done,
)
from test_revert_replace_in_place import _replace, _row

from trove.notion import WriteUncertain

BY_HISTORY = f"{UNANSWERED}, which only the page history in Notion tells"
TO_TRASH = "blocks not yet trashed: "


def _appended(daemon: Daemon, monkeypatch: pytest.MonkeyPatch, answered: bool,
              ) -> Callable[[], object]:
    """An append of 102 blocks by two requests, the second `answered` or not: what lands that, at
    the end of the body: Notion had taken it while the block it goes after stood."""
    if answered:
        _done(_append(daemon, LONG))
        return lambda: None
    real, sent = daemon.client.append_block_children, list[tuple[str, dict]]()

    def put(block_id: str, body: dict) -> dict:
        sent.append((block_id, body))
        if len(sent) == 2:
            raise WriteUncertain("no answer")
        return real(block_id, body)

    with monkeypatch.context() as away:
        away.setattr(daemon.client, "append_block_children", put)
        assert _append(daemon, LONG)["code"] == "outcome_unknown"
    (block_id, late) = sent[1]
    return lambda: real(block_id, {"children": late["children"]})


def _trashed_by_hand(daemon: Daemon, fake: FakeNotion, said: str, late: list[str]) -> None:
    """What `said` says to trash by hand, and no more: the blocks it names that stand in the body,
    and those the page history tells (`late`) where it speaks of them."""
    named = said.partition(TO_TRASH)[2].partition("; ")[0]
    stands = fake.block_ids(P1)
    gone = [one for one in stands if one in named or one in late and BY_HISTORY in named]
    for at in range(0, len(gone), 60):
        _write(daemon, "delete_blocks", block_ids=gone[at:at + 60])


@pytest.mark.parametrize("answered", [False, True], ids=["an answer lost", "all answered"])
@pytest.mark.parametrize("end", [
    "no revert before", "a part trashed", "met as it goes", "stopped among its trashes",
    "stopped after the last", "stopped after the last, then a dry run"])
@pytest.mark.parametrize("asked", [1, 2], ids=["the first refusal", "the next"])
def test_the_blocks_of_a_request_with_no_answer_are_told_of_with_those_to_trash_by_hand(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, end: str, answered: bool,
    asked: int
) -> None:
    """They land after the append was closed by the others. Someone adds a block that reads as one
    of them, which stays."""
    _put(fake, P1, [block("paragraph", "old")])
    lands = _appended(daemon, monkeypatch, answered)
    late, theirs = list[str](), block("paragraph", "new 101")

    def comes() -> None:
        was = set(fake.block_ids(P1))
        lands()
        late.extend(b for b in fake.block_ids(P1) if b not in was)
        fake.put_children(P1, [*fake._children[P1], theirs])

    if end == "a part trashed":
        fake.fail(TRASHES, 400, 1, method="DELETE", after=2, code="validation_error")
        assert daemon.revert(1)["code"] == "partial_write"
    elif end.startswith("stopped"):
        # With the answer lost, the first revert closes the append by the blocks it names.
        count = 102 if answered else 100
        last = _stopped_on_the_way(daemon, fake, monkeypatch, 1,
                                   3 if end.endswith("trashes") else count)
        if "after the last" in end:
            fake._route(*last)
        if end.endswith("dry run"):
            assert daemon.revert(1, dry_run=True)["ok"] is True
    if end == "met as it goes":
        fake.fail(TRASHES, 429, 1, method="DELETE", then=comes)
    else:
        comes()

    for _ in range(asked):
        answer = daemon.revert(1)
        assert answer["ok"] is False, answer
    said = str(answer["error"])

    assert len(late) == (0 if answered else 2)
    assert (BY_HISTORY in said) is not answered, said
    stopped = end in ("stopped among its trashes", "stopped after the last")
    if stopped and asked == 2:  # the body is not read again
        assert ("with none of them in the body nothing is left to trash; " in said) is answered, said
    elif end == "stopped after the last":
        assert ("nothing of them is left to trash; to trash by hand" in said) is not answered, said
        assert "nothing is to trash by hand" not in said, said
    _trashed_by_hand(daemon, fake, said, late)
    assert daemon.read_ok()["markdown"] == "old\n\nnew 101\n"
    assert fake.block_ids(P1)[1] == theirs["id"]


# -- a revert that had only blocks to trash, its daemon stopped ----------------------------


@pytest.mark.parametrize("nth", [1, 2, 3], ids=["at the first", "at the second", "at the last"])
@pytest.mark.parametrize("landed", [False, True], ids=["not landed", "landed"])
def test_a_revert_stopped_with_only_blocks_to_trash_is_not_said_to_have_written_any(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, nth: int, landed: bool
) -> None:
    """The blocks before the replace all stand. Someone adds a block that reads as one of them: a
    `revert` that may have written it would put it in doubt."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    old = fake.block_ids(P1)
    fake.fail(TRASHES, 400, 1, method="DELETE", code="validation_error")
    assert _replace(daemon, "new 0\n\nnew 1\n\nnew 2\n")["code"] == "partial_write"
    wrote = _after(daemon, 1)["written_ids"]
    going = _stopped_on_the_way(daemon, fake, monkeypatch, 1, nth)
    if landed:
        fake._route(*going)
    moved = nth - 1 + landed
    asked = 1 if 0 < moved < 3 else _done(daemon.revert(1))
    theirs = block("paragraph", "old 1")
    fake.put_children(P1, [*fake._children[P1], theirs])

    for _ in range(2):
        said = str(daemon.revert(asked)["error"])

        assert "any that a revert wrote" not in said and SAME_TEXT not in said, said
        assert "any that write 1 itself wrote among them ('written_ids' in 'after' of write 1" \
            in said, said
        assert "a part of the body before written back" not in said, said
        if asked == 1:
            assert "stopped under way" in said and "the body it left is not known" in said, said
    _write(daemon, "append_body", markdown=_before(daemon, 1))
    _write(daemon, "delete_blocks",
           block_ids=[b for b in fake.block_ids(P1) if b in [*old, *wrote]])
    assert fake.block_ids(P1)[0] == theirs["id"]
    assert daemon.read_ok()["markdown"] == "old 1\n\nold 0\n\nold 1\n\nold 2\n"


def test_a_revert_of_an_append_stopped_after_its_last_trash_is_not_said_to_have_written(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(fake, P1, [block("paragraph", "old")])
    write_id = _done(_append(daemon, NEW))
    count = len(_after(daemon, write_id)["made"])
    fake._route(*_stopped_on_the_way(daemon, fake, monkeypatch, write_id, count))
    stopped = daemon.writes()[-1]["id"]
    back = _done(daemon.revert(_done(daemon.revert(write_id))))
    assert (_row(daemon, stopped)["state"], _after(daemon, stopped)["left"]) == ("failed", [])
    last = _broken_off_and_undone(daemon, fake, back)
    fake.put_children(P1, [*fake._children[P1], block("paragraph", "theirs")])

    said = str(daemon.revert(last)["error"])

    assert "any that a revert wrote among them" in said, said
    assert SAME_TEXT not in said and "but for those of" not in said, said
