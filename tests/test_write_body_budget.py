"""What a write of a body is reckoned to take before it begins, against the requests it
sends: the children of a block the call made are found by reads of their own, and those
count too. A write that goes past the call is refused before anything is written.

Every id and text is invented.
"""

from __future__ import annotations

import pytest
from fake_notion import FakeNotion
from test_append_body import _append, _read, priced
from test_body import block
from test_read_body import _put
from test_write_daemon import P1, Daemon

from trove import write_access


def _chains(many: int, *, levels: int = 4) -> str:
    """Lists nested `levels` deep: the last level goes by a request of its own."""
    return "".join("  " * level + f"- c{n} l{level}\n"
                   for n in range(many) for level in range(levels))


def _write(d: Daemon, op: str, markdown: str) -> dict:
    version = _read(d)["body_version"]
    d.mark = len(d.fake.requests)
    return d.call(op=op, profile="wide", page_id=P1, markdown=markdown,
                  expected_body_version=version)


def _sent(d: Daemon) -> tuple[int, float]:
    """The requests of the body the call sent, and what they take at their prices."""
    methods = [m for m, p in d.since_mark() if p.startswith("/v1/blocks/")]
    return len(methods), write_access.call_seconds(
        methods.count("GET"), methods.count("PATCH"), methods.count("DELETE"))


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_a_body_whose_reads_of_new_blocks_pass_the_call_is_refused_before_it_begins(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])

    answer = _write(daemon, op, _chains(19))

    assert answer.get("code") == "body_too_large", (answer, _sent(daemon))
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
}


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
@pytest.mark.parametrize("shape", SHAPES)
def test_the_requests_reckoned_are_those_sent(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, shape: str
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    done = _write(daemon, op, SHAPES[shape])
    assert done["ok"] is True, done
    requests, seconds = _sent(daemon)
    _put(fake, P1, [block("paragraph", "kept")])
    monkeypatch.setattr(write_access, "CALL_SECONDS_MAX", seconds - 0.01)

    answer = _write(daemon, op, SHAPES[shape])

    assert answer.get("code") == "body_too_large", answer
    assert f" takes {requests} requests to Notion, " in answer["error"], answer


def test_a_wait_too_short_to_name_leaves_no_gap_in_the_refusal(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """5 requests of 0.2 s fill a call of 1 s; 0.02 s before them is past it."""
    _put(fake, P1, [block("paragraph", "kept")])
    version = _read(daemon)["body_version"]
    clock = priced(monkeypatch, 1, get=0.2, patch=0.2)

    def reads() -> None:
        if fake.requests[-1][1] == f"/v1/pages/{P1}":
            clock.now += 0.02

    fake.slow("GET", reads)

    answer = _append(daemon, "x\n", expected_body_version=version)

    assert answer.get("code") == "busy", answer
    assert answer["error"] == (
        "busy: this append takes about 1.0 s of requests to Notion, and less than that is "
        "left of the call's 1 s; nothing was written: call again")
    assert fake.appends() == []
