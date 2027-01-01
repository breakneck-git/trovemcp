"""What became of an earlier `attach_file` of the same file to the same page.

A file is the same by its name and its bytes: no key is asked of the caller, for the call
made again after a lost answer is often another turn of the agent's. The row of a write
holds the hash of all that (`Asked.request_hash`), and the last one that may have put the
file on the page decides (`Earlier.of`): `done`, by the block it names; left without an
outcome, by what Notion says of its upload: one `uploaded` whose `expiry_time` is null is
attached, and one `expired`, null there too, never was. A row whose request to the page
never went made nothing, and decides nothing; nor does it hide the row before it.

The file is known by the path of its link (`flatten.path_hash`), which the row keeps. A
block whose link has another path may show another file a person put in it, or ours, Notion
having spelled the paths anew: it has ours where the token's user edited it last, with no later
`delete_blocks` of Trove's on the page, and its name, where Notion gives one, is ours; otherwise
that cannot be told, and the call is refused (`Earlier._in_place`). Its name is the one sent, as
the row says (`SENT_NAMED`), or, in a block sent with none, that of its upload, which Notion made
of ours (`shows`).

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
import string
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import datetime
from functools import partial
from typing import Any, NamedTuple

from trove import db, write_protocol
from trove.flatten import hosted, path_hash
from trove.notion import NotionClient
from trove.settings import hyphenated, is_id
from trove.sync import body_read, write_area
from trove.sync.attach_field import Field, Files, held_namesakes, named
from trove.sync.row_form import is_text, is_texts
from trove.sync.write_journal import (
    BY_NAME,
    PAST_KEEP,
    SENT_NAMED,
    WITHOUT_OUTCOME,
    Ambiguous,
    Failed,
    after_of,
    ended_at,
    ended_unsent,
    lost_long_before,
    made_since,
    moment_of,
    once_sent,
    one_made,
    open_before,
    past_keep,
    read,
    says,
    says_unsent,
    unlike_kept,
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
        row = next((row for row in db.rows_read(
            self._conn, "SELECT * FROM writes WHERE target_id = ? AND op = 'attach_file' "
            f"AND request_hash = ? AND (state = 'done' OR {WITHOUT_OUTCOME}) "
            "ORDER BY id DESC", (asked.page_id, asked.request_hash()))
            if row["state"] == "done" or _may_have_landed(row)), None)
        if row is None:
            return None
        if row["state"] != "done":
            return self.settled(row, asked, arrived)
        if row["reverted_by"] is not None:
            return None
        kept_by(row, _LOOK_THERE)
        # What `in_field` or `_in_place` goes by.
        for key in ("path_hash",) if asked.field else ("block_id", "path_hash", "upload_id"):
            if (what := unlike_kept(row, key, is_text if key == "path_hash" else is_id,
                                    needed=key == "block_id")) is not None:
                raise Refused("invalid_value", f"{what}; nothing was written: {_LOOK_THERE}")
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
        return {path for (path,) in db.rows_read(
            self._conn, f"SELECT {says('path_hash')} FROM writes "
            "WHERE target_id = ? AND op = 'attach_file'", (page_id,)) if path is not None}

    def _there(self, row: sqlite3.Row) -> There:
        return There(row, told(row), leaving=self.left_open(row["id"]))

    def left_open(self, write_id: int) -> sqlite3.Row | None:
        """The last revert of the write that was left without an outcome."""
        return next(iter(db.rows_read(
            self._conn,
            f"SELECT * FROM writes WHERE reverts = ? AND {WITHOUT_OUTCOME} "
            "ORDER BY id DESC LIMIT 1", (write_id,))), None)

    def _in_place(self, row: sqlite3.Row, asked: Asked, arrived: float) -> bool:
        """Whether the block of the write of `row` is in the body of the page, at any depth,
        with its file, whatever a person did to the block: not where it is of another kind
        now, or shows a link. `version_conflict` where the file has another path than the row
        keeps, or the row keeps none, unless the block is `_left_as_made` and the name, where
        Notion gives it, is ours."""
        made = told(row)
        block = self.block(made["block_id"], arrived)
        # The kind is looked at by itself: nobody saw what Notion leaves under the old key.
        if (block is None or block.get("type") != asked.block or not hosted(block.get(asked.block))
                or not self.in_page(asked.page_id, block, arrived)):
            return False
        known = path_hash(block[asked.block])
        if known is not None and known == made.get("path_hash"):
            return True
        if self.shows(block, asked.block, made, arrived) \
                and self._left_as_made(row, block, arrived):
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
        return not all(map(ended_unsent, db.rows_read(
            self._conn, "SELECT state, after_json FROM writes WHERE target_id = ? AND id > ? "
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

    def shows(self, block: Mapping[str, Any], kind: str, made: Mapping[str, Any],
              arrived: float) -> bool:
        """Whether `block` could show the file of a write by its kind and its name (`shows`),
        `made`: what the row of that write keeps. Notion is asked for the name of the upload
        only where the block has another than the one sent; one it cannot read has none."""
        def upload() -> dict | None:
            if (upload_id := made.get("upload_id")) is None:
                return None
            return self._get(arrived, self._client.get_file_upload, upload_id,
                             unreadable_none=True)

        return shows(block, kind, made, upload)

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

    def _attached(self, row: sqlite3.Row, upload: Mapping[str, Any]
                  ) -> datetime | Waiting | Lapsed | Unclear:
        """What Notion says of the `upload` of `row`, as just read: when it was created, by its
        own clock, where it is attached; else what that leaves of it."""
        status, expires = upload.get("status"), upload.get("expiry_time", "")
        if status == "expired":
            return Lapsed(row)
        until, since = moment_of(expires), moment_of(upload.get("created_time"))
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
        if not (kept := told(row)):
            return _cannot_be_told(row, f"the row of write {row['id']} says nothing of its file, "
                                        "for what it held could not be read")
        if (what := unlike_kept(row, "upload_id", is_id, needed=True)) is not None:
            return _cannot_be_told(row, what)
        upload = self._get(arrived, self._client.get_file_upload, kept["upload_id"])
        since = self._attached(row, upload)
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
                  if shows(b, asked.block, after_of(row), lambda: upload)
                  and not lost_long_before(lost_at, datetime.fromisoformat(b["created_time"])))
        found = made_since(self._conn, row["id"], listed, me, since,
                           op="attach_file", named=says("block_id"))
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
        if (what := unlike_kept(row, "namesakes", is_texts, needed=True)) is not None:
            return _cannot_be_told(row, what)
        page = self._get(arrived, self._client.get_page, asked.page_id)
        known = {*after_of(row)["namesakes"], *self._paths(asked.page_id)}
        found = [path for path in named(field.files(page), asked.name) if path not in known]
        beside = self._open_beside(row, asked, lambda made: (
            as_compared(made["name"]) == as_compared(asked.name)))
        other = next((other["id"] for other in beside
                      if not set(found) <= set(held_namesakes(after_of(other)))), None)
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
        `block`."""
        return open_before(self._open_beside(row, asked, partial(_may_show, block, asked.block)),
                           datetime.fromisoformat(block["created_time"]))

    def _open_beside(self, row: sqlite3.Row, asked: Asked,
                     alike: Callable[[Mapping[str, Any]], bool]) -> list[sqlite3.Row]:
        """The other attach_file writes to the same place of the page, left without an
        outcome, whose file could be the one found: `alike`, of what a row keeps. In a
        property, whose files have no time, not one that lost its answer long before that of
        `row` was opened: the file looked for was not there yet when the list of `row` was made
        (`namesakes`). One whose row says nothing may be of any place and any file."""
        others = db.rows_read(
            self._conn, "SELECT id, state, created_at, finished_at, 0 AS sent_once, after_json "
            f"FROM writes WHERE target_id = ? AND op = 'attach_file' AND id != ? "
            f"AND {WITHOUT_OUTCOME} ORDER BY id",
            (asked.page_id, row["id"]))
        place = None if asked.field is None else asked.field.pid
        opened = moment_of(row["created_at"])
        return [other for other in others
                if _may_have_landed(other)
                and (not (kept := told(other)) or (kept.get("property") == place and alike(kept)))
                and (place is None or opened is None or not lost_long_before(ended_at(other), opened))]

    def _children(self, page_id: str, arrived: float) -> Iterator[dict]:
        """The blocks of the top level of the page, which a file was put on, a page of the
        listing at a time. `CutByTrash` where the page, or one it is under, is in the trash:
        Notion then answers 404, or an empty list."""
        reader = body_read.Reader(self._client,
                                  before=lambda: time_for(arrived, _READ_S, _TO_READ))
        cursor: str | None = None
        while True:
            blocks, cursor = reader.page_of(page_id, page_id, cursor, holds=True)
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
_ANYWAY = "to put the file there all the same, send it under another name"
_LOOK_THERE = "look at the page, and where the file is not there send it under another name"
# The way on where what is there cannot be told from the file.
_LOOK = ("; nothing was written: look at the {}, and where the file is not there send it under "
         "another name")


def _cannot_be_told(row: sqlite3.Row, why: str) -> Unclear:
    """What became of the file of `row`, where the row itself does not say what to look by."""
    return Unclear(row, f"{why}, and whether the file is on the page cannot be told; {_ANYWAY}")


def told(row: sqlite3.Row) -> dict[str, Any]:
    """What the row of an attach_file keeps of its file, {} where it says nothing of it. Each
    opens with the name of its file, and the keep of the journal leaves that: one without it
    could not be read, whatever is in its place since (`trim_past_keep`). Its ids are as Notion
    spells them, however the row does: they go into the paths of requests and into answers."""
    kept: dict[str, Any] = after_of(row)
    if not isinstance(kept.get("name"), str):
        return {}
    return {**kept, **{key: hyphenated(kept[key]) for key in ("block_id", "upload_id")
                       if is_text(kept.get(key))}}


def taken_up(row: sqlite3.Row) -> dict[str, Any]:
    """What the row of an attach_file that a later call ends keeps on: all it says of its file
    (`told`) but the mark that its bodies went (`PAST_KEEP`), for that call gives it what a
    revert needs."""
    return {key: held for key, held in told(row).items() if key != PAST_KEEP}


def _may_have_landed(row: sqlite3.Row) -> bool:
    """Whether the request to the page of a row left without an outcome may have gone: not where
    the row says that none did, which it does until its upload is kept, in one write with that.
    One that says neither lost the upload since, unless it is past the keep of the journal, which
    took what 0.4.0 said of that too; one that says nothing of its file (`told`) may be of any."""
    kept = told(row)
    return row["after_json"] is not None and (
        not kept or "upload_id" in kept or not (says_unsent(row) or past_keep(row)))


def kept_by(row: sqlite3.Row, then: str) -> dict[str, Any]:
    """What the row of an attach_file keeps of its file; `invalid_value`, ending in `then`, the
    way on by hand, where it says nothing (`told`): it cannot be read, or a start found that
    it could not be and left it so (`rewrite.spoiled_write`)."""
    if kept := told(row):
        return kept
    raise Refused("invalid_value", f"the row of write {row['id']} says nothing of its file, for "
                  f"what it held could not be read; nothing was written: {then}")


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


def made_of(block: Mapping[str, Any], kind: str) -> dict[str, Any]:
    """What the row keeps of the block that shows its file: its id, and what the file is known
    by, where Notion gave its link."""
    known = path_hash(block.get(kind))
    return {"block_id": block["id"], **({} if known is None else {"path_hash": known})}


def shows(block: Mapping[str, Any], kind: str, made: Mapping[str, Any],
          upload: Callable[[], Mapping[str, Any] | None]) -> bool:
    """Whether the block could show the file of a write, `made` what its row keeps: of its
    `kind`, which is the key of what it holds too, and by its name where Notion gives that,
    which it does of a `file` alone. A block sent with no name, as one of a longer name is and
    as versions before sent each, has that of the upload of this very file: `upload` gives it as
    Notion has it, None where it cannot be read, and is asked only where the name may be its."""
    shown = block.get(kind)
    if block.get("type") != kind or not isinstance(shown, dict) or shown.get("type") != "file":
        return False
    if kind != "file":
        return True
    now, sent = as_compared(shown.get("name") or ""), as_compared(made["name"])
    if now == sent or SENT_NAMED in made:
        return now == sent
    uploaded = _filename(upload())
    return uploaded is not None and now == as_compared(uploaded)


def _filename(upload: Mapping[str, Any] | None) -> str | None:
    """The name Notion gave the upload, None where it tells none."""
    name = None if upload is None else upload.get("filename")
    return name if isinstance(name, str) and name else None


def _may_show(block: Mapping[str, Any], kind: str, made: Mapping[str, Any]) -> bool:
    """Whether `block`, of the `kind` that shows the file asked for, may be of another write,
    `made` what its row keeps. The name of its upload is not asked of Notion, but held to what
    is known of any (`_kept_of`)."""
    name = made["name"]
    if block_of(name, (name,)) != kind:
        return False
    if kind != "file":
        return True
    now = block[kind].get("name") or ""
    return as_compared(now) == as_compared(name) or (
        SENT_NAMED not in made and _kept_of(now) == _kept_of(name))


# What Notion was seen to keep of every name in that of an upload. Of the rest it makes `_`, or
# leaves it out, and keeps some letters beyond ASCII: which ones is known of a few alone.
_ALWAYS_KEPT = frozenset(f"{string.ascii_letters}{string.digits}.-")


def _kept_of(name: str) -> str:
    """What two names have alike where they may be one as uploads. Of the name as it was sent,
    not composed: of `e` with an accent of its own the `e` stays, of the one letter nothing."""
    return "".join(c for c in name if c in _ALWAYS_KEPT)
