"""What became of an earlier `attach_file` of the same file to the same page.

A file is the same by its name and its bytes: no key is asked of the caller, for the call
made again after a lost answer is often another turn of the agent's. The row of a write
holds the hash of all that (`Asked.request_hash`), and the last one that may have put the
file on the page decides (`Earlier.of`): `done`, by the block it names; left without an
outcome, by what Notion says of its upload, whose `expiry_time` is null once it is attached
and never before. A row whose request to the page never went made nothing, and decides
nothing; nor does it hide the row before it.

Notion does not say which block shows an upload. So the block of a lost answer is looked
for among the children of the page (`Earlier.settled`), and where more than one could be
it, or none is, nothing is guessed: `Unclear`. Nothing here is written, to Notion or to
the journal. The revert of the write reads its block the same way (`attach_revert`).
"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime
from functools import partial
from typing import Any, NamedTuple

from trove import db, write_protocol
from trove.notion import NotionClient
from trove.sync import body_read, write_area
from trove.sync.attach_field import Field
from trove.sync.write_journal import (
    WITHOUT_OUTCOME,
    Ambiguous,
    Failed,
    after_of,
    as_compared,
    made_since,
    once_sent,
    one_made,
    open_before,
    read,
)
from trove.upload_files import block_of
from trove.version import canonical_json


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
    """The file is on the page: what the write of `row` made there, as its row keeps it."""

    row: sqlite3.Row
    made: Mapping[str, Any]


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

    def of(self, asked: Asked, arrived: float) -> There | Waiting | Lapsed | Unclear | None:
        """What became of the last write that may have put the file there; None where there
        is none, or it was reverted, or its block is in the page no more: the file is to be
        put there anew. One reverted has no revert left, so its block, though a person took
        it out of the trash, is none the caller could take off again.
        `Failed` where that block cannot be read now. `arrived`: when the caller's wait
        began."""
        row = self._conn.execute(
            "SELECT * FROM writes WHERE target_id = ? AND op = 'attach_file' "
            f"AND request_hash = ? AND (state = 'done' OR ({WITHOUT_OUTCOME} "
            "AND json_extract(after_json, '$.upload_id') IS NOT NULL)) "
            "ORDER BY id DESC LIMIT 1", (asked.page_id, asked.request_hash())).fetchone()
        if row is None:
            return None
        if row["state"] != "done":
            return self.settled(row, asked, arrived)
        if row["reverted_by"] is not None:
            return None
        block_id = after_of(row)["block_id"]
        try:
            return There(row, {"block_id": block_id}) if self._in_place(asked, block_id, arrived) else None
        except Failed as exc:
            raise Failed(exc.code, f"write {row['id']} put this file on the page, and whether it "
                         f"is still there could not be read ({exc.message}); nothing was written",
                         exc.status, answered=exc.answered, reached=exc.reached) from None

    def _in_place(self, asked: Asked, block_id: str, arrived: float) -> bool:
        """Whether the block is in the body of the page, at any depth, of its kind still."""
        block = self.block(block_id, arrived)
        return (block is not None and block.get("type") == asked.block
                and self.in_page(asked.page_id, block, arrived))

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
            return Waiting(row) if until > db.now_utc() else Lapsed(row)
        if status != "uploaded" or expires is not None or since is None:
            return Unclear(row, f"what Notion says of the upload of write {row['id']} does not "
                                "tell whether it is on the page")
        return since

    def _settled(self, row: sqlite3.Row, asked: Asked,
                 arrived: float) -> There | Waiting | Lapsed | Unclear:
        since = self._attached(row, arrived)
        if not isinstance(since, datetime):
            return since
        # Attached. A block is made no sooner than the upload it shows: both times are
        # Notion's own, cut to the minute alike, whatever the clock of this machine says.
        me = self.me(arrived)
        listed = (b for b in self._children(asked.page_id, arrived)
                  if shows(b, asked.block, asked.name))
        found = made_since(self._conn, row["id"], listed, me, since,
                           op="attach_file", key="block_id")
        try:
            block = one_made(found, partial(self._open_other, row, asked), "block")
        except Ambiguous as exc:
            which = (f"more than one {asked.block} block made since could be it: {exc}"
                     if exc.other is None else f"block {exc} could be it, or the one of write "
                                               f"{exc.other}, left without an outcome")
        else:
            if block is not None:
                return There(row, {"block_id": block["id"]})
            which = ("its block is not among those of the top level now: it may have been "
                     "moved or deleted")
        return Unclear(row, f"write {row['id']} put the file on the page, and {which}; to put "
                            "the file there all the same, send it under another name")

    def _open_other(self, row: sqlite3.Row, asked: Asked, block: dict) -> int | None:
        """Another attach_file to the page, left without an outcome, that may have made
        `block`: one of a file the same block would show."""
        others = self._conn.execute(
            "SELECT id, created_at, finished_at, after_json FROM writes WHERE target_id = ? "
            f"AND op = 'attach_file' AND id != ? AND {WITHOUT_OUTCOME} "
            "AND json_extract(after_json, '$.upload_id') IS NOT NULL ORDER BY id",
            (asked.page_id, row["id"]))
        return open_before((other for other in others if _alike(asked, after_of(other)["name"])),
                           datetime.fromisoformat(block["created_time"]))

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


# What one read takes, and what it is for, as `time_for` says it.
_READ_S = write_protocol.call_seconds(gets=1)
_TO_READ = "look for the file"


def time_for(arrived: float, seconds: float, to_do: str) -> None:
    """`Failed` where requests of `seconds` would end past the caller's wait for its answer.
    `to_do`: what they are for, in words."""
    spent = time.monotonic() - arrived
    if write_protocol.past_answer(spent, seconds, 1.0):
        raise Failed("busy", f"the call has taken {spent:.0f} s, and has no time left to "
                             f"{to_do}: call again")


def _moment(stamp: Any) -> datetime | None:
    """A time Notion gives, or None where it is none."""
    try:
        moment = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo is not None else None


def shows(block: Mapping[str, Any], kind: str, name: str) -> bool:
    """Whether the block could show the file `name`, uploaded: of its `kind`, the key of what
    a block holds, and by its name where Notion gives that, which it does of a `file` alone."""
    shown = block.get(kind)
    return (isinstance(shown, dict) and shown.get("type") == "file"
            and (kind != "file"
                 or as_compared(shown.get("name") or "") == as_compared(name)))


def _alike(asked: Asked, name: str) -> bool:
    """Whether a block of the file `name` could not be told from one of the file asked."""
    return (block_of(name, (name,)) == asked.block
            and (asked.block != "file" or as_compared(name) == as_compared(asked.name)))
