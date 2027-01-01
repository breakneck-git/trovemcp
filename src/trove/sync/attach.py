"""`attach_file`: a file of the user's disk put at the end of a page, or of a files property
of it (`attach_field`).

The daemon may read none of the user's files and asks for no path: the MCP server reads
the file (`upload_files`) and describes it by its name, its size and its sha256, and says
which folder of `upload_from` it was in, as the profile names it. Here the description is held
to its form, and the profile to naming that folder, once the file is uploaded too; a server
of 0.4.0 does not say it, and then to naming any. A call goes:

    the turn of files → the place and the rights → what became of the same file sent there
    before (`attach_repeat`) → the limit of the plan → the bytes, held to their description
    → journal `pending`, `unsent` → upload created → bytes sent → the turn of bodies → the
    rights and the place again → journal, `unsent` off → the block, or the list of the
    property → `done`

The rights and the place are asked for again before that last request goes again after a 429,
too: a person may have taken them back in the pause.

The bytes are asked for only once nothing refuses the call, and are kept nowhere but in
memory: one file at a time (`Attachments.turn`). An upload takes as long as the network
does, and the other writes go on meanwhile: the turn of bodies is taken after it.

Until the request that makes the block, or sends the list, the page has nothing of the
call, whatever became of the upload: Notion drops one put nowhere within its hour. So all
that breaks before it is an ordinary refusal, a bug of ours too. Only that request, its
answer lost, may leave the outcome unknown: the call does not send it again, for a second
is a second block, or a second file in the property, but asks Notion whether the upload is
on a page, and looks for its block there, or for the file in the property.

The same file sent to the same place again is answered the block it has there, or the
property, its bytes not asked for. An earlier write whose outcome nobody knows is taken up
again, its row with it: its file found, it is `done`; its upload on no page, that upload is
put there, and no second one. Until one or the other is so its row stays `unknown`,
whatever stops the call: its request may still land, and a later call must ask of that
upload. It may land while this call waits too, for its turn or after a 429: Notion is asked
again right before each time the upload is put there. One risk is left: a request that
lands between the last such answer and the one that puts the file there again. In a body
the file is there twice then. A property is sent as a whole list, and of one that lands
late the risk is another, whenever it lands: the property is as it was when that list was
made, and what was added since, by a person or by a later write, is gone from it. Notion
takes no condition on a request, so the answer of a write whose outcome is not known says
to look (`Journal.next_step`).
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from functools import partial
from typing import Any, NamedTuple

from trove import write_protocol
from trove.notion import (
    CONTENT_TYPE,
    UPLOAD_S,
    NotionClient,
    NotionHTTPError,
    NotionUnavailable,
    RateLimited,
    Stopped,
    WriteTurn,
    WriteUncertain,
)
from trove.profiles import OP_LEVEL, UPLOAD_FROM, Profile
from trove.settings import is_id
from trove.sync.attach_field import Field, InField, Row
from trove.sync.attach_repeat import (
    Asked,
    Earlier,
    Lapsed,
    There,
    Unclear,
    Waiting,
    made_of,
    taken_up,
    too_late,
)
from trove.sync.body_write import LAST_LOOK, then_queued
from trove.sync.page_write import PageWrites
from trove.sync.pages import flagged_gone
from trove.sync.write_journal import (
    SENT_NAMED,
    Failed,
    Journal,
    LookBroke,
    Unknown,
    as_failures,
    before_repeat,
    failure,
    in_trash,
    once_sent,
    outcome_unknown,
    read,
    row_of,
)
from trove.sync.write_place import Places
from trove.sync.write_socket import Receive
from trove.upload_files import FIELD_NAME_MAX, NAME_MAX_BYTES, block_of
from trove.version import canonical_json
from trove.write_base import Refused, units
from trove.write_protocol import UPLOAD_MAX

_LEVEL = OP_LEVEL["attach_file"]
_SHA256 = re.compile(r"[0-9a-f]{64}")

_NOT_PUT = "nothing was put on the page"
# Where the request of an earlier write may have put the file there.
_NOT_BY_THIS_CALL = f"{_NOT_PUT} by this call"


class Described(NamedTuple):
    """The file as the server describes it, and the kind of block that shows it; `folder`: the
    one of `upload_from` it was read out of, None where the server does not say it."""

    name: str
    size: int
    sha256: str
    block: str
    folder: str | None

    @classmethod
    def of(cls, request: Mapping[str, Any]) -> Described:
        """Off the request, which any program that may write to the socket can send."""
        name, size, sha256 = (request.get(key) for key in ("name", "size", "sha256"))
        if not isinstance(name, str) or not name or "/" in name:
            raise Refused("invalid_value", "name must be the name of a file, without its folder")
        if (length := len(name.encode(errors="surrogatepass"))) > NAME_MAX_BYTES:
            # Not said again, as `block_of` says it: here it is of any length.
            raise Refused("invalid_value", f"name is {length} bytes; Notion takes at most "
                                           f"{NAME_MAX_BYTES} bytes")
        if request.get("property") is not None and (length := units(name)) > FIELD_NAME_MAX:
            raise Refused("invalid_value", f"name is {length} characters, an emoji counted as two; "
                          f"in a files property Notion takes at most {FIELD_NAME_MAX}, and more in "
                          "the body")
        if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= UPLOAD_MAX:
            raise Refused("invalid_value", f"size must be the bytes of the file, 1 to {UPLOAD_MAX}")
        if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
            raise Refused("invalid_value", "sha256 must be that of the file, in 64 hex digits")
        folder = request.get("folder")
        if folder is not None and (not isinstance(folder, str) or not folder):
            raise Refused("invalid_value", "folder must be one the profile names in "
                                           f"{UPLOAD_FROM}, as it is written there")
        return cls(name, size, sha256, block_of(name, (name,)), folder)

    def taken(self, receive: Receive) -> bytes:
        """The bytes of the file, taken off the caller; Refused where they are others."""
        data = receive(self.size)
        if hashlib.sha256(data).hexdigest() != self.sha256:
            raise Refused("invalid_value", "the bytes that came are not those of the sha256 the "
                          "call gave; nothing was written: call again")
        return data


def _goes_named(asked: Asked) -> bool:
    """Whether the block goes with the name of the file. Without one a `file` block has that
    of the upload, which Notion changes: a blank to `_`, an emoji gone. The name sent it keeps
    as a text. One of more than `FIELD_NAME_MAX`, and any in a block of another kind, it refuses
    with a 400 (seen live): there the name is left to the upload."""
    return asked.field is None and asked.block == "file" and units(asked.name) <= FIELD_NAME_MAX


class InBody:
    """A block that shows the file, the last one of the page."""

    # The reads of its own once the request is answered, those of the page right before the first
    # request where another was made since it was looked at, and whose turn it waits for.
    gets = 0
    last_look = LAST_LOOK
    behind = "the write of a body"

    def __init__(self, conn: sqlite3.Connection, client: NotionClient, journal: Journal,
                 asked: Asked) -> None:
        self.turn = client.body_turn
        self._conn, self._client, self._journal, self._asked = conn, client, journal, asked

    def takes(self) -> None:
        """Refused where the place takes no file more."""

    def would(self, made: Mapping[str, Any] | None) -> dict:
        """What a dry run says of the place; `made`: what of it holds the file already."""
        return {"block": self._asked.block, "created": made is None,
                **({} if made is None else self.there(made))}

    def held(self, _page: dict, _again: Callable[[], dict],
             upload_id: str) -> AbstractContextManager[None]:
        """The page as just read, for the upload `put` there inside, and how to read it
        again. The looks of `Places.held` stand here as they are, the one right before the
        first request too."""
        self._upload_id = upload_id
        return nullcontext()

    def learnt(self, _kept: Mapping[str, Any]) -> dict:
        """What the row is to keep of the place before the request goes; `_kept`: what it
        keeps already, of an earlier request too."""
        return {}

    def put(self) -> dict:
        """The one request that puts the upload there; what its row is to keep of that."""
        kind = self._asked.block
        shown: dict[str, Any] = {"type": "file_upload", "file_upload": {"id": self._upload_id}}
        if _goes_named(self._asked):
            shown["name"] = self._asked.name
        answer = self._client.append_block_children(
            self._asked.page_id, {"children": [{"type": kind, kind: shown}]})
        results = answer.get("results")
        first = results[0] if isinstance(results, list) and results else None
        if not isinstance(first, dict) or not is_id(first.get("id")):
            raise WriteUncertain("it names no block")
        return made_of(first, kind)

    def found(self, made: Mapping[str, Any], _page: dict | None, *, created: bool
              ) -> Mapping[str, Any]:
        """What the request `made`, its answer lost, as the page read since tells it;
        `created`: by the call that sent it."""
        return made

    def there(self, made: Mapping[str, Any]) -> dict:
        """What the answer says of a file that has been there since an earlier write."""
        return {"block_id": made["block_id"]}

    def done(self, kept: Mapping[str, Any], made: Mapping[str, Any]) -> dict:
        """The row `done` with what it `kept` and was `made`, and the answer's own part."""
        then_queued(self._conn, self._journal, self._asked.page_id, partial(
            self._journal.end, "done", reason=None, after_json=canonical_json({**kept, **made})))
        return self.there(made)


# Where a call puts its file.
Place = InBody | InField


class Attachments:
    """The files put on pages, one at a time: `turn` is that of the call under way."""

    def __init__(self, conn: sqlite3.Connection, client: NotionClient, places: Places,
                 page_writes: PageWrites, bot: Callable[[], str]) -> None:
        self._conn = conn
        self._client = client
        self._places = places
        self._page_writes = page_writes
        self._earlier = Earlier(conn, client, bot)
        self.turn = WriteTurn()
        # The largest file the plan of the workspace takes, once Notion was asked.
        self._plan_max: int | None = None

    def attach(self, journal: Journal, profile: Profile, page_id: str,
               request: Mapping[str, Any], *, allowed: Callable[[], Profile],
               receive: Receive, arrived: float, wait_s: float) -> dict:
        """The file described by `request`, its bytes from `receive`, put at the end of the
        body of the page, or of the files property the request names. `allowed`: the profile
        as its file gives it now, Refused where it no longer lets the caller write; asked once
        the file is uploaded, for that takes a minute and more, and again after each pause
        before the file is put on the page: the right may be taken back meanwhile. `arrived`:
        when the caller's wait began (`time.monotonic`); `wait_s`: the longest wait for the turn
        of the place."""
        file = Described.of(request)
        _sends_files(profile, file.folder)
        asked = Asked(page_id, file.name, file.sha256, file.block)
        kept: dict[str, Any] = {"name": file.name, "size": file.size}
        journal.note(after_json=canonical_json(kept))
        if (key := request.get("property")) is None:
            journal.note(request_hash=asked.request_hash())
        source, stored = self._places.stored(page_id)
        journal.note(collection=source.name)
        live = self._places.allow_held(profile, _LEVEL, source, page_id)
        to: Place = InBody(self._conn, self._client, journal, asked)
        if key is not None:
            if self._places.outside_rows(source, page_id):
                raise Refused("invalid_value", f"page {page_id} is outside databases and has no "
                              "files property: without property the file goes in its body")
            field = Field.asked(stored, key)
            to = InField(self._client, journal, Row(self._page_writes, page_id, source, stored),
                         field, file.name, live)
            asked = asked._replace(field=field)
            kept["property"] = field.pid
            journal.note(after_json=canonical_json(kept), request_hash=asked.request_hash())
        with self._client.placed(partial(
                self._places.at_place, profile, _LEVEL, page_id, source)):
            before = self._earlier.of(asked, live, arrived)
        dry_run: bool = request["dry_run"]
        if isinstance(before, Unclear):
            if dry_run:
                raise Failed("outcome_unknown", f"{before.why}; nothing was written")
            return self._settled(journal, to, before)
        would = partial(journal.dry_run, page_id=page_id, name=file.name, size=file.size)
        if isinstance(before, There):
            return would(**to.would(before.made), **before.warned()) if dry_run \
                else self._there(journal, to, before)
        if flagged_gone(live):
            raise in_trash(page_id)
        to.takes()
        waiting = before.row if isinstance(before, Waiting) else None
        if waiting is None:
            self._within_plan(file)
        if dry_run:
            return would(**to.would(None))
        # Of an earlier upload, and of the page after it.
        anew = 0 if waiting is None else 1 + to.last_look
        in_time = partial(_in_time, arrived, gets=to.gets + anew)

        def let() -> Profile:
            now = allowed()
            _sends_files(now, file.folder)
            return now

        if waiting is not None:
            kept = taken_up(waiting)
        else:
            data = file.taken(receive)
            if isinstance(before, Lapsed):
                journal.take(before.row)
                journal.not_landed()
            if _goes_named(asked):
                # Of the row this call opens alone: the first request of one taken up again may
                # be of a version that sent no name, and land yet.
                kept[SENT_NAMED] = True
            journal.open_unsent(**kept)
            kept["upload_id"] = self._uploaded(file, data, partial(in_time, UPLOAD_S))
        with ExitStack() as until_done:
            with _not_put(again=waiting is not None):
                until_done.enter_context(
                    self._turn(to, arrived, wait_s, gets=1 + anew))
                live, _admit = until_done.enter_context(
                    self._places.held(let(), _LEVEL, source, page_id, now=let))
                until_done.enter_context(to.held(
                    live, lambda: self._places.at_place(let(), _LEVEL, page_id, source),
                    kept["upload_id"]))
                self._client.look_if_paused()
                in_time()
                if waiting is None:
                    _sending(journal, to, kept)
            try:
                if waiting is not None:
                    # After the page was read (`held`): asked before it, and the file landing
                    # between the two, the list of a property would hold it twice.
                    with _not_put(again=True):
                        self._waits_still(waiting, asked, arrived)
                return self._put(journal, to, asked, kept, in_time, arrived, waiting=waiting)
            except _Settled as exc:
                return self._settled(journal, to, exc.now)

    def _waits_still(self, waiting: sqlite3.Row, asked: Asked, arrived: float) -> None:
        """Notion asked again of the upload of `waiting`, right before it is put on the
        page: `_Settled` where it may be on one now, or can be put on none. Refused `busy`
        where the read, which may take as long as a request may, left no time to put it there."""
        now = self._earlier.settled(waiting, asked, arrived)
        if not isinstance(now, Waiting):
            raise _Settled(now)
        _in_time(arrived, gets=LAST_LOOK * self._client.last_due())

    def _settled(self, journal: Journal, to: Place,
                 now: There | Lapsed | Unclear) -> dict:
        """The end of a call that found what became of an earlier upload, as it began or
        right before it was to put it on the page again (`_waits_still`), no request of its
        own taken by Notion: it says so. The row of that write is left `unknown` but where
        its block is found, or its upload expired on no page: then it made nothing."""
        if isinstance(now, There):
            return self._there(journal, to, now)
        if isinstance(now, Unclear):
            journal.take(now.row)
            raise Unknown(f"{now.why}; {_NOT_BY_THIS_CALL}")
        journal.take(now.row)
        journal.not_landed()
        raise Refused("busy", f"the upload of write {now.row['id']} expired before it was put on "
                      f"the page; {_NOT_PUT}: call again")

    def _within_plan(self, file: Described) -> None:
        """Refused where the plan of the workspace takes no file so large. Notion is asked
        once, and again for a file past what it said: the plan may have changed."""
        if self._plan_max is None or file.size > self._plan_max:
            said: Any = read(lambda _id: self._client.get_self(), "me")
            for key in ("bot", "workspace_limits", "max_file_upload_size_in_bytes"):
                said = said.get(key) if isinstance(said, dict) else None
            self._plan_max = said if type(said) is int and said > 0 else UPLOAD_MAX
        if file.size > self._plan_max:
            raise Refused("invalid_value", f"the file is {file.size} bytes; the Notion plan of "
                          f"this workspace takes a file of at most {self._plan_max} bytes")

    def _uploaded(self, file: Described, data: bytes, in_time: Callable[[], None]) -> str:
        """The id of the file uploaded, on no page yet. It is begun, and each request goes
        again after a 429, while the call has time (`in_time`): none of them touches a page,
        so nothing is looked at. An upload whose creation lost its answer is let go: it
        expires within its hour."""
        with _not_put(), as_failures(), before_repeat(self._client, in_time):
            in_time()
            try:
                upload_id, content_type = _created(self._client.create_file_upload(file.name))
                try:
                    self._client.send_file_upload(upload_id, file.name, content_type, data)
                except WriteUncertain as exc:
                    self._sent_whole(upload_id, _upload_lost(exc))
            except WriteUncertain as exc:
                raise Failed("notion_error", _upload_lost(exc)) from None
        return upload_id

    def _sent_whole(self, upload_id: str, lost: str) -> None:
        """`Failed`, saying what was `lost`, unless Notion has all the bytes of the upload."""
        try:
            status = read(self._client.get_file_upload, upload_id).get("status")
        except Failed as exc:
            raise Failed(exc.code, f"{lost}, and Notion could not be asked whether it has the "
                                   f"file ({exc.message})") from None
        if status != "uploaded":
            raise Failed("notion_error", f"{lost}, and Notion does not have the whole file")

    @contextmanager
    def _turn(self, to: Place, arrived: float, wait_s: float, *,
              gets: int) -> Iterator[None]:
        """The turn of the place held, waited for no longer than leaves the time for the
        `gets` that come after it, of the page and of an earlier upload, and to put the file
        there."""
        rest = write_protocol.call_seconds(gets=gets + to.gets, patches=1)
        wait_s = max(0.0, min(wait_s, write_protocol.answer_left(time.monotonic() - arrived)
                              - rest))
        turn = to.turn
        if not turn.acquire(wait_s, holder="attach_file"):
            raise Refused("busy", f"the file waited {wait_s:.3g} s for {to.behind} "
                          f"before it ({turn.holder or 'one that has just ended'}): call again")
        try:
            yield
        finally:
            turn.release()

    def _put(self, journal: Journal, to: Place, asked: Asked, kept: dict[str, Any],
             in_time: Callable[[], None], arrived: float, *, waiting: sqlite3.Row | None) -> dict:
        """The uploaded file put `to` its place, by one request, and the row `done` with what
        it `kept` and what was made there. That request goes again after a 429 alone, what the
        row keeps of the place written anew before it. `waiting`: the row of an earlier write
        taken up, whose own request lost its answer: only now, for all that may refuse the
        call before would end it as refused, and nothing that stops this request says that
        the page has no file: the earlier one may be what it was refused for, so the file is
        looked for once more."""
        if waiting is not None:
            journal.take(waiting)
            journal.send_again()

        def look() -> None:
            in_time()
            if waiting is not None:
                self._waits_still(waiting, asked, arrived)
            _sending(journal, to, kept)

        if waiting is not None:
            _sending(journal, to, kept)

        try:
            with before_repeat(self._client, look, also=True):
                made = to.put()
        except WriteUncertain as exc:
            return self._lost(journal, to, asked, kept, exc.reason, arrived)
        except (NotionHTTPError, RateLimited, NotionUnavailable, Stopped) as exc:
            stop = failure(exc)
        except Failed as exc:  # a look before it was sent again
            stop = exc
        else:
            return self._done(journal, to, kept, made, created=True)
        if waiting is None:
            raise _said_not_put(stop)
        now = self._became(journal, asked, arrived)
        if isinstance(now, There):
            return self._done(journal, to, kept, to.found(now.made, now.page, created=False),
                              created=False, found=now)
        raise Unknown("the answer to putting the file on the page was lost before, and it could "
                      f"not be put there now ({stop.message}); {_NOT_BY_THIS_CALL}")

    def _lost(self, journal: Journal, to: Place, asked: Asked, kept: dict[str, Any],
              reason: str, arrived: float) -> dict:
        """The answer of a call whose request to the page lost its own, or was given one
        that does not say what was made (`reason`): the block where it is found there, else
        that nobody knows. Notion has the upload on no page: not that it failed either, for
        the request may be on its way still."""
        now = self._became(journal, asked, arrived)
        if isinstance(now, There):
            return self._done(journal, to, kept, to.found(now.made, now.page, created=True),
                              created=True, found=now)
        why = now.why if isinstance(now, Unclear) else "Notion did not have it there yet"
        lost = Unknown(f"the answer to putting the file on the page was lost ({reason}); {why}")
        if asked.field is not None:
            return outcome_unknown(journal, lost)
        return then_queued(self._conn, journal, asked.page_id,
                           lambda: outcome_unknown(journal, lost))

    def _became(self, journal: Journal, asked: Asked,
                arrived: float) -> There | Waiting | Lapsed | Unclear:
        """What became of the upload of the row the call writes in, by that row as it is now."""
        assert journal.id is not None  # the row the call itself wrote
        row = row_of(self._conn, journal.id)
        assert row is not None
        return self._earlier.settled(row, asked, arrived)

    def _there(self, journal: Journal, to: Place, found: There) -> dict:
        """The answer of a call whose file the page has: the write that put it there and what
        that made; that write is `done` now, where nobody knew its outcome."""
        if found.row["state"] == "done":
            return {"ok": True, "write_id": found.row["id"], "created": False,
                    **to.there(found.made), **found.warned()}
        journal.take(found.row)
        made = to.found(found.made, found.page, created=False)
        return self._done(journal, to, taken_up(found.row), made, created=False, found=found)

    def _done(self, journal: Journal, to: Place, kept: dict[str, Any],
              made: Mapping[str, Any], *, created: bool, found: There | None = None) -> dict:
        """The row `done` with what it `kept` and what was `made`, and the answer; `found`:
        the look that told it, where no answer did."""
        said = to.done(kept, made)
        warned = {} if found is None else found.warned()
        if "warning" in said and warned:
            warned = {"warning": f"{said['warning']}; {warned['warning']}"}
        return {"ok": True, "write_id": journal.id, "created": created, **said, **warned}


class _Settled(Unknown):
    """What became `now` of the earlier upload a call was to put on the page again: it is
    not put there. It stops the look before a request goes again as an outcome that is not
    known does (`once_sent`)."""

    def __init__(self, now: There | Lapsed | Unclear) -> None:
        super().__init__("the upload to be put on the page again waits no more")
        self.now = now


def _sending(journal: Journal, to: Place, kept: dict[str, Any]) -> None:
    """The request that puts the file `to` its place goes now: the row keeps what is learnt of
    the place before it, and `kept` does, for the next one of this call to add to."""
    kept.update(to.learnt(kept))
    journal.sending(**kept)


def _upload_lost(exc: WriteUncertain) -> str:
    return f"the answer to the upload of the file was lost ({exc.reason})"


def _sends_files(profile: Profile, folder: str | None) -> None:
    """Refused where the profile names no folder to send files from, or, now, not the `folder`
    the file was read out of; None: the server did not say it."""
    if not profile.upload_from:
        raise Refused("forbidden", f"profile {profile.name!r} names no folder in "
                                   f"{UPLOAD_FROM}: it sends no file")
    if folder is not None and folder not in profile.upload_from:
        raise Refused("forbidden", f"profile {profile.name!r} does not name the folder of the "
                                   f"file in {UPLOAD_FROM} now")


def _created(answer: Mapping[str, Any]) -> tuple[str, str]:
    """The id and the content type of the upload Notion says it created; Failed where
    either is none, before a byte of the file is sent."""
    upload_id, content_type = answer.get("id"), answer.get("content_type")
    if not is_id(upload_id):
        raise Failed("notion_error", "Notion created an upload for the file and gave no id of "
                                     "it, so the file was not sent", answered=True)
    if not isinstance(content_type, str) or not CONTENT_TYPE.fullmatch(content_type):
        raise Failed("notion_error", "Notion created an upload for the file and gave no content "
                                     "type to send it with, so it was not sent", answered=True)
    return upload_id, content_type


def _in_time(arrived: float, upload_s: float = 0.0, *, gets: int = 0) -> None:
    """Refused `busy` where the request that puts the file on the page, after an upload of
    `upload_s` and `gets` reads, would end past the caller's wait for its answer."""
    left = upload_s + write_protocol.call_seconds(gets=gets, patches=1)
    if (taken := too_late(arrived, left)) is not None:
        raise Refused("busy", f"{taken}, and the rest of it would end past the wait for its "
                      "answer: call again")


def _said_not_put(exc: Failed, said: str = _NOT_PUT) -> Failed:
    """`exc`, saying that the page has nothing of the call; one of a bug of ours is told so
    where every such one is (`WriteService._journaled`). `said`: the words of it."""
    if isinstance(exc, LookBroke):
        return exc
    return Failed(exc.code, f"{exc.message}; {said}", exc.status,
                  answered=exc.answered, reached=exc.reached)


@contextmanager
def _not_put(*, again: bool = False) -> Iterator[None]:
    """What comes before the request that puts the file on the page: whatever breaks it, a
    bug of ours too, the page has nothing (`_said_not_put`), or, of a file put there
    `again`, nothing of this call: the request of the first may have landed."""
    try:
        with once_sent():
            yield
    except Failed as exc:
        raise _said_not_put(exc, _NOT_BY_THIS_CALL if again else _NOT_PUT) from None
