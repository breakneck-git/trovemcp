"""A write of a body in more than one request that stops after the first was sent:
`partial_write`, with what landed said, whatever stopped it (a stop of the daemon,
a refusal of Notion); the row keeps that reason. Stopped before any request it is
the reason's own code. Notion is the fake on 127.0.0.1; every id and text is
invented.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from collections.abc import Callable
from typing import Any

import pytest
from broken_connections import writes_meet
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import _append, _row
from test_body import block
from test_read_body import _put
from test_replace_body import _kept, _queued

from trove.sync import body_queue, body_write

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


def _sizes(fake: FakeNotion) -> list[int]:
    return [len(b["children"]) for _p, b in fake.appends()]


def test_a_stop_after_the_first_request_of_an_append_is_a_partial_write(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    before = daemon.read_ok()["body_version"]
    _stop_after_first_append(daemon)

    answer = _append(daemon, MARKDOWN, expected_body_version=before)

    assert answer["code"] == "partial_write", answer
    assert "the daemon is stopping" in answer["error"], answer
    assert "100 of 250 blocks were written" in answer["error"], answer
    assert _sizes(fake) == [100]
    row = _row(daemon)
    assert (row["state"], row["reason"]) == ("failed", "sync_down"), row


def test_a_refusal_of_notion_on_the_second_request_of_an_append_is_a_partial_write(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    fake.fail("/v1/blocks/[^/]+/children$", 400, 1, after=1, method="PATCH")

    answer = _append(daemon, MARKDOWN)

    assert answer["code"] == "partial_write", answer
    assert "100 of 250 blocks were written" in answer["error"], answer
    row = _row(daemon)
    assert (row["state"], row["reason"]) == ("failed", "notion_error"), row


def test_a_stop_before_the_first_request_is_sync_down(daemon: Daemon, fake: FakeNotion) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    before = daemon.read_ok()["body_version"]
    stop = threading.Event()
    stop.set()
    daemon.client._stop = stop

    answer = _append(daemon, MARKDOWN, expected_body_version=before)

    assert answer["code"] == "sync_down", answer
    assert _sizes(fake) == []


def test_a_stop_on_the_first_request_of_an_append_is_sync_down(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The write is under way, but its first request is the one stopped: nothing
    landed, so it is the stop's own code."""
    _put(fake, P1, [block("paragraph", "kept")])
    before = daemon.read_ok()["body_version"]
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
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    fake.fail(f"/v1/blocks/{P1}/children", 400, 1, method="PATCH")

    answer = daemon.call(op="replace_body", profile="editor", page_id=P1, markdown="new",
                         expected_body_version=daemon.read_ok()["body_version"])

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
    daemon: Daemon, fake: FakeNotion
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
    daemon: Daemon, fake: FakeNotion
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
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    before = daemon.read_ok()["body_version"]

    def broken(*_args: object, **_kwargs: object) -> dict:
        raise RuntimeError("a bug of ours")

    monkeypatch.setattr(body_write, "_anchor", broken)
    answer = daemon.service.handle({"op": "append_body", "profile": "editor", "caller": "t",
                                    "page_id": P1, "markdown": MARKDOWN,
                                    "expected_body_version": before}, os.getuid())

    assert answer["code"] == "internal_error", answer
    assert answer["error"].endswith("internal error: RuntimeError; nothing was written")
    assert _sizes(fake) == []
    row = _row(daemon)
    assert (row["state"], row["reason"]) == ("failed", "RuntimeError"), row


def test_an_interrupt_after_part_of_an_append_landed_closes_the_row_and_goes_on(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    before = daemon.read_ok()["body_version"]
    _broken_append(daemon, on=2, landed=False, exc=KeyboardInterrupt)

    with pytest.raises(KeyboardInterrupt):
        daemon.service.handle({"op": "append_body", "profile": "editor", "caller": "t",
                               "page_id": P1, "markdown": MARKDOWN,
                               "expected_body_version": before}, os.getuid())

    assert _sizes(fake) == [100]
    row = _row(daemon)
    assert (row["state"], row["reason"]) == \
        ("failed", "after the write landed: KeyboardInterrupt"), row


def _broken(d: Daemon, name: str, *, on: int) -> None:
    """Request `on` (from 1) of the client's `name` raises, as a bug of ours
    would, before it is sent; the ones before it go to Notion."""
    real = getattr(d.client, name)
    calls: list[int] = []

    def broken(*args: Any, **kwargs: Any) -> dict:
        calls.append(1)
        if len(calls) < on:
            return real(*args, **kwargs)
        raise RuntimeError("a bug of ours")

    setattr(d.client, name, broken)


def _three(daemon: Daemon, fake: FakeNotion) -> list[str]:
    blocks = [block("paragraph", f"p{n}") for n in range(3)]
    _put(fake, P1, blocks)
    return [b["id"] for b in blocks]


def _delete_three(daemon: Daemon, ids: list[str]) -> dict:
    return daemon.call(op="delete_blocks", profile="editor", page_id=P1, block_ids=ids,
                       expected_body_version=daemon.read_ok()["body_version"])


@pytest.mark.parametrize("on", [1, 2])
@pytest.mark.parametrize("by", ["a bug", "a refusal", "a lost answer"])
@pytest.mark.parametrize("write", ["unappend", "delete_blocks", "undelete"])
def test_the_next_step_a_write_that_failed_part_way_names_can_be_taken(
    daemon: Daemon, fake: FakeNotion, write: str, by: str, on: int
) -> None:
    """Request `on` of a write that a revert takes up fails, by a bug of ours
    or by Notion: the revert its refusal names goes through, and where it says
    to read the body instead, that revert would be refused."""
    ids = _three(daemon, fake)
    if write == "unappend":
        appended = _append(daemon, "a\n\nb\n\nc")
        targets = fake.block_ids(P1)[-3:]
        name, method = "delete_block", "DELETE"
    elif write == "delete_blocks":
        targets = ids
        name, method = "delete_block", "DELETE"
    else:
        deleted = _delete_three(daemon, ids)
        assert deleted["ok"] is True, deleted
        targets = ids
        name, method = "update_block", "PATCH"
    if by == "a bug":
        _broken(daemon, name, on=on)
    else:
        status, times = (400, 1) if by == "a refusal" else (502, 2)
        fake.fail(rf"^/v1/blocks/{targets[on - 1]}$", status, times, method=method,
                  code="validation_error")

    if write == "unappend":
        answer = daemon.call(op="revert", profile="editor", write_id=appended["write_id"])
        revert = appended["write_id"]
    elif write == "delete_blocks":
        answer = _delete_three(daemon, ids)
        revert = answer["write_id"]
    else:
        answer = daemon.call(op="revert", profile="editor", write_id=deleted["write_id"])
        revert = deleted["write_id"]

    assert answer["ok"] is False, answer
    error = answer["error"]
    then = daemon.call(op="revert", profile="editor", write_id=revert)
    if f"revert write {revert}" in error:
        assert then["ok"] is True, (error, then)
    else:
        assert error.endswith(": read the body before writing it again"), error
        assert then["ok"] is False, (error, then)


def test_a_bug_after_part_of_an_append_landed_queues_the_kept_copy_and_logs_it(
    daemon: Daemon, fake: FakeNotion, caplog: pytest.LogCaptureFixture
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    _kept(daemon)
    _broken_append(daemon, on=2, landed=False)

    with caplog.at_level(logging.ERROR, logger="trove.sync.write"):
        answer = _append(daemon, MARKDOWN)

    assert answer["code"] == "partial_write", answer
    assert _queued(daemon)[P1]["reason"] == "refresh"
    (record,) = [r for r in caplog.records if r.name == "trove.sync.write"]
    assert record.getMessage() == \
        f"body write {answer['write_id']} failed in the daemon after a request was sent"
    assert record.exc_info is not None and record.exc_info[0] is RuntimeError


def _locked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """`body_queue.refresh` fails as a database locked by another writer does;
    the pages it was asked for, each with the state of the last row of the
    journal as it stood then: the row is closed before the body is queued."""
    asked: list[tuple[str, str]] = []

    def refresh(conn: sqlite3.Connection, page_id: str, *_args: object) -> None:
        (state,) = conn.execute("SELECT state FROM writes ORDER BY id DESC LIMIT 1").fetchone()
        asked.append((page_id, state))
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(body_queue, "refresh", refresh)
    return asked


def _queue_failure_logged(caplog: pytest.LogCaptureFixture, write_id: int) -> None:
    (record,) = [r for r in caplog.records
                 if r.name == "trove.sync.write" and "could not be queued" in r.getMessage()]
    assert record.getMessage() == \
        f"body write {write_id}: the page could not be queued to be read anew"
    assert record.exc_info is not None and record.exc_info[0] is sqlite3.OperationalError


def _again(daemon: Daemon, before: str, rows: list[dict]) -> None:
    """The same call made again, with the version it was made with: refused,
    and the rows already there stay as they were."""
    answer = _append(daemon, MARKDOWN, expected_body_version=before)
    assert answer["ok"] is False, answer
    assert [r for r in daemon.writes() if r["id"] in {x["id"] for x in rows}] == rows


@pytest.mark.parametrize("by", ["a bug", "a refusal of notion"])
def test_a_queue_that_fails_after_part_of_an_append_landed_still_answers_partial_write(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, by: str
) -> None:
    """The row is closed, then the body queued: a queue that fails is logged,
    and the client is told what landed, as it is with a queue that works."""
    _put(fake, P1, [block("paragraph", "kept")])
    before = daemon.read_ok()["body_version"]
    if by == "a bug":
        _broken_append(daemon, on=2, landed=False)
        reason = "after the write landed: RuntimeError"
    else:
        fake.fail("/v1/blocks/[^/]+/children$", 400, 1, after=1, method="PATCH")
        reason = "notion_error"
    asked = _locked(monkeypatch)

    with caplog.at_level(logging.ERROR, logger="trove.sync.write"):
        answer = _append(daemon, MARKDOWN, expected_body_version=before)

    assert answer["code"] == "partial_write", answer
    assert "100 of 250 blocks were written" in answer["error"], answer
    assert asked == [(P1, "failed")]
    row = _row(daemon)
    assert (row["state"], row["reason"]) == ("failed", reason), row
    _queue_failure_logged(caplog, answer["write_id"])
    _again(daemon, before, [row])


def test_a_queue_that_fails_after_a_write_done_still_answers_ok(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    before = daemon.read_ok()["body_version"]
    asked = _locked(monkeypatch)

    with caplog.at_level(logging.ERROR, logger="trove.sync.write"):
        answer = _append(daemon, "p0\n\np1", expected_body_version=before)

    assert answer["ok"] is True, answer
    assert answer["written"] == 2, answer
    assert asked == [(P1, "done")]
    row = _row(daemon)
    assert (row["state"], row["version_after"]) == ("done", answer["body_version"]), row
    _queue_failure_logged(caplog, answer["write_id"])
    _again(daemon, before, [row])


def _template(daemon: Daemon) -> dict:
    return daemon.call(op="apply_template", profile="editor", page_id=P1, template="default")


@pytest.mark.parametrize("lost", [False, True], ids=["applied", "answer lost"])
def test_a_queue_that_fails_after_a_template_still_answers_as_the_patch_ended(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, lost: bool
) -> None:
    """The row is closed, then the body queued, as for a body written: a queue
    that fails is logged, and the client is told how the PATCH ended."""
    _kept(daemon)
    if lost:
        fake.fail(f"/v1/pages/{P1}$", 502, 1, method="PATCH", applied=True)
    asked = _locked(monkeypatch)

    with caplog.at_level(logging.ERROR, logger="trove.sync.write"):
        answer = _template(daemon)

    state = "unknown" if lost else "done"
    if lost:
        assert answer["ok"] is False and answer["code"] == "outcome_unknown", answer
    else:
        assert answer["ok"] is True, answer
    assert asked == [(P1, state)]
    (row,) = daemon.writes()
    assert (row["op"], row["state"]) == ("apply_template", state), row
    _queue_failure_logged(caplog, answer["write_id"])

    assert _template(daemon)["ok"] is True  # a second template is a write of its own
    first, second = daemon.writes()
    assert first == row
    assert (second["op"], second["state"]) == ("apply_template", "done"), second


def test_a_queue_that_fails_by_a_bug_of_ours_is_not_taken_for_a_busy_database(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture
) -> None:
    """Only a database busy or locked is logged and let be; a misuse of it is
    raised, not hidden behind the answer of the write: the caller is told that it may
    have landed, as by any bug of ours, and the row says the write was done."""
    _put(fake, P1, [block("paragraph", "kept")])
    before = daemon.read_ok()["body_version"]

    def refresh(*_args: object) -> None:
        raise sqlite3.ProgrammingError("Cannot operate on a closed database.")

    monkeypatch.setattr(body_queue, "refresh", refresh)

    with caplog.at_level(logging.ERROR, logger="trove.sync.write"):
        answer = _append(daemon, "p0\n\np1", expected_body_version=before)

    assert answer["code"] == "outcome_unknown", answer
    assert _row(daemon)["state"] == "done"
    assert not [r for r in caplog.records if "could not be queued" in r.getMessage()]


# The blocks deleted, and each request of the delete that fails.
_TREE = [(names, on) for names in ("c2,C", "B,C", "c1,c2", "c2,B,C", "c1,c2,C", "A,B,C")
         for on in range(1, names.count(",") + 2)]


@pytest.mark.parametrize("by", ["a refusal", "a lost answer"])
@pytest.mark.parametrize(("names", "on"), _TREE)
def test_a_delete_in_more_than_one_parent_that_failed_part_way_names_a_revert_that_goes(
    daemon: Daemon, fake: FakeNotion, names: str, by: str, on: int
) -> None:
    """A body A[c1, c2], B, C: request `on` of a delete_blocks fails by
    Notion. The revert its refusal names goes through; where it says to read
    the body instead, a revert is refused."""
    targets = names.split(",")
    c1, c2 = block("paragraph", "c1"), block("paragraph", "c2")
    tree = {"A": block("bulleted_list_item", "A", children=[c1, c2]), "c1": c1, "c2": c2,
            "B": block("paragraph", "B"), "C": block("paragraph", "C")}
    _put(fake, P1, [tree["A"], tree["B"], tree["C"]])
    ids = [tree[name]["id"] for name in targets]
    status, times = (400, 1) if by == "a refusal" else (502, 2)
    fake.fail(rf"^/v1/blocks/{ids[on - 1]}$", status, times, method="DELETE",
              code="validation_error")

    answer = _delete_three(daemon, ids)

    assert answer["ok"] is False, answer
    then = daemon.call(op="revert", profile="editor", write_id=answer["write_id"])
    if f"revert write {answer['write_id']} to take them out of the trash" in answer["error"]:
        assert then["ok"] is True, (answer["error"], then)
    else:
        assert answer["error"].endswith(": read the body before writing it again"), answer
        assert then["ok"] is False, (answer["error"], then)


def _to_replace(d: Daemon, fake: FakeNotion) -> dict[str, Any]:
    _put(fake, P1, [block("paragraph", "a"), block("paragraph", "b")])
    return {"op": "replace_body", "page_id": P1, "markdown": "new",
            "expected_body_version": d.read_ok()["body_version"]}


def _to_revert_a_replace(d: Daemon, fake: FakeNotion) -> dict[str, Any]:
    done = d.call(profile="editor", **_to_replace(d, fake))
    assert done["ok"] is True, done
    return {"op": "revert", "write_id": done["write_id"]}


def _to_append_in_parts(d: Daemon, fake: FakeNotion) -> dict[str, Any]:
    _put(fake, P1, [block("paragraph", "kept")])
    return {"op": "append_body", "page_id": P1, "markdown": MARKDOWN,
            "expected_body_version": d.read_ok()["body_version"]}


def _to_delete_two(d: Daemon, fake: FakeNotion) -> dict[str, Any]:
    _put(fake, P1, [block("paragraph", "a"), block("paragraph", "b")])
    return {"op": "delete_blocks", "page_id": P1, "block_ids": fake.block_ids(P1),
            "expected_body_version": d.read_ok()["body_version"]}


def _to_revert_a_delete(d: Daemon, fake: FakeNotion) -> dict[str, Any]:
    done = d.call(profile="editor", **_to_delete_two(d, fake))
    assert done["ok"] is True, done
    return {"op": "revert", "write_id": done["write_id"]}


_IN_PARTS = [
    pytest.param(_to_replace, "1 of 1 blocks were written, 0 of 2 old ones trashed",
                 id="replace_body"),
    pytest.param(_to_revert_a_replace, "2 of 2 blocks were written, 0 of the 1 blocks were trashed",
                 id="revert of a replace_body"),
    pytest.param(_to_append_in_parts, "100 of 250 blocks were written", id="append_body"),
    pytest.param(_to_delete_two, "1 of the 2 blocks were trashed", id="delete_blocks"),
    pytest.param(_to_revert_a_delete, "1 of the 2 blocks were taken out of the trash",
                 id="revert of a delete_blocks"),
]


@pytest.mark.parametrize(("ready", "landed"), _IN_PARTS)
def test_a_connection_refused_after_part_landed_says_that_the_next_request_was_not_sent(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    ready: Callable[[Daemon, FakeNotion], dict[str, Any]], landed: str,
) -> None:
    """The requests before it were sent and answered: "not sent" is not of the call."""
    call = ready(daemon, fake)

    with writes_meet(monkeypatch, "served", "refused") as met:
        answer = daemon.call(profile="editor", **call)

    assert met == ["served", "refused"]
    assert answer["code"] == "partial_write", answer
    assert answer["error"].startswith(
        "partial_write: Notion is unavailable: the next request was not sent: "
        "network error ("), answer
    assert f"; {landed}" in answer["error"], answer
    row = next(r for r in daemon.writes() if r["id"] == answer["write_id"])
    assert (row["state"], row["reason"]) == ("failed", "notion_error"), row


@pytest.mark.parametrize("ready", [
    pytest.param(case.values[0], id=case.id) for case in _IN_PARTS])
def test_a_connection_refused_to_the_first_request_says_that_the_write_was_not_sent(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    ready: Callable[[Daemon, FakeNotion], dict[str, Any]],
) -> None:
    call = ready(daemon, fake)

    with writes_meet(monkeypatch, "refused") as met:
        answer = daemon.call(profile="editor", **call)

    assert met == ["refused"]
    assert answer["error"].startswith(
        "notion_error: Notion is unavailable: not sent: network error ("), answer
