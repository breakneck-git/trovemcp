"""`update_block` reads the body once, before its PATCH. The version it answers with is
that of the body read before with the block Notion answered in its place, its children
those read before. An edit the answer shows is not taken for the write's; one it does
not show makes the next write by that version a `version_conflict`, and is not erased.

The answers have the form Notion gave them live for each kind of block. Notion is the
fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from daemon import P1, P2, Daemon
from fake_notion import FakeNotion
from support import warned_beside_cuts
from test_append_body import _append
from test_body import block, other, text
from test_body_after_write import WARNING
from test_conflict_body_copy import _client, _keep
from test_read_body import _put
from test_server_write import Session, _payload
from test_update_block import _table, _update

from trove import write_protocol

ZWSP = "\u200b"
SENT = f"new **bold** [link](https://example.com) zero{ZWSP}width"
# The same as Notion keeps it: an address with its path, the zero-width space gone.
KEPT = [text("new "), text("bold", bold=True), text(" "),
        text("link", href="https://example.com/"), text(" zerowidth")]


def _after_the_patch(fake: FakeNotion, mark: int) -> list[tuple[str, str]]:
    """The requests of blocks after the last PATCH since `mark`."""
    sent = [(r[0], r[1]) for r in fake.requests[mark:]]
    last = max(n for n, (method, _path) in enumerate(sent) if method == "PATCH")
    return [r for r in sent[last + 1:] if r[1].startswith("/v1/blocks/")]


def _items(many: int) -> list[dict]:
    """Items with one block under each: a request for each to read them."""
    return [block("bulleted_list_item", f"a{n}", children=[block("paragraph", f"b{n}")])
            for n in range(many)]


def _read_in(line: dict, gets: int) -> list[dict]:
    """A body with `line` first that `gets` requests read: the page, its top level (a
    second one past 100 blocks), and one for each item."""
    many = gets - 2
    return [line, *_items(many if many < 100 else many - 1)]


def _kinds() -> dict[str, tuple[dict, dict, str, dict]]:
    """By kind: the block of the top level, the block written, its markdown, and its
    content as Notion answers it, every field with it."""
    table = _table(["a", "b"], ["c", "d"])
    para = block("paragraph", "old", icon=None)
    parent = block("paragraph", "old", icon=None, children=[
        block("paragraph", "in", children=[block("paragraph", "deep")])])
    heading = block("heading_2", "old", is_toggleable=False)
    item = block("bulleted_list_item", "old")
    to_do = block("to_do", "old", checked=False)
    quote = block("quote", "old")
    code = other("code", {"caption": [], "rich_text": [text("x = 1")], "language": "python"})
    rich: dict[str, Any] = {"rich_text": KEPT, "color": "default"}
    return {
        "paragraph": (para, para, SENT, {**rich, "icon": None}),
        "paragraph with children": (parent, parent, SENT, {**rich, "icon": None}),
        "heading": (heading, heading, f"## {SENT}", {**rich, "is_toggleable": False}),
        "list item": (item, item, f"- {SENT}", rich),
        "to-do": (to_do, to_do, f"- [x] {SENT}", {**rich, "checked": True}),
        "quote": (quote, quote, f"> {SENT}", rich),
        "code": (code, code, f"```python\ny{ZWSP} = 2 \n```",
                 {"caption": [], "rich_text": [text("y = 2 ")], "language": "python"}),
        "row of a table": (table, table["children"][1], f"| {SENT} | d |",
                           {"cells": [KEPT, [text("d")]]}),
    }


@pytest.mark.parametrize("lost", [False, True], ids=["answered", "answer lost"])
@pytest.mark.parametrize("kind", _kinds())
def test_the_version_is_that_of_the_next_read_with_no_read_after(
    daemon: Daemon, fake: FakeNotion, kind: str, lost: bool
) -> None:
    top, target, markdown, answered = _kinds()[kind]
    _put(fake, P1, [block("paragraph", "above"), top, *_items(2)])
    before = daemon.read_ok()
    fake.on_update(lambda b: b[b["type"]].clear() or b[b["type"]].update(answered))
    if lost:
        fake.fail(rf"^/v1/blocks/{target['id']}$", 502, 1, method="PATCH", applied=True)
    mark = len(fake.requests)

    done = _update(daemon, target["id"], markdown, expected_body_version=before["body_version"])

    assert done["ok"] is True and warned_beside_cuts(done) == "", done
    # The answer lost, the block alone is read; its children are not.
    assert _after_the_patch(fake, mark) == (
        [("GET", f"/v1/blocks/{target['id']}")] if lost else [])
    assert done["body_version"] == daemon.read_ok()["body_version"] != before["body_version"]
    assert daemon.writes()[-1]["version_after"] == done["body_version"]
    mark = len(fake.requests)

    back = daemon.revert(done["write_id"])

    assert back["ok"] is True and "warning" not in back, back
    assert _after_the_patch(fake, mark) == []
    assert back["body_version"] == daemon.read_ok()["body_version"] == before["body_version"]


def test_one_edit_after_another_goes_by_the_version_of_the_answer(
    daemon: Daemon, fake: FakeNotion
) -> None:
    blocks = [block("paragraph", f"p{n}") for n in range(3)]
    _put(fake, P1, blocks)
    version = daemon.read_ok()["body_version"]

    for n, b in enumerate(blocks):
        done = _update(daemon, b["id"], f"new {n}", expected_body_version=version)
        assert done["ok"] is True, done
        version = done["body_version"]

    assert daemon.read_ok()["markdown"] == "new 0\n\nnew 1\n\nnew 2\n"


def test_a_block_of_an_original_whose_copy_is_on_the_page_too(
    daemon: Daemon, fake: FakeNotion
) -> None:
    inside = block("paragraph", "old")
    original = {**other("synced_block", {"synced_from": None}), "has_children": True,
                "children": [inside]}
    copied = {**other("synced_block", {"synced_from": {
        "type": "block_id", "block_id": original["id"]}}), "has_children": True,
        "children": [inside]}
    _put(fake, P1, [original, copied])
    # One block of Notion listed in two places.
    fake._children[copied["id"]] = fake._children[original["id"]]

    done = _update(daemon, inside["id"], "new")

    assert done["ok"] is True, done
    assert done["body_version"] == daemon.read_ok()["body_version"]


# -- an edit by someone else -------------------------------------------------------


def _said(b: dict) -> str:
    return "".join(r["plain_text"] for r in b[b["type"]]["rich_text"])


@pytest.mark.parametrize("when", ["before the PATCH", "before the answer", "after it"])
@pytest.mark.parametrize("where", ["another block", "a block under it", "a new block",
                                   "a page renamed"])
def test_an_edit_beside_is_met_by_the_next_write_and_is_not_erased(
    daemon: Daemon, fake: FakeNotion, where: str, when: str
) -> None:
    under = block("paragraph", "under")
    target = block("bulleted_list_item", "old", children=[under])
    page = other("child_page", {"title": "Name"})
    _put(fake, P1, [target, block("paragraph", "beside"), page])
    version = daemon.read_ok()["body_version"]

    def edit(_b: dict) -> None:
        if where == "another block":
            fake._children[P1][1]["paragraph"]["rich_text"] = [text("THEIRS")]
        elif where == "a block under it":
            fake._children[target["id"]][0]["paragraph"]["rich_text"] = [text("THEIRS")]
        elif where == "a new block":
            fake._children[P1].append(block("paragraph", "THEIRS"))
        else:
            fake._children[P1][2]["child_page"]["title"] = "THEIRS"

    if when == "before the PATCH":
        fake.slow("PATCH", lambda: edit({}))
    else:
        fake.on_update(edit, answered=when == "before the answer")
    done = _update(daemon, target["id"], "- new", expected_body_version=version)

    assert done["ok"] is True and "warning" not in done, done
    fake.slow("PATCH", lambda: None)
    now = daemon.read_ok()
    held = str([b for blocks in fake._children.values() for b in blocks])
    assert "THEIRS" in held and "- new" in now["markdown"], now
    assert done["body_version"] not in (None, now["body_version"])
    daemon.mark = len(fake.requests)
    refused = [_update(daemon, target["id"], "- newer",
                       expected_body_version=done["body_version"]),
               _append(daemon, "more", expected_body_version=done["body_version"]),
               daemon.revert(done["write_id"])]
    assert [r["code"] for r in refused] == ["version_conflict"] * 3, refused
    assert daemon.sent() == []
    assert daemon.read_ok()["body_version"] == now["body_version"]  # the edit stands


def test_an_edit_of_the_block_itself_after_the_answer_is_not_erased(
    daemon: Daemon, fake: FakeNotion
) -> None:
    target = block("paragraph", "old")
    _put(fake, P1, [target])
    version = daemon.read_ok()["body_version"]
    fake.on_update(lambda b: b["paragraph"].update(rich_text=[text("THEIRS")]), answered=False)
    done = _update(daemon, target["id"], "new", expected_body_version=version)
    assert done["ok"] is True and done["body_version"], done

    again = _update(daemon, target["id"], "newer", expected_body_version=done["body_version"])
    back = daemon.revert(done["write_id"])

    assert (again["code"], back["code"]) == ("version_conflict", "version_conflict")
    assert _said(fake._children[P1][0]) == "THEIRS"


def _child(fake: FakeNotion, b: dict) -> None:
    _put(fake, b["id"], [block("paragraph", "kid")])
    b["has_children"] = True


def _moved(fake: FakeNotion, b: dict) -> None:
    fake._children[P1].remove(b)
    fake._children.setdefault(P2, []).append(b)


# What the answer shows of an edit made after the body was read.
SHOWN: dict[str, Callable[[FakeNotion, dict], object]] = {
    "its text": lambda _f, b: b["paragraph"].update(rich_text=[text("THEIRS")]),
    "its colour": lambda _f, b: b["paragraph"].update(color="red"),
    "a child put in it": _child,
    "in the trash": lambda _f, b: b.update(in_trash=True),
    "moved to another page": _moved,
}


@pytest.mark.parametrize("lost", [False, True], ids=["answered", "answer lost"])
@pytest.mark.parametrize("what", SHOWN)
def test_an_edit_the_answer_shows_leaves_no_version(
    daemon: Daemon, fake: FakeNotion, what: str, lost: bool
) -> None:
    target = block("paragraph", "old")
    _put(fake, P1, [target, block("paragraph", "beside")])
    version = daemon.read_ok()["body_version"]
    fake.on_update(lambda b: SHOWN[what](fake, b))
    if lost:
        fake.fail(rf"^/v1/blocks/{target['id']}$", 502, 1, method="PATCH", applied=True)

    done = _update(daemon, target["id"], "new", expected_body_version=version)

    if lost and what in ("its text", "its colour"):
        # Whether the block was ever as sent is not known.
        assert done["code"] == "outcome_unknown", done
        assert daemon.writes()[-1]["version_after"] == "unknown"
        return
    assert done["ok"] is True and done["body_version"] is None, done
    assert done["warning"] == WARNING
    assert daemon.writes()[-1]["version_after"] == "unknown"
    daemon.mark = len(fake.requests)
    assert daemon.revert(done["write_id"])["code"] == "version_conflict"
    assert daemon.sent() == []


def test_an_answer_of_another_block_leaves_no_version(
    daemon: Daemon, fake: FakeNotion
) -> None:
    target = block("paragraph", "old")
    _put(fake, P1, [target, block("paragraph", "beside")])
    version = daemon.read_ok()["body_version"]
    fake.on_update(lambda b: b.update(id=block("paragraph", "")["id"]))

    done = _update(daemon, target["id"], "new", expected_body_version=version)

    assert done["ok"] is True and done["body_version"] is None, done
    assert done["warning"] == WARNING


# -- what one call holds -----------------------------------------------------------

# The most requests of the read before that fit in a call beside the PATCH and the page read
# right before it.
READS_MAX = int((write_protocol.CALL_SECONDS_MAX - write_protocol.PATCH_COST_S)
                / write_protocol.GET_COST_S) - 1


@pytest.mark.parametrize("reads", [63, 64, 100, READS_MAX])
def test_a_body_one_call_reads_once_is_edited_and_the_edit_reverted(
    daemon: Daemon, fake: FakeNotion, reads: int
) -> None:
    line = block("paragraph", "old")
    _put(fake, P1, _read_in(line, reads))
    before = daemon.read_ok()["body_version"]
    mark = len(fake.requests)

    done = _update(daemon, line["id"], "new", expected_body_version=before)

    assert done["ok"] is True, done
    assert len([r for r in fake.requests[mark:] if r[1].startswith("/v1/blocks/")]) == reads + 1
    back = daemon.revert(done["write_id"])
    assert back["ok"] is True and back["body_version"] == before, back


def test_a_body_whose_read_and_the_edit_pass_one_call_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    line = block("paragraph", "old")
    _put(fake, P1, _read_in(line, READS_MAX + 1))

    answer = _update(daemon, line["id"], "new")

    assert answer["code"] == "body_too_large", answer
    assert "reading it back" not in answer["error"], answer
    assert fake.block_updates() == []


@pytest.mark.parametrize(("status", "code", "state"), [
    (400, "notion_error", "failed"), (502, "outcome_unknown", "unknown")])
def test_the_body_is_not_read_after_an_edit_that_failed_either(
    daemon: Daemon, fake: FakeNotion, status: int, code: str, state: str
) -> None:
    line = block("paragraph", "old")
    _put(fake, P1, [line, *_items(2)])
    version = daemon.read_ok()["body_version"]
    fake.fail(rf"^/v1/blocks/{line['id']}$", status, 1, method="PATCH")
    mark = len(fake.requests)

    answer = _update(daemon, line["id"], "new", expected_body_version=version)

    assert answer["code"] == code, answer
    assert [p for _m, p in _after_the_patch(fake, mark) if "/children" in p] == []
    row = daemon.writes()[-1]
    # Refused, the edit left no body of its own: the row holds the one it was read at.
    assert (row["state"], row["version_before"], row["version_after"]) == (
        state, version, None if state == "failed" else "unknown")


# -- the copy the sync keeps -------------------------------------------------------


def test_read_body_after_an_edit_does_not_answer_from_the_copy_before_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    line = block("paragraph", "old")
    _put(fake, P1, [line])
    _keep(daemon)

    async def body(s: Session) -> None:
        kept = _payload(await s.call("read_body", page_id=P1))
        assert kept["source"] == "db", kept

        done = _payload(await s.call(
            "update_block", page_id=P1, block_id=line["id"], markdown="new",
            expected_body_version=kept["body_version"]))

        now = _payload(await s.call("read_body", page_id=P1))
        assert (now["source"], now["markdown"]) == ("live", "new\n"), now
        assert now["body_version"] == done["body_version"]

    _client(daemon, body)
    _keep(daemon)  # the sync reads it anew
    assert daemon.conn.execute(
        "SELECT markdown FROM bodies WHERE page_id = ?", (P1,)).fetchone()[0] == "new\n"
