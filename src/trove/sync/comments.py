"""Comments of a page: `add_comment`, a comment
on the page or a reply in one of its discussions, and `comments`, those of the
page and of each block of its tree read live, one on a block naming it. With
`anchor`, both are of one block of the page instead.

The text is markdown of one paragraph, read by the body's converter into the
`rich_text` of `POST /v1/comments` (`trove.body.inline`), and written back by
it when read; Notion's own `markdown` is not sent: its reading changes with
`markdown_version`. The rights are the page's, checked by the caller as
for `update_page`. A reply's discussion is looked for among the comments
Notion lists on that page: the page it is on is Notion's word, not the
caller's.

The caller reads a body as markdown and never sees its blocks: a block is named
by `anchor`, a fragment of its text as the caller sees it: the line read_body
gives the block, its marker (`## `, `- `, `> `...) with it, or any run of its
text as markdown or as plain text, a caption and a cell of a table row too, which
read_body leaves to a placeholder. The marker is matched, not taken off: `## A`
names a heading, never a paragraph `A`. It is found in the page's tree read
live (`body_read.tree`: not inside a sub-page or a database, nor inside a copy
of a synced block, whose blocks are its original's page's).
It names exactly one block or nothing is sent. Notion lists a block's comments
only by that block, not by its page: a reply in a block's discussion takes its
anchor too.

A comment has no revert: Notion lets an integration delete only its own.
The row keeps the text from the start (`after_json`), the ids once it is
made. The POST is never sent twice: a second one is a second comment, so a
lost answer is `outcome_unknown`.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from functools import partial
from typing import Any

from trove import body
from trove.notion import (
    NotionClient,
    NotionHTTPError,
    NotionIncomplete,
    RateLimited,
    Stopped,
    WriteUncertain,
    next_cursor,
)
from trove.sync import body_read
from trove.sync.write_journal import (
    LANDED_THEN_FAILED,
    Journal,
    Unknown,
    dumps,
    failure,
)
from trove.write_values import Refused


def add_comment(conn: sqlite3.Connection, client: NotionClient, journal: Journal,
                page_id: str, request: dict) -> dict:
    """The comment made, on the page or on the block of `anchor`, or in its
    discussion `discussion_id`: its id, its discussion's, and its block's."""
    text = request.get("text")
    if not isinstance(text, str):
        raise Refused("invalid_value", "text must be the comment, a text")
    rich = body.inline(text)
    discussion = request.get("discussion_id")
    if discussion is not None and (not isinstance(discussion, str) or not discussion):
        raise Refused("invalid_value", "discussion_id must be the id of a discussion of the "
                      "page, as comments gives it")
    anchor = request.get("anchor")
    block_id = None if anchor is None else _anchored(conn, client, page_id, anchor)
    on = page_id if block_id is None else block_id
    if discussion is None:
        parent = {"page_id": page_id} if block_id is None else {"block_id": block_id}
        payload: dict[str, Any] = {"parent": parent, "rich_text": rich}
    else:
        named = f"page {page_id}" if block_id is None else f"block {block_id} of page {page_id}"
        payload = {"discussion_id": _discussion(client, on, named, discussion),
                   "rich_text": rich}
    where = {} if block_id is None else {"block_id": block_id, "anchor": anchor}
    journal.open("pending", after_json=dumps({**where, "text": text}))
    if request.get("dry_run"):
        write_id = journal.end("dry_run")
        return {"ok": True, "dry_run": True, "write_id": write_id,
                "notion_request": {"method": "POST", "path": "/v1/comments", "body": payload}}
    try:
        made = client.create_comment(payload)
    except WriteUncertain as exc:
        raise Unknown(f"the answer to the comment was lost ({exc.reason})") from None
    except (NotionHTTPError, RateLimited, Stopped) as exc:
        raise failure(exc) from None
    try:
        done = {"comment_id": made["id"], "discussion_id": made.get("discussion_id")}
        if block_id is not None:
            done["block_id"] = block_id
        journal.end("done", after_json=dumps({**done, **where, "text": text}))
    except BaseException as exc:
        journal.end("failed", reason=f"{LANDED_THEN_FAILED}: {type(exc).__name__}")
        raise
    return {"ok": True, "write_id": journal.id, **done}


def read_comments(conn: sqlite3.Connection, client: NotionClient, page_id: str,
                  anchor: Any = None, after: Any = None) -> dict:
    """The unresolved comments on the page and on each block of its tree, or on
    the block of `anchor` alone, oldest first, each one's text as markdown and
    whether it carries all of it (`lossless`); one on a block names it (`block`).

    Notion lists a block's comments only by that block: a request for each. One
    call spends at most `GETS_MAX` requests, the tree's and the lists' together:
    the page's list first, the tree, then each block's in the tree's order. When
    they are spent the answer is what was read and `next`, the id of the first
    block not read (the page's own id when the tree was not); `after` carries the
    next call on from there. A list that does not fit in a call by itself is
    `too_many_comments`; a tree past the bounds of a live read, `body_too_large`."""
    if after is not None and anchor is not None:
        raise Refused("invalid_value", "after goes on from a listing of the page's "
                      "comments; with an anchor there is one block to read")
    if after is not None and not (isinstance(after, str) and after):
        raise Refused("invalid_value", "after must be the next a comments answer gave")
    reader = body_read.Reader(client)
    if anchor is not None:
        found = _anchored_block(conn, client, page_id, anchor, reader)
        return {"ok": True, "comments": _whole(client, found["id"], found, reader, first=True)}
    out: list[dict] = []
    if after is None:
        out += _whole(client, page_id, None, reader, first=True)
    try:
        tree = body_read.tree(conn, client, page_id, reader)
    except body_read.OutOfGets:
        if after is not None:
            raise
        return _answer(out, page_id)
    blocks = [b for b in _blocks(tree) if b.get("type") not in body_read.OWN_CONTENT]
    if after is not None and _bare(after) != _bare(page_id):
        at = next((n for n, b in enumerate(blocks) if _bare(b["id"]) == _bare(after)), None)
        if at is None:
            raise Refused("invalid_value", f"block {after} is not in the page's tree: the "
                          "tree has changed since; start again without after")
        blocks = blocks[at:]
    for n, b in enumerate(blocks):
        try:
            out += _whole(client, b["id"], b, reader, first=after is not None and n == 0)
        except body_read.OutOfGets:
            return _answer(out, b["id"])
    return _answer(out, None)


def _answer(out: list[dict], next_id: str | None) -> dict:
    # Each list is oldest first; Notion's times are ISO 8601 in UTC.
    out.sort(key=lambda c: c["created_time"] or "")
    return {"ok": True, "comments": out, **({"next": next_id} if next_id else {})}


def _bare(oid: str) -> str:
    return oid.replace("-", "").lower()


def _whole(client: NotionClient, on: str, where: dict | None, reader: body_read.Reader,
           *, first: bool) -> list[dict]:
    """The comments of the page or the block `on` as answered, read whole by
    `reader`. Its requests spent on the way: `OutOfGets`, or `too_many_comments`
    when the list is the `first` of the call: no call could hold it."""
    out = []
    try:
        for c in _listed(client, on, reader):
            rendered = body.render([{"type": "paragraph",
                                     "paragraph": {"rich_text": c.get("rich_text") or []}}])
            one = {"id": c["id"], "discussion_id": c.get("discussion_id"),
                   "created_time": c.get("created_time"),
                   "created_by": (c.get("created_by") or {}).get("id"),
                   "text": rendered.markdown.rstrip("\n"), "lossless": rendered.lossless}
            if where is not None:
                one["block"] = {"id": where["id"], "type": where.get("type"),
                                "text": _label(where)}
            out.append(one)
    except body_read.OutOfGets:
        if first:
            raise _too_many() from None
        raise
    return out


# The most of a block's text a comment names it by.
_LABEL_MAX = 80


def _label(block: dict) -> str:
    """The block's text as plain text on one line, cut at `_LABEL_MAX`."""
    kind = block.get("type") or ""
    payload = block.get(kind) or {}
    runs = [*(payload.get("rich_text") or ()), *(payload.get("caption") or ())]
    for cell in payload.get("cells") or ():
        runs += cell
    text = " ".join("".join(r.get("plain_text") or (r.get("text") or {}).get("content") or ""
                            for r in runs).split())
    if len(text) <= _LABEL_MAX:
        return text
    return text[:_LABEL_MAX].rstrip() + "\N{HORIZONTAL ELLIPSIS}"


def _discussion(client: NotionClient, on: str, named: str, discussion: str) -> str:
    """The discussion as Notion names it, found among the comments of the page
    or block `on`, which the refusal calls `named`."""
    wanted = discussion.replace("-", "")
    try:
        listed = list(_listed(client, on, body_read.Reader(client)))
    except body_read.OutOfGets:
        raise _too_many() from None
    for comment in listed:
        if (comment.get("discussion_id") or "").replace("-", "") == wanted:
            return comment["discussion_id"]
    raise Refused("invalid_value", f"no discussion {discussion} on {named}: the discussions "
                  "are those comments gives, a block's with its anchor")


def _anchored(conn: sqlite3.Connection, client: NotionClient, page_id: str,
              anchor: Any) -> str:
    """The id of the one block of the page whose text holds `anchor`."""
    return str(_anchored_block(conn, client, page_id, anchor)["id"])


def _anchored_block(conn: sqlite3.Connection, client: NotionClient, page_id: str,
                    anchor: Any, reader: body_read.Reader | None = None) -> dict:
    """The one block of the page whose text holds `anchor`."""
    if not isinstance(anchor, str) or not anchor.strip():
        raise Refused("invalid_value", "anchor must be a fragment of the text of one block "
                      "of the page, as read_body gives it")
    found = [b for b in _blocks(body_read.tree(conn, client, page_id, reader))
             if any(anchor in t for t in _texts(b))]
    if len(found) != 1:
        raise Refused("invalid_value", f"anchor matches {len(found)} blocks of page "
                      f"{page_id}: it must be a fragment of the text of exactly one")
    return found[0]


def _blocks(tree: list[dict]) -> Iterator[dict]:
    """Every block of the tree that is the page's own, each before its children.
    A copy of a synced block (`synced_from` set) lists the children of its
    original, blocks of another page: they are not looked in."""
    for b in tree:
        yield b
        if b.get("type") == "synced_block" and (b.get("synced_block") or {}).get("synced_from"):
            continue
        yield from _blocks(b.get("children") or [])


def _texts(block: dict) -> tuple[str, ...]:
    """What the caller can see of the block's own text: each of its runs (`rich_text`,
    a `caption`, the `cells` of a table row) as markdown and as plain text, and,
    where read_body carries the block as itself, its lines there with their marker
    (`## `, `- `, `1. `, `- [ ] `, `> `); none when it has no text."""
    kind = block.get("type") or ""
    payload = block.get(kind) or {}
    out: list[str] = []
    for rich in (payload.get("rich_text"), payload.get("caption"), *(payload.get("cells") or ())):
        if not isinstance(rich, list) or not rich:
            continue
        out.append(body.render([{"type": "paragraph", "paragraph": {"rich_text": rich}}])
                   .markdown.rstrip("\n"))
        out.append("".join(r.get("plain_text") or (r.get("text") or {}).get("content") or ""
                           for r in rich))
    if out and body.carried(block):
        own = {**block, "children": [], "has_children": False}
        out.append(body.render([own]).markdown.rstrip("\n"))
    return tuple(out)


def _too_many() -> Refused:
    return Refused("too_many_comments", f"the comments of one page or block do not fit "
                   f"in the {body_read.GETS_MAX} requests of one call beside the page's "
                   "tree: no call can read them")


def _listed(client: NotionClient, on: str, reader: body_read.Reader) -> Iterator[dict]:
    """The comments of a page or a block, each request counted by `reader`."""
    cursor: str | None = None
    while True:
        page = reader.get(partial(client.list_comments, start_cursor=cursor), on)
        yield from page.get("results") or []
        try:
            cursor = next_cursor(page)
        except NotionIncomplete as exc:
            raise failure(exc) from None
        if cursor is None:
            return
