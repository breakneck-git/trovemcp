"""What a write of a body is reckoned to take before it begins, against the requests it
sends: the children of a block the call made are found by reads of their own, and those
count too. A write that goes past the call is refused before anything is written.

Every id and text is invented.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import _append, priced
from test_body import block
from test_read_body import _put

from trove import write_protocol


def _chains(many: int, *, levels: int = 4) -> str:
    """Lists nested `levels` deep: the last level goes by a request of its own."""
    return "".join("  " * level + f"- c{n} l{level}\n"
                   for n in range(many) for level in range(levels))


def _write(d: Daemon, op: str, markdown: str) -> dict:
    version = d.read_ok()["body_version"]
    d.mark = len(d.fake.requests)
    return d.call(op=op, profile="wide", page_id=P1, markdown=markdown,
                  expected_body_version=version)


def _priced(d: Daemon) -> tuple[int, float]:
    """The requests of the body the call sent, and what they take at their prices."""
    methods = [m for m, _p in d.sent(writes_only=False, prefix="/v1/blocks/")]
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
    two appends and two reads that find the block to write under (11 requests
    with the read before); the second, three deep, in one append (8). The second
    is asked though it reads as the first does."""
    _put(fake, P1, [block("paragraph", "kept")])
    version = daemon.read_ok()["body_version"]
    priced(monkeypatch, 9)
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
    """Two items four deep: each alone takes 11 requests, two of them the reads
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
    """The page made ready for `what`; the call of it."""
    line, last = block("paragraph", "line"), block("paragraph", "last")
    _put(d.fake, P1, [line, last])
    version = d.read_ok()["body_version"]
    base = {"profile": "wide", "page_id": P1, "expected_body_version": version}
    calls: dict[str, Callable[[], dict]] = {
        "append_body": lambda: d.call(op="append_body", markdown="x", **base),
        "replace_body": lambda: d.call(op="replace_body", markdown="x", **base),
        "update_block": lambda: d.call(op="update_block", markdown="x", block_id=line["id"],
                                       **base),
        "delete_blocks": lambda: d.call(op="delete_blocks", block_ids=[last["id"]], **base),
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
    methods = [m for m, _p in daemon.sent(writes_only=False, prefix="/v1/blocks/")]
    # The trashes of the revert of a replace are left for a call again.
    needs = len(methods) - (methods.count("DELETE") if what == "revert of replace_body" else 0)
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


def test_no_piece_is_said_to_fit_that_leaves_no_time_to_read_where_the_page_is(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One paragraph takes five requests, two of them of the top level."""
    _put(fake, P1, [block("paragraph", "kept")])
    version = daemon.read_ok()["body_version"]
    clock = priced(monkeypatch, 5.5)
    fake.slow("GET", lambda: setattr(clock, "now", clock.now + fake.requests[-1][1].startswith(
        "/v1/pages/")))

    answer = _append(daemon, "x\n", expected_body_version=version)

    assert answer["code"] == "body_too_large", answer
    assert "refuses even the smallest piece" in answer["error"], answer
