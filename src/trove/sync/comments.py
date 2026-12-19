"""Comments of a page: `add_comment`, a comment
on the page or a reply in one of its discussions, and `comments`, those of the
page and of each block of its tree read live, one on a block naming it. With
`anchor`, both are of one block of the page instead.

The text is markdown of one paragraph, read by the body's converter into the
`rich_text` of `POST /v1/comments` (`trove.body.inline`), and written back by
it when read; Notion's own `markdown` is not sent: its reading changes with
`markdown_version`. The rights are the page's, checked by the caller as
for `update_page`; where they are looked at again before the POST, so is a block the
comment is on: it must be in the body of the page still. A reply's discussion is
looked for among the comments Notion lists on that page: the page it is on is
Notion's word, not the caller's.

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
made. The POST is never sent twice on its own: a second one is a second
comment, so a lost answer is `outcome_unknown`. With `idempotency_key` a retry
of the same request answers the comment the key's write made, from the journal
or, after a lost answer, looked for among the comments listed (`_look`) and held
to the text asked (`not_as_asked`). Another request with the key of a comment
left without an outcome is looked for as the earlier one asked (`_instead`), as
`create_page` does.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import sqlite3
from collections.abc import Callable, Iterator
from datetime import datetime
from functools import partial
from typing import Any, NamedTuple

from trove import body
from trove.notion import (
    NotionClient,
    NotionHTTPError,
    NotionIncomplete,
    NotionUnavailable,
    RateLimited,
    Stopped,
    WriteUncertain,
    next_cursor,
)
from trove.settings import bare, is_id
from trove.sync import body_read, write_area
from trove.sync.write_journal import (
    LOOK_BACK,
    Failed,
    Journal,
    Unknown,
    before_repeat,
    failure,
    held_to_asked,
    key_checked,
    listing_wait,
    one_made,
    open_before,
    read,
)
from trove.version import canonical_json
from trove.write_values import Refused


def add_comment(conn: sqlite3.Connection, client: NotionClient, journal: Journal,
                page_id: str, request: dict, bot: Callable[[], str]) -> dict:
    """The comment made, on the page or on the block of `anchor`, or in its
    discussion `discussion_id`: its id, its discussion's, and its block's. With
    `idempotency_key` a retry answers the comment its key made (`_again`); `bot`
    is the id of the token's user, asked when a lost answer is looked into."""
    text = request.get("text")
    if not isinstance(text, str):
        raise Refused("invalid_value", "text must be the comment, a text")
    rich = body.inline(text)
    discussion = request.get("discussion_id")
    if discussion is not None and (not isinstance(discussion, str) or not discussion):
        raise Refused("invalid_value", "discussion_id must be the id of a discussion of the "
                      "page, as comments gives it")
    key = key_checked(request.get("idempotency_key"))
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
    request_hash = hashlib.sha256(canonical_json({
        "op": "add_comment", "page_id": page_id, "block_id": block_id,
        "discussion_id": payload.get("discussion_id"), "text": text,
    }).encode()).hexdigest()
    journal.note(request_hash=request_hash)
    post = _Post(client, journal, page_id, payload, where, text, keyed=key is not None)
    if request.get("dry_run"):
        journal.open("pending", after_json=canonical_json(post.asked()))
        write_id = journal.end("dry_run")
        return {"ok": True, "dry_run": True, "write_id": write_id,
                "notion_request": {"method": "POST", "path": "/v1/comments", "body": payload}}
    if key is not None:
        earlier = conn.execute("SELECT * FROM writes WHERE idempotency_key = ?",
                               (key,)).fetchone()
        if earlier is not None:
            return _again(conn, client, earlier, request_hash, on, bot, post)
    journal.open("pending", after_json=canonical_json(post.asked()), idempotency_key=key)
    return post.send()


class _Post(NamedTuple):
    """The POST of one comment, and what its row keeps once it is made."""

    client: NotionClient
    journal: Journal
    page_id: str
    payload: dict
    where: dict
    text: str
    keyed: bool

    def send(self) -> dict:
        """POST the comment into the open row, never twice on its own. The look at the
        page declared around the call takes in the block the comment is on
        (`_on_page`)."""
        self.journal.keeps_lost_at = False
        if self.keyed:
            # Its row stops saying that no POST went (`UNSENT`) before one goes.
            self.journal.sending()
        try:
            with before_repeat(self.client, self._on_page, also=True):
                made = self.client.create_comment(self.payload)
        except WriteUncertain as exc:
            retry = ("a retry with the same idempotency_key looks for it before adding it"
                     if self.keyed else "a retry without idempotency_key adds a second one")
            raise Unknown(f"the answer to the comment was lost ({exc.reason}); {retry}") \
                from None
        except (NotionHTTPError, RateLimited, NotionUnavailable, Stopped, Failed) as exc:
            # Notion refused, it was never sent, or the look before it was sent
            # stopped it (Failed), or waited itself each time it was taken
            # (NotionUnavailable): the key is free again.
            if self.keyed:
                self.journal.update(idempotency_key=None)
            raise (exc if isinstance(exc, Failed) else failure(exc)) from None
        return self.took(made, created=None)

    def _on_page(self) -> None:
        """Refused unless the block the comment is on, where it is on one, is in the body
        of the page now: the profile may hold nothing where it was moved to, and the
        integration may not read it there (a 404 or a 403)."""
        block_id = self.where.get("block_id")
        if block_id is not None and not write_area.in_body(
                self.page_id, block_id,
                partial(read, self.client.get_block, unreadable_none=True)):
            raise Refused("version_conflict", f"block {block_id} is no longer in the body of "
                          f"page {self.page_id}: it was moved or deleted since")

    def asked(self) -> dict:
        """What the open row keeps of the request until the comment is made: where it
        goes (a reply's discussion too, None when it starts one) and its text, so a
        lost POST of it is looked for as it asked, by another request with its key
        too (`_instead`)."""
        return {**self.where, "discussion_id": self.payload.get("discussion_id"),
                "text": self.text}

    def took(self, made: dict, *, created: bool | None, not_as_asked: list[str] | None = None,
             differed: bool = False) -> dict:
        """The row of the comment `made` done, and the answer: `created` False
        when a retry found it, none when this call made it; `not_as_asked`, what the
        comment found holds not as asked (`_look`); `differed`, found for another
        request with the key than this call's."""
        with self.journal.failed_once_sent():
            done = {"comment_id": made["id"], "discussion_id": made.get("discussion_id")}
            if self.where:
                done["block_id"] = self.where["block_id"]
            noted: dict[str, Any] = {"not_as_asked": not_as_asked} if not_as_asked else {}
            self.journal.end("done", after_json=canonical_json(
                {**done, **self.where, "text": self.text, **noted}),
                reason="input_differed" if differed else None)
        return {"ok": True, "write_id": self.journal.id, **done,
                **({} if created is None else {"created": created}),
                **({"input_differed": True} if differed else {}), **noted}


def _again(conn: sqlite3.Connection, client: NotionClient, earlier: sqlite3.Row,
           request_hash: str, on: str, bot: Callable[[], str], post: _Post) -> dict:
    """A call with the key of an earlier write. The same request: done, its
    comment from the journal, no request to Notion; failed before its POST went
    (`UNSENT`), posted at once; left without an outcome, the
    comment its lost POST may have made looked for (`_look`), and posted only
    when none is there once Notion lists one that fresh. Another request goes as
    `_instead` says; the key of a write of something else is refused."""
    if earlier["op"] != "add_comment":
        raise _mismatch(earlier)
    if earlier["request_hash"] != request_hash:
        return _instead(conn, client, earlier, bot, post)
    if earlier["state"] == "done":
        after = json.loads(earlier["after_json"])
        done = {k: after[k] for k in ("comment_id", "discussion_id", "block_id", "not_as_asked")
                if k in after}
        return {"ok": True, "write_id": earlier["id"], **done, "created": False}
    post.journal.take(earlier)
    made = (json.loads(earlier["after_json"] or "{}") or {}).get("comment_id")
    if made is None and post.journal.again_unsent(earlier):
        # No POST of it went: none made a comment to look for.
        return post.send()
    found = _look(conn, client, post.journal, on, post.payload.get("discussion_id"), bot,
                  post.text)
    if found is not None:
        return post.took(found[0], created=False, not_as_asked=found[1])
    wait = listing_wait(earlier)
    if wait > 0:
        raise Unknown(
            f"write {earlier['id']} lost the answer to its POST, and no comment made since "
            "is the one it made; Notion may not list a comment that fresh yet: retry not "
            f"before {math.ceil(wait)} s from now with the same idempotency_key"
        )
    post.journal.update(state="pending", reason=None)
    return post.send()


def _mismatch(earlier: sqlite3.Row) -> Refused:
    return Refused("idempotency_mismatch",
                   f"idempotency_key was used by write {earlier['id']} for another "
                   "request; a new comment takes a new key")


def _instead(conn: sqlite3.Connection, client: NotionClient, earlier: sqlite3.Row,
             bot: Callable[[], str], post: _Post) -> dict:
    """Another request with the key of an add_comment, as `create_page` takes one: a
    client that retries regenerates its text. A write done, or failed, keeps its key. A
    write left without an outcome is looked for as it asked (`_Post.asked`), once
    Notion lists a comment that fresh: found, it answers that comment
    (`input_differed`); none, it did not land, and the key goes to this request. A row
    that keeps no request, or one on another page, whose rights this call did not
    weigh, is refused."""
    asked = json.loads(earlier["after_json"] or "null") or {}
    if earlier["state"] not in ("pending", "unknown") or "discussion_id" not in asked \
            or not isinstance(asked.get("text"), str) or earlier["target_id"] != post.page_id:
        raise _mismatch(earlier)
    journal = post.journal
    wait = listing_wait(earlier)
    if wait > 0:
        journal.take(earlier)
        raise Unknown(
            f"write {earlier['id']} with this idempotency_key, for another request, lost "
            "the answer to its POST; Notion may not list a comment that fresh yet: retry "
            f"not before {math.ceil(wait)} s from now with the same idempotency_key"
        )
    journal.take(earlier)
    where = {k: asked[k] for k in ("block_id", "anchor") if k in asked}
    found = _look(conn, client, journal, where.get("block_id") or post.page_id,
                  asked["discussion_id"], bot, asked["text"])
    if found is not None:
        before = post._replace(where=where, text=asked["text"])
        return before.took(found[0], created=False, not_as_asked=found[1], differed=True)
    journal.close("failed", reason="not_landed", idempotency_key=None)
    journal.id = None
    journal.keeps_lost_at = False
    journal.open("pending", after_json=canonical_json(post.asked()),
                 idempotency_key=earlier["idempotency_key"])
    return post.send()


def _look(conn: sqlite3.Connection, client: NotionClient, journal: Journal, on: str,
          discussion: str | None, bot: Callable[[], str],
          text: str) -> tuple[dict, list[str]] | None:
    """The comment a lost POST of the row may have made, by its creator: on the page
    or block `on` (in `discussion` when it is a reply), made by the token's user since
    the row (less `LOOK_BACK`), and no other add_comment of the journal's (`one_made`).
    One that another add_comment on `on` left without an outcome may have made
    (`open_before`) is `Ambiguous`, else a comment is answered as another's and the
    text asked is never sent. The one found is then held to the plain text of `text`,
    the markdown asked (`held_to_asked`): with what it holds not as asked, or None.
    Notion lists only unresolved comments: one resolved since is not found."""
    assert journal.created_at is not None
    since = datetime.fromisoformat(journal.created_at) - LOOK_BACK
    try:
        me = bot()
        listed = list(_listed(client, on, body_read.Reader(client)))
    except (Failed, body_read.OutOfGets, NotionHTTPError, NotionUnavailable, RateLimited,
            NotionIncomplete, Stopped) as exc:
        raise Unknown(f"the answer to the comment was lost, and the comments of {on} could "
                      f"not be read to see whether it was made ({type(exc).__name__}: "
                      f"{exc})") from None
    candidates = [
        c for c in listed
        if (c.get("created_by") or {}).get("id") == me
        and datetime.fromisoformat(c["created_time"]) >= since
        and (discussion is None or c.get("discussion_id") == discussion)
        and not conn.execute(
            "SELECT 1 FROM writes WHERE op = 'add_comment' AND id != ? "
            "AND json_extract(after_json, '$.comment_id') = ?", (journal.id, c["id"]),
        ).fetchone()
    ]

    def open_other(found: dict) -> int | None:
        return open_before(conn.execute(
            "SELECT id, created_at, finished_at FROM writes WHERE op = 'add_comment' "
            "AND id != ? AND state IN ('pending', 'unknown') "
            "AND COALESCE(json_extract(after_json, '$.block_id'), target_id) = ? "
            "AND json_extract(after_json, '$.comment_id') IS NULL ORDER BY id",
            (journal.id, on),
        ), datetime.fromisoformat(found["created_time"]))

    found = one_made(candidates, open_other, "comment")
    if found is None:
        return None
    differs = [] if body.plain_of(found.get("rich_text") or []) \
        == body.plain_of(body.inline(text)) else ["text"]
    return found, held_to_asked(found, differs, journal.lost_at, "comment")


def read_comments(conn: sqlite3.Connection, client: NotionClient, page_id: str,
                  anchor: Any = None, after: Any = None) -> dict:
    """The unresolved comments on the page and on each block of its tree, or on
    the block of `anchor` alone, oldest first, each one's text as markdown and
    whether it carries all of it (`lossless`); one on a block names it (`block`).

    Notion lists a block's comments only by that block: a request for each. One
    call spends at most `body_read.CALL_GETS_MAX` requests, the tree's and the
    lists' together: the page's list first, then the tree as it is walked, each
    block's list before its children. When they are spent the answer is what was read and
    `next`, where the walk stands (the page's own id when the tree is not begun);
    `after` carries the next call on from there without reading again what was
    passed (blocks put in above it since are not read), only its path asked
    again, so a tree of any size is read in turns. A list that does not fit in
    a call by itself is `too_many_comments`. With `anchor` the tree is read
    whole, and one past the bounds of a live read is `body_too_large`."""
    if after is not None and anchor is not None:
        raise Refused("invalid_value", "after goes on from a listing of the page's "
                      "comments; with an anchor there is one block to read")
    stack = None if after is None else _position(after, page_id)
    reader = body_read.Reader(client)
    if anchor is not None:
        found = _anchored_block(conn, client, page_id, anchor, reader)
        return {"ok": True, "comments": _whole(client, found["id"], found, reader, first=True)}
    out: list[dict] = []
    if after is None:
        out += _whole(client, page_id, None, reader, first=True)
    # The block this call goes on at, its list not read yet: it is read with all
    # the call has but the requests that find it, one a level of its path.
    stuck = None
    if stack is None:
        try:
            body_read.check_page(conn, client, page_id, reader)
        except body_read.OutOfGets:
            return _answer(out, page_id)
        stack = [_Level(None, None, False)]
    elif not stack[-1].done:
        stuck = stack[-1].block
    try:
        _walk(client, reader, page_id, stack, stuck, out)
    except body_read.OutOfGets:
        begun = stack != [_Level(None, None, False)]
        return _answer(out, _next(page_id, stack) if begun else page_id)
    return _answer(out, None)


class _Level(NamedTuple):
    """Where the walk stands among the children of one parent (the page, or the
    block of the level above): the `start_cursor` of their page of the listing,
    the block in it (None: the first), and whether that block, its children too,
    is behind."""

    cursor: str | None
    block: str | None
    done: bool


def _walk(client: NotionClient, reader: body_read.Reader, page_id: str,
          stack: list[_Level], stuck: str | None, out: list[dict]) -> None:
    """Read the comments of the blocks from `stack` to the end of the tree into
    `out`, each block's before its children's. `stack`, top level first, is moved
    along: when `OutOfGets` is raised it says where to go on from. The path of
    `stack` is asked first, from the top: nothing is read under a block no longer
    in the page. A copy of a synced block (`synced_from` set) lists the children
    of its original, blocks of another page: they are not looked in."""
    # The page of the listing held at each depth, so climbing back asks nothing twice.
    held: _Held = {}
    for depth in range(1, len(stack)):
        _stand(reader, page_id, stack, depth, held)
    while stack:
        blocks, following, n = _stand(reader, page_id, stack, len(stack), held)
        if n == len(blocks):
            if following is not None:
                stack[-1] = _Level(following, None, False)
            else:
                stack.pop()
                if stack:
                    stack[-1] = stack[-1]._replace(done=True)
            continue
        block = blocks[n]
        stack[-1] = _Level(stack[-1].cursor, block["id"], False)
        if block.get("type") not in body_read.OWN_CONTENT:
            try:
                out += _whole(client, block["id"], block, reader, first=False)
            except body_read.OutOfGets:
                if stuck is not None and bare(block["id"]) == bare(stuck):
                    raise _too_many() from None
                raise
        if body_read.holds_body(block) and not body_read.is_copy(block):
            stack.append(_Level(None, None, False))
        else:
            stack[-1] = stack[-1]._replace(done=True)


# By depth: (parent, cursor) of a page of a listing, its blocks, the cursor after it.
_Held = dict[int, tuple[tuple[str, str | None], list[dict], str | None]]


def _stand(reader: body_read.Reader, page_id: str, stack: list[_Level], depth: int,
           held: _Held) -> tuple[list[dict], str | None, int]:
    """The page of the listing level `depth` of `stack` stands in, the cursor
    after it, and the index of the first block in it not behind. A block moved
    down the listing is followed, the level's cursor with it; one no longer under
    its parent is refused."""
    while True:
        at = stack[depth - 1]
        parent = page_id if depth == 1 else str(stack[depth - 2].block)
        key = (parent, at.cursor)
        if depth not in held or held[depth][0] != key:
            held[depth] = (key, *reader.page(parent, at.cursor))
        _, blocks, following = held[depth]
        if at.block is None:
            return blocks, following, 0
        for n, block in enumerate(blocks):
            if bare(block["id"]) == bare(at.block):
                return blocks, following, n + at.done
        # Blocks put in before it have moved it down the listing.
        if following is None:
            raise _changed()
        stack[depth - 1] = at._replace(cursor=following)


def _next(page_id: str, stack: list[_Level]) -> str:
    """`stack` as the text `next` carries it, the page it is of with it."""
    held = [bare(page_id), stack[-1].done, [[level.cursor, level.block] for level in stack]]
    return base64.urlsafe_b64encode(canonical_json(held).encode()).decode().rstrip("=")


def _position(after: Any, page_id: str) -> list[_Level] | None:
    """The stack of the `next` given back as `after`; None when the tree is not
    begun (the page's own id). It comes from the caller: every block id goes into
    the path of a request, so each must be an id."""
    bad = Refused("invalid_value", "after must be the next a comments answer of this page "
                  "gave: start again without after")
    if not isinstance(after, str):
        raise bad
    if bare(after) == bare(page_id):
        return None
    try:
        page, done, levels = json.loads(base64.b64decode(
            after + "=" * (-len(after) % 4), altchars=b"-_", validate=True))
        stack = [_Level(cursor, block, True) for cursor, block in levels]
        stack[-1] = stack[-1]._replace(done=done)
    except (ValueError, TypeError, IndexError):
        raise bad from None
    *above, last = stack
    if (page != bare(page_id) or not isinstance(done, bool)
            or not all(level.cursor is None or isinstance(level.cursor, str) for level in stack)
            or not all(is_id(level.block) for level in above)
            or not (is_id(last.block) or (last.block is None and not done))):
        raise bad
    return stack


def _changed() -> Refused:
    return Refused("invalid_value", "the block after stands at is no longer where it was: "
                   "the tree has changed since; start again without after")


def _answer(out: list[dict], next_id: str | None) -> dict:
    # Each list is oldest first; Notion's times are ISO 8601 in UTC.
    out.sort(key=lambda c: c["created_time"] or "")
    return {"ok": True, "comments": out, **({"next": next_id} if next_id else {})}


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
    wanted = bare(discussion)
    try:
        listed = list(_listed(client, on, body_read.Reader(client)))
    except body_read.OutOfGets:
        raise _too_many() from None
    for comment in listed:
        if bare(comment.get("discussion_id") or "") == wanted:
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
    """Every block of the tree that is the page's own, each before its children;
    those under a copy of a synced block are not."""
    for b in tree:
        yield b
        if not body_read.is_copy(b):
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
    return Refused("too_many_comments", "the comments of one page or block take more "
                   "requests than one call has for them: it makes at most "
                   f"{body_read.CALL_GETS_MAX} requests to Notion, those spent on finding "
                   "the block among them")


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
