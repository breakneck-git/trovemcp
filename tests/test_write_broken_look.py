"""A bug of ours in the look a write takes before its request is sent again.

After a 429 the request did not land: the caller is answered, and told that nothing was
written. After a lost answer it may have: `outcome_unknown`. The error is in the log with
its traceback, and its type in the row.

The writes are those of `test_write_place_repeat`. Every id, name and value is invented.
"""

from __future__ import annotations

import json
import logging

import pytest
from daemon import P2, Daemon
from fake_notion import FakeNotion
from test_write_body_lost_then_next import WRITES as THREE_TO_TRASH
from test_write_move import move_daemon  # noqa: F401 - fixtures
from test_write_nested_place import _pause
from test_write_place_repeat import (
    TWICE,
    WRITES,
    Case,
    _assert_unknown,
    _holds,
    _ready,
    _times,
    _wait_out,
)

from trove import body
from trove.errors import TroveError
from trove.sync.write_place import Places

# The writes whose look reads the body.
READS_THE_BODY = [
    "revert of a restore_page", "revert of a create_page", "apply_template_destructive",
    "replace_body", "revert of a replace_body", "revert of an append_body",
    "update_block", "revert of an update_block", "delete_blocks",
]
CASES = [*((what, "place") for what in WRITES), *((what, "body") for what in READS_THE_BODY)]


@pytest.fixture(name="breaks")
def _breaks(monkeypatch: pytest.MonkeyPatch):
    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("a bug of ours")

    def breaks(where: str) -> None:
        """The look breaks from now on: where the page is, or what its body holds."""
        if where == "place":
            monkeypatch.setattr(Places, "at_place", broken)
        else:
            monkeypatch.setattr(body, "render", broken)

    return breaks


def _logged(caplog: pytest.LogCaptureFixture) -> int:
    return sum(r.exc_info is not None and r.exc_info[0] is RuntimeError
               for r in caplog.records if r.name == "trove.sync.write")


@pytest.mark.parametrize("what, where", CASES)
def test_after_a_429_the_caller_is_told_that_nothing_was_written(
    daemon: Daemon, fake: FakeNotion, breaks, caplog: pytest.LogCaptureFixture,
    what: str, where: str,
) -> None:
    case = _ready(daemon, fake, what)
    _first, send, method, _reads = WRITES[what]
    before = _holds(fake, case.page_id)
    _wait_out(fake, method, lambda: breaks(where))

    with caplog.at_level(logging.ERROR, logger="trove.sync.write"):
        answer = send(case)

    assert answer.get("code") == "internal_error", answer
    error = answer["error"]
    assert error.startswith("internal_error: internal error: RuntimeError"), error
    assert "nothing was written" in error or "; 0 of " in error, error
    assert "may have landed" not in error and "at least" not in error, error
    last = daemon.writes()[-1]
    assert (last["id"], last["state"], last["reason"]) == \
        (answer["write_id"], "failed", "RuntimeError"), last
    assert _logged(caplog) == 1
    assert len(daemon.sent()) == 1
    assert _holds(fake, case.page_id) == before


def test_an_error_of_ours_no_look_is_to_raise_is_a_bug_too(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A TroveError the look did not turn into how the write ends: nothing above it
    would answer the caller."""
    case = _ready(daemon, fake, "trash_page")

    def broken(*_args: object, **_kwargs: object) -> None:
        raise TroveError("not for the caller")

    _wait_out(fake, "PATCH", lambda: monkeypatch.setattr(Places, "at_place", broken))

    answer = case.call("trash_page")

    assert answer.get("code") == "internal_error", answer
    assert "nothing was written" in answer["error"], answer
    last = daemon.writes()[-1]
    assert (last["state"], last["reason"]) == ("failed", "TroveError"), last
    assert len(daemon.sent()) == 1


LOST = [*TWICE, "trash_page", "restore_page", "revert of a trash_page",
        "revert of a restore_page", "revert of a create_page"]


@pytest.mark.parametrize("then", ["at once", "after a 429"])
@pytest.mark.parametrize("what", LOST)
def test_after_a_lost_answer_the_outcome_is_unknown(
    daemon: Daemon, fake: FakeNotion, breaks, caplog: pytest.LogCaptureFixture,
    what: str, then: str,
) -> None:
    case = _ready(daemon, fake, what)
    _first, send, method, _reads = WRITES[what]
    method = TWICE[what][0] if what in TWICE else method
    if then == "at once":
        _wait_out(fake, method, lambda: breaks("place"), status=502)
    else:
        _wait_out(fake, method, status=502)
        _wait_out(fake, method, lambda: breaks("place"))

    with caplog.at_level(logging.ERROR, logger="trove.sync.write"):
        answer = send(case)

    _assert_unknown(daemon, answer)
    assert "internal error: RuntimeError" in answer["error"], answer
    assert "nothing was written" not in answer["error"], answer
    assert _logged(caplog) == 1
    assert _times(daemon, fake, method) == (1 if then == "at once" else 2)


@pytest.mark.parametrize("what, where, waits", [
    ("revert of an append_body", "place", "a read"),
    ("revert of an append_body", "place", "the request"),
    ("revert of an append_body", "body", "the request"),  # the one that reads the body
    ("revert of a delete_blocks", "place", "a read"),
    ("revert of a delete_blocks", "place", "the request"),
])
@pytest.mark.parametrize("part", [False, True], ids=["whole", "the rest"])
def test_the_same_revert_goes_through_once_the_bug_is_gone(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, what: str,
    part: bool, where: str, waits: str,
) -> None:
    """Nothing was written by the one that broke: it is passed over, and what an earlier
    revert left (`part`) is taken up from where that one left it."""
    case = Case(daemon, fake)
    method = WRITES[what][2]
    ids = [b["id"] for b in case.blocks]
    if what == "revert of an append_body":
        case.first = case.body("append_body", markdown="one\n\ntwo")
    else:
        case.first = case.body("delete_blocks", block_ids=ids)
    if part:
        fake.fail("^/v1/blocks/", 400, times=1, method=method, code="validation_error", after=1)
        assert case.revert()["code"] == "partial_write"
    daemon.mark = len(fake.requests)

    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("a bug of ours")

    with monkeypatch.context() as patch:
        def breaks() -> None:
            if where == "place":
                patch.setattr(Places, "at_place", broken)
            else:
                patch.setattr(body, "render", broken)

        if waits == "a read":
            _pause(fake, f"^/v1/blocks/{P2}/children", breaks)
        else:
            _wait_out(fake, method, breaks)
        failed = case.revert()

    assert failed["code"] == "internal_error", failed
    assert daemon.writes()[-1]["version_after"] is None
    assert len(daemon.sent()) == (waits == "the request")

    answer = case.revert()

    assert answer["ok"] is True and answer["left"] == [], answer
    assert sorted(fake.block_ids(P2)) == sorted(ids)


@pytest.mark.parametrize("where", ["place", "body"])
def test_once_part_of_the_write_landed_it_is_partial(
    daemon: Daemon, fake: FakeNotion, breaks, where: str
) -> None:
    case = _ready(daemon, fake, "delete_blocks")
    ids = [b["id"] for b in case.blocks]
    _wait_out(fake, "DELETE", lambda: breaks(where), after=1)

    answer = case.body("delete_blocks", block_ids=ids)

    assert answer.get("code") == "partial_write", answer
    assert "internal error: RuntimeError" in answer["error"], answer
    assert "nothing was written" not in answer["error"], answer
    assert "1 of the 2 blocks were trashed" in answer["error"], answer
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"], row["version_after"]) == \
        ("failed", "after the write landed: RuntimeError", "unknown"), row
    assert json.loads(row["after_json"])["trashed_ids"] == ids[:1]
    assert fake.deletes() == ids  # the second once, and not again


def test_a_revert_that_broke_among_its_trashes_is_not_gone_on_from(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the look was to see is not known: the revert again names the blocks left, for a
    person to trash."""
    asked, going = THREE_TO_TRASH["revert of an append_body"](daemon, fake)

    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("a bug of ours")

    with monkeypatch.context() as patched:
        _wait_out(fake, "DELETE", lambda: patched.setattr(Places, "at_place", broken), after=1)
        first = daemon.call(profile="editor", **asked)
    assert first.get("code") == "partial_write", first
    assert "1 of the 3 blocks were trashed" in first["error"], first
    fake.clear_failures()
    sent = len(daemon.sent())

    again = daemon.call(profile="editor", **asked)

    assert again.get("code") == "invalid_value" and "is not known" in again["error"], again
    assert ", ".join(going[1:]) in again["error"] and len(daemon.sent()) == sent, again


def test_the_key_of_a_comment_not_sent_again_is_free(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _ready(daemon, fake, "add_comment")

    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("a bug of ours")

    with monkeypatch.context() as patch:
        _wait_out(fake, "POST", lambda: patch.setattr(Places, "at_place", broken))
        failed = case.call("add_comment", text="note", idempotency_key="note-1")

    answer = case.call("add_comment", text="note", idempotency_key="note-1")

    assert failed["code"] == "internal_error", failed
    assert answer["ok"] is True, answer
    assert [c["id"] for c in fake.comments()] == [answer["comment_id"]]
    assert case.page_id == P2
