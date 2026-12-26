"""What became of an earlier `attach_file` of the same file to the same page.

A file is the same by its name and its bytes: no key is asked of the caller, for the call
made again after a lost answer is often another turn of the agent's. The row of a write
holds the hash of all that (`Asked.request_hash`), and the last one that may have put the
file on the page decides (`Earlier.of`): `done`, by the block it names; left without an
outcome, by what Notion says of its upload, whose `expiry_time` is null once it is attached
and never before. A row whose request to the page never went made nothing, and decides
nothing; nor does it hide the row before it.

The file is known by the path of its link (`flatten.path_hash`), which the row keeps. A
block whose link has another path may show another file a person put in it, or ours, Notion
having spelled the paths anew: it has ours where the token's user edited it last, with no later
`delete_blocks` of Trove's on the page, and its name, where Notion gives one, is ours; otherwise
that cannot be told, and the call is refused (`Earlier._in_place`).

In a files property the file is known after a lost answer by not being one of those of its
name that were there before (`namesakes`). That is no proof, not even in the call that lost
it: before its look a person may have removed the file, or renamed it, and put one of its
name there. So the row says of a file told so that it is known by its name alone (`BY_NAME`),
for good, each answer says it (`There.warned`), and no revert takes that file out.

Notion does not say which block shows an upload. So the block of a lost answer is looked
for among the children of the page (`Earlier.settled`), and where more than one could be
it, or none is, or a person edited it since, or a later `delete_blocks` hides whether one did,
nothing is guessed: `Unclear`. Nothing here is written, to Notion or to the journal. The revert
of the write reads its block the same way (`attach_revert`).
"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import datetime
from functools import partial
from typing import Any, NamedTuple

from trove import db, write_protocol
from trove.flatten import hosted, path_hash
from trove.notion import NotionClient
from trove.sync import body_read, write_area
from trove.sync.attach_field import Field, Files, named
from trove.sync.write_journal import (
    BY_NAME,
    WITHOUT_OUTCOME,
    Ambiguous,
    Failed,
    after_of,
    ended_at,
    ended_unsent,
    lost_long_before,
    made_since,
    once_sent,
    one_made,
    open_before,
    read,
)
from trove.upload_files import block_of
from trove.version import canonical_json
from trove.write_base import Refused, as_compared


class Asked(NamedTuple):
    """The file a call puts on a page, and the kind of block that shows it; `field`: the
    property it goes in, in place of the body."""

    page_id: str
    name: str
    sha256: str
    block: str
    field: Field | None = None

    def request_hash(self) -> str:
        return hashlib.sha256(canonical_json({
            "op": "attach_file", "page_id": self.page_id,
            "place": "body" if self.field is None else f"property:{self.field.pid}",
            "name": self.name, "sha256": self.sha256,
        }).encode()).hexdigest()


class There(NamedTuple):
    """The file is on the page: what the write of `row` made there, as its row keeps it;
    `page`: as read to find it, where it was; `leaving`: the revert of that write left without
    an outcome."""

    row: sqlite3.Row
    made: Mapping[str, Any]
    page: dict[str, Any] | None = None
    leaving: sqlite3.Row | None = None

    def warned(self) -> dict:
        """What the answer says beside of a file that a revert may yet take off, or that is
        known `BY_NAME`: of no file both, for what is known so has no revert that is sent."""
        write_id = self.row["id"]
        if self.leaving is not None:
            return {"warning": (
                f"the file is there now, but the outcome of write {self.leaving['id']}, the "
                "revert of it, is not known: its request may still land and take the file off. "
                "If the file is needed, call attach_file again later; if not, revert write "
                f"{write_id} again, or, where that is refused, take the file off by hand")}
        if BY_NAME not in self.made:
            return {}
        return {"warning": (
            f"the file of write {write_id} is known by its name alone: it was not there under "
            "that name before that write, but a person may have put it there; the revert of "
            f"write {write_id} does not take it out")}


class Waiting(NamedTuple):
    """The upload of `row` is on no page, and can still be put on one."""

    row: sqlite3.Row


class Lapsed(NamedTuple):
    """The upload of `row` was put on no page within its hour, and no more can be."""

    row: sqlite3.Row


class Unclear(NamedTuple):
    """The write of `row` may have put the file there: `why` that cannot be told."""

    row: sqlite3.Row
    why: str


class Earlier:
    """The look for it, by the daemon's connection and client; `bot` gives the id of the
    token's user."""

    def __init__(self, conn: sqlite3.Connection, client: NotionClient,
                 bot: Callable[[], str]) -> None:
        self._conn = conn
        self._client = client
        self._bot = bot

    def of(self, asked: Asked, live: Mapping[str, Any],
           arrived: float) -> There | Waiting | Lapsed | Unclear | None:
        """What became of the last write that may have put the file there; None where there
        is none, or it was reverted, or its block is in the page no more: the file is to be
        put there anew. One reverted has no revert left, so its block, though a person took
        it out of the trash, is none the caller could take off again.
        `Failed` where that block cannot be read now. `live`: the page as just read;
        `arrived`: when the caller's wait began."""
        row = self._conn.execute(
            "SELECT * FROM writes WHERE target_id = ? AND op = 'attach_file' "
            f"AND request_hash = ? AND (state = 'done' OR {_MAY_HAVE_LANDED}) "
            "ORDER BY id DESC LIMIT 1", (asked.page_id, asked.request_hash())).fetchone()
        if row is None:
            return None
        if row["state"] != "done":
            return self.settled(row, asked, arrived)
        if row["reverted_by"] is not None:
            return None
        if asked.field is not None:
            held = self.in_field(row, asked.field, asked.field.files(live),
                                 _LOOK.format("property"))
            return None if held is None else self._there(row)
        try:
            return self._there(row) if self._in_place(row, asked, arrived) else None
        except Failed as exc:
            raise Failed(exc.code, f"write {row['id']} put this file on the page, and whether it "
                         f"is still there could not be read ({exc.message}); nothing was written",
                         exc.status, answered=exc.answered, reached=exc.reached) from None

    def in_field(self, row: sqlite3.Row, field: Field, files: Files, then: str,
                 beside: Iterable[str] = ()) -> dict | None:
        """The file the write of `row` put in the property, among the `files` it holds now,
        whatever a person named it since; None where it holds it no more. Were Notion to
        spell the paths anew, no file would be known by them: so `version_conflict`, ending
        in `then`, where one of its name is there that no row knows, nor is of those seen
        `beside` it."""
        made = after_of(row)
        for one in files:
            if made.get("path_hash") is not None and path_hash(one) == made["path_hash"]:
                return one
        if {*self._paths(row["target_id"]), *beside}.issuperset(named(files, made["name"])):
            return None
        raise Refused("version_conflict", f"the file of write {row['id']} is not in property "
                      f"{field.name!r} now, or cannot be told from the {made['name']!r} that is "
                      f"there{then}")

    def _paths(self, page_id: str) -> set[str]:
        """The `path_hash` of every file an attach_file put in a property of the page, and in
        its body: each upload has a path of its own, so those hide no file of a property."""
        return {path for (path,) in self._conn.execute(
            "SELECT json_extract(after_json, '$.path_hash') FROM writes "
            "WHERE target_id = ? AND op = 'attach_file'", (page_id,)) if path is not None}

    def _there(self, row: sqlite3.Row) -> There:
        return There(row, after_of(row), leaving=self.left_open(row["id"]))

    def left_open(self, write_id: int) -> sqlite3.Row | None:
        """The last revert of the write that was left without an outcome."""
        return self._conn.execute(
            f"SELECT * FROM writes WHERE op = 'revert' AND reverts = ? AND {WITHOUT_OUTCOME} "
            "ORDER BY id DESC LIMIT 1", (write_id,)).fetchone()

    def _in_place(self, row: sqlite3.Row, asked: Asked, arrived: float) -> bool:
        """Whether the block of the write of `row` is in the body of the page, at any depth,
        with its file, whatever a person did to the block: not where it is of another kind
        now, or shows a link. `version_conflict` where the file has another path than the row
        keeps, or the row keeps none, unless the block is `_left_as_made` and the name, where
        Notion gives it, is ours."""
        made = after_of(row)
        block = self.block(made["block_id"], arrived)
        # The kind is looked at by itself: nobody saw what Notion leaves under the old key.
        if (block is None or block.get("type") != asked.block or not hosted(block.get(asked.block))
                or not self.in_page(asked.page_id, block, arrived)):
            return False
        known = path_hash(block[asked.block])
        if known is not None and known == made.get("path_hash"):
            return True
        if shows(block, asked.block, asked.name) and self._left_as_made(row, block, arrived):
            return True
        raise Refused("version_conflict", f"block {block['id']}, which write {row['id']} put on "
                      "the page, may show another file now: it is not known by its link, and "
                      "the block was edited or moved since, or a later delete_blocks on the page "
                      "hides whether it was, or the file has another name"
                      f"{_LOOK.format('block')}")

    def _left_as_made(self, row: sqlite3.Row, block: Mapping[str, Any], arrived: float) -> bool:
        """Whether the token's user edited `block` last, and no later write of Trove's may hide
        that a person had put another file in it (`_deleted_since`)."""
        return not self._deleted_since(row) and self.edited_by_me(block, arrived)

    def _deleted_since(self, row: sqlite3.Row) -> bool:
        """Whether a `delete_blocks` of Trove's may have gone to the page after the write of
        `row`: its revert makes the token's user the last editor of each block it brings
        back, whatever a person had put in it, and whom Notion names where a person took the
        block out of the trash nobody saw. One that ended before any request of it went
        (`ended_unsent`) took none. Which blocks it took is not looked at: past the keep of
        the journal its row holds none, nor whether a request went. No `update_block` takes a
        block with a file."""
        return not all(map(ended_unsent, self._conn.execute(
            "SELECT state, after_json FROM writes WHERE target_id = ? AND id > ? "
            "AND op = 'delete_blocks' AND state NOT IN ('refused', 'dry_run')",
            (row["target_id"], row["id"]))))

    def block(self, block_id: str, arrived: float) -> dict | None:
        """The block as Notion has it now; None for one in its trash, or that the
        integration cannot read."""
        block = self._get(arrived, self._client.get_block, block_id, unreadable_none=True)
        return None if block is None or block.get("in_trash") else block

    def in_page(self, page_id: str, block: dict, arrived: float) -> bool:
        """Whether `block`, as just read, is in the body of the page, at any depth."""
        return write_area.in_body(
            page_id, block["id"],
            lambda oid: block if oid == block["id"] else self.block(oid, arrived))

    def me(self, arrived: float) -> str:
        """The id of the token's user."""
        return self._get(arrived, lambda _me: self._bot(), "me")

    def edited_by_me(self, block: Mapping[str, Any], arrived: float) -> bool:
        """Whether the token's user is the last editor of `block`: a person who moved it
        within the page is its last editor, as after an edit."""
        return (block.get("last_edited_by") or {}).get("id") == self.me(arrived)

    def settled(self, row: sqlite3.Row, asked: Asked,
                arrived: float) -> There | Waiting | Lapsed | Unclear:
        """What became of the request of `row` that put its upload on the page, its answer
        lost. Whatever keeps that from being told, a bug of ours too, is `Unclear`."""
        try:
            with once_sent():
                return self._settled(row, asked, arrived)
        except Failed as exc:
            return Unclear(row, f"whether write {row['id']} put the file on the page could not "
                                f"be read ({exc.message})")

    def _attached(self, row: sqlite3.Row, arrived: float) -> datetime | Waiting | Lapsed | Unclear:
        """What Notion says of the upload of `row`: when it was created, by its own clock,
        where it is attached; else what that leaves of it."""
        upload = self._get(arrived, self._client.get_file_upload, after_of(row)["upload_id"])
        status, expires = upload.get("status"), upload.get("expiry_time", "")
        if status == "expired":
            return Lapsed(row)
        until, since = _moment(expires), _moment(upload.get("created_time"))
        if status == "uploaded" and until is not None:
            # By Notion's own clock, that of this machine only where the answer told no time.
            answer = self._client.last_answer()
            now = (answer.moment() if answer is not None else None) or db.now_utc()
            return Waiting(row) if until > now else Lapsed(row)
        if status != "uploaded" or expires is not None or since is None:
            return Unclear(row, f"what Notion says of the upload of write {row['id']} does not "
                                "tell whether it is on the page")
        return since

    def _settled(self, row: sqlite3.Row, asked: Asked,
                 arrived: float) -> There | Waiting | Lapsed | Unclear:
        since = self._attached(row, arrived)
        if not isinstance(since, datetime):
            return since
        if asked.field is not None:
            return self._put_in(asked.field, row, asked, arrived)
        # Attached. A block is made no sooner than the upload it shows: both times are
        # Notion's own, cut to the minute alike, whatever the clock of this machine says. Nor
        # is it made long after its request lost the answer: such a one is of another program
        # with the token.
        me = self.me(arrived)
        lost_at = ended_at(row)
        listed = (b for b in self._children(asked.page_id, arrived)
                  if shows(b, asked.block, asked.name)
                  and not lost_long_before(lost_at, datetime.fromisoformat(b["created_time"])))
        found = made_since(self._conn, row["id"], listed, me, since,
                           op="attach_file", named="json_extract(after_json, '$.block_id')")
        try:
            block = one_made(found, partial(self._open_other, row, asked), "block")
        except Ambiguous as exc:
            which = (f"more than one {asked.block} block made since could be it: {exc}"
                     if exc.other is None else f"block {exc} could be it, or the one of write "
                                               f"{exc.other}, left without an outcome")
        else:
            if block is None:
                which = ("its block is not among those of the top level now: it may have been "
                         "moved or deleted")
            elif self._left_as_made(row, block, arrived):
                return There(row, made_of(block, asked.block))
            else:
                which = (f"block {block['id']} could be it, but was edited or moved by someone "
                         "else since, or a later delete_blocks on the page hides whether it was, "
                         "and may show another file")
        return Unclear(row, f"write {row['id']} put the file on the page, and {which}; {_ANYWAY}")

    def _put_in(self, field: Field, row: sqlite3.Row, asked: Asked,
                arrived: float) -> There | Unclear:
        """The one file of the name asked in the property that was not there before the
        request of `row` and that no other row knows; the page is read after its upload was
        said to be attached."""
        page = self._get(arrived, self._client.get_page, asked.page_id)
        known = {*after_of(row)["namesakes"], *self._paths(asked.page_id)}
        found = [path for path in named(field.files(page), asked.name) if path not in known]
        other = next((other["id"] for other in self._open_beside(row, asked)
                      if not set(found) <= set(after_of(other)["namesakes"])), None)
        there = f"in property {field.name!r}"
        if len(found) > 1:
            which = f"more than one {asked.name!r} {there} could be it"
        elif not found or not found[0]:
            which = f"it is not {there} under its name now: it may have been renamed or removed"
        elif other is not None:
            which = (f"the {asked.name!r} {there} could be it, or the one of write {other}, "
                     "left without an outcome")
        else:
            return There(row, {"path_hash": found[0], BY_NAME: True}, page)
        return Unclear(row, f"write {row['id']} put the file on the page, and {which}; {_ANYWAY}")

    def _open_other(self, row: sqlite3.Row, asked: Asked, block: dict) -> int | None:
        """Another attach_file to the page, left without an outcome, that may have made
        `block`: one of a file the same block would show."""
        return open_before(self._open_beside(row, asked),
                           datetime.fromisoformat(block["created_time"]))

    def _open_beside(self, row: sqlite3.Row, asked: Asked) -> list[sqlite3.Row]:
        """The other attach_file writes to the same place of the page, left without an
        outcome, whose file could not be told from the one asked. In a property, whose files
        have no time, not one that lost its answer long before that of `row` was opened: the
        file looked for was not there yet when the list of `row` was made (`namesakes`)."""
        others = self._conn.execute(
            "SELECT id, state, created_at, finished_at, after_json FROM writes WHERE target_id = ? "
            f"AND op = 'attach_file' AND id != ? AND {_MAY_HAVE_LANDED} ORDER BY id",
            (asked.page_id, row["id"]))
        place = None if asked.field is None else asked.field.pid
        opened = datetime.fromisoformat(row["created_at"])
        return [other for other in others if (kept := after_of(other)).get("property") == place
                and _alike(asked, kept["name"])
                and (place is None or not lost_long_before(ended_at(other), opened))]

    def _children(self, page_id: str, arrived: float) -> Iterator[dict]:
        """The blocks of the top level of the page, a page of the listing at a time."""
        reader = body_read.Reader(self._client)
        cursor: str | None = None
        while True:
            time_for(arrived, _READ_S, _TO_READ)
            blocks, cursor = reader.page(page_id, cursor)
            yield from blocks
            if cursor is None:
                return

    def _get(self, arrived: float, call: Callable[[str], Any], oid: str, *,
             unreadable_none: bool = False) -> Any:
        """One read of Notion, begun only while the call has time for it."""
        time_for(arrived, _READ_S, _TO_READ)
        return read(call, oid, unreadable_none=unreadable_none)


# A row left without an outcome whose request to the page went: its upload is kept with that.
_MAY_HAVE_LANDED = f"({WITHOUT_OUTCOME} AND json_extract(after_json, '$.upload_id') IS NOT NULL)"
# What one read takes, and what it is for, as `time_for` says it.
_READ_S = write_protocol.call_seconds(gets=1)
_TO_READ = "look for the file"
_ANYWAY = "to put the file there all the same, send it under another name"
# The way on where what is there cannot be told from the file.
_LOOK = ("; nothing was written: look at the {}, and where the file is not there send it under "
         "another name")


def time_for(arrived: float, seconds: float, to_do: str) -> None:
    """`Failed` where requests of `seconds` would end past the caller's wait for its answer.
    `to_do`: what they are for, in words."""
    if (taken := too_late(arrived, seconds)) is not None:
        raise Failed("busy", f"{taken}, and has no time left to {to_do}: call again")


def too_late(arrived: float, seconds: float) -> str | None:
    """How long the call has taken, in words, where requests of `seconds` would end past the
    caller's wait for its answer; None where they would not."""
    spent = time.monotonic() - arrived
    return (f"the call has taken {spent:.0f} s"
            if write_protocol.past_answer(spent, seconds, 1.0) else None)


def _moment(stamp: Any) -> datetime | None:
    """A time Notion gives, or None where it is none."""
    try:
        moment = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo is not None else None


def made_of(block: Mapping[str, Any], kind: str) -> dict[str, Any]:
    """What the row keeps of the block that shows its file: its id, and what the file is known
    by, where Notion gave its link."""
    known = path_hash(block.get(kind))
    return {"block_id": block["id"], **({} if known is None else {"path_hash": known})}


def shows(block: Mapping[str, Any], kind: str, name: str) -> bool:
    """Whether the block could show the file `name`, uploaded: of its `kind`, which is the key
    of what it holds too, and by its name where Notion gives that, which it does of a `file`
    alone."""
    shown = block.get(kind)
    return (block.get("type") == kind
            and isinstance(shown, dict) and shown.get("type") == "file"
            and (kind != "file"
                 or as_compared(shown.get("name") or "") == as_compared(name)))


def _alike(asked: Asked, name: str) -> bool:
    """Whether the file `name`, put where the one asked is, could not be told from it."""
    same = as_compared(name) == as_compared(asked.name)
    if asked.field is not None:
        return same
    return block_of(name, (name,)) == asked.block and (asked.block != "file" or same)
