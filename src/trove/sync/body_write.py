"""`append_body` and `replace_body`: markdown written into a page's body.

The body is read live first and its `body_version` checked against the one
the caller read: a body changed since is `version_conflict`. Then the
markdown, parsed to blocks (`trove.body.parse`), goes into the page by
`PATCH /v1/blocks/{id}/children`: as many blocks as one request carries
(`trove.body.next_request`: ≤ 100 side by side, two levels of nesting under
the top one, ≤ 1000 in all), the next request anchored after the last block
the one before made. Children left out of a request go under their block once
its id is known: the answer names the blocks of the first level only,
the ones below are found by `GET /v1/blocks/{id}/children`, one request per
parent.

A request is never sent twice: a second append is a second copy. A failure in
the middle leaves the blocks already written; the row and the answer say how
many of how many (`after_json = {"written": n, "of": m}`), and
`version_after` is the body read after, or `unknown` when it cannot be read or is not
the one the part that landed left (below).
A call again with the same `expected_body_version` meets the changed body and
is a version conflict, not a copy.

`replace_body` appends the new body at the end, then sends each block of the
top level before it to the trash (`DELETE /v1/blocks/{id}`): its children
go with it, and it can be restored. A body the markdown does not carry
all of is refused: `before_json`, the markdown before, is what a revert writes
back. After a lost answer to a trash the block is read: in the trash, done;
not, the DELETE once more. `after_json` adds `{"trashed": k, "of_old": n}`.
Before a request of it is sent again, after a 429 or a lost answer, the body is
read anew (`body_kept`), as before a DELETE of `delete_blocks` or of the revert of
an append or a replace, and before the PATCH of `apply_template_destructive` or `update_block`:
one changed meanwhile is `version_conflict`, not erased. The blocks still to erase
must be in it as they were read, by their ids, once part of the write landed too.
The row of a replace stopped so has `version_after` `unknown`: its revert would
write over the change. What lies deeper than one request carries is appended under a
block the call made, found by its place under its parent: what stands there must be
the block that was sent (`_Writer._id_of`). After any pause of the client, on a write or
a read, what was read before it no longer holds: the next request of any write here goes
only once the place of the page, the blocks still to erase, as before a request sent
again, and a new block to be written under, which must still be in the body
(`_Writer._in_body`), are looked at again, with no pause inside that look
(`_Writer._look_if_paused`).

The body after an append, a replace or an update is read, and its version is the
write's own only where that body is the one the write left, reckoned from the body
read before and the blocks known to have landed (`_Writer.tree`), done (`_finished`)
or failed part way (`_ended`). An edit made in Notion before that
read is in no version of ours: `version_after` is `unknown`, the answer of a write
done holds no `body_version` and a `warning`, and the revert is refused. The forms
Notion itself gives an address or a text are no edit (`body.alike`); nor is, then,
such an edit by a person. So is the body after a `delete_blocks` that trashes the last
children of a block, and after the revert of a `delete_blocks`. What the blocks that
one brings back hold is not known: they must stand at the end of their parents, where
Notion brings them (`_at_the_end`), the rest of the body is compared with the body read
before, and an edit in one of them is not seen.

`append_body` keeps in `after_json` the ids of the blocks it made at the top
level (`"made"`, in order). An answer to a put not at the end lists the blocks
that follow the new ones too: the new ones are those the body did not hold
before. When an answer lists another number of new blocks than were sent, the
call fails and `"made_whole"` is false: which blocks it made is not known. Its
revert (`unappend`) sends `made` to the trash, their children with them, and
nothing else: read first at the version the append left, a body changed since
is `version_conflict`. A row failed with `made` not whole, or failed before
`made_whole` was kept, is not reverted (`Writes.revert`).

A revert of an append sends as many of its blocks to the trash as one call
holds, from the first; its row keeps those still to trash (`"left"` in
`after_json`), the ones after it took and any it failed on. A revert of the
same append again takes them up from the last of its reverts that may have
moved the body (it trashed some, or read the body after), at the version
that one left; the append counts as reverted
(`reverted_by`) once nothing is left. A block of `left` not in the body, the
body at the version the last write left, is `version_conflict`, nothing sent:
one moved to another page with its like left in its place reads the same
(`_to_trash`). Only the first is passed over, where the answer to its trash was
lost and the body is as with that trash landed. A revert whose last
trash has no outcome known and whose body after cannot be read keeps the
versions of that body with the block in it and without (`"versions"`): the
next revert goes on from a body at either (`unappended_at`); that of a
delete_blocks, from the body the delete left with the blocks back the first
of those to restore (`undeleted_at`).

The revert of a replace (`unreplace`) brings back the body before it,
`before_json`, in parts as well. Where the replace sent none of the old blocks
to the trash and they still make the body at `version_before`, only the blocks
after them go to the trash, by the path of the revert of an append: nothing is
written, and the old blocks keep their ids. Else the body before is written
whole at the end and read back, and only then the blocks that stood before it
go to the trash (`_copy_then_trash`); the row says that it stands written
(`"copied"`), with all of those blocks (`"left"`) and the version of that body,
before the first DELETE. That write and the read back must fit in one call, at
their prices; the trashes need not: what a call leaves, a revert of the same
write again takes up, and between the calls the page holds both bodies. A
revert stopped while it wrote the body before keeps `copied` false: with the
body it left known, the next writes the body before whole anew, the part among
the blocks it then trashes; else none goes on from it
(`writes._left_by_reverts`). The call stopped says which itself
(`_Writer.then`). The revert of such a revert brings back the body
the first of its calls found (`writes._began`). The revert of a revert that
only trashed blocks an append made, by their ids, puts that row back where it
stood by one append, journaled as one (`made`), where the body before is the
body found with that row in it at one place (`_row_out`): no block around it is
touched.

Where a revert does not put the body back, its refusal says what does. A body
before that one call does not write back, and a revert stopped with the body it
left not known, name the one way by hand (`by_hand`), and the page history for
where `append_body` no longer follows it, and so does a revert that finds the
body edited after one broken off left a part of the body before at its end, or
all of it (`_unreplace_open`); a body one call does not
read, the page history alone (`FROM_HISTORY`); the blocks left to trash that a revert
again refuses, `delete_blocks` (`left_by_hand`).

A write that only sends blocks to the trash (the revert of an append, that of a
replace once the body before stands, `delete_blocks`) reads no body after: its `version_after` is the version of
the body read before without the blocks it trashed, done or failed, which
blocks those were known. With the outcome of a trash not known the body is
read after. So is it after a `delete_blocks` that trashes the last children
of a block: whether Notion then says the block has children is not known.
A write that has a way to leave blocks for a call again (the revert of an
append or a replace, `delete_blocks` and its revert) stops by the clock, that
of a replace only once the body before stands written: no request is
sent that would end, at its price, past `CALL_SECONDS_MAX` from the call's
arrival; the blocks from it on are `left`. Nor is one sent again (after a 429, or an
answer lost) where the look before the repeat and the request would end past it
(`_Writer.repeat_in_time`). `replace_body` does not: stopped
in the middle its body is half old, half new; its price before the first
request keeps it in one call.

`delete_blocks` keeps in `after_json` the requests reading the children of
each block it trashes takes (`"reads"`, by id); its revert counts them in
the read of the body after.

A block takes to the trash the pages and databases in it: wherever blocks go there
(`delete_blocks`, `replace_body`, the revert of an append or a replace) the call
needs the level
that trashes them (`profiles.trash_level`), asked of its caller (`admit`) before any
request but the reads. `delete_blocks` keeps their types (`"own"`) in its row, with
where the blocks stood (`"siblings"`), before the first DELETE: its revert needs the
level of those (`WriteService._revert`).
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable, Container, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from functools import partial
from typing import Any, TypeVar

from trove import body, db, write_protocol
from trove.notion import (
    NotionClient,
    NotionHTTPError,
    NotionUnavailable,
    RateLimited,
    Stopped,
    WriteUncertain,
)
from trove.profiles import TRASH_LEVEL, trash_level
from trove.settings import bare
from trove.sync import body_queue, body_read, write_area
from trove.sync.write_journal import (
    UNKNOWN,
    VERSION_UNKNOWN,
    Failed,
    Journal,
    LookBroke,
    Unknown,
    before_repeat,
    failure,
    found_changed,
    landed_after,
    landed_then_failed,
    look_failed,
    once_sent,
    read,
)
from trove.sync.write_socket import refusal
from trove.version import canonical_json
from trove.write_base import (
    Refused,
)

_POSITIONS = ("start", "end")
_NOT_AS_LEFT = (
    "the write landed, but the body read after it is not the one it left: someone edited it "
    "meanwhile, or Notion keeps the text in another form; read_body before writing again."
)
_NOT_UNDONE = " revert does not undo this write."

log = logging.getLogger("trove.sync.write")

T = TypeVar("T")


def append_body(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    request: dict, *, arrived: float, parse: Callable[[str], list[dict[str, Any]]],
) -> dict:
    """The markdown added to the body at `position`. `arrived`: when the client's
    wait began (`time.monotonic`); `parse`: the markdown's (`parsed_ahead`)."""
    return _write(conn, client, journal, page_id, request, replace=False, arrived=arrived,
                  parse=parse)


def replace_body(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    request: dict, *, admit: Callable[[str], None], arrived: float,
    parse: Callable[[str], list[dict[str, Any]]],
) -> dict:
    """The body made the markdown: appended at the end, then the blocks of the
    top level before it to the trash, at the level `admit` gives
    (`_admit_trash`)."""
    return _write(conn, client, journal, page_id, request, replace=True, admit=admit,
                  arrived=arrived, parse=parse)


def update_block(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    block_id: str, request: dict, *, arrived: float,
) -> dict:
    """One block of the body, at any depth, made the markdown by
    `PATCH /v1/blocks/{id}`: its own content, of the same type, its children
    left alone. `block_id` is an id, as the API spells it."""
    markdown = request.get("markdown")
    if not isinstance(markdown, str):
        raise Refused("invalid_value", "markdown must be the new content of the block, a text")
    expected = _expected(request)
    journal.open("pending")
    writer = _Writer(client, 1)
    writer.updated = block_id
    return _guarded(conn, journal, page_id, writer, partial(
        _update_open, conn, client, journal, page_id, block_id, markdown, expected, writer,
        dry_run=bool(request.get("dry_run")), arrived=arrived))


def _update_open(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    block_id: str, markdown: str, expected: str, writer: _Writer, *, dry_run: bool,
    arrived: float,
) -> dict:
    waited = time.monotonic() - arrived
    live = read_before(conn, client, journal, page_id, expected)
    target, parent = _target(live, page_id, block_id)
    sent = _update_of(target, parent, markdown)
    # The block's markdown before is what its revert writes back: lossless (`_update_of`).
    journal.update(before_json=canonical_json(body.own(target)[0]),
                   after_json=canonical_json({"block_id": target["id"]}))
    _within_one_call(live, live, 1, 0, "update_block", waited)
    if dry_run:
        return journal.dry_run(notion_request={
            "method": "PATCH", "path": f"/v1/blocks/{target['id']}", "body": sent})
    try:
        with body_kept(conn, client, page_id, expected, writer, live):
            writer.update(target, sent)
    except (Failed, Unknown) as exc:
        # One request: a failure of it left nothing written.
        return _ended(conn, client, journal, page_id, exc, writer, {"block_id": target["id"]},
                      told=isinstance(exc, Unknown), left=live)
    after = _finished(conn, client, journal, page_id, {"block_id": target["id"]},
                      left=_updated(live, target["id"], sent))
    return {"ok": True, "write_id": journal.id, **after}


def delete_blocks(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    block_ids: list[str], request: dict, *, admit: Callable[[str], None], arrived: float,
) -> dict:
    """Blocks of the body, at any depth, to Notion's trash by
    `DELETE /v1/blocks/{id}`, their children with them, in order. `block_ids`
    are ids as the API spells them, none twice. `admit` refuses `forbidden` a
    level the call may not have on the page."""
    expected = _expected(request)
    journal.open("pending")
    writer = _Writer(client, 0)
    writer.mode = "delete"
    writer.until = arrived + write_protocol.CALL_SECONDS_MAX
    return _guarded(conn, journal, page_id, writer, partial(
        _delete_open, conn, client, journal, page_id, block_ids, expected, writer,
        admit=admit, dry_run=bool(request.get("dry_run")), arrived=arrived))


def _delete_open(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    block_ids: list[str], expected: str, writer: _Writer, *, admit: Callable[[str], None],
    dry_run: bool, arrived: float,
) -> dict:
    waited = time.monotonic() - arrived
    live = read_before(conn, client, journal, page_id, expected)
    targets, parents = [], []
    for block_id in block_ids:
        found = _target(live, page_id, block_id)
        targets.append(found[0])
        parents.append(found[1])
    for outer in targets:
        for inner in targets:
            if inner is not outer and _found(outer.get("children") or [], inner["id"], None):
                raise Refused("invalid_value", f"block {inner['id']} is inside block "
                              f"{outer['id']}, which goes to the trash with its children: "
                              "name only the outer one")
    above = _admit_trash(targets, admit)
    writer.own = sorted(body_read.own_content(targets))
    writer.old = [t["id"] for t in targets]
    gone = set(map(bare, writer.old))
    # The children of the parent of each block as they stand, from the first
    # of them to trash on: Notion brings a block out of the trash to the end of
    # its parent, so a revert holds only for blocks that stood there.
    writer.siblings = {}
    for parent in parents:
        ids = [c["id"] for c in (live if parent is None else parent["children"])]
        first = next(n for n, c in enumerate(ids) if bare(c) in gone)
        writer.siblings[page_id if parent is None else parent["id"]] = ids[first:]
    back = revertible(writer.old, writer.siblings)
    # The reads of the children its revert brings back with each block.
    writer.reads = {t["id"]: body_read.reads(t.get("children") or [])[0] - 1
                    for t in targets if body_read.holds_body(t)}
    # A block left with no children may read otherwise: its body after is read.
    emptied = any(parent is not None
                  and all(bare(c["id"]) in gone for c in parent.get("children") or [])
                  for parent in parents)
    kept = None if emptied else live
    _within_one_call(live, _pruned(live, gone) if emptied else None, 0, len(writer.old),
                     "delete_blocks", waited, above=above)
    if dry_run:
        return journal.dry_run(trash=len(writer.old), revertible=back)
    journal.update(after_json=canonical_json(writer.kept()))
    try:
        with body_kept(conn, client, page_id, expected, writer, live):
            writer.trash_old()
    except (Failed, Unknown) as exc:
        return _ended(conn, client, journal, page_id, exc, writer, writer.progress(),
                      told=writer.sent or isinstance(exc, Unknown),
                      version=_reckoned(kept, writer, exc),
                      left=_without_trashed(live, writer))
    after = _finished(conn, client, journal, page_id, writer.progress(),
                      _reckoned(kept, writer), left=_without_trashed(live, writer))
    # A revert has nothing to find the body at where its version is not known.
    return {"ok": True, "write_id": journal.id, "trashed": writer.trashed,
            "left": writer.old[writer.trashed:], **after,
            "revertible": after["body_version"] is not None
            and revertible(writer.old[:writer.trashed], writer.siblings)}


# What a block that is a page or a database of its own is called, and the tool
# that trashes one.
TRASHED_AS = {"child_page": ("a page", "trash_page"),
              "child_database": ("a database", "trash_database")}


def _admit_trash(targets: list[dict[str, Any]], admit: Callable[[str], None]) -> float:
    """The level the trash of `targets` needs for the pages and databases that go
    with them, asked of `admit`; its refusal names the block that needs it. The
    seconds it took: `admit` may read the parents of the page."""
    own = body_read.own_content(targets)
    if not own:
        return 0.0
    asked = time.monotonic()
    level = trash_level(own)
    try:
        admit(level)
    except Refused as exc:
        target, kind = next((t, k) for t in targets for k in body_read.own_content([t])
                            if TRASH_LEVEL[k] == level)
        what, tool = TRASHED_AS[kind]
        raise Refused(exc.code, f"block {target['id']} "
                      f"{'is' if target['type'] == kind else 'holds'} {what}: to send it to the "
                      f"trash takes level {level}, as {tool} does; {exc.message}; nothing was "
                      "written: call by a profile that holds the level") from None
    return time.monotonic() - asked


def revertible(trashed: list[str], siblings: dict[str, list[str]]) -> bool:
    """Whether a revert brings the blocks `trashed` back where they stood:
    in each parent of `siblings` (its children before the delete), every
    block from the first of them trashed on is trashed. Notion brings a block
    out of the trash to the end of its parent, not where it stood."""
    gone = set(map(bare, trashed))
    placed = set()
    for children in siblings.values():
        ids = [bare(c) for c in children]
        first = next((n for n, c in enumerate(ids) if c in gone), None)
        if first is None:
            continue
        if not all(c in gone for c in ids[first:]):
            return False
        placed.update(ids[first:])
    return placed == gone


def as_they_stood(block_ids: list[str], siblings: dict[str, list[str]]) -> list[str]:
    """`block_ids` in the order they stood in their parents: brought out of the
    trash in that order, each to the end of its parent, they stand as before."""
    at = {bare(c): n for children in siblings.values() for n, c in enumerate(children)}
    return sorted(block_ids, key=lambda block_id: at.get(bare(block_id), 0))


def _by_parent(back: list[str], siblings: dict[str, list[str]]) -> dict[str, list[str]]:
    """The blocks `back` out of the trash under the parent each stood in (`siblings`),
    in their order; no parent with none."""
    under = {parent_id: [block_id for block_id in back
                         if bare(block_id) in set(map(bare, children))]
             for parent_id, children in siblings.items()}
    return {parent_id: ours for parent_id, ours in under.items() if ours}


def _at_the_end(live: list[dict[str, Any]], page_id: str, back: dict[str, list[str]]) -> bool:
    """Whether the blocks `back` (`_by_parent`) stand in the body `live` where Notion
    brings a block out of the trash, in that order: the last of their parent. Anywhere
    else someone moved them."""
    for parent_id, ours in back.items():
        held = _found(live, parent_id, None)
        under = live if bare(parent_id) == bare(page_id) else (
            held[0].get("children") or [] if held is not None else [])
        if [bare(c["id"]) for c in under[-len(ours):]] != [bare(b) for b in ours]:
            return False
    return True


def undelete(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    trashed: list[str], siblings: dict[str, list[str]], expected: str,
    reads: dict[str, int] | None, *, dry_run: bool, arrived: float,
) -> dict:
    """The revert of a delete_blocks: the blocks of it still in the trash
    (`trashed`, `as_they_stood`) out of the trash (`PATCH /v1/blocks/{id}
    {"in_trash": false}`), the body read first at `expected`, the version the last
    write to it left. `siblings`: where the blocks stood, as the delete kept it.
    `reads`: the requests reading the children of each block takes, by id, as
    the delete kept them (None: it kept none)."""
    journal.open_unsent()
    writer = _Writer(client, 0)
    writer.unsent = journal
    writer.mode = "restore"
    writer.until = arrived + write_protocol.CALL_SECONDS_MAX
    return _guarded(conn, journal, page_id, writer, partial(
        _undelete_open, conn, client, journal, page_id, trashed, siblings, expected,
        reads or {}, writer, dry_run=dry_run, arrived=arrived))


def _undelete_open(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    trashed: list[str], siblings: dict[str, list[str]], expected: str,
    reads: dict[str, int], writer: _Writer, *, dry_run: bool, arrived: float,
) -> dict:
    waited = time.monotonic() - arrived
    live = read_before(conn, client, journal, page_id, expected)
    # Blocks that stood in a copy of a synced block are brought back on the page of
    # the original, not here.
    for parent_id, stood in siblings.items():
        held = _found(live, parent_id, None)
        copy = (_copy_holding(live, parent_id) if held is None
                else held[0] if body_read.is_copy(held[0]) else None)
        if copy is not None:
            raise _inside(copy, stood[0])
    # A block whose restore landed with its answer lost is in the body again.
    writer.old = [block_id for block_id in trashed if _found(live, block_id, None) is None]
    # The body after holds the blocks back: priced as the body before and the
    # reads of their children the delete kept, a PATCH for each.
    children = sum(reads.get(block_id, 0) for block_id in writer.old)
    body_read.readable(live, "revert", more=children)
    _within_one_call(live, live, len(writer.old), 0, "revert", waited, more=children)
    if dry_run:
        return journal.dry_run(restore=len(writer.old))
    try:
        with before_repeat(client, partial(writer.repeat_in_time, write_protocol.PATCH_COST_S),
                           also=True):
            writer.restore_old()
    except (Failed, Unknown) as exc:
        # No `left`: what the blocks back hold is not known here. A version with an
        # edit in it erases nothing: the revert again only takes blocks out of the trash.
        return _ended(conn, client, journal, page_id, exc, writer, writer.progress(),
                      told=writer.sent or isinstance(exc, Unknown))
    after = _finished(conn, client, journal, page_id, writer.progress(), left=live,
                      back=_by_parent(writer.old[:writer.trashed], siblings))
    return {"ok": True, "write_id": journal.id, "restored": writer.trashed,
            "left": writer.old[writer.trashed:], **after}


def _updated(live: list[dict[str, Any]], block_id: str,
             sent: dict[str, Any]) -> list[dict[str, Any]]:
    """The body `live` as an update of one block of it with `sent` leaves it."""
    return [_with(b, sent) if b["id"] == block_id else
            {**b, "children": _updated(b.get("children") or [], block_id, sent)} for b in live]


def _with(target: dict[str, Any], sent: dict[str, Any]) -> dict[str, Any]:
    """The block once updated with `sent`: the fields sent are new, the rest, its
    children too, as they were."""
    (kind, fields), = sent.items()
    return {**target, kind: {**(target.get(kind) or {}), **fields}}


def _placed(live: list[dict[str, Any]], blocks: list[dict[str, Any]],
            anchor: dict) -> list[dict[str, Any]]:
    """The body `live` as an append of `blocks` at `anchor` (`_anchor`) leaves it."""
    if anchor["type"] == "after_block":
        at = [b["id"] for b in live].index(anchor["after_block"]["id"]) + 1
    else:
        at = 0 if anchor["type"] == "start" else len(live)
    return [*live[:at], *blocks, *live[at:]]


def _as_sent(api: dict[str, Any]) -> dict[str, Any]:
    """A block of a request as one of a tree: its children beside its content, not in it."""
    kind = api["type"]
    content = dict(api[kind])
    children = content.pop("children", [])
    return {**api, kind: content, "children": [_as_sent(c) for c in children]}


def _pruned(blocks: list[dict[str, Any]], gone: set[str]) -> list[dict[str, Any]]:
    """The tree without the blocks of `gone` (bare ids), at any depth."""
    return [{**b, "children": _pruned(b.get("children") or [], gone)}
            for b in blocks if bare(b["id"]) not in gone]


def _without_trashed(live: list[dict[str, Any]], writer: _Writer, *,
                     more: int = 0) -> list[dict[str, Any]]:
    """The body `live` without the blocks the write trashed (and the `more` after them)."""
    return _pruned(live, set(map(bare, writer.old[:writer.trashed + more])))


def _found(blocks: list[dict[str, Any]], block_id: str,
           parent: dict[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
    """The block of `block_id` in the tree, at any depth, and the block it is
    under (None at the top level). Not inside a copy of a synced block: what is
    there lives on another page (`body_read.is_copy`)."""
    for b in blocks:
        if bare(b["id"]) == bare(block_id):
            return b, parent
        if body_read.is_copy(b):
            continue
        below = _found(b.get("children") or [], block_id, b)
        if below is not None:
            return below
    return None


def _copy_holding(blocks: list[dict[str, Any]], block_id: str) -> dict[str, Any] | None:
    """The copy of a synced block in the tree that `block_id` is inside, at any
    depth; None when it is in none."""
    for b in blocks:
        children = b.get("children") or []
        if body_read.is_copy(b) and _anywhere(children, block_id):
            return b
        held = _copy_holding(children, block_id)
        if held is not None:
            return held
    return None


def _anywhere(blocks: list[dict[str, Any]], block_id: str) -> bool:
    return any(bare(b["id"]) == bare(block_id) or _anywhere(b.get("children") or [], block_id)
               for b in blocks)


def _inside(copy: dict[str, Any], block_id: str) -> Refused:
    """The refusal of a write to `block_id`, inside `copy` of a synced block: it
    lives on the page of the original."""
    source = ((copy.get("synced_block") or {}).get("synced_from") or {}).get("block_id")
    of = f"synced block {source}" if source else "a synced block"
    where = f"{source}'s page" if source else "the page of the original"
    return Refused("invalid_value", f"block {block_id} is inside copy {copy['id']} of {of}, "
                   f"it lives on {where}: write it there")


def _target(live: list[dict[str, Any]], page_id: str,
            block_id: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The block of `block_id` in the body `live` and the block it is under, or
    Refused `invalid_value`: inside a copy of a synced block, or not there."""
    found = _found(live, block_id, None)
    if found is None:
        copy = _copy_holding(live, block_id)
        if copy is not None:
            raise _inside(copy, block_id)
        raise Refused("invalid_value", f"block {block_id} is not a block of the body of "
                      f"page {page_id}: read_body with_ids names them")
    return found


# The blocks update_block writes: those markdown carries as themselves, but the rule.
_UPDATED = body.SUBSET - {"divider"}


def _update_of(target: dict[str, Any], parent: dict[str, Any] | None,
               markdown: str) -> dict[str, Any]:
    """The body of the PATCH that makes `target` the markdown, or Refused: a
    block markdown does not carry all of (a revert could not put it back), a
    type update_block does not write, markdown that is not one block of the
    block's type without children."""
    kind = target.get("type", "")
    block_id = target["id"]
    toggle = kind in body.HEADINGS and (target.get(kind) or {}).get("is_toggleable")
    if kind != "table_row" and (kind not in _UPDATED or toggle):
        raise Refused("invalid_value", f"block {block_id} is a "
                      f"{'toggle heading' if toggle else kind}: update_block writes a "
                      "paragraph, a heading 1-4 that does not fold, a list item, a to-do, a "
                      "quote, code, and a row of a table by its cells")
    if not body.own(target)[1]:
        raise Refused("invalid_value", f"block {block_id} holds what markdown does not carry "
                      "(a colour, underline, a mention, an equation, a caption of code): "
                      "update_block would take it away; edit it in Notion")
    if kind == "table_row":
        width = ((parent or {}).get("table") or {}).get("table_width") \
            or len((target.get("table_row") or {}).get("cells") or [])
        return {"table_row": {"cells": body.row(markdown, width)}}
    blocks = body.parse(markdown)
    if len(blocks) != 1:
        raise Refused("invalid_value", f"markdown must be one block, the new content of block "
                      f"{block_id}; it makes {len(blocks)}")
    new = blocks[0]
    if new.get("children"):
        raise Refused("invalid_value", "markdown must be one block without children: "
                      "update_block leaves the children of the block as they are")
    if new["type"] != kind:
        raise Refused("invalid_value", f"block {block_id} is a {kind} and the markdown a "
                      f"{new['type']}: update_block does not change the type of a block; "
                      "delete_blocks it and append_body the new one after_block")
    return {kind: new[kind]}


def _write(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    request: dict, *, replace: bool, admit: Callable[[str], None] | None = None,
    arrived: float, parse: Callable[[str], list[dict[str, Any]]],
) -> dict:
    """The call, its row opened here and closed by any way out."""
    blocks, position, expected = _asked(request, replace=replace, parse=parse)
    with nullcontext() if replace else _else(partial(_fewer, blocks)):
        of = _sized(blocks, "replace_body" if replace else "append_body")
    journal.open("pending")
    writer = _Writer(client, of)
    if not replace:
        writer.made = []
    return _guarded(conn, journal, page_id, writer, partial(
        _after_open, conn, client, journal, page_id, request, blocks, position, expected,
        writer, replace=replace, admit=admit, arrived=arrived))


def _sized(blocks: list[dict[str, Any]], op: str, what: str = "the markdown") -> int:
    """The blocks the markdown makes (`what` it is, for `op`); Refused when one
    call does not write as many."""
    of = body.size(blocks)
    if of > body.REQUEST_BLOCKS_MAX:
        raise Refused("body_too_large", f"{what} makes {of} blocks; {op} "
                      f"writes at most {body.REQUEST_BLOCKS_MAX} in one call")
    return of


def unappend(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    left: list[str], expected: str, *, admit: Callable[[str], None], dry_run: bool,
    arrived: float, gone: int = 0, whose: str = "append", written: int | None = None,
) -> dict:
    """The revert of an append, and of a replace once its blocks are known: the
    blocks the write (`whose`) made at the top level that are still to trash
    (`left`) to the trash, as many as one call holds, the body read first at
    `expected`, the version the last write to it left. That version may hold a
    page or a database put in them before it was read: the level is that of the
    trash of all of them (`_admit_trash`). `gone`: how many of the first of
    `left` may be in the trash already (`_to_trash`). `written`: 0 for a call of
    the revert that writes the body before back first (`unreplace`), which a dry
    run of it says (`_trash_some`)."""
    return _trashing(conn, client, journal, page_id, whose, partial(
        _unappend_open, conn, client, journal, page_id, left, expected,
        admit=admit, dry_run=dry_run, arrived=arrived, gone=gone, written=written))


# Where one call does not read the body, no write of it follows, by hand either.
FROM_HISTORY = "put the body back by hand from the page history in Notion"


# What `append_body` says where it writes no piece more, and what the way by
# hand that goes through it (`by_hand`) says of that end: the one wording.
_REFUSES_ANY = "append_body refuses even the smallest piece"

# What an `append_body` refused `body_too_large` says is next, whichever of its
# limits refused it (`_fewer`, `_less`): less, while a piece goes, and then no
# piece at all. A piece is blocks of the top level, each whole with what is
# under it.
_APPEND_LESS = "append less in one call, a smaller piece of it"
_NO_PIECE = (f"{_REFUSES_ANY} of this markdown, one block of the top level with all under "
             "it: add it to the body by hand in Notion")


def _fewer(blocks: list[dict[str, Any]]) -> str:
    """What to do next where `blocks` are more than one call of `append_body`
    writes (`_sized`): less in one call, where one block of the top level with
    all under it is no more than that. The body is not read for it: whether
    that piece fits the call is said when it is appended (`_less`)."""
    if any(body.size([block]) <= body.REQUEST_BLOCKS_MAX for block in blocks):
        return f"{_APPEND_LESS} makes no more than that"
    return _NO_PIECE


def by_hand(write_id: int) -> str:
    """How the body before a write is put back by hand, where its revert does not
    do it: the one text of every refusal that leaves it to the caller.

    An `append_body` reads the body before it and after it in its one call
    (`_after_read`), so the way ends where those two reads pass a call, however
    small the piece: the text says so, and what is left then (`FROM_HISTORY`).
    Where that is, `append_body` alone tells, by its refusal (`_less`)."""
    where = f"the body before is in 'before' of write {write_id} (tool writes)"
    names = "read_body with_ids names them"
    ends = (f"where {_REFUSES_ANY} of it with body_too_large (a call no longer reads the "
            f"body before the write and after it), {FROM_HISTORY}")
    return (f"{where}: append_body it at the end, in pieces if it is long, then "
            f"delete_blocks the blocks that stood before it ({names}), in several calls "
            f"if there are many; {ends}")


def _less(live: list[dict[str, Any]], blocks: list[dict[str, Any]]) -> str:
    """What to do next where the append of `blocks` to the body `live` is
    `body_too_large`: less in one call, while a smaller piece of them still
    goes. A piece is blocks of the top level, each whole with what is under it,
    so the smallest is one of them alone, weighed by all its requests: its
    appends, the reads that find the blocks to write under, and the two reads
    of the body in a call, the body after one `read_body` reads. Where none of
    them goes so (`blocks` being one alone, it is the append refused), nothing
    of them goes by `append_body`, and it says so in the words the way by hand
    names that end by (`by_hand`)."""
    # Blocks that take the same requests go or do not go together: one is asked.
    asked: set[tuple[tuple[int, int], tuple[int, int]]] = set()
    for block in blocks:
        patches, finds = _appends([block])
        takes = (body_read.reads([block]), (patches, finds))
        if takes in asked:
            continue
        asked.add(takes)
        if _fits_one_call(live, [*live, block], patches, 0, 0.0, more=finds):
            return f"{_APPEND_LESS} still fits"
    # Markdown that makes no block is no piece: the two reads alone are too many.
    return _NO_PIECE


def left_by_hand(whose: str, left: list[str]) -> str:
    """How the blocks a revert of an append or a replace (`whose`) left to trash
    (`left`) are trashed by hand, where a revert again does not take them up: the
    one text of every refusal that names them. It left none: nothing is."""
    if not left:
        return (f"the revert left none of the {whose}'s blocks to trash: nothing is to "
                "trash by hand")
    return ("to trash by hand what the revert left: read_body, then delete_blocks, with its "
            f"body_version, those nobody edited since of the {whose}'s blocks not yet "
            f"trashed: {', '.join(left)}")


@contextmanager
def _else(way: str | Callable[[], str]) -> Iterator[None]:
    """A `body_too_large` raised inside says after its reason the `way` to what
    the call does not do (asked for only then, where it is not a text): one call
    holding no more is no end of the road."""
    try:
        yield
    except Refused as exc:
        if exc.code != "body_too_large":
            raise
        said = way if isinstance(way, str) else way()
        raise type(exc)(exc.code, f"{exc.message}: {said}") from None


def unreplace(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    request: dict, stood: tuple[int | None, str] | None, *, admit: Callable[[str], None],
    arrived: float, began: int, whose: str = "replace",
    part_by: tuple[int, bool] | None = None, row_out: str | None = None,
) -> dict:
    """The revert of a write by the body before it: a replace, an append
    journaled without its blocks, or a revert of either (`whose`). `request`:
    the markdown of that body, and the version the write left, as for
    `replace_body`. `began`: the row that holds that body, named where the call
    does not write it back (`by_hand`). `part_by`: the revert of it broken off
    that left a part of that body at the end, at the version `request` gives,
    and whether that is all of it (only its read back was not made); the body
    changed since, the refusal says of the part and names that way.

    `stood`: how many blocks of the top level the write found, and the version of
    the body they made; None where it sent some of them to the trash. The first
    that many of the body read now making that very body, they stand as they
    were: all after them is the write's and goes to the trash, as many as one call
    holds (`_trash_some`), nothing written, no id of the blocks before changed.
    The version is compared, not the count alone: a row that keeps no count (an
    append's) would give every block of the body for the write's. No count
    (None) is every block of the body: the write was a revert that moved none,
    and the body it left is the one it found, so nothing is the write's.

    Else the body before is written whole at the end of the body, the blocks
    there left alone, and read back; only then those blocks go to the trash, as
    many as the call still holds (`_copy_then_trash`). What either way leaves, a
    revert of the same write again takes up (`unappend`).

    `row_out`: the version of the body before, where the write only took out of
    it a row of blocks another had made (the revert of an append, by their ids).
    The body read now, with one row in it at one place, making that very body
    (`_row_out`), the row is put back there by one append, as `append_body`
    puts it, nothing sent to the trash, no block around it touched; the call is
    journaled as an append, the blocks it made kept (`made`), and its revert
    trashes those. Not so, it goes the way above."""
    return _trashing(conn, client, journal, page_id, whose, partial(
        _unreplace_open, conn, client, journal, page_id, request, stood,
        admit=admit, arrived=arrived, began=began, part_by=part_by, row_out=row_out))


def _trashing(conn: sqlite3.Connection, client: NotionClient, journal: Journal,
              page_id: str, whose: str, call: Callable[[_Writer], dict]) -> dict:
    """The row of a revert that sends the blocks of a write (`whose`) to the
    trash, opened, and its writer, which `call` is given."""
    journal.open_unsent()
    writer = _Writer(client, 0)
    writer.unsent = journal
    writer.whose = whose
    return _guarded(conn, journal, page_id, writer, partial(call, writer))


def _unappend_open(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    left: list[str], expected: str, writer: _Writer, *, admit: Callable[[str], None],
    dry_run: bool, arrived: float, gone: int, written: int | None,
) -> dict:
    waited = time.monotonic() - arrived
    try:
        with _else(FROM_HISTORY):
            live = read_before(conn, client, journal, page_id, expected)
        ours = _to_trash(live, left, gone)
    except Failed as exc:
        if exc.code != "version_conflict":
            raise
        raise Failed(exc.code, f"{exc.message}; {left_by_hand(writer.whose, left)}") from None
    return _trash_some(conn, client, journal, page_id, live, ours, expected, writer,
                       admit=admit, dry_run=dry_run, arrived=arrived, waited=waited,
                       written=written)


def _unreplace_open(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    request: dict, stood: tuple[int | None, str] | None, writer: _Writer, *,
    admit: Callable[[str], None], arrived: float, began: int,
    part_by: tuple[int, bool] | None, row_out: str | None,
) -> dict:
    waited = time.monotonic() - arrived
    expected = _expected(request)
    dry_run = bool(request.get("dry_run"))
    try:
        with _else(FROM_HISTORY):
            live = read_before(conn, client, journal, page_id, expected)
    except Failed as exc:
        if exc.code != "version_conflict" or part_by is None:
            raise
        by, whole = part_by
        raise Failed(exc.code, (
            f"{exc.message}; write {by}, a revert of write {journal.reverts} broken "
            f"off, left {'all' if whole else 'a part'} of the body before at the end of the "
            f"page, to trash with the blocks that stood before it: {by_hand(began)}")) from None
    put_back = None if row_out is None else _row_out(live, request["markdown"], row_out)
    if put_back is not None:
        row, position = put_back
        writer.made = []
        with _else(by_hand(began)):
            writer.of = _sized(row, "a revert", "the blocks it puts back")
        return _after_read(conn, client, journal, page_id, request, row, position, expected,
                           writer, live, replace=False, admit=None, waited=waited,
                           way=by_hand(began))
    found = len(live) if stood is None or stood[0] is None else stood[0]
    if stood is not None and body.render(live[:found]).version == stood[1]:
        return _trash_some(conn, client, journal, page_id, live,
                           [b["id"] for b in live[found:]], expected, writer, admit=admit,
                           dry_run=dry_run, arrived=arrived, waited=waited, written=0)
    blocks, _position, expected = _asked(request, replace=True, parse=body.parse)
    with _else(by_hand(began)):
        writer.of = _sized(blocks, "a revert", "the body before")
    # The markdown of this body is what a revert of this one writes back.
    _carries_all(body.render(live), ("replace_body", "append_body"))
    return _copy_then_trash(conn, client, journal, page_id, live, blocks, expected, writer,
                            admit=admit, dry_run=dry_run, arrived=arrived, waited=waited,
                            began=began)


def _row_out(live: list[dict[str, Any]], markdown: str, version: str,
             ) -> tuple[list[dict[str, Any]], Any] | None:
    """The body before a write (`markdown`, at `version`) as the body `live` with
    one row of blocks put in it at one place: that row, parsed, and the
    `position` an append puts it at; None where no row does that. Blocks are
    joined by an empty line (`body.render`): the markdown before is that of the
    blocks of `live` before the place, the row's, and that of those after. The
    version, which keeps what markdown does not carry of a block, decides: a
    row that reads the same but is not the same body is no answer. Each block
    is rendered once: the places looked at are those where the markdown of the
    blocks before and after them is still that of `live`."""
    parts = [body.render([b]).markdown for b in live]
    # Where the markdown of the first `at` blocks ends, while it is theirs.
    heads = [0]
    for part in parts:
        at = heads[-1] + (len(heads) > 1)
        if not (markdown.startswith("\n" * (len(heads) > 1), heads[-1])
                and markdown.startswith(part, at)):
            break
        heads.append(at + len(part))
    # Where the markdown of the blocks from `at` on begins, while it is theirs.
    tails = {len(live): len(markdown)}
    for at in range(len(live) - 1, -1, -1):
        end = tails[at + 1] - (at + 1 < len(live))
        if not (markdown.endswith("\n" * (at + 1 < len(live)), 0, tails[at + 1])
                and markdown.endswith(parts[at], 0, end)):
            break
        tails[at] = end - len(parts[at])
    for at in range(len(heads)):
        if at not in tails:
            continue
        middle = markdown[heads[at] + (at > 0):tails[at] - (at < len(live))]
        if heads[at] + (at > 0) > tails[at] - (at < len(live)) or not middle.strip():
            continue
        try:
            row = body.parse(middle)
        except Refused:
            continue
        if not row or body.render(
                [*live[:at], *map(_as_sent, row), *live[at:]]).version != version:
            continue
        if at == len(live):
            return row, "end"
        return row, "start" if at == 0 else {"after_block": live[at - 1]["id"]}
    return None


def _copy_then_trash(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    live: list[dict[str, Any]], blocks: list[dict[str, Any]], expected: str,
    writer: _Writer, *, admit: Callable[[str], None], dry_run: bool, arrived: float,
    waited: float, began: int,
) -> dict:
    """`blocks`, the body before a write, written at the end of the body `live`,
    read at `expected`, then the blocks of the top level of `live` to the trash,
    from the first. `began`: the row that holds that body (`unreplace`).

    None of them is sent there before the body before stands written after them
    and is read back as that (`body.alike`), and the row says so (`copied`) with
    all of them still to trash (`left`) and the version of that body: stopped at
    any request, the body before is in the body whole or the blocks of `live`
    are, and the row tells which. The read back lists the top level and reads
    under the new blocks only: what is under those of `live` is taken as first
    read (`body_read.Reader`), and an edit there meanwhile is not seen, as none
    is between the read before a replace and its trashes.

    The write of the body before and that read must fit in the call, each
    request at its price, or nothing is written and the refusal names the way by
    hand (`by_hand`); the trashes do not: as many as
    the call still holds are sent, by the price and then by the clock, and the
    rest is left for a call again (`unappend`). A stop while the body before is
    being written leaves a part of it at the end: its row says `copied` false.
    With the body it left read as that, a revert again comes here anew, that part
    among the blocks of `live`; else none takes it up
    (`writes._left_by_reverts`)."""
    above = _admit_trash(live, admit)
    after = [*live, *blocks]
    patches, finds = _appends(blocks)
    known = {b["id"]: b["children"] for b in live if "children" in b}
    with _else(by_hand(began)):
        _within_one_call(live, after, patches, 0, "revert", waited, more=finds, above=above,
                         known=known)
    ours = [b["id"] for b in live]
    taken = _trashes_in_one_call(live, ours, waited, above, after=after, patches=patches,
                                 more=finds, known=known)
    if dry_run:
        return _dry_trashing(journal, writer.of, taken, len(ours) - taken)
    writer.there = set(map(bare, ours))
    writer.copied, writer.began = False, began
    # All of them are still to erase: before a request is sent again each must be
    # in the body as it was read (`body_kept`), as for a replace.
    writer.old = ours
    try:
        with body_kept(conn, client, page_id, expected, writer, live):
            writer.append(page_id, blocks, {"type": "end"}, writer.tree)
        with once_sent():
            now = body_read.tree(conn, client, page_id, body_read.Reader(client, known=known))
        if not body.alike([*live, *writer.tree], now):
            raise BodyChanged(
                "the body read once the body before was written at its end is not the one "
                "that leaves: someone edited it meanwhile, or Notion keeps the text in "
                "another form; none of the blocks before it was sent to the trash")
        # Only a block that is in the body just read goes to the trash from it.
        _to_trash(now, ours, 0, told=True)
    except (Failed, Unknown) as exc:
        return _ended(conn, client, journal, page_id, exc, writer, writer.progress(),
                      told=writer.sent or isinstance(exc, Unknown),
                      left=[*live, *writer.tree], known=known)
    version = body.render(now).version
    writer.old, writer.rest = ours[:taken], ours[taken:]
    writer.copied = True
    journal.update(after_json=canonical_json(writer.progress()), version_after=version)
    return _trash_taken(conn, client, journal, page_id, now, version, writer, arrived)


def _to_trash(live: list[dict[str, Any]], left: list[str], gone: int, *,
              told: bool = False) -> list[str]:
    """Those of `left`, the blocks of a write its revert has still to trash, that
    are in the body `live`, read at the version the last write to it left: all
    of them, but the first `gone`, which may be in the trash already (a trash
    whose answer was lost, at the version the body has with it landed). The one
    rule of the revert of an append and of a replace: any other of them not in the
    body, though it reads the same, is `BodyChanged`, nothing sent. The version
    holds no id of a block: one moved to another page, an equal one left in its
    place, leaves it as it was, and a revert passing over the id would call itself
    done with that block standing. `told`: the write says itself what of it landed
    (`_Writer.told`), the body before written back before this read: `live` is
    the blocks that stood and that body after them, not a body a write left."""
    there = {bare(b["id"]) for b in live}
    reads = ("the blocks that stood in it with the body before written after them" if told
             else "it was left")
    for n, block_id in enumerate(left):
        if bare(block_id) not in there and n >= gone:
            raise BodyChanged(
                f"block {block_id} is no longer in the body, though the body reads as {reads}: "
                "the block was moved or trashed, and one like it may stand in its "
                "place" + ("" if told else "; nothing was written"))
    return [block_id for block_id in left if bare(block_id) in there]


def _trash_some(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    live: list[dict[str, Any]], ours: list[str], expected: str, writer: _Writer, *,
    admit: Callable[[str], None], dry_run: bool, arrived: float, waited: float,
    written: int | None = None,
) -> dict:
    """`ours`, blocks of the top level of the body `live` read at `expected`, to
    the trash from the first, as many as one call holds; the rest is left for a
    call again. `written`: what a dry run says the call writes (`blocks`), for
    a revert that may write (`unreplace`); None: it says nothing of it."""
    there = {bare(b["id"]): b for b in live}
    above = _admit_trash([there[bare(block_id)] for block_id in ours], admit)
    # Not one fits: the read of the body alone takes the call.
    with _else(FROM_HISTORY):
        taken = _trashes_in_one_call(live, ours, waited, above)
    writer.old, writer.rest = ours[:taken], ours[taken:]
    if dry_run:
        return _dry_trashing(journal, written, taken, len(writer.rest))
    return _trash_taken(conn, client, journal, page_id, live, expected, writer, arrived)


def _dry_trashing(journal: Journal, written: int | None, taken: int, left: int) -> dict:
    """The answer of a dry run of a revert that sends blocks to the trash, its
    row ended: the blocks the call would write (`written`; None: it says nothing
    of it), those it would trash (`taken`) and those it would leave (`left`)."""
    return journal.dry_run(**({} if written is None else {"blocks": written}),
                           trash=taken, left=left)


def _trash_taken(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    kept: list[dict[str, Any]], expected: str, writer: _Writer, arrived: float,
) -> dict:
    """The blocks a revert took for this call (`writer.old`) to the trash, while
    the call has time for each, out of the body `kept`, which stands at
    `expected`; the answer of the revert, with those it left."""
    writer.until = arrived + write_protocol.CALL_SECONDS_MAX
    with body_kept(conn, client, page_id, expected, writer, kept):
        return _carried_out(conn, client, journal, page_id, [], None, writer, kept=kept)


def _trashes_in_one_call(live: list[dict[str, Any]], blocks: list[str], waited: float,
                         above: float, *, after: list[dict[str, Any]] | None = None,
                         patches: int = 0, more: int = 0,
                         known: Container[str] = ()) -> int:
    """How many of `blocks` of the top level of `live`, from the first, one
    call sends to the trash: the most whose requests fit in it
    (`_within_one_call`): the read before and the DELETEs, no read after.
    Refused when not one fits. With the body before written first (`after`,
    `patches`, `more`, `known`: its requests, which the caller found to fit)
    none may fit: the trashes are left for a call again."""
    for count in range(min(len(blocks), write_protocol.trashes_max()), 0, -1):
        if _fits_one_call(live, after, patches, count, waited + above, more=more,
                          known=known):
            return count
    if blocks and after is None:
        _within_one_call(live, None, 0, 1, "revert", waited, above=above)
    return 0


def _guarded(conn: sqlite3.Connection, journal: Journal, page_id: str, writer: _Writer,
             call: Callable[[], dict]) -> dict:
    """`call`, the row opened: closed by any way out. A bug of ours once a
    request was sent is answered as a failure of Notion there would be
    (`_closed`): `partial_write` once part of the write landed, else
    `outcome_unknown`, the request maybe landed. Notion is not asked
    anything after a bug: the body after is `unknown`. A bug before any
    request was sent, and a stop of the process, are raised."""
    try:
        return call()
    except (Failed, Refused):
        raise  # `writes._call` ends the row by its code
    except Exception as exc:
        if not (writer.sent and journal.pending()):
            _failed_row(journal, writer, exc)
            raise
        log.exception("body write %s failed in the daemon after a request was sent",
                      journal.id)
        # The journal holds no body after a bug: a revert has nothing to check.
        said = writer.told(journal, lost=True, known=False) if writer.landed else (
            "; a request was sent, whether it landed is not known: "
            f"{writer.then(journal, known=False, lost=True)}")
        return then_queued(conn, journal, page_id, partial(
            _closed, journal, reason=landed_then_failed(exc),
            message=f"internal error: {type(exc).__name__}{said}",
            landed=writer.landed, unknown=not writer.landed,
            after_json=canonical_json(writer.progress()), version_after=VERSION_UNKNOWN))
    except BaseException as exc:
        _failed_row(journal, writer, exc)
        raise


def _failed_row(journal: Journal, writer: _Writer, exc: BaseException) -> None:
    """Nothing leaves the row pending: what was written is said."""
    if journal.pending():
        journal.fail(exc, sent=writer.sent, after_json=canonical_json(writer.progress()))


def _after_open(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    request: dict, blocks: list[dict[str, Any]], position: Any, expected: str,
    writer: _Writer, *, replace: bool, admit: Callable[[str], None] | None, arrived: float,
) -> dict:
    waited = time.monotonic() - arrived
    # A body one call does not read takes no piece by append_body, however small.
    with nullcontext() if replace else _else(_NO_PIECE):
        live = read_before(conn, client, journal, page_id, expected,
                           erased_by=("replace_body", "append_body") if replace else None)
    return _after_read(conn, client, journal, page_id, request, blocks, position, expected,
                       writer, live, replace=replace, admit=admit, waited=waited)


def _after_read(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    request: dict, blocks: list[dict[str, Any]], position: Any, expected: str,
    writer: _Writer, live: list[dict[str, Any]], *, replace: bool,
    admit: Callable[[str], None] | None, waited: float, way: str | None = None,
) -> dict:
    """The write of `blocks` to the body `live`, read at `expected` (`read_before`).
    `way`: what a refusal `body_too_large` says is next; None, that of an append
    (`_less`)."""
    above = 0.0
    if admit is not None:
        # No body read_before lets through holds one (it is not lossless): the level
        # of a trash is asked for wherever blocks go to it all the same.
        above = _admit_trash(live, admit)
    # A body read_body cannot read after is one no write can follow: its
    # requests are counted with those of the whole call.
    with nullcontext() if replace else _else(way or partial(_less, live, blocks)):
        patches, finds = _appends(blocks)
        _within_one_call(live, blocks if replace else [*live, *blocks], patches,
                         len(live) if replace else 0, "replace" if replace else "append",
                         waited, more=finds, above=above)
    anchor = _anchor(position, live)
    writer.there = {bare(b["id"]) for b in live}
    if replace:
        writer.old = [b["id"] for b in live]
    if request.get("dry_run"):
        first = body.next_request(blocks)
        return journal.dry_run(blocks=writer.of, **({"trash": len(writer.old)} if replace else {}),
                               notion_request={"method": "PATCH",
                                               "path": f"/v1/blocks/{page_id}/children",
                                               "body": _body(first.children, anchor)})
    if not replace:
        return _carried_out(conn, client, journal, page_id, blocks, anchor, writer,
                            left=lambda: _placed(live, writer.tree, anchor))
    with body_kept(conn, client, page_id, expected, writer, live):
        return _carried_out(conn, client, journal, page_id, blocks, anchor, writer,
                            left=lambda: [*_without_trashed(live, writer), *writer.tree],
                            trashes=True)


def _within_one_call(live: list[dict[str, Any]], after: list[dict[str, Any]] | None,
                     patches: int, trashed: int, op: str, waited: float, *,
                     more: int = 0, above: float = 0.0, known: Container[str] = ()) -> None:
    """Refused before anything is written when the write that makes the body
    `live` the body `after` does not fit in one call (`write_protocol.over_budget`),
    each request at its price: the read before, `patches` appends, a DELETE for
    each of `trashed` blocks, and the read after (None: none), `more` requests
    besides those of `after`, none for what is under its blocks `known`
    (`body_read.reads`). `waited`: the seconds the call spent before its
    first request; `above`: those `admit` took (`_admit_trash`)."""
    gets, seconds = _priced(live, after, patches, trashed, more, known)
    code = write_protocol.over_budget(seconds, waited + above)
    if code is None:
        return
    whole = write_protocol.CALL_SECONDS_MAX
    if code == "busy":
        spent = [f"{took:.1f} s {doing}" for took, doing in (
            (waited, "waiting for its turn and reading where the page is"),
            (above, "reading the pages above it, for the level the pages and databases in the "
                    + "blocks need")) if took >= 0.05]
        left = (f"of the call's {whole:.0f} s went {' and '.join(spent)}" if spent
                else f"less than that is left of the call's {whole:.0f} s")
        raise Refused("busy", f"this {op} takes about {seconds:.1f} s of requests to "
                      f"Notion, and {left}; nothing was written: call again")
    writing = "writing the markdown, " if patches else ""
    trash = f"trashing {trashed} blocks, " if trashed else ""
    back = "reading it back" if after is not None else ""
    doing = f"{writing}{trash}{back}".rstrip(", ")
    raise Refused("body_too_large", f"this {op} takes {gets + patches + trashed} "
                  f"requests to Notion, about {seconds:.0f} s: reading the body, "
                  f"{doing}; one call has {whole:.0f} s; nothing was written")


def _fits_one_call(live: list[dict[str, Any]], after: list[dict[str, Any]] | None,
                   patches: int, trashed: int, waited: float, *, more: int = 0,
                   known: Container[str] = ()) -> bool:
    """Whether `_within_one_call` lets this write through."""
    seconds = _priced(live, after, patches, trashed, more, known)[1]
    return write_protocol.over_budget(seconds, waited) is None


def _priced(live: list[dict[str, Any]], after: list[dict[str, Any]] | None, patches: int,
            trashed: int, more: int = 0, known: Container[str] = ()) -> tuple[int, float]:
    """The reads of the write that makes the body `live` the body `after`, and
    the seconds of all its requests (`_within_one_call`)."""
    gets = body_read.reads(live)[0]
    if after is not None:
        gets += body_read.reads(after, known)[0] + more
    return gets, write_protocol.call_seconds(gets, patches, trashed)


def _appends(blocks: list[dict[str, Any]]) -> tuple[int, int]:
    """The requests `_Writer.append` makes to write `blocks`: the appends, and the reads
    that find the blocks to write under, one of the children of each block above them
    (`_Writer._id_of`)."""
    patches = finds = 0
    while blocks:
        request = body.next_request(blocks)
        blocks = blocks[request.taken:]
        patches += 1
        finds += len({path[:n] for path, _children in request.later
                      for n in range(1, len(path))})
        for _path, children in request.later:
            under = _appends(children)
            patches += under[0]
            finds += under[1]
    return patches, finds


def read_before(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    expected: str, *, erased_by: tuple[str, str] | None = None,
) -> list[dict[str, Any]]:
    """The body as read now, kept in the row as the body before it; Failed
    version_conflict when it is not the body read at `expected`. `erased_by`
    (the op that takes the body away, the one that does not): Refused when the
    markdown kept is not all of the body."""
    live = body_read.tree(conn, client, page_id)
    before = body.render(live)
    journal.update(before_json=canonical_json(before.markdown), version_before=before.version)
    _at_version(before, expected)
    if erased_by is not None:
        _carries_all(before, erased_by)
    return live


def _carries_all(before: body.Body, erased_by: tuple[str, str]) -> None:
    """Refused when the markdown of the body `before` is not all of it: it is the
    journal's and the revert's. `erased_by`: the op that takes the body away, the
    one that does not."""
    if not before.lossless:
        op, instead = erased_by
        raise Refused("invalid_value", "the body holds what markdown does not carry (a "
                      "placeholder, a sub-page, a database, a colour, underline, a "
                      f"mention): {op} would take it away; use {instead} or edit it "
                      "in Notion")


_READ_AGAIN = "read it again with read_body and write against its body_version"


class BodyChanged(Failed):
    """The body, or a block of it still to trash, is not as the write read it:
    someone else's edit is in it, or a request of the write itself landed late. The body after such a write is not read for
    its row (`_ended`): a revert would take the edit for what the write left."""

    def __init__(self, message: str) -> None:
        super().__init__("version_conflict", message)


class OutOfTime(Failed):
    """The request is not sent again: it would end past the seconds of the call
    (`_Writer.until`). No failure of the call: its blocks from this one on are left."""

    def __init__(self) -> None:
        super().__init__("busy", "the seconds of the call are over")


def _at_version(now: body.Body, expected: str, *, told: bool = False) -> None:
    """BodyChanged unless the body `now` is the body read at `expected`: the one
    check of the version, before the first request and before a repeat. `told`:
    the write says itself what of it landed (`_Writer.told`)."""
    if now.version != expected:
        raise BodyChanged(f"the body has changed since it was read: {_READ_AGAIN}"
                          + ("" if told else "; nothing was written"))


@contextmanager
def body_kept(conn: sqlite3.Connection, client: NotionClient, page_id: str, expected: str,
              writer: _Writer | None = None, live: list[dict[str, Any]] | None = None,
              ) -> Iterator[None]:
    """For a write inside that erases the body read at `expected`: before each time
    a request of it is sent again (after a 429, or an answer lost), after the look
    at the place declared around it, the body is read anew, once, and what was
    changed meanwhile is not erased (BodyChanged). While nothing of the write has
    landed the body must still be at `expected` (`_at_version`). Then each block
    `writer` has still to erase (`_Writer.ahead`) must be in the body as it was in
    `live`, the body read before: its own content and all in it, at any depth. The
    version alone does not say so: no id of a block of text is in it, and a block
    moved to another page, an equal one left in its place, would be erased there,
    where the profile may hold nothing. A block no longer in the body may also be in
    the trash by the very request whose answer was lost. A write that names no
    block (a template's) has no `writer` and no `live`. The body is not read where the
    call has no time left for it and the DELETE after it (`_Writer.repeat_in_time`)."""
    def look() -> None:
        if writer is not None:
            writer.repeat_in_time(write_protocol.call_seconds(
                body_read.reads(live or [])[0], deletes=1))
        now = body_read.tree(conn, client, page_id)
        if writer is None or not writer.landed:
            _at_version(body.render(now), expected,
                        told=writer is not None and writer.updated is None and writer.sent)
        for block_id in writer.ahead() if writer is not None else []:
            found = _version_of(now, block_id)
            if found is None:
                what = "is no longer in the body, where it was read"
                left = "; nothing more is sent"
            elif found != _version_of(live or [], block_id):
                what = "has changed since the body was read"
                left = ", and is not sent to the trash"
            else:
                continue
            if writer is not None and writer.updated is not None:
                # Its one request trashes nothing and did not land (`_Writer.told` adds
                # nothing to this).
                left = (f", and is not written over; the body: {_READ_AGAIN}; "
                        "nothing was written")
            raise BodyChanged(f"block {block_id} {what}{left}")

    with before_repeat(client, look, also=True):
        yield


def _version_of(blocks: list[dict[str, Any]], block_id: str) -> str | None:
    """The version of one block of the tree with all in it; None when it is not there."""
    found = _found(blocks, block_id, None)
    return None if found is None else body.render([found[0]]).version


def _carried_out(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    blocks: list[dict[str, Any]], anchor: dict | None, writer: _Writer, *,
    kept: list[dict[str, Any]] | None = None,
    left: Callable[[], list[dict[str, Any]]] | None = None,
    trashes: bool = False,
) -> dict:
    """`kept`: the body read before, of a write that only trashes. `left`: the body
    any other leaves, by what of it landed, asked once it ended (`_read_after`).
    `trashes`: the write is one that trashes the blocks before it (a replace),
    and says how many, though the body had none."""
    try:
        writer.append(page_id, blocks, anchor, writer.tree)
        writer.trash_old()
    except (Failed, Unknown) as exc:
        return _ended(conn, client, journal, page_id, exc, writer, writer.progress(),
                      told=writer.sent or isinstance(exc, Unknown),
                      version=_reckoned(kept, writer, exc),
                      versions=_either(kept, writer) if isinstance(exc, Unknown) else None,
                      left=left and left())
    after = _finished(conn, client, journal, page_id, writer.progress(),
                      _reckoned(kept, writer), left=left and left())
    return {"ok": True, "write_id": journal.id, "written": writer.written,
            # A replace, and a revert that trashes, say how many, none too; that
            # revert, what it left.
            **({"trashed": writer.trashed}
               if trashes or writer.old or writer.rest is not None else {}),
            **({"left": writer.left()} if writer.rest is not None else {}), **after}


def _ended(conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
           exc: Failed | Unknown, writer: _Writer, progress: dict[str, Any], *, told: bool,
           version: str | None = None, versions: list[str] | None = None,
           left: list[dict[str, Any]] | None = None,
           known: Mapping[str, list[dict]] | None = None) -> dict:
    """The row of a write that failed, or whose outcome is not known, once it
    was under way: what landed in `after_json`, the version of the body after
    (read when `version` is None), and the refusal, with what landed and the
    next step after the reason when `told` (`_Writer.told`). A failure once
    part of the write landed is `partial_write`, its reason in the text and in
    the row; with nothing landed, the reason's own code. The body read after is the
    write's own only where it is the one the part that landed left: `left` (as for
    `_finished`), or at one of `versions`, those it can be at with the outcome of a
    trash not known (`_either`), kept in `after_json` when it is at neither or not
    read. Else its version is `unknown`: a revert at it would erase someone's edit.
    `known`: the children that read is given, by block (`body_read.Reader`).
    A body changed by someone else (`BodyChanged`) is not read: its version is
    `unknown` when not given, and the next step is to read it, not a revert. Nor is
    the body of a page whose place stopped the write with nothing landed: there is
    nothing of it to revert. Nor is any after a bug of ours in a look (`LookBroke`), as
    after any other (`_guarded`); with nothing landed the row says nothing of the body
    after, as that of a write stopped before its first request: a revert called again
    passes it over (`writes._last_revert`)."""
    broke = isinstance(exc, LookBroke)
    changed = isinstance(exc, BodyChanged) or broke
    away = found_changed(exc) and not writer.landed
    after = version or (
        VERSION_UNKNOWN if changed or away
        else _read_after(conn, client, page_id, left, known=known)[0])
    if versions:
        # Kept also where the body is at one of them: at the second, the block that
        # trash was sent for is in the trash, and the revert again passes over it
        # (`_to_trash`).
        progress = {**progress, "versions": versions}
        if after not in versions:
            after = VERSION_UNKNOWN
    done = {"after_json": canonical_json(progress),
            **({} if broke and not writer.landed else {"version_after": after})}
    said = writer.told(journal, lost=isinstance(exc, Unknown),
                       known=(after != VERSION_UNKNOWN or away) and not changed) if told else (
                           "; nothing was written" if broke else "")
    if isinstance(exc, Unknown):
        return then_queued(conn, journal, page_id, partial(
            _closed, journal, reason="outcome_unknown", message=f"{exc}{said}",
            landed=writer.landed, unknown=True, **done))
    return then_queued(conn, journal, page_id, partial(
        _closed, journal, code=exc.code, message=f"{exc.message}{said}",
        reason=landed_then_failed(exc) if broke and writer.landed else exc.reason,
        landed=writer.landed, unknown=False, **done))


def _closed(journal: Journal, *, reason: str, message: str, landed: bool, unknown: bool,
            code: str | None = None, **done: str) -> dict:
    """The row and the refusal of a write that ended once under way, `reason`
    its own: `outcome_unknown` when whether it landed is not known (`unknown`),
    else `partial_write` once part of it `landed`, else `code`, or `reason` itself. The
    one rule for a failure of Notion (`_ended`) and a bug of ours (`_guarded`)."""
    if unknown:
        write_id = journal.end(UNKNOWN, reason="outcome_unknown", **done)
        return refusal("outcome_unknown", message, write_id)
    write_id = journal.end("failed", reason=reason, **done)
    return refusal("partial_write" if landed else code or reason, message, write_id)


def _finished(conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
              progress: dict[str, Any], version: str | None = None, *,
              left: list[dict[str, Any]] | None = None,
              back: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """The row of a write done, with the version of the body after (read when
    `version` is None), and what its answer says of that body: `body_version`, None
    when not known. `left`: the body the write leaves, reckoned from the one read
    before. The body read after is the write's own only where it is that one
    (`body.alike`); else the edit someone made in Notion before that read is in it,
    and a write at its version would erase the edit: the version is `unknown`, and
    the answer says why (`warning`). `back`: the blocks the revert of a delete_blocks
    took out of the trash, by parent (`_by_parent`), which `left` is without; it has no
    revert of its own to warn of."""
    own = True
    if version is None:
        version, own = _read_after(conn, client, page_id, left, back or {})
    then_queued(conn, journal, page_id, partial(
        journal.end, "done", after_json=canonical_json(progress), version_after=version))
    return {"body_version": None if version == VERSION_UNKNOWN else version,
            **({} if own else
               {"warning": _NOT_AS_LEFT + (_NOT_UNDONE if back is None else "")})}


def then_queued(conn: sqlite3.Connection, journal: Journal, page_id: str,
                close: Callable[[], T], *, after_s: float = 0) -> T:
    """The row closed by `close`, then the body queued to be read anew
    (`queue_refresh`, `after_s`): the one order of every write of a body that
    got under way, however it ended, a template's too. A database busy or
    locked is logged, not raised: the row already says what was written, and
    so does the answer, `close`'s own. Any other error of it is a bug, raised."""
    answer = close()
    try:
        queue_refresh(conn, page_id, after_s=after_s)
    except sqlite3.OperationalError:
        log.exception("body write %s: the page could not be queued to be read anew",
                      journal.id)
    return answer


def queue_refresh(conn: sqlite3.Connection, page_id: str, *, after_s: float = 0) -> None:
    """The body was written, or may have been in part: the sync's copy of it is
    read anew before any other (`body_queue.refresh`), once `after_s` seconds
    have passed."""
    now = db.now_utc()
    not_before = db.stamp(now + timedelta(seconds=after_s)) if after_s else None
    with db.transaction(conn):
        body_queue.refresh(conn, page_id, db.stamp(now), not_before)


# The key of the markdown each write whose markdown is parsed before its turn takes.
_PARSED_AHEAD = {"append_body": "markdown", "replace_body": "markdown", "create_page": "body"}


def parsed_ahead(op: str, request: Mapping[str, Any]) -> Callable[[str], list[dict[str, Any]]]:
    """The markdown of an append_body or a replace_body, and the body of a
    create_page, parsed now, before the daemon's one turn of writes is taken: a
    large body takes seconds to parse, and no other write waits for it. What it
    gives back is the parse the call makes where it read the markdown, after the
    profile: what was parsed now, or the refusal parsing it made, there; any
    other markdown is parsed then. update_block is not among them: which parse
    its markdown takes is of the kind of the block, read in the turn."""
    markdown = request.get(_PARSED_AHEAD[op]) if op in _PARSED_AHEAD else None
    if not isinstance(markdown, str):
        return body.parse
    # Not swallowed: raised where the call reads the markdown, as it was before.
    try:
        made: list[dict[str, Any]] | Exception = body.parse(markdown)
    except Exception as exc:  # noqa: BLE001 - deferred, raised again below
        made = exc

    def parse(text: str) -> list[dict[str, Any]]:
        if text is not markdown:
            return body.parse(text)
        if isinstance(made, Exception):
            raise made
        return made

    return parse


def _asked(request: dict, *, replace: bool,
           parse: Callable[[str], list[dict[str, Any]]]) -> tuple[list[dict[str, Any]], Any, str]:
    markdown = request.get("markdown")
    if not isinstance(markdown, str) or not (markdown.strip() or replace):
        raise Refused("invalid_value", "markdown must be the text to append, not empty"
                      if not replace else "markdown must be the new body, a text")
    expected = _expected(request)
    position = request.get("position", "end")  # replace_body's keys take none
    if position not in _POSITIONS and not (
        isinstance(position, dict) and set(position) == {"after_block"}
        and isinstance(position["after_block"], str) and position["after_block"]
    ):
        raise Refused("invalid_value", 'position must be "start", "end" or '
                      '{"after_block": "<id of a block of the body>"}')
    return parse(markdown), position, expected


def _expected(request: dict) -> str:
    expected = request.get("expected_body_version")
    if not isinstance(expected, str) or not expected:
        raise Refused("invalid_value", "expected_body_version is required: the "
                      "body_version of read_body")
    return expected


def _anchor(position: Any, live: list[dict]) -> dict:
    """The `position` of the first request; after_block names a block of
    the body's top level, the one Notion appends beside."""
    if position in _POSITIONS:
        return {"type": position}
    block_id = position["after_block"]
    tops = {bare(b["id"]): b["id"] for b in live}
    if bare(block_id) not in tops:
        raise Refused("invalid_value", f"after_block {block_id} is not a block of the "
                      "body's top level")
    return {"type": "after_block", "after_block": {"id": tops[bare(block_id)]}}


def _body(payload: list[dict[str, Any]], anchor: dict | None) -> dict:
    return {"children": payload, **({"position": anchor} if anchor else {})}


def _reckoned(kept: list[dict[str, Any]] | None, writer: _Writer,
              exc: Failed | Unknown | None = None, *, more: int = 0) -> str | None:
    """The version of the body after a write that only trashes: `kept`, the
    body read before, without the blocks it trashed (and the `more` after
    them). None, to read the body, with none kept or the outcome of a trash
    not known, and after a bug of ours in a look."""
    if kept is None or isinstance(exc, (Unknown, LookBroke)):
        return None
    return body.render(_without_trashed(kept, writer, more=more)).version


def _either(kept: list[dict[str, Any]] | None, writer: _Writer) -> list[str] | None:
    """The revert of an append whose last trash has no outcome known: the
    version of the body after it as that trash did not land, and as it did
    (`versions` in its row, read by `unappended_at`). None with no body kept."""
    if kept is None or writer.rest is None:
        return None
    return [v for v in (_reckoned(kept, writer), _reckoned(kept, writer, more=1)) if v]


def unappended_at(conn: sqlite3.Connection, client: NotionClient, page_id: str,
                  versions: list[str]) -> str | None:
    """The version of the body as read now, where it is one of `versions`, those a
    revert of an append whose outcome is not known can have left (`_either`);
    else None. A read Notion fails is `Failed`, raised."""
    now = body.render(body_read.tree(conn, client, page_id)).version
    return now if now in versions else None


def undeleted_at(conn: sqlite3.Connection, client: NotionClient, page_id: str,
                 trashed: list[str], siblings: dict[str, list[str]],
                 version: str) -> tuple[list[str], str] | None:
    """The blocks of a delete still in the trash, in the order its revert takes
    them out (`as_they_stood`), and the version of the body as read now, where
    reverts of it whose outcome is not known can have left that body: without
    the blocks `trashed`, the one the delete left (`version`), and those of
    them back the first of that order, at the end of their parent in it (Notion
    brings a block out of the trash there). Else None. A read Notion fails is
    `Failed`, raised."""
    live = body_read.tree(conn, client, page_id)
    if body.render(_pruned(live, set(map(bare, trashed)))).version != version:
        return None
    order = as_they_stood(trashed, siblings)
    back = [block_id for block_id in order if _found(live, block_id, None) is not None]
    if back != order[:len(back)]:
        return None
    if not _at_the_end(live, page_id, _by_parent(back, siblings)):
        return None
    return order[len(back):], body.render(live).version


def still_there(conn: sqlite3.Connection, client: NotionClient, page_id: str,
                blocks: list[str], version: str | None, *, in_body: bool,
                ) -> tuple[bool, list[str] | None, str | None]:
    """Whether the body as read now is the one at `version` with each of
    `blocks` in it (`in_body`) or none of them, as a revert that sent nothing
    to Notion left it; and by the same one read those of `blocks` that are in
    the body now, what a revert stopped before or among its trashes left of
    them, and the version of the body read. With no `version` known (None,
    `unknown`) nothing is read: not known to be, and None for both. So for a
    body Trove does not read whole. A read Notion fails is `Failed`, raised:
    nothing is known of it."""
    if version in (None, VERSION_UNKNOWN):
        return False, None, None
    try:
        live = body_read.tree(conn, client, page_id)
    except Refused:
        return False, None, None
    there = [block_id for block_id in blocks if _found(live, block_id, None) is not None]
    now = body.render(live).version
    return now == version and len(there) == (len(blocks) if in_body else 0), there, now


def version_after(conn: sqlite3.Connection, client: NotionClient, page_id: str) -> str:
    """The version of the page's body read after a write, for its row; `unknown`
    when it cannot be read (`_read_after`)."""
    return _read_after(conn, client, page_id, None)[0]


def _read_after(conn: sqlite3.Connection, client: NotionClient, page_id: str,
                left: list[dict[str, Any]] | None,
                back: dict[str, list[str]] | None = None, *,
                known: Mapping[str, list[dict]] | None = None) -> tuple[str, bool]:
    """The version of the page's body read after a write, and whether that body is
    the one the write `left` (True with none given), the blocks `back` besides, each at
    the end of its parent (`_at_the_end`), what is in them not known: the version of
    another is `unknown`. So is that of a body that cannot be read, of which nothing more is
    known. A bug of ours in the read is logged, not raised: the write already landed,
    and its answer is still the client's. A stop is raised. `known`: the children the
    read is given, by block (`body_read.Reader`)."""
    try:
        now = body_read.tree(conn, client, page_id, body_read.Reader(client, known=known))
        back = back or {}
        ours = {bare(block_id) for under in back.values() for block_id in under}
        if left is not None and not (_at_the_end(now, page_id, back)
                                     and body.alike(left, _pruned(now, ours))):
            return VERSION_UNKNOWN, False
        return body.render(now).version, True
    except (Failed, Refused):
        return VERSION_UNKNOWN, True
    except Stopped:
        raise
    except Exception:
        log.exception("the body of %s could not be read after the write", page_id)
        return VERSION_UNKNOWN, True


class _Writer:
    """The requests of one call and what of it has landed."""

    def __init__(self, client: NotionClient, of: int) -> None:
        self._client = client
        self.of = of
        self.old: list[str] = []  # the blocks of the top level to trash after (replace_body)
        self.made: list[str] | None = None  # the blocks made at the top level (append_body)
        # The revert of an append: its blocks this call leaves for the next.
        self.rest: list[str] | None = None
        # That revert: the write whose blocks they are, as its refusals name it.
        self.whose = "append"
        # The revert that writes the body before back first (`_copy_then_trash`):
        # whether that body stands written whole and read back; None for any other.
        self.copied: bool | None = None
        # That revert: the row that holds the body before (`unreplace`).
        self.began: int | None = None
        # False once an answer did not say which blocks it made: `made` is not all.
        self.made_whole = True
        self.page = ""  # the page the blocks go to (`append`)
        # The blocks read on the way up to the page, by id, and the client's count of
        # pauses they were read at: one is read once after each pause (`_in_body`).
        self.links: dict[str, dict[str, Any]] = {}
        self.links_at = 0
        self.there: set[str] = set()  # bare ids of the top level before the write
        self.tree: list[dict[str, Any]] = []  # the blocks known to have landed, as sent
        self.written = 0
        self.trashed = 0
        self.sent = False
        # The row of a revert opened saying no request went (`Journal.open_unsent`):
        # told before the first goes.
        self.unsent: Journal | None = None
        # What ended a request that landed all the same (`_twice`): the next is
        # not sent.
        self.stopped: Failed | Unknown | None = None
        # delete_blocks ("delete") and its revert ("restore"): `old` are the
        # blocks to trash or to take out of the trash, `trashed` how many are.
        self.mode: str | None = None
        # update_block: the block its one request writes over; its refusal says no
        # count of blocks.
        self.updated: str | None = None
        # delete_blocks: the requests reading the children of each block takes,
        # and the children of the parent of each from the first to trash on, by
        # parent (the page's id at the top level), as they stood.
        self.reads: dict[str, int] = {}
        self.siblings: dict[str, list[str]] = {}
        # delete_blocks: the types of the pages and databases in its blocks.
        self.own: list[str] | None = None
        # The moment (`time.monotonic`) by which the call's last request ends:
        # one that would end past it is not sent, the blocks from it on are
        # left for a call again. None for replace_body: stopped in the middle,
        # its body is half old, half new, and nothing takes it up; the price
        # before its first request keeps it in one call.
        self.until: float | None = None

    def _going(self) -> None:
        """A request is sent now: the row that says none went is told first."""
        if not self.sent and self.unsent is not None:
            self.unsent.sending()
        self.sent = True

    @property
    def landed(self) -> bool:
        """Whether part of the write is known to have landed: a block written or
        trashed (or taken out of the trash). Not `sent`, which is true of a
        request refused or stopped too."""
        return self.written > 0 or self.trashed > 0

    def ahead(self) -> list[str]:
        """The blocks the requests still to come erase: the old ones not trashed
        yet, or the one an update writes over."""
        return self.old[self.trashed:] if self.updated is None else [self.updated]

    def progress(self) -> dict[str, Any]:
        """`after_json`: blocks written of the markdown's, and for a replace
        the old blocks trashed of how many; for delete_blocks the blocks
        trashed and those left, for its revert the blocks restored and left."""
        if self.mode is not None:
            done = "trashed_ids" if self.mode == "delete" else "restored_ids"
            return {done: self.old[:self.trashed], "left": self.old[self.trashed:],
                    **self.kept()}
        out: dict[str, Any] = {"written": self.written, "of": self.of}
        if self.made is not None:
            out["made"] = self.made
            out["made_whole"] = self.made_whole
        if self.copied is not None:
            out["copied"] = self.copied
        if self.rest is not None:
            out["left"] = self.left()
        return {**out, "trashed": self.trashed, "of_old": len(self.old)} if self.old else out

    def kept(self) -> dict[str, Any]:
        """Of `after_json`, what a delete_blocks knows of its blocks before the
        first is sent to the trash."""
        return {**({"reads": self.reads} if self.reads else {}),
                **({"siblings": self.siblings} if self.siblings else {}),
                **({"own": self.own} if self.own is not None else {})}

    def left(self) -> list[str]:
        """The revert of an append: its blocks not trashed yet, in order."""
        return [*self.old[self.trashed:], *(self.rest or [])]

    def said(self, lost: bool) -> str:
        least = "at least " if lost else ""  # a lost answer may have landed too
        if self.mode is not None:
            done = "trashed" if self.mode == "delete" else "taken out of the trash"
            left = self.old[self.trashed:]
            return (f"{least}{self.trashed} of the {len(self.old)} blocks were {done}, "
                    f"{len(left)} left ({', '.join(left)})")
        if self.rest is not None:  # a revert of an append trashes and writes nothing
            left = self.left()
            wrote = f"{self.written} of {self.of} blocks were written, " if self.copied else ""
            return (f"{wrote}{least}{self.trashed} of the {len(self.old)} blocks were trashed, "
                    f"{len(left)} of the {self.whose}'s left ({', '.join(left)})")
        out = f"{least}{self.written} of {self.of} blocks were written"
        if self.old and self.written == self.of:
            out += f", {least}{self.trashed} of {len(self.old)} old ones trashed"
        return out

    def told(self, journal: Journal, *, lost: bool, known: bool) -> str:
        """What the refusal says after its reason: what landed, when the answer
        of the request that failed was `lost` at least that, and the next step
        (`then`)."""
        then = self.then(journal, known=known, lost=lost)
        if self.updated is not None:
            return f"; {then}"
        return f"; {self.said(lost)}: {then}"

    def then(self, journal: Journal, *, known: bool, lost: bool = False) -> str:
        """What to do next once part of the call may have landed: the revert
        that takes up what it left, while the body it left is `known` (a revert
        reads the body first at that version) and the revert goes through,
        else read the body before writing again.

        A revert stopped while it wrote the body before back (`copied` false): a
        revert of the same write again writes that body whole anew, with the
        body it left known. That body not known, with a part of it written or
        the answer to a request of it `lost`, a revert again is refused
        (`writes._left_by_reverts`), and this says at once what that refusal
        will: the way by hand. With nothing of it sent that may have landed its
        row holds back no revert, and the body is someone else's to read."""
        if self.copied is False:
            if known:
                return (f"revert write {journal.reverts} again to write the body before back "
                        "anew: what of it stands written goes to the trash with the blocks "
                        "before it")
            if self.landed or lost:
                assert self.began is not None
                return by_hand(self.began)
        if not known or (self.mode == "delete" and not (
                self.trashed and revertible(self.old[:self.trashed], self.siblings))):
            return "read the body before writing it again"
        if self.mode == "delete":
            return f"revert write {journal.id} to take them out of the trash"
        if self.mode == "restore":
            return f"revert write {journal.reverts} again to take them out of the trash"
        if self.rest is not None:
            return f"revert write {journal.reverts} again to trash them"
        return "read the body before writing it again"

    def in_time(self, cost: float) -> bool:
        """Whether a request of price `cost` sent now ends by `until`."""
        return self.until is None or time.monotonic() + cost <= self.until

    def repeat_in_time(self, cost: float) -> None:
        """OutOfTime where what is still to do for a request sent again, of price
        `cost`, would end past `until`: a pause of a 429 may have taken the rest."""
        if not self.in_time(cost):
            raise OutOfTime()

    def trash_old(self) -> None:
        self._each_old(self._trash, write_protocol.DELETE_COST_S)

    def restore_old(self) -> None:
        self._each_old(self.restore, write_protocol.PATCH_COST_S)

    def _each_old(self, send: Callable[[str], None], cost: float) -> None:
        """`send` each of the `old`, of price `cost`, while the call has time for it."""
        try:
            for block_id in self.old:
                if not self.in_time(cost):
                    break
                send(block_id)
                self.trashed += 1
        except OutOfTime:
            pass  # this block and those after it are left

    def _trash(self, block_id: str) -> None:
        """DELETE a block: to the trash with its children (`_twice`)."""
        lost = self._twice(partial(self._client.delete_block, block_id),
                           lambda lost: self._in_trash(
                               block_id, lost, f"the trash of block {block_id}"))
        if lost is not None:
            raise Failed("notion_error", f"{lost}, twice; block {block_id} is not in the trash")

    def _twice(self, send: Callable[[], object], landed: Callable[[str], bool]) -> str | None:
        """A request that is the same sent again: after an answer lost, `landed`
        reads whether it did; not, it is sent once more. That once more ended
        otherwise than answered, the first may have landed late, past the read,
        or the once more before its error: `landed` is read again
        (`landed_after`). None once it landed; the reason of the last answer lost
        when neither did.

        Before it is sent the first time the look declared is taken where the client
        paused since the last (`_look_if_paused`). Before it is sent once more the place
        of the page is looked at, and the body where the write erases it
        (`look_before_repeat`), after a 429 too. A
        look that does not pass ends it `failed`, by its code, unless the first
        request landed meanwhile: the body changed may be its own doing. A look
        that fails or is stopped once an answer was lost leaves the outcome
        unknown: the first request may land late, past the read of the block. A
        request that landed though what ended it stops the call (a look that does
        not pass, 429s to the last) stops the request after it (`stopped`); a
        refusal, the request already there, does not."""
        if self.stopped is not None:
            raise self.stopped
        self._look_if_paused()
        lost: str | None = None

        def there(why: str) -> bool | None:
            return landed(why) or None

        for attempt in (1, 2):
            self._going()
            try:
                if attempt == 2:
                    self._client.look_before_repeat()
                send()
                return None
            except WriteUncertain as exc:
                lost = exc.reason
            except NotionHTTPError as exc:
                landed_after(failure(exc), lost, there)
                return None
            except (RateLimited, Failed) as exc:  # Failed: the look before a repeat
                stop = failure(exc) if isinstance(exc, RateLimited) else look_failed(exc, lost)
                landed_after(stop, lost, there)
                self.stopped = stop
                return None
            except (NotionUnavailable, Stopped) as exc:
                raise look_failed(failure(exc), lost) from None
            if landed(lost):
                return None
        return lost

    def update(self, target: dict[str, Any], sent: dict[str, Any]) -> None:
        """PATCH a block with `sent`, its own content. Sent once: after an answer
        lost, the block is read: holding what was sent, done; else Unknown."""
        block_id = target["id"]
        self._look_if_paused()
        self._going()
        try:
            self._client.update_block(block_id, sent)
            return
        except WriteUncertain as exc:
            lost = exc.reason
        except (NotionHTTPError, RateLimited, NotionUnavailable, Stopped) as exc:
            raise failure(exc) from None
        try:
            now = read(self._client.get_block, block_id)
        except Failed as exc:
            raise Unknown(f"the answer to the update of block {block_id} was lost ({lost}) "
                          f"and the block could not be read ({exc.message})") from None
        # The block alone: one read by its id comes without its children.
        if not body.holds(now, {**_with(target, sent), "children": []}):
            raise Unknown(f"the answer to the update of block {block_id} was lost ({lost}) "
                          "and the block does not hold what was sent, yet")

    def restore(self, block_id: str) -> None:
        """PATCH a block out of the trash, the same PATCH sent again
        (`_twice`); Unknown when both answers were lost."""
        lost = self._twice(partial(self._client.update_block, block_id, {"in_trash": False}),
                           lambda lost: not self._in_trash(
                               block_id, lost, f"taking block {block_id} out of the trash"))
        if lost is not None:
            raise Unknown(f"the answer to taking block {block_id} out of the trash was lost "
                          f"({lost}), twice, and the block is still in the trash")

    def _in_trash(self, block_id: str, lost: str, sent: str) -> bool:
        """Whether the block is in the trash, read after the answer to `sent`,
        the request that moved it, was lost."""
        try:
            return bool(read(self._client.get_block, block_id).get("in_trash"))
        except Failed as exc:
            raise Unknown(f"the answer to {sent} was lost ({lost}) and the block could "
                          f"not be read ({exc.message})") from None

    def append(self, parent_id: str, blocks: list[dict[str, Any]], anchor: dict | None,
               landed: list[dict[str, Any]], *, top: bool = True, made_at: int = 0) -> None:
        """`blocks` under `parent_id`, the first at `anchor` (None: at the end),
        request after request, each one's children left out appended after it. Those
        a request wrote are added to `landed`, the children of the parent in `tree`.
        `made_at`: the client's count of pauses once the parent, a block of this call,
        was made.

        An answer lists the new blocks and, after a put not at the end, children
        of the parent that follow them: the new ones are those it lists that the
        parent did not hold (`self.there` at the top level; a block made by this
        call has no children before)."""
        there = self.there if top else set()
        if top:
            self.page = parent_id
        while blocks:
            request = body.next_request(blocks)
            listed = self._send(parent_id, _body(request.children, anchor), made_at)
            sent_at = self._client.pauses()
            ids = [block_id for block_id in listed if bare(block_id) not in there]
            self.written += request.blocks
            # Landed whatever its answer says of it.
            sent = [_as_sent(c) for c in request.children]
            landed += sent
            if len(ids) != len(request.children):
                # The request landed, but the answer does not say where: no anchor
                # for the next one, no parent for the children left out, and
                # not which blocks a revert is to trash.
                if top:
                    self.made_whole = False
                raise Failed("notion_error", f"the answer to an append listed {len(ids)} of "
                             f"{len(request.children)} new blocks; the rest is not written")
            if top and self.made is not None:
                self.made.extend(ids)
            there.update(bare(block_id) for block_id in ids)
            blocks = blocks[request.taken:]
            anchor = {"type": "after_block", "after_block": {"id": ids[-1]}}
            known: dict[tuple[int, ...], str] = {(i,): block_id for i, block_id in enumerate(ids)}
            for path, children in request.later:
                under = sent
                for i in path:
                    under = under[i]["children"]
                self.append(self._id_of(path, known, sent), children, None, under, top=False,
                            made_at=sent_at)

    def _send(self, parent_id: str, request: dict, made_at: int) -> list[str]:
        """One append. Once the client paused since the parent was made (`made_at`), the
        first time too, it is sent only where the parent is still in the body
        (`_in_body`)."""
        def look() -> None:
            if parent_id != self.page and self._client.pauses() != made_at:
                self._in_body(parent_id)

        try:
            with before_repeat(self._client, look, also=True):
                self._look_if_paused(look)
                self._going()
                answer = self._client.append_block_children(parent_id, request)
        except WriteUncertain as exc:
            raise Unknown(f"the answer to an append was lost ({exc.reason})") from None
        except (NotionHTTPError, RateLimited, NotionUnavailable, Stopped) as exc:
            raise failure(exc) from None
        return [b["id"] for b in answer.get("results") or []]

    def _look_if_paused(self, own: Callable[[], None] = lambda: None) -> None:
        """Before a request is sent the first time: the whole look declared, the place of
        the page with the rights there and what the write erases, where the client
        paused since the last one, whatever request it was for. `own`: the part of it
        for this request alone, due with no pause since too; one that pauses makes the
        whole look due."""
        try:
            self._client.look_if_paused()
            own()
            self._client.look_if_paused()
        except NotionUnavailable as exc:
            raise failure(exc) from None

    def _in_body(self, block_id: str) -> None:
        """BodyChanged unless the block, one this call made, is in the body of the page
        after the last pause: moved to another page, it would take its children where the
        profile may hold nothing. Links read on both sides of a pause are of no one moment:
        the look is taken anew then (`_look_if_paused`)."""
        def link(oid: str) -> dict[str, Any]:
            if oid not in self.links:
                self.links[oid] = read(self._client.get_block, oid)
            return self.links[oid]

        if self.links_at != self._client.pauses():
            self.links.clear()
            self.links_at = self._client.pauses()
        if not write_area.in_body(self.page, block_id, link):
            raise BodyChanged(f"block {block_id} is no longer in the body, where it was "
                              "written; nothing more is sent")

    def _id_of(self, path: tuple[int, ...], known: dict[tuple[int, ...], str],
               sent: list[dict[str, Any]]) -> str:
        """The id of the block made at `path`, by its parent's children. What is listed
        there must be the block of `sent`, the blocks of the request, at that place:
        BodyChanged for another, a page of its own say, put or moved there since, which
        would take the children for its own. Of two blocks sent alike, one in the place
        of the other is not told apart."""
        if path in known:
            return known[path]
        *above, at = path  # a block of the first level is known from the answer
        parent = self._id_of(tuple(above), known, sent)
        ours = sent
        for i in above:
            ours = ours[i]["children"]
        listed = read(partial(self._client.block_children, start_cursor=None), parent)
        # A block as listed comes without its children.
        known.update({(*above, j): child["id"]
                      for j, (mine, child) in enumerate(zip(ours, listed.get("results") or [],
                                                            strict=False))
                      if body.alike([{**mine, "children": []}], [{**child, "children": []}])})
        if path not in known:
            raise BodyChanged(f"the block written at place {at + 1} in block {parent} is not "
                              "listed there (another stands in its place, or none); nothing "
                              "more is sent")
        return known[path]
