"""Where the children of a block a write has just made go, when something changed in the
body before they are sent: after any pause of the client, one on a read and one inside
the look itself too, and whatever stands now where the block was written. After such a
pause the page itself, and the blocks a write erases, are looked at again as well.

A child is written under the block that was sent to its place and under no other: a page
of its own put there would get the rest in its own body, where the profile may hold
nothing. The scaffolding and the profiles are those of `test_write_nested_moved`. Notion
is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest
from daemon import DS_OTHER, NOW, O21, P2, Daemon, page_id, text
from fake_notion import FakeNotion
from support import warned_beside_cuts
from test_body import block
from test_read_body import _put
from test_write_live_place import _body_version
from test_write_move import move_daemon  # noqa: F401 - fixtures
from test_write_nested_moved import (
    DEEP,
    EACH_WRITE,
    MADE,
    TWO,
    _looks,
    _moved_under,
    _named,
    _ready,
    _say,
    _tree,
    _under_new,
    _wait,
)
from test_write_place_repeat import (
    AWAY,
    TWICE,
    WRITES,
    Case,
    _assert_failed,
    _assert_unknown,
    _holds,
    _reads,
    _times,
    _wait_out,
)
from test_write_place_repeat import _ready as place_ready

from trove.notion import LOOKS_MAX

SUB = page_id(777)


def _pause(fake: FakeNotion, path: str, then: Callable[[], object] = lambda: None, *,
           status: int = 429, after: int = 0) -> None:
    """A read of `path` is answered `status` once and sent again after a pause; `then`
    meanwhile."""
    fake.fail(path, status, 1, method="GET", code="rate_limited", after=after,
              retry_after="30", then=then)


def _assert_stopped(daemon: Daemon, answer: dict, deletes: int, reason: str) -> None:
    """Part of the write is there, nothing more was sent, no old block in the trash."""
    assert answer["ok"] is False and answer["code"] == "partial_write", answer
    assert len(daemon.fake.deletes()) == deletes
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"], row["version_after"]) == ("failed", reason, "unknown")


# -- a pause on a read counts ---------------------------------------------------------


@pytest.mark.parametrize("status", [429, 503])
@EACH_WRITE
def test_a_block_moved_while_the_read_of_the_ids_waited_gets_no_children(
    daemon: Daemon, fake: FakeNotion, what: str, status: int
) -> None:
    send = _ready(daemon, fake, what, DEEP)
    deletes = len(fake.deletes())
    _pause(fake, rf"{MADE}/children$", lambda: _moved_under(fake, O21), status=status)

    answer = send()

    assert _tree(fake, O21)[-1] == ["one", [["two", [["three", []]]]]]
    assert _under_new(daemon) == 0
    _assert_stopped(daemon, answer, deletes, "version_conflict")
    assert "is no longer in the body" in answer["error"], answer


@EACH_WRITE
def test_a_block_that_stays_while_the_read_of_the_ids_waited_gets_its_children(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    send = _ready(daemon, fake, what, DEEP)
    _pause(fake, rf"{MADE}/children$")

    answer = send()

    assert answer["ok"] is True and answer["body_version"] is not None, answer
    assert _looks(daemon) == 3  # three, two, one


# -- a pause inside the look ----------------------------------------------------------


@EACH_WRITE
def test_a_block_moved_while_the_look_itself_waited_gets_no_children(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """`three` is read, then moved while the read of `one`, above it, waits."""
    send = _ready(daemon, fake, what, DEEP)
    deletes = len(fake.deletes())
    _wait(fake)

    def move() -> None:
        three, two = _named(fake, "three"), _named(fake, "two")
        fake._children[two["id"]].remove(three)
        fake._children.setdefault(O21, []).append(three)

    _pause(fake, rf"{MADE}$", move, after=2)

    answer = send()

    assert _tree(fake, O21)[-1] == ["three", []]
    assert _under_new(daemon) == 1
    _assert_stopped(daemon, answer, deletes, "version_conflict")


@EACH_WRITE
def test_a_look_that_waited_is_taken_again_and_the_write_goes_on(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    send = _ready(daemon, fake, what, DEEP)
    _wait(fake)
    _pause(fake, rf"{MADE}$", after=2)

    answer = send()

    assert answer["ok"] is True and answer["body_version"] is not None, answer
    assert _looks(daemon) == 4 + 3  # `one` asked for twice, then the three of them


@EACH_WRITE
def test_a_look_that_waits_every_time_stops_the_write(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    send = _ready(daemon, fake, what, DEEP)
    deletes = len(fake.deletes())
    _wait(fake)
    for n in range(20):  # the first read of each look
        _pause(fake, rf"{MADE}$", after=3 * n)

    answer = send()

    assert answer["ok"] is False and answer["code"] == "partial_write", answer
    assert "waited" in answer["error"], answer
    assert _under_new(daemon) == 1 and len(fake.deletes()) == deletes
    assert _looks(daemon) == 3 * 4
    assert daemon.writes()[-1]["reason"] == "notion_error"


# -- another block where the new one was written --------------------------------------


def _foreign(fake: FakeNotion, kind: str) -> dict:
    """Someone's block: a page or a database of its own has its id, and a body."""
    if kind not in ("child_page", "child_database"):
        return block(kind, "FOREIGN")
    if kind == "child_page":
        fake.put_loose_page({"id": SUB, "last_edited_time": NOW, "properties": {"title": {
            "id": "title", "type": "title", "title": text("Sub")}}},
            {"type": "block_id", "block_id": _named(fake, "dos")["id"]})
    fake._children[SUB] = []
    return {"object": "block", "id": SUB, "type": kind, kind: {"title": "tres"},
            "has_children": False, "in_trash": False}


def _named_or_none(fake: FakeNotion, said: str) -> dict | None:
    return next((b for blocks in fake._children.values() for b in blocks
                 if b["type"] != "child_page" and b["type"] != "child_database"
                 and _say(b) == said), None)


@pytest.mark.parametrize("waits", [True, False])
@pytest.mark.parametrize("kind", ["child_page", "child_database", "paragraph",
                                  "bulleted_list_item"])
@EACH_WRITE
def test_a_block_put_where_the_new_one_was_gets_no_children(
    daemon: Daemon, fake: FakeNotion, what: str, kind: str, waits: bool
) -> None:
    """`cuatro` goes under `tres`, the first child of `dos`: put before it, a block of
    someone's has its place, with a pause or with none."""
    send = _ready(daemon, fake, what, TWO)
    deletes = len(fake.deletes())
    put: list[dict] = []

    def once() -> None:
        dos = _named_or_none(fake, "dos")
        if dos is not None and not put and _named_or_none(fake, "four") is not None:
            put.append(_foreign(fake, kind))
            fake._children[dos["id"]].insert(0, put[0])

    if what == "revert of a replace_body":  # its first write left a `dos` in the trash
        for said in ("dos", "four"):
            for blocks in fake._children.values():
                blocks[:] = [b for b in blocks if _say(b) != said]
    if waits:
        _wait(fake, lambda: None)
    fake.slow("GET", once)

    answer = send()

    assert put and fake._children.get(put[0]["id"], []) == []
    assert _under_new(daemon) == (2 if waits else 1)
    _assert_stopped(daemon, answer, deletes, "version_conflict")
    assert "another stands in its place" in answer["error"], answer
    # The revert of a replace wrote a part of the body before, and no revert goes on
    # from a body it cannot tell: the way by hand.
    then = ("then delete_blocks the blocks that stood before it"
            if what == "revert of a replace_body" else "read the body before writing it again")
    assert then in answer["error"], answer


@EACH_WRITE
def test_neighbours_that_changed_places_get_no_children_of_each_other(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    send = _ready(daemon, fake, what, DEEP + (
        "- uno\n  - dos\n    - tres\n      - cuatro\n    - drei\n      - vier\n"))
    deletes = len(fake.deletes())
    _wait(fake, lambda: fake._children[_named(fake, "dos")["id"]].reverse())

    answer = send()

    assert _tree(fake, _named(fake, "dos")["id"]) == [["drei", []], ["tres", []]]
    _assert_stopped(daemon, answer, deletes, "version_conflict")


def test_a_block_beside_the_one_written_under_may_change(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Only the blocks something is still to be written under must be as sent."""
    send = _ready(daemon, fake, "append_body", DEEP + (
        "- uno\n  - dos\n    - tres\n      - cuatro\n    - plain\n"))

    def edit() -> None:
        _named(fake, "plain")["bulleted_list_item"]["rich_text"] = text("EDITED")

    _wait(fake, edit)

    answer = send()

    assert answer["ok"] is True, answer
    assert _tree(fake, _named(fake, "dos")["id"]) == [["tres", [["cuatro", []]]],
                                                      ["EDITED", []]]


# -- the blocks Trove writes are known again ------------------------------------------


LINKS = "[site](HTTPS://Example.COM) and [page](/" + "ab" * 16 + ")"
SAID = {
    "plain": "plain",
    "marks": "**bold** *it* ~~no~~ `code` " + LINKS,
    "lines": "one\\\n{pad}two",
    "long": "word " * 900 + "end",
    "signs": r"1\. \# \* \[x\] \| a&b" + " é中\U0001f600 a\u200bb",
}
ITEMS = {"bullet": ("- ", "  "), "number": ("1. ", "   "), "to_do": ("- [ ] ", "  "),
         "done": ("- [x] ", "  "), "quote": ("> ", "> ")}
BESIDE = ["para", "<empty-block/>", "# head", "#### head", "```python\na\n\n  b\n```",
          "---", "- item", "1. item", "- [x] task", "> said"]


def _nested(kind: str, said: str, levels: int) -> str:
    """`levels` blocks of `kind`, each in the one before, every block Trove writes
    beside the next one."""
    sign, pad = ITEMS[kind]
    lines = (sign + SAID[said].replace("{pad}", pad)).split("\n")
    inner = "\n\n".join([*BESIDE, _nested(kind, said, levels - 1)] if levels > 1 else BESIDE)
    return "\n".join([*lines, pad.rstrip(),
                      *((pad + line).rstrip() for line in inner.split("\n"))])


def _as_notion_keeps(fake: FakeNotion) -> None:
    """The addresses and the text of every block in the form Notion gives them back."""
    for blocks in fake._children.values():
        for held in blocks:
            for run in held[held["type"]].get("rich_text", []):
                said = run["text"]["content"].replace("\u200b", "")
                run["text"]["content"] = run["plain_text"] = said
                if run["href"] == "HTTPS://Example.COM":
                    run["href"] = "https://example.com/"
                    run["text"]["link"] = {"url": run["href"]}


@pytest.mark.parametrize("said", SAID)
@pytest.mark.parametrize("kind", ITEMS)
def test_every_block_trove_writes_gets_its_children(
    daemon: Daemon, fake: FakeNotion, kind: str, said: str
) -> None:
    send = _ready(daemon, fake, "append_body", _nested(kind, said, 6))
    fake.slow("GET", lambda: _as_notion_keeps(fake))

    answer = send()

    assert answer["ok"] is True and answer["body_version"] is not None, answer
    assert warned_beside_cuts(answer) == ""
    assert answer["written"] == 6 * (len(BESIDE) + 1)
    assert _under_new(daemon) >= 1


@pytest.mark.parametrize("what", ["replace_body", "revert of a replace_body"])
def test_a_body_of_every_block_is_written_back(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    send = _ready(daemon, fake, what, "\n\n".join(_nested(k, "marks", 4) for k in ITEMS))
    fake.slow("GET", lambda: _as_notion_keeps(fake))

    answer = send()

    assert answer["ok"] is True and answer["body_version"] is not None, answer


# -- with no pause --------------------------------------------------------------------


@pytest.mark.parametrize("what, gets, patches, deletes", [
    ("append_body", 18, 4, 0), ("replace_body", 18, 4, 2), ("revert of a replace_body", 18, 4, 2)])
def test_without_a_pause_a_write_sends_the_requests_it_did(
    daemon: Daemon, fake: FakeNotion, what: str, gets: int, patches: int, deletes: int
) -> None:
    send = _ready(daemon, fake, what, TWO + "- top\n" + "".join(
        f"  - kid {n}\n" for n in range(105)))

    answer = send()

    assert answer["ok"] is True, answer
    sent = [m for m, _p in daemon.since_mark()]
    assert (sent.count("GET"), sent.count("PATCH"), sent.count("DELETE")) == (
        gets, patches, deletes)


# -- what landed keeps its version ----------------------------------------------------


def test_an_append_stopped_by_the_place_of_the_page_keeps_the_version_for_its_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Part of it landed: the body is read after, though the page is elsewhere, and the
    revert takes that part away once the page is back."""
    home = fake.page(P2)["parent"]
    send = _ready(daemon, fake, "append_body", "\n\n".join(f"p{n}" for n in range(150)))
    fake.fail(f"^/v1/blocks/{P2}/children$", 429, 1, method="PATCH", after=1,
              code="rate_limited", retry_after="30", then=lambda: fake.set_parent(
                  P2, {"type": "data_source_id", "data_source_id": DS_OTHER}))

    answer = send()

    assert answer["code"] == "partial_write", answer
    row = daemon.writes()[-1]
    assert row["reason"] == "forbidden" and row["version_after"] != "unknown", row
    assert json.loads(row["after_json"])["written"] == 100
    assert f"revert write {answer['write_id']}" not in answer["error"]
    fake.set_parent(P2, home)
    assert row["version_after"] == _body_version(daemon)
    back = daemon.call(op="revert", profile="old_only", write_id=answer["write_id"])
    assert back["ok"] is True, back
    assert [_say(b) for b in fake._children[P2]] == ["a", "b"]


# -- the page itself, and the blocks still to erase ------------------------------------


CONTENT = ["append_body", "replace_body", "update_block", "delete_blocks",
           "revert of an append_body", "revert of a replace_body",
           "revert of an update_block", "revert of a delete_blocks"]
BODY = f"^/v1/blocks/{P2}/children$"


def _away(fake: FakeNotion) -> None:
    fake.set_parent(P2, AWAY)


def _reads_first(what: str) -> int:
    """The readings of the body before the write's own: that of read_body, for its
    version; a revert has it from the row."""
    return 0 if what.startswith("revert") else 1


@EACH_WRITE
def test_a_page_moved_while_the_read_of_the_ids_waited_gets_no_more(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    send = _ready(daemon, fake, what, DEEP)
    deletes = len(fake.deletes())
    _pause(fake, rf"{MADE}/children$", lambda: _away(fake))

    answer = send()

    assert answer["code"] == "partial_write", answer
    assert daemon.writes()[-1]["reason"] == "forbidden"
    assert _under_new(daemon) == 0 and len(fake.deletes()) == deletes


@EACH_WRITE
def test_a_page_moved_while_the_look_at_the_next_block_waited_gets_no_more(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """The place of the page was looked at before the first block; the look at `tres`,
    the next one, waits."""
    send = _ready(daemon, fake, what, TWO)
    deletes = len(fake.deletes())
    _wait(fake)
    _pause(fake, rf"{MADE}$", lambda: _away(fake), after=3)  # three, two, one

    answer = send()

    assert answer["code"] == "partial_write", answer
    assert daemon.writes()[-1]["reason"] == "forbidden"
    assert _under_new(daemon) == 2 and len(fake.deletes()) == deletes


@pytest.mark.parametrize("what", CONTENT)
def test_a_page_moved_while_the_read_of_its_body_waited_is_not_written(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    case = place_ready(daemon, fake, what)
    before = _holds(fake, P2)
    _pause(fake, BODY, lambda: _away(fake), after=_reads_first(what))

    answer = WRITES[what][1](case)

    _assert_failed(daemon, answer, "forbidden")
    assert daemon.sent() == [] and _holds(fake, P2) == before
    assert "blocks were written" not in answer["error"], answer


@pytest.mark.parametrize("what", CONTENT)
def test_a_page_that_stays_while_the_read_of_its_body_waited_is_written(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """The page is read after the wait and, where the body is read after that once more, right
    before the request too. An append reads the page once after the wait, and whether as the
    look after a wait or as the last one before the request does not show here: that the wait
    alone calls for a look is held by
    `test_a_page_above_moved_out_while_the_read_of_the_body_waited_is_seen`."""
    case = place_ready(daemon, fake, what)
    _pause(fake, BODY, after=_reads_first(what))

    answer = WRITES[what][1](case)

    assert answer["ok"] is True, answer
    assert _reads(daemon, fake, P2) == WRITES[what][3] + (what != "append_body")
    asked = daemon.since_mark()
    first = next(n for n, (method, _path) in enumerate(asked) if method != "GET")
    assert asked[first - 1] == ("GET", f"/v1/pages/{P2}")


@pytest.mark.parametrize("what", ["replace_body", "update_block", "delete_blocks",
                                  "revert of an append_body", "revert of a replace_body",
                                  "revert of an update_block"])
def test_a_page_moved_while_the_look_before_a_repeat_waited_is_not_written(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """The page is looked at first, then its body: moved while that read waits."""
    case = place_ready(daemon, fake, what)
    _wait_out(fake, WRITES[what][2])
    _pause(fake, BODY, lambda: _away(fake), after=_reads_first(what) + 1)

    answer = WRITES[what][1](case)

    _assert_failed(daemon, answer, "forbidden")
    assert len(daemon.sent()) == 1  # the one the 429 answered


@pytest.mark.parametrize("what", ["replace_body", "delete_blocks"])
def test_a_body_edited_while_the_rest_of_it_was_read_is_told_as_not_written(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """The top level was read, then `b` of it edited while the read of what is in `a`
    waits: no request was sent, and the answer says so."""
    top = [block("bulleted_list_item", "a", children=[block("paragraph", "in a")]),
           block("paragraph", "b")]
    _put(fake, P2, top)
    asked: dict = {"markdown": "new"}
    if what == "delete_blocks":
        asked = {"block_ids": [top[1]["id"]]}
    version = _body_version(daemon)
    daemon.mark = len(fake.requests)

    def edit() -> None:
        fake._children[P2][1]["paragraph"]["rich_text"] = text("EDITED")

    _pause(fake, f"^/v1/blocks/{top[0]['id']}/children$", edit)

    answer = daemon.call(op=what, profile="old_only", page_id=P2,
                         expected_body_version=version, **asked)

    _assert_failed(daemon, answer, "version_conflict")
    assert "nothing was written" in answer["error"], answer
    assert daemon.sent() == []
    assert [_say(b) for b in fake._children[P2]] == ["a", "EDITED"]


@pytest.mark.parametrize("lost", [False, True], ids=["429", "a lost answer"])
@pytest.mark.parametrize("what", TWICE)
def test_a_request_whose_every_look_before_the_repeat_waited_is_not_sent_again(
    daemon: Daemon, fake: FakeNotion, what: str, lost: bool
) -> None:
    case = place_ready(daemon, fake, what)
    method, partial = TWICE[what]
    _wait_out(fake, method, status=502 if lost else 429)
    for read in range(2 * LOOKS_MAX):  # each read of the page: a look makes two at the most
        _pause(fake, f"^/v1/pages/{P2}$", after=WRITES[what][3] + read)

    answer = WRITES[what][1](case)

    if lost:
        _assert_unknown(daemon, answer)
    else:
        _assert_failed(daemon, answer, "notion_error", partial=partial)
    assert "looks at what is to be written waited" in answer["error"], answer
    assert _times(daemon, fake, method) == 1


TWO_OLD = {
    "replace_body": (None, lambda c: c.body("replace_body", markdown="new")),
    "revert of a replace_body": (lambda c: c.body("replace_body", markdown="x\n\ny"),
                                 Case.revert),
    "delete_blocks": (None, lambda c: c.body("delete_blocks",
                                             block_ids=[b["id"] for b in c.blocks])),
    "revert of an append_body": (lambda c: c.body("append_body", markdown="x\n\ny"),
                                 Case.revert),
    "revert of a delete_blocks": (lambda c: c.body(
        "delete_blocks", block_ids=[b["id"] for b in c.blocks]), Case.revert),
}


@pytest.mark.parametrize("what", TWO_OLD)
def test_a_page_moved_while_a_block_was_read_after_a_lost_answer_keeps_the_next_one(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """The first block landed, its answer lost: read to see, it waits, and the page goes
    away. The second is not sent."""
    case = Case(daemon, fake)
    first, send = TWO_OLD[what]
    if first is not None:
        case.first = first(case)
    daemon.mark = len(fake.requests)
    method = "PATCH" if what == "revert of a delete_blocks" else "DELETE"
    fake.fail("^/v1/blocks/[^/]+$", 502, 1, method=method, applied=True)
    # A restore reads each block before the first, too.
    _pause(fake, f"^/v1/blocks/(?!{P2})[^/]+$", lambda: _away(fake),
           after=len(case.blocks) if method == "PATCH" else 0)

    answer = send(case)

    _assert_failed(daemon, answer, "forbidden", partial=True)
    assert [m for m, p in daemon.sent() if not p.endswith("/children")] == [method]


def test_a_page_moved_where_the_profile_may_write_stops_the_write_all_the_same(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """As after a 429 on the write itself: it is not where Trove holds it."""
    case = place_ready(daemon, fake, "append_body", "writer")
    _pause(fake, BODY, lambda: _away(fake), after=1)

    answer = WRITES["append_body"][1](case)

    _assert_failed(daemon, answer, "version_conflict")
    assert daemon.sent() == []


@pytest.mark.parametrize("what", ["replace_body", "revert of a replace_body"])
def test_an_old_block_edited_while_the_read_of_the_ids_waited_is_not_erased(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    send = _ready(daemon, fake, what, DEEP)
    deletes = len(fake.deletes())

    def edit() -> None:
        fake._children[P2][0]["paragraph"]["rich_text"] = text("EDITED")

    _pause(fake, rf"{MADE}/children$", edit)

    answer = send()

    _assert_stopped(daemon, answer, deletes, "version_conflict")
    assert _say(fake._children[P2][0]) == "EDITED"
