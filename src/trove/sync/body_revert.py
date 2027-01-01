"""Reverts of the writes of a body: an `append_body`, a `replace_body` and a
`delete_blocks` carried back (`unappend`, `unreplace`, `undelete`), and the
rows of the reverts of a write before, which a revert goes on from (`Reverts`).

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
(`Reverts.left_by_reverts`). The call stopped says which itself
(`body_write.Writer.then`). The revert of such a revert brings back the body
the first of its calls found (`Reverts.began`); that of the write does not go
on past it, and names the reverts to revert first (`Reverts.reverted_in_turn`). The revert of a revert that
only trashed blocks an append made, by their ids, puts that row back where it
stood by one append, journaled as one (`made`), where the body before is the
body found with that row in it at one place (`_row_out`): no block around it is
touched.

Where a revert does not put the body back, its refusal says what does. A body
before that one call does not write back, and a revert stopped with the body it
left not known, name the one way by hand (`Reverts.by_hand`), and the page history for
where `append_body` no longer follows it, and so does a revert that finds the
body edited after one broken off left a part of the body before at its end, or
all of it (`_unreplace_open`). One that finds an edit and no such part names the way that
keeps the edit (`edited`); a body one call does not read, the page history alone
(`body_write.FROM_HISTORY`); the blocks left to trash that a revert again refuses,
`delete_blocks` (`left_by_hand`).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Container, Iterator
from contextlib import contextmanager
from functools import partial
from typing import Any, overload

from trove import body, db, write_protocol
from trove.notion import NotionClient
from trove.settings import bare
from trove.sync import body_read, body_write
from trove.sync.body_write import (
    FROM_HISTORY,
    REFUSES_ANY,
    BodyChanged,
    Came,
    Pace,
    Spent,
    Way,
    Writer,
    admit_trash,
    after_read,
    appends,
    as_sent,
    asked_of,
    at_the_end,
    body_kept,
    by_parent,
    carried_out,
    carries_all,
    copy_holding,
    ended,
    expected_version,
    finished,
    fits_one_call,
    found_block,
    guarded,
    inside_copy,
    kept_before,
    or_by_hand,
    or_else,
    pruned,
    read_before,
    read_paced,
    sized,
    warned,
    within_one_call,
)
from trove.sync.write_journal import (
    PAST_KEEP,
    STOPPED,
    UNKNOWN,
    UNSENT,
    VERSION_UNKNOWN,
    Failed,
    Journal,
    Unknown,
    after_of,
    before_of,
    before_repeat,
    broke_once_sent,
    chain_aside,
    chain_of,
    lost_before,
    once_sent,
    past_keep,
    row_of,
    says_no_more,
    says_unsent,
    version_held,
)
from trove.tool_names import LIST_WRITES
from trove.version import canonical_json
from trove.write_base import Refused

# Of the blocks of a write, those to take out of the body by hand: an edit in a block goes with
# the block that holds it, at any depth. The one wording of every way that says which to take
# (`Reverts.in_pieces` says which to leave).
UNEDITED = "those nobody edited since, themselves or a block inside them, of"
# What a refusal says of a revert that keeps no version of the body it left.
NOT_KNOWN = "the body it left is not known"
# Of blocks told by their text alone.
SAME_TEXT = ("only the page history in Notion tells one from a block someone added with the same "
             "text")
# Of the writes a refusal names to revert: the one made by the revert of the one named before it.
ITS_LAST = "the write its last answer names in 'write_id'"


def as_they_stood(block_ids: list[str], siblings: dict[str, list[str]]) -> list[str]:
    """`block_ids` in the order they stood in their parents: brought out of the
    trash in that order, each to the end of its parent, they stand as before."""
    at = {bare(c): n for children in siblings.values() for n, c in enumerate(children)}
    return sorted(block_ids, key=lambda block_id: at.get(bare(block_id), 0))


def undelete(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    trashed: list[str], siblings: dict[str, list[str]], expected: str,
    reads: dict[str, int] | None, *, edited: str, dry_run: bool, since: Came,
) -> dict:
    """The revert of a delete_blocks: the blocks of it still in the trash
    (`trashed`, `as_they_stood`) out of the trash (`PATCH /v1/blocks/{id}
    {"in_trash": false}`), the body read first at `expected`, the version the last
    write to it left. `siblings`: where the blocks stood, as the delete kept it.
    `reads`: the requests reading the children of each block takes, by id, as
    the delete kept them (None: it kept none). `edited`: the way by hand where the body
    was edited since."""
    journal.open_unsent()
    writer = Writer(client, 0)
    writer.unsent = journal
    writer.mode = "restore"
    writer.until = since.at + write_protocol.CALL_SECONDS_MAX
    return guarded(conn, journal, page_id, writer, partial(
        _undelete_open, conn, client, journal, page_id, trashed, siblings, expected,
        reads or {}, writer, edited=edited, dry_run=dry_run, since=since))


def _undelete_open(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    trashed: list[str], siblings: dict[str, list[str]], expected: str,
    reads: dict[str, int], writer: Writer, *, edited: str, dry_run: bool, since: Came,
) -> dict:
    waited = since.spent(client)
    with or_by_hand(edited):
        live = read_before(conn, client, journal, page_id, expected)
    # Blocks that stood in a copy of a synced block are brought back on the page of
    # the original, not here.
    for parent_id, stood in siblings.items():
        held = found_block(live, parent_id, None)
        copy = (copy_holding(live, parent_id) if held is None
                else held[0] if body_read.is_copy(held[0]) else None)
        if copy is not None:
            raise inside_copy(copy, stood[0])
    # A block whose restore landed with its answer lost is in the body again.
    writer.old = [block_id for block_id in trashed if found_block(live, block_id, None) is None]
    # The body after holds the blocks back: priced as the body before and the
    # reads of their children the delete kept, a PATCH for each.
    children = sum(reads.get(block_id, 0) for block_id in writer.old)
    body_read.readable(live, "revert", more=children)
    within_one_call(live, live, len(writer.old), 0, "revert", waited, more=children)
    if dry_run:
        return journal.dry_run(restore=len(writer.old))
    try:
        with before_repeat(client, partial(writer.repeat_in_time, write_protocol.PATCH_COST_S),
                           also=True):
            writer.restore_old()
    except (Failed, Unknown) as exc:
        # No `left`: what the blocks back hold is not known here. A version with an
        # edit in it erases nothing: the revert again only takes blocks out of the trash.
        return ended(conn, client, journal, page_id, exc, writer, writer.progress(),
                      told=writer.sent or isinstance(exc, Unknown))
    after = finished(conn, client, journal, page_id, writer.progress(), left=live,
                      back=by_parent(writer.old[:writer.trashed], siblings))
    return {"ok": True, "write_id": journal.id, "restored": writer.trashed,
            "left": writer.old[writer.trashed:], **after}


def unappend(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    left: list[str], expected: str, *, admit: Callable[[str], None], dry_run: bool,
    since: Came, gone: int = 0, whose: str = "append", written: int | None = None,
) -> dict:
    """The revert of an append, and of a replace once its blocks are known: the
    blocks the write (`whose`) made at the top level that are still to trash
    (`left`) to the trash, as many as one call holds, the body read first at
    `expected`, the version the last write to it left. That version may hold a
    page or a database put in them before it was read: the level is that of the
    trash of all of them (`admit_trash`). `gone`: how many of the first of
    `left` may be in the trash already (`_to_trash`). `written`: 0 for a call of
    the revert that writes the body before back first (`unreplace`), which a dry
    run of it says (`_trash_some`)."""
    return _trashing(conn, client, journal, page_id, whose, partial(
        _unappend_open, conn, client, journal, page_id, left, expected,
        admit=admit, dry_run=dry_run, since=since, gone=gone, written=written))


def left_by_hand(whose: str, left: list[str]) -> str:
    """How the blocks a revert of an append or a replace (`whose`) left to trash
    (`left`) are trashed by hand, where a revert again does not take them up: the
    one text of every refusal that names them. It left none: nothing is."""
    if not left:
        return (f"the revert left none of the {whose}'s blocks to trash: nothing is to "
                "trash by hand")
    return ("to trash by hand what the revert left: read_body, then delete_blocks, with its "
            f"body_version, {UNEDITED} the {whose}'s blocks not yet trashed: {', '.join(left)}")


# Where a delete_blocks has no revert, or its revert no way on, for the blocks
# it sent to the trash: the one wording of every refusal that says so.
DELETE_FROM_HISTORY = "bring back from the page history in Notion what is left of the delete"


def delete_by_hand(blocks: list[str]) -> str:
    """How `blocks` a delete_blocks sent to the trash are brought back by hand."""
    return f"read_body, then {DELETE_FROM_HISTORY}: {', '.join(blocks)}"


def left_at_the_end(write_id: int, by: int, whole: bool) -> str:
    """What the refusal of a revert of write `write_id` says where the body before is no
    longer kept, and revert `by`, broken off, left a part of it, or all (`whole`), at
    the end of the page: what stands there, and how to go on by hand. All of it is the
    one copy Trove can name: it is not to trash. The body is not read for these words,
    so the way by that copy is only for a page nobody edited since; the row of `by`
    holds the body it found (`read_before`), all that stood before the copy."""
    return (f"this call wrote nothing, but write {by}, a revert of write {write_id} broken off, "
            f"left {'all' if whole else 'a part'} of that body at the end of the page: "
            + ("if nobody edited the page since, read_body with_ids, then "
               f"delete_blocks the blocks that stood before it, those in 'before' of write {by} "
               f"(tool {LIST_WRITES}); else {FROM_HISTORY}" if whole else FROM_HISTORY))


def unreplace(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    request: dict, stood: tuple[int | None, str] | None, *, admit: Callable[[str], None],
    since: Came, began: int, whose: str = "replace",
    part_by: tuple[int, bool] | None = None, edited: Way | None = None,
    row_out: str | None = None,
) -> dict:
    """The revert of a write by the body before it: a replace, an append
    journaled without its blocks, or a revert of either (`whose`). `request`:
    the markdown of that body, and the version the write left, as for
    `replace_body`. `began`: the row that holds that body, named where the call
    does not write it back (`Reverts.by_hand`). `part_by`: the revert of it broken off
    that left a part of that body at the end, at the version `request` gives,
    and whether that is all of it (only its read back was not made); the body
    changed since, the refusal says of the part and names that way; with no such part
    it says `edited`, the way that keeps the edit (None: there is none to say here).
    The edit met only as the first request is sent again is told the same.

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
        admit=admit, since=since, began=began, part_by=part_by, edited=edited,
        row_out=row_out))


def _trashing(conn: sqlite3.Connection, client: NotionClient, journal: Journal,
              page_id: str, whose: str, call: Callable[[Writer], dict]) -> dict:
    """The row of a revert that sends the blocks of a write (`whose`) to the
    trash, opened, and its writer, which `call` is given."""
    journal.open_unsent()
    writer = Writer(client, 0)
    writer.unsent = journal
    writer.whose = whose
    return guarded(conn, journal, page_id, writer, partial(call, writer))


def _unappend_open(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    left: list[str], expected: str, writer: Writer, *, admit: Callable[[str], None],
    dry_run: bool, since: Came, gone: int, written: int | None,
) -> dict:
    waited = since.spent(client)
    with or_else(FROM_HISTORY), or_by_hand(left_by_hand(writer.whose, left)):
        live = read_before(conn, client, journal, page_id, expected, to_trash=left[gone:])
        ours = _to_trash(live, left, gone)
    return _trash_some(conn, client, journal, page_id, live, ours, expected, writer,
                       admit=admit, dry_run=dry_run, since=since, waited=waited,
                       written=written)


def _unreplace_open(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    request: dict, stood: tuple[int | None, str] | None, writer: Writer, *,
    admit: Callable[[str], None], since: Came, began: int,
    part_by: tuple[int, bool] | None, edited: Way | None, row_out: str | None,
) -> dict:
    waited = since.spent(client)
    expected = expected_version(request)
    dry_run: bool = request["dry_run"]
    way = partial(Reverts(conn, client).by_hand, began)
    if part_by is not None:
        edited = partial(_beside_a_part, journal.reverts, *part_by, way)
    with or_else(FROM_HISTORY), or_by_hand(edited):
        live, pace = read_paced(conn, client, journal, page_id, expected, arrived=since.at)
    put_back = None if row_out is None else _row_out(live, request["markdown"], row_out)
    if put_back is not None:
        row, position = put_back
        writer.made = []
        with or_else(way):
            writer.of = sized(row, "a revert", "the blocks it puts back")
        return after_read(conn, client, journal, page_id, request, row, position, expected,
                           writer, live, replace=False, admit=None, waited=waited,
                           pace=pace, way=way)
    found = len(live) if stood is None or stood[0] is None else stood[0]
    if stood is not None and body.render(live[:found]).version == stood[1]:
        return _trash_some(conn, client, journal, page_id, live,
                           [b["id"] for b in live[found:]], expected, writer, admit=admit,
                           dry_run=dry_run, since=since, waited=waited, written=0)
    with kept_before(began):
        made, _position, expected = asked_of(request, replace=True, parse=body.parsed)
    blocks = made.blocks
    with or_else(way):
        writer.of = sized(blocks, "a revert", "the body before")
    # The markdown of this body is what a revert of this one writes back.
    carries_all(body.render(live), "the revert", way)
    return warned(_copy_then_trash(
        conn, client, journal, page_id, live, blocks, expected, writer, admit=admit,
        dry_run=dry_run, since=since, waited=waited, pace=pace, way=way, edited=edited),
        made.changed)


def _beside_a_part(undone: int | None, by: int, whole: bool, way: Callable[[], str]) -> str:
    """The `way` by hand to the body before write `undone`, with what of that body its revert
    `by`, broken off, left on the page: a part, or all (`whole`)."""
    return (f"write {by}, a revert of write {undone} broken off, left "
            f"{'all' if whole else 'a part'} of the body before at the end of the page, to "
            f"trash with the blocks that stood before it: {way()}")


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
                [*live[:at], *map(as_sent, row), *live[at:]]).version != version:
            continue
        if at == len(live):
            return row, "end"
        return row, "start" if at == 0 else {"after_block": live[at - 1]["id"]}
    return None


def _copy_then_trash(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    live: list[dict[str, Any]], blocks: list[dict[str, Any]], expected: str,
    writer: Writer, *, admit: Callable[[str], None], dry_run: bool, since: Came,
    waited: Spent, pace: Pace, way: Way, edited: Way | None,
) -> dict:
    """`blocks`, the body before a write, written at the end of the body `live`,
    read at `expected` at `pace`, then the blocks of the top level of `live` to the trash,
    from the first. `way`: the way by hand to that body (`Reverts.by_hand`), `edited`: the one where
    someone edited the body `live` before any of it was written (`unreplace`).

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
    hand (`Reverts.by_hand`); the trashes do not: as many as
    the call still holds are sent, by the price and then by the clock, and the
    rest is left for a call again (`unappend`). A stop while the body before is
    being written leaves a part of it at the end: its row says `copied` false.
    With the body it left read as that, a revert again comes here anew, that part
    among the blocks of `live`; else none takes it up
    (`Reverts.left_by_reverts`)."""
    above = admit_trash(live, live, admit, journal, client)
    after = [*live, *blocks]
    known = {b["id"]: b["children"] for b in live if "children" in b}
    with or_else(way):
        sent = appends(blocks)
        within_one_call(live, after, sent.patches, 0, "revert", waited, more=sent.finds,
                         long=sent.long, above=above, known=known, pace=pace)
    ours = [b["id"] for b in live]
    taken = _trashes_in_one_call(live, ours, waited, above, after=after, patches=sent.patches,
                                 more=sent.finds, long=sent.long, known=known)
    if dry_run:
        return _dry_trashing(journal, writer.of, taken, len(ours) - taken)
    writer.there = set(map(bare, ours))
    writer.copied, writer.way = False, way
    # All of them are still to erase: before a request is sent again each must be
    # in the body as it was read (`body_kept`), as for a replace.
    writer.old = ours
    try:
        with body_kept(conn, client, page_id, expected, writer, live, revert=True):
            writer.append(page_id, blocks, {"type": "end"}, writer.tree)
        with once_sent():
            now = body_read.whole(conn, client, page_id, body_read.Reader(client, known=known))
        if not body.alike([*live, *writer.tree], now):
            raise BodyChanged(
                "the body read once the body before was written at its end is not the one "
                "that leaves: someone edited it meanwhile, or Notion keeps the text in "
                "another form; none of the blocks before it was sent to the trash")
        # Only a block that is in the body just read goes to the trash from it.
        _to_trash(now, ours, 0, told=True)
    except (Failed, Unknown) as exc:
        if isinstance(exc, BodyChanged):
            # The way by hand goes by what the row of this call says it wrote.
            journal.update(after_json=canonical_json(writer.progress()))
            writer.edited = exc.beside(edited)
        return ended(conn, client, journal, page_id, exc, writer, writer.progress(),
                      told=writer.sent or isinstance(exc, Unknown),
                      left=[*live, *writer.tree], known=known)
    version = body.render(now).version
    writer.old, writer.rest = ours[:taken], ours[taken:]
    writer.copied = True
    journal.update(after_json=canonical_json(writer.progress()), version_after=version)
    return _trash_taken(conn, client, journal, page_id, now, version, writer, since)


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
    (`Writer.told`), the body before written back before this read: `live` is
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
    live: list[dict[str, Any]], ours: list[str], expected: str, writer: Writer, *,
    admit: Callable[[str], None], dry_run: bool, since: Came, waited: Spent,
    written: int | None = None,
) -> dict:
    """`ours`, blocks of the top level of the body `live` read at `expected`, to
    the trash from the first, as many as one call holds; the rest is left for a
    call again. `written`: what a dry run says the call writes (`blocks`), for
    a revert that may write (`unreplace`); None: it says nothing of it."""
    there = {bare(b["id"]): b for b in live}
    targets = [there[bare(block_id)] for block_id in ours]
    above = admit_trash(targets, live, admit, journal, client)
    # Not one fits: the read of the body alone takes the call.
    with or_else(FROM_HISTORY):
        taken = _trashes_in_one_call(live, ours, waited, above)
    writer.old, writer.rest = ours[:taken], ours[taken:]
    if dry_run:
        return _dry_trashing(journal, written, taken, len(writer.rest))
    return _trash_taken(conn, client, journal, page_id, live, expected, writer, since)


def _dry_trashing(journal: Journal, written: int | None, taken: int, left: int) -> dict:
    """The answer of a dry run of a revert that sends blocks to the trash, its
    row ended: the blocks the call would write (`written`; None: it says nothing
    of it), those it would trash (`taken`) and those it would leave (`left`)."""
    return journal.dry_run(**({} if written is None else {"blocks": written}),
                           trash=taken, left=left)


def _trash_taken(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    kept: list[dict[str, Any]], expected: str, writer: Writer, since: Came,
) -> dict:
    """The blocks a revert took for this call (`writer.old`) to the trash, while
    the call has time for each, out of the body `kept`, which stands at
    `expected`; the answer of the revert, with those it left. An edit someone made, met as a
    request is sent again, is told the way the next revert will tell (`left_by_hand`)."""
    writer.until = since.at + write_protocol.CALL_SECONDS_MAX
    with body_kept(conn, client, page_id, expected, writer, kept, revert=True):
        return carried_out(conn, client, journal, page_id, [], None, writer, kept=kept,
                           edited=lambda: left_by_hand(writer.whose, writer.left()))


def _trashes_in_one_call(live: list[dict[str, Any]], blocks: list[str], waited: Spent,
                         above: Spent, *, after: list[dict[str, Any]] | None = None,
                         patches: int = 0, more: int = 0, long: int = 0,
                         known: Container[str] = ()) -> int:
    """How many of `blocks` of the top level of `live`, from the first, one
    call sends to the trash: the most whose requests fit in it
    (`within_one_call`): the read before and the DELETEs, no read after.
    Refused when not one fits. With the body before written first (`after`,
    `patches`, `more`, `long`, `known`: its requests, which the caller found to fit)
    none may fit: the trashes are left for a call again."""
    for count in range(min(len(blocks), write_protocol.trashes_max()), 0, -1):
        if fits_one_call(live, after, patches, count, (waited + above).seconds, more=more,
                          long=long, known=known):
            return count
    if blocks and after is None:
        within_one_call(live, None, 0, 1, "revert", waited, above=above)
    return 0


def unappended_at(conn: sqlite3.Connection, client: NotionClient, page_id: str,
                  versions: list[str]) -> str | None:
    """The version of the body as read now, where it is one of `versions`, those a
    revert of an append whose outcome is not known can have left (`_either`);
    else None. A read Notion fails is `Failed`, raised."""
    now = body.render(body_read.whole(conn, client, page_id)).version
    if now not in versions:
        body_write.copy_behind(conn, page_id, now)
        return None
    return now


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
    live = body_read.whole(conn, client, page_id)
    now = body.render(live).version
    order = as_they_stood(trashed, siblings)
    back = [block_id for block_id in order if found_block(live, block_id, None) is not None]
    if (body.render(pruned(live, set(map(bare, trashed)))).version != version
            or back != order[:len(back)]
            or not at_the_end(live, page_id, by_parent(back, siblings))):
        body_write.copy_behind(conn, page_id, now)
        return None
    return order[len(back):], now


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
        live = body_read.whole(conn, client, page_id)
    except Refused:
        return False, None, None
    there = [block_id for block_id in blocks if found_block(live, block_id, None) is not None]
    now = body.render(live).version
    return now == version and len(there) == (len(blocks) if in_body else 0), there, now


def moved_blocks(progress: Any) -> bool:
    """Whether the `after_json` of a write of a body says that a block of it
    landed: one written, or one sent to the trash."""
    return isinstance(progress, dict) and bool(
        progress.get("written") or progress.get("trashed"))


class ChangedSince(Failed):
    """The body is not one that a revert whose outcome is not known can have left."""

    def __init__(self, message: str) -> None:
        super().__init__("version_conflict", message)


class _Astray(Exception):
    """The journal does not lead on from the write `write_id`: `why`, what is wrong in it."""

    def __init__(self, write_id: int, why: str) -> None:
        super().__init__(write_id, why)
        self.write_id = write_id
        self.why = why


def _to_revert(row: sqlite3.Row, progress: Any) -> bool:
    """Whether the write of a body `row`, ended with `progress` in its row, is there to revert:
    done, or failed once a block of it landed, or may have."""
    return row["state"] != "failed" or broke_once_sent(row) or moved_blocks(progress)


def _moved_a_block(row: sqlite3.Row) -> bool:
    """Whether the revert `row` moved a block of the body, or may have, by what its row says of
    its blocks. One whose daemon stopped once all was done did, though its row may not say what
    (`Reverts._close_stopped`), but where it says that no request went (`UNSENT`). One that says
    no more what it did (`says_no_more`) may have, where it left a version of the body."""
    return broke_once_sent(row) or _names_moved(row) \
        or (row["reason"] == STOPPED and not says_unsent(row)) \
        or (row["version_after"] is not None and says_no_more(row))


def _names_moved(row: sqlite3.Row) -> bool:
    """Whether the revert `row` says of a block that it moved it: wrote it, sent it to the trash,
    or, the revert of a delete_blocks, took it out of there."""
    progress = after_of(row)
    return moved_blocks(progress) or bool(progress.get("restored_ids"))


def _moved_the_body(row: sqlite3.Row) -> bool:
    """Whether the body stands by the revert `row`, one that ended: the one rule for all that
    ask which revert of a write was the last to move the body. One that failed with no block
    moved left it as the one before did, whatever its row keeps; the blocks it had `left` stand
    for the next all the same (`Reverts._left_unmoved`). One whose daemon stopped is told by the
    body as read, with the version of it (`Reverts._close_those_stopped`): with none in its row
    yet, by the blocks alone; so is one whose state cannot be read (`Reverts._ended_reverts`)."""
    if isinstance(row["state"], bytes) or row["version_after"] is None and row["reason"] == STOPPED:
        return _names_moved(row)
    return _moved_a_block(row) or row["state"] != "failed"


def _may_have_moved(row: sqlite3.Row, found: str | bytes | None) -> bool:
    """Whether the revert `row`, which names no block the next goes on from, may have moved one
    all the same before a later one found the body at `found`. Not where it found the body at that
    version too, nor where it says that no request of it went. Where it found another, and sent
    one, something moved the body between the two: that request may have landed once its row was
    closed. With one of the versions not known, it is told by the rest of its row: it may have
    where that is gone, or its state cannot be read."""
    at = row["version_before"]
    if isinstance(at, str) and at == found:
        return False
    return past_keep(row) or says_no_more(row) or not says_unsent(row) and (
        isinstance(row["state"], bytes) or isinstance(at, str) and isinstance(found, str))


def names_all_made(row: sqlite3.Row) -> bool:
    """Whether the row of a write of a body names every block that made at the top level (`made`):
    not where an answer did not say which those were, nor where the row failed before rows said
    whether it was so (`made_whole`)."""
    progress = after_of(row)
    return isinstance(progress.get("made"), list) \
        and bool(progress.get("made_whole", row["state"] == "done"))


def _may_have_written(row: sqlite3.Row) -> bool:
    """Whether the write `row` of a body wrote a block, or may have. Its row says how many
    landed, `written`, but for a request whose answer was lost, and for one its daemon broke
    after (`broke_once_sent`). With no such count, that of a call under way or of one whose
    daemon stopped says only that no request went (`UNSENT`); so does one past the keep, or it
    says nothing at all. Of one whose state or whose `after_json` cannot be read (`says_no_more`)
    it is not known."""
    if row["state"] in ("refused", "dry_run") or says_unsent(row):
        return False
    progress = after_of(row)
    if past_keep(row) or progress.get("written") or broke_once_sent(row) \
            or says_no_more(row) or isinstance(row["state"], bytes):
        return True
    return row["state"] == UNKNOWN or "written" not in progress and (
        row["state"] == "pending" or row["reason"] == STOPPED)


def _gone(kept: dict[str, Any], version: str, left: list[str]) -> int:
    """How many of the first of `left`, the blocks the revert whose row keeps `kept` left to
    trash, may be in the trash already with the body at `version` (`_to_trash`): one where the
    answer to its last trash was lost and the body is as with that trash landed, the second of
    the `versions` it keeps; none otherwise. Any of them for a row journaled before `left` was
    kept: `left` is all the append made, of which what it trashed is no longer in the body."""
    if "left" not in kept:
        return len(left)
    versions = kept.get("versions") or []
    return int(len(versions) == 2 and version == versions[1])


def _may_land_yet(left: list[str], since: list[str]) -> bool:
    """Whether the last request of a revert whose answer was lost may land yet: it was for the
    first of `left`, the blocks that revert left to carry back, and a revert after it that read the
    body found that one not carried back, among its own (`since`). A body read then is not the
    last that revert can have left."""
    return bool(left) and bare(left[0]) in map(bare, since)


def _after(write_id: int, by: int) -> int:
    """`by`, by the journal a revert of write `write_id`, or what undid one. No write leaves a
    row of a revert made before what it reverts: with such rows, that undo one another, there is
    no way down (`_Astray`)."""
    if by <= write_id:
        raise _Astray(write_id, "journal names below that one a revert made before the write "
                                "it reverts")
    return by


class Reverts:
    """The rows of the reverts of one write in the journal: what of the write is
    still to carry back, and at which version of the body (`left_by_reverts`),
    and the row whose body before a revert brings back (`began`).

    `aside`: a journal to read and close the rows in, in place of that of `conn`
    (`reverted_in_turn`)."""

    def __init__(self, conn: sqlite3.Connection, client: NotionClient,
                 aside: sqlite3.Connection | None = None) -> None:
        self._db = conn
        self._conn = conn if aside is None else aside
        self._client = client

    def _taken_up(self, write_id: int, by: int, kept: dict[str, Any], page_id: str,
                  made: list[str], version: str, left: list[str],
                  siblings: dict[str, list[str]] | None, *,
                  in_body: bool, whose: str = "append") -> tuple[list[str], str] | None:
        """Where revert `by` of write `write_id`, whose row keeps `kept`, left its body unread
        (`unknown`), the body as read now, if that revert can have left it: what
        of the write is still to carry back and its version. The revert of an
        append, by the versions its row keeps (`versions`); of a delete_blocks
        (`siblings`, where its blocks stood), by the body the delete left,
        `version`. A row with neither: None, the caller refuses as before. A body
        neither can have left is `version_conflict`; one Notion does not read,
        `Failed`; nothing is sent either way."""
        if in_body:
            versions = kept.get("versions")
            if not versions:
                return None
            now = unappended_at(self._db, self._client, page_id, versions)
            if now is not None:
                return left, now
            still = f"the first of these may be in the trash already; " \
                    f"{left_by_hand(whose, left)}"
        elif siblings is None:
            return None  # journaled before where its blocks stood was kept
        else:
            taken = undeleted_at(self._db, self._client, page_id, made,
                                            siblings, version)
            if taken is not None:
                return taken
            still = ("the delete's blocks to carry back (the first may have landed already): "
                     + ", ".join(block_id for block_id in made if block_id in left))
        raise ChangedSince(
            f"the body has changed since write {by}, a revert of write {write_id} whose "
            f"outcome is not known: read it again with read_body; nothing was written; {still}")

    @overload
    def left_by_reverts(self, write_id: int, page_id: str, made: list[str], version: str,
                         by_hand: Callable[[list[str]], str], *, since: Came, in_body: bool,
                         siblings: dict[str, list[str]] | None = None,
                         whose: str = "append") -> tuple[list[str], str, int]: ...

    @overload
    def left_by_reverts(self, write_id: int, page_id: str, made: None, version: str,
                         by_hand: Callable[[list[str]], str], *, since: Came, in_body: bool,
                         siblings: dict[str, list[str]] | None = None,
                         whose: str = "append", began: int | None = None,
                         lost_start: str | None = None,
                         ) -> tuple[list[str] | None, str, int]: ...

    def left_by_reverts(self, write_id: int, page_id: str, made: list[str] | None,
                         version: str, by_hand: Callable[[list[str]], str], *,
                         since: Came, in_body: bool,
                         siblings: dict[str, list[str]] | None = None,
                         whose: str = "append", began: int | None = None,
                         lost_start: str | None = None,
                         ) -> tuple[list[str] | None, str, int]:
        """What of write `write_id` (an append or a replace, `whose` blocks to
        trash, or a delete_blocks, its blocks to restore) is still to carry back,
        and the version of the body to find it at: those the last revert of it
        that may have moved the body left (`left`), at the version it left; with
        none, `made` at the version the write left. `made` None: a replace, whose
        blocks are told from the body, not from its row (`unreplace`).
        Which of them moved the body, or may have, is one rule for all that ask (`_moved_the_body`):
        one that failed with no block moved is passed over, and the version is that of the one
        before it. What it had `left` is that of the one before too, or `made`; with `made`
        None no other row may name those blocks, and they are taken from its own
        (`_left_unmoved`). Its body after `unknown`, such a one after it, which read that
        body with the request that had no answer landed, says what stood in it and its version;
        with none, or that request not landed by then (`_may_land_yet`), the body is read now and
        taken up from where that revert can have left it (`_taken_up`); else, or
        its body after not known otherwise, refused: the caller is told what to do
        by hand with the blocks left (`by_hand`). Last, how many of the first of the blocks to
        trash may be in the trash already (`_gone`). `since`: the call; the body read to close
        a row is read by it alone, that of `_taken_up` by a call made again too.

        The last such revert of a replace may have stopped before the body before
        stood written back and read (`copied` false in its row:
        `_copy_then_trash`): a part of that body stands at the end, or
        none. With the version of the body it left known, no blocks are left and
        that version is given: the body before is written whole anew after all
        that stands there, the part among it (`unreplace`). Its body
        after not known, no revert takes it up: refused, with the way by hand
        (`Reverts.by_hand`) from the row that holds the body before, `began`. Where
        no row does any more, `lost_start` is the version of that body (`lost_start`),
        and the way is the page history.

        A revert left `pending`, or closed `unknown` as its daemon stopped
        (`close_stopped`), was under way when its daemon stopped (writes of
        bodies go one at a time, and this revert is one: no other of this process
        is under way now). One
        whose row still says that no request of it went (`UNSENT`) moved
        nothing: it is closed `failed` with no read of the body, and passed
        over; the revert goes on from the one before it, and a body changed
        since is its `version_conflict`. A row that does not say so (one
        journaled before rows did, or one that sent a request) goes by the rest
        of this. With the
        body as the reverts before it left it, and each of their `left` in the
        body (`in_body`: the blocks of an append) or none (those of a delete),
        it moved nothing: it is closed `failed` and passed over. Else it may
        have moved the body: it is closed `unknown`, its body after not known,
        with what the reverts before it left, or, none of them having left blocks
        to trash (a replace), with `copied` false; so it is refused, now and after.
        But for one that left nothing to carry back, told by the body read being
        the one before the write (below, and `_close_stopped`): the blocks it had
        to trash not known (a replace, none left by a revert before), that is
        told with no block to look for.
        A read of the body Notion fails leaves it as it was, looked at again.

        One that had written the body before back kept that in its row before its
        first trash (`copied`, its own `left`, the version of that body), and these
        stay its own. The body at that version with each of those blocks in it, it
        trashed none: it is closed `failed`, and the next revert goes on from it.
        The body with none of those blocks in it, and the one before the write (at
        the `version_before` of the row the revert of the write begins from:
        `began`, else the write), it trashed them all: it is closed `failed` too,
        with none left at the version of the body read, and the next revert is
        done with nothing to trash, where the row keeps the body it read
        (`_close_stopped`). Else it is closed
        `unknown`, and that revert is refused with those blocks: it was stopped
        before or while it sent them to the trash. The call that closes it has
        read the body and names those of them still in it; one after reads no
        body, and names all of them, of which any number of the first may be in
        the trash (`_stopped_trashing`). The same holds, and is said, of a revert
        stopped before or while it trashed the blocks of an append, or those of a
        replace whose old blocks all stood, with the blocks the reverts before it
        had left. A revert that ended by itself, the body it
        left not known, is not said to have been stopped: its row tells what it
        left, and the refusal names that.

        One closed `unknown` with `copied` false and nothing else kept nothing of
        its own: it may have been writing the body before back, or, the blocks
        before the write all standing, only trashing those of the write
        (`unreplace`). The refusal says of it no more than that.
        Such a one is not closed so where the body read is the one before the
        write and its row keeps the body it read, at the version it went on
        from: nothing is left to carry back, whichever way the body came to be
        so, and the row does not tell which. It only trashed, and trashed all
        the write made; or it wrote the body before back whole with no block to
        trash after it (the write had left an empty body) and stopped before
        its row kept that; or the body was brought to the one before the write
        by hand since. It is closed `failed` with none left and no `copied`,
        and the next revert is done with nothing to write and nothing to trash
        (`_close_stopped`)."""
        # The version of the body before the write: where its blocks are of the
        # body, a revert stopped that left none of them left that body.
        before = None if not in_body else lost_start or self._row(
            write_id if began is None else began)["version_before"]
        in_the_body = self._close_those_stopped(write_id, page_id, made, version, before,
                                                since=since, in_body=in_body)
        last, unmoved = self.last_revert(write_id, made is not None), self._left_unmoved(write_id)
        if last is None:
            return unmoved[0] if made is None and unmoved else made, version, 0
        left, by = last[1].get("left"), last[0]["id"]
        after = version_held(last[0]["version_after"])
        if last[1].get("copied") is False:
            if after not in (None, VERSION_UNKNOWN):
                assert made is None  # only the revert of a replace writes a body back
                return None, after, 0
            # A row that ended by itself says what it wrote; one closed for a daemon
            # stopped keeps nothing, and may have written none: it only trashed.
            how = ("stopped before it had the body before written back and read"
                   if "written" in last[1] else
                   "was stopped under way (its row keeps nothing of what it did: blocks "
                   "sent to the trash, or a part of the body before written back)")
            raise Refused(
                "invalid_value",
                f"write {write_id} was reverted in part by write {by}, which {how}, and "
                f"{NOT_KNOWN}: "
                + (FROM_HISTORY if lost_start is not None
                   else self.by_hand(write_id if began is None else began)),
            )
        if left is None:  # journaled before `left` was kept: all the append made
            assert made is not None
            left = made
        if after == VERSION_UNKNOWN and unmoved is not None \
                and (read := unmoved[1]) not in (None, VERSION_UNKNOWN) \
                and not _may_land_yet(left, unmoved[0]):
            return unmoved[0], read, 0  # the body `by` left, which that one read, with these in it
        if after == VERSION_UNKNOWN:
            with since.reads_body(self._client):
                taken = self._taken_up(write_id, by, last[1], page_id, made or [], version,
                                       left, siblings, in_body=in_body, whose=whose)
            if taken is not None:
                return (*taken, _gone(last[1], taken[1], left))
        if after is None or after == VERSION_UNKNOWN:
            # Closed for a daemon stopped, here or at a call before: the one `unknown`
            # left here. `_taken_up` has answered for a row with versions of its
            # own, and for that of a delete but where its row holds no version any more.
            stopped_at = in_body and last[0]["state"] == UNKNOWN
            raise Refused(
                "invalid_value",
                f"write {write_id} was reverted in part by write {by}, "
                + (self._stopped_trashing(
                    left, in_the_body.get(by), by_hand,
                    "the blocks that stood before the body before, written back whole"
                    if last[1].get("copied") else f"the blocks of the {whose}")
                   if stopped_at else
                   f"and {NOT_KNOWN}: {by_hand(left)}"),
            )
        return left, after, _gone(last[1], after, left)

    def left_of_a_body(self, row: sqlite3.Row, began: sqlite3.Row, page_id: str, whose: str, *,
                       since: Came) -> tuple[list[str] | None, str, int]:
        """`left_by_reverts` of the write `row` undone by the body before it, which the row
        `began` holds (`began`). Of a body that is lost the version alone is known."""
        lost = self.lost_start(row, began)
        if lost is None and not isinstance(before_of(began), str):
            lost = began["version_before"] or VERSION_UNKNOWN
        return self.left_by_reverts(
            row["id"], page_id, None, row["version_after"], partial(left_by_hand, whose),
            since=since, in_body=True, whose=whose, began=began["id"], lost_start=lost)

    @contextmanager
    def reverted_in_turn(self, journal: Journal, row: sqlite3.Row, page_id: str, *,
                         since: Came) -> Iterator[None]:
        """The revert of write `row` inside, refused as the body is not as the write or its
        reverts left it: where reverts made since moved it on, those of `row` reverted in turn
        or, `row` a revert itself, others of the write it reverted or of one above, it is so
        though nobody edited the body, and the refusal names those to revert (`_back_before`),
        this one last or undone with the last. That is said only of the body the last of them
        left, from which the first named goes on. Edited since, or that body not known, the
        reverts lead nowhere, and the way is by hand, to the body before `row`
        (`Reverts.by_hand`). Where the body came to be as the write left it, no matter how, the
        revert inside goes on.

        The search for these words closes the reverts whose daemon stopped, by the body as read
        now, in rows set aside (`chain_aside`) and not in the journal: a request of one may land
        yet, and only a revert that goes on from it is to say how it ended."""
        try:
            yield
        except _Astray as exc:  # a row this call read before is gone since
            raise Refused("invalid_value", f"write {row['id']} cannot be reverted: the journal "
                          f"holds no row of write {exc.write_id} any more; nothing was written: "
                          f"read_body, and {FROM_HISTORY}") from None
        except BodyChanged:
            with chain_aside(self._conn, row["id"]) as aside:
                Reverts(self._db, self._client, aside)._told_in_turn(
                    journal, row, page_id, since=since)
            raise

    def way_by_hand(self, row: sqlite3.Row) -> tuple[str | None, str]:
        """What is said where the body before the write `row` is lost (None: a row holds it), and
        the way to it by hand."""
        began = self.began(row)
        lost = self.no_start(row) if self.lost_start(row, began) is not None \
            else None if isinstance(before_of(began), str) else lost_before(began["id"])
        return lost, FROM_HISTORY if lost is not None else self.by_hand(began["id"])

    def _told_in_turn(self, journal: Journal, row: sqlite3.Row, page_id: str, *,
                      since: Came) -> None:
        """The refusal of the revert of write `row` that other reverts are to go before, or in
        place of (`reverted_in_turn`), raised; nothing where there are none."""
        astray = None
        try:
            named = self._back_before(row, page_id, since=since)
        except _Astray as exc:
            named, astray = [], exc
        if named == [row["id"]]:
            return  # it goes on, or nothing but an edit keeps it from that
        lost, way = self.way_by_hand(row)
        turned = f"the reverts of write {row['id']} were reverted in turn" \
            if named[-1:] == [row["id"]] or row["reverts"] is None else \
            f"reverts made since write {row['id']} have moved the body on"
        if astray is not None:
            raise Refused("invalid_value", f"{turned}, by write {astray.write_id}, and the "
                          f"{astray.why}; nothing was written: {way}") from None
        if not named:
            raise Refused("invalid_value", f"{turned}, and none of them leads back to it; "
                          f"nothing was written: {way}") from None
        assert named[0] is not None
        lowest = self._row(named[0])
        try:
            left, version, gone = self.left_of_a_body(
                lowest, self.began(lowest), page_id, "revert", since=since)
        except Refused:
            last = self.last_revert(lowest["id"], False)
            assert last is not None  # it is of that one that the body is not known
            raise Refused("invalid_value", f"{turned}, the last by write {last[0]['id']}, and "
                          f"{NOT_KNOWN}; nothing was written: {way}") from None
        except Failed as exc:
            if exc.code != "version_conflict":
                raise
            last = self.last_revert(lowest["id"], False)
            assert last is not None
            raise BodyChanged(
                f"the body has changed since write {last[0]['id']}, whose outcome is not "
                f"known, and {turned}; nothing was written: {way}"
            ) from None
        unsure = self.put_back_unknown(lowest["id"])
        try:
            with or_by_hand(way):
                live = read_before(self._db, self._client, journal, page_id, version,
                                   to_trash=(left or [])[gone:])
                _to_trash(live, left or [], gone)
        except BodyChanged:
            if unsure is None:
                raise
            raise Refused("invalid_value", f"{turned}, the last by write {unsure}, and "
                          f"{NOT_KNOWN}; nothing was written: {way}") from None
        if lost is not None:  # The last of the reverts named would have none to put back.
            raise Refused("invalid_value",
                          f"{turned}; {lost}; nothing was written: {way}") from None
        told = ", then ".join(ITS_LAST if n is None else f"write {n}"
                              for one in named for n in self._in_the_journal(one))
        raise Refused(
            "invalid_value", f"{turned}, and this one does not go on from what they left; "
            f"nothing was written: revert {told}, {'each ' if len(named) > 1 else ''}again "
            "until its answer names no block in 'left'"
            + ("" if named[-1] == row["id"] else f"; that undoes write {row['id']} as well")
        ) from None

    def _in_the_journal(self, write_id: int | None) -> list[int | None]:
        """What to revert for the revert `write_id`, one of those to name (`_back_before`), to be
        reverted by the journal as it stands: itself, but for one that the search closed aside
        alone (`reverted_in_turn`), which has no revert yet. Of that one, the write it reverts,
        to the end, and then the write that ends it."""
        if write_id is not None and row_of(self._db, write_id) != self._row(write_id):
            return [self._row(write_id)["reverts"], None]
        return [write_id]

    def _row(self, write_id: int) -> sqlite3.Row:
        row = row_of(self._conn, write_id)
        if row is None:
            raise _Astray(write_id, "journal holds no row of that one")
        return row

    def _undone_with_a_later(self, row: sqlite3.Row) -> None:
        """The refusal of the revert of `row`, one of the calls of a revert, where the body stands
        as the first of them found it: a later call was reverted to its end since, with what `row`
        did, though its own row is not marked so. Where that one was reverted too, and put back,
        the last that did it is the one to revert."""
        for by, later in db.rows_read(
                self._conn, "SELECT reverted_by, id FROM writes WHERE "
                "reverts = ? AND id > ? AND reverted_by IS NOT NULL ORDER BY reverted_by "
                "LIMIT 1", (row["reverts"], row["id"])):
            last = by
            while (undid := self._row(last)["reverted_by"]) is not None \
                    and (again := self._row(_after(last, undid))["reverted_by"]) is not None:
                last = _after(undid, again)
            raise Refused(
                "invalid_value",
                f"write {row['id']} is already reverted by write {by}, as write {later}, which "
                f"went on from it, was; nothing was written: revert write {last} to do both again"
            ) from None

    def _back_before(self, row: sqlite3.Row, page_id: str, *, since: Came) -> list[int | None]:
        """The writes to revert, in this order, for what `row` did to be undone, the last of
        them `row` or one it is undone with; none: no reverts lead there. None among them: the
        write the revert of the one before it makes (`ITS_LAST`).

        Of a revert that none of its own keeps from it, that is for the body to be as the write it
        reverted left it: a later call of it (`_in_force`) took up what it had left and is
        reverted in its place. Where the body has moved on above that write, it is first to be as
        that call left it. Where the body is so already, `row` is undone
        (`_undone_with_a_later`)."""
        first, undone = self._first(row["id"], page_id, since=since), row["reverts"]
        if undone is None or first:
            return [*first, row["id"]]
        last = self._in_force(undone)
        if last is None and not self._since_reverted(undone):
            return [row["id"]]
        chain = chain_of(self._conn, undone)
        standing = self._standing(chain[0]["id"], page_id, since=since)
        moved = [one[0] for one in map(self._in_force, (one["id"] for one in chain)) if one]
        newest = max(moved, key=lambda one: one["id"], default=None)
        if newest is not None and newest["reverts"] == row["id"]:
            return [row["id"]]  # its own revert was the last to move the body, and goes on
        if undone in standing:
            named = self._down_to(undone, page_id, since=since)
            if named:
                return named
            self._undone_with_a_later(row)
            return [row["id"]]
        if last is None:
            return []
        by = last[0]["id"]
        left = self._first(by, page_id, since=since) if by in standing \
            else self._left_as(by, standing, page_id, since=since)
        if left is None:
            # One that failed says no more, past the keep, whether it moved the body on.
            unsaid = any(one["state"] == "failed" and past_keep(one) for one in chain)
            return [row["id"]] if unsaid else []
        return [*left, by]

    def _standing(self, write_id: int, page_id: str, *, since: Came) -> set[int]:
        """The write `write_id`, the first of its chain, and those below it that the body stands
        by as it is: the last revert in force of each, or, with none, the one that put the body
        back as that one left it (`_since_reverted`)."""
        standing: set[int] = set()
        while write_id and write_id not in standing:
            standing.add(write_id)
            self._closed_below(write_id, page_id, since=since)
            last = self._in_force(write_id)
            write_id = self._since_reverted(write_id) if last is None else last[0]["id"]
        return standing

    def _left_as(self, write_id: int, standing: set[int], page_id: str, *, since: Came,
                 ) -> list[int | None] | None:
        """The writes to revert, in this order, for the body to be as `write_id` left it
        (`standing`: those it stands by now); None: no reverts lead there. A revert that undid
        another to its end left the body as the write that one reverted had."""
        while write_id not in standing:
            undone = self._row(self._row(write_id)["reverts"])
            above = undone["reverts"]
            # A revert is made after what it reverts: only a row spoiled says otherwise.
            if above is None or above >= write_id or undone["reverted_by"] != write_id:
                return None
            write_id = above
        return self._down_to(write_id, page_id, since=since)

    def _first(self, write_id: int, page_id: str, *, since: Came) -> list[int | None]:
        """The writes below write `write_id` to revert, in this order, before its own revert
        goes on; none: it goes on, or nothing but an edit keeps it from that. None among them:
        the write the revert of the one before it makes (`ITS_LAST`).

        Its last revert left it undone in part: where that one was reverted in turn, in part or
        whole, the blocks it left are others now, and it is to be reverted whole. With no such
        one the body is to be as the last revert of a revert of the write left it (`_down_to`)."""
        self._closed_below(write_id, page_id, since=since)
        last = self._in_force(write_id)
        if last is None:
            return self._anew(write_id, page_id, since=since)
        by = last[0]["id"]
        first = self._first(by, page_id, since=since)  # which closes those of it stopped
        if self._in_force(by) is not None or self.begun_anew(by):
            return [*first, by]
        return []

    def _down_to(self, write_id: int, page_id: str, *, since: Came) -> list[int | None]:
        """The writes to revert, in this order (`_first`), for the body to be as the revert
        `write_id`, done, left it: the one in force that undid it, in part or whole, and those
        before which that one's own does not go on. Where that one has no revert, its daemon
        stopped once all was done or the body it left not known, `write_id` is reverted to the
        end, and then the write that ends it."""
        self._closed_below(write_id, page_id, since=since)
        last = self._in_force(write_id)
        if last is not None:
            row, kept = last
            left_at = version_held(row["version_after"])
            if not _to_revert(row, kept) or left_at in (None, VERSION_UNKNOWN):
                return [write_id, None]
            return [*self._first(row["id"], page_id, since=since), row["id"]]
        return self._anew(write_id, page_id, since=since)

    def _anew(self, write_id: int, page_id: str, *, since: Came) -> list[int | None]:
        """`_down_to` the revert that put the body back as write `write_id` left it
        (`_since_reverted`), no revert of the write since moving it on; none with no such one."""
        by = self._since_reverted(write_id)
        return self._down_to(_after(write_id, by), page_id, since=since) if by else []

    def _in_force(self, write_id: int) -> tuple[sqlite3.Row, dict[str, Any]] | None:
        """The last revert of write `write_id` to move the body (`_moved_by_reverts`), whether or
        not it left what one after it takes up (`last_revert`)."""
        last = next(self._moved_by_reverts(write_id), None)
        if last is not None:
            _after(write_id, last[0]["id"])
        return last

    def _closed_below(self, write_id: int, page_id: str, *, since: Came) -> None:
        """The reverts of `write_id`, a write of a body or a revert, whose daemon stopped, closed
        as its own revert would (`left_by_reverts`)."""
        row = self._row(write_id)
        if row["op"] in ("append_body", "replace_body") or row["reverts"] is not None:
            began = self.began(row)
            made = None if self.begun_anew(write_id) else after_of(row).get("made")
            self._close_those_stopped(
                write_id, page_id, made, row["version_after"],
                self.lost_start(row, began) or began["version_before"],
                since=since, in_body=True)

    def _close_those_stopped(self, write_id: int, page_id: str, made: list[str] | None,
                             version: str | None, before: str | None, *, since: Came,
                             in_body: bool) -> dict[int, list[str] | None]:
        """The reverts of write `write_id` whose daemon stopped, closed by the body as read now
        (`left_by_reverts`, whose `made`, `version` and `in_body` these are; `before`: as for
        `_close_stopped`). Of those that may have moved the body, by row, the blocks each had
        left that are in the body as just read; None, that body not read."""
        in_the_body: dict[int, list[str] | None] = {}
        for row in db.rows_read(
            self._conn, "SELECT id, after_json, version_after FROM writes "
            f"WHERE reverts = ? AND (state = 'pending' OR (state = '{UNKNOWN}' AND reason = ?)) "
            "ORDER BY id", (write_id, STOPPED)
        ):
            own = after_of(row)
            if isinstance(own, dict) and own.get(UNSENT):
                # It sent no request: it moved nothing, whatever the body reads now.
                stopped = Journal(self._conn)
                stopped.id = row["id"]
                stopped.close("failed", reason="not_landed")
                continue
            if isinstance(own, dict) and own.get("copied"):
                moved, there = self._close_stopped(
                    since, row["id"], page_id, own["left"], row["version_after"], in_body=True,
                    unmoved=STOPPED, before=before)
            else:
                earlier = self.last_revert(write_id, made is not None, below=row["id"])
                left = made if earlier is None or earlier[1].get("left") is None \
                    else earlier[1]["left"]
                if left is None:
                    left = (self._left_unmoved(write_id, below=row["id"]) or (None,))[0]
                moved, there = self._close_stopped(
                    since, row["id"], page_id, left,
                    version if earlier is None else earlier[0]["version_after"],
                    in_body=in_body, unmoved="not_landed", before=before,
                    kept_unmoved=None if left is None else {"left": left},
                    kept_moved={"copied": False} if left is None else {"left": left})
            if moved:
                in_the_body[row["id"]] = there
        return in_the_body

    def _close_stopped(self, since: Came, row_id: int, page_id: str, blocks: list[str] | None,
                       version: str | None, *, in_body: bool, unmoved: str,
                       before: str | None,
                       kept_unmoved: dict[str, Any] | None = None,
                       kept_moved: dict[str, Any] | None = None,
                       ) -> tuple[bool, list[str] | None]:
        """The row of a revert under way when its daemon stopped, closed by the
        body as read now (`still_there`): at `version` with each of
        `blocks` in it (`in_body`) or none, the revert moved nothing, and the row
        is `failed`, its reason `unmoved`; else `unknown`, its body after not
        known. `kept_unmoved`, `kept_moved`: the `after_json` either leaves it
        (None: its own stays). Whether it may have moved the body, and those of
        `blocks` in the body now, where it was read.

        Between the two, a revert that had blocks of the body to trash and
        trashed them all. `before`: the version of the body before the write it
        reverts (None: its blocks are not of the body, those of a delete, and
        there is no such end). It is told by all of these: the body as read
        holds none of `blocks`; it is at `before`, the body before the write and
        no other, which no id of a block tells and the version does; and the row
        keeps the body before it (`before_json`: a revert stopped before its
        read kept none), read at `version`, the one it went on from. The body
        before is kept ahead of the look at its version (`body_write.read_before`),
        so a row may hold another: only one that had written the body before back
        (`copied`) read at a version of its own, before that. Then the row is
        `failed`, its reason that its daemon stopped, with no block left (`left`
        empty, beside what `kept_moved` or its own keeps) at the version read:
        the call sends nothing for it. The revert after it goes on from there,
        with nothing to trash, and it is that one that reverts the write; a
        revert of that one brings back the body the write left: the one this
        row keeps, or, where it went on from reverts before it, the one the
        first of those keeps (`began`). With any of them not so, none of the
        blocks being in the body tells nothing of what else was done to it:
        `unknown`.

        `blocks` None: the blocks it had to trash are not known, those of a
        replace whose row and whose reverts before keep none (the blocks before
        the replace all standing, its revert only trashes what the replace
        wrote, and keeps nothing in its row before it ends:
        `unreplace`; or it was stopped while it wrote the body
        before back, its row not yet keeping that). The same end is told with
        no block to look for, by the rest: the body is at `before`, and the row
        keeps the body before it, read at `version`; so it is where that revert
        only trashed and trashed all, where it wrote the body before back whole
        and had no block to trash after it, and where the body was brought to
        the one before the write by hand. Its row is then left with no block and
        nothing else (`left` empty, and no `copied`, which `kept_moved` holds
        for a row closed `unknown`: one that failed with `copied` and no block
        moved is passed over, `_moved_by_reverts`, and the revert after would
        not go on from this one). A list, though empty (a revert before it had
        left none), is not that: it has no such end."""
        stopped = Journal(self._conn)
        stopped.id = row_id
        with since.once(self._client):  # the row closed, a call made again reads none for it
            still, there, now = still_there(
                self._db, self._client, page_id, blocks or [], version, in_body=in_body)
        kept = kept_unmoved if still else kept_moved
        after = {} if kept is None else {"after_json": canonical_json(kept)}
        if still:
            stopped.close("failed", reason=unmoved, **after)
            return False, there
        all_gone = blocks is None or (bool(blocks) and there == [])
        if before is not None and all_gone and now == before:
            own = self._row(row_id)
            progress = after_of(own)
            if not isinstance(progress, dict):
                progress = {}
            if own["before_json"] is not None and (
                    progress.get("copied") or own["version_before"] == version):
                keeps = {} if blocks is None else progress if kept is None else kept
                stopped.close("failed", reason=STOPPED, version_after=now,
                              after_json=canonical_json({**keeps, "left": []}))
                return False, there
        stopped.close(UNKNOWN, reason="outcome_unknown", version_after=VERSION_UNKNOWN, **after)
        return True, there

    @staticmethod
    def _stopped_trashing(left: list[str], there: list[str] | None,
                          by_hand: Callable[[list[str]], str], what: str) -> str:
        """What the refusal says of a revert whose daemon stopped with blocks to
        send to the trash (`what` they are: those of an append or a replace, or
        those that stood before the body before a revert of a replace had written
        back): it ended before the first of its trashes or among them, of `left`,
        with no telling which of them landed (one stopped before the first is
        said so too where the body was edited since: the row does not tell an
        edit from a trash). `there`: those of `left` in the body, where this call has
        read it (`left_by_reverts`); None: it has not, and of `left` any number
        of the first in a row, from none to all, may be in the trash already,
        where `delete_blocks` refuses them: how many, only a read of the body
        tells, and with all of them there the list that follows names nothing to
        trash, which is said.
        With `left` empty (the revert before it had left none) there is no block
        to say that of: only that none is to trash by hand.

        A revert that ended by itself is not said so: its row tells what it
        trashed, and only the body it left is not known."""
        said = f"which was stopped before or while it sent to the trash {what}: "
        if there is None:
            if not left:  # it went on from one that left none: no block to speak of
                return said + by_hand(left)
            return (f"{said}any number of the first of these in a row, from none to all "
                    "of them, may be in the trash already, and how many is not known "
                    "without a read of the body: read_body with_ids first, and trash only "
                    "those that stand in the body (delete_blocks refuses a block that is "
                    "not in the body), and with none of them in the body nothing is left to "
                    f"trash; {by_hand(left)}")
        if not there:
            return (f"{said}none of the blocks it had left to trash is in the body now, and "
                    "nothing of them is left to trash")
        return said + by_hand(there)

    def last_revert(self, write_id: int, unkept: bool, *,
                     below: int | None = None) -> tuple[sqlite3.Row, dict[str, Any]] | None:
        """The last revert of write `write_id` (below row `below`) that moved the body, or may
        have (`_moved_by_reverts`), and left what the next one goes on from (`left_by_reverts`):
        its row, where the version it left is, and its `after_json`, where what it left (`left`)
        is; None with no such revert.

        One that keeps no `left` counts where the write is an append or a delete (`unkept`),
        whose row was journaled before `left` was kept; it is passed over where it is a replace,
        or a revert: the revert of that wrote the body before in one call, or put back the blocks
        an append made (`took_a_row`), and leaves nothing to take up."""
        return next(self._gone_on_from(write_id, unkept, below), None)

    def _gone_on_from(self, write_id: int, unkept: bool, below: int | None = None, *,
                      unread: bool = False) -> Iterator[tuple[sqlite3.Row, dict[str, Any]]]:
        """Of the reverts of write `write_id` that moved the body (`_moved_by_reverts`, whose
        `unread` this is) those the next goes on from, the last first: the one choice of
        `last_revert`, whose `unkept` this is, and of `began`."""
        return ((row, kept) for row, kept in self._moved_by_reverts(write_id, below, unread=unread)
                if unkept or "left" in kept or "copied" in kept)

    def _left_unmoved(self, write_id: int, below: int | None = None,
                      ) -> tuple[list[str], str | None] | None:
        """The blocks of write `write_id` still to trash by its last revert (below row `below`)
        that had only them to trash and failed with none moved, where none has moved the body
        since, and the version of the body that one read (None: its row holds none): that of a
        write whose own row does not name them (a replace: `unreplace`), or after one that left
        the body not known. None with no such revert, or with the write written anew after it
        (`begun_anew`): those that stand now are others."""
        for row in self._ended_reverts(write_id, below):
            if _moved_the_body(row):
                return None
            kept = after_of(row)
            if "left" in kept:
                return None if self.begun_anew(write_id, row["id"]) \
                    else (kept["left"], version_held(row["version_after"]))
        return None

    def _moved_by_reverts(self, write_id: int, below: int | None = None, *,
                          unread: bool = False) -> Iterator[tuple[sqlite3.Row, dict[str, Any]]]:
        """The reverts of write `write_id` (below row `below`) that moved the body, or may have
        (`_moved_the_body`), the last first, each row with its `after_json`: those that go
        on from one another (`left_by_reverts`). `unread`: as for `_ended_reverts`."""
        return ((row, after_of(row))
                for row in self._ended_reverts(write_id, below, unread=unread)
                if _moved_the_body(row))

    def _ended_reverts(self, write_id: int, below: int | None = None, *,
                       unread: bool = False) -> list[sqlite3.Row]:
        """The reverts of write `write_id` (below row `below`) that ended, the last first: the
        one choice of them. `unread`: with those that may have, their state not read
        (`db.rows_read`). No revert goes on from such a one, and its own is refused: no refusal
        names it as one to revert. The body it found is asked for all the same (`began`).

        None from before the last revert of one of them (`reverted_by`): that put
        the body as the write left it, and the revert of the write starts from the
        row of the write again, what was done before it counting for nothing, by
        the revert reverted or by one after it that failed."""
        return [row for row in db.rows_read(
            self._conn, "SELECT * FROM writes WHERE reverts = ? AND id < ? "
            "AND state NOT IN ('pending', 'refused', 'dry_run') AND id > ? ORDER BY id DESC",
            (write_id, below if below is not None else 2**63 - 1,
             self._since_reverted(write_id, below)))
            if unread or not isinstance(row["state"], bytes)]

    def _since_reverted(self, write_id: int, below: int | None = None) -> int:
        """The row of the last revert of a revert of write `write_id` (below row `below`, whose
        own calls before it are of its chain still, reverted since or not; 0: none):
        that put the body back as the write left it, and no revert of the write
        before it counts for one after."""
        (last,), = db.rows_read(
            self._conn, "SELECT COALESCE(MAX(reverted_by), 0) FROM writes "
            "WHERE reverts = ? AND reverted_by < ?",
            (write_id, 2**63 - 1 if below is None else below))
        return int(last)

    def began(self, row: sqlite3.Row) -> sqlite3.Row:
        """The row whose `before_json` and `version_before` are the body before
        what `row` did: its own, but for a revert that went on from others of the
        same write (`_gone_on_from`), where it is the first of those: each
        after it read a body the ones before had moved already. One of them whose
        bodies are gone past [sync] writes_keep_days holds none and is not it: the
        row given may then hold a body the first had moved (`lost_start`)."""
        first = row
        if row["reverts"] is not None:
            for earlier, progress in self._gone_on_from(
                    row["reverts"], self._made_by(row["reverts"]), row["id"], unread=True):
                if PAST_KEEP not in progress:
                    first = earlier
        return first

    def no_start(self, row: sqlite3.Row) -> str:
        """What a refusal says where no row holds the body before what `row` did
        (`lost_start`): the one wording."""
        undone = row["reverts"]
        # Of all before it: past the keep a row no longer says whether it moved the body.
        trimmed = any(map(past_keep, self._ended_reverts(
            undone, self.began(row)["id"], unread=True)))
        return (f"write {row['id']} is one of the reverts that took write {undone} out in parts, "
                "and " + (f"the journal row of the first is past writes_keep_days: the body write "
                          f"{undone} left is no longer kept" if trimmed else
                          f"no journal row of theirs holds the body write {undone} left"))

    def lost_start(self, row: sqlite3.Row, began: sqlite3.Row) -> str | None:
        """The version of the body the write that `row` reverts left, where `began`,
        the row `row` begins from, does not hold it; None where it does. It does not
        where a revert before `row` took a part of that write out and its bodies are gone
        past [sync] writes_keep_days: `began` then found the body at another version
        than the write left, which a row keeps past the keep. Where one of the two cannot be
        read, it is told by the reverts before `began`, none of which may have moved the body
        (`_may_have_moved`): those after it read a body that is not asked for."""
        if row["reverts"] is None:
            return None
        undone = row_of(self._conn, row["reverts"])
        if undone is None:
            return None
        left, found = undone["version_after"], began["version_before"]
        if isinstance(left, bytes) or isinstance(found, bytes):
            whole = not any(_may_have_moved(one, found) for one in self._ended_reverts(
                undone["id"], began["id"], unread=True))
        else:
            whole = left == found
        return None if whole else version_held(left) or VERSION_UNKNOWN

    def by_hand(self, began: int) -> str:
        """How the body before a write is put back by hand, where its revert does not do it: the
        one text of every refusal that leaves it to the caller. `began`: the row that holds that
        body, the write's own, or, of a revert made in several calls, that of the first of them
        (`began`).

        The way ends where `append_body` takes no piece: where the reads of the body before
        it and after it, in its one call (`body_write.after_read`), pass that call, or a block is
        more than one request carries. The text says so, and what is left then (`FROM_HISTORY`).
        Where that is, and why, `append_body` alone tells, by its refusal (`body_write._less`)."""
        return (f"the body before is in 'before' of write {began} (tool {LIST_WRITES}): "
                f"{self.in_pieces('it', began)}")

    def in_pieces(self, what: str, began: int) -> str:
        """The way of `by_hand` with the text `what`, from the row `began`. Someone may have
        edited the body since, or may before the way is taken, whatever the caller knows of it:
        what they did is in none of that text, and stays where it stands. It is counted from the
        first write of the chain, the one that a revert undoes in the end, and from its
        beginning: a write may end, `done`, with a block in the body that someone added among its
        requests. What it wrote (`_of_the_first`) and what the reverts below it did
        (`_of_reverts`) is no one's edit: left, it would stand there twice."""
        chain = chain_of(self._conn, began)
        return (f"append_body {what} at the end, in pieces if it is long, then delete_blocks the "
                f"blocks that stood before it (read_body with_ids names them), "
                f"{self._of_the_first(chain)}{self._of_reverts(chain)}"
                f"but none that someone else edited, itself or a block inside it, or added once "
                f"write {chain[0]['id']} began, in several calls if there are many; "
                f"where {REFUSES_ANY} of it with body_too_large, {FROM_HISTORY}")

    @staticmethod
    def _of_the_first(chain: list[sqlite3.Row]) -> str:
        """What the way by hand says of the blocks the first write of the `chain`, no revert,
        wrote itself: by what one who did not make it tells them. An append keeps their ids. A
        replace keeps neither those nor their text: it is in the row of a revert that found the
        body as the replace left it, at a version both rows hold. A body with an edit made among
        the requests of the replace is at none: its version is `unknown` (`body_write.finished`).
        With no block written (`_may_have_written`), nothing is said."""
        first = chain[0]
        if first["op"] not in ("append_body", "replace_body") or not _may_have_written(first):
            return ""
        left = version_held(first["version_after"])
        found = next((row["id"] for row in chain if row["reverts"] == first["id"]
                      and left not in (None, VERSION_UNKNOWN) and row["version_before"] == left
                      and isinstance(before_of(row), str)), None)
        if names_all_made(first):
            told = "'made' in 'after' of it names them"
        elif found is not None:
            told = f"their text is in 'before' of write {found}; {SAME_TEXT}"
        else:
            told = ("the journal does not hold their text: only the page history in Notion tells "
                    "one from a block someone added, and one in doubt stays")
        return f"any that write {first['id']} itself wrote among them ({told}), "

    def _of_reverts(self, chain: list[sqlite3.Row]) -> str:
        """What the way by hand says of the blocks the reverts of the `chain` wrote: by which rows
        they are told, for few rows name them. A revert writes the body before the write it
        reverts, so their text is in the row that holds that one (`began`), and only such rows are
        named: one after an edit, that of a revert refused for it too, found the edit in the body.
        With no revert that may have written (`_may_have_written`), nothing is said."""
        by_id = {row["id"]: row for row in chain}
        undone = {row["reverts"] for row in chain if _may_have_written(row)} & by_id.keys()
        if not undone:
            return ""
        held, lost = set(), False
        for row in map(by_id.__getitem__, undone):
            began = self.began(row)
            if self.lost_start(row, began) is None and isinstance(before_of(began), str):
                held.add(began["id"])
            else:
                lost = True
        told = ("their text is in 'before' of " + " and of ".join(
            f"write {n}" for n in sorted(held))
            + (", but for some whose text the journal no longer holds" if lost else "")
            if held else "the journal no longer holds their text")
        return f"any that a revert wrote among them ({told}; {SAME_TEXT}), "

    def _made_by(self, write_id: int) -> bool:
        """Whether the row of write `write_id` keeps the blocks it made by their
        ids (`made`): an append, or the revert that put back a row of them. Its
        bodies gone past [sync] writes_keep_days, `made` with them, it is told by
        what the row still says: an append, or the revert of a revert of one.
        That one may have written the body before whole instead; whether a row
        of blocks goes back is for the version of the body to say (`_row_out`)."""
        undone = row_of(self._conn, write_id)
        if undone is None:
            return False
        if not past_keep(undone):
            kept = after_of(undone)
            return isinstance(kept, dict) and "made" in kept
        if undone["reverts"] is None:
            return bool(undone["op"] == "append_body")
        taken = row_of(self._conn, undone["reverts"])
        return taken is not None and taken["reverts"] is not None \
            and taken["reverts"] < write_id and self._made_by(taken["reverts"])

    def put_back_unknown(self, write_id: int) -> int | None:
        """The last revert of write `write_id` that puts back the blocks it took
        out (`took_a_row`, journaled as an append: `made`) and whose outcome is
        not known (`unknown`), since the last revert of it that was itself
        reverted: it may have moved the body. None with no such revert."""
        for row in db.rows_read(
            self._conn, "SELECT id, after_json FROM writes WHERE reverts = ? "
            f"AND state = '{UNKNOWN}' AND id > ? ORDER BY id DESC",
            (write_id, self._since_reverted(write_id)),
        ):
            progress = after_of(row)
            if isinstance(progress, dict) and "made" in progress:
                return int(row["id"])
        return None

    def took_a_row(self, row: sqlite3.Row, progress: dict[str, Any]) -> bool:
        """Whether `row` is the revert that took the last of the blocks the write
        it reverts made (kept by their ids, `made`) out of the body, and did only
        that: it trashed some, wrote none, and wrote no body back (`copied`). Its
        revert puts back those the reverts of the write took (`began`), where
        they stood (`unreplace`). One that left blocks of the write
        standing is reverted as before: the write is not reverted yet, and its
        revert goes on by its blocks."""
        if not self.took_out(row, progress):
            return False
        undone = row_of(self._conn, row["reverts"])
        return undone is not None and undone["reverted_by"] == row["id"]

    def took_out(self, row: sqlite3.Row, progress: dict[str, Any]) -> bool:
        """Whether all `row` did is a revert that took blocks the write it reverts made out of
        the body, all that were left of them or not (`took_a_row`)."""
        return row["reverts"] is not None \
            and bool(progress.get("trashed")) and not progress.get("written") \
            and "copied" not in progress and self._made_by(row["reverts"])

    def begun_anew(self, write_id: int, since: int = 0) -> bool:
        """Whether a revert of write `write_id` was itself reverted by calls that
        moved the body (after row `since`): it is written anew since, by its markdown, and no block of
        it is the one the write made. A revert reverted with nothing written and
        no block sent to the trash (it had trashed none itself, and every block
        stood) left the blocks of the write as they were: not so.

        The calls are every revert below the one reverted, however far down: the
        revert of a revert that moved no block may itself write the body anew."""
        return any(
            _moved_a_block(row)
            for row in db.rows_read(
                self._conn, "WITH RECURSIVE undone(id) AS ("
                "SELECT id FROM writes WHERE reverts = ? "
                "AND reverted_by IS NOT NULL "
                "UNION SELECT again.id FROM writes AS again "
                "JOIN undone ON again.reverts = undone.id) "
                "SELECT again.* FROM writes AS again "
                "JOIN undone ON again.reverts = undone.id "
                "WHERE again.id > ?",
                (write_id, since)))
