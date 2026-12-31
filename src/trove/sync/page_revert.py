"""The reverse of a done write, carried out from its row: what undoes each operation,
which rows have a revert and which are refused one, and a write an earlier daemon
stopped in, looked at to tell whether it landed.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any

from trove import body, write_protocol
from trove.flatten import flatten_value, hosted
from trove.notion import REQUEST_S, NotionClient
from trove.profiles import OP_LEVEL, TRASH_LEVEL, Profile, trash_level
from trove.settings import Source, bare
from trove.sync import (
    attach_revert,
    body_revert,
    body_write,
    page_values,
    write_place,
    writes_admin,
)
from trove.sync.attach_field import Row
from trove.sync.attach_repeat import Earlier
from trove.sync.attach_revert import TAKE_OFF, TAKE_OUT
from trove.sync.body_revert import NOT_KNOWN, Reverts, moved_blocks
from trove.sync.page_move import PageMoves
from trove.sync.page_write import PageWrites
from trove.sync.pages import by_id, flagged_gone, names_by_id
from trove.sync.write_journal import (
    STOPPED,
    UNKNOWN,
    UNSENT,
    VERSION_UNKNOWN,
    Failed,
    Journal,
    after_of,
    before_of,
    broke_once_sent,
    in_trash,
    moved_in_or_out,
    past_keep,
    revert_again,
    target_name,
)
from trove.sync.write_place import Places
from trove.tool_names import LIST_WRITES
from trove.write_base import Refused
from trove.write_protocol import WRITE_VALUE_CHARS_MAX
from trove.write_values import RELATION_MAX, Planned, hosted_names, restore, with_kept

log = logging.getLogger("trove.sync.write")

# The writes that keep the page's version and what they change in their row before
# their PATCH is sent (`PageWrites.carry_out`, `PageWrites.flip`): a page that still
# holds it shows the write did not land, or was undone since.
_BEFORE_SENT = frozenset({"update_page", "trash_page", "restore_page"})
# Those whose own outcome, not known, their row and the body tell (`Reverts.known`).
_TOLD_BY_BODY = frozenset({"append_body", "delete_blocks"})
# What undoes each operation.
REVERSE: Mapping[str, str] = {
    "update_page": "update_page", "trash_page": "restore_page", "restore_page": "trash_page",
    "create_page": "trash_page",
    # A body goes back by its markdown before; an append, by its blocks to the trash.
    "append_body": "replace_body", "replace_body": "replace_body",
    # A block goes back by its markdown before.
    "update_block": "update_block",
    # Blocks trashed come out of the trash, an operation of the same level, raised
    # alike by the pages and databases among them (`_admit_restore`,
    # `body_revert.undelete`); a revert of that is refused once done, and
    # carried on, as the delete's revert again, after it stopped part way.
    "delete_blocks": "delete_blocks",
    # Back to the parent it left.
    "move_page": "move_page",
    # The block that shows the file goes to the trash. By a name of its own: what is said of
    # a delete_blocks and taken up from its row is not so of this one, and it has no reverse:
    # attach_file puts the file there again.
    "attach_file": TAKE_OFF,
    **writes_admin.REVERSE,
}
# The level of each: that of the operation, and to take a file off that to put it there.
REVERSE_LEVEL: Mapping[str, str] = {
    op: OP_LEVEL["attach_file" if op == TAKE_OFF else op] for op in REVERSE.values()}
# The largest id a row can have: SQLite takes no larger number.
_ROW_ID_MAX = 2**63 - 1


@dataclass(frozen=True)
class _Undo:
    """What the revert of a write of a page works with, whichever kind of write it was."""

    journal: Journal
    profile: Profile
    row: sqlite3.Row
    done: str  # what the row did: its op, or for a revert what that one carried out
    reverse: str
    page_id: str
    source: Source
    stored: sqlite3.Row
    live: dict
    admit: Callable[[str], None]
    progress: dict  # `after_json` of the row
    dry_run: bool
    since: body_write.Came
    # A write whose last trash may land yet: what closes its row once it has
    # (`Reverts.replaced`, `Reverts.known`).
    settle: Callable[[str], None] | None = None


class PageReverts:
    """The reverts of writes, by their rows."""

    def __init__(self, conn: sqlite3.Connection, client: NotionClient, places: Places,
                 page_writes: PageWrites, moves: PageMoves,
                 admin: writes_admin.AdminWrites, bot: Callable[[], str]) -> None:
        self._conn = conn
        self._client = client
        self._places = places
        self._page_writes = page_writes
        self._moves = moves
        self._admin = admin
        self._files = Earlier(conn, client, bot)

    @property
    def _reverts(self) -> Reverts:
        """The rows of the reverts of a write before, which a revert goes on from."""
        return Reverts(self._conn, self._client)

    def _row(self, write_id: int) -> sqlite3.Row | None:
        """The row of the write a caller names; None where there is none."""
        if not 0 < write_id <= _ROW_ID_MAX:
            return None
        return self._conn.execute("SELECT * FROM writes WHERE id = ?", (write_id,)).fetchone()

    def reverse_asked(self, write_id: Any) -> str | None:
        """The operation a revert of `write_id` carries out; None where none is told, or
        its row cannot be read: the call has no row of its own yet to journal that in, so
        `revert`, which reads the same row in its turns, meets the failure and tells it."""
        if isinstance(write_id, bool) or not isinstance(write_id, int):
            return None
        try:
            row = self._row(write_id)
            if row is None:
                return None
            reverse = REVERSE.get(self._done_op(row))
            return TAKE_OUT if reverse == TAKE_OFF and "property" in after_of(row) else reverse
        except Exception:
            log.warning("which turns the revert of write %d takes is not known: it takes both",
                        write_id, exc_info=True)
            return None

    # -- revert --------------------------------------------------------------

    def revert(self, journal: Journal, profile: Profile, request: dict,
               since: body_write.Came) -> dict:
        """The reverse of a done write, by its row."""
        write_id = request.get("write_id")
        if isinstance(write_id, bool) or not isinstance(write_id, int):
            raise Refused("invalid_value", f"write_id must be the id of a row of `{LIST_WRITES}`")
        row = self._row(write_id)
        if row is None:
            raise Refused("invalid_value", f"there is no write {write_id}")
        journal.note(target_kind=row["target_kind"], target_id=row["target_id"],
                     collection=row["collection"])
        if row["op"] == "revert" and row["state"] in ("failed", UNKNOWN) \
                and row["reverts"] is not None and self._done_op(row) == "delete_blocks":
            # A revert of a delete_blocks that stopped part way: the delete's
            # revert again, which takes up what it left in the trash.
            return self.revert(journal, profile, {**request, "write_id": row["reverts"]},
                               since)
        done = self._done_op(row)
        self._refuse_by_state(profile, row, done)
        _refuse_by_op(row, done)
        if row["target_kind"] != "page":
            return self._admin.revert(journal, profile, row, done,
                                      dry_run=request["dry_run"], arrived=since.at)
        if done == TAKE_OFF:
            raise Refused("invalid_value", f"write {write_id} took a file off the page; to put "
                          "it there again, attach_file the same file")
        reverse = REVERSE.get(done)
        if reverse is None or row["target_kind"] != "page" or not row["target_id"]:
            raise Refused("invalid_value", f"write {write_id} ({row['op']}) has no revert")
        page_id = row["target_id"]
        if done == "create_page" and self._conn.execute(
            "SELECT 1 FROM pages WHERE id = ?", (page_id,)
        ).fetchone() is None:
            # Made, but its write-through failed (db_fresh: false), or a window cut it.
            raise self._places.not_stored(
                page_id,
                f"write {write_id} made page {page_id}, but the page is not in Trove yet; "
                "retry after the next sync pass",
            )
        if reverse == "move_page":
            return self._undo_move(journal, profile, row, dry_run=request["dry_run"],
                                   arrived=since.at)
        source, stored = self._places.stored(page_id, gone_too=True)
        journal.note(collection=source.name)
        with self._places.held(profile, REVERSE_LEVEL[reverse], source,
                               page_id) as (live, admit):
            journal.reverts = write_id
            settle = None
            if row["state"] == UNKNOWN and done == "replace_body":
                row, settle = self._reverts.replaced(row, page_id, since)
            elif row["state"] == UNKNOWN:
                row, settle = self._reverts.known(row, page_id, since)
            if self._reverts.last_revert(write_id, True) is None:
                # The body is as the write left it, or edited since: no revert moved it.
                row = self._reverts.settled(
                    row, page_id, since,
                    way=_trash_all_the_same(page_id) if done == "create_page" else None)
            u = _Undo(journal, profile, row, done, reverse, page_id, source, stored, live, admit,
                      after_of(row), request["dry_run"], since, settle)
            if reverse == TAKE_OFF:
                return self._undo_attach(u)
            # A revert of a part of its revert wrote the body anew: the blocks it
            # made are others now, and it goes back by the body before it, below.
            # The blocks it made are kept by an append, and by the revert that put
            # back the row a revert of one took out (`body_revert.unreplace`).
            if u.progress.get("made") is not None and not self._reverts.begun_anew(write_id):
                return self._undo_append(u)
            if done == "delete_blocks":
                return self._undo_delete_blocks(u)
            if reverse == "update_block":
                return self._undo_update_block(u)
            if reverse == "replace_body":
                return self._undo_replace_body(u)
            if reverse == "update_page":
                return self._undo_update_page(u)
            return self._undo_flip(u)

    def _refuse_by_state(self, profile: Profile, row: sqlite3.Row, done: str) -> None:
        """Refused where the state of the row leaves nothing to revert, or nothing to check a
        revert against. The order is part of the answer: a row may be refused by several."""
        write_id = row["id"]
        if row["state"] == UNKNOWN and row["reason"] == STOPPED \
                and done in _BEFORE_SENT:
            self._stopped(profile, row)
        if row["state"] == UNKNOWN or (broke_once_sent(row) and not past_keep(row)):
            self._file_unknown(row)
        by_body = row["state"] == UNKNOWN and (row["op"] in _TOLD_BY_BODY or (
            row["op"] == "replace_body" and "versions" in after_of(row)))
        if row["state"] == UNKNOWN and not by_body:
            raise Refused(
                "invalid_value",
                f"write {write_id} is unknown: it may or may not have landed; look at the "
                f"{target_name(row['target_kind'])} first and write what it should hold",
            )
        if past_keep(row):
            raise Refused("invalid_value", f"journal row {write_id} past writes_keep_days: "
                          "what it overwrote is no longer kept")
        if by_body:
            return  # `Reverts.known`, the place of the page and the rights there asked first
        partly = _body_partly_written(row, done)
        # The body it left is not known, nor told by its row once it is read
        # (`Reverts.settled`).
        lost = partly and row["version_after"] in (None, VERSION_UNKNOWN) \
            and body_write.LEFT_AS not in after_of(row)
        if lost and done == "delete_blocks":
            progress = after_of(row)
            raise Refused(
                "invalid_value",
                f"write {write_id} sent blocks to the trash and failed part way, and "
                f"{NOT_KNOWN}: read_body, and bring back from the page "
                "history in Notion those it trashed "
                f"({', '.join(progress.get('trashed_ids') or [])}); "
                f"it left {', '.join(progress.get('left') or [])}",
            )
        if lost:
            # An edit of someone else's, a trash of its own that landed late, or a body
            # not read after: the row does not tell.
            progress = after_of(row)
            if "made" not in progress:
                then = ("read_body, then replace_body with this row's before_json, any edit "
                        "of the body carried over into it")
            elif progress.get("made_whole"):
                then = ('read_body with_ids, then delete_blocks the blocks "made" in this '
                        "row's after_json names that nobody has edited since")
            else:  # `made` is not all it made, or (an older row) not only that
                then = "read_body and remove what it wrote by hand"
            changed = row["reason"] == "version_conflict"
            raise Refused(
                "invalid_value",
                f"write {write_id} is partly written"
                + (", stopped as the body was not as it had read it" if changed else "")
                + f": {then}",
            )
        # A body partly written, with the body it left known, is reverted as a
        # done row is: the version check keeps it safe.
        if not partly and row["state"] == "failed" and broke_once_sent(row):
            raise Refused(
                "invalid_value",
                f"write {write_id} landed in Notion, but the daemon failed after it "
                f"({row['reason']}), so the journal holds no state after it to check "
                "against: look at the page and write what it should hold",
            )
        if row["state"] == "pending":
            raise Refused(
                "invalid_value",
                f"write {write_id} is pending: it may still land; see `{LIST_WRITES}` and "
                "revert it once it has ended",
            )
        if row["state"] != "done" and not partly:
            raise Refused(
                "invalid_value",
                f"write {write_id} is {row['state']}: it did not land as far as the daemon "
                "saw, or was undone since; nothing to revert",
            )
        if row["reverted_by"] is not None:
            # The reverts of these two have no revert of their own (`revert`,
            # `_undo_delete_blocks`).
            again = {"delete_blocks": "to trash the blocks again, delete_blocks them",
                     "attach_file": "to put the file there again, attach_file it",
                     }.get(row["op"], "revert that one to do it again")
            raise Refused(
                "invalid_value",
                f"write {write_id} is already reverted by write {row['reverted_by']}; {again}",
            )

    def _undo_move(self, journal: Journal, profile: Profile, row: sqlite3.Row, *,
                   dry_run: bool, arrived: float) -> dict:
        """The page back under the parent it left."""
        write_id, page_id = row["id"], row["target_id"]
        journal.reverts = write_id
        before = (before_of(row) or {}).get("parent") or {}
        after = after_of(row).get("parent") or {}
        return self._moves.move(journal, profile, page_id,
                                self._parent_asked(before, write_id),
                                missing=None, expected=after,
                                dry_run=dry_run, arrived=arrived)

    def _undo_attach(self, u: _Undo) -> dict:
        """The file off the page."""
        return attach_revert.take_off(self._conn, self._client, self._files, u.journal,
                                      Row(self._page_writes, u.page_id, u.source, u.stored),
                                      u.row, u.live, arrived=u.since.at, dry_run=u.dry_run,
                                      again=partial(self._places.at_place, u.profile,
                                                    REVERSE_LEVEL[u.reverse], u.page_id,
                                                    u.source))

    def _undo_append(self, u: _Undo) -> dict:
        """The blocks it made to the trash."""
        write_id = u.row["id"]
        made: list[str] = u.progress["made"]
        if not u.progress.get("made_whole", u.row["state"] == "done"):
            # A row that failed before `made_whole` was kept may list blocks
            # after the new ones: the answer to a put not at the end names them.
            raise Refused(
                "invalid_value",
                f"write {write_id} failed part way, and its journal cannot tell the "
                "blocks it made from those beside them: its blocks are not sent to "
                "the trash, which could take away blocks it did not write; read_body "
                "and remove what it wrote by hand",
            )
        # Only the blocks the append made and no revert of it trashed yet, at
        # the version the last write to take some of them left.
        left, version, gone = self._reverts.left_by_reverts(
            write_id, u.page_id, made, u.row["version_after"],
            partial(body_revert.left_by_hand, "append"), since=u.since, in_body=True)
        return body_revert.unappend(self._conn, self._client, u.journal, u.page_id, left,
                                   version, admit=u.admit, dry_run=u.dry_run,
                                   since=u.since, gone=gone)

    def _undo_delete_blocks(self, u: _Undo) -> dict:
        """The blocks it trashed out of the trash."""
        write_id = u.row["id"]
        if u.row["op"] == "revert":
            raise Refused("invalid_value", f"write {write_id} took blocks out of the trash "
                          "that a delete_blocks trashed; to trash them again, "
                          "delete_blocks them")
        # What no level reverts is said before the level is asked for: the
        # refusal of a level sends the caller to a profile that holds it.
        siblings = u.progress.get("siblings")
        trashed = u.progress.get("trashed_ids") or []
        # Notion brings a block out of the trash to the end of its parent:
        # only blocks that stood there come back where they were.
        if siblings is None:
            raise Refused(
                "invalid_value",
                f"write {write_id} was journaled before where its blocks stood was "
                "kept: Notion brings a block out of the trash to the end of its "
                "parent, and whether that is where they stood is not known; they stay "
                f"in the trash: {body_revert.from_history(trashed)}")
        yet = None
        if u.settle is not None:
            again = body_revert.goes_again(u.progress, trashed)
            yet = body_revert.Yet(u.progress["may_go"], u.settle if again else None)
        if (yet is None or yet.landed is None) and not body_write.revertible(trashed, siblings):
            raise body_revert.not_at_the_end(write_id, trashed)
        began, was_read = body_write.Came.now(self._client), u.since.found is not None
        _admit_restore(write_id, u.progress.get("own"), u.admit)
        # Else it is of what the call spent before that read.
        above = began.spent(self._client) if was_read else body_write.Spent()
        look = body_write.look_due(self._client, began)
        # A row that does not say what its blocks held (None) may hold a page.
        u.journal.carries_pages = u.progress.get("own") != []
        # The blocks it trashed and no revert of it restored yet, at the
        # version the last write to restore some of them left.
        left, version, _gone = self._reverts.left_by_reverts(
            write_id, u.page_id, trashed, u.row["version_after"],
            lambda left: f"read_body, then {body_revert.from_history(left)}",
            since=u.since, in_body=False, siblings=siblings)
        if yet is not None and yet.landed is not None:
            left = [*left, yet.block_id]
        left = body_revert.as_they_stood(left, siblings)
        if version == VERSION_UNKNOWN:
            raise _left_not_known(
                write_id, f"read_body, then {body_revert.from_history(left)}")
        return body_revert.undelete(self._conn, self._client, u.journal, u.page_id, left,
                                   siblings, version, u.progress.get("reads"), made=trashed,
                                   dry_run=u.dry_run, since=u.since, above=above, look=look,
                                   yet=yet)

    def _undo_update_block(self, u: _Undo) -> dict:
        """The markdown of the block before."""
        write_id = u.row["id"]
        if u.row["version_after"] == VERSION_UNKNOWN:
            raise _left_not_known(
                write_id, f"to put it back by hand, read_body, then update_block "
                f"{u.progress.get('block_id')} with its markdown before, in 'before' of write "
                f"{write_id} (tool {LIST_WRITES})")
        # The block's markdown before, at the version the update left.
        return body_write.update_block(
            self._conn, self._client, u.journal, u.page_id,
            write_place.asked_block_id(u.progress.get("block_id")),
            {"markdown": before_of(u.row),
             "expected_body_version": u.row["version_after"], "dry_run": u.dry_run},
            since=u.since, parse=body.parsed, back_of=write_id)

    def _undo_replace_body(self, u: _Undo) -> dict:
        """The body before the write: of a replace, and of an append whose blocks are not
        known, or are others now."""
        write_id = u.row["id"]
        whose = u.done.removesuffix("_body")
        # The body to bring back is the one before the write: where the row
        # is the last of the reverts of a write made in several calls, the
        # one the first of them found, not what the last still had to trash.
        began = self._reverts.began(u.row)
        lost_start = self._reverts.lost_start(u.row, began)
        # What an earlier revert of it left to trash, at the version that
        # one left: this one goes on with it, as that of an append does.
        rest, version, gone = self._reverts.left_by_reverts(
            write_id, u.page_id, None, u.row["version_after"],
            partial(body_revert.left_by_hand, whose), since=u.since, in_body=True,
            whose=whose, began=began["id"], lost_start=lost_start)
        if rest is not None:
            return body_revert.unappend(self._conn, self._client, u.journal, u.page_id, rest,
                                       version, admit=u.admit, dry_run=u.dry_run,
                                       since=u.since, gone=gone, whose=whose,
                                       written=0)
        part_by = self._reverts.part_left(write_id)
        if lost_start is not None:
            # The body is still to write, and no row holds it.
            raise Refused(
                "invalid_value",
                f"write {write_id} is one of the reverts that took write "
                f"{u.row['reverts']} out in parts, and the journal row of the first is "
                f"past writes_keep_days: the body write {u.row['reverts']} left is no "
                "longer kept; "
                + ("nothing was written: bring it back from the page history in Notion"
                   if part_by is None else
                   body_revert.left_on_the_page(write_id, part_by)))
        # The markdown before, at the version the write left (an append
        # journaled before its blocks were kept by id too), or the one a
        # revert broken off while it wrote that body back left.
        back = {"markdown": before_of(began),
                "expected_body_version": version, "dry_run": u.dry_run}
        # None of the blocks before it went to the trash: where they still
        # stand, only what it wrote goes there, and they keep their ids. A
        # revert that wrote the body before back found all it left to trash.
        # One that moved no block found the body it left, all of it: its
        # `of_old`, where it keeps one, counts what it was to trash.
        stood = None if u.progress.get("trashed") or u.settle is not None else (
            len(u.progress.get("left") or []) if "copied" in u.progress
            else None if u.row["op"] == "revert" and not moved_blocks(u.progress)
            else u.progress.get("of_old", 0), began["version_before"])
        # The first of them alone went there, or may yet, by a request whose answer was lost:
        # it comes back as a copy, and the others, if they stand, keep their ids.
        stay = (u.progress["of_old"] - 1, began["version_before"]) \
            if u.settle is not None or u.progress.get("first_lost") else None
        try:
            return body_revert.unreplace(
                self._conn, self._client, u.journal, u.page_id, back, stood, admit=u.admit,
                since=u.since, began=began["id"], whose=whose, part_by=part_by, settle=u.settle,
                stay=stay,
                row_out=began["version_before"] if self._reverts.took_a_row(u.row, u.progress)
                else None)
        except Refused as exc:
            if u.done != "append_body" or u.progress.get("made") is not None \
                    or exc.code != "invalid_value":
                raise
            raise Refused(exc.code, f"{exc.message}; write {write_id} was journaled "
                          "before the ids of its blocks were kept: its revert is by the "
                          "body before it") from None
        except Failed as exc:
            unsure = self._reverts.put_back_unknown(write_id) \
                if exc.code == "version_conflict" else None
            if unsure is None:
                raise
            raise Failed(exc.code, (
                f"{exc.message}; the body may have been changed by write {unsure}, "
                f"a revert of write {write_id} whose outcome is not known (it was to "
                f"put back the blocks write {write_id} took out): read_body and look "
                f"at the page; where those blocks stand, write {write_id} is undone "
                "already"), exc.status, answered=exc.answered) from None

    def _undo_update_page(self, u: _Undo) -> dict:
        """The values and the icon before."""
        write_id = u.row["id"]
        u.journal.open("pending")
        if u.stored["gone_at"] is not None:
            raise in_trash(u.page_id)
        record = page_values.read_record(u.row)
        if record is None:
            raise Refused(
                "invalid_value",
                f"write {write_id} keeps its values before in a form a revert does not "
                "read (raw objects by property id): put them back by hand from "
                f"`{LIST_WRITES}` with id={write_id}, which gives them whole, where the "
                f"list of `{LIST_WRITES}` leaves out one of more than {WRITE_VALUE_CHARS_MAX} "
                "characters (null)",
            )
        before, icon = record
        if edited := u.progress.get("not_as_asked"):
            now = by_id(u.live["properties"])
            came = [name for pid, raw in before.items() for name in _files_came(raw, now.get(pid))]
            raise Refused(
                "version_conflict",
                f"{', '.join(edited)} held another value than write {write_id} asked for when "
                "the page was read right after it: a person may have changed it meanwhile, and "
                "the revert does not write over that; nothing was written; "
                + (f"files Notion hosts came since ({', '.join(map(repr, came))}), which a list "
                   "without them would lose; " if came else "")
                + f"to undo the write by hand, update_page page_id={u.page_id} with the values "
                f"you want: those before it are in 'before' of write {write_id} "
                f"(tool {LIST_WRITES})")
        if hosted(icon):
            raise Refused(
                "invalid_value",
                f"write {write_id} replaced an icon Notion hosts: Notion cannot bring it "
                "back through its API; set it again by hand",
            )
        taken_out: list[str] = []
        told: dict[str, bool] = {}
        answer = self._page_writes.carry_out(
            u.journal, u.page_id, u.source, u.stored, u.live, u.row["version_after"],
            # Once a call: no refusal of `_planned_before` has the schema read again.
            lambda schema, live, icon_now: _planned_before(
                before, schema, live, u.progress.get("in_trash") or {},
                partial(self._in_trash_yet, u, taken_out, told)),
            profile=u.profile, level=REVERSE_LEVEL[u.reverse], icon=icon, dry_run=u.dry_run,
            arrived=u.since.at, refuse_lost=None, back_of=write_id,
            icon_left=icon if icon is page_values.KEEP else u.progress.get("icon"),
            left=page_values.Left(u.progress.get("fields")), trash_told=told,
        )
        return body_write.warned(answer, taken_out)

    def _in_trash_yet(self, u: _Undo, taken_out: list[str], told: dict[str, bool], name: str,
                      pages: list[str]) -> list[str]:
        """Those of `pages` the revert puts back into the relation `name`, which held them when
        its write was done, in the trash, and did not show them. The page is at the version the
        write left, and would be had one been restored and taken out since: one out of the
        trash is not put back, and `taken_out` says so. Refused where Notion finds one no more,
        for it would refuse the whole write; failed where it does not tell. `told`: by page,
        whether it is in the trash, of the relations asked for before."""
        write_id = u.row["id"]
        by_hand = (f"put the values back by hand: update_page page_id={u.page_id} with those in "
                   f"'before' of write {write_id} (tool {LIST_WRITES})")
        # After a page is asked for: the look at the page of the write, which reads no more than
        # the call did so far, and one request that hangs. The PATCH and the page read back have
        # no time of their own: past it the write is done and its row whole, the answer late.
        rest = REQUEST_S + write_protocol.call_seconds(
            self._client.asked() - u.since.asked - len(told))
        kept: list[str] = []
        out: list[str] = []
        unfound: list[str] = []
        for one in pages:
            trashed = told.get(one)
            try:
                if trashed is None:
                    trashed = self._places.trashed(one, arrived=u.since.at, rest=rest)
            except write_place.NoTimeToAsk as exc:
                raise Failed(exc.code, f"{name}: the call has no time left to ask Notion whether "
                             f"page {one}, in the trash when write {write_id} was done, still "
                             "is: there are many such pages, the page has long lists, which are "
                             "read whole, or Notion is slow or other writes were waited for; "
                             "nothing was written; revert again later; if it ends the same way "
                             f"then, {by_hand}, and the links to pages in the trash are lost for "
                             "good") from None
            except Failed as exc:
                raise Failed(exc.code, f"{name}: page {one} was in the trash when write "
                             f"{write_id} was done, and whether it still is could not be read: "
                             f"{exc.message}; nothing was written; revert again",
                             exc.status, answered=exc.answered) from None
            if trashed is not None:
                told[one] = trashed
            (unfound if trashed is None else kept if trashed else out).append(one)
        if unfound:
            raise Refused(
                "invalid_value",
                f"{name}: Notion finds no page {', '.join(unfound)}, which the relation linked "
                f"to in the trash when write {write_id} was done: it was deleted for good or "
                "closed to the integration, and Notion would refuse the whole revert; nothing "
                f"was written; open it to the integration and revert again, or {by_hand}, and the "
                "link to it is lost for good")
        if out:
            taken_out.append(f"{name}: {', '.join(out)} not put back: in the trash when write "
                             f"{write_id} was done, restored and taken out of the relation since")
        return kept

    def _undo_flip(self, u: _Undo) -> dict:
        """The page into the trash, or out of it."""
        write_id = u.row["id"]
        if u.done in ("trash_page", "restore_page"):
            moved_in_or_out(u.row, u.done == "trash_page", f"page {u.page_id}")
        u.journal.open("pending")
        # A page goes to the trash only as the write left it, fields, icon, cover and body;
        # one comes back from it as the write left its fields.
        trash = u.reverse == "trash_page"
        return self._page_writes.flip(
            u.journal, u.page_id, u.source, u.stored, u.live, profile=u.profile,
            level=REVERSE_LEVEL[u.reverse], trash=trash,
            expected=u.row["version_after"], dry_run=u.dry_run, arrived=u.since.at,
            body_since=(write_id, u.progress.get("body_version")) if trash else None,
            reverts=(write_id, u.progress.get("properties") or {}),
            then=_trash_all_the_same(u.page_id) if trash
            else "to bring it back all the same, restore_page it",
            left=page_values.Left(u.progress.get("fields"), trash, u.done == "create_page",
                                  *(u.progress.get(key, page_values.KEEP)
                                    for key in page_values.LOOKS)))

    def _file_unknown(self, row: sqlite3.Row) -> None:
        """Refused where the row, its outcome not known, is of an attach_file or of the revert
        of one: the same call made again tells what became of it. One whose file was still on
        its way to Notion (`UNSENT`) put nothing on the page, whatever stopped it."""
        done = self._done_op(row)
        if done == "attach_file" and after_of(row).get(UNSENT):
            raise Refused("invalid_value", f"write {row['id']} put nothing on the page: it was "
                          "stopped before the request that would; nothing to revert")
        if done == "attach_file":
            then = ("attach_file the same file again: it is looked for on the page first, and "
                    "put there only where Notion says it is not; then revert the write that "
                    "call answers with; where its 'warning' says that the file is known by its "
                    "name alone, take it out by hand instead")
        elif done == TAKE_OFF:
            then = revert_again(row["reverts"])
        else:
            return
        raise Refused("invalid_value",
                      f"write {row['id']} is unknown: it may or may not have landed; {then}")

    def _stopped(self, profile: Profile, row: sqlite3.Row) -> None:
        """A write of `_BEFORE_SENT` an earlier daemon stopped in (`close_stopped`):
        the page read, within the profile's level for its revert, to tell whether
        it landed. Holding what it held before the write, it did not land, or was
        undone since: the two look the same, and the row is closed `failed`.
        Otherwise it landed, or the page was edited since: the row stays `unknown`.
        Refused either way: there is nothing to revert, or nothing journaled after
        the write to check a revert against. A list of 25 or more that cannot be read
        whole does not tell: `outcome_unknown`, and the row stays as it is for the
        next revert to look again."""
        write_id, page_id = row["id"], row["target_id"]
        done = self._done_op(row)
        source, stored = self._places.stored(page_id, gone_too=True)
        page = self._places.allow_held(profile, REVERSE_LEVEL[REVERSE[done]], source, page_id)
        try:
            as_before = row["version_before"] is None or (
                not page_values.moved(
                    page, page_values.of_another_write(self._page_writes.read_whole(page)),
                    row["version_before"])
                and _holds_before(row, done, page)
                and self._holds_lists_before(row, stored, page))
        except Failed as exc:
            if exc.code != "notion_error":
                raise
            # `failed`, not `Unknown`: this revert has sent nothing.
            raise Failed("outcome_unknown", f"write {write_id} may have landed: its daemon "
                         f"stopped in the middle of it, and {exc.message}; call again to "
                         "look at it again") from None
        if as_before:
            stopped = Journal(self._conn)
            stopped.id = write_id
            stopped.close("failed", reason="not_landed")
            raise Refused("invalid_value", f"write {write_id}: its daemon stopped in the "
                          f"middle of it, and page {page_id} holds what it held before it: "
                          "it did not land, or was undone since; nothing to revert")
        raise Refused("invalid_value", f"write {write_id} may have landed: its daemon "
                      f"stopped in the middle of it, and page {page_id} is not as it was "
                      "before the write, by it or by another edit; look at the page and "
                      "write what it should hold")

    def _holds_lists_before(self, row: sqlite3.Row, stored: sqlite3.Row, page: dict) -> bool:
        """Whether the lists of 25 or more in `page` that the row's write changes are
        as the row kept them, whole: the version `_holds_before` goes by does not
        cover them. Fails `notion_error` where one cannot be read."""
        record = page_values.read_record(row)
        before = {} if record is None else {
            pid: raw for pid, raw in record[0].items() if isinstance(raw, dict)}
        schema = json.loads(stored["schema_json"] or "{}")
        names = names_by_id(schema)
        # Compared with what they were, not with what was sent, which no row keeps.
        # Not `_planned_before`: it refuses a list longer than one write puts back,
        # and nothing is put back here.
        lists = [Planned(pid, names.get(pid, pid), raw["type"], api=None, flat=None)
                 for pid, raw in before.items() if raw.get("type") in ("relation", "people")]
        if not page_values.cut(by_id(page["properties"]), lists):
            return True
        whole, unread, over = self._page_writes.lists(page, lists)
        if over or any(flatten_value(whole[p.pid]) != flatten_value(before[p.pid])
                       for p in lists if p.pid in whole and p.name not in unread):
            return False
        if unread:
            raise Failed("notion_error", page_values.unread_text(unread))
        return True

    def _parent_asked(self, parent: dict, write_id: int) -> dict:
        """The parent a revert moves a page back to, as `move_page` takes it."""
        place = self._places.named(parent)
        if "collection" in place or "page_id" in place:
            return place
        if "data_source_id" in place:
            raise Refused("unknown_collection", f"write {write_id} moved the page out of data "
                          f"source {place['data_source_id']}, which Trove does not sync")
        raise Refused("invalid_value", f"write {write_id} moved the page from "
                      f"{write_place.place_text(place)}: Notion moves a page only under a page "
                      "or into a data source, so it has no revert; move it back by hand")

    def _done_op(self, row: sqlite3.Row) -> str:
        """What a row did to its page: its own op, or for a revert the reverse of
        what the row it reverts did, by `reverts`; a row older than it, by
        `reverted_by`, which only a revert done left. A revert's row comes after
        the one it reverts, so the chain ends."""
        if row["op"] != "revert":
            return row["op"]
        if row["reverts"] is not None:
            undone = self._conn.execute(
                "SELECT * FROM writes WHERE id = ?", (row["reverts"],)).fetchone()
        else:
            undone = self._conn.execute(
                "SELECT * FROM writes WHERE reverted_by = ?", (row["id"],)).fetchone()
        return "" if undone is None else REVERSE.get(self._done_op(undone), "")


def _refuse_by_op(row: sqlite3.Row, done: str) -> None:
    """Refused where Notion cannot bring back what the write took."""
    write_id = row["id"]
    if done == "update_page_destructive":
        lost = _lost(row)
        raise Refused(
            "invalid_value",
            f"write {write_id} replaced files Notion hosts{f' ({lost})' if lost else ''}: "
            "Notion cannot bring them back through its API; attach them again by hand",
        )
    if done == "apply_template_destructive":
        raise Refused(
            "invalid_value",
            f"write {write_id} erased the body of the page: Notion cannot bring it back "
            "through its API — the row holds the body before as markdown "
            "(`before`), to write again with append_body or by hand from page history",
        )


def _files_came(raw: Any, now: Any) -> list[Any]:
    """The names of the files Notion hosts that a property holds `now` and did not in `raw`."""
    return list((Counter(hosted_names(now)) - Counter(hosted_names(raw))).elements())


def _planned_before(before: Mapping[str, Any], schema: dict, live: dict,
                    hidden: Mapping[str, list[str]],
                    in_trash_yet: Callable[[str, list[str]], list[str]]) -> list[Planned]:
    """The values a revert writes: the raw objects a row holds from before its write, each
    in its type's write form, the files Notion hosts as the page holds them now (`live`).
    `hidden`: by property id, the pages in the trash that a relation held after the write and
    did not show (`page_values.otherwise`). Whether it held them before is not known, and a list
    without them would lose the link for good, so those `in_trash_yet`, asked with the name of the
    relation, go with it. `version_conflict` where the page has no such property now, or one of
    another type."""
    names, known = names_by_id(schema), by_id(schema.get("properties") or {})
    planned = []
    for pid, raw in before.items():
        if not isinstance(raw, dict) or not isinstance(raw.get("type"), str):
            raise Refused("invalid_value", f"the journal holds no value of {pid} to put back")
        name, now = names.get(pid, f"property {pid}"), live.get(pid)
        if now is None:
            raise Refused("version_conflict", f"{name} is not among the properties of the page "
                          "now: it was deleted, or it links to a database the integration has no "
                          "access to; nothing was written")
        if now["type"] != raw["type"]:
            raise Refused("version_conflict", f"{name} was of type {raw['type']} and is of type "
                          f"{now['type']} now; nothing was written")
        # The version a write left is of the page read after it: a file put there as the
        # write landed is in it, and does not stop the revert by that.
        if came := _files_came(raw, now):
            raise Refused("version_conflict", f"{name} holds files Notion hosts that it did not "
                          f"before the write ({', '.join(map(repr, came))}): the revert would "
                          "lose them; undo the write by hand")
        shown = {bare(one["id"]) for one in raw.get("relation") or []}
        unseen = [one for one in hidden.get(pid) or [] if bare(one) not in shown]
        if unseen and (kept := in_trash_yet(name, unseen)):
            raw = {**raw, "relation": [*(raw.get("relation") or []), *({"id": i} for i in kept)]}
            if (count := len({one["id"] for one in raw["relation"]})) > RELATION_MAX:
                raise Refused("invalid_value", f"{name}: {count} pages to put back with those in "
                              f"the trash that Notion does not show ({', '.join(kept)}), and a "
                              f"relation takes at most {RELATION_MAX}; nothing was written")
        planned.append(with_kept(restore(pid, name, raw, known.get(pid)), now)[0])
    return planned


def _admit_restore(write_id: int, own: list[str] | None,
                   admit: Callable[[str], None]) -> None:
    """The level the revert of delete_blocks `write_id` needs, whether it starts or
    goes on, asked of `admit`: that which trashes the pages and databases in the
    blocks it named, the types its row keeps (`own`), whether or not it got to them
    before it stopped. A row journaled before they were kept (None) may have named
    any."""
    level = trash_level(TRASH_LEVEL if own is None else own)
    try:
        admit(level)
    except Refused as exc:
        what, trash = next(body_write.TRASHED_AS[k] for k, v in TRASH_LEVEL.items() if v == level)
        restore = REVERSE[trash]
        if own is None:
            why = (f"write {write_id} was journaled before what its blocks held was kept: "
                   f"they may be or hold {what}")
            out = (f"call by a profile that holds {level}, or bring the blocks back from the "
                   "page history in Notion")
        else:
            why = f"write {write_id} was asked to trash blocks that are or hold {what}"
            out = "call by a profile that holds the level"
        raise Refused(exc.code, f"{why}, and its revert takes level {level}, as {restore} "
                      f"does; {exc.message}; nothing was written: {out}") from None


def _trash_all_the_same(page_id: str) -> str:
    """How a page a revert does not trash, for it changed since, is trashed by the caller."""
    return (f"to trash it all the same, trash_page page_id={page_id} with "
            "expected_version from query")


def _left_not_known(write_id: int, way: str) -> Refused:
    """The refusal of a revert of a write whose row holds neither the version of the body it
    left nor what tells that body (`left_as`): the body could not be read after the write, or
    was read as another. `way`: how to undo the write by hand."""
    return Refused("version_conflict",
                   f"the body write {write_id} left is not known: it could not be read then, or "
                   "was not as the write leaves it, so whether it has changed since is not known "
                   f"either; nothing was written; {way}")


def _body_partly_written(row: sqlite3.Row, op: str) -> bool:
    """A body write, `op` what the row did (a revert's the reverse it carried
    out), that failed after some of it landed: blocks written or old
    ones trashed by its `after_json`, or the daemon failed after a request was
    sent."""
    if op not in ("append_body", "replace_body", "delete_blocks") or row["state"] != "failed":
        return False
    if broke_once_sent(row):
        return True
    progress = after_of(row)
    return moved_blocks(progress) or bool(progress.get("trashed_ids"))


def _lost(row: sqlite3.Row) -> str:
    """The files Notion hosts that a row's write lost, from its before and its after."""
    held = page_values.read_record(row)
    after = (after_of(row) or {}).get("properties") or {}
    names = [repr(n) for pid, raw in (held[0] if held else {}).items()
             for n in (Counter(hosted_names(raw)) - Counter(hosted_names(after.get(pid)))).elements()]
    if held and hosted(held[1]):
        names.append("the icon")
    return ", ".join(names)


def _holds_before(row: sqlite3.Row, done: str, page: dict) -> bool:
    """Whether `page` as read now, at the row's `version_before` (`page_values.moved`), holds
    what the row of a `_BEFORE_SENT` write kept before its PATCH that the version
    does not cover: its trash flag or the icon the write would have changed."""
    if done in ("trash_page", "restore_page"):
        before = before_of(row)
        return isinstance(before, dict) and before.get("in_trash") == flagged_gone(page)
    record = page_values.read_record(row)
    icon = page_values.KEEP if record is None else record[1]
    return icon is page_values.KEEP or page_values.icon_as(page, icon)
