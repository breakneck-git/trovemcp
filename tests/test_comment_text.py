"""The text of a comment: markdown read by the body's
converter, the inline subset only — what `parse` makes inside a paragraph —
into the `rich_text` of `POST /v1/comments`. Block markup is refused by
its line. Every text is invented.
"""

from __future__ import annotations

import pytest
from test_body_after_write import CUT

from trove.body import inline
from trove.write_base import (
    Refused,
)

LEAVES_OUT = "for Notion leaves such a character out of a text"


def test_marks_and_a_link_become_the_rich_text_of_a_comment() -> None:
    rich, _cut = inline("plain **bold** *it* ~~s~~ `c` [l](https://example.com/p)")

    assert [(r["text"]["content"], {k for k, v in r.get("annotations", {}).items() if v},
             (r["text"].get("link") or {}).get("url")) for r in rich] == [
        ("plain ", set(), None), ("bold", {"bold"}, None), (" ", set(), None),
        ("it", {"italic"}, None), (" ", set(), None), ("s", {"strikethrough"}, None),
        (" ", set(), None), ("c", {"code"}, None), (" ", set(), None),
        ("l", set(), "https://example.com/p"),
    ]


def test_a_line_break_inside_the_text_is_kept() -> None:
    (run,), _cut = inline("one\ntwo")

    assert run["text"]["content"] == "one\ntwo"


@pytest.mark.parametrize("text", ["", "   \n"])
def test_an_empty_text_is_refused(text: str) -> None:
    with pytest.raises(Refused) as refused:
        inline(text)
    assert refused.value.code == "invalid_value" and "text" in refused.value.message


@pytest.mark.parametrize("sign", CUT, ids=ascii)
@pytest.mark.parametrize("text", ["{}", " {}\n", "{} {}", "`{}`"])
def test_a_text_notion_leaves_nothing_of_is_refused_as_an_empty_one(text: str, sign: str) -> None:
    with pytest.raises(Refused, match="text must be the comment, not empty"):
        inline(text.replace("{}", sign))


@pytest.mark.parametrize("text", ["\u00a0", "\u3000", "\x85"], ids=ascii)
def test_a_text_of_a_blank_notion_keeps_is_a_comment(text: str) -> None:
    (run,), cut = inline(text)

    assert run["text"]["content"] == text and cut == ()


@pytest.mark.parametrize(("text", "codes"), [
    *((f"wo{sign}rd", f"U+{ord(sign):04X}") for sign in CUT if sign != "\r"),
    ("one\n**two\u200b** `\x00`", "U+0000, U+200B"),
], ids=ascii)
def test_a_character_notion_leaves_out_of_a_comment_is_told(text: str, codes: str) -> None:
    _rich, cut = inline(text)

    (said,) = cut
    assert said == f"text line 1: {codes}: not kept, {LEAVES_OUT}"


@pytest.mark.parametrize(("text", "says"), [
    ("# title\n", "text line 1: a heading"),
    ("ok\n\n- item\n", "text line 3: a bullet_list"),
    ("ok\n\nsecond\n", "text line 3: a second paragraph"),
    ("> quoted\n", "text line 1: a blockquote"),
    ("```\ncode\n```\n", "text line 1: a fence"),
    ("---\n", "text line 1: a hr"),
    ("a <b>x</b>\n", "text line 1: inline HTML"),
    ("[x](relative/page)\n", "text line 1: a link to"),
])
def test_block_markup_and_what_the_subset_lacks_is_refused_by_its_line(
    text: str, says: str
) -> None:
    with pytest.raises(Refused) as refused:
        inline(text)
    assert refused.value.code == "invalid_value"
    assert says in refused.value.message, refused.value.message
    assert "a comment takes" in refused.value.message


def test_a_long_text_is_cut_into_objects_of_at_most_2000_characters() -> None:
    # Notion refuses an object of 2001; the body's converter cuts as for a body.
    rich, _cut = inline("x" * 4001)

    assert [len(r["text"]["content"]) for r in rich] == [2000, 2000, 1]
