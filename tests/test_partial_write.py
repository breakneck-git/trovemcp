"""A write of a body in more than one request that stops after the first was sent:
`partial_write`, with what landed said, whatever stopped it (a stop of the daemon,
a refusal of Notion); the row keeps that reason. Stopped before any request it is
the reason's own code. Notion is the fake on 127.0.0.1; every id and text is
invented.
"""

from __future__ import annotations

import threading
from typing import Any

from fake_notion import FakeNotion
from test_append_body import _append, _read, _row
from test_body import block
from test_read_body import _put
from test_write_daemon import P1, Daemon, daemon, fake, short_dir  # noqa: F401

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
