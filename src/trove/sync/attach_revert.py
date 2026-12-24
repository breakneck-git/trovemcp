"""The revert of an `attach_file`: the block that shows the file goes to the trash.

The write kept no version of the body, and none is compared: the blocks around the file are
no part of it. Its own block is read instead, and goes only as the write left it
(`_as_it_was`). A caption, a note under it, another file in it are of a person's hand, and a
DELETE would take them along. A block a person only moved stays too: Notion names them as its
last editor, as after an edit, and of most kinds nothing else tells another file put in it.
Comments on the block are not looked at: one with comments goes all the same. Notion takes no
condition on a request: what a person changes after that read goes with the block, which the
page history of Notion still holds.

The DELETE sent again does no harm, so its lost answer is looked into and it is sent once
more (`Writer.trash`). Where that second one fails too, or a look stops it, the first may
land yet, and the outcome is not known. The row of a revert left so is settled by the next
revert of the same write, which reads the block anyway: off the page, that revert is done;
on it, as the write left it, its request never landed. A revert refused settles nothing. The
file itself stays in the storage of Notion, whose API deletes none.
"""

from __future__ import annotations

import sqlite3
from functools import partial
from typing import Any

from trove import write_protocol
from trove.notion import NotionClient
from trove.sync.attach_repeat import Earlier, shows, time_for
from trove.sync.body_write import Writer, then_queued
from trove.sync.pages import flagged_gone
from trove.sync.write_journal import (
    WITHOUT_OUTCOME,
    Failed,
    Journal,
    Unknown,
    after_of,
    before_repeat,
    outcome_unknown,
)
from trove.upload_files import block_of
from trove.version import canonical_json
from trove.write_base import Refused

# What it does, as the table of reverses names it (`page_revert.REVERSE`).
TAKE_OFF = "take_file_off"
_STORED = ("only the page loses the file: Notion's API deletes no file from its storage, so "
           "Notion keeps it")


def take_off(conn: sqlite3.Connection, client: NotionClient, files: Earlier, journal: Journal,
             page_id: str, row: sqlite3.Row, live: dict[str, Any], *, arrived: float,
             dry_run: bool) -> dict:
    """The block the attach_file of `row` made on the page, `live` as just read, sent to the
    trash. Inside `Places.held`, whose look at the page is followed by one at the block
    before the request goes again."""
    if flagged_gone(live):
        raise Refused("invalid_value", f"page {page_id} is in the trash: restore it first")
    journal.takes_file_off = True
    before = _left_open(conn, row["id"])
    off = _Block(conn, client, files, journal, page_id, row, arrived,
                 "nothing was written" + ("" if before is None else " by this call"))
    now = off.now()
    if before is not None and now is None:
        if dry_run:
            return journal.dry_run(**{**off.told, "warning": (
                f"the file is off the page already, and nothing would be sent: write "
                f"{before['id']}, a revert whose outcome is not known, would end done; {_STORED}")})
        journal.take(before)
        return off.done()
    off.as_it_was(now)
    if dry_run:
        return journal.dry_run(**off.told)
    if before is not None:
        journal.take(before)
        journal.not_landed()
    journal.open("pending")
    try:
        off.send()
    except Unknown as exc:
        unknown = exc
    except Failed as exc:
        if off.lost is None:
            raise
        # The page was read after whatever ended the call: a read that fails is `Unknown`.
        unknown = Unknown(f"{off.left()}; what ended the call: {exc.message}")
    else:
        return off.done()
    return then_queued(conn, journal, page_id, lambda: outcome_unknown(journal, unknown))


class _Block:
    """The block the write of `row` made. `none_landed`: the words that no request to take
    it off landed, for as long as none can have."""

    def __init__(self, conn: sqlite3.Connection, client: NotionClient, files: Earlier,
                 journal: Journal, page_id: str, row: sqlite3.Row, arrived: float,
                 none_landed: str) -> None:
        made = after_of(row)
        self._id, self._name, self._write_id = made["block_id"], made["name"], row["id"]
        self._conn, self._client, self._files = conn, client, files
        self._journal, self._page_id, self._arrived = journal, page_id, arrived
        self._none_landed = none_landed
        self._writer = Writer(client, 0)
        # What the answer says of the file taken off.
        self.told = {"page_id": page_id, "block_id": self._id, "name": self._name,
                     "warning": _STORED}

    @property
    def lost(self) -> str | None:
        """Why an answer to a request of this call was lost; None where none was."""
        return self._writer.lost

    def now(self) -> dict | None:
        """The file as the page has it now; None where it is off the page."""
        return self._files.block(self._id, self._arrived)

    def as_it_was(self, block: dict | None) -> None:
        """Refused unless `block`, as just read, may be taken off, and in time."""
        if block is None:
            gone = f"block {self._id} is in the trash, or cannot be read by the integration"
            raise Refused("invalid_value", gone if self.lost is not None else
                          f"the file of write {self._write_id} is no longer on the page: its "
                          f"{gone}; nothing to revert")
        _as_it_was(self._files, self._page_id, block, self._name, self._arrived,
                   none_landed=self._none_landed if self.lost is None else None)
        time_for(self._arrived, write_protocol.call_seconds(gets=0, deletes=1),
                 "take the file off the page")

    def send(self) -> None:
        """The file taken off the page, looked at again before each later request."""
        with before_repeat(self._client, lambda: self.as_it_was(self.now()), also=True):
            self._writer.trash(self._id)

    def left(self) -> str:
        """What is known once an answer was `lost` and the call ended with none."""
        return (f"an answer to the trash of block {self._id} was lost ({self.lost}), and the "
                "block was not in the trash when last read")

    def done(self) -> dict:
        """The row `done`, and the answer."""
        then_queued(self._conn, self._journal, self._page_id, partial(
            self._journal.end, "done", reason=None,
            after_json=canonical_json({"block_id": self._id, "name": self._name})))
        return {"ok": True, "write_id": self._journal.id, **self.told}


def _left_open(conn: sqlite3.Connection, write_id: int) -> sqlite3.Row | None:
    """The last revert of the write that was left without an outcome."""
    return conn.execute(
        f"SELECT * FROM writes WHERE op = 'revert' AND reverts = ? AND {WITHOUT_OUTCOME} "
        "ORDER BY id DESC LIMIT 1", (write_id,)).fetchone()


def _as_it_was(files: Earlier, page_id: str, block: dict, name: str, arrived: float, *,
               none_landed: str | None) -> None:
    """`version_conflict` unless the block is as the attach_file of the file `name` left it,
    in the body of the page, and last edited by the token's user: a person who moved it
    within the page is its last editor too. The name tells a file from another only in a
    `file` block: Notion gives none for the other kinds. `none_landed`: the words that no
    request landed, None where one may have; the way on is then the call's."""
    kind, now = block_of(name, (name,)), block.get("type")
    where = ""
    if now != kind:
        why = f"is of type {now} now, not {kind}"
    elif not shows(block, kind, name):
        why = f"shows another file now, not {name!r}"
    elif block[kind].get("caption"):
        why = "has a caption now"
    elif block.get("has_children"):
        why = "has blocks under it now"
    elif not files.in_page(page_id, block, arrived):
        why, where = f"is not in the body of page {page_id} now", " on the page that holds it"
    elif (block.get("last_edited_by") or {}).get("id") != files.me(arrived):
        why = "was edited or moved by someone else since"
    else:
        return
    said = f"block {block['id']}, which the write put on the page, {why}"
    if none_landed is not None:
        said += (f"; {none_landed}: look at it, and where it is not needed delete_blocks "
                 f"block {block['id']}{where}")
    raise Refused("version_conflict", said)
