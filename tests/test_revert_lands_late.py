"""A block a write sent to the trash, or a revert of a `delete_blocks` took out of it, with the
answer lost: not moved yet when it was read, and moved later, as the request landed once the
call had ended. However the call ended, it says that its outcome is not known, and a revert goes
on from the body with that block moved and from the body without.

Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import copy

import pytest
from daemon import DS_OTHER, P1, Daemon
from fake_notion import FakeNotion
from test_append_body import Clock, priced
from test_body import block
from test_delete_blocks import _delete
from test_delete_blocks_repeat import _edit
from test_read_body import _put
from test_write_body_budget import _each_read_a_second, _least, _wide
from test_write_body_lost_then_next import WRITES, _held
from test_write_moved_then_trashed import _slow_looks, _twenty
from test_write_stopped import _row

ENDS = ["no time to send it again", "not read after", "lost twice", "refused after"]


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
    fake.fail(path, 502, 2 if end == "lost twice" else 1, method="PATCH")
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
    assert "nothing was written" not in first["error"], first
    assert first["error"].endswith(
        f"revert write {write_id} again to take them out of the trash"), first
    fake.clear_failures()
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


def _loses(fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, block_id: str, end: str) -> Clock:
    """The answer to the DELETE of the block is lost and the call ends as `end` says, the block
    not in the trash when it was read; the clock of the call, of 30 s."""
    clock = priced(monkeypatch, 30)
    path = rf"^/v1/blocks/{block_id}$"
    fake.fail(path, 502, 2 if end == "lost twice" else 1, method="DELETE",
              then=(lambda: setattr(clock, "now", 27.5)) if end.startswith("no time") else None)
    if end == "not read after":
        fake.fail(path, 400, 1, method="GET")
    elif end == "refused after":
        fake.fail(path, 400, 1, method="DELETE", code="validation_error")
    return clock


def _ended(fake: FakeNotion, clock: Clock, block_id: str, late: bool) -> None:
    """The call is over; `late`: the DELETE of the block lands now."""
    fake.clear_failures()
    clock.now = 0
    if late:
        fake._trash_block(block_id)


LATE = pytest.mark.parametrize("late", [False, True], ids=["never lands", "lands late"])


@LATE
@pytest.mark.parametrize("at", [0, 1])
@pytest.mark.parametrize("end", ENDS)
def test_a_delete_whose_lost_request_may_land_late_is_reverted_by_what_went(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, end: str, at: int,
    late: bool
) -> None:
    blocks = [block("paragraph", f"p{n}") for n in range(4)]
    _put(fake, P1, blocks)
    gone = [b["id"] for b in reversed(blocks[1:])]  # the last first: any of them come back
    before = daemon.read_ok()["markdown"]
    clock = _loses(fake, monkeypatch, gone[at], end)

    first = _delete(daemon, gone)

    assert (first.get("code"), _row(daemon, first["write_id"])["state"]) == (
        "outcome_unknown", "unknown"), first
    assert f"at least {at} of the 3 blocks were trashed" in first["error"], first
    assert first["error"].endswith(
        f"revert write {first['write_id']} to take them out of the trash" if at
        else "read the body before writing it again"), first
    _ended(fake, clock, gone[at], late)

    again = daemon.revert(first["write_id"])

    if at + late:
        assert (again["ok"], again.get("restored")) == (True, at + late), again
    else:
        assert "did not land" in again["error"], again
    assert daemon.read_ok()["markdown"] == before


@LATE
@pytest.mark.parametrize("at", [0, 1])
@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("what", ["revert of an append_body", "revert of a replace_body"])
def test_a_revert_that_trashes_goes_on_after_one_whose_lost_request_may_land_late(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, what: str, end: str,
    at: int, late: bool
) -> None:
    asked, going = WRITES[what](daemon, fake)
    clock = _loses(fake, monkeypatch, going[at], end)

    first = daemon.call(profile="editor", **asked)

    assert (first.get("code"), _row(daemon, first["write_id"])["state"]) == (
        "outcome_unknown", "unknown"), first
    assert f"at least {at} of the 3 blocks were trashed" in first["error"], first
    assert first["error"].endswith(f"revert write {asked['write_id']} again to trash them"), first
    _ended(fake, clock, going[at], late)

    again = daemon.call(profile="editor", **asked)

    assert again["ok"] is True and again["left"] == [], again
    assert again["trashed"] == 3 - at - late, again
    assert not set(going) & set(fake.block_ids(P1))


@pytest.mark.parametrize("end", ENDS[1:])
def test_a_replace_whose_lost_request_may_land_late_does_not_say_what_it_left(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    asked, going = WRITES["replace_body"](daemon, fake)
    _loses(fake, monkeypatch, going[1], end)

    answer = daemon.call(profile="editor", **asked)

    row = _row(daemon, answer["write_id"])
    assert (answer.get("code"), row["state"], row["version_after"]) == (
        "outcome_unknown", "unknown", "unknown"), answer
    assert "at least 1 of 3 old ones trashed" in answer["error"], answer
    assert answer["error"].endswith("read the body before writing it again"), answer


@LATE
@pytest.mark.parametrize("what", ["delete_blocks", "revert of an append_body"])
def test_an_edit_made_after_a_lost_request_that_may_land_late_is_still_seen(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, what: str, late: bool
) -> None:
    asked, going = WRITES[what](daemon, fake)
    clock = _loses(fake, monkeypatch, going[2], "no time to send it again")
    first = daemon.call(profile="editor", **asked)
    assert first.get("code") == "outcome_unknown", first
    _ended(fake, clock, going[2], late)
    fake._children[P1].append(block("paragraph", "someone's"))
    sent = len(daemon.sent())

    again = daemon.revert(first["write_id"] if what == "delete_blocks" else asked["write_id"])

    assert again["code"] == ("invalid_value" if what == "delete_blocks"
                             else "version_conflict"), again
    assert "someone edited the body" in again["error"] or "has changed" in again["error"], again
    assert len(daemon.sent()) == sent


def test_an_edit_found_after_a_lost_answer_and_undone_does_not_hold_back_the_revert_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    asked, going = WRITES["revert of an append_body"](daemon, fake)
    held = _held(fake, going[1])
    theirs = copy.deepcopy(held)
    fake.fail(rf"^/v1/blocks/{going[0]}$", 502, 1, method="DELETE", then=lambda: _edit(held))
    first = daemon.call(profile="editor", **asked)
    assert first.get("code") == "version_conflict", first
    held.update(theirs)

    again = daemon.call(profile="editor", **asked)

    assert (again["ok"], again.get("trashed")) == (True, 3), again


def test_a_page_moved_after_a_lost_answer_and_moved_back_is_reverted_with_the_block_come_late(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, gone, before = _three(daemon, fake)
    page = fake.page(P1)
    stood = copy.deepcopy(page["parent"])
    fake.fail(rf"^/v1/blocks/{gone[1]}$", 502, 1, method="PATCH",
              then=lambda: page.update(parent={**stood, "data_source_id": DS_OTHER}))
    first = daemon.revert(write_id)
    assert first["ok"] is False and "1 of the 3 blocks were taken out" in first["error"], first
    page["parent"] = stood
    fake._update_block(gone[1], {"in_trash": False})

    again = daemon.revert(write_id)

    assert (again["ok"], again.get("restored")) == (True, 1), again
    assert daemon.read_ok()["markdown"] == before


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
