"""A page body read as markdown: the blocks
of a page, children attached, rendered as markdown in the subset the converter
writes back, with `body_version` over the normalized tree and `lossless` false
where the markdown cannot carry the block. Every id and text is invented.
"""

from __future__ import annotations

import itertools
from typing import Any

from trove.body import DEPTH_MAX, render

_N = itertools.count(1)


def _id() -> str:
    return f"00000000-0000-4000-c000-{next(_N):012d}"


def text(content: str, *, href: str | None = None, **marks: Any) -> dict[str, Any]:
    annotations = {"bold": False, "italic": False, "strikethrough": False,
                   "underline": False, "code": False, "color": "default"}
    annotations.update(marks)
    return {"type": "text", "text": {"content": content, "link": {"url": href} if href else None},
            "annotations": annotations, "plain_text": content, "href": href}


def block(kind: str, *runs: dict[str, Any] | str, children: list[dict] | None = None,
          **fields: Any) -> dict[str, Any]:
    rich = [text(r) if isinstance(r, str) else r for r in runs]
    body: dict[str, Any] = {"rich_text": rich, "color": "default", **fields}
    out = {"object": "block", "id": _id(), "type": kind, kind: body,
           "has_children": bool(children), "created_time": "2026-01-01T00:00:00.000Z",
           "last_edited_time": "2026-01-01T00:00:00.000Z", "in_trash": False}
    if children:
        out["children"] = children
    return out


def other(kind: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"object": "block", "id": _id(), "type": kind, kind: payload or {},
            "has_children": False}


def md(*blocks: dict[str, Any]) -> str:
    return render(list(blocks)).markdown


# -- blocks of the subset -----------------------------------------------------


def test_paragraphs_are_separated_by_a_blank_line() -> None:
    assert md(block("paragraph", "One"), block("paragraph", "Two")) == "One\n\nTwo\n"


def test_headings_one_to_four() -> None:
    assert md(*(block(f"heading_{n}", f"H{n}", is_toggleable=False) for n in (1, 2, 3, 4))) == (
        "# H1\n\n## H2\n\n### H3\n\n#### H4\n"
    )


def test_lists_and_to_dos_nest_by_the_width_of_their_marker() -> None:
    body = md(
        block("bulleted_list_item", "a", children=[block("bulleted_list_item", "a1")]),
        block("numbered_list_item", "b", children=[block("paragraph", "b text")]),
        block("to_do", "c", checked=True),
        block("to_do", "d", checked=False),
    )
    assert body == "- a\n\n  - a1\n\n1. b\n\n   b text\n\n- [x] c\n\n- [ ] d\n"


def test_a_quote_carries_its_children_inside() -> None:
    body = md(block("quote", "said\ntwice", children=[block("bulleted_list_item", "item")]))
    assert body == "> said\n> twice\n>\n> - item\n"


def test_code_keeps_its_language_and_a_fence_longer_than_its_backticks() -> None:
    body = md(
        block("code", "print(1)\n```", language="python", caption=[]),
        block("code", "plain", language="plain text", caption=[]),
    )
    assert body == "````python\nprint(1)\n```\n````\n\n```\nplain\n```\n"


def test_a_divider_is_a_rule() -> None:
    assert md(block("paragraph", "a"), other("divider"), block("paragraph", "b")) == (
        "a\n\n---\n\nb\n"
    )


def test_an_empty_paragraph_is_kept_as_its_own_tag() -> None:
    assert md(block("paragraph", "a"), block("paragraph"), block("paragraph", "b")) == (
        "a\n\n<empty-block/>\n\nb\n"
    )


# -- inline -------------------------------------------------------------------


def test_marks_and_links_are_markdown() -> None:
    body = md(block(
        "paragraph",
        text("bold", bold=True), " ", text("slant", italic=True), " ",
        text("gone", strikethrough=True), " ", text("x()", code=True), " ",
        text("site", href="https://example.com/a"),
    ))
    assert body == "**bold** *slant* ~~gone~~ `x()` [site](https://example.com/a)\n"


def test_runs_with_the_same_marks_are_one_span_and_spaces_stay_outside() -> None:
    body = md(block("paragraph", "a", text(" b", bold=True), text("c ", bold=True), "d"))
    assert body == "a **bc** d\n"


def test_signs_markdown_would_read_are_escaped() -> None:
    body = md(block("paragraph", "a*b_c [d] `e` <f> ~g~ \\h &i |j"),
              block("paragraph", "# not\n- a heading\n1. nor\n> a list"))
    assert body == (
        "a\\*b\\_c \\[d\\] \\`e\\` \\<f\\> \\~g\\~ \\\\h \\&i \\|j\n\n"
        "\\# not\n\\- a heading\n1\\. nor\n\\> a list\n"
    )


def test_a_colon_is_escaped_only_in_a_line_that_would_make_a_table() -> None:
    assert md(block("paragraph", ":-) a: b\n:- c\n:--")) == ":-) a: b\n:- c\n\\:--\n"


def test_a_code_span_holding_backticks_takes_a_longer_fence() -> None:
    assert md(block("paragraph", text("a`b", code=True))) == "``a`b``\n"


# -- what the markdown cannot carry --------------------------------------------


def test_a_block_with_nothing_to_read_is_a_placeholder_and_not_lossless() -> None:
    page = other("child_page", {"title": "Sub"})
    equation = other("equation", {"expression": "e=mc^2"})
    body = render([block("paragraph", "a"), page, equation])
    assert body.markdown == (
        f"a\n\n<!-- notion:child_page {page['id']} -->\n\n"
        f"<!-- notion:equation {equation['id']} -->\n"
    )
    assert body.lossless is False


def test_a_toggle_heading_is_its_heading_and_its_children_but_not_lossless() -> None:
    heading = block("heading_2", "T", is_toggleable=True,
                    children=[block("paragraph", "inside")])
    body = render([heading])
    assert body.markdown == "## T\n\ninside\n"
    assert body.lossless is False


def test_a_paragraph_with_children_is_the_paragraph_and_its_children_but_not_lossless() -> None:
    para = block("paragraph", "p", children=[block("paragraph", "under")])
    body = render([para])
    assert body.markdown == "p\n\nunder\n"
    assert body.lossless is False


def test_a_toggle_is_its_line_and_its_children_but_not_lossless() -> None:
    toggle = block("toggle", "Details", children=[block("bulleted_list_item", "hidden")])
    body = render([toggle])
    assert body.markdown == "Details\n\n- hidden\n"
    assert body.lossless is False


def _row(*cells: str) -> dict[str, Any]:
    return other("table_row", {"cells": [[text(c)] for c in cells]})


def test_a_table_is_a_gfm_table_but_not_lossless() -> None:
    table = other("table", {"table_width": 2, "has_column_header": True,
                            "has_row_header": False})
    table["children"] = [_row("Name", "Status"), _row("a|b", "Done"), _row("c", "")]
    body = render([table])
    assert body.markdown == (
        "| Name | Status |\n| --- | --- |\n| a\\|b | Done |\n| c |  |\n"
    )
    assert body.lossless is False


def test_a_table_without_a_header_row_has_an_empty_one() -> None:
    table = other("table", {"table_width": 2, "has_column_header": False})
    table["children"] = [_row("x", "y")]
    assert md(table) == "|  |  |\n| --- | --- |\n| x | y |\n"


def _cells(markdown: str) -> list[list[str]]:
    """The text of each cell of a GFM table, as a GFM reader reads it."""
    from markdown_it import MarkdownIt

    tokens = MarkdownIt("commonmark").enable("table").parse(markdown)
    rows: list[list[str]] = []
    for tok in tokens:
        if tok.type == "tr_open":
            rows.append([])
        elif tok.type == "inline":
            rows[-1].append("".join(c.content for c in tok.children or []))
    return rows


def test_a_pipe_in_a_code_span_or_a_link_of_a_cell_keeps_the_row_whole() -> None:
    table = other("table", {"table_width": 2, "has_column_header": True})
    piped = other("table_row", {"cells": [
        [text("a|b "), text("code | x", code=True), text(" "),
         text("li|nk", href="https://example.com/?q=a|b")],
        [text("z")],
    ]})
    table["children"] = [_row("h", "i"), piped]
    body = render([table])
    assert _cells(body.markdown) == [["h", "i"], ["a|b code | x li|nk", "z"]]
    assert "https://example.com/?q=a%7Cb" in _html(body.markdown)


def _html(markdown: str) -> str:
    from markdown_it import MarkdownIt

    return MarkdownIt("commonmark").enable("table").render(markdown)


def test_a_callout_is_a_quote_with_its_icon_and_children_but_not_lossless() -> None:
    callout = block("callout", "Note this", icon={"type": "emoji", "emoji": "\N{ELECTRIC LIGHT BULB}"},
                    children=[block("paragraph", "more")])
    body = render([callout])
    assert body.markdown == "> \N{ELECTRIC LIGHT BULB} Note this\n>\n> more\n"
    assert body.lossless is False


def test_columns_are_their_content_one_after_another_but_not_lossless() -> None:
    left = other("column", {})
    left["children"] = [block("paragraph", "left")]
    right = other("column", {})
    right["children"] = [block("heading_3", "right", is_toggleable=False)]
    columns = other("column_list", {})
    columns["children"] = [left, right]
    body = render([columns])
    assert body.markdown == "left\n\n### right\n"
    assert body.lossless is False


def test_an_image_and_a_file_are_links_with_their_caption_but_not_lossless() -> None:
    image = other("image", {"type": "external", "external": {"url": "https://example.com/i.png"},
                            "caption": [text("A chart")]})
    pdf = other("pdf", {"type": "external", "external": {"url": "https://files.example.com/d.pdf"},
                        "caption": [], "name": "d.pdf"})
    video = other("video", {"type": "external", "external": {"url": "https://example.com/v"},
                            "caption": []})
    body = render([image, pdf, video])
    assert body.markdown == (
        "![A chart](https://example.com/i.png)\n\n[d.pdf](https://files.example.com/d.pdf)\n\n"
        "[video](https://example.com/v)\n"
    )
    assert body.lossless is False


_SIGNED = ("https://prod-files-secure.s3.us-west-2.amazonaws.com/space/file/chart.png"
           "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature={}")


def hosted(kind: str, signature: str, **payload: Any) -> dict[str, Any]:
    return other(kind, {"type": "file", "file": {"url": _SIGNED.format(signature),
                                                 "expiry_time": "2026-01-01T01:00:00.000Z"},
                        "caption": [], **payload})


def test_a_file_hosted_by_notion_is_its_placeholder_and_caption_not_its_signed_url() -> None:
    # A file Notion hosts comes with a URL signed for an hour: the body holds
    # no URL of it, only the block and what it is called.
    image = hosted("image", "aaa", caption=[text("A "), text("chart", bold=True)])
    external = other("image", {"type": "external", "external": {"url": "https://example.com/i.png"},
                               "caption": [text("Logo")]})
    bookmark = other("bookmark", {"url": "https://example.com/page", "caption": []})
    body = render([image, external, bookmark])
    assert body.markdown == (
        f"<!-- notion:image {image['id']} --> A **chart**\n\n"
        "![Logo](https://example.com/i.png)\n\n[bookmark](https://example.com/page)\n"
    )
    assert "X-Amz" not in body.markdown and "amazonaws" not in body.markdown
    assert body.lossless is False
    resigned = {**image, "image": {**image["image"], "file": {"url": _SIGNED.format("bbb"),
                                                              "expiry_time": "2026-01-01T02:00:00.000Z"}}}
    assert render([resigned, external, bookmark]).version == body.version


def test_a_hosted_file_is_called_by_its_name_or_by_nothing() -> None:
    named = hosted("pdf", "aaa", name="d.pdf")
    upload = other("file", {"type": "file_upload", "file_upload": {"id": "upload-1"},
                            "caption": [], "name": "notes.txt"})
    bare = hosted("video", "aaa")
    assert md(named, upload, bare) == (
        f"<!-- notion:pdf {named['id']} --> d.pdf\n\n"
        f"<!-- notion:file {upload['id']} --> notes.txt\n\n"
        f"<!-- notion:video {bare['id']} -->\n"
    )


def test_a_file_of_a_type_notion_adds_later_is_hosted_not_a_link() -> None:
    # A link is only `external` (or a bare url): any other type is Notion's own.
    later = other("image", {"type": "notion_hosted_v2",
                            "notion_hosted_v2": {"url": _SIGNED.format("ccc")},
                            "caption": [], "name": "chart.png"})
    assert md(later) == f"<!-- notion:image {later['id']} --> chart.png\n"


def test_a_link_in_a_caption_is_its_text_no_link_in_the_link() -> None:
    bookmark = other("bookmark", {"url": "https://example.com/page",
                                  "caption": [text("see "), text("x", href="https://example.com/u")]})
    markdown = render([bookmark]).markdown
    assert markdown == "[see x](https://example.com/page)\n"
    assert _html(markdown).count("<a ") == 1


def test_a_block_rendered_for_reading_inside_a_list_item_is_indented() -> None:
    toggle = block("toggle", "t", children=[block("paragraph", "deep")])
    item = block("bulleted_list_item", "item", children=[toggle])
    body = render([item])
    assert body.markdown == "- item\n\n  t\n\n  deep\n"
    assert body.lossless is False


def test_a_block_markdown_does_not_carry_moves_the_version_by_what_it_holds() -> None:
    # The version holds such a block by its id, its children and its content
    # as Notion gives it, less a signed link: not only by what is read of it.
    image = other("image", {"type": "external", "external": {"url": "https://example.com/1"},
                            "caption": []})
    moved = {**image, "image": {"type": "external", "external": {"url": "https://example.com/2"},
                                "caption": []}}
    assert render([image]).version != render([moved]).version


def test_colour_underline_and_mentions_show_their_text_but_are_not_lossless() -> None:
    mention = {"type": "mention", "mention": {"type": "user", "user": {"id": _id()}},
               "annotations": text("")["annotations"], "plain_text": "@Someone", "href": None}
    for runs, colour in (
        ((text("u", underline=True),), "default"),
        ((text("c", color="red"),), "default"),
        (("plain",), "blue_background"),
        ((mention,), "default"),
    ):
        body = render([block("paragraph", *runs, color=colour)])
        assert body.lossless is False, runs
    assert render([block("paragraph", mention)]).markdown == "@Someone\n"


def test_the_subset_alone_is_lossless() -> None:
    body = render([
        block("heading_1", "T", is_toggleable=False),
        block("paragraph", text("b", bold=True), " and ", text("l", href="https://example.com/")),
        block("bulleted_list_item", "x", children=[block("to_do", "y", checked=False)]),
        block("code", "z", language="go", caption=[]),
        other("divider"),
    ])
    assert body.lossless is True


# -- body_version --------------------------------------------------------------


def test_the_version_ignores_ids_and_times() -> None:
    assert render([block("paragraph", "a")]).version == render([block("paragraph", "a")]).version


def test_the_version_moves_with_what_the_body_holds() -> None:
    base = render([block("paragraph", "a"), block("to_do", "t", checked=False)]).version
    for changed in (
        [block("paragraph", "b"), block("to_do", "t", checked=False)],
        [block("paragraph", text("a", bold=True)), block("to_do", "t", checked=False)],
        [block("paragraph", text("a", href="https://example.com/")),
         block("to_do", "t", checked=False)],
        [block("paragraph", text("a", color="red")), block("to_do", "t", checked=False)],
        [block("paragraph", "a"), block("to_do", "t", checked=True)],
        [block("quote", "a"), block("to_do", "t", checked=False)],
        [block("paragraph", "a", children=[block("to_do", "t", checked=False)])],
    ):
        assert render(changed).version != base, changed


def test_a_placeholder_moves_the_version_by_its_id() -> None:
    assert render([other("image")]).version != render([other("image")]).version


def test_runs_split_differently_are_the_same_version() -> None:
    assert render([block("paragraph", "ab")]).version == render(
        [block("paragraph", "a", "b")]
    ).version


def test_code_differing_only_in_indent_is_another_version() -> None:
    def version(code: str) -> str:
        return render([block("code", code, language="python", caption=[])]).version

    assert version("if x:\n    return 1") != version("if x:\nreturn 1")
    assert version("x = 1  ") != version("x = 1")
    assert md(block("code", "if x:\n    return 1  ", language="python", caption=[])) == (
        "```python\nif x:\n    return 1  \n```\n"
    )


def test_code_split_into_runs_differently_is_the_same_version() -> None:
    def version(*runs: str) -> str:
        return render([block("code", *runs, language="go", caption=[])]).version

    assert version("a := ", "1") == version("a := 1")


def test_a_change_inside_a_nested_item_moves_the_version() -> None:
    def version(inner: str) -> str:
        return render([block("bulleted_list_item", "a",
                             children=[block("bulleted_list_item", inner)])]).version

    assert version("one") != version("two")


def test_the_language_of_code_moves_the_version() -> None:
    def version(language: str) -> str:
        return render([block("code", "x", language=language, caption=[])]).version

    assert version("python") != version("go")


# -- emphasis that CommonMark would not read back --------------------------------


def test_emphasis_inside_a_word_flanks_and_is_lossless() -> None:
    for runs, expected in (
        (("x", text("b", bold=True), "y"), "x**b**y\n"),
        (("pre", text("x", strikethrough=True), "post"), "pre~~x~~post\n"),
        ((text("(b)", bold=True), " c"), "**(b)** c\n"),
        ((text("b", bold=True, italic=True),), "***b***\n"),
        (("a", text("b", bold=True, italic=True), "c"), "a***b***c\n"),
        # A no-break space at a line's edge is a character reference: it flanks.
        ((text("\u00a0b", bold=True),), "**&#xA0;b**\n"),
        (("\u00a0a\u00a0",), "&#xA0;a&#xA0;\n"),
        (("a ", text("l", href="https://example.com/", bold=True), " b"),
         "a [**l**](https://example.com/) b\n"),
    ):
        body = render([block("paragraph", *runs)])
        assert (body.markdown, body.lossless) == (expected, True), runs


# -- the first block markdown does not carry ----------------------------------------


def _lost(*blocks: dict[str, Any]) -> tuple[str, str] | None:
    body = render(blocks)
    assert body.lossless is (body.lost is None)
    return body.lost


def _named(one: dict[str, Any]) -> tuple[str, str]:
    return one["id"], one["type"]


def test_a_lossless_body_names_no_block() -> None:
    assert _lost(block("paragraph", "a"), block("quote", "b", children=[
        block("to_do", "c", checked=True)])) is None


def test_the_first_block_markdown_does_not_carry_is_named() -> None:
    first, second = block("callout", "note"), other("image")
    assert _lost(block("paragraph", "a"), first, second) == _named(first)


def test_the_block_named_is_the_one_that_is_not_carried_not_the_one_around_it() -> None:
    deep = block("paragraph", text("u", underline=True))
    around = block("quote", "q", children=[
        block("bulleted_list_item", "fine", children=[block("paragraph", "x"), deep])])
    assert _lost(around, block("callout", "later")) == _named(deep)


def test_a_block_not_carried_itself_is_named_and_not_its_children() -> None:
    for own in (block("quote", "q", color="red", children=[block("paragraph", "fine")]),
                block("toggle", "t", children=[block("paragraph", "fine")]),
                # Markdown would read the paragraph under it as its own text.
                block("quote", children=[block("paragraph", "fine")]),
                block("bulleted_list_item", children=[block("paragraph", "fine")])):
        assert _lost(block("paragraph", "a"), own) == _named(own)


def test_an_item_that_says_where_its_list_starts_is_named() -> None:
    item = block("numbered_list_item", "n", list_start_index=4)
    assert _lost(block("numbered_list_item", "a"), item) == _named(item)


def test_the_first_block_too_deep_is_named() -> None:
    tree = deepest = block("bulleted_list_item", "x")
    for _ in range(DEPTH_MAX):
        tree = block("bulleted_list_item", "x", children=[tree])
    assert _lost(tree) == _named(deepest)
