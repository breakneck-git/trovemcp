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
the first of its calls found (`Reverts.began`). The revert of a revert that
only trashed blocks an append made, by their ids, puts that row back where it
stood by one append, journaled as one (`made`), where the body before is the
body found with that row in it at one place (`_row_out`): no block around it is
touched.

Where a revert does not put the body back, its refusal says what does. A body
before that one call does not write back, and a revert stopped with the body it
left not known, name the one way by hand (`body_write.by_hand`), and the page history for
where `append_body` no longer follows it, and so does a revert that finds the
body edited after one broken off left a part of the body before at its start or its
end, or all of it (`_unreplace_open`); a body one call does not
read, the page history alone (`body_write.FROM_HISTORY`); the blocks left to trash that a revert
again refuses, `delete_blocks` (`left_by_hand`).
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Callable, Container, Iterator, Mapping
from functools import partial
from itertools import chain
from typing import Any, NamedTuple, overload

from trove import body, write_protocol
from trove.notion import NotionClient
from trove.settings import bare
from trove.sync import body_read, body_write
from trove.sync.body_write import (
    BACK_AT_LEAST,
    FROM_HISTORY,
    LAST_LOOK,
    LEFT_AS,
    BodyChanged,
    Came,
    Found,
    OutOfTime,
    Pace,
    Spent,
    Writer,
    admit_trash,
    after_read,
    appends,
    asked_of,
    at_the_end,
    body_kept,
    by_hand,
    by_parent,
    carried_out,
    carries_all,
    copy_holding,
    elsewhere,
    ended,
    expected_version,
    finished,
    fits_one_call,
    found_block,
    guarded,
    inside_copy,
    kept_before,
    or_else,
    parent_of,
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
    before_repeat,
    broke_once_sent,
    once_sent,
    past_keep,
    read,
)
from trove.tool_names import LIST_WRITES
from trove.version import canonical_json
from trove.write_base import Refused

# What a refusal says of a revert that keeps no version of the body it left.
NOT_KNOWN = "the body it left is not known"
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


def _not_in(live: list[dict[str, Any]], block_ids: list[str]) -> list[str]:
    """Those of `block_ids` that are not in the body `live`."""
    return [b for b in block_ids if found_block(live, b, None) is None]


def not_at_the_end(write_id: int | None, trashed: list[str]) -> Refused:
    """The blocks `trashed` by a delete_blocks are not brought back (`body_write.revertible`),
    refused before any of them is read in the trash."""
    return Refused(
        "invalid_value",
        f"write {write_id} trashed blocks that did not stand at the end of "
        f"their parent ({', '.join(trashed)}): Notion brings a block out of "
        "the trash to the end of its parent, not where it stood; they stay in "
        f"the trash: {_seen_first(trashed, ())}{DELETE_FROM_HISTORY}")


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
    reads: dict[str, int] | None, *, made: list[str], dry_run: bool, since: Came, above: Spent,
    look: float, yet: Yet | None = None,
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
    no time to read is left for a call again.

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
            reads or {}, writer, made=made, dry_run=dry_run, since=since, yet=yet))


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
        if bare(parent_of(block)[1]) != bare(under[bare(block_id)]):
            return looked, f"block {block_id} went to the trash from another place", False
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
    reads: dict[str, int], writer: Writer, *, made: list[str], dry_run: bool, since: Came,
    yet: Yet | None,
) -> dict:
    waited, live, pace = since.reads(conn, client, page_id)
    try:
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
                    reads, writer, made=made, dry_run=dry_run, since=since,
                    yet=yet and yet._replace(landed=None))
    if going and (body_read.own_content(going) or not whole):
        if not revertible(rest, siblings):
            raise not_at_the_end(journal.reverts, rest)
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

    def warning(whole: bool, left: int, said: str | None = None) -> dict[str, str]:
        unread = None if whole else _not_read_after(journal.reverts, left)
        every = [*filter(None, [said, stays, unread])]
        return {"warning": "; ".join(every)} if every else {}

    if dry_run:
        n = len(writer.old) - len(looked)
        return journal.dry_run(restore=len(looked), **({"left": n} if n else {}),
                               **warning(whole, n))
    for block in going:
        # The blocks in the trash were read since the body was.
        now = body_read.block_tree(client, block["id"])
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
                with body_kept(conn, client, page_id, expected):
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
    if writer.astray:
        after["warning"] = "; ".join([*writer.astray, to_move_back(
            journal.reverts, more=bool(left))])
    return {"ok": True, "write_id": journal.id, "restored": writer.trashed, "left": left,
            **after, **warning(whole, len(left), after.get("warning"))}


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
            f"body_version, those nobody edited since of the {whose}'s blocks not yet "
            f"trashed: {', '.join(left)}")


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


def broken_off(part: Part, write_id: int | None, way: str) -> str:
    """What the refusal of a revert says where one of write `write_id` before it, broken off,
    left a `part` of the body before on a page edited since. `way`: how the body before is
    put back by hand."""
    return (f"write {part.by}, a revert of write {write_id} broken off, left "
            f"{'all' if part.whole else 'a part'} of the body before {part.place}, to trash "
            f"with the blocks that stood {'after' if part.at_start else 'before'} it: {way}")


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
    part_by: Part | None = None, row_out: str | None = None,
    settle: Callable[[str], None] | None = None, stay: tuple[int, str] | None = None,
) -> dict:
    """The revert of a write by the body before it: a replace, an append
    journaled without its blocks, or a revert of either (`whose`). `request`:
    the markdown of that body, and the version the write left, as for
    `replace_body`. `began`: the row that holds that body, named where the call
    does not write it back (`by_hand`). `part_by`: what the revert of it broken off
    left of that body, at the version `request` gives; the body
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
    return _trashing(conn, client, journal, page_id, whose, partial(
        _unreplace_open, conn, client, journal, page_id, request, stood,
        admit=admit, since=since, began=began, part_by=part_by, row_out=row_out, settle=settle,
        stay=stay))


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
    try:
        with or_else(FROM_HISTORY):
            waited, live, _pace = read_on(conn, client, journal, page_id, expected, since)
        ours = _to_trash(live, left, gone)
    except Failed as exc:
        if exc.code != "version_conflict":
            raise
        raise Failed(exc.code, f"{exc.message}; {left_by_hand(writer.whose, left)}") from None
    return _trash_some(conn, client, journal, page_id, live, ours, expected, writer,
                       admit=admit, dry_run=dry_run, since=since, waited=waited,
                       written=written)


def _unreplace_open(
    conn: sqlite3.Connection, client: NotionClient, journal: Journal, page_id: str,
    request: dict, stood: tuple[int | None, str] | None, writer: Writer, *,
    admit: Callable[[str], None], since: Came, began: int,
    part_by: Part | None, row_out: str | None,
    settle: Callable[[str], None] | None, stay: tuple[int, str] | None,
) -> dict:
    expected = expected_version(request)
    dry_run: bool = request["dry_run"]
    try:
        with or_else(FROM_HISTORY):
            waited, live, pace = read_on(conn, client, journal, page_id, expected, since)
    except Failed as exc:
        if exc.code != "version_conflict" or part_by is None:
            raise
        raise Failed(exc.code, f"{exc.message}; "
                     f"{broken_off(part_by, journal.reverts, by_hand(began))}") from None
    put_back = None if row_out is None else _row_out(live, request["markdown"], row_out)
    if put_back is not None:
        row, position = put_back
        writer.made = []
        with or_else(by_hand(began)):
            writer.of = sized(row, "a revert", "the blocks it puts back")
        return after_read(conn, client, journal, page_id, request, row, position, expected,
                           writer, live, replace=False, admit=None, waited=waited,
                           pace=pace, way=by_hand(began))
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
    copy = None if stay is None else _row_out(stays, request["markdown"], stay[1])
    if copy is not None and copy[1] == "start":
        made = body.Parsed(copy[0])
    else:
        with kept_before(began):
            stays, made = [], asked_of(request, replace=True, parse=body.parsed)[0]
    blocks = made.blocks
    with or_else(by_hand(began)):
        writer.of = sized(blocks, "a revert", "the body before")
    # The markdown of this body is what a revert of this one writes back.
    carries_all(body.render(live), "the revert", by_hand(began))
    return warned(_copy_then_trash(
        conn, client, journal, page_id, live, blocks, expected, writer, admit=admit,
        dry_run=dry_run, since=since, waited=waited, pace=pace, began=began, settle=settle,
        stays=stays, copies=copies), made.changed)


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
    waited: Spent, pace: Pace, began: int, settle: Callable[[str], None] | None,
    stays: list[dict[str, Any]], copies: int,
) -> dict:
    """`blocks`, the body before a write, written at the end of the body `live`,
    read at `expected` at `pace`, then the blocks of the top level of `live` to the trash,
    from the first. `began`: the row that holds that body, `settle`: the first of them goes
    there ahead of all (`unreplace`). `stays`: the blocks of `live` that are of the body before
    and are left where they stand; `blocks` is then the copy of the one before them, written at
    the start, ahead of the `copies` that reverts broken off left there (`Part.at_start`), which
    go to the trash with the rest.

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
    hand (`by_hand`); the trashes do not: as many as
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
    writer.began = began
    with or_else(by_hand(began)):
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
        try:
            with body_kept(conn, client, page_id, expected, writer, live):
                writer.trash_first()
        except (Failed, Unknown) as exc:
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
        with body_kept(conn, client, page_id, expected, writer, live):
            writer.append(page_id, blocks, {"type": "start" if stays else "end"}, writer.tree)
        whole = True
        with once_sent():
            now = body_read.tree(conn, client, page_id, body_read.Reader(client, known=known))
        if not body.alike(with_copy(), now):
            raise BodyChanged(
                "the body read once the body before was written back is not the one "
                "that leaves: someone edited it meanwhile, or Notion keeps the text in "
                "another form; nothing was sent to the trash after it was written")
        # Only a block that is in the body just read goes to the trash from it.
        _to_trash(now, writer.old, 0, told=True)
    except (Failed, Unknown) as exc:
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
    `expected`; the answer of the revert, with those it left."""
    writer.until = since.at + write_protocol.CALL_SECONDS_MAX
    with body_kept(conn, client, page_id, expected, writer, kept):
        return carried_out(conn, client, journal, page_id, [], None, writer, kept=kept)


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


def unappended_at(conn: sqlite3.Connection, live: list[dict[str, Any]], page_id: str,
                  versions: list[str]) -> str | None:
    """The version of the body `live`, as read now, where it is one of `versions`, those a
    revert of an append that ended at a trash can have left (`_either`);
    else None."""
    now = body.render(live).version
    if now not in versions:
        body_write.copy_behind(conn, page_id, now)
        return None
    return now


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
            f"{'them' if several else 'it'}; {_missing(as_they_stood([*gone, *_not_in(live, left)], siblings))}")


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
        live = body_read.tree(conn, client, page_id)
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


def _back_by_hand(row: sqlite3.Row, progress: dict[str, Any], began: int, *,
                  kept: bool) -> str:
    """How the body before is put back by hand after `row`, a write of a body edited since:
    by row `began`, which holds that body, with what a revert broken off left of it named;
    from the page history where no row holds it any more (not `kept`)."""
    if not kept:
        return FROM_HISTORY
    if "copied" in progress and progress.get("written"):
        return broken_off(Part.of(row["id"], progress), row["reverts"], by_hand(began))
    return by_hand(began)


def _not_told(row: sqlite3.Row, progress: dict[str, Any]) -> Refused:
    """The refusal of the revert of a write whose outcome is not known, where neither its row
    nor the body tells it (`Reverts.known`)."""
    unknown = f"write {row['id']} is unknown"
    if not progress.get("made"):
        return Refused("invalid_value", f"{unknown}: it may or may not have landed; look at "
                       "the page first and write what it should hold")
    return Refused(
        "invalid_value",
        f"{unknown}: {progress['written']} of {progress['of']} blocks were written, and one more "
        "request of it may have landed; the body is not the one those blocks left, by that "
        "request or by an edit since; nothing was sent; by hand: read_body with_ids, then "
        "delete_blocks what the write wrote and nobody edited since; at the top level the "
        f"blocks known to be its own are {', '.join(progress['made'])}")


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
    block whose trash may land yet is named while it is not one of them."""
    asked = [*(progress.get("trashed_ids") or []), *progress["left"]]
    left = [b for b in asked if bare(b) not in gone]
    kept = {k: v for k, v in progress.items() if k != "may_go" or v in left}
    return not left, {
        "after_json": canonical_json({
            **kept, "trashed_ids": [b for b in asked if bare(b) in gone], "left": left}),
        "version_after": version}


class Reverts:
    """The rows of the reverts of one write in the journal: what of the write is
    still to carry back, and at which version of the body (`left_by_reverts`),
    and the row whose body before a revert brings back (`began`)."""

    def __init__(self, conn: sqlite3.Connection, client: NotionClient) -> None:
        self._conn = conn
        self._client = client

    def settled(self, row: sqlite3.Row, page_id: str, since: Came, *,
                way: str | None = None) -> sqlite3.Row:
        """`row`, of a write whose body after could not be read (`left_as`), with the version
        of that body, where the body as read now is the one the write left; any other row as
        it is. The version is kept in the row: a call again reads nothing for it. A body that
        is another is `version_conflict`; one Notion does not read, `Failed`; the row stays,
        and nothing is sent. `way`: how to go on by hand; None, by the blocks a write of
        a body made, or by the body before it.

        The row of a create_page has the version of the body in `after_json`
        (`body_version`), its `version_after` being that of the fields."""
        progress = after_of(row)
        if not isinstance(progress, dict) or LEFT_AS not in progress:
            return row
        of_a_page = "body_version" in progress
        held = progress["body_version"] if of_a_page else row["version_after"]
        if held not in (None, VERSION_UNKNOWN):
            return row
        with since.once(self._client):
            live = body_read.tree(self._conn, self._client, page_id)
        version = body.render(live).version
        if body.kept_as(live) != progress[LEFT_AS]:
            body_write.copy_behind(self._conn, page_id, version)
            raise Failed(
                "version_conflict",
                f"the body is not the one write {row['id']} left: it could not be read then, and "
                "someone edited it since, or Notion keeps the text in another form; nothing was "
                f"written; {way or self._by_hand_after(row, progress)}")
        kept = Journal(self._conn)
        kept.id = row["id"]
        if of_a_page:
            kept.update(after_json=canonical_json({**progress, "body_version": version}))
        else:
            kept.update(version_after=version)
        settled: sqlite3.Row = self._conn.execute(
            "SELECT * FROM writes WHERE id = ?", (row["id"],)).fetchone()
        return settled

    def _begun(self, write_id: int) -> bool:
        """Whether a revert of write `write_id` may have moved the body: one that ended
        (`last_revert`), or whose daemon stopped once a request of it went."""
        return self.last_revert(write_id, True) is not None or any(
            not after_of(row).get(UNSENT) for row in self._conn.execute(
                "SELECT after_json FROM writes WHERE op = 'revert' AND reverts = ? AND "
                f"(state = 'pending' OR (state = '{UNKNOWN}' AND reason = ?))",
                (write_id, STOPPED)))

    def known(self, row: sqlite3.Row, page_id: str, since: Came,
              ) -> tuple[sqlite3.Row, Callable[[str], None] | None]:
        """`row` of an append_body or a delete_blocks whose outcome is not known, closed by
        what the body as read now tells of it: `done` where all of it landed, `failed` where a
        part did, with that part and the version of the body to revert it at. Where none of it
        stands, closed `failed` and refused: there is nothing to revert. Where the body does
        not tell, refused, the row left as it is; nothing is sent either way. A read Notion
        fails is `Failed`, raised. A call again finds the row closed and reads nothing here.

        A block of a delete_blocks whose trash may land yet (`may_go`) and that stands in the
        body: the row is not closed, but looked at again by the next call, and what closes it
        is given back, for the revert to call once that block is in the trash (`undelete`).
        Nor is it closed before each block of it was read, by as many calls as that takes."""
        progress = after_of(row)
        yet = progress.get("may_go")
        whole, fields = (self._known_delete if row["op"] == "delete_blocks"
                         else self._known_append)(row, page_id, progress, since)
        closed = Journal(self._conn)
        closed.id = row["id"]
        if fields is None and yet is not None:
            raise Refused("invalid_value", f"write {row['id']} did not land so far, or was undone "
                          "since: nothing of it stands; nothing to revert; revert it again if "
                          f"block {yet} goes to the trash: the answer to that was lost")
        if fields is None:
            closed.close("failed", reason="not_landed")
            raise Refused("invalid_value", f"write {row['id']} did not land, or was undone "
                          "since: nothing of it stands; nothing to revert")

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
        now: sqlite3.Row = self._conn.execute(
            "SELECT * FROM writes WHERE id = ?", (row["id"],)).fetchone()
        return now, landed if stands else None

    def replaced(self, row: sqlite3.Row, page_id: str, since: Came,
                 ) -> tuple[sqlite3.Row, Callable[[str], None] | None]:
        """`row` of a replace_body whose last trash has no outcome known, with the version of
        the body as read now, the one the revert goes on from: with the block of that trash in
        it or without (`versions`). Without, the trash landed, and the row is closed so. With,
        the first of the body is that block, and the trash may land yet: the row stays, to be
        looked at again, and what closes it is given back, for the revert to call once the
        block is in the trash (`unreplace`); with the body as before the write even so,
        `invalid_value`. A body that is neither is `version_conflict`; nothing is sent."""
        progress = after_of(row)
        live = since.reads(self._conn, self._client, page_id).live
        version, versions = body.render(live).version, progress["versions"]
        kept = Journal(self._conn)
        kept.id = row["id"]
        trashed = progress["trashed"] + 1
        whole = trashed == progress["of_old"]

        def landed(left: str) -> None:
            kept.close("done" if whole else "failed", reason=None if whole else row["reason"],
                       version_after=left, after_json=canonical_json(
                           {**{k: v for k, v in progress.items() if k != "versions"},
                            "trashed": trashed, **({} if trashed > 1 else {"first_lost": True})}))

        now = body.kept_as(live)
        stands = now == versions[0]
        if now not in versions:
            body_write.copy_behind(self._conn, page_id, version)
            raise Failed(
                "version_conflict",
                f"the body is not one write {row['id']}, whose outcome is not known, can have "
                "left: someone edited it since, or Notion keeps the text in another form; "
                f"nothing was written; {self._by_hand_after(row, progress)}")
        if stands and version == row["version_before"]:
            raise Refused("invalid_value", "the body reads as it did before write "
                          f"{row['id']}: nothing to revert so far; revert it again if the first "
                          "block of the body goes to the trash: the answer to that was lost")
        if stands:
            kept.update(version_after=version)
        else:
            landed(version)
        found: sqlite3.Row = self._conn.execute(
            "SELECT * FROM writes WHERE id = ?", (row["id"],)).fetchone()
        return found, landed if stands else None

    def _known_append(self, row: sqlite3.Row, page_id: str, progress: dict[str, Any],
                      since: Came) -> tuple[bool, dict[str, Any] | None]:
        """Of `known`: whether all the blocks were written, and what the row is to say; None
        where none was. The blocks of a request whose answer did not come are named nowhere:
        where it landed, the body is not the one the requests answered left."""
        made = progress.get("made")
        whole = progress.get("written") == progress.get("of")
        if made and row["version_after"] not in (None, VERSION_UNKNOWN):
            return whole, {}  # read after them; the revert reads the body at that version
        if made and LEFT_AS not in progress:
            raise _not_told(row, progress)
        with since.once(self._client):
            live = body_read.tree(self._conn, self._client, page_id)
        version = body.render(live).version
        if not made and version == row["version_before"]:
            return False, None
        if not made or body.kept_as(live) != progress[LEFT_AS]:
            body_write.copy_behind(self._conn, page_id, version)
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
        live = since.reads(self._conn, self._client, page_id).live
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
        for parent_id, stood in siblings.items():
            rest = [b for b in stood if bare(b) not in gone]
            if not rest and stood_after[parent_id] is not None:
                rest = [stood_after[parent_id]]
            if bare(parent_id) != bare(page_id) and found_block(live, parent_id, None) is None \
                    or not at_the_end(live, page_id, {parent_id: rest}):
                raise _delete_not_told(row, asked, "the blocks beside them do not stand as the "
                                       "write found them")
        whole, fields = _told_of(progress, gone, body.render(live).version)
        return (whole if all_read else None), fields

    def _by_hand_after(self, row: sqlite3.Row, progress: dict[str, Any]) -> str:
        """How the write of a body `row` is undone by hand, its body edited since."""
        if "made" in progress:
            return left_by_hand("append", progress["made"])
        first = self.began(row)
        return _back_by_hand(row, progress, first["id"],
                             kept=self.lost_start(row, first) is None)

    def _taken_up(self, write_id: int, by: int, page_id: str, made: list[str], version: str,
                  left: list[str], siblings: dict[str, list[str]] | None, *, since: Came,
                  in_body: bool, whose: str = "append") -> tuple[list[str], str] | None:
        """Where revert `by` of write `write_id` left its body unread
        (`unknown`) or ended at a trash, the body as read now, if that revert can have left it: what
        of the write is still to carry back and its version. The revert of an
        append, by the versions its row keeps (`versions`), the first of `left` not moved
        elsewhere with the body at the second; of a delete_blocks
        (`siblings`, where its blocks stood), by the body the delete left,
        `version`. A row with neither: None, the caller refuses as before. A body
        neither can have left is `version_conflict`; one Notion does not read,
        `Failed`; nothing is sent either way."""
        row = self._conn.execute("SELECT state, after_json FROM writes WHERE id = ?",
                                 (by,)).fetchone()
        if in_body:
            progress = after_of(row)
            versions = progress.get("versions") if isinstance(progress, dict) else None
            if not versions:
                return None
            now = unappended_at(self._conn, since.reads(self._conn, self._client, page_id).live,
                                page_id, versions)
            if now is not None and not (self._gone(by, now, left) and self._elsewhere(left[0])):
                return left, now
            ended = ("whose outcome is not known" if row["state"] == UNKNOWN
                     else "that failed part way")
            still = f"the first of these may be in the trash already; " \
                    f"{left_by_hand(whose, left)}"
        elif siblings is None:
            return None  # journaled before where its blocks stood was kept
        else:
            ended = ("whose outcome is not known" if row["state"] == UNKNOWN
                     else "that did not read the body it left")
            taken = undeleted_at(self._conn, since.reads(self._conn, self._client, page_id).live,
                                 page_id, made, siblings, version)
            if taken is not None:
                return taken
            live = since.reads(self._conn, self._client, page_id).live
            still = gone_again(live, made, left, write_id, siblings) or (
                "the delete's blocks to carry back (the first may have landed already): "
                + ", ".join(block_id for block_id in made if block_id in left))
        raise Failed(
            "version_conflict",
            f"the body has changed since write {by}, a revert of write {write_id} {ended}: "
            f"read it again with read_body; nothing was written; {still}")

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
        A revert may have moved the body when it trashed or restored blocks, read
        the body after them (a request whose answer was lost may have landed), or
        failed after one was sent; one that did none of these stopped before any,
        and is passed over. Its body after `unknown`, the body is read now and
        taken up from where that revert can have left it: where its row tells the one it
        left, from that one (`settled`), else by `_taken_up`; or
        its body after not known otherwise, refused: the caller is told what to do
        by hand with the blocks left (`by_hand`). Last, how many of the first of the blocks to
        trash may be in the trash already (`_gone`). `since`: the call; the body read to close
        a row is read by it alone; that of `_taken_up` is the one the revert goes on from.

        The last such revert of a replace may have stopped before the body before
        stood written back and read (`copied` false in its row:
        `_copy_then_trash`): a part of that body stands at the end, or at the start, or
        none. With the version of the body it left known, no blocks are left and
        that version is given: the body before is written whole anew after all
        that stands there, the part among it, or, that part at the start, its first block
        alone (`unreplace`). Its body
        after not known, no revert takes it up: refused, with the way by hand
        (`body_write.by_hand`) from the row that holds the body before, `began`. Where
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
        # Of the reverts closed here as stopped among their trashes, the blocks
        # each had left that are in the body as just read; None, that body not read.
        in_the_body: dict[int, list[str] | None] = {}
        # The version of the body before the write: where its blocks are of the
        # body, a revert stopped that left none of them left that body.
        before = None if not in_body else lost_start or self._conn.execute(
            "SELECT version_before FROM writes WHERE id = ?",
            (write_id if began is None else began,)).fetchone()["version_before"]
        for row in self._conn.execute(
            "SELECT id, after_json, version_after FROM writes WHERE op = 'revert' "
            f"AND reverts = ? AND (state = 'pending' OR (state = '{UNKNOWN}' AND reason = ?)) "
            "ORDER BY id", (write_id, STOPPED)
        ).fetchall():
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
                moved, there = self._close_stopped(
                    since, row["id"], page_id, left,
                    version if earlier is None else earlier[0]["version_after"],
                    in_body=in_body, unmoved="not_landed", before=before,
                    kept_unmoved=None if left is None else {"left": left},
                    kept_moved={"copied": False} if left is None else {"left": left})
            if moved:
                in_the_body[row["id"]] = there
        last = self.last_revert(write_id, made is not None)
        if last is None:
            return made, version, 0
        last = self.settled(last[0], page_id, since, way=None if began is None else
                            _back_by_hand(*last, began, kept=lost_start is None)), last[1]
        left, after, by = last[1].get("left"), last[0]["version_after"], last[0]["id"]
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
                   else body_write.by_hand(write_id if began is None else began)),
            )
        if left is None:  # journaled before `left` was kept: all the append made
            assert made is not None
            left = made
        if after == VERSION_UNKNOWN or last[1].get("versions"):
            taken = self._taken_up(write_id, by, page_id, made or [], version, left, siblings,
                                   since=since, in_body=in_body, whose=whose)
            if taken is not None:
                return (*taken, self._gone(by, taken[1], left))
        if after is None or after == VERSION_UNKNOWN:
            # Closed for a daemon stopped, here or at a call before: the one `unknown`
            # left here. `_taken_up` has answered for a row with versions of its
            # own, and for that of a delete, whose body after is never without one.
            stopped_at = last[0]["state"] == UNKNOWN
            raise Refused(
                "invalid_value",
                f"write {write_id} was reverted in part by write {by}, "
                + (self._stopped_trashing(
                    left, in_the_body.get(by), by_hand,
                    "the blocks that stood before the body before, written back whole"
                    if last[1].get("copied") and not last[1].get("at_start")
                    else f"the blocks of the {whose}")
                   if stopped_at else
                   f"and {NOT_KNOWN}: {by_hand(left)}"),
            )
        return left, after, self._gone(by, after, left)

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
                self._conn, self._client, page_id, blocks or [], version, in_body=in_body)
        kept = kept_unmoved if still else kept_moved
        after = {} if kept is None else {"after_json": canonical_json(kept)}
        if still:
            stopped.close("failed", reason=unmoved, **after)
            return False, there
        all_gone = blocks is None or (bool(blocks) and there == [])
        if before is not None and all_gone and now == before:
            own = self._conn.execute(
                "SELECT after_json, before_json, version_before FROM writes WHERE id = ?",
                (row_id,)).fetchone()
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

    def _elsewhere(self, block_id: str) -> bool:
        """Whether a block no longer in the body is read to be out of the trash: moved to
        another page, it leaves the body as its trash does."""
        now = read(self._client.get_block, block_id, unreadable_none=True)
        return now is not None and not now.get("in_trash")

    def _gone(self, by: int, version: str, left: list[str]) -> int:
        """How many of the first of `left`, the blocks revert `by` left to trash,
        may be in the trash already with the body at `version`
        (`_to_trash`): one where it ended at a trash
        and the body is as with that trash landed, the second of the `versions`
        its row keeps; none otherwise. Any of them for a row journaled before
        `left` was kept: `left` is all the append made, of which what it trashed
        is no longer in the body."""
        row = self._conn.execute("SELECT after_json FROM writes WHERE id = ?", (by,)).fetchone()
        progress = after_of(row)
        if "left" not in progress:
            return len(left)
        versions = progress.get("versions") or []
        return int(len(versions) == 2 and version == versions[1])

    def last_revert(self, write_id: int, unkept: bool, *,
                     below: int | None = None) -> tuple[sqlite3.Row, dict[str, Any]] | None:
        """The last revert of write `write_id` (below row `below`) that may have
        moved the body (`_moved_by_reverts`): its row, where the version it left
        is, and its `after_json`, where what it left (`left`) is; None with no
        such revert."""
        return next(self._moved_by_reverts(write_id, unkept, below), None)

    def part_left(self, write_id: int) -> Part | None:
        """What the reverts of write `write_id`, broken off, left of the body before on the
        page, where the last of them left it; None with nothing. That one may have written
        nothing, the part at the start being there before it: the part is of the last that
        wrote some of it."""
        # The rows before the last are read only where it wrote nothing.
        reverts = self._moved_by_reverts(write_id, False)
        last = next(reverts, None)
        if last is None or last[1].get("copied") is not False:
            return None
        wrote = next((r for r in chain([last], reverts) if r[1].get("written")), None)
        if last[1].get("at_start"):
            return Part.of((wrote or last)[0]["id"], last[1])
        return None if wrote is None else Part.of(wrote[0]["id"], wrote[1])

    def _moved_by_reverts(self, write_id: int, unkept: bool, below: int | None = None,
                          ) -> Iterator[tuple[sqlite3.Row, dict[str, Any]]]:
        """The reverts of write `write_id` (below row `below`) that may have moved
        the body, the last first, each row with its `after_json`: those that go
        on from one another (`left_by_reverts`).

        None from before the last revert of one of them (`reverted_by`): that put
        the body as the write left it, and the revert of the write starts from the
        row of the write again, what was done before it counting for nothing, by
        the revert reverted or by one after it that failed.

        A row that keeps no `left` counts where the write is an append or a delete
        (`unkept`), whose row was journaled before `left` was kept; it is passed
        over where it is a replace, whose revert then wrote the body before again
        in one call, another way that leaves nothing to take up. One that keeps
        `copied` was to write the body before back first: failed with nothing of it
        written and no block trashed, it moved nothing, and is passed over: so
        is one that sent no request (`UNSENT`), which has neither `left` nor a
        version after."""
        for row in self._conn.execute(
            "SELECT * FROM writes WHERE op = 'revert' AND reverts = ? AND id < ? "
            f"AND state IN ('done', 'failed', '{UNKNOWN}') AND id > ? ORDER BY id DESC",
            (write_id, below if below is not None else 2**63 - 1,
             self._since_reverted(write_id)),
        ):
            progress = after_of(row)
            if not isinstance(progress, dict) \
                    or not (unkept or "left" in progress or "copied" in progress):
                continue
            landed = broke_once_sent(row)
            if row["version_after"] is None and not landed \
                    and not (progress.get("trashed") or progress.get("restored_ids")):
                continue
            if "copied" in progress and row["state"] == "failed" and not landed \
                    and not moved_blocks(progress):
                continue
            yield row, progress

    def _since_reverted(self, write_id: int) -> int:
        """The row of the last revert of a revert of write `write_id` (0: none):
        that put the body back as the write left it, and no revert of the write
        before it counts for one after."""
        return int(self._conn.execute(
            "SELECT COALESCE(MAX(reverted_by), 0) FROM writes WHERE op = 'revert' "
            "AND reverts = ?", (write_id,)).fetchone()[0])

    def began(self, row: sqlite3.Row) -> sqlite3.Row:
        """The row whose `before_json` and `version_before` are the body before
        what `row` did: its own, but for a revert that went on from others of the
        same write (`_moved_by_reverts`), where it is the first of those: each
        after it read a body the ones before had moved already. One of them whose
        bodies are gone past [sync] writes_keep_days holds none and is not it: the
        row given may then hold a body the first had moved (`lost_start`)."""
        first = row
        if row["op"] == "revert" and row["reverts"] is not None:
            for earlier, progress in self._moved_by_reverts(
                    row["reverts"], self._made_by(row["reverts"]), row["id"]):
                if PAST_KEEP not in progress:
                    first = earlier
        return first

    def lost_start(self, row: sqlite3.Row, began: sqlite3.Row) -> str | None:
        """The version of the body the write that `row` reverts left, where `began`,
        the row `row` begins from, does not hold it; None where it does. It does not
        where a revert before `row` took a part of that write out and its bodies are gone
        past [sync] writes_keep_days: `began` then found the body at another version
        than the write left, which a row keeps past the keep."""
        if row["op"] != "revert" or row["reverts"] is None:
            return None
        undone = self._conn.execute(
            "SELECT version_after FROM writes WHERE id = ?", (row["reverts"],)).fetchone()
        if undone is None or began["version_before"] == undone["version_after"]:
            return None
        return undone["version_after"] or VERSION_UNKNOWN

    def _made_by(self, write_id: int) -> bool:
        """Whether the row of write `write_id` keeps the blocks it made by their
        ids (`made`): an append, or the revert that put back a row of them. Its
        bodies gone past [sync] writes_keep_days, `made` with them, it is told by
        what the row still says: an append, or the revert of a revert of one.
        That one may have written the body before whole instead; whether a row
        of blocks goes back is for the version of the body to say (`_row_out`)."""
        undone = self._conn.execute(
            "SELECT * FROM writes WHERE id = ?", (write_id,)).fetchone()
        if undone is None:
            return False
        if not past_keep(undone):
            kept = after_of(undone)
            return isinstance(kept, dict) and "made" in kept
        if undone["op"] != "revert":
            return bool(undone["op"] == "append_body")
        taken = self._conn.execute(
            "SELECT reverts FROM writes WHERE op = 'revert' AND id = ?",
            (undone["reverts"],)).fetchone()
        return taken is not None and taken["reverts"] is not None \
            and self._made_by(taken["reverts"])

    def put_back_unknown(self, write_id: int) -> int | None:
        """The last revert of write `write_id` that puts back the blocks it took
        out (`took_a_row`, journaled as an append: `made`) and whose outcome is
        not known (`unknown`), since the last revert of it that was itself
        reverted: it may have moved the body. None with no such revert."""
        for row in self._conn.execute(
            "SELECT id, after_json FROM writes WHERE op = 'revert' AND reverts = ? "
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
        if row["op"] != "revert" or row["reverts"] is None or not progress.get("trashed") \
                or progress.get("written") or "copied" in progress:
            return False
        undone = self._conn.execute(
            "SELECT reverted_by FROM writes WHERE id = ?", (row["reverts"],)).fetchone()
        return undone is not None and undone["reverted_by"] == row["id"] \
            and self._made_by(row["reverts"])

    def begun_anew(self, write_id: int) -> bool:
        """Whether a revert of write `write_id` was itself reverted by calls that
        moved the body: it is written anew since, by its markdown, and no block of
        it is the one the write made. A revert reverted with nothing written and
        no block sent to the trash (it had trashed none itself, and every block
        stood) left the blocks of the write as they were: not so.

        The calls are every revert below the one reverted, however far down: the
        revert of a revert that moved no block may itself write the body anew."""
        return any(
            broke_once_sent(row)
            or moved_blocks(after_of(row))
            for row in self._conn.execute(
                "WITH RECURSIVE undone(id) AS ("
                "SELECT id FROM writes WHERE op = 'revert' AND reverts = ? "
                "AND reverted_by IS NOT NULL "
                "UNION SELECT again.id FROM writes AS again "
                "JOIN undone ON again.op = 'revert' AND again.reverts = undone.id) "
                "SELECT again.reason, again.after_json FROM writes AS again "
                "JOIN undone ON again.op = 'revert' AND again.reverts = undone.id",
                (write_id,)))
