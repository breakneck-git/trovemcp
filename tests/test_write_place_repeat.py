"""A page moved while a write to it waits out a 429.

The client sends the request again after the pause Notion asks for; the daemon looks
at the place of the page before that, as it did before the first request, whatever
the write is: of the page, of its body, or a comment.

The daemon and the profiles are those of `test_write_move`. Every id, name and value
is invented.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pytest
from fake_notion import FakeNotion
from test_body import block
from test_comments import _comment_posts
from test_read_body import _put
from test_write_create import create
from test_write_daemon import DS_MAIN, DS_OTHER, P2, Daemon
from test_write_live_place import _body_version
from test_write_move import move_daemon  # noqa: F401 - fixtures
from test_write_trash_window import break_reads

HOME = {"type": "data_source_id", "data_source_id": DS_MAIN}
AWAY = {"type": "data_source_id", "data_source_id": DS_OTHER}


@dataclass
class Case:
    """A write of one page: what is done first, what is asked, by which profile."""

    daemon: Daemon
    fake: FakeNotion
    profile: str = "old_only"
    page_id: str = P2
    blocks: list[dict] = field(default_factory=list)
    first: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.blocks = [block("paragraph", "a"), block("paragraph", "b")]
        _put(self.fake, P2, copy.deepcopy(self.blocks))

    def call(self, op: str, **asked: Any) -> dict:
        return self.daemon.call(op=op, profile=self.profile, page_id=self.page_id, **asked)

    def body(self, op: str, **asked: Any) -> dict:
        return self.call(op, expected_body_version=_body_version(self.daemon), **asked)

    def revert(self) -> dict:
        assert self.first["ok"], self.first
        return self.daemon.call(op="revert", profile=self.profile,
                                write_id=self.first["write_id"])


def _trash(c: Case) -> dict:
    return c.call("trash_page")


def _restore(c: Case) -> dict:
    return c.call("restore_page")


def _create(c: Case) -> dict:
    made = create(c.daemon, c.profile, properties={"Name": "Made by us"})
    c.page_id = made["id"]
    return made


def _template(c: Case) -> dict:
    return c.call("apply_template", template="default")


def _erase(c: Case) -> dict:
    return c.body("apply_template_destructive", template="default")


def _append(c: Case) -> dict:
    return c.body("append_body", markdown="new")


def _replace(c: Case) -> dict:
    return c.body("replace_body", markdown="new")


def _update(c: Case) -> dict:
    return c.body("update_block", block_id=c.blocks[0]["id"], markdown="new")


def _delete(c: Case) -> dict:
    return c.body("delete_blocks", block_ids=[c.blocks[1]["id"]])


def _comment(c: Case) -> dict:
    return c.call("add_comment", text="note")


def _comment_block(c: Case) -> dict:
    return c.call("add_comment", text="note", anchor="a")


Send = Callable[[Case], dict]
# Each write: what is done to the page first, what is sent, the method of its first
# request that writes, the reads of the page itself when nothing waits.
WRITES: dict[str, tuple[Send | None, Send, str, int]] = {
    "trash_page": (None, _trash, "PATCH", 1),
    "restore_page": (_trash, _restore, "PATCH", 1),
    "revert of a trash_page": (_trash, Case.revert, "PATCH", 1),
    "revert of a restore_page": (_restore, Case.revert, "PATCH", 2),
    "revert of a create_page": (_create, Case.revert, "PATCH", 2),
    "apply_template": (None, _template, "PATCH", 1),
    "apply_template_destructive": (None, _erase, "PATCH", 1),
    "append_body": (None, _append, "PATCH", 1),
    "replace_body": (None, _replace, "PATCH", 1),
    "revert of a replace_body": (_replace, Case.revert, "PATCH", 1),
    "revert of an append_body": (_append, Case.revert, "DELETE", 1),
    "update_block": (None, _update, "PATCH", 1),
    "revert of an update_block": (_update, Case.revert, "PATCH", 1),
    "delete_blocks": (None, _delete, "DELETE", 1),
    "revert of a delete_blocks": (_delete, Case.revert, "PATCH", 1),
    "add_comment": (None, _comment, "POST", 1),
    "add_comment on a block": (None, _comment_block, "POST", 1),
}


def _ready(daemon: Daemon, fake: FakeNotion, what: str, profile: str = "old_only") -> Case:
    case = Case(daemon, fake, profile)
    first = WRITES[what][0]
    if what == "revert of a restore_page":
        assert _trash(case)["ok"]
    if first is not None:
        case.first = first(case)
        assert case.first["ok"], case.first
    daemon.mark = len(fake.requests)
    return case


def _wait_out(fake: FakeNotion, method: str, then: Callable[[], object] | None = None,
              *, after: int = 0) -> None:
    """The next request of `method` is rate limited once, and `then` runs meanwhile."""
    fake.fail("^/v1/", 429, times=1, method=method, code="rate_limited", retry_after="30",
              then=then, after=after)


def _holds(fake: FakeNotion, page_id: str) -> Any:
    """What the page holds, but for where it is."""
    page = {k: v for k, v in fake.page(page_id).items() if k != "parent"}
    return copy.deepcopy((page, fake._children.get(page_id), fake.comments()))


def _sent(d: Daemon, fake: FakeNotion) -> list[tuple[str, str]]:
    return [(m, p) for m, p, _b, _h in fake.requests[d.mark:] if m != "GET"]


def _reads(d: Daemon, fake: FakeNotion, page_id: str) -> int:
    return sum((m, p) == ("GET", f"/v1/pages/{page_id}")
               for m, p, _b, _h in fake.requests[d.mark:])


def _assert_failed(d: Daemon, answer: dict, code: str) -> None:
    assert answer.get("code") == code, answer
    last = d.writes()[-1]
    assert (last["state"], last["reason"]) == ("failed", code), last


@pytest.mark.parametrize("what", WRITES)
def test_a_page_moved_to_a_collection_not_held_is_not_written_at_the_repeat(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    case = _ready(daemon, fake, what)
    _first, send, method, _reads_of_it = WRITES[what]
    before = _holds(fake, case.page_id)
    _wait_out(fake, method, lambda: fake.set_parent(case.page_id, AWAY))

    answer = send(case)

    _assert_failed(daemon, answer, "forbidden")
    assert "other_db" in answer["error"]
    assert len(_sent(daemon, fake)) == 1
    assert _holds(fake, case.page_id) == before


@pytest.mark.parametrize("what", ["trash_page", "append_body", "add_comment"])
def test_a_page_moved_to_a_collection_held_waits_for_the_sync_at_the_repeat(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    case = _ready(daemon, fake, what, "mover")
    _first, send, method, _reads_of_it = WRITES[what]
    before = _holds(fake, case.page_id)
    _wait_out(fake, method, lambda: fake.set_parent(case.page_id, AWAY))

    answer = send(case)

    _assert_failed(daemon, answer, "version_conflict")
    assert "wait for the sync" in answer["error"]
    assert len(_sent(daemon, fake)) == 1
    assert _holds(fake, case.page_id) == before


def test_a_page_moved_to_a_collection_trove_does_not_sync_is_unknown_collection(
    daemon: Daemon, fake: FakeNotion
) -> None:
    case = _ready(daemon, fake, "append_body")
    _wait_out(fake, "PATCH", lambda: fake.set_parent(P2, {
        "type": "data_source_id", "data_source_id": "00000000-0000-4000-8000-0000000000ee"}))

    answer = _append(case)

    _assert_failed(daemon, answer, "unknown_collection")
    assert len(_sent(daemon, fake)) == 1


@pytest.mark.parametrize("why, code", [("fails", "notion_error"), ("stops", "sync_down")])
@pytest.mark.parametrize("what", ["append_body", "add_comment"])
def test_a_look_that_cannot_be_taken_before_the_repeat_ends_the_write_failed(
    daemon: Daemon, fake: FakeNotion, what: str, why: str, code: str
) -> None:
    case = _ready(daemon, fake, what)
    _first, send, method, _reads_of_it = WRITES[what]
    before = _holds(fake, P2)
    _wait_out(fake, method, lambda: break_reads(daemon, fake, f"^/v1/pages/{P2}$", why))

    answer = send(case)
    if daemon.client._stop is not None:
        daemon.client._stop.clear()
    fake.clear_failures()

    _assert_failed(daemon, answer, code)
    assert len(_sent(daemon, fake)) == 1
    assert _holds(fake, P2) == before


def test_a_page_moved_before_the_second_block_is_trashed_is_a_partial_write(
    daemon: Daemon, fake: FakeNotion
) -> None:
    case = _ready(daemon, fake, "delete_blocks")
    ids = [b["id"] for b in case.blocks]
    _wait_out(fake, "DELETE", lambda: fake.set_parent(P2, AWAY), after=1)

    answer = case.body("delete_blocks", block_ids=ids)

    assert answer.get("code") == "partial_write", answer
    assert "other_db" in answer["error"]
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"]) == ("failed", "forbidden")
    progress = json.loads(row["after_json"])
    assert (progress["trashed_ids"], progress["left"]) == ([ids[0]], [ids[1]])
    assert fake.deletes() == ids  # the second once, and not again
    assert fake.block_ids(P2) == [ids[1]]


def test_the_key_of_a_comment_not_sent_again_is_free(
    daemon: Daemon, fake: FakeNotion
) -> None:
    case = _ready(daemon, fake, "add_comment")
    _wait_out(fake, "POST", lambda: fake.set_parent(P2, AWAY))
    refused = case.call("add_comment", text="note", idempotency_key="note-1")
    fake.set_parent(P2, HOME)

    answer = case.call("add_comment", text="note", idempotency_key="note-1")

    _first, last = daemon.writes()
    assert refused["code"] == "forbidden", refused
    assert answer["ok"] is True and last["idempotency_key"] == "note-1", answer
    assert [c["id"] for c in fake.comments()] == [answer["comment_id"]]
    assert _comment_posts(fake) == 2


@pytest.mark.parametrize("waits", [True, False], ids=["429", "no 429"])
@pytest.mark.parametrize("what", WRITES)
def test_a_page_not_moved_is_written_after_one_more_read_of_it(
    daemon: Daemon, fake: FakeNotion, what: str, waits: bool
) -> None:
    case = _ready(daemon, fake, what)
    _first, send, method, reads = WRITES[what]
    if waits:
        _wait_out(fake, method)

    answer = send(case)

    assert answer["ok"] is True, answer
    assert daemon.writes()[-1]["state"] == "done"
    assert _reads(daemon, fake, case.page_id) == reads + waits


def test_each_wait_of_one_request_takes_a_look_of_its_own(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The page moves during the second wait: the look after the first does not do."""
    case = _ready(daemon, fake, "append_body")
    _wait_out(fake, "PATCH")
    _wait_out(fake, "PATCH", lambda: fake.set_parent(P2, AWAY))

    answer = _append(case)

    _assert_failed(daemon, answer, "forbidden")
    assert len(_sent(daemon, fake)) == 2
    assert fake.block_ids(P2) == [b["id"] for b in case.blocks]
