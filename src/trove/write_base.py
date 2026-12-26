"""What the modules of a write share and that imports none of them: the refusal and the
answer that tells one, the text of a property or a block, and how a property and an
option are named."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from trove.errors import TroveError

# The property types that carry a list of options.
OPTION_KINDS = ("select", "multi_select", "status")
# A text object holds at most 2000 characters, and a property or a
# block at most 100 of them: 200 000 characters is the most one write
# carries. Notion does not say in what it counts a character; a chunk is cut by
# the strictest count, UTF-16 units, which holds under any other.
TEXT_CHUNK = 2000
TEXT_OBJECTS_MAX = 100
TEXT_MAX = TEXT_CHUNK * TEXT_OBJECTS_MAX
# A link, of a text, of a file or of a property `url`, holds at most 2000 characters counted
# in UTF-16 units (`units`): seen live at API 2026-03-11 on each, 2000 taken, 2001 a 400.
LINK_MAX = 2000
# The most of the caller a write names that the journal keeps (`cut`); the
# `list_writes` tool cuts the caller it looks for alike.
CALLER_MAX = 200


def cut(text: str, most: int) -> str:
    """`text`, or one longer than `most` characters cut to `most` in all (a `most`
    of 50 or more holds the mark): its start and a mark that says how long it was."""
    if len(text) <= most:
        return text
    mark = f"… (cut: {len(text)} characters in all)"
    return text[:max(most - len(mark), 0)] + mark


# Every code a refusal begins with, and what README's table of them lists. Only a
# test holds the code to it: a code left out here is still told to the user.
CODES = frozenset({
    "ambiguous_retry",
    "api_unsupported",
    "body_not_kept",
    "body_too_large",
    "busy",
    "config_invalid",
    "forbidden",
    "idempotency_mismatch",
    "internal_error",
    "invalid_value",
    "notion_error",
    "outcome_unknown",
    "outside_window",
    "partial_write",
    "read_only_property",
    "sync_down",
    "too_many_comments",
    "unknown_collection",
    "unknown_option",
    "unknown_property",
    "unsupported_type",
    "version_conflict",
})


class Refused(TroveError):
    """A write refused before it reached Notion: `code` names the reason."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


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
# no word of it: those seen to go live, and no other by likeness. It keeps U+0009, U+007F
# and U+0085.
_LEFT_OUT = re.compile("[\x00\x07\x0b\x0c\r\x1b\u200b\u2028]")


def kept_text(text: str) -> str:
    """The text without the characters Notion leaves out of one: what was sent and what is
    read back are compared so. It is sent as asked."""
    return _LEFT_OUT.sub("", text)


def as_compared(text: str) -> str:
    """A text as a look for a lost POST, or for a file by its name, compares it: without the
    characters Notion leaves out (`kept_text`), composed (NFC), without the blanks at its
    ends. In this order: such a character may stand between a letter and its mark, or
    between a blank and the end."""
    # Of a name of a file U+200B alone was seen to go live; the others, of a text.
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
    objects of at most `TEXT_CHUNK` UTF-16 units, a code point never split, at
    most `TEXT_OBJECTS_MAX` of them in all, each line break as "\n"
    (`line_breaks`); Refused past that."""
    spans = [Span(value)] if isinstance(value, str) else value
    out: list[dict[str, Any]] = []
    for span in spans:
        for chunk in _chunks(line_breaks(span.text)):
            text: dict[str, Any] = {"content": chunk}
            if span.href is not None:
                text["link"] = {"url": span.href}
            item: dict[str, Any] = {"type": "text", "text": text}
            if span.marks:
                item["annotations"] = dict(span.marks)
            out.append(item)
    if len(out) > TEXT_OBJECTS_MAX:
        length = sum(len(line_breaks(span.text)) for span in spans)
        raise Refused(
            "invalid_value",
            f"{name}: {length} characters in {len(out)} text objects; one write carries "
            f"at most {TEXT_MAX} ({TEXT_OBJECTS_MAX} text objects of {TEXT_CHUNK}, an "
            "emoji counted as two)",
        )
    return out


def units(value: str) -> int:
    """The length of `value` in UTF-16 units, an emoji being two: Notion counts the name of a
    file so."""
    return len(value.encode("utf-16-le", "surrogatepass")) // 2


def _chunks(value: str) -> list[str]:
    chunks: list[str] = []
    start = held = 0
    for i, char in enumerate(value):
        width = units(char)
        if held + width > TEXT_CHUNK:
            chunks.append(value[start:i])
            start, held = i, 0
        held += width
    if start < len(value):
        chunks.append(value[start:])
    return chunks
