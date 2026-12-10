"""A write of a body in more than one request that stops after the first was sent:
`partial_write`, with what landed said, whatever stopped it (a stop of the daemon,
a refusal of Notion); the row keeps that reason. Stopped before any request it is
the reason's own code. Notion is the fake on 127.0.0.1; every id and text is
invented.
"""

from __future__ import annotations

import threading
from typing import Any

import pytest
from fake_notion import FakeNotion
from test_append_body import _append, _read, _row
from test_body import block
from test_read_body import _put
from test_write_daemon import P1, Daemon, daemon, fake, short_dir  # noqa: F401

from trove.sync import body_write

MARKDOWN = "\n\n".join(f"p{n}" for n in range(250))


def _stop_after_first_append(d: Daemon) -> None:
    """As SIGTERM does it: the client's stop event is set while the call is under
    way, here right after the first append request landed."""
    stop = threading.Event()
    d.client._stop = stop
    real = d.client.append_block_children

    def append(*args: Any, **kwargs: Any) -> dict:
        answer = real(*args, **kwargs)
        stop.set()
        return answer

    d.client.append_block_children = append  # type: ignore[method-assign]


def _sizes(fake: FakeNotion) -> list[int]:  # noqa: F811
    return [len(b["children"]) for _p, b in fake.appends()]


def test_a_stop_after_the_first_request_of_an_append_is_a_partial_write(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    before = _read(daemon)["body_version"]
    _stop_after_first_append(daemon)

    answer = _append(daemon, MARKDOWN, expected_body_version=before)

    assert answer["code"] == "partial_write", answer
    assert "the daemon is stopping" in answer["error"], answer
    assert "100 of 250 blocks were written" in answer["error"], answer
    assert _sizes(fake) == [100]
    row = _row(daemon)
    assert (row["state"], row["reason"]) == ("failed", "sync_down"), row


def test_a_refusal_of_notion_on_the_second_request_of_an_append_is_a_partial_write(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    fake.fail("/v1/blocks/[^/]+/children$", 400, 1, after=1, method="PATCH")

    answer = _append(daemon, MARKDOWN)

    assert answer["code"] == "partial_write", answer
    assert "100 of 250 blocks were written" in answer["error"], answer
    row = _row(daemon)
    assert (row["state"], row["reason"]) == ("failed", "notion_error"), row


def test_a_stop_before_the_first_request_is_sync_down(daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    _put(fake, P1, [block("paragraph", "kept")])
    before = _read(daemon)["body_version"]
    stop = threading.Event()
    stop.set()
    daemon.client._stop = stop

    answer = _append(daemon, MARKDOWN, expected_body_version=before)

    assert answer["code"] == "sync_down", answer
    assert _sizes(fake) == []


def test_a_stop_on_the_first_request_of_an_append_is_sync_down(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """The write is under way, but its first request is the one stopped: nothing
    landed, so it is the stop's own code."""
    _put(fake, P1, [block("paragraph", "kept")])
    before = _read(daemon)["body_version"]
    stop = threading.Event()
    daemon.client._stop = stop
    real = daemon.client.append_block_children

    def append(*args: Any, **kwargs: Any) -> dict:
        stop.set()
        return real(*args, **kwargs)

    daemon.client.append_block_children = append  # type: ignore[method-assign]

    answer = _append(daemon, MARKDOWN, expected_body_version=before)

    assert answer["code"] == "sync_down", answer
    assert _sizes(fake) == []


def test_a_refusal_of_the_first_request_of_a_replace_is_notion_error(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    fake.fail(f"/v1/blocks/{P1}/children", 400, 1, method="PATCH")

    answer = daemon.call(op="replace_body", profile="editor", page_id=P1, markdown="new",
                         expected_body_version=_read(daemon)["body_version"])

    assert answer["code"] == "notion_error", answer


# -- a bug of the daemon's own in the middle of the write ----------------------


def _broken_append(d: Daemon, *, on: int, landed: bool,
                   exc: type[BaseException] = RuntimeError) -> list[int]:
    """Request `on` (from 1) of an append raises `exc`, as a bug of ours would,
    after it landed in Notion (`landed`) or before it was sent. Returns, filled
    when it raises, how many requests Notion had by then."""
    real = d.client.append_block_children
    calls: list[int] = []
    seen: list[int] = []

    def append(*args: Any, **kwargs: Any) -> dict:
        calls.append(1)
        if len(calls) < on:
            return real(*args, **kwargs)
        if landed:
            real(*args, **kwargs)
        seen.append(len(d.fake.requests))
        raise exc("a bug of ours")

    d.client.append_block_children = append  # type: ignore[method-assign]
    return seen


def test_a_bug_after_part_of_an_append_landed_is_a_partial_write(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    seen = _broken_append(daemon, on=2, landed=False)

    answer = _append(daemon, MARKDOWN)

    assert answer["code"] == "partial_write", answer
    assert "internal error: RuntimeError" in answer["error"], answer
    assert "at least 100 of 250 blocks were written" in answer["error"], answer
    assert _sizes(fake) == [100]
    assert len(fake.requests) == seen[0]  # nothing asked of Notion after the bug
    row = _row(daemon)
    assert (row["state"], row["reason"], row["version_after"]) == \
        ("failed", "after the write landed: RuntimeError", "unknown"), row


def test_a_bug_after_a_request_was_sent_but_before_it_counted_is_outcome_unknown(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    seen = _broken_append(daemon, on=1, landed=True)

    answer = _append(daemon, MARKDOWN)

    assert answer["code"] == "outcome_unknown", answer
    assert "internal error: RuntimeError" in answer["error"], answer
    assert _sizes(fake) == [100]
    assert len(fake.requests) == seen[0]
    row = _row(daemon)
    assert (row["state"], row["reason"], row["version_after"]) == \
        ("unknown", "outcome_unknown", "unknown"), row


def test_a_bug_before_any_request_was_sent_stays_an_internal_error(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    before = _read(daemon)["body_version"]

    def broken(*_args: object, **_kwargs: object) -> dict:
        raise RuntimeError("a bug of ours")

    monkeypatch.setattr(body_write, "_anchor", broken)
    with pytest.raises(RuntimeError):
        daemon.service.handle({"op": "append_body", "profile": "editor", "caller": "t",
                               "page_id": P1, "markdown": MARKDOWN,
                               "expected_body_version": before})

    assert _sizes(fake) == []
    row = _row(daemon)
    assert (row["state"], row["reason"]) == ("failed", "RuntimeError"), row


def test_an_interrupt_after_part_of_an_append_landed_closes_the_row_and_goes_on(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    before = _read(daemon)["body_version"]
    _broken_append(daemon, on=2, landed=False, exc=KeyboardInterrupt)

    with pytest.raises(KeyboardInterrupt):
        daemon.service.handle({"op": "append_body", "profile": "editor", "caller": "t",
                               "page_id": P1, "markdown": MARKDOWN,
                               "expected_body_version": before})

    assert _sizes(fake) == [100]
    row = _row(daemon)
    assert (row["state"], row["reason"]) == \
        ("failed", "after the write landed: KeyboardInterrupt"), row
