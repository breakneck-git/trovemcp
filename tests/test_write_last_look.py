"""A write that reads the body of a page reads the page once more right before its first
request: where the page is then, and whether it is in the trash, decides whether anything is
sent. Between the requests of one write the page is not read again.

The pages are those of `test_write_read_last`: `PAGE` is four links below the page whose area
the profile holds. Every id and text is invented.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from daemon import Daemon
from fake_notion import FakeNotion
from test_body import block
from test_delete_blocks_own_content import _own
from test_read_body import _put
from test_write_live_place import _body_version
from test_write_outside import _id, outside_daemon  # noqa: F401
from test_write_place_repeat import _wait_out
from test_write_read_last import (  # noqa: F401 - `_profiles` is a fixture
    CLIMB,
    OUT,
    PAGE,
    Send,
    _as_asked,
    _call,
    _profiles,
)

from trove.notion import LOOKS_MAX

THERE = {"type": "page_id", "page_id": _id(102)}


def _body(fake: FakeNotion, *more: dict) -> list[dict]:
    blocks = [block("paragraph", "p0"), block("paragraph", "p1"), *more]
    _put(fake, PAGE, blocks)
    return blocks


def _by_body(op: str, **asked: Any) -> Callable[[Daemon, FakeNotion, str], Send]:
    def made(d: Daemon, fake: FakeNotion, profile: str) -> Send:
        blocks = _body(fake)
        ids = {"block_ids": [blocks[1]["id"]]} if op == "delete_blocks" else (
            {"block_id": blocks[1]["id"]} if op == "update_block" else {})
        version = _body_version(d, PAGE)
        return lambda: _call(d, op, profile=profile, expected_body_version=version,
                             **ids, **asked)
    return made


def _own_deleted(d: Daemon, fake: FakeNotion, profile: str) -> Send:
    """A block that holds a page, whose trash takes a level of its own."""
    holder = block("toggle", "holder", children=[_own("child_page")])
    _body(fake, holder)
    version = _body_version(d, PAGE)
    return lambda: _call(d, "delete_blocks", profile=profile, block_ids=[holder["id"]],
                         expected_body_version=version)


def _back(of: Callable[[Daemon, FakeNotion, str], Send]
          ) -> Callable[[Daemon, FakeNotion, str], Send]:
    def made(d: Daemon, fake: FakeNotion, profile: str) -> Send:
        first = of(d, fake, profile)()
        assert first["ok"] is True, first
        return lambda: d.revert(first["write_id"], profile=profile)
    return made


def _many_deleted(d: Daemon, fake: FakeNotion, profile: str) -> Send:
    """Each is read by its id before the first comes back."""
    blocks = _body(fake, *(block("paragraph", f"d{n}") for n in range(8)))
    version = _body_version(d, PAGE)
    return lambda: _call(d, "delete_blocks", profile=profile, expected_body_version=version,
                         block_ids=[b["id"] for b in blocks[2:]])


def _trash_lost(d: Daemon, fake: FakeNotion, profile: str) -> Send:
    """The delete lost the answer to its last trash: the revert sends that one again first."""
    blocks = _body(fake, *(block("paragraph", f"d{n}") for n in range(3)))
    version = _body_version(d, PAGE)
    fake.fail(rf"^/v1/blocks/{blocks[4]['id']}$", 502, 9, method="DELETE")
    first = _call(d, "delete_blocks", profile=profile, expected_body_version=version,
                  block_ids=[b["id"] for b in blocks[2:]])
    assert first.get("code") == "outcome_unknown", first
    fake.clear_failures()
    return lambda: d.revert(first["write_id"], profile=profile)


def _comment(d: Daemon, fake: FakeNotion, profile: str) -> Send:
    _body(fake)
    return lambda: _call(d, "add_comment", profile=profile, text="note", anchor="p1")


APPEND = _by_body("append_body", markdown="a\n\nb")
REPLACE = _by_body("replace_body", markdown="a\n\nb")
UPDATE = _by_body("update_block", markdown="new")
WRITES: dict[str, Callable[[Daemon, FakeNotion, str], Send]] = {
    "append_body": APPEND,
    "replace_body": REPLACE,
    "update_block": UPDATE,
    "delete_blocks": _by_body("delete_blocks"),
    "delete_blocks of a page in a block": _own_deleted,
    "revert of an append_body": _back(APPEND),
    "revert of a replace_body": _back(REPLACE),
    "revert of an update_block": _back(UPDATE),
    "revert of a delete_blocks": _back(_many_deleted),
    "revert of a delete_blocks of a page in a block": _back(_own_deleted),
    "revert of a delete_blocks that lost an answer": _trash_lost,
    "add_comment on a block": _comment,
}
# The method of the first request that writes, where it is not a PATCH.
FIRST = {"delete_blocks": "DELETE", "delete_blocks of a page in a block": "DELETE",
         "revert of an append_body": "DELETE",
         "revert of a delete_blocks that lost an answer": "DELETE",
         "add_comment on a block": "POST"}
WRITE = pytest.mark.parametrize("what", WRITES)
PROFILE = pytest.mark.parametrize("profile", ["both", "area"])


def _ready(d: Daemon, fake: FakeNotion, what: str, profile: str) -> Send:
    send = WRITES[what](d, fake, profile)
    d.mark = len(fake.requests)
    return send


def _wait_at_first(fake: FakeNotion, what: str, then: Callable[[], object] | None = None) -> None:
    _wait_out(fake, FIRST.get(what, "PATCH"), then)


def _before_writes(d: Daemon) -> list[str]:
    """The request right before each that writes."""
    asked = [(m, p.partition("?")[0]) for m, p in d.since_mark()]
    return [asked[n - 1][1] for n, (method, _p) in enumerate(asked) if method != "GET"]


@PROFILE
@WRITE
@pytest.mark.parametrize("waits", [False, True], ids=["at once", "after a wait"])
def test_the_page_is_the_last_read_before_the_first_request_that_writes(
    daemon: Daemon, fake: FakeNotion, what: str, profile: str, waits: bool
) -> None:
    send = _ready(daemon, fake, what, profile)
    if waits:
        _wait_at_first(fake, what)

    answer = send()

    assert answer["ok"] is True, answer
    before = _before_writes(daemon)
    assert before[:1 + waits] == [f"/v1/pages/{PAGE}"] * (1 + waits), before
    # And no more: a write begun goes on.
    assert f"/v1/pages/{PAGE}" not in before[1 + waits:], before


@PROFILE
@WRITE
@pytest.mark.parametrize("waits", [False, True], ids=["at once", "after a wait"])
def test_a_page_moved_out_while_its_body_is_read_is_not_written(
    daemon: Daemon, fake: FakeNotion, what: str, profile: str, waits: bool
) -> None:
    """After a wait the body is read again, where the write erases some of it. With no request
    sent, the answer does not count what of it landed, as after one Notion refused."""
    send = _ready(daemon, fake, what, profile)
    if waits:
        _wait_at_first(fake, what, lambda: _as_page_read_last(
            fake, lambda: fake.set_parent(PAGE, OUT)))
    else:
        _as_asked(fake, f"/v1/blocks/{PAGE}/children", lambda: fake.set_parent(PAGE, OUT))

    answer = send()

    assert answer.get("code") == "forbidden", answer
    assert len(daemon.sent()) == int(waits), daemon.sent()
    assert waits or "; 0 of " not in answer["error"], answer


def _once_body_read(fake: FakeNotion, then: Callable[[], object]) -> None:
    """`then` as the page is read next after its body: the body itself was read whole."""
    listed, done = f"/v1/blocks/{PAGE}/children", [False]

    def hook() -> None:
        asked = [p.partition("?")[0] for _m, p, *_ in fake.requests[mark:]]
        if not done[0] and asked[-1] == f"/v1/pages/{PAGE}" and listed in asked:
            done[0] = True
            then()

    mark = len(fake.requests)
    fake.slow("GET", hook)


def _as_page_read_last(fake: FakeNotion, then: Callable[[], object]) -> None:
    """`then` as anything is read after the page, or, with nothing read after it, as the page
    itself is."""
    _as_asked(fake, f"/v1/pages/{PAGE}", then)


@WRITE
@pytest.mark.parametrize("waits", [False, True], ids=["at once", "after a wait"])
@pytest.mark.parametrize("moved", [False, True], ids=["in its place", "moved"])
def test_a_page_put_in_the_trash_once_its_body_is_read_is_not_written(
    daemon: Daemon, fake: FakeNotion, what: str, waits: bool, moved: bool
) -> None:
    send = _ready(daemon, fake, what, "both")

    def gone() -> None:
        fake.trash(PAGE)
        if moved:
            fake.set_parent(PAGE, THERE)

    if waits:
        _wait_at_first(fake, what, gone)
    else:
        _once_body_read(fake, gone)

    answer = send()

    assert answer.get("code") == "invalid_value", answer
    assert f"page {PAGE} is in the trash: restore it first" in answer["error"]
    assert len(daemon.sent()) == int(waits), daemon.sent()


@WRITE
def test_a_page_put_in_the_trash_while_its_body_is_read_is_not_written(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """Notion lists nothing of it then: the read is refused before the look at the page."""
    send = _ready(daemon, fake, what, "both")
    _as_asked(fake, f"/v1/blocks/{PAGE}/children", lambda: fake.trash(PAGE))

    answer = send()

    assert answer.get("code") == "body_not_kept", answer
    assert f"restore {PAGE} from the trash" in answer["error"], answer
    assert daemon.sent() == []


@PROFILE
@WRITE
def test_a_page_put_in_the_trash_out_of_the_area_while_its_body_is_read_is_only_forbidden(
    daemon: Daemon, fake: FakeNotion, what: str, profile: str
) -> None:
    """What became of a page the profile does not hold is not told; its row says it."""
    send = _ready(daemon, fake, what, profile)

    def gone() -> None:
        fake.trash(PAGE)
        fake.set_parent(PAGE, OUT)

    _as_asked(fake, f"/v1/blocks/{PAGE}/children", gone)

    answer = send()

    assert answer.get("code") == "forbidden", answer
    assert "trash" not in answer["error"], answer
    assert daemon.sent() == []
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"]) == ("failed", "body_not_kept"), dict(row)


@PROFILE
@pytest.mark.parametrize("what", ["append_body", "delete_blocks", "add_comment on a block"])
@pytest.mark.parametrize("waits", [False, True], ids=["at once", "after a wait"])
def test_a_page_in_the_trash_and_out_of_the_area_is_not_said_to_be_in_the_trash(
    daemon: Daemon, fake: FakeNotion, what: str, profile: str, waits: bool
) -> None:
    """What became of a page the profile does not hold is not told."""
    send = _ready(daemon, fake, what, profile)

    def gone() -> None:
        fake.trash(PAGE)
        fake.set_parent(PAGE, OUT)

    if waits:
        _wait_at_first(fake, what, gone)
    else:
        _once_body_read(fake, gone)

    answer = send()

    assert answer.get("code") == "forbidden", answer
    assert "in the trash" not in answer["error"], answer
    assert len(daemon.sent()) == int(waits), daemon.sent()


@pytest.mark.parametrize("what", ["append_body", "replace_body", "delete_blocks",
                                  "add_comment on a block"])
def test_a_page_above_moved_out_while_the_read_of_the_body_waited_is_seen(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """The page itself stays under the same parent: the look due after the wait goes up."""
    send = _ready(daemon, fake, what, "area")
    fake.fail(f"^/v1/blocks/{PAGE}/children$", 429, 1, method="GET", code="rate_limited",
              retry_after="30", then=lambda: fake.set_parent(CLIMB[1], OUT))

    answer = send()

    assert answer.get("code") == "forbidden", answer
    assert daemon.sent() == []


def test_a_page_put_in_the_trash_between_two_requests_gets_nothing_more(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The second request waits out a 429, and the look after the wait finds the page gone."""
    send = _by_body("append_body", markdown="\n\n".join(f"n{n}" for n in range(150)))(
        daemon, fake, "both")
    daemon.mark = len(fake.requests)
    _wait_out(fake, "PATCH", lambda: fake.trash(PAGE), after=1)

    answer = send()

    assert answer.get("code") == "partial_write", answer
    assert f"page {PAGE} is in the trash: restore it first" in answer["error"]
    assert len(daemon.sent()) == 2, daemon.sent()  # the second is the one the 429 answered


def test_a_comment_on_a_page_in_the_trash_is_not_sent(daemon: Daemon, fake: FakeNotion) -> None:
    """Nothing is read after the page here: its first read tells."""
    fake.trash(PAGE)
    daemon.mark = len(fake.requests)

    answer = _call(daemon, "add_comment", profile="both", text="note")

    assert answer.get("code") == "invalid_value", answer
    assert "is in the trash: restore it first" in answer["error"]
    assert daemon.sent() == []


@WRITE
def test_a_page_moved_within_the_area_while_its_body_is_read_is_looked_at_whole(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    send = _ready(daemon, fake, what, "both")
    _as_asked(fake, f"/v1/blocks/{PAGE}/children", lambda: fake.set_parent(PAGE, THERE))

    answer = send()

    assert answer["ok"] is True, answer
    assert _before_writes(daemon)[0] == f"/v1/pages/{PAGE}"


def test_a_page_moved_during_every_look_is_not_written(daemon: Daemon, fake: FakeNotion) -> None:
    send = _ready(daemon, fake, "delete_blocks", "both")
    places = [_id(103), _id(102)]

    def hook() -> None:
        if fake.requests[-1][1].partition("?")[0] == f"/v1/blocks/{PAGE}/children":
            places.reverse()
            fake.set_parent(PAGE, {"type": "page_id", "page_id": places[0]})

    fake.slow("GET", hook)

    answer = send()

    assert answer.get("code") == "notion_error", answer
    assert daemon.sent() == []
    assert places and len(daemon.since_mark()) < 20 * (LOOKS_MAX + 1)


@pytest.mark.parametrize("what", ["append_body", "delete_blocks", "add_comment"])
def test_a_page_in_the_trash_with_one_above_it_is_written_once_that_one_is_back(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """Restoring the page itself does not bring it back then: the refusal names the way."""
    if what == "add_comment":
        fake.trash(_id(103))
        daemon.mark = len(fake.requests)

        def send() -> dict:
            return _call(daemon, what, profile="both", text="note")
    else:
        send = _ready(daemon, fake, what, "both")
        # The last look at the page finds it: its body was read whole before that.
        _as_asked(fake, f"/v1/blocks/{PAGE}/children", lambda: _as_asked(
            fake, f"/v1/pages/{PAGE}", lambda: fake.trash(_id(103))))

    answer = send()

    assert answer.get("code") == "invalid_value", answer
    assert ("restore it first, or the page or the database above it that it went there with"
            in answer["error"])
    assert daemon.sent() == []

    fake.restore(_id(103))
    again = send()
    assert again["ok"] is True, again
