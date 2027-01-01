"""A page moved while a write to it waits to be sent again.

The client sends the request again after the pause a 429 asks for, and the daemon
sends the trash of a block, or its way out of it, once more after an answer lost. It
looks at the place of the page before that, as it did before the first request,
whatever the write is: of the page, of its body, or a comment.

The daemon and the profiles are those of `test_write_move`. Every id, name and value
is invented.
"""

from __future__ import annotations

import copy
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pytest
from daemon import DS_MAIN, DS_OTHER, P2, Daemon
from fake_notion import FakeNotion
from test_body import block
from test_comments import _comment_posts
from test_read_body import _put
from test_write_create import create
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
# request that writes, the reads of the page itself when nothing waits: one more, right before
# that request, where the call read anything else since the first, or of a page brought back,
# after its body is read.
WRITES: dict[str, tuple[Send | None, Send, str, int]] = {
    "trash_page": (None, _trash, "PATCH", 1),
    "restore_page": (_trash, _restore, "PATCH", 2),
    "revert of a trash_page": (_trash, Case.revert, "PATCH", 2),
    "revert of a restore_page": (_restore, Case.revert, "PATCH", 2),
    "revert of a create_page": (_create, Case.revert, "PATCH", 3),
    "apply_template": (None, _template, "PATCH", 1),
    "apply_template_destructive": (None, _erase, "PATCH", 2),
    "append_body": (None, _append, "PATCH", 2),
    "replace_body": (None, _replace, "PATCH", 2),
    "revert of a replace_body": (_replace, Case.revert, "PATCH", 2),
    "revert of an append_body": (_append, Case.revert, "DELETE", 2),
    "update_block": (None, _update, "PATCH", 2),
    "revert of an update_block": (_update, Case.revert, "PATCH", 2),
    "delete_blocks": (None, _delete, "DELETE", 2),
    "revert of a delete_blocks": (_delete, Case.revert, "PATCH", 2),
    "add_comment": (None, _comment, "POST", 1),
    "add_comment on a block": (None, _comment_block, "POST", 2),
}
# Those whose look before a request sent again reads the blocks they write to, after the page.
LOOKS_AT_BLOCKS = {
    "apply_template_destructive", "replace_body", "revert of a replace_body",
    "revert of an append_body", "update_block", "revert of an update_block", "delete_blocks",
    "add_comment on a block"}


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
              *, after: int = 0, status: int = 429, applied: bool = False) -> None:
    """The next request of `method` is rate limited once, or its answer is lost
    (`status` 502), the request carried out (`applied`) or not, and `then` runs
    meanwhile."""
    fake.fail("^/v1/", status, times=1, method=method, code="rate_limited", retry_after="30",
              then=then, after=after, applied=applied)


def _holds(fake: FakeNotion, page_id: str) -> Any:
    """What the page holds, but for where it is."""
    page = {k: v for k, v in fake.page(page_id).items() if k != "parent"}
    return copy.deepcopy((page, fake._children.get(page_id), fake.comments()))


def _reads(d: Daemon, fake: FakeNotion, page_id: str) -> int:
    return sum((m, p) == ("GET", f"/v1/pages/{page_id}")
               for m, p, _b, _h in d.requests())


def _assert_failed(d: Daemon, answer: dict, code: str, *, partial: bool = False) -> None:
    """`partial`: part of the write had landed, `code` is the reason in its row."""
    assert answer.get("code") == ("partial_write" if partial else code), answer
    last = d.writes()[-1]
    assert (last["state"], last["reason"]) == ("failed", code), last


def _assert_unknown(d: Daemon, answer: dict) -> None:
    assert answer.get("code") == "outcome_unknown", answer
    last = d.writes()[-1]
    assert (last["state"], last["reason"]) == ("unknown", "outcome_unknown"), last


def _going_on(d: Daemon, fake: FakeNotion) -> None:
    """The daemon runs and Notion answers again, after `break_reads`."""
    if d.client._stop is not None:
        d.client._stop.clear()
    fake.clear_failures()


@pytest.mark.parametrize("what", WRITES)
def test_the_page_is_the_last_read_before_the_first_request_that_writes(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    case = _ready(daemon, fake, what)

    answer = WRITES[what][1](case)

    assert answer["ok"] is True, answer
    asked = daemon.since_mark()
    first = next(n for n, (method, _path) in enumerate(asked) if method != "GET")
    assert asked[first - 1] == ("GET", f"/v1/pages/{case.page_id}")


@pytest.mark.parametrize("what", ["apply_template_destructive", "add_comment on a block"])
def test_a_page_moved_out_while_its_blocks_are_read_is_not_written(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    case = _ready(daemon, fake, what)
    # The first read of the blocks of an erase is that of `read_body`, before the call.
    left = [1 + (what == "apply_template_destructive")]

    def hook() -> None:
        if "/children" in fake.requests[-1][1]:
            left[0] -= 1
            if left[0] == 0:
                fake.set_parent(P2, AWAY)

    fake.slow("GET", hook)

    answer = WRITES[what][1](case)

    assert answer.get("code") == "forbidden", answer
    assert daemon.sent() == [] and left[0] <= 0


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
    assert len(daemon.sent()) == 1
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
    assert len(daemon.sent()) == 1
    assert _holds(fake, case.page_id) == before


def test_a_page_moved_to_a_collection_trove_does_not_sync_is_unknown_collection(
    daemon: Daemon, fake: FakeNotion
) -> None:
    case = _ready(daemon, fake, "append_body")
    _wait_out(fake, "PATCH", lambda: fake.set_parent(P2, {
        "type": "data_source_id", "data_source_id": "00000000-0000-4000-8000-0000000000ee"}))

    answer = _append(case)

    _assert_failed(daemon, answer, "unknown_collection")
    assert len(daemon.sent()) == 1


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
    _going_on(daemon, fake)

    _assert_failed(daemon, answer, code)
    assert len(daemon.sent()) == 1
    assert _holds(fake, P2) == before


@pytest.mark.parametrize("status", [429, 502])
def test_a_page_moved_before_the_second_block_is_trashed_stops_the_delete(
    daemon: Daemon, fake: FakeNotion, status: int
) -> None:
    case = _ready(daemon, fake, "delete_blocks")
    ids = [b["id"] for b in case.blocks]
    _wait_out(fake, "DELETE", lambda: fake.set_parent(P2, AWAY), after=1, status=status)

    answer = case.body("delete_blocks", block_ids=ids)

    if status == 502:  # the request lost may land yet
        _assert_unknown(daemon, answer)
    else:
        _assert_failed(daemon, answer, "forbidden", partial=True)
    assert "other_db" in answer["error"]
    row = daemon.writes()[-1]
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
def test_a_page_not_moved_is_written_after_it_is_read_again(
    daemon: Daemon, fake: FakeNotion, what: str, waits: bool
) -> None:
    """Once more after a wait, and right before the request where the look read blocks too."""
    case = _ready(daemon, fake, what)
    _first, send, method, reads = WRITES[what]
    if waits:
        _wait_out(fake, method)

    answer = send(case)

    assert answer["ok"] is True, answer
    assert daemon.writes()[-1]["state"] == "done"
    # The body of the page created, read before each look at it, is empty: the page is read for
    # the trash too.
    again = 1 + (what in LOOKS_AT_BLOCKS) + (what == "revert of a create_page")
    assert _reads(daemon, fake, case.page_id) == reads + waits * again
    if waits:
        asked = daemon.since_mark()
        _refused, sent = [n for n, (m, _path) in enumerate(asked) if m != "GET"][:2]
        assert asked[sent - 1] == ("GET", f"/v1/pages/{case.page_id}")


def test_each_wait_of_one_request_takes_a_look_of_its_own(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The page moves during the second wait: the look after the first does not do."""
    case = _ready(daemon, fake, "append_body")
    _wait_out(fake, "PATCH")
    _wait_out(fake, "PATCH", lambda: fake.set_parent(P2, AWAY))

    answer = _append(case)

    _assert_failed(daemon, answer, "forbidden")
    assert len(daemon.sent()) == 2
    assert fake.block_ids(P2) == [b["id"] for b in case.blocks]


# -- an answer lost: the request sent once more ------------------------------------

# The writes that send a request once more after its answer was lost: its method, and
# whether the write had put blocks in the body by then.
TWICE: dict[str, tuple[str, bool]] = {
    "replace_body": ("DELETE", True),
    "revert of a replace_body": ("DELETE", True),
    "revert of an append_body": ("DELETE", False),
    "delete_blocks": ("DELETE", False),
    "revert of a delete_blocks": ("PATCH", False),
}
WHY = [("fails", "notion_error"), ("stops", "sync_down")]


def _times(d: Daemon, fake: FakeNotion, method: str) -> int:
    return sum(m == method for m, _p in d.sent())


@pytest.mark.parametrize("what", TWICE)
def test_a_page_moved_after_a_lost_answer_is_not_written_again(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """The request sent may land yet: the page moved does not tell that it did not."""
    case = _ready(daemon, fake, what)
    method, _partial = TWICE[what]
    _wait_out(fake, method, lambda: fake.set_parent(P2, AWAY), status=502)

    answer = WRITES[what][1](case)

    _assert_unknown(daemon, answer)
    assert "other_db" in answer["error"]
    assert _times(daemon, fake, method) == 1


@pytest.mark.parametrize("why, _code", WHY)
@pytest.mark.parametrize("what", TWICE)
def test_a_look_that_cannot_be_taken_after_a_lost_answer_is_unknown(
    daemon: Daemon, fake: FakeNotion, what: str, why: str, _code: str
) -> None:
    case = _ready(daemon, fake, what)
    method, _partial = TWICE[what]
    _wait_out(fake, method, lambda: break_reads(daemon, fake, f"^/v1/pages/{P2}$", why),
              status=502)

    answer = WRITES[what][1](case)
    _going_on(daemon, fake)

    _assert_unknown(daemon, answer)
    assert _times(daemon, fake, method) == 1


@pytest.mark.parametrize("why, _code", WHY)
@pytest.mark.parametrize("what", TWICE)
def test_a_look_that_cannot_be_taken_after_a_lost_answer_and_a_429_is_unknown(
    daemon: Daemon, fake: FakeNotion, what: str, why: str, _code: str
) -> None:
    case = _ready(daemon, fake, what)
    method, _partial = TWICE[what]
    _wait_out(fake, method, status=502)
    _wait_out(fake, method, lambda: break_reads(daemon, fake, f"^/v1/pages/{P2}$", why))

    answer = WRITES[what][1](case)
    _going_on(daemon, fake)

    _assert_unknown(daemon, answer)
    assert _times(daemon, fake, method) == 2


@pytest.mark.parametrize("lost", [True, False], ids=["a lost answer", "no lost answer"])
@pytest.mark.parametrize("what", TWICE)
def test_a_stop_in_the_wait_of_a_429_is_unknown_once_an_answer_was_lost(
    daemon: Daemon, fake: FakeNotion, what: str, lost: bool
) -> None:
    case = _ready(daemon, fake, what)
    method, partial = TWICE[what]
    daemon.client._stop = stop = threading.Event()
    if lost:
        _wait_out(fake, method, status=502)
    _wait_out(fake, method, stop.set)

    answer = WRITES[what][1](case)
    _going_on(daemon, fake)

    if lost:
        _assert_unknown(daemon, answer)
    else:
        _assert_failed(daemon, answer, "sync_down", partial=partial)
    assert _times(daemon, fake, method) == 1 + lost


@pytest.mark.parametrize("what", TWICE)
def test_a_stop_between_the_look_and_the_second_request_is_unknown(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """The look is answered, and finds the page in its place: what is stopped is the
    request itself."""
    case = _ready(daemon, fake, what)
    method, _partial = TWICE[what]
    daemon.client._stop = stop = threading.Event()

    def at_the_look() -> None:
        if fake.requests[-1][1] == f"/v1/pages/{P2}":
            stop.set()

    _wait_out(fake, method, lambda: fake.slow("GET", at_the_look), status=502)

    answer = WRITES[what][1](case)
    _going_on(daemon, fake)

    _assert_unknown(daemon, answer)
    assert _times(daemon, fake, method) == 1
    assert _reads(daemon, fake, P2) == WRITES[what][3] + 1  # the look was answered, once


@pytest.mark.parametrize("why, code", WHY)
@pytest.mark.parametrize("what", TWICE)
def test_a_look_that_cannot_be_taken_after_a_429_alone_is_failed(
    daemon: Daemon, fake: FakeNotion, what: str, why: str, code: str
) -> None:
    case = _ready(daemon, fake, what)
    method, partial = TWICE[what]
    _wait_out(fake, method, lambda: break_reads(daemon, fake, f"^/v1/pages/{P2}$", why))

    answer = WRITES[what][1](case)
    _going_on(daemon, fake)

    _assert_failed(daemon, answer, code, partial=partial)
    assert _times(daemon, fake, method) == 1


@pytest.mark.parametrize("what", TWICE)
def test_a_page_not_moved_after_a_lost_answer_is_written_after_one_more_read_of_it(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    case = _ready(daemon, fake, what)
    _first, send, _method, reads = WRITES[what]
    _wait_out(fake, TWICE[what][0], status=502)

    answer = send(case)

    assert answer["ok"] is True, answer
    assert daemon.writes()[-1]["state"] == "done"
    assert _reads(daemon, fake, P2) == reads + 1


@pytest.mark.parametrize("what", TWICE)
def test_a_page_is_not_looked_at_again_once_the_second_answer_is_lost(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    case = _ready(daemon, fake, what)
    _first, send, _method, reads = WRITES[what]
    method = TWICE[what][0]
    _wait_out(fake, method, status=502)
    _wait_out(fake, method, status=502)

    answer = send(case)

    assert answer["ok"] is False and "twice" in answer["error"], answer
    assert _times(daemon, fake, method) == 2
    assert _reads(daemon, fake, P2) == reads + 1


def test_a_page_moved_before_the_first_block_is_restored_counts_no_blocks(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Nothing was sent: the refusal says what stopped it, and that alone, as that of
    any other write of a body does."""
    case = _ready(daemon, fake, "revert of a delete_blocks")
    _wait_out(fake, "GET", lambda: fake.set_parent(P2, AWAY), after=1)

    answer = case.revert()

    _assert_failed(daemon, answer, "forbidden")
    assert daemon.sent() == []
    assert answer["error"] == "forbidden: profile 'old_only' has no write on 'other_db'"


def test_a_page_moved_once_the_answer_for_the_second_block_was_lost_is_unknown(
    daemon: Daemon, fake: FakeNotion
) -> None:
    case = Case(daemon, fake)
    ids = [b["id"] for b in case.blocks]
    case.first = case.body("delete_blocks", block_ids=ids)
    daemon.mark = len(fake.requests)
    _wait_out(fake, "PATCH", lambda: fake.set_parent(P2, AWAY), after=1, status=502)

    answer = case.revert()

    _assert_unknown(daemon, answer)
    assert "other_db" in answer["error"], answer
    progress = json.loads(daemon.writes()[-1]["after_json"])
    assert len(progress["restored_ids"]) == len(progress["left"]) == 1, progress
    assert _times(daemon, fake, "PATCH") == 2  # one for each block


@pytest.mark.parametrize("what, applied, landed", [
    ("append_body", False, False),
    ("append_body", True, False),  # nothing says which blocks are its own
    ("update_block", False, False),
    ("update_block", True, True),
    ("revert of an update_block", False, False),
    ("revert of an update_block", True, True),
])
def test_a_write_of_content_is_not_sent_again_after_a_lost_answer(
    daemon: Daemon, fake: FakeNotion, what: str, applied: bool, landed: bool
) -> None:
    case = _ready(daemon, fake, what)
    _first, send, method, reads = WRITES[what]
    _wait_out(fake, method, status=502, applied=applied)

    answer = send(case)

    if landed:
        assert answer["ok"] is True, answer
        assert daemon.writes()[-1]["state"] == "done"
    else:
        _assert_unknown(daemon, answer)
    assert len(daemon.sent()) == 1
    assert _reads(daemon, fake, P2) == reads


BODIES = ["append_body", "update_block", "revert of an update_block", *TWICE]


@pytest.mark.parametrize("what, status", [
    *((what, 429) for what in BODIES),
    *((what, 502) for what, (_method, partial) in TWICE.items() if not partial),
])
def test_the_body_of_a_page_moved_away_before_anything_landed_is_not_read(
    daemon: Daemon, fake: FakeNotion, what: str, status: int
) -> None:
    case = _ready(daemon, fake, what)
    _first, send, method, _reads_of_it = WRITES[what]
    _wait_out(fake, method, lambda: fake.set_parent(P2, AWAY), status=status)

    answer = send(case)

    if status == 502:
        _assert_unknown(daemon, answer)
    else:
        _assert_failed(daemon, answer, "forbidden")
    sent = daemon.since_mark()
    after = sent[max(i for i, (m, _p) in enumerate(sent) if m != "GET") + 1:]
    assert [p for _m, p in after if p.startswith(f"/v1/blocks/{P2}")] == [], after


def test_a_restore_refused_by_the_place_of_the_page_goes_on_once_it_is_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    case = _ready(daemon, fake, "revert of a delete_blocks")
    _wait_out(fake, "PATCH", lambda: fake.set_parent(P2, AWAY))
    refused = case.revert()
    fake.set_parent(P2, HOME)

    answer = case.revert()

    assert refused["error"].endswith(
        f"revert write {case.first['write_id']} again to take them out of the trash"), refused
    assert answer["ok"] is True and answer["left"] == [], answer
    assert fake.block_ids(P2) == [b["id"] for b in case.blocks]


FLIPS = ["trash_page", "restore_page", "revert of a trash_page", "revert of a restore_page"]


@pytest.mark.parametrize("what", FLIPS)
def test_a_page_moved_after_a_lost_answer_is_not_trashed_nor_restored(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    case = _ready(daemon, fake, what)
    before = _holds(fake, P2)
    _wait_out(fake, "PATCH", lambda: fake.set_parent(P2, AWAY), status=502)

    answer = WRITES[what][1](case)

    _assert_failed(daemon, answer, "forbidden")
    assert len(daemon.sent()) == 1
    assert _holds(fake, P2) == before


@pytest.mark.parametrize("what", ["revert of a restore_page", "revert of a create_page"])
def test_a_page_moved_while_its_body_is_read_is_not_trashed(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """Nothing was sent by then: the row is `refused`."""
    case = _ready(daemon, fake, what)
    before = _holds(fake, case.page_id)
    fake.fail(f"^/v1/blocks/{case.page_id}", 500, times=1, method="GET",
              then=lambda: fake.set_parent(case.page_id, AWAY))

    answer = WRITES[what][1](case)

    assert answer.get("code") == "forbidden", answer
    last = daemon.writes()[-1]
    assert (last["state"], last["reason"]) == ("refused", "forbidden")
    assert daemon.sent() == []
    assert _holds(fake, case.page_id) == before
