"""A page body as markdown.

`render` takes the blocks of a page as Notion gives them, each block's
children attached under its own key `children`, and answers three things:

- `markdown` — CommonMark in the subset the converter writes back: paragraphs,
  headings 1–4, bulleted, numbered and to-do items (GFM `- [ ]`), quotes,
  fenced code with its language, the rule; bold, italic, struck, code spans and
  links inside text. An empty paragraph is `<empty-block/>`. A block out
  of the subset, a block of the subset holding children markdown cannot hold
  (a paragraph, a heading) and a toggle heading are rendered to be read, not
  written back: a toggle or a heading as its line and then its children, a
  table as a GFM table, a callout as a quote led by its emoji, columns as their
  content one after another, an image, a file, a PDF, a video, an audio, a
  bookmark or an embed as a link with its caption — a file Notion hosts, its
  URL signed for an hour, as its placeholder followed by its caption or name,
  no URL. A block with nothing to read that way is a placeholder
  `<!-- notion:<type> <id> -->`;
- `lossless` — false when the markdown does not carry all the body: a block
  rendered only to be read, a placeholder, a colour, underline, a mention or
  an equation, a caption of code, code in a language not in `LANGUAGES`, marks
  inside code, a heading of more than
  one line, an emphasis delimiter that does not flank where it stands, even with
  the letter beside it written as a character reference (`a**(b)**` does not,
  `&#x61;**(b)**` does; a close against an open of the same sign does not), a
  link `parse` does not write (`_LINK`, `LINK_MAX`), a block of more text than one write carries
  (`_fits`), a block deeper than `DEPTH_MAX`, an item of
  a numbered list that says the list starts elsewhere than 1 or is counted otherwise
  than in numbers (`_counted`: each item reads `1.`).
  `replace_body` refuses such a body: its markdown cannot put it back;
- `version` — `body_version`: sha256 of the normalized tree. It moves with any
  edit of the content of any block. It holds the type, the text by runs of the
  same marks and link, colour and underline too, a mention or an equation by
  what it names as Notion gives it, a to-do's tick, code's language and its
  text whole, every space kept, the nesting, and the start and the format of a
  numbered list where they are not the usual ones (`_counted`); a block rendered only
  to be read, or a placeholder, by its id, its content as Notion gives it, less the signed
  link of a file Notion hosts and when that link expires, and its children.
  It holds no time and no other id.

The normalized text is the text markdown can carry: split into lines, spaces
and tabs at the ends of a line dropped, the spaces at the edges of a linked run
taken out of its marks and link, those at the edges of a stretch of bold,
slanted or struck runs out of that mark, runs of the same marks merged. `render` writes that
text, so its markdown read back is the same tree (the parser, next commit).
"""

from __future__ import annotations

import hashlib
import re
import sys
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from itertools import combinations
from typing import Any, NamedTuple
from urllib.parse import quote

from trove.api_limits import REQUEST_BYTES_MAX, too_long, wire
from trove.flatten import file_url, hosted, strip_file
from trove.version import canonical_json, normalize_writable
from trove.write_base import (
    LINK_MAX,
    TEXT_CHUNK,
    TEXT_OBJECTS_MAX,
    Refused,
    Span,
    kept_text,
    left_out,
    rich_text,
    told_codes,
    units,
)

# The version of `render` the sync's stored bodies were made by: raised when
# a change to it changes the markdown or the version of a tree already
# rendered, so the stored ones are read and rendered again. That is a request to Notion or
# more for each body: where the stored markdown tells which bodies a change leaves as they
# are, those are marked with the new version instead, before the rest are queued. So it is
# with 5 (`body_queue.unmoved`): the start and the format of a numbered list, which went
# into the version and `lossless` under 4, and the marks that do not read back, left out.
RENDER_REV = 5
# The version of `visible`: raised when a change to it changes the text of a
# markdown already read, or the way an index spells it (`naming.folded`), so an index of
# that text is built again.
TEXT_REV = 3

HEADINGS = {f"heading_{n}": n for n in (1, 2, 3, 4)}
LIST_ITEMS = ("bulleted_list_item", "numbered_list_item", "to_do")
# The blocks markdown carries, and those of them whose children it carries too.
SUBSET = frozenset({"paragraph", *HEADINGS, *LIST_ITEMS, "quote", "code", "divider"})
NESTING = frozenset({*LIST_ITEMS, "quote"})
EMPTY_PARAGRAPH = "<empty-block/>"
# Blocks out of the subset read as a link to their file or page.
MEDIA = frozenset({"image", "file", "pdf", "video", "audio", "bookmark", "embed"})
# Code without a language (Notion's "plain text") is a fence with no info string.
PLAIN_CODE = "plain text"
# The levels of blocks Notion holds, one of the top level being 1, a block of
# any type counted: a request that makes the 40th is a 400 ("Nested block depth
# exceeded.", seen live at API 2026-03-11), when what stands above is written.
DEPTH_MAX = 39
# How many lists and quotes one in another `parse` reads before it says that they
# are too deep: more than `DEPTH_MAX`, or the reader would drop what stands
# deeper with no word, and few enough for Python, which goes down by calls.
READER_DEPTH = 100
# What a body `lossless` is false of may hold, as the tools and the refusals name it.
NOT_CARRIED = (
    "a placeholder, a sub-page, a database, a colour, underline, a mention, code in a "
    "language Notion's API does not take, a numbered list that starts elsewhere than 1 or "
    "is counted in letters or roman numerals, a link of file:, javascript:, vbscript: or "
    f"data: or longer than {LINK_MAX} signs, more text in one block than one write carries ({TEXT_OBJECTS_MAX} texts of "
    f"their own marks or link, of {TEXT_CHUNK} signs each, and 500 KB), blocks nested deeper "
    f"than {DEPTH_MAX} levels")

_SPACE = " \t"
# What markdown takes off the edges of a text, and no other blank: one of U+00A0 alone, say,
# is a text.
BLANK = _SPACE + "\r\n"
# Signs CommonMark reads anywhere in text; a backslash makes each a sign (all
# are ASCII punctuation).
_INLINE_SIGNS = frozenset("\\`*_[]<>~|&")
# A line that would start a block: a heading, a list item, a setext underline,
# a quote (`>` is escaped anywhere already).
_LINE_START = re.compile(r"^([#+=-])|^(\d{1,9})([.)])")
# A line that would make the one before it, where that holds a `|`, the head of a table of
# one column.
_DELIMITER = re.compile(r"^(:-+:?)\Z")
_BACKTICKS = re.compile(r"`+")
_ENTITY = re.compile(r"&(#?\w+);")
_HEADING_CLOSE = re.compile(r"(^|[ \t])(#+)$")
# Whitespace other than a space or a tab at the edge of a line: a reader strips
# it (CommonMark trims a paragraph by Unicode whitespace), so it is written as
# a character reference.
_EDGE_START = re.compile(r"^[^\S \t]+")
_EDGE_END = re.compile(r"[^\S \t]+$")


@dataclass(frozen=True)
class Body:
    markdown: str
    version: str
    lossless: bool
    # The first block that made `lossless` false, by its id and type: the block itself, not
    # one it is under.
    lost: tuple[str, str] | None = None
    # Of a body with a numbered list that starts elsewhere than 1 or is counted otherwise
    # than in numbers: its version were each such list a usual one, which is the one 0.3.2
    # and older gave it.
    uncounted: str | None = None


@dataclass(frozen=True)
class _Run:
    """A stretch of text with the same marks and link; `kind` is text, mention
    or equation."""

    text: str
    bold: bool = False
    italic: bool = False
    strikethrough: bool = False
    underline: bool = False
    code: bool = False
    color: str = "default"
    href: str | None = None
    kind: str = "text"
    # A mention's or an equation's own object as Notion gives it, as JSON:
    # what it names, which its text may not tell.
    raw: str | None = None

    def key(self) -> tuple[Any, ...]:
        return (self.bold, self.italic, self.strikethrough, self.underline, self.code,
                self.color, self.href, self.kind, self.raw)

    def plain_marks(self) -> bool:
        return not self.underline and self.color == "default" and self.kind == "text"

    def dump(self) -> list[Any]:
        # A run of text holds no `raw`: its dump is as it was before `raw`.
        dumped = [self.text, *self.key()]
        return dumped if self.raw is not None else dumped[:-1]


def render(blocks: Sequence[Mapping[str, Any]], *, with_ids: bool = False) -> Body:
    """`with_ids`: each block's id in the markdown, `<!-- b:<id> -->` on a
    line before it at its indent, a row of a table's at the end of its line;
    to name a block to a write, not to write back. The version is the same."""
    out = _Out(with_ids)
    lines = out.blocks(blocks)
    tree = [_normal(b) for b in blocks]
    digest, usual = _digest(tree), _uncounted(tree)
    return Body("".join(line + "\n" for line in lines), digest, out.lossless, out.lost,
                None if usual == tree else _digest(usual))


def _digest(tree: list[dict[str, Any]]) -> str:
    return hashlib.sha256(canonical_json(tree).encode()).hexdigest()


# -- the normalized text --------------------------------------------------------


def _uncounted(tree: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The blocks as `_normal` gives them, less the start and the format of each list."""
    return [{**{key: held for key, held in node.items() if key != "counted"},
             "children": _uncounted(node["children"])} for node in tree]


def _runs(rich: Sequence[Mapping[str, Any]]) -> list[_Run]:
    runs = []
    for item in rich:
        marks = item.get("annotations") or {}
        kind = item.get("type") or "text"
        raw = None
        if kind == "text":
            content = (item.get("text") or {}).get("content", item.get("plain_text", ""))
        else:
            content = item.get("plain_text", "")
            raw = canonical_json(item.get(kind))
        runs.append(_Run(
            content, bold=bool(marks.get("bold")), italic=bool(marks.get("italic")),
            strikethrough=bool(marks.get("strikethrough")),
            underline=bool(marks.get("underline")), code=bool(marks.get("code")),
            color=marks.get("color") or "default", kind=kind,
            # A block as Notion gives it has `href`; one to write, its text's link.
            href=item.get("href") or ((item.get("text") or {}).get("link") or {}).get("url"),
            raw=raw,
        ))
    return runs


def _lines(rich: Sequence[Mapping[str, Any]]) -> list[list[_Run]]:
    """The text of a block as lines of merged runs (see the module)."""
    lines: list[list[_Run]] = [[]]
    for run in _runs(rich):
        for n, part in enumerate(run.text.split("\n")):
            if n:
                lines.append([])
            if part:
                lines[-1].append(_Run(part, *run.key()))
    return [_merged(_edges(_trimmed(line))) for line in lines]


def _trimmed(line: list[_Run]) -> list[_Run]:
    line = list(line)
    while line and not (first := line[0]).code and first.text.lstrip(_SPACE) != first.text:
        rest = first.text.lstrip(_SPACE)
        line[0:1] = [_Run(rest, *first.key())] if rest else []
    while line and not (last := line[-1]).code and last.text.rstrip(_SPACE) != last.text:
        rest = last.text.rstrip(_SPACE)
        line[-1:] = [_Run(rest, *last.key())] if rest else []
    return line


_EMPHASIS = ("bold", "italic", "strikethrough")


def _edges(line: list[_Run]) -> list[_Run]:
    """Spaces at the edges of a linked run moved out of it, and those at the edges
    of a stretch of bold, slanted or struck runs out of that mark: a space between
    two runs of a mark stays in it (`**a `b` c**`)."""
    pieces: list[_Run] = []  # each run of text cut into its edge spaces and its core
    for run in line:
        if run.code or not (run.bold or run.italic or run.strikethrough or run.href):
            pieces.append(run)
            continue
        core = run.text.strip(_SPACE)
        if not core:
            head, tail = run.text, ""
        else:
            head = run.text[: len(run.text) - len(run.text.lstrip(_SPACE))]
            tail = run.text[len(run.text.rstrip(_SPACE)):]
        # A space is text, not a mention's; a link holds none at its edge, nor
        # do the marks of its text.
        bare = (_Run("", underline=run.underline, color=run.color) if run.href
                else replace(run, kind="text", raw=None))
        pieces += [replace(bare, text=head)] if head else []
        pieces += [replace(run, text=core)] if core else []
        pieces += [replace(bare, text=tail)] if tail else []
    for mark in _EMPHASIS:
        n = 0
        while n < len(pieces):
            if not getattr(pieces[n], mark):
                n += 1
                continue
            end = next((k for k in range(n, len(pieces)) if not getattr(pieces[k], mark)),
                       len(pieces))
            inside = [k for k in range(n, end) if pieces[k].code or pieces[k].text.strip(_SPACE)]
            for k in range(n, end):
                if not inside or k < inside[0] or k > inside[-1]:
                    pieces[k] = _without(pieces[k], mark)
            n = end
    return pieces


def _without(run: _Run, mark: str) -> _Run:
    return replace(run, bold=run.bold and mark != "bold",
                   italic=run.italic and mark != "italic",
                   strikethrough=run.strikethrough and mark != "strikethrough")


def _merged(line: list[_Run]) -> list[_Run]:
    out: list[_Run] = []
    for run in line:
        if out and out[-1].key() == run.key() and run.kind == "text":
            out[-1] = _Run(out[-1].text + run.text, *run.key())
        else:
            out.append(run)
    return out


def _normal(block: Mapping[str, Any]) -> dict[str, Any]:
    kind = block.get("type", "")
    payload = block.get(kind) or {}
    children = [_normal(c) for c in block.get("children") or []]
    if not carried(block):
        return {"t": kind, "id": block.get("id"), "p": _lasting(payload),
                "children": children}
    node: dict[str, Any] = {"t": kind, "color": payload.get("color") or "default",
                            "children": children}
    if kind == "code":
        # Code keeps every space: its text whole, not the lines of prose.
        runs = [r for r in _runs(payload.get("rich_text") or []) if r.text]
        node["runs"] = [run.dump() for run in _merged(runs)]
    elif kind != "divider":
        node["lines"] = [[run.dump() for run in line] for line in _lines(payload.get("rich_text") or [])]
    if _counted(block):
        # Of such an item alone: the version of any other body is as it was before.
        node["counted"] = number_of(block)
    if kind == "to_do":
        node["checked"] = bool(payload.get("checked"))
    if kind == "code":
        node["language"] = payload.get("language") or PLAIN_CODE
        node["caption"] = [run.dump() for run in _runs(payload.get("caption") or [])]
    return node


def _lasting(payload: Any) -> Any:
    """The content of a block of a type as Notion gives it, less what changes
    with no edit: the signed link of a file Notion hosts and when it expires,
    of the block's own file and of its icon (`strip_file`)."""
    if not isinstance(payload, Mapping):
        return payload
    out = dict(strip_file(payload))
    if "icon" in out:
        out["icon"] = strip_file(out["icon"])
    return out


def carried(block: Mapping[str, Any]) -> bool:
    """Whether markdown carries the block as itself, not as a placeholder."""
    kind = block.get("type", "")
    if kind not in SUBSET:
        return False
    if kind in HEADINGS and (block.get(kind) or {}).get("is_toggleable"):
        return False
    return kind in NESTING or not (block.get("children") or block.get("has_children"))


# -- markdown -------------------------------------------------------------------


class _Out:
    def __init__(self, with_ids: bool = False) -> None:
        self.lossless = True
        # The block being written, and the first one markdown does not carry (`Body.lost`).
        self.at: Mapping[str, Any] | None = None
        self.lost: tuple[str, str] | None = None
        self.with_ids = with_ids
        # The level of the blocks being written, the top one being 1.
        self.depth = 0
        # In a cell of a GFM table, where a `|` anywhere ends the cell.
        self.in_cell = False

    def loses(self) -> None:
        """What is being written is not all in the markdown."""
        if self.lossless and self.at is not None:
            self.lost = (str(self.at.get("id")), str(self.at.get("type")))
        self.lossless = False

    def blocks(self, blocks: Sequence[Mapping[str, Any]]) -> list[str]:
        lines: list[str] = []
        self.depth += 1
        around = self.at
        for block in blocks:
            self.at = block
            if self.depth > DEPTH_MAX:
                self.loses()
            # Not in `block`: `own`, the block alone, carries all of it, for
            # update_block leaves the start and the format as they are.
            if _counted(block):
                self.loses()
            part = self.block(block)
            if self.with_ids:
                part = [_anchor(block), *part]
            if lines and part:
                lines.append("")
            lines += part
        self.at = around
        self.depth -= 1
        return lines

    def block(self, block: Mapping[str, Any]) -> list[str]:
        kind = block.get("type", "")
        payload = block.get(kind) or {}
        if not carried(block):
            self.loses()
            read = self.to_read(block)
            return [f"<!-- notion:{kind} {block.get('id')} -->"] if read is None else read
        if (payload.get("color") or "default") != "default":
            self.loses()
        if kind == "divider":
            return ["---"]
        if kind == "code":
            return self.code(payload)
        lines = _lines(payload.get("rich_text") or [])
        if not _fits(kind, lines, payload):
            self.loses()
        text = [self.line(line) for line in lines]
        if len(text) > 1 and not all(text):
            # An empty line ends a paragraph: markdown holds no empty line in one.
            self.loses()
        if kind == "paragraph":
            return text if any(text) else [EMPTY_PARAGRAPH]
        if kind in HEADINGS:
            if len(text) > 1:
                self.loses()
            # A run of `#` at the end after a space would close the heading.
            title = _HEADING_CLOSE.sub(r"\1\\\2", " ".join(text))
            return [("#" * HEADINGS[kind] + " " + title).rstrip()]
        children = self.blocks(block.get("children") or [])
        if kind == "quote":
            inner = text + ([""] + children if children else [])
            if children and not any(text) and _begins_with_text(block):
                self.loses()
            return ["> " + line if line else ">" for line in inner]
        marker = {"bulleted_list_item": "- ", "numbered_list_item": "1. "}.get(kind)
        if marker is None:
            marker = "- [x] " if payload.get("checked") else "- [ ] "
        indent = " " * (2 if kind == "to_do" else len(marker))
        first, *rest = text
        out = [(marker + first).rstrip()] + [indent + line for line in rest]
        if children:
            # An item that starts blank takes its content from the next line: a
            # blank line there would end it.
            if any(text) or kind == "to_do":
                out.append("")
            elif _begins_with_text(block):
                self.loses()
            out += [indent + line if line else "" for line in children]
        return out

    def piped(self, markdown: str) -> str:
        """A code span or a link's destination, its `|` escaped in a cell: a GFM
        table reads `\\|` as `|` there too. Text has every `|` escaped already."""
        return markdown.replace("|", "\\|") if self.in_cell else markdown

    def to_read(self, block: Mapping[str, Any]) -> list[str] | None:
        """A block markdown cannot write back, rendered to be read; None when
        it has nothing to read that way."""
        kind = block.get("type", "")
        payload = block.get(kind) or {}
        under = block.get("children") or []
        if kind in SUBSET:
            # A toggle heading, or a block holding children markdown cannot.
            own = _alone(block)
            if kind in HEADINGS:
                own[kind] = {**payload, "is_toggleable": False}
            return _then(self.block(own), self.blocks(under))
        if kind == "toggle":
            return _then(self.block({"type": "paragraph", "paragraph": payload}),
                         self.blocks(under))
        if kind in ("column_list", "column"):
            return self.blocks(under)
        if kind == "callout":
            text = [self.line(line) for line in _lines(payload.get("rich_text") or [])]
            icon = payload.get("icon") or {}
            if icon.get("type") == "emoji" and icon.get("emoji"):
                text[0] = f"{icon['emoji']} {text[0]}".rstrip()
            return ["> " + line if line else ">" for line in _then(text, self.blocks(under))]
        if kind == "table":
            return self.table(payload, under)
        if kind in MEDIA:
            return self.media(block)
        return None

    def table(self, payload: Mapping[str, Any],
              rows: Sequence[Mapping[str, Any]]) -> list[str] | None:
        rows = [r for r in rows if r.get("type") == "table_row"]
        cells = [[self.cell(c) for c in (r.get("table_row") or {}).get("cells") or []]
                 for r in rows]
        width = max([payload.get("table_width") or 0, *(len(r) for r in cells)])
        if not width:
            return None
        lines = [_row(r + [""] * (width - len(r)))
                 + (f" {_anchor(row)}" if self.with_ids else "")
                 for r, row in zip(cells, rows, strict=True)]
        header = lines.pop(0) if lines and payload.get("has_column_header") \
            else _row([""] * width)
        return [header, _row(["---"] * width), *lines]

    def cell(self, rich: Sequence[Mapping[str, Any]]) -> str:
        self.in_cell = True
        try:
            return "<br>".join(self.line(line) for line in _lines(rich))
        finally:
            self.in_cell = False

    def media(self, block: Mapping[str, Any]) -> list[str] | None:
        kind = block.get("type", "")
        payload = block.get(kind) or {}
        # The caption is the link's text: a link in it is its text, CommonMark
        # holds no link in a link.
        unlinked = [{**r, "href": None, "text": {**(r.get("text") or {}), "link": None}}
                    for r in payload.get("caption") or []]
        caption = " ".join(self.line(line) for line in _lines(unlinked)).strip()
        name = _escaped(payload["name"], start=False, end=False) if payload.get("name") else ""
        if hosted(payload):
            # Notion signs a hosted file's URL for an hour: the body holds the
            # block and what it is called, the file is reached through Notion.
            return [f"<!-- notion:{kind} {block.get('id')} --> {caption or name}".rstrip()]
        url = file_url(payload)
        if not url:
            return None
        label = caption or name or kind
        return [f"{'!' if kind == 'image' else ''}[{label}]({_url(url)})"]

    def code(self, payload: Mapping[str, Any]) -> list[str]:
        runs = _runs(payload.get("rich_text") or [])
        if any(r.key() != _Run("").key() for r in runs) or payload.get("caption"):
            self.loses()
        content = "".join(r.text for r in runs)
        if not _fits("code", [[_Run(content)]], payload):
            self.loses()
        longest = max((len(m) for m in _BACKTICKS.findall(content)), default=0)
        fence = "`" * max(3, longest + 1)
        language = payload.get("language") or PLAIN_CODE
        if language not in LANGUAGES:
            self.loses()  # `parsed` writes it as plain text
        info = "" if language == PLAIN_CODE else language
        return [fence + info, *content.split("\n"), fence]

    def line(self, runs: list[_Run]) -> str:
        for run in runs:
            if not run.plain_marks():
                self.loses()
            # `parse` writes back only a link Notion takes.
            if run.href and not (_LINK.match(run.href) and units(run.href) <= LINK_MAX):
                self.loses()
        # Each run in its own signs; where that does not read back (`**a****b**`
        # is no bold), a sign the next run shares stays open over both, and where
        # that does not either, a letter beside a sign is written as a character
        # reference (`a**(**` is no bold, `&#x61;**(**` is).
        out = self.pieces(runs, shared=False)
        if not _flanking(out):
            joined = self.pieces(runs, shared=True)
            out = next((p for p in (joined, _bared(joined), _bared(out)) if _flanking(p)),
                       joined)
            if not _flanking(out):
                self.loses()
                out = self.readable(runs)
        return "".join(p if isinstance(p, str) else p[0] for p in out)

    def readable(self, runs: list[_Run]) -> list[str | tuple[str, bool]]:
        """The line without a kind of its marks, or as few kinds as let the rest be read:
        a sign that is no mark to the reader would stand in the text as a word of it."""
        def without(gone: Sequence[str]) -> list[_Run]:
            left = runs
            for mark in gone:
                left = [_without(run, mark) for run in left]
            return _merged(left)

        tried = (self.pieces(without(gone), shared=shared)
                 for n in range(1, len(_EMPHASIS) + 1)
                 for gone in combinations(reversed(_EMPHASIS), n)
                 for shared in (False, True))
        # The last ones hold no mark at all, and nothing there can fail to be read.
        return next(one for out in tried for one in (out, _bared(out)) if _flanking(one))

    def pieces(self, runs: list[_Run], *, shared: bool) -> list[str | tuple[str, bool]]:
        """A line as text pieces (strings) and emphasis delimiters (sign, opens),
        to check each delimiter flanks where it stands."""
        out: list[str | tuple[str, bool]] = []
        held: list[str] = []  # the signs open at this point
        wanted = [_signs(run) for run in runs]

        def close(keep: int) -> None:
            out.extend((s, False) for s in reversed(held[keep:]))
            del held[keep:]

        for n, run in enumerate(runs):
            signs = wanted[n]
            if run.href:
                close(0)
                # `![` would open an image.
                if out and isinstance(out[-1], str) and out[-1].endswith("!") \
                        and not runs[n - 1].code:
                    out[-1] = out[-1][:-1] + "\\!"
                out.append("[")
            close(next((k for k, s in enumerate(held) if s not in signs), len(held)))
            fresh = [s for s in signs if s not in held]
            if shared:
                # The sign the most runs on end share is opened first, outermost.
                fresh.sort(key=lambda s: -_stretch(wanted, n, s))
            out += [(s, True) for s in fresh]
            held += fresh
            out.append(self.piped(_code_span(run.text)) if run.code
                       else _escaped(run.text, start=n == 0, end=n == len(runs) - 1))
            if run.href or not shared:
                close(0)
            if run.href:
                out.append(f"]({self.piped(_url(run.href))})")
        close(0)
        return out


def _begins_with_text(block: Mapping[str, Any]) -> bool:
    """Whether the first block under this one is a paragraph: where this one has no text,
    markdown would read that as its text."""
    return (block.get("children") or [{}])[0].get("type") == "paragraph"


def _beside_text(kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """What a block `parse` makes holds beside its text."""
    if kind in HEADINGS:
        return {"is_toggleable": False}
    if kind == "to_do":
        return {"checked": bool(payload.get("checked"))}
    if kind == "code":
        return {"caption": [], "language": payload.get("language") or PLAIN_CODE}
    return {}


def _fits(kind: str, lines: Sequence[Sequence[_Run]], payload: Mapping[str, Any]) -> bool:
    """Whether one write carries a block of these lines, as `parse` cuts them, and what else
    `payload` holds: a person's block may hold more texts, or more bytes, than a request may."""
    # Every block of every body comes here: one far from both bounds is not cut.
    if _few(lines):
        return True
    try:
        written = _block(kind, _spans(lines), **_beside_text(kind, payload))
    except Refused:
        return False
    return _bare_bytes(written) <= REQUEST_BYTES_MAX - AROUND_BYTES


def _row_fits(cells: Sequence[Sequence[Sequence[_Run]]]) -> bool:
    """`_fits` of a row of a table, given the lines of each of its cells: the texts are
    counted by the cell, the bytes by the row, as `row` writes it."""
    if _few([line for lines in cells for line in lines]):
        return True
    try:
        written = [rich_text("cell", _spans(lines)) for lines in cells]
    except Refused:
        return False
    return _bare_bytes({"object": "block", "type": "table_row", "table_row": {"cells": written}}) \
        <= REQUEST_BYTES_MAX - AROUND_BYTES


def _few(lines: Sequence[Sequence[_Run]]) -> bool:
    """Whether the lines are far from the most texts, and the most bytes, of one write."""
    return len(lines) + sum(1 + (len(r.text) + len(r.href or "")) // 500
                            for line in lines for r in line) <= TEXT_OBJECTS_MAX


def _spans(lines: Sequence[Sequence[_Run]]) -> list[Span]:
    """The text of the lines as `parse` cuts it."""
    spans: list[Span] = []
    for n, line in enumerate(lines):
        for run in [*([_Run("\n")] if n else []), *line]:
            own = {m: True for m in (*_EMPHASIS, "code") if getattr(run, m)}
            if spans and spans[-1].marks == own and spans[-1].href == run.href:
                spans[-1] = Span(spans[-1].text + run.text, own, run.href)
            else:
                spans.append(Span(run.text, own, run.href))
    return spans


def _counted(block: Mapping[str, Any]) -> bool:
    """Whether the block is an item that says its numbered list starts elsewhere than
    1 (0 too) or is counted otherwise than in numbers. Notion says so on the first item
    of the list alone, and takes neither field in a write: once gone it is not put back.
    They are the item's own: with it in the trash the next one has neither, and an update
    of its text leaves them, the answer to it holding both (as live Notion answered)."""
    return number_of(block) != [1, "numbers"]


def number_of(block: Mapping[str, Any]) -> list[Any]:
    """The start and the format of the numbered list the block begins, the usual ones
    where it says none."""
    item = block.get("numbered_list_item") or {}
    start = item.get("list_start_index")
    return [1 if start is None else start, item.get("list_format") or "numbers"]


def _anchor(block: Mapping[str, Any]) -> str:
    return f"<!-- b:{block.get('id')} -->"


def _row(cells: Sequence[str]) -> str:
    """A line of a GFM table."""
    return "| " + " | ".join(cells) + " |"


def own(block: Mapping[str, Any]) -> tuple[str, bool]:
    """A block's own content as markdown, without its children, and whether
    the markdown carries all of it (`lossless`): a row of a table as its line,
    any other block as `render` writes it alone."""
    out = _Out()
    if block.get("type") == "table_row":
        cells = (block.get("table_row") or {}).get("cells") or []
        line = _row([out.cell(c) for c in cells])
        return line, out.lossless and _row_fits([_lines(c) for c in cells])
    return "\n".join(out.block(_alone(block))), out.lossless


def _alone(block: Mapping[str, Any]) -> dict[str, Any]:
    return {**block, "children": [], "has_children": False}


def own_version(block: Mapping[str, Any]) -> str:
    """The version of the content of a block alone, whatever is in it."""
    return _digest([_normal(_alone(block))])


def alike(sent: Sequence[Mapping[str, Any]], read: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the blocks `read` from Notion are those `sent` to it, in order, each
    with its children: what moves the version of a body (`_normal`) tells them apart,
    but for the forms Notion keeps an address or a text in (`_as_kept`). For this
    comparison alone: the version holds the body as read."""
    return kept_as(sent) == kept_as(read)


def kept_as(blocks: Sequence[Mapping[str, Any]], *, uncounted: bool = False) -> str:
    """What tells `blocks` from others by the rule of `alike`, short enough to keep in a
    row of the journal: a hash of all that comparison looks at. `uncounted`: as it were with
    each numbered list a usual one (`Body.uncounted`)."""
    tree = [_normal(_as_kept(b)) for b in blocks]
    return _digest(_uncounted(tree) if uncounted else tree)


def holds(block: Mapping[str, Any], sent: Mapping[str, Any]) -> bool:
    """Whether `block`, read from Notion, is the one `sent`: `alike`, and its own text
    the same with the spaces at the ends of its lines, which no version of a list item,
    say, holds: an update may have changed those alone."""
    def text(b: Mapping[str, Any]) -> list[Any]:
        return _kept_runs((b.get(b.get("type", "")) or {}).get("rich_text") or [])

    return alike([sent], [block]) and text(sent) == text(block)


def same_text(sent: Sequence[Mapping[str, Any]], read: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the text `read` from Notion, of a property, a collection or a database,
    is the one `sent` to it, with its marks and links: but for the pieces it is cut in and
    the forms Notion keeps an address in (`_kept_runs`). A mention is what it names, not
    what it shows: a page renamed since is the same one."""
    return _told(sent) == _told(read)


def plain_text_of(blocks: Sequence[Mapping[str, Any]]) -> str:
    """The body as the type and plain text of each block, with its children, as a
    hash: what a page found after a lost answer is held to. Marks and links are left
    out, the forms Notion keeps them in apart from those sent."""
    def shape(tree: Sequence[Mapping[str, Any]]) -> list[Any]:
        return [[b.get("type"),
                 plain_of((b.get(b.get("type") or "") or {}).get("rich_text") or []),
                 shape(b.get("children") or [])] for b in tree]

    return hashlib.sha256(canonical_json(shape(blocks)).encode()).hexdigest()


def plain_of(rich: Sequence[Mapping[str, Any]]) -> str:
    """The plain text of a rich text, sent or read: its words without marks or links, as
    Notion keeps them (`kept_text`)."""
    return "".join(kept_text(r.text) for r in _runs(rich))


def _told(rich: Sequence[Mapping[str, Any]]) -> list[Any]:
    items = []
    for item in rich:
        # The link of a text is in both; `href` and the words of a mention, in one read.
        item = {**item, "href": None}
        kind = item.get("type") or "text"
        if kind != "text":
            (named,) = normalize_writable({"type": "rich_text", "rich_text": [item]})
            item = {**item, "plain_text": "", kind: named.get(kind)}
        items.append(item)
    return _kept_runs(items)


def _as_kept(block: Mapping[str, Any]) -> dict[str, Any]:
    """The block with its text in one form for those Notion makes one of. Done before
    `_normal`: a space beside a character Notion leaves out is at the edge of its line only
    once that is dropped. Of a block the version holds as Notion gives it (not `carried`: a
    row of a table, a paragraph with children) the text is its runs, every space
    kept: one sent has fewer fields than one read, and may be cut in other pieces. A
    block with no children holds none, whatever it says: whether Notion says so of one
    whose last were trashed is not known."""
    block = {**block, "has_children": bool(block.get("children"))}
    kind = block.get("type", "")
    payload = dict(block.get(kind) or {})

    def kept(rich: Sequence[Mapping[str, Any]]) -> list[Any]:
        return [_kept_item(item) for item in rich] if carried(block) else _kept_runs(rich)

    if "rich_text" in payload:
        payload["rich_text"] = kept(payload["rich_text"])
    if kind == "table_row":
        payload["cells"] = [kept(cell) for cell in payload.get("cells") or []]
    return {**block, kind: payload,
            "children": [_as_kept(c) for c in block.get("children") or []]}


def _kept_runs(rich: Sequence[Mapping[str, Any]]) -> list[Any]:
    """The text as its runs, every space kept, in the forms Notion keeps it in."""
    runs = [r for r in _runs([_kept_item(item) for item in rich]) if r.text or r.kind != "text"]
    return [run.dump() for run in _merged(runs)]


def _kept_item(item: Mapping[str, Any]) -> Mapping[str, Any]:
    (run,) = _runs([item])
    if run.kind != "text":
        return item
    url = run.href and _address(run.href)
    return {**item, "href": url, "text": {"content": kept_text(run.text),
                                          "link": {"url": url} if url else None}}


_WEB = re.compile(r"(https?)://([^/?#]+)(/[^?#]*)?(\?[^#]*)?(#.*)?", re.IGNORECASE | re.DOTALL)
# Letters the codec's rule of names (IDNA 2003) folds into others or drops, and the
# one browsers go by keeps: with one of them a name may be another domain's.
_OWN_LETTERS = re.compile("[\u00df\u1e9e\u03c2\u200c\u200d]")


def _address(url: str) -> str:
    """One form for the addresses Notion keeps as one, of the web only: the scheme
    and the host in small letters, the host in punycode, `/` for no path, a space of
    the path as %20, a space and any sign out of ASCII of the query as %XX."""
    found = _WEB.fullmatch(url)
    if found is None:
        return url
    scheme, place, path, query, anchor = found.groups()
    user, at, host = place.rpartition("@")
    name, colon, port = host.partition(":")
    if not _OWN_LETTERS.search(name):
        try:
            name = name.encode("idna").decode()
        except UnicodeError:
            pass  # no name of a domain: kept as it is
    query = re.sub(r"[ \u0080-\U0010ffff]+", lambda m: quote(m[0]), query or "")
    return (f"{scheme.lower()}://{user}{at}{name.lower()}{colon}{port}"
            f"{(path or '/').replace(' ', '%20')}{query}{anchor or ''}")


def _signs(run: _Run) -> list[str]:
    """The emphasis signs of a run, in the order they open when nothing else says."""
    return [s for s, on in (("**", run.bold), ("*", run.italic),
                            ("~~", run.strikethrough)) if on]


def _stretch(wanted: Sequence[Sequence[str]], n: int, sign: str) -> int:
    """How many runs from the `n`th on want `sign` without a break."""
    return next((k for k, signs in enumerate(wanted[n:]) if sign not in signs), len(wanted) - n)


def _then(head: list[str], children: list[str]) -> list[str]:
    """A block's own lines, then its children after a blank line."""
    return head + ([""] + children if children else [])


def _flanking(pieces: Sequence[str | tuple[str, bool]]) -> bool:
    """Whether every emphasis delimiter flanks as CommonMark reads it: an opener
    left-flanking, a closer right-flanking. A delimiter run is the delimiters of
    one sign standing side by side; its neighbours are the characters around it
    in the line, an escaping backslash too."""
    text = "".join(p if isinstance(p, str) else p[0] for p in pieces)
    at = 0
    spans = []
    for p in pieces:
        size = len(p if isinstance(p, str) else p[0])
        if not isinstance(p, str):
            spans.append((at, at + size, p[1]))
        at += size
    held: list[tuple[str, int, int]] = []  # open delimiters: sign, their run's length, start
    for n, (start, end, opens) in enumerate(spans):
        sign = text[start]
        left = right = n
        while left > 0 and spans[left - 1][1] == start and text[start - 1] == sign:
            left -= 1
            start = spans[left][0]
        while right + 1 < len(spans) and spans[right + 1][0] == end and text[end] == sign:
            right += 1
            end = spans[right][1]
        # A close of one run against an open of the next is one delimiter run:
        # CommonMark cannot tell where one ends.
        if len({spans[k][2] for k in range(left, right + 1)}) > 1:
            return False
        before = text[start - 1] if start else ""
        after = text[end] if end < len(text) else ""
        near, far = (after, before) if opens else (before, after)
        if _space(near) or (_punct(near) and not (_space(far) or _punct(far))):
            return False
        if not opens:
            held.pop()
            continue
        # An opener that could close too closes what is open of its sign,
        # unless the rule of three keeps the two apart.
        length = end - start
        closes = not (_space(before) or (_punct(before) and not (_space(after) or _punct(after))))
        if closes and any(
            other == sign and at != start
            and ((size + length) % 3 or not (size % 3 or length % 3))
            for other, size, at in held
        ):
            return False
        held.append((sign, length, start))
    return True


def _bared(pieces: Sequence[str | tuple[str, bool]]) -> list[str | tuple[str, bool]]:
    """The pieces with the character a delimiter has on its far side written as a
    character reference, where the near side is punctuation and the far side
    neither punctuation nor a space: CommonMark lets such a delimiter flank only
    beside one or the other, and a reference begins and ends with punctuation
    (`&#x61;`). Only a character of text is written so, not one of a code span."""
    edges = []
    at = 0
    for p in pieces:
        edges.append(at)
        at += len(p if isinstance(p, str) else p[0])
    text = "".join(p if isinstance(p, str) else p[0] for p in pieces)
    ends: dict[int, set[int]] = {}  # the pieces of text to bare: their first (0), last (-1)
    for n, p in enumerate(pieces):
        if isinstance(p, str):
            continue
        start, end = edges[n], edges[n] + len(p[0])
        before = text[start - 1] if start else ""
        after = text[end] if end < len(text) else ""
        near, far, k = (after, before, n - 1) if p[1] else (before, after, n + 1)
        if _punct(near) and not (_space(far) or _punct(far)) and isinstance(pieces[k], str):
            ends.setdefault(k, set()).add(-1 if p[1] else 0)
    out = list(pieces)
    for k, sides in ends.items():
        piece = pieces[k]
        assert isinstance(piece, str)
        if len(piece) == 1:
            out[k] = _entities(piece)
        else:
            out[k] = ((_entities(piece[0]) if 0 in sides else piece[0]) + piece[1:-1]
                      + (_entities(piece[-1]) if -1 in sides else piece[-1]))
    return out


def _space(c: str) -> bool:
    """CommonMark's Unicode whitespace; a line's edge counts as one."""
    return not c or c in "\t\n\f\r" or unicodedata.category(c) == "Zs"


def _punct(c: str) -> bool:
    """CommonMark's Unicode punctuation: categories P and S (all of ASCII's)."""
    return bool(c) and unicodedata.category(c)[0] in "PS"


def _escaped(text: str, *, start: bool, end: bool) -> str:
    out = "".join("\\" + c if c in _INLINE_SIGNS else c for c in text)
    if start and end:
        out = _DELIMITER.sub(r"\\\1", out)
    if start:
        out = _LINE_START.sub(lambda m: "\\" + m[1] if m[1] else m[2] + "\\" + m[3], out, count=1)
        out = _EDGE_START.sub(lambda m: _entities(m[0]), out)
    if end:
        out = _EDGE_END.sub(lambda m: _entities(m[0]), out)
    return out


def _entities(text: str) -> str:
    return "".join(f"&#x{ord(c):X};" for c in text)


def _code_span(text: str) -> str:
    longest = max((len(m) for m in _BACKTICKS.findall(text)), default=0)
    ticks = "`" * (longest + 1)
    # A span of spaces alone is read as it is; any other loses one space at each
    # end when it has one at both: the pad keeps its own.
    edged = text.startswith(("`", " ")) or text.endswith(("`", " "))
    pad = " " if edged and text.strip(" ") else ""
    return f"{ticks}{pad}{text}{pad}{ticks}"


def _url(href: str) -> str:
    """A link's destination as CommonMark reads it back the same: in `<>`, its
    signs escaped, when it holds a space, a bracket, a backslash or an entity."""
    if any(c in href for c in " ()<>\\") or _ENTITY.search(href):
        return "<" + re.sub(r"([\\<>&])", r"\\\1", href) + ">"
    return href


# -- markdown read back: the blocks to write (append_body, create_page) ----------

# The languages Notion takes for code in a request (`languageRequest` of its API
# reference); another is written as plain text, and said (`Parsed.fences`).
LANGUAGES = frozenset({
    "abap", "abc", "agda", "arduino", "ascii art", "assembly", "bash", "basic", "bnf", "c",
    "clojure", "coffeescript", "coq", "c++", "c#", "css", "dart", "dhall", "diff", "docker",
    "ebnf", "elixir", "elm", "erlang", "flow", "fortran", "f#", "gherkin", "glsl", "go",
    "graphql", "groovy", "haskell", "hcl", "html", "idris", "java", "javascript", "json",
    "julia", "kotlin", "latex", "less", "lisp", "livescript", "llvm ir", "lua", "makefile",
    "markdown", "markup", "mathematica", "matlab", "mermaid", "nix", "notion formula",
    "objective-c", "ocaml", "pascal", "perl", "php", "plain text", "powershell", "prolog",
    "protobuf", "purescript", "python", "r", "racket", "reason", "ruby", "rust", "sass",
    "scala", "scheme", "scss", "shell", "smalltalk", "solidity", "sql", "swift", "toml",
    "typescript", "vb.net", "verilog", "vhdl", "visual basic", "webassembly", "xml", "yaml",
    "java/c/c++/c#",
})
# What CommonMark reads beside the subset and the converter cannot write.
_TASK = re.compile(r"^\[([ xX])\](?:[ \t]+|$)")
_INLINE_MARKS = {"strong": "bold", "em": "italic", "s": "strikethrough"}
_DEFINITION = re.compile(r"\[((?:[^\]\\]|\\.)+)\]:")
# A link Notion takes: a whole URL, its scheme first, or a page of Notion's own
# from its root, `/<32 hex>`, and a block of it, `/<32 hex>#<32 hex>`, kept as
# they are. Notion answers 400 to a uuid with hyphens, a query, any other
# path, `//host`: refused here first. So is a link that opens a file or runs a
# script where it is clicked, `data:` too but for an image.
# Notion answers 400 to each of these too ("Invalid URL for link", seen on an
# append at API 2026-03-11); an image's `data:` was not tried.
_LINK = re.compile(
    r"^(?!(?i:file|javascript|vbscript|data(?!:image/(?:gif|png|jpeg|webp);)):)"
    r"(?:[A-Za-z][A-Za-z0-9+.-]*:|/[0-9a-f]{32}(?:#[0-9a-f]{32})?\Z)")


class Parsed(NamedTuple):
    """The blocks a markdown body makes, and what of it they hold otherwise than it
    says, each a text naming its line: code in a language Notion does not have,
    written as plain text; words after the language of code, not written; a list that
    starts elsewhere than 1, written without its start, so that Notion numbers it from 1
    or on from the numbered items right before it (which of the two is not looked at); a
    list that starts at 1 right after another, which goes on with the count of that one;
    a character Notion leaves out of a text.
    Notion answers 400 to `list_start_index` and `list_format`, and the whole request
    with them is lost: neither is ever sent."""

    blocks: list[dict[str, Any]]
    fences: tuple[str, ...] = ()
    starts: tuple[str, ...] = ()
    cut: tuple[str, ...] = ()
    # What is to be said of the list it begins with, one from 1, where a numbered item
    # stands right before what is written; None where it begins with another block.
    goes_on: str | None = None

    @property
    def of_text(self) -> tuple[str, ...]:
        """Those of the text of a block, whatever stands before it."""
        return self.fences + self.cut

    @property
    def changed(self) -> tuple[str, ...]:
        return self.fences + self.starts + self.cut


def parsed(markdown: str) -> Parsed:
    """The blocks a markdown body makes, in the subset `render` writes:
    each a block of the API with its children under its key `children`; text
    cut into objects of 2000 characters. Anything else is `invalid_value`
    naming its line and what it is: a block or a mark out of the subset, a
    placeholder of a block markdown does not carry."""
    tokens = _tokens(markdown, _BODY)
    parser = _Parser(tokens, _BODY)
    blocks = parser.blocks(0, len(tokens))[0]
    return Parsed(blocks, tuple(parser.fences), tuple(parser.starts), tuple(parser.cut),
                  parser.goes_on)


def parse(markdown: str) -> list[dict[str, Any]]:
    """The blocks of `parsed` alone."""
    return parsed(markdown).blocks


def inline(text: str) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
    """The `rich_text` of a comment, and what Notion leaves out of it (`Parsed.cut`):
    markdown of one paragraph,
    the marks and links `parse` reads inside one; a block, a second paragraph
    or what the subset lacks is `invalid_value` naming its line."""
    tokens = _tokens(text, _COMMENT)
    parser = _Parser(tokens, _COMMENT)
    if tokens and tokens[0].type != "paragraph_open":
        raise parser.refused(tokens[0], f"a {_kind(tokens[0])}")
    if len(tokens) > 3:
        extra = tokens[3]
        raise parser.refused(extra, "a second paragraph" if extra.type == "paragraph_open"
                             else f"a {_kind(extra)}")
    spans = parser.inline(tokens[1]) if tokens else []
    return rich_text("the comment", spans), tuple(parser.cut)


def nothing_kept(rich: Sequence[Mapping[str, Any]]) -> bool:
    """Whether Notion would keep nothing of the text but blanks."""
    return not plain_of(rich).strip(BLANK)


class _Where(NamedTuple):
    """What a refusal names: the text's name and what it may hold."""

    name: str
    subset: str


_BODY = _Where("body", "the subset is paragraphs, headings 1-4, lists, to-dos, quotes, code, "
               "rules, bold, italic, strikethrough, code spans and links")
_COMMENT = _Where("text", "a comment takes one paragraph of text: bold, italic, "
                  "strikethrough, code spans and links")


_CELL = _Where("cell", "a cell takes text: bold, italic, strikethrough, code spans, links "
                "and <br> for a line break")
# A line break in a cell of a GFM table, as `_Out.cell` writes it.
_CELL_BREAK = "<br>"


def row(markdown: str, width: int) -> tuple[list[list[dict[str, Any]]], tuple[str, ...]]:
    """The `cells` of a row of a table `width` cells wide, and what is not kept of the
    line (`Parsed.cut`), from one line of a
    GFM table, `| a | b |`, as `render` writes it: in a cell `\\|` is a `|`,
    `<br>` a line break, the rest the marks and links of `inline`, a sign that
    would start a block only text. Anything else is `invalid_value`."""
    line = markdown.strip()
    pieces = _cells(line)
    if "\n" in line or len(pieces) < 3 or pieces[0].strip() or pieces[-1].strip():
        raise Refused("invalid_value", "markdown of a row of a table is one line of a GFM "
                      "table, | a | b |")
    cells = pieces[1:-1]
    if len(cells) != width:
        raise Refused("invalid_value", f"the table is {width} cells wide; the row has "
                      f"{len(cells)} cells")
    out = []
    before, _, after = markdown.partition(line)
    cut = told_codes("cell line 1", set(before + after) - set(BLANK),
                     "it stands outside the cells")
    for cell in cells:
        # Read whole: a `<br>` inside a code span is the span's text.
        tokens = _reader().parseInline(cell.strip(_SPACE), {})
        parser = _Parser(tokens, _CELL)
        out.append(rich_text("cell", parser.inline(tokens[0]) if tokens else []))
        cut += parser.cut
    return out, tuple(cut)


def _cells(line: str) -> list[str]:
    """A line of a GFM table cut at each `|` not escaped; an escaped one, `\\|`,
    is a `|` of its cell, as GFM reads it inside a code span too: whatever stands before
    that backslash, another one too."""
    pieces = [""]
    for c in line:
        if c != "|":
            pieces[-1] += c
        elif pieces[-1].endswith("\\"):
            pieces[-1] = pieces[-1][:-1] + c
        else:
            pieces.append("")
    return pieces


def _reader() -> Any:
    from markdown_it import MarkdownIt
    from markdown_it.rules_block import heading, lheading, paragraph, reference
    from markdown_it.rules_inline import entity

    def newlines(state: Any) -> None:
        # The reader's own rule, but for U+0000, which it makes U+FFFD with no word: Notion
        # leaves it out of a text, and a write says so.
        state.src = re.sub(r"\r\n?", "\n", state.src)

    def lines(rule: Any) -> Any:
        """The rule, its text less the spaces and tabs at its edges alone: the reader's own
        takes U+00A0, U+3000 and other blanks for them, and drops them with no word."""
        def kept(state: Any, start: int, end: int, silent: bool) -> bool:
            found: bool = rule(state, start, end, silent)
            if found:
                text = state.tokens[-2]
                text.content = state.getLines(*text.map, state.blkIndent, False).strip(BLANK)
            return found
        return kept

    def title(state: Any, start: int, end: int, silent: bool) -> bool:
        # The same for a line of `#`, less the ones that close it.
        found: bool = heading(state, start, end, silent)
        if found and not silent:
            opened, text, _ = state.tokens[-3:]
            begins = state.bMarks[start] + state.tShift[start] + len(opened.markup)
            said = state.src[begins:state.eMarks[start]].rstrip(_SPACE)
            unclosed = said.rstrip("#")
            text.content = (unclosed if unclosed.endswith((" ", "\t")) else said).strip(_SPACE)
        return found

    def definition(state: Any, start: int, end: int, silent: bool) -> bool:
        # Noted, not taken: its text goes on to be read as a paragraph, and
        # `_tokens` tells a definition from a link that only looks like one.
        if reference(state, start, end, True):
            state.env.setdefault(_DEFINED, []).append(start)
        return False

    def character(state: Any, silent: bool) -> bool:
        # The reader's own rule, but for the characters it holds for none, the controls among
        # them: CommonMark has U+FFFD for U+0000 and for what is no character alone.
        found: bool = entity(state, silent)
        if found and not silent and (said := state.tokens[-1].markup).startswith("&#"):
            number = said[2:-1].lower()
            code = int(number[1:], 16) if number.startswith("x") else int(number)
            if 0 < code <= sys.maxunicode and not 0xD800 <= code <= 0xDFFF:
                state.tokens[-1].content = chr(code)
        return found

    # The table rule too, though no table is written: one read_body gives is
    # refused by its line, not taken for a paragraph of its pipes.
    reader = MarkdownIt("commonmark").enable(["strikethrough", "table"])
    # A link is written to Notion as it was written, not percent-encoded.
    reader.normalizeLink = lambda url: url  # type: ignore[method-assign]
    # Every link is read as one: the reader's own check would leave one of a
    # scheme it does not like as text, with no word. `_LINK` refuses it.
    reader.validateLink = lambda url: True  # type: ignore[method-assign]
    # Past this the reader drops what stands deeper, with no word; a list and its
    # item are two of its levels. `_Parser.block` refuses well before.
    reader.options["maxNesting"] = 2 * READER_DEPTH + 1
    reader.core.ruler.at("normalize", newlines)
    reader.block.ruler.at("reference", definition)
    reader.block.ruler.at("heading", title, {"alt": ["paragraph", "reference", "blockquote"]})
    reader.block.ruler.at("lheading", lines(lheading))
    reader.block.ruler.at("paragraph", lines(paragraph))
    reader.inline.ruler.at("entity", character)
    return reader


# The lines `_reader` saw a link reference definition begin at, in its env.
_DEFINED = "defined_at"


def _tokens(markdown: str, where: _Where) -> list[Any]:
    """The tokens of the markdown; Refused where it holds a link reference
    definition. Text that reads as one and, as a paragraph, begins with a link is
    that link: ``[`a]:b`](url)``, the bracket and the colon in a code span."""
    env: dict[str, Any] = {}
    tokens = _reader().parse(markdown, env)
    if defined := env.get(_DEFINED):
        linked = {tok.map[0] for tok in tokens if tok.type == "inline" and tok.map
                  and tok.children and tok.children[0].type == "link_open"}
        for line in defined:
            if line not in linked:
                raise _definition(markdown, line, where)
    return tokens


def _kind(tok: Any) -> str:
    return "heading" if tok.type == "heading_open" else tok.type.removesuffix("_open")


def _definition(markdown: str, line: int, where: _Where) -> Refused:
    """A link reference definition (`[label]: url`) at `line`, from 0: Notion has
    none, and what it names would be lost."""
    # Its label may go on over the next line: then it is not named.
    found = _DEFINITION.search(re.split(r"\r\n?|\n", markdown)[line])
    label = f" [{found[1]}]:" if found else ""
    return Refused("invalid_value", f"{where.name} line {line + 1}: a link reference definition"
                   f"{label} is not in the subset; write the link inline, [text](url)")


class _Parser:
    def __init__(self, tokens: Sequence[Any], where: _Where) -> None:
        self.t = tokens
        self.where = where
        # The level of the blocks being read, the top one being 1.
        self.depth = 0
        # What is written otherwise than the markdown says (`Parsed`).
        self.fences: list[str] = []
        self.starts: list[str] = []
        self.cut: list[str] = []
        self.goes_on: str | None = None

    def at(self, tok: Any) -> str:
        return f"{self.where.name} line {tok.map[0] + 1}" if tok.map else self.where.name

    def line(self, tok: Any) -> str:
        return f"{self.at(tok)}: "

    def refused(self, tok: Any, what: str) -> Refused:
        return Refused("invalid_value", f"{self.line(tok)}{what}; {self.where.subset}")

    def blocks(self, i: int, stop: int) -> tuple[list[dict[str, Any]], int]:
        out: list[dict[str, Any]] = []
        self.depth += 1
        while i < stop:
            tok = self.t[i]
            if tok.type == "ordered_list_open" and tok.attrGet("start") is None:
                said = (f"{self.line(tok)}the list goes on with the count of the numbered "
                        "items right before it, not from 1")
                if out and out[-1]["type"] == "numbered_list_item":
                    self.starts.append(said)
                elif self.depth == 1 and not out:
                    self.goes_on = said
            block, i = self.block(i)
            out += block
        self.depth -= 1
        return out, i

    def close(self, i: int) -> int:
        """The index after the close of the token opened at `i`."""
        depth = 0
        for j in range(i, len(self.t)):
            depth += self.t[j].nesting
            if depth == 0:
                return j + 1
        return len(self.t)

    def block(self, i: int) -> tuple[list[dict[str, Any]], int]:
        tok = self.t[i]
        kind = tok.type
        if self.depth > DEPTH_MAX:
            raise Refused("invalid_value", f"{self.line(tok)}blocks "
                          f"nested deeper than {DEPTH_MAX} levels, more than Notion holds; raise "
                          "what stands there, or put it on a page of its own")
        if kind == "paragraph_open":
            return [_block("paragraph", self.inline(self.t[i + 1]))], i + 3
        if kind == "heading_open":
            level = int(tok.tag[1])
            if level > 4:
                raise self.refused(tok, f"a heading of level {level}: Notion has levels 1 to 4")
            kind = f"heading_{level}"
            return [_block(kind, self.inline(self.t[i + 1]), **_beside_text(kind, {}))], i + 3
        if kind == "hr":
            return [{"object": "block", "type": "divider", "divider": {}}], i + 1
        if kind in ("fence", "code_block"):
            return [self.code(tok)], i + 1
        if kind == "html_block":
            if (html := tok.content.strip(BLANK)) == EMPTY_PARAGRAPH:
                return [_block("paragraph", [])], i + 1
            raise self.refused(tok, f"HTML {html[:40]!r}"
                           + (": a block markdown does not carry cannot be written back"
                              if tok.content.lstrip().startswith("<!-- notion:") else ""))
        if kind == "blockquote_open":
            end = self.close(i)
            return [self.holder("quote", i + 1, end - 1)], end
        if kind in ("bullet_list_open", "ordered_list_open"):
            end = self.close(i)
            start = tok.attrGet("start")  # None: the list is not numbered, or starts at 1
            if start is not None:
                self.starts.append(f"{self.line(tok)}the start of the list, {start}, is not "
                                   "kept, for Notion's API takes none: it is numbered from 1, "
                                   "or on from the numbered items right before it")
            items: list[dict[str, Any]] = []
            j = i + 1
            while j < end - 1:
                item_end = self.close(j)
                kind_of = "numbered_list_item" if kind == "ordered_list_open" else "bulleted_list_item"
                items.append(self.holder(kind_of, j + 1, item_end - 1))
                j = item_end
            return items, end
        raise self.refused(tok, f"a {kind.removesuffix('_open')} is not in the subset")

    def holder(self, kind: str, i: int, stop: int) -> dict[str, Any]:
        """A list item or a quote: its first paragraph is its text, the rest its
        children; with no paragraph first, no text."""
        payload: dict[str, Any] = {}
        text: list[Span] = []
        if i < stop and self.t[i].type == "paragraph_open":
            inline = self.t[i + 1]
            task = _TASK.match(inline.content) if kind == "bulleted_list_item" else None
            if task:
                kind = "to_do"
                payload["checked"] = task[1] != " "
                inline = _without_task(inline)
            text = self.inline(inline)
            i += 3
        children, _ = self.blocks(i, stop)
        block = _block(kind, text, **_beside_text(kind, payload))
        if children:
            block["children"] = children
        return block

    def code(self, tok: Any) -> dict[str, Any]:
        # The longest start of the info string that names a language ("visual basic x"),
        # else its first word, as CommonMark reads the language ("python extra").
        info = tok.info.strip() if tok.type == "fence" else ""
        low = info.lower()
        known = max((len(name) for name in LANGUAGES
                     if low.startswith(name) and not low[len(name):len(name) + 1].strip()),
                    default=0)
        named = info[:known] or (info.split() or [""])[0]
        language = named.lower() or PLAIN_CODE
        if language not in LANGUAGES:
            self.fences.append(f"{self.line(tok)}code in {named[:40]!r} is written as "
                               f"{PLAIN_CODE}: Notion has no such language")
            language = PLAIN_CODE
        if words := info[len(named):].strip():
            self.fences.append(f"{self.line(tok)}the words after the language of code, "
                               f"{words[:40]!r}, are not written: Notion keeps none")
        content = tok.content.removesuffix("\n")
        self.leaves_out(tok, content)
        return _block("code", [Span(content)], **_beside_text("code", {"language": language}))

    def inline(self, tok: Any) -> list[Span]:
        spans: list[Span] = []
        # How deep each mark is open: `**a **b** c**` is bold within bold.
        marks: dict[str, int] = {}
        href: str | None = None
        linked = False  # the open link has text
        for child in tok.children or []:
            kind = child.type
            if kind == "html_inline" and self.where is _CELL and child.content == _CELL_BREAK:
                kind = "hardbreak"
            if kind in ("text", "softbreak", "hardbreak", "code_inline"):
                text = "\n" if kind.endswith("break") else child.content
                linked = linked or bool(text)
                own = {m: True for m, depth in marks.items() if depth}
                if kind == "code_inline":
                    own["code"] = True
                if spans and spans[-1].marks == own and spans[-1].href == href:
                    spans[-1] = Span(spans[-1].text + text, own, href)
                else:
                    spans.append(Span(text, own, href))
            elif kind.removesuffix("_open") in _INLINE_MARKS:
                mark = _INLINE_MARKS[kind.removesuffix("_open")]
                marks[mark] = marks.get(mark, 0) + 1
            elif kind.removesuffix("_close") in _INLINE_MARKS:
                marks[_INLINE_MARKS[kind.removesuffix("_close")]] -= 1
            elif kind == "link_open":
                if child.attrGet("title"):
                    raise self.refused(tok, "a link title: Notion keeps no title of a link")
                href = str(child.attrGet("href"))
                if not _LINK.match(href):
                    raise self.refused(tok, f"a link to {href!r}: a link is a whole URL, "
                                   "such as https://example.com/page, or /<page id>; one of "
                                   "file:, javascript:, vbscript: or data: is not written")
                if (signs := units(href)) > LINK_MAX:
                    raise self.refused(tok, f"a link of {signs} signs, {href[:60]}...: Notion "
                                       f"takes at most {LINK_MAX}, an emoji counted as two")
                linked = False
            elif kind == "link_close":
                # Notion keeps a link on its text only: one with none would be lost.
                if not linked:
                    raise self.refused(tok, f"a link with no text to {href!r}: write its "
                                       "text, [text](url)")
                href = None
            elif kind == "html_inline":
                raise self.refused(tok, f"inline HTML {child.content!r}")
            else:
                raise self.refused(tok, f"{kind} is not in the subset")
        # Such a line is empty once Notion has it, and `render` has no markdown for one: the
        # write could not be reverted.
        if self.where is _BODY and any("\n" in s.text for s in spans) and not all(_lines([
                {"text": {"content": kept_text(s.text)}, "annotations": s.marks}
                for s in spans])):
            raise self.refused(tok, "an empty line inside a block (a line of spaces, or of "
                               "signs Notion does not keep, such as U+200B): take it out, or "
                               "begin a new block")
        self.leaves_out(tok, *(s.text for s in spans))
        return [Span(s.text, {m: True for m in s.marks}, s.href) for s in spans if s.text]

    def leaves_out(self, tok: Any, *texts: str) -> None:
        self.cut += left_out(self.at(tok), *texts)


def _without_task(tok: Any) -> Any:
    """The paragraph of a task item with its `[ ]` taken off its first text."""
    children = list(tok.children or [])
    head = children[0]
    rest = _TASK.sub("", head.content, count=1)
    copy = head.copy(content=rest)
    return tok.copy(children=[copy, *children[1:]])


def _block(kind: str, spans: Sequence[Span], **fields: Any) -> dict[str, Any]:
    return {"object": "block", "type": kind,
            kind: {"rich_text": rich_text(kind, spans), **fields}}


# -- the text as read (a search) -------------------------------------------------


def visible(markdown: str) -> str:
    """The text of a body `render` wrote, as it is read: its words without the
    signs of markdown, a block on its own lines, the cells of a row of a table
    joined by ` | `. After a block's text its links' addresses, one to a line;
    before code its language. Of a placeholder, only what the file is called.
    Nothing is refused: a body too deep to be read, some 450 blocks one inside
    another, is given as it is, with its markdown. The reader calls itself for each,
    so how deep that is depends on the stack of the caller."""
    try:
        return _seen(markdown)
    except RecursionError:
        return markdown


def _seen(markdown: str) -> str:
    """`visible` of a body the stack is enough for; RecursionError of a deeper one."""
    reader = _reader()
    # A text that looks like a definition is text here: none is written.
    reader.disable("reference")
    # Every link is one, whatever its scheme, and a block is read at any depth the
    # stack allows: the bounds of a reader that makes a page of HTML would lose text.
    reader.validateLink = lambda url: True
    reader.options["maxNesting"] = sys.maxsize
    tokens = reader.parse(markdown, {})
    out: list[str] = []
    row: list[tuple[str, list[str]]] | None = None  # the cells of the open row
    for n, tok in enumerate(tokens):
        if tok.type == "inline":
            if n > 1 and tokens[n - 2].type == "list_item_open" and _TASK.match(tok.content):
                tok = _without_task(tok)
            words, urls = _words(tok)
            if row is None:
                out += [words, *urls]
            else:
                row.append((words.replace("\n", " "), urls))
        elif tok.type == "tr_open":
            row = []
        elif tok.type == "tr_close" and row is not None:
            if any(words for words, _urls in row):
                out.append(" | ".join(words for words, _urls in row))
            out += [url for _text, urls in row for url in urls]
            row = None
        elif tok.type in ("fence", "code_block"):
            out += [tok.info.strip(), tok.content.removesuffix("\n")]
        elif tok.type == "html_block":
            # A placeholder is a comment, an empty paragraph a tag: neither is
            # text. What stands after a placeholder on its line is.
            for rest in reader.parseInline(tok.content.strip(), {}):
                words, urls = _words(rest)
                out += [words.strip(), *urls]
    return "\n".join(part for part in out if part)


def _words(tok: Any) -> tuple[str, list[str]]:
    """The text of an inline token and the addresses of its links and images."""
    words: list[str] = []
    urls: list[str] = []
    for child in tok.children or []:
        # An escaped sign is a `text_special` where the reader has not joined it to
        # the text beside it: the label of an image, in some versions.
        if child.type in ("text", "text_special", "code_inline"):
            words.append(child.content)
        elif child.type in ("softbreak", "hardbreak") or child.content == _CELL_BREAK:
            words.append("\n")
        elif child.type == "image":
            label, inside = _words(child)
            words.append(label)
            urls += [*inside, str(child.attrGet("src"))]
        elif child.type == "link_open":
            urls.append(str(child.attrGet("href")))
    return "".join(words), urls


# One request to Notion carries at most this many blocks in an array, this many
# levels of nesting and this many blocks in all, in REQUEST_BYTES_MAX bytes.
REQUEST_ARRAY_MAX = 100
REQUEST_LEVELS_MAX = 2
REQUEST_BLOCKS_MAX = 1000
# What is kept of those bytes for the keys around the blocks: `children`, `position` with
# the id of a block.
AROUND_BYTES = 1000


# A block left out of a request: the children still to append under the block
# at `path` — indices into the request's blocks, then into each one's children.
Later = tuple[tuple[int, ...], list[dict[str, Any]]]


class Request(NamedTuple):
    children: list[dict[str, Any]]  # the payload's `children`
    taken: int  # how many of the blocks side by side it holds
    blocks: int  # how many blocks it holds in all
    later: list[Later]
    bytes: int  # how many they take of it; what goes around them, AROUND_BYTES at most


def size(tree: Sequence[Mapping[str, Any]]) -> int:
    """How many blocks `parse`'s tree holds, its children's children too."""
    return sum(1 + size(b.get("children") or []) for b in tree)


def next_request(blocks: Sequence[Mapping[str, Any]],
                 of: Sequence[Mapping[str, Any]] | None = None, *,
                 around: int = AROUND_BYTES) -> Request:
    """The `children` of the next request for `blocks` side by side (`parse`'s
    tree): as many of the first ones as one request carries by its count of blocks and
    by its bytes, each with its children inside down to two levels. One that does not
    fit in what is left of the request begins the next one. One that does not fit in a
    request of its own goes there alone, without its children: those are cut into
    requests by this same rule, where a level less at a time would leave each kept child
    a request for its own. Gives the payload, how many of `blocks` it holds and, in
    order, the children left out, to append under their block once its id is known.

    At least one block is taken: one that passes a request by itself, with no children,
    is refused `body_too_large`, by its number in `of`, the tree `blocks` are a part of
    (None: they are all of it). `around`: the bytes kept for what goes around them."""
    payload: list[dict[str, Any]] = []
    later: list[Later] = []
    count = used = 0
    for i, block in enumerate(blocks[:REQUEST_ARRAY_MAX]):
        for levels in (REQUEST_LEVELS_MAX, 0):
            api, n, rest = _in_request(block, levels, (i,))
            takes = _bytes(api)
            fits = (count + n <= REQUEST_BLOCKS_MAX
                    and used + takes <= REQUEST_BYTES_MAX - around)
            if fits or payload:
                break
        if not fits:
            if payload:
                break
            tree = blocks if of is None else of
            raise _block_too_long(
                next(n for n, one in enumerate(_each(tree), 1) if one is block), block, around)
        payload.append(api)
        later += rest
        count += n
        used += takes
    return Request(payload, len(payload), count, later, used)


def _bytes(api: Mapping[str, Any]) -> int:
    """What a block takes of a request, the comma after it too."""
    return len(wire(api)) + len(", ")


def _each(tree: Sequence[Mapping[str, Any]]) -> Iterator[Mapping[str, Any]]:
    """The blocks of the tree as it is read, those at any depth."""
    for block in tree:
        yield block
        yield from _each(block.get("children") or [])


def _bare_bytes(block: Mapping[str, Any]) -> int:
    """The bytes of a block with nothing under it."""
    return _bytes(_in_request(block, 0, ())[0])


def _block_too_long(number: int, block: Mapping[str, Any], around: int = 0) -> Refused:
    """The refusal of a block no request holds, the `number`th of its tree from 1."""
    return too_long(f"block {number} ({block['type']}; nested blocks count too)",
                    _bare_bytes(block), block=True, around=around)


def _in_request(
    block: Mapping[str, Any], levels: int, path: tuple[int, ...]
) -> tuple[dict[str, Any], int, list[Later]]:
    """The block with its children down to `levels`, at most 100 to an array; how
    many blocks that is; the children left out."""
    kind = block["type"]
    api = {k: v for k, v in block.items() if k != "children"}
    kids = list(block.get("children") or [])
    if not kids:
        return api, 1, []
    if levels == 0:
        return api, 1, [(path, kids)]
    inner = [_in_request(kid, levels - 1, (*path, j))
             for j, kid in enumerate(kids[:REQUEST_ARRAY_MAX])]
    api[kind] = {**api[kind], "children": [kid for kid, _n, _rest in inner]}
    rest = [item for _kid, _n, kid_rest in inner for item in kid_rest]
    if len(kids) > REQUEST_ARRAY_MAX:
        rest.append((path, kids[REQUEST_ARRAY_MAX:]))
    return api, 1 + sum(n for _kid, n, _rest in inner), rest


def one_request(tree: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The blocks `parse` gives as the `children` of one request. Refused
    `invalid_value` when they do not fit one request, and `body_too_large` where one of
    them, at any depth, would fit none (`next_request`). Nothing is kept for what goes
    around them: the caller measures the request whole."""
    if len(tree) > REQUEST_ARRAY_MAX:
        raise Refused("invalid_value", f"body: {len(tree)} blocks side by side; one "
                      f"request carries at most {REQUEST_ARRAY_MAX}")
    request = next_request(tree, around=0)
    if request.later or request.taken < len(tree):
        whole = sum(_bytes(_in_request(block, REQUEST_LEVELS_MAX, ())[0]) for block in tree)
        if whole > REQUEST_BYTES_MAX:
            for n, block in enumerate(_each(tree), 1):
                if _bare_bytes(block) > REQUEST_BYTES_MAX:
                    raise _block_too_long(n, block)
            raise too_long("body", whole)
        raise Refused(
            "invalid_value",
            f"body: blocks nested deeper than {REQUEST_LEVELS_MAX} levels under the top "
            f"one, more than {REQUEST_ARRAY_MAX} side by side or more than "
            f"{REQUEST_BLOCKS_MAX} in all; one request carries at most that",
        )
    return request.children
