"""A write of a body beside others: the requests to Notion are shared, and each of its
own waits its turn among theirs. The server waits `ANSWER_TIMEOUT_S` for the answer: a
write that cannot be left off half way ends within it, or is refused `busy` before
anything is written, by how slow the read of the body went.

The time is a clock the fake Notion moves by what each request takes. Every id and text
is invented.
"""

from __future__ import annotations

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import Clock, _append
from test_body import block
from test_delete_blocks import _delete
from test_read_body import _put
from test_replace_body import _replace
from test_update_block import _update

from trove.sync import body_revert, body_write, writes
from trove.write_protocol import (
    ANSWER_MARGIN_S,
    ANSWER_TIMEOUT_S,
    CALL_SECONDS_MAX,
    DELETE_COST_S,
    GET_COST_S,
    PATCH_COST_S,
    past_answer,
)

# What a request waits more for when a second one goes with no pause: one interval of
# three requests a second.
BESIDE = 1 / 3


def _timed(monkeypatch: pytest.MonkeyPatch, fake: FakeNotion, *, more: float = 0.0,
           first: float = 0.0) -> Clock:
    """Each request takes its price and `more`, the first of all `first` besides."""
    clock = Clock()
    for module in (writes, body_write, body_revert):
        monkeypatch.setattr(module, "time", clock)
    late = [first]

    def takes(price: float) -> None:
        clock.now += price + more + (late.pop() if late else 0.0)

    fake.slow("GET", lambda: takes(GET_COST_S))
    fake.slow("PATCH", lambda: takes(PATCH_COST_S))
    fake.slow("DELETE", lambda: takes(DELETE_COST_S))
    return clock


def _body(daemon: Daemon, fake: FakeNotion, many: int = 60) -> tuple[str, str]:
    """A body of a line and `many` items with one under each, a request for each to read
    it; the id of the line and the version. With 60 an edit of the line takes all one
    call has: two reads of 62 requests and a PATCH."""
    line = block("paragraph", "line")
    _put(fake, P1, [line, *(
        block("bulleted_list_item", f"a{n}", children=[block("paragraph", f"b{n}")])
        for n in range(many))])
    version = daemon.read_ok()["body_version"]
    daemon.mark = len(fake.requests)
    return line["id"], version


def test_the_largest_edit_passes_alone(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    line, version = _body(daemon, fake)
    clock = _timed(monkeypatch, fake)

    answer = _update(daemon, line, "edited", expected_body_version=version)

    assert answer["ok"] is True, answer
    assert CALL_SECONDS_MAX - 5 < clock.now < CALL_SECONDS_MAX + 5


def test_the_largest_edit_beside_a_write_with_no_pause_answers_in_time(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    line, version = _body(daemon, fake)
    clock = _timed(monkeypatch, fake, more=BESIDE)

    answer = _update(daemon, line, "edited", expected_body_version=version)

    assert answer["ok"] is True, answer
    assert 120 < clock.now < ANSWER_TIMEOUT_S


@pytest.mark.parametrize("op", ["update_block", "append_body", "replace_body"])
def test_a_write_whose_read_went_too_slowly_is_refused_before_it_begins(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    line, version = _body(daemon, fake, 40 if op == "replace_body" else 57)
    _timed(monkeypatch, fake, more=1.5)

    if op == "update_block":
        answer = _update(daemon, line, "edited", expected_body_version=version)
    elif op == "append_body":
        answer = _append(daemon, "x\n", expected_body_version=version)
    else:
        answer = _replace(daemon, "x\n", expected_body_version=version)

    assert answer.get("code") == "busy", answer
    assert "its read of the body took " in answer["error"], answer
    assert daemon.sent() == []


def test_a_revert_that_writes_the_body_before_is_refused_where_its_read_went_too_slowly(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(fake, P1, [block("paragraph", "before")])
    done = _replace(daemon, "".join(f"- a{n}\n  - b{n}\n" for n in range(60)))
    assert done["ok"] is True, done
    daemon.mark = len(fake.requests)
    _timed(monkeypatch, fake, more=1.9)

    answer = daemon.revert(done["write_id"])

    assert answer.get("code") == "busy", answer
    assert daemon.sent() == []


def test_a_wait_and_a_price_past_one_call_are_busy_however_fast_the_read(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """55 s before the read and 70 s of requests end within the wait for the answer, but
    not within that of a server of a version before, 120 s."""
    line, version = _body(daemon, fake, 42)
    _timed(monkeypatch, fake, first=55)

    answer = _update(daemon, line, "edited", expected_body_version=version)

    assert answer.get("code") == "busy", answer
    assert "waiting for its turn" in answer["error"], answer
    assert daemon.sent() == []


def test_a_pause_in_a_short_read_refuses_no_write(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two reads with the 30 s of a 429 in them take twenty times their price: the write
    after them is not reckoned to go as slowly."""
    _put(fake, P1, [block("paragraph", "kept")])
    version = daemon.read_ok()["body_version"]
    clock = _timed(monkeypatch, fake)
    pause = [30.0]

    def takes() -> None:
        clock.now += GET_COST_S
        if fake.requests[-1][1] == f"/v1/blocks/{P1}" and pause:
            clock.now += pause.pop()

    fake.slow("GET", takes)

    answer = _append(daemon, "".join(f"- a{n}\n  - b{n}\n" for n in range(30)),
                     expected_body_version=version)

    assert answer["ok"] is True, answer
    assert pause == []


def test_a_delete_beside_others_leaves_what_the_call_does_not_hold(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It stops by the clock, so it is not refused for a slow read, however slow."""
    blocks = [block("paragraph", f"p{n}") for n in range(100)]
    _put(fake, P1, blocks)
    version = daemon.read_ok()["body_version"]
    clock = _timed(monkeypatch, fake, more=1.0)

    answer = _delete(daemon, [b["id"] for b in blocks], expected_body_version=version)

    assert answer["ok"] is True, answer
    assert answer["trashed"] > 0 and answer["left"], answer
    assert answer["trashed"] + len(answer["left"]) == 100
    assert clock.now < CALL_SECONDS_MAX + 5


@pytest.mark.parametrize(("spent", "left", "slowed", "past"), [
    (100, 60, 0.5, False),  # a read faster than its price makes nothing faster
    (100, 60.1, 0.5, True),
    (100, 40, 1.5, False),
    (100, 40.1, 1.5, True),
    (100, 30, 2, False),
    (100, 30, 40, False),  # one of many times its price, no more than twice as slow
    (100, 30.1, 40, True),
])
def test_the_bound_of_a_write_that_ends_within_the_wait(
    spent: float, left: float, slowed: float, past: bool
) -> None:
    assert ANSWER_TIMEOUT_S - ANSWER_MARGIN_S == 160
    assert past_answer(spent, left, slowed) is past


def test_the_budget_of_a_call_fits_the_wait_of_a_server_before() -> None:
    """One of a version before waits 120 s, and may ask a daemon of this one."""
    assert CALL_SECONDS_MAX + ANSWER_MARGIN_S == 120
