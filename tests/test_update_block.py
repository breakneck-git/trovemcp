"""`read_body` with the ids of its blocks, and `update_block`: one block of a
page's body made the given markdown by `PATCH /v1/blocks/{id}`, against the
`body_version` the caller read, its children left alone. Notion is the fake on
127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from daemon import P1, P2, Daemon
from fake_notion import FakeNotion
from test_body import _SIGNED, block, hosted, other, text
from test_read_body import _put


def _update(daemon: Daemon, block_id: str, markdown: str,
            **extra: object) -> dict:
    if "expected_body_version" not in extra:
        extra["expected_body_version"] = daemon.read_ok()["body_version"]
    extra.setdefault("profile", "editor")
    return daemon.call(op="update_block", page_id=P1, block_id=block_id, markdown=markdown,
                       **extra)


def _rows(daemon: Daemon, op: str) -> list[dict]:
    return [r for r in daemon.writes() if r["op"] == op]


def _table(*rows: list[str], header: bool = True) -> dict[str, Any]:
    table = other("table", {"table_width": len(rows[0]), "has_column_header": header,
                            "has_row_header": False})
    table["has_children"] = True
    table["children"] = [other("table_row", {"cells": [[text(c)] if c else [] for c in row]})
                         for row in rows]
    return table


# -- (a) read_body with the ids of its blocks -----------------------------------


def test_with_ids_puts_the_id_of_every_block_before_it_at_any_depth(
    daemon: Daemon, fake: FakeNotion
) -> None:
    child = block("paragraph", "inner")
    item = block("bulleted_list_item", "item", children=[child])
    deep = block("bulleted_list_item", "deep")
    quote = block("quote", "said", children=[block("bulleted_list_item", "in", children=[deep])])
    heading = block("heading_1", "Title", is_toggleable=False)
    _put(fake, P1, [heading, item, quote])
    plain = daemon.read_ok()

    answer = daemon.read_ok(with_ids=True)

    in_quote = quote["children"][0]
    assert answer["markdown"] == (
        f"<!-- b:{heading['id']} -->\n# Title\n\n"
        f"<!-- b:{item['id']} -->\n- item\n\n  <!-- b:{child['id']} -->\n  inner\n\n"
        f"<!-- b:{quote['id']} -->\n> said\n>\n> <!-- b:{in_quote['id']} -->\n> - in\n>\n"
        f">   <!-- b:{deep['id']} -->\n>   - deep\n"
    )
    # The version is the tree's, not the markdown's.
    assert answer["body_version"] == plain["body_version"]
    assert answer["lossless"] == plain["lossless"]
    assert "<!-- b:" not in plain["markdown"]


def test_with_ids_puts_the_id_of_a_table_row_after_its_line(
    daemon: Daemon, fake: FakeNotion
) -> None:
    table = _table(["h1", "h2"], ["x", ""])
    _put(fake, P1, [table])
    head, row = table["children"]

    answer = daemon.read_ok(with_ids=True)

    assert answer["markdown"] == (
        f"<!-- b:{table['id']} -->\n| h1 | h2 | <!-- b:{head['id']} -->\n| --- | --- |\n"
        f"| x |  | <!-- b:{row['id']} -->\n"
    )
    assert answer["body_version"] == daemon.read_ok()["body_version"]


def test_with_ids_is_true_or_false(daemon: Daemon, fake: FakeNotion) -> None:
    _put(fake, P1, [block("paragraph", "p")])

    answer = daemon.call(op="read_body", page_id=P1, with_ids="yes")

    assert answer["code"] == "invalid_value" and "with_ids" in answer["error"], answer


# -- (b) one block written, its children left alone ------------------------------


@pytest.mark.parametrize(("before", "markdown", "after"), [
    (block("paragraph", "old"), "new **bold**", "new **bold**"),
    (block("heading_2", "Old", is_toggleable=False), "## New", "## New"),
    (block("to_do", "task", checked=False), "- [x] task done", "- [x] task done"),
    (block("code", "x = 1", language="python", caption=[]), "```go\ny := 2\n```",
     "```go\ny := 2\n```"),
])
def test_a_block_is_made_the_markdown(
    daemon: Daemon, fake: FakeNotion,
    before: dict, markdown: str, after: str,
) -> None:
    keep = block("paragraph", "kept")
    _put(fake, P1, [keep, before])

    answer = _update(daemon, before["id"], markdown)

    read = daemon.read_ok()
    assert read["markdown"] == f"kept\n\n{after}\n"
    assert answer == {"ok": True, "write_id": answer["write_id"],
                      "body_version": read["body_version"]}
    assert [block_id for block_id, _body in fake.block_updates()] == [before["id"]]
    assert fake.appends() == [] and fake.deletes() == []
    row = _rows(daemon, "update_block")[0]
    assert row["state"] == "done" and row["target_id"] == P1
    assert json.loads(row["before_json"]) == body_of(before)
    assert json.loads(row["after_json"]) == {"block_id": before["id"]}
    assert row["version_after"] == read["body_version"]


def body_of(one: dict) -> str:
    """The markdown read_body gives a block alone, its line break dropped."""
    from trove import body

    return body.render([one]).markdown.removesuffix("\n")


def test_a_list_item_keeps_its_children(daemon: Daemon, fake: FakeNotion) -> None:
    item = block("bulleted_list_item", "a", children=[block("bulleted_list_item", "b")])
    _put(fake, P1, [item])

    answer = _update(daemon, item["id"], "- A *changed*")

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == "- A *changed*\n\n  - b\n"
    [(block_id, sent)] = fake.block_updates()
    assert block_id == item["id"] and "children" not in sent["bulleted_list_item"]


def test_a_block_below_the_top_level_is_written(
    daemon: Daemon, fake: FakeNotion
) -> None:
    inner = block("bulleted_list_item", "b")
    _put(fake, P1, [block("bulleted_list_item", "a", children=[inner])])

    answer = _update(daemon, inner["id"], "- B")

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == "- a\n\n  - B\n"


@pytest.mark.parametrize("runs", [
    # Bold beside a bold code span, a letter after: once read as `**a****`x`**b`.
    (text("a", bold=True), text("x", bold=True, code=True), text("b")),
    (text("a", bold=True), text(" "), text("x", bold=True, code=True),
     text(":", bold=True), text("b")),
    (text("a"), text("x", bold=True, code=True), text("b", bold=True)),
    (text("a"), text("x", bold=True, code=True), text(" b")),
    # Bold punctuation inside a word.
    (text("a"), text("(", bold=True), text("b")),
])
def test_what_read_body_gives_of_a_block_is_written_back_the_same(
    daemon: Daemon, fake: FakeNotion, runs: tuple
) -> None:
    para = block("paragraph", *runs)
    _put(fake, P1, [para])
    read = daemon.read_ok()

    answer = _update(daemon, para["id"], read["markdown"].rstrip("\n"),
                     expected_body_version=read["body_version"])

    assert answer["ok"] is True, answer
    [(_, sent)] = fake.block_updates()
    def marked(rich: list[dict]) -> list[tuple[str, set[str]]]:
        return [(r["text"]["content"],
                 {k for k, on in (r.get("annotations") or {}).items() if on is True})
                for r in rich]

    assert marked(sent["paragraph"]["rich_text"]) == marked(list(runs))
    again = daemon.read_ok()
    assert (read["lossless"], again["markdown"], again["body_version"]) == (
        True, read["markdown"], read["body_version"])


def test_a_dry_run_sends_nothing(daemon: Daemon, fake: FakeNotion) -> None:
    para = block("paragraph", "old")
    _put(fake, P1, [para])

    answer = _update(daemon, para["id"], "new", dry_run=True)

    assert list(answer) == ["ok", "dry_run", "write_id", "notion_request"]
    assert answer["ok"] is True and answer["dry_run"] is True, answer
    assert answer["notion_request"]["method"] == "PATCH"
    assert answer["notion_request"]["path"] == f"/v1/blocks/{para['id']}"
    assert {"method", "path", "body"} <= set(answer["notion_request"])
    assert fake.block_updates() == []
    assert _rows(daemon, "update_block")[0]["state"] == "dry_run"


# -- (c) refused, nothing sent ---------------------------------------------------


def _mention() -> dict:
    return {"type": "mention", "mention": {"type": "user", "user": {"id": "u1"}},
            "plain_text": "@Someone", "href": None,
            "annotations": {"bold": False, "italic": False, "strikethrough": False,
                            "underline": False, "code": False, "color": "default"}}


@pytest.mark.parametrize(("target", "markdown", "says"), [
    (block("paragraph", "p"), "# heading", "type"),
    (block("paragraph", "p"), "one\n\ntwo", "one block"),
    (block("bulleted_list_item", "a"), "- a\n\n  - b", "children"),
    (block("paragraph", "p"), "", "one block"),
    (block("paragraph", "red", color="red_background"), "plain", "markdown does not carry"),
    (block("paragraph", "hi ", _mention()), "hi", "markdown does not carry"),
    (block("divider"), "---", "divider"),
    (block("heading_1", "T", is_toggleable=True), "# T", "toggle"),
    (_table(["a", "b"]), "| a | b |", "table"),
    (other("toggle", {"rich_text": [text("t")], "color": "default"}), "t", "toggle"),
])
def test_what_update_block_does_not_write_is_refused(
    daemon: Daemon, fake: FakeNotion,
    target: dict, markdown: str, says: str,
) -> None:
    _put(fake, P1, [target])

    answer = _update(daemon, target["id"], markdown)

    assert answer["code"] == "invalid_value" and says in answer["error"], answer
    assert fake.block_updates() == []
    assert _rows(daemon, "update_block")[0]["state"] == "refused"


def test_a_block_of_another_page_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "mine")])
    theirs = block("paragraph", "theirs")
    _put(fake, P2, [theirs])

    answer = _update(daemon, theirs["id"], "changed")

    assert answer["code"] == "invalid_value" and "not a block of the body" in answer["error"]
    assert fake.block_updates() == []


def test_a_body_changed_since_it_was_read_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    para = block("paragraph", "old")
    _put(fake, P1, [para])
    version = daemon.read_ok()["body_version"]
    _put(fake, P1, [para, block("paragraph", "someone else's")])

    answer = _update(daemon, para["id"], "new", expected_body_version=version)

    assert answer["code"] == "version_conflict", answer
    assert "the body has changed since it was read" in answer["error"], answer
    assert fake.block_updates() == []


def test_a_profile_without_write_on_the_collection_is_forbidden(
    daemon: Daemon, fake: FakeNotion
) -> None:
    para = block("paragraph", "old")
    _put(fake, P1, [para])

    answer = _update(daemon, para["id"], "new", profile="bystander")

    assert answer["code"] == "forbidden", answer
    assert fake.block_updates() == []


@pytest.mark.parametrize("request_", [
    {"block_id": "not an id"},
    {"markdown": 3},
    {"expected_body_version": ""},
    {"position": "end"},
])
def test_a_malformed_request_is_refused(
    daemon: Daemon, fake: FakeNotion, request_: dict
) -> None:
    para = block("paragraph", "old")
    _put(fake, P1, [para])
    asked = {"block_id": para["id"], "markdown": "new",
             "expected_body_version": daemon.read_ok()["body_version"], **request_}

    answer = daemon.call(op="update_block", profile="editor", page_id=P1, **asked)

    assert answer["code"] == "invalid_value", answer
    assert fake.block_updates() == []


def test_a_table_as_the_markdown_of_a_paragraph_is_refused_by_its_line(
    daemon: Daemon, fake: FakeNotion
) -> None:
    para = block("paragraph", "text")
    _put(fake, P1, [para])

    answer = _update(daemon, para["id"], "| a | b |\n| --- | --- |\n| 1 | 2 |")

    assert answer["code"] == "invalid_value", answer
    assert "line 1" in answer["error"] and "table" in answer["error"], answer
    assert fake.block_updates() == []


# -- (d) a row of a table, by its cells -----------------------------------------


def test_a_table_row_is_written_by_its_cells(
    daemon: Daemon, fake: FakeNotion
) -> None:
    table = _table(["h1", "h2"], ["x", "y"])
    _put(fake, P1, [table])
    row = table["children"][1]

    answer = _update(daemon, row["id"], "| **p** | a \\| b<br>c |")

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == "| h1 | h2 |\n| --- | --- |\n| **p** | a \\| b<br>c |\n"
    [(block_id, sent)] = fake.block_updates()
    assert block_id == row["id"] and set(sent) == {"table_row"}
    assert json.loads(_rows(daemon, "update_block")[0]["before_json"]) == "| x | y |"


def test_a_code_span_holding_br_is_written_back_as_read(
    daemon: Daemon, fake: FakeNotion
) -> None:
    table = other("table", {"table_width": 2, "has_column_header": False,
                            "has_row_header": False})
    table["has_children"] = True
    table["children"] = [other("table_row", {"cells": [
        [text("a<br>b", code=True)], [text("old")]]})]
    _put(fake, P1, [table])
    line = daemon.read_ok()["markdown"].splitlines()[-1]

    answer = _update(daemon, table["children"][0]["id"], line.replace("old", "new"))

    assert answer["ok"] is True, answer
    [(_, sent)] = fake.block_updates()
    first = sent["table_row"]["cells"][0]
    assert [(r["text"]["content"], (r.get("annotations") or {}).get("code"))
            for r in first] == [("a<br>b", True)]
    assert daemon.read_ok()["markdown"].splitlines()[-1] == line.replace("old", "new")


def test_a_cell_of_code_with_a_backslash_before_a_pipe_is_written_back_as_read(
    daemon: Daemon, fake: FakeNotion
) -> None:
    table = _table(["", ""], header=False)
    row = table["children"][0]
    row["table_row"]["cells"] = [[text("a\\|b", code=True)], [text("c\\|d \\")]]
    _put(fake, P1, [table])
    before = daemon.read_ok()
    line = before["markdown"].splitlines()[-1]

    done = _update(daemon, row["id"], "| new | new |")
    back = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    again = _update(daemon, row["id"], line)

    assert back["ok"] is True, back
    assert again["ok"] is True, again
    first, second = fake.block_updates()[-1][1]["table_row"]["cells"]
    assert [r["text"]["content"] for r in first] == ["a\\|b"]
    assert [r["text"]["content"] for r in second] == ["c\\|d \\"]
    assert daemon.read_ok()["body_version"] == before["body_version"]


def test_an_empty_cell_is_written_empty(daemon: Daemon, fake: FakeNotion) -> None:
    table = _table(["a", "b"], header=False)
    _put(fake, P1, [table])

    answer = _update(daemon, table["children"][0]["id"], "| | z |")

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == "|  |  |\n| --- | --- |\n|  | z |\n"


@pytest.mark.parametrize(("markdown", "says"), [
    ("| p |", "2 cells"),
    ("| p | q | r |", "2 cells"),
    ("p | q", "one line"),
    ("| p | q |\n| r | s |", "one line"),
    ("| # p | - q |", None),
])
def test_a_row_of_another_width_or_shape_is_refused(
    daemon: Daemon, fake: FakeNotion, markdown: str, says: str | None
) -> None:
    table = _table(["h1", "h2"], ["x", "y"])
    _put(fake, P1, [table])

    answer = _update(daemon, table["children"][1]["id"], markdown)

    if says is None:  # a sign that starts a block is text inside a cell
        assert answer["ok"] is True, answer
        assert daemon.read_ok()["markdown"].endswith("| \\# p | \\- q |\n")
        return
    assert answer["code"] == "invalid_value" and says in answer["error"], answer
    assert fake.block_updates() == []


def test_a_row_whose_cell_markdown_does_not_carry_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    table = _table(["h1", "h2"])
    table["children"].append(other("table_row", {"cells": [[text("c", color="red")],
                                                           [text("d")]]}))
    _put(fake, P1, [table])

    answer = _update(daemon, table["children"][1]["id"], "| c | d |")

    assert answer["code"] == "invalid_value" and "markdown does not carry" in answer["error"]
    assert fake.block_updates() == []


def _runs(count: int) -> list[dict[str, Any]]:
    """A cell of `count` texts, bold and plain in turn."""
    return [text(f"t{i}", bold=bool(i % 2)) for i in range(count)]


def _row_of(*cells: list[dict[str, Any]]) -> dict[str, Any]:
    table = _table([""] * len(cells), header=False)
    table["children"][0]["table_row"]["cells"] = list(cells)
    return table


@pytest.mark.parametrize("cells", [
    pytest.param([_runs(101), [text("b")]], id="101 texts in a cell"),
    pytest.param([[text("\u5b57" * 90_000)], [text("\u5b57" * 90_000)]], id="more than 500 KB"),
])
def test_a_row_of_more_text_than_one_write_carries_is_not_written_over(
    daemon: Daemon, fake: FakeNotion, cells: list[list[dict[str, Any]]]
) -> None:
    """A person's row may hold more than a write does: its revert would be refused."""
    table = _row_of(*cells)
    _put(fake, P1, [table])

    answer = _update(daemon, table["children"][0]["id"], "| new | new |")

    assert answer["code"] == "invalid_value", str(answer)[:600]
    assert "more text in one block than one write carries" in answer["error"]
    assert fake.block_updates() == []


def test_a_row_of_as_many_texts_as_one_write_carries_is_written_and_put_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The bound of 100 texts is that of a cell, not of the row."""
    table = _row_of(_runs(100), _runs(100))
    _put(fake, P1, [table])
    before = daemon.read_ok()["body_version"]

    done = _update(daemon, table["children"][0]["id"], "| new | new |")
    back = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert back["ok"] is True, str(back)[:600]
    assert daemon.read_ok()["body_version"] == before


# -- (e) revert -------------------------------------------------------------------


def test_the_revert_of_an_update_puts_the_text_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    item = block("bulleted_list_item", "old *text*", children=[block("paragraph", "under")])
    _put(fake, P1, [block("paragraph", "first"), item])
    before = daemon.read_ok()
    done = _update(daemon, item["id"], "- new")

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    after = daemon.read_ok()
    assert after["markdown"] == before["markdown"]
    assert after["body_version"] == before["body_version"] == answer["body_version"]
    assert [block_id for block_id, _ in fake.block_updates()] == [item["id"], item["id"]]
    revert = _rows(daemon, "revert")[0]
    assert revert["reverts"] == done["write_id"] and revert["state"] == "done"
    # And the revert of the revert writes the update again.
    again = daemon.call(op="revert", profile="editor", write_id=revert["id"])
    assert again["ok"] is True, again
    assert "- new" in daemon.read_ok()["markdown"]


def test_the_revert_of_an_update_on_a_body_changed_since_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    para = block("paragraph", "old")
    _put(fake, P1, [para])
    done = _update(daemon, para["id"], "new")
    appended = daemon.call(op="append_body", profile="editor", page_id=P1, markdown="more",
                           expected_body_version=daemon.read_ok()["body_version"])
    assert appended["ok"] is True, appended

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["code"] == "version_conflict", answer
    assert len(fake.block_updates()) == 1


# -- (h) a lost answer ------------------------------------------------------------


def test_a_lost_answer_whose_update_landed_is_done(
    daemon: Daemon, fake: FakeNotion
) -> None:
    para = block("paragraph", "old")
    _put(fake, P1, [para])
    fake.fail(rf"^/v1/blocks/{para['id']}$", 502, 1, method="PATCH", applied=True)

    answer = _update(daemon, para["id"], "new")

    assert answer["ok"] is True, answer
    assert len(fake.block_updates()) == 1  # not sent again
    assert daemon.read_ok()["markdown"] == "new\n"
    assert _rows(daemon, "update_block")[0]["state"] == "done"


@pytest.mark.parametrize(("kind", "held", "markdown", "readable"), [
    ("paragraph", "old", "new", True),
    ("paragraph", "old", "new", False),
    ("to_do", "x", "- [x] x", True),  # the text is the same, the tick is not there
])
def test_a_lost_answer_not_seen_landed_is_unknown(
    daemon: Daemon, fake: FakeNotion, kind: str, held: str, markdown: str, readable: bool
) -> None:
    target = block(kind, held)
    _put(fake, P1, [target])
    fake.fail(rf"^/v1/blocks/{target['id']}$", 502, 1, method="PATCH")
    if not readable:
        fake.fail(rf"^/v1/blocks/{target['id']}$", 404, 1, method="GET")

    answer = _update(daemon, target["id"], markdown)

    assert answer["code"] == "outcome_unknown", answer
    assert len(fake.block_updates()) == 1
    row = _rows(daemon, "update_block")[0]
    assert row["state"] == "unknown"
    refused = daemon.call(op="revert", profile="editor", write_id=row["id"])
    assert refused["code"] == "invalid_value" and "unknown" in refused["error"], refused


def test_a_refused_update_is_failed_and_not_sent_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    para = block("paragraph", "old")
    _put(fake, P1, [para])
    fake.fail(rf"^/v1/blocks/{para['id']}$", 400, 1, method="PATCH", code="validation_error")

    answer = _update(daemon, para["id"], "new")

    assert answer["code"] == "notion_error" and "HTTP 400" in answer["error"], answer
    assert len(fake.block_updates()) == 1
    (row,) = _rows(daemon, "update_block")
    assert row["state"] == "failed"
    assert row["version_after"] is None  # it left none: the body is as it was before it


# -- (i) the version holds what any block holds -----------------------------------


def _edited(fake: FakeNotion, parent: str, blocks: list[dict], at: int,
            **payload: Any) -> None:
    """The blocks under `parent` again, block `at` with the fields of its own
    content `payload` changed, as an edit in Notion leaves them."""
    target = blocks[at]
    kind = target["type"]
    blocks[at] = {**target, kind: {**target[kind], **payload}}
    _put(fake, parent, blocks)


def test_two_updates_of_a_table_row_at_one_version_are_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The second update read at the version before the first is refused, and
    the revert of the first does not write over the second."""
    table = _table(["h1", "h2"], ["x", "y"])
    _put(fake, P1, [table])
    row = table["children"][1]
    before = daemon.read_ok()["body_version"]

    first = _update(daemon, row["id"], "| a | b |", expected_body_version=before)
    assert first["ok"] is True, first
    assert first["body_version"] != before
    second = _update(daemon, row["id"], "| c | d |", expected_body_version=before)

    assert second["code"] == "version_conflict", second
    third = _update(daemon, row["id"], "| c | d |", expected_body_version=first["body_version"])
    assert third["ok"] is True, third
    reverted = daemon.call(op="revert", profile="editor", write_id=first["write_id"])
    assert reverted["code"] == "version_conflict", reverted
    assert daemon.read_ok()["markdown"].endswith("| c | d |\n")
    assert len(fake.block_updates()) == 2


def test_two_updates_of_a_paragraph_with_children_at_one_version_are_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    para = block("paragraph", "old", children=[block("paragraph", "under")])
    _put(fake, P1, [para])
    before = daemon.read_ok()["body_version"]

    first = _update(daemon, para["id"], "new", expected_body_version=before)
    assert first["ok"] is True, first
    second = _update(daemon, para["id"], "newer", expected_body_version=before)

    assert second["code"] == "version_conflict", second
    reverted_first_then_second = _update(daemon, para["id"], "newer",
                                         expected_body_version=first["body_version"])
    assert reverted_first_then_second["ok"] is True, reverted_first_then_second
    reverted = daemon.call(op="revert", profile="editor", write_id=first["write_id"])
    assert reverted["code"] == "version_conflict", reverted


@pytest.mark.parametrize("make", [
    lambda: other("toggle", {"rich_text": [text("t")], "color": "default"}),
    lambda: other("callout", {"rich_text": [text("t")], "color": "default",
                              "icon": {"type": "emoji", "emoji": "💡"}}),
    lambda: block("paragraph", "t"),
    lambda: block("heading_2", "t", is_toggleable=True),
], ids=["toggle", "callout", "paragraph", "toggle heading"])
def test_an_edit_of_the_text_of_a_block_with_children_moves_the_version(
    daemon: Daemon, fake: FakeNotion, make: Any
) -> None:
    parent = make()
    parent["has_children"] = True
    blocks = [parent]
    _put(fake, P1, blocks)
    _put(fake, parent["id"], [block("paragraph", "under")])
    before = daemon.read_ok()["body_version"]

    _edited(fake, P1, blocks, 0, rich_text=[text("t2")])

    assert daemon.read_ok()["body_version"] != before


def test_an_edit_of_the_icon_or_colour_of_a_callout_moves_the_version(
    daemon: Daemon, fake: FakeNotion
) -> None:
    blocks = [other("callout", {"rich_text": [text("t")], "color": "default",
                                "icon": {"type": "emoji", "emoji": "💡"}})]
    _put(fake, P1, blocks)
    versions = {daemon.read_ok()["body_version"]}

    _edited(fake, P1, blocks, 0, icon={"type": "emoji", "emoji": "🔥"})
    versions.add(daemon.read_ok()["body_version"])
    _edited(fake, P1, blocks, 0, color="red_background")
    versions.add(daemon.read_ok()["body_version"])

    assert len(versions) == 3


def test_a_file_signed_anew_is_the_same_version_and_its_caption_is_not(
    daemon: Daemon, fake: FakeNotion
) -> None:
    blocks = [hosted("image", "aaa"), other("image", {
        "type": "external", "external": {"url": "https://example.com/1.png"}, "caption": []})]
    _put(fake, P1, blocks)
    before = daemon.read_ok()["body_version"]

    _edited(fake, P1, blocks, 0, file={"url": _SIGNED.format("bbb"),
                                       "expiry_time": "2026-01-01T02:00:00.000Z"})
    assert daemon.read_ok()["body_version"] == before
    _edited(fake, P1, blocks, 0, caption=[text("A chart")])
    captioned = daemon.read_ok()["body_version"]
    assert captioned != before
    _edited(fake, P1, blocks, 1, external={"url": "https://example.com/2.png"})
    assert daemon.read_ok()["body_version"] != captioned


@pytest.mark.parametrize(("old", "new"), [
    ({"type": "mention", "mention": {"type": "user", "user": {"id": "u1"}}},
     {"type": "mention", "mention": {"type": "user", "user": {"id": "u2"}}}),
    ({"type": "equation", "equation": {"expression": "x^2"}},
     {"type": "equation", "equation": {"expression": "y^2"}}),
], ids=["mention", "equation"])
def test_another_target_of_a_mention_or_equation_of_the_same_text_moves_the_version(
    daemon: Daemon, fake: FakeNotion, old: dict, new: dict
) -> None:
    """A run read as the same text: the mention or equation behind it moves
    the version all the same."""
    marks = {"bold": False, "italic": False, "strikethrough": False, "underline": False,
             "code": False, "color": "default"}

    def run(payload: dict) -> dict:
        return {**payload, "plain_text": "@Same", "href": None, "annotations": marks}

    blocks = [block("paragraph", "hi ", run(old))]
    _put(fake, P1, blocks)
    before = daemon.read_ok()

    _edited(fake, P1, blocks, 0, rich_text=[text("hi "), run(new)])

    after = daemon.read_ok()
    assert after["markdown"] == before["markdown"]
    assert after["body_version"] != before["body_version"]
