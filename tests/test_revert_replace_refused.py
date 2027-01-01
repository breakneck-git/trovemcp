"""What the `revert` of a `replace_body` or an `append_body` says where it does
not put the body back itself, and that the way it names leads there.

A body before that one call does not write back (more blocks than a call
writes, or requests past its seconds) is left to the caller with the one way by
hand: the body before from the row, appended in pieces, then the blocks that
stood before it trashed. A body one call does not read has no such way: the
page history in Notion. Blocks a revert left to trash that a revert again
refuses are trashed by `delete_blocks`.
Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
import re

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import _append, priced, stopped_revert
from test_body import block
from test_delete_blocks import _delete
from test_read_body import _put
from test_revert_replace_in_parts import _replaced
from test_revert_replace_in_place import (
    _moved_away,
    _replace,
    _row,
    _stopped_before_the_trash,
)

from trove.sync import body_read


def _names_the_way_by_hand(answer: dict, write_id: int) -> None:
    assert answer["code"] == "body_too_large", answer
    assert f"'before' of write {write_id} (tool list_writes)" in answer["error"], answer
    assert "append_body it at the end, in pieces" in answer["error"], answer
    assert "then delete_blocks the blocks that stood before it" in answer["error"], answer


def _ids(daemon: Daemon) -> list[str]:
    """The ids `read_body` with_ids names, in the order of the body."""
    answer = daemon.call(op="read_body", page_id=P1, with_ids=True)
    assert answer["ok"] is True, answer
    return re.findall(r"<!-- b:([0-9a-f-]+) -->", answer["markdown"])


# -- the body before is not written back in one call -----------------------------------


def test_a_body_before_of_more_blocks_than_a_call_writes_is_put_back_by_the_way_named(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The prices of a live workspace, on a clock that stands still.
    priced(monkeypatch, 100, get=0.77, patch=2.5, delete=0.85)
    _put(fake, P1, [block("bulleted_list_item", f"old {n}", children=[
        block("bulleted_list_item", f"old {n}.{m}") for m in range(100)]) for n in range(11)])
    before = daemon.read_ok()
    done = _replace(daemon, "new\n")
    assert done["ok"] is True, done
    daemon.mark = len(fake.requests)

    answer = daemon.revert(done["write_id"])

    _names_the_way_by_hand(answer, done["write_id"])
    # It is the body before that is too many blocks, and a revert that writes them.
    assert "the body before makes 1111 blocks; a revert writes at most 1000 in one call" \
        in answer["error"], answer
    assert {method for method, _path in daemon.sent(writes_only=False)} == {"GET"}

    # The way it names: the body before from the row, in two pieces at the end,
    # then the block that stood before them to the trash.
    kept = json.loads(_row(daemon, done["write_id"])["before_json"])
    stood = _ids(daemon)
    items = [item for item in re.split(r"(?m)^(?=- )", kept) if item]
    assert len(stood) == 1 and len(items) == 11
    for piece in ("".join(items[:6]), "".join(items[6:])):
        appended = _append(daemon, piece)
        assert appended["ok"] is True, appended
    trashed = _delete(daemon, stood)
    assert trashed["ok"] is True, trashed

    now = daemon.read_ok()
    assert (now["markdown"], now["body_version"]) == (before["markdown"], before["body_version"])


def test_a_body_before_whose_appends_pass_the_seconds_of_a_call_is_left_with_the_way_by_hand(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The replace: three reads, an append, 102 trashes, a read. Its revert: two reads,
    # two appends of 49 s, two reads.
    priced(monkeypatch, 100, patch=49, delete=0.1)
    write_id, _before, _after = _replaced(daemon, fake, old=102, new=1)
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id)

    _names_the_way_by_hand(answer, write_id)
    assert "nothing was written" in answer["error"], answer
    assert {method for method, _path in daemon.sent(writes_only=False)} == {"GET"}


def _item(n: int, level: int = 1) -> dict:
    """A list item with one under it, four levels deep: three reads each."""
    under = [_item(n, level + 1)] if level < 4 else None
    return block("bulleted_list_item", f"old {n}" + ".1" * (level - 1), children=under)


def _refused_with_items(daemon: Daemon, fake: FakeNotion, items: int) -> tuple[dict, dict, dict]:
    """A body of `items` such items replaced by one block, and the revert of that
    refused: the body read before, the answer of the replace, the refusal."""
    _put(fake, P1, [_item(n) for n in range(items)])
    before = daemon.read_ok()
    done = _replace(daemon, "new\n")
    assert done["ok"] is True, done
    answer = daemon.revert(done["write_id"])
    _names_the_way_by_hand(answer, done["write_id"])
    return before, done, answer


def _appended_by_the_item(daemon: Daemon, write_id: int) -> tuple[int, dict | None]:
    """The way named, to where it goes: the body before from the row appended an
    item of the top level at a time. How many landed, and the refusal that
    stopped them (None: all landed)."""
    kept = json.loads(_row(daemon, write_id)["before_json"])
    pieces = [item for item in re.split(r"(?m)^(?=- )", kept) if item]
    for landed, piece in enumerate(pieces):
        appended = _append(daemon, piece)
        if appended["ok"] is not True:
            return landed, appended
    return len(pieces), None


def test_a_body_before_that_append_body_stops_writing_is_left_to_the_page_history_by_name(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The prices of a live workspace, on a clock that stands still. The body
    # before takes 67 reads: with 19 of its 22 items written back, an append reads
    # the body before it and after it for more than a call has, whatever it adds.
    priced(monkeypatch, 100, get=0.77, patch=2.5, delete=0.85)
    _before, done, answer = _refused_with_items(daemon, fake, 22)

    landed, refusal = _appended_by_the_item(daemon, done["write_id"])

    assert landed == 19 and refusal is not None
    assert refusal["code"] == "body_too_large", refusal
    assert "this append takes" in refusal["error"], refusal
    # The refusal of the revert said where the way it names ends so, and what then.
    way = answer["error"]
    said = way.index(
        "where append_body refuses even the smallest piece of it with body_too_large")
    assert way.index("append_body it at the end") < said, answer
    assert way.endswith("from the page history in Notion"), answer
    # Why it does, that refusal says: a block may be more than a request carries as well.
    assert "no longer reads" not in way, answer
    # And append_body says there, in the same words, that no piece goes any more.
    assert "append_body refuses even the smallest piece of this markdown" in refusal["error"]


def test_a_body_before_that_append_body_still_writes_is_put_back_by_the_way_named(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    priced(monkeypatch, 100, get=0.77, patch=2.5, delete=0.85)
    before, done, _answer = _refused_with_items(daemon, fake, 15)
    stood = _ids(daemon)

    landed, refusal = _appended_by_the_item(daemon, done["write_id"])

    assert (landed, refusal) == (15, None)
    trashed = _delete(daemon, stood)
    assert trashed["ok"] is True, trashed
    now = daemon.read_ok()
    assert (now["markdown"], now["body_version"]) == (before["markdown"], before["body_version"])


def test_a_revert_whose_wait_took_the_seconds_it_needs_is_busy_and_names_no_way_by_hand(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The revert: three reads, an append, two reads. They fill the call with the read of
    # where the page is before them, 1 s; that one takes 1.5 s now.
    write_id, _before, _after = _replaced(daemon, fake, old=2, new=1)
    clock = priced(monkeypatch, 7)
    daemon.mark = len(fake.requests)

    def reads() -> None:
        if len(fake.requests) == daemon.mark + 1:
            clock.now += 1.5

    fake.slow("GET", reads)

    answer = daemon.revert(write_id)

    assert answer["code"] == "busy", answer
    assert answer["error"].endswith("nothing was written: call again"), answer
    assert "append_body" not in answer["error"] and "history" not in answer["error"], answer
    assert {method for method, _path in daemon.sent(writes_only=False)} == {"GET"}


# -- the body is not read in one call --------------------------------------------------


def test_a_replace_whose_body_one_call_does_not_read_is_left_to_the_page_history(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(fake, P1, [block("paragraph", "old")])
    done = _replace(daemon, "- new\n  - under it\n")
    assert done["ok"] is True, done
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 1)  # the body takes two
    daemon.mark = len(fake.requests)

    answer = daemon.revert(done["write_id"])

    assert answer["code"] == "body_too_large", answer
    assert answer["error"].endswith("from the page history in Notion"), answer
    assert "append_body" not in answer["error"], answer
    assert {method for method, _path in daemon.sent(writes_only=False)} == {"GET"}


def test_an_append_whose_body_one_call_does_not_read_is_left_to_the_page_history(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "- new\n  - under it\n")
    assert done["ok"] is True, done
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 1)
    daemon.mark = len(fake.requests)

    answer = daemon.revert(done["write_id"])

    assert answer["code"] == "body_too_large", answer
    assert answer["error"].endswith("from the page history in Notion"), answer
    assert {method for method, _path in daemon.sent(writes_only=False)} == {"GET"}


def test_a_revert_stopped_whose_body_one_call_does_not_read_is_not_said_to_have_trashed_all(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revert of the append was under way when its daemon stopped, and the body
    is not read in one call now: which of the blocks it had to trash are in the
    body is not known, and the refusal does not say that none is."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "- new\n  - under it\n")
    assert done["ok"] is True, done
    made = fake.block_ids(P1)[1:]
    stopped = stopped_revert(daemon, done["write_id"])
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 1)

    answer = daemon.revert(done["write_id"])

    assert answer["code"] == "invalid_value", answer
    assert (f"by write {stopped}, which was stopped before or while it sent to the trash "
            "the blocks of the append: any number of the first of these in a row, from none "
            "to all of them, may be in the trash already") in answer["error"], answer
    assert "none of the blocks it had left to trash is in the body now" not in answer["error"]
    assert answer["error"].endswith(f"of the append's blocks not yet trashed: {', '.join(made)}")
    assert fake.deletes() == []


def test_an_append_whose_body_read_leaves_a_call_no_trash_is_left_to_the_page_history(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The body is read in one call, and that read takes the call: not one block
    of the append goes to the trash in it, in this call or in one again."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "a\n\nb\n")
    assert done["ok"] is True, done
    priced(monkeypatch, 3.5)  # the reads before (3) fit, a trash besides them does not
    daemon.mark = len(fake.requests)

    answer = daemon.revert(done["write_id"])

    assert answer["code"] == "body_too_large", answer
    assert answer["error"].endswith("from the page history in Notion"), answer
    assert {method for method, _path in daemon.sent(writes_only=False)} == {"GET"}


# -- blocks left to trash that a revert again refuses ----------------------------------


def _left_to_trash(answer: dict, whose: str, left: list[str]) -> None:
    """The refusal names the blocks still to trash and how they are trashed by
    hand."""
    assert answer["code"] == "version_conflict", answer
    assert answer["error"].endswith(
        "read_body, then delete_blocks, with its body_version, those nobody edited since, "
        f"themselves or a block inside them, of the {whose}'s blocks not yet trashed: "
        f"{', '.join(left)}"), answer


def test_a_block_left_gone_from_the_body_leaves_the_rest_to_delete_blocks(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, stood, new, _before = _stopped_before_the_trash(daemon, fake, old=2, new=5)
    priced(monkeypatch, 6)
    first = daemon.revert(write_id)
    assert first["ok"] is True and first["left"] == new[3:], first
    copy = _moved_away(fake, new[4])

    answer = daemon.revert(write_id)

    _left_to_trash(answer, "replace", new[3:])
    # The way it names: those of them read_body still names.
    there = [block_id for block_id in new[3:] if block_id in _ids(daemon)]
    assert there == [new[3]]
    trashed = _delete(daemon, there)
    assert trashed["ok"] is True, trashed
    assert fake.block_ids(P1) == [*stood, copy]


def test_an_edit_between_the_parts_of_a_revert_leaves_the_rest_to_delete_blocks(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, before, _after = _replaced(daemon, fake, old=2, new=5)
    new = fake.block_ids(P1)
    priced(monkeypatch, 9)  # the reads (3), an append, the read after (2), three trashes
    first = daemon.revert(write_id)
    assert first["ok"] is True and first["left"] == new[3:], first
    assert _append(daemon, "later")["ok"] is True

    answer = daemon.revert(write_id)

    _left_to_trash(answer, "replace", new[3:])
    trashed = _delete(daemon, new[3:])
    assert trashed["ok"] is True, trashed
    assert daemon.read_ok()["markdown"] == before + "\nlater\n"


def test_a_block_of_an_append_gone_from_the_body_leaves_the_rest_to_delete_blocks(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "x\n\ny\n\nz\n")
    made = fake.block_ids(P1)[1:]
    _moved_away(fake, made[1])

    answer = daemon.revert(done["write_id"])

    _left_to_trash(answer, "append", made)
