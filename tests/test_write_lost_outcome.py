"""A write whose answer was lost, and whose second send then ended otherwise than in
success: its 429s waited out to the last, a refusal, a look before the repeat that
stops it.

The first request may land late, past the look after its lost answer, and the second
may land before Notion answers it with an error. So after the last request the daemon
reads once more what the write changes: the write there is `ok` and its row `done`;
not there, `failed` for what stopped it; that read not taken, `outcome_unknown`.

The daemon and its profiles are those of `test_write_move`. Every id, name and value
is invented.
"""

from __future__ import annotations

import json
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest
from fake_notion import FakeNotion
from test_write_daemon import DS_MAIN, P1, P2, P4, Daemon
from test_write_live_place import _body_version
from test_write_move import held, move_daemon  # noqa: F401 - fixtures
from test_write_place_repeat import (
    AWAY,
    Case,
    _assert_failed,
    _assert_unknown,
    _going_on,
)
from test_write_trash_window import break_reads
from test_write_update_window import OURS, crowd, name, owner

from trove.notion import RateLimited
from trove.sync.write_journal import Failed, landed_after


@dataclass
class Path:
    """One write sent twice after a lost answer: how it is set up and sent, the
    requests of it that fail, the read that tells whether it landed."""

    method: str
    target: str  # the requests that fail, by path
    page: str  # the page written, or whose body is
    ready: Callable[[Daemon, FakeNotion], Callable[[], dict]]  # set up; the call
    landed: Callable[[FakeNotion], bool]
    read: str  # the read after the last request, by path


def _field(d: Daemon, _fake: FakeNotion) -> Callable[[], dict]:
    return lambda: d.call(profile="editor", page_id=P1, expected_version=d.version(P1),
                          properties={"Name": "Ours"})


def _long_list(d: Daemon, fake: FakeNotion) -> Callable[[], dict]:
    crowd(d, fake)
    return lambda: d.call(profile="editor", page_id=P4, expected_version=d.version(P4),
                          properties={"Owner": OURS})


# The block of P2 each body write sends its requests about.
FIRST: dict[str, str] = {}


def _delete(d: Daemon, fake: FakeNotion) -> Callable[[], dict]:
    case = Case(d, fake)
    FIRST["id"] = case.blocks[-1]["id"]
    d.mark = len(fake.requests)
    return lambda: case.body("delete_blocks", block_ids=[FIRST["id"]])


def _undelete(d: Daemon, fake: FakeNotion) -> Callable[[], dict]:
    case = Case(d, fake)
    FIRST["id"] = case.blocks[-1]["id"]
    case.first = case.body("delete_blocks", block_ids=[FIRST["id"]])
    d.mark = len(fake.requests)
    return case.revert


def _trash(d: Daemon, fake: FakeNotion) -> Callable[[], dict]:
    case = Case(d, fake)
    d.mark = len(fake.requests)
    return lambda: case.call("trash_page")


def _restore(d: Daemon, fake: FakeNotion) -> Callable[[], dict]:
    case = Case(d, fake)
    assert case.call("trash_page")["ok"]
    d.mark = len(fake.requests)
    return lambda: case.call("restore_page")


def _untrash(d: Daemon, fake: FakeNotion) -> Callable[[], dict]:
    case = Case(d, fake)
    case.first = case.call("trash_page")
    d.mark = len(fake.requests)
    return case.revert


PATHS = {
    "trash_page": Path("PATCH", f"^/v1/pages/{P2}$", P2, _trash,
                       lambda fake: fake.page(P2)["in_trash"] is True, f"^/v1/pages/{P2}$"),
    "restore_page": Path("PATCH", f"^/v1/pages/{P2}$", P2, _restore,
                         lambda fake: fake.page(P2)["in_trash"] is False,
                         f"^/v1/pages/{P2}$"),
    "revert of a trash_page": Path("PATCH", f"^/v1/pages/{P2}$", P2, _untrash,
                                   lambda fake: fake.page(P2)["in_trash"] is False,
                                   f"^/v1/pages/{P2}$"),
    "update_page": Path("PATCH", f"^/v1/pages/{P1}$", P1, _field,
                        lambda fake: name(fake) == "Ours", f"^/v1/pages/{P1}$"),
    "update_page of a list of 25 or more": Path(
        "PATCH", f"^/v1/pages/{P4}$", P4, _long_list, lambda fake: owner(fake) == OURS,
        f"^/v1/pages/{P4}$"),
    "delete_blocks": Path("DELETE", "^/v1/blocks/", P2, _delete,
                          lambda fake: FIRST["id"] not in fake.block_ids(P2),
                          "^/v1/blocks/[^/]+$"),
    "revert of a delete_blocks": Path("PATCH", "^/v1/blocks/", P2, _undelete,
                                      lambda fake: FIRST["id"] in fake.block_ids(P2),
                                      "^/v1/blocks/[^/]+$"),
}
RATE = {"status": 429, "code": "rate_limited", "retry_after": "30"}


def _lost_then(d: Daemon, fake: FakeNotion, path: Path, **last: Any) -> None:
    """The answer to the first request is lost, the request not carried out; the
    second is answered 429 until the client gives up, the last of them `last`."""
    fake.fail(path.target, 502, times=1, method=path.method)
    fake.fail(path.target, times=d.client._attempts - 1, method=path.method,
              **RATE)  # type: ignore[arg-type]
    fake.fail(path.target, times=1, method=path.method, **{**RATE, **last})


def _sends(d: Daemon, fake: FakeNotion, path: Path) -> int:
    return sum(m == path.method and p.startswith(path.target.lstrip("^").rstrip("$"))
               for m, p, _b, _h in fake.requests[d.mark:])


def _assert_done(d: Daemon, answer: dict) -> None:
    assert answer.get("ok") is True, answer
    assert d.writes()[-1]["state"] == "done"


@pytest.mark.parametrize("what", PATHS)
def test_a_write_that_landed_by_the_last_429_is_done(
        daemon: Daemon, fake: FakeNotion, what: str) -> None:
    path = PATHS[what]
    send = path.ready(daemon, fake)
    _lost_then(daemon, fake, path, applied=True)

    answer = send()

    _assert_done(daemon, answer)
    assert path.landed(fake)
    assert _sends(daemon, fake, path) == 1 + daemon.client._attempts


@pytest.mark.parametrize("what", PATHS)
def test_a_write_that_did_not_land_by_the_last_429_is_failed(
        daemon: Daemon, fake: FakeNotion, what: str) -> None:
    path = PATHS[what]
    send = path.ready(daemon, fake)
    _lost_then(daemon, fake, path)

    answer = send()

    _assert_failed(daemon, answer, "notion_error")
    assert "rate_limited" in answer["error"], answer
    assert not path.landed(fake)


@pytest.mark.parametrize("why", ["fails", "stops"])
@pytest.mark.parametrize("what", PATHS)
def test_a_write_not_read_after_the_last_429_is_unknown(
        daemon: Daemon, fake: FakeNotion, what: str, why: str) -> None:
    path = PATHS[what]
    send = path.ready(daemon, fake)
    _lost_then(daemon, fake, path, applied=True,
               then=lambda: break_reads(daemon, fake, path.read, why))

    answer = send()
    _going_on(daemon, fake)

    _assert_unknown(daemon, answer)


@pytest.mark.parametrize("what", PATHS)
def test_a_write_that_landed_though_its_second_send_was_refused_is_done(
        daemon: Daemon, fake: FakeNotion, what: str) -> None:
    path = PATHS[what]
    send = path.ready(daemon, fake)
    fake.fail(path.target, 502, times=1, method=path.method)
    fake.fail(path.target, 400, times=1, method=path.method, code="validation_error",
              applied=True)

    answer = send()

    _assert_done(daemon, answer)
    assert path.landed(fake)


@pytest.mark.parametrize("what", PATHS)
def test_a_write_that_landed_on_a_page_moved_before_the_repeat_is_done(
        daemon: Daemon, fake: FakeNotion, what: str) -> None:
    """Where the page is now is no matter to whether the write landed."""
    path = PATHS[what]
    send = path.ready(daemon, fake)
    fake.fail(path.target, 502, times=1, method=path.method)
    fake.fail(path.target, times=1, method=path.method, applied=True,
              then=lambda: fake.set_parent(path.page, AWAY), **RATE)  # type: ignore[arg-type]

    answer = send()

    _assert_done(daemon, answer)
    assert path.landed(fake)
    assert _sends(daemon, fake, path) == 2


@pytest.mark.parametrize("what, op", [("restore_page", "restore_page"),
                                      ("revert of a trash_page", "revert")])
def test_a_page_out_of_the_trash_by_the_last_429_is_told_as_it_is(
        daemon: Daemon, fake: FakeNotion, what: str, op: str) -> None:
    """It lands after the last look, which found the page still in the trash: the answer, the row and the page Trove holds are those of a restore."""
    path = PATHS[what]
    send = path.ready(daemon, fake)
    trashed = daemon.writes()[-1]["id"]
    _lost_then(daemon, fake, path, applied=True)

    answer = send()

    _assert_done(daemon, answer)
    assert answer["diff"] == {"in_trash": [True, False]}
    assert answer["db_fresh"] is True and held(daemon, P2) == (DS_MAIN, None)
    row = daemon.writes()[-1]
    assert (row["id"], row["op"], row["reason"]) == (answer["write_id"], op, None)
    assert json.loads(row["before_json"]) == {"in_trash": True}
    assert json.loads(row["after_json"]) == {
        "in_trash": False, "body_version": _body_version(daemon)}
    assert row["version_after"] == answer["version"] == daemon.version(P2)
    (reverted_by,) = [w["reverted_by"] for w in daemon.writes() if w["id"] == trashed]
    assert reverted_by == (row["id"] if op == "revert" else None)


def test_a_field_that_landed_by_the_first_429_is_not_a_conflict_with_itself(
        daemon: Daemon, fake: FakeNotion) -> None:
    """The version the look before the repeat finds is the write's own."""
    path = PATHS["update_page"]
    send = path.ready(daemon, fake)
    fake.fail(path.target, 502, times=1, method=path.method)
    fake.fail(path.target, times=1, method=path.method, applied=True,
              **RATE)  # type: ignore[arg-type]

    answer = send()

    _assert_done(daemon, answer)
    assert name(fake) == "Ours"
    assert _sends(daemon, fake, path) == 2


def test_what_stops_a_write_does_not_carry_the_error_it_was_made_of() -> None:
    """Shown with its traceback, it is one error, not two: `landed_after` is called as
    Notion's own is handled, whose words the stop already says."""
    for lost in (None, "HTTP 502"):
        stop = Failed("notion_error", "rate_limited")
        with pytest.raises(Failed) as caught:
            try:
                raise RateLimited(30.0)
            except RateLimited:
                landed_after(stop, lost, lambda _lost: None)
        assert caught.value is stop
        shown = "".join(traceback.format_exception(caught.value))
        assert "RateLimited" not in shown and "During handling" not in shown, shown


def test_a_block_in_the_trash_by_the_last_429_leaves_the_body_version_it_has(
        daemon: Daemon, fake: FakeNotion) -> None:
    path = PATHS["delete_blocks"]
    send = path.ready(daemon, fake)
    _lost_then(daemon, fake, path, applied=True)

    answer = send()

    _assert_done(daemon, answer)
    row = daemon.writes()[-1]
    assert json.loads(row["after_json"])["trashed_ids"] == [FIRST["id"]]
    assert row["version_after"] == answer["body_version"] == _body_version(daemon)


def test_a_block_in_the_trash_by_the_last_429_stops_the_blocks_after_it(
        daemon: Daemon, fake: FakeNotion) -> None:
    """The client gave up: the next block is not sent, and what landed is said."""
    case = Case(daemon, fake)
    ids = [b["id"] for b in case.blocks]
    daemon.mark = len(fake.requests)
    _lost_then(daemon, fake, PATHS["delete_blocks"], applied=True)

    answer = case.body("delete_blocks", block_ids=ids)

    assert answer.get("code") == "partial_write", answer
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"]) == ("failed", "notion_error")
    progress = json.loads(row["after_json"])
    assert (progress["trashed_ids"], progress["left"]) == ([ids[0]], [ids[1]])
    assert set(fake.deletes()) == {ids[0]}
    assert fake.block_ids(P2) == [ids[1]]


# -- a write that lands after the answer --------------------------------------------


def test_an_update_that_lands_after_the_answer_stops_the_next_by_its_version(
        daemon: Daemon, fake: FakeNotion) -> None:
    """No read sees it: the call is `failed`, and the next one at the version the
    caller holds writes nothing."""
    path = PATHS["update_page"]
    send = path.ready(daemon, fake)
    _lost_then(daemon, fake, path)
    _assert_failed(daemon, send(), "notion_error")
    fake._patch_page(P1, {"properties": {"Name": {"title": [{"text": {"content": "Ours"}}]}}})
    daemon.mark = len(fake.requests)

    answer = send()

    assert answer.get("code") == "version_conflict", answer
    assert "read it again" in answer["error"], answer
    assert _sends(daemon, fake, path) == 0
    assert daemon.writes()[0]["state"] == "failed"


def test_a_delete_that_lands_after_the_answer_stops_the_next_by_the_body(
        daemon: Daemon, fake: FakeNotion) -> None:
    path = PATHS["delete_blocks"]
    path.ready(daemon, fake)
    asked = {"op": "delete_blocks", "profile": "editor", "page_id": P2,
             "block_ids": [FIRST["id"]], "expected_body_version": _body_version(daemon, P2)}
    _lost_then(daemon, fake, path)
    _assert_failed(daemon, daemon.call(**asked), "notion_error")
    fake._trash_block(FIRST["id"])
    daemon.mark = len(fake.requests)

    answer = daemon.call(**asked)

    assert answer.get("code") == "version_conflict", answer
    assert "read" in answer["error"], answer
    assert _sends(daemon, fake, path) == 0
