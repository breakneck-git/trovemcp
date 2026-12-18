"""A bug of ours in the daemon before any request of a write was sent, as in
`test_write_bug_unsent`: here the writes of level `admin`, the moves and a page made
under a page.

The writes are those of `test_write_admin_repeat` and `test_write_move_repeat`. Every
id, name and value is invented.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Callable

import pytest
import test_write_admin_repeat as admin
import test_write_move_repeat as moves
from fake_notion import FakeNotion
from test_write_bug_unsent import _breaks, assert_nothing_written  # noqa: F401 - fixtures
from test_write_daemon import Daemon
from test_write_outside import CHILD, outside_daemon  # noqa: F401 - fixtures
from test_write_place_repeat import _sent

NEW_PAGE = "create_page under a page"
EVERY = [*admin.WRITES, *(f"move_page: {what}" for what in moves.MOVES), NEW_PAGE]


def _ready(daemon: Daemon, fake: FakeNotion, what: str) -> Callable[[], dict]:
    if what in admin.WRITES:
        return admin._ready(daemon, fake, what).send
    if what == NEW_PAGE:
        daemon.profiles_path.write_text(moves.PROFILE_TEXT)
        daemon.mark = len(fake.requests)
        return lambda: daemon.call(op="create_page", profile=moves.PROFILE,
                                   parent={"page_id": CHILD}, properties={"title": "New"})
    return moves._ready(daemon, fake, what.removeprefix("move_page: "))[1]


def _held(fake: FakeNotion) -> object:
    return copy.deepcopy((fake._databases, fake._sources, fake._views, fake._pages))


@pytest.mark.parametrize("what", EVERY)
def test_a_bug_before_the_first_request_is_answered_and_says_nothing_was_written(
    daemon: Daemon, fake: FakeNotion, breaks, caplog: pytest.LogCaptureFixture, what: str,
) -> None:
    send = _ready(daemon, fake, what)
    before = _held(fake)
    breaks("first")

    with caplog.at_level(logging.ERROR, logger="trove.sync.write"):
        answer = send()

    assert_nothing_written(daemon, answer, caplog)
    assert _sent(daemon, fake) == []
    assert _held(fake) == before
    again = send()
    assert again.get("ok") is True, again


@pytest.mark.parametrize("what", EVERY)
def test_a_bug_once_a_request_was_sent_is_an_outcome_unknown(
    daemon: Daemon, fake: FakeNotion, breaks, what: str,
) -> None:
    send = _ready(daemon, fake, what)
    breaks("sent")

    answer = send()

    assert answer.get("code") == "outcome_unknown", answer
    assert len(_sent(daemon, fake)) == 1
    assert daemon.writes()[-1]["state"] in ("failed", "unknown")
