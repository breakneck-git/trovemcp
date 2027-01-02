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
(`_to_trash`). Only the first is passed over, where the revert before ended at its
trash, the body is as with that trash landed, and the block was not moved elsewhere. A revert that
ended at a trash, its answer lost or not, keeps the
versions of that body with the block in it and without (`"versions"`): the
next revert goes on from a body at either (`unappended_at`); that of a
delete_blocks, from the body the delete left with the blocks back the first
of those to restore (`undeleted_at`).

The revert of a replace (`unreplace`) brings back the body before it,
`before_json`, in parts as well. Where the replace sent none of the old blocks
to the trash and they still make the body at `version_before`, only the blocks
after them go to the trash, by the path of the revert of an append: nothing is
written, and the old blocks keep their ids. Where the first of them alone went
there, or may yet, a copy of it is written at the start and the others stay. Else
the body before is written whole at the end. Either is read back, and only then the
blocks that are not of the body before go to the trash (`_copy_then_trash`); the row
says that it stands written (`"copied"`), with all of those blocks (`"left"`) and the
version of that body,
before the first DELETE. That write and the read back must fit in one call, at
their prices; the trashes need not: what a call leaves, a revert of the same
write again takes up, and between the calls the page holds both bodies. A
revert that could not read that body back keeps `copied` true all the same, with
what tells the body it left (`left_as`), as an append and a replace do whose body
after could not be read: the next revert reads the body and goes on from that one
alone (`Reverts.settled`). A
revert stopped while it wrote the body before keeps `copied` false: with the
body it left known, the next writes the body before whole anew, or the copy of its
first block, the part among the blocks it then trashes (a copy that stands whole at
the start is not written again); else none goes on from it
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
body edited after one broken off left a part of the body before at its start or its
end, or all of it (`_unreplace_open`). One that finds an edit and no such part names the way
that keeps the edit (`edited`); a body one call does not read, the page history alone
(`body_write.FROM_HISTORY`); the blocks left to trash that a revert again refuses,
`delete_blocks` (`left_by_hand`).
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Callable, Container, Iterator, Mapping, Sequence
from contextlib import contextmanager
from functools import partial
from itertools import chain, takewhile
from typing import Any, NamedTuple, overload

from trove import body, db, write_protocol
from trove.notion import NotionClient
from trove.settings import bare
from trove.sync import body_read, body_write
from trove.sync.body_trashed import (
    AS_READ,
    LATE_TRASH,
    MAY_HAVE_GONE,
    Fate,
    Gone,
    blocks_in,
    held_as_read,
    joined,
    parent_of,
    told_by_stopped,
    told_in,
)
from trove.sync.body_write import (
    BACK_AT_LEAST,
    FROM_HISTORY,
    LAST_LOOK,
    LEFT_AS,
    REFUSES_ANY,
    BodyChanged,
    Came,
    Found,
    ListSet,
    OutOfTime,
    Pace,
    Spent,
    Way,
    Writer,
    admit_trash,
    after_read,
    appends,
    asked_of,
    at_the_end,
    body_kept,
    by_parent,
    carried_out,
    carries_all,
    copy_holding,
    edit_met,
    elsewhere,
    ended,
    expected_version,
    finished,
    fits_one_call,
    found_block,
    gone_from_elsewhere,
    guarded,
    inside_copy,
    kept_before,
    or_by_hand,
    or_else,
    pruned,
    read_after,
    read_before,
    read_on,
    revertible,
    sized,
    to_move_back,
    under_of,
    warned,
    within_one_call,
)
from trove.sync.row_form import are_blocks
from trove.sync.write_area import MAX_DEPTH
from trove.sync.write_journal import (
    PAST_KEEP,
    STOPPED,
    UNKNOWN,
    UNSENT,
    VERSION_UNKNOWN,
    Failed,
    Journal,
    LookBroke,
    Unknown,
    after_of,
    as_failures,
    before_of,
    before_repeat,
    broke_once_sent,
    chain_aside,
    chain_of,
    lost_before,
    once_sent,
    past_keep,
    read,
    row_of,
    says_no_more,
    says_unsent,
    version_held,
)
from trove.tool_names import LIST_WRITES
from trove.version import canonical_json
from trove.write_base import OTHER_FORM, WRITTEN_IDS, Refused

# Of the blocks of a write, those to take out of the body by hand: an edit in a block goes with
# the block that holds it, at any depth. The one wording of every way that says which to take
# (`Reverts.in_pieces` says which to leave).
UNEDITED = "those nobody edited since, themselves or a block inside them, of"
# What a refusal says of a revert that keeps no version of the body it left.
NOT_KNOWN = "the body it left is not known"
# Of blocks told by their text alone.
SAME_TEXT = ("only the page history in Notion tells one from a block someone added with the same "
             "text")
# The blocks the row of a write does not name beside those it does (`named_by`).
UNANSWERED = "those of a request whose answer its row does not hold"
# Them, with what tells them, beside blocks named by their ids.
BY_HISTORY = f"{UNANSWERED}, which only the page history in Notion tells"
_BRING_ONE_BACK = "bring a block back"
# Where a delete_blocks has no revert, or its revert no way on, for the blocks
# it sent to the trash: the one wording of every refusal that says so.
DELETE_FROM_HISTORY = "bring back from the page history in Notion what is left of the delete"


def _seen_first(left: list[str], read: Container[str]) -> str:
    """What comes before bringing the blocks `left` back from the page history, but for those
    `read` in the trash: someone may have moved one to another page."""
    return "" if all(b in read for b in left) else (
        "see that none of them stands on another page now (brought back, it would be there "
        "twice), then ")


def from_history(left: list[str], read: Container[str] = ()) -> str:
    """`DELETE_FROM_HISTORY`, with the blocks `left` in the trash named (`_seen_first`)."""
    return (f"{_seen_first(left, read)}{DELETE_FROM_HISTORY}: {', '.join(left)}"
            if left else DELETE_FROM_HISTORY)


def delete_by_hand(blocks: list[str]) -> str:
    """How `blocks` a delete_blocks sent to the trash are brought back by hand."""
    return f"read_body, then {from_history(blocks)}"


def _not_in(live: list[dict[str, Any]], block_ids: list[str]) -> list[str]:
    """Those of `block_ids` that are not in the body `live`."""
    return [b for b in block_ids if found_block(live, b, None) is None]


def not_at_the_end(row: sqlite3.Row, trashed: list[str]) -> Refused:
    """The blocks `trashed` by the delete_blocks `row` are not brought back
    (`body_write.revertible`), refused before any of them is read in the trash. Brought back by
    hand, one may go there again, and so may one that stands (`may_come_yet`)."""
    yet = may_come_yet(row)
    return Refused(
        "invalid_value",
        f"write {row['id']} trashed blocks that did not stand at the end of "
        f"their parent ({', '.join(trashed)}): Notion brings a block out of "
        "the trash to the end of its parent, not where it stood; they stay in "
        f"the trash: {_seen_first(trashed, ())}{DELETE_FROM_HISTORY}"
        + (f"; {yet}" if yet else ""))
# Of the writes a refusal names to revert: the one made by the revert of the one named before it.
ITS_LAST = "the write its last answer names in 'write_id'"


def as_they_stood(block_ids: list[str], siblings: dict[str, list[str]]) -> list[str]:
    """`block_ids` in the order they stood in their parents: brought out of the
    trash in that order, each to the end of its parent, they stand as before."""
    at = {bare(c): n for children in siblings.values() for n, c in enumerate(children)}
    return sorted(block_ids, key=lambda block_id: at.get(bare(block_id), 0))


def goes_again(progress: Mapping[str, Any], trashed: list[str]) -> bool:
    """Whether the revert of a delete_blocks whose row kept `progress` sends the block whose
    trash may land yet (`may_go`) there again, with those `trashed`: only where it comes back
    to its place, and holds no page or database, whose trash would take another level than the
    restore."""
    return progress.get("own") == [] and revertible(
        [*trashed, progress["may_go"]], progress["siblings"])


class Yet(NamedTuple):
    """The block of a delete_blocks whose trash has no outcome known, still in the body: it may
    go to the trash at any moment (`Reverts.known`). `landed` is given the version of the body
    once it is there; None: its revert does not send it there."""

    block_id: str
    landed: Callable[[str], None] | None


def undelete(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    trashed: list[str], siblings: dict[str, list[str]], expected: str,
    reads: dict[str, int] | None, *, made: list[str], edited: str, dry_run: bool, since: Came,
    above: Spent, look: float, yet: Yet | None = None,
) -> dict:
    """The revert of a delete_blocks: the blocks of it still in the trash
    (`trashed`, `as_they_stood`) out of the trash (`Writer.restore`), as many as one call
    has the time for, from the first, the body read first
    at `expected`, the version the last write to it left. `siblings`: where the blocks
    stood, as the delete kept it. `above`: what the level of the restore took, asked for once
    the body was read, and `look`, the look that made due (`_look_now`).
    `made`: all the blocks the delete trashed, those a revert brought back among them.
    `reads`: the requests reading the children of each block takes, by id, as
    the delete kept them (None: it kept none). None is brought back where one of them
    read is not in the trash where the delete left it (`_in_their_place`); one the call has
    no time to read is left for a call again. `edited`: the way by hand where the body was
    edited since.

    `yet`, one of `trashed` where it has `landed`: its trash is sent again before any block is
    brought back, and it comes back in its turn with the rest: a request that lands late, before
    that, takes nothing away. Else it is left alone, and the answer names it. So it is where it
    holds a page or a database now, whose trash takes another level than the restore, and where
    the call has time for the rest alone."""
    journal.open_unsent()
    writer = Writer(client, 0)
    writer.unsent = journal
    writer.mode = "restore"
    writer.under = under_of(siblings)
    with or_else(lambda: from_history(
            trashed if since.found is None else _not_in(since.found.live, trashed),
            since.looked)):
        _look_now(client, since, since.reads(conn, client, page_id), above, look)
        return guarded(conn, journal, page_id, writer, partial(
            _undelete_open, conn, client, journal, page_id, trashed, siblings, expected,
            reads or {}, writer, made=made, edited=edited, dry_run=dry_run, since=since, yet=yet))


def _look_now(client: NotionClient, since: Came, found: Found, above: Spent,
              due: float) -> None:
    """The look at the place of the page a write is due to take before its first request
    (`NotionClient.look_if_paused`), taken once the body is read, for the call to know how much
    time it leaves. It is in the price of the call, and `above` with it. `due`: the price of the
    one that every call takes; what it took past that is for a wait, and the next call is not
    to take it."""
    began = Came.now(client)
    with as_failures():
        client.look_if_paused()
    took = began.spent(client)
    since.found = found._replace(waited=found.waited + above + Spent(
        took.seconds, min(took.own, due), min(took.price, due),
        paused=max(0.0, took.reads - due)))


def _in_their_place(client: NotionClient, block_ids: list[str], siblings: dict[str, list[str]],
                    since: Came, more: float) -> tuple[list[dict[str, Any]], str | None, bool]:
    """Those of `block_ids`, blocks of a delete that are not in the body, from the first, that
    are in the trash of the parent they stood in (`siblings`), as read, and why the one after is
    not to be brought back; None where all are there, or where the call has no time to read
    that one. Last, whether that one stands elsewhere, and is to be moved back. Each is read:
    a block moved and trashed there comes out of the trash where it was moved to, on a page
    the profile may hold nothing of. The version of the body does not tell: it is as the
    delete left it.

    A block is read while the call has the seconds for that read, as long as those before it
    took, for bringing back each of the blocks read, and for `more`; once in a call
    (`Came.looked`)."""
    under = under_of(siblings)
    whole = write_protocol.CALL_SECONDS_MAX - more
    looked: list[dict[str, Any]] = []
    for block_id in block_ids:
        now, block = since.spent(client).seconds, since.looked.get(block_id)
        look = 0.0 if block else max(
            write_protocol.GET_COST_S, since.looking / max(1, len(since.looked)))
        if now + look + write_protocol.PATCH_COST_S * (len(looked) + 1) > whole:
            break
        if block is None:
            block = read(client.get_block, block_id, unreadable_none=True)
            since.looking += since.spent(client).seconds - now
        if block is None or not block.get("in_trash"):
            kind, parent_id = ("", "") if block is None else parent_of(block)
            if parent_id and bare(parent_id) != bare(under[bare(block_id)]):
                return looked, f"block {block_id} is {elsewhere(kind, parent_id)}", True
            return looked, f"block {block_id} is neither in the body nor in the trash", False
        if gone := gone_from_elsewhere(block, under[bare(block_id)]):
            return looked, gone, False
        since.looked[block_id] = block
        looked.append(block)
    return looked, None, False


def _no_time(what: str) -> str:
    return (f"the call has no time left to {what}: reads of Notion took longer than reckoned, "
            "or it asked to wait; nothing was written: call again")


def _not_read_after(write_id: int | None, left: int) -> str:
    """What the revert of a delete_blocks says where one call has no time for the read of the
    body after it, `left` blocks still to bring back."""
    again = f"revert write {write_id} again for the blocks left, and " if left else ""
    return ("one call has no time to read the body once more after the blocks are back, and its "
            f"body_version is not known: {again}read_body before writing the body again")


def _reads_back(live: list[dict[str, Any]], page_id: str, back: list[str],
                siblings: dict[str, list[str]], reads: dict[str, int]) -> int:
    """The requests the body `live` takes to read with the blocks `back` in it again, besides its
    own: those of their children, as the delete kept them (`reads`), and of the lists they make
    longer."""
    gets = sum(reads.get(block_id, 0) for block_id in back)
    for parent_id, ours in by_parent(back, siblings).items():
        more: list[dict[str, Any]] = [{} for _ in ours]
        held = found_block(live, parent_id, None)
        if bare(parent_id) == bare(page_id):
            gets += body_read.reads([*live, *more])[0] - body_read.reads(live)[0]
        elif held is not None:
            longer = {**held[0], "children": [*(held[0].get("children") or []), *more]}
            gets += body_read.reads([longer])[0] - body_read.reads([held[0]])[0]
    return gets


def _undelete_open(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    trashed: list[str], siblings: dict[str, list[str]], expected: str,
    reads: dict[str, int], writer: Writer, *, made: list[str], edited: str, dry_run: bool,
    since: Came, yet: Yet | None,
) -> dict:
    waited, live, pace = since.reads(conn, client, page_id)
    try:
        with or_by_hand(edited):
            read_on(conn, client, journal, page_id, expected, since)
    except BodyChanged:
        if gone := gone_again(live, made, trashed, journal.reverts, siblings):
            raise BodyChanged(f"the body has changed since it was read; nothing was written; "
                              f"{gone}") from None
        raise
    # Blocks that stood in a copy of a synced block are brought back on the page of
    # the original, not here.
    for parent_id, stood in siblings.items():
        held = found_block(live, parent_id, None)
        copy = (copy_holding(live, parent_id) if held is None
                else held[0] if body_read.is_copy(held[0]) else None)
        if copy is not None:
            raise inside_copy(copy, stood[0])
    # A block whose restore landed with its answer lost is in the body again.
    away = _not_in(live, trashed)
    # The body after holds the blocks back.
    children = _reads_back(live, page_id, away, siblings, reads)
    # The seconds of the call by which its read begins, to be answered in time.
    read_by = write_protocol.answer_left(
        write_protocol.call_seconds(body_read.reads(live)[0] + children))
    body_read.readable(live, "revert", more=children)
    held = None if yet is None else found_block(live, yet.block_id, None)
    settle = None if yet is None or held is None else yet.landed
    going = [] if held is None or settle is None else [held[0]]
    # That block is read again before its trash.
    look = body_read.reads(going)[0] - 1 if going else 0
    # A wait before this call is not in that price: the next may have the time. But for a look
    # that wait asked for: blocks come back with no read of the body after them.
    whole = fits_one_call(live, live, BACK_AT_LEAST, len(going), waited.again + waited.paused,
                          more=children + look)
    rest = [block_id for block_id in trashed if yet is None or block_id != yet.block_id]
    # The rest alone, that block left where it stands.
    alone = partial(_undelete_open, conn, client, journal, page_id, rest, siblings, expected,
                    reads, writer, made=made, edited=edited, dry_run=dry_run, since=since,
                    yet=yet and yet._replace(landed=None))
    if going and (body_read.own_content(going) or not whole):
        if not revertible(rest, siblings):
            row = None if journal.reverts is None else row_of(conn, journal.reverts)
            assert row is not None
            raise not_at_the_end(row, rest)
        return alone()
    # Of those in the body, only the block that goes to the trash again.
    writer.old = [b for b in trashed if b in [*away, *(block["id"] for block in going)]]
    # Of the reads of the blocks in the trash, the price has that of the first at the most: what
    # they take of the call is left for a revert again.
    within_one_call(live, live if whole else None, min(BACK_AT_LEAST, len(writer.old)),
                    len(going), "revert", waited,
                    more=look + (children if whole else BACK_AT_LEAST))
    looked, why, moved = _in_their_place(
        client, away, siblings, since,
        write_protocol.call_seconds(look + LAST_LOOK, deletes=len(going)))
    if why is not None and moved:
        # In the trash there, whatever the body this call goes on from was told by.
        raise BodyChanged(f"{why}; nothing was written; " + to_move_back(
            journal.reverts, more=len(writer.old) > 1, trash=True))
    if why is not None:
        raise BodyChanged(f"{why}: someone moved or restored it since; nothing was written; "
                          + _missing(writer.old))
    for block in going:
        if len(looked) >= writer.old.index(block["id"]):
            looked.insert(writer.old.index(block["id"]), block)
    # The read after is left out where it leaves no time to bring a block back.
    whole = whole and since.spent(client).seconds + write_protocol.call_seconds(
        look + LAST_LOOK, BACK_AT_LEAST, len(going)) <= read_by
    writer.until = since.at + min(write_protocol.CALL_SECONDS_MAX,
                                  read_by if whole else math.inf)
    # The last read may have taken longer than the ones before it told.
    while looked and not writer.in_time(write_protocol.call_seconds(
            look, patches=len(looked), deletes=len(going))):
        looked.pop()
    # Nor may that trash take the whole call, with the reads before it as slow as the body's.
    if going and revertible(rest, siblings) and not (looked and writer.in_time(
            write_protocol.call_seconds(look) * max(1.0, pace.took / pace.price)
            + write_protocol.DELETE_COST_S)):
        return alone()
    if writer.old and not looked:
        raise Refused("busy", _no_time(_BRING_ONE_BACK))
    if len(looked) < len(writer.old):
        # The last of the calls after this one reads the body with all the others back. It is
        # reckoned at the pace of this one: refused for a slower one that may never come, a
        # delete that goes in parts would be left to the page history. Where Notion slows down
        # on the way, a later call is refused, and names the blocks left.
        within_one_call(live, None, BACK_AT_LEAST, 0, "revert", Spent(*[waited.again] * 3),
                        more=BACK_AT_LEAST + _reads_back(
                            live, page_id, [b for b in writer.old[:-1] if b in away], siblings,
                            reads))
    stays = None if yet is None or going else (
        f"block {yet.block_id} stands in the body and may go to the trash yet: the answer to "
        f"its trash was lost; once it is there, {FROM_HISTORY}")
    if yet is not None and stays is not None:
        since.told.append(yet.block_id)

    def warning(whole: bool, left: int, said: str | None = None) -> dict[str, str]:
        unread = None if whole else _not_read_after(journal.reverts, left)
        every = [*filter(None, [said, stays, unread])]
        return {"warning": "; ".join(every)} if every else {}

    if dry_run:
        n = len(writer.old) - len(looked)
        since.told += writer.old[len(looked):]
        return journal.dry_run(restore=len(looked), **({"left": n} if n else {}),
                               **warning(whole, n))
    for block in going:
        # The blocks in the trash were read since the body was.
        now = body_read.block_tree(client, page_id, block["id"])
        if bare(parent_of(now)[1]) != bare(writer.under[bare(block["id"])]) \
                or body.render([now]).version != body.render([block]).version:
            raise BodyChanged(f"block {block['id']} has changed since the body was read, or was "
                              "moved; nothing was written: call again")
    settling = settle is not None

    def read_in_time() -> bool:
        return whole and since.spent(client).seconds <= read_by

    try:
        with before_repeat(client, partial(writer.repeat_in_time, write_protocol.PATCH_COST_S),
                           also=True):
            if settle is not None:
                with body_kept(conn, client, page_id, expected, revert=True):
                    writer.trash_again(going[0]["id"])
                live, settling = pruned(live, {bare(going[0]["id"])}), False
                settle(body.render(live).version)
            writer.restore_old(looked)
        # A wait Notion asked for took the time.
        if writer.old and not writer.trashed and settle is None:
            raise OutOfTime(_no_time(_BRING_ONE_BACK))
    except (Failed, Unknown) as exc:
        if isinstance(exc, OutOfTime):
            return ended(conn, client, journal, page_id, exc, writer, writer.progress(),
                          told=False, unwritten=True)
        # No `left`: what the blocks back hold is not known here. A version with an edit in
        # it erases nothing: the revert again only takes blocks out of the trash.
        return ended(conn, client, journal, page_id, exc, writer, writer.progress(),
                      told=writer.sent or isinstance(exc, Unknown),
                      # That trash refused, the block may be there by the request lost. And a
                      # body without a block that came back elsewhere is not the one to go on
                      # from: the revert again is to look for that block first.
                      version=VERSION_UNKNOWN if settling or writer.astray
                      or not read_in_time() else None)
    whole = read_in_time()
    after = finished(conn, client, journal, page_id, writer.progress(),
                      None if whole else VERSION_UNKNOWN, left=live,
                      back=by_parent(writer.old[:writer.trashed], siblings))
    left = writer.old[writer.trashed:]
    since.told += left
    if writer.astray:
        after["warning"] = "; ".join([*writer.astray, to_move_back(
            journal.reverts, more=bool(left))])
    return {"ok": True, "write_id": journal.id, "restored": writer.trashed, "left": left,
            **after, **warning(whole, len(left), after.get("warning"))}


def unappend(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    left: list[str], expected: str, *, admit: Callable[[str], None], dry_run: bool,
    since: Came, gone: int = 0, whose: str = "append", written: int | None = None,
    first_may_go: bool = False,
) -> dict:
    """The revert of an append, and of a replace once its blocks are known: the
    blocks the write (`whose`) made at the top level that are still to trash
    (`left`) to the trash, as many as one call holds, the body read first at
    `expected`, the version the last write to it left. That version may hold a
    page or a database put in them before it was read: the level is that of the
    trash of all of them (`admit_trash`). `gone`: how many of the first of
    `left` may be in the trash already (`_to_trash`). `first_may_go`: the trash of
    the first was sent by a revert before, and may land while this one runs (`Writer.may_go`).
    `written`: 0 for a call of the revert that writes the body before back first (`unreplace`),
    which a dry run of it says (`_trash_some`)."""
    return _trashing(conn, client, journal, page_id, whose, since, partial(
        _unappend_open, conn, client, journal, page_id, left, expected,
        admit=admit, dry_run=dry_run, since=since, gone=gone, written=written,
        first_may_go=first_may_go))


_FIRST_MAY_BE_THERE = "the first of these may be in the trash already; "


def left_by_hand(row: sqlite3.Row, whose: str, left: list[str], *,
                 first_may_go: bool = False) -> str:
    """How the blocks a revert of `row`, an append or a replace (`whose`), left to trash
    (`left`) are trashed by hand, where a revert again does not take them up: the
    one text of every refusal that names them. Where the write may have written more, by a
    request with no answer (`_may_have_written_more`), no row names those, and it says so. It left
    none, and wrote no more: nothing is. `first_may_go`: the
    trash of the first of them was sent and may land yet; delete_blocks refuses one gone."""
    named = [", ".join(left)] if left else []
    if _may_have_written_more(row):
        named.append(BY_HISTORY)
    if not named:
        return (f"the revert left none of the {whose}'s blocks to trash: nothing is to "
                "trash by hand")
    gone = _FIRST_MAY_BE_THERE if first_may_go else ""
    return (f"{gone}to trash by hand what the revert left: read_body, then delete_blocks, with its "
            f"body_version, {UNEDITED} the {whose}'s blocks not yet trashed: "
            + ", and ".join(named))


def _left_of(conn: sqlite3.Connection, journal: Journal, writer: Writer, left: list[str],
             first_may_go: bool) -> str:
    """`left_by_hand` of the write the revert under way reverts."""
    assert journal.reverts is not None
    row = row_of(conn, journal.reverts)
    assert row is not None
    return left_by_hand(row, writer.whose, left, first_may_go=first_may_go)


class Part(NamedTuple):
    """What revert `by`, broken off, left of the body before: all of it (`whole`) or a part, at
    the end of the page, or at its start (`at_start`: so many copies of its first block, one
    of each revert broken off there, the last first, each whole or a part of it)."""

    by: int
    whole: bool
    at_start: int

    @classmethod
    def of(cls, by: int, progress: Mapping[str, Any]) -> Part:
        """By the `after_json` of that revert."""
        at_start = progress.get("at_start") or 0
        return cls(by, not at_start and progress.get("written") == progress.get("of"), at_start)

    @property
    def place(self) -> str:
        return f"at the {'start' if self.at_start else 'end'} of the page"


def broken_off(part: Part, write_id: int | None, way: Callable[[], str]) -> str:
    """What the refusal of a revert says where one of write `write_id` before it, broken off,
    left a `part` of the body before on a page edited since. `way`: how the body before is
    put back by hand."""
    return (f"write {part.by}, a revert of write {write_id} broken off, left "
            f"{'all' if part.whole else 'a part'} of the body before {part.place}, to trash "
            f"with the blocks that stood {'after' if part.at_start else 'before'} it: {way()}")


def left_on_the_page(write_id: int, part: Part) -> str:
    """What the refusal of a revert of write `write_id` says where the body before is no
    longer kept, and a revert, broken off, left a `part` of it: what stands there, and how
    to go on by hand. All of it is the
    one copy Trove can name: it is not to trash. The body is not read for these words,
    so the way by that copy is only for a page nobody edited since; the row of that revert
    holds the body it found (`read_before`), all that stood before the copy."""
    return (f"this call wrote nothing, but write {part.by}, a revert of write {write_id} broken "
            f"off, left {'all' if part.whole else 'a part'} of that body {part.place}: "
            + ("if nobody edited the page since, read_body with_ids, then delete_blocks the "
               f"blocks that stood before it, those in 'before' of write {part.by} "
               f"(tool {LIST_WRITES}); else {FROM_HISTORY}" if part.whole else FROM_HISTORY))


def unreplace(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    request: dict, stood: tuple[int | None, str] | None, *, admit: Callable[[str], None],
    since: Came, began: int, whose: str = "replace",
    part_by: Part | None = None, edited: Way | None = None, row_out: str | None = None,
    settle: Callable[[str], None] | None = None, stay: tuple[int, str] | None = None,
) -> dict:
    """The revert of a write by the body before it: a replace, an append
    journaled without its blocks, or a revert of either (`whose`). `request`:
    the markdown of that body, and the version the write left, as for
    `replace_body`. `began`: the row that holds that body, named where the call
    does not write it back (`Reverts.by_hand`). `part_by`: what the revert of it broken off
    left of that body, at the version `request` gives; the body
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
    trashes those. Not so, it goes the way above.

    `settle`: the write lost the answer to the trash of the first block of the body, which
    still stands there and may go at any moment (`Reverts.replaced`). That trash is sent
    again before anything is written, and `settle` is given the version of the body without
    that block, which the rest goes on from: a trash that lands late then takes no block of
    the body before away.

    `stay`: how many blocks the body before had after that one, or one gone so, and its
    version. Where they stand, and make that body with a copy of it before them (`_row_out`),
    the copy is written at the start, those left as they are, and read back; only the blocks of
    the write go to the trash. Copies that reverts broken off left at the start
    (`Part.at_start`) go there with them, but for the last one where it stands whole: nothing
    is written then. Else the body before is written whole."""
    return _trashing(conn, client, journal, page_id, whose, since, partial(
        _unreplace_open, conn, client, journal, page_id, request, stood,
        admit=admit, since=since, began=began, part_by=part_by, edited=edited,
        row_out=row_out, settle=settle, stay=stay))


def _trashing(conn: sqlite3.Connection, client: NotionClient, journal: Journal,
              page_id: str, whose: str, since: Came, call: Callable[[Writer], dict]) -> dict:
    """The row of a revert that sends the blocks of a write (`whose`) to the
    trash, opened, with what the call found of those gone before it (`Came.gone`), and its
    writer, which `call` is given."""
    journal.open_unsent(**since.gone.kept({}))
    writer = Writer(client, 0)
    writer.unsent = journal
    writer.whose = whose
    writer.page, writer.gone = page_id, since.gone
    return guarded(conn, journal, page_id, writer, partial(call, writer))


def _unappend_open(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    left: list[str], expected: str, writer: Writer, *, admit: Callable[[str], None],
    dry_run: bool, since: Came, gone: int, written: int | None, first_may_go: bool,
) -> dict:
    with or_else(FROM_HISTORY), or_by_hand(
            partial(_left_of, conn, journal, writer, left, first_may_go)):
        waited, live, _pace = read_on(conn, client, journal, page_id, expected, since,
                                      to_trash=left[gone:])
        ours = _to_trash(live, left, gone)
    writer.take(live, journal)
    if first_may_go and ours[:1] == left[:1]:
        _first_may_go(writer, live, ours[0])
    return _trash_some(conn, client, journal, page_id, live, ours, expected, writer,
                       admit=admit, dry_run=dry_run, since=since, waited=waited,
                       written=written)


def _first_may_go(writer: Writer, live: list[dict[str, Any]], block_id: str) -> None:
    """The first block the revert is to trash, of the body `live`, may go there as it runs by a
    request of a call before it (`Writer.may_go`)."""
    was = next(b for b in live if b["id"] == block_id)
    writer.may_go = was, body.render([b for b in live if b is not was]).version


def _unreplace_open(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    request: dict, stood: tuple[int | None, str] | None, writer: Writer, *,
    admit: Callable[[str], None], since: Came, began: int,
    part_by: Part | None, edited: Way | None, row_out: str | None,
    settle: Callable[[str], None] | None, stay: tuple[int, str] | None,
) -> dict:
    expected = expected_version(request)
    dry_run: bool = request["dry_run"]
    way = partial(Reverts(conn, client).by_hand, began)
    if part_by is not None:
        edited = partial(broken_off, part_by, journal.reverts, way)
    with or_else(FROM_HISTORY), or_by_hand(edited):
        waited, live, pace = read_on(conn, client, journal, page_id, expected, since)
    writer.take(live, journal)
    put_back = None if row_out is None else _row_out(live, request["markdown"], row_out)
    if put_back is not None:
        row, position = put_back
        writer.made = []
        with or_else(way):
            writer.of = sized(row, "a revert", "the blocks it puts back")
        return after_read(conn, client, journal, page_id, request, row, position, expected,
                           writer, live, replace=False, admit=None, waited=waited,
                           pace=pace, way=way)
    copies = 0 if part_by is None else part_by.at_start
    first = copies + (settle is not None)
    stays = [] if stay is None else live[first:first + stay[0]]
    stand: list[dict[str, Any]] = []
    version = None
    if stood is not None:
        stand, version = live[:len(live) if stood[0] is None else stood[0]], stood[1]
    elif stay is not None and copies:
        stand, version = [live[0], *stays], stay[1]
    if version is not None and body.render(stand).version == version:
        return _trash_some(conn, client, journal, page_id, live, _but(live, stand), expected,
                           writer, admit=admit, dry_run=dry_run, since=since, waited=waited,
                           written=0)
    copy = None if stay is None or request["markdown"] is None \
        else _row_out(stays, request["markdown"], stay[1])
    if copy is not None and copy[1] == "start":
        made = body.Parsed(copy[0])
    else:
        with kept_before(began):
            stays, made = [], asked_of(request, replace=True, parse=body.parsed)[0]
    blocks = made.blocks
    with or_else(way):
        writer.of = sized(blocks, "a revert", "the body before")
    # The markdown of this body is what a revert of this one writes back.
    carries_all(body.render(live), "the revert", way)
    return warned(_copy_then_trash(
        conn, client, journal, page_id, live, blocks, expected, writer, admit=admit,
        dry_run=dry_run, since=since, waited=waited, pace=pace, way=way, settle=settle,
        stays=stays, copies=copies, edited=edited), made.changed)


def _but(live: list[dict[str, Any]], stay: list[dict[str, Any]]) -> list[str]:
    """The ids of the blocks of `live` that are not among `stay`, in order."""
    kept = {b["id"] for b in stay}
    return [b["id"] for b in live if b["id"] not in kept]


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
        if not row or body.render([*live[:at], *row, *live[at:]]).version != version:
            continue
        if at == len(live):
            return row, "end"
        return row, "start" if at == 0 else {"after_block": live[at - 1]["id"]}
    return None


def _copy_then_trash(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    live: list[dict[str, Any]], blocks: list[dict[str, Any]], expected: str,
    writer: Writer, *, admit: Callable[[str], None], dry_run: bool, since: Came,
    waited: Spent, pace: Pace, way: Way, settle: Callable[[str], None] | None,
    stays: list[dict[str, Any]], copies: int, edited: Way | None,
) -> dict:
    """`blocks`, the body before a write, written at the end of the body `live`,
    read at `expected` at `pace`, then the blocks of the top level of `live` to the trash,
    from the first. `way`: the way by hand to that body (`Reverts.by_hand`), `settle`: the first
    of them goes there ahead of all (`unreplace`). `stays`: the blocks of `live` that are of the
    body before and are left where they stand; `blocks` is then the copy of the one before them,
    written at the start, ahead of the `copies` that reverts broken off left there
    (`Part.at_start`), which go to the trash with the rest. `edited`: the way by hand where
    someone edited the body `live` before any of it was written (`unreplace`).

    But for that one none of them is sent there before the body before stands written
    after them and is read back as that (`body.alike`), and the row says so (`copied`) with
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
    being written leaves a part of it at the end, or at the start (`stays`): its row says
    `copied` false. All of it written and the read back failed, the body is read once
    more: failed so too, the row says
    `copied` true, the body it left told by `left_as`, and a revert again, once it reads that
    body, only trashes (`Reverts.settled`).
    With the body it left read as that, a revert again comes here anew, that part
    among the blocks of `live`; else none takes it up
    (`Reverts.left_by_reverts`)."""
    above = admit_trash(live, live, admit, journal, client)
    after = [*live, *blocks]
    known = {b["id"]: b["children"] for b in live if "children" in b}
    first = int(settle is not None)
    writer.way = way
    with or_else(way):
        sent = appends(blocks)
        within_one_call(live, after, sent.patches, first, "revert", waited,
                         more=sent.finds, long=sent.long, above=above, known=known, pace=pace)
    ours = _but(live, stays)
    taken = _trashes_in_one_call(live, ours, waited, above, after=after, patches=sent.patches,
                                 more=sent.finds, long=sent.long, known=known)
    if dry_run:
        return _dry_trashing(journal, writer.of, taken, len(ours) - taken)
    writer.there = {bare(b["id"]) for b in live}
    writer.at_start = copies if stays else None
    # All of them are still to erase: before a request is sent again each must be
    # in the body as it was read (`body_kept`), as for a replace.
    writer.old = ours
    if settle is not None:
        _first_may_go(writer, live, ours[0])
        try:
            with body_kept(conn, client, page_id, expected, writer, live, revert=True):
                writer.trash_first()
        except (Failed, Unknown) as exc:
            if (met := edit_met(exc)) is not None:
                writer.edited = met.beside(edited)
            return ended(conn, client, journal, page_id, exc, writer, writer.progress(),
                          told=writer.sent or isinstance(exc, Unknown))
        live = live[1:]
        expected = body.render(live).version
        settle(expected)
        read_before(conn, journal, page_id, expected, live)
        # The row of the write counts that one: of this revert nothing has landed yet.
        writer.old, writer.trashed = ours[1:], 0

    def stands_written() -> None:
        writer.old, writer.rest, writer.copied = ours[:taken], ours[taken:], True
        writer.trashed = first

    def with_copy() -> list[dict[str, Any]]:
        return [*writer.tree, *live] if stays else [*live, *writer.tree]

    writer.copied = False
    whole, now, seen = False, None, None
    try:
        with body_kept(conn, client, page_id, expected, writer, live, revert=True):
            writer.append(page_id, blocks, {"type": "start" if stays else "end"}, writer.tree)
        whole = True
        with once_sent():
            now = body_read.whole(conn, client, page_id, body_read.Reader(client, known=known))
        if not body.alike(with_copy(), now):
            raise BodyChanged(
                "the body read once the body before was written back is not the one "
                f"that leaves: someone edited it meanwhile, or {OTHER_FORM}; nothing was "
                "sent to the trash after it was written")
        # Only a block that is in the body just read goes to the trash from it.
        _to_trash(now, writer.old, 0, told=True)
    except (Failed, Unknown) as exc:
        if (met := edit_met(exc)) is not None:
            # The way by hand goes by what the row of this call says it wrote.
            journal.update(after_json=canonical_json(writer.progress()))
            writer.edited = met.beside(edited)
        left = with_copy()
        if whole and now is None and not isinstance(exc, LookBroke):
            seen = read_after(conn, client, journal, page_id, left, known=known)
            if seen == (VERSION_UNKNOWN, True):  # not read this time either
                stands_written()
        return ended(conn, client, journal, page_id, exc, writer, writer.progress(),
                      told=writer.sent or isinstance(exc, Unknown), left=left, known=known,
                      seen=seen, told_later=True)
    version = body.render(now).version
    stands_written()
    journal.update(after_json=canonical_json({**writer.last_read(), **writer.progress()}),
                   version_after=version)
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
                           edited=lambda: _left_of(conn, journal, writer, writer.left(),
                                                   writer.first_may_go()))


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


def _not_as_left(conn: sqlite3.Connection, page_id: str, live: list[dict[str, Any]],
                 version: str, uncounted: str | None, *left: str,
                 to_trash: Sequence[str] = ()) -> None:
    """What is done of a body `live`, as read now at `version`, that is none of those a write can
    have left (`left`), before that is told: the copy Trove holds is behind; and one of them but
    for the start of a numbered list, by `uncounted`, is `ListSet`, which says how to set that
    back. The one place that says so of every write whose body after is told by its row."""
    body_write.copy_behind(conn, page_id, version)
    body_write.but_for_a_list(live, uncounted, *left, end="; nothing was written",
                              to_trash=to_trash)


def unappended_at(conn: sqlite3.Connection, live: list[dict[str, Any]], page_id: str,
                  versions: list[str], left: list[str]) -> str | None:
    """The version of the body `live`, as read now, where it is one of `versions`, those a
    revert of an append that ended at a trash, with `left` still to trash, can have left
    (`_either`); else None (`_not_as_left`)."""
    now = body.render(live)
    if now.version not in versions:
        # The first of them may have gone to the trash by that revert.
        _not_as_left(conn, page_id, live, now.version, now.uncounted, *versions,
                     to_trash=left[1:])
        return None
    return now.version


def _missing(block_ids: list[str]) -> str:
    """The way on for the blocks of a delete that no revert of it brings back. Whether they were
    read in the trash is not told here: each is to be looked for first (`_seen_first`)."""
    return (f"read_body, and {_seen_first(block_ids, ())}bring back from the page history in "
            f"Notion those of the delete's blocks that are missing: {', '.join(block_ids)}")


def gone_again(live: list[dict[str, Any]], made: list[str], left: list[str],
               write_id: int | None, siblings: dict[str, list[str]]) -> str | None:
    """What is said of the blocks of delete `write_id` (`made`) that a revert brought back, for
    they are not of those `left` to bring back, and that are not in the body `live`; None with
    none: a trash of the delete whose answer was lost may land after that revert sent it again."""
    gone = _not_in(live, [b for b in made if b not in left])
    if not gone:
        return None
    several = len(gone) > 1
    return (f"block{'s' if several else ''} {', '.join(gone)}, brought back by a revert before "
            f"of write {write_id}, {'are' if several else 'is'} no longer in the body: a trash "
            "of the delete landed late, or someone moved or deleted "
            f"{'them' if several else 'it'}; "
            f"{_missing(as_they_stood([*gone, *_not_in(live, left)], siblings))}")


def undeleted_at(conn: sqlite3.Connection, live: list[dict[str, Any]], page_id: str,
                 trashed: list[str], siblings: dict[str, list[str]],
                 version: str) -> tuple[list[str], str] | None:
    """The blocks of a delete still in the trash, in the order its revert takes
    them out (`as_they_stood`), and the version of the body `live`, as read now, where
    reverts of it whose outcome is not known can have left that body: without
    the blocks `trashed`, the one the delete left (`version`), and those of
    them back the first of that order, at the end of their parent in it (Notion
    brings a block out of the trash there). Else None."""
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


# How the blocks of an append_body whose row names none of them are taken out of the body.
_APPEND_BY_HAND = f"read_body with_ids, then delete_blocks {UNEDITED} the blocks the write wrote"
# What follows the way by hand of a write whose outcome nothing tells: nothing closes its row.
REFUSED_STILL = ("; then there is nothing more to revert, and a revert again is refused all the "
                 "same: the journal does not see what is done by hand")


def _not_told(row: sqlite3.Row, progress: dict[str, Any]) -> Refused:
    """The refusal of the revert of a write whose outcome is not known, where neither its row
    nor the body tells it (`Reverts.known`)."""
    unknown = f"write {row['id']} is unknown"
    if row["op"] == "append_body" and not progress.get("made"):
        return Refused("invalid_value", f"{unknown}: it may or may not have landed, and its row "
                       "names no block of it; nothing was sent; by hand, where it did: "
                       f"{_APPEND_BY_HAND}{REFUSED_STILL}")
    if not progress.get("made"):
        return Refused("invalid_value", f"{unknown}: it may or may not have landed; look at "
                       f"the page first and write what it should hold{REFUSED_STILL}")
    return Refused(
        "invalid_value",
        f"{unknown}: {progress['written']} of {progress['of']} blocks were written, and one more "
        "request of it may have landed; the body is not the one those blocks left, by that "
        "request or by an edit since; nothing was sent; by hand: read_body with_ids, then "
        f"delete_blocks {UNEDITED} the blocks the write wrote; at the top level those "
        f"known to be its own are {', '.join(progress['made'])}{REFUSED_STILL}")


def _delete_not_told(row: sqlite3.Row, asked: list[str], why: str) -> Refused:
    """The refusal of the revert of a delete_blocks whose outcome is not known, of the blocks
    `asked`, where the body does not tell it (`Reverts.known`)."""
    return Refused("invalid_value", f"write {row['id']} is unknown: it was to trash "
                   f"{', '.join(asked)}, and {why}: someone edited the body since; nothing was "
                   "sent; read_body, and bring back from the page history in Notion those of "
                   "them it trashed")


def _told_of(progress: dict[str, Any], gone: set[str], version: str,
             ) -> tuple[bool, dict[str, Any]]:
    """Of a delete_blocks whose row kept `progress`, the body at `version` with its blocks
    `gone` (bare ids) in the trash: whether those are all, and what its row is to say. The
    block whose trash may land yet is named as one to look for while it is not one of them
    (`may_go`), and from now on as one that may go there again (`LATE_TRASH`): before a revert
    sends its own trash of it, which may lose its answer too."""
    asked = [*(progress.get("trashed_ids") or []), *progress["left"]]
    left = [b for b in asked if bare(b) not in gone]
    yet = progress.get("may_go")
    kept = {k: v for k, v in progress.items() if k != "may_go" or v in left}
    if yet is not None:
        kept[LATE_TRASH] = [*dict.fromkeys([*blocks_in(progress, LATE_TRASH), yet])]
    return not left, {
        "after_json": canonical_json({
            **kept, "trashed_ids": [b for b in asked if bare(b) in gone], "left": left}),
        "version_after": version}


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


def _leaves_to_go_on(kept: dict[str, Any], unkept: bool) -> bool:
    """Whether a revert that keeps `kept` in its row left what the next one goes on from; `unkept`:
    it did though it keeps no `left` (`Reverts.last_revert`)."""
    return unkept or "left" in kept or "copied" in kept


def _may_land(row: sqlite3.Row) -> bool:
    """Whether the revert `row`, one that ended, may have sent a request with no answer since: it
    may land yet. One whose outcome is not known did, and one whose daemon stopped, or broke once
    one was sent, or that is told by the body as it was read then, may have, but where it says
    that none went (`UNSENT`)."""
    return (row["state"] == UNKNOWN or row["reason"] in (STOPPED, "not_landed")
            or broke_once_sent(row)) and not says_unsent(row)


# The reasons of a write that ended with a request not answered, or may have: its row keeps them
# once a revert has closed it by the body (`Reverts.known`).
_NOT_ANSWERED = (STOPPED, "outcome_unknown")


# What is next once a block is in the trash that no revert takes out of it.
_FROM_TRASH = "bring it back from the page history in Notion"


class MayGo(NamedTuple):
    """The blocks of a delete_blocks that may go to the trash yet, by a DELETE of it on its way:
    `each` by one of its own; and one of `last` by one more, nothing telling which."""

    each: list[str]
    last: list[str]


def _may_go(row: sqlite3.Row) -> MayGo:
    """Those of the delete_blocks `row`, the one rule for all that is said of them: those its row
    names (`LATE_TRASH`), and the one still to look for (`may_go`), which the row of an older
    version names alone. Else the last request sent may be of a block left, for they go one by one.
    Where its daemon stopped, of any of them: a person may have brought back those before it. Where
    it broke, no block known to have gone, of the first."""
    progress = after_of(row)
    yet, left = progress.get("may_go"), progress.get("left") or []
    each = [*dict.fromkeys([*blocks_in(progress, LATE_TRASH), *([yet] if yet else [])])]
    if says_unsent(row):
        left = []
    elif row["reason"] != STOPPED:
        left = [] if progress.get("trashed_ids") else left[:1]
    return MayGo(each, [b for b in left if b not in each])


def may_come_yet(row: sqlite3.Row, told: Container[str] = ()) -> str | None:
    """What a revert of the write `row`, an append_body or a delete_blocks, says of a request of
    that write that may land after it; None: none can. The row tells it, and so the revert, its
    dry run and each one asked for after say the same.

    Of an append_body: its outcome was not known, which its row says once it is closed too
    (`Reverts.known`), unless all of it landed, for it is `done` then. Of a delete_blocks the
    blocks are named, whatever came of the rest of it, for one that comes back keeps its id, and
    any DELETE of it on its way takes it to the trash again (`_may_go`); but for those the
    answer has `told` of otherwise."""
    if row["op"] == "append_body":
        return None if row["reason"] not in _NOT_ANSWERED else (
            f"one more request of write {row['id']} may land yet, and put blocks of it in the "
            "body: read_body before the next write")
    return trash_may_land(row["id"], *([b for b in blocks if b not in told]
                                       for blocks in _may_go(row)))


def _any_of(blocks: list[str]) -> str:
    return f"{'block' if len(blocks) == 1 else 'one of blocks'} {', '.join(blocks)}"


def trash_may_land(write_id: int | None, each: list[str], last: Sequence[str] = ()) -> str | None:
    """What is said of the blocks a DELETE of which, by the delete_blocks `write_id`, may land
    after its revert brought them back (`MayGo`); None: there are none."""
    if len(last) == 1:
        each, last = [*each, *last], ()
    named = [*([f"block{'' if len(each) == 1 else 's'} {' and '.join(each)}"] if each else []),
             *([_any_of([*last])] if last else [])]
    if not named:
        return None
    requests, it = ("one more request", "it") if len(each) + bool(last) == 1 \
        else ("more requests", "one")
    return (f"{requests} of write {write_id} may land yet, and send {' and '.join(named)} "
            f"to the trash: read_body before the next write; if {it} went there, {_FROM_TRASH}")


def _once_there(row: sqlite3.Row) -> str:
    """What the refusal of a revert of the delete_blocks `row`, all its blocks standing, says of
    those that may go to the trash yet (`_may_go`): which they are, and what brings each back from
    there: a revert again, or, where it would come back to another place than it stood in
    (`revertible`), the page history alone."""
    each, last = _may_go(row)
    may = [*each, *last]
    if not may:
        return ""
    again = [b for b in may if revertible([b], after_of(row)["siblings"])]
    rest = [b for b in may if b not in again]
    ways = [*([f"revert it again if {_any_of(again)} goes to the trash"] if again else []),
            *([f"if {_any_of(rest)} goes {'there' if again else 'to the trash'}, {_FROM_TRASH}"]
              if rest else [])]
    lost = ("the answer to that was lost" if len(may) == 1 else
            "requests sent for these had no answer" if each else
            "the answer to the last request sent for these was lost")
    return f"; {'; '.join(ways)}: {lost}"


def _was_writing(kept: dict[str, Any]) -> bool:
    """Whether the row of a revert that ended by itself, `kept` in it, says that it ended at the
    blocks it writes (`copied`, `made`), before any trash of those left."""
    return kept.get("copied") is not True and ("copied" in kept or "made" in kept)


def _ended_at_a_trash(kept: dict[str, Any]) -> bool:
    """Whether the row of a revert, `kept` in it, tells the body with the block of its last trash
    in it and without (`versions`): the next one is told by it, though it moved nothing."""
    return bool(kept.get("versions"))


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


def _may_have_written_more(row: sqlite3.Row) -> bool:
    """Whether the write `row` of a body may have written blocks by a request whose answer it did
    not get, which may land yet: its row says nothing of these. None did where it has the answer
    for each block it was to write."""
    progress = after_of(row)
    return (broke_once_sent(row) or row["reason"] in _NOT_ANSWERED) \
        and not ("of" in progress and progress.get("written") == progress["of"])


class Named(NamedTuple):
    """The `key` of `after` under which a row names the blocks its write wrote at the top level,
    None for none; `whole`: all of them, else but for `UNANSWERED`."""

    key: str | None
    whole: bool


def named_by(row: sqlite3.Row) -> Named:
    """What the row of a write of a body names of the blocks that wrote at the top level: the one
    rule for what a refusal says of whose a block is. No key where an answer did not say which
    they were, or what the row holds there is no list of blocks.

    Not the rule the revert of an append goes by (`names_all_made`, of the answers alone): that
    one checks the body by its version, and by this rule would refuse an append that lost an
    answer, whose revert takes out what it made."""
    after = after_of(row)
    if names_all_made(row):
        return Named("made", not _may_have_written_more(row))
    held = after.get(WRITTEN_IDS)
    whole = bool(held) and are_blocks(held) and after.get("written_whole", True) is True
    return Named(WRITTEN_IDS if whole else None, whole)


def _of_writes(ids: Sequence[int]) -> str:
    return " and of ".join(f"write {n}" for n in ids)


def _names_them(key: str, ids: Sequence[int]) -> str:
    """Of the blocks the writes `ids` wrote, that their rows name them under `key`. The list of
    writes leaves the ids out, so the rows are asked for one by one."""
    return (f"'{key}' in 'after' of {_of_writes(ids)} names them "
            f"({LIST_WRITES} {', '.join(f'id={n}' for n in ids)})")


def _had_none_to_write(progress: Mapping[str, Any]) -> bool:
    """Whether the row of a write of a body, `progress` in it, says that it had no block to write:
    a revert with blocks to trash alone, one whose daemon stopped too (`told_by_stopped`)."""
    return progress.get("of") == 0


def _may_have_written(row: sqlite3.Row) -> bool:
    """Whether the write `row` of a body wrote a block, or may have. Its row says how many
    landed, `written`, but for a request whose answer was lost, unless that was a trash
    (`versions`), and for one its daemon broke after (`broke_once_sent`). With no such count, that
    of a call under way or of one whose daemon stopped says only that no request went (`UNSENT`);
    so does one past the keep, or it says nothing at all. Of one whose state or whose `after_json`
    cannot be read (`says_no_more`) it is not known. A revert whose daemon stopped and that a later
    one closed, the body not moved by then (`not_landed`), may have sent blocks that come yet, but
    for one with `left` in its row: that one had blocks to trash and none to write. So had one
    that says so itself (`_had_none_to_write`), however it ended."""
    progress = after_of(row)
    if row["state"] in ("refused", "dry_run") or says_unsent(row) or _had_none_to_write(progress):
        return False
    if past_keep(row) or progress.get("written") or broke_once_sent(row) \
            or says_no_more(row) or isinstance(row["state"], bytes):
        return True
    return row["state"] == UNKNOWN and "versions" not in progress or "written" not in progress and (
        row["state"] == "pending" or row["reason"] == STOPPED
        or row["reason"] == "not_landed" and "left" not in progress)


def _gone(kept: dict[str, Any], version: str, left: list[str]) -> int:
    """How many of the first of `left`, the blocks the revert whose row keeps `kept` left to
    trash, may be in the trash already with the body at `version` (`_to_trash`): one where it
    ended at a trash and the body is as with that trash landed, the second of
    the `versions` it keeps; none otherwise. Any of them for a row journaled before `left` was
    kept: `left` is all the append made, of which what it trashed is no longer in the body."""
    if "left" not in kept:
        return len(left)
    versions = kept.get("versions") or []
    return int(len(versions) == 2 and version == versions[1])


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
    (`reverted_in_turn`): `_conn` is the one the rows are of, `_db` is asked for all else."""

    def __init__(self, conn: sqlite3.Connection, client: NotionClient,
                 aside: sqlite3.Connection | None = None) -> None:
        self._db = conn
        self._conn = conn if aside is None else aside
        self._client = client

    def settled(self, row: sqlite3.Row, page_id: str, since: Came, *,
                way: Callable[[], str] | None = None,
                to_trash: Sequence[str] = ()) -> sqlite3.Row:
        """`row`, of a write whose body after could not be read (`left_as`), with the version
        of that body, where the body as read now is the one the write left; any other row as
        it is. The version is kept in the row: a call again reads nothing for it. A body that
        is another is `version_conflict`; one Notion does not read, `Failed`; the row stays,
        and nothing is sent. `way`: how to go on by hand; None, by the blocks a write of
        a body made, or by the body before it. `to_trash`: the blocks a revert is to find in
        the body by their ids.

        The row of a create_page has the version of the body in `after_json`
        (`body_version`), its `version_after` being that of the fields."""
        progress = after_of(row)
        if not isinstance(progress, dict) or LEFT_AS not in progress:
            return row
        of_a_page = "body_version" in progress
        held = progress["body_version"] if of_a_page else version_held(row["version_after"])
        if held not in (None, VERSION_UNKNOWN):
            return row
        with since.once(self._client):
            live = body_read.whole(self._db, self._client, page_id)
        version = body.render(live).version
        if body.kept_as(live) != progress[LEFT_AS]:
            _not_as_left(self._db, page_id, live, version, body.kept_as(live, uncounted=True),
                         progress[LEFT_AS], to_trash=to_trash)
            raise BodyChanged(
                f"the body is not the one write {row['id']} left: it could not be read then, and "
                f"someone edited it since, or {OTHER_FORM}; nothing was "
                f"written; {self._by_hand_after(row, progress) if way is None else way()}",
                says_way=True)
        kept = Journal(self._conn)
        kept.id = row["id"]
        if of_a_page:
            kept.update(after_json=canonical_json({**progress, "body_version": version}))
        else:
            kept.update(version_after=version)
        return self._row(row["id"])

    def _begun(self, write_id: int) -> bool:
        """Whether a revert of write `write_id` may have moved the body: one that ended
        (`last_revert`), or whose daemon stopped once a request of it went."""
        return self.last_revert(write_id, True) is not None or any(
            not after_of(row).get(UNSENT) for row in db.rows_read(self._conn,
                "SELECT after_json FROM writes WHERE reverts = ? AND "
                f"(state = 'pending' OR (state = '{UNKNOWN}' AND reason = ?))",
                (write_id, STOPPED)))

    def known(self, row: sqlite3.Row, page_id: str, since: Came,
              ) -> tuple[sqlite3.Row, Callable[[str], None] | None]:
        """`row` of an append_body or a delete_blocks whose outcome is not known, closed by
        what the body as read now tells of it: `done` where all of it landed, `failed` where a
        part did, with that part and the version of the body to revert it at. Where none of it
        stands, refused, for there is nothing to revert so far: a request of it may land yet,
        whatever time went by, so the row is left as it is. One that says itself that none went
        (`UNSENT`) is closed `failed`, whatever the body reads now: nothing is read. Where the
        body does not tell, refused, the row left as it is too; nothing is sent in any of these. A
        read Notion fails is `Failed`, raised. A call again finds a row that was closed, and reads
        nothing here.

        A block of a delete_blocks whose trash may land yet (`may_go`) and that stands in the
        body: the row is not closed, but looked at again by the next call, and what closes it
        is given back, for the revert to call once that block is in the trash (`undelete`).
        Nor is it closed before each block of it was read, by as many calls as that takes."""
        progress = after_of(row)
        yet = progress.get("may_go")
        closed = Journal(self._conn)
        closed.id = row["id"]
        if says_unsent(row):
            closed.close("failed", reason="not_landed")
            raise Refused("invalid_value", f"write {row['id']} did not land, or was undone "
                          "since: nothing of it stands; nothing to revert")
        whole, fields = (self._known_delete if row["op"] == "delete_blocks"
                         else self._known_append)(row, page_id, progress, since)
        if fields is None:
            then = ("; its blocks may come yet: read_body before the next write; where they came: "
                    f"{_APPEND_BY_HAND}" if row["op"] == "append_body" else _once_there(row))
            raise Refused("invalid_value", f"write {row['id']} did not land so far, or was undone "
                          f"since: nothing of it stands; nothing to revert{then}")

        def told(whole: bool, fields: dict[str, Any]) -> None:
            closed.close("done" if whole else "failed", reason=None if whole else row["reason"],
                         **fields)

        def landed(version: str) -> None:
            told(*_told_of(progress, {*map(bare, after_of(now)["trashed_ids"]), bare(yet)},
                           version))

        stands = yet is not None and yet not in after_of(fields)["trashed_ids"]
        if not stands and whole is not None:
            told(whole, fields)
        elif fields:
            closed.update(**fields)
        now = self._row(row["id"])
        return now, landed if stands else None

    def replaced(self, row: sqlite3.Row, page_id: str, since: Came,
                 ) -> tuple[sqlite3.Row, Callable[[str], None] | None]:
        """`row` of a replace_body whose last trash has no outcome known, with the version of
        the body as read now, the one the revert goes on from: with the block of that trash in
        it or without (`versions`). Without, the trash landed, and the row is closed so, what went
        there with the block told by its row (`as_read`). With,
        the first of the body is that block, and the trash may land yet: the row stays, to be
        looked at again, and what closes it is given back, for the revert to call once the
        block is in the trash (`unreplace`); with the body as before the write even so,
        `invalid_value`. A body that is neither is `version_conflict`; nothing is sent."""
        progress = after_of(row)
        live = since.reads(self._db, self._client, page_id).live
        version, versions = body.render(live).version, progress["versions"]
        kept = Journal(self._conn)
        kept.id = row["id"]
        trashed = progress["trashed"] + 1
        whole = trashed == progress["of_old"]

        def landed(left: str) -> None:
            kept.close("done" if whole else "failed", reason=None if whole else row["reason"],
                       version_after=left, after_json=canonical_json(self._gone_of(since).kept(
                           {**{k: v for k, v in progress.items() if k not in ("versions", AS_READ)},
                            "trashed": trashed,
                            **({} if trashed > 1 else {"first_lost": True})})))

        now = body.kept_as(live)
        stands = now == versions[0]
        if now not in versions:
            _not_as_left(self._db, page_id, live, version, body.kept_as(live, uncounted=True),
                         *versions)
            raise BodyChanged(
                f"the body is not one write {row['id']}, whose outcome is not known, can have "
                f"left: someone edited it since, or {OTHER_FORM}; "
                f"nothing was written; {self._by_hand_after(row, progress)}", says_way=True)
        if stands and version == row["version_before"]:
            raise Refused("invalid_value", "the body reads as it did before write "
                          f"{row['id']}: nothing to revert so far; revert it again if the first "
                          "block of the body goes to the trash: the answer to that was lost")
        if stands:
            kept.update(version_after=version)
        else:
            was = held_as_read(progress)
            block_id = None if was is None else was["id"]
            with since.once(self._client):
                self._gone_of(since).seen(
                    block_id, None if block_id is None else self._as_it_is(block_id), was, page_id)
            landed(version)
        return self._row(row["id"]), landed if stands else None

    def _known_append(self, row: sqlite3.Row, page_id: str, progress: dict[str, Any],
                      since: Came) -> tuple[bool, dict[str, Any] | None]:
        """Of `known`: whether all the blocks were written, and what the row is to say; None
        where none was. The blocks of a request whose answer did not come are named nowhere:
        where it landed, the body is not the one the requests answered left."""
        made = progress.get("made")
        whole = progress.get("written") == progress.get("of")
        if made and version_held(row["version_after"]) not in (None, VERSION_UNKNOWN):
            return whole, {}  # read after them; the revert reads the body at that version
        if made and LEFT_AS not in progress:
            raise _not_told(row, progress)
        with since.once(self._client):
            live = body_read.whole(self._db, self._client, page_id)
        version = body.render(live).version
        if not made and version == row["version_before"]:
            return False, None
        if not made or body.kept_as(live) != progress[LEFT_AS]:
            _not_as_left(self._db, page_id, live, version, body.kept_as(live, uncounted=True),
                         *([progress[LEFT_AS]] if made else []), to_trash=made or ())
            raise _not_told(row, progress)
        return whole, {"version_after": version}

    def _known_delete(self, row: sqlite3.Row, page_id: str, progress: dict[str, Any],
                      since: Came) -> tuple[bool | None, dict[str, Any] | None]:
        """Of `known`: whether all the blocks went to the trash, None while not each of those
        that did was read, and what the row is to say, None where none is there. The blocks not
        in the body are read one by one (`_in_their_place`), as many as the call has the time
        to bring back too; while one whose trash may land yet stands, by the revert alone. The
        rest must stand as the delete found them, at the end of their parents, where Notion
        brings those back; where a parent has none of the rest, it must end with the block that
        stood before them. An edit elsewhere in the body does not matter.

        Once a revert brought some of them back, the row says already what went and which body
        that left: it goes on from there as of a delete that is done (`left_by_reverts`)."""
        siblings, left = progress.get("siblings"), progress.get("left")
        stood_after = progress.get("stood_after")
        if siblings is None or left is None or stood_after is None:  # of an older version
            raise _not_told(row, {})
        asked = [*(progress.get("trashed_ids") or []), *left]
        live = since.reads(self._db, self._client, page_id).live
        trashed = as_they_stood([b for b in asked if found_block(live, b, None) is None],
                                siblings)
        all_read, begun = True, self._begun(row["id"])
        if progress.get("may_go") in [None, *trashed]:
            # The level the restore takes is asked for later, and the place of the page looked
            # at again then (`_look_now`): the page before and after those above it, for two
            # levels, at the most; and the page right before the first block comes back. What the
            # revert has the time for beside these, it reads itself.
            above = LAST_LOOK + (0 if progress.get("own") == [] else 3 * MAX_DEPTH + 2)
            looked, why, moved = _in_their_place(
                self._client, trashed, siblings, since, write_protocol.call_seconds(above))
            if why is not None and moved:
                there = trashed[len(looked)]
                rest = [b for b in trashed if b != there]
                # Back in its place and not in the trash, it may hold back those before it,
                # and is not in the body a revert before this one left.
                back = not begun and (revertible(rest, siblings) or (
                    there == progress.get("may_go") and goes_again(progress, rest)))
                if back or revertible(trashed, siblings):
                    raise Refused("invalid_value", f"write {row['id']} is unknown: {why}; nothing "
                                  "was sent; " + to_move_back(
                                      row["id"], more=bool(rest), trash=not back))
            if why is not None:
                raise _delete_not_told(row, asked, why)
            all_read = len(looked) == len(trashed)
        if begun and "may_go" not in progress:
            return (not left if all_read else None), {}
        if not trashed:
            return False, None
        gone = set(map(bare, trashed))
        ends_with = {bare(parent_id): before for parent_id, before in stood_after.items()}
        for parent_id, stood in siblings.items():
            rest = [b for b in stood if bare(b) not in gone]
            if not rest and (before := ends_with[bare(parent_id)]) is not None:
                rest = [before]
            if bare(parent_id) != bare(page_id) and found_block(live, parent_id, None) is None \
                    or not at_the_end(live, page_id, {parent_id: rest}):
                raise _delete_not_told(row, asked, "the blocks beside them do not stand as the "
                                       "write found them")
        whole, fields = _told_of(progress, gone, body.render(live).version)
        return (whole if all_read else None), fields

    def _by_hand_after(self, row: sqlite3.Row, progress: dict[str, Any]) -> str:
        """How the write of a body `row` is undone by hand, its body edited since."""
        if "made" in progress:
            return left_by_hand(row, "append", progress["made"])
        first = self.began(row)
        return self._back_by_hand(
            row, progress, first["id"],
            kept=isinstance(before_of(first), str) and self.lost_start(row, first) is None)

    def _taken_up(self, write_id: int, last: tuple[sqlite3.Row, dict[str, Any]], page_id: str,
                  made: list[str], version: str, left: list[str],
                  siblings: dict[str, list[str]] | None, *, since: Came,
                  in_body: bool, whose: str = "append") -> tuple[list[str], str] | None:
        """Where the `last` revert of write `write_id`, its row and what that keeps, left its body
        unread (`unknown`) or ended at a trash, the body as read now, if that revert can have left it: what
        of the write is still to carry back and its version. The revert of an
        append, by the versions its row keeps (`versions`), the first of `left` not moved
        elsewhere with the body at the second, and what went to the trash with it told
        (`_seen_gone`); of a delete_blocks
        (`siblings`, where its blocks stood), by the body the delete left,
        `version`. A row with neither: None, the caller refuses as before. A body
        neither can have left is `version_conflict`; one Notion does not read,
        `Failed`; nothing is sent either way."""
        row, kept = last
        by = row["id"]
        if in_body:
            versions = kept.get("versions")
            if not versions:
                return None
            live = since.reads(self._db, self._client, page_id).live
            now = unappended_at(self._db, live, page_id, versions, left)
            if now is not None:
                if not _gone(kept, now, left):
                    return left, now
                found = read(self._client.get_block, left[0], unreadable_none=True)
                if found is None or found.get("in_trash"):
                    self._seen_gone(since, write_id, left, found, page_id)
                    return left, now
            elif left and found_block(live, left[0], None) is None:
                found = self._as_it_is(left[0])
                if found is None or found.get("in_trash"):
                    self._seen_gone(since, write_id, left, found, page_id)
            ended = ("whose outcome is not known" if row["state"] == UNKNOWN
                     else "that failed part way")
            still = self._left_by_hand(write_id, whose, left)
        elif siblings is None:
            return None  # journaled before where its blocks stood was kept
        else:
            ended = ("whose outcome is not known" if row["state"] == UNKNOWN
                     else "that did not read the body it left")
            taken = undeleted_at(self._db, since.reads(self._db, self._client, page_id).live,
                                 page_id, made, siblings, version)
            if taken is not None:
                return taken
            live = since.reads(self._db, self._client, page_id).live
            still = gone_again(live, made, left, write_id, siblings) or (
                "the delete's blocks to carry back (the first may have landed already): "
                + ", ".join(block_id for block_id in made if block_id in left))
        raise BodyChanged(
            f"the body has changed since write {by}, a revert of write {write_id} {ended}: "
            f"read it again with read_body; nothing was written; {still}", says_way=True)

    @overload
    def left_by_reverts(self, write_id: int, page_id: str, made: list[str], version: str, *,
                         since: Came, in_body: bool,
                         siblings: dict[str, list[str]] | None = None,
                         whose: str = "append") -> tuple[list[str], str, int]: ...

    @overload
    def left_by_reverts(self, write_id: int, page_id: str, made: None, version: str, *,
                         since: Came, in_body: bool,
                         siblings: dict[str, list[str]] | None = None,
                         whose: str = "append", began: int | None = None,
                         lost_start: str | None = None,
                         ) -> tuple[list[str] | None, str, int]: ...

    def left_by_reverts(self, write_id: int, page_id: str, made: list[str] | None,
                         version: str, *, since: Came, in_body: bool,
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
        before it, but where it ended at a trash: the body is told by its row then
        (`_told_by`). What it had `left` is that of the one before too, or `made`; with `made`
        None no other row may name those blocks, and they are taken from its own
        (`_left_unmoved`). Its body after `unknown`, the body is read now and
        taken up from where that revert can have left it: where its row tells the one it
        left, from that one (`settled`), else by `_taken_up`; or
        its body after not known otherwise, refused: the caller is told what to do
        by hand with the blocks left (`left_by_hand`, `delete_by_hand`). Last, how many of the
        first of the blocks to trash may be in the trash already (`_gone`). `since`: the call; the
        body read to close a row is read by it alone; that of `_taken_up` is the one the revert
        goes on from.

        The last such revert of a replace may have stopped before the body before
        stood written back and read (`copied` false in its row:
        `_copy_then_trash`): a part of that body stands at the end, or at the start, or
        none. With the version of the body it left known, no blocks are left and
        that version is given: the body before is written whole anew after all
        that stands there, the part among it, or, that part at the start, its first block
        alone (`unreplace`). Its body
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
        (`unreplace`). The refusal says of it no more than that, but where its row says which
        (`_had_none_to_write`).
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
        last, unmoved = self._told_by(write_id, made is not None)
        if last is None:
            return unmoved[1]["left"] if made is None and unmoved else made, version, 0
        last = self.settled(
            last[0], page_id, since, to_trash=in_body and last[1].get("left") or (),
            way=None if began is None else partial(
                self._back_by_hand, *last, began, kept=lost_start is None)), last[1]
        left, by = last[1].get("left"), last[0]["id"]
        after = version_held(last[0]["version_after"])
        if last[1].get("copied") is False:
            if after is not None and after != VERSION_UNKNOWN:
                assert made is None  # only the revert of a replace writes a body back
                return None, after, 0
            # A row that ended by itself says what it wrote; one closed for a daemon
            # stopped says at the most that it had none to write, and only trashed.
            how = (f"was stopped under way, as it sent blocks to the trash ({MAY_HAVE_GONE})"
                   if _had_none_to_write(last[1]) else
                   "stopped before it had the body before written back and read"
                   if "written" in last[1] else
                   "was stopped under way (its row keeps nothing of what it did: blocks "
                   "sent to the trash, or a part of the body before written back; "
                   f"{MAY_HAVE_GONE})")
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
        if after == VERSION_UNKNOWN or last[1].get("versions"):
            taken = self._taken_up(write_id, last, page_id, made or [], version, left, siblings,
                                   since=since, in_body=in_body, whose=whose)
            if taken is not None:
                return (*taken, _gone(last[1], taken[1], left))
        if after is None or after == VERSION_UNKNOWN:
            # Closed for a daemon stopped, here or at a call before: the one `unknown`
            # left here. `_taken_up` has answered for a row with versions of its
            # own, and for that of a delete but where its row holds no version any more.
            stopped_at = in_body and last[0]["state"] == UNKNOWN
            moved_on = self._moved_since(write_id, by)
            raise Refused(
                "invalid_value",
                f"write {write_id} was reverted in part by write {by}, "
                + (f"and {NOT_KNOWN}, and reverts made since write {by} have moved the body on: "
                   f"{self.way_by_hand(self._row(write_id))[1]}" if moved_on else
                   self._stopped_trashing(
                    write_id, whose, left, in_the_body.get(by),
                    "the blocks that stood before the body before, written back whole"
                    if last[1].get("copied") and not last[1].get("at_start")
                    else f"the blocks of the {whose}")
                   if stopped_at else
                   f"and {NOT_KNOWN}: " + (self._left_by_hand(write_id, whose, left)
                                           if in_body else delete_by_hand(left))),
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
            row["id"], page_id, None, row["version_after"],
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

        def last_by() -> sqlite3.Row:
            """The one that left a body not known: its last revert, or it itself."""
            last = self.last_revert(lowest["id"], False)
            return lowest if last is None else last[0]

        try:
            if self.last_revert(lowest["id"], True) is None:
                lowest = self.settled(lowest, page_id, since)
            left, version, gone = self.left_of_a_body(
                lowest, self.began(lowest), page_id, "revert", since=since)
        except ListSet:
            raise
        except Refused:
            raise Refused("invalid_value", f"{turned}, the last by write {last_by()['id']}, and "
                          f"{NOT_KNOWN}; nothing was written: {way}") from None
        except Failed as exc:
            if exc.code != "version_conflict":
                raise
            by = last_by()
            raise BodyChanged(
                f"the body has changed since write {by['id']}"
                + (", whose outcome is not known" if by["state"] == UNKNOWN else "")
                + f", and {turned}; nothing was written: {way}") from None
        unsure = self.put_back_unknown(lowest["id"])
        try:
            with or_by_hand(way):
                live = read_on(self._db, self._client, journal, page_id, version, since,
                               to_trash=(left or [])[gone:]).live
                _to_trash(live, left or [], gone)
        except ListSet:
            raise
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
        to the end, and then the write that ends it. One that ended has a revert, though the
        search kept the version it left aside (`settled`)."""
        if write_id is None:
            return [None]
        kept, aside = row_of(self._db, write_id), self._row(write_id)
        if kept is not None and (kept["state"], kept["reason"]) != (aside["state"], aside["reason"]):
            return [aside["reverts"], None]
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
        (`_undone_with_a_later`).

        A revert of a call the body does not stand by any more may have moved it all the same
        (`_from_the_side`): that call is reverted first, and then the write it is of. Of any
        other none leads back: what the call wrote anew are other blocks than those left."""
        side = self._from_the_side(row, page_id, since=since)
        if side is not None:
            return [*self._first(side["id"], page_id, since=since), side["id"], row["id"]] \
                if side["reverts"] == row["id"] else []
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

    def _from_the_side(self, row: sqlite3.Row, page_id: str, *, since: Came) -> sqlite3.Row | None:
        """The revert, of a write the body stands by (`_standing`), that it does not stand by
        itself, though one below it was the last to move the body: the body read then as that one
        had left it, a trash by one after it on its way yet, or what that had taken put back and
        taken again. None with no such one, or with `row` it or below it."""
        chain = chain_of(self._conn, row["id"])
        standing = self._standing(chain[0]["id"], page_id, since=since)
        moved = [one[0] for one in map(self._in_force, (one["id"] for one in chain)) if one]
        side = max(moved, key=lambda one: one["id"], default=None)
        if side is None or side["id"] in standing:
            return None
        while side["reverts"] not in standing:
            side = self._row(side["reverts"])
        above = row
        while above["id"] != side["id"]:
            if above["reverts"] is None:
                return side
            above = self._row(above["reverts"])
        return None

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
        stopped once all was done or the body it left not known, by its row or by that body as
        read now (`settled`), `write_id` is reverted to the
        end, and then the write that ends it."""
        self._closed_below(write_id, page_id, since=since)
        last = self._in_force(write_id)
        if last is not None:
            row, kept = last
            left_at = version_held(row["version_after"])
            if not _to_revert(row, kept) or (
                    left_at in (None, VERSION_UNKNOWN) and LEFT_AS not in kept):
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

    def _moved_since(self, write_id: int, by: int) -> bool:
        """Whether a revert made after `by`, the last revert of write `write_id` to move the body,
        moved it (`_moved_the_body`): one of a revert of the write, or further down."""
        return any(row["id"] > by and row["state"] not in ("pending", "refused", "dry_run")
                   and _moved_the_body(row) for row in chain_of(self._conn, write_id))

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
                    since, write_id, row, page_id, own["left"], row["version_after"],
                    in_body=True, unmoved=STOPPED, before=before)
            else:
                earlier, unmoved = self._told_by(write_id, made is not None, below=row["id"])
                left = made if earlier is None or earlier[1].get("left") is None \
                    else earlier[1]["left"]
                if left is None and unmoved is not None:
                    left = unmoved[1]["left"]
                moved, there = self._close_stopped(
                    since, write_id, row, page_id, left,
                    version if earlier is None else earlier[0]["version_after"],
                    in_body=in_body, unmoved="not_landed", before=before,
                    kept_unmoved=None if left is None else {"left": left},
                    kept_moved={"copied": False} if left is None else {"left": left})
            if moved:
                in_the_body[row["id"]] = there
        return in_the_body

    def _close_stopped(self, since: Came, write_id: int, row: sqlite3.Row, page_id: str,
                       blocks: list[str] | None, version: str | None, *,
                       in_body: bool, unmoved: str,
                       before: str | None,
                       kept_unmoved: dict[str, Any] | None = None,
                       kept_moved: dict[str, Any] | None = None,
                       ) -> tuple[bool, list[str] | None]:
        """The `row` of a revert of `write_id` under way when its daemon stopped, closed by the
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
        nothing else but that it had none to write, where it says so (`told_by_stopped`; `left`
        empty, and no `copied`, which `kept_moved` holds
        for a row closed `unknown`: one that failed with `copied` and no block
        moved is passed over, `_moved_by_reverts`, and the revert after would
        not go on from this one). A list, though empty (a revert before it had
        left none), is not that: it has no such end."""
        stopped = Journal(self._conn)
        stopped.id = row["id"]
        progress = after_of(row)
        if not isinstance(progress, dict):
            progress = {}
        found = Gone()
        with since.once(self._client):  # the row closed, a call made again reads none for it
            still, there, now = still_there(
                self._db, self._client, page_id, blocks or [], version, in_body=in_body)
            if in_body and not still:
                found = self._gone_as_it_stopped(since, write_id, row["id"], progress, blocks,
                                                 there, page_id)
        kept = kept_unmoved if still else kept_moved

        def told(keeps: dict[str, Any]) -> dict[str, str]:
            return {"after_json": canonical_json(found.kept(told_by_stopped(progress, keeps)))}

        after = {} if kept is None and (not in_body or not progress and not found.fates) \
            else told(progress if kept is None else kept)
        if still:
            stopped.close("failed", reason=unmoved, **after)
            return False, there
        all_gone = blocks is None or (bool(blocks) and there == [])
        if before is not None and all_gone and now == before \
                and (own := self._row(row["id"]))["before_json"] is not None and (
                    progress.get("copied") or own["version_before"] == version):
            keeps = {} if blocks is None else progress if kept is None else kept
            stopped.close("failed", reason=STOPPED, version_after=now,
                          **told({**keeps, "left": []}))
            return False, there
        stopped.close(UNKNOWN, reason="outcome_unknown", version_after=VERSION_UNKNOWN, **after)
        return True, there

    def _gone_as_it_stopped(self, since: Came, write_id: int, row_id: int,
                            progress: dict[str, Any], blocks: list[str] | None,
                            there: list[str] | None, page_id: str) -> Gone:
        """What went to the trash with the blocks a revert sent there as its daemon stopped
        (`_close_stopped`; `progress`, what its row keeps), told to the call too. The outcome is
        not known of the last of `blocks` before the first that is `there`, in the body: each goes
        only once the one before it is known to have gone, and one not there after that first went
        by no trash of the revert. How that last was read its row says where it was the last of
        all, or that of the revert before, where the trash of it was sent by that one too. With no
        `blocks` known it is the one its row names, if that is gone and the revert had come to it
        (`_not_come_to`); with the body not read (`there` None), the first of them alone is looked
        at, and of the rest the refusal says that it is not known (`_stopped_trashing`)."""
        held, found = held_as_read(progress), Gone()
        sure = blocks is not None and there is not None
        gone = [*takewhile(lambda block_id: block_id not in (there or []), blocks or [])]
        if blocks is None:
            gone = [] if held is None else [held["id"]]
        elif there is None:
            gone = gone[:1]
        for block_id in gone[-1:]:
            now = self._as_it_is(block_id)
            if not sure and (now is None or not now.get("in_trash")) \
                    or blocks is None and self._not_come_to(write_id, block_id):
                continue
            was = held if held is not None and held["id"] == block_id \
                else self._read_as(write_id, block_id, row_id)
            found.seen(block_id, now, was, page_id)
        told = self._gone_of(since)
        told.fates = joined(told.fates, found.fates)
        return found

    def _not_come_to(self, write_id: int, block_id: str) -> bool:
        """Whether a stopped revert that was to trash the blocks write `write_id` wrote sent no
        trash of `block_id`, one of them: that before it, which goes first, is not in the trash."""
        wrote = blocks_in(after_of(self._row(write_id)), WRITTEN_IDS)
        at = wrote.index(block_id) if block_id in wrote else 0
        before = self._as_it_is(wrote[at - 1]) if at else None
        return before is not None and not before.get("in_trash")

    def _read_as(self, write_id: int, block_id: str,
                 below: int | None = None) -> dict[str, Any] | None:
        """How the block, the first a revert of write `write_id` (below row `below`) left to
        trash, was read by the last of them that says (`as_read`); None: none does."""
        return next((held for row in self._ended_reverts(write_id, below)
                     if (held := held_as_read(after_of(row))) is not None
                     and held["id"] == block_id), None)

    def _seen_gone(self, since: Came, write_id: int, left: list[str], now: dict[str, Any] | None,
                   page_id: str) -> None:
        """The first of `left` is no more in the body, `now` as read by its id: what went to the
        trash with it is told, where a trash of it was sent (`first_may_go`)."""
        if self.first_may_go(write_id, left):
            self._gone_of(since).seen(left[0], now, self._read_as(write_id, left[0]), page_id)

    def _gone_of(self, since: Came) -> Gone:
        """Where a block found gone is told: to the call, but for a search of the rows set aside
        (`reverted_in_turn`), which looks at other writes too."""
        return since.gone if self._conn is self._db else Gone()

    def told_before(self, row: sqlite3.Row) -> dict[str | None, Fate]:
        """What the rows of the write `row` and of its reverts tell of blocks that went to the
        trash with an edit (`body_trashed.told_in`)."""
        told: dict[str | None, Fate] = {}
        for one in [*([row] if row["op"] == "replace_body" else []),
                    *reversed(self._ended_reverts(row["id"]))]:
            told = joined(told, told_in(after_of(one)))
        return told

    def _left_by_hand(self, write_id: int, whose: str, left: list[str]) -> str:
        """`left_by_hand` of write `write_id`, by what its reverts tell of the first of `left`."""
        return left_by_hand(self._row(write_id), whose, left,
                            first_may_go=self.first_may_go(write_id, left))

    def _stopped_trashing(self, write_id: int, whose: str, left: list[str],
                          there: list[str] | None, what: str) -> str:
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
        to say that of: only that none is to trash by hand. Of blocks that write `write_id`
        (`whose`) wrote by a request with no answer it is said in each of these
        (`left_by_hand`).

        A revert that ended by itself is not said so: its row tells what it
        trashed, and only the body it left is not known."""
        said = f"which was stopped before or while it sent to the trash {what}: "
        row = self._row(write_id)
        by_hand = partial(left_by_hand, row, whose)
        more = _may_have_written_more(row)
        if there is None:
            if not left:  # it went on from one that left none: no block to speak of
                return said + by_hand(left)
            return (f"{said}any number of the first of these in a row, from none to all "
                    "of them, may be in the trash already, and how many is not known "
                    "without a read of the body: read_body with_ids first, and trash only "
                    "those that stand in the body (delete_blocks refuses a block that is "
                    "not in the body), and with none of them in the body nothing "
                    f"{'of them ' if more else ''}is left to trash; {MAY_HAVE_GONE}; "
                    f"{by_hand(left)}")
        if not there:
            return (f"{said}none of the blocks it had left to trash is in the body now, and "
                    "nothing of them is left to trash" + (f"; {by_hand([])}" if more else ""))
        return f"{said}{_FIRST_MAY_BE_THERE}{by_hand(there)}"

    def _as_it_is(self, block_id: str) -> dict[str, Any] | None:
        """The block by its id; None where it cannot be read."""
        return body_write.as_it_is(self._client, block_id)

    def first_may_go(self, write_id: int, left: list[str]) -> bool:
        """Whether a trash of the first of `left`, the blocks of write `write_id` its reverts
        left, may land yet: one that the last sent, or one before it. Where Notion refused that
        of the last, the row of the last says nothing of it."""
        return bool(left) and any(
            not writes and (first is None or bare(first) == bare(left[0]))
            for _, writes, first in self._on_the_way(write_id))

    def text_may_land(self, write_id: int) -> int | None:
        """The last revert of write `write_id` whose request to write blocks may land yet
        (`_on_the_way`): beside those a revert after it wrote, they are in the body twice. None
        with no such one."""
        return next((by for by, writes, _ in self._on_the_way(write_id) if writes), None)

    def _on_the_way(self, write_id: int) -> Iterator[tuple[int, bool, str | None]]:
        """The reverts of write `write_id` a request of which may land yet (`_may_land`), the last
        first: whether that one writes blocks, and the block a trash is of; None: the row does not
        name it.

        A revert that ended by itself says whether it was writing when an answer was lost
        (`_was_writing`). The row of one whose daemon stopped does not: it was to write where one
        after it wrote that began from the same body. What a revert trashes before it writes is no
        block of those left: the one old block whose trash the write itself lost the answer to
        (`unreplace`, `settle`)."""
        wrote: list[str | bytes | None] = []  # the bodies those after this one that did began from
        for row in self._ended_reverts(write_id):
            kept = after_of(row)
            left = kept.get("left")
            if not _may_land(row):
                pass
            elif _was_writing(kept):
                yield int(row["id"]), True, None
            elif not wrote:
                yield int(row["id"]), False, left[0] if left else None
            elif row["version_before"] in wrote:
                yield int(row["id"]), True, None
            if kept.get("written") or self._wrote_all(row):
                wrote.append(row["version_before"])

    def _wrote_all(self, row: sqlite3.Row) -> bool:
        """Whether the revert `row`, its daemon stopped once all was done (`_close_stopped`), wrote
        blocks, where its row does not say how many. It wrote all, or trashed all: one that does
        both says so between the two (`copied`). Each block is some text in the markdown, so the
        body it found was the shorter one where it wrote."""
        if row["reason"] != STOPPED:
            return False
        found, left = before_of(row), before_of(self.began(self._row(row["reverts"])))
        return isinstance(found, str) and isinstance(left, str) and len(found) < len(left)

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

    def part_left(self, write_id: int) -> Part | None:
        """What the reverts of write `write_id`, broken off, left of the body before on the
        page, where the last of them left it; None with nothing. That one may have written
        nothing, the part at the start being there before it: the part is of the last that
        wrote some of it."""
        # The rows before the last are read only where it wrote nothing.
        reverts = self._gone_on_from(write_id, False)
        last = next(reverts, None)
        if last is None or last[1].get("copied") is not False:
            return None
        wrote = next((r for r in chain([last], reverts) if r[1].get("written")), None)
        if last[1].get("at_start"):
            return Part.of((wrote or last)[0]["id"], last[1])
        return None if wrote is None else Part.of(wrote[0]["id"], wrote[1])

    def _gone_on_from(self, write_id: int, unkept: bool, below: int | None = None,
                      ) -> Iterator[tuple[sqlite3.Row, dict[str, Any]]]:
        """Of the reverts of write `write_id` that moved the body (`_moved_by_reverts`) those the
        next goes on from, the last first: the choice of `last_revert`, whose `unkept` this
        is."""
        return ((row, kept) for row, kept in self._moved_by_reverts(write_id, below)
                if _leaves_to_go_on(kept, unkept))

    def _told_by(self, write_id: int, unkept: bool, below: int | None = None,
                 ) -> tuple[tuple[sqlite3.Row, dict[str, Any]] | None,
                            tuple[sqlite3.Row, dict[str, Any]] | None]:
        """The revert of write `write_id` (below row `below`) whose row tells what of the write is
        still to carry back, and at which version: the last that moved the body (`last_revert`,
        whose `unkept` this is), or the one after it that moved nothing (`_left_unmoved`), where
        that one ended at a trash. A trash of a revert before it may land late, and the body is
        then at the other of the `versions` it keeps. One that keeps none tells the body only as it
        read it: the last that moved the body then tells more, for a request of that one may land
        after that read. Second, that one, be it told by or not."""
        unmoved = self._left_unmoved(write_id, below)
        if unmoved is not None and _ended_at_a_trash(unmoved[1]):
            return unmoved, unmoved
        return self.last_revert(write_id, unkept, below=below), unmoved

    def _left_unmoved(self, write_id: int, below: int | None = None,
                      ) -> tuple[sqlite3.Row, dict[str, Any]] | None:
        """The last revert of write `write_id` (below row `below`) that had only blocks of it to
        trash and failed with none moved, where none has moved the body since: its row and its
        `after_json`, which names those blocks still to trash (`left`), as the row of the write
        itself may not (that of a replace: `unreplace`). None
        with no such revert, or with the write written anew after it (`begun_anew`): those that
        stand now are others."""
        for row in self._ended_reverts(write_id, below):
            if _moved_the_body(row):
                return None
            kept = after_of(row)
            if "left" in kept:
                return None if self.begun_anew(write_id, row["id"]) else (row, kept)
        return None

    def _moved_by_reverts(self, write_id: int, below: int | None = None,
                          ) -> Iterator[tuple[sqlite3.Row, dict[str, Any]]]:
        """The reverts of write `write_id` (below row `below`) that moved the body, or may have
        (`_moved_the_body`), the last first, each row with its `after_json`: those that go
        on from one another (`left_by_reverts`)."""
        return ((row, after_of(row)) for row in self._ended_reverts(write_id, below)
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
        same write (`_gone_on_from`, or told by one that moved nothing, `_told_by`),
        where it is the first of those: each
        after it read a body the ones before had moved already, or that the trash of
        one before had landed in since. One of them whose
        bodies are gone past [sync] writes_keep_days holds none and is not it: the
        row given may then hold a body the first had moved (`lost_start`)."""
        first = row
        if row["reverts"] is not None:
            unkept = self._made_by(row["reverts"])
            for earlier in self._ended_reverts(row["reverts"], row["id"], unread=True):
                kept = after_of(earlier)
                if PAST_KEEP not in kept and _leaves_to_go_on(kept, unkept) \
                        and (_ended_at_a_trash(kept) or _moved_the_body(earlier)):
                    first = earlier
        return first

    def no_start(self, row: sqlite3.Row) -> str:
        """What a refusal says where no row holds the body before what `row` did
        (`lost_start`): the one wording."""
        undone, began = row["reverts"], self.began(row)
        of_none = self._of_no_write(undone, began)
        if of_none is not None:
            return (f"the journal row of write {of_none}, made before write {row['id']}, does not "
                    f"say which write it reverted: whether it took a part of write {undone} out, "
                    f"and its 'before' is the body write {undone} left, is not known")
        # Of all before it: past the keep a row no longer says whether it moved the body.
        trimmed = any(map(past_keep, self._ended_reverts(undone, began["id"], unread=True)))
        return (f"write {row['id']} is one of the reverts that took write {undone} out in parts, "
                "and " + (f"the journal row of the first is past writes_keep_days: the body write "
                          f"{undone} left is no longer kept" if trimmed else
                          f"no journal row of theirs holds the body write {undone} left"))

    def _of_no_write(self, undone: int, began: sqlite3.Row) -> int | None:
        """The first revert of the same page before `began`, the row a revert of write `undone`
        begins from, that may have moved the body of that write on and does not say which write it
        reverted: its `reverts` cannot be read, and no choice of reverts by that one finds it
        (`_ended_reverts`). None with no such one. It is looked for in the journal itself: the
        rows set aside are found by `reverts` too (`chain_aside`)."""
        page, found = self._row(undone)["target_id"], began["version_before"]
        for one in db.rows_read(
                self._db, "SELECT * FROM writes WHERE typeof(reverts) NOT IN ('integer', 'null') "
                "AND id > ? AND id < ? ORDER BY id",
                (max(undone, self._since_reverted(undone, began["id"])), began["id"])):
            # A cell that cannot be read says nothing against it.
            other = one["op"] != "revert" and isinstance(one["op"], str) or (
                one["target_id"] != page and isinstance(one["target_id"], str)
                and isinstance(page, str))
            moved = _may_have_moved(one, found) or _moved_the_body(one) and not says_unsent(one) \
                and not (isinstance(found, str) and one["version_before"] == found)
            if moved and not other and one["state"] not in ("refused", "dry_run"):
                return int(one["id"])
        return None

    def lost_start(self, row: sqlite3.Row, began: sqlite3.Row) -> str | None:
        """The version of the body the write that `row` reverts left, where `began`,
        the row `row` begins from, does not hold it; None where it does. It does not
        where a revert before `row` took a part of that write out and its bodies are gone
        past [sync] writes_keep_days: `began` then found the body at another version
        than the write left, which a row keeps past the keep. Where one of the two cannot be
        read, it is told by the reverts before `began`, none of which may have moved the body
        (`_may_have_moved`), nor one that may be of them (`_of_no_write`): those after it read a
        body that is not asked for."""
        if row["reverts"] is None:
            return None
        undone = row_of(self._conn, row["reverts"])
        if undone is None:
            return None
        left, found = undone["version_after"], began["version_before"]
        if isinstance(left, bytes) or isinstance(found, bytes):
            whole = not any(_may_have_moved(one, found) for one in self._ended_reverts(
                undone["id"], began["id"], unread=True)) \
                and self._of_no_write(undone["id"], began) is None
        else:
            whole = left == found
        return None if whole else version_held(left) or VERSION_UNKNOWN

    def _back_by_hand(self, row: sqlite3.Row, progress: dict[str, Any], began: int, *,
                      kept: bool) -> str:
        """How the body before a write is put back by hand after `row`, that write or the last
        revert of it, the body edited since: by row `began`, which holds that body, with what a
        revert broken off left of it named; from the page history where no row holds it any more
        (not `kept`)."""
        if not kept:
            return FROM_HISTORY
        way = partial(self.by_hand, began)
        if "copied" in progress and progress.get("written"):
            return broken_off(Part.of(row["id"], progress), row["reverts"], way)
        return way()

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
        wrote itself: by what one who did not make it tells them, their ids (`named_by`). A
        replace whose row does not name all of them does not hold their text either: it is in the
        row of a revert that found the body as the replace left it, at a version both rows hold,
        and by it one edited since is told in any case. A body with an edit made among
        the requests of the replace is at none: its version is `unknown` (`body_write.finished`).
        An append that lost an answer names the rest, and only of the blocks of that request does
        the journal hold nothing. With no block written (`_may_have_written`), nothing is said."""
        first = chain[0]
        if first["op"] not in ("append_body", "replace_body") or not _may_have_written(first):
            return ""
        left = version_held(first["version_after"])
        key, whole = named_by(first)
        found = next((row["id"] for row in chain if row["reverts"] == first["id"]
                      and left not in (None, VERSION_UNKNOWN) and row["version_before"] == left
                      and isinstance(before_of(row), str)), None)
        text = None if found is None else f"their text is in 'before' of write {found}"
        if key == "made":
            told = "'made' in 'after' of it names them"
            if not whole:
                told = (f"{told}{'' if text is None else f', {text}'}, but for {UNANSWERED}: the "
                        "journal does not hold the text of these, only the page history in Notion "
                        "tells one from a block someone added, and one in doubt stays")
        elif key is not None:
            told = "; ".join(filter(None, (_names_them(key, [first["id"]]), text)))
        elif text is not None:
            told = f"{text}; {SAME_TEXT}"
        else:
            told = ("the journal does not hold their text: only the page history in Notion tells "
                    "one from a block someone added, and one in doubt stays")
        return f"any that write {first['id']} itself wrote among them ({told}), "

    def _of_reverts(self, chain: list[sqlite3.Row]) -> str:
        """What the way by hand says of the blocks the reverts of the `chain` wrote: the rows that
        name them (`named_by`), and by which rows their text is told: one edited since is told by
        that alone, and so is any of a row that does not name all. A revert writes the body
        before the write it reverts, so their text is in the row that holds that one (`began`),
        and only such rows are named for it: one after an edit, that of a revert refused for it
        too, found the edit in the body. With no revert that may have written
        (`_may_have_written`), nothing is said."""
        by_id = {row["id"]: row for row in chain}
        wrote = [row for row in chain if row["reverts"] in by_id and _may_have_written(row)]
        if not wrote:
            return ""
        undone = {row["reverts"] for row in wrote}
        by_key: dict[str | None, list[int]] = {}
        for row in wrote:
            key, whole = named_by(row)
            by_key.setdefault(key if whole else None, []).append(row["id"])
        unnamed = by_key.pop(None, [])
        held, lost = set(), False
        for row in map(by_id.__getitem__, undone):
            began = self.began(row)
            if self.lost_start(row, began) is None and isinstance(before_of(began), str):
                held.add(began["id"])
            else:
                lost = True
        told = (f"their text is in 'before' of {_of_writes(sorted(held))}"
            + (", but for some whose text the journal no longer holds" if lost else "")
            if held else "the journal no longer holds their text")
        named = " and ".join(_names_them(key, ids) for key, ids in by_key.items() if key)
        if named:
            told = (f"{named}{f', but for those of {_of_writes(unnamed)}' if unnamed else ''}; "
                    f"{told}")
        return (f"any that a revert wrote among them ({told}"
                f"{f'; {SAME_TEXT}' if unnamed else ''}), ")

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
