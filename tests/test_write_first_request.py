"""A page moved or edited while a read of a write waits, before its first request.

The place of the page, and what else the write goes by, is looked at before the first
request; where the client had to wait on a read since, it is looked at again
(`NotionClient.look_if_paused`). With no wait the requests are those there were.

The pages are those of `test_write_outside`, the place repeats of a request sent again
those of `test_write_place_repeat`. Every id, name and value is invented.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest
from daemon import DS_MAIN, DS_OTHER, P2, P4, Daemon
from fake_notion import FakeNotion
from test_body import block
from test_read_body import _put
from test_write_live_place import _body_version
from test_write_nested_place import _pause
from test_write_outside import CHILD, STRAY, outside_daemon  # noqa: F401
from test_write_place_repeat import AWAY, _holds, _reads, _wait_out
from test_write_update_window import MANY, cut_owner

from trove.notion import LOOKS_MAX

ROOT = "00000000-0000-4000-8000-0000000a0001"
LINK = "00000000-0000-4000-8000-0000000a0100"  # ROOT > LINK
PAGE = "00000000-0000-4000-8000-0000000a0101"  # ROOT > LINK > PAGE
PROFILES = f"""
[profiles.area]
admin = ["example_db", "page:{ROOT}"]

[profiles.both]
admin = ["example_db", "other_db", "page:{ROOT}"]
"""
UNDER_STRAY = {"type": "page_id", "page_id": STRAY}
OF_PAGE = f"^/v1/pages/{LINK}$"  # the place of PAGE is told by this read, after its own


@dataclass
class Case:
    daemon: Daemon
    fake: FakeNotion
    profile: str
    page_id: str

    def call(self, op: str, **asked: Any) -> dict:
        return self.daemon.call(op=op, profile=self.profile, page_id=self.page_id, **asked)

    def version(self) -> str:
        return self.daemon.version(self.page_id)

    def revert(self, first: dict) -> dict:
        assert first["ok"] is True, first
        return self.daemon.call(op="revert", profile=self.profile, write_id=first["write_id"])


Send = Callable[[], dict]


@dataclass(frozen=True)
class Write:
    """`ready`: what is done first, and what then sends the write. `page_id`: its page.
    `waits`: the read that waits, the last before the first request, but for the page read
    again after it. `asked`: the requests up to the first that writes, that one too, with no
    wait. `reads`: how many times one look reads the page, twice where it reads one above it or
    the one it goes under: what changed while that read waited is seen by the first look.
    `last`: whether the page is read once more after what the look reads after it."""

    page_id: str
    ready: Callable[[Case], Send]
    waits: str
    asked: int
    reads: int = 1
    last: bool = False

    @property
    def state(self) -> str:
        """The row of one that found itself stopped so."""
        return "refused" if self.reads == 2 else "failed"


def _retitle(c: Case) -> dict:
    return c.call("update_page", expected_version=c.version(), properties={"title": "Ours"})


def _long_list(c: Case) -> Send:
    cut_owner(c.daemon, c.fake)
    return lambda: c.call("update_page", expected_version=c.version(),
                          properties={"Owner": MANY[:3]})


def _after(first: Callable[[Case], dict]) -> Callable[[Case], Send]:
    def ready(c: Case) -> Send:
        done = first(c)
        return lambda: c.revert(done)

    return ready


def _restore(c: Case) -> Send:
    assert c.call("trash_page")["ok"] is True
    return lambda: c.call("restore_page")


def _erase(c: Case) -> Send:
    version = _body_version(c.daemon)
    return lambda: c.call("apply_template_destructive", template="default",
                          expected_body_version=version)


def _reply(c: Case) -> Send:
    first = c.call("add_comment", text="note")
    return lambda: c.call("add_comment", text="reply", discussion_id=first["discussion_id"])


WRITES = {
    "update_page": Write(PAGE, lambda c: lambda: _retitle(c), OF_PAGE, 4, reads=2),
    "update_page of a list of 25 or more":
        Write(P4, _long_list, f"^/v1/pages/{P4}/properties/eown", 3),
    "revert of an update_page": Write(PAGE, _after(_retitle), OF_PAGE, 4, reads=2),
    "trash_page": Write(PAGE, lambda c: lambda: c.call("trash_page"), OF_PAGE, 4, reads=2),
    "restore_page": Write(PAGE, _restore, OF_PAGE, 4, reads=2),
    "revert of a trash_page":
        Write(PAGE, _after(lambda c: c.call("trash_page")), OF_PAGE, 4, reads=2),
    "add_comment": Write(PAGE, lambda c: lambda: c.call("add_comment", text="note"),
                         OF_PAGE, 4, reads=2),
    "add_comment on a block":
        Write(P2, lambda c: lambda: c.call("add_comment", text="note", anchor="a"),
              f"^/v1/blocks/{P2}/children", 5, last=True),
    "add_comment in a discussion": Write(P2, _reply, "^/v1/comments", 4),
    "apply_template_destructive": Write(P2, _erase, f"^/v1/blocks/{P2}/children", 5,
                                        last=True),
    "move_page to a collection":
        Write(PAGE, lambda c: lambda: c.call("move_page", parent={"collection": "example_db"}),
              OF_PAGE, 4, reads=2),
    "move_page under a page":
        Write(P2, lambda c: lambda: c.call("move_page", parent={"page_id": CHILD}),
              f"^/v1/pages/{CHILD}$", 4, reads=2),
    "revert of a move_page":
        Write(P2, _after(lambda c: c.call("move_page", parent={"page_id": CHILD})),
              f"^/v1/pages/{CHILD}$", 4, reads=2),
}
EACH = pytest.mark.parametrize("what", WRITES)


def _ready(daemon: Daemon, fake: FakeNotion, what: str, profile: str = "area"
           ) -> tuple[Case, Send]:
    daemon.profiles_path.write_text(PROFILES)
    _put(fake, P2, [block("paragraph", "a"), block("paragraph", "b")])
    case = Case(daemon, fake, profile, WRITES[what].page_id)
    send = WRITES[what].ready(case)
    daemon.mark = len(fake.requests)
    return case, send


def _away(case: Case) -> dict:
    return UNDER_STRAY if case.page_id == PAGE else AWAY


def _assert_not_sent(d: Daemon, fake: FakeNotion, answer: dict, code: str,
                     state: str = "failed") -> None:
    assert answer.get("code") == code, answer
    assert d.sent() == []
    last = d.writes()[-1]
    assert (last["state"], last["reason"]) == (state, code), last


def _asked(d: Daemon, fake: FakeNotion) -> int:
    """The requests up to the first that writes, that one too."""
    methods = [m for m, _p, _b, _h in d.requests()]
    return next(n for n, m in enumerate(methods, 1) if m != "GET")


@pytest.mark.parametrize("status", [429, 503])
@EACH
def test_a_page_moved_while_a_read_waited_is_not_written(
    daemon: Daemon, fake: FakeNotion, what: str, status: int
) -> None:
    case, send = _ready(daemon, fake, what)
    before = _holds(fake, case.page_id)
    _pause(fake, WRITES[what].waits, lambda: fake.set_parent(case.page_id, _away(case)),
           status=status)

    answer = send()

    _assert_not_sent(daemon, fake, answer, "forbidden", WRITES[what].state)
    assert _holds(fake, case.page_id) == before
    assert fake.page(case.page_id)["parent"] == _away(case)


@pytest.mark.parametrize("what", [what for what, w in WRITES.items() if w.page_id != PAGE])
def test_a_row_moved_to_a_place_held_while_a_read_waited_is_a_conflict(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    case, send = _ready(daemon, fake, what, "both")
    _pause(fake, WRITES[what].waits, lambda: fake.set_parent(case.page_id, AWAY))

    answer = send()

    _assert_not_sent(daemon, fake, answer, "version_conflict", WRITES[what].state)


@EACH
def test_a_page_that_stays_is_written_after_one_more_look(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    case, send = _ready(daemon, fake, what)
    _pause(fake, WRITES[what].waits)

    answer = send()

    assert answer["ok"] is True, answer
    before = daemon.requests()[:_asked(daemon, fake)]
    page = ("GET", f"/v1/pages/{case.page_id}")
    assert [(m, p) for m, p, _b, _h in before].count(page) == (
        2 * WRITES[what].reads + WRITES[what].last)
    assert len(daemon.sent()) == 1


@EACH
def test_with_no_wait_the_requests_before_the_write_are_those_there_were(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    _case, send = _ready(daemon, fake, what)

    assert send()["ok"] is True

    assert _asked(daemon, fake) == WRITES[what].asked


@EACH
def test_a_look_that_waits_every_time_stops_the_write_before_it_is_sent(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    case, send = _ready(daemon, fake, what)
    _pause(fake, WRITES[what].waits)
    for n in range(2 * LOOKS_MAX):  # the read of the page in each look
        _pause(fake, f"^/v1/pages/{case.page_id}$", after=1 + n)

    answer = send()

    _assert_not_sent(daemon, fake, answer, "notion_error")
    assert "waited" in answer["error"], answer
    looks = 2 * LOOKS_MAX
    assert _reads(daemon, fake, case.page_id) == (
        WRITES[what].reads * (1 + looks) + WRITES[what].last * looks)


def test_the_read_of_the_page_is_all_an_apply_template_waits_on(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Nothing is read after the page: what the read that waited answers is its place
    as it is."""
    daemon.profiles_path.write_text(PROFILES)
    _pause(fake, f"^/v1/pages/{P2}$", lambda: fake.set_parent(P2, AWAY))

    answer = daemon.call(op="apply_template", profile="area", page_id=P2, template="default")

    assert answer.get("code") == "forbidden", answer
    assert daemon.sent() == []


@pytest.mark.parametrize("what", ["update_page", "trash_page", "revert of an update_page",
                                  "revert of a trash_page"])
def test_a_page_edited_while_a_read_waited_is_not_written_over(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """The look is the one before a request is sent again: the version too."""
    case, send = _ready(daemon, fake, what)
    if what == "trash_page":
        version = case.version()

        def send() -> dict:
            return case.call("trash_page", expected_version=version)

    title = copy.deepcopy(fake.page(PAGE)["properties"]["title"])
    title["title"][0]["plain_text"] = title["title"][0]["text"]["content"] = "Theirs"
    _pause(fake, OF_PAGE, lambda: fake.page(PAGE)["properties"].update(title=title))

    answer = send()

    _assert_not_sent(daemon, fake, answer, "version_conflict", "refused")
    assert fake.page(PAGE)["properties"]["title"] == title


def test_the_place_a_page_goes_to_is_looked_at_again_too(
    daemon: Daemon, fake: FakeNotion
) -> None:
    case, _send = _ready(daemon, fake, "move_page under a page")
    _pause(fake, OF_PAGE, lambda: fake.set_parent(PAGE, UNDER_STRAY))

    answer = case.call("move_page", parent={"page_id": PAGE})

    _assert_not_sent(daemon, fake, answer, "forbidden", "refused")
    assert fake.page(P2)["parent"]["data_source_id"] == DS_MAIN != DS_OTHER


def test_the_key_of_a_comment_stopped_before_it_was_sent_is_free(
    daemon: Daemon, fake: FakeNotion
) -> None:
    case, _send = _ready(daemon, fake, "add_comment on a block")
    home = fake.page(P2)["parent"]
    _pause(fake, f"^/v1/blocks/{P2}/children", lambda: fake.set_parent(P2, AWAY))
    asked = {"text": "note", "anchor": "a", "idempotency_key": "note-1"}
    refused = case.call("add_comment", **asked)
    fake.set_parent(P2, home)

    answer = case.call("add_comment", **asked)

    assert refused["code"] == "forbidden", refused
    assert answer["ok"] is True, answer
    assert [c["id"] for c in fake.comments()] == [answer["comment_id"]]


@pytest.mark.parametrize("what", ["update_page", "trash_page"])
def test_a_page_moved_while_the_look_after_a_lost_answer_waited_is_not_written_again(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    _case, send = _ready(daemon, fake, what)
    _wait_out(fake, "PATCH", status=502)
    _pause(fake, OF_PAGE, lambda: fake.set_parent(PAGE, UNDER_STRAY), after=1)

    answer = send()

    assert answer.get("code") == "forbidden", answer
    assert len(daemon.sent()) == 1
    assert daemon.writes()[-1]["state"] == "failed"
