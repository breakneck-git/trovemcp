"""A body edited while a write that erases it waits to be sent again.

`replace_body` and `apply_template_destructive` take away the body read at
`expected_body_version`, `update_block` and its `revert` the content of a block of
it, with no copy in the trash. The client sends a request again after the pause a 429
asks for; before that the body is read anew, as it was before the first request,
and a body changed meanwhile is not erased: the write ends `failed`
version_conflict, nothing of it sent again.

The daemon and the profiles are those of `test_write_move`. Every id, name and value
is invented.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from daemon import P2, Daemon
from fake_notion import FakeNotion
from test_body import text
from test_write_move import move_daemon  # noqa: F401 - fixtures
from test_write_place_repeat import AWAY, WRITES, _ready, _wait_out

# The writes that erase the body they read first.
ERASE = ["replace_body", "revert of a replace_body", "apply_template_destructive",
         "update_block", "revert of an update_block"]


def _body(fake: FakeNotion) -> Any:
    """The top level of the page's body, each block as the fake holds it."""
    return copy.deepcopy(fake._children.get(P2))


def _edit(fake: FakeNotion) -> None:
    """Someone edits the text of the first block in Notion: same block, same id."""
    first = fake._children[P2][0]
    first[first["type"]]["rich_text"] = [text("edited in Notion meanwhile")]


def _body_gets(d: Daemon, fake: FakeNotion) -> int:
    return sum(m == "GET" and p.startswith(f"/v1/blocks/{P2}")
               for m, p, _b, _h in d.requests())


@pytest.mark.parametrize("what", ERASE)
def test_a_body_edited_in_the_wait_of_a_429_is_not_erased(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    case = _ready(daemon, fake, what)
    send, method = WRITES[what][1:3]
    _wait_out(fake, method, lambda: _edit(fake))

    answer = send(case)

    assert answer.get("code") == "version_conflict", answer
    assert "body has changed" in answer["error"], answer
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"]) == ("failed", "version_conflict"), row
    # A template's row keeps no version of the body.
    assert row["version_after"] == (
        None if what == "apply_template_destructive" else "unknown"), row
    assert len(daemon.sent()) == 1  # the request the 429 answered, not again
    edited = _body(fake)
    assert edited[0][edited[0]["type"]]["rich_text"][0]["plain_text"] == (
        "edited in Notion meanwhile")
    assert [m for m, _p in daemon.sent() if m == "DELETE"] == []


@pytest.mark.parametrize("what", ERASE)
def test_a_page_moved_and_its_body_edited_in_the_wait_of_a_429_is_refused_by_its_place(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """The place is looked at first, the body after: a page out of the profile is
    `forbidden`, whatever its body."""
    case = _ready(daemon, fake, what)
    send, method = WRITES[what][1:3]

    def meanwhile() -> None:
        fake.set_parent(P2, AWAY)
        _edit(fake)

    _wait_out(fake, method, meanwhile)

    answer = send(case)

    assert answer.get("code") == "forbidden", answer
    assert "other_db" in answer["error"], answer
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"]) == ("failed", "forbidden"), row
    assert len(daemon.sent()) == 1


@pytest.mark.parametrize("waits", [True, False], ids=["429", "no 429"])
@pytest.mark.parametrize("what", ERASE)
def test_a_body_not_edited_in_the_wait_of_a_429_is_written_after_one_more_read_of_it(
    daemon: Daemon, fake: FakeNotion, what: str, waits: bool
) -> None:
    case = _ready(daemon, fake, what)
    send, method = WRITES[what][1:3]
    if waits:
        _wait_out(fake, method)

    answer = send(case)

    assert answer["ok"] is True, answer
    assert daemon.writes()[-1]["state"] == "done"
    sent = daemon.sent()
    assert sent[0][0] == method and (len(sent) > 1 and sent[1] == sent[0]) is waits
    # Two requests a read of the body: by read_body for its version (a revert takes
    # it from its row), by the write before, after it but for a template and an update, and once
    # more before the repeat.
    reads = {"replace_body": 6, "revert of a replace_body": 4,
             "apply_template_destructive": 4, "update_block": 4,
             "revert of an update_block": 2}[what]
    assert _body_gets(daemon, fake) == reads + 2 * waits
