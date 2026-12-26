"""A write of a body a daemon was killed in, and the copy of that body the sync keeps.

Notion need not mark the page edited by an edit deep inside its body, so no pass of the
sync finds it. A write that ends queues the body itself; of one that never ended, the next
daemon does as it closes the row, in one transaction with it.

The daemon is that of `daemon.py`; the kill is the row, and the queue, as a killed process
leaves them. The server is a real process over stdio, Notion the fake on 127.0.0.1. Every
id and text is invented.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_body import block
from test_conflict_body_copy import (
    TEMPLATE,
    WRITES,
    _client,
    _copy,
    _drain,
    _keep,
    _queue,
    _three,
)
from test_read_body import _put
from test_server_write import Session, _payload
from test_write_stopped import _restart, _row, _stopped, started  # noqa: F401 - a fixture

from trove.sync import body_queue

TEMPLATES = ("apply_template", "apply_template_destructive")


def _killed(d: Daemon, answer: dict) -> int:
    """The row of a write that landed, and the queue, as a process killed before it ended
    the row leaves them."""
    write_id = _stopped(d, answer)
    with d.conn:
        d.conn.execute("DELETE FROM body_queue")
    return write_id


def _write(d: Daemon, fake: FakeNotion, op: str) -> dict:
    """A write of the body of P1, which the sync keeps a copy of."""
    args = {**WRITES, "apply_template": lambda ids: {"template": TEMPLATE}}[op](_three(fake))
    _keep(d)
    versioned = {} if op == "apply_template" else {
        "expected_body_version": d.read_ok()["body_version"]}
    return d.call(op=op, page_id=P1, profile="wide", **versioned, **args)


@pytest.mark.parametrize("op", [*WRITES, "apply_template"])
def test_the_body_a_killed_write_may_have_changed_is_read_anew_after_the_next_start(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    write_id = _killed(started[-1], _write(started[-1], fake, op))

    d = _restart(started, short_dir, fake)

    row, queued = _row(d, write_id), _queue(d)
    assert (row["state"], row["reason"]) == ("unknown", "daemon_stopped"), row
    assert {page: q["reason"] for page, q in queued.items()} == {P1: "refresh"}
    due = queued[P1]["not_before"]
    if op in TEMPLATES:  # Notion fills it in after it answers
        waits = datetime.fromisoformat(due) - datetime.fromisoformat(queued[P1]["queued_at"])
        assert waits == timedelta(seconds=60)
    else:
        assert due is None

    _drain(d)
    assert _queue(d) == {}

    again = _restart(started, short_dir, fake)
    assert _queue(again) == {}


def test_the_body_a_killed_revert_may_have_changed_is_read_anew_after_the_next_start(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    d = started[-1]
    done = _write(d, fake, "append_body")
    _keep(d)
    _killed(d, d.revert(done["write_id"], profile="wide"))

    d = _restart(started, short_dir, fake)

    assert {page: q["reason"] for page, q in _queue(d).items()} == {P1: "refresh"}


def test_read_body_after_a_killed_write_gives_the_body_as_it_is(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    d = started[-1]
    deep = block("paragraph", "before")
    _put(fake, P1, [block("bulleted_list_item", "item", children=[deep])])
    _keep(d)
    _killed(d, d.call(op="update_block", profile="wide", page_id=P1, block_id=deep["id"],
                      markdown="WRITTEN", expected_body_version=d.read_ok()["body_version"]))
    old = _copy(d)

    d = _restart(started, short_dir, fake)

    async def body(s: Session) -> None:
        live = _payload(await s.call("read_body", page_id=P1))
        assert live["source"] == "live" and "WRITTEN" in live["markdown"], live
        _drain(d)
        kept = _payload(await s.call("read_body", page_id=P1))
        assert kept["source"] == "db" and "WRITTEN" in kept["markdown"], kept

    _client(d, body)
    assert _copy(d) != old


def test_a_killed_write_of_properties_queues_no_body(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    d = started[-1]
    _three(fake)
    _keep(d)
    write_id = _killed(d, d.call(profile="editor", page_id=P1, expected_version=d.version(P1),
                                 properties={"Amount": 42}))
    with d.conn:  # the copy is of the page as the write left it
        d.conn.execute("DELETE FROM body_queue")

    d = _restart(started, short_dir, fake)

    assert _row(d, write_id)["reason"] == "daemon_stopped"
    assert "refresh" not in {q["reason"] for q in _queue(d).values()}


def test_a_row_is_closed_with_its_body_queued_or_not_at_all(
    started: list[Daemon], fake: FakeNotion, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """The next start does both, whatever the first broke at."""
    d = started[-1]
    write_id = _killed(d, _write(d, fake, "append_body"))

    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("killed here")

    with monkeypatch.context() as m:
        m.setattr(body_queue, "refresh", broken)
        with pytest.raises(RuntimeError, match="killed here"):
            d.service.open()
    assert _row(d, write_id)["state"] == "pending"

    d.service.open()

    assert _row(d, write_id)["state"] == "unknown"
    assert set(_queue(d)) == {P1}
