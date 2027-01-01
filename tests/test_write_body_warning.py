"""What a write of a body changes in the markdown it is given, and writes all the
same, is said in the `warning` of its answer, by line: code in a language Notion
does not have goes as plain text, words after the language are not written, the start
of a numbered list is not kept, a character Notion leaves out is gone. Such a character
is said of a comment too, and of a text of a page's properties, by its name.
Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

from typing import Any

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import _append
from test_body import block, other, text
from test_body_after_write import CUT, WARNING, _before_the_read_after
from test_comments import _comment
from test_read_body import _put
from test_replace_body import _replace
from test_update_block import _update
from test_write_create import _lands_with_its_answer_lost, age, create

MARKDOWN = "ok\n\n```brainfudge\n+\n```\n\n5. five\n6. six\n"
LANGUAGE = ("body line 3: code in 'brainfudge' is written as plain text: Notion has no such "
            "language")
START = ("body line 7: the start of the list, 5, is not kept, for Notion's API takes none: it is "
         "numbered from 1, or on from the numbered items right before it")
SAID = f"{LANGUAGE}; {START}"


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("op", ["append_body", "replace_body", "create_page"])
def test_a_write_says_what_of_the_markdown_it_changed(
    daemon: Daemon, fake: FakeNotion, op: str, dry_run: bool
) -> None:
    def write(markdown: str) -> dict:
        if op == "create_page":
            return create(daemon, properties={"Name": "New"}, body=markdown, dry_run=dry_run)
        return (_append if op == "append_body" else _replace)(daemon, markdown, dry_run=dry_run)

    answer = write(MARKDOWN)

    assert answer["ok"] is True, answer
    assert answer["warning"] == SAID
    assert "list_start_index" not in str(answer) and "list_format" not in str(answer)
    if not dry_run:
        kinds = [b["type"] for b in fake._children[answer.get("id", P1)]][-4:]
        assert kinds == ["paragraph", "code", "numbered_list_item", "numbered_list_item"]
    assert "warning" not in write("```python\nx\n```\n\n1. one\n")


GOES_ON = ("body line {}: the list goes on with the count of the numbered items right before it, "
           "not from 1")
NUMBERS = ("the numbers of the page's own list right after what is written change: it counts on "
           "from the numbered items before it, or begins anew where another block stands there")


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(("markdown", "position", "said"), [
    ("1. next\n", "end", [GOES_ON.format(1)]),
    ("\n\n1. next\n\n```brainfudge\n+\n```\n", "end",
     [GOES_ON.format(3), LANGUAGE.replace("line 3", "line 5")]),
    ("1. next\n", "after", [GOES_ON.format(1), NUMBERS]),
    ("1. next\n", "after the head", [NUMBERS]),
    ("words\n\n1. next\n", "after the head", [NUMBERS]),
    ("words\n", "after", [NUMBERS]),
    ("words\n\n1. next\n", "after", []),       # the item after it is the second still
    ("words\n", "after the head", []),
    ("1. next\n", "start", []),
    ("5. next\n", "end", [START.replace("line 7", "line 1")]),
    ("- next\n\n1. one\n", "end", []),
    ("- next\n  1. one\n", "end", []),
], ids=["end", "below", "after", "after-text", "text-list", "split", "same-number", "text",
        "start", "from-5", "not-first", "nested"])
def test_a_list_appended_after_a_numbered_item_is_said_to_go_on_with_its_count(
    daemon: Daemon, fake: FakeNotion, markdown: str, position: str, said: list[str],
    dry_run: bool
) -> None:
    head, one, two = (block("paragraph", "head"), block("numbered_list_item", "one"),
                      block("numbered_list_item", "two"))
    _put(fake, P1, [head, one, two])
    at = {"after": one, "after the head": head}.get(position)

    answer = _append(daemon, markdown, dry_run=dry_run,
                     position={"after_block": at["id"]} if at else position)

    assert answer["ok"] is True, answer
    assert answer.get("warning", "") == "; ".join(said), answer


# The page's blocks by a letter: `-` none, `p` a paragraph, `b` a bulleted item, `n` a numbered
# one, a digit one whose list starts there.
PUT_BETWEEN = {"p": "w\n", "1": "1. a\n", "1p": "1. a\n\nw\n", "p1": "w\n\n1. a\n",
               "p11": "w\n\n1. a\n2. b\n", "b": "- w\n  1. a\n", "11": "1. a\n2. b\n"}


def _blocks_of(letters: str) -> list[dict]:
    kinds = {"p": "paragraph", "b": "bulleted_list_item"}
    starts: list[dict[str, Any]] = [{"list_start_index": int(one)} if one.isdigit() else {}
                                    for one in letters.strip("-")]
    return [block(kinds.get(one, "numbered_list_item"), "z", **start)
            for one, start in zip(letters.strip("-"), starts, strict=True)]


def _numbers(letters: str) -> list[int | None]:
    """What each block counts: a start is of the first item of a run alone."""
    counts: list[int | None] = []
    last = None
    for one in letters:
        if one in "pb":
            last = None
        elif last is None:
            last = int(one) if one.isdigit() else 1
        else:
            last += 1
        counts.append(last)
    return counts


@pytest.mark.parametrize("before", ["-", "p", "b", "n", "nn", "0", "0n", "n0", "5n"])
@pytest.mark.parametrize("after", ["-", "p", "n", "0", "5"])
def test_what_an_append_says_of_numbers_is_what_becomes_of_them(
    daemon: Daemon, fake: FakeNotion, before: str, after: str
) -> None:
    above, below = _blocks_of(before), _blocks_of(after)
    _put(fake, P1, [*above, *below])
    was = _numbers((before + after).replace("-", ""))[len(above):]
    wrong = []
    for put, markdown in PUT_BETWEEN.items():
        answer = _append(daemon, markdown, dry_run=True,
                         position={"after_block": above[-1]["id"]} if above else "start")
        now = _numbers((before + put + after).replace("-", ""))[len(above) + len(put):]
        said = answer.get("warning") or ""
        # After a list of one item that starts at 0 the item put is 1, as it says.
        goes_on = before[-1] in "n0" and before != "0" and put[0] == "1"
        if (NUMBERS in said) != (was != now) or ("goes on with the count" in said) != goes_on:
            wrong.append((put, was, now, said))
    assert wrong == []


def test_a_replace_by_a_list_says_nothing_of_the_numbered_items_it_erases(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("numbered_list_item", "one")])

    answer = _replace(daemon, "1. next\n")

    assert answer["ok"] is True and "warning" not in answer, answer


WORDS = "body line {}: the words after the language of code, {!r}, are not written: Notion keeps none"
LONG = "a " * 40


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("op", ["append_body", "replace_body", "create_page", "update_block"])
@pytest.mark.parametrize(("info", "language", "said"), [
    ('python title="a.py" important words', "python",
     [WORDS.format(1, 'title="a.py" important words')]),
    ("call Ada on Friday", "plain text",
     [LANGUAGE.replace("line 3", "line 1").replace("brainfudge", "call"),
      WORDS.format(1, "Ada on Friday")]),
    (f"Rust  {LONG}", "rust", [WORDS.format(1, LONG[:40])]),
    ("visual basic", "visual basic", []),
    ("visual basic title=x", "visual basic", [WORDS.format(1, "title=x")]),
    ("plain text title=x", "plain text", [WORDS.format(1, "title=x")]),
    ("python ", "python", []),
], ids=["known", "unknown", "long", "of-two-words", "after-two-words", "after-plain-text",
        "space"])
def test_words_after_the_language_of_code_are_said_not_to_be_written(
    daemon: Daemon, fake: FakeNotion, op: str, dry_run: bool, info: str, language: str,
    said: list[str]
) -> None:
    code = block("code", "x", caption=[], language="python")
    _put(fake, P1, [code])
    markdown = f"```{info}\ny\n```\n"

    if op == "create_page":
        answer = create(daemon, properties={"Name": "New"}, body=markdown, dry_run=dry_run)
    elif op == "update_block":
        answer = _update(daemon, code["id"], markdown, dry_run=dry_run)
    else:
        answer = (_append if op == "append_body" else _replace)(daemon, markdown, dry_run=dry_run)

    assert answer["ok"] is True, answer
    assert answer.get("warning") == ("; ".join(said) or None), answer
    if not dry_run:
        written = fake._children[answer.get("id", P1)][-1]["code"]
        assert written["language"] == language and written["caption"] == [], written


LEFT_OUT = "{} line 1: U+200B: not kept, for Notion leaves such a character out of a text"


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("op", ["append_body", "replace_body", "create_page", "update_block"])
def test_a_character_notion_leaves_out_is_said(
    daemon: Daemon, fake: FakeNotion, op: str, dry_run: bool
) -> None:
    stood = block("paragraph", "p0")
    _put(fake, P1, [stood])
    markdown = "a\u200bb\n"

    if op == "create_page":
        answer = create(daemon, properties={"Name": "New"}, body=markdown, dry_run=dry_run)
    elif op == "update_block":
        answer = _update(daemon, stood["id"], markdown, dry_run=dry_run)
    else:
        answer = (_append if op == "append_body" else _replace)(daemon, markdown, dry_run=dry_run)

    assert answer["ok"] is True, answer
    assert answer.get("warning") == LEFT_OUT.format("body"), answer


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_character_notion_leaves_out_of_a_cell_is_said(
    daemon: Daemon, fake: FakeNotion, dry_run: bool
) -> None:
    row = other("table_row", {"cells": [[text("a")], [text("b")]]})
    _put(fake, P1, [{**other("table", {"table_width": 2}), "has_children": True,
                     "children": [row]}])

    answer = _update(daemon, row["id"], "| a | c\u200bd |", dry_run=dry_run)

    assert answer["ok"] is True, answer
    assert answer.get("warning") == LEFT_OUT.format("cell"), answer


def test_a_character_notion_leaves_out_of_a_comment_is_said(
    daemon: Daemon, fake: FakeNotion
) -> None:
    said = LEFT_OUT.format("text")
    dry = _comment(daemon, "a\u200bb", dry_run=True)
    made = _comment(daemon, "a\u200bb", idempotency_key="note")
    again = _comment(daemon, "a\u200bb", idempotency_key="note")

    assert dry["warning"] == made["warning"] == again["warning"] == said, (dry, made, again)
    assert again["created"] is False and len(fake.comments()) == 1
    assert "warning" not in _comment(daemon, "ab")


def test_another_comment_with_the_key_says_nothing_of_a_text_not_written(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("/v1/comments$", 502, 1, method="POST", applied=True)
    lost = _comment(daemon, "ab", idempotency_key="note")
    assert lost["code"] == "outcome_unknown", lost
    age(daemon, lost["write_id"], 61)

    again = _comment(daemon, "c\u200bd", idempotency_key="note")

    assert again["ok"] is True and again["input_differed"] is True, again
    assert "warning" not in again, again


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("sign", [sign for sign in CUT if sign != "\r"], ids=ascii)
@pytest.mark.parametrize("op", ["create_page", "update_page"])
def test_a_character_notion_leaves_out_of_a_text_of_a_page_is_said_by_its_name(
    daemon: Daemon, op: str, sign: str, dry_run: bool
) -> None:
    asked: dict = {"properties": {"Name": f"wo{sign}rd", "Notes": sign}, "dry_run": dry_run}

    if op == "create_page":
        answer = create(daemon, **asked)
    else:
        answer = daemon.call(op=op, profile="editor", page_id=P1,
                             expected_version=daemon.version(P1), **asked)

    assert answer["ok"] is True, answer
    assert answer["warning"] == "; ".join(
        f"{name}: U+{ord(sign):04X}: not kept, for Notion leaves such a character out of a text"
        for name in ("Name", "Notes"))


def test_a_create_says_what_of_its_name_and_then_what_of_its_body(daemon: Daemon) -> None:
    asked: dict = {"properties": {"Name": "a\x00b"}, "body": "a\u200bb\n",
                   "idempotency_key": "k:2"}
    said = f"{LEFT_OUT.format('body').replace('body line 1: U+200B', 'Name: U+0000')}; " \
           f"{LEFT_OUT.format('body')}"

    first, again = create(daemon, **asked), create(daemon, **asked)

    assert (first["created"], again["created"]) == (True, False), again
    assert first["warning"] == again["warning"] == said


def test_the_warning_of_an_edit_met_after_the_write_is_kept_beside_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "p0")])
    version = daemon.read_ok()["body_version"]
    _before_the_read_after(
        fake, lambda: fake._children[P1].append(block("paragraph", "theirs")))

    answer = _append(daemon, MARKDOWN, expected_body_version=version)

    assert answer["ok"] is True and answer["body_version"] is None, answer
    assert answer["warning"] == f"{WARNING} {SAID}"


def test_a_create_repeated_with_its_key_says_it_again(daemon: Daemon) -> None:
    asked: dict = {"properties": {"Name": "Keyed"}, "body": MARKDOWN, "idempotency_key": "k:1"}
    first = create(daemon, **asked)
    again = create(daemon, **asked)

    assert (first["created"], again["created"]) == (True, False), again
    assert first["warning"] == again["warning"] == SAID


def test_a_key_repeated_with_another_body_says_nothing_of_a_body_not_written(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _landed, made = _lands_with_its_answer_lost(daemon, fake, "k-other")

    again = create(daemon, properties={"Name": "Today"}, body=MARKDOWN,
                   idempotency_key="k-other")

    assert again["ok"] is True and again["id"] == made, again
    assert again["input_differed"] is True and "warning" not in again, again


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_a_write_that_failed_says_nothing_of_what_it_would_have_changed(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    _put(fake, P1, [block("paragraph", "p0")])
    fake.fail(f"^/v1/blocks/{P1}/children$", 400, 1, method="PATCH")

    answer = (_append if op == "append_body" else _replace)(daemon, MARKDOWN)

    assert answer["ok"] is False and "warning" not in answer, answer


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_revert_that_writes_the_body_before_says_it_too(
    daemon: Daemon, fake: FakeNotion, dry_run: bool
) -> None:
    """A row an earlier version kept, when it called such code lossless. The code comes back as
    plain text, so the body is another than before the write, which the revert says as well."""
    _put(fake, P1, [block("code", "+", caption=[], language="python")])
    before = daemon.read_ok()["body_version"]
    done = _replace(daemon, "new")
    assert done["ok"] is True, done
    _kept_as(daemon, done["write_id"], "python", "brainfudge")

    back = daemon.revert(done["write_id"], dry_run=dry_run)

    assert back["ok"] is True, back
    language = LANGUAGE.replace("line 3", "line 1")
    if dry_run:
        assert back["warning"] == language
        return
    now = daemon.read_ok()
    assert now["markdown"] == "```\n+\n```\n" and now["body_version"] != before, now
    said, another = back["warning"].split("; the body is not as it was before write ")
    assert said == language
    assert another.startswith(f"{done['write_id']}: ") and "read_body" in another, back


def test_update_block_says_the_language(daemon: Daemon, fake: FakeNotion) -> None:
    code = block("code", "x", caption=[], language="python")
    _put(fake, P1, [code])

    dry = _update(daemon, code["id"], "```brainfudge\n+\n```", dry_run=True)
    done = _update(daemon, code["id"], "```brainfudge\n+\n```")

    assert dry["ok"] is True and done["ok"] is True, done
    assert dry["warning"] == done["warning"] == LANGUAGE.replace("line 3", "line 1")


def test_update_block_says_nothing_of_the_number_of_an_item(
    daemon: Daemon, fake: FakeNotion
) -> None:
    item = block("numbered_list_item", "one")
    _put(fake, P1, [item])

    for dry_run in (True, False):
        answer = _update(daemon, item["id"], "7. seven", dry_run=dry_run)
        assert answer["ok"] is True and "warning" not in answer, answer


def test_update_block_keeps_the_warning_of_an_edit_with_that_of_the_language(
    daemon: Daemon, fake: FakeNotion
) -> None:
    code = block("code", "x", caption=[], language="python")
    _put(fake, P1, [code])
    version = daemon.read_ok()["body_version"]
    fake.on_update(lambda b: b["code"].update(rich_text=[text("theirs")]))

    answer = _update(daemon, code["id"], "```brainfudge\n+\n```", expected_body_version=version)

    assert answer["ok"] is True and answer["body_version"] is None, answer
    assert answer["warning"] == f"{WARNING} {LANGUAGE.replace('line 3', 'line 1')}"


@pytest.mark.parametrize("dry_run", [False, True])
def test_the_revert_of_an_update_of_code_says_the_language(
    daemon: Daemon, fake: FakeNotion, dry_run: bool
) -> None:
    code = block("code", "x", caption=[], language="python")
    _put(fake, P1, [code])
    done = _update(daemon, code["id"], "```rust\ny\n```")
    _kept_as(daemon, done["write_id"], "python", "brainfudge")

    back = daemon.revert(done["write_id"], dry_run=dry_run)

    assert back["ok"] is True, back
    assert back["warning"] == LANGUAGE.replace("line 3", "line 1")


def test_code_in_a_language_notion_does_not_take_is_not_erased(
    daemon: Daemon, fake: FakeNotion
) -> None:
    code = block("code", "x", caption=[], language="brainfudge")
    _put(fake, P1, [code])
    read = daemon.read_ok()
    assert (read["markdown"], read["lossless"]) == ("```brainfudge\nx\n```\n", False)

    for answer in (_replace(daemon, "new"), _update(daemon, code["id"], "```python\nx\n```")):
        assert answer["code"] == "invalid_value", answer
        assert "code in a language" in answer["error"], answer
    assert daemon.sent() == []


def test_a_long_run_of_changes_is_said_in_short(daemon: Daemon) -> None:
    answer = _append(daemon, "```brainfudge\n+\n```\n\n" * 30, dry_run=True)

    assert answer["warning"].count("body line") == 10, answer
    assert answer["warning"].endswith("; and 20 more such changes")


def _kept_as(daemon: Daemon, write_id: int, old: str, new: str) -> None:
    with daemon.conn:
        (before,) = daemon.conn.execute("SELECT before_json FROM writes WHERE id = ?",
                                        (write_id,)).fetchone()
        assert old in before
        daemon.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?",
                            (before.replace(old, new), write_id))
