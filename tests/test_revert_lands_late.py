"""A block a revert of a `delete_blocks` took out of the trash with the answer lost, still in
the trash when it was read, and out of it later: the request landed once the call had ended.
However the call ended, the revert says that its outcome is not known or that it failed, and
the next one goes on from the body with that block back and from the body without it.

Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_body import block
from test_delete_blocks import _delete
from test_read_body import _put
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
    if end != "refused after":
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
