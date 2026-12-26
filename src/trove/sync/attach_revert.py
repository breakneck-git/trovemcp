"""The revert of an `attach_file`: the block that shows the file goes to the trash, or the
file leaves the files property it was put in (`_Element`).

The write kept no version of the body, and none is compared: the blocks around the file are
no part of it. Its own block is read instead, and goes only as the write left it
(`_as_it_was`). A caption, a note under it, another file in it are of a person's hand, and a
DELETE would take them along. A file is known by the path of its link, and one that is not is
not taken off, whoever edited the block last: a repeat of the attach_file that takes another
file for ours does no harm, a DELETE does. A block a person only moved stays too: Notion
names them as its last editor, as after an edit.
Comments on the block are not looked at: one with comments goes all the same, and every answer
says so. Notion takes no condition on a request: what a person changes after that read goes
with the block, which the page history of Notion still holds.

The DELETE sent again does no harm, so its lost answer is looked into and it is sent once
more (`Writer.trash`). Where that second one fails too, or a look stops it, the first may
land yet, and the outcome is not known. The next revert of the same write goes on with the
row of a revert left so, and reads the block anyway: off the page, that revert is done; on
it, as the write left it, the request goes again. That of the first may land yet, so where the
second fails too the page is read once more, and the row stays `unknown` unless the file is off
it. A revert refused settles nothing. The file itself stays in the storage of Notion, whose API
deletes none.

The list of a property goes once in a call. One that lands late puts the property back as it
was when the list was made, and takes out of it all that was added since, the same file
attached anew too: so once its answer is lost the page is read, and with the file there still
the outcome is not known. After a 429 the list goes again, made of the page read anew: Notion
took none of the one before. One risk is left: the list of a call left so may land after the
next revert, too. A file known by its name alone (`BY_NAME`) is not taken out, though it be
the one the write put there: a person may have put it there.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import nullcontext, suppress
from functools import partial
from typing import Any

from trove import write_protocol
from trove.flatten import path_hash
from trove.notion import NotionClient, WriteUncertain
from trove.sync.attach_field import (
    Field,
    FileList,
    Files,
    Row,
    missing,
    named,
    names,
)
from trove.sync.attach_repeat import Earlier, shows, time_for
from trove.sync.body_write import Writer, then_queued
from trove.sync.pages import flagged_gone
from trove.sync.write_journal import (
    BY_NAME,
    Failed,
    Journal,
    NotLanded,
    Unknown,
    after_of,
    before_repeat,
    in_trash,
    once_sent,
    outcome_unknown,
    revert_again,
    send_write,
)
from trove.upload_files import block_of
from trove.version import canonical_json
from trove.write_base import Refused, as_compared

# What it does, as the table of reverses names it (`page_revert.REVERSE`).
TAKE_OFF = "take_file_off"
# The same of a file in a files property, which is written in the turn of properties.
TAKE_OUT = "take_file_out"
_STORED = ("only the page loses the file: Notion's API deletes no file from its storage, so "
           "Notion keeps it")
# Whether there are any is not asked: it would take a request.
_COMMENTS = "the comments people left on its block go to the trash with it"


def take_off(conn: sqlite3.Connection, client: NotionClient, files: Earlier, journal: Journal,
             at: Row, row: sqlite3.Row, live: dict[str, Any], *, again: Callable[[], dict],
             arrived: float, dry_run: bool) -> dict:
    """The file the attach_file of `row` put on the page, `live` as just read, taken off it:
    its block sent to the trash, or the list of its property sent without it. Inside
    `Places.held`, in place of whose look the page is read by `again` before the request goes
    again: then the block is looked at, or the list is made of that page."""
    page_id = at.page_id

    def there(page: dict) -> dict:
        if flagged_gone(page):
            raise in_trash(page_id)
        return page

    def there_still() -> dict:
        return there(again())

    there(live)
    journal.way_on = revert_again(row["id"])
    before = files.left_open(row["id"])
    none_landed = "nothing was written" + ("" if before is None else " by this call")
    in_field = "property" in after_of(row)
    off: _Block | _Element = (
        _Element(client, files, journal, at, row, live, before, again, there_still, arrived,
                 none_landed)
        if in_field
        else _Block(conn, client, files, journal, page_id, row, there_still, arrived,
                    none_landed))
    now = off.now()
    if before is not None and now is None:
        if dry_run:
            return journal.dry_run(**{**off.told, "warning": (
                f"the file is off the page already, and nothing would be sent: write "
                f"{before['id']}, a revert whose outcome is not known, would end done; "
                f"{off.told['warning']}")})
        journal.take(before)
        return off.done()
    off.as_it_was(now)
    if dry_run:
        return journal.dry_run(**off.told, **off.would)
    if before is not None:
        # Its request may land yet, whatever becomes of that of this call.
        journal.take(before)
        journal.send_again()
    else:
        journal.open("pending", **off.opens)
    try:
        with nullcontext() if before is None else once_sent():
            off.send()
    except Unknown as exc:
        unknown = exc
    except Failed as exc:
        if off.lost is not None:
            # The page was read after whatever ended the call: a read that fails is `Unknown`.
            unknown = Unknown(f"{off.left()}; what ended the call: {exc.message}")
        elif before is not None:
            # The request of `before` may be what stopped this one: landed meanwhile.
            gone = False
            with suppress(Failed, Unknown), once_sent():
                gone = off.gone()
            if gone:
                return off.done()
            unknown = Unknown("the answer to taking the file off the page was lost before, and "
                              f"it could not be taken off now ({exc.message})")
        else:
            raise
    else:
        return off.done()
    if in_field:
        return outcome_unknown(journal, unknown)
    return then_queued(conn, journal, page_id, lambda: outcome_unknown(journal, unknown))


class _Block:
    """The block the write of `row` made. `there_still`: the page read anew, Refused where it
    is in the trash; `none_landed`: the words that no request to take the file off landed, for
    as long as none can have."""

    def __init__(self, conn: sqlite3.Connection, client: NotionClient, files: Earlier,
                 journal: Journal, page_id: str, row: sqlite3.Row,
                 there_still: Callable[[], dict], arrived: float, none_landed: str) -> None:
        made = after_of(row)
        self._id, self._name, self._write_id = made["block_id"], made["name"], row["id"]
        self._known = made.get("path_hash")
        self._conn, self._client, self._files = conn, client, files
        self._journal, self._page_id, self._arrived = journal, page_id, arrived
        self._there_still, self._none_landed = there_still, none_landed
        self._writer = Writer(client, 0)
        # What the answer says of the file taken off, and a dry run alone; what its row opens
        # with.
        self.would: dict[str, Any] = {}
        self.opens: dict[str, Any] = {}
        self.told = {"page_id": page_id, "block_id": self._id, "name": self._name,
                     "warning": f"{_STORED}; {_COMMENTS}"}

    @property
    def lost(self) -> str | None:
        """Why an answer to a request of this call was lost; None where none was."""
        return self._writer.lost

    def now(self) -> dict | None:
        """The file as the page has it now; None where it is off the page. Notion answers
        so of a block it lets the integration read no more, too: then it does not give the
        page either, which is read for it."""
        block = self._files.block(self._id, self._arrived)
        if block is None:
            self._there_still()
        return block

    def gone(self) -> bool:
        """Whether the file is off the page, asked anew."""
        return self.now() is None

    def as_it_was(self, block: dict | None) -> None:
        """Refused unless `block`, as just read, may be taken off, and in time."""
        if block is None:
            gone = f"block {self._id} is in the trash, or cannot be read by the integration"
            raise Refused("invalid_value", gone if self.lost is not None else
                          f"the file of write {self._write_id} is no longer on the page: its "
                          f"{gone}; nothing to revert")
        _as_it_was(self._files, self._page_id, block, self._name, self._known, self._arrived,
                   none_landed=self._none_landed if self.lost is None else None)
        time_for(self._arrived, write_protocol.call_seconds(gets=0, deletes=1),
                 "take the file off the page")

    def send(self) -> None:
        """The file taken off the page, both looked at again before each later request, or
        once the client paused since: in place of the look of `Places.held`, which
        `there_still` takes."""
        def look() -> None:
            self._there_still()
            self.as_it_was(self.now())

        with before_repeat(self._client, look, since=self._client.looked_at()):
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


class _Element:
    """The file the write of `row` put in a files property: as `_Block`, for a list, which
    goes once, and after a 429 again, made of the page read anew: a person may have changed
    it since."""

    def __init__(self, client: NotionClient, files: Earlier, journal: Journal, at: Row,
                 row: sqlite3.Row, live: dict[str, Any], before: sqlite3.Row | None,
                 again: Callable[[], dict], there_still: Callable[[], dict], arrived: float,
                 none_landed: str) -> None:
        made = after_of(row)
        self._kept = {key: made[key] for key in ("name", "property", "path_hash") if key in made}
        self._name: str = self._kept["name"]
        self._field = Field.asked(at.stored, self._kept["property"])
        self._files, self._journal, self._at, self._row = files, journal, at, row
        self._page, self._again, self._arrived = live, again, arrived
        self._there_still, self._none_landed = there_still, none_landed
        self._list = FileList(client, at.page_id, self._field, self._without_it)
        journal.sends_list = True
        # Those of its name seen beside it, by this call or by the one of `before`: with the
        # file gone they are not taken for it. In the row for as long as that is not known.
        self._namesakes: list[str] = [] if before is None else after_of(before)["namesakes"]
        # What the property holds once the file is taken out of it.
        self._left: Files = []
        self.lost: str | None = None
        self.told = {"page_id": at.page_id, "property": self._field.name, "name": self._name,
                     "warning": _STORED}

    def _find(self, files: Files) -> dict | None:
        return self._files.in_field(self._row, self._field, files, self._by_hand(),
                                    self._namesakes)

    def _by_hand(self) -> str:
        """The way on, for as long as no request can have landed; then it is the call's."""
        return "" if self.lost is not None else (f"; {self._none_landed}: look at the property, "
                                                 "and take the file out by hand if not needed")

    def now(self) -> dict | None:
        if BY_NAME in after_of(self._row):
            raise Refused("version_conflict", f"the file of write {self._row['id']} was told in "
                          f"property {self._field.name!r} by its name alone, and a person may "
                          f"have put it there{self._by_hand()}")
        files = self._field.files(self._page)
        one = self._find(files)
        self.would = {"beside": names([other for other in files if other is not one])}
        return one

    @property
    def opens(self) -> dict[str, Any]:
        return {"after_json": canonical_json({**self._kept, "namesakes": self._namesakes})}

    def as_it_was(self, one: dict | None) -> None:
        if one is None:
            raise Refused("invalid_value", f"the file of write {self._row['id']} is not in "
                          f"property {self._field.name!r} now, or cannot be told there: "
                          "nothing to revert")
        if as_compared(str(one.get("name"))) != as_compared(self._name):
            raise Refused("version_conflict", f"the file write {self._row['id']} put in property "
                          f"{self._field.name!r} is named {one.get('name')!r} now, not "
                          f"{self._name!r}{self._by_hand()}")
        time_for(self._arrived, write_protocol.call_seconds(gets=1, patches=1),
                 "take the file off the page")

    def _without_it(self, files: Files) -> Files:
        one = self._find(files)
        self.as_it_was(one)
        left = [other for other in files if other is not one]
        # Beside those of the lists before, one of which may land yet and bring them back.
        if new := set(named(left, self._name)).difference(self._namesakes):
            self._namesakes = [*self._namesakes, *sorted(new)]
            self._journal.sending(namesakes=self._namesakes)
        return left

    def send(self) -> None:
        with self._list.read_anew(self._page, self._there_still):
            sent = send_write(self._patch, self._landed, times=1)
        if isinstance(sent, NotLanded):
            raise Unknown(f"{self.left()}, and it had the file still when last read")
        self._page, self._left = sent

    def _patch(self) -> tuple[dict, Files]:
        page, files = self._list.patch()
        if any(path_hash(one) == self._kept["path_hash"] for one in files):
            raise WriteUncertain("it has the file in the property still")
        return page, files

    def _landed(self, lost: str) -> tuple[dict, Files] | None:
        """The page read since, where the file is off it."""
        self.lost = lost
        with once_sent():
            return (self._page, self._left) if self.gone() else None

    def gone(self) -> bool:
        """Whether the file is off the page, read anew: then it is the one to answer by."""
        page = self._again()
        if self._find(files := self._field.files(page)) is not None:
            return False
        self._page, self._left = page, files
        return True

    def left(self) -> str:
        return f"an answer to the list of property {self._field.name!r} was lost ({self.lost})"

    def done(self) -> dict:
        lost = missing(self._list.sent, self._left)
        said = self._at.done(self._journal, self._field, self._page,
                             {**self._kept, **({"not_as_asked": lost} if lost else {})})
        return {"ok": True, "write_id": self._journal.id, **self.told, **said,
                "warning": "; ".join([*([said["warning"]] if lost else []), _STORED])}


def _as_it_was(files: Earlier, page_id: str, block: dict, name: str, known: str | None,
               arrived: float, *, none_landed: str | None) -> None:
    """`version_conflict` unless the block is as the attach_file of the file `name` left it,
    in the body of the page, and last edited by the token's user: a person who moved it
    within the page is its last editor too. `known`: the `path_hash` its row keeps of the
    file, None where Notion gave no link. `none_landed`: the words that no
    request landed, None where one may have; the way on is then the call's."""
    kind, now = block_of(name, (name,)), block.get("type")
    on_page: bool | None = None  # not known yet
    if now != kind:
        why = f"is of type {now} now, not {kind}"
    elif not shows(block, kind, name):
        why = f"shows another file now, not {name!r}"
    elif known is None or path_hash(block[kind]) != known:
        why = f"shows a file that is not known by its link to be {name!r}"
    elif block[kind].get("caption"):
        why = "has a caption now"
    elif block.get("has_children"):
        why = "has blocks under it now"
    elif not (on_page := files.in_page(page_id, block, arrived)):
        why = f"is not in the body of page {page_id} now"
    elif not files.edited_by_me(block, arrived):
        why = "was edited or moved by someone else since"
    else:
        return
    said = f"block {block['id']}, which the write put on the page, {why}"
    if none_landed is not None:
        if on_page is None:
            # A look for the words alone: one that fails takes nothing from the refusal.
            with suppress(Failed):
                on_page = files.in_page(page_id, block, arrived)
        said += (f"; {none_landed}: look at it, and where it is not needed delete_blocks "
                 f"block {block['id']}{' on the page that holds it' if on_page is False else ''}")
    raise Refused("version_conflict", said)
