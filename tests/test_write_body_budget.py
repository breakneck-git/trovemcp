"""What a write of a body is reckoned to take before it begins, against the requests it
sends: the children of a block the call made are found by reads of their own, and those
count too. A write that goes past the call is refused before anything is written.

Every id and text is invented.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import _append, journaled_revert, priced
from test_body import block
from test_delete_blocks_own_content import _own
from test_read_body import _put

from trove import body, write_protocol
from trove.sync import body_read, body_write, write_place
from trove.write_base import Refused


def _chains(many: int, *, levels: int = 4) -> str:
    """Lists nested `levels` deep: the last level goes by a request of its own."""
    return "".join("  " * level + f"- c{n} l{level}\n"
                   for n in range(many) for level in range(levels))


def _write(d: Daemon, op: str, markdown: str) -> dict:
    version = d.read_ok()["body_version"]
    d.mark = len(d.fake.requests)
    return d.call(op=op, profile="wide", page_id=P1, markdown=markdown,
                  expected_body_version=version)


def _of_the_body(d: Daemon) -> list[str]:
    """The methods of the requests of the call from its read of the body on: with them the page,
    read once more right before the first that writes."""
    asked = d.since_mark()
    first = next(n for n, (_m, path) in enumerate(asked) if path.startswith("/v1/blocks/"))
    return [m for m, _p in asked[first:]]


def _priced(d: Daemon) -> tuple[int, float]:
    """The requests of the body the call sent, and what they take at their prices."""
    methods = _of_the_body(d)
    return len(methods), write_protocol.call_seconds(
        methods.count("GET"), methods.count("PATCH"), methods.count("DELETE"))


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_a_body_whose_reads_of_new_blocks_pass_the_call_is_refused_before_it_begins(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])

    answer = _write(daemon, op, _chains(19))

    assert answer.get("code") == "body_too_large", (answer, _priced(daemon))
    assert "nothing was written" in answer["error"], answer
    assert fake.appends() == [] and fake.deletes() == []


# Nested deeper, with two blocks written under one parent, and with more than one
# request carries side by side.
SHAPES = {
    "4 levels": _chains(3),
    "8 levels": _chains(2, levels=8),
    "one parent": "- a\n  - b\n    - c\n      - d\n    - e\n      - f\n",
    "wide": "- a\n" + "".join(f"  - b{n}\n" for n in range(130)),
    "wide below": "- a\n  - b\n" + "".join(f"    - c{n}\n" for n in range(130)),
    "flat": "a\n\nb\n",
    # Longer than one request holds: 60 items of three long ones, and one item of 90 of two.
    "long": "".join(f"- a{n}\n" + f"  - {'x' * 3000}\n" * 3 for n in range(60)),
    "long below": "- a\n" + "".join(f"  - b{n}\n" + f"    - {'x' * 3000}\n" * 2
                                     for n in range(90)),
}


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
@pytest.mark.parametrize("shape", SHAPES)
def test_the_requests_reckoned_are_those_sent(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, shape: str
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    done = _write(daemon, op, SHAPES[shape])
    assert done["ok"] is True, done
    requests, seconds = _priced(daemon)
    _put(fake, P1, [block("paragraph", "kept")])
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", seconds - 0.01)

    answer = _write(daemon, op, SHAPES[shape])

    assert answer.get("code") == "body_too_large", answer
    assert f" takes {requests} requests to Notion, " in answer["error"], answer


# -- the piece an append past one call is told to make ---------------------------------

DEEP = "- {0}\n\n  - {0}1\n\n    - {0}2\n\n      - {0}3\n"


def test_pieces_that_take_the_same_reads_are_each_weighed_by_their_appends(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two items of five blocks, five reads each. The first, four deep, goes in
    two appends and two reads that find the block to write under (12 requests
    with the reads before); the second, three deep, in one append (9). The second
    is asked though it reads as the first does."""
    _put(fake, P1, [block("paragraph", "kept")])
    version = daemon.read_ok()["body_version"]
    priced(monkeypatch, 10)
    deep = DEEP.format("a") + "\n  - a4\n"
    wide = "- b\n\n  - b1\n\n    - b11\n\n  - b2\n\n    - b21\n"

    answer = _append(daemon, deep + wide, expected_body_version=version)

    assert answer["code"] == "body_too_large", answer
    assert answer["error"].endswith(
        "nothing was written: append less in one call, a smaller piece of it still fits"
    ), answer
    assert _append(daemon, deep, expected_body_version=version)["code"] == "body_too_large"
    assert _append(daemon, wide, expected_body_version=version)["ok"] is True


def test_a_piece_is_weighed_with_the_reads_that_find_the_blocks_to_write_under(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two items four deep: each alone takes 12 requests, two of them the reads
    that find the block to write under. A call of 10 holds neither, and the
    refusal does not say that a smaller piece still fits."""
    _put(fake, P1, [block("paragraph", "kept")])
    version = daemon.read_ok()["body_version"]
    priced(monkeypatch, 10)

    answer = _append(daemon, DEEP.format("a") + DEEP.format("b"), expected_body_version=version)

    assert answer["code"] == "body_too_large", answer
    assert answer["error"].endswith(
        "nothing was written: append_body refuses even the smallest piece of this markdown, "
        "one block of the top level with all under it: add it to the body by hand in Notion"
    ), answer
    for item in "ab":
        alone = _append(daemon, DEEP.format(item), expected_body_version=version)
        assert alone["code"] == "body_too_large", alone
    assert fake.appends() == []


# -- a call that a wait took the time of, and one that never has it ----------------------


def _asked(d: Daemon, what: str) -> Callable[[], dict]:
    """The page made ready for `what`; the call of it. The block a delete takes is the first,
    which no revert brings back to its place: the time of a revert is not in its way. The delete
    that is reverted takes the last."""
    line, last = block("paragraph", "line"), block("paragraph", "last")
    _put(d.fake, P1, [line, last])
    version = d.read_ok()["body_version"]
    base = {"profile": "wide", "page_id": P1, "expected_body_version": version}
    calls: dict[str, Callable[[], dict]] = {
        "append_body": lambda: d.call(op="append_body", markdown="x", **base),
        "replace_body": lambda: d.call(op="replace_body", markdown="x", **base),
        "update_block": lambda: d.call(op="update_block", markdown="x", block_id=line["id"],
                                       **base),
        "delete_blocks": lambda: d.call(op="delete_blocks", block_ids=[
            (line if what == "delete_blocks" else last)["id"]], **base),
    }
    if what in calls:
        return calls[what]
    done = calls[what.removeprefix("revert of ")]()
    assert done["ok"] is True, done
    return lambda: d.revert(done["write_id"], profile="wide")


CALLS = ["append_body", "replace_body", "update_block", "delete_blocks"]


@pytest.mark.parametrize("what", [*CALLS, *(f"revert of {op}" for op in CALLS)])
def test_a_call_is_busy_only_where_made_again_it_may_go_through(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """Each request takes 1 s. The read of where the page is comes before those of the
    body in every call: a call with no second for it never goes through."""
    send = _asked(daemon, what)
    daemon.mark = len(fake.requests)
    assert send()["ok"] is True
    methods = _of_the_body(daemon)
    # The trashes of the revert of a replace are left for a call again, and the read of the body
    # after the block a restore takes out of the trash where the call has no time for it.
    needs = len(methods) - methods.count("DELETE") if what == "revert of replace_body" else \
        methods.index("PATCH") + 1 if what == "revert of delete_blocks" else len(methods)
    waits = [0.0]
    clock = priced(monkeypatch, 100)

    def takes() -> None:
        if fake.requests[-1][1].startswith("/v1/pages/"):
            clock.now += 1 + waits[0]

    def answer(holds: float, waited: float = 0.0) -> dict:
        nonlocal clock
        priced(monkeypatch, 100)
        ready = _asked(daemon, what)
        clock = priced(monkeypatch, holds)
        waits[0] = waited
        fake.slow("GET", takes)
        daemon.mark = len(fake.requests)
        return ready()

    never = answer(needs + 0.9)
    assert never.get("code") == "body_too_large", never
    assert "call again" not in never["error"], never
    assert daemon.sent() == []
    held_up = answer(needs + 1, 0.5)
    assert held_up.get("code") == "busy" and "call again" in held_up["error"], held_up
    assert daemon.sent() == []
    assert answer(needs + 1)["ok"] is True


@pytest.mark.parametrize(("seconds", "waited", "again", "code"), [
    (99.0, 1.0, 1.0, None),
    (99.0, 1.5, 1.0, "busy"),               # the rest of the wait was for others
    (99.0, 1.5, 1.5, "body_too_large"),
    (99.6, 5.0, 0.4, "busy"),               # read faster than its price
    (100.5, 0.0, 0.0, "body_too_large"),
])
def test_a_write_is_busy_where_a_call_with_no_wait_holds_it(
    monkeypatch: pytest.MonkeyPatch, seconds: float, waited: float, again: float,
    code: str | None
) -> None:
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 100.0)
    assert write_protocol.over_budget(seconds, waited, again) == code


class Asking:
    """What a call asks of the client for its time."""

    def __init__(self) -> None:
        self.count, self.lost = 7, 3.0

    def asked(self) -> int:
        return self.count

    def lost_s(self) -> float:
        return self.lost

    def anew_s(self) -> float:
        return 0.0


def test_a_request_sent_again_is_not_of_what_a_call_made_again_spends(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two reads of 0.4 s after a wait of 5 s, one of them sent again after 2 s."""
    clock, client = priced(monkeypatch, 100), Asking()
    arrived = clock.now
    clock.now += 5
    since = body_write.Came.now(client, arrived)  # type: ignore[arg-type]
    clock.now += 0.4 + 2 + 0.4
    client.count, client.lost = client.count + 2, client.lost + 2

    spent = since.spent(client)  # type: ignore[arg-type]

    assert (spent.seconds, spent.own, spent.price) == pytest.approx((7.8, 0.8, 2.0))
    assert spent.again == pytest.approx(0.8)


def test_what_a_call_asks_once_is_of_its_wait_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two reads asked once, of 3 s and sent again after 2 s, before one of 0.4 s."""
    clock, client = priced(monkeypatch, 100), Asking()
    since = body_write.Came.now(client)  # type: ignore[arg-type]
    with since.once(client):  # type: ignore[arg-type]
        clock.now += 3 + 2
        client.count, client.lost = client.count + 2, client.lost + 2
    clock.now += 0.4
    client.count += 1

    spent = since.spent(client)  # type: ignore[arg-type]

    assert (spent.seconds, spent.own, spent.price) == pytest.approx((5.4, 0.4, 1.0))


@pytest.mark.parametrize("what", CALLS)
@pytest.mark.parametrize(("took", "code"), [(0.3, "busy"), (0.8, "body_too_large")])
def test_the_read_of_where_the_page_is_counts_for_what_it_took_and_the_turn_for_nothing(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, what: str, took: float,
    code: str
) -> None:
    """The call waits 5 s for the write before it, then reads where the page is in `took` of
    the 1 s that read is reckoned at; half a second is left beside the write."""
    send = _asked(daemon, what)
    daemon.mark = len(fake.requests)
    assert send()["ok"] is True
    needs = len(_of_the_body(daemon))
    ready = _asked(daemon, what)
    clock = priced(monkeypatch, needs + 0.5)
    fake.slow("GET", lambda: setattr(clock, "now", clock.now + (
        took if fake.requests[-1][1].startswith("/v1/pages/") else 0)))
    turn = daemon.client.body_turn
    acquired = turn.acquire

    def after_another(*args: object, **kwargs: object) -> bool:
        clock.now += 5
        return acquired(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(turn, "acquire", after_another)
    daemon.mark = len(fake.requests)

    answer = ready()

    assert answer.get("code") == code, answer
    assert daemon.sent() == []


def test_a_piece_that_leaves_no_time_to_read_the_pages_above_is_not_said_to_fit(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The piece alone takes six requests; the reads before those of the body, two."""
    _put(fake, P1, [block("paragraph", "kept")])
    version = daemon.read_ok()["body_version"]
    place = write_place.Places.allow_held

    def twice(self: write_place.Places, *args: Any) -> dict:
        place(self, *args)
        return place(self, *args)

    monkeypatch.setattr(write_place.Places, "allow_held", twice)
    clock = priced(monkeypatch, 7.5)
    fake.slow("GET", lambda: setattr(clock, "now", clock.now + fake.requests[-1][1].startswith(
        "/v1/pages/")))
    for markdown in ("x\n", "x\n\n- a\n  - b\n"):
        answer = _append(daemon, markdown, expected_body_version=version)

        assert answer["code"] == "body_too_large", answer
        assert "refuses even the smallest piece" in answer["error"], answer
    assert fake.appends() == []


def test_no_piece_is_said_to_fit_that_leaves_no_time_to_read_where_the_page_is(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One paragraph takes six requests, two of them of the top level."""
    _put(fake, P1, [block("paragraph", "kept")])
    version = daemon.read_ok()["body_version"]
    clock = priced(monkeypatch, 6.5)
    fake.slow("GET", lambda: setattr(clock, "now", clock.now + fake.requests[-1][1].startswith(
        "/v1/pages/")))

    answer = _append(daemon, "x\n", expected_body_version=version)

    assert answer["code"] == "body_too_large", answer
    assert "refuses even the smallest piece" in answer["error"], answer


def _wide(daemon: Daemon, what: str) -> int:
    """A page whose body takes seven reads, and the id of a write `what` to it."""
    _put(daemon.fake, P1, [block("bulleted_list_item", f"i{n}", children=[block("paragraph", "u")])
                           for n in range(6)])
    base = {"profile": "wide", "page_id": P1,
            "expected_body_version": daemon.read_ok()["body_version"]}
    done = daemon.call(op="delete_blocks", block_ids=daemon.fake.block_ids(P1)[-1:], **base) \
        if what == "delete_blocks" else daemon.call(op=what, markdown="x", **base)
    assert done["ok"] is True, done
    return done["write_id"]


def _each_read_a_second(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch, holds: float
) -> None:
    clock = priced(monkeypatch, holds)
    daemon.fake.slow("GET", lambda: setattr(clock, "now", clock.now + 1))


def _least(daemon: Daemon, monkeypatch: pytest.MonkeyPatch, write_id: int) -> int:
    """The fewest seconds of a call in which the revert of the write goes through."""
    for holds in range(3, 60):
        _each_read_a_second(daemon, monkeypatch, holds)
        if daemon.revert(write_id, profile="wide", dry_run=True)["ok"]:
            return holds
    raise AssertionError("no revert goes through")


@pytest.mark.parametrize("what", ["append_body", "replace_body", "delete_blocks"])
def test_a_revert_that_first_closes_one_its_daemon_was_stopped_in_is_busy_and_then_goes(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """The body read to close that row is not read by the call made again."""
    write_id = _wide(daemon, what)
    holds = _least(daemon, monkeypatch, write_id)
    journaled_revert(daemon, write_id, "pending")
    daemon.mark = len(daemon.fake.requests)

    _each_read_a_second(daemon, monkeypatch, holds)
    first = daemon.revert(write_id, profile="wide")
    assert first.get("code") == "busy", first
    assert "its turn and the reads of where the page is and of what a write before it left; " \
        "nothing was written: call again" in first["error"], first
    assert daemon.sent() == []

    _each_read_a_second(daemon, monkeypatch, holds)
    assert daemon.revert(write_id, profile="wide")["ok"] is True


def test_a_revert_that_first_reads_a_body_not_read_after_the_write_is_busy_and_then_goes(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The version that read tells is kept: the call made again does not read for it."""
    write_id = _wide(daemon, "append_body")
    holds = _least(daemon, monkeypatch, write_id)
    left_as = body.kept_as(body_read.tree(daemon.conn, daemon.client, P1))
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET version_after = 'unknown', "
            "after_json = json_set(after_json, '$.left_as', ?) WHERE id = ?", (left_as, write_id))

    _each_read_a_second(daemon, monkeypatch, holds)
    first = daemon.revert(write_id, profile="wide")
    assert first.get("code") == "busy", first

    _each_read_a_second(daemon, monkeypatch, holds)
    assert daemon.revert(write_id, profile="wide")["ok"] is True


@pytest.mark.parametrize(("op", "needs"), [
    ("append_body", 6), ("replace_body", 7), ("update_block", 4)])
def test_the_parse_of_the_markdown_is_of_what_a_call_made_again_spends(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, needs: int
) -> None:
    """It takes 1 s in every call, as does the read of where the page is; the requests of the
    write leave a second and a half."""
    line = block("paragraph", "line")
    _put(fake, P1, [line])
    version = daemon.read_ok()["body_version"]
    clock = priced(monkeypatch, needs + 1.5)
    real = body.parsed

    def slow(markdown: str) -> body.Parsed:
        clock.now += 1
        return real(markdown)

    monkeypatch.setattr(body, "parsed", slow)
    fake.slow("GET", lambda: setattr(clock, "now", clock.now + fake.requests[-1][1].startswith(
        "/v1/pages/")))

    answer = daemon.call(op=op, profile="editor", page_id=P1, markdown="x",
                         expected_body_version=version,
                         **({"block_id": line["id"]} if op == "update_block" else {}))

    assert answer.get("code") == "body_too_large", answer
    assert "with 2.0 s before them to read where the page is, and to parse the markdown" \
        in answer["error"], answer


def test_a_piece_is_weighed_without_the_parse_of_all_of_the_markdown(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The parse goes by the length of the markdown: 3 s for all of it."""
    _put(fake, P1, [block("paragraph", "line")])
    version = daemon.read_ok()["body_version"]
    piece = "- a\n  - b\n    - c\n      - d\n"
    whole = piece * 12
    real, clock = body.parsed, priced(monkeypatch, 100)

    def slow(markdown: str) -> body.Parsed:
        clock.now += 3 * len(markdown) / len(whole)
        return real(markdown)

    monkeypatch.setattr(body, "parsed", slow)

    def said(markdown: str) -> dict:
        return daemon.call(op="append_body", profile="editor", page_id=P1, markdown=markdown,
                           expected_body_version=version, dry_run=True)

    refused = fits = 0
    for holds in range(4, 40):
        clock = priced(monkeypatch, holds)
        all_of_it, least = said(whole), said(piece)
        if all_of_it["ok"]:
            break
        assert all_of_it["code"] == "body_too_large", all_of_it
        never = "refuses even the smallest piece" in all_of_it["error"]
        assert not (never and least["ok"]), (holds, all_of_it, least)
        refused, fits = refused + never, fits + least["ok"]
    assert refused and fits


def test_one_block_too_large_by_its_parse_is_not_said_to_have_a_smaller_piece(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is the piece: all of the parse is of it."""
    _put(fake, P1, [block("paragraph", "line")])
    version = daemon.read_ok()["body_version"]
    clock = priced(monkeypatch, 6 + 0.5)
    real = body.parsed

    def slow(markdown: str) -> body.Parsed:
        clock.now += 1
        return real(markdown)

    monkeypatch.setattr(body, "parsed", slow)

    answer = daemon.call(op="append_body", profile="editor", page_id=P1, markdown="x",
                         expected_body_version=version)

    assert answer.get("code") == "body_too_large", answer
    assert "append_body refuses even the smallest piece" in answer["error"], answer


def test_one_of_two_blocks_too_large_by_their_parse_is_said_to_fit(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """How much of the parse is of one of them is not known, and it is not counted."""
    _put(fake, P1, [block("paragraph", "line")])
    version = daemon.read_ok()["body_version"]
    clock = priced(monkeypatch, 6 + 0.5)
    real = body.parsed

    def slow(markdown: str) -> body.Parsed:
        clock.now += 1
        return real(markdown)

    monkeypatch.setattr(body, "parsed", slow)

    answer = daemon.call(op="append_body", profile="editor", page_id=P1, markdown="x\n\ny",
                         expected_body_version=version)

    assert answer.get("code") == "body_too_large", answer
    assert "a smaller piece of it still fits" in answer["error"], answer


def test_the_parse_of_the_markdown_is_timed_by_its_own_thread(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second goes by in the parse in which other threads had the processor: a call made
    again need not spend it."""
    _put(fake, P1, [block("paragraph", "line")])
    version = daemon.read_ok()["body_version"]
    clock = priced(monkeypatch, 6 + 0.5)
    real = body.parsed

    def stood(markdown: str) -> body.Parsed:
        clock.now += 1
        return real(markdown)

    monkeypatch.setattr(body, "parsed", stood)
    monkeypatch.setattr(clock, "thread_time", lambda: 0.0)

    answer = daemon.call(op="append_body", profile="editor", page_id=P1, markdown="x",
                         expected_body_version=version)

    assert answer.get("code") == "busy", answer
    assert "parse" not in answer["error"], answer


@pytest.mark.parametrize(("parsed", "closed", "went"), [
    (0.0, False, "its turn and the reads of where the page is"),
    (1.0, False, "its turn, the parse of the markdown and the reads of where the page is"),
    (0.0, True,
     "its turn and the reads of where the page is and of what a write before it left"),
])
def test_a_busy_names_what_the_time_of_the_call_went_on(
    monkeypatch: pytest.MonkeyPatch, parsed: float, closed: bool, went: str
) -> None:
    clock, client = priced(monkeypatch, 100), Asking()
    arrived = clock.now
    clock.now += 60
    since = body_write.Came.now(client, arrived, parsed)  # type: ignore[arg-type]
    with since.once(client) if closed else nullcontext():  # type: ignore[arg-type]
        clock.now += 40
        client.count += 1

    with pytest.raises(Refused) as busy:
        body_write.within_one_call([], None, 1, 0, "append", since.spent(client))  # type: ignore[arg-type]

    assert busy.value.code == "busy"
    assert f"went 100.0 s on what goes before its read of the body: {went}; nothing was " \
        "written: call again" in busy.value.message


# Prices of a read whose sums of many are not what one product of them is.
@pytest.mark.parametrize("cost", [1.0, 0.77, 0.7, 1.1])
@pytest.mark.parametrize("climbed", range(1, 12))
def test_what_a_call_made_again_reads_is_named_once_each_at_any_price_of_a_read(
    monkeypatch: pytest.MonkeyPatch, cost: float, climbed: int
) -> None:
    """The place of the page; then `climbed` pages above for the level of the page in the
    block, and the look after them. No revert went before."""
    clock, client = priced(monkeypatch, 100), Asking()
    monkeypatch.setattr(write_protocol, "GET_COST_S", cost)

    def asks(many: int) -> None:
        clock.now += many * cost
        client.count += many

    since = body_write.Came.now(client)  # type: ignore[arg-type]
    asks(1)
    waited = since.spent(client)  # type: ignore[arg-type]
    live = [block("toggle", "holder", children=[_own("child_page")])]
    above = body_write.admit_trash(live, live, lambda _level: asks(climbed), SimpleNamespace(),  # type: ignore[arg-type]
                                   client)  # type: ignore[arg-type]
    reads = 1 + climbed + 2 + climbed + body_read.reads(live)[0]
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", write_protocol.call_seconds(
        body_read.reads(live)[0], deletes=1) + reads * cost - 0.1)

    with pytest.raises(Refused) as large:
        body_write.within_one_call(live, None, 0, 1, "delete_blocks", waited, above=above)

    assert large.value.code == "body_too_large"
    assert f"with {reads * cost:.1f} s before them to read where the page is, the pages above " \
        "it with it, and the page and its body again after them; one call has" \
        in large.value.message, large.value.message
