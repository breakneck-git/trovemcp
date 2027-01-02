"""`append_body` and `replace_body`: markdown written into a page's body.

The body is read live first and its `body_version` checked against the one
the caller read: a body changed since is `version_conflict`. Then the
markdown, parsed to blocks (`trove.body.parsed`), goes into the page by
`PATCH /v1/blocks/{id}/children`: as many blocks as one request carries
(`trove.body.next_request`: ≤ 100 side by side, two levels of nesting under
the top one, ≤ 1000 in all, ≤ 500 KB), the next request anchored after the last block
the one before made. Children left out of a request go under their block once
its id is known: the answer names the blocks of the first level only,
the ones below are found by `GET /v1/blocks/{id}/children`, one request per
parent.

An `append_body` keeps that in its row after each request answered (`_keep_landed`), and a
`delete_blocks` the blocks it is to trash before its first DELETE (`"left"`): where the process
ends among the requests, or an answer is lost, the revert tells by them and by the body what
landed (`body_revert.Reverts.known`).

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
the block that was sent (`Writer._id_of`). After any pause of the client, on a write or
a read, and after an answer to a write lost, though it is then found to have landed
(`NotionClient.pauses`), what was read before it no longer holds: the next request of any
write here goes only once the place of the page, the blocks still to erase, as before a
request sent again, and a new block to be written under, which must still be in the body
(`Writer._in_body`), are looked at again, with no pause inside that look
(`Writer._look_if_paused`).

The body after an append or a replace is read, and its version is the
write's own only where that body is the one the write left, reckoned from the body
read before and the blocks known to have landed (`Writer.tree`), done (`finished`)
or failed part way (`ended`). An edit made in Notion before that
read is in no version of ours: `version_after` is `unknown`, the answer of a write
done holds no `body_version` and a `warning`, and the revert is refused. The forms
Notion itself gives an address or a text are no edit (`body.alike`); nor is, then,
such an edit by a person. So is the body after a `delete_blocks` that trashes the last
children of a block, and after the revert of a `delete_blocks`. What the blocks that
one brings back hold is not known: they must stand at the end of their parents, where
Notion brings them (`at_the_end`), the rest of the body is compared with the body read
before, and an edit in one of them is not seen.

`append_body` keeps in `after_json` the ids of the blocks it made at the top
level (`"made"`, in order). An answer to a put not at the end lists the blocks
that follow the new ones too: the new ones are those the body did not hold
before. When an answer lists another number of new blocks than were sent, the
call fails and `"made_whole"` is false: which blocks it made is not known. Its
revert (`body_revert.unappend`) sends `made` to the trash, their children with them, and
nothing else: read first at the version the append left, a body changed since
is `version_conflict`. A row failed with `made` not whole, or failed before
`made_whole` was kept, is not reverted (`PageReverts.revert`).

A `replace_body`, and a revert that writes the body before back, keep the ids of theirs under
another key (`"written_ids"`, `write_base.WRITTEN_IDS`), for the words of a refusal alone: their
revert does not go by it. Where the answer to a request of theirs did not say which blocks it
made, or never came, `"written_whole"` is false beside it.

`update_block` reads no body after either: its `version_after` is the version of the
body read before with the block Notion answered the PATCH with in its place, its
children those read before (`_updated`). An edit that answer shows leaves no version
(`_as_left`); one it does not show is in the body the next write or the revert reads,
which is then at another version: `version_conflict`, nothing erased.

A revert of these writes, and the rows of the reverts of a write before, which it
goes on from: `trove.sync.body_revert`.

A write that only sends blocks to the trash (the revert of an append, that of a
replace once the body before stands, `delete_blocks`) reads no body after: its
`version_after` is the version of the body read before without the blocks it trashed, done
or failed, which blocks those were known. With the outcome of a trash not known the body is
read after. So is it after a `delete_blocks` that trashes the last children
of a block: whether Notion then says the block has children is not known.
A write that has a way to leave blocks for a call again (the revert of an
append or a replace, `delete_blocks` and its revert) stops by the clock, that
of a replace only once the body before stands written: no request is
sent that would end, at its price, past `CALL_SECONDS_MAX` from the call's
arrival; the blocks from it on are `left`. Nor is one sent again (after a 429, or an
answer lost) where the look before the repeat and the request would end past it
(`Writer.repeat_in_time`). An `update_block`, of one request, is not sent where at the
pace of its read it would end past the wait for the answer
(`write_protocol.past_answer`). `replace_body` does not stop by the clock: stopped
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
where the blocks stood (`"siblings"`) and the block each parent held right before them
(`"stood_after"`, null for none), before the first DELETE: its revert needs the
level of those (`PageReverts.revert`), and tells by that block whether the end of the
parent is as the delete left it (`body_revert.Reverts.known`).
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from collections.abc import Callable, Container, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from functools import partial
from typing import Any, NamedTuple, TypeVar

from trove import body, db, write_protocol
from trove.api_limits import REQUEST_BYTES_MAX, too_long, wire
from trove.notion import (
    NotionClient,
    NotionHTTPError,
    NotionUnavailable,
    Stopped,
    WriteUncertain,
)
from trove.profiles import TRASH_LEVEL, trash_level
from trove.settings import bare
from trove.sync import body_read, write, write_area
from trove.sync.body_trashed import AS_READ, LATE_TRASH, Gone, as_read, parent_of
from trove.sync.pages import edited_since
from trove.sync.write_journal import (
    UNKNOWN,
    UNSENT,
    VERSION_UNKNOWN,
    CutByTrash,
    EarlierLevel,
    Failed,
    Journal,
    LookBroke,
    NotLanded,
    Unknown,
    as_failures,
    before_repeat,
    failure,
    found_changed,
    landed_then_failed,
    of_the_next,
    read,
    read_anew,
    read_behind,
    send_write,
)
from trove.tool_names import LIST_WRITES
from trove.version import canonical_json
from trove.write_base import (
    LINK_MAX,
    OTHER_FORM,
    WRITTEN_IDS,
    Refused,
    refusal,
    required_text,
)

_POSITIONS = ("start", "end")
_NOT_AS_LEFT = (
    "the write landed, but the body is not the one it left: someone edited it "
    f"meanwhile, or {OTHER_FORM}; read_body before writing again."
)
_NOT_UNDONE = " revert does not undo this write."

log = logging.getLogger("trove.sync.write")

T = TypeVar("T")


def append_body(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    request: dict, *, since: Came, parse: Callable[[str], body.Parsed],
) -> dict:
    """The markdown added to the body at `position`. `since`: the call from
    when its client's wait began; `parse`: the markdown's (`parsed_ahead`)."""
    return _write(conn, client, journal, page_id, request, replace=False, since=since,
                  parse=parse)


def replace_body(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    request: dict, *, admit: Callable[[str], None], since: Came,
    parse: Callable[[str], body.Parsed],
) -> dict:
    """The body made the markdown: appended at the end, then the blocks of the
    top level before it to the trash, at the level `admit` gives
    (`admit_trash`)."""
    return _write(conn, client, journal, page_id, request, replace=True, admit=admit,
                  since=since, parse=parse)


def update_block(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    block_id: str, request: dict, *, since: Came, parse: Callable[[str], body.Parsed],
    back_of: int | None = None,
) -> dict:
    """One block of the body, at any depth, made the markdown by
    `PATCH /v1/blocks/{id}`: its own content, of the same type, its children
    left alone. `block_id` is an id, as the API spells it. `back_of`: the write whose
    text before the markdown is, of a revert (`kept_before`)."""
    markdown = request.get("markdown")
    if not isinstance(markdown, str):
        raise Refused("invalid_value", "markdown must be the new content of the block, a text")
    expected = expected_version(request)
    journal.open("pending")
    writer = Writer(client, 1)
    writer.updated = block_id
    return guarded(conn, journal, page_id, writer, partial(
        _update_open, conn, client, journal, page_id, block_id, markdown, expected, writer,
        dry_run=request["dry_run"], since=since, back_of=back_of, parse=parse))


def block_by_hand(block_id: str, undone: int) -> str:
    """How the text of a block before the update_block `undone` is put back by hand: the one text
    of every refusal of its revert that leaves it to the caller."""
    return (f"read_body, then update_block block {block_id} with 'before' of write {undone} (tool "
            f"{LIST_WRITES}), any edit of it carried over into it; where the body holds that block "
            "no more, append_body that text where it stood, or, where that was inside another "
            "block, add it there by hand in Notion")


def _update_open(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    block_id: str, markdown: str, expected: str, writer: Writer, *, dry_run: bool,
    since: Came, back_of: int | None,
    parse: Callable[[str], body.Parsed],
) -> dict:
    way = None if back_of is None else block_by_hand(block_id, back_of)
    with or_by_hand(way):
        waited, live, pace = read_on(conn, client, journal, page_id, expected, since)
    writer.pace = pace
    target, parent = _target(live, page_id, block_id)
    _updatable(target)
    with nullcontext() if back_of is None else kept_before(back_of):
        sent, changed = _update_of(target, parent, markdown, parse)
        if (size := len(wire(sent))) > REQUEST_BYTES_MAX:
            raise too_long(f"block {target['id']} ({target['type']}) with that markdown", size,
                           block=True)
    # The block's markdown before is what its revert writes back: lossless (`_updatable`).
    journal.update(before_json=canonical_json(body.own(target)[0]),
                   after_json=canonical_json({"block_id": target["id"]}))
    within_one_call(live, None, 1, 0, "update_block", waited, pace=pace,
                     long=int(size > write_protocol.LONG_PATCH_BYTES))
    if dry_run:
        return warned(journal.dry_run(notion_request={
            "method": "PATCH", "path": f"/v1/blocks/{target['id']}", "body": sent}), changed)
    try:
        with or_by_hand(way), body_kept(conn, client, page_id, expected, writer, live,
                                        revert=journal.reverts is not None):
            now = writer.update(target, sent)
    except (Failed, Unknown) as exc:
        # One request: a failure of it left nothing written, and no version of the body.
        return ended(conn, client, journal, page_id, exc, writer, {"block_id": target["id"]},
                      told=isinstance(exc, Unknown), version=VERSION_UNKNOWN,
                      unwritten=not isinstance(exc, (Unknown, BodyChanged)))
    own = _as_left(now, target, sent, page_id if parent is None else parent["id"])
    after = finished(conn, client, journal, page_id, {"block_id": target["id"]},
                      _reckoned(_updated(live, now), writer) if own else VERSION_UNKNOWN,
                      own=own)
    return warned({"ok": True, "write_id": journal.id, **after}, changed)


def delete_blocks(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    block_ids: list[str], request: dict, *, admit: Callable[[str], None], since: Came,
) -> dict:
    """Blocks of the body, at any depth, to Notion's trash by
    `DELETE /v1/blocks/{id}`, their children with them, in order. `block_ids`
    are ids as the API spells them, none twice. `admit` refuses `forbidden` a
    level the call may not have on the page."""
    expected = expected_version(request)
    journal.open_unsent()
    writer = Writer(client, 0)
    writer.unsent = journal
    writer.mode = "delete"
    writer.late = since.late
    writer.until = since.at + write_protocol.CALL_SECONDS_MAX
    return guarded(conn, journal, page_id, writer, partial(
        _delete_open, conn, client, journal, page_id, block_ids, expected, writer,
        admit=admit, dry_run=request["dry_run"], since=since))


def _delete_open(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    block_ids: list[str], expected: str, writer: Writer, *, admit: Callable[[str], None],
    dry_run: bool, since: Came,
) -> dict:
    waited, live, _pace = read_on(conn, client, journal, page_id, expected, since)
    targets, parents = [], []
    for block_id in block_ids:
        found = _target(live, page_id, block_id)
        targets.append(found[0])
        parents.append(found[1])
    for outer in targets:
        for inner in targets:
            if inner is not outer and found_block(outer.get("children") or [], inner["id"], None):
                raise Refused("invalid_value", f"block {inner['id']} is inside block "
                              f"{outer['id']}, which goes to the trash with its children: "
                              "name only the outer one")
    above = admit_trash(targets, live, admit, journal, client)
    writer.own = sorted(body_read.own_content(targets))
    writer.old = [t["id"] for t in targets]
    gone = set(map(bare, writer.old))
    # The children of the parent of each block as they stand, from the first
    # of them to trash on: Notion brings a block out of the trash to the end of
    # its parent, so a revert holds only for blocks that stood there.
    writer.siblings = {}
    writer.stood_after = {}
    for parent in parents:
        ids = [c["id"] for c in (live if parent is None else parent["children"])]
        first = next(n for n, c in enumerate(ids) if bare(c) in gone)
        parent_id = page_id if parent is None else parent["id"]
        writer.siblings[parent_id] = ids[first:]
        writer.stood_after[parent_id] = ids[first - 1] if first else None
    back = revertible(writer.old, writer.siblings)
    # The reads of the children its revert brings back with each block.
    writer.reads = {t["id"]: body_read.reads(t.get("children") or [])[0] - 1
                    for t in targets if body_read.holds_body(t)}
    # A block left with no children may read otherwise, and so may a copy of a synced block
    # left without its original: the body after is read.
    orphans = _orphans(live, gone)
    otherwise = orphans or any(
        parent is not None and all(bare(c["id"]) in gone for c in parent.get("children") or [])
        for parent in parents)
    kept = None if otherwise else live
    reread = pruned(live, gone) if otherwise else None
    # Before what this call waited is weighed: made again with no wait, a delete whose revert
    # does not fit is refused too. One that does not fit itself says so, and not this.
    if back and fits_one_call(live, reread, 0, len(writer.old), waited.again + above.again):
        _undone_in_one_call(live, writer, waited.again + above.again - above.look)
    within_one_call(live, reread, 0, len(writer.old), "delete_blocks", waited, above=above,
                     instead=partial(_without_orphans, live, gone) if orphans else None)
    if dry_run:
        return journal.dry_run(trash=len(writer.old), revertible=back)
    journal.update(after_json=canonical_json({"left": writer.old, **writer.kept()}))
    try:
        with body_kept(conn, client, page_id, expected, writer, live):
            writer.trash_old()
    except (Failed, Unknown) as exc:
        return ended(conn, client, journal, page_id, exc, writer, writer.progress(),
                      told=writer.sent or isinstance(exc, Unknown),
                      version=_reckoned(kept, writer, exc),
                      left=_without_trashed(live, writer))
    after = finished(conn, client, journal, page_id, writer.progress(),
                      _reckoned(kept, writer), left=_without_trashed(live, writer))
    # A revert has nothing to find the body at where its version is not known.
    return {"ok": True, "write_id": journal.id, "trashed": writer.trashed,
            "left": writer.old[writer.trashed:], **after,
            "revertible": after["body_version"] is not None
            and revertible(writer.old[:writer.trashed], writer.siblings)}


# The blocks one call of the revert of a delete_blocks is to have the time to bring back, for
# the revert to be made at all: the others are left for a revert again.
BACK_AT_LEAST = 1


def _undone_in_one_call(live: list[dict[str, Any]], writer: Writer, again: float) -> None:
    """`body_too_large` where the delete of `writer.old` would fit in one call and its revert
    would not: a block out of the trash takes longer than into it. The revert is reckoned as it
    reckons itself (`body_revert.undelete`), at the body with all the blocks there but the last:
    so it is where the delete stops after one, and so the last call finds it of a revert that
    goes in parts. `again`: what the revert spends before it reads the body."""
    at = {bare(c): n for stood in writer.siblings.values() for n, c in enumerate(stood)}
    last = max(writer.old, key=lambda block_id: at[bare(block_id)])
    if fits_one_call(pruned(live, {bare(last)}), None, BACK_AT_LEAST, 0, again,
                     more=BACK_AT_LEAST):
        return
    raise Refused("body_too_large", "this delete_blocks fits in one call, and its revert would "
                  "not: that is to read the body and bring a block back in the "
                  f"{write_protocol.CALL_SECONDS_MAX:.0f} s one call has. Fewer blocks would not "
                  "help, for the size of the body decides: delete them in Notion; nothing was "
                  "written")


# What a block that is a page or a database of its own is called, and the tool
# that trashes one.
TRASHED_AS = {"child_page": ("a page", "trash_page"),
              "child_database": ("a database", "trash_database")}


# The requests a write of a body makes to look at the page once more right before the first that
# writes, whatever it read since (`Places.held`).
LAST_LOOK = 1


def look_due(client: NotionClient, began: Came) -> float:
    """What the look at the place of the page takes at its price that `admit`, asked for a level
    since `began`, made due (`Places.held`): the page before and after those above it, each of
    them once. 0 where it read none."""
    climbed = client.asked() - began.asked
    return write_protocol.call_seconds(2 + climbed) if climbed else 0.0


def admit_trash(targets: list[dict[str, Any]], live: list[dict[str, Any]],
                admit: Callable[[str], None], journal: Journal, client: NotionClient) -> Spent:
    """The level the trash of `targets`, blocks of the body `live`, needs for the pages and
    databases that go with them, asked of `admit`; its refusal names the block that needs it,
    that of another level (`EarlierLevel`) that level.
    What it took: `admit` may read the parents of the page. The body was read before those: a
    look at it and at the page is due then (`Places.held`), at its price here too.
    That some go is kept in `journal` (`carries_pages`)."""
    own = body_read.own_content(targets)
    if not own:
        return Spent()
    journal.carries_pages = True
    began = Came.now(client)
    level = trash_level(own)
    try:
        admit(level)
    except EarlierLevel:
        raise
    except Refused as exc:
        target, kind = next((t, k) for t in targets for k in body_read.own_content([t])
                            if TRASH_LEVEL[k] == level)
        what, tool = TRASHED_AS[kind]
        raise Refused(exc.code, f"block {target['id']} "
                      f"{'is' if target['type'] == kind else 'holds'} {what}: to send it to the "
                      f"trash takes level {level}, as {tool} does; {exc.message}; nothing was "
                      "written: call by a profile that holds the level") from None
    spent = began.spent(client)
    if not (place := look_due(client, began)):
        return spent
    again = write_protocol.call_seconds(body_read.reads(live)[0])
    look = place + again
    return spent + Spent(look, look, look, look=again)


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


def under_of(siblings: dict[str, list[str]]) -> dict[str, str]:
    """The parent each block a delete keeps the place of stood in, by its bare id."""
    return {bare(c): parent_id for parent_id, stood in siblings.items() for c in stood}


def gone_from_elsewhere(block: Mapping[str, Any], parent_id: str) -> str | None:
    """What is said of a `block` in the trash that went there from another place than
    `parent_id`, where it stood: moved there before; None: from that one."""
    return None if bare(parent_of(block)[1]) == bare(parent_id) else (
        f"block {block['id']} went to the trash from another place")


def by_parent(back: list[str], siblings: dict[str, list[str]]) -> dict[str, list[str]]:
    """The blocks `back` out of the trash under the parent each stood in (`siblings`),
    in their order; no parent with none."""
    under = {parent_id: [block_id for block_id in back
                         if bare(block_id) in set(map(bare, children))]
             for parent_id, children in siblings.items()}
    return {parent_id: ours for parent_id, ours in under.items() if ours}


def at_the_end(live: list[dict[str, Any]], page_id: str, back: dict[str, list[str]]) -> bool:
    """Whether the blocks `back` (`by_parent`) stand in the body `live` where Notion
    brings a block out of the trash, in that order: the last of their parent. Anywhere
    else someone moved them. A parent with none of them given is to hold no block."""
    for parent_id, ours in back.items():
        held = found_block(live, parent_id, None)
        under = live if bare(parent_id) == bare(page_id) else (
            held[0].get("children") or [] if held is not None else [])
        if [bare(c["id"]) for c in (under[-len(ours):] if ours else under)] \
                != [bare(b) for b in ours]:
            return False
    return True


def _updated(live: list[dict[str, Any]], now: dict[str, Any]) -> list[dict[str, Any]]:
    """The body `live` with the block `now`, as Notion gives it by its id, in its place,
    its children those of `live`: wherever it is listed, in a copy of a synced block too."""
    return [{**(now if bare(b["id"]) == bare(now["id"]) else b),
             "children": _updated(b.get("children") or [], now)} for b in live]


def _as_left(now: dict[str, Any], target: dict[str, Any], sent: dict[str, Any],
             parent_id: str) -> bool:
    """Whether the block `now`, as Notion answered the update of `target` with `sent`, is
    as that left it: what was sent and nothing else of it changed (`body.holds`), where
    it stood, under `parent_id`, with children or without as before. Else someone's edit
    is in it."""
    under = now.get("parent") or {}
    return (bare(str(now.get("id") or "")) == bare(target["id"]) and not now.get("in_trash")
            and bare(str(under.get(under.get("type") or "") or "")) == bare(parent_id)
            and bool(now.get("has_children")) == bool(target.get("has_children"))
            and body.holds({**now, "children": target.get("children") or []},
                           _with(target, sent)))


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


def as_sent(api: dict[str, Any]) -> dict[str, Any]:
    """A block of a request as one of a tree: its children beside its content, not in it."""
    kind = api["type"]
    content = dict(api[kind])
    children = content.pop("children", [])
    return {**api, kind: content, "children": [as_sent(c) for c in children]}


def pruned(blocks: list[dict[str, Any]], gone: set[str]) -> list[dict[str, Any]]:
    """The tree without the blocks of `gone` (bare ids), at any depth, as Notion gives it
    then: a copy of a synced block whose original went with them lists nothing."""
    lost = set(_originals(blocks, gone))

    def left(level: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{**b, "children": [] if _copy_of(b, lost) else left(b.get("children") or [])}
                for b in level if bare(b["id"]) not in gone]

    return left(blocks)


def _originals(blocks: list[dict[str, Any]], gone: set[str], *,
               inside: bool = False) -> Iterator[str]:
    """The bare ids of the originals of synced blocks among the blocks of `gone` and in
    them; `inside`: `blocks` are in one. What is in a copy lives elsewhere and stays."""
    for b in blocks:
        if body_read.is_copy(b):
            continue
        goes = inside or bare(b["id"]) in gone
        if goes and b.get("type") == "synced_block":
            yield bare(b["id"])
        yield from _originals(b.get("children") or [], gone, inside=goes)


def _copy_of(block: dict[str, Any], originals: set[str]) -> bool:
    """Whether the block is a copy of one of `originals` (bare ids)."""
    source = body_read.original_of(block) if body_read.is_copy(block) else None
    return source is not None and bare(source) in originals


def _orphans(blocks: list[dict[str, Any]], gone: set[str]) -> bool:
    """Whether a copy of a synced block stays in the tree whose original goes with the
    blocks of `gone` (bare ids)."""
    lost = set(_originals(blocks, gone))

    def held(level: list[dict[str, Any]]) -> bool:
        return any(_copy_of(b, lost) or held(b.get("children") or [])
                   for b in level if bare(b["id"]) not in gone)

    return bool(lost) and held(blocks)


def _tops(level: list[dict[str, Any]], ids: set[str]) -> Iterator[dict[str, Any]]:
    """The blocks of `ids` (bare) that are in no other of them, nor in a copy."""
    for b in level:
        if bare(b["id"]) in ids:
            yield b
        elif not body_read.is_copy(b):
            yield from _tops(b.get("children") or [], ids)


def _with_none_left(live: list[dict[str, Any]], gone: set[str]) -> list[dict[str, Any]] | None:
    """The blocks to delete for those of `gone` (bare ids) to go and the body after not to be
    read: with each original its copies, and a block nothing would be left in, in place of what
    is in it. None where a copy stands in a copy of another block, and is not deleted here."""
    gone = set(gone)

    def more(level: list[dict[str, Any]], lost: set[str]) -> Iterator[str]:
        for b in level:
            children = b.get("children") or []
            if bare(b["id"]) in gone:
                continue
            if body_read.is_copy(b):
                if _copy_of(b, lost):
                    yield bare(b["id"])
            elif children and all(bare(c["id"]) in gone for c in children):
                yield bare(b["id"])
            else:
                yield from more(children, lost)

    while found := set(more(live, set(_originals(live, gone)))):
        gone |= found
    return None if _orphans(live, gone) else list(_tops(live, gone))


def _without_orphans(live: list[dict[str, Any]], gone: set[str], again: float) -> str:
    """What to delete besides the blocks of `gone` (bare ids), originals of synced blocks among
    them, for one call to have the time, `again` seconds spent before (`fits_one_call`): their
    copies in the same call, or, with no time for all of it, in one before. Empty where neither
    goes."""
    def goes(live: list[dict[str, Any]], blocks: list[dict[str, Any]]) -> bool:
        return fits_one_call(live, None, 0, len(blocks), again)

    def said(blocks: list[dict[str, Any]]) -> str:
        copies = [b["id"] for b in blocks if body_read.is_copy(b)]
        return ", and ".join([
            *([f"the copies on the page ({', '.join(copies)})"] if copies else []),
            *(f"block {b['id']} in place of all that is in it (any text of its own goes too)"
              for b in blocks if not body_read.is_copy(b))])

    together = _with_none_left(live, gone)
    if together is None:
        return ""
    more = [b for b in together if bare(b["id"]) not in gone]
    if goes(live, together):
        if all(body_read.is_copy(b) or bare(b["id"]) in gone for b in together):
            return f"delete {said(more)} in the same call or before it"
        return f"in the same call delete {said(more)}"
    # All but the blocks asked for, or that go in place of them.
    first = _with_none_left(live, {bare(b["id"]) for b in together if not _anywhere([b], gone)})
    if not first or not goes(live, first):
        return ""
    rest = pruned(live, {bare(b["id"]) for b in first})
    then = _with_none_left(rest, gone)
    if then is None or not goes(rest, then):
        return ""
    after = said([b for b in then if bare(b["id"]) not in gone])
    # Asked for, and gone by then: this call made again is refused for them.
    asked = [b["id"] for b in _tops(first, gone)]
    return (f"delete {said(first)} before it, in a call of their own"
            + (f", and leave {', '.join(asked)} out of this one" if asked else "")
            + (f"; then {after}" if after else ""))


def _without_trashed(live: list[dict[str, Any]], writer: Writer, *,
                     more: int = 0) -> list[dict[str, Any]]:
    """The body `live` without the blocks the write trashed (and the `more` after them)."""
    return pruned(live, set(map(bare, writer.old[:writer.trashed + more])))


def found_block(blocks: list[dict[str, Any]], block_id: str,
           parent: dict[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
    """The block of `block_id` in the tree, at any depth, and the block it is
    under (None at the top level). Not inside a copy of a synced block: what is
    there lives on another page (`body_read.is_copy`)."""
    for b in blocks:
        if bare(b["id"]) == bare(block_id):
            return b, parent
        if body_read.is_copy(b):
            continue
        below = found_block(b.get("children") or [], block_id, b)
        if below is not None:
            return below
    return None


def copy_holding(blocks: list[dict[str, Any]], block_id: str) -> dict[str, Any] | None:
    """The copy of a synced block in the tree that `block_id` is inside, at any
    depth; None when it is in none."""
    for b in blocks:
        children = b.get("children") or []
        if body_read.is_copy(b) and _anywhere(children, {bare(block_id)}):
            return b
        held = copy_holding(children, block_id)
        if held is not None:
            return held
    return None


def _anywhere(blocks: list[dict[str, Any]], ids: set[str]) -> bool:
    """Whether one of `ids` (bare) is in the tree, at any depth, in a copy too."""
    return any(bare(b["id"]) in ids or _anywhere(b.get("children") or [], ids) for b in blocks)


def inside_copy(copy: dict[str, Any], block_id: str) -> Refused:
    """The refusal of a write to `block_id`, inside `copy` of a synced block: it
    lives on the page of the original."""
    source = body_read.original_of(copy)
    of = f"synced block {source}" if source else "a synced block"
    where = f"{source}'s page" if source else "the page of the original"
    return Refused("invalid_value", f"block {block_id} is inside copy {copy['id']} of {of}, "
                   f"it lives on {where}: write it there")


def _target(live: list[dict[str, Any]], page_id: str,
            block_id: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The block of `block_id` in the body `live` and the block it is under, or
    Refused `invalid_value`: inside a copy of a synced block, or not there."""
    found = found_block(live, block_id, None)
    if found is None:
        copy = copy_holding(live, block_id)
        if copy is not None:
            raise inside_copy(copy, block_id)
        raise Refused("invalid_value", f"block {block_id} is not a block of the body of "
                      f"page {page_id}: read_body with_ids names them")
    return found


# The blocks update_block writes: those markdown carries as themselves, but the rule.
_UPDATED = body.SUBSET - {"divider"}


def _updatable(target: dict[str, Any]) -> None:
    """Refused for a block no markdown is written to: of a type update_block does
    not write, or one markdown does not carry all of (a revert could not put it
    back)."""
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
                      "(a colour, underline, a mention, an equation, a caption of code, "
                      "code in a language Notion's API does not take, a link of file:, "
                      f"javascript:, vbscript: or data: or longer than {LINK_MAX} "
                      "signs, more text in one block than one "
                      "write carries): "
                      "update_block would take it away; edit it in Notion")


def _update_of(target: dict[str, Any], parent: dict[str, Any] | None, markdown: str,
               parse: Callable[[str], body.Parsed]) -> tuple[dict[str, Any], tuple[str, ...]]:
    """The body of the PATCH that makes `target` the markdown, and what of it that
    changes (`warned`), but the number of an item: its place in the list is what
    gives it one, not the markdown. Or Refused: markdown that is not one block of the
    block's type without children."""
    kind, block_id = target["type"], target["id"]
    if kind == "table_row":
        width = ((parent or {}).get("table") or {}).get("table_width") \
            or len((target.get("table_row") or {}).get("cells") or [])
        cells, cut = body.row(markdown, width)
        return {"table_row": {"cells": cells}}, cut
    made = parse(markdown)
    blocks = made.blocks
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
    return {kind: new[kind]}, made.of_text


# The changes to a markdown one answer names, each by its line; more are counted.
_CHANGES_NAMED = 10


def named(changed: Sequence[str]) -> str:
    """What is said of `changed`: the first of them, and how many more."""
    said = "; ".join(changed[:_CHANGES_NAMED])
    if len(changed) > _CHANGES_NAMED:
        said += f"; and {len(changed) - _CHANGES_NAMED} more such changes"
    return said


def warned(answer: dict, changed: Sequence[str]) -> dict:
    """The answer of a write done, or of its dry run, that says in its `warning`
    what the write `changed` in what was given (`body.Parsed`, `write_base.left_out`), after
    what the warning says already. A refusal stays as it is."""
    return and_warned(answer, named(changed)) if changed and answer.get("ok") else answer


def and_warned(answer: dict, said: str) -> dict:
    """`answer` with `said` in its `warning`, after what the warning says already."""
    if before := answer.get("warning"):
        said = f"{before}{'' if before.endswith('.') else ';'} {said}"
    return {**answer, "warning": said}


def gone_told(answer: dict, said: str | None) -> dict:
    """`answer` with what it says of blocks that went to the trash with an edit (`Gone.words`):
    in its `warning`, or in the text of a refusal, after the rest."""
    if said is None:
        return answer
    return and_warned(answer, said) if answer.get("ok") else {
        **answer, "error": f"{answer['error']}; {said}"}


def _write(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    request: dict, *, replace: bool, admit: Callable[[str], None] | None = None,
    since: Came, parse: Callable[[str], body.Parsed],
) -> dict:
    """The call, its row opened here and closed by any way out."""
    made, position, expected = asked_of(request, replace=replace, parse=parse)
    blocks = made.blocks
    with nullcontext() if replace else or_else(partial(_fewer, blocks)):
        of = sized(blocks, "replace_body" if replace else "append_body")
    writer = Writer(client, of)
    if replace:
        journal.open("pending")
    else:
        journal.open_unsent()
        writer.unsent = journal
        writer.made = []
    writer.gone = since.gone
    return gone_told(guarded(conn, journal, page_id, writer, partial(
        _after_open, conn, client, journal, page_id, request, made, position, expected,
        writer, replace=replace, admit=admit, since=since)), since.gone.words())


def sized(blocks: list[dict[str, Any]], op: str, what: str = "the markdown") -> int:
    """The blocks the markdown makes (`what` it is, for `op`); Refused when one
    call does not write as many."""
    of = body.size(blocks)
    if of > body.REQUEST_BLOCKS_MAX:
        raise Refused("body_too_large", f"{what} makes {of} blocks; {op} "
                      f"writes at most {body.REQUEST_BLOCKS_MAX} in one call")
    return of


# Where one call does not read the body, no write of it follows, by hand either.
FROM_HISTORY = "put the body back by hand from the page history in Notion"


class NoText(Refused):
    """The body to write is no text: that of a revert is lost (`write_journal.lost_before`)."""


# What `append_body` says where it writes no piece more, and what the way by
# hand that goes through it (`body_revert.Reverts.by_hand`) says of that end: the one wording.
REFUSES_ANY = "append_body refuses even the smallest piece"

# What an `append_body` refused `body_too_large` says is next, whichever of its
# limits refused it (`_fewer`, `_less`): less, while a piece goes, and then no
# piece at all. A piece is blocks of the top level, each whole with what is
# under it.
_APPEND_LESS = "append less in one call, a smaller piece of it"
_NO_PIECE = (f"{REFUSES_ANY} of this markdown, one block of the top level with all under "
             "it: add it to the body by hand in Notion")


def _fewer(blocks: list[dict[str, Any]]) -> str:
    """What to do next where `blocks` are more than one call of `append_body`
    writes (`sized`): less in one call, where one block of the top level with
    all under it is no more than that. The body is not read for it: whether
    that piece fits the call is said when it is appended (`_less`)."""
    if any(body.size([block]) <= body.REQUEST_BLOCKS_MAX for block in blocks):
        return f"{_APPEND_LESS} makes no more than that"
    return _NO_PIECE


def elsewhere(kind: str, parent_id: str) -> str:
    """The place of a block of a delete that stands out of the trash where it did not before
    (`parent_of`)."""
    place = {"page_id": "on page", "block_id": "under block"}.get(kind, f"in {kind}")
    return f"{place} {parent_id}, where someone moved it, not where it stood"


def to_move_back(write_id: int | None, *, more: bool, trash: bool = False) -> str:
    """What to do with such a block. The revert again of delete `write_id` looks for it where
    it stood, before the blocks it is still to bring back, if any (`more`). `trash`: it is to
    find it in the trash there, for it goes on from the body without the block, or is to bring
    back another that stood before it."""
    if more:
        return ("move it back in Notion to where it stood, "
                + ("trash it there, " if trash else "") + "and then revert write "
                f"{write_id} again for the blocks left")
    return "move it back in Notion, or trash it there; read_body before writing again"


def _less(live: list[dict[str, Any]], blocks: list[dict[str, Any]], waited: Spent) -> str:
    """What to do next where the append of `blocks` to the body `live` is
    `body_too_large`: less in one call, while a smaller piece of them still
    goes. A piece is blocks of the top level, each whole with what is under it,
    so the smallest is one of them alone, weighed by all its requests: its
    appends, the reads that find the blocks to write under, and the two reads
    of the body in a call, the body after one `read_body` reads, with what of `waited` a
    call made again spends before them (`Spent.again`), but for the parse of the markdown
    where a piece is less than all of it: its own is not known. Where none of
    them goes so (`blocks` being one alone, it is the append refused), nothing of them
    goes by `append_body`, and it says so in the words the way by hand names that end by
    (`body_revert.Reverts.by_hand`)."""
    before = waited.reads if len(blocks) > 1 else waited.again
    # Blocks that take the same requests go or do not go together: one is asked.
    asked: set[tuple[tuple[int, int], Appends]] = set()
    for block in blocks:
        try:
            sent = appends([block])
        except Refused:  # More bytes than a request carries: this one does not go at all.
            continue
        takes = (body_read.reads([block]), sent)
        if takes in asked:
            continue
        asked.add(takes)
        if fits_one_call(live, [*live, block], sent.patches, 0, before,
                         more=sent.finds, long=sent.long):
            return f"{_APPEND_LESS} still fits"
    # Markdown that makes no block is no piece: the two reads alone are too many.
    return _NO_PIECE


# What a refusal says to do instead: a text, or what gives it, asked for only once the refusal
# is to say it (`body_revert.Reverts.by_hand` reads the journal for it).
Way = str | Callable[[], str]


def _told(way: Way) -> str:
    return way if isinstance(way, str) else way()


@contextmanager
def or_else(way: Way) -> Iterator[None]:
    """A `body_too_large` raised inside says after its reason the `way` to what
    the call does not do: one call holding no more is no end of the road."""
    try:
        yield
    except Refused as exc:
        if exc.code != "body_too_large":
            raise
        raise type(exc)(exc.code, f"{exc.message}: {_told(way)}") from None


@contextmanager
def or_by_hand(way: Way | None) -> Iterator[None]:
    """A body edited since the write, met by the read inside, says after its reason the `way`
    by hand that keeps the edit (None: there is none to say here), but where it says one of
    its own (`BodyChanged.beside`)."""
    try:
        yield
    except BodyChanged as exc:
        if (told := exc.beside(way)) is None:
            raise
        raise BodyChanged(f"{exc.message}: {told}", live=exc.live) from None


@contextmanager
def kept_before(write_id: int) -> Iterator[None]:
    """A refusal raised inside, of the text before that a revert was to write back,
    says after its reason where that text is: in the row of `write_id`. Only what
    reads that text goes inside: any other refusal is not of it."""
    try:
        yield
    except Refused as exc:
        raise type(exc)(exc.code, f"{exc.message}; the text before is in 'before' of write "
                        f"{write_id} (tool {LIST_WRITES}): put it back by hand, with that "
                        "changed, or in Notion") from None


def guarded(conn: sqlite3.Connection, journal: Journal, page_id: str, writer: Writer,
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
        raise  # `WriteService._journaled` ends the row by its code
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


def _failed_row(journal: Journal, writer: Writer, exc: BaseException) -> None:
    """Nothing leaves the row pending: what was written is said."""
    if journal.pending():
        journal.fail(exc, sent=writer.sent, after_json=canonical_json(writer.progress()))


def _after_open(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    request: dict, made: body.Parsed, position: Any, expected: str,
    writer: Writer, *, replace: bool, admit: Callable[[str], None] | None, since: Came,
) -> dict:
    # A body one call does not read takes no piece by append_body, however small.
    with nullcontext() if replace else or_else(_NO_PIECE):
        waited, live, pace = read_on(
            conn, client, journal, page_id, expected, since,
            erased_by=("replace_body", "append_body") if replace else None)
    answer = after_read(conn, client, journal, page_id, request, made.blocks, position,
                        expected, writer, live, replace=replace, admit=admit, waited=waited,
                        pace=pace)
    if replace:
        return warned(answer, made.changed)
    at = len(live) if position == "end" else 0 if position == "start" else 1 + next(
        n for n, b in enumerate(live) if bare(b["id"]) == bare(position["after_block"]))
    before, after = live[:at], live[at:]
    # After an item of the number 0 it is numbered from 1, as it says.
    goes_on = () if made.goes_on is None or _counted(before) in (None, 0) else (made.goes_on,)
    below = after[:1]
    renumbers = () if _counted(below) is None or _counted([*before, *below]) == _counted(
        [*before, *made.blocks, *below]) else (_RENUMBERS,)
    return warned(answer, (*goes_on, *made.changed, *renumbers))


# What is said of a numbered list of the page that what is appended is put before, or into.
_RENUMBERS = ("the numbers of the page's own list right after what is written change: it counts "
              "on from the numbered items before it, or begins anew where another block stands "
              "there")


def _counted(blocks: list[dict[str, Any]]) -> int | None:
    """The number of the last of `blocks` where it is an item of a numbered list, by which
    the next goes on; None where it is another block, or there is none."""
    number = None
    for block in blocks:
        if block["type"] != "numbered_list_item":
            number = None
        elif number is None:
            number = body.number_of(block)[0]
        else:
            number += 1
    return number


def after_read(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    request: dict, blocks: list[dict[str, Any]], position: Any, expected: str,
    writer: Writer, live: list[dict[str, Any]], *, replace: bool,
    admit: Callable[[str], None] | None, waited: Spent, pace: Pace,
    way: Way | None = None,
) -> dict:
    """The write of `blocks` to the body `live`, read at `expected` (`read_on`).
    `waited`: how long after the call came that read began; `pace`: how it went.
    `way`: what a refusal `body_too_large` says is next; None, that of an append
    (`_less`)."""
    above = Spent()
    if admit is not None:
        # No body read_before lets through holds one (it is not lossless): the level
        # of a trash is asked for wherever blocks go to it all the same.
        above = admit_trash(live, live, admit, journal, client)
    # A body read_body cannot read after is one no write can follow: its
    # requests are counted with those of the whole call.
    with nullcontext() if replace else or_else(way or partial(
            _less, live, blocks, waited)):
        sent = appends(blocks)
        within_one_call(live, blocks if replace else [*live, *blocks], sent.patches,
                         len(live) if replace else 0, "replace" if replace else "append",
                         waited, more=sent.finds, long=sent.long, above=above, pace=pace)
    anchor = _anchor(position, live)
    writer.there = {bare(b["id"]) for b in live}
    if replace:
        writer.old = [b["id"] for b in live]
        writer.take(live, journal)
    if request["dry_run"]:
        first = body.next_request(blocks)
        return journal.dry_run(blocks=writer.of, **({"trash": len(writer.old)} if replace else {}),
                               notion_request={"method": "PATCH",
                                               "path": f"/v1/blocks/{page_id}/children",
                                               "body": _body(first.children, anchor)})
    if not replace:
        def left(_more: int = 0) -> list[dict[str, Any]]:
            return _placed(live, writer.tree, anchor)

        if journal.reverts is None:
            writer.keep = lambda: _keep_landed(journal, writer, left())
        return carried_out(conn, client, journal, page_id, blocks, anchor, writer, left=left)
    with body_kept(conn, client, page_id, expected, writer, live):
        return carried_out(conn, client, journal, page_id, blocks, anchor, writer,
                            left=lambda more=0: [*_without_trashed(live, writer, more=more),
                                                 *writer.tree],
                            trashes=True)


def _keep_landed(journal: Journal, writer: Writer, left: list[dict[str, Any]]) -> None:
    """What of an append landed, in its row while it goes on, with what tells the body it
    `left` so far: its revert goes by them where the process ends before the row does
    (`body_revert.Reverts.known`). A database busy or locked is logged, not raised: the row
    then tells less, and the append goes on."""
    try:
        journal.update(after_json=canonical_json(
            {**writer.progress(), LEFT_AS: body.kept_as(left)}))
    except sqlite3.OperationalError:
        log.exception("body write %s: what of it landed could not be kept", journal.id)


# The seconds a refusal names, to a tenth: fewer are none.
_TOLD_S = 0.05


@dataclass(frozen=True)
class Spent:
    """What a call spent before the requests that read and write the body: `seconds`, all of
    it; `own`, that of its own requests, which a call made again sends too: neither the wait
    for its turn nor a request sent again; `price`, what those take at their prices, and
    `look` of it the read of the body of the page once more (`admit_trash`); `parsed`, the
    parse of its markdown; `closing`, what a call made again does not ask (`Came.once`);
    `paused`, what a look that a wait alone asked for took at the least: it is in `seconds`,
    and in neither `own` nor `price`, for a call made again does without it."""

    seconds: float = 0.0
    own: float = 0.0
    price: float = 0.0
    look: float = 0.0
    parsed: float = 0.0
    closing: float = 0.0
    paused: float = 0.0

    def __add__(self, more: Spent) -> Spent:
        return Spent(self.seconds + more.seconds, self.own + more.own, self.price + more.price,
                     self.look + more.look, self.parsed + more.parsed,
                     self.closing + more.closing, self.paused + more.paused)

    @property
    def reads(self) -> float:
        """What the requests of a call made again take, at the least."""
        return min(self.own, self.price)

    @property
    def again(self) -> float:
        """What a call made again, with no wait before it, spends so at the least."""
        return self.reads + self.parsed

    def went(self) -> str:
        """What `seconds` went on, or may have, for the words of a refusal."""
        left = " and of what a write before it left" \
            if self.closing >= _TOLD_S else ""
        parse = ", the parse of the markdown" if self.parsed >= _TOLD_S else ""
        return f"its turn{parse} and the reads of where the page is{left}"

    def what(self) -> str:
        """What a call made again does in that time, for the words of a refusal."""
        said = "read where the page is"
        if self.price > write_protocol.GET_COST_S:
            said += ", the pages above it with it"
        if self.look:
            said += ", and the page and its body again after them"
        return said + (", and to parse the markdown" if self.parsed >= _TOLD_S else "")


def _usual(client: NotionClient, gets: int) -> float:
    """What so many reads take at their price, or at `[sync] rps` where that is longer."""
    return max(write_protocol.call_seconds(gets), gets * client.interval_s)


@dataclass
class Came:
    """A call at the moment its turn came, or a part of it as it began (`now`)."""

    at: float  # when the client's wait began (`time.monotonic`)
    turn: float
    asked: int  # `NotionClient.asked`
    lost_s: float  # `NotionClient.lost_s`
    anew_s: float  # `NotionClient.anew_s`
    parsed: float = 0.0  # the seconds the parse of its markdown took, before its turn
    closing: float = 0.0  # the seconds of `once`
    # The body read to tell what a write before left (`reads`), and the blocks read by their
    # ids to tell it.
    found: Found | None = None
    looked: dict[str, dict[str, Any]] = field(default_factory=dict)
    looking: float = 0.0  # the seconds those blocks took to read
    # The blocks this call found in the trash by a request whose outcome was not known.
    gone: Gone = field(default_factory=Gone)
    # The blocks of a delete_blocks of which its revert has said all: one it leaves where it
    # stands, and those it leaves for the next call, which will (`body_revert.may_come_yet`).
    told: list[str] = field(default_factory=list)
    # The blocks of a delete_blocks a trash of which may land yet (`Writer.late`).
    late: list[str] = field(default_factory=list)
    # The reads a write takes again once it landed (`reading`): their price, and how many
    # times it they took.
    after: float = 0.0
    slowed: float = 1.0

    def too_late(self, client: NotionClient, pause_s: float, look: bool) -> bool:
        """`write_protocol.too_late` of this call, a write sent after `pause_s` more seconds;
        with `look`, once the page and its lists are read again."""
        lost = self.turn - self.at - self.parsed + client.lost_s() - self.lost_s \
            + client.anew_s() - self.anew_s
        return write_protocol.too_late(
            time.monotonic() - self.at + pause_s, lost + pause_s,
            _usual(client, client.asked() - self.asked) + self.parsed,
            self.after, self.slowed, self.after if look else 0.0)

    @contextmanager
    def reading(self, client: NotionClient) -> Iterator[None]:
        """The lists of the page read inside are read again after the write, and the page with
        them, at the pace they are read now: the last read so counts."""
        began, asked, lost_s = time.monotonic(), client.asked(), client.lost_s()
        yield
        price = _usual(client, client.asked() - asked)
        took = time.monotonic() - began - (client.lost_s() - lost_s)
        self.after = price + _usual(client, 1)
        self.slowed = took / price if price else 1.0

    def spent(self, client: NotionClient) -> Spent:
        now, asked = time.monotonic(), client.asked() - self.asked
        return Spent(now - self.at,
                     max(0.0, now - self.turn - (client.lost_s() - self.lost_s)),
                     write_protocol.call_seconds(asked), 0.0, self.parsed, self.closing)

    @classmethod
    def now(cls, client: NotionClient, arrived: float | None = None,
            parsed: float = 0.0) -> Came:
        """From now on; of a call, `arrived`: when its client's wait began, `parsed`: how long
        its markdown took to parse."""
        now = time.monotonic()
        return cls(now if arrived is None else arrived, now, client.asked(), client.lost_s(),
                   client.anew_s(), parsed)

    @contextmanager
    def once(self, client: NotionClient) -> Iterator[None]:
        """What is asked inside, a call made again does not ask: its time is of the wait."""
        began, asked, lost_s = time.monotonic(), client.asked(), client.lost_s()
        yield
        took = time.monotonic() - began
        self.closing += took
        self.turn += took
        self.asked += client.asked() - asked
        self.lost_s += client.lost_s() - lost_s

    def reads(self, conn: sqlite3.Connection, client: NotionClient, page_id: str) -> Found:
        """The body, read the first time it is asked for: a call that tells from it what a
        write before left goes on from that read, with no second one (`read_on`)."""
        if self.found is not None:
            return self.found
        waited = self.spent(client)
        began, before = time.monotonic(), client.lost_s()
        live = body_read.whole(conn, client, page_id)
        lost = client.lost_s() - before
        price = write_protocol.call_seconds(body_read.reads(live)[0])
        self.found = Found(waited, live,
                           Pace(self.at, time.monotonic() - began - lost, price, lost))
        return self.found


def within_one_call(live: list[dict[str, Any]], after: list[dict[str, Any]] | None,
                     patches: int, trashed: int, op: str, waited: Spent, *,
                     more: int = 0, long: int = 0, above: Spent = Spent(),
                     known: Container[str] = (), pace: Pace | None = None,
                     instead: Callable[[float], str] | None = None) -> None:
    """Refused before anything is written when the write that makes the body
    `live` the body `after` does not fit in one call (`write_protocol.over_budget`),
    each request at its price: the read before, `patches` appends, `long` of them of many
    bytes (`write_protocol.LONG_PATCH_BYTES`), a DELETE for each of `trashed` blocks, and
    the read after (None: none), `more` requests besides, none for what
    is under the blocks of `after` `known` (`body_read.reads`). `waited`: what the call spent
    before its first request; `above`: what `admit` took (`admit_trash`). `pace`: how the read before
    went, of a write that cannot be left off half way; it is `busy` too where the
    rest at that pace would end past the wait for the answer
    (`write_protocol.past_answer`). None, of one that stops by the clock
    (`Writer.until`). `instead`: the read after is for a copy of a synced block that stays
    without its original (`_orphans`); given what a call made again spends before, it says
    what to delete for a call with no such read, and the refusal says both; empty: none goes."""
    gets, seconds = _priced(live, after, patches, trashed, more, known, long)
    spent = waited + above
    code = write_protocol.over_budget(seconds, spent.seconds, spent.again)
    if code is None:
        if pace is not None:
            _answered_in_time(seconds, op, pace)
        return
    whole = write_protocol.CALL_SECONDS_MAX
    if code == "busy":
        went = [f"{took:.1f} s {doing}" for took, doing in (
            (waited.seconds, f"on what goes before its read of the body: {waited.went()}"),
            (above.seconds, "reading the pages above it, for the level the pages and databases "
                            + "in the blocks need, and the page and its body again after them"),
        ) if took >= _TOLD_S]
        raise Refused("busy", f"this {op} takes about {seconds:.1f} s of requests to "
                      f"Notion, and of the call's {whole:.0f} s went {' and '.join(went)}; "
                      "nothing was written: call again")
    writing = "writing the markdown, " if patches else ""
    trash = f"trashing {trashed} blocks, " if trashed else ""
    back = "reading it back" if after is not None else ""
    doing = f"{writing}{trash}{back}".rstrip(", ")
    if seconds <= whole:  # They alone would fit.
        doing += f", with {spent.again:.1f} s before them to {spent.what()}"
    way = ""
    if instead is not None and (said := instead(spent.again)):
        way = ": it is read back because a copy of a synced block stays whose original goes; " \
            + said
    raise Refused("body_too_large", f"this {op} takes {gets + patches + trashed} "
                  f"requests to Notion, about {seconds:.0f} s: reading the body, "
                  f"{doing}; one call has {whole:.0f} s; nothing was written{way}")


def _answered_in_time(seconds: float, op: str, pace: Pace) -> None:
    """Refused `busy` when a write of `seconds` in all would end past the wait for the
    answer at the `pace` of the read of its body. What that read lost to requests
    sent again is in the time since the call came and not in the pace."""
    if not pace.past_answer(seconds - pace.price):
        return
    spent = time.monotonic() - pace.arrived
    why = []
    if pace.took - pace.price >= 0.5:
        why.append(f"its read of the body took {pace.took:.0f} s where {pace.price:.0f} s is "
                   "usual, for other calls or the sync send requests to Notion too")
    if pace.lost >= 0.5:
        why.append(f"{pace.lost:.0f} s went on requests sent again, for Notion asked to wait, "
                   "failed or did not answer")
    raise Refused("busy", f"this {op} would end after its answer is no longer waited for: "
                  f"{'; '.join(why) or f'the call has taken {spent:.0f} s already'}; nothing "
                  "was written: call again")


def fits_one_call(live: list[dict[str, Any]], after: list[dict[str, Any]] | None,
                   patches: int, trashed: int, waited: float, *, more: int = 0,
                   long: int = 0, known: Container[str] = ()) -> bool:
    """Whether `within_one_call` lets this write through, `waited` seconds spent before."""
    seconds = _priced(live, after, patches, trashed, more, known, long)[1]
    return write_protocol.over_budget(seconds, waited, waited) is None


def _priced(live: list[dict[str, Any]], after: list[dict[str, Any]] | None, patches: int,
            trashed: int, more: int = 0, known: Container[str] = (),
            long: int = 0) -> tuple[int, float]:
    """The reads of the write that makes the body `live` the body `after`, and
    the seconds of all its requests (`within_one_call`)."""
    gets = body_read.reads(live)[0] + LAST_LOOK + more
    if after is not None:
        gets += body_read.reads(after, known)[0]
    return gets, write_protocol.call_seconds(gets, patches, trashed, long=long)


class Appends(NamedTuple):
    """The requests `Writer.append` makes to write blocks."""
    patches: int  # the appends
    finds: int  # the reads that find the blocks to write under, one of the children of
    # each block above them (`Writer._id_of`)
    long: int  # of the appends, those of more than `write_protocol.LONG_PATCH_BYTES`


def appends(blocks: list[dict[str, Any]], of: list[dict[str, Any]] | None = None) -> Appends:
    """What `Writer.append` sends to write `blocks`, a part of the tree `of` (None: all of
    it). Refused `body_too_large` where one of them, at any depth, does not go in a
    request by itself (`body.next_request`): asked before the first is sent."""
    whole = blocks if of is None else of
    patches = finds = long = 0
    while blocks:
        request = body.next_request(blocks, whole)
        blocks = blocks[request.taken:]
        patches += 1
        long += request.bytes > write_protocol.LONG_PATCH_BYTES
        finds += len({path[:n] for path, _children in request.later
                      for n in range(1, len(path))})
        for _path, children in request.later:
            under = appends(children, whole)
            patches += under.patches
            finds += under.finds
            long += under.long
    return Appends(patches, finds, long)


def read_before(
    conn: sqlite3.Connection, journal: Journal, page_id: str, expected: str,
    live: list[dict[str, Any]], *, erased_by: tuple[str, str] | None = None,
    to_trash: Sequence[str] = (),
) -> None:
    """The body `live`, as read now, kept in the row as the body before the write; Failed
    version_conflict when it is not the body read at `expected` (`to_trash`: as for
    `_at_version`). `erased_by` (the op that takes the body away, the one that does not):
    Refused when the markdown kept is not all of the body."""
    before = body.render(live)
    journal.update(before_json=canonical_json(before.markdown), version_before=before.version)
    _at_version(conn, page_id, live, before, expected, revert=journal.reverts is not None,
                to_trash=to_trash)
    if erased_by is not None:
        op, instead = erased_by
        carries_all(before, op, f"use {instead} or edit it in Notion")


class Pace(NamedTuple):
    """How the read of a body went in a call that came at `arrived` (`time.monotonic`):
    `took`, the seconds of the requests that brought it, their turns among the requests of
    others with them, `price`, what they take at their prices, and `lost`, those of the
    requests sent again (`NotionClient.lost_s`)."""

    arrived: float
    took: float
    price: float
    lost: float

    def past_answer(self, left: float) -> bool:
        """`write_protocol.past_answer` of this call now, with requests of `left` seconds at
        their prices still to send."""
        return write_protocol.past_answer(time.monotonic() - self.arrived, left,
                                          self.took / self.price)


class Found(NamedTuple):
    """The body a call read (`live`), what the call spent before that read (`waited`), and how
    the read went (`pace`)."""

    waited: Spent
    live: list[dict[str, Any]]
    pace: Pace


def read_on(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    expected: str, since: Came, *, erased_by: tuple[str, str] | None = None,
    to_trash: Sequence[str] = (),
) -> Found:
    """The body a write goes on from, `read_before` it: read now, but where the call has read
    it already, to tell what a write before left (`Came.reads`)."""
    found = since.reads(conn, client, page_id)
    read_before(conn, journal, page_id, expected, found.live, erased_by=erased_by,
                to_trash=to_trash)
    return found


def carries_all(before: body.Body, op: str, way: Way) -> None:
    """Refused when the markdown of the body `before` is not all of it: it is the
    journal's and the revert's. `op` takes the body away; `way`: what to do instead."""
    if not before.lossless:
        first = "" if before.lost is None else (
            f", the first such is block {before.lost[0]}, of type {before.lost[1]}")
        raise Refused("invalid_value", "the body holds what markdown does not carry "
                      f"({body.NOT_CARRIED}){first}: {op} would take it away; {_told(way)}")


_READ_AGAIN = "read it again with read_body and write against its body_version"


class BodyChanged(Failed):
    """The body, or a block of it still to trash, is not as the write read it:
    someone else's edit is in it, or a request of the write itself landed late. The body
    after such a write is not read for its row (`ended`): a revert would take the edit for
    what the write left. `live`: the body as read, where it is not the one expected."""

    def __init__(self, message: str, *, says_way: bool = False,
                 live: list[dict[str, Any]] | None = None) -> None:
        super().__init__("version_conflict", message)
        self.says_way = says_way
        self.live = live

    def beside(self, way: Way | None) -> str | None:
        """The `way` by hand to say after this, None where it says one of its own: a refusal
        names one way."""
        return None if self.says_way or way is None else _told(way)


class ListSet(BodyChanged):
    """But for where a numbered list starts or what it is counted in the body is as it was: with
    that set back the call goes on (`but_for_a_list`)."""


class MayLand(Unknown):
    """The answer to a request that moves a block was lost, the block not moved when it was
    last read: it may land once the call has ended. `ended_by`: what ended the call, where it
    is not the time nor that answer lost again."""

    def __init__(self, message: str, ended_by: Failed | None = None) -> None:
        super().__init__(message)
        self.ended_by = ended_by


def edit_met(exc: Failed | Unknown) -> BodyChanged | None:
    """The changed body that ended the call, where the request before it may land yet too."""
    ended_by = exc.ended_by if isinstance(exc, MayLand) else exc
    return ended_by if isinstance(ended_by, BodyChanged) else None


class OutOfTime(Failed):
    """The request is not sent: it would end past the seconds of the call (`Writer.until`).
    No failure of a call that stops by the clock: its blocks from this one on are left. Its
    words are told where the answer to the request was lost before, and whether it landed
    cannot be read (`landed_after`): they say nothing of what was written."""

    def __init__(self, message: str = "the call has no time left for it") -> None:
        super().__init__("busy", message)


class EditOutOfTime(OutOfTime):
    """The one request of an update_block is not sent, for the first time or after a 429:
    it would end past the wait for the answer (`Writer.pace`). After an answer lost it is
    never sent again, so none of it landed."""

    def __init__(self) -> None:
        super().__init__("Notion asked to wait, failed or did not answer, and with the body "
                         "read anew the edit would end after the answer is no longer waited "
                         "for; nothing was written: call again")


def _but_for_counting(live: list[dict[str, Any]], uncounted: str | None,
                      versions: Sequence[str], to_trash: Sequence[str]) -> bool:
    """Whether the body `live` is the one at one of `versions` but for where a numbered list
    starts or what it is counted in; `uncounted`: what tells it less that
    (`body.Body.uncounted`). With that set back the call goes on. A revert finds the blocks it
    has still to trash (`to_trash`) by their ids: with one of them gone it would not, though one
    like it stands in its place."""
    there = {bare(b["id"]) for b in live}
    return uncounted in versions and all(bare(i) in there for i in to_trash)


def _at_version(conn: sqlite3.Connection, page_id: str, live: list[dict[str, Any]],
                now: body.Body, expected: str, *, revert: bool, told: bool = False,
                to_trash: Sequence[str] = ()) -> None:
    """BodyChanged unless the body `live` of the page, `now` as rendered, is the body read at
    `expected`: the one check of the version, before the first request and before a repeat.
    `revert`: the write is one, called with no body_version to read anew. `told`: the write
    says itself what of it landed (`Writer.told`). `to_trash`: as for `_but_for_counting`."""
    if now.version != expected:
        copy_behind(conn, page_id, now.version)
        end = "" if told else "; nothing was written"
        but_for_a_list(live, now.uncounted, expected, end=end, revert=revert, to_trash=to_trash)
        raise BodyChanged(f"the body has changed since it was read: {_READ_AGAIN}{end}", live=live)


def but_for_a_list(live: list[dict[str, Any]], uncounted: str | None, *versions: str, end: str,
                   revert: bool = True, to_trash: Sequence[str] = ()) -> None:
    """ListSet with its own way on, and `end` after it, where the body `live`, told by
    `uncounted`, is at one of `versions` but for that (`_but_for_counting`)."""
    if _but_for_counting(live, uncounted, versions, to_trash):
        again = "" if revert else f"{_READ_AGAIN}, or "
        raise ListSet(
            "but for where a numbered list starts or what it is counted in, the body is "
            "as it was: that was set since, or it was read by 0.3.2 or older, which did "
            f"not hold it; {again}set the list to start at 1 in numbers in Notion, call "
            f"again, and set it back{end}", says_way=True)


@contextmanager
def body_kept(conn: sqlite3.Connection, client: NotionClient, page_id: str, expected: str,
              writer: Writer | None = None, live: list[dict[str, Any]] | None = None, *,
              revert: bool = False) -> Iterator[None]:
    """For a write inside that erases the body read at `expected`: before each time
    a request of it is sent again (after a 429, or an answer lost), after the look
    at the place declared around it, the body is read anew, once, and what was
    changed meanwhile is not erased (BodyChanged). While nothing of the write has
    landed the body must still be at `expected` (`_at_version`). Then each block
    `writer` has still to erase (`Writer.ahead`) must be in the body as it was in
    `live`, the body read before: its own content and all in it, at any depth. The
    version alone does not say so: no id of a block of text is in it, and a block
    moved to another page, an equal one left in its place, would be erased there,
    where the profile may hold nothing. A block no longer in the body may also be in
    the trash by the very request whose answer was lost. A write that names no
    block (a template's) has no `writer` and no `live`. The body is not read where the
    call has no time left for it and the request after it (`Writer.repeat_in_time`).
    `revert`: the write is one (`_at_version`)."""
    def look() -> None:
        if writer is not None:
            patches = int(writer.updated is not None)
            writer.repeat_in_time(write_protocol.call_seconds(
                body_read.reads(live or [])[0], patches, 1 - patches))
        now = body_read.whole(conn, client, page_id)
        # A revert that only trashes from here on.
        trashing = writer is not None and writer.rest is not None
        to_trash = writer.left() if writer is not None and trashing else []
        if writer is None or not writer.landed:
            _at_version(conn, page_id, now, body.render(now), expected, revert=revert,
                        told=writer is not None and writer.updated is None and writer.sent,
                        to_trash=to_trash)
        # The blocks as they were but for what of the write landed: a copy of a synced block
        # it trashed the original of lists nothing.
        was = live or [] if writer is None else _without_trashed(live or [], writer)
        for block_id in writer.ahead() if writer is not None else []:
            found = _version_of(now, block_id)
            if found is None:
                what = "is no longer in the body, where it was read"
                left = "; nothing more is sent"
            elif found != _version_of(was, block_id):
                what = "has changed since the body was read"
                left = ", and is not sent to the trash"
            else:
                continue
            if writer is not None and writer.updated is not None:
                # Its one request trashes nothing and did not land (`Writer.told` adds
                # nothing to this).
                left = (f", and is not written over; the body: {_READ_AGAIN}; "
                        "nothing was written")
            if trashing:
                # The next revert reads the whole body at the version this one leaves.
                stands, leaves = body.render(now), body.render(was).version
                if _but_for_counting(now, stands.uncounted, [leaves], to_trash):
                    _at_version(conn, page_id, now, stands, leaves, revert=revert, told=True,
                                to_trash=to_trash)
            raise BodyChanged(f"block {block_id} {what}{left}")

    with before_repeat(client, look, also=True):
        yield


def _version_of(blocks: list[dict[str, Any]], block_id: str) -> str | None:
    """The version of one block of the tree with all in it; None when it is not there."""
    found = found_block(blocks, block_id, None)
    return None if found is None else body.render([found[0]]).version


def carried_out(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    blocks: list[dict[str, Any]], anchor: dict | None, writer: Writer, *,
    kept: list[dict[str, Any]] | None = None,
    left: Callable[..., list[dict[str, Any]]] | None = None,
    trashes: bool = False, edited: Way | None = None,
) -> dict:
    """`kept`: the body read before, of a write that only trashes. `left`: the body
    any other leaves, by what of it landed, asked once it ended (`read_after`), and
    told in its row where it could not be read (`left_as`); given a number, without so many
    more of the blocks it trashes.
    `edited`: the way by hand of a write an edit someone made ended (`Writer.edited`).
    `trashes`: the write is one that trashes the blocks before it (a replace),
    and says how many, though the body had none."""
    try:
        writer.append(page_id, blocks, anchor, writer.tree)
        writer.trash_old()
    except (Failed, Unknown) as exc:
        if (met := edit_met(exc)) is not None:
            writer.edited = met.beside(edited)
        return ended(conn, client, journal, page_id, exc, writer, writer.progress(),
                      told=writer.sent or isinstance(exc, Unknown),
                      version=_reckoned(kept, writer, exc),
                      versions=None if isinstance(exc, LookBroke) else
                      _either(kept, writer, left if trashes else None),
                      left=left and left(), told_later=True)
    after = finished(conn, client, journal, page_id, writer.progress(),
                      _reckoned(kept, writer), left=left and left(), told_later=True)
    return {"ok": True, "write_id": journal.id, "written": writer.written,
            # A replace, and a revert that trashes, say how many, none too; that
            # revert, what it left.
            **({"trashed": writer.trashed}
               if trashes or writer.old or writer.rest is not None else {}),
            **({"left": writer.left()} if writer.rest is not None else {}), **after}


def ended(conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
           exc: Failed | Unknown, writer: Writer, progress: dict[str, Any], *, told: bool,
           version: str | None = None, versions: list[str] | None = None,
           left: list[dict[str, Any]] | None = None,
           known: Mapping[str, list[dict]] | None = None, unwritten: bool = False,
           seen: tuple[str, bool] | None = None, told_later: bool = False) -> dict:
    """The row of a write that failed, or whose outcome is not known, once it
    was under way: what landed in `after_json`, the version of the body after
    (read when `version` is None), and the refusal, with what landed and the
    next step after the reason when `told` (`Writer.told`). A failure once
    part of the write landed is `partial_write`, its reason in the text and in
    the row; with nothing landed, the reason's own code. The body read after is the
    write's own only where it is the one the part that landed left: `left` (as for
    `finished`). Else its version is `unknown`: a revert at it would erase someone's edit.
    `versions`: those it can be at, ended at a trash (`_either`), kept in `after_json`.
    Nor is a body read where a request may land after any read of it (`Writer.lost`): the
    revert tells by the body it finds how far the write came (`body_revert.Reverts`).
    `known`: the children that read is given, by block (`body_read.Reader`).
    The body of a write the trash stopped (`_by_trash`) cannot be read while the page is
    there: all that landed is known, and the version is that of `left`, reckoned, so a revert
    goes on once the page is back. Where Notion keeps a text or an address of it in another
    form that version is not met, and the revert is refused, nothing erased.
    A body changed by someone else (`BodyChanged`) is not read: its version is
    `unknown` when not given, and the next step is to read it, not a revert. Nor is
    the body of a page whose place stopped the write with nothing landed: there is
    nothing of it to revert. Nor is any after a bug of ours in a look (`LookBroke`), as
    after any other (`guarded`); with nothing landed the row says nothing of the body
    after, as that of a write stopped before its first request: a revert called again
    passes it over (`body_revert.Reverts.last_revert`). Nor does it of a write known to
    have written nothing (`unwritten`). `seen`: that read of the body after, where the
    caller made it (`read_after`). `told_later`: a revert can go on from a body that could
    not be read, once it is: the row keeps what tells the one of `left` (`left_as`), where
    all that landed is known, and of an append_body, whose revert finds out whether more did
    (`body_revert.Reverts.known`), where it is not."""
    if writer.lost is not None:
        version = VERSION_UNKNOWN
    broke = isinstance(exc, LookBroke)
    changed = broke or edit_met(exc) is not None
    away = found_changed(exc) and not writer.landed
    after, unread = version or VERSION_UNKNOWN, False
    if version is None and not (changed or away):
        after, own = seen or read_after(conn, client, journal, page_id, left, known=known)
        unread = own and after == VERSION_UNKNOWN
        if unread and left is not None and _by_trash(exc):
            after, unread = body.render(left).version, False
    if unread and told_later and left is not None and writer.landed \
            and (writer.keep is not None or not isinstance(exc, Unknown)):
        progress = {**progress, LEFT_AS: body.kept_as(left)}
    if versions:
        # At the second of them the block that trash was sent for is in the trash, and the
        # revert again passes over it (`body_revert.unappend`), and says whether someone edited
        # it first.
        progress = {**writer.first_read(), **progress, "versions": versions}
    done = {"after_json": canonical_json(progress),
            **({} if unwritten or broke and not writer.landed else {"version_after": after})}
    # The revert that goes on after this one finds the body without its version.
    by_the_body = writer.mode == "restore" or writer.lost is not None
    said = writer.told(journal, lost=isinstance(exc, Unknown), taken=_taken(exc),
                       says_way=isinstance(exc, BodyChanged) and exc.says_way,
                       known=(after != VERSION_UNKNOWN or away or LEFT_AS in progress
                              or by_the_body) and not changed) if told else (
                           "; nothing was written" if broke else "")
    if isinstance(exc, Unknown):
        return then_queued(conn, journal, page_id, partial(
            _closed, journal, reason="outcome_unknown", message=f"{exc}{said}",
            landed=writer.landed, unknown=True, **done))
    return then_queued(conn, journal, page_id, partial(
        _closed, journal, code=exc.code,
        message=f"{of_the_next(exc.message) if writer.landed else exc.message}{said}",
        reason=landed_then_failed(exc) if broke and writer.landed else exc.reason,
        landed=writer.landed, unknown=False, **done))


# The key of `after_json` that tells the body a write left, where that body could not be
# read after it (`body.kept_as`): its revert reads the body then, and goes on from that
# one alone (`body_revert.Reverts.settled`).
LEFT_AS = "left_as"
# The words of a 400 to blocks Notion does not take, as seen live: it names the place in
# what was sent, or says what of them it does not take. And those to an edit of a page in the
# trash, or under one in it, which pass once it is back.
# The last three were seen after "Content creation Failed. Fix the following:"; whether
# Notion begins so of nothing but the blocks sent is not known, and it is not gone by.
_OF_BLOCKS = re.compile(r"\bbody\.children\b|Nested block depth exceeded|Invalid URL for link"
                        r"|Invalid image url|Number of cells in table row must match")
_OF_THE_TRASH = re.compile(r"Can't edit (block that is archived|page on block with an archived)")


def _by_trash(exc: Failed | Unknown) -> bool:
    """Whether the trash stopped the write: a read of it found the page there, or one above
    it, or Notion refused a request for that, and nothing of that request landed."""
    return isinstance(exc, CutByTrash) or (
        isinstance(exc, Failed) and exc.status == 400
        and _OF_THE_TRASH.search(exc.kept) is not None)


def _taken(exc: Failed | Unknown) -> bool | None:
    """Whether Notion may take the blocks the request holds when they are sent again: not
    where it refused them. None where its refusal, a 400 in other words, may be of them or
    of the page."""
    if not isinstance(exc, Failed) or exc.status not in (400, 413):
        return True
    if exc.status == 413 or _OF_BLOCKS.search(exc.kept):
        return False
    return True if _by_trash(exc) else None


def _closed(journal: Journal, *, reason: str, message: str, landed: bool, unknown: bool,
            code: str | None = None, **done: str) -> dict:
    """The row and the refusal of a write that ended once under way, `reason`
    its own: `outcome_unknown` when whether it landed is not known (`unknown`),
    else `partial_write` once part of it `landed`, else `code`, or `reason` itself. The
    one rule for a failure of Notion (`ended`) and a bug of ours (`guarded`)."""
    if unknown:
        write_id = journal.end(UNKNOWN, reason="outcome_unknown", **done)
        return refusal("outcome_unknown", message, write_id)
    write_id = journal.end("failed", reason=reason, **done)
    return refusal("partial_write" if landed else code or reason, message, write_id)


def finished(conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
              progress: dict[str, Any], version: str | None = None, *,
              left: list[dict[str, Any]] | None = None,
              back: dict[str, list[str]] | None = None, own: bool = True,
              told_later: bool = False) -> dict[str, Any]:
    """The row of a write done, with the version of the body after (read when
    `version` is None), and what its answer says of that body: `body_version`, None
    when not known. `left`: the body the write leaves, reckoned from the one read
    before. The body read after is the write's own only where it is that one
    (`body.alike`); else the edit someone made in Notion before that read is in it,
    and a write at its version would erase the edit: the version is `unknown`, and
    the answer says why (`warning`). `back`: the blocks the revert of a delete_blocks
    took out of the trash, by parent (`by_parent`), which `left` is without; it has no
    revert of its own to warn of. `own`: False with a `version` not known for the edit the
    answer of the write itself shows (`_as_left`), warned of so too. `told_later`: as for
    `ended`."""
    if version is None:
        version, own = read_after(conn, client, journal, page_id, left, back or {})
        if told_later and left is not None and own and version == VERSION_UNKNOWN:
            progress = {**progress, LEFT_AS: body.kept_as(left)}
    then_queued(conn, journal, page_id, partial(
        journal.end, "done", after_json=canonical_json(progress), version_after=version))
    return {"body_version": None if version == VERSION_UNKNOWN else version,
            **({} if own else
               {"warning": _NOT_AS_LEFT + (_NOT_UNDONE if back is None else "")})}


def then_queued(conn: sqlite3.Connection, journal: Journal, page_id: str,
                close: Callable[[], T]) -> T:
    """The row closed by `close`, then the body queued to be read anew
    (`queue_refresh`): the one order of every write of a body that
    got under way, however it ended, a template's too. With the pages outside
    databases to be swept where pages went along (`Journal.carries_pages`). A database busy
    or locked is logged, not raised: the row already says what was written, and
    so does the answer, `close`'s own. Any other error of it is a bug, raised."""
    answer = close()
    try:
        queue_refresh(conn, page_id, sweep=journal.carries_pages)
    except sqlite3.OperationalError:
        log.exception("body write %s: the page could not be queued to be read anew",
                      journal.id)
    return answer


def queue_refresh(conn: sqlite3.Connection, page_id: str, *, sweep: bool = False) -> None:
    """The body was written, or may have been in part: the sync's copy of it is
    read anew (`read_anew`); with `sweep` the pages outside databases are to be swept
    (`write.note_sweep`)."""
    with db.transaction(conn):
        read_anew(conn, page_id)
        if sweep:
            write.note_sweep(conn, db.utc_now())


def copy_behind(conn: sqlite3.Connection, page_id: str, version: str) -> None:
    """The body, read live at `version`, is not the one a write was to meet: a copy the
    sync keeps at another version is queued to be read anew (`read_behind`), so the
    `read_body` the refusal asks for does not answer from it. A database busy or locked is
    logged, not raised: the refusal stands."""
    try:
        with db.transaction(conn):
            read_behind(conn, page_id, version)
    except sqlite3.OperationalError:
        log.exception("page %s, its body changed: it could not be queued to be read anew",
                      page_id)


# The key of the markdown each write whose markdown is parsed before its turn takes.
_PARSED_AHEAD = {"append_body": "markdown", "replace_body": "markdown", "create_page": "body",
                 "update_block": "markdown"}


def parsed_ahead(op: str, request: Mapping[str, Any]) -> Callable[[str], body.Parsed]:
    """The markdown of an append_body, a replace_body or an update_block, and the body of
    a create_page, parsed now, before its turn among the writes is taken: a
    large body takes seconds to parse, and no other write waits for it. What it
    gives back is the parse the call makes where it read the markdown, after the
    profile: what was parsed now, or the refusal parsing it made, there; any
    other markdown is parsed then. Of an update_block of a row of a table, known for
    one in the turn alone, the parse is not asked for: its cells are read there."""
    markdown = request.get(_PARSED_AHEAD[op]) if op in _PARSED_AHEAD else None
    if not isinstance(markdown, str):
        return body.parsed
    # Not swallowed: raised where the call reads the markdown, as it was before.
    try:
        made: body.Parsed | Exception = body.parsed(markdown)
    except Exception as exc:  # noqa: BLE001 - deferred, raised again below
        made = exc

    def parse(text: str) -> body.Parsed:
        if text is not markdown:
            return body.parsed(text)
        if isinstance(made, Exception):
            raise made
        return made

    return parse


def asked_of(request: dict, *, replace: bool,
           parse: Callable[[str], body.Parsed]) -> tuple[body.Parsed, Any, str]:
    markdown = request.get("markdown")
    if not isinstance(markdown, str) or not (markdown.strip(body.BLANK) or replace):
        raise NoText("invalid_value", "markdown must be the text to append, not empty"
                     if not replace else "markdown must be the new body, a text")
    expected = expected_version(request)
    position = request.get("position", "end")  # replace_body's keys take none
    if position not in _POSITIONS and not (
        isinstance(position, dict) and set(position) == {"after_block"}
        and isinstance(position["after_block"], str) and position["after_block"]
    ):
        raise Refused("invalid_value", 'position must be "start", "end" or '
                      '{"after_block": "<id of a block of the body>"}')
    return parse(markdown), position, expected


def expected_version(request: dict) -> str:
    return required_text(request, "expected_body_version", "the body_version of read_body")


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


def _reckoned(kept: list[dict[str, Any]] | None, writer: Writer,
              exc: Failed | Unknown | None = None, *, more: int = 0) -> str | None:
    """The version of the body after a write that reads none after: `kept`, the
    body read before (of an update_block done, with its block as answered, `_updated`),
    without the blocks it trashed (and the `more` after them). None, to read the body,
    with none kept or the outcome of a trash not known, and after a bug of ours in a look."""
    if kept is None or isinstance(exc, (Unknown, LookBroke)):
        return None
    return body.render(_without_trashed(kept, writer, more=more)).version


def _either(kept: list[dict[str, Any]] | None, writer: Writer,
            left: Callable[..., list[dict[str, Any]]] | None = None) -> list[str] | None:
    """A write that ended at a trash: what tells the body after it as that
    trash did not land, and as it did (`versions` in its row). Of the revert of an append, its
    version (read by `body_revert.unappended_at`), however Notion ended it: the block may be in
    the trash by a request of a revert before, landed since the body was read. Of a replace, `left`
    its body, what tells the blocks as sent (`body.kept_as`, read by
    `body_revert.Reverts.replaced`), where the answer was lost. None with no
    body kept, and where no trash was sent."""
    if left is not None and writer.lost is not None:
        return [body.kept_as(left(more)) for more in (0, 1)]
    if kept is None or writer.rest is None:
        return None
    return [v for v in (_reckoned(kept, writer), _reckoned(kept, writer, more=1)) if v]


def in_time(client: NotionClient, journal: Journal) -> AbstractContextManager[None]:
    """What a write reads once it has landed: a request is sent again only while its caller
    still waits. A pause Notion asks for that ends past that is not waited out: the write is
    done, and the caller would be told that its outcome is not known."""
    return client.repeating_within(
        write_protocol.answer_left(time.monotonic() - journal.arrived))


def version_after(conn: sqlite3.Connection, client: NotionClient, journal: Journal,
                  page: dict) -> str:
    """The version of the body of a page brought back from the trash, for its row, `page`
    being the answer to the request that did it; `unknown` when it cannot be read, or the
    page was edited since that answer (`read_after`)."""
    return read_after(conn, client, journal, page["id"], None, answered=page)[0]


def read_after(conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
               left: list[dict[str, Any]] | None,
               back: dict[str, list[str]] | None = None, *,
               known: Mapping[str, list[dict]] | None = None,
               answered: dict | None = None, bare_page: bool = False) -> tuple[str, bool]:
    """The version of the page's body read after a write, and whether that body is
    the one the write `left` (True with none given), the blocks `back` besides, each at
    the end of its parent (`at_the_end`), what is in them not known: the version of
    another is `unknown`. So is that of a body that cannot be read, or not while the caller
    waits (`in_time`), of which nothing more is known. A bug of ours in the read is logged,
    not raised: the write already landed, and its answer is still the client's. A stop is
    raised. `known`: the children the read is given, by block (`body_read.Reader`). A body read
    empty while the page or one above it is in the trash is one that cannot be read
    (`body_read.whole`), but where the write put nothing in it (`bare_page`).
    `answered`: the page as the answer to the
    write gave it, where nothing else tells an edit from what the write left: the page is read
    once more after its body, and one edited since (`pages.edited_since`) is not known."""
    try:
        with in_time(client, journal):
            reader = body_read.Reader(client, known=known)
            reads = body_read.tree if bare_page else body_read.whole
            now = reads(conn, client, page_id, reader)
            back = back or {}
            ours = {bare(block_id) for under in back.values() for block_id in under}
            if left is not None and not (at_the_end(now, page_id, back)
                                         and body.alike(left, pruned(now, ours))):
                return VERSION_UNKNOWN, False
            if answered is not None and edited_since(
                    answered, reader.get(client.get_page, page_id)):
                return VERSION_UNKNOWN, False
            return body.render(now).version, True
    except (Failed, Refused):
        return VERSION_UNKNOWN, True
    except Stopped:
        raise
    except Exception:
        log.exception("the body of %s could not be read after the write", page_id)
        return VERSION_UNKNOWN, True


def as_it_is(client: NotionClient, block_id: str) -> dict[str, Any] | None:
    """A block by its id; None where it cannot be read."""
    try:
        now: dict[str, Any] | None = read(client.get_block, block_id, unreadable_none=True)
        return now
    except Failed:
        return None


class Writer:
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
        # The revert that writes the body before back first (`body_revert.unreplace`):
        # whether that body stands written whole and read back; None for any other.
        self.copied: bool | None = None
        # Where what it writes is the copy of the first block of that body, at the start: how
        # many copies reverts broken off left there before it. None: it writes at the end.
        self.at_start: int | None = None
        # That revert: the way by hand it leaves to the caller
        # (`body_revert.Reverts.by_hand`).
        self.way: Way | None = None
        # A revert, ended by an edit someone made: the way by hand that keeps it.
        self.edited: str | None = None
        # False once an answer did not say which blocks it made: `made` is not all.
        self.made_whole = True
        # Of a call that keeps no `made`: the blocks it wrote at the top level, and whether
        # those are all: not from the moment a request goes until its answer names them.
        self.written_ids: list[str] = []
        self.written_whole = True
        # append_body: keeps in its row what landed, after each request answered.
        self.keep: Callable[[], None] | None = None
        self.page = ""  # the page the blocks go to (`append`), or go to the trash from
        # The blocks read on the way up to the page, by id, and the client's count of
        # pauses they were read at: one is read once after each pause (`_in_body`).
        self.links: dict[str, dict[str, Any]] = {}
        self.links_at = 0
        self.there: set[str] = set()  # bare ids of the top level before the write
        self.tree: list[dict[str, Any]] = []  # the blocks known to have landed, as sent
        self.written = 0
        self.trashed = 0
        self.sent = False
        # The row of a call opened saying no request went, as any but of a replace_body is
        # (`Journal.open_unsent`): told before the first goes.
        self.unsent: Journal | None = None
        # What ended a request that landed all the same (`_twice`): the next is
        # not sent.
        self.stopped: Failed | Unknown | None = None
        # Why the answer to the last request was lost, the write not there when last read
        # (`_twice`): it may land yet. None with none lost, and once it landed.
        self.lost: str | None = None
        # A revert: the first block it trashes as read, where the trash of it a call before
        # sent may land as this one runs, and the version of the body without that block.
        self.may_go: tuple[dict[str, Any], str] | None = None
        # delete_blocks: its blocks a trash of which may land yet, be they in the trash by now
        # (`_may_land_late`).
        self.late: list[str] = []
        # The blocks of the top level as read, by bare id (`take`), and those found in the trash
        # by a request with no outcome known, one of this call or of one before it. None: a call
        # that took no body to trash blocks of, a delete_blocks (they come back with any edit of
        # them) or a revert of an attach_file (it reads its block again itself).
        self.read: dict[str, dict[str, Any]] | None = None
        # The row of that call, told of those at once (`_seen`).
        self.row: Journal | None = None
        self.gone = Gone()
        # Whether that request takes a block out of the trash, not to it.
        self.takes_out = False
        # The block Notion refused to send to the trash, where it would refuse it again.
        self.refused: str | None = None
        # delete_blocks ("delete") and its revert ("restore"): `old` are the
        # blocks to trash or to take out of the trash, `trashed` how many are.
        self.mode: str | None = None
        # update_block: the block its one request writes over; its refusal says no
        # count of blocks.
        self.updated: str | None = None
        # delete_blocks: the requests reading the children of each block takes,
        # and the children of the parent of each from the first to trash on, by
        # parent (the page's id at the top level), as they stood, and the child
        # right before those, None for none.
        self.reads: dict[str, int] = {}
        self.siblings: dict[str, list[str]] = {}
        self.stood_after: dict[str, str | None] = {}
        # The revert of a delete_blocks: the parent each block stood in, by its bare id
        # (`under_of`), and what is said of those that came back in another (`_came_back`).
        self.under: dict[str, str] = {}
        self.astray: list[str] = []
        # delete_blocks: the types of the pages and databases in its blocks.
        self.own: list[str] | None = None
        # The moment (`time.monotonic`) by which the call's last request ends:
        # one that would end past it is not sent, the blocks from it on are
        # left for a call again. None for replace_body: stopped in the middle,
        # its body is half old, half new, and nothing takes it up; the price
        # before its first request keeps it in one call.
        self.until: float | None = None
        # update_block, of one request: how the read of its body went. It is not sent
        # where at that pace it would end past the wait for the answer.
        self.pace: Pace | None = None

    def _going(self) -> None:
        """A request is sent now: the row that says none went is told first."""
        if not self.sent and self.unsent is not None:
            self.unsent.sending(**self.last_read())
        self.sent = True

    def take(self, live: list[dict[str, Any]], row: Journal) -> None:
        """The body `live` as read: how each block of its top level was. `row`: that of the call."""
        self.read = {bare(block["id"]): block for block in live}
        self.row = row

    def last_read(self) -> dict[str, Any]:
        """What the row of a revert is to keep before its first DELETE: how the last block the
        call is to trash was read, for a daemon that stops at that one. Nothing while it writes
        (`rest` None): it has sent none of them there."""
        return self._read_as(self.old[-1]) if self.rest is not None and self.old else {}

    def first_read(self) -> dict[str, Any]:
        """What the row is to keep of a call that ended at a trash: how the block whose trash may
        land yet was read."""
        return self._read_as(self.left()[0]) if self.first_may_go() else {}

    def _read_as(self, block_id: str) -> dict[str, Any]:
        return {} if self.read is None else {AS_READ: as_read(self.read[bare(block_id)])}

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
                    # What its revert is to look for (`body_revert.Reverts.known`).
                    **({"may_go": self.old[self.trashed]}
                       if self.mode == "delete" and self.lost is not None else {}),
                    **({LATE_TRASH: self.late} if self.late else {}), **self.kept()}
        out: dict[str, Any] = {"written": self.written, "of": self.of}
        if self.made is not None:
            out["made"] = self.made
            out["made_whole"] = self.made_whole
        else:
            out |= {**({WRITTEN_IDS: self.written_ids} if self.written_ids else {}),
                    **({} if self.written_whole else {"written_whole": False})}
        if self.copied is not None:
            out["copied"] = self.copied
            if self.at_start is not None:
                out["at_start"] = self.at_start + len(self.tree)
        if self.rest is not None:
            out["left"] = self.left()
        if self.old:
            out |= {"trashed": self.trashed, "of_old": len(self.old)}
        return self.gone.kept(out)

    def kept(self) -> dict[str, Any]:
        """Of `after_json`, what a delete_blocks knows of its blocks before the
        first is sent to the trash, and that none was sent yet (`UNSENT`)."""
        return {**({"reads": self.reads} if self.reads else {}),
                **({"siblings": self.siblings, "stood_after": self.stood_after}
                   if self.siblings else {}),
                **({"own": self.own} if self.own is not None else {}),
                **({UNSENT: True} if self.unsent is not None and not self.sent else {})}

    def left(self) -> list[str]:
        """The revert of an append: its blocks not trashed yet, in order."""
        return [*self.old[self.trashed:], *(self.rest or [])]

    def said(self, lost: bool) -> str:
        least = "at least " if lost else ""  # a lost answer may have landed too
        if self.mode is not None:
            done = "trashed" if self.mode == "delete" else "taken out of the trash"
            left = self.old[self.trashed:]
            return (f"{least}{self.trashed} of the {len(self.old)} blocks were {done}, "
                    f"{len(left)} left ({', '.join(left)})"
                    + "".join(f"; {said}" for said in self.astray))
        if self.rest is not None:  # a revert of an append trashes and writes nothing
            left = self.left()
            wrote = f"{self.written} of {self.of} blocks were written, " if self.copied else ""
            return (f"{wrote}{least}{self.trashed} of the {len(self.old)} blocks were trashed, "
                    f"{len(left)} of the {self.whose}'s left ({', '.join(left)})")
        out = f"{least}{self.written} of {self.of} blocks were written"
        if self.old and self.written == self.of:
            out += f", {least}{self.trashed} of {len(self.old)} old ones trashed"
        return out

    def told(self, journal: Journal, *, lost: bool, known: bool,
             taken: bool | None = True, says_way: bool = False) -> str:
        """What the refusal says after its reason: what landed, when the answer
        of the request that failed was `lost` at least that, and the next step
        (`then`), but where the reason names one itself (`says_way`, `BodyChanged`)."""
        if says_way:
            return f"; {self.said(lost)}"
        then = self.then(journal, known=known, lost=lost, taken=taken)
        if self.updated is not None:
            return f"; {then}"
        return f"; {self.said(lost)}: {then}"

    def then(self, journal: Journal, *, known: bool, lost: bool = False,
             taken: bool | None = True) -> str:
        """What to do next once part of the call may have landed: the revert
        that takes up what it left, while the body it left is `known` (a revert
        reads the body first at that version; that of a delete_blocks tells it from the
        body, `body_revert.undeleted_at`) and the revert goes through, else read the body
        before writing again.

        A revert stopped while it wrote the body before back (`copied` false): a
        revert of the same write again writes that body whole anew, or the copy of its first
        block (`at_start`), with the body it left known. That body not known, with a part of
        it written or the answer to a request of it `lost`, a revert again is refused
        (`body_revert.Reverts.left_by_reverts`), and this says at once what that refusal
        will: the way by hand. One Notion does not take (`taken` false, `_taken`) goes
        back neither by a revert again nor by an append_body; one it may not (None) is told
        both ways. With nothing of it sent that
        may have landed its row holds back no revert.

        The body `edited` since is told the way the next revert of the same write will tell,
        by one that only had blocks to trash too, whatever of them it trashed; any other is
        someone else's to read."""
        if self.copied is False:
            if taken is False:
                return ("Notion does not take the body before, and a revert again would be "
                        f"refused so too; {FROM_HISTORY}")
            if known:
                again = (f"revert write {journal.reverts} again to write the body before back "
                         "anew: what of it stands written goes to the trash with the blocks "
                         "before it" if self.at_start is None else
                         f"revert write {journal.reverts} again to bring the body before back: "
                         "the blocks of it that stand are left as they are")
                if taken is None:
                    assert self.way is not None
                    again += f"; if Notion refuses it so again, {_told(self.way)}"
                return again
            if self.landed or lost:
                assert self.way is not None
                return _told(self.way)
        if self.edited is not None:
            return self.edited
        # A block whose trash may land yet goes there and comes back with those trashed.
        if not known or (self.mode == "delete" and not (self.trashed and any(
                revertible(self.old[:self.trashed + more], self.siblings)
                for more in range(1 + (self.lost is not None))))):
            return "read the body before writing it again"
        if self.mode == "delete":
            return f"revert write {journal.id} to take them out of the trash"
        if self.astray:
            return to_move_back(journal.reverts, more=True)
        if self.mode == "restore":
            return self._again(journal, "to take them out of the trash")
        if self.rest is not None:
            return self._again(journal, "to trash them")
        # A replace whose last trash may land yet, and its revert, stopped at that block.
        if journal.reverts is not None and self.old:
            assert self.way is not None
            return self._again(journal, "to bring the body before back") + (
                "" if self.refused is None else
                f"; if that does not do, {_told(self.way)}")
        if self.lost is not None:
            return f"revert write {journal.id} to bring the body before back"
        return "read the body before writing it again"

    def _again(self, journal: Journal, what: str) -> str:
        """The next step of a revert that a revert again goes on from. Where Notion refused a
        trash for good (`refused`), the block is trashed by hand first: that revert passes it
        over there."""
        again = f"revert write {journal.reverts} again {what}"
        return again if self.refused is None else (
            f"Notion refuses the trash of block {self.refused}: trash it in Notion, then {again}")

    def in_time(self, cost: float) -> bool:
        """Whether a request of price `cost` sent now ends by `until`."""
        return self.until is None or time.monotonic() + self._with_look(cost) <= self.until

    def _with_look(self, cost: float) -> float:
        """The price of requests of `cost`, the first of a call that writes among them, with
        the look at the page right before it."""
        return cost + write_protocol.call_seconds(LAST_LOOK * self._client.last_due())

    def repeat_in_time(self, cost: float) -> None:
        """OutOfTime where what is still to do for a request sent again, of price
        `cost`, would end past `until`, EditOutOfTime of an update_block, and where at its
        `pace` it would end past the wait for the answer: a pause of a 429 may have taken
        the rest."""
        if not self.in_time(cost):
            raise OutOfTime() if self.updated is None else EditOutOfTime()
        if self.pace is not None and self.pace.past_answer(self._with_look(cost)):
            raise EditOutOfTime()

    def trash_old(self) -> None:
        self._each_old(self.trash, write_protocol.DELETE_COST_S, self.old[self.trashed:])

    def trash_first(self) -> None:
        self._each_old(self.trash, write_protocol.DELETE_COST_S, self.old[:1])

    def trash_again(self, block_id: str) -> None:
        """The revert of a delete_blocks: a block whose trash by that write may land yet to the
        trash, none of the blocks it takes out."""
        self._each_old(self.trash, write_protocol.DELETE_COST_S, [block_id])
        if not self.trashed:
            raise OutOfTime()
        self.trashed = 0

    def restore_old(self, looked: list[dict[str, Any]]) -> None:
        """The first of the `old`, each as `looked` at by its id, out of the trash; the rest
        is left."""
        kinds = {block_id: str(b.get("type"))
                 for block_id, b in zip(self.old, looked, strict=False)}
        self._each_old(lambda block_id: self.restore(block_id, kinds[block_id]),
                       write_protocol.PATCH_COST_S, list(kinds))

    def _each_old(self, send: Callable[[str], None], cost: float, old: list[str]) -> None:
        """`send` each of `old`, of price `cost`, while the call has time for it; the rest is
        left. A call that ends with the answer to one of them lost and that one not moved when
        last read is Unknown, whatever ended it: the request may land yet."""
        for block_id in old:
            if not self.in_time(cost):
                return
            try:
                send(block_id)
            except Failed as exc:
                late = isinstance(exc, OutOfTime)
                if self.lost is not None:
                    raise self._may_land(block_id, "the call has no time left to send it again"
                                         if late else f"what ended the call: {exc.message}",
                                         None if late else exc) from None
                if late:
                    return
                raise
            self.trashed += 1

    def _may_land(self, block_id: str, then: str, ended_by: Failed | None = None) -> MayLand:
        """The end of a call whose request to move the block may land yet: its answer `lost`."""
        sent, stood = (("taking block {} out of the trash", "still in the trash")
                       if self.takes_out else
                       ("the trash of block {}", "not in the trash"))
        return MayLand(f"the answer to {sent.format(block_id)} was lost ({self.lost}), the "
                       f"block was {stood} when last read, and {then}", ended_by)

    def trash(self, block_id: str) -> None:
        """DELETE a block: to the trash with its children (`_twice`). One that is there already
        Notion refuses: gone by a request whose answer was lost, of this call or of one before,
        it is trashed all the same (`_gone_already`)."""
        self.takes_out = False
        lost_answers = 0

        def send() -> None:
            nonlocal lost_answers
            try:
                taken = self._client.delete_block(block_id)
                if self._unsure_of(block_id):
                    self._seen(block_id, taken, answered=True)
            except WriteUncertain:
                lost_answers += 1
                raise
            except NotionHTTPError as exc:
                if (exc.status == 404 or exc.status == 400 and _OF_THE_TRASH.search(
                        exc.message or "")) and self._gone_already(block_id):
                    return
                # A 429 comes here only as a block of the integration, no load: waiting does
                # not help (`NotionClient`).
                if exc.status in (400, 403, 404, 429) \
                        and not _OF_THE_TRASH.search(exc.message or ""):
                    self.refused = block_id
                raise

        def landed(lost: str) -> bool:
            went = False
            try:
                now = self._read_lost(block_id, lost, f"the trash of block {block_id}")
                went = bool(now.get("in_trash"))
            finally:
                # In the trash by the one request with no answer: none is on its way.
                self._may_land_late(block_id, not went or lost_answers > 1)
            if went:
                self._seen(block_id, now)
            return went

        try:
            self._twice(block_id, send, landed)
        except BodyChanged as exc:
            if not self._went_by_an_earlier(block_id, exc):
                raise
        self.refused = None  # the refusal came of the trash landed before it

    def _may_land_late(self, block_id: str, may: bool) -> None:
        """Of a delete_blocks: whether a trash of the block with no answer may land yet. The row
        says it at once, ahead of the next request, for a daemon stopped at that one."""
        if self.mode != "delete" or may == (block_id in self.late):
            return
        if may:
            self.late.append(block_id)
        else:
            self.late.remove(block_id)
        self._tell_row(self.unsent, block_id, {LATE_TRASH: self.late or None})

    def _of_an_earlier(self, block_id: str) -> bool:
        """Whether a trash of the block a call before sent may land as this one runs."""
        return self.may_go is not None and self.may_go[0]["id"] == block_id

    def _unsure_of(self, block_id: str) -> bool:
        """Whether a request before this one may have taken the block of a body to the trash."""
        return self.read is not None and (self.lost is not None or self._of_an_earlier(block_id))

    def _seen(self, block_id: str, now: dict[str, Any] | None, *,
              answered: bool = False) -> None:
        """The block in the trash (`Gone.seen`), and what that tells in the row at once: a daemon
        stopped at the next request would lose it."""
        if self.read is not None and self.gone.seen(
                block_id, now, as_read(self.read[bare(block_id)]), self.page,
                answered=answered):
            self._tell_row(self.row, block_id, self.gone.kept({}))

    def _tell_row(self, row: Journal | None, block_id: str, what: dict[str, Any]) -> None:
        """`what` is known of the block, told in the row of the call under way. A database busy or
        locked is logged, not raised, as for `_keep_landed`: a body is not left half written for
        words. The row has them once it is closed, and where it cannot be, the answer
        (`writes._untold`)."""
        if row is None:
            return
        try:
            row.sending(**what)
        except sqlite3.OperationalError:
            log.exception("body write %s: what came of the trash of block %s could not be kept",
                          row.id, block_id)

    def _gone_already(self, block_id: str) -> bool:
        """Whether a block whose trash Notion refuses, for it is in the trash or not to be found,
        went there by a request before: it is read there. First the page: the words are
        the same of a block that went there with it and comes back with it, which is
        `CutByTrash`. Not where the call has no time for these, or the page cannot be read: the
        refusal stands, and the revert again looks. Of a block that cannot be read, whether
        someone edited it is not known."""
        if not self._unsure_of(block_id) or not self.in_time(write_protocol.call_seconds(2)):
            return False
        try:
            above = body_read.in_trash(self._client, body_read.Reader(self._client), self.page)
        except Failed:
            return False
        if above is not None:
            raise body_read.cut_by_trash(self._client, above)
        now = as_it_is(self._client, block_id)
        if not now.get("in_trash") if now is not None else not self._of_an_earlier(block_id):
            return False
        self._seen(block_id, now)
        return True

    def _went_by_an_earlier(self, block_id: str, met: BodyChanged) -> bool:
        """Whether the body `met` before the trash of `block_id` is sent again is the one that
        trash leaves, by a request of the call before (`may_go`): nobody edited the rest. That
        body is given only while nothing of this call landed (`body_kept`): the block is the
        first. An edit of that block itself the body does not tell: the block does (`_seen`)."""
        if self.may_go is None or met.live is None:
            return False
        if body.render(met.live).version != self.may_go[1]:
            return False
        now = as_it_is(self._client, block_id)
        if now is not None and not now.get("in_trash"):
            return False
        self._seen(block_id, now)
        return True

    def first_may_go(self) -> bool:
        """Whether the trash of the first of the blocks left may land yet: one sent by this
        revert, its answer lost, or by one before it (`may_go`)."""
        return self.lost is not None or (
            self.may_go is not None and self.left()[:1] == [self.may_go[0]["id"]])

    def _twice(self, block_id: str, send: Callable[[], object],
               landed: Callable[[str], bool]) -> None:
        """A request that is the same sent again (`send_write`): after an answer lost, `landed`
        reads whether it did; not, it is sent once more. That once more ended
        otherwise than answered, the first may have landed late, past the read,
        or the once more before its error: `landed` is read again
        (`landed_after`). Unknown when both answers were lost and it has not landed yet.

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

        def there(why: str) -> bool | None:
            self.lost = why
            return landed(why) or None

        def stop(what: Failed | Unknown) -> None:
            self.stopped = what

        sent = send_write(send, there, times=2, again=self._client.look_before_repeat,
                          going=self._going, stopped=stop)
        if isinstance(sent, NotLanded):
            raise self._may_land(block_id, "the request was sent twice")
        self.lost = None

    def update(self, target: dict[str, Any], sent: dict[str, Any]) -> dict[str, Any]:
        """PATCH a block with `sent`, its own content; the block as Notion gives it after,
        without its children. Sent once: after an answer lost, the block is read:
        holding what was sent, done; else Unknown."""
        block_id = target["id"]
        self._look_if_paused()
        self._going()
        try:
            with as_failures():
                return self._client.update_block(block_id, sent)
        except WriteUncertain as exc:
            lost = exc.reason
        try:
            now: dict[str, Any] = read(self._client.get_block, block_id)
        except Failed as exc:
            raise Unknown(f"the answer to the update of block {block_id} was lost ({lost}) "
                          f"and the block could not be read ({exc.message})") from None
        # The block alone: one read by its id comes without its children.
        if not body.holds(now, {**_with(target, sent), "children": []}):
            raise Unknown(f"the answer to the update of block {block_id} was lost ({lost}) "
                          "and the block does not hold what was sent, yet")
        return now

    def restore(self, block_id: str, kind: str) -> None:
        """PATCH a block of the type `kind` out of the trash, the same PATCH sent again
        (`_twice`). A page goes by the endpoint of
        pages: Notion refuses it by that of blocks. Either answer names the parent, a page
        in a block the block."""
        self.takes_out = True
        patch = self._client.patch_page if kind == "child_page" else self._client.update_block

        def landed(lost: str) -> bool:
            now = self._read_lost(block_id, lost, f"taking block {block_id} out of the trash")
            return not now.get("in_trash") and self._came_back(now)

        self._twice(block_id, lambda: self._came_back(patch(block_id, {"in_trash": False})),
                    landed)

    def _came_back(self, block: dict[str, Any]) -> bool:
        """True, a `block` out of the trash; where Notion names for it another parent than it
        stood in, moved there after it was read, that is kept to be said (`astray`)."""
        kind, parent_id = parent_of(block)
        if parent_id and bare(parent_id) != bare(self.under[bare(block["id"])]):
            self.astray.append(f"block {block['id']} came back {elsewhere(kind, parent_id)}")
        return True

    def _read_lost(self, block_id: str, lost: str, sent: str) -> dict[str, Any]:
        """The block, read after the answer to `sent`, a request to move it, was lost."""
        try:
            now: dict[str, Any] = read(self._client.get_block, block_id)
            return now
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
            sent = [as_sent(c) for c in request.children]
            landed += sent
            if len(ids) != len(request.children):
                # The request landed, but the answer does not say where: no anchor
                # for the next one, no parent for the children left out, and
                # not which blocks a revert is to trash.
                if top:
                    self.made_whole = False
                raise Failed("notion_error", f"the answer to an append listed {len(ids)} of "
                             f"{len(request.children)} new blocks; the rest is not written")
            if top:
                (self.written_ids if self.made is None else self.made).extend(ids)
                self.written_whole = True
            if self.keep is not None:
                self.keep()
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
        (`_in_body`). One to the page leaves `written_whole` false where it landed or may
        have, until the caller has the ids its answer names."""
        def look() -> None:
            if parent_id != self.page and self._client.pauses() != made_at:
                self._in_body(parent_id)

        try:
            with as_failures(), before_repeat(self._client, look, also=True):
                self._look_if_paused(look)
                self._going()
                self.written_whole = parent_id != self.page
                answer = self._client.append_block_children(parent_id, request)
        except WriteUncertain as exc:
            raise Unknown(f"the answer to an append was lost ({exc.reason})") from None
        except Failed:
            self.written_whole = True  # refused: nothing of it landed
            raise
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
            self._client.look_last()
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
        of the other is not told apart. A parent listed with no children is looked at in
        the trash (`body_read.Reader.page_of`): `CutByTrash` with the page or one above it
        there."""
        if path in known:
            return known[path]
        *above, at = path  # a block of the first level is known from the answer
        parent = self._id_of(tuple(above), known, sent)
        ours = sent
        for i in above:
            ours = ours[i]["children"]
        listed, _more = body_read.Reader(self._client).page_of(self.page, parent, None)
        # A block as listed comes without its children.
        known.update({(*above, j): child["id"]
                      for j, (mine, child) in enumerate(zip(ours, listed, strict=False))
                      if body.alike([{**mine, "children": []}], [{**child, "children": []}])})
        if path not in known:
            raise BodyChanged(f"the block written at place {at + 1} in block {parent} is not "
                              "listed there (another stands in its place, or none); nothing "
                              "more is sent")
        return known[path]
