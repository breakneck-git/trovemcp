"""`append_body` through the sync daemon:
markdown parsed to blocks and appended to a page's body by
`PATCH /v1/blocks/{id}/children`, against the `body_version` the caller
read. What it writes is read back with `read_body`: the contract is the body as
Notion then holds it. Notion is the fake on 127.0.0.1; every id and text is
invented.
"""

from __future__ import annotations

import json
import threading
import time

import pytest
from daemon import P1, P2, Daemon
from fake_notion import FakeNotion
from test_body import block, other
from test_read_body import _put
from test_write_daemon import _wait_for_request

from trove import body, write_protocol
from trove.sync import body_read, body_write, writes
from trove.sync.body_trashed import MAY_HAVE_GONE, as_read
from trove.sync.write_journal import LANDED_THEN_FAILED, STOPPED


class Clock:
    """The clock a write measures its wait by: it moves only when a test moves
    `now`, so what a call spends before its first request does not depend on
    how fast the machine is. `reads` counts the looks at it."""

    def __init__(self) -> None:
        self.now = 0.0
        self.reads = 0

    def monotonic(self) -> float:
        self.reads += 1
        return self.now

    def thread_time(self) -> float:
        return self.now


def priced(monkeypatch: pytest.MonkeyPatch, seconds: float, *, get: float = 1.0,
           patch: float = 1.0, delete: float = 1.0) -> Clock:
    """One call of a write has `seconds` for its requests to Notion, each at
    its price; time passes for it only on the clock returned."""
    monkeypatch.setattr(write_protocol, "GET_COST_S", get)
    monkeypatch.setattr(write_protocol, "PATCH_COST_S", patch)
    monkeypatch.setattr(write_protocol, "DELETE_COST_S", delete)
    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", seconds)
    clock = Clock()
    monkeypatch.setattr(writes, "time", clock)
    monkeypatch.setattr(body_write, "time", clock)
    return clock


def _append(daemon: Daemon, markdown: str, **extra: object) -> dict:
    if "expected_body_version" not in extra:
        extra["expected_body_version"] = daemon.read_ok()["body_version"]
    return daemon.call(op="append_body", profile="editor", page_id=P1, markdown=markdown,
                       **extra)


def _row(daemon: Daemon) -> dict:
    rows = [r for r in daemon.writes() if r["op"] == "append_body"]
    assert len(rows) == 1, rows
    return rows[0]


def _counts(row: dict) -> dict:
    """The row's `after_json` but the ids of the blocks made, and whether they
    are all of them."""
    return {k: v for k, v in json.loads(row["after_json"]).items()
            if k not in ("made", "made_whole")}


# -- what is written ----------------------------------------------------------


def test_markdown_is_appended_at_the_end_and_read_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "old")])
    before = daemon.read_ok()

    answer = _append(daemon, "new\n\n- a\n\n  - b\n\n    - c\n")

    after = daemon.read_ok()
    assert after["markdown"] == "old\n\nnew\n\n- a\n\n  - b\n\n    - c\n"
    assert answer == {"ok": True, "write_id": answer["write_id"], "written": 4,
                      "body_version": after["body_version"]}
    assert len(fake.appends()) == 1
    row = _row(daemon)
    assert row["state"] == "done" and row["target_id"] == P1
    assert _counts(row) == {"written": 4, "of": 4}
    # The blocks of the top level the append made, its revert's to trash.
    assert json.loads(row["after_json"])["made"] == fake.block_ids(P1)[1:]
    assert json.loads(row["before_json"]) == "old\n"
    assert (row["version_before"], row["version_after"]) == (
        before["body_version"], after["body_version"])


def _made(daemon: Daemon, write_id: int) -> list[str]:
    row = next(r for r in daemon.writes() if r["id"] == write_id)
    return json.loads(row["after_json"])["made"]


def test_start_and_after_a_block(daemon: Daemon, fake: FakeNotion) -> None:
    first, last = block("paragraph", "first"), block("paragraph", "last")
    _put(fake, P1, [first, last])

    top = _append(daemon, "top", position="start")
    answer = _append(daemon, "middle", position={"after_block": first["id"]})

    assert top["ok"] is True and answer["ok"] is True, (top, answer)
    assert daemon.read_ok()["markdown"] == "top\n\nfirst\n\nmiddle\n\nlast\n"
    # Notion's answer lists the blocks after the new ones too: they are not the append's.
    ids = fake.block_ids(P1)
    assert len(fake.append_answers()[-1]) == 2
    assert _made(daemon, top["write_id"]) == ids[:1]
    assert _made(daemon, answer["write_id"]) == [ids[2]]


def test_the_revert_of_an_append_in_the_middle_trashes_only_what_it_wrote(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first, last = block("paragraph", "first"), block("paragraph", "last")
    _put(fake, P1, [first, last])
    done = _append(daemon, "middle", position={"after_block": first["id"]})
    made = fake.block_ids(P1)[1:2]

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert fake.deletes() == made
    assert daemon.read_ok()["markdown"] == "first\n\nlast\n"


def test_a_long_append_in_the_middle_keeps_only_its_own_blocks(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = block("paragraph", "first")
    _put(fake, P1, [first, *(block("paragraph", f"tail{n}") for n in range(3))])
    markdown = "\n\n".join(f"p{n}" for n in range(250))
    priced(monkeypatch, 100, get=0.1, patch=0.1, delete=0.1)  # the revert's 250 trashes

    answer = _append(daemon, markdown, position={"after_block": first["id"]})

    assert answer["ok"] is True and answer["written"] == 250, answer
    tail = "\n\n".join(f"tail{n}" for n in range(3))
    assert daemon.read_ok()["markdown"] == f"first\n\n{markdown}\n\n{tail}\n"
    assert [len(a) for a in fake.append_answers()] == [100, 100, 53]
    ids = fake.block_ids(P1)
    assert _made(daemon, answer["write_id"]) == ids[1:251]
    undone = daemon.call(op="revert", profile="editor", write_id=answer["write_id"])
    assert undone["ok"] is True, undone
    assert fake.deletes() == ids[1:251]
    assert daemon.read_ok()["markdown"] == f"first\n\n{tail}\n"


def test_each_request_of_an_append_in_the_middle_goes_after_the_last_block_it_made(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With 100 side by side a request before the last fills the answer's hundred
    # with new blocks; two to a request, its answer lists the blocks after too.
    monkeypatch.setattr(body, "REQUEST_ARRAY_MAX", 2)
    first = block("paragraph", "first")
    _put(fake, P1, [first, block("paragraph", "t0"), block("paragraph", "t1")])
    markdown = "p0\n\n- p1\n\n  - c1\n\np2\n\np3\n\np4"

    answer = _append(daemon, markdown, position={"after_block": first["id"]})

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == f"first\n\n{markdown}\n\nt0\n\nt1\n"
    assert [len(a) for a in fake.append_answers()] == [4, 4, 3]
    ids = fake.block_ids(P1)
    assert [body["position"] for _parent, body in fake.appends()[1:]] == [
        {"type": "after_block", "after_block": {"id": ids[2]}},
        {"type": "after_block", "after_block": {"id": ids[4]}}]
    assert _made(daemon, answer["write_id"]) == ids[1:6]


def test_the_revert_of_a_done_append_journaled_before_made_whole_trashes_its_blocks(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first, last = block("paragraph", "first"), block("paragraph", "last")
    _put(fake, P1, [first, last])
    done = _append(daemon, "middle", position={"after_block": first["id"]})
    made = fake.block_ids(P1)[1:2]
    with daemon.conn:  # the row as a daemon before `made_whole` left it
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps({"written": 1, "of": 1, "made": made}),
                             done["write_id"]))

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert fake.deletes() == made
    assert daemon.read_ok()["markdown"] == "first\n\nlast\n"


def test_the_answer_to_an_append_before_a_long_tail_comes_in_pages(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first = block("paragraph", "first")
    _put(fake, P1, [first, *(block("paragraph", f"t{n}") for n in range(150))])

    answer = _append(daemon, "new", position={"after_block": first["id"]})

    assert answer["ok"] is True, answer
    assert len(fake.append_answers()[-1]) == 100
    assert _made(daemon, answer["write_id"]) == fake.block_ids(P1)[1:2]


def test_a_failed_append_whose_journal_may_name_blocks_after_it_is_not_reverted(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A daemon before this one kept in `made` every id of the answer, the blocks
    after the new ones too, then failed the row: trashing them would take away
    blocks the append did not write."""
    first, last = block("paragraph", "first"), block("paragraph", "last")
    _put(fake, P1, [first, last])
    done = _append(daemon, "middle", position={"after_block": first["id"]})
    ids = fake.block_ids(P1)
    with daemon.conn:  # the row as that daemon left it
        daemon.conn.execute(
            "UPDATE writes SET state = 'failed', reason = 'notion_error', after_json = ? "
            "WHERE id = ?",
            (json.dumps({"written": 1, "of": 1, "made": ids[1:]}), done["write_id"]))

    for dry_run in (True, False):
        answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"],
                             dry_run=dry_run)

        assert answer["code"] == "invalid_value", answer
        assert "by hand" in answer["error"] and "not sent to the trash" in answer["error"]
    assert fake.deletes() == []
    assert daemon.read_ok()["markdown"] == "first\n\nmiddle\n\nlast\n"


def test_after_a_block_named_in_capitals(daemon: Daemon, fake: FakeNotion) -> None:
    first, last = block("paragraph", "first"), block("paragraph", "last")
    first["id"] = "00000000-0000-4000-8000-0000000abcde"
    _put(fake, P1, [first, last])

    answer = _append(daemon, "middle", position={"after_block": first["id"].upper()})

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == "first\n\nmiddle\n\nlast\n"
    # Notion is sent the id as it spells it.
    assert fake.appends()[-1][1]["position"]["after_block"] == {"id": first["id"]}


def test_after_a_block_that_is_not_on_the_top_level_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    inner = block("bulleted_list_item", "inner")
    _put(fake, P1, [block("bulleted_list_item", "outer", children=[inner])])

    answer = _append(daemon, "x", position={"after_block": inner["id"]})

    assert answer["code"] == "invalid_value" and "top level" in answer["error"], answer
    assert fake.appends() == []


def test_a_long_text_goes_in_requests_in_order(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "kept last")])
    markdown = "\n\n".join(f"p{n}" for n in range(250))

    answer = _append(daemon, markdown, position="start")

    assert answer["written"] == 250, answer
    assert daemon.read_ok()["markdown"] == markdown + "\n\nkept last\n"
    sent = fake.appends()
    assert [len(body["children"]) for _parent, body in sent] == [100, 100, 50]
    assert sent[0][1]["position"] == {"type": "start"}
    # Each next request goes after the last block the one before made.
    first = daemon.client.block_children(P1)
    ids = [b["id"] for b in first["results"]]
    ids += [b["id"] for b in daemon.client.block_children(
        P1, start_cursor=first["next_cursor"])["results"]]
    assert [body["position"] for _parent, body in sent[1:]] == [
        {"type": "after_block", "after_block": {"id": ids[99]}},
        {"type": "after_block", "after_block": {"id": ids[199]}}]
    assert _counts(_row(daemon)) == {"written": 250, "of": 250}


def test_nesting_deeper_than_one_request_carries_goes_under_the_ids(
    daemon: Daemon, fake: FakeNotion
) -> None:
    markdown = "- a\n\n  - b\n\n    - c\n\n      - d\n\n        - e\n"

    answer = _append(daemon, markdown)

    assert answer["written"] == 5, answer
    assert daemon.read_ok()["markdown"] == markdown
    (top, rest) = fake.appends()
    assert top[0] == P1 and rest[1]["children"][0]["bulleted_list_item"]["rich_text"][0][
        "text"]["content"] == "d"
    assert "position" not in rest[1]


def test_children_left_out_go_under_the_right_sibling(
    daemon: Daemon, fake: FakeNotion
) -> None:
    markdown = ("- a\n\n  - b1\n\n    - c1\n\n      - d1\n\n  - b2\n\n    - c2\n\n"
                "      - d2\n")

    assert _append(daemon, markdown)["written"] == 7
    assert daemon.read_ok()["markdown"] == markdown


def test_more_than_a_hundred_children_go_in_a_second_request(
    daemon: Daemon, fake: FakeNotion
) -> None:
    markdown = "- list\n\n" + "\n\n".join(f"  - i{n}" for n in range(150)) + "\n"

    answer = _append(daemon, markdown)

    assert answer["written"] == 151, answer
    assert daemon.read_ok()["markdown"] == markdown
    assert [len(body["children"]) for _parent, body in fake.appends()] == [1, 50]


def test_children_past_a_hundred_under_several_items_follow_each_one(
    daemon: Daemon, fake: FakeNotion
) -> None:
    markdown = "\n\n".join(f"- item{k}\n\n" + "\n\n".join(f"  - c{n}" for n in range(120))
                           for k in range(8)) + "\n"

    answer = _append(daemon, markdown)

    assert answer["written"] == 8 * 121, answer
    assert daemon.read_ok()["markdown"] == markdown
    tails = [(parent, len(body["children"])) for parent, body in fake.appends()[1:]]
    assert [n for _parent, n in tails] == [20] * 8 and len({p for p, _n in tails}) == 8


# -- what is refused -----------------------------------------------------------


def test_a_body_changed_since_it_was_read_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = daemon.read_ok()["body_version"]
    _put(fake, P1, [block("paragraph", "someone wrote")])

    answer = _append(daemon, "mine", expected_body_version=version)

    assert answer["code"] == "version_conflict", answer
    assert fake.appends() == []
    assert _row(daemon)["state"] == "failed"


def test_a_table_is_refused_by_its_line_and_nothing_is_sent(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = _append(daemon, "before\n\n| a | b |\n| --- | --- |\n| 1 | 2 |\n")

    assert answer["code"] == "invalid_value", answer
    assert "line 3" in answer["error"] and "table" in answer["error"], answer
    assert fake.appends() == []


def test_more_than_a_thousand_blocks_is_body_too_large(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = _append(daemon, "\n\n".join(f"p{n}" for n in range(1001)))

    assert answer["code"] == "body_too_large" and "1001" in answer["error"], answer
    # What is next: a piece of it, blocks of the top level, makes no more than that.
    assert answer["error"].endswith(
        "append_body writes at most 1000 in one call: append less in one call, a smaller "
        "piece of it makes no more than that"), answer
    assert fake.appends() == []


def test_one_block_with_more_than_a_thousand_under_it_is_told_to_be_the_smallest_piece(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A block of the top level goes whole, with what is under it: no smaller
    piece of this markdown makes fewer blocks."""
    answer = _append(daemon, "- a\n\n" + "".join(f"  - a{n}\n" for n in range(1000)))

    assert answer["code"] == "body_too_large" and "1001" in answer["error"], answer
    assert answer["error"].endswith(
        "append_body writes at most 1000 in one call: append_body refuses even the smallest "
        "piece of this markdown, one block of the top level with all under it: add it to "
        "the body by hand in Notion"), answer
    assert "smaller piece" not in answer["error"], answer
    assert fake.appends() == []


@pytest.mark.parametrize(("extra", "says"), [
    ({"markdown": "  \n"}, "markdown"),
    ({"markdown": "![i](https://example.com/i.png)"}, "image"),
    ({"expected_body_version": None}, "expected_body_version"),
    ({"position": "middle"}, "position"),
    ({"position": {"after_block": ""}}, "position"),
    ({"body": "x"}, "body"),
])
def test_what_append_body_does_not_take_is_invalid_value(
    daemon: Daemon, fake: FakeNotion, extra: dict, says: str
) -> None:
    request = {"markdown": "x", "expected_body_version": daemon.read_ok()["body_version"], **extra}
    request = {k: v for k, v in request.items() if v is not None}

    answer = daemon.call(op="append_body", profile="editor", page_id=P1, **request)

    assert answer["code"] == "invalid_value" and says in answer["error"], answer
    assert fake.appends() == []


def test_a_page_in_the_trash_is_not_written(daemon: Daemon, fake: FakeNotion) -> None:
    version = daemon.read_ok()["body_version"]
    trashed = daemon.call(op="trash_page", profile="wide", page_id=P1)
    assert trashed["ok"] is True, trashed

    answer = _append(daemon, "x", expected_body_version=version)

    assert answer["code"] == "body_not_kept" and "trash" in answer["error"], answer
    assert fake.appends() == []


def test_a_profile_without_write_on_the_collection_is_forbidden(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = daemon.call(op="append_body", profile="bystander", page_id=P1, markdown="x",
                         expected_body_version=daemon.read_ok()["body_version"])

    assert answer["code"] == "forbidden", answer
    assert fake.appends() == []


def test_a_dry_run_sends_nothing(daemon: Daemon, fake: FakeNotion) -> None:
    answer = _append(daemon, "new", dry_run=True)

    assert list(answer) == ["ok", "dry_run", "write_id", "blocks", "notion_request"]
    assert answer["ok"] is True and answer["dry_run"] is True, answer
    assert answer["notion_request"]["path"] == f"/v1/blocks/{P1}/children"
    assert answer["notion_request"]["body"]["position"] == {"type": "end"}
    assert {"method", "path", "body"} <= set(answer["notion_request"])
    assert fake.appends() == []
    assert _row(daemon)["state"] == "dry_run"


def test_the_revert_of_an_append_puts_the_body_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "old")])
    done = _append(daemon, "new")

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == "old\n"


def _table() -> dict:
    table = other("table", {"table_width": 2, "has_column_header": True,
                            "has_row_header": False})
    table["children"] = [other("table_row", {"cells": [[_text(c)] for c in row]})
                         for row in (("Name", "Status"), ("a", "Done"))]
    return table


def _text(content: str) -> dict:
    return {"type": "text", "text": {"content": content, "link": None},
            "annotations": {"bold": False, "italic": False, "strikethrough": False,
                            "underline": False, "code": False, "color": "default"},
            "plain_text": content, "href": None}


def test_the_revert_of_an_append_trashes_only_its_blocks(
    daemon: Daemon, fake: FakeNotion
) -> None:
    table = _table()
    _put(fake, P1, [block("paragraph", "old"), table])
    before = daemon.read_ok()["markdown"]
    done = _append(daemon, "new\n\n- a\n\n  - b\n")
    made = fake.block_ids(P1)[2:]

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == before  # the table as it was
    assert fake.deletes() == made  # the new blocks of the top level, nothing else


def test_the_revert_of_an_append_after_the_body_changed_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "old"), _table()])
    done = _append(daemon, "new")
    _append(daemon, "later")

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["code"] == "version_conflict", answer
    assert fake.deletes() == []


def test_the_revert_of_an_append_journaled_without_its_blocks_is_refused_on_a_lossy_body(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "old"), _table()])
    before = daemon.read_ok()["markdown"]
    done = _append(daemon, "new")
    with daemon.conn:  # a row written before the ids were kept
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps({"written": 1, "of": 1}), done["write_id"]))
    after = daemon.read_ok()["markdown"]

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["code"] == "invalid_value", answer
    assert (f"write {done['write_id']} was journaled before the ids of its blocks were "
            "kept: its revert is by the body before it") in answer["error"]
    assert f"'before' of write {done['write_id']} (tool list_writes)" in answer["error"]
    assert fake.deletes() == [] and daemon.read_ok()["markdown"] == after != before


def test_the_revert_of_an_append_trashes_its_top_level_not_the_children_written_after(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "old")])
    # Two levels below the top go in one request; the third in one of its own.
    done = _append(daemon, "- a\n\n  - b\n\n    - c\n\n      - d\n")
    assert len(fake.appends()) == 2
    top = fake.block_ids(P1)[1:]

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert fake.deletes() == top
    assert daemon.read_ok()["markdown"] == "old\n"


def test_the_revert_of_a_revert_of_an_append_on_a_lossy_body_puts_its_block_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "old"), _table()])
    stood = fake.block_ids(P1)
    done = _append(daemon, "new")
    undone = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert undone["ok"] is True, undone

    answer = daemon.call(op="revert", profile="editor", write_id=undone["write_id"])

    # Only the block it took out goes back, after the table, which stays as it is:
    # no markdown of the table is written.
    assert answer["ok"] is True and answer["written"] == 1, answer
    assert fake.block_ids(P1)[:2] == stood and len(fake.block_ids(P1)) == 3
    assert answer["body_version"] == done["body_version"]


# -- a revert over several calls: what is left of it -----------------------------


def _five(daemon: Daemon, fake: FakeNotion,
          monkeypatch: pytest.MonkeyPatch) -> tuple[int, list[str]]:
    """An append of five blocks after one kept, and a call priced so that a
    revert trashes three of them: the read before (2), the page once more and
    three DELETEs make 6; a revert that only trashes reads no body after. Its write id and the blocks
    it made."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "a\n\nb\n\nc\n\nd\n\ne\n")
    made = fake.block_ids(P1)[1:]
    assert len(made) == 5
    priced(monkeypatch, 6)
    return done["write_id"], made


def _revert_rows(daemon: Daemon, write_id: int) -> list[dict]:
    return [r for r in daemon.writes() if r["op"] == "revert" and r["reverts"] == write_id]


def test_a_revert_of_an_append_past_one_call_trashes_what_fits_and_the_next_the_rest(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, made = _five(daemon, fake, monkeypatch)

    first = daemon.call(op="revert", profile="editor", write_id=write_id)

    assert first["ok"] is True, first
    assert (first["trashed"], first["left"]) == (3, made[3:])
    assert fake.deletes() == made[:3]
    assert fake.block_ids(P1)[1:] == made[3:]
    assert json.loads(_revert_rows(daemon, write_id)[-1]["after_json"])["left"] == made[3:]

    second = daemon.call(op="revert", profile="editor", write_id=write_id)

    assert second["ok"] is True, second
    assert (second["trashed"], second["left"]) == (2, [])
    assert fake.deletes() == made
    assert daemon.read_ok()["markdown"] == "kept\n"


def test_trashes_of_a_revert_of_an_append_slower_than_their_price_stop_by_the_clock(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each DELETE takes twice its price: the revert sends none that would end
    past the seconds of one call, names those it left, and a revert again
    trashes them."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "a\n\nb\n\nc\n\nd\n\ne\n")
    made = fake.block_ids(P1)[1:]
    clock = priced(monkeypatch, 12)  # the page (1), the body (2), the page, five DELETEs: 9 s
    ended: list[float] = []

    def get_takes() -> None:
        clock.now += 1

    def delete_takes() -> None:
        clock.now += 2
        ended.append(clock.now)

    fake.slow("GET", get_takes)
    fake.slow("DELETE", delete_takes)

    first = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    # Read by 4 s, DELETEs end at 6 ... 12: a fifth would end past 12.
    assert ended == [6, 8, 10, 12], ended
    assert first["ok"] is True, first
    assert (first["trashed"], first["left"]) == (4, made[4:])
    assert fake.deletes() == made[:4]

    second = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert second["ok"] is True, second
    assert (second["trashed"], second["left"]) == (1, [])
    assert fake.deletes() == made
    assert daemon.read_ok()["markdown"] == "kept\n"


def test_an_append_is_reverted_only_once_nothing_of_it_is_left(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _made = _five(daemon, fake, monkeypatch)

    daemon.call(op="revert", profile="editor", write_id=write_id)

    reverted = next(r for r in daemon.writes() if r["id"] == write_id)["reverted_by"]
    assert reverted is None
    last = daemon.call(op="revert", profile="editor", write_id=write_id)
    assert last["ok"] is True and last["left"] == [], last
    again = daemon.call(op="revert", profile="editor", write_id=write_id)
    assert again["code"] == "invalid_value", again
    assert f"already reverted by write {last['write_id']}" in again["error"]


def test_the_rest_of_a_revert_after_the_body_changed_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, made = _five(daemon, fake, monkeypatch)
    first = daemon.call(op="revert", profile="editor", write_id=write_id)
    assert first["ok"] is True, first
    _append(daemon, "later")

    answer = daemon.call(op="revert", profile="editor", write_id=write_id)

    assert answer["code"] == "version_conflict", answer
    # The blocks of the append still to trash are named, to remove by hand.
    assert answer["error"].endswith(
        f"the append's blocks not yet trashed: {', '.join(made[3:])}"), answer
    # A revert that trashed nothing does not move where the next one starts.
    again = daemon.call(op="revert", profile="editor", write_id=write_id)
    assert again["code"] == "version_conflict", again
    assert fake.deletes() == made[:3]


def test_a_revert_whose_trash_landed_with_its_answer_lost_goes_on_past_that_block(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "x\n\ny\n\nz\n")
    made = fake.block_ids(P1)[1:]
    # The second DELETE lands, its answer is lost, and the block cannot be read.
    fake.fail(f"/v1/blocks/{made[1]}$", 502, 1, method="DELETE", applied=True)
    fake.fail(f"/v1/blocks/{made[1]}$", 500, 9, method="GET")

    lost = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert lost["code"] == "outcome_unknown", lost
    assert fake.block_ids(P1)[1:] == made[2:]

    fake.clear_failures()
    rest = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert rest["ok"] is True and rest["left"] == [], rest
    assert fake.deletes() == [*made[:2], made[2]]  # the block in the trash is not sent again
    assert daemon.read_ok()["markdown"] == "kept\n"


def test_a_revert_whose_first_trash_landed_with_its_answer_lost_goes_on_past_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "x\n\ny\n\nz\n")
    made = fake.block_ids(P1)[1:]
    # The first DELETE lands, its answer is lost, and the block cannot be read:
    # the row trashed none it knows of, yet the body it left is read.
    fake.fail(f"/v1/blocks/{made[0]}$", 502, 1, method="DELETE", applied=True)
    fake.fail(f"/v1/blocks/{made[0]}$", 500, 9, method="GET")

    lost = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert lost["code"] == "outcome_unknown", lost
    row = _revert_rows(daemon, done["write_id"])[-1]
    assert json.loads(row["after_json"]).get("trashed", 0) == 0
    assert fake.block_ids(P1)[1:] == made[1:]

    fake.clear_failures()
    rest = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert rest["ok"] is True and rest["left"] == [], rest
    assert daemon.read_ok()["markdown"] == "kept\n"


def test_a_body_write_the_daemon_failed_after_is_reverted_where_its_body_is_known(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The row as `body_write` closes it once it broke with the body after it read."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "new")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = 'failed', reason = ? WHERE id = ?",
                            (f"{LANDED_THEN_FAILED}: RuntimeError", done["write_id"]))

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == "kept\n"


def test_the_rest_of_a_revert_that_trashed_some_and_left_no_body_after_is_refused(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, made = _five(daemon, fake, monkeypatch)
    first = daemon.call(op="revert", profile="editor", write_id=write_id)
    assert first["ok"] is True, first
    with daemon.conn:  # closed on the way out part way: no body after
        daemon.conn.execute("UPDATE writes SET state = 'failed', version_after = NULL "
                            "WHERE id = ?", (first["write_id"],))

    answer = daemon.call(op="revert", profile="editor", write_id=write_id)

    assert answer["code"] == "invalid_value", answer
    # The blocks left, and not those trashed already.
    assert answer["error"].endswith(
        f"of the append's blocks not yet trashed: {', '.join(made[3:])}"), answer
    assert fake.deletes() == made[:3]


def test_the_rest_of_a_revert_the_daemon_failed_in_after_a_trash_was_sent_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "x\n\ny\n\nz\n")
    made = fake.block_ids(P1)[1:]
    # The first DELETE lands; then the daemon fails, before it counts the trash
    # or reads the body after (`body_write.guarded`).
    fake.fail(f"/v1/blocks/{made[0]}$", 400, 1, method="DELETE", applied=True)
    failed = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert failed["code"] == "notion_error", failed
    row = _revert_rows(daemon, done["write_id"])[-1]
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET version_after = NULL, reason = ?, after_json = ? WHERE id = ?",
            (f"{LANDED_THEN_FAILED}: RuntimeError",
             json.dumps({"written": 0, "of": 0, "left": made}), row["id"]))
    sent = fake.deletes()

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["code"] == "invalid_value", answer
    assert all(block_id in answer["error"] for block_id in made), answer
    assert fake.deletes() == sent


def test_a_revert_failed_in_the_middle_names_the_blocks_left_and_the_next_trashes_them(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "x\n\ny\n\nz\n")
    made = fake.block_ids(P1)[1:]
    fake.fail(r"^/v1/blocks/[^/]+$", 400, 1, method="DELETE", after=1)

    failed = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert failed["code"] == "partial_write", failed
    assert "1 of the 3 blocks" in failed["error"]
    assert all(block_id in failed["error"] for block_id in made[1:]), failed
    row = _revert_rows(daemon, done["write_id"])[-1]
    assert row["state"] == "failed"
    assert json.loads(row["after_json"])["left"] == made[1:]
    assert fake.block_ids(P1)[1:] == made[1:]

    rest = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert rest["ok"] is True and rest["left"] == [], rest
    assert daemon.read_ok()["markdown"] == "kept\n"


def test_a_revert_failed_before_the_rest_was_journaled_goes_on_from_what_it_trashed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "x\n\ny\n\nz\n")
    fake.fail(r"^/v1/blocks/[^/]+$", 400, 1, method="DELETE", after=1)
    failed = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert failed["code"] == "partial_write", failed
    row = _revert_rows(daemon, done["write_id"])[-1]
    with daemon.conn:  # a row of a revert written before `left` was kept
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?", (json.dumps(
            {"written": 0, "of": 0, "trashed": 1, "of_old": 3}), row["id"]))

    rest = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert rest["ok"] is True and rest["left"] == [], rest
    assert daemon.read_ok()["markdown"] == "kept\n"


def test_the_rest_of_a_revert_whose_body_after_is_unknown_is_refused_with_its_blocks(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, made = _five(daemon, fake, monkeypatch)
    first = daemon.call(op="revert", profile="editor", write_id=write_id)
    assert first["ok"] is True, first
    with daemon.conn:  # the body after could not be read
        daemon.conn.execute("UPDATE writes SET version_after = 'unknown' WHERE id = ?",
                            (first["write_id"],))

    answer = daemon.call(op="revert", profile="editor", write_id=write_id)

    assert answer["code"] == "invalid_value", answer
    # The blocks left, and not those trashed already.
    assert answer["error"].endswith(
        f"of the append's blocks not yet trashed: {', '.join(made[3:])}"), answer
    assert fake.deletes() == made[:3]


def test_the_rest_of_a_revert_an_earlier_daemon_left_pending_is_refused_with_its_blocks(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revert whose daemon stopped under way leaves its row pending, the body
    maybe moved: the next revert names the blocks left instead of a
    version_conflict at the version before it, this call and every one after.
    The call that finds it stopped has read the body, and names those of them
    still in it; one after reads no body, and names all it had left, of which
    the first may be in the trash."""
    write_id, made = _five(daemon, fake, monkeypatch)
    first = daemon.call(op="revert", profile="editor", write_id=write_id)
    assert first["ok"] is True, first
    # The next revert trashes one block; its daemon stops before the second.
    fake.fail(r"^/v1/blocks/[^/]+$", 400, 1, method="DELETE", after=1)
    stopped = daemon.call(op="revert", profile="editor", write_id=write_id)
    assert stopped["code"] == "partial_write", stopped
    with daemon.conn:  # as the row stands while the call is under way
        daemon.conn.execute(
            "UPDATE writes SET state = 'pending', reason = NULL, after_json = NULL, "
            "version_after = NULL, finished_at = NULL WHERE id = ?", (stopped["write_id"],))
    assert fake.block_ids(P1)[1:] == made[4:]

    for named in (made[4:], made[3:]):
        answer = daemon.call(op="revert", profile="editor", write_id=write_id)

        assert answer["code"] == "invalid_value", answer
        assert (f"by write {stopped['write_id']}, which was stopped before or while it sent "
                "to the trash the blocks of the append") in answer["error"], answer
        assert "could not be read" not in answer["error"], answer
        # Its row does not say how the last one gone was read.
        assert (f"of the append's blocks not yet trashed: {', '.join(named)}; "
                f"whether someone edited block {made[3]}, or a block in it") in answer["error"], \
            answer
        assert "may be in the trash already" in answer["error"], answer
    row = next(r for r in daemon.writes() if r["id"] == stopped["write_id"])
    assert (row["state"], row["version_after"]) == ("unknown", "unknown")
    assert fake.deletes() == made  # the second of the stopped revert's, refused
    # The way the first refusal names leaves the body as before the append.
    trashed = daemon.call(op="delete_blocks", profile="editor", page_id=P1,
                          block_ids=made[4:],
                          expected_body_version=daemon.read_ok()["body_version"])
    assert trashed["ok"] is True, trashed
    assert daemon.read_ok()["markdown"] == "kept\n"


def journaled_revert(daemon: Daemon, write_id: int, state: str, **columns: object) -> int:
    """The row of a revert of write `write_id` journaled by an earlier process, in
    `state`, by the profile and caller of that write, its other columns `columns`."""
    reverted = next(r for r in daemon.writes() if r["id"] == write_id)
    row = {"created_at": "2026-01-01T00:00:00.000Z", "profile": reverted["profile"],
           "profiles_sha": reverted["profiles_sha"], "caller": reverted["caller"],
           "op": "revert", "target_kind": "page", "target_id": reverted["target_id"],
           "state": state, "reverts": write_id, **columns}
    with daemon.conn:
        cursor = daemon.conn.execute(
            f"INSERT INTO writes({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
            tuple(row.values()))
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def stopped_revert(daemon: Daemon, write_id: int) -> int:
    """The row of a revert of write `write_id` whose daemon was stopped before
    its first request to Notion, as it stands: pending, journaled by an earlier
    process."""
    return journaled_revert(daemon, write_id, "pending")


def test_a_revert_left_pending_after_one_whose_body_after_is_not_known_is_not_looked_at(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revert before it kept no version of the body it left: whether the one
    left pending moved the body is not told by a read, and none is made for it.
    It is closed as one that may have, and the refusal names all that was left."""
    write_id, made = _five(daemon, fake, monkeypatch)
    first = daemon.call(op="revert", profile="editor", write_id=write_id)
    assert first["ok"] is True, first
    with daemon.conn:  # the body after could not be read
        daemon.conn.execute("UPDATE writes SET version_after = 'unknown' WHERE id = ?",
                            (first["write_id"],))
    stopped = stopped_revert(daemon, write_id)
    sent = len(fake.requests)

    answer = daemon.call(op="revert", profile="editor", write_id=write_id)

    assert answer["code"] == "invalid_value", answer
    assert f"by write {stopped}, which was stopped before or while it sent" in answer["error"], \
        answer
    # Not the first alone: any of the first in a row, which only the body tells.
    assert ("any number of the first of these in a row, from none to all of them, may be in "
            "the trash already, and how many is not known without a read of the body: "
            "read_body with_ids first, and trash only those that stand in the body "
            "(delete_blocks refuses a block that is not in the body), and with none of them "
            f"in the body nothing is left to trash; {MAY_HAVE_GONE}; to trash by hand "
            ) in answer["error"], answer
    assert answer["error"].endswith(
        f"of the append's blocks not yet trashed: {', '.join(made[3:])}"), answer
    assert not [path for _method, path, _body, _ in fake.requests[sent:]
                if path.endswith("/children")]  # no body was read
    row = next(r for r in daemon.writes() if r["id"] == stopped)
    assert (row["state"], row["version_after"]) == ("unknown", "unknown"), row
    assert json.loads(row["after_json"]) == {"left": made[3:]}


def reverted_past_a_stopped_revert(daemon: Daemon, write_id: int, stopped: int, kept: dict,
                                   answer: dict) -> None:
    """Revert `stopped` of write `write_id` was under way when its daemon stopped,
    and had trashed all it had to: `answer`, that of the revert after it, is done
    with nothing sent to the trash, and the write is reverted by it; the row of
    the one stopped is closed by the body as read, `kept` of its own beside
    nothing left, and it is no revert of the write."""
    assert answer["ok"] is True, answer
    assert (answer.get("written", 0), answer["trashed"], answer["left"]) == (0, 0, []), answer
    assert answer["body_version"] == daemon.read_ok()["body_version"], answer
    rows = {r["id"]: r for r in daemon.writes()}
    row = rows[stopped]
    assert (row["state"], row["reason"]) == ("failed", STOPPED), row
    assert json.loads(row["after_json"]) == {**kept, "left": []}, row
    assert row["version_after"] == answer["body_version"], row
    assert row["reverted_by"] is None and row["finished_at"] is not None, row
    assert rows[write_id]["reverted_by"] == answer["write_id"], rows[write_id]
    again = daemon.call(op="revert", profile="editor", write_id=write_id)
    assert again["code"] == "invalid_value", again
    assert f"is already reverted by write {answer['write_id']}" in again["error"], again


def _all_trashed_by_a_stopped_revert(daemon: Daemon, fake: FakeNotion,
                                     monkeypatch: pytest.MonkeyPatch) -> tuple[int, int, str]:
    """An append of five blocks and a revert of it left pending by a daemon
    stopped after the last of its trashes: the ids of the two writes, and the
    markdown the append left."""
    write_id, made = _five(daemon, fake, monkeypatch)
    after = daemon.read_ok()["markdown"]
    first = daemon.call(op="revert", profile="editor", write_id=write_id)
    assert first["ok"] is True and first["left"] == made[3:], first
    priced(monkeypatch, 100)
    last = as_read(daemon.client.get_block(made[-1]))
    with daemon.conn:  # as the row stands while the call is under way
        daemon.conn.execute(
            "UPDATE writes SET state = 'pending', reason = NULL, after_json = ?, "
            "version_after = NULL, finished_at = NULL WHERE id = ?",
            (json.dumps({"as_read": last}), first["write_id"]))
    for block_id in made[3:]:
        fake._trash_block(block_id)
    return write_id, first["write_id"], after


def test_a_revert_of_an_append_stopped_after_its_last_trash_is_closed_and_the_append_reverted(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daemon stopped once the revert had trashed all the append made: the
    body tells so, none of them being in it. The revert after it closes that row
    and is done itself, with nothing to trash; reverted, it brings the append back."""
    write_id, stopped, after = _all_trashed_by_a_stopped_revert(daemon, fake, monkeypatch)
    trashed = fake.deletes()
    since = len(fake.requests)

    answer = daemon.call(op="revert", profile="editor", write_id=write_id)

    # How it read the last block says that it had blocks to trash alone.
    reverted_past_a_stopped_revert(daemon, write_id, stopped, {"written": 0, "of": 0}, answer)
    assert {method for method, _path, _body, _ in fake.requests[since:]} == {"GET"}
    assert fake.deletes() == trashed
    assert daemon.read_ok()["markdown"] == "kept\n"
    stood = fake.block_ids(P1)
    back = daemon.call(op="revert", profile="editor", write_id=answer["write_id"])
    assert back["ok"] is True, back
    assert daemon.read_ok()["markdown"] == after
    # Only the blocks of the body before the append, read then, go to the trash.
    assert back["trashed"] == len(stood) == 1, back
    assert fake.deletes() == [*trashed, *stood]


def someone_adds_a_paragraph(fake: FakeNotion) -> str:
    """Someone else writes a paragraph at the end of the page: its id."""
    added = block("paragraph", "theirs")
    fake._children[P1].append(added)
    return added["id"]


def refused_past_a_stopped_revert(daemon: Daemon, fake: FakeNotion, write_id: int,
                                  stopped: int, answer: dict, trashed: list[str]) -> None:
    """Revert `stopped` of write `write_id` was under way when its daemon stopped,
    and none of the blocks it had to trash is in the body; but the body is not
    known to be the one before the write, left by that revert: `answer`, that of
    the revert after it, is refused, the row of the one stopped is closed with
    its body after not known, the write is not reverted, and no block went to
    the trash since `trashed` were."""
    assert answer["code"] == "invalid_value", answer
    assert f"by write {stopped}, which was stopped before or while it sent" in answer["error"], \
        answer
    assert ("none of the blocks it had left to trash is in the body now, and nothing of them "
            "is left to trash") in answer["error"], answer
    rows = {r["id"]: r for r in daemon.writes()}
    row = rows[stopped]
    assert (row["state"], row["reason"], row["version_after"]) == (
        "unknown", "outcome_unknown", "unknown"), row
    assert rows[write_id]["reverted_by"] is None, rows[write_id]
    assert fake.deletes() == trashed


def test_a_stopped_revert_of_an_append_with_none_of_its_blocks_in_a_body_edited_since_is_refused(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """None of the blocks of the append is in the body, and a paragraph of
    someone else is: the body is not the one before the append. The revert after
    is refused as one that does not know what the stopped one left, and a revert
    of it could not take that paragraph for what the append had replaced."""
    write_id, stopped, _after = _all_trashed_by_a_stopped_revert(daemon, fake, monkeypatch)
    theirs = someone_adds_a_paragraph(fake)
    trashed = fake.deletes()

    answer = daemon.call(op="revert", profile="editor", write_id=write_id)

    refused_past_a_stopped_revert(daemon, fake, write_id, stopped, answer, trashed)
    assert theirs in fake.block_ids(P1)
    assert daemon.read_ok()["markdown"] == "kept\n\ntheirs\n"


def test_a_revert_stopped_before_it_read_the_body_is_not_passed_with_the_blocks_gone_by_hand(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row of the revert stopped keeps no body before it: it read none. The
    blocks of the append trashed by hand, the body is the one before the append;
    the revert after is refused all the same, for a revert of it would have no
    body to bring back."""
    write_id, made = _five(daemon, fake, monkeypatch)
    stopped = stopped_revert(daemon, write_id)
    for block_id in made:
        fake._trash_block(block_id)
    assert daemon.read_ok()["markdown"] == "kept\n"

    answer = daemon.call(op="revert", profile="editor", write_id=write_id)

    refused_past_a_stopped_revert(daemon, fake, write_id, stopped, answer, [])


def test_a_stopped_revert_that_read_a_body_at_another_version_is_not_passed(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The body before is kept in the row before its version is looked at: the
    revert stopped read a body that was not the one the append left. That body
    is not what a revert of the revert after would bring back: refused."""
    write_id, stopped, _after = _all_trashed_by_a_stopped_revert(daemon, fake, monkeypatch)
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET before_json = ?, version_before = 'of another body' "
            "WHERE id = ?", (json.dumps("kept\n\nelse\n"), stopped))
    trashed = fake.deletes()
    assert daemon.read_ok()["markdown"] == "kept\n"

    answer = daemon.call(op="revert", profile="editor", write_id=write_id)

    refused_past_a_stopped_revert(daemon, fake, write_id, stopped, answer, trashed)


def test_a_stopped_revert_that_trashed_all_whose_row_keeps_no_body_before_is_not_passed(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The version it read at is the one the append left, but the row holds no
    body before it: a revert of the one after would have none to bring back."""
    write_id, stopped, _after = _all_trashed_by_a_stopped_revert(daemon, fake, monkeypatch)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET before_json = NULL WHERE id = ?", (stopped,))
    trashed = fake.deletes()
    assert daemon.read_ok()["markdown"] == "kept\n"

    answer = daemon.call(op="revert", profile="editor", write_id=write_id)

    refused_past_a_stopped_revert(daemon, fake, write_id, stopped, answer, trashed)


def test_a_revert_stopped_with_none_left_then_an_edit_is_not_said_to_have_blocks_in_the_trash(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revert stopped after one that left no block to trash, and an edit: the
    call that closes it has read the body, and says that none is in it; the call
    after reads none, and says that none was left, not that any number of the
    first of no blocks may be in the trash."""
    write_id, _stopped, _after = _all_trashed_by_a_stopped_revert(daemon, fake, monkeypatch)
    fake.fail(rf"^/v1/blocks/{P1}/children", 404, 2, method="GET", after=1)
    assert daemon.call(op="revert", profile="editor", write_id=write_id)["code"] == "notion_error"
    stopped = stopped_revert(daemon, write_id)
    someone_adds_a_paragraph(fake)
    trashed = fake.deletes()

    first = daemon.call(op="revert", profile="editor", write_id=write_id)

    refused_past_a_stopped_revert(daemon, fake, write_id, stopped, first, trashed)
    row = next(r for r in daemon.writes() if r["id"] == stopped)
    assert json.loads(row["after_json"]) == {"left": []}, row

    second = daemon.call(op="revert", profile="editor", write_id=write_id)

    assert second["code"] == "invalid_value", second
    assert f"by write {stopped}, which was stopped before or while it sent" in second["error"], \
        second
    assert "any number of the first" not in second["error"], second
    assert "may be in the trash" not in second["error"], second
    assert second["error"].endswith("the revert left none of the append's blocks to trash: "
                                    "nothing is to trash by hand"), second
    assert fake.deletes() == trashed


def test_a_revert_of_an_append_stopped_after_some_of_its_trashes_is_refused_as_before(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, made = _five(daemon, fake, monkeypatch)
    stopped = stopped_revert(daemon, write_id)
    for block_id in made[:4]:
        fake._trash_block(block_id)

    answer = daemon.call(op="revert", profile="editor", write_id=write_id)

    assert answer["code"] == "invalid_value", answer
    assert (f"of the append's blocks not yet trashed: {made[4]}; "
            f"whether someone edited block {made[3]}, or a block in it") in answer["error"], answer
    row = next(r for r in daemon.writes() if r["id"] == stopped)
    assert (row["state"], row["version_after"]) == ("unknown", "unknown"), row
    assert next(r for r in daemon.writes() if r["id"] == write_id)["reverted_by"] is None


def gets_after_the_last_delete(daemon: Daemon) -> list[str]:
    """The paths read since the mark after the last DELETE sent."""
    sent = daemon.since_mark()
    last = max(n for n, (method, _path) in enumerate(sent) if method == "DELETE")
    return [path for method, path in sent[last + 1:] if method == "GET"]


def test_a_revert_an_earlier_daemon_left_pending_before_its_first_request_holds_back_no_revert(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revert whose daemon stopped before it sent anything left the body as
    the reverts before it did: its row ends failed, and the next revert trashes
    what is left of the append."""
    write_id, made = _five(daemon, fake, monkeypatch)
    first = daemon.call(op="revert", profile="editor", write_id=write_id)
    assert first["ok"] is True, first
    stopped = stopped_revert(daemon, write_id)

    answer = daemon.call(op="revert", profile="editor", write_id=write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert fake.deletes() == made
    assert daemon.read_ok()["markdown"] == "kept\n"
    row = next(r for r in daemon.writes() if r["id"] == stopped)
    assert (row["state"], row["reason"], row["version_after"]) == ("failed", "not_landed", None)


def test_a_revert_of_an_append_that_cannot_trash_one_block_in_a_call_is_refused(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _made = _five(daemon, fake, monkeypatch)
    # The read before (2) and the page once more fit, a DELETE besides them does not.
    priced(monkeypatch, 3.5)

    answer = daemon.call(op="revert", profile="editor", write_id=write_id)

    assert answer["code"] == "body_too_large", answer
    assert fake.deletes() == []


def test_a_revert_of_a_large_append_prices_no_more_counts_than_a_call_could_trash(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "\n\n".join(f"p{n}" for n in range(60)))
    # Eight seconds, a second a request, one of them the page once more: not more than
    # seven DELETEs in a call.
    priced(monkeypatch, 8)
    reads = body_read.reads
    calls = []

    def counted(tree: list[dict]) -> tuple[int, int]:
        calls.append(len(tree))
        return reads(tree)

    monkeypatch.setattr(body_read, "reads", counted)

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is True and answer["trashed"] == 5, answer
    # Each count priced reads the body before it: seven counts at most.
    assert len(calls) <= 7, len(calls)


def test_a_dry_run_of_a_revert_past_one_call_says_what_it_would_trash_and_leave(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _made = _five(daemon, fake, monkeypatch)

    answer = daemon.call(op="revert", profile="editor", write_id=write_id, dry_run=True)

    assert answer["ok"] is True and answer["dry_run"] is True, answer
    assert (answer["trash"], answer["left"]) == (3, 2)
    assert fake.deletes() == []


def test_a_revert_of_an_append_reads_no_body_after_and_keeps_the_version_read_body_gives(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An append of many blocks with children onto a small body: the body
    after takes 22 requests to read. Read before and after, no count of
    DELETEs fits 31 s; read only before, eight do. The version the revert
    keeps is the one read_body gives, and the next revert goes on from it."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "\n\n".join(f"- item {n}\n\n  - under {n}" for n in range(20)))
    assert done["ok"] is True, done
    made = fake.block_ids(P1)[1:]
    priced(monkeypatch, 31)
    daemon.mark = len(fake.requests)

    first = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert first["ok"] is True, first
    assert (first["trashed"], first["left"]) == (8, made[8:])
    assert gets_after_the_last_delete(daemon) == []
    row = _revert_rows(daemon, done["write_id"])[-1]
    assert first["body_version"] == row["version_after"] == daemon.read_ok()["body_version"]

    rest = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert rest["ok"] is True and rest["left"] == [], rest
    assert daemon.read_ok()["markdown"] == "kept\n"


def test_a_revert_failed_part_way_keeps_the_version_of_what_it_trashed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "- x\n\n  - under x\n\ny\n\nz\n")
    fake.fail(r"^/v1/blocks/[^/]+$", 400, 1, method="DELETE", after=1)
    daemon.mark = len(fake.requests)

    failed = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert failed["code"] == "partial_write", failed
    assert gets_after_the_last_delete(daemon) == []
    row = _revert_rows(daemon, done["write_id"])[-1]
    assert row["version_after"] == daemon.read_ok()["body_version"]


# -- a failure in the middle -----------------------------------------------------


def test_a_failure_in_the_middle_says_what_was_written(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = daemon.read_ok()["body_version"]
    fake.fail(f"/v1/blocks/{P1}/children$", 400, 1, method="PATCH", after=1)
    markdown = "\n\n".join(f"p{n}" for n in range(250))

    answer = _append(daemon, markdown, expected_body_version=version)

    assert answer["code"] == "partial_write", answer
    assert "100 of 250 blocks were written" in answer["error"]
    row = _row(daemon)
    assert row["state"] == "failed"
    assert _counts(row) == {"written": 100, "of": 250}
    assert json.loads(row["after_json"])["made"] == fake.block_ids(P1)
    assert row["version_after"] == daemon.read_ok()["body_version"]
    # The same call again meets the body it changed: no copy of the first hundred.
    again = _append(daemon, markdown, expected_body_version=version)
    assert again["code"] == "version_conflict", again
    # The ids are all those of the blocks it wrote: its revert trashes them.
    assert json.loads(row["after_json"])["made_whole"] is True
    undone = daemon.call(op="revert", profile="editor", write_id=row["id"])
    assert undone["ok"] is True and undone["trashed"] == 100, undone


def test_a_lost_answer_is_unknown_and_not_sent_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(f"/v1/blocks/{P1}/children$", 502, 1, method="PATCH", applied=True)

    answer = _append(daemon, "new")

    assert answer["code"] == "outcome_unknown", answer
    assert "at least 0 of 1 blocks were written" in answer["error"]
    assert len(fake.appends()) == 1
    assert _row(daemon)["state"] == "unknown"
    assert daemon.read_ok()["markdown"] == "new\n"


def test_a_body_not_read_after_leaves_its_version_unknown(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = daemon.read_ok()["body_version"]
    # The read before the write goes through, the read after it does not.
    fake.fail(f"/v1/blocks/{P1}$", 404, 1, method="GET", after=1)

    answer = _append(daemon, "new", expected_body_version=version)

    assert answer["ok"] is True and answer["body_version"] is None, answer
    assert _row(daemon)["version_after"] == "unknown"


# -- create_page, the same converter -------------------------------------------------


def test_create_page_carries_two_levels_under_the_top_one(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = daemon.call(op="create_page", profile="editor", parent={"collection": "example_db"},
                         properties={"Name": "Deep"}, body="- a\n\n  - b\n\n    - c\n")

    assert answer["ok"] is True, answer
    read = daemon.call(op="read_body", page_id=answer["page"]["id"])
    assert read["markdown"] == "- a\n\n  - b\n\n    - c\n"


def test_an_unchanged_placeholder_page_is_left_alone(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A block outside the subset stays as it is: the append adds beside it."""
    _put(fake, P1, [other("child_page", {"title": "Sub"})])

    assert _append(daemon, "beside")["ok"] is True
    assert daemon.read_ok()["markdown"].endswith("\n\nbeside\n")


def test_an_answer_that_lists_fewer_blocks_is_a_failure_that_says_what_was_written(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    version = daemon.read_ok()["body_version"]
    real = daemon.client.append_block_children

    def short(block_id: str, body: dict) -> dict:
        answer = real(block_id, body)
        return {**answer, "results": answer["results"][:1]}

    monkeypatch.setattr(daemon.client, "append_block_children", short)
    markdown = "\n\n".join(f"p{n}" for n in range(250))

    answer = _append(daemon, markdown, expected_body_version=version)

    assert answer["code"] == "partial_write", answer
    assert "listed 1 of 100 new blocks" in answer["error"]
    assert "100 of 250 blocks were written" in answer["error"]
    assert len(fake.appends()) == 1
    row = _row(daemon)
    assert row["state"] == "failed"
    assert _counts(row) == {"written": 100, "of": 250}
    # Which blocks it made the answer does not say: none is kept to trash.
    assert json.loads(row["after_json"])["made"] == []
    assert json.loads(row["after_json"])["made_whole"] is False
    monkeypatch.undo()
    assert _append(daemon, markdown, expected_body_version=version)["code"] == "version_conflict"
    undone = daemon.call(op="revert", profile="editor", write_id=row["id"])
    assert undone["code"] == "invalid_value" and "by hand" in undone["error"], undone
    assert "its journal cannot tell the blocks it made from those beside them" in undone["error"]
    assert fake.deletes() == []


def test_a_written_block_its_parent_does_not_list_leaves_its_children_unwritten(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    version = daemon.read_ok()["body_version"]
    real = daemon.client.block_children

    def none_under_blocks(block_id: str, start_cursor: str | None = None) -> dict:
        answer = real(block_id, start_cursor=start_cursor)
        return answer if block_id == P1 else {**answer, "results": []}

    monkeypatch.setattr(daemon.client, "block_children", none_under_blocks)

    answer = _append(daemon, "- a\n\n  - b\n\n    - c\n\n      - d\n",
                     expected_body_version=version)

    assert answer["code"] == "partial_write" and "not listed" in answer["error"], answer
    assert _counts(_row(daemon)) == {"written": 3, "of": 4}


def test_nothing_after_the_write_leaves_the_row_pending(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = daemon.client.append_block_children

    def broken(block_id: str, body: dict) -> dict:
        real(block_id, body)
        raise RuntimeError("after the request")

    monkeypatch.setattr(daemon.client, "append_block_children", broken)

    version = daemon.read_ok()["body_version"]
    # Sent, not counted: whether it landed is not known to the daemon.
    answer = _append(daemon, "new", expected_body_version=version)

    assert answer["code"] == "outcome_unknown", answer
    row = _row(daemon)
    assert (row["state"], row["reason"]) == ("unknown", "outcome_unknown"), row
    assert _counts(row) == {"written": 0, "of": 1}


def test_nothing_before_the_write_leaves_the_row_pending(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    version = daemon.read_ok()["body_version"]

    def broken(*_args: object, **_kwargs: object) -> dict:
        raise RuntimeError("while reading")

    monkeypatch.setattr(daemon.client, "block_children", broken)
    answer = _append(daemon, "new", expected_body_version=version)

    assert answer["code"] == "internal_error", answer
    assert "nothing was written" in answer["error"], answer
    row = _row(daemon)
    assert (row["state"], row["reason"]) == ("failed", "RuntimeError"), row
    assert fake.appends() == []


# -- a body read_body could not read after -------------------------------------


def test_an_append_after_which_the_body_takes_more_requests_to_read_is_refused_first(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The read before (2), the page once more, one append, the read after: the page, its
    # children, the children of each new item (4): 8 > 7.
    _put(fake, P1, [block("paragraph", "kept")])
    version = daemon.read_ok()["body_version"]
    priced(monkeypatch, 7)

    answer = _append(daemon, "- a\n\n  - a1\n- b\n\n  - b1\n", expected_body_version=version)

    assert answer["code"] == "body_too_large" and "8 requests" in answer["error"], answer
    assert fake.appends() == []


def test_an_append_after_which_the_body_reads_in_as_many_requests_is_written(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The read before (2), the page once more, one append, the read after: the page, its
    # children, the children of the item (3): 7 in the call.
    _put(fake, P1, [block("paragraph", "kept")])
    version = daemon.read_ok()["body_version"]
    priced(monkeypatch, 7)

    answer = _append(daemon, "- a\n\n  - a1\n- b\n", expected_body_version=version)

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == "kept\n\n- a\n\n  - a1\n\n- b\n"


def test_a_top_level_past_100_blocks_is_counted_as_its_pages_of_children(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The read before (4: an empty body is looked at in the trash and listed again), the page
    # once more, the appends and the read after: the page and its children in pages of 100 —
    # 101 take two appends and two pages: 10; 100, 8.
    _put(fake, P1, [])
    version = daemon.read_ok()["body_version"]
    priced(monkeypatch, 9)

    answer = _append(daemon, "\n\n".join(f"p{k}" for k in range(101)),
                     expected_body_version=version)
    assert answer["code"] == "body_too_large" and "10 requests" in answer["error"], answer
    assert fake.appends() == []

    answer = _append(daemon, "\n\n".join(f"p{k}" for k in range(100)),
                     expected_body_version=version)
    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"].count("\n\n") == 99


def test_a_block_notion_says_has_children_is_counted_as_its_read_even_with_none(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    # read_body asks for the children of each block with has_children, listed or not, and
    # where there are none for the page and for the children again: 1 + 1 + 2 * 3 before, the
    # page once more, one append, and after the new item with its child one more:
    # 8 + 1 + 1 + 9 = 19 > 10 (7 if the empty ones were not counted).
    empty = [{**block("toggle", "t"), "has_children": True} for _ in range(2)]
    _put(fake, P1, empty)
    for b in empty:
        fake.put_children(b["id"], [])
    priced(monkeypatch, 10)
    version = daemon.read_ok()["body_version"]

    answer = _append(daemon, "- y\n\n  - z\n", expected_body_version=version)

    assert answer["code"] == "body_too_large" and "19 requests" in answer["error"], answer
    assert fake.appends() == []


def test_a_sub_page_with_children_is_not_counted_as_a_read(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    # read_body does not read into a sub-page, has_children or not: the page and
    # its top level are 2 before and 2 after the append, 6 with it and the page once more:
    # all the call has.
    sub = {**other("child_page", {"title": "Sub"}), "has_children": True}
    _put(fake, P1, [sub])
    priced(monkeypatch, 6)
    version = daemon.read_ok()["body_version"]

    answer = _append(daemon, "x\n", expected_body_version=version)

    assert answer["ok"] is True, answer



@pytest.mark.parametrize(("budget", "lands"), [(5, False), (6, True)])
def test_an_append_whose_requests_pass_one_call_is_refused_before_any_write(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    budget: int, lands: bool,
) -> None:
    # The read before: the page, its top level (2); the page once more; one append; the
    # read after: the page, its top level (2).
    _put(fake, P1, [block("paragraph", "kept")])
    version = daemon.read_ok()["body_version"]
    priced(monkeypatch, budget)

    answer = _append(daemon, "x\n", expected_body_version=version)

    if lands:
        assert answer["ok"] is True, answer
        return
    assert answer["code"] == "body_too_large" and "6 requests" in answer["error"], answer
    assert fake.appends() == []


# -- what a refusal for the size of the call says to do next ----------------------------


def test_an_append_past_one_call_of_which_a_smaller_piece_fits_says_to_append_less(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Three items with one under each take 9 requests; one of them 7, and before them
    # goes the read of where the page is.
    _put(fake, P1, [block("paragraph", "kept")])
    version = daemon.read_ok()["body_version"]
    priced(monkeypatch, 8)

    answer = _append(daemon, "- a\n\n  - a1\n- b\n\n  - b1\n- c\n\n  - c1\n",
                     expected_body_version=version)

    assert answer["code"] == "body_too_large", answer
    assert answer["error"].endswith(
        "nothing was written: append less in one call, a smaller piece of it still fits"
    ), answer
    assert "smallest" not in answer["error"], answer
    # The step it names: a piece of that markdown, one item with what is under it.
    assert _append(daemon, "- a\n\n  - a1\n")["ok"] is True
    assert daemon.read_ok()["markdown"] == "kept\n\n- a\n\n  - a1\n"


def test_an_append_past_one_call_says_to_append_less_where_any_one_piece_of_it_fits(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A piece is weighed by all its requests, not by its reads alone. Each item
    takes five reads; the first, four deep, goes in two appends and two reads
    that find the block to write under (12 requests with the read before and the page
    once more), the second, two deep, in one append (9)."""
    _put(fake, P1, [block("paragraph", "kept")])
    version = daemon.read_ok()["body_version"]
    priced(monkeypatch, 10)
    deep = "- a\n\n  - a1\n\n    - a2\n\n      - a3\n"
    wide = "- b\n\n  - b1\n\n    - b11\n\n  - b2\n\n    - b21\n"

    answer = _append(daemon, deep + wide, expected_body_version=version)

    assert answer["code"] == "body_too_large", answer
    assert answer["error"].endswith(
        "nothing was written: append less in one call, a smaller piece of it still fits"
    ), answer
    # The first piece is not the one: the step it names is the second.
    assert _append(daemon, deep, expected_body_version=version)["code"] == "body_too_large"
    assert _append(daemon, wide, expected_body_version=version)["ok"] is True
    assert daemon.read_ok()["markdown"] == "kept\n\n" + wide


def test_an_append_of_one_block_past_one_call_is_told_to_be_the_smallest_piece(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A block of the top level goes whole, with what is under it: one that does
    not fit is not told to be appended in smaller pieces, though a block with
    nothing under it would fit."""
    _put(fake, P1, [block("paragraph", "kept")])
    version = daemon.read_ok()["body_version"]
    priced(monkeypatch, 6)  # the read (2), the page, an append, the read after: 3 with the item

    answer = _append(daemon, "- a\n\n  - a1\n", expected_body_version=version)

    assert answer["code"] == "body_too_large", answer
    assert "append_body refuses even the smallest piece of this markdown" in answer["error"]
    assert "smaller piece" not in answer["error"], answer
    assert _append(daemon, "x\n", expected_body_version=version)["ok"] is True


def test_an_append_to_a_body_whose_two_reads_take_the_call_says_that_no_piece_goes_and_what_then(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The read before (2), the page once more, an append, the read after (2): one block
    # takes 6.
    _put(fake, P1, [block("paragraph", "kept")])
    version = daemon.read_ok()["body_version"]
    priced(monkeypatch, 5)

    answer = _append(daemon, "x\n\ny\n", expected_body_version=version)

    assert answer["code"] == "body_too_large", answer
    assert answer["error"].endswith(
        "nothing was written: append_body refuses even the smallest piece of this "
        "markdown, one block of the top level with all under it: add it to the body by "
        "hand in Notion"), answer
    assert "smaller piece" not in answer["error"], answer
    assert fake.appends() == []


def test_an_append_to_a_body_one_call_does_not_read_says_that_no_piece_goes_and_what_then(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read before the write is refused, not the weighing of the call: the
    refusal names what is next all the same, as the tool says it does."""
    _put(fake, P1, [block("paragraph", "kept")])
    version = daemon.read_ok()["body_version"]
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 1)  # the body takes two

    answer = _append(daemon, "x\n", expected_body_version=version)

    assert answer["code"] == "body_too_large", answer
    assert answer["error"].endswith(
        "no more is read at once: append_body refuses even the smallest piece of this "
        "markdown, one block of the top level with all under it: add it to the body by "
        "hand in Notion"), answer
    assert "smaller piece" not in answer["error"], answer
    assert fake.appends() == []


@pytest.mark.parametrize(("budget", "lands"), [(7, False), (8, True)])
def test_the_read_after_an_append_counts_the_body_already_there(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    budget: int, lands: bool,
) -> None:
    # The read before: the page, its top level, the item's children (3); the page once more;
    # one append; the read after the body there and the new block: 3 again. 8.
    _put(fake, P1, [block("bulleted_list_item", "item",
                          children=[block("bulleted_list_item", "under")])])
    version = daemon.read_ok()["body_version"]
    priced(monkeypatch, budget)

    answer = _append(daemon, "x\n", expected_body_version=version)

    if lands:
        assert answer["ok"] is True, answer
        return
    assert answer["code"] == "body_too_large" and "8 requests" in answer["error"], answer
    assert fake.appends() == []


@pytest.mark.parametrize(("seconds", "lands"), [(7, False), (8, True)])
def test_an_append_weighs_each_request_at_its_price(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    seconds: int, lands: bool,
) -> None:
    # The read before (2 GETs), the page once more, one PATCH, the read after (2 GETs):
    # 6 requests, 3 + 3 + 2 = 8 s at a GET of 1 s and a PATCH of 3 s.
    _put(fake, P1, [block("paragraph", "kept")])
    version = daemon.read_ok()["body_version"]
    priced(monkeypatch, seconds, patch=3.0)

    answer = _append(daemon, "x\n", expected_body_version=version)

    if lands:
        assert answer["ok"] is True, answer
        return
    assert answer["code"] == "body_too_large", answer
    assert "6 requests" in answer["error"] and "8 s" in answer["error"], answer
    assert fake.appends() == []


@pytest.mark.parametrize(("seconds", "lands"), [(1.5, False), (5, True)])
def test_the_wait_for_the_write_under_way_comes_off_the_call(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    seconds: float, lands: bool,
) -> None:
    # 6 requests at 0.2 s and the read of where the page is before them fit in a call
    # of 1.5 s alone, not after 0.6 s of waiting
    # for the trash of a page before: the client would stop waiting for the answer first.
    _put(fake, P1, [block("paragraph", "kept")])
    version = daemon.read_ok()["body_version"]
    clock = priced(monkeypatch, seconds, get=0.2, patch=0.2)
    release = threading.Event()
    fake.hold(f"/v1/pages/{P2}$", release)
    answers: dict[str, dict] = {}

    def send_first() -> None:
        answers[P2] = daemon.call(op="trash_page", profile="wide", page_id=P2)

    first = threading.Thread(target=send_first)
    first.start()
    _wait_for_request(daemon, f"/pages/{P2}")

    def send() -> None:
        answers[P1] = _append(daemon, "x\n", expected_body_version=version)

    looked = clock.reads
    second = threading.Thread(target=send)
    second.start()
    # The second call has noted when its client began to wait; then time passes.
    deadline = time.monotonic() + 10
    while clock.reads == looked:
        assert time.monotonic() < deadline, "the second write never began"
        time.sleep(0.01)
    clock.now += 0.6
    release.set()
    first.join(30)
    second.join(30)

    assert answers[P2]["ok"] is True, answers
    if lands:
        assert answers[P1]["ok"] is True, answers
        return
    assert answers[P1]["code"] == "busy", answers
    assert "call again" in answers[P1]["error"], answers
    assert fake.appends() == []


# -- the markdown is parsed before the write takes its turn ---------------------


@pytest.mark.parametrize("op", ["append_body", "replace_body", "create_page", "update_block"])
def test_the_markdown_of_a_body_is_parsed_while_other_writes_may_go(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """A large body takes seconds to parse: no other write waits for it, so no
    other write is refused busy for it. The turn is free while it is parsed."""
    turns = [daemon.client.body_turn, daemon.client.write_turn]
    free: list[bool] = []
    parsed = body.parsed

    def watched(markdown: str) -> body.Parsed:
        for turn in turns:
            took = turn.acquire(timeout=0)
            if took:
                turn.release()
            free.append(took)
        return parsed(markdown)

    if op == "create_page":
        request: dict = {"parent": {"collection": "example_db"},
                         "properties": {"Name": "New"}, "body": "New text"}
    else:
        line = block("paragraph", "line")
        _put(fake, P1, [line])
        request = {"page_id": P1, "markdown": "New text",
                   "expected_body_version": daemon.read_ok()["body_version"],
                   **({"block_id": line["id"]} if op == "update_block" else {})}
    monkeypatch.setattr(body, "parsed", watched)
    answer = daemon.call(op=op, profile="editor", **request)

    assert answer["ok"] is True, answer
    assert free and all(free), free


def test_markdown_out_of_the_subset_is_still_refused_after_the_profile(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Parsed ahead, the markdown is still judged where it was: a caller the
    profile does not let write is told so, not what is wrong with the markdown."""
    version = daemon.read_ok()["body_version"]
    bad = daemon.call(op="append_body", profile="editor", page_id=P1,
                      markdown="<details>x</details>", expected_body_version=version)
    other_page = daemon.call(op="append_body", profile="bystander", page_id=P1,
                             markdown="<details>x</details>", expected_body_version=version)

    assert bad["code"] == "invalid_value", bad
    assert other_page["code"] == "forbidden", other_page
    assert [r["state"] for r in daemon.writes()] == ["refused", "refused"]
    assert fake.appends() == []
