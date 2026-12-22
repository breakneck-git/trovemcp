"""The text of a body as it is read (`body.visible`): what a search looks into.

A word or a phrase seen in one block is in it whatever its marks and signs, and
so are the addresses of the links and the language of code. Every text is
invented.
"""

from __future__ import annotations

import random
from typing import Any

import pytest
from test_body import block, other, text

from trove.body import EMPTY_PARAGRAPH, render, visible

SIGNS = ["snake_case", "a[0] = b", r"C:\temp", "R&D", "x < y", "2*3", "a|b", "~x~", "<br>",
         "&amp;", "# no heading", "1. no item", "- no item", "[x] no tick", "`tick`",
         "[label]: https://example.com", "<!-- no comment -->", EMPTY_PARAGRAPH]


def seen(*blocks: dict[str, Any]) -> str:
    return visible(render(blocks).markdown)


def table(*rows: list[Any], header: bool = False) -> dict[str, Any]:
    """Each cell a text or a list of runs."""
    def cell(runs: Any) -> list[dict[str, Any]]:
        return [text(r) if isinstance(r, str) else r
                for r in (runs if isinstance(runs, list) else [runs])]

    return {**other("table", {"table_width": len(rows[0]), "has_column_header": header}),
            "children": [other("table_row", {"cells": [cell(c) for c in row]}) for row in rows]}


def hosted(kind: str, *caption: str, name: str | None = None) -> dict[str, Any]:
    return other(kind, {"type": "file", "file": {"url": "https://example.com/signed"},
                        "caption": [text(c) for c in caption], **({"name": name} if name else {})})


# -- text and its signs -----------------------------------------------------------


@pytest.mark.parametrize("words", SIGNS)
@pytest.mark.parametrize("kind", ["paragraph", "heading_2", "bulleted_list_item",
                                  "numbered_list_item", "to_do", "quote", "code", "toggle",
                                  "callout"])
def test_a_sign_in_the_text_is_read_as_itself(kind: str, words: str) -> None:
    assert seen(block(kind, words)) == words


def test_blocks_and_their_children_are_lines_with_no_marker() -> None:
    assert seen(
        block("heading_1", "Head"),
        block("bulleted_list_item", "one\ntwo", children=[
            block("to_do", "ticked", checked=True), block("to_do", "open", checked=False),
            block("to_do", checked=True)]),
        block("paragraph"), other("divider"), other("table_of_contents"),
        block("quote", "said", children=[block("numbered_list_item", "first")]),
    ) == "Head\none\ntwo\nticked\nopen\nsaid\nfirst"


@pytest.mark.parametrize("marks", [
    {"bold": True}, {"italic": True}, {"strikethrough": True}, {"code": True},
    {"bold": True, "italic": True}, {"underline": True, "color": "red"},
    {"href": "https://example.com/p"}, {"href": "https://example.com/p", "bold": True},
])
def test_a_phrase_across_a_marked_word_is_whole(marks: dict[str, Any]) -> None:
    assert seen(block("paragraph", "call ", text("Alice", **marks), " today")).splitlines()[0] \
        == "call Alice today"


def test_a_letter_written_as_a_character_reference_is_the_letter() -> None:
    assert seen(block("paragraph", "a", text("(b)", bold=True), "c")) == "a(b)c"


def test_a_link_that_starts_as_a_reference_definition_keeps_the_paragraph() -> None:
    link = text("]:x", code=True, href="https://example.com/p")
    assert seen(block("paragraph", link, "\nafter")) == "]:x\nafter\nhttps://example.com/p"


# -- addresses, code, files --------------------------------------------------------


@pytest.mark.parametrize("url", [
    "https://example.com/a_b?x=(1)&y=<2>", "https://example.com/a b\\c|d", "/" + "0a" * 16,
    # The schemes a page of HTML must not link to: the text is still the link's.
    "file:///srv/plan", "javascript:x", "data:text/html,x", "vbscript:x",
])
def test_the_address_of_a_link_is_a_line_after_the_text_of_its_block(url: str) -> None:
    assert seen(block("paragraph", "see ", text("the_plan", href=url), " now"),
                block("paragraph", "next")) == f"see the_plan now\n{url}\nnext"


def test_code_is_whole_after_its_language() -> None:
    code = "def f_x():\n\n    return a[0]  # `b`"
    assert seen(block("code", code, language="python")) == f"python\n{code}"
    assert seen(block("code", code, language="plain text")) == code


def test_a_file_is_its_caption_or_its_name() -> None:
    assert seen(hosted("image", "cap_x R&D")) == "cap_x R&D"
    assert seen(hosted("pdf")) == ""
    # `render` escapes no start of a block in a name: it is a line of text all the same.
    for name in ("1. plan_a.pdf", "# plan.pdf", "- plan.pdf", "    plan.pdf"):
        assert seen(hosted("file", name=name)) == name.strip()


@pytest.mark.parametrize("kind", ["image", "bookmark"])
def test_a_file_elsewhere_is_its_caption_and_its_address(kind: str) -> None:
    url = "https://example.com/a_b.png"
    payload = {"type": "external", "external": {"url": url}, "url": url,
               "caption": [text("cap_x "), text("bold_y", bold=True)]}
    assert seen(other(kind, payload)) == f"cap_x bold_y\n{url}"


# -- tables ------------------------------------------------------------------------


def test_a_row_is_its_cells_then_their_addresses() -> None:
    url = "https://example.com/a|b"
    assert seen(table(["Name", "Note"],
                      [["snake_", text("case", bold=True)], "c|d\ne"],
                      [text("x|y", code=True), text("<br>", code=True)],
                      [text("here", href=url), "last"], header=True)) == (
        f"Name | Note\nsnake_case | c|d e\nx|y | <br>\nhere | last\n{url}")


def test_a_row_with_no_text_is_no_line() -> None:
    assert seen(table(["a", ""], ["", ""])) == "a | "


# -- depth -------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["bulleted_list_item", "quote", "to_do"])
def test_a_block_nested_deep_is_read(kind: str) -> None:
    """The reader's own bound, 20 levels of tokens, is ten of a list."""
    tree = block(kind, "level 60")
    for level in range(59, 0, -1):
        tree = block(kind, f"level {level}", children=[tree])
    assert seen(tree).splitlines() == [f"level {n}" for n in range(1, 61)]


DEEP = 1500


@pytest.mark.parametrize("marker", ["> ", "- ", "1. ", "> - ", "- > "])
def test_no_depth_of_blocks_is_too_deep(marker: str) -> None:
    """Far past the depth at which a reader that calls itself runs out of stack."""
    assert visible(marker * DEEP + "snake\\_case **Alice** today\n\nafter") \
        == "snake_case Alice today\nafter"


def test_what_follows_a_block_past_the_depth_is_read_in_its_place() -> None:
    depth = 40
    lines = ["  " * n + f"- [x] level\\_{n}" for n in range(depth)]
    inner = "  " * depth
    lines += ["", inner + "```python", inner + "a\\_b", "", inner + "  c", inner + "```", "",
              "  " * 30 + "- [ ] back", "", "- end"]
    assert visible("\n".join(lines)).splitlines() == [
        *(f"level_{n}" for n in range(depth)), "python", "a\\_b", "", "  c", "back", "end"]


@pytest.mark.parametrize("markdown", [
    "[" * DEEP + "deep", "[" * DEEP + "deep" + "]" * DEEP,
    "[" * DEEP + "deep" + "](u)" * DEEP, "![" * DEEP + "deep" + "](u)" * DEEP,
    "| a |\n| --- |\n| " + "[" * DEEP + "deep" + "](u)" * DEEP + " |",
    "<!-- x --> " + "[" * DEEP + "deep" + "](u)" * DEEP,
], ids=["open", "closed", "links", "images", "cell", "after a placeholder"])
def test_no_depth_of_brackets_in_a_line_is_too_deep(markdown: str) -> None:
    found = visible(markdown + "\n\nafter")
    assert "deep" in found and found.endswith("\nafter")


# -- at random ---------------------------------------------------------------------


def _parts(runs: list[dict[str, Any]]) -> list[str]:
    """The lines of the text as Notion shows them, less the spaces at their ends."""
    lines = "".join(r["plain_text"] for r in runs).split("\n")
    return [line.strip(" \t") for line in lines]


def test_the_text_of_a_random_block_is_in_it_wherever_it_stands() -> None:
    """Text `render` carries whole (`lossless`) is found in each kind of block, and
    so in those rendered only to be read."""
    rng = random.Random(20261223)
    atoms = [*"ab *_`~[]()<>&\\#-+=.!|:\t\n\u00a0\u20ac\u00ab1", "word", "&amp;", "]:", "- [ ]",
             "[x]", "<br>", "<!--", "-->", "---", "```", "https://example.com"]
    urls = [*[None] * 6, "https://example.com/p", "https://example.com/a b(c)<d>|e",
            "file:///a_b"]
    marks: list[dict[str, bool]] = [
        {}, {}, {"bold": True}, {"italic": True}, {"strikethrough": True}, {"code": True},
        {"bold": True, "italic": True}]
    carried = 0
    for _ in range(700):
        runs = [text("".join(rng.choice(atoms) for _ in range(rng.randint(1, 5))),
                     href=rng.choice(urls), **rng.choice(marks))
                for _ in range(rng.randint(1, 4))]
        if not render([block("paragraph", *runs)]).lossless:
            continue
        carried += 1
        inside = block("bulleted_list_item", "x", children=[block("paragraph", *runs)])
        for where in (block("paragraph", *runs), inside,
                      block("heading_2", *runs, is_toggleable=False),
                      block("to_do", *runs, checked=True), block("quote", *runs),
                      block("callout", *runs), block("toggle", *runs, children=[inside]),
                      table(["x", runs])):
            found = seen(block("paragraph", "before"), where, block("paragraph", "after"))
            markdown = render([where]).markdown
            assert found.startswith("before\n") and found.endswith("\nafter"), markdown
            for part in _parts(runs):
                assert part in found, (part, markdown)
            for run in runs:
                if run["href"] and run["plain_text"].strip(" \t\n"):
                    assert run["href"] in found, markdown
    assert carried > 250
