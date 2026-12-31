"""What a write reads once it has landed: a pause Notion asks for that would end past the
caller's wait for its answer is not waited out. The write is done, and its answer says so in
time; what could not be read is not known.

Every id and text is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from functools import partial

import pytest
from daemon import Daemon
from fake_notion import FakeNotion
from test_append_body import Clock
from test_write_create import create, daemon  # noqa: F401
from test_write_trash_window import add_paragraph, bring_back, made, trash

from trove.sync import body_write, writes
from trove.write_protocol import ANSWER_TIMEOUT_S


def _append(d: Daemon, page: dict) -> Callable[[], dict]:
    read = d.call(op="read_body", profile="keeper", page_id=page["id"])
    return lambda: d.call(op="append_body", profile="keeper", page_id=page["id"],
                          markdown="Added\n", expected_body_version=read["body_version"])


def _create(d: Daemon, page: dict) -> Callable[[], dict]:
    return lambda: create(d, "keeper", properties={"Name": "Another"}, body="Its body\n")


def _restore(by: str, d: Daemon, page: dict) -> Callable[[], dict]:
    gone = trash(d, page)
    return lambda: bring_back(d, page, gone, by)


def _update(d: Daemon, page: dict) -> Callable[[], dict]:
    return lambda: d.call(op="update_page", profile="keeper", page_id=page["id"],
                          properties={"Name": "Renamed"}, expected_version=page["version"])


# By the write: the call, and the method of its request.
OF_A_BODY: dict[str, tuple[Callable[[Daemon, dict], Callable[[], dict]], str]] = {
    "restore_page": (partial(_restore, "restore_page"), "PATCH"),
    "the revert of trash_page": (partial(_restore, "the revert of trash_page"), "PATCH"),
    "create_page": (_create, "POST"),
    "append_body": (_append, "PATCH"),
}
WRITES = {**OF_A_BODY, "update_page": (_update, "PATCH")}


def _kept(d: Daemon, answer: dict) -> str:
    """The version of the body after, as the row keeps it: beside that of the fields where
    the write is of a page."""
    row = next(r for r in d.writes() if r["id"] == answer["write_id"])
    assert row["state"] == "done", row
    kept: str = json.loads(row["after_json"]).get("body_version", row["version_after"])
    return kept


def limited(monkeypatch: pytest.MonkeyPatch, d: Daemon, fake: FakeNotion, method: str,
             pause: int, times: int, *, path: str = "^/v1/", takes: float = 0) -> Clock:
    """Once the write goes, the request of it that takes `takes` seconds, the next `times`
    reads of `path` are answered 429 with `pause` seconds to wait, waited on the clock given."""
    clock = Clock()
    for module in (writes, body_write):
        monkeypatch.setattr(module, "time", clock)

    def wait(seconds: float) -> None:
        clock.now += seconds

    monkeypatch.setattr(d.client, "_clock", clock.monotonic)
    monkeypatch.setattr(d.client, "_last_sent", None)  # a time of the clock before
    monkeypatch.setattr(d.client, "_sleep", wait)

    def goes() -> None:
        clock.now += takes
        fake.fail(path, 429, times, method="GET", retry_after=str(pause), code="rate_limited")

    fake.slow(method, goes)
    return clock


@pytest.mark.parametrize(("pause", "times"), [(300, 1), (100, 2)],
                         ids=["one too long", "the second too long"])
@pytest.mark.parametrize("by", WRITES)
def test_a_pause_that_would_end_past_the_wait_for_the_answer_is_not_waited(
        daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
        by: str, pause: int, times: int) -> None:
    prepared, method = WRITES[by]
    write = prepared(daemon, made(daemon))
    clock = limited(monkeypatch, daemon, fake, method, pause, times)
    began = clock.now

    answer = write()

    assert answer["ok"] is True, answer
    assert clock.now - began < ANSWER_TIMEOUT_S
    if by in OF_A_BODY:
        assert _kept(daemon, answer) == "unknown"
    else:
        assert answer["db_fresh"] is False
        assert answer["page"]["Name"] == "Renamed"


@pytest.mark.parametrize("by", WRITES)
def test_a_pause_that_ends_within_it_is(
        daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
        by: str) -> None:
    prepared, method = WRITES[by]
    write = prepared(daemon, made(daemon))
    clock = limited(monkeypatch, daemon, fake, method, 60, 2)
    began = clock.now

    answer = write()

    assert answer["ok"] is True, answer
    assert 120 <= clock.now - began < ANSWER_TIMEOUT_S
    assert _kept(daemon, answer) != "unknown"
    assert answer.get("db_fresh", True) is True


@pytest.mark.parametrize("edited", [False, True], ids=["as it was left", "edited since"])
def test_a_replace_read_after_the_wait_waits_for_nothing_and_its_revert_tells_the_body(
        daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
        edited: bool) -> None:
    """The caller is gone by the read: one second more is not waited either. The row keeps
    what tells the body the write left, and its revert reads it."""
    page = create(daemon, "keeper", properties={"Name": "Made by us"}, body="Old\n")
    read = daemon.call(op="read_body", profile="keeper", page_id=page["id"])
    clock = limited(monkeypatch, daemon, fake, "DELETE", 1, 1, takes=ANSWER_TIMEOUT_S)
    began = clock.now

    done = daemon.call(op="replace_body", profile="keeper", page_id=page["id"],
                       markdown="New\n", expected_body_version=read["body_version"])

    assert done["ok"] is True, done
    assert clock.now - began < ANSWER_TIMEOUT_S + 1
    assert _kept(daemon, done) == "unknown"
    fake.slow("DELETE", lambda: None)
    if edited:
        add_paragraph(fake, page["id"])
    stood = fake.block_ids(page["id"])
    answer = daemon.revert(done["write_id"], profile="keeper")
    if edited:
        assert answer.get("code") == "version_conflict", answer
        assert fake.block_ids(page["id"]) == stood
    else:
        assert answer["ok"] is True, answer
        after = daemon.call(op="read_body", profile="keeper", page_id=page["id"])
        assert after["markdown"] == read["markdown"] == "Old\n"
