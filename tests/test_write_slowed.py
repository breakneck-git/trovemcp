"""A write of a body beside others: the requests to Notion are shared, and each of its
own waits its turn among theirs. The server waits `ANSWER_TIMEOUT_S` for the answer: a
write that cannot be left off half way ends within it, or is refused `busy` before
anything is written, by how slow the read of the body went.

The time is a clock the fake Notion moves by what each request takes. Every id and text
is invented.
"""

from __future__ import annotations

from functools import partial

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import Clock, _append
from test_body import block
from test_delete_blocks import _delete
from test_read_body import _put
from test_replace_body import _replace
from test_update_block import _update

from trove.sync import body_write, writes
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
           first: float = 0.0, times: float = 1.0) -> Clock:
    """Each request takes `times` its price and `more`, the first of all `first` besides."""
    clock = Clock()
    for module in (writes, body_write):
        monkeypatch.setattr(module, "time", clock)
    late = [first]

    def takes(price: float) -> None:
        clock.now += price * times + more + (late.pop() if late else 0.0)

    fake.slow("GET", lambda: takes(GET_COST_S))
    fake.slow("PATCH", lambda: takes(PATCH_COST_S))
    fake.slow("DELETE", lambda: takes(DELETE_COST_S))
    return clock


def _body(daemon: Daemon, fake: FakeNotion, many: int = 121) -> tuple[str, str]:
    """A body of a line and `many` items with one under each, a request for each to read
    it; the id of the line and the version. With 121 an edit of the line takes all one
    call has: a read of 124 requests (two of them for the top level), the page once more, a
    PATCH, and the read of where the page is."""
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


def test_an_edit_of_one_request_more_is_too_large_and_not_busy(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read of 125 requests, the page once more and the PATCH fit in one call by
    themselves, not after the read of where the page is: called again, the edit would be
    refused again."""
    line, version = _body(daemon, fake, 122)
    _timed(monkeypatch, fake)

    answer = _update(daemon, line, "edited", expected_body_version=version)

    assert answer.get("code") == "body_too_large", answer
    assert "call again" not in answer["error"], answer
    assert daemon.sent() == []


def test_an_edit_of_many_bytes_is_priced_as_one(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """On the largest body a short edit goes; a PATCH of over 100 KB takes longer."""
    line, version = _body(daemon, fake)

    answers = [_update(daemon, line, "x" * signs, expected_body_version=version, dry_run=True)
               for signs in (90_000, 110_000)]

    assert answers[0]["ok"] is True, str(answers[0])[:600]
    assert answers[1].get("code") == "body_too_large", str(answers[1])[:600]
    assert daemon.sent() == []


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
    line, version = _body(
        daemon, fake, {"update_block": 100, "append_body": 57, "replace_body": 40}[op])
    _timed(monkeypatch, fake, more=1.5)

    if op == "update_block":
        answer = _update(daemon, line, "edited", expected_body_version=version)
    elif op == "append_body":
        answer = _append(daemon, "x\n", expected_body_version=version)
    else:
        answer = _replace(daemon, "x\n", expected_body_version=version)

    assert answer.get("code") == "busy", answer
    assert "its read of the body took " in answer["error"], answer
    assert "sent again" not in answer["error"], answer  # none was
    assert daemon.sent() == []


def test_the_look_at_the_trash_of_an_empty_body_is_no_slowness_of_its_read(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty body takes a request more to read, whether the page is under one in the trash:
    a body that takes nearly all one call has goes at the pace of three requests, not of two."""
    _put(fake, P1, [])
    version = daemon.read_ok()["body_version"]
    _timed(monkeypatch, fake, times=1.3)

    answer = _replace(daemon, "- a\n  - b\n    - c\n      - d\n" * 14,
                      expected_body_version=version, dry_run=True)

    assert answer["ok"] is True, str(answer)[:600]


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
    line, version = _body(daemon, fake, 88)
    _timed(monkeypatch, fake, first=55)

    answer = _update(daemon, line, "edited", expected_body_version=version)

    assert answer.get("code") == "busy", answer
    assert "on what goes before its read of the body: its turn" in answer["error"], answer
    assert daemon.sent() == []


def _nested(many: int) -> str:
    """Markdown of `many` items with one under each: a request for each to read it."""
    return "".join(f"- a{n}\n  - b{n}\n" for n in range(many))


def wait(clock: Clock, seconds: float) -> None:
    clock.now += seconds


def _limited(monkeypatch: pytest.MonkeyPatch, daemon: Daemon, fake: FakeNotion, clock: Clock,
             pause: int, *, times: int = 1, status: int = 429, path: str = r"/children$",
             method: str = "GET") -> None:
    """The next `times` reads of a list of blocks (of `path`) are answered 429, with `pause` seconds to
    wait, which the client waits on the clock of the test; with another `status` the answer
    asks for no wait and comes after as long."""
    monkeypatch.setattr(daemon.client, "_clock", clock.monotonic)
    monkeypatch.setattr(daemon.client, "_last_sent", None)  # a time of the clock before
    monkeypatch.setattr(daemon.client, "_sleep", partial(wait, clock))
    if status == 429:
        fake.fail(path, status, times, retry_after=str(pause), method=method)
    else:
        fake.fail(path, status, times, method=method, then=lambda: wait(clock, pause))


@pytest.mark.parametrize(("held", "added", "pause"), [
    (0, 85, 30), (0, 70, 60), (38, 38, 30), (30, 55, 30),
])
def test_the_pause_of_a_429_in_the_read_refuses_no_write_that_ends_in_time(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    held: int, added: int, pause: int,
) -> None:
    """The pause is time gone, and says nothing of how long the requests left will take."""
    _line, version = _body(daemon, fake, held)
    clock = _timed(monkeypatch, fake)
    _limited(monkeypatch, daemon, fake, clock, pause)

    answer = _append(daemon, _nested(added), expected_body_version=version)

    assert answer["ok"] is True, answer
    assert 100 < clock.now < ANSWER_TIMEOUT_S - ANSWER_MARGIN_S


def test_two_429s_in_a_short_read_refuse_no_write_either(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The requests answered 429 are no part of the pace: with them two reads would be
    four, at twice their price."""
    _line, version = _body(daemon, fake, 0)
    clock = _timed(monkeypatch, fake)
    _limited(monkeypatch, daemon, fake, clock, 15, times=2)

    answer = _append(daemon, _nested(85), expected_body_version=version)

    assert answer["ok"] is True, answer


def test_a_read_slowed_by_others_is_refused_with_a_429_in_it_too(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """By the pace of the read this write ends in time; by the pace and the pause, not."""
    _line, version = _body(daemon, fake, 30)
    clock = _timed(monkeypatch, fake, more=0.6)
    _limited(monkeypatch, daemon, fake, clock, 30)

    answer = _append(daemon, _nested(55), expected_body_version=version)

    assert answer.get("code") == "busy", answer
    assert "for other calls or the sync send requests to Notion too" in answer["error"], answer
    assert daemon.sent() == []


def test_a_pause_that_leaves_no_time_for_the_write_is_told(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _line, version = _body(daemon, fake, 0)
    clock = _timed(monkeypatch, fake)
    _limited(monkeypatch, daemon, fake, clock, 120)

    answer = _append(daemon, _nested(70), expected_body_version=version)

    assert answer.get("code") == "busy", answer
    assert "121 s went on requests sent again" in answer["error"], answer
    assert "other calls" not in answer["error"], answer
    assert daemon.sent() == []


def test_a_failed_answer_that_leaves_no_time_for_the_write_is_told_as_that(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Notion answered, and asked for no wait: the refusal does not say otherwise."""
    _line, version = _body(daemon, fake, 0)
    clock = _timed(monkeypatch, fake)
    _limited(monkeypatch, daemon, fake, clock, 120, status=503)

    answer = _append(daemon, _nested(70), expected_body_version=version)

    assert answer.get("code") == "busy", answer
    assert ("121 s went on requests sent again, for Notion asked to wait, failed or did not "
            "answer") in answer["error"], answer
    assert daemon.sent() == []


def test_a_pause_before_the_read_of_the_body_does_not_make_a_slow_read_fast(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 429 on the read of where the page is, in the same call: taken off the time of the
    read of the body, its wait would hide how slowly that went."""
    _line, version = _body(daemon, fake, 40)
    clock = _timed(monkeypatch, fake, more=0.8)
    _limited(monkeypatch, daemon, fake, clock, 28, path=rf"/pages/{P1}$")

    answer = _append(daemon, "x\n", expected_body_version=version)

    assert answer.get("code") == "busy", answer
    assert "its read of the body took " in answer["error"], answer
    assert "sent again" not in answer["error"], answer
    assert daemon.sent() == []


@pytest.mark.parametrize(("many", "pause", "landed"), [(60, 5, True), (100, 5, False),
                                                       (0, 148, True), (0, 149, False)])
def test_an_edit_is_sent_again_only_where_it_ends_within_the_wait(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    many: int, pause: int, landed: bool,
) -> None:
    """After a 429 the body is read anew before the PATCH goes again. Where that would end
    past the wait for the answer nothing is sent, not written with nobody to tell."""
    line, version = _body(daemon, fake, many)
    clock = _timed(monkeypatch, fake)
    _limited(monkeypatch, daemon, fake, clock, pause, path=rf"/blocks/{line}$", method="PATCH")

    answer = _update(daemon, line, "edited", expected_body_version=version)

    assert clock.now < ANSWER_TIMEOUT_S
    assert len(fake.block_updates()) == 1 + landed
    assert (fake._children[P1][0]["paragraph"]["rich_text"][0]["plain_text"] == "edited") is landed
    if landed:
        assert answer["ok"] is True, answer
    else:
        assert answer.get("code") == "busy", answer
        assert answer["error"].endswith("nothing was written: call again"), answer
        assert daemon.writes()[-1]["state"] == "failed"


def test_an_edit_does_not_wait_out_a_pause_that_leaves_no_time_for_it(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refused at once, not `busy` once the pause is over: the turn is free for the next."""
    line, version = _body(daemon, fake, 0)
    clock = _timed(monkeypatch, fake)
    _limited(monkeypatch, daemon, fake, clock, 170, path=rf"/blocks/{line}$", method="PATCH")

    answer = _update(daemon, line, "edited", expected_body_version=version)

    assert answer.get("code") == "notion_error", answer
    assert answer["error"].endswith("this call wrote nothing: make it again"), answer
    assert clock.now < 10
    assert len(fake.block_updates()) == 1  # the one the 429 answered
    assert fake._children[P1][0]["paragraph"]["rich_text"][0]["plain_text"] == "line"
    assert daemon.writes()[-1]["state"] == "failed"
    again = _update(daemon, line, "edited", expected_body_version=version)
    assert again["ok"] is True, again


def test_an_edit_is_not_sent_again_where_at_the_pace_of_its_read_it_would_end_too_late(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """63 requests before the edit, each at twice its price. Read anew at the usual price
    the body would leave time for it, at this one not: the edit would land after 180 s."""
    line, version = _body(daemon, fake, 60)
    clock = _timed(monkeypatch, fake, times=2)
    _limited(monkeypatch, daemon, fake, clock, 5, path=rf"/blocks/{line}$", method="PATCH")

    answer = _update(daemon, line, "edited", expected_body_version=version)

    assert answer.get("code") == "busy", answer
    assert len(fake.block_updates()) == 1  # the one the 429 answered
    assert fake._children[P1][0]["paragraph"]["rich_text"][0]["plain_text"] == "line"
    assert daemon.writes()[-1]["state"] == "failed"
    assert clock.now < ANSWER_TIMEOUT_S


def test_an_edit_sent_again_is_reckoned_by_the_price_of_a_patch(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second to either side of the last moment: a DELETE takes 1.65 s less."""
    def edit(first: float) -> tuple[dict, float]:
        line, version = _body(daemon, fake, 60)
        clock = _timed(monkeypatch, fake, first=first)
        _limited(monkeypatch, daemon, fake, clock, 40, path=rf"/blocks/{line}$",
                 method="PATCH")
        return _update(daemon, line, "edited", expected_body_version=version), clock.now

    alone, ends = edit(0)
    assert alone["ok"] is True, alone
    spare = ANSWER_TIMEOUT_S - ANSWER_MARGIN_S - ends

    assert edit(spare - 1)[0]["ok"] is True
    assert edit(spare + 1)[0].get("code") == "busy"


def test_an_edit_never_sent_is_not_said_to_be_sent_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 429 in the read of the body: it is read anew before the edit is sent at all."""
    line, version = _body(daemon, fake, 99)
    clock = _timed(monkeypatch, fake)
    _limited(monkeypatch, daemon, fake, clock, 5)

    answer = _update(daemon, line, "edited", expected_body_version=version)

    assert answer.get("code") == "busy", answer
    assert daemon.sent() == []
    assert "sent again" not in answer["error"], answer
    assert answer["error"].endswith("nothing was written: call again"), answer


def test_a_wait_before_the_read_is_not_taken_for_its_pace(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _line, version = _body(daemon, fake, 0)
    clock = _timed(monkeypatch, fake, first=22)

    answer = _append(daemon, _nested(85), expected_body_version=version)

    assert answer["ok"] is True, answer
    assert clock.now < CALL_SECONDS_MAX + 5


def test_a_revert_that_puts_a_piece_back_is_refused_where_its_read_went_too_slowly(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is one append at the place the piece stood, and trashes nothing."""
    _line, version = _body(daemon, fake, 55)
    added = _append(daemon, "a piece\n", expected_body_version=version)
    assert added["ok"] is True, added
    taken = daemon.revert(added["write_id"])
    assert taken["ok"] is True, taken
    daemon.mark = len(fake.requests)
    _timed(monkeypatch, fake, more=1.0)

    answer = daemon.revert(taken["write_id"])

    assert answer.get("code") == "busy", answer
    assert "its read of the body took " in answer["error"], answer
    assert daemon.sent() == []

    fake.slow("GET", lambda: None)
    again = daemon.revert(taken["write_id"])

    assert again["ok"] is True, again
    assert daemon.sent() == [("PATCH", f"/v1/blocks/{P1}/children")]


def test_one_slow_request_in_a_short_read_refuses_no_write(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two reads, one of them of 30 s, take twenty times their price: the write after
    them is not reckoned to go as slowly."""
    _line, version = _body(daemon, fake, 0)
    clock = _timed(monkeypatch, fake)
    late = [30.0]

    def takes() -> None:
        clock.now += GET_COST_S
        if fake.requests[-1][1].startswith(f"/v1/blocks/{P1}/children") and late:
            clock.now += late.pop()

    fake.slow("GET", takes)

    answer = _append(daemon, _nested(30), expected_body_version=version)

    assert answer["ok"] is True, answer
    assert late == []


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


def test_an_update_out_of_the_seconds_of_its_call_is_told_to_call_again() -> None:
    """It leaves no block for a call again, as a delete does: it says so itself."""
    class Client:
        def last_due(self) -> bool:
            return False

    writer = body_write.Writer(Client(), 1)  # type: ignore[arg-type]
    writer.until = 0.0
    with pytest.raises(body_write.OutOfTime) as of_many:
        writer.repeat_in_time(1.0)
    writer.updated = "a block"
    with pytest.raises(body_write.OutOfTime) as of_one:
        writer.repeat_in_time(1.0)

    assert "call again" not in of_many.value.message
    assert of_one.value.message.endswith("nothing was written: call again")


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
