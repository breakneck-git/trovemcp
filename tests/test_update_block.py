"""`read_body` with the ids of its blocks, and `update_block`: one block of a
page's body made the given markdown by `PATCH /v1/blocks/{id}`, against the
`body_version` the caller read, its children left alone. Notion is the fake on
127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fake_notion import FakeNotion
from test_body import block, other, text
from test_read_body import _put
from test_write_daemon import (  # noqa: F401 - fixtures
    P1,
    P2,
    Daemon,
    daemon,
    fake,
    short_dir,
)


def _read(daemon: Daemon, **extra: object) -> dict:  # noqa: F811
    answer = daemon.call(op="read_body", page_id=P1, **extra)
    assert answer["ok"] is True, answer
    return answer


def _update(daemon: Daemon, block_id: str, markdown: str,  # noqa: F811
            **extra: object) -> dict:
    if "expected_body_version" not in extra:
        extra["expected_body_version"] = _read(daemon)["body_version"]
    extra.setdefault("profile", "editor")
    return daemon.call(op="update_block", page_id=P1, block_id=block_id, markdown=markdown,
                       **extra)


def _rows(daemon: Daemon, op: str) -> list[dict]:  # noqa: F811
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
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    child = block("paragraph", "inner")
    item = block("bulleted_list_item", "item", children=[child])
    deep = block("bulleted_list_item", "deep")
    quote = block("quote", "said", children=[block("bulleted_list_item", "in", children=[deep])])
    heading = block("heading_1", "Title", is_toggleable=False)
    _put(fake, P1, [heading, item, quote])
    plain = _read(daemon)

    answer = _read(daemon, with_ids=True)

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
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    table = _table(["h1", "h2"], ["x", ""])
    _put(fake, P1, [table])
    head, row = table["children"]

    answer = _read(daemon, with_ids=True)

    assert answer["markdown"] == (
        f"<!-- b:{table['id']} -->\n| h1 | h2 | <!-- b:{head['id']} -->\n| --- | --- |\n"
        f"| x |  | <!-- b:{row['id']} -->\n"
    )
    assert answer["body_version"] == _read(daemon)["body_version"]


def test_with_ids_is_true_or_false(daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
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
    daemon: Daemon, fake: FakeNotion,  # noqa: F811
    before: dict, markdown: str, after: str,
) -> None:
    keep = block("paragraph", "kept")
    _put(fake, P1, [keep, before])

    answer = _update(daemon, before["id"], markdown)

    read = _read(daemon)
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


def test_a_list_item_keeps_its_children(daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    item = block("bulleted_list_item", "a", children=[block("bulleted_list_item", "b")])
    _put(fake, P1, [item])

    answer = _update(daemon, item["id"], "- A *changed*")

    assert answer["ok"] is True, answer
    assert _read(daemon)["markdown"] == "- A *changed*\n\n  - b\n"
    [(block_id, sent)] = fake.block_updates()
    assert block_id == item["id"] and "children" not in sent["bulleted_list_item"]


def test_a_block_below_the_top_level_is_written(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    inner = block("bulleted_list_item", "b")
    _put(fake, P1, [block("bulleted_list_item", "a", children=[inner])])

    answer = _update(daemon, inner["id"], "- B")

    assert answer["ok"] is True, answer
    assert _read(daemon)["markdown"] == "- a\n\n  - B\n"


def test_a_dry_run_sends_nothing(daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    para = block("paragraph", "old")
    _put(fake, P1, [para])

    answer = _update(daemon, para["id"], "new", dry_run=True)

    assert answer["ok"] is True and answer["dry_run"] is True, answer
    assert answer["notion_request"]["method"] == "PATCH"
    assert answer["notion_request"]["path"] == f"/v1/blocks/{para['id']}"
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
    daemon: Daemon, fake: FakeNotion,  # noqa: F811
    target: dict, markdown: str, says: str,
) -> None:
    _put(fake, P1, [target])

    answer = _update(daemon, target["id"], markdown)

    assert answer["code"] == "invalid_value" and says in answer["error"], answer
    assert fake.block_updates() == []
    assert _rows(daemon, "update_block")[0]["state"] == "refused"


def test_a_block_of_another_page_is_refused(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _put(fake, P1, [block("paragraph", "mine")])
    theirs = block("paragraph", "theirs")
    _put(fake, P2, [theirs])

    answer = _update(daemon, theirs["id"], "changed")

    assert answer["code"] == "invalid_value" and "not a block of the body" in answer["error"]
    assert fake.block_updates() == []


def test_a_body_changed_since_it_was_read_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    para = block("paragraph", "old")
    _put(fake, P1, [para])
    version = _read(daemon)["body_version"]
    _put(fake, P1, [para, block("paragraph", "someone else's")])

    answer = _update(daemon, para["id"], "new", expected_body_version=version)

    assert answer["code"] == "version_conflict", answer
    assert fake.block_updates() == []


def test_a_profile_without_write_on_the_collection_is_forbidden(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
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
    daemon: Daemon, fake: FakeNotion, request_: dict  # noqa: F811
) -> None:
    para = block("paragraph", "old")
    _put(fake, P1, [para])
    asked = {"block_id": para["id"], "markdown": "new",
             "expected_body_version": _read(daemon)["body_version"], **request_}

    answer = daemon.call(op="update_block", profile="editor", page_id=P1, **asked)

    assert answer["code"] == "invalid_value", answer
    assert fake.block_updates() == []


# -- (d) a row of a table, by its cells -----------------------------------------


def test_a_table_row_is_written_by_its_cells(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    table = _table(["h1", "h2"], ["x", "y"])
    _put(fake, P1, [table])
    row = table["children"][1]

    answer = _update(daemon, row["id"], "| **p** | a \\| b<br>c |")

    assert answer["ok"] is True, answer
    assert _read(daemon)["markdown"] == "| h1 | h2 |\n| --- | --- |\n| **p** | a \\| b<br>c |\n"
    [(block_id, sent)] = fake.block_updates()
    assert block_id == row["id"] and set(sent) == {"table_row"}
    assert json.loads(_rows(daemon, "update_block")[0]["before_json"]) == "| x | y |"


def test_an_empty_cell_is_written_empty(daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    table = _table(["a", "b"], header=False)
    _put(fake, P1, [table])

    answer = _update(daemon, table["children"][0]["id"], "| | z |")

    assert answer["ok"] is True, answer
    assert _read(daemon)["markdown"] == "|  |  |\n| --- | --- |\n|  | z |\n"


@pytest.mark.parametrize(("markdown", "says"), [
    ("| p |", "2 cells"),
    ("| p | q | r |", "2 cells"),
    ("p | q", "one line"),
    ("| p | q |\n| r | s |", "one line"),
    ("| # p | - q |", None),
])
def test_a_row_of_another_width_or_shape_is_refused(
    daemon: Daemon, fake: FakeNotion, markdown: str, says: str | None  # noqa: F811
) -> None:
    table = _table(["h1", "h2"], ["x", "y"])
    _put(fake, P1, [table])

    answer = _update(daemon, table["children"][1]["id"], markdown)

    if says is None:  # a sign that starts a block is text inside a cell
        assert answer["ok"] is True, answer
        assert _read(daemon)["markdown"].endswith("| \\# p | \\- q |\n")
        return
    assert answer["code"] == "invalid_value" and says in answer["error"], answer
    assert fake.block_updates() == []


def test_a_row_whose_cell_markdown_does_not_carry_is_refused(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    table = _table(["h1", "h2"])
    table["children"].append(other("table_row", {"cells": [[text("c", color="red")],
                                                           [text("d")]]}))
    _put(fake, P1, [table])

    answer = _update(daemon, table["children"][1]["id"], "| c | d |")

    assert answer["code"] == "invalid_value" and "markdown does not carry" in answer["error"]
    assert fake.block_updates() == []


# -- (e) revert -------------------------------------------------------------------


def test_the_revert_of_an_update_puts_the_text_back(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    item = block("bulleted_list_item", "old *text*", children=[block("paragraph", "under")])
    _put(fake, P1, [block("paragraph", "first"), item])
    before = _read(daemon)
    done = _update(daemon, item["id"], "- new")

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    after = _read(daemon)
    assert after["markdown"] == before["markdown"]
    assert after["body_version"] == before["body_version"] == answer["body_version"]
    assert [block_id for block_id, _ in fake.block_updates()] == [item["id"], item["id"]]
    revert = _rows(daemon, "revert")[0]
    assert revert["reverts"] == done["write_id"] and revert["state"] == "done"
    # And the revert of the revert writes the update again.
    again = daemon.call(op="revert", profile="editor", write_id=revert["id"])
    assert again["ok"] is True, again
    assert "- new" in _read(daemon)["markdown"]


def test_the_revert_of_an_update_on_a_body_changed_since_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    para = block("paragraph", "old")
    _put(fake, P1, [para])
    done = _update(daemon, para["id"], "new")
    appended = daemon.call(op="append_body", profile="editor", page_id=P1, markdown="more",
                           expected_body_version=_read(daemon)["body_version"])
    assert appended["ok"] is True, appended

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["code"] == "version_conflict", answer
    assert len(fake.block_updates()) == 1


# -- (h) a lost answer ------------------------------------------------------------


def test_a_lost_answer_whose_update_landed_is_done(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    para = block("paragraph", "old")
    _put(fake, P1, [para])
    fake.fail(rf"^/v1/blocks/{para['id']}$", 502, 1, method="PATCH", applied=True)

    answer = _update(daemon, para["id"], "new")

    assert answer["ok"] is True, answer
    assert len(fake.block_updates()) == 1  # not sent again
    assert _read(daemon)["markdown"] == "new\n"
    assert _rows(daemon, "update_block")[0]["state"] == "done"


@pytest.mark.parametrize("readable", [True, False])
def test_a_lost_answer_not_seen_landed_is_unknown(
    daemon: Daemon, fake: FakeNotion, readable: bool  # noqa: F811
) -> None:
    para = block("paragraph", "old")
    _put(fake, P1, [para])
    fake.fail(rf"^/v1/blocks/{para['id']}$", 502, 1, method="PATCH")
    if not readable:
        fake.fail(rf"^/v1/blocks/{para['id']}$", 404, 1, method="GET")

    answer = _update(daemon, para["id"], "new")

    assert answer["code"] == "outcome_unknown", answer
    assert len(fake.block_updates()) == 1
    row = _rows(daemon, "update_block")[0]
    assert row["state"] == "unknown"
    refused = daemon.call(op="revert", profile="editor", write_id=row["id"])
    assert refused["code"] == "invalid_value" and "unknown" in refused["error"], refused


def test_a_refused_update_is_failed_and_not_sent_again(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    para = block("paragraph", "old")
    _put(fake, P1, [para])
    fake.fail(rf"^/v1/blocks/{para['id']}$", 400, 1, method="PATCH", code="validation_error")

    answer = _update(daemon, para["id"], "new")

    assert answer["code"] == "notion_error" and "HTTP 400" in answer["error"], answer
    assert len(fake.block_updates()) == 1
    assert _rows(daemon, "update_block")[0]["state"] == "failed"
