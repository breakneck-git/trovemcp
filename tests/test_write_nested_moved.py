"""A block a write has just made, moved in Notion to a page of another collection while
the append of its children waits out a 429: the children are not written there.

`append_body`, `replace_body` and the `revert` of a `replace_body` make a block first and
then send what is in it under its id. Before such a request is sent again the block must
still be in the body of the page, at any depth. Profile `old_only` holds `example_db`
alone: it may not write the page of `other_db` the block goes to. The daemon and its
profiles are those of `test_write_move`. Notion is the fake on 127.0.0.1; every id and
text is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest
from fake_notion import FakeNotion
from test_body import block
from test_read_body import _put
from test_write_daemon import O21, P2, Daemon
from test_write_live_place import _body_version
from test_write_move import move_daemon  # noqa: F401 - fixtures

DEEP = "- one\n  - two\n    - three\n      - four\n"
WIDE = "- top\n" + "".join(f"  - kid {n}\n" for n in range(105))
MADE = r"^/v1/blocks/00000000-0000-4000-b000-\d+"  # the ids the fake gives new blocks

MARKDOWN = pytest.mark.parametrize("markdown", [DEEP, WIDE], ids=["deep", "wide"])


def _say(held: dict) -> str:
    return "".join(run["plain_text"] for run in held[held["type"]].get("rich_text", []))


def _tree(fake: FakeNotion, oid: str) -> list:
    return [[_say(b), _tree(fake, b["id"])] for b in fake._children.get(oid, [])]


def _append(daemon: Daemon, fake: FakeNotion, markdown: str) -> Callable[[], dict]:
    _put(fake, P2, [block("paragraph", "a"), block("paragraph", "b")])
    version = _body_version(daemon)
    return lambda: daemon.call(op="append_body", profile="old_only", page_id=P2,
                               markdown=markdown, expected_body_version=version)


def _replace(daemon: Daemon, fake: FakeNotion, markdown: str) -> Callable[[], dict]:
    _put(fake, P2, [block("paragraph", "a"), block("paragraph", "b")])
    version = _body_version(daemon)
    return lambda: daemon.call(op="replace_body", profile="old_only", page_id=P2,
                               markdown=markdown, expected_body_version=version)


def _revert_a_replace(daemon: Daemon, fake: FakeNotion, markdown: str) -> Callable[[], dict]:
    """The body before was `markdown`; the one now is two paragraphs."""
    _put(fake, P2, [])
    for text, op in ((markdown, "append_body"), ("a\n\nb", "replace_body")):
        done = daemon.call(op=op, profile="old_only", page_id=P2, markdown=text,
                           expected_body_version=_body_version(daemon))
        assert done["ok"] is True, done
    return lambda: daemon.call(op="revert", profile="old_only", write_id=done["write_id"])


WRITES = {"append_body": _append, "replace_body": _replace,
          "revert of a replace_body": _revert_a_replace}
EACH_WRITE = pytest.mark.parametrize("what", WRITES)


def _ready(daemon: Daemon, fake: FakeNotion, what: str, markdown: str) -> Callable[[], dict]:
    send = WRITES[what](daemon, fake, markdown)
    daemon.mark = len(fake.requests)
    return send


def _wait(fake: FakeNotion, then: Callable[[], object] = lambda: None) -> None:
    """The first append under a block just made is answered 429; `then` meanwhile."""
    fake.fail(rf"{MADE}/children$", 429, 1, method="PATCH", code="rate_limited",
              retry_after="30", then=then)


def _new_top(fake: FakeNotion) -> dict:
    """The block the write made at the top level."""
    (made,) = [b for b in fake._children[P2] if _say(b) in ("one", "top")]
    return made


def _moved_under(fake: FakeNotion, parent: str) -> None:
    moved = _new_top(fake)
    fake._children[P2].remove(moved)
    fake._children.setdefault(parent, []).append(moved)


def _under_new(daemon: Daemon) -> int:
    """The appends sent under a block, not under the page."""
    return sum(m == "PATCH" and p.endswith("/children") and P2 not in p
               for m, p in daemon.since_mark())


def _looks(daemon: Daemon) -> int:
    """The reads of one block by its id, the page's own aside."""
    return sum(m == "GET" and p.startswith("/v1/blocks/") and "/children" not in p
               and P2 not in p for m, p in daemon.since_mark())


def _count(tree: list) -> int:
    return sum(1 + _count(under) for _said, under in tree)


@MARKDOWN
@EACH_WRITE
def test_the_children_of_a_block_moved_where_the_profile_may_not_write_are_not_written(
    daemon: Daemon, fake: FakeNotion, what: str, markdown: str
) -> None:
    refused = daemon.call(op="append_body", profile="old_only", page_id=O21, markdown="x",
                          expected_body_version=_body_version(daemon, O21))
    assert refused["code"] == "forbidden", refused
    send = _ready(daemon, fake, what, markdown)
    fake_deletes = len(fake.deletes())
    there: list[list] = []

    def move() -> None:
        _moved_under(fake, O21)
        there.append(_tree(fake, O21))

    _wait(fake, move)

    answer = send()

    assert _tree(fake, O21) == there[0]
    assert len(fake.deletes()) == fake_deletes
    assert answer["ok"] is False and answer["code"] == "partial_write", answer
    assert "is no longer in the body" in answer["error"], answer
    # The revert of a replace wrote a part of the body before, and no revert goes on
    # from a body it cannot tell: the way by hand.
    then = ("then delete_blocks the blocks that stood before it"
            if what == "revert of a replace_body" else "read the body before writing it again")
    assert then in answer["error"], answer
    written = _count(there[0])
    assert _under_new(daemon) == 1
    assert [_say(b) for b in fake._children[P2]] == ["a", "b"]
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"], row["version_after"]) == (
        "failed", "version_conflict", "unknown"), row
    after = json.loads(row["after_json"])
    assert after["written"] == written < after["of"], after
    assert f"{written} of {after['of']} blocks were written" in answer["error"], answer


@EACH_WRITE
def test_a_chain_that_cannot_be_read_stops_the_children(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    send = _ready(daemon, fake, what, DEEP)
    before = len(fake.deletes())
    _wait(fake)
    fake.fail(rf"{MADE}$", 404, 1, method="GET", code="object_not_found")

    answer = send()

    assert answer["ok"] is False and answer["code"] == "partial_write", answer
    assert _under_new(daemon) == 1 and len(fake.deletes()) == before
    assert daemon.writes()[-1]["reason"] == "notion_error"


@EACH_WRITE
def test_a_block_in_the_trash_takes_no_children(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    send = _ready(daemon, fake, what, DEEP)
    before = len(fake.deletes())
    _wait(fake, lambda: fake._trash_block(_new_top(fake)["id"]))

    answer = send()

    assert answer["ok"] is False and answer["code"] == "partial_write", answer
    assert "is no longer in the body" in answer["error"], answer
    assert _under_new(daemon) == 1 and len(fake.deletes()) == before


@MARKDOWN
@EACH_WRITE
def test_a_block_that_stays_gets_its_children_at_the_repeat(
    daemon: Daemon, fake: FakeNotion, what: str, markdown: str
) -> None:
    send = _ready(daemon, fake, what, markdown)
    _wait(fake)

    answer = send()

    assert answer["ok"] is True and answer["body_version"] is not None, answer
    assert answer["written"] == _count(_tree(fake, P2)) - (2 if what == "append_body" else 0)
    # One read for each block from the one written under up to the top level.
    assert 1 <= _looks(daemon) <= 3


def test_a_block_moved_within_the_page_gets_its_children(
    daemon: Daemon, fake: FakeNotion
) -> None:
    send = _ready(daemon, fake, "append_body", DEEP)
    _wait(fake, lambda: _moved_under(fake, fake._children[P2][0]["id"]))

    answer = send()

    assert answer["ok"] is True, answer
    assert _tree(fake, fake._children[P2][0]["id"]) == [
        ["one", [["two", [["three", [["four", []]]]]]]]]


@MARKDOWN
@EACH_WRITE
def test_no_block_is_looked_at_without_a_429(
    daemon: Daemon, fake: FakeNotion, what: str, markdown: str
) -> None:
    send = _ready(daemon, fake, what, markdown)

    answer = send()

    assert answer["ok"] is True, answer
    assert _looks(daemon) == 0


# -- another new block than the one written under in the wait -------------------------


TWO = DEEP + "- uno\n  - dos\n    - tres\n      - cuatro\n"


def _named(fake: FakeNotion, said: str) -> dict:
    """The last made: what a trashed block holds stays listed in the fake."""
    return [b for blocks in fake._children.values() for b in blocks if _say(b) == said][-1]


def _move(fake: FakeNotion, moved: dict, parent: str) -> None:
    fake._children[P2].remove(moved)
    fake._children.setdefault(parent, []).append(moved)


def _assert_second_left(daemon: Daemon, answer: dict, deletes: int, reason: str) -> None:
    """What was sent under the first block is there, nothing under the second."""
    assert answer["ok"] is False and answer["code"] == "partial_write", answer
    assert _under_new(daemon) == 2  # the one refused by the 429 and its repeat
    assert len(daemon.fake.deletes()) == deletes
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"], row["version_after"]) == ("failed", reason, "unknown")
    after = json.loads(row["after_json"])
    assert (after["written"], after["of"]) == (7, 8), after


@EACH_WRITE
def test_a_new_block_moved_while_another_waited_gets_no_children(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    send = _ready(daemon, fake, what, TWO)
    deletes = len(fake.deletes())
    _wait(fake, lambda: _move(fake, _named(fake, "uno"), O21))

    answer = send()

    moved = [["uno", [["dos", [["tres", []]]]]]]
    assert _tree(fake, O21)[-1:] == moved
    _assert_second_left(daemon, answer, deletes, "version_conflict")
    assert "is no longer in the body" in answer["error"], answer
    assert {"a", "b"} <= {_say(b) for b in fake._children[P2]}


@EACH_WRITE
def test_a_new_block_moved_in_the_second_wait_gets_no_children(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """Read after the first wait, it is read again after the second."""
    send = _ready(daemon, fake, what, DEEP)
    deletes = len(fake.deletes())
    _wait(fake)
    _wait(fake, lambda: _moved_under(fake, O21))

    answer = send()

    assert answer["ok"] is False and answer["code"] == "partial_write", answer
    assert _tree(fake, O21)[-1] == ["one", [["two", [["three", []]]]]]
    assert _under_new(daemon) == 2 and len(fake.deletes()) == deletes


@EACH_WRITE
def test_a_new_block_not_read_after_another_waited_gets_no_children(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    send = _ready(daemon, fake, what, TWO)
    deletes = len(fake.deletes())
    _wait(fake, lambda: fake.fail(f"^/v1/blocks/{_named(fake, 'tres')['id']}$", 404, 1,
                                  method="GET", code="object_not_found"))

    answer = send()

    assert answer["ok"] is False and answer["code"] == "partial_write", answer
    assert _under_new(daemon) == 2 and len(fake.deletes()) == deletes
    assert daemon.writes()[-1]["reason"] == "notion_error"


@EACH_WRITE
def test_each_new_block_is_looked_at_once_after_a_wait(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """Up to the top level, a block on the way to two of them read once; one made
    after the wait is not read."""
    fan = "- one\n  - two\n" + "".join(
        f"    - kid {n}\n      - under {n}\n" for n in range(3))
    late = "- late\n  - l2\n    - l3\n      - l4\n"
    many = "".join(f"- flat {n}\n" for n in range(99))
    send = _ready(daemon, fake, what, fan + many + late)
    _wait(fake)

    answer = send()

    assert answer["ok"] is True and answer["body_version"] is not None, answer
    assert _looks(daemon) == 5  # kid 0, 1, 2, two, one


@pytest.mark.parametrize("what", ["append_body", "replace_body"])
def test_a_new_block_moved_while_the_next_top_level_request_waited_had_its_children(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """All in a block is sent before the next hundred of the top level: nothing is left
    to write under it."""
    send = _ready(daemon, fake, what, DEEP + "".join(f"- flat {n}\n" for n in range(105)))
    fake.fail(f"^/v1/blocks/{P2}/children$", 429, 1, method="PATCH", after=1,
              code="rate_limited", retry_after="30",
              then=lambda: _move(fake, _named(fake, "one"), O21))

    send()

    assert _tree(fake, O21)[-1] == ["one", [["two", [["three", [["four", []]]]]]]]
    parents = [p.split("/")[3] for m, p in daemon.since_mark()
               if m == "PATCH" and p.endswith("/children")]
    assert [p == P2 for p in parents] == [True, False, True, True]
