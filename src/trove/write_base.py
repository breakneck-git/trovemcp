"""What the modules of a write share and that imports none of them: the refusal and the
answer that tells one, the text of a property or a block, and how a property and an
option are named."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from trove.errors import TroveError

# The property types that carry a list of options.
OPTION_KINDS = ("select", "multi_select", "status")
# A text object holds at most 2000 characters, and a property or a
# block at most 100 of them: 200 000 characters is the most one write
# carries. A character is counted in UTF-16 units (`units`): seen live of the title of a
# page and of a rich text property.
TEXT_CHUNK = 2000
TEXT_OBJECTS_MAX = 100
TEXT_MAX = TEXT_CHUNK * TEXT_OBJECTS_MAX
# A link, of a text, of a file or of a property `url`, holds at most 2000 characters counted
# in UTF-16 units (`units`): seen live at API 2026-03-11 on each, 2000 taken, 2001 a 400.
LINK_MAX = 2000
# The most of the caller a write names that the journal keeps (`cut`); the
# `list_writes` tool cuts the caller it looks for alike.
CALLER_MAX = 200
# The key of `after_json` of a row of the journal that names, from before the request of a
# write goes, the pages whose bodies the write changes by what it does to the page or the
# database under them (`Journal.under`). For the daemon alone, should it stop before the row
# ends: a row that ends otherwise than `done` keeps it, and `list_writes` leaves it out, for
# the profile that reads the journal may hold no right to those pages. Not in the row of a
# create_page: Notion marks the page above edited itself (seen live).
ABOVE = "above"
# The key of `after_json` under which a write of a body that keeps no `made` names the blocks it
# wrote at the top level, in order (`body_write.Writer.progress`): only the words of a refusal go
# by it (`body_revert.named_by`), and the list of writes leaves it out, for its length.
WRITTEN_IDS = "written_ids"
# Why a body read after a write, or a revert, may be another with no edit in it: the one wording
# of every answer that says so.
OTHER_FORM = "Notion keeps the text in another form"


def cut(text: str, most: int) -> str:
    """`text`, or one longer than `most` characters cut to `most` in all (a `most`
    of 50 or more holds the mark): its start and a mark that says how long it was."""
    if len(text) <= most:
        return text
    mark = f"… (cut: {len(text)} characters in all)"
    return text[:max(most - len(mark), 0)] + mark


class Refused(TroveError):
    """A call refused: `code` names the reason. A write refused so did not reach Notion.
    `withheld`, of a live read of a body that Notion failed: whether it refused the page or
    a block in it (`notion.REFUSED`); None where the daemon did not say."""

    def __init__(self, code: str, message: str, *, withheld: bool | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.withheld = withheld


def refusal(code: str, message: str, write_id: int | None = None) -> dict[str, Any]:
    """An answer that refuses: the code first in the text, as the tools show it."""
    return {"ok": False, "code": code, "error": f"{code}: {message}", "write_id": write_id}


def required_text(request: Mapping[str, Any], key: str, words: str) -> str:
    """The text `request` gives as `key`; Refused where it gives none, `words` saying what it
    is."""
    value = request.get(key)
    if not isinstance(value, str) or not value:
        raise Refused("invalid_value", f"{key} is required: {words}")
    return value


def named_by(properties: Mapping[str, Any], key: Any) -> tuple[str, Mapping[str, Any]] | None:
    """The property `key` names, by name or by id, as (its key in `properties`, its
    entry); None where it names none. Refused where it is the name of one and the
    id of another: no one of them is taken for it."""
    by_name = properties.get(key) if isinstance(key, str) else None
    by_id = next(((n, p) for n, p in properties.items()
                  if isinstance(p, dict) and p.get("id") == key), None)
    if isinstance(by_name, dict) and by_id is not None and by_id[0] != key:
        raise Refused(
            "invalid_value",
            f"{key!r} is the name of one property (its id {by_name.get('id')!r}) and the "
            f"id of another, {by_id[0]!r}: give the one meant by its other key",
        )
    if isinstance(by_name, dict):
        return key, by_name
    return by_id


# The characters Notion takes in a text and leaves out of it, nothing in their place, with
# no word of it: those seen to go live, and no other by likeness. It keeps U+0009, U+000A,
# U+007F and U+0085. The tag characters go only outside a flag, which is a black flag with
# tags after it to their end, U+E007F: the group, kept whole. One flag was seen live, that
# of England. A `url`, an `email` and a `phone_number` were seen to lose U+0007, U+200B and
# U+2029; that they lose the others too is taken from a text, not seen. Names keep such
# characters: that of a property or of an option, and the description of an option, were seen
# to keep eight of them (U+0007, U+000B to U+000D, U+001B, U+200B, U+2028, U+2029), and U+0000
# was refused there; that of a view was seen to keep U+0007, U+200B, U+2028 and U+2029.
_LEFT_OUT = re.compile(
    "(\U0001f3f4[\U000e0020-\U000e007e]+\U000e007f)"
    "|[\x00-\x08\x0b-\x1f\u200b\u2028\u2029\U000e0001\U000e0020-\U000e007f]")


def kept_text(text: str) -> str:
    """The text without the characters Notion leaves out of one: what was sent and what is
    read back are compared so. It is sent as asked. Notion was seen to take each text object
    by itself: a flag two of them divide loses its tags, those before the cut too. Only then
    does it make one object of those of the same marks side by side, in a paragraph, a code
    block and the title of a page; it was seen to keep them apart in a rich text property, a
    caption, a cell, a comment, and the title and the description of a database."""
    return _LEFT_OUT.sub(lambda found: found[1] or "", text)


def told_codes(where: str, signs: Iterable[str], why: str) -> list[str]:
    """What the `warning` of a write says of the `signs` of its text that are not kept, by
    their codes, after `where` they stand; nothing where there are none."""
    codes = ", ".join(f"U+{ord(sign):04X}" for sign in sorted(set(signs)))
    return [f"{where}: {codes}: not kept, for {why}"] if codes else []


def left_out(where: str, *texts: str) -> list[str]:
    """`told_codes` of the characters Notion leaves out of the texts (`kept_text`), each sent
    in text objects of its own. The tags of a flag too long for one object, which is cut
    (`chunks`), are not told of: no flag there is comes near it."""
    return told_codes(where, (one[0] for text in texts for one in _LEFT_OUT.finditer(text)
                              if not one[1]),
                      "Notion leaves such a character out of a text")


def as_compared(text: str) -> str:
    """A text as a look for a lost POST, or for a file by its name, compares it: without the
    characters Notion leaves out (`kept_text`), composed (NFC), without the blanks at its
    ends. In this order: such a character may stand between a letter and its mark, or
    between a blank and the end."""
    # Seen live to go: of the name of a link in a files property U+0007, U+200B, U+2028 and
    # U+2029, of the `name` of a file block U+0007, U+200B and U+2029; the others, of a text.
    return unicodedata.normalize("NFC", kept_text(text)).strip()


def option_key(name: str) -> str:
    """An option's name as Notion matches it: without regard to case and the
    spaces around. How Notion folds case is not documented: `lower`."""
    return name.strip().lower()


@dataclass(frozen=True)
class Span:
    """A stretch of text with its marks (`annotations` of the API, only those
    set) and its link."""

    text: str
    marks: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    href: str | None = None


def line_breaks(value: str) -> str:
    """Text with each line break as "\n": Notion keeps a "\r\n" of a rich text as
    "\n", so text sent so is the text it reads back."""
    # Notion drops a lone "\r", so the line break it stands for goes as "\n".
    return value.replace("\r\n", "\n").replace("\r", "\n")


def rich_text(name: str, value: str | Sequence[Span]) -> list[dict[str, Any]]:
    """Plain text, or spans, as the rich text of one property or one block: text
    objects of at most `TEXT_CHUNK` UTF-16 units, a code point and a flag never
    split (`chunks`), at most `TEXT_OBJECTS_MAX` of them in all (`in_one_write`), each line
    break as "\n" (`line_breaks`)."""
    spans = [Span(value)] if isinstance(value, str) else value
    out: list[dict[str, Any]] = []
    for span in spans:
        for chunk in chunks(line_breaks(span.text)):
            text: dict[str, Any] = {"content": chunk}
            if span.href is not None:
                text["link"] = {"url": span.href}
            item: dict[str, Any] = {"type": "text", "text": text}
            if span.marks:
                item["annotations"] = dict(span.marks)
            out.append(item)
    return in_one_write(name, out)


def in_one_write(name: str, rich: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rich text to send as `name`; Refused where it is of more objects than one write
    carries."""
    if len(rich) > TEXT_OBJECTS_MAX:
        length = sum(len(item["text"]["content"]) for item in rich if item["type"] == "text")
        raise Refused(
            "invalid_value",
            f"{name}: {length} characters in {len(rich)} text objects; one write carries "
            f"at most {TEXT_MAX} ({TEXT_OBJECTS_MAX} text objects of {TEXT_CHUNK}, an "
            "emoji counted as two), and fewer where an emoji or a flag written with tags "
            "(that of England, say) would be cut; a mention takes an object, and so does each "
            "stretch of text of other formatting or another link",
        )
    return rich


def units(value: str) -> int:
    """The length of `value` in UTF-16 units, an emoji being two: Notion counts the name of a
    file so."""
    return len(value.encode("utf-16-le", "surrogatepass")) // 2


def chunks(value: str) -> list[str]:
    """The text in pieces of at most `TEXT_CHUNK` units, cut before a flag (`_LEFT_OUT`)
    that does not fit: Notion leaves the tags out of the halves of one (`kept_text`). A
    longer one than a piece is cut as any text."""
    flags = {one.start(): width for one in _LEFT_OUT.finditer(value)
             if one[1] and (width := units(one[1])) <= TEXT_CHUNK}
    pieces: list[str] = []
    start = held = 0
    for i, char in enumerate(value):
        width = units(char)
        if held + flags.get(i, width) > TEXT_CHUNK:
            pieces.append(value[start:i])
            start, held = i, 0
        held += width
    if start < len(value):
        pieces.append(value[start:])
    return pieces
