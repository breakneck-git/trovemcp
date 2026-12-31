"""A write whose answer was lost, and whose second send then ended otherwise than in
success: its 429s waited out to the last, a refusal, a look before the repeat that
stops it.

The first request may land late, past the look after its lost answer, and the second
may land before Notion answers it with an error. So after the last request the daemon
reads once more what the write changes: the write there is `ok` and its row `done`;
not there, `failed` for what stopped it; that read not taken, `outcome_unknown`. So
too where a field written holds neither what was sent nor what it held before: the
write may have landed and someone edited it since.

The daemon and its profiles are those of `test_write_move`. Every id, name and value
is invented.
"""

from __future__ import annotations

import contextlib
import json
import traceback
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from broken_connections import writes_meet
from daemon import DS_MAIN, P1, P2, P4, Daemon, page_id
from fake_notion import FakeNotion
from test_write_live_place import _body_version
from test_write_move import held, move_daemon  # noqa: F401 - fixtures
from test_write_nested_place import _pause
from test_write_place_repeat import (
    AWAY,
    Case,
    _assert_failed,
    _assert_unknown,
    _going_on,
)
from test_write_trash_window import break_reads, rename
from test_write_update_window import MANY, OURS, crowd, name, owner, set_owner

from trove.notion import LOOKS_MAX, NotionHTTPError, RateLimited, WriteUncertain
from trove.sync import writes_admin
from trove.sync.body_write import Writer
from trove.sync.write_journal import Failed, LookBroke, Unknown, landed_after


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
               for m, p, _b, _h in d.requests())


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
def test_a_write_that_did_not_land_by_the_last_429_is_failed_and_a_block_not_moved_unknown(
        daemon: Daemon, fake: FakeNotion, what: str) -> None:
    """The request about a block may land yet, and what it does is told by the body then."""
    path = PATHS[what]
    send = path.ready(daemon, fake)
    _lost_then(daemon, fake, path)

    answer = send()

    if what.endswith("delete_blocks"):
        _assert_unknown(daemon, answer)
    else:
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
    assert "rate_limited" in answer["error"], answer


@pytest.mark.parametrize("stop", ["429", "400"])
def test_a_list_not_read_after_the_write_was_stopped_is_unknown_for_what_stopped_it(
        daemon: Daemon, fake: FakeNotion, stop: str) -> None:
    """The number is as it was, which tells nothing with the list of 30 not read."""
    crowd(daemon, fake)
    _lost_then_stopped(daemon, fake, P4, stop, then=lambda: fake.fail(
        f"^/v1/pages/{P4}/properties/", 500, times=99, method="GET"))

    answer = daemon.call(profile="editor", page_id=P4, expected_version=daemon.version(P4),
                         properties={"Amount": 7, "Owner": OURS})
    fake.clear_failures()

    _assert_unknown(daemon, answer)
    assert STOPS[stop] in answer["error"] and "Owner" in answer["error"], answer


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
    after = json.loads(row["after_json"])
    assert set(after.pop("fields")) >= {"enam", "eamt"}
    # An answer was lost: whose the body read since is, the row does not say.
    assert after == {"in_trash": False, "body_version": "unknown", "icon": None, "cover": None}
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


def _icon(d: Daemon, _fake: FakeNotion) -> Callable[[], dict]:
    return lambda: d.call(profile="editor", page_id=P1, expected_version=d.version(P1),
                          icon="🚀")


def _two_fields(d: Daemon, _fake: FakeNotion) -> Callable[[], dict]:
    return lambda: d.call(profile="editor", page_id=P1, expected_version=d.version(P1),
                          properties={"Name": "Ours", "Amount": 42})


def _made_long(d: Daemon, fake: FakeNotion) -> Callable[[], dict]:
    crowd(d, fake, MANY[:3])
    return lambda: d.call(profile="editor", page_id=P4, expected_version=d.version(P4),
                          properties={"Owner": OURS})


THEIRS = [*MANY[:29], page_id(250)]
THEIR_ICON = {"type": "emoji", "emoji": "🌵"}
# The page, the update, the edit of someone else, whether the page still holds it.
EDITED: dict[str, tuple[str, Callable[[Daemon, FakeNotion], Callable[[], dict]],
                        Callable[[FakeNotion], object], Callable[[FakeNotion], bool]]] = {
    "a field": (P1, _field, lambda fake: rename(fake, P1),
                lambda fake: name(fake) == "Edited"),
    "one field of two": (P1, _two_fields, lambda fake: rename(fake, P1),
                         lambda fake: name(fake) == "Edited"),
    "the icon": (P1, _icon, lambda fake: fake.page(P1).update(icon=dict(THEIR_ICON)),
                 lambda fake: fake.page(P1)["icon"] == THEIR_ICON),
    "a list of 25 or more": (P4, _long_list, lambda fake: set_owner(fake, THEIRS),
                             lambda fake: owner(fake) == THEIRS),
    "a list cut short": (P4, _long_list, lambda fake: set_owner(fake, MANY[:2]),
                         lambda fake: owner(fake) == MANY[:2]),
    "a list made long": (P4, _made_long, lambda fake: set_owner(fake, THEIRS),
                         lambda fake: owner(fake) == THEIRS),
}
# How the second send ends, as the client is told, and the words for it.
STOPS = {"429": "rate_limited", "400": "validation_error"}


def _lost_then_stopped(d: Daemon, fake: FakeNotion, page: str, stop: str, **last: Any) -> int:
    """The answer to the first request is lost and the second is stopped, its last answer
    `last`. The requests sent in all."""
    path = PATHS["update_page"]
    target = f"^/v1/pages/{page}$"
    if stop == "429":
        _lost_then(d, fake, Path(path.method, target, page, path.ready, path.landed, target),
                   **last)
        return 1 + d.client._attempts
    fake.fail(target, 502, times=1, method="PATCH")
    fake.fail(target, 400, times=1, method="PATCH", code="validation_error", **last)
    return 2


@pytest.mark.parametrize("applied", [True, False], ids=["landed", "not landed"])
@pytest.mark.parametrize("stop", STOPS)
@pytest.mark.parametrize("what", EDITED)
def test_what_someone_edited_by_the_last_answer_leaves_the_outcome_unknown(
        daemon: Daemon, fake: FakeNotion, what: str, stop: str, applied: bool) -> None:
    """Neither what was sent nor what was there before: it tells nothing of the write."""
    page, ready, edit, kept = EDITED[what]
    send = ready(daemon, fake)
    sends = _lost_then_stopped(daemon, fake, page, stop, applied=applied)
    edited: list[object] = []

    def once_stopped() -> None:
        """The edit, after the last request and before the read that follows it."""
        if len(fake.patches()) == sends and not edited:
            edited.append(edit(fake))

    fake.slow("GET", once_stopped)

    answer = send()

    _assert_unknown(daemon, answer)
    assert STOPS[stop] in answer["error"] and "read the page" in answer["error"], answer
    assert "did not land" not in answer["error"], answer
    assert kept(fake)
    assert len(fake.patches()) == sends


@pytest.mark.parametrize("by", ["the look after the lost answer", "the 429 after it"])
def test_an_icon_someone_put_after_a_lost_answer_is_not_written_over(
        daemon: Daemon, fake: FakeNotion, by: str) -> None:
    """The version of the page does not tell of an icon: the icon itself is looked at."""
    target = f"^/v1/pages/{P1}$"
    send = _icon(daemon, fake)

    def put() -> None:
        fake.page(P1)["icon"] = dict(THEIR_ICON)

    first = by == "the look after the lost answer"
    fake.fail(target, 502, times=1, method="PATCH", then=put if first else None)
    if not first:
        fake.fail(target, times=1, method="PATCH", then=put, **RATE)  # type: ignore[arg-type]

    answer = send()

    _assert_unknown(daemon, answer)
    assert "did not land" not in answer["error"], answer
    assert fake.page(P1)["icon"] == THEIR_ICON
    assert len(fake.patches()) == (1 if first else 2)


@pytest.mark.parametrize("stop", STOPS)
def test_one_field_as_sent_and_another_as_it_was_leave_the_outcome_unknown(
        daemon: Daemon, fake: FakeNotion, stop: str) -> None:
    """A write lands whole or not at all: someone put one of its fields back, or wrote
    the other as it would."""
    send = _two_fields(daemon, fake)
    _lost_then_stopped(daemon, fake, P1, stop, then=lambda: rename(fake, P1, "Ours"))

    answer = send()

    _assert_unknown(daemon, answer)
    assert STOPS[stop] in answer["error"], answer
    assert name(fake) == "Ours"
    assert fake.page(P1)["properties"]["Amount"]["number"] != 42


@pytest.mark.parametrize("stop", STOPS)
@pytest.mark.parametrize("what", EDITED)
def test_an_edit_of_another_field_leaves_a_write_that_did_not_land_failed(
        daemon: Daemon, fake: FakeNotion, what: str, stop: str) -> None:
    """What was to be written is as it was: said for what stopped the write."""
    page, ready, _edit, _kept = EDITED[what]
    send = ready(daemon, fake)

    def another() -> None:
        fake.page(page)["properties"]["Done"]["checkbox"] = True

    _lost_then_stopped(daemon, fake, page, stop, then=another)

    answer = send()

    _assert_failed(daemon, answer, "notion_error")
    assert STOPS[stop] in answer["error"], answer
    assert fake.page(page)["properties"]["Done"]["checkbox"] is True


def test_an_icon_as_sent_and_a_field_as_it_was_leave_the_outcome_unknown(
        daemon: Daemon, fake: FakeNotion) -> None:
    """At the look right after the lost answer too: it is not sent again."""
    fake.fail(f"^/v1/pages/{P1}$", 502, times=1, method="PATCH",
              then=lambda: fake.page(P1).update(icon={"type": "emoji", "emoji": "🚀"}))

    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Name": "Ours"}, icon="🚀")

    _assert_unknown(daemon, answer)
    assert len(fake.patches()) == 1
    assert name(fake) != "Ours"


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
    _assert_unknown(daemon, daemon.call(**asked))
    fake._trash_block(FIRST["id"])
    daemon.mark = len(fake.requests)

    answer = daemon.call(**asked)

    assert answer.get("code") == "version_conflict", answer
    assert "read" in answer["error"], answer
    assert _sends(daemon, fake, path) == 0


def test_notion_unavailable_after_a_lost_answer_on_a_page_as_it_was_is_failed(
        daemon: Daemon, fake: FakeNotion) -> None:
    """Once the first answer is lost, every read of the page waits once: the look
    before the PATCH goes again waits each time, and Notion is unavailable to it. The
    page is read once more and is as it was: the write did not land, and it fails by
    what stopped it rather than leaving the outcome unknown."""
    def every_read_waits() -> None:
        for n in range(4 * LOOKS_MAX + 8):
            _pause(fake, f"^/v1/pages/{P1}$", after=n)

    fake.fail(f"/v1/pages/{P1}$", 502, times=1, method="PATCH", then=every_read_waits)

    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Amount": 2})

    assert answer["code"] == "notion_error", answer
    assert "waited" in answer["error"], answer
    assert daemon.writes()[-1]["state"] == "failed"
    assert sum(m == "PATCH" for m, _p, _b, _h in daemon.requests()) == 1


def test_an_answer_lost_twice_on_a_page_as_it_was_says_when_it_did_not_land(
        daemon: Daemon, fake: FakeNotion) -> None:
    """The request may land after the last read: what the refusal says is of that read."""
    fake.fail(f"/v1/pages/{P1}$", 502, times=2, method="PATCH")

    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Amount": 2})

    assert answer["code"] == "notion_error", answer
    assert "the page is as it was, the write did not land when last read" in answer["error"]


@pytest.mark.parametrize("what", PATHS)
def test_a_write_broken_off_and_then_refused_a_connection_is_not_told_as_not_sent(
        daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, what: str) -> None:
    """The first request went whole and may land yet, whatever became of the second. The
    page is read once more, and is as it was; a block is not, so its outcome is unknown."""
    path = PATHS[what]
    send = path.ready(daemon, fake)

    with writes_meet(monkeypatch, "broken", "refused") as met:
        answer = send()

    assert met == ["broken", "refused"]
    if path.target == "^/v1/blocks/":
        _assert_unknown(daemon, answer)
    else:
        _assert_failed(daemon, answer, "notion_error")
        assert "the write did not land when last read" in answer["error"], answer
    said = answer["error"]
    assert "not sent" not in said and "could not be read" not in said, answer
    assert "the answer to the write was lost (network error (ConnectionResetError" in said, answer
    assert "could not be sent again: network error" in said, answer
    assert "Connection refused" in said, answer


def test_a_write_broken_off_that_landed_as_the_second_was_refused_a_connection_is_done(
        daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch) -> None:
    send = PATHS["update_page"].ready(daemon, fake)

    with writes_meet(monkeypatch, "broken", "refused", refusing=lambda: rename(fake, P1, "Ours")):
        answer = send()

    _assert_done(daemon, answer)


def test_a_write_broken_off_then_refused_a_connection_and_not_read_is_unknown(
        daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch) -> None:
    path = PATHS["update_page"]
    send = path.ready(daemon, fake)

    with writes_meet(monkeypatch, "broken", "refused",
                     refusing=lambda: break_reads(daemon, fake, path.read, "fails")):
        answer = send()
    _going_on(daemon, fake)

    _assert_unknown(daemon, answer)
    said = answer["error"]
    assert "could not be read to see whether it landed" in said, answer
    assert "could not be sent again: network error" in said and "not sent" not in said, answer
    assert "did not land" not in said, answer


def test_a_move_whose_answer_was_lost_and_page_is_where_it_was_says_when_it_did_not_land(
        daemon: Daemon, fake: FakeNotion) -> None:
    """The move may land after the read that found the page where it was."""
    fake.fail(f"/v1/pages/{P2}/move$", 503, times=1, method="POST")

    answer = daemon.call(op="move_page", profile="mover", page_id=P2,
                         parent={"collection": "other_db"})

    assert answer["code"] == "notion_error", answer
    assert "the page is where it was: the move did not land when last read; call again" \
        in answer["error"], answer


class _Stub:
    """A client whose requests answer as a test says: no pause, no look of its own."""

    def __init__(self, deletes: list[Exception], blocks: list[dict | Exception]) -> None:
        self.deletes, self.blocks = deletes, blocks
        self.sent: list[str] = []

    def delete_block(self, block_id: str) -> dict:
        self.sent.append(block_id)
        if self.deletes:
            raise self.deletes.pop(0)
        return {"id": block_id, "in_trash": True}

    def get_block(self, block_id: str) -> dict:
        got = self.blocks.pop(0)
        if isinstance(got, Exception):
            raise got
        return got

    def look_before_repeat(self) -> None: ...

    def look_if_paused(self) -> None: ...

    def look_last(self) -> None: ...

    def last_due(self) -> bool:
        return False

    @contextlib.contextmanager
    def before_repeat(self, look: Callable[[], object], *, also: bool = False,
                      since: int | None = None,
                      last: Callable[[], object] | None = None) -> Iterator[None]:
        look()  # a 429 answered: the look before the request goes again
        yield


def test_a_late_look_that_tells_nothing_after_the_last_429_stops_no_request_after() -> None:
    """The answer to a DELETE lost, the block read not in the trash, the DELETE again
    answered 429s to the last, and the read once more fails: the outcome is unknown,
    and that is no stop of a request landed, which would refuse the next one."""
    client = _Stub([WriteUncertain("HTTP 502"), RateLimited(30.0)],
                   [{"in_trash": False}, NotionHTTPError(400, "validation_error")])
    writer = Writer(client, 0)  # type: ignore[arg-type]

    with pytest.raises(Unknown):
        writer.trash("b1")
    writer.trash("b2")

    assert client.sent == ["b1", "b1", "b2"]


def test_a_bug_in_the_look_before_a_repeat_keeps_its_cause() -> None:
    """Logged with its traceback, the stop shows the bug it was made of."""
    def look() -> None:
        raise KeyError("bug of ours")

    with pytest.raises(LookBroke) as caught:
        writes_admin._send(_Stub([], []), dict, look, 0, None,  # type: ignore[arg-type]
                           "the collection")

    assert isinstance(caught.value.__cause__, KeyError), caught.value.__cause__
