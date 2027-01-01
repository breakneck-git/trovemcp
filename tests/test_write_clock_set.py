"""The clock of this machine set between the calls of a create_page or an add_comment.

`test_write_clock_ahead.py` has a clock that is off, and one set before a repeat. Here it is set
before a lost request is sent again, before a later daemon ends the row, or after the last answer
of Notion's that told of it: what another write or another program made is not answered as this
one's, but where the test says so. Every id, name and value is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import timedelta
from typing import Any, NamedTuple

import pytest
from daemon import DS_MAIN, P1, Daemon, text
from fake_notion import FakeNotion
from test_write_clock_ahead import (
    COMMENT,
    DAY,
    PAGE,
    Clock,
    _comment_ids,
    _comment_lost,
    _page_lost,
    clock,  # noqa: F401 - a fixture
)
from test_write_create import create, created_ids

from trove import db
from trove.sync import write_journal
from trove.sync.page_create import PageCreates


class Op(NamedTuple):
    asked: dict[str, Any]
    lose: Callable[..., dict[str, Any]]
    call: Callable[..., dict[str, Any]]
    made: Callable[[FakeNotion], list[str]]
    names: str


def _page_lost_once_looked(daemon: Daemon, fake: FakeNotion, *, landed: bool = True,
                           **asked: Any) -> dict[str, Any]:
    """As `_page_lost`, but what an earlier call may have made can be looked for first."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=landed,
              then=lambda: fake.fail("/query$", 500, times=99, method="POST"))
    lost = create(daemon, **asked)
    fake.clear_failures()
    assert lost["code"] == "outcome_unknown", lost
    return lost


OPS = {
    "create_page": Op(PAGE, _page_lost_once_looked, lambda d, **a: create(d, **a), created_ids, "id"),
    "add_comment": Op(COMMENT, _comment_lost, lambda d, **a: d.call(**a), _comment_ids,
                      "comment_id"),
}


@pytest.fixture(params=list(OPS))
def op(request: pytest.FixtureRequest) -> Op:
    return OPS[request.param]


def _with_key(op: Op, key: str) -> dict[str, Any]:
    return {**op.asked, "idempotency_key": key}


def _b_is_not_given_what_a_made(daemon: Daemon, fake: FakeNotion, clock: Clock,  # noqa: F811
                                op: Op, first: dict[str, Any]) -> None:
    """Another call made none and lost its answer: its repeat is not answered with the one of
    `first`, and makes none."""
    clock.notion += timedelta(seconds=20)
    op.lose(daemon, fake, landed=False, **_with_key(op, "b"))
    clock.notion += timedelta(minutes=25)

    again = op.call(daemon, **_with_key(op, "b"))

    assert again["code"] == "ambiguous_retry", again
    assert f"another write {first['write_id']} left without an outcome" in again["error"]
    assert len(op.made(fake)) == 1


def _edited(fake: FakeNotion, op: Op) -> str:
    """A person edits the one made."""
    (made,) = op.made(fake)
    if op.names == "id":
        fake.page(made)["properties"]["Name"]["title"] = text("Edited")
    else:
        fake.comments()[0]["rich_text"] = text("Edited")
    return made


def _another_makes_one(daemon: Daemon, op: Op, name: str = "Another",
                       body: str | None = None) -> None:
    """Another program with the same token."""
    if op.names == "id":
        children = [] if body is None else [
            {"type": "paragraph", "paragraph": {"rich_text": text(body)}}]
        daemon.client.create_page({"parent": {"data_source_id": DS_MAIN},
                                   "properties": {"Name": {"title": text(name)}},
                                   **({"children": children} if children else {})})
    else:
        daemon.client.create_comment({"parent": {"page_id": P1}, "rich_text": text("Another")})


@pytest.mark.parametrize(("opened", "again", "now"), [
    (600, 0, 0), (DAY, 0, 0), (600, 0, 600), (0, -600, 600), (-600, -600, -600), (0, 600, 0)])
def test_what_a_write_sent_again_by_another_clock_made_is_not_taken(
    daemon: Daemon, fake: FakeNotion, clock: Clock, op: Op,  # noqa: F811
    opened: int, again: int, now: int
) -> None:
    clock.runs_ahead(opened)
    op.lose(daemon, fake, landed=False, **_with_key(op, "a"))
    clock.notion += timedelta(hours=25)
    clock.runs_ahead(again)
    first = op.lose(daemon, fake, **_with_key(op, "a"))
    clock.runs_ahead(now)

    _b_is_not_given_what_a_made(daemon, fake, clock, op, first)


@pytest.mark.parametrize(("opened", "ended", "now"), [
    (600, 0, 0), (0, -600, -600), (600, -600, -600), (600, 0, 600), (0, -600, 600)])
def test_what_a_write_ended_by_the_next_daemon_made_is_not_taken(
    daemon: Daemon, fake: FakeNotion, clock: Clock, op: Op,  # noqa: F811
    opened: int, ended: int, now: int
) -> None:
    clock.runs_ahead(opened)
    first = op.lose(daemon, fake, **_with_key(op, "a"))
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = 'pending', reason = NULL, "
                            "finished_at = NULL WHERE id = ?", (first["write_id"],))
    clock.notion += timedelta(seconds=20)
    clock.runs_ahead(ended)
    assert write_journal.close_stopped(daemon.conn) == 1
    clock.runs_ahead(now)

    _b_is_not_given_what_a_made(daemon, fake, clock, op, first)


@pytest.mark.parametrize(("told", "since", "now"), [
    (600, 0, 0), (DAY, 0, 0), (0, 600, 600), (0, -600, -600), (600, 0, 600), (-600, 0, -600)])
def test_what_a_write_made_by_a_clock_no_answer_told_of_is_not_taken(
    daemon: Daemon, fake: FakeNotion, clock: Clock, op: Op,  # noqa: F811
    told: int, since: int, now: int
) -> None:
    """The clock was set between the last answer and the call."""
    clock.runs_ahead(told)
    clock.ahead_s = since
    first = op.lose(daemon, fake, **_with_key(op, "a"))
    clock.runs_ahead(now)

    _b_is_not_given_what_a_made(daemon, fake, clock, op, first)


@pytest.mark.parametrize("unsent", [False, True])
@pytest.mark.parametrize(("opened", "again"), [(600, 0), (DAY, 0), (0, -600), (600, -600)])
def test_one_sent_again_by_another_clock_and_edited_since_is_still_its_own(
    daemon: Daemon, fake: FakeNotion, clock: Clock, op: Op,  # noqa: F811
    opened: int, again: int, unsent: bool
) -> None:
    clock.runs_ahead(opened)
    first = op.lose(daemon, fake, landed=False, **op.asked)
    if unsent:  # a bug ended it before its request went
        with daemon.conn:
            daemon.conn.execute(
                "UPDATE writes SET state = 'failed', reason = 'RuntimeError', after_json = "
                "json_set(after_json, '$.unsent', json('true')) WHERE id = ?",
                (first["write_id"],))
    clock.notion += timedelta(hours=25)
    clock.runs_ahead(again)
    op.lose(daemon, fake, **op.asked)
    made = _edited(fake, op)
    clock.notion += timedelta(minutes=5)

    answer = op.call(daemon, **op.asked)

    assert answer["ok"] is True and answer["not_as_asked"], answer
    assert op.made(fake) == [answer[op.names]] == [made]
    (row,) = daemon.writes()
    assert row["state"] == "done"


@pytest.mark.parametrize("told", [True, False])
@pytest.mark.parametrize("sent_again", [False, True])
def test_one_another_made_after_a_clock_behind_was_set_right_is_not_taken(
    daemon: Daemon, fake: FakeNotion, clock: Clock, op: Op,  # noqa: F811
    sent_again: bool, told: bool
) -> None:
    """The clock was ten minutes behind; the one another made is of eight after the loss."""
    clock.runs_ahead(-600)
    if sent_again:
        op.lose(daemon, fake, landed=False, **op.asked)
        clock.notion += timedelta(hours=25)
    if told:
        clock.runs_ahead(0)
    else:
        clock.ahead_s = 0
    op.lose(daemon, fake, landed=False, **op.asked)
    clock.notion += timedelta(minutes=8)
    _another_makes_one(daemon, op)
    clock.notion += timedelta(minutes=25)

    again = op.call(daemon, **op.asked)

    assert again["code"] == "ambiguous_retry" and len(op.made(fake)) == 1, again


def test_a_row_sent_again_keeps_both_clocks(
    daemon: Daemon, fake: FakeNotion, clock: Clock, op: Op  # noqa: F811
) -> None:
    """Its `created_at` stays that of the first clock, by which the first one is looked for."""
    clock.runs_ahead(600)
    op.lose(daemon, fake, landed=False, **op.asked)
    clock.notion += timedelta(hours=1)
    clock.runs_ahead(0)
    op.lose(daemon, fake, landed=False, **op.asked)

    (row,) = daemon.writes()
    kept = json.loads(row["after_json"])
    assert (kept["clock_ahead_s"], kept["clock_ahead_again_s"]) == (600, 0)


@pytest.mark.parametrize("seconds", [600, DAY])
def test_a_daemon_just_started_hears_the_time_before_it_looks_for_a_page(
    daemon: Daemon, fake: FakeNotion, clock: Clock, seconds: int  # noqa: F811
) -> None:
    """The row tells nothing of the clock, nor did any answer yet."""
    clock.ahead_s = seconds
    _page_lost(daemon, fake, **PAGE)
    daemon.client._ahead_s = 0.0
    daemon.service._page_creates._bot_id = None
    clock.notion += timedelta(minutes=2)

    again = create(daemon, **PAGE)

    assert again["ok"] is True and created_ids(fake) == [again["id"]], again


def test_what_a_write_of_an_earlier_version_made_is_not_taken(
    daemon: Daemon, fake: FakeNotion, clock: Clock, op: Op  # noqa: F811
) -> None:
    """Its row says nothing of the clock."""
    clock.runs_ahead(600)
    first = op.lose(daemon, fake, **_with_key(op, "a"))
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = json_remove(after_json, "
                            "'$.clock_ahead_s') WHERE id = ?", (first["write_id"],))

    _b_is_not_given_what_a_made(daemon, fake, clock, op, first)


def _broke_once_sent(daemon: Daemon, write_id: int) -> None:
    """As a daemon ends the row that broke once the request went."""
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = 'failed', reason = ? WHERE id = ?",
                            (write_journal.landed_then_failed(RuntimeError()), write_id))


def _days_later_trimmed(daemon: Daemon, clock: Clock) -> int:  # noqa: F811
    """Three days on, [sync] writes_keep_days of one: how many rows lost their bodies."""
    clock.notion += timedelta(days=3)
    cut = db.stamp(clock.here() - timedelta(days=1))
    return write_journal.trim_past_keep(daemon.conn, cut, db.utc_now())


def test_what_a_write_with_no_key_made_is_not_taken_once_its_row_is_past_the_keep(
    daemon: Daemon, fake: FakeNotion, clock: Clock, op: Op  # noqa: F811
) -> None:
    """The row, `failed` once its request went, is trimmed, and the clock was set right since."""
    clock.runs_ahead(600)
    first = op.lose(daemon, fake, **{**op.asked, "idempotency_key": None})
    _broke_once_sent(daemon, first["write_id"])
    clock.notion += timedelta(seconds=20)
    op.lose(daemon, fake, landed=False, **_with_key(op, "b"))
    clock.runs_ahead(0)
    assert _days_later_trimmed(daemon, clock) == 1

    again = op.call(daemon, **_with_key(op, "b"))

    assert again["code"] == "ambiguous_retry", again
    assert f"another write {first['write_id']} left without an outcome" in again["error"]


def test_a_row_with_a_key_that_broke_once_sent_keeps_both_clocks_past_the_keep(
    daemon: Daemon, fake: FakeNotion, clock: Clock, op: Op  # noqa: F811
) -> None:
    """By them its own, edited since, is found days later."""
    clock.runs_ahead(600)
    op.lose(daemon, fake, landed=False, **op.asked)
    clock.notion += timedelta(hours=25)
    clock.runs_ahead(-600)
    lost = op.lose(daemon, fake, **op.asked)
    _broke_once_sent(daemon, lost["write_id"])
    made = _edited(fake, op)

    assert _days_later_trimmed(daemon, clock) == 0
    (row,) = daemon.writes()
    kept = json.loads(row["after_json"])
    assert (kept["clock_ahead_s"], kept["clock_ahead_again_s"]) == (600, -600)
    answer = op.call(daemon, **op.asked)

    assert answer["ok"] is True and answer["not_as_asked"], answer
    assert op.made(fake) == [answer[op.names]] == [made]


def test_one_edited_since_is_still_its_own_though_the_clock_ran_ahead_after(
    daemon: Daemon, fake: FakeNotion, clock: Clock, op: Op  # noqa: F811
) -> None:
    clock.runs_ahead(0)
    op.lose(daemon, fake, **op.asked)
    made = _edited(fake, op)
    clock.notion += timedelta(minutes=5)
    clock.runs_ahead(600)

    answer = op.call(daemon, **op.asked)

    assert answer["ok"] is True and answer["not_as_asked"], answer
    assert op.made(fake) == [answer[op.names]] == [made]


def test_what_the_first_request_made_is_found_though_it_was_listed_only_later(
    daemon: Daemon, fake: FakeNotion, clock: Clock, op: Op  # noqa: F811
) -> None:
    """The look before the request was sent again did not see it, and the clock was set since."""
    clock.runs_ahead(DAY)
    sent = clock.notion
    op.lose(daemon, fake, landed=False, **op.asked)
    clock.notion += timedelta(hours=25)
    clock.runs_ahead(0)
    op.lose(daemon, fake, landed=False, **op.asked)
    _another_makes_one(daemon, op)
    (made,) = op.made(fake)
    one = fake.page(made) if op.names == "id" else fake.comments()[0]
    one["created_time"] = sent.strftime("%Y-%m-%dT%H:%M:00.000Z")
    clock.notion += timedelta(minutes=5)

    answer = op.call(daemon, **op.asked)

    assert answer["ok"] is True and op.made(fake) == [answer[op.names]] == [made], answer


@pytest.mark.parametrize("held", [None, "spoiled", "[1]"])
def test_a_row_that_cannot_keep_the_clock_is_sent_again_all_the_same(
    daemon: Daemon, fake: FakeNotion, clock: Clock, op: Op, held: str | None  # noqa: F811
) -> None:
    clock.runs_ahead(0)
    lost = op.lose(daemon, fake, landed=False, **op.asked)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (held, lost["write_id"]))
    clock.notion += timedelta(minutes=5)

    again = op.call(daemon, **op.asked)

    assert again["ok"] is True and op.made(fake) == [again[op.names]], again


def _told_it_may_be_of_before(answer: dict[str, Any], op: Op, found: str, *differs: str) -> None:
    """Refused for the one thing the clock leaves open, and told so in words that hold."""
    assert answer["code"] == "ambiguous_retry", answer
    what = "page" if op.names == "id" else "comment"
    assert f"{what} {found} could be the one it made, or one made before the call" in (
        answer["error"]), answer
    said = f"it is not what was asked ({', '.join(differs)})"
    assert (said in answer["error"]) if differs else ("not what was asked" not in answer["error"])
    assert "more than one" not in answer["error"] and "after the answer" not in answer["error"]


@pytest.mark.parametrize(("now", "minutes"), [(600, 4), (600, 9), (300, 4)])
def test_one_another_made_before_the_call_is_not_taken_though_the_clock_ran_ahead_since(
    daemon: Daemon, fake: FakeNotion, clock: Clock, op: Op,  # noqa: F811
    now: int, minutes: int
) -> None:
    """Another program with the token made it; the call made none."""
    clock.runs_ahead(0)
    _another_makes_one(daemon, op)
    (theirs,) = op.made(fake)
    clock.notion += timedelta(minutes=minutes)
    op.lose(daemon, fake, landed=False, **op.asked)
    clock.notion += timedelta(minutes=15)
    clock.runs_ahead(now)

    for _ in range(2):  # the row is kept: the next one is told the same
        again = op.call(daemon, **op.asked)

        _told_it_may_be_of_before(again, op, theirs, "Name" if op.names == "id" else "text")
        assert op.made(fake) == [theirs]
    (row,) = daemon.writes()
    assert (row["state"], row["reason"]) == ("unknown", "ambiguous_retry")


def _revert(daemon: Daemon, answer: dict[str, Any], **extra: Any) -> dict[str, Any]:
    daemon.mark = len(daemon.fake.requests)
    return daemon.revert(answer["write_id"], profile="wide", **extra)


def _left_by_a_revert(daemon: Daemon, fake: FakeNotion, answer: dict[str, Any]) -> None:
    """The revert is refused, in a dry run too, with nothing sent, and says what to do."""
    for dry in (True, False):
        refused = _revert(daemon, answer, dry_run=dry)
        assert refused.get("code") == "version_conflict" and daemon.sent() == [], refused
        assert f"trash_page page_id={answer['id']} with expected_version" in refused["error"]
    assert not fake.page(answer["id"])["in_trash"]


@pytest.mark.parametrize("body", [None, "a line"], ids=["no body", "a body"])
@pytest.mark.parametrize("stopped", [False, True], ids=["at once", "once its row knew the page"])
@pytest.mark.parametrize(("now", "minutes"), [(600, 4), (600, 9), (300, 4), (DAY, 9)])
def test_the_same_page_another_made_before_the_call_is_left_by_a_revert(
    daemon: Daemon, fake: FakeNotion, clock: Clock, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    now: int, minutes: int, stopped: bool, body: str | None
) -> None:
    """Another program with the token made all the call asked, and the call made none: by the
    clock, set ahead since, it may be the one of the call, and is answered as that."""
    asked = {**PAGE, **({"body": body} if body else {})}
    clock.runs_ahead(0)
    _another_makes_one(daemon, OPS["create_page"], "Fresh", body)
    (theirs,) = created_ids(fake)
    clock.notion += timedelta(minutes=minutes)
    _page_lost_once_looked(daemon, fake, landed=False, **asked)
    clock.notion += timedelta(minutes=15)
    clock.runs_ahead(now)
    if stopped:  # the next call takes the page by its id
        with monkeypatch.context() as broken:
            broken.setattr(PageCreates, "_filled_since", lambda *_: 1 / 0)
            create(daemon, **asked)
        (row,) = daemon.writes()
        assert (row["target_id"], row["state"]) == (theirs, "failed"), row

    answer = create(daemon, **asked)

    assert answer["id"] == theirs and answer["created"] is False, answer
    assert "not_as_asked" not in answer and created_ids(fake) == [theirs], answer
    _left_by_a_revert(daemon, fake, answer)


def test_its_own_page_is_left_by_a_revert_where_no_answer_had_told_of_a_clock_ahead(
    daemon: Daemon, fake: FakeNotion, clock: Clock  # noqa: F811
) -> None:
    """Nothing tells it from one another program made. What the refusal says to do does it."""
    clock.ahead_s = 600
    _page_lost_once_looked(daemon, fake, **PAGE)
    clock.notion += timedelta(minutes=15)
    clock.runs_ahead(600)

    answer = create(daemon, **PAGE)

    assert answer["ok"] is True and created_ids(fake) == [answer["id"]], answer
    _left_by_a_revert(daemon, fake, answer)
    gone = daemon.call(op="trash_page", profile="wide", page_id=answer["id"],
                       expected_version=answer["version"])
    assert gone["ok"] is True and fake.page(answer["id"])["in_trash"], gone


@pytest.mark.parametrize(("then", "now"), [
    (0, 0), (0, 600), (0, DAY), (600, 600), (600, 0), (600, DAY), (-600, 600), (-600, -600)])
def test_its_own_page_is_trashed_by_a_revert_where_an_answer_had_told_of_the_clock(
    daemon: Daemon, fake: FakeNotion, clock: Clock, then: int, now: int  # noqa: F811
) -> None:
    clock.runs_ahead(then)
    _page_lost_once_looked(daemon, fake, **PAGE)
    clock.notion += timedelta(minutes=15)
    clock.runs_ahead(now)

    answer = create(daemon, **PAGE)

    assert answer["created"] is False and created_ids(fake) == [answer["id"]], answer
    assert _revert(daemon, answer)["ok"] is True and fake.page(answer["id"])["in_trash"]


def test_a_page_found_by_the_call_that_lost_its_answer_is_trashed_by_a_revert(
    daemon: Daemon, fake: FakeNotion, clock: Clock  # noqa: F811
) -> None:
    """The lost answer is the first to tell of a clock ahead, and its row is of this clock."""
    clock.ahead_s = 600
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)

    answer = create(daemon, **PAGE)

    assert answer["ok"] is True and created_ids(fake) == [answer["id"]], answer
    assert _revert(daemon, answer)["ok"] is True and fake.page(answer["id"])["in_trash"]


def test_one_another_made_before_the_call_is_not_taken_by_a_clock_behind_all_along(
    daemon: Daemon, fake: FakeNotion, clock: Clock, op: Op  # noqa: F811
) -> None:
    clock.runs_ahead(-600)
    _another_makes_one(daemon, op)
    (theirs,) = op.made(fake)
    clock.notion += timedelta(minutes=4)
    op.lose(daemon, fake, landed=False, **op.asked)
    clock.notion += timedelta(minutes=15)

    again = op.call(daemon, **op.asked)

    _told_it_may_be_of_before(again, op, theirs, "Name" if op.names == "id" else "text")
    assert "the clock of this host is off or was set since" in again["error"], again
    assert op.made(fake) == [theirs]


@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize(("told", "now"), [(-600, -600), (-600, -150), (-150, -150), (-DAY, -DAY)])
def test_a_page_made_while_a_clock_behind_was_right_is_not_made_twice(
    daemon: Daemon, fake: FakeNotion, clock: Clock, told: int, now: int,  # noqa: F811
    edited: bool
) -> None:
    """The clock was right at the call, which no answer told of, and is behind again."""
    op = OPS["create_page"]
    clock.runs_ahead(told)
    clock.ahead_s = 0
    op.lose(daemon, fake, **op.asked)
    (made,) = op.made(fake)
    if edited:
        _edited(fake, op)
    clock.notion += timedelta(minutes=40)
    clock.runs_ahead(now)

    again = op.call(daemon, **op.asked)

    _told_it_may_be_of_before(again, op, made, *(["Name"] if edited else []))
    assert op.made(fake) == [made]


def test_a_comment_made_while_a_clock_behind_was_right_is_found(
    daemon: Daemon, fake: FakeNotion, clock: Clock  # noqa: F811
) -> None:
    """Its call reads the page before it opens its row, and hears the time by that."""
    op = OPS["add_comment"]
    clock.runs_ahead(-600)
    clock.ahead_s = 0
    op.lose(daemon, fake, **op.asked)
    clock.notion += timedelta(minutes=40)
    clock.runs_ahead(-600)

    again = op.call(daemon, **op.asked)

    assert again["ok"] is True and op.made(fake) == [again["comment_id"]], again


def test_a_clock_as_good_as_right_is_taken_for_right(
    daemon: Daemon, fake: FakeNotion, clock: Clock, op: Op  # noqa: F811
) -> None:
    """Another program made one in the last minute that twenty seconds more would take in."""
    _another_makes_one(daemon, op)
    (theirs,) = op.made(fake)
    clock.notion += timedelta(minutes=2)
    clock.runs_ahead(20)
    op.lose(daemon, fake, **op.asked)
    clock.notion += timedelta(minutes=5)

    again = op.call(daemon, **op.asked)

    assert again["ok"] is True and "not_as_asked" not in again, again
    assert sorted(op.made(fake)) == sorted([theirs, again[op.names]])


def test_a_page_sent_again_and_edited_at_once_is_its_own_in_the_same_call(
    daemon: Daemon, fake: FakeNotion, clock: Clock  # noqa: F811
) -> None:
    """The answer lost long before is not the one this page is held to."""
    op = OPS["create_page"]
    clock.runs_ahead(0)
    op.lose(daemon, fake, landed=False, **op.asked)
    clock.notion += timedelta(hours=25)
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True, then=lambda: fake.fail(
        "/query$", 500, times=1, method="POST", then=lambda: _edited(fake, op)))

    again = op.call(daemon, **op.asked)

    assert again["ok"] is True and again["not_as_asked"] == ["Name"], again
    assert op.made(fake) == [again["id"]]


def test_one_sent_again_and_never_closed_is_not_sent_a_third_time_at_once(
    daemon: Daemon, fake: FakeNotion, clock: Clock, op: Op  # noqa: F811
) -> None:
    """Notion may not list yet what the second request made, though the first is a day old."""
    clock.runs_ahead(0)
    op.lose(daemon, fake, landed=False, **op.asked)
    clock.notion += timedelta(hours=25)
    sent: list[dict[str, Any]] = []
    fake.fail("^/v1/pages$" if op.names == "id" else "^/v1/comments$", 400, times=1,
              method="POST", then=lambda: sent.extend(map(dict, daemon.writes())))
    op.call(daemon, **op.asked)
    (row,) = sent
    assert row["state"] == "pending", row
    with daemon.conn:  # as it was while the request was on its way
        daemon.conn.execute(
            "UPDATE writes SET state = 'pending', reason = NULL, finished_at = ?, "
            "idempotency_key = ? WHERE id = ?",
            (row["finished_at"], row["idempotency_key"], row["id"]))
    clock.notion += timedelta(seconds=20)

    again = op.call(daemon, **op.asked)

    assert again["code"] == "outcome_unknown" and "retry not before 40 s" in again["error"], again
    assert op.made(fake) == []
