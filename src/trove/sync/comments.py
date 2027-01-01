"""Comments of a page: `add_comment`, a comment
on the page or a reply in one of its discussions, and `list_comments`, those of the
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
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime
from functools import partial
from typing import Any, NamedTuple

from trove import body, db
from trove.api_limits import check_size
from trove.naming import spelled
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
from trove.sync.body_write import warned
from trove.sync.row_form import Form, is_id_or_none, is_text, is_texts, spoiled
from trove.sync.write_journal import (
    SENT_ONCE,
    WITHOUT_OUTCOME,
    Failed,
    Journal,
    Unknown,
    after_of,
    before_repeat,
    by_type,
    clock_kept,
    dry_run_keyed,
    failure,
    held_to_asked,
    in_trash,
    kept_by_key,
    key_checked,
    key_mismatch,
    keyed_before,
    made_since,
    one_made,
    open_before,
    other_listed,
    read,
    retry_keyed,
    says,
    spoiled_by_key,
)
from trove.tool_names import LIST_COMMENTS
from trove.version import canonical_json
from trove.write_base import (
    Refused,
    as_compared,
)
from trove.write_protocol import SECOND_COMMENT


def add_comment(conn: sqlite3.Connection, client: NotionClient, journal: Journal,
                page_id: str, request: dict, bot: Callable[[], str], *, gone: bool) -> dict:
    """The comment made, on the page or on the block of `anchor`, or in its
    discussion `discussion_id`: its id, its discussion's, and its block's. With
    `idempotency_key` a retry answers the comment its key made (`_again`); `bot`
    is the id of the token's user, asked when a lost answer is looked into. `gone`: the
    page is in the trash."""
    text = request.get("text")
    if not isinstance(text, str):
        raise Refused("invalid_value", "text must be the comment, a text")
    asked = _text_asked(text)
    discussion = request.get("discussion_id")
    if discussion is not None and (not isinstance(discussion, str) or not discussion):
        raise Refused("invalid_value", "discussion_id must be the id of a discussion of the "
                      f"page, as {LIST_COMMENTS} gives it")
    key = key_checked(request.get("idempotency_key"))
    earlier = keyed_before(conn, key)
    if earlier is None and asked.refused is not None:
        raise asked.refused
    anchor = request.get("anchor")
    block_id = (None if anchor is None
                else str(_anchored_block(conn, client, page_id, anchor)["id"]))
    on = page_id if block_id is None else block_id
    if discussion is None:
        parent = {"page_id": page_id} if block_id is None else {"block_id": block_id}
        payload: dict[str, Any] = {"parent": parent, "rich_text": asked.rich}
    else:
        named = f"page {page_id}" if block_id is None else f"block {block_id} of page {page_id}"
        payload = {"discussion_id": _discussion(client, on, named, discussion),
                   "rich_text": asked.rich}
    check_size("the comment", payload)
    where = {} if block_id is None else {"block_id": block_id, "anchor": anchor}
    request_hash = _request_hash(page_id, block_id, payload.get("discussion_id"), text)
    journal.note(request_hash=request_hash)
    post = _Post(client, journal, page_id, payload, where, text, asked.refused,
                 keyed=key is not None, gone=gone)
    if request["dry_run"]:
        return warned(post.dry_run() if earlier is None else dry_run_keyed(
            journal, earlier, request_hash, op="add_comment", made="comment",
            done=partial(_done, earlier), other=partial(_kept_request, earlier, page_id),
            shown=post.dry_run, refused=post.not_sent()), asked.cut)
    if earlier is not None:
        answer = _again(conn, client, earlier, request_hash, on, bot, post)
        # The comment of another request does not hold this one's text.
        return answer if answer.get("input_differed") else warned(answer, asked.cut)
    journal.open("pending", after_json=canonical_json(post.asked()), idempotency_key=key)
    return warned(post.send(), asked.cut)


def _request_hash(page_id: str, block_id: str | None, discussion_id: str | None,
                  text: str) -> str:
    """What tells one request from another, in the row of each: every version made it so, and
    the row of an open one is held to it (`_kept_request`)."""
    return hashlib.sha256(canonical_json({
        "op": "add_comment", "page_id": page_id, "block_id": block_id,
        "discussion_id": discussion_id, "text": text,
    }).encode()).hexdigest()


class _Text(NamedTuple):
    """The text of a comment as asked: the `rich_text` it is sent as, what Notion leaves out
    of it, and why it is not sent, where it is not. A version before may have sent such a
    text: what it made is looked for and answered all the same, and it is refused only where
    it would be sent (`_Post`)."""

    rich: list[dict[str, Any]]
    cut: tuple[str, ...]
    refused: Refused | None


def _text_asked(text: str) -> _Text:
    try:
        rich, cut = body.inline(text)
    except Refused as exc:
        return _Text([], (), exc)
    empty = Refused("invalid_value", "text must be the comment, not empty")
    return _Text(rich, cut, empty if body.nothing_kept(rich) else None)


class _Post(NamedTuple):
    """The POST of one comment, and what its row keeps once it is made; `refused`, why its
    text is not sent (`_Text`)."""

    client: NotionClient
    journal: Journal
    page_id: str
    payload: dict
    where: dict
    text: str
    refused: Refused | None
    keyed: bool
    gone: bool

    def not_sent(self) -> Refused | None:
        """Why `send` would not send it, by what is known before: its text, or the page in the
        trash, as the look at it right before the request says; None where it would. What an
        earlier call with the key made is answered all the same."""
        return self.refused or (in_trash(self.page_id) if self.gone else None)

    def dry_run(self) -> dict:
        """The request `send` would make, and nothing sent."""
        if (refused := self.not_sent()) is not None:
            raise refused
        self.journal.open("pending", after_json=canonical_json(self.asked()))
        return self.journal.dry_run(notion_request={
            "method": "POST", "path": "/v1/comments", "body": self.payload})

    def send(self) -> dict:
        """POST the comment into the open row, never twice on its own. The look at the
        page declared around the call takes in the block the comment is on
        (`_on_page`). A text that is not sent leaves the key free, as a refusal of
        Notion's does."""
        if self.refused is not None:
            self.journal.update(idempotency_key=None)
            raise self.refused
        self.journal.keeps_lost_at = False
        self.journal.lost = None
        try:
            with before_repeat(self.client, self._on_page, also=True):
                made = self.client.create_comment(self.payload)
        except WriteUncertain as exc:
            retry = ("a retry with the same idempotency_key looks for it before adding it"
                     if self.keyed else SECOND_COMMENT)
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
        too (`_instead`); and how far the clock its times are of was from Notion's
        (`clock_kept`)."""
        return {**clock_kept(self.client), **self.where,
                "discussion_id": self.payload.get("discussion_id"), "text": self.text}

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


def _kept(earlier: sqlite3.Row, forms: Mapping[str, Form]) -> dict[str, Any]:
    """What the row of a key holds of the keys of `forms`, each held to its form
    (`kept_by_key`). A row that keeps the anchor asked keeps the block it named too."""
    after = after_of(earlier)
    kept_by_key(earlier, "block_id", is_id, "comment", needed="anchor" in after)
    return {key: kept_by_key(earlier, key, form, "comment")
            for key, form in forms.items() if key in after}


# What the row of a comment made says of it, for the answer to its key.
_MADE: Mapping[str, Form] = {"comment_id": is_id, "discussion_id": is_id_or_none,
                             "block_id": is_id, "not_as_asked": is_texts}
# And what an open one says of the comment asked (`_Post.asked`).
_ASKED: Mapping[str, Form] = {"discussion_id": is_id_or_none, "text": is_text,
                              "block_id": is_id, "anchor": is_text}


def _done(earlier: sqlite3.Row) -> dict:
    """The answer to the key of a comment made, from the journal; where its row does not name
    the comment, it says so."""
    after = _kept(earlier, _MADE)
    return {"ok": True, "write_id": earlier["id"], **after, "created": False,
            **({} if "comment_id" in after else {"warning": (
                f"write {earlier['id']} made the comment, but its journal row does not say which "
                "one it is, for what it held could not be read: look for it with "
                f"{LIST_COMMENTS}. That gives no comment resolved since: one it does not give "
                "may be there all the same, so do not add another for that alone")})}


def _kept_request(earlier: sqlite3.Row, page_id: str) -> dict:
    """What the write of `earlier` asked (`_Post.asked`), for another request with its key,
    on `page_id`, to look for it by. A row that keeps no request, or one on another page,
    whose rights this call did not weigh, is refused, and then one spoiled: by the form of
    what it holds (`_kept`), by a block that is not there beside its anchor, and by the hash of
    the request, for an id may be that of another block or discussion, or spelled anew. Looked
    for by any of these the comment made is not found, and a second one is made."""
    if not {"discussion_id", "text"} <= after_of(earlier).keys() \
            or earlier["target_id"] != page_id:
        raise key_mismatch(earlier, "comment")
    asked = _kept(earlier, _ASKED)
    if earlier["request_hash"] != _request_hash(
            page_id, asked.get("block_id"), asked["discussion_id"], asked["text"]):
        raise spoiled_by_key(spoiled("the request", "after", earlier["id"]), "comment")
    return asked


def _again(conn: sqlite3.Connection, client: NotionClient, earlier: sqlite3.Row,
           request_hash: str, on: str, bot: Callable[[], str], post: _Post) -> dict:
    """A call with the key of an earlier write, by the one rule of a retry with a key
    (`retry_keyed`): done, its comment from the journal, no request to Notion; left
    without an outcome, the comment its lost POST may have made looked for (`_look`),
    and posted only when none is there once Notion lists one that fresh. Another
    request goes as `_instead` says; the key of a write of something else is
    refused."""
    if earlier["op"] != "add_comment":
        raise key_mismatch(earlier, "comment")

    def look() -> dict | None:
        found = _look(conn, client, post.journal, on, post.payload.get("discussion_id"), bot,
                      post.text)
        return None if found is None else post.took(found[0], created=False,
                                                     not_as_asked=found[1])

    # A row learns its comment's id only as it is done: none to read back.
    return retry_keyed(
        post.journal, earlier, request_hash, made="comment", made_id=None,
        done=partial(_done, earlier), send=post.send, look=look,
        other=lambda: _instead(conn, client, earlier, bot, post), ahead_s=client.clock_ahead_s,
    )


def _instead(conn: sqlite3.Connection, client: NotionClient, earlier: sqlite3.Row,
             bot: Callable[[], str], post: _Post) -> dict:
    """Another request with the key of an add_comment, as `create_page` takes one: a
    client that retries regenerates its text. The write was left without an outcome
    (`by_itself` answers for any other): it is looked for as it asked (`_Post.asked`),
    once Notion lists a comment that fresh: found, it answers that comment
    (`input_differed`); none, it did not land, and the key goes to this request. A row it
    cannot be looked for by is refused (`_kept_request`)."""
    asked = _kept_request(earlier, post.page_id)
    journal = post.journal
    other_listed(journal, earlier, "comment")
    journal.take(earlier)
    where = {k: asked[k] for k in ("block_id", "anchor") if k in asked}
    found = _look(conn, client, journal, where.get("block_id") or post.page_id,
                  asked["discussion_id"], bot, asked["text"])
    if found is not None:
        before = post._replace(where=where, text=asked["text"])
        return before.took(found[0], created=False, not_as_asked=found[1], differed=True)
    journal.not_landed()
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
    the markdown asked (`held_to_asked`): with what it holds not as asked, or None. A
    text this version does not read is not known to be the one it holds: `text`.
    Notion lists only unresolved comments: one resolved since is not found."""
    try:
        # First: a daemon that has just started learns by the answer how far its clock is off.
        me = bot()
        since = journal.made_from(client.clock_ahead_s())
        listed = list(_listed(client, on, body_read.Reader(client)))
    except (Failed, body_read.OutOfGets, NotionHTTPError, NotionUnavailable, RateLimited,
            NotionIncomplete, Stopped) as exc:
        raise Unknown(f"the answer to the comment was lost, and the comments of {on} could "
                      f"not be read to see whether it was made ({by_type(exc)})") from None
    candidates = made_since(
        conn, journal.id,
        (c for c in listed if discussion is None or c.get("discussion_id") == discussion),
        me, since, op="add_comment", named=says("comment_id"))

    def open_other(found: dict) -> int | None:
        return open_before(db.rows_read(
            conn, f"SELECT id, state, created_at, finished_at, after_json, {SENT_ONCE} "
            "FROM writes WHERE op = 'add_comment' "
            f"AND id != ? AND {WITHOUT_OUTCOME} "
            f"AND COALESCE({says('block_id')}, target_id) = ? "
            f"AND {says('comment_id')} IS NULL ORDER BY id",
            (journal.id, on),
        ), datetime.fromisoformat(found["created_time"]), client.clock_ahead_s())

    found = one_made(candidates, open_other, "comment")
    if found is None:
        return None
    differs = [] if as_compared(body.plain_of(found.get("rich_text") or [])) \
        == as_compared(body.plain_of(_text_asked(text).rich)) else ["text"]
    return found, held_to_asked(found, differs, journal.lost_at(client.clock_ahead_s()), "comment")


def read_comments(conn: sqlite3.Connection, client: NotionClient, page_id: str,
                  anchor: Any = None, after: Any = None) -> dict:
    """The unresolved comments on the page and on each block of its tree, or on
    the block of `anchor` alone, oldest first to the minute (`_answer`), each one's
    text as markdown and whether it carries all of it (`lossless`); one on a block
    names it (`block`).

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
        return _answer(_whole(client, found["id"], found, reader, first=True), None)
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
        _stand(client, reader, page_id, stack, depth, held)
    while stack:
        blocks, following, n = _stand(client, reader, page_id, stack, len(stack), held)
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
                    raise _too_many(reader) from None
                raise
        if body_read.holds_body(block) and not body_read.is_copy(block):
            stack.append(_Level(None, None, False))
        else:
            stack[-1] = stack[-1]._replace(done=True)


# By depth: (parent, cursor) of a page of a listing, its blocks, the cursor after it.
_Held = dict[int, tuple[tuple[str, str | None], list[dict], str | None]]


def _stand(client: NotionClient, reader: body_read.Reader, page_id: str, stack: list[_Level],
           depth: int, held: _Held) -> tuple[list[dict], str | None, int]:
    """The page of the listing level `depth` of `stack` stands in, the cursor
    after it, and the index of the first block in it not behind. A block moved
    down the listing is followed, the level's cursor with it; one no longer under
    its parent is refused. A page with no blocks at all is looked for in the trash and listed
    again, by the rule of `body_read.whole`: under one in it, those it has are not listed."""
    while True:
        at = stack[depth - 1]
        parent = page_id if depth == 1 else str(stack[depth - 2].block)
        key = (parent, at.cursor)
        if depth not in held or held[depth][0] != key:
            held[depth] = (key, *reader.page_of(page_id, parent, at.cursor))
            if held[depth] == ((page_id, None), [], None):
                body_read.check_empty(client, reader, page_id)
                held[depth] = (key, *reader.page_of(page_id, parent, at.cursor))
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
    bad = Refused("invalid_value", f"after must be the next a {LIST_COMMENTS} answer of this "
                  "page gave: start again without after")
    if not isinstance(after, str):
        raise bad
    if bare(after) == bare(page_id):
        return None
    try:
        page, done, levels = json.loads(base64.b64decode(
            after + "=" * (-len(after) % 4), altchars=b"-_", validate=True))
        stack = [_Level(cursor, block, True) for cursor, block in levels]
        stack[-1] = stack[-1]._replace(done=done)
    except (ValueError, TypeError, IndexError, RecursionError):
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
    # Notion's times are ISO 8601 in UTC, to the minute: within one the comments
    # stay as they were listed (the sort is stable), there being no key to order them.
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
            raise _too_many(reader) from None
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
    reader = body_read.Reader(client)
    try:
        listed = list(_listed(client, on, reader))
    except body_read.OutOfGets:
        raise _too_many(reader) from None
    for comment in listed:
        if bare(comment.get("discussion_id") or "") == wanted:
            return comment["discussion_id"]
    raise Refused("invalid_value", f"no discussion {discussion} on {named}: the discussions "
                  f"are those {LIST_COMMENTS} gives, a block's with its anchor")


def _anchored_block(conn: sqlite3.Connection, client: NotionClient, page_id: str,
                    anchor: Any, reader: body_read.Reader | None = None) -> dict:
    """The one block of the page whose text holds `anchor`."""
    if not isinstance(anchor, str) or not anchor.strip():
        raise Refused("invalid_value", "anchor must be a fragment of the text of one block "
                      "of the page, as read_body gives it")
    reader = reader or body_read.Reader(client)
    tree = body_read.whole(conn, client, page_id, reader)
    found = [b for b in _blocks(tree)
             if any(spelled(anchor) in spelled(t) for t in _texts(b))]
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
    (`## `, `- `, `1. `, `- [ ] `, `> `); and each of these as `search` shows it, the
    addresses of its links after it (`body.visible`). None when it has no text."""
    kind = block.get("type") or ""
    payload = block.get(kind) or {}
    out: list[str] = []  # as markdown
    plain: list[str] = []
    for rich in (payload.get("rich_text"), payload.get("caption"), *(payload.get("cells") or ())):
        if not isinstance(rich, list) or not rich:
            continue
        out.append(body.render([{"type": "paragraph", "paragraph": {"rich_text": rich}}])
                   .markdown.rstrip("\n"))
        plain.append("".join(r.get("plain_text") or (r.get("text") or {}).get("content") or ""
                             for r in rich))
    if out and body.carried(block):
        own = {**block, "children": [], "has_children": False}
        out.append(body.render([own]).markdown.rstrip("\n"))
    return (*out, *plain, *map(body.visible, out))


def _too_many(reader: body_read.Reader) -> Refused:
    return Refused("too_many_comments", "the comments of one page or block take more "
                   "requests than one call has for them: it makes at most "
                   f"{reader.gets_max} requests to Notion, those spent on finding "
                   "the block among them")


def _listed(client: NotionClient, on: str, reader: body_read.Reader) -> Iterator[dict]:
    """The comments of a page or a block, each request counted by `reader`."""
    cursor: str | None = None
    while True:
        page = reader.get(partial(client.list_comments, start_cursor=cursor), on)
        yield from page.get("results") or []
        try:
            cursor = next_cursor(page, cursor)
        except NotionIncomplete as exc:
            raise failure(exc) from None
        if cursor is None:
            return
