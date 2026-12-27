"""Markdown read back into blocks: the
subset `render` writes, parsed by CommonMark (markdown-it-py ≥ 4, CommonMark
0.31) into blocks of the API. The round trip is the contract: a body rendered
`lossless` parses into blocks of the same `body_version`; one that is not
lossless says so honestly — it does not come back the same. Every text is
invented.
"""

from __future__ import annotations

import itertools
import random
from typing import Any

import pytest
from test_body import block, other, text

from trove.api_limits import REQUEST_BYTES_MAX, wire
from trove.body import (
    AROUND_BYTES,
    DEPTH_MAX,
    LANGUAGES,
    READER_DEPTH,
    Request,
    next_request,
    one_request,
    parse,
    parsed,
    render,
    row,
    size,
)
from trove.write_base import (
    Refused,
    kept_text,
)


def _back(blocks: list[dict[str, Any]]) -> tuple[bool, bool]:
    """(lossless, came back the same) for blocks rendered and parsed again."""
    out = render(blocks)
    try:
        again = render(parse(out.markdown))
    except Refused:
        return out.lossless, False
    return out.lossless, again.version == out.version and again.markdown == out.markdown


# -- the round trip --------------------------------------------------------------


def test_every_block_of_the_subset_comes_back() -> None:
    blocks = [
        block("heading_1", "Title", is_toggleable=False),
        block("heading_4", "Low", is_toggleable=False),
        block("paragraph", "two\nlines", text(" bold", bold=True), " ",
              text("l", href="https://example.com/a_(b)")),
        block("paragraph"),
        block("bulleted_list_item", "a", children=[
            block("numbered_list_item", "n", children=[block("paragraph", "under")]),
            block("to_do", "t", checked=True),
        ]),
        block("to_do", "open", checked=False),
        block("quote", "said", children=[block("bulleted_list_item", "item")]),
        block("code", "if x:\n    return `y`\n```", language="python", caption=[]),
        block("code", "plain  ", language="plain text", caption=[]),
        other("divider"),
    ]
    assert _back(blocks) == (True, True)


@pytest.mark.parametrize("runs", [
    (text("(b)", bold=True), "c"),
    ("a", text("(b)", bold=True)),
    ("a", text(".b.", italic=True), "c"),
    ("snake", text("_case", italic=True)),
    ("a", text("+b+", italic=True), "c"),
    ("a", text("\u00abb\u00bb", bold=True), "c"),
    # The reference goes beside the signs as each run has its own, where the
    # shared signs read back neither with a reference nor without.
    (text(":", italic=True, strikethrough=True), text("b", strikethrough=True), "a.b",
     text("(", italic=True)),
])
def test_emphasis_beside_a_letter_comes_back_by_a_character_reference(runs: tuple) -> None:
    """A delimiter between punctuation and a letter does not flank (`a**(b)**`):
    the letter is written as a reference (`&#x61;**(b)**`), which does."""
    blocks = [block("paragraph", *runs)]

    assert _back(blocks) == (True, True), render(blocks).markdown
    assert "&#x" in render(blocks).markdown


def test_a_close_against_an_open_of_the_same_sign_is_not_lossless() -> None:
    """`*b(*` then `**|-**`, `***`: CommonMark reads one delimiter run of seven."""
    runs = (text("b(", italic=True), text("|-", bold=True, italic=True), text("+", bold=True))
    assert _back([block("paragraph", *runs)]) == (False, False)


@pytest.mark.parametrize("runs", [
    ("x", text("b", bold=True), "y"),
    ("pre", text("x", strikethrough=True), "post"),
    (text("(b)", bold=True), "\u20ac"),
    (text("\u00a0b", bold=True),),
    ("\u00a0a\u00a0\n\u2003b\u00a0",),
    ("a*b_c [d] `e` <f> ~g~ \\h &amp; |j",),
    ("# not\n- a heading\n1. nor\n> a list\n+ x\n= y\n2) z",),
    (text("a``b", code=True), " ", text(" lead", code=True)),
    # A line that reads as what stands under the head of a table of one column.
    ("a | b\n:--",),
    ("|\n:-:",),
])
def test_text_that_is_lossless_comes_back(runs: tuple) -> None:
    assert _back([block("paragraph", *runs)]) == (True, True)


def _marks(rich: list[dict[str, Any]]) -> list[tuple[str, bool, bool]]:
    """Each character of a text with its bold and its code."""
    return [(c, bool(r.get("annotations", {}).get("bold")),
             bool(r.get("annotations", {}).get("code")))
            for r in rich for c in r["text"]["content"]]


@pytest.mark.parametrize("runs", [
    (text("a ", bold=True), text("b", bold=True, code=True), text(" c", bold=True)),
    (text("a", bold=True), text(" ", bold=True), text("b", bold=True, code=True),
     text(" ", bold=True), text("c", bold=True)),
])
def test_spaces_inside_a_bold_stretch_around_code_stay_bold(runs: tuple) -> None:
    """A space between bold text and a bold code span is inside the bold: it
    keeps it through markdown and back, and the version tells it from a plain one."""
    blocks = [block("paragraph", *runs)]
    plain = [block("paragraph", text("a", bold=True), " ",
                   text("b", bold=True, code=True), " ", text("c", bold=True))]

    (back,) = parse(render(blocks).markdown)

    assert _back(blocks) == (True, True), render(blocks).markdown
    assert _marks(back["paragraph"]["rich_text"]) == [
        ("a", True, False), (" ", True, False), ("b", True, True),
        (" ", True, False), ("c", True, False)]
    assert render(blocks).version != render(plain).version


@pytest.mark.parametrize("runs", [
    (text("a", bold=True), text(" ", bold=True, code=True)),
    (text(" ", bold=True, code=True), text("b", bold=True)),
    (text("  ", bold=True, code=True),),
])
def test_a_bold_code_span_of_spaces_keeps_the_bold(runs: tuple) -> None:
    """A code span holds its spaces as text: one of spaces only, at the edge of
    the bold or alone in it, is not a space at the edge and keeps the mark."""
    blocks = [block("paragraph", *runs)]

    (back,) = parse(render(blocks).markdown)

    assert _back(blocks) == (True, True), render(blocks).markdown
    assert _marks(back["paragraph"]["rich_text"]) == [
        (c, True, r["annotations"]["code"]) for r in runs for c in r["text"]["content"]]


LINK = "https://example.com/"


@pytest.mark.parametrize("runs", [
    (text("a", bold=True), text(" b", bold=True, href=LINK)),
    (text("a ", bold=True, italic=True, strikethrough=True, href=LINK),
     text("b", bold=True, italic=True, strikethrough=True)),
])
def test_a_space_at_the_edge_of_a_link_in_a_mark_s_stretch_leaves_link_and_marks(
        runs: tuple) -> None:
    """A link holds no space at its edge, nor do the marks of its text: the space
    goes plain, though the mark runs on past it."""
    blocks = [block("paragraph", *runs)]

    (back,) = parse(render(blocks).markdown)

    assert _back(blocks) == (True, True), render(blocks).markdown
    (space,) = [r for r in back["paragraph"]["rich_text"] if r["text"]["content"] == " "]
    marks = space.get("annotations", {})
    assert space["text"].get("link") is None
    assert not any(marks.get(m) for m in ("bold", "italic", "strikethrough")), space


@pytest.mark.parametrize("runs", [
    (text("a ", bold=True), "b"),
    ("a", text(" b", italic=True)),
    (text("a ", bold=True), text("b", italic=True)),
    (text("a ", bold=True), text("b", href="https://example.com/"),),
])
def test_a_space_at_the_edge_of_a_mark_s_stretch_leaves_it(runs: tuple) -> None:
    """Where the mark ends at the space, markdown cannot hold the mark on it."""
    blocks = [block("paragraph", *runs)]

    (back,) = parse(render(blocks).markdown)

    assert _back(blocks) == (True, True), render(blocks).markdown
    assert [c for c, bold, _ in _marks(back["paragraph"]["rich_text"]) if bold] in (
        [], ["a"])


def test_a_language_notion_lacks_is_plain_text_and_said() -> None:
    made = parsed("ok\n\n- a\n\n  ```Brainfudge x\n  +\n  ```\n")
    code = made.blocks[1]["children"][0]
    assert code["code"]["language"] == "plain text"
    assert made.fences == (
        "body line 5: code in 'Brainfudge' is written as plain text: Notion has no such language",
        "body line 5: the words after the language of code, 'x', are not written: Notion keeps none")


def test_every_language_of_notion_comes_back_with_no_word() -> None:
    assert len(LANGUAGES) == 90
    for language in sorted(LANGUAGES):
        blocks = [block("code", "x = 1", caption=[], language=language)]
        assert _back(blocks) == (True, True), language
        made = parsed(render(blocks).markdown)
        assert made.blocks[0]["code"]["language"] == language
        assert made.fences == (), language


def test_code_in_a_language_notion_does_not_take_is_not_lossless() -> None:
    assert _back([block("code", "x", caption=[], language="brainfudge")]) == (False, False)


@pytest.mark.parametrize(("markdown", "starts"), [
    ("1. a\n2. b\n", ()),
    ("- a\n", ()),
    ("3. a\n4. b\n", ((1, 3),)),
    ("ok\n\n0) a\n\n- b\n\n  7. c\n", ((3, 0), (7, 7))),
])
def test_a_list_that_starts_elsewhere_is_written_without_its_start_and_said(
    markdown: str, starts: tuple[tuple[int, int], ...]
) -> None:
    made = parsed(markdown)
    assert made.starts == tuple(
        f"body line {line}: the start of the list, {n}, is not kept, for Notion's API takes "
        "none: it is numbered from 1, or on from the numbered items right before it"
        for line, n in starts)
    assert "list_start_index" not in str(made.blocks) and "list_format" not in str(made.blocks)


@pytest.mark.parametrize(("markdown", "lines"), [
    ("1. a\n\n1) b\n", (3,)),
    ("ok\n\n- x\n\n  1. a\n\n  1) b\n\n  1. c\n", (7, 9)),
    ("1. a\n\nbetween\n\n1) b\n", ()),
    ("1. a\n\n   1) under it\n", ()),
    ("- a\n\n1. b\n", ()),
    ("1. a\n\n- b\n", ()),
])
def test_a_list_from_one_right_after_a_numbered_one_is_said_to_go_on_with_its_count(
    markdown: str, lines: tuple[int, ...]
) -> None:
    assert parsed(markdown).changed == tuple(
        f"body line {line}: the list goes on with the count of the numbered items right before "
        "it, not from 1" for line in lines)


def test_a_list_that_starts_elsewhere_after_a_numbered_one_is_said_once() -> None:
    (said,) = parsed("1. a\n\n5) b\n").changed
    assert "the start of the list, 5, is not kept" in said


@pytest.mark.parametrize(("markdown", "said"), [
    ("ok\n\na\u200bb\n", ("body line 3: U+200B",)),
    ("a\u2028b \x07c, a\u200b**d\u200b**\n", ("body line 1: U+0007, U+200B, U+2028",)),
    ("```python\nx\u200b = 1\n```\n", ("body line 1: U+200B",)),
    ("# a\u200bb\n\n- c\u200bd\n\n  > e\x0cf\n",
     ("body line 1: U+200B", "body line 3: U+200B", "body line 5: U+000C")),
    ("a&#x200B;b\n", ("body line 1: U+200B",)),
    ("a\tb \x7f \x85 \u00a0 c\r\nd\n", ()),
])
def test_a_character_notion_leaves_out_is_said_by_its_line_and_code(
    markdown: str, said: tuple[str, ...]
) -> None:
    assert parsed(markdown).changed == tuple(
        f"{one}: not kept, for Notion leaves such a character out of a text" for one in said)


# What Python or a reader of markdown takes for a space, but for those of markdown itself.
BLANKS = [c for c in map(chr, range(0x10000)) if c.isspace() and c not in " \t\n\r"]


def _said(blocks: list[dict[str, Any]]) -> str:
    """The text of the last block, the deepest under it."""
    while under := blocks[-1].get("children"):
        blocks = under
    last = blocks[-1]
    return "".join(r["text"]["content"] for r in last[last["type"]]["rich_text"])


@pytest.mark.parametrize("sign", [*BLANKS, "\x00"], ids=ascii)
@pytest.mark.parametrize(("markdown", "said"), [
    ("{}a{}\n", "{}a{}"),
    ("  {} a {}  \n", "{} a {}"),
    ("{}a\nb{}\n", "{}a\nb{}"),
    ("{}\n", "{}"),
    ("# {}a{}\n", "{}a{}"),
    ("## {}a{} ##\n", "{}a{}"),
    ("# {}\n", "{}"),
    ("{}a{}\n===\n", "{}a{}"),
    ("- {}a{}\n", "{}a{}"),
    ("1. {}a{}\n", "{}a{}"),
    ("- [ ] {}a{}\n", "{}a{}"),
    ("> {}a{}\n", "{}a{}"),
    ("- a\n\n  > b\n  >\n  > {}c{}\n", "{}c{}"),
    ("```\n{}a{}\n```\n", "{}a{}"),
])
def test_a_space_of_another_kind_at_an_edge_is_kept_and_said_where_notion_does_not_keep_it(
    markdown: str, said: str, sign: str
) -> None:
    made = parsed(markdown.replace("{}", sign))
    assert _said(made.blocks) == said.replace("{}", sign)
    assert len(made.changed) == (kept_text(sign) == "")
    assert all(f"U+{ord(sign):04X}: not kept" in one for one in made.changed)


@pytest.mark.parametrize("sign", [*BLANKS, "\x00"], ids=ascii)
@pytest.mark.parametrize("cell", ["{}a{}", "{}", "a<br>{}"])
def test_a_space_of_another_kind_at_the_edge_of_a_cell_is_kept_and_said_the_same(
    cell: str, sign: str
) -> None:
    (first, _), cut = row(f"| {cell} | b |".replace("{}", sign), 2)
    assert "".join(r["text"]["content"] for r in first) == (
        cell.replace("{}", sign).replace("<br>", "\n"))
    assert len(cut) == (kept_text(sign) == "")


@pytest.mark.parametrize("sign", BLANKS, ids=ascii)
@pytest.mark.parametrize("line", ["{}| a | b |", "| a | b |{}", " {} | a | b | {}\n"])
def test_a_space_of_another_kind_outside_the_cells_of_a_row_is_said(line: str, sign: str) -> None:
    cells, cut = row(line.replace("{}", sign), 2)
    assert ["".join(r["text"]["content"] for r in cell) for cell in cells] == ["a", "b"]
    assert cut == (f"cell line 1: U+{ord(sign):04X}: not kept, for it stands outside the cells",)


def test_the_blanks_of_markdown_outside_the_cells_of_a_row_are_not_said() -> None:
    assert row(" \t| a |\t \r\n", 1)[1] == ()


def test_a_space_of_another_kind_beside_an_empty_paragraph_is_not_dropped() -> None:
    with pytest.raises(Refused, match="body line 1: HTML"):
        parse("<empty-block/>\u00a0\n")


@pytest.mark.parametrize("sign", ["\x1c", "\x1d", "\x1e", "\x1f"])
def test_a_line_inside_a_block_of_a_sign_notion_leaves_out_alone_is_refused(sign: str) -> None:
    with pytest.raises(Refused, match="body line 1: an empty line inside a block"):
        parse(render([block("paragraph", f"a\n{sign}\nb")]).markdown)


@pytest.mark.parametrize(("sign", "words"), [
    *((sign, words) for sign in ("\x85", "\x1c", "\x1d", "\x1e", "\x1f")
      for words in ("{}", "{}a", "a{}")),
    ("\x85", "a\n{}\nb"),
])
def test_a_control_character_at_the_edge_of_a_line_comes_back(sign: str, words: str) -> None:
    said = words.format(sign)
    for run in (text(said), text(said, bold=True)):
        blocks = [block("paragraph", run)]
        assert _back(blocks) == (True, True)
        (back,) = parse(render(blocks).markdown)
        assert "".join(r["text"]["content"] for r in back["paragraph"]["rich_text"]) == said


@pytest.mark.parametrize(("reference", "read"), [
    ("&#x85;", "\x85"), ("&#X1f;", "\x1f"), ("&#133;", "\x85"), ("&#0031;", "\x1f"),
    ("&#x1;", "\x01"), ("&#x7F;", "\x7f"), ("&#x86;", "\x86"), ("&#xFFFE;", "\ufffe"),
    ("&#0;", "\ufffd"), ("&#xD800;", "\ufffd"), ("&#x110000;", "\ufffd"), ("&#9999999;", "\ufffd"),
    ("&#x41;", "A"), ("&amp;", "&"), ("&nothing;", "&nothing;"),
])
def test_a_character_reference_is_read_as_commonmark_reads_it(
    reference: str, read: str
) -> None:
    (back,) = parse(f"a{reference}b\n")
    assert back["paragraph"]["rich_text"][0]["text"]["content"] == f"a{read}b"


@pytest.mark.parametrize("sign", [
    *map(chr, [*range(1, 9), *range(0x0E, 0x20), *range(0x7F, 0xA0)]), "\ufdd0", "\ufffe"], ids=ascii)
def test_a_control_character_beside_a_mark_comes_back(sign: str) -> None:
    for runs in ((text("a" + sign), text("(", bold=True)), (text("(", bold=True), text(sign + "a"))):
        blocks = [block("paragraph", *runs)]
        assert _back(blocks) == (True, True)
        assert _said(parse(render(blocks).markdown)) == "".join(r["text"]["content"] for r in runs)


def test_long_text_is_cut_into_objects_of_two_thousand() -> None:
    (para,) = parse("x" * 4500 + "\n")
    assert [len(r["text"]["content"]) for r in para["paragraph"]["rich_text"]] == [2000, 2000, 500]


def test_random_text_rendered_lossless_always_comes_back() -> None:
    """Runs of signs, spaces and marks at random: whatever `render` calls
    lossless, CommonMark reads back as it was."""
    rng = random.Random(20261123)
    alphabet = list("ab *_`~[]()<>&\\#-+=.!|:\t\n\u00a0\u20ac\u00ab1")
    marks: tuple[dict[str, bool], ...] = ({}, {"bold": True}, {"italic": True}, {"strikethrough": True},
             {"code": True}, {"bold": True, "italic": True})
    lossless = 0
    for _ in range(3000):
        runs = [
            text("".join(rng.choice(alphabet) for _ in range(rng.randint(1, 5)))
                 + rng.choice([*[""] * 5, "]:", "]:b", "]: b"]),
                 href=rng.choice([*[None] * 8, "https://example.com/p",
                                  "https://example.com/a b(c)", "/" + PAGE_HEX, "/abc", "relative/p", "file:///a",
                                  "JavaScript:a(1)", "data:text/html,x"]),
                 **rng.choice(marks))
            for _ in range(rng.randint(1, 4))
        ]
        kind = rng.choice(["paragraph", "heading_2", "bulleted_list_item", "to_do", "quote"])
        fields: dict[str, Any] = (
            {"is_toggleable": False} if kind == "heading_2"
            else {"checked": True} if kind == "to_do" else {})
        kept, same = _back([block("paragraph", "x"), block(kind, *runs, **fields)])
        assert same or not kept, runs
        lossless += kept
    assert lossless > 1000


def test_random_trees_rendered_lossless_always_come_back() -> None:
    """Blocks nested at random, code of fences and indents, items with no text."""
    rng = random.Random(11)
    signs = list("ab #-*1.>`")
    code_signs = [*"ab *`~#-1.\n> ", "```", "~~~", "    "]
    nesting = ("bulleted_list_item", "numbered_list_item", "to_do", "quote")

    def tree(depth: int) -> list[dict[str, Any]]:
        out = []
        for _ in range(rng.randint(1, 3)):
            kind = rng.choice(["paragraph", "heading_1", "heading_3", *nesting, "code",
                               "divider"])
            if kind == "divider":
                out.append(other("divider"))
            elif kind == "code":
                content = "".join(rng.choice(code_signs) for _ in range(rng.randint(0, 8)))
                out.append(block("code", content, caption=[],
                                 language=rng.choice(["python", "plain text", "visual basic",
                                                      "ascii art", "brainfudge"])))
            else:
                fields: dict[str, Any] = (
                    {"is_toggleable": False} if kind.startswith("heading")
                    else {"checked": rng.random() < 0.5} if kind == "to_do" else {})
                kids = (tree(depth + 1) if kind in nesting and depth < 3 and rng.random() < 0.5
                        else None)
                words = "".join(rng.choice(signs) for _ in range(rng.randint(0, 4)))
                out.append(block(kind, *([words] if words else []), children=kids, **fields))
        return out

    lossless = 0
    for _ in range(3000):
        blocks = tree(0)
        kept, same = _back(blocks)
        assert same or not kept, render(blocks).markdown
        lossless += kept
    assert lossless > 2000


def _levels(blocks: list[dict[str, Any]]) -> int:
    return max((1 + _levels(b.get("children") or []) for b in blocks), default=0)


def test_random_deep_trees_rendered_lossless_always_come_back() -> None:
    """Lists and quotes one in another at random, from ten levels to past the
    deepest a write takes, with blocks beside and under them at every level."""
    rng = random.Random(20261223)
    nesting = ("bulleted_list_item", "numbered_list_item", "to_do", "quote")

    def one(kind: str, children: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        words = "".join(rng.choice("ab #-*1.>`") for _ in range(rng.randint(0, 5)))
        fields: dict[str, Any] = {"checked": rng.random() < 0.5} if kind == "to_do" else {}
        return block(kind, *([words] if words else []), children=children, **fields)

    def beside() -> list[dict[str, Any]]:
        if rng.random() < 0.8:
            return []
        kind = rng.choice(["paragraph", *nesting, "code", "divider"])
        if kind == "divider":
            return [other("divider")]
        if kind == "code":
            return [block("code", rng.choice(["x", "    y\n", "```\n- z", "> q\n\n"]),
                          caption=[], language="python")]
        return [one(kind)]

    lossless = {"written": 0, "past": 0}
    for n in range(600):
        depth = rng.randint(10, 30) if n % 4 else rng.randint(DEPTH_MAX - 2, DEPTH_MAX + 3)
        inner: list[dict[str, Any]] = beside()
        for _ in range(depth):
            inner = [*beside(), one(rng.choice(nesting), inner or None), *beside()]
        kept, same = _back(inner)
        assert same or not kept, render(inner).markdown
        lossless["past" if _levels(inner) > DEPTH_MAX else "written"] += kept
    assert lossless["written"] > 100 and lossless["past"] == 0, lossless


def test_the_deepest_text_written_comes_back_and_a_level_more_is_refused() -> None:
    for kind in ("bulleted_list_item", "numbered_list_item", "to_do", "quote"):
        inner = block(kind, "end")
        for _ in range(DEPTH_MAX - 1):
            inner = block(kind, "x", children=[inner])
        assert _back([inner]) == (True, True), kind
        with pytest.raises(Refused, match="line .*nested deeper than 39 levels"):
            parse(render([block(kind, "x", children=[inner])]).markdown)


@pytest.mark.parametrize("sign", ["- ", "> "])
@pytest.mark.parametrize("depth", [READER_DEPTH - 1, READER_DEPTH, READER_DEPTH + 1, 150])
def test_text_past_the_bound_of_the_reader_is_refused_and_not_cut(sign: str, depth: int) -> None:
    """The reader drops what stands past its own bound: the refusal comes first."""
    with pytest.raises(Refused, match=f"body line 3: .*deeper than {DEPTH_MAX} levels"):
        parse("above\n\n" + sign * depth + "deep")


def test_text_far_past_what_is_written_is_read_whole() -> None:
    """The bound of a write takes nothing from what is read: the markdown of a
    deeper body holds all its text."""
    inner = block("bulleted_list_item", "end")
    for _ in range(3 * DEPTH_MAX):
        inner = block("bulleted_list_item", "x", children=[inner])
    read = render([inner])
    assert read.markdown.endswith("- end\n") and read.lossless is False


def test_blocks_side_by_side_are_no_depth() -> None:
    """More lists and quotes one after another than a write takes one in another."""
    for kind in ("bulleted_list_item", "quote"):
        wide = [block(kind, f"n{n}", children=[block(kind, "under")])
                for n in range(DEPTH_MAX + 5)]
        assert _back(wide) == (True, True), kind


@pytest.mark.parametrize("above", [0, 1, 7])
def test_too_deep_a_text_is_refused_by_the_line_that_is_too_deep(above: int) -> None:
    markdown = "above\n\n" * above + "\n\n".join(
        "  " * n + "- x" for n in range(DEPTH_MAX + 3))
    line = 2 * above + 2 * DEPTH_MAX + 1

    with pytest.raises(Refused, match=f"body line {line}: "):
        parse(markdown)


@pytest.mark.parametrize("markdown", ["[" * 3000, "![" * 3000, "[" * 3000 + "a](https://e.x)",
                                      "[" * 150 + "a" + "](https://e.x)" * 150])
def test_brackets_in_brackets_are_text_and_none_is_lost(markdown: str) -> None:
    (para,) = parse(markdown)
    runs = para["paragraph"]["rich_text"]
    read = "".join(r["text"]["content"] for r in runs)
    linked = [r for r in runs if r["text"].get("link")]
    assert len(read) + len("](https://e.x)" + "[") * len(linked) == len(markdown)


def test_an_item_with_no_text_keeps_its_children() -> None:
    blocks = [block("bulleted_list_item", children=[
        block("heading_3", "h", is_toggleable=False)])]
    assert render(blocks).markdown == "-\n  ### h\n"
    assert _back(blocks) == (True, True)
    under_paragraph = [block("bulleted_list_item", children=[block("paragraph", "p")])]
    assert _back(under_paragraph) == (False, False)


def test_a_heading_right_after_a_line_of_text_is_a_heading() -> None:
    made = parse("a\n# b\n\n> c\n# d\n")
    assert [b["type"] for b in made] == ["paragraph", "heading_1", "quote", "heading_1"]


def test_a_heading_ending_in_signs_of_its_close_keeps_them() -> None:
    blocks = [block("heading_2", "C #", is_toggleable=False)]
    assert render(blocks).markdown == "## C \\#\n"
    assert _back(blocks) == (True, True)


@pytest.mark.parametrize(("markdown", "said"), [
    ("# a\t#\n", "a"), ("# a \t##\t\n", "a"), ("# a\u00a0#\n", "a\u00a0#"), ("# a#\n", "a#"),
], ids=ascii)
def test_the_signs_that_close_a_heading_stand_after_a_space_or_a_tab(
    markdown: str, said: str
) -> None:
    assert _said(parse(markdown)) == said


def test_a_lone_carriage_return_ends_a_line() -> None:
    made = parse("# a\rb\r\r- c\r\n- d\r")
    assert [b["type"] for b in made] == [
        "heading_1", "paragraph", "bulleted_list_item", "bulleted_list_item"]
    assert [_said([b]) for b in made] == ["a", "b", "c", "d"]


def test_an_empty_line_inside_a_paragraph_is_not_lossless() -> None:
    assert _back([block("paragraph", "a\n\nb")]) == (False, False)


PAGE_HEX = "00000000000040008000000000000031"
PAGE_UUID = "00000000-0000-4000-8000-000000000031"
BLOCK_HEX = "00000000000040008000000000000032"


@pytest.mark.parametrize(("href", "taken"), [
    (f"/{PAGE_HEX}", True), (f"/{PAGE_HEX}#{BLOCK_HEX}", True), (f"/{PAGE_UUID}", False),
    ("//evil.example/x", False), ("#frag", False), (f"/{PAGE_HEX}#{BLOCK_HEX}x", False),
    ("file:///srv/plan", False), ("FILE:///srv/plan", False), ("javascript:alert(1)", False),
    ("vbscript:x", False), ("data:text/html,x", False), ("data:image/png;base64,AA", True),
    ("mailto:ada@example.com", True), ("files:x", True), ("obsidian://open?vault=a", True),
    ("/abc", False), ("/", False), ("//e.x", False), ("/../x", False),
    (f"/{PAGE_HEX}#x", False), (f"/{PAGE_HEX}?v=1", False), ("relative/page", False),
])
def test_a_link_from_notion_s_root_comes_back_only_as_notion_takes_it(
    href: str, taken: bool
) -> None:
    """Notion writes and gives back `/<32 hex>` and `/<32 hex>#<32 hex>` as they
    are; a uuid with hyphens, a query, any other path it answers 400, so
    `parse` refuses them and `render` is not lossless."""
    assert _back([block("paragraph", "see ", text("page", href=href))]) == (taken, taken)


@pytest.mark.parametrize("sign", ["x", "\U0001f600"], ids=["letters", "emoji"])
def test_a_link_longer_than_notion_takes_is_refused_by_its_line(sign: str) -> None:
    """Notion takes 2000 signs of a link and answers 400 to 2001, an emoji being two."""
    stem = "https://example.com/"
    held = stem + sign * ((2000 - len(stem)) // len(sign.encode("utf-16-le")) * 2)
    held += "x" * (2000 - len(held.encode("utf-16-le")) // 2)
    assert _back([block("paragraph", text("l", href=held))]) == (True, True)
    assert _back([block("paragraph", text("l", href=held + "x"))]) == (False, False)

    with pytest.raises(Refused) as refused:
        parse(f"a\n\n[l](<{held}x>)\n")

    assert refused.value.code == "invalid_value"
    assert "line 3" in refused.value.message and "2001" in refused.value.message
    assert len(refused.value.message) < 400


def test_a_link_comes_back_as_it_was_written() -> None:
    for href in ("https://example.com/a b(c)", "https://example.com/?a=1&amp;b=<2>\\"):
        blocks = [block("paragraph", text("l", href=href))]
        assert _back(blocks) == (True, True), href
        (para,) = parse(render(blocks).markdown)
        assert para["paragraph"]["rich_text"][0]["text"]["link"] == {"url": href}


def test_a_mark_inside_the_same_mark_keeps_it_to_the_end() -> None:
    (para,) = parse("**a **b** c**\n")
    runs = [(r["text"]["content"], r["annotations"]["bold"])
            for r in para["paragraph"]["rich_text"]]
    assert runs == [("a b c", True)]


@pytest.mark.parametrize(("info", "language"), [
    ("python extra", "python"), ("visual basic", "visual basic"), ("Rust {.x}", "rust"),
    ("Visual Basic title=x", "visual basic"), ("basic visual", "basic"),
    ("visual\tbasic", "plain text"), ("", "plain text"), ("c++20", "plain text"),
])
def test_the_language_of_code_is_the_longest_start_of_its_info_that_names_one(info: str, language: str) -> None:
    (code,) = parse(f"```{info}\nx\n```\n")
    assert code["code"]["language"] == language


# -- what is refused -----------------------------------------------------------


@pytest.mark.parametrize(("markdown", "line", "label"), [
    ("[1]: https://example.com\n\ntext\n", 1, "1"),
    ('text\n\n[ref]: /url "t"\n', 3, "ref"),
    ("- a\n\n  > [in]: /url\n", 3, "in"),
    ("[`a]: /url\n", 1, "`a"),
    ("a\u2028b\r\n\r\n[a]: /url\r\n", 3, "a"),
    ("[a]: /url\n===\n", 1, "a"),
    ("[a]:\n[b](https://example.com)\n", 1, "a"),
])
def test_a_link_reference_definition_is_refused_not_lost(
    markdown: str, line: int, label: str
) -> None:
    with pytest.raises(Refused) as refused:
        parse(markdown)
    assert refused.value.code == "invalid_value"
    assert f"body line {line}: a link reference definition [{label}]:" in refused.value.message


@pytest.mark.parametrize("before", ["", "- ", "> ", "above\n\n"])
def test_a_link_a_definition_could_be_read_in_is_a_link(before: str) -> None:
    """The colon and the bracket stand in a code span of the link's text."""
    (*_, last) = parse(before + "[`a]:b`](https://example.com/p)\n")
    (run,) = last[last["type"]]["rich_text"]
    assert run["text"] == {"content": "a]:b", "link": {"url": "https://example.com/p"}}
    assert run["annotations"]["code"] is True


@pytest.mark.parametrize(("markdown", "says"), [
    ("##### five\n", "level 5"),
    ("![i](https://example.com/i.png)\n", "image"),
    ("a <b>x</b>\n", "inline HTML"),
    ("<div>x</div>\n", "HTML"),
    ("<!-- notion:image 00000000-0000-4000-8000-000000000001 -->\n", "does not carry"),
    ("<!-- notion:image 00000000-0000-4000-8000-000000000001 --> A **chart**\n", "does not carry"),
    ('[l](https://example.com/ "title")\n', "title"),
    ("[x](relative/page)\n", "whole URL"),
    ("[x](/abc)\n", "whole URL"),
    ("[x](/)\n", "whole URL"),
    ("[x](//e.x)\n", "whole URL"),
    ("[x](/../x)\n", "whole URL"),
    ("[x](/00000000000040008000000000000031#x)\n", "whole URL"),
    ("| a | b |\n| --- | --- |\n| 1 | 2 |\n", "table"),
    ("| a |\n|---|\n", "table"),
    # Notion leaves the sign out and keeps an empty line, which no markdown reads back as.
    ("word\n\u200b\n", "empty line"),
    ("- one\n  \u200b\u0007\n  two\n", "empty line"),
    ("one\\\n&#32;\\\ntwo", "empty line"),
])
def test_what_the_subset_lacks_is_refused_by_its_line(markdown: str, says: str) -> None:
    with pytest.raises(Refused) as refused:
        parse("ok\n\n" + markdown)
    assert refused.value.code == "invalid_value"
    assert "body line 3" in refused.value.message and says in refused.value.message


def test_a_line_of_a_sign_notion_keeps_or_of_code_is_no_empty_line() -> None:
    for said in ("one\n\u00a0x\ntwo\n", "one\n`  `\ntwo\n", "\u200b\n", "a\u200bb\nc\n"):
        assert parse(said), said


def test_a_delimiter_row_left_of_an_item_ends_it_as_the_head_of_a_table() -> None:
    """As GitHub reads it: the row is not more of the item's text, so the table it
    heads is refused by the row's own line."""
    with pytest.raises(Refused) as refused:
        parse("- a\n|--:|\n  |--:|\n")
    assert "body line 2: a table" in refused.value.message


# -- the layout of an append ------------------------------------------------------


def _items(many: int, under: int, text: str = "c") -> str:
    """Items side by side with so many paragraphs under each."""
    return "\n\n".join(f"- item{k}\n\n" + "\n\n".join(f"  {text}{n}" for n in range(under))
                       for k in range(many))


def _sent(request: Request) -> int:
    """The bytes of the longest request that carries it: put after a block."""
    return len(wire({"children": request.children, "position": {
        "type": "after_block", "after_block": {"id": "00000000-0000-4000-8000-000000000001"}}}))


def test_a_block_that_does_not_fit_what_is_left_of_a_request_begins_the_next_one_whole() -> None:
    tree = parse(_items(12, 100))
    assert size(tree) == 1212

    first = next_request(tree)
    second = next_request(tree[first.taken:])

    assert (first.taken, first.blocks, first.later) == (9, 909, [])
    assert (second.taken, second.blocks, second.later) == (3, 303, [])
    assert [len(b["bulleted_list_item"]["children"])
            for b in first.children + second.children] == [100] * 12


@pytest.mark.parametrize("markdown", [
    ("\u0436" * 900 + "\n\n") * 100,          # one request, with no letter escaped
    ("\u0436" * 3000 + "\n\n") * 100,         # two
    ("\U0001f600" * 3000 + "\n\n") * 100,
    ('"\\\\' * 1500 + "\n\n") * 100,          # signs JSON writes as two
    ("**a**`b`[c](https://example.com/d) " * 24 + "\n\n") * 100,
    _items(60, 3, "\u0436" * 1900),
], ids=["cyrillic", "long", "emoji", "escaped", "marks", "nested"])
def test_no_request_is_of_more_bytes_than_one_takes_nor_than_it_is_reckoned(markdown: str) -> None:
    tree = parse(markdown)
    taken = 0
    while taken < len(tree):
        request = next_request(tree[taken:])
        assert request.taken > 0
        assert _sent(request) <= request.bytes + AROUND_BYTES <= REQUEST_BYTES_MAX
        taken += request.taken


def test_a_request_is_filled_to_the_byte() -> None:
    """Three paragraphs that take all the room of a request, and a byte more."""
    room = REQUEST_BYTES_MAX - AROUND_BYTES
    long = parse(("x" * 190_000 + "\n\n") * 2)
    left = room - next_request(long).bytes

    def over(signs: int) -> int:
        return next_request(parse("x" * signs)).bytes - left

    signs = left
    while over(signs):  # Each 2000 signs are a text object, with keys of its own.
        signs -= over(signs)

    full = next_request([*long, *parse("x" * signs)])
    past = next_request([*long, *parse("x" * (signs + 1))])

    assert (full.taken, full.bytes) == (3, room)
    assert past.taken == 2


# One paragraph of 499.5 KB: a request that keeps nothing for what goes around the blocks
# (`one_request`) holds it, one that keeps AROUND_BYTES does not.
NEARLY_WHOLE = "\u5b57" * 165_300


def _not_one_request(markdown: str) -> Refused:
    with pytest.raises(Refused) as said:
        one_request(parse(markdown))
    return said.value


def test_a_body_too_deep_for_one_request_and_within_its_bytes_is_refused_for_its_depth() -> None:
    assert next_request(parse(NEARLY_WHOLE), around=0).bytes > REQUEST_BYTES_MAX - AROUND_BYTES

    said = _not_one_request("- a\n\n  - b\n\n    - c\n\n      - d\n\n" + NEARLY_WHOLE)

    assert said.code == "invalid_value" and "nested deeper" in said.message, said.message


def test_a_body_too_long_for_one_request_names_no_block_that_fits_one() -> None:
    said = _not_one_request(NEARLY_WHOLE + "\n\n" + "x" * 1500)

    assert said.message.startswith("body is ") and str(REQUEST_BYTES_MAX) in said.message


def test_a_request_holds_two_levels_under_the_top_one() -> None:
    request = next_request(parse("- a\n\n  - b\n\n    - c\n\n      - d\n"))

    (a,) = request.children
    (b,) = a["bulleted_list_item"]["children"]
    (c,) = b["bulleted_list_item"]["children"]
    assert "children" not in c["bulleted_list_item"]
    assert [(path, len(kids)) for path, kids in request.later] == [((0, 0, 0), 1)]


# -- more round trips --------------------------------------------------------------


@pytest.mark.parametrize("href", [
    "https://example.com/a\\b",          # a backslash before a letter
    "https://example.com/a\\*b",         # one CommonMark would read as an escape
    "https://example.com/?q=&amp;x",     # an entity CommonMark would decode
    "https://example.com/?q=&#38;x",     # a numeric one
    "https://example.com/a>b",           # a sign that closes <...>
])
def test_a_link_with_what_commonmark_reads_otherwise_comes_back_the_same(href: str) -> None:
    blocks = [block("paragraph", text("l", href=href))]

    assert _back(blocks) == (True, True), render(blocks).markdown
    (para,) = parse(render(blocks).markdown)
    assert para["paragraph"]["rich_text"][0]["text"]["link"] == {"url": href}


@pytest.mark.parametrize(("line", "checked"), [
    ("- [X] done\n", True), ("- [x] done\n", True), ("- [ ] open\n", False)])
def test_a_task_box_is_checked_by_x_of_either_case(line: str, checked: bool) -> None:
    (todo,) = parse(line)

    assert todo["type"] == "to_do" and todo["to_do"]["checked"] is checked


@pytest.mark.parametrize("markdown", [
    "[](https://example.com/p)\n", "ok\n\n[](https://example.com/q)\n",
    "text before [](https://example.com/r)\n"])
def test_a_link_with_no_text_is_refused_by_its_line_not_lost(markdown: str) -> None:
    with pytest.raises(Refused) as refused:
        parse(markdown)

    line = markdown.count("\n")
    assert f"body line {line}: a link with no text" in refused.value.message


@pytest.mark.parametrize("runs", [
    (text("a ", bold=True), text("x", bold=True, code=True), text(" b", bold=True)),
    (text("a", bold=True), text("x", bold=True, code=True)),
    (text("x", bold=True, code=True), text("b", bold=True)),
    (text("a ", italic=True), text("x", italic=True, code=True)),
    (text("a ", strikethrough=True), text("x", strikethrough=True, code=True)),
    (text("a ", bold=True), text("b", bold=True, italic=True), text(" c", bold=True)),
    (text("a ", italic=True), text("b", bold=True, italic=True)),
    (text("a", bold=True, italic=True), text(" b", italic=True)),
    (text("a ", strikethrough=True), text("b", strikethrough=True, bold=True)),
    (text("a", italic=True), text("x", italic=True, code=True)),
    (text("a", strikethrough=True), text("x", strikethrough=True, code=True)),
    (text("a", bold=True), text("b", bold=True, italic=True), text("c", bold=True)),
    (text("a", italic=True), text("b", bold=True, italic=True)),
    # The italic, which lasts longer, has to open first: `***a**b*`.
    (text("a", bold=True, italic=True), text("b", italic=True)),
])
def test_neighbours_that_share_a_mark_come_back(runs: tuple) -> None:
    """Each run in its own pair of signs made `**a****b**`, which reads as stars."""
    assert _back([block("paragraph", *runs)]) == (True, True)


def test_every_three_neighbours_rendered_lossless_come_back() -> None:
    marks: list[dict[str, Any]] = [dict(zip(("bold", "italic", "strikethrough", "code"), on))
             for on in itertools.product((False, True), repeat=4)]
    lossless = 0
    for words in (("a", "b", "c"), ("a ", "(b)", " c"), ("a.", "b", ".c")):
        for chosen in itertools.product(marks, repeat=3):
            runs = [text(w, **m) for w, m in zip(words, chosen)]
            kept, same = _back([block("paragraph", *runs)])
            assert same or not kept, render([block("paragraph", *runs)]).markdown
            lossless += kept
    assert lossless > 4000
