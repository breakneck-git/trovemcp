"""`read_body`: the body of a page, read live.

Level read: any page the token reads, a row of a collection or a page outside
databases; no profile decides it and no row of `writes` is made. The
id is asked of Notion as a block: a page is `child_page`; a database, a
data source or a block of another type is `invalid_value`. Then the tree,
one level per request: `GET /v1/blocks/{id}/children` by pages of
`notion.PAGE_SIZE`, and again for each block that has children — but a
sub-page or a database inside, whose content is not this page's body. The
children of a block go under its key `children`, and `trove.body` renders the
tree.

While the page or one above it is in the trash Notion lists nothing under it or under a
block of it, with no word of that, and answers 404 for the body of the page in the trash
itself: a listing empty where it should not be, or that 404, is taken for what it says only
once the trash is looked at (`Reader.listed`).

A read of a tree takes at most `TREE_BLOCKS_MAX` blocks in at most the
requests its reader is given, the first one of the page included: the sync's
reads `TREE_GETS_MAX`, a call of a client `CALL_GETS_MAX`; past either it
stops at once with `body_too_large`.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Container, Generator, Iterator, Mapping
from functools import partial
from typing import Any, NamedTuple, TypeVar

from trove import body, body_held, notion
from trove.notion import GONE, Answer, NotionClient, NotionIncomplete, next_cursor
from trove.sync import pages
from trove.sync.write_journal import CutByTrash, Failed, as_failures, failure, read
from trove.write_base import (
    Refused,
    cut,
)
from trove.write_protocol import CALL_GETS_MAX

# The bound of any read of a tree, the sync's in the background included: past
# it a body is `too_large`, kept as no text.
TREE_BLOCKS_MAX = 20000
TREE_GETS_MAX = 2000
# The pages and databases read by id, the page itself first, to know whether a body
# read empty, or in part, is one Notion gives under one in the trash (`in_trash`).
ABOVE_MAX = 16
# A block of these is a page or a database of its own: its children are not the body.
OWN_CONTENT = frozenset({"child_page", "child_database"})
# How an answer names each of those, and how many of them and how much of a title it holds:
# with more it would not fit an answer.
_INSIDE_AS = {"child_page": "page", "child_database": "database"}
INSIDE_MAX = 100
INSIDE_TITLE_MAX = 200


T = TypeVar("T")


class OutOfGets(Refused):
    """`body_too_large` for the requests of a reader all spent."""


def holds_body(block: dict) -> bool:
    """Whether the block's children are this page's body, to be listed."""
    return bool(block.get("has_children")) and block.get("type") not in OWN_CONTENT


def is_copy(block: dict) -> bool:
    """Whether the block is a copy of a synced block: what Notion lists under it
    lives on the page of the original, not on this one. An original says so with
    `synced_from: null`; a synced block that does not say is taken for a copy."""
    if block.get("type") != "synced_block":
        return False
    payload = block.get("synced_block")
    return not isinstance(payload, dict) or payload.get("synced_from", True) is not None


def names_original(block: dict) -> bool:
    """Whether the block is a copy of a synced block by its own word: `synced_from` is
    there and is not null. A block only taken for a copy (`is_copy`) may be an original."""
    payload = block.get("synced_block")
    return is_copy(block) and isinstance(payload, dict) and "synced_from" in payload


def original_of(copy: dict) -> str | None:
    """The id of the original of `copy` of a synced block; None where it names none, or in a
    form Trove does not know."""
    payload = copy.get("synced_block")
    source = payload.get("synced_from") if isinstance(payload, dict) else None
    named = source.get("block_id") if isinstance(source, dict) else None
    return named if isinstance(named, str) else None


def own_blocks(blocks: list[dict], *, copies: bool = True) -> Iterator[dict]:
    """The blocks of `OWN_CONTENT` among `blocks` and in them, at any depth, in the order
    of the body. What is inside one of those is not this body, and not looked at. Without
    `copies`, not those in a copy of a synced block: they live on the page of the original."""
    for block in blocks:
        if block.get("type") in OWN_CONTENT:
            yield block
        if copies or not is_copy(block):
            yield from own_blocks(block.get("children") or [], copies=copies)


def own_content(blocks: list[dict]) -> frozenset[str]:
    """The types of the pages and databases that go where the blocks go (`own_blocks`)."""
    return frozenset(block["type"] for block in own_blocks(blocks))


def told_inside(tree: list[dict]) -> dict[str, Any]:
    """The keys of an answer that say what goes to the trash with a page of the body `tree`."""
    found = list(own_blocks(tree, copies=False))
    if not found:
        return {"inside": []}
    # A `child_database` is a database of the page or a linked view of one elsewhere: the
    # block does not say which.
    counted = "1 page or database" if len(found) == 1 else f"{len(found)} pages and databases"
    return {
        "inside": [{"type": _INSIDE_AS[block["type"]], "id": block["id"],
                    "title": cut((block.get(block["type"]) or {}).get("title") or "",
                                 INSIDE_TITLE_MAX)}
                   for block in found[:INSIDE_MAX]],
        **({"inside_more": True} if len(found) > INSIDE_MAX else {}),
        "warning": "the page goes to the trash with what is inside it, as it is now: "
                   f"{counted}, not looked into; of a linked view of a database only the view "
                   "goes",
    }


class Reader:
    """The requests of one read of Notion, counted: at most `gets_max`
    (`CALL_GETS_MAX` by default, a client's call), the blocks read at most
    `TREE_BLOCKS_MAX`. One call that reads more than a body (`list_comments`) passes
    its reader to `tree` and spends the rest itself. `known`: the children of
    blocks, by id, as a read before gave them: a block of those that still has
    children is given them, with no request, and a change under it since is not
    seen. `resumable`: a request of `steps` that gets no answer at all (network,
    429, a stop) is yielded, not raised, and the next step sends it again, so a
    read cut that way goes on from where it was (`sync/bodies.py`). `before` runs
    before each request, and what it raises stands in place of that request."""

    def __init__(self, client: NotionClient, gets_max: int | None = None, *,
                 known: Mapping[str, list[dict]] | None = None,
                 resumable: bool = False, before: Callable[[], object] = lambda: None) -> None:
        self._client = client
        self._known = known or {}
        self._resumable = resumable
        self._before = before
        self.gets_max = CALL_GETS_MAX if gets_max is None else gets_max
        self.gets = 0
        # Of `gets`, those that got no answer and were sent again (`resumable`):
        # spent, but no part of reading the tree, so not held to `gets_max`.
        self.unanswered = 0
        self.blocks = 0
        # The first answer: when Notion read the body (`sync/bodies.py`).
        self.first_answer: Answer | None = None

    def get(self, call: Any, oid: str) -> dict:
        """One GET, counted; its failure is `write_journal.read`'s `Failed`."""
        if self.gets - self.unanswered >= self.gets_max:
            raise OutOfGets(*_too_large(self.gets_max))
        self._before()
        self.gets += 1
        result: dict = read(call, oid)
        if self.first_answer is None:
            self.first_answer = self._client.last_answer()
        return result

    def page(self, block_id: str, cursor: str | None) -> tuple[list[dict], str | None]:
        """One page of the children of a page or a block, and the cursor of the
        one after it (None: the last); a listing that does not say is `Failed`."""
        answer = self.get(partial(self._client.block_children, start_cursor=cursor), block_id)
        try:
            return answer.get("results") or [], next_cursor(answer, cursor)
        except NotionIncomplete as exc:
            raise failure(exc) from None

    def children(self, page_id: str) -> list[dict]:
        """The tree of the page's body."""
        return _run(self.steps(page_id))

    def under(self, page_id: str, block: dict) -> list[dict]:
        """The tree under `block`, a block of the page `page_id`, as `children` gives it."""
        return _run(self._of(page_id, block))

    def page_of(self, page_id: str, block_id: str, cursor: str | None, *,
                holds: bool = False) -> tuple[list[dict], str | None]:
        """`page` of a block of the page `page_id`, or of the page itself, not cut by the
        trash (`listed`)."""
        return _run(self.listed(page_id, block_id, cursor, holds=holds))

    def steps(self, page_id: str) -> Generator[Failed | None, None, list[dict]]:
        """`children`, one request at a time: it yields before each request
        and returns the tree with the last, so a caller may leave off between
        two requests and go on later from the same place. A `resumable` reader
        yields the failure of a request that got no answer, and sends it again
        at the next step."""
        return self._under(page_id, page_id)

    def _under(self, page_id: str | None, block_id: str, *, copy: bool = False
               ) -> Generator[Failed | None, None, list[dict]]:
        """`steps` of what is under a block of the page `page_id`, None for one inside a copy
        of a synced block, whose page is another (`listed`).

        `copy`: the block names an original (`names_original`), and its children live
        on the page of that one. Gone (404, `GONE`) on any page of their listing, the
        copy has none here, and the rest of the body is read."""
        out: list[dict] = []
        cursor: str | None = None
        while True:
            try:
                results, cursor = yield from self.listed(page_id, block_id, cursor)
            except Failed as exc:
                if copy and exc.status in GONE:
                    return []
                raise
            self.blocks += len(results)
            if self.blocks > TREE_BLOCKS_MAX:
                raise Refused(*_too_large(self.gets_max))
            out += results
            if cursor is None:
                break
        for child in out:
            if holds_body(child):
                kept = self._known.get(child["id"])
                child["children"] = kept if kept is not None else (
                    yield from self._of(page_id, child))
        return out

    def _of(self, page_id: str | None, block: dict) -> Generator[Failed | None, None, list[dict]]:
        """`_under`, of `block` itself."""
        return self._under(None if is_copy(block) else page_id, block["id"],
                           copy=names_original(block))

    def listed(self, page_id: str | None, block_id: str, cursor: str | None, *,
               holds: bool = False,
               ) -> Generator[Failed | None, None, tuple[list[dict], str | None]]:
        """`page`, in the steps of `steps`. A listing that ends with nothing, of a block that
        was said to have children or past the first page of one, may be that of a page in the
        trash: where the page `page_id` is, or one above it, `CutByTrash`; where none is,
        it is asked again, for the page may have been back before it was looked at, and what
        it holds then is what it holds: a page that went to the trash again in between is not
        told, for that would take a request more for each block with no children. The first
        page of the page's own listing is not looked into, unless something was put on the
        page (`holds`): most empty bodies are empty (`read_body_asked`, `Worker._emptied`).
        The page's own listing not found (`GONE`) is looked into the same way: it is of the
        page in the trash itself, or of one deleted for good or not shared: its failure stands
        then, and where the look at the trash fails, no request is left to ask again, or the
        listing is empty when asked again, past its first page or of a page that `holds`."""
        ask = partial(self.page, block_id, cursor)
        try:
            found = yield from self.step(ask)
        except Failed as exc:
            if page_id is None or block_id != page_id or exc.status not in GONE:
                raise
            try:
                trashed = yield from trash_steps(self._client, self, page_id,
                                                 gone_is_trash=False)
            except (Failed, OutOfGets):
                raise exc from None
            if trashed is None:
                try:
                    found = yield from self.step(ask)
                except OutOfGets:
                    raise exc from None
                if found == ([], None) and (cursor is not None or holds):
                    raise
                return found
        else:
            if found != ([], None) or page_id is None \
                    or (block_id == page_id and cursor is None and not holds):
                return found
            trashed = yield from trash_steps(self._client, self, page_id)
        if trashed is not None:
            raise cut_by_trash(self._client, trashed)
        return (yield from self.step(ask))

    def step(self, ask: Callable[[], T]) -> Generator[Failed | None, None, T]:
        """One request, `ask`, sent again after each failure with no answer that a
        `resumable` reader yields; any other failure is raised."""
        yield None
        while True:
            try:
                return ask()
            except Failed as exc:
                if exc.answered or not self._resumable:
                    raise
                self.unanswered += 1
                yield exc


def _run(steps: Generator[Failed | None, None, T]) -> T:
    """What `steps` return, all taken at once; the first failure they yield is raised."""
    while True:
        try:
            failed = next(steps)
        except StopIteration as done:
            result: T = done.value
            return result
        if failed is not None:
            raise failed


def reads(tree: list[dict], known: Container[str] = (), *,
          bare_page: bool = False) -> tuple[int, int]:
    """(requests, blocks) read_body would take to read a body of `tree`, the
    blocks of its top level each with its children under `children`: the page,
    each page of `notion.PAGE_SIZE` of its children, and so of each block that
    has some, but those of the ids `known`, whose children the reader is given
    (`Reader`). A body with no blocks (`whole`), and a block that says it has some and has
    none (`Reader.listed`), but in a copy of a synced block, take the look at a page out of
    the trash and a second listing too. Not so the body of a `bare_page`, one nothing was put
    in: read empty, it is as it was left (`body_write.read_after`)."""
    gets, blocks = 1, 0

    def level(children: list[dict], ours: bool) -> None:
        nonlocal gets, blocks
        gets += max(1, -(-len(children) // notion.PAGE_SIZE))
        if ours and not children:
            gets += 2
        blocks += len(children)
        for child in children:
            # read_body asks for the children of a block Notion says has some,
            # even when the listing comes back empty; a new block has them listed.
            if (child.get("has_children") or child.get("children")) \
                    and child.get("type") not in OWN_CONTENT \
                    and child.get("id") not in known:
                level(child.get("children") or [], ours and not is_copy(child))

    level(tree, not bare_page)
    return gets, blocks


def readable(tree: list[dict], after: str, *, more: int = 0) -> None:
    """Refused `body_too_large` when one call could not read a body of `tree`
    live (`reads`), `more` requests besides: no write could follow it. `after`
    names the write. Its blocks are not counted: a body one call reads, with
    the blocks one call writes, is fewer than `TREE_BLOCKS_MAX`."""
    gets = reads(tree)[0] + more
    if gets > CALL_GETS_MAX:
        raise Refused("body_too_large", f"after this {after} the body would take {gets} "
                      f"requests to read; read_body makes at most {CALL_GETS_MAX} in one "
                      "call, and no write could follow it")


def _too_large(gets_max: int) -> tuple[str, str]:
    return (
        "body_too_large",
        (f"the body holds more than {TREE_BLOCKS_MAX} blocks or takes more than "
         f"{gets_max} requests to read; no more is read at once"),
    )


def read_body(conn: sqlite3.Connection, client: NotionClient, page_id: str, *,
              with_ids: bool = False) -> dict[str, Any]:
    """The page's body: `markdown` (with the id of each block, `with_ids`),
    `body_version`, `lossless`; Refused, or `Failed` when Notion refuses or
    cannot be reached."""
    return _answer(tree(conn, client, page_id), with_ids)


def read_body_asked(conn: sqlite3.Connection, client: NotionClient, page_id: str, *,
                    with_ids: bool = False) -> dict[str, Any]:
    """`read_body` as a client asks it of the daemon (op `read_body`): a body
    read empty while the page or one above it is in the trash (`in_trash`) is
    no body, for Notion gives it empty there: `CutByTrash`, as of a body read in part
    (`Reader.listed`). The server answers that with its copy where it keeps one with
    text; the refusal says nothing of that copy: the daemon does not know it. A page gone
    when read by id is taken for the trash (`in_trash`): it may be deleted for good, and
    the advice says so."""
    return _answer(whole(conn, client, page_id), with_ids)


def check_empty(client: NotionClient, reader: Reader, page_id: str) -> None:
    """`CutByTrash` when the page whose body Notion gave empty, or one above it, is in the
    trash (`in_trash`), looked at by `reader`."""
    found = in_trash(client, reader, page_id)
    if found is not None:
        raise cut_by_trash(client, found)


def cut_by_trash(client: NotionClient, found: InTrash) -> CutByTrash:
    """What a read of a body cut by the trash ends in, `found` in it: the one place that says
    so. Of a page the call holds no more nothing is told, the trash neither: where the call goes
    by rights (`NotionClient.placed`), they are looked at first, and what refuses it there is
    said instead. A page it holds in another place than Trove does (`version_conflict`) is told
    of, and so is one gone, whose place nothing tells, to the look or to the read that `found`
    it (`InTrash.lost`), in words that hold of one the integration may not read too. Any other
    look that fails is that failure."""
    try:
        with as_failures():
            client.look_at_place()
    except Refused as exc:
        if exc.code != "version_conflict":
            return CutByTrash(found.by, instead=exc)
    except Failed as exc:
        if exc.status not in GONE:
            raise
        return CutByTrash(found.by, lost=True)
    return CutByTrash(found.by, lost=found.lost)


def _answer(blocks: list[dict], with_ids: bool) -> dict[str, Any]:
    rendered = body.render(blocks, with_ids=with_ids)
    return {"ok": True, "markdown": rendered.markdown, "body_version": rendered.version,
            "lossless": rendered.lossless}


class InTrash(NamedTuple):
    """What a look up from a page found in the trash: the page `by` it, or the database, as
    `body_held.database` names it. `lost`: Notion finds the page itself no more, taken for the
    trash, and that it is there is one of the reasons it may have."""

    by: str
    lost: bool = False


def in_trash(client: NotionClient, reader: Reader, page_id: str) -> InTrash | None:
    """The topmost of the pages and databases in the trash from the page up, read by
    id up from it by `reader`, at most `ABOVE_MAX` in all: the one whose restore
    brings the body back (`body_queue.release`); a database is named as
    `body_held.database` does. Notion gives the body of a
    page under one in the trash empty, and serves that page in the trash too,
    its parent as it was, under a page or a row of a database alike: so the
    pages above a page in the trash are read on, up to one that is not in it,
    and a page read out of it has none above it in it (None, nothing more
    read). A row in the trash is there alone or with its database, which is read to
    tell; one the integration may not read says nothing. None too up to a parent that
    is neither (a block, the workspace) or one gone (404, `GONE`: not shared, say),
    which says nothing of the trash beyond the pages found in it below. The page itself gone is
    taken for the trash (`InTrash.lost`). A read that fails otherwise, a 403 too, is
    `Failed`, as the read of the body."""
    return _run(trash_steps(client, reader, page_id))


def trash_steps(client: NotionClient, reader: Reader, page_id: str, *,
                gone_is_trash: bool = True) -> Generator[Failed | None, None, InTrash | None]:
    """`in_trash`, one request at a time, as `Reader.steps`. Without `gone_is_trash` the page
    itself gone is not taken for the trash: that is `Failed`, and None is a page out of it."""
    current: str | None = page_id
    found: InTrash | None = None
    seen: set[str] = set()
    while current is not None and current not in seen and len(seen) < ABOVE_MAX:
        seen.add(current)
        try:
            page = yield from reader.step(partial(reader.get, client.get_page, current))
        except Failed as exc:
            if exc.status not in GONE or (current == page_id and not gone_is_trash):
                raise
            return InTrash(page_id, lost=True) if current == page_id else found
        if not pages.flagged_gone(page):
            return found  # the trash, if any, begins below this page
        found = InTrash(current)
        current = pages.parent_page(page)
        above = pages.parent_database(page)
        if above is not None and len(seen) < ABOVE_MAX:
            seen.add(above)
            try:
                database = yield from reader.step(
                    partial(reader.get, client.get_database, above))
            except Failed as exc:
                if exc.status in (*GONE, 403):
                    return found
                raise
            if not pages.flagged_gone(database):
                return found
            found = InTrash(body_held.database(above))
            current = pages.parent_page(database)
    return found


def tree(conn: sqlite3.Connection, client: NotionClient, page_id: str,
         reader: Reader | None = None) -> list[dict]:
    """The blocks of the page's body as Notion gives them, each one's children
    under its key `children`, read by `reader` (a new one when none is given).
    `conn` names the data sources Trove syncs: Notion knows no block by their id."""
    reader = reader or Reader(client)
    check_page(conn, client, page_id, reader)
    return reader.children(page_id)


def whole(conn: sqlite3.Connection, client: NotionClient, page_id: str,
          reader: Reader | None = None) -> list[dict]:
    """`tree`, for a caller that goes by it where it is empty: a body read so is looked at in
    the trash (`check_empty`), and where the page is out of it, listed again, for it may have
    been back before it was looked at (as `Reader.listed` of a block): what it holds then is
    the body. A page that went to the trash again in between is not told from an empty one, and
    the revert of a create_page sends it there, with what someone wrote in it. Two requests,
    counted by `reads`. The one rule of every read whose emptiness decides what a call does or
    says: of a write before it, before a request of it is sent again and after it, of a revert,
    of a page found, of a comment."""
    reader = reader or Reader(client)
    blocks = tree(conn, client, page_id, reader)
    if not blocks:
        check_empty(client, reader, page_id)
        blocks = reader.children(page_id)
    return blocks


def block_tree(client: NotionClient, page_id: str, block_id: str) -> dict:
    """The block of the page `page_id` as Notion has it now, the blocks in it under its key
    `children`, not cut by the trash (`Reader.listed`)."""
    reader = Reader(client)
    block = reader.get(client.get_block, block_id)
    if holds_body(block):
        block["children"] = reader.under(page_id, block)
    return block


def check_page(conn: sqlite3.Connection, client: NotionClient, page_id: str,
               reader: Reader) -> None:
    """Refused unless `page_id` is a page, asked of Notion as a block by `reader`."""
    try:
        target = reader.get(client.get_block, page_id)
    except Failed as exc:
        known = conn.execute("SELECT 1 FROM data_sources WHERE id = ?", (page_id,)).fetchone()
        # Notion refused the id (no block of it), not the call: a 429 or a
        # broken connection is said as it is.
        if known is not None and exc.status in (400, 403, 404):
            raise Refused("invalid_value", f"{page_id} is a data source, not a page") from None
        raise
    kind = target.get("type")
    if kind != "child_page":
        what = "a database" if pages.is_database(target) else f"a block of type {kind!r}"
        raise Refused("invalid_value", f"{page_id} is {what}, not a page")
