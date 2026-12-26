"""A write with a lost answer, made again where the clock of this machine runs ahead.

Notion says when it made a page, a comment or a block by its own clock, cut to the minute.
What the first call made is found by that time, and nothing is made twice. Every id, name
and value is invented.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_attach_file import folder, sender  # noqa: F401 - fixtures
from test_attach_file_repeat import _again
from test_write_create import create, created_ids

from trove import db

AHEAD = timedelta(seconds=90)


class Clock:
    """Notion's clock near the end of a minute, and this machine's, 90 s ahead of it."""

    def __init__(self) -> None:
        self.notion = datetime(2026, 10, 17, 12, 0, 50, tzinfo=UTC)

    def here(self) -> datetime:
        return self.notion + AHEAD


@pytest.fixture
def clock(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    fake.date = lambda: clock.notion
    monkeypatch.setattr(db, "now_utc", clock.here)
    return clock


def _loses_its_answer(fake: FakeNotion, path: str, method: str) -> None:
    fake.fail(path, 503, times=1, method=method, applied=True)


def test_a_page_is_found_and_not_made_twice(
    daemon: Daemon, fake: FakeNotion, clock: Clock
) -> None:
    asked: dict[str, Any] = {"properties": {"Name": "Fresh"}, "idempotency_key": "page-1"}
    _loses_its_answer(fake, "^/v1/pages$", "POST")
    create(daemon, **asked)
    clock.notion += timedelta(minutes=2)  # what was made is listed by now

    again = create(daemon, **asked)

    assert again["ok"] is True and created_ids(fake) == [again["id"]], again


def test_a_page_another_lost_write_may_have_made_is_not_taken(
    daemon: Daemon, fake: FakeNotion, clock: Clock
) -> None:
    """The page is the first write's; the second made none."""
    fake.fail("/query$", 500, times=99, method="POST")  # whether a page was made is not seen
    _loses_its_answer(fake, "^/v1/pages$", "POST")
    first = create(daemon, properties={"Name": "Fresh"})
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    asked: dict[str, Any] = {"properties": {"Name": "Fresh"}, "idempotency_key": "page-2"}
    second = create(daemon, **asked)
    assert first["code"] == second["code"] == "outcome_unknown", (first, second)
    fake.clear_failures()
    clock.notion += timedelta(minutes=2)

    again = create(daemon, **asked)

    assert again["code"] == "ambiguous_retry", again
    assert f"another write {first['write_id']} left without an outcome" in again["error"]


def test_a_comment_is_found_and_not_made_twice(
    daemon: Daemon, fake: FakeNotion, clock: Clock
) -> None:
    asked: dict[str, Any] = {"op": "add_comment", "profile": "editor", "page_id": P1,
                             "text": "Seen", "idempotency_key": "note-1"}
    _loses_its_answer(fake, "^/v1/comments$", "POST")
    daemon.call(**asked)
    clock.notion += timedelta(minutes=2)

    again = daemon.call(**asked)

    assert again["ok"] is True, again
    assert [c["id"] for c in fake.comments()] == [again["comment_id"]]


def test_a_file_is_found_and_not_put_there_twice(
    daemon: Daemon, fake: FakeNotion, clock: Clock, sender: Any  # noqa: F811
) -> None:
    _loses_its_answer(fake, "/children$", "PATCH")
    _again(daemon, sender)
    clock.notion += timedelta(minutes=2)

    again, _asked_for_bytes = _again(daemon, sender)

    assert again["ok"] is True and fake.block_ids(P1) == [again["block_id"]], again
