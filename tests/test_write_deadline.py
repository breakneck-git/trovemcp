"""A write is not sent once its answer would come after the caller stopped waiting for it,
where the same call made again has the time: a pause Notion asks for that ends too late is not
waited out, and nothing is written. Once something of the write landed, or may have, it goes on.

Time is counted, not waited: each request takes what a test says. Every id and text is invented.
"""

from __future__ import annotations

import dataclasses
import os
import threading
import time
from collections.abc import Callable

import fake_notion
import pytest
from daemon import DS_MAIN, MAIN, P1, P2, Daemon, page_id
from fake_notion import FakeNotion
from test_body import block
from test_read_body import _put
from test_update_edited_since import _props, _start, _update
from test_write_admin import stored_hash
from test_write_move import move_daemon  # noqa: F401 - the fixture `daemon`

from trove import db
from trove.sync import passes
from trove.write_protocol import (
    ANSWER_MARGIN_S,
    ANSWER_TIMEOUT_S,
    GET_COST_S,
    PATCH_COST_S,
    SLOWED_MAX,
    too_late,
)

WHOLE = ANSWER_TIMEOUT_S - ANSWER_MARGIN_S
NOTHING = "this call wrote nothing"


class Spent:
    """The seconds of a test, on top of those that pass."""

    def __init__(self) -> None:
        self.s = 0.0

    def more(self, seconds: float) -> None:
        self.s += seconds


@pytest.fixture
def spent(daemon: Daemon, monkeypatch: pytest.MonkeyPatch) -> Spent:
    real, spent = time.monotonic, Spent()
    monkeypatch.setattr(time, "monotonic", lambda: real() + spent.s)
    monkeypatch.setattr(daemon.client, "_clock", time.monotonic)
    monkeypatch.setattr(daemon.client, "_sleep", spent.more)
    # The seconds of a request are added before its answer comes: it is not given up for them.
    monkeypatch.setattr(daemon.client, "_request_s", 1e6)
    return spent


@pytest.fixture
def still(spent: Spent, daemon: Daemon, monkeypatch: pytest.MonkeyPatch) -> None:
    """The seconds that pass left out: a test within a second or two of a limit."""
    at = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: at + spent.s)
    monkeypatch.setattr(daemon.client, "_clock", time.monotonic)


def _call(op: str, **request: object) -> Callable[[Daemon], Callable[[], dict]]:
    return lambda d: lambda: d.call(op=op, profile="mover", **request)


def _page(d: Daemon) -> Callable[[], dict]:
    return lambda: d.call(op="update_page", profile="mover", page_id=P1,
                          expected_version=d.version(P1), properties={"Name": "Ours"})


def _schema(d: Daemon) -> Callable[[], dict]:
    held = stored_hash(d)
    return lambda: d.call(op="update_schema", profile="mover", collection="example_db",
                          expected_schema_hash=held,
                          changes=[{"op": "set_title", "title": "Ours"}])


def _view(d: Daemon) -> Callable[[], dict]:
    made = d.call(op="create_view", profile="mover", collection="example_db", name="Board",
                  type="table")
    assert made["ok"] is True, made
    return _call("update_view", view_id=made["view"]["id"], name="Ours")(d)


# By the write: the call, and its request.
WRITES: dict[str, tuple[Callable[[Daemon], Callable[[], dict]], str, str]] = {
    "update_page": (_page, "PATCH", f"^/v1/pages/{P1}$"),
    "trash_page": (_call("trash_page", page_id=P1), "PATCH", f"^/v1/pages/{P1}$"),
    "create_page": (_call("create_page", parent={"collection": "example_db"},
                          properties={"Name": "Ours"}), "POST", "^/v1/pages$"),
    "add_comment": (_call("add_comment", page_id=P1, text="Ours"), "POST", "^/v1/comments$"),
    "move_page": (_call("move_page", page_id=P2, parent={"collection": "other_db"}),
                  "POST", f"^/v1/pages/{P2}/move$"),
    "update_schema": (_schema, "PATCH", f"^/v1/data_sources/{DS_MAIN}$"),
    "update_database": (_call("update_database", collection="example_db", title="Ours"),
                        "PATCH", "^/v1/databases/"),
    "update_view": (_view, "PATCH", "^/v1/views/"),
    "apply_template": (_call("apply_template", page_id=P1, template="default"),
                       "PATCH", f"^/v1/pages/{P1}$"),
}
ALL = pytest.mark.parametrize("by", WRITES)
# Those that read before their request where nothing else is asked of them.
READ_FIRST = pytest.mark.parametrize("by", [by for by in WRITES if by != "create_page"])


def _sent(fake: FakeNotion, mark: int) -> list[tuple[str, str]]:
    """The requests since `mark` that write."""
    return [(m, p) for m, p, _b, _h in fake.requests[mark:]
            if m in ("PATCH", "DELETE") or (m == "POST" and not p.endswith("/query"))]


# -- a pause Notion asks for ------------------------------------------------------------


@ALL
def test_a_long_pause_at_the_write_is_not_waited_out(
        daemon: Daemon, fake: FakeNotion, spent: Spent, by: str) -> None:
    prepared, method, path = WRITES[by]
    write = prepared(daemon)
    fake.fail(path, 429, 1, method=method, retry_after="200", code="rate_limited")
    mark = len(fake.requests)

    answer = write()

    assert answer["code"] == "notion_error", answer
    assert "asked to wait 200 s" in answer["error"] and NOTHING in answer["error"], answer
    assert spent.s < 1
    assert len(_sent(fake, mark)) == 1
    assert daemon.writes()[-1]["state"] == "failed"
    # The turns are given back, and nothing of it stands in the way of the next.
    assert write()["ok"] is True


@READ_FIRST
def test_a_long_pause_at_a_read_before_it_is_not_waited_out(
        daemon: Daemon, fake: FakeNotion, spent: Spent, by: str) -> None:
    write = WRITES[by][0](daemon)
    fake.fail("^/v1/", 429, 1, method="GET", retry_after="200", code="rate_limited")
    mark = len(fake.requests)

    answer = write()

    assert answer["code"] == "notion_error" and NOTHING in answer["error"], answer
    assert spent.s < 1
    assert _sent(fake, mark) == []
    assert write()["ok"] is True


@READ_FIRST
def test_a_short_pause_is_waited_out_and_the_write_lands(
        daemon: Daemon, fake: FakeNotion, spent: Spent, by: str) -> None:
    write = WRITES[by][0](daemon)
    fake.fail("^/v1/", 429, 1, method="GET", retry_after="5", code="rate_limited")

    answer = write()

    assert answer["ok"] is True, answer
    assert 5 <= spent.s < 6


def test_a_short_pause_at_the_write_is_waited_out_and_it_lands(
        daemon: Daemon, fake: FakeNotion, spent: Spent) -> None:
    fake.fail(f"^/v1/pages/{P1}$", 429, 1, method="PATCH", retry_after="5", code="rate_limited")

    answer = _page(daemon)()

    assert answer["ok"] is True, answer
    assert 5 <= spent.s < 6


def test_a_pause_after_a_5xx_is_not_waited_out_either(
        daemon: Daemon, fake: FakeNotion, spent: Spent) -> None:
    """The time went before it, on a try that hung."""
    fake.fail("^/v1/", 503, 1, method="GET", then=lambda: spent.more(WHOLE))
    mark = len(fake.requests)

    answer = _page(daemon)()

    assert answer["code"] == "notion_error" and NOTHING in answer["error"], answer
    assert "HTTP 503" in answer["error"], answer
    assert len(fake.requests) - mark == 1


def test_a_dry_run_is_held_to_it_and_a_read_of_views_is_not(
        daemon: Daemon, fake: FakeNotion, spent: Spent) -> None:
    fake.fail("^/v1/", 429, 2, method="GET", retry_after="200", code="rate_limited")

    dry = daemon.call(op="trash_page", profile="mover", page_id=P1, dry_run=True)
    assert dry["code"] == "notion_error" and spent.s < 1, dry

    views = daemon.call(op="list_views", profile="mover", collection="example_db")
    assert views["ok"] is True and spent.s >= 200, views


# -- the time spent before the write -----------------------------------------------------


@pytest.mark.parametrize(("seconds", "goes"), [
    (WHOLE - PATCH_COST_S - 1, True), (WHOLE - PATCH_COST_S + 1, False)])
def test_slow_reads_leave_no_time_for_the_write(
        daemon: Daemon, fake: FakeNotion, spent: Spent, seconds: float, goes: bool) -> None:
    slow = [seconds]
    fake.slow("GET", lambda: spent.more(slow.pop() if slow else 0))
    mark = len(fake.requests)
    comment = WRITES["add_comment"][0](daemon)

    answer = comment()

    if goes:
        assert answer["ok"] is True, answer
        return
    assert answer["code"] == "notion_error", answer
    assert "not sent" in answer["error"] and NOTHING in answer["error"], answer
    assert _sent(fake, mark) == []
    assert comment()["ok"] is True


def test_the_look_before_a_repeat_may_take_the_time_of_it(
        daemon: Daemon, fake: FakeNotion, spent: Spent) -> None:
    """The PATCH was refused by a 429 and the pause waited out; the look after it hung."""
    fake.fail(f"^/v1/pages/{P1}$", 429, 1, method="PATCH", retry_after="5", code="rate_limited",
              then=lambda: fake.slow("GET", lambda: spent.more(WHOLE)))
    mark = len(fake.requests)

    answer = _page(daemon)()

    assert answer["code"] == "notion_error" and NOTHING in answer["error"], answer
    assert len(_sent(fake, mark)) == 1


# -- once something landed ---------------------------------------------------------------


def test_a_replace_is_done_to_the_end_whatever_notion_asks_after_its_first_request(
        daemon: Daemon, fake: FakeNotion, spent: Spent) -> None:
    _put(fake, P1, [block("paragraph", "Old")])
    read = daemon.read_ok()
    fake.fail("^/v1/blocks/", 429, 1, method="DELETE", retry_after="200", code="rate_limited")

    answer = daemon.call(op="replace_body", profile="mover", page_id=P1, markdown="New\n",
                         expected_body_version=read["body_version"])

    assert answer["ok"] is True, answer
    assert spent.s >= 200
    assert daemon.read_ok()["markdown"] == "New\n"


def test_the_look_after_a_lost_answer_waits_as_long_as_notion_asks(
        daemon: Daemon, fake: FakeNotion, spent: Spent) -> None:
    """The write may have landed: that it wrote nothing would not be true."""
    fake.fail(f"^/v1/pages/{P1}$", 502, 1, method="PATCH", applied=True, then=lambda: fake.fail(
        "^/v1/", 429, 1, method="GET", retry_after="200", code="rate_limited"))
    mark = len(fake.requests)

    answer = _page(daemon)()

    assert answer["ok"] is True, answer
    assert spent.s >= 200
    assert len(_sent(fake, mark)) == 1


def test_a_retry_with_the_key_does_not_say_that_the_write_before_did_not_land(
        daemon: Daemon, fake: FakeNotion, spent: Spent) -> None:
    def make() -> dict:
        return daemon.call(op="create_page", profile="mover", idempotency_key="k",
                           parent={"collection": "example_db"}, properties={"Name": "Ours"})

    fake.fail("^/v1/pages$", 502, 1, method="POST", applied=True)
    fake.fail("/query$", 503, 9)
    first = make()
    assert first["code"] == "outcome_unknown", first
    fake.clear_failures()
    fake.fail("/query$", 429, 1, retry_after="200", code="rate_limited")
    before = spent.s

    answer = make()

    assert answer["ok"] is False and spent.s - before < 1, answer
    assert "may have landed" in answer["error"], answer
    fake.clear_failures()
    again = make()
    assert again["ok"] is True, again


# -- the lists of the page, read again after the write -----------------------------------


def _long(d: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, requests: int) -> None:
    """A page with a people list read whole by `requests` requests, each at its price."""
    sync = dataclasses.replace(d.settings.sync, relation_page_limit=200)
    settings = dataclasses.replace(d.settings, sync=sync)
    for owner in (d.service, d.service._page_writes):
        if hasattr(owner, "_settings"):
            monkeypatch.setattr(owner, "_settings", settings)
    d.settings = settings
    _props(fake)["Who"]["people"] = [
        {"object": "user", "id": page_id(10000 + i)}
        for i in range(requests * fake_notion.PROPERTY_PAGE_SIZE)]
    fake.cut_long_lists()
    passes.full_pass(d.conn, d.client, d.settings, MAIN, db.utc_now())


def _priced(fake: FakeNotion, spent: Spent, times: float = 1.0) -> None:
    fake.slow("GET", lambda: spent.more(GET_COST_S * times))
    fake.slow("PATCH", lambda: spent.more(PATCH_COST_S))


def test_a_write_is_not_sent_where_the_reads_after_it_would_end_too_late(
        daemon: Daemon, fake: FakeNotion, spent: Spent, monkeypatch: pytest.MonkeyPatch) -> None:
    _long(daemon, fake, monkeypatch, 60)
    _priced(fake, spent)
    # Two tries that hang.
    fake.fail("/properties/", 503, 2, method="GET", then=lambda: spent.more(30))
    mark = len(fake.requests)

    answer = _page(daemon)()

    assert answer["code"] == "notion_error" and NOTHING in answer["error"], answer
    assert _sent(fake, mark) == []
    before = spent.s
    again = _page(daemon)()
    assert again["ok"] is True, again
    assert spent.s - before < ANSWER_TIMEOUT_S


@pytest.mark.parametrize("requests", [60, 100])
def test_a_long_list_alone_stops_no_write(
        daemon: Daemon, fake: FakeNotion, spent: Spent, monkeypatch: pytest.MonkeyPatch,
        requests: int) -> None:
    """Made again, the call would take as long: it is not refused for ever."""
    _long(daemon, fake, monkeypatch, requests)
    _priced(fake, spent)

    answer = _page(daemon)()

    assert answer["ok"] is True, answer


@pytest.mark.parametrize(("times", "goes"), [(1, True), (1.5, False)])
def test_the_reads_after_the_write_are_reckoned_at_the_pace_of_those_before(
        daemon: Daemon, fake: FakeNotion, spent: Spent, monkeypatch: pytest.MonkeyPatch,
        times: float, goes: bool) -> None:
    """Read three times, before the write, after the pause and after the write, the page and
    its lists would take 167 s with the pause at half as much again as their price."""
    _long(daemon, fake, monkeypatch, 40)
    _priced(fake, spent, times)
    fake.fail(f"^/v1/pages/{P1}$", 429, 1, method="PATCH", retry_after="20",
              code="rate_limited")

    answer = _page(daemon)()

    assert (answer.get("code") != "notion_error") is goes, answer
    again = _page(daemon)()
    assert again["ok"] is True, again


@pytest.mark.parametrize("at", ["the write", "a list before it"])
@pytest.mark.parametrize(("requests", "pause", "goes"), [
    (75, 0, True), (90, 0, True), (61, 10, True), (62, 10, "a list before it"),
    (63, 10, False), (70, 10, False), (75, 2, False), (75, 10, False), (90, 10, False)])
def test_the_page_read_again_after_a_pause_is_reckoned_with(
        daemon: Daemon, fake: FakeNotion, spent: Spent, still: None,
        monkeypatch: pytest.MonkeyPatch, requests: int, pause: int, goes: bool | str,
        at: str) -> None:
    """However short the pause, the lists are read once more for it. With 75 requests the answer
    would come past the 180 s, and with 70 a second before them, no margin left; a call made
    again has the time. The most that fit are 61, and one more where the pause is no PATCH's,
    for that one is sent once."""
    _long(daemon, fake, monkeypatch, requests)
    _priced(fake, spent)
    if pause:
        method, path = ("PATCH", f"^/v1/pages/{P1}$") if at == "the write" \
            else ("GET", "/properties/")
        fake.fail(path, 429, 1, method=method, retry_after=str(pause), code="rate_limited")
    mark = len(fake.requests)

    answer = _page(daemon)()

    if goes in (True, at):
        assert answer["ok"] is True, answer
        assert spent.s < WHOLE
        return
    assert answer["code"] == "notion_error" and NOTHING in answer["error"], answer
    # Told before the lists are read again, not once they were.
    assert sum("/properties/" in p for _m, p, *_ in fake.requests[mark:]) <= requests + 1
    before = spent.s
    again = _page(daemon)()
    assert again["ok"] is True, again
    assert spent.s - before < ANSWER_TIMEOUT_S


@pytest.mark.parametrize(("requests", "pause", "goes"), [
    (56, 5, False), (60, 5, False), (105, 20, True)])
def test_a_look_taken_anew_for_a_second_pause_is_time_lost(
        daemon: Daemon, fake: FakeNotion, spent: Spent, still: None,
        monkeypatch: pytest.MonkeyPatch, requests: int, pause: int, goes: bool) -> None:
    """The PATCH waits 2 s, and the last request of the look after it `pause`: the lists are
    read a third time before the write, and would be a fourth after it. A call made again reads
    them twice. With 105 requests that alone leaves no margin: refused, it would be for ever."""
    _long(daemon, fake, monkeypatch, requests)
    _priced(fake, spent)
    fake.fail(f"^/v1/pages/{P1}$", 429, 1, method="PATCH", retry_after="2", code="rate_limited",
              then=lambda: fake.fail("/properties/", 429, 1, method="GET",
                                     retry_after=str(pause), code="rate_limited",
                                     after=requests - 1))
    mark = len(fake.requests)

    answer = _page(daemon)()

    if goes:
        assert answer["ok"] is True, answer
        return
    assert answer["code"] == "notion_error" and NOTHING in answer["error"], answer
    assert len(_sent(fake, mark)) == 1
    before = spent.s
    again = _page(daemon)()
    assert again["ok"] is True, again
    assert spent.s - before < WHOLE


def test_what_a_call_lost_is_not_lost_to_the_next_of_its_thread(
        daemon: Daemon, fake: FakeNotion, spent: Spent, still: None,
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The first reads the lists once more for a pause; the second waits for nothing, and made
    again it would take as long."""
    _long(daemon, fake, monkeypatch, 105)
    _priced(fake, spent)
    fake.fail(f"^/v1/pages/{P1}$", 429, 1, method="PATCH", retry_after="2", code="rate_limited")

    for name in ("Ours", "Ours again"):
        answer = daemon.service.handle(
            {"op": "update_page", "profile": "mover", "caller": "test", "page_id": P1,
             "expected_version": daemon.version(P1), "properties": {"Name": name}}, os.getuid())
        assert answer["ok"] is True, answer


def _counted(daemon: Daemon) -> Callable[[], dict]:
    """A write that reads the database, counts its rows and reads it again."""
    restored = [daemon.call(op=op, profile="mover", collection="example_db")
                for op in ("trash_database", "restore_database")][-1]
    assert restored["ok"] is True, restored
    return lambda: daemon.revert(restored["write_id"], profile="mover")


def test_a_look_each_call_takes_is_no_time_lost(
        daemon: Daemon, fake: FakeNotion, spent: Spent, still: None,
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The database is read again once its rows are counted, with no wait before it: made again,
    the call would take as long, and be refused for ever."""
    write = _counted(daemon)
    monkeypatch.setattr(daemon.client, "interval_s", WHOLE / 3)
    mark, before = len(fake.requests), spent.s

    answer = write()

    assert answer["ok"] is True, answer
    assert [m for m, *_ in fake.requests[mark:]] == ["GET", "POST", "GET", "PATCH"]
    assert spent.s - before > WHOLE


def test_a_look_after_a_pause_in_one_each_call_takes_is_time_lost(
        daemon: Daemon, fake: FakeNotion, spent: Spent, still: None,
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Requests go 40 s apart. The read after the count waits, and one more follows for it."""
    write = _counted(daemon)
    monkeypatch.setattr(daemon.client, "interval_s", 40.0)
    fake.fail("^/v1/databases/", 429, 1, method="GET", retry_after="10", code="rate_limited",
              after=1)
    mark = len(fake.requests)

    answer = write()

    assert answer["code"] == "notion_error" and NOTHING in answer["error"], answer
    assert [m for m, *_ in fake.requests[mark:]] == ["GET", "POST", "GET", "GET", "GET"]
    again = write()
    assert again["ok"] is True, again


def _seldom(daemon: Daemon, fake: FakeNotion, spent: Spent, monkeypatch: pytest.MonkeyPatch,
            requests: int, rps: float = 0.5) -> None:
    """The page of `_long` with a low `[sync] rps`."""
    _long(daemon, fake, monkeypatch, requests)
    _priced(fake, spent)
    monkeypatch.setattr(daemon.client, "interval_s", 1 / rps)


def test_a_long_list_read_at_few_requests_a_second_stops_no_write(
        daemon: Daemon, fake: FakeNotion, spent: Spent, monkeypatch: pytest.MonkeyPatch) -> None:
    """At the price of a read alone it would seem that a call made again has the time."""
    _seldom(daemon, fake, spent, monkeypatch, 80)

    answer = _page(daemon)()

    assert answer["ok"] is True, answer
    assert spent.s > ANSWER_TIMEOUT_S


@pytest.mark.parametrize(("requests", "rps", "pause"), [(30, 0.5, 40), (30, 0.5, 200),
                                                        (5, 0.1, 25)])
def test_a_pause_that_leaves_no_time_at_few_requests_a_second_is_not_waited_out(
        daemon: Daemon, fake: FakeNotion, spent: Spent, monkeypatch: pytest.MonkeyPatch,
        requests: int, rps: float, pause: int) -> None:
    """Some 60 s of reads go before the write, and as many after it: 40 s more do not fit, nor
    25 s with the reads once more after them."""
    _seldom(daemon, fake, spent, monkeypatch, requests, rps=rps)
    fake.fail(f"^/v1/pages/{P1}$", 429, 1, method="PATCH", retry_after=str(pause),
              code="rate_limited")

    answer = _page(daemon)()

    assert answer["code"] == "notion_error" and NOTHING in answer["error"], answer
    assert spent.s < 75
    before = spent.s
    again = _page(daemon)()
    assert again["ok"] is True, again
    assert spent.s - before < WHOLE


def test_the_page_itself_is_read_after_the_write_too(
        daemon: Daemon, fake: FakeNotion, spent: Spent, monkeypatch: pytest.MonkeyPatch) -> None:
    """A request goes 10 s after the one before: with the pause the write and the five lists
    after it would end some 5 s before the last moment, and the page itself some 5 s past it."""
    _seldom(daemon, fake, spent, monkeypatch, 5, rps=0.1)
    fake.fail(f"^/v1/pages/{P1}$", 429, 1, method="PATCH", retry_after="32", code="rate_limited")

    answer = _page(daemon)()

    assert answer["code"] == "notion_error" and NOTHING in answer["error"], answer
    assert spent.s < 80


@pytest.mark.parametrize(("requests", "goes"), [(62, True), (70, False)])
def test_a_long_list_and_a_page_out_of_sight_are_answered_as_before(
        daemon: Daemon, fake: FakeNotion, spent: Spent, monkeypatch: pytest.MonkeyPatch,
        requests: int, goes: bool) -> None:
    """A revert that has no time to ask for the page is refused by the words of its own."""
    ids = [page_id(200 + i) for i in range(3)]
    _start(daemon, fake, ids, ids[:-1])
    _long(daemon, fake, monkeypatch, requests)
    done = _update(daemon, Owner=ids)
    assert done["ok"] is True, done
    _priced(fake, spent)

    answer = daemon.revert(done["write_id"])

    assert answer["ok"] is goes, answer
    assert goes or "no time left to ask Notion whether" in answer["error"], answer


def test_the_wait_for_the_writes_before_it_is_time_lost_too(
        daemon: Daemon, fake: FakeNotion, spent: Spent, monkeypatch: pytest.MonkeyPatch) -> None:
    _long(daemon, fake, monkeypatch, 60)
    _priced(fake, spent)
    write, turn = _page(daemon), daemon.client.write_turn
    answers: list[dict] = []
    waits, acquire = threading.Event(), turn.acquire

    def told(timeout: float, holder: str | None = None) -> bool:
        waits.set()
        return acquire(timeout, holder)

    assert turn.acquire(1, holder="update_page")
    monkeypatch.setattr(turn, "acquire", told)
    call = threading.Thread(target=lambda: answers.append(write()))
    call.start()
    assert waits.wait(10)
    spent.more(80)
    turn.release()
    call.join(60)

    (answer,) = answers
    assert answer["code"] == "notion_error" and NOTHING in answer["error"], answer
    assert write()["ok"] is True


# -- the rule itself ----------------------------------------------------------------------


@pytest.mark.parametrize(("seconds", "lost", "usual", "after", "slowed", "late"), [
    # The write itself does not fit, and would where the reads took what is usual.
    (WHOLE - PATCH_COST_S, 0, 5, 0, 1, False),
    (WHOLE - PATCH_COST_S + 0.1, 0, 5, 0, 1, True),
    # At the usual price it would not either: refused so, it would be each time.
    (WHOLE + 9, 0, WHOLE - PATCH_COST_S, 0, 1, True),
    (WHOLE + 9, 0, WHOLE - PATCH_COST_S + 0.1, 0, 1, False),
    # It fits, the reads after it do not, and would where nothing was lost.
    (100, 10, 60, 57.5, 1, False),
    (100, 10, 60, 58.5, 1, True),
    (100, 0, 60, 58.5, 1, False),
    (100, 10, 60, 67.5, 1, True),
    (100, 10, 60, 68.5, 1, False),
    # At the pace of the reads before it, up to the most that is reckoned.
    (100, 10, 60, 28, 1.9, False),
    (100, 10, 60, 28, 2.0, True),
    (100, 10, 60, 27, SLOWED_MAX + 9, False),
])
def test_the_rule(seconds: float, lost: float, usual: float, after: float, slowed: float,
                  late: bool) -> None:
    assert too_late(seconds, lost, usual, after, slowed) is late
