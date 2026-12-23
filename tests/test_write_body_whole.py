"""Text given to a write of a body is written whole or refused with its cause, never
dropped with an ok: lists and quotes at any depth, links of any scheme, by every
tool that takes markdown; and what markdown does not carry of a list, its start and
its format, is not erased. Notion is the fake on 127.0.0.1; every id and text is
invented.
"""

from __future__ import annotations

import json

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import _append
from test_body import block, text
from test_read_body import _put
from test_replace_body import _replace
from test_update_block import _update
from test_write_create import create

from trove import body, write_protocol
from trove.body import RENDER_REV

UNSAFE = ("file:///srv/plan", "javascript:alert(1)", "data:text/html,x", "VBScript:x")
# The levels of blocks a page of Notion holds, as the refusal names them.
DEEPEST = 39


def items(depth: int) -> str:
    """A list `depth` levels deep, as read_body gives it."""
    return "\n".join("  " * n + f"- D{n + 1}\n" for n in range(depth))


def item_blocks(depth: int) -> list[dict]:
    inner: list[dict] | None = None
    for n in range(depth, 0, -1):
        inner = [block("bulleted_list_item", f"D{n}", children=inner)]
    return inner or []


def quotes(depth: int) -> str:
    """Quotes `depth` deep, each with its words, as read_body gives them."""
    return "".join("> " * n + f"Q{n}\n" + ("> " * (n + 1)).rstrip()[:-1].rstrip() + "\n"
                   for n in range(1, depth)) + "> " * depth + f"Q{depth}\n"


def quote_blocks(depth: int) -> list[dict]:
    inner: list[dict] | None = None
    for n in range(depth, 0, -1):
        inner = [block("quote", f"Q{n}", children=inner)]
    return inner or []


DEEP = [pytest.param(items, item_blocks, 12, id="list-12"),
        pytest.param(items, item_blocks, DEEPEST, id="list-39"),
        pytest.param(quotes, quote_blocks, 20, id="quote-20"),
        pytest.param(quotes, quote_blocks, DEEPEST, id="quote-39")]


# -- depth ----------------------------------------------------------------------


@pytest.mark.parametrize(("markdown", "blocks", "depth"), DEEP)
def test_append_body_writes_text_as_deep_as_notion_holds(
    daemon: Daemon, fake: FakeNotion, markdown, blocks, depth: int
) -> None:
    answer = _append(daemon, markdown(depth))

    assert answer["ok"] is True and answer["written"] == depth, answer
    read = daemon.read_ok()
    assert (read["markdown"], read["lossless"]) == (markdown(depth), True)


@pytest.mark.parametrize(("markdown", "blocks", "depth"), [*DEEP[::2], pytest.param(
    items, item_blocks, 25, id="list-25")])
def test_replace_body_and_its_revert_keep_nested_text(
    daemon: Daemon, fake: FakeNotion, markdown, blocks, depth: int
) -> None:
    _put(fake, P1, blocks(depth))
    read = daemon.read_ok()
    assert (read["markdown"], read["lossless"]) == (markdown(depth), True)

    same = _replace(daemon, read["markdown"])

    assert same["ok"] is True, same
    assert daemon.read_ok()["body_version"] == read["body_version"]
    gone = _replace(daemon, "short")
    back = daemon.revert(gone["write_id"])
    assert back["ok"] is True, back
    assert daemon.read_ok()["body_version"] == read["body_version"]


@pytest.mark.parametrize("markdown", [
    pytest.param(items(DEEPEST + 1), id="list"),
    pytest.param(quotes(DEEPEST + 1), id="quote"),
    # Any block is a level, not a list item or a quote alone.
    *(pytest.param(items(DEEPEST) + "\n" + "".join(
        "  " * DEEPEST + line + "\n" for line in under.split("\n")), id=under.split("\n")[0])
      for under in ("under", "```python\nx = 1\n```", "---", "### low", "- [ ] do",
                    "<empty-block/>")),
    pytest.param(quotes(DEEPEST) + (">" + " >" * (DEEPEST - 1)) + "\n" + "> " * DEEPEST
                 + "under\n", id="paragraph-in-a-quote"),
    pytest.param(items(800), id="list-800"),
    pytest.param("> " * 1200 + "deep", id="quote-1200"),
    pytest.param("above\n\n" + "- " * 3000 + "deep", id="list-of-a-line-3000"),
])
def test_text_deeper_than_a_write_takes_is_refused_before_any_request(
    daemon: Daemon, fake: FakeNotion, markdown: str
) -> None:
    kept = block("paragraph", "kept")
    _put(fake, P1, [kept])
    version = daemon.read_ok()["body_version"]
    daemon.mark = len(fake.requests)

    answers = [_append(daemon, markdown, expected_body_version=version),
               _replace(daemon, markdown, expected_body_version=version),
               _update(daemon, kept["id"], markdown, expected_body_version=version),
               create(daemon, properties={"Name": "Deep"}, body=markdown)]

    for answer in answers:
        assert answer["ok"] is False and answer["code"] == "invalid_value", answer
        assert f"nested deeper than {DEEPEST} levels" in answer["error"], answer
        assert "body line " in answer["error"], answer
    assert daemon.sent() == []


def test_a_replace_by_the_deepest_text_brings_it_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, item_blocks(DEEPEST))
    gone = _replace(daemon, "short")
    assert gone["ok"] is True, gone

    back = daemon.revert(gone["write_id"])

    assert back["ok"] is True, back
    assert daemon.read_ok()["markdown"] == items(DEEPEST)


def test_the_deepest_block_is_updated_where_it_stands(daemon: Daemon, fake: FakeNotion) -> None:
    """The markdown is one block with no level under it: the depth of its place
    is not its own."""
    tree = item_blocks(DEEPEST)
    _put(fake, P1, tree)
    last = tree[0]
    while last.get("children"):
        last = last["children"][0]

    answer = _update(daemon, last["id"], "- new")

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == items(DEEPEST).replace(f"D{DEEPEST}", "new")


def test_a_body_deeper_than_a_write_takes_is_not_lossless(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, item_blocks(DEEPEST + 1))
    read = daemon.read_ok()
    assert (read["markdown"], read["lossless"]) == (items(DEEPEST + 1), False)

    answer = _replace(daemon, "short")

    assert answer["code"] == "invalid_value", answer
    assert daemon.sent() == []


# -- links ----------------------------------------------------------------------


@pytest.mark.parametrize("url", UNSAFE)
def test_a_link_of_a_scheme_not_written_is_refused_by_every_tool_and_named(
    daemon: Daemon, fake: FakeNotion, url: str
) -> None:
    kept = block("paragraph", "kept")
    _put(fake, P1, [kept])
    version = daemon.read_ok()["body_version"]
    daemon.mark = len(fake.requests)
    markdown = f"see [plan]({url})"

    answers = [_append(daemon, markdown, expected_body_version=version),
               _replace(daemon, markdown, expected_body_version=version),
               _update(daemon, kept["id"], markdown, expected_body_version=version),
               create(daemon, properties={"Name": "Linked"}, body=markdown)]

    for answer in answers:
        assert answer["ok"] is False and answer["code"] == "invalid_value", answer
        assert f"a link to {url!r}" in answer["error"], answer
    assert daemon.sent() == []


def test_a_body_with_a_link_not_written_is_not_lossless_and_not_replaced(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "see ", text("plan", href=UNSAFE[0]))])
    read = daemon.read_ok()
    assert (read["markdown"], read["lossless"]) == (f"see [plan]({UNSAFE[0]})\n", False)

    answer = _replace(daemon, "new")

    assert answer["code"] == "invalid_value", answer
    assert daemon.sent() == []


@pytest.mark.parametrize("held", ["link", "depth"])
def test_a_kept_copy_marked_lossless_before_does_not_let_a_write_through(
    daemon: Daemon, fake: FakeNotion, held: str
) -> None:
    """The sync's copy was rendered by a version that called such a body lossless:
    a write goes by the body as Notion has it now, not by that mark."""
    linked = block("paragraph", "see ", text("plan", href=UNSAFE[0]))
    _put(fake, P1, [linked] if held == "link" else item_blocks(DEEPEST + 1))
    read = daemon.read_ok()
    with daemon.conn:
        daemon.conn.execute(
            "INSERT INTO bodies(page_id, markdown, body_version, lossless, render_rev, "
            "page_edited_at, synced_at) SELECT id, ?, ?, 1, ?, last_edited_time, ? "
            "FROM pages WHERE id = ?",
            (read["markdown"], read["body_version"], RENDER_REV, "2026-01-01T00:00:00.000Z", P1))
    version = read["body_version"]
    daemon.mark = len(fake.requests)

    answers = [_replace(daemon, "new", expected_body_version=version)]
    if held == "link":
        answers.append(_update(daemon, linked["id"], "new", expected_body_version=version))

    for answer in answers:
        assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert daemon.sent() == []


@pytest.mark.parametrize("op", ["replace_body", "update_block"])
def test_a_revert_to_a_body_with_a_link_not_written_is_refused(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    """A row an earlier version kept as one its revert writes back: the link
    would come back as text."""
    old = block("paragraph", "old")
    _put(fake, P1, [old])
    done = _replace(daemon, "new") if op == "replace_body" else _update(daemon, old["id"], "new")
    assert done["ok"] is True, done
    with daemon.conn:
        (before,) = daemon.conn.execute("SELECT before_json FROM writes WHERE id = ?",
                                        (done["write_id"],)).fetchone()
        assert "old" in before
        daemon.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?",
                            (before.replace("old", f"[old]({UNSAFE[0]})"), done["write_id"]))
    daemon.mark = len(fake.requests)

    back = daemon.revert(done["write_id"])

    assert back["ok"] is False and UNSAFE[0] in back["error"], back
    # Where the text is that the revert does not write.
    assert f"'before' of write {done['write_id']}" in back["error"], back
    assert daemon.sent() == []


def test_a_revert_refused_for_the_block_as_it_is_now_says_nothing_of_the_text_before(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The block holds what markdown does not carry: another text would not help."""
    old = block("paragraph", "old")
    _put(fake, P1, [old])
    done = _update(daemon, old["id"], "new")
    fake._children[P1][0]["paragraph"]["rich_text"] = [text("new", href=UNSAFE[0])]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET version_after = ? WHERE id = ?",
                            (daemon.read_ok()["body_version"], done["write_id"]))
    daemon.mark = len(fake.requests)

    back = daemon.revert(done["write_id"])

    assert back["code"] == "invalid_value" and "edit it in Notion" in back["error"], back
    assert "'before' of write" not in back["error"], back
    assert daemon.sent() == []


@pytest.mark.parametrize("code", ["body_too_large", "version_conflict"])
def test_a_revert_refused_by_another_code_says_nothing_of_the_text_before(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    old = block("paragraph", "old")
    _put(fake, P1, [old])
    done = _update(daemon, old["id"], "new")
    if code == "body_too_large":
        monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", 0.1)
    else:
        fake._children[P1].append(block("paragraph", "theirs"))
    daemon.mark = len(fake.requests)

    back = daemon.revert(done["write_id"])

    assert back["ok"] is False and back["code"] == code, back
    assert "'before' of write" not in back["error"], back
    assert daemon.sent() == []


@pytest.mark.parametrize("url", UNSAFE)
def test_a_comment_with_a_link_not_written_is_refused(
    daemon: Daemon, fake: FakeNotion, url: str
) -> None:
    answer = daemon.call(op="add_comment", profile="editor", page_id=P1,
                         text=f"see [plan]({url})")

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert f"a link to {url!r}" in answer["error"], answer
    assert daemon.sent() == []


# -- the start and the format of a numbered list -------------------------------

# As Notion gives them, on the first item of a list alone; it takes neither in a write.
COUNTED = [pytest.param({"list_start_index": 5}, id="from-5"),
           pytest.param({"list_start_index": 0}, id="from-0"),
           pytest.param({"list_format": "letters"}, id="letters"),
           pytest.param({"list_format": "roman"}, id="roman")]


def numbered(first: dict, *, nested: bool = False) -> list[dict]:
    made = [block("numbered_list_item", "five", **first), block("numbered_list_item", "six")]
    return [block("bulleted_list_item", "top", children=made)] if nested else made


@pytest.mark.parametrize("nested", [False, True], ids=["top", "nested"])
@pytest.mark.parametrize("first", COUNTED)
def test_a_list_counted_otherwise_is_not_lossless_and_not_erased(
    daemon: Daemon, fake: FakeNotion, first: dict, nested: bool
) -> None:
    _put(fake, P1, numbered(first, nested=nested))
    read = daemon.read_ok()
    assert read["lossless"] is False, read
    asked = {"expected_body_version": read["body_version"]}

    answers = [_replace(daemon, read["markdown"], **asked),
               _replace(daemon, "new", dry_run=True, **asked),
               daemon.call(op="apply_template_destructive", profile="editor", page_id=P1,
                           template="default", **asked)]

    for answer in answers:
        assert answer["ok"] is False and answer["code"] == "invalid_value", answer
        assert "a numbered list that starts elsewhere than 1" in answer["error"], answer
    assert daemon.sent() == []


def test_a_list_from_1_in_numbers_is_lossless_and_replaced(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [
        block("numbered_list_item", "a", list_start_index=1, list_format="numbers"),
        block("numbered_list_item", "b", list_start_index=None, list_format=None)])
    read = daemon.read_ok()

    assert read["lossless"] is True, read
    assert _replace(daemon, read["markdown"])["ok"] is True


@pytest.mark.parametrize("first", COUNTED)
def test_writes_that_leave_the_list_go_on_a_page_that_holds_one(
    daemon: Daemon, fake: FakeNotion, first: dict
) -> None:
    items_ = numbered(first)
    _put(fake, P1, [*items_, block("paragraph", "last")])

    updated = _update(daemon, items_[0]["id"], "1. edited")
    assert updated["ok"] is True, updated
    assert daemon.revert(updated["write_id"])["ok"] is True
    added = _append(daemon, "tail")
    assert added["ok"] is True, added
    assert daemon.revert(added["write_id"])["ok"] is True
    gone = daemon.call(op="delete_blocks", profile="editor", page_id=P1,
                       block_ids=[fake._children[P1][2]["id"]],
                       expected_body_version=daemon.read_ok()["body_version"])
    assert gone["ok"] is True, gone

    held = fake._children[P1][0]["numbered_list_item"]
    assert first.items() <= held.items(), held
    assert daemon.read_ok()["markdown"] == "1. five\n\n1. six\n"
    asked = daemon.call(op="delete_blocks", profile="editor", page_id=P1,
                        block_ids=[items_[0]["id"]],
                        expected_body_version=daemon.read_ok()["body_version"])
    assert asked["ok"] is True, asked  # named by its id: it is what was asked


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("nested", [False, True], ids=["top", "nested"])
@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_a_revert_does_not_erase_a_start_given_in_notion_since(
    daemon: Daemon, fake: FakeNotion, op: str, nested: bool, dry_run: bool
) -> None:
    """The version of the body does not hold the start: it is looked at apart."""
    _put(fake, P1, [block("paragraph", "old")])
    written = "- top\n\n  1. x\n" if nested else "1. x\n"
    done = (_append if op == "append_body" else _replace)(daemon, written)
    last = fake._children[P1][-1]
    item = fake._children[last["id"]][0] if nested else last
    item["numbered_list_item"]["list_start_index"] = 5
    daemon.mark = len(fake.requests)

    back = daemon.revert(done["write_id"], dry_run=dry_run)

    assert back["ok"] is False and back["code"] == "invalid_value", back
    assert "a numbered list that starts elsewhere than 1" in back["error"], back
    assert daemon.sent() == []


def test_the_revert_of_a_replace_that_erased_such_a_list_before_goes_through(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An earlier version erased it: the journal holds its items as `1.` alone."""
    _put(fake, P1, numbered({"list_start_index": 5}))
    with monkeypatch.context() as earlier:
        earlier.setattr(body, "_counted", lambda _block: False)
        done = _replace(daemon, "new")
    assert done["ok"] is True, done

    back = daemon.revert(done["write_id"])

    assert back["ok"] is True, back
    assert daemon.read_ok()["markdown"] == "1. five\n\n1. six\n"


FROM_1 = "set the list to start at 1 in numbers, and revert again"


def _says_the_way_by_hand(back: dict, write_id: int) -> None:
    assert back["ok"] is False and back["code"] == "invalid_value", back
    assert f"the body before is in 'before' of write {write_id} (tool writes): " in back["error"]
    assert back["error"].count("(tool writes)") == 1, back
    assert "replace_body would" not in back["error"], back


def _broken_off_before(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
                       held: list[dict]) -> int:
    """A replace of an earlier version, which called any body lossless, broken off at
    the trash of the first of `held`: they stand, the paragraph before them is gone."""
    _put(fake, P1, [block("paragraph", "top"), *held])
    fake.fail(f"/v1/blocks/{held[0]['id']}$", 400, 1, method="DELETE")
    with monkeypatch.context() as earlier:
        earlier.setattr("trove.sync.body_write.carries_all", lambda *_a, **_k: None)
        failed = _replace(daemon, "new")
    assert failed["code"] == "partial_write", failed
    daemon.mark = len(fake.requests)
    return failed["write_id"]


@pytest.mark.parametrize("first", COUNTED)
def test_the_revert_of_a_replace_broken_off_at_such_a_list_says_what_lets_it_through(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, first: dict
) -> None:
    held = numbered(first)
    write_id = _broken_off_before(daemon, fake, monkeypatch, held)

    back = daemon.revert(write_id)

    _says_the_way_by_hand(back, write_id)
    assert f"block {held[0]['id']} begins" in back["error"] and FROM_1 in back["error"], back
    assert daemon.sent() == []
    fake._children[P1][0]["numbered_list_item"].update(list_start_index=1, list_format="numbers")
    again = daemon.revert(write_id)
    assert again["ok"] is True, again
    assert daemon.read_ok()["markdown"] == "top\n\n1. five\n\n1. six\n"


def test_the_revert_of_a_replace_broken_off_at_a_colour_says_nothing_of_a_list(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id = _broken_off_before(daemon, fake, monkeypatch,
                                  [block("paragraph", "red", color="red")])

    back = daemon.revert(write_id)

    _says_the_way_by_hand(back, write_id)
    assert "revert again" not in back["error"], back
    assert daemon.sent() == []


def test_the_revert_of_an_append_kept_without_its_blocks_says_what_lets_it_through(
    daemon: Daemon, fake: FakeNotion
) -> None:
    held = numbered({"list_start_index": 5})
    _put(fake, P1, held)
    done = _append(daemon, "tail")
    with daemon.conn:  # a row written before the ids were kept
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps({"written": 1, "of": 1}), done["write_id"]))
    daemon.mark = len(fake.requests)

    back = daemon.revert(done["write_id"])

    _says_the_way_by_hand(back, done["write_id"])
    assert f"block {held[0]['id']} begins" in back["error"] and FROM_1 in back["error"], back
    assert daemon.sent() == []
    fake._children[P1][0]["numbered_list_item"]["list_start_index"] = 1
    again = daemon.revert(done["write_id"])
    assert again["ok"] is True, again
    assert daemon.read_ok()["markdown"] == "1. five\n\n1. six\n"
