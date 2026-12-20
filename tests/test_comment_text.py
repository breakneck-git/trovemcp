"""The text of a comment: markdown read by the body's
converter, the inline subset only — what `parse` makes inside a paragraph —
into the `rich_text` of `POST /v1/comments`. Block markup is refused by
its line. Every text is invented.
"""

from __future__ import annotations

import pytest

from trove.body import inline
from trove.write_base import (
    Refused,
)


def test_marks_and_a_link_become_the_rich_text_of_a_comment() -> None:
    rich = inline("plain **bold** *it* ~~s~~ `c` [l](https://example.com/p)")

    assert [(r["text"]["content"], {k for k, v in r.get("annotations", {}).items() if v},
             (r["text"].get("link") or {}).get("url")) for r in rich] == [
        ("plain ", set(), None), ("bold", {"bold"}, None), (" ", set(), None),
        ("it", {"italic"}, None), (" ", set(), None), ("s", {"strikethrough"}, None),
        (" ", set(), None), ("c", {"code"}, None), (" ", set(), None),
        ("l", set(), "https://example.com/p"),
    ]


def test_a_line_break_inside_the_text_is_kept() -> None:
    (run,) = inline("one\ntwo")

    assert run["text"]["content"] == "one\ntwo"


@pytest.mark.parametrize("text", ["", "   \n"])
def test_an_empty_text_is_refused(text: str) -> None:
    with pytest.raises(Refused) as refused:
        inline(text)
    assert refused.value.code == "invalid_value" and "text" in refused.value.message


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
    rich = inline("x" * 4001)

    assert [len(r["text"]["content"]) for r in rich] == [2000, 2000, 1]
