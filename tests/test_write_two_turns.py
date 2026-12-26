"""The two turns the daemon's writes go in: that of the writes of a body, and that of
the others. A write of a large body takes a minute of requests; the writes of properties,
the comments and the new rows do not wait for it.

A write that changes both a body and more (a trash, a move, a page made under a page)
takes both, the turn of bodies first: one order, so no two writes wait for each other.

Each write is a call over the daemon's real socket, in a thread of its own. What one does
in the middle of another is ordered by holding an answer of the fake Notion, or a turn:
no test depends on how fast a thread runs. Every id, name and value is invented.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from daemon import P1, P2, PROFILES, Daemon, sha, writes_waiting
from fake_notion import FakeNotion
from test_body import block
from test_read_body import _put
from test_write_peer import _with_peer

from trove.notion import WriteTurn
from trove.sync import body_write, writes

BODIES, OTHERS = "bodies", "others"
BOTH = (BODIES, OTHERS)

# Each operation, by the turns it takes, as a request that is refused once they are taken.
TURNS: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(("append_body", "replace_body", "update_block", "delete_blocks"),
                    (BODIES,)),
    **dict.fromkeys(("update_page", "update_page_destructive", "add_comment", "update_schema",
                     "update_schema_destructive", "update_database",
                     "create_view", "update_view", "delete_view"), (OTHERS,)),
    **dict.fromkeys(("apply_template", "apply_template_destructive", "move_page",
                     "trash_page", "restore_page", "create_database", "trash_database",
                     "restore_database"), BOTH),
    # A turn of its own, and that of bodies once the file is uploaded (`test_attach_file`).
    "attach_file": (),
    "list_views": (),  # a read
}
CASES: list[tuple[dict[str, Any], tuple[str, ...]]] = [
    *(({"op": op}, turns) for op, turns in TURNS.items()),
    ({"op": "create_page", "parent": {"collection": "example_db"}}, (OTHERS,)),
    ({"op": "create_page", "parent": {"page_id": P1}}, BOTH),
]
# What a revert of each does, and so the turns it takes.
REVERTS: dict[str, tuple[str, ...]] = {
    "append_body": (BODIES,), "replace_body": (BODIES,), "update_block": (BODIES,),
    "delete_blocks": (BODIES,), "attach_file": (BODIES,),
    "update_page": (OTHERS,), "update_schema": (OTHERS,), "update_database": (OTHERS,),
    "create_view": (OTHERS,), "update_view": (OTHERS,),
    "create_page": BOTH, "trash_page": BOTH, "restore_page": BOTH, "move_page": BOTH,
    "create_database": BOTH, "trash_database": BOTH, "restore_database": BOTH,
    # No revert: refused, whatever it waited for.
    "apply_template": BOTH, "add_comment": BOTH,
}


def _turn(daemon: Daemon, name: str) -> WriteTurn:
    return daemon.client.body_turn if name == BODIES else daemon.client.write_turn


def _free(daemon: Daemon) -> bool:
    """Whether neither turn is held."""
    for name in BOTH:
        if not _turn(daemon, name).acquire(0):
            return False
        _turn(daemon, name).release()
    return True


def _until(true: Callable[[], object], what: str, within: float = 10) -> None:
    deadline = time.monotonic() + within
    while not true():
        assert time.monotonic() < deadline, f"never: {what}"
        time.sleep(0.005)


@contextmanager
def _held_by_another(daemon: Daemon) -> Iterator[None]:
    """Every turn held by another write: a call that waits for one waits past the test."""
    turns = (daemon.client.body_turn, daemon.client.write_turn,
             daemon.service._attachments.turn)
    for turn in turns:
        assert turn.acquire(0, holder="update_page")
    try:
        yield
    finally:
        for turn in turns:
            turn.release()


class Calls:
    """Calls made each in a thread of its own, and their answers by name."""

    def __init__(self, daemon: Daemon) -> None:
        self.answers: dict[str, dict] = {}
        self._daemon = daemon
        self._threads: dict[str, threading.Thread] = {}

    def start(self, name: str, /, **request: Any) -> None:
        def send() -> None:
            self.answers[name] = self._daemon.call(**{"profile": "wide", **request})

        self._threads[name] = threading.Thread(target=send)
        self._threads[name].start()

    def done(self, name: str) -> dict:
        self._threads[name].join(20)
        assert name in self.answers, f"{name} has no answer: it still waits"
        return self.answers[name]

    def waiting(self, name: str) -> bool:
        return self._threads[name].is_alive()


@pytest.fixture
def calls(daemon: Daemon) -> Calls:
    return Calls(daemon)


@pytest.fixture
def held(fake: FakeNotion) -> Iterator[Callable[[str], threading.Event]]:
    """`held(path)`: every answer of Notion to that path waits for the event it gives.
    Set at the end of a test that failed: no call is left to wait."""
    events: list[threading.Event] = []

    def hold(path: str) -> threading.Event:
        events.append(threading.Event())
        fake.hold(path, events[-1])
        return events[-1]

    yield hold
    for event in events:
        event.set()


def _edit(daemon: Daemon, pid: str) -> dict[str, Any]:
    """The request of an update_block of the first block of the body of `pid`."""
    return {"op": "update_block", "page_id": pid, "markdown": "edited",
            "block_id": daemon.fake.block_ids(pid)[0],
            "expected_body_version": daemon.read_ok(pid)["body_version"]}


def _done(daemon: Daemon, pid: str) -> dict[str, Any]:
    """The request of an update_page that checks the box of `pid`."""
    return {"op": "update_page", "page_id": pid, "expected_version": daemon.version(pid),
            "properties": {"Done": True}}


def _reached(daemon: Daemon, method: str, part: str) -> bool:
    return any(m == method and part in path for m, path in daemon.since_mark())


def _states(daemon: Daemon) -> dict[str, str]:
    return {r["op"]: r["state"] for r in daemon.writes()}


# -- which turn each write takes ---------------------------------------------------


def test_every_operation_is_told_its_turns_here() -> None:
    assert {c["op"] for c, _ in CASES} == set(writes.KEYS) - {"revert"}


@pytest.mark.parametrize("taken", BOTH)
@pytest.mark.parametrize(("request_", "turns"), CASES, ids=lambda v: str(v)[:60])
def test_a_write_waits_for_the_turns_it_takes_and_no_other(
    daemon: Daemon, request_: dict, turns: tuple[str, ...], taken: str
) -> None:
    daemon.service._write_wait_s = 0.01
    assert _turn(daemon, taken).acquire(0, holder="a test")
    try:
        answer = daemon.call(profile="wide", **request_)
    finally:
        _turn(daemon, taken).release()

    assert (answer.get("code") == "busy") is (taken in turns), answer
    assert _free(daemon)


@pytest.mark.parametrize("taken", BOTH)
@pytest.mark.parametrize("op", REVERTS)
def test_a_revert_waits_for_the_turns_of_what_it_does(
    daemon: Daemon, op: str, taken: str
) -> None:
    with daemon.conn:
        write_id = daemon.conn.execute(
            "INSERT INTO writes(created_at, op, state, target_kind) "
            "VALUES ('2026-10-01T00:00:00.000Z', ?, 'refused', 'page')", (op,)).lastrowid
        again = daemon.conn.execute(  # the revert of it, to be reverted in its turn
            "INSERT INTO writes(created_at, op, state, target_kind, reverts) "
            "VALUES ('2026-10-01T00:00:00.000Z', 'revert', 'refused', 'page', ?)",
            (write_id,)).lastrowid
    daemon.service._write_wait_s = 0.01
    assert _turn(daemon, taken).acquire(0, holder="a test")
    try:
        answers = [daemon.revert(n, profile="wide") for n in (write_id, again) if n]
    finally:
        _turn(daemon, taken).release()

    # A view deleted does not come back: the revert of that is refused, as one with none.
    again_turns = BOTH if op in ("create_view", "attach_file") else REVERTS[op]
    assert [a["code"] == "busy" for a in answers] == [
        taken in REVERTS[op], taken in again_turns], answers


@pytest.mark.parametrize("write_id", [None, "7", True, 0, 999, 2**70])
def test_a_revert_of_no_row_is_answered_and_leaves_both_turns_free(
    daemon: Daemon, write_id: object
) -> None:
    answer = daemon.call(op="revert", profile="wide", write_id=write_id)

    assert answer["ok"] is False and answer["code"] in ("invalid_value", "internal_error"), answer
    assert _free(daemon)


# -- a write of a body and the others -------------------------------------------------


@pytest.mark.parametrize("pid", [P1, P2])
def test_a_write_of_properties_goes_while_a_block_of_a_large_body_is_written(
    daemon: Daemon, fake: FakeNotion, calls: Calls, held: Callable[[str], threading.Event],
    pid: str
) -> None:
    """Of another page, and of the same one: both land, each in its row and the page's
    fresh properties in the database."""
    _put(fake, P1, [block("paragraph", "kept")])
    edit = _edit(daemon, P1)
    daemon.mark = len(fake.requests)
    body_read = held(f"/v1/blocks/{P1}/children$")
    calls.start("body", **edit)
    _until(lambda: _reached(daemon, "GET", f"/v1/blocks/{P1}/children"), "the body is read")

    calls.start("properties", **_done(daemon, pid))
    calls.start("comment", op="add_comment", page_id=pid, text="Seen")
    calls.start("row", op="create_page", parent={"collection": "example_db"},
                properties={"Name": "New"}, body="Its text")
    others = [calls.done(name) for name in ("properties", "comment", "row")]
    assert calls.waiting("body")
    body_read.set()

    assert [a["ok"] for a in [*others, calls.done("body")]] == [True] * 4, calls.answers
    assert _states(daemon) == dict.fromkeys(
        ("update_block", "update_page", "add_comment", "create_page"), "done")
    assert daemon.props(pid)["edon"]["checkbox"] is True
    assert daemon.read_ok(P1)["markdown"] == "edited\n"


def test_a_revert_of_an_append_and_a_write_of_the_properties_of_its_page_both_land(
    daemon: Daemon, fake: FakeNotion, calls: Calls, held: Callable[[str], threading.Event]
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    before = daemon.read_ok(P1)
    appended = daemon.call(op="append_body", profile="wide", page_id=P1, markdown="more",
                           expected_body_version=before["body_version"])
    made = fake.block_ids(P1)[-1]
    trashed = held(f"/v1/blocks/{made}$")
    calls.start("revert", op="revert", write_id=appended["write_id"])
    _until(lambda: _reached(daemon, "DELETE", made), "the block is sent to the trash")

    calls.start("properties", **_done(daemon, P1))
    assert calls.done("properties")["ok"] is True, calls.answers
    assert calls.waiting("revert")
    trashed.set()

    assert calls.done("revert")["ok"] is True, calls.answers
    assert daemon.read_ok(P1)["body_version"] == before["body_version"]
    assert daemon.props(P1)["edon"]["checkbox"] is True
    first, revert, properties = daemon.writes()
    assert [r["state"] for r in (first, revert, properties)] == ["done"] * 3
    assert first["reverted_by"] == revert["id"]


def test_two_writes_of_bodies_go_one_after_the_other(
    daemon: Daemon, fake: FakeNotion, calls: Calls, held: Callable[[str], threading.Event]
) -> None:
    for pid in (P1, P2):
        _put(fake, pid, [block("paragraph", "kept")])
    first, second = _edit(daemon, P1), _edit(daemon, P2)
    daemon.mark = len(fake.requests)
    read = held(f"/v1/blocks/{P1}/children$")
    calls.start("first", **first)
    _until(lambda: _reached(daemon, "GET", P1), "the first is under way")
    calls.start("second", **second)
    _until(lambda: writes_waiting(_turn(daemon, BODIES)) == 1, "the second waits")

    assert not _reached(daemon, "GET", P2)
    read.set()

    assert calls.done("first")["ok"] and calls.done("second")["ok"], calls.answers


def test_a_trash_of_a_page_waits_for_the_write_of_its_body_and_keeps_no_other_waiting(
    daemon: Daemon, fake: FakeNotion, calls: Calls, held: Callable[[str], threading.Event]
) -> None:
    """It waits for the turn of bodies with the other one free: a write of properties
    goes past both."""
    _put(fake, P1, [block("paragraph", "kept")])
    replace = {"op": "replace_body", "page_id": P1, "markdown": "new",
               "expected_body_version": daemon.read_ok(P1)["body_version"]}
    daemon.mark = len(fake.requests)
    read = held(f"/v1/blocks/{P1}/children$")
    calls.start("replace", **replace)
    _until(lambda: _reached(daemon, "GET", f"/v1/blocks/{P1}/children"), "the body is read")
    calls.start("trash", op="trash_page", page_id=P1)
    _until(lambda: writes_waiting(_turn(daemon, BODIES)) == 1, "the trash waits")

    calls.start("properties", **_done(daemon, P2))
    assert calls.done("properties")["ok"] is True, calls.answers
    assert not any(path.endswith(P1) for path, _body in fake.patches())
    read.set()

    assert calls.done("replace")["ok"] and calls.done("trash")["ok"], calls.answers
    assert fake.page(P1)["in_trash"] is True
    assert _states(daemon) == dict.fromkeys(("replace_body", "trash_page", "update_page"), "done")


def test_an_append_a_move_and_a_write_of_properties_at_once_all_land(
    daemon: Daemon, fake: FakeNotion, calls: Calls, held: Callable[[str], threading.Event]
) -> None:
    """The move, which takes both turns, comes while each of the others holds one."""
    daemon.profiles_path.write_text(
        PROFILES + '\n[profiles.mover]\nadmin = ["example_db", "other_db"]\n')
    _put(fake, P1, [block("paragraph", "kept")])
    append = {"op": "append_body", "page_id": P1, "markdown": "more",
              "expected_body_version": daemon.read_ok(P1)["body_version"]}
    done = _done(daemon, P1)
    daemon.mark = len(fake.requests)
    body = held(f"/v1/blocks/{P1}/children$")
    calls.start("append", **append)
    _until(lambda: _reached(daemon, "GET", f"/v1/blocks/{P1}/children"), "the body is read")
    page = held(f"/v1/pages/{P1}$")
    calls.start("properties", **done)
    _until(lambda: _turn(daemon, OTHERS).holder, "the write of properties has its turn")
    calls.start("move", op="move_page", profile="mover", page_id=P2,
                parent={"collection": "other_db"},
                missing_properties="omit")
    _until(lambda: writes_waiting(_turn(daemon, BODIES)) == 1, "the move waits")

    body.set()
    page.set()

    answers = [calls.done(name) for name in ("append", "properties", "move")]
    assert [a["ok"] for a in answers] == [True] * 3, answers
    assert set(_states(daemon).values()) == {"done"}
    assert _free(daemon)


def test_writes_of_every_kind_at_once_all_end(
    daemon: Daemon, fake: FakeNotion, calls: Calls
) -> None:
    """No two wait for each other: those that take both turns, among those of each."""
    for pid in (P1, P2):
        _put(fake, pid, [block("paragraph", "kept")])
    for n in range(6):
        calls.start(f"trash {n}", op="trash_page" if n % 2 else "restore_page", page_id=P2)
        calls.start(f"body {n}", op="append_body", page_id=P1, markdown=f"n {n}",
                    expected_body_version="another")
        calls.start(f"properties {n}", op="update_page", page_id=P1,
                    expected_version="another", properties={"Done": True})

    codes = {calls.done(f"{kind} {n}").get("code") for n in range(6)
             for kind in ("body", "properties")}
    for n in range(6):
        calls.done(f"trash {n}")

    assert codes == {"version_conflict"}
    assert _free(daemon)
    assert not [r for r in daemon.writes() if r["state"] == "pending"]


# -- how long a write waits, and what it is told ---------------------------------------


def test_a_write_refused_busy_names_the_operation_it_waited_for(
    daemon: Daemon, fake: FakeNotion, calls: Calls, held: Callable[[str], threading.Event]
) -> None:
    for pid in (P1, P2):
        _put(fake, pid, [block("paragraph", "kept")])
    first, second = _edit(daemon, P1), _edit(daemon, P2)
    daemon.mark = len(fake.requests)
    read = held(f"/v1/blocks/{P1}/children$")
    calls.start("first", **first)
    _until(lambda: _reached(daemon, "GET", P1), "the first is under way")
    daemon.service._write_wait_s = 0.05

    answer = daemon.call(profile="wide", **second)
    read.set()

    assert answer["error"] == ("busy: waited 0.05 s for the writes before it, the last of "
                               "them update_block; nothing was written: call again"), answer
    assert calls.done("first")["ok"] is True, calls.answers


OWNER = '[profiles.owner]\nadmin = ["*"]\n'


def test_the_views_are_listed_while_a_write_of_each_kind_is_under_way(
    daemon: Daemon, calls: Calls
) -> None:
    daemon.profiles_path.write_text(OWNER)
    with _held_by_another(daemon):
        calls.start("views", op="list_views", profile="owner", collection="example_db")
        answer = calls.done("views")

    assert answer["ok"] is True and answer["views"], answer


def test_a_list_of_views_under_way_holds_up_no_write(
    daemon: Daemon, calls: Calls, held: Callable[[str], threading.Event]
) -> None:
    daemon.service._write_wait_s = 0.05
    daemon.profiles_path.write_text(OWNER)
    asked = _done(daemon, P1) | {"profile": "owner"}
    daemon.mark = len(daemon.fake.requests)
    listed = held("/v1/views")
    calls.start("views", op="list_views", profile="owner", collection="example_db")
    _until(lambda: _reached(daemon, "GET", "/v1/views"), "the views are asked for")

    calls.start("write", **asked)
    answer = calls.done("write")
    still = calls.waiting("views")
    listed.set()

    assert answer["ok"] is True and still, answer
    assert calls.done("views")["ok"] is True, calls.answers


@pytest.mark.parametrize("asked", [
    {"page_id": P1, "properties": {}},
    {"op": "append_body", "page_id": P1, "markdown": "text"},
    {"op": "attach_file", "page_id": P1, "name": "q3.pdf", "size": 3, "sha256": "0" * 64},
    {"op": "list_views", "collection": "example_db"},
], ids=["write", "body", "file", "list_views"])
def test_an_account_that_may_not_write_is_forbidden_while_the_line_is_held(
    daemon: Daemon, calls: Calls, monkeypatch: pytest.MonkeyPatch, asked: dict[str, Any]
) -> None:
    """It waits for no turn, nor is its body parsed or its file asked for: the answer would
    be the same."""
    parsed: list[str] = []
    ahead = body_write.parsed_ahead

    def told(op: str, args: dict) -> Callable[[str], Any]:
        parsed.append(op)
        return ahead(op, args)

    monkeypatch.setattr(body_write, "parsed_ahead", told)
    _with_peer(daemon, lambda _sock: 4242)
    with _held_by_another(daemon):
        calls.start("asked", profile="editor", **asked)
        answer = calls.done("asked")

    assert answer["code"] == "forbidden", answer
    assert [(r["state"], r["reason"], r["peer_uid"]) for r in daemon.writes()] == (
        [] if asked.get("op") == "list_views" else [("refused", "forbidden", 4242)])
    assert daemon.since_mark() == [] and parsed == []


def test_a_broken_profile_file_is_config_invalid_while_the_line_is_held(
    daemon: Daemon, calls: Calls
) -> None:
    daemon.profiles_path.write_text("[profiles.editor\n")
    with _held_by_another(daemon):
        calls.start("asked", profile="editor", page_id=P1, properties={})
        answer = calls.done("asked")

    assert answer["code"] == "config_invalid", answer
    (row,) = daemon.writes()
    assert (row["state"], row["reason"]) == ("refused", "config_invalid")
    assert row["profiles_sha"] == sha(daemon.profiles_path)


@pytest.mark.parametrize(("now", "code", "said"), [
    ('[profiles.wide]\nwrite = ["*"]\n', "config_invalid", "'editor'"),
    ('[profiles.editor]\nwrite = ["other_db"]\n', "forbidden", "example_db"),
], ids=["the profile", "the right"])
def test_what_is_taken_away_while_the_write_waits_refuses_it(
    daemon: Daemon, calls: Calls, now: str, code: str, said: str
) -> None:
    turn = _turn(daemon, OTHERS)
    asked = _done(daemon, P1)
    daemon.mark = len(daemon.fake.requests)
    with _held_by_another(daemon):
        calls.start("asked", **{**asked, "profile": "editor"})
        _until(lambda: writes_waiting(turn) == 1, "the call waits")
        daemon.profiles_path.write_text(now)
    answer = calls.done("asked")

    assert answer["code"] == code and said in answer["error"], answer
    assert daemon.sent() == []
    (row,) = daemon.writes()
    assert (row["state"], row["reason"]) == ("refused", code)
    assert row["profiles_sha"] == sha(daemon.profiles_path)


def test_a_write_kept_waiting_by_two_in_a_row_does_not_lay_the_whole_wait_on_the_last(
    daemon: Daemon, calls: Calls
) -> None:
    turn = _turn(daemon, BODIES)
    daemon.service._write_wait_s = 0.5
    assert turn.acquire(0, holder="update_block")
    calls.start("late", op="append_body", profile="wide", page_id=P1, markdown="x")
    _until(lambda: writes_waiting(turn) == 1, "the call waits")
    with turn._changed:  # the call that waits cannot come between the two
        turn.release()
        assert turn.acquire(0, holder="replace_body")
    try:
        answer = calls.done("late")
    finally:
        turn.release()

    assert answer["error"] == ("busy: waited 0.5 s for the writes before it, the last of "
                               "them replace_body; nothing was written: call again"), answer


def test_a_write_refused_at_its_second_turn_gives_back_the_first_and_names_who_held_it(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first is free before the refusal is written, not once the call is over: as the
    profile file is read the second time, the first being before the turns."""
    free: list[bool] = []
    load = daemon.service._profiles.load

    def loaded() -> Any:
        free.append(_turn(daemon, BODIES).acquire(0))
        _turn(daemon, BODIES).release()
        return load()

    monkeypatch.setattr(daemon.service._profiles, "load", loaded)
    daemon.service._write_wait_s = 0.01
    assert _turn(daemon, OTHERS).acquire(0, holder="a test")
    try:
        answer = daemon.call(op="trash_page", profile="wide", page_id=P1)
    finally:
        _turn(daemon, OTHERS).release()

    assert answer["code"] == "busy" and "the last of them a test;" in answer["error"], answer
    assert free == [True, True]


def test_a_write_that_takes_both_turns_waits_for_them_together_no_longer_than_for_one(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Clock:
        now = 0.0

        def monotonic(self) -> float:
            return self.now

        def thread_time(self) -> float:
            return self.now

    clock = Clock()
    monkeypatch.setattr(writes, "time", clock)
    waited: list[tuple[str, float]] = []

    def slow(name: str) -> None:
        acquire = _turn(daemon, name).acquire

        def acquired(timeout: float, holder: str | None = None) -> bool:
            waited.append((name, timeout))
            clock.now += 40
            return acquire(timeout, holder)

        monkeypatch.setattr(_turn(daemon, name), "acquire", acquired)

    slow(BODIES)
    slow(OTHERS)
    daemon.call(op="trash_page", profile="wide", page_id="no page")

    assert waited == [(BODIES, 60.0), (OTHERS, 20.0)]


# -- a write that breaks, and a stop ---------------------------------------------------


@pytest.mark.parametrize("op", ["update_page", "append_body", "trash_page"])
def test_a_call_that_breaks_before_its_row_leaves_both_turns_free(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    def broken() -> None:
        raise RuntimeError("synthetic")

    monkeypatch.setattr(daemon.service._profiles, "load", broken)

    answer = daemon.service.handle({"op": op, "profile": "wide", "page_id": P1}, None)

    assert answer["code"] == "internal_error", answer
    assert "nothing was written" in answer["error"]
    assert _free(daemon)


def test_a_revert_whose_row_cannot_be_read_is_journaled_as_any_write_that_breaks(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Which turns it takes is told by that row, before the call has one of its own: the
    failure is met again within the call, and answered and journaled there."""
    with daemon.conn:
        write_id = daemon.conn.execute(
            "INSERT INTO writes(created_at, op, state, target_kind, target_id) "
            "VALUES ('2026-10-01T00:00:00.000Z', 'update_page', 'done', 'page', ?)",
            (P1,)).lastrowid
    assert write_id is not None

    def broken(row: object) -> str:
        raise RuntimeError("synthetic")

    monkeypatch.setattr(daemon.service._page_reverts, "_done_op", broken)

    answer = daemon.revert(write_id, profile="wide")

    assert answer["code"] == "internal_error", answer
    assert "nothing was written" in answer["error"]
    row = daemon.conn.execute("SELECT op, state FROM writes ORDER BY id DESC LIMIT 1").fetchone()
    assert tuple(row) == ("revert", "failed")
    assert _free(daemon)


@pytest.mark.parametrize("parent", [None, 7])
def test_a_page_made_under_no_parent_is_refused_with_a_code(
    daemon: Daemon, parent: object
) -> None:
    answer = daemon.call(op="create_page", profile="wide", parent=parent, properties={})

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    row = daemon.conn.execute("SELECT op, state FROM writes ORDER BY id DESC LIMIT 1").fetchone()
    assert tuple(row) == ("create_page", "refused")
    assert _free(daemon)


def test_a_write_that_breaks_unsent_is_told_so_though_another_write_was_sent_meanwhile(
    daemon: Daemon, fake: FakeNotion, calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What went is counted for each write: the request of the other is none of its."""
    _put(fake, P1, [block("paragraph", "kept")])
    edit = _edit(daemon, P1)
    begun, broken = threading.Event(), threading.Event()

    def breaks(*_args: object, **_kwargs: object) -> None:
        begun.set()
        broken.wait(20)
        raise RuntimeError("synthetic")

    monkeypatch.setattr(body_write, "read_before", breaks)
    calls.start("body", **edit)
    try:
        assert begun.wait(10)
        assert daemon.call(profile="wide", **_done(daemon, P2))["ok"] is True
    finally:
        broken.set()

    answer = calls.done("body")
    assert answer["code"] == "internal_error" and "nothing was written" in answer["error"], answer
    row = next(r for r in daemon.writes() if r["op"] == "update_block")
    assert (row["state"], row["reason"]) == ("failed", "RuntimeError")


def test_a_stop_in_the_middle_of_two_writes_ends_both_and_leaves_no_row_pending(
    short_dir: Path, fake: FakeNotion, held: Callable[[str], threading.Event]
) -> None:
    stop = threading.Event()
    daemon = Daemon(short_dir, fake)
    daemon.client._stop = stop
    calls = Calls(daemon)
    _put(fake, P1, [block("paragraph", "kept")])
    edit = _edit(daemon, P1)
    sent = [held(f"/v1/blocks/{edit['block_id']}$"), held(f"/v1/pages/{P2}$")]
    calls.start("body", **edit)
    _until(lambda: _reached(daemon, "PATCH", edit["block_id"]), "the block is written")
    calls.start("properties", **_done(daemon, P2))
    _until(lambda: _reached(daemon, "GET", f"/v1/pages/{P2}"), "the page is read")
    calls.start("waits", **edit)
    _until(lambda: writes_waiting(_turn(daemon, BODIES)) == 1, "a third waits")

    stop.set()
    for event in sent:
        event.set()
    daemon.server.close()  # waits for the calls under way

    try:
        for name in ("body", "properties", "waits"):
            assert calls.done(name)["ok"] is False or name == "body", calls.answers
        rows = {r["id"]: r["state"] for r in daemon.writes()}
        assert len(rows) == 3 and "pending" not in rows.values(), rows
        assert _free(daemon)
    finally:
        daemon.conn.close()
