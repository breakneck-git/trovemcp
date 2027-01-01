"""A write with a lost answer, made again where the clock of this machine is not Notion's.

Notion says when it made a page, a comment or a block by its own clock, cut to the minute.
What the first call made is found by that time, however far ahead or behind this machine is,
and nothing is made twice. Every id, name and value is invented.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from daemon import DS_MAIN, P1, Daemon, text
from fake_notion import FakeNotion
from test_attach_file import folder, sender  # noqa: F401 - fixtures
from test_attach_file_repeat import _again
from test_attach_file_repeat import _lost as _file_lost
from test_write_create import create, created_ids

from trove import db

DAY = 86_400


class Clock:
    """Notion's clock near the end of a minute, and this machine's, `ahead_s` ahead of it."""

    def __init__(self, daemon: Daemon) -> None:
        self._daemon = daemon
        self.notion = datetime(2026, 10, 17, 12, 0, 50, tzinfo=UTC)
        self.ahead_s = 0

    def here(self) -> datetime:
        return self.notion + timedelta(seconds=self.ahead_s)

    def runs_ahead(self, seconds: int) -> None:
        """From now on, as an answer of Notion's has told the daemon already."""
        self.ahead_s = seconds
        self._daemon.client.get_self()


@pytest.fixture
def clock(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock(daemon)
    fake.date = lambda: clock.notion
    monkeypatch.setattr(db, "now_utc", clock.here)
    return clock


FAR = pytest.mark.parametrize("seconds", [0, 90, 150, 600, DAY, -600, -DAY])
# How far ahead the clock was at the call, and how far at its repeat.
SET_ANEW = pytest.mark.parametrize(("before", "after"), [
    (600, 0), (0, 600), (600, -600), (-600, 0), (0, -600), (-600, 600)])


PAGE: dict[str, Any] = {"properties": {"Name": "Fresh"}, "idempotency_key": "page-1"}
COMMENT: dict[str, Any] = {"op": "add_comment", "profile": "editor", "page_id": P1,
                           "text": "Seen", "idempotency_key": "note-1"}


def _loses_its_answer(fake: FakeNotion, path: str, method: str, *, landed: bool = True) -> None:
    fake.fail(path, 503, times=1, method=method, applied=landed)


def _page_lost(daemon: Daemon, fake: FakeNotion, *, landed: bool = True,
               **asked: Any) -> dict[str, Any]:
    """A create that lost its answer, and could not see whether the page was made."""
    fake.fail("/query$", 500, times=99, method="POST")
    _loses_its_answer(fake, "^/v1/pages$", "POST", landed=landed)
    lost = create(daemon, **asked)
    fake.clear_failures()
    assert lost["code"] == "outcome_unknown", lost
    return lost


def _comment_lost(daemon: Daemon, fake: FakeNotion, *, landed: bool = True,
                  **asked: Any) -> dict[str, Any]:
    _loses_its_answer(fake, "^/v1/comments$", "POST", landed=landed)
    lost = daemon.call(**asked)
    assert lost["code"] == "outcome_unknown", lost
    return lost


def _comment_ids(fake: FakeNotion) -> list[str]:
    return [c["id"] for c in fake.comments()]


def _kept_ahead(daemon: Daemon, write_id: int) -> Any:
    """What the row of the write keeps of the clock."""
    (row,) = [row for row in daemon.writes() if row["id"] == write_id]
    return json.loads(row["after_json"]).get("clock_ahead_s")


@FAR
def test_a_page_is_found_and_not_made_twice(
    daemon: Daemon, fake: FakeNotion, clock: Clock, seconds: int
) -> None:
    clock.runs_ahead(seconds)
    _page_lost(daemon, fake, **PAGE)
    clock.notion += timedelta(minutes=2)  # what was made is listed by now

    again = create(daemon, **PAGE)

    assert again["ok"] is True and created_ids(fake) == [again["id"]], again


@FAR
def test_a_page_another_lost_write_may_have_made_is_not_taken(
    daemon: Daemon, fake: FakeNotion, clock: Clock, seconds: int
) -> None:
    """The page is the first write's; the second made none."""
    clock.runs_ahead(seconds)
    first = _page_lost(daemon, fake, properties={"Name": "Fresh"})
    _page_lost(daemon, fake, landed=False, **PAGE)
    clock.notion += timedelta(minutes=2)

    again = create(daemon, **PAGE)

    assert again["code"] == "ambiguous_retry", again
    assert f"another write {first['write_id']} left without an outcome" in again["error"]


@FAR
def test_a_comment_is_found_and_not_made_twice(
    daemon: Daemon, fake: FakeNotion, clock: Clock, seconds: int
) -> None:
    clock.runs_ahead(seconds)
    _comment_lost(daemon, fake, **COMMENT)
    clock.notion += timedelta(minutes=2)

    again = daemon.call(**COMMENT)

    assert again["ok"] is True and _comment_ids(fake) == [again["comment_id"]], again


@FAR
def test_a_comment_another_lost_write_may_have_made_is_not_taken(
    daemon: Daemon, fake: FakeNotion, clock: Clock, seconds: int
) -> None:
    clock.runs_ahead(seconds)
    first = _comment_lost(daemon, fake, **{**COMMENT, "idempotency_key": "note-0"})
    _comment_lost(daemon, fake, landed=False, **COMMENT)
    clock.notion += timedelta(minutes=2)

    again = daemon.call(**COMMENT)

    assert again["code"] == "ambiguous_retry", again
    assert f"another write {first['write_id']} left without an outcome" in again["error"]


@pytest.mark.parametrize("seconds", [0, 90, 150, 600, DAY])
def test_a_file_is_found_and_not_put_there_twice(
    daemon: Daemon, fake: FakeNotion, clock: Clock, sender: Any, seconds: int  # noqa: F811
) -> None:
    clock.runs_ahead(seconds)
    _file_lost(daemon, fake, sender)
    clock.notion += timedelta(minutes=2)

    again, _asked_for_bytes = _again(daemon, sender)

    assert again["ok"] is True and fake.block_ids(P1) == [again["block_id"]], again


@pytest.mark.parametrize("seconds", [-600, -DAY])
def test_a_file_is_not_put_there_twice_where_the_clock_is_behind(
    daemon: Daemon, fake: FakeNotion, clock: Clock, sender: Any, seconds: int  # noqa: F811
) -> None:
    """Its block looks made long after the answer was lost: it is not told for the file's."""
    clock.runs_ahead(seconds)
    _file_lost(daemon, fake, sender)
    clock.notion += timedelta(minutes=2)

    again, asked_for_bytes = _again(daemon, sender)

    assert again["code"] == "outcome_unknown" and not asked_for_bytes, again
    assert len(fake.block_ids(P1)) == 1


@SET_ANEW
def test_a_page_is_found_though_the_clock_was_set_since(
    daemon: Daemon, fake: FakeNotion, clock: Clock, before: int, after: int
) -> None:
    clock.runs_ahead(before)
    _page_lost(daemon, fake, **PAGE)
    clock.notion += timedelta(minutes=20)
    clock.ahead_s = after

    again = create(daemon, **PAGE)

    assert again["ok"] is True and created_ids(fake) == [again["id"]], again


@SET_ANEW
def test_a_comment_is_found_though_the_clock_was_set_since(
    daemon: Daemon, fake: FakeNotion, clock: Clock, before: int, after: int
) -> None:
    clock.runs_ahead(before)
    _comment_lost(daemon, fake, **COMMENT)
    clock.notion += timedelta(minutes=20)
    clock.ahead_s = after

    again = daemon.call(**COMMENT)

    assert again["ok"] is True and _comment_ids(fake) == [again["comment_id"]], again


@pytest.mark.parametrize("seconds", [150, 600, DAY, -600])
def test_a_page_is_found_where_no_answer_told_of_the_clock_before_the_call(
    daemon: Daemon, fake: FakeNotion, clock: Clock, seconds: int
) -> None:
    """As by a daemon just started: its repeat asks Notion who it is, and hears the time."""
    clock.ahead_s = seconds
    lost = _page_lost(daemon, fake, **PAGE)
    assert _kept_ahead(daemon, lost["write_id"]) is None
    clock.notion += timedelta(minutes=2)

    again = create(daemon, **PAGE)

    assert again["ok"] is True and created_ids(fake) == [again["id"]], again


@pytest.mark.parametrize("seconds", [600, -600])
def test_a_page_edited_since_is_still_the_one_made(
    daemon: Daemon, fake: FakeNotion, clock: Clock, seconds: int
) -> None:
    clock.runs_ahead(seconds)
    _page_lost(daemon, fake, **PAGE)
    (made,) = created_ids(fake)
    fake.page(made)["properties"]["Name"]["title"] = text("Edited")
    clock.notion += timedelta(minutes=2)

    again = create(daemon, **PAGE)

    assert again["ok"] is True and again["not_as_asked"] == ["Name"], again
    assert created_ids(fake) == [again["id"]] == [made]


@pytest.mark.parametrize("seconds", [0, 600, -600])
def test_a_page_made_long_after_the_answer_was_lost_is_not_taken(
    daemon: Daemon, fake: FakeNotion, clock: Clock, seconds: int
) -> None:
    """Another program with the same token made it; the call made none."""
    clock.runs_ahead(seconds)
    _page_lost(daemon, fake, landed=False, **PAGE)
    clock.notion += timedelta(minutes=8)
    daemon.client.create_page({"parent": {"data_source_id": DS_MAIN},
                               "properties": {"Name": {"title": text("Another")}}})
    clock.notion += timedelta(minutes=8)

    again = create(daemon, **PAGE)

    assert again["code"] == "ambiguous_retry" and len(created_ids(fake)) == 1, again


@pytest.mark.parametrize(("seconds", "kept"), [
    (0, None), (30, None), (-30, None), (31, 31), (600, 600), (-600, -600)])
def test_a_row_keeps_how_far_the_clock_was_only_where_it_was_far(
    daemon: Daemon, fake: FakeNotion, clock: Clock, seconds: int, kept: int | None
) -> None:
    clock.runs_ahead(seconds)

    keyed = _page_lost(daemon, fake, **PAGE)
    keyless = _page_lost(daemon, fake, properties={"Name": "Fresh"})
    comment = _comment_lost(daemon, fake, **COMMENT)

    assert [_kept_ahead(daemon, lost["write_id"])
            for lost in (keyed, keyless, comment)] == [kept] * 3


@pytest.mark.parametrize("value", ["soon", None, 1.5, True, 10**12, [600]])
@pytest.mark.parametrize("key", ["clock_ahead_s", "clock_ahead_again_s"])
@pytest.mark.parametrize("op", ["create_page", "add_comment"])
def test_another_lost_write_whose_row_is_spoiled_may_have_made_it(
    daemon: Daemon, fake: FakeNotion, clock: Clock, op: str, key: str, value: Any
) -> None:
    """How far its clock was cannot be read, so when it was sent cannot be told."""
    clock.runs_ahead(600)
    lose, asked = {"create_page": (_page_lost, PAGE), "add_comment": (_comment_lost, COMMENT)}[op]
    first = lose(daemon, fake, landed=False, **{**asked, "idempotency_key": "other"})
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET after_json = json_set(after_json, ?, json(?)) "
            "WHERE id = ?", (f"$.{key}", json.dumps(value), first["write_id"]))
    clock.notion += timedelta(hours=2)
    lose(daemon, fake, **asked)
    clock.notion += timedelta(minutes=2)

    again = create(daemon, **PAGE) if op == "create_page" else daemon.call(**COMMENT)

    assert again["code"] == "ambiguous_retry", again
    assert f"another write {first['write_id']} left without an outcome" in again["error"]
