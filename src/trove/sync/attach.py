"""`attach_file`: a file of the user's disk put at the end of a page.

The daemon may read none of the user's files and asks for no path: the MCP server reads
the file (`upload_files`) and describes it by its name, its size and its sha256. Here
the description is held to its form, and the profile to a folder in `upload_from`: which
folder it was, only the server knows. A call goes:

    the turn of files → the place and the rights → the limit of the plan → the bytes, held
    to their description → journal `pending`, `unsent` → upload created → bytes sent →
    the turn of bodies → the rights and the place again → journal, `unsent` off → the block
    → `done`

The bytes are asked for only once nothing refuses the call, and are kept nowhere but in
memory: one file at a time (`Attachments.turn`). An upload takes as long as the network
does, and the other writes go on meanwhile: the turn of bodies is taken after it.

Until the request that makes the block the page has nothing of the call, whatever became
of the upload: Notion drops one put nowhere within its hour. So all that breaks before it
is an ordinary refusal, a bug of ours too. Only that request, its answer lost, leaves the
outcome unknown; it is not sent again, for a second is a second block.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from functools import partial
from typing import Any, NamedTuple

from trove import write_protocol
from trove.notion import (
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
from trove.sync.body_write import then_queued
from trove.sync.write_journal import (
    Failed,
    Journal,
    LookBroke,
    Unknown,
    before_repeat,
    failure,
    once_sent,
    outcome_unknown,
    read,
)
from trove.sync.write_place import Places
from trove.sync.write_socket import Receive
from trove.upload_files import NAME_MAX_BYTES, block_of
from trove.version import canonical_json
from trove.write_base import Refused
from trove.write_protocol import UPLOAD_MAX

_LEVEL = OP_LEVEL["attach_file"]
_SHA256 = re.compile(r"[0-9a-f]{64}")
# A content type, parameters and all: printable ASCII, so that a header can carry it.
_CONTENT_TYPE = re.compile(r"[!-.0-~]+/[ -~]+")


class Described(NamedTuple):
    """The file as the server describes it, and the kind of block that shows it."""

    name: str
    size: int
    sha256: str
    block: str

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
        if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= UPLOAD_MAX:
            raise Refused("invalid_value", f"size must be the bytes of the file, 1 to {UPLOAD_MAX}")
        if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
            raise Refused("invalid_value", "sha256 must be that of the file, in 64 hex digits")
        return cls(name, size, sha256, block_of(name, (name,)))

    def taken(self, receive: Receive) -> bytes:
        """The bytes of the file, taken off the caller; Refused where they are others."""
        data = receive(self.size)
        if hashlib.sha256(data).hexdigest() != self.sha256:
            raise Refused("invalid_value", "the bytes that came are not those of the sha256 the "
                          "call gave; nothing was written: call again")
        return data


class Attachments:
    """The files put on pages, one at a time: `turn` is that of the call under way."""

    def __init__(self, conn: sqlite3.Connection, client: NotionClient, places: Places) -> None:
        self._conn = conn
        self._client = client
        self._places = places
        self.turn = WriteTurn()
        # The largest file the plan of the workspace takes, once Notion was asked.
        self._plan_max: int | None = None

    def attach(self, journal: Journal, profile: Profile, page_id: str,
               request: Mapping[str, Any], *, allowed: Callable[[], Profile],
               receive: Receive, arrived: float, wait_s: float) -> dict:
        """The file described by `request`, its bytes from `receive`, put at the end of the
        body of the page. `allowed`: the profile as its file gives it now, Refused where it
        no longer lets the caller write; asked once the file is uploaded, for that takes a
        minute and more, and the right may be taken back meanwhile. `arrived`: when the
        caller's wait began (`time.monotonic`); `wait_s`: the longest wait for the turn of
        bodies."""
        _sends_files(profile)
        file = Described.of(request)
        kept = {"name": file.name, "size": file.size}
        journal.note(after_json=canonical_json(kept))
        source, _stored = self._places.stored(page_id)
        journal.note(collection=source.name)
        self._places.allow_held(profile, _LEVEL, source, page_id)
        self._within_plan(file)
        if request.get("dry_run"):
            return journal.dry_run(page_id=page_id, name=file.name, size=file.size,
                                   block=file.block)
        data = file.taken(receive)
        journal.open_unsent(**kept)
        in_time = partial(_in_time, arrived)
        upload_id = self._uploaded(file, data, partial(in_time, UPLOAD_S))
        with ExitStack() as until_done:
            with _not_put():
                until_done.enter_context(self._body_turn(arrived, wait_s))
                profile = allowed()
                _sends_files(profile)
                until_done.enter_context(self._places.held(profile, _LEVEL, source, page_id))
                self._client.look_if_paused()
                in_time()
                journal.sending(upload_id=upload_id)
            return self._put(journal, page_id, file, {**kept, "upload_id": upload_id}, in_time)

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
        so nothing is looked at."""
        with _not_put(), before_repeat(self._client, in_time):
            in_time()
            try:
                upload_id, content_type = _created(self._client.create_file_upload(file.name))
                self._client.send_file_upload(upload_id, file.name, content_type, data)
            except WriteUncertain as exc:
                raise Failed("notion_error", "the answer to the upload of the file was lost "
                                             f"({exc.reason})") from None
            except (NotionHTTPError, RateLimited, NotionUnavailable, Stopped) as exc:
                raise failure(exc) from None
        return upload_id

    @contextmanager
    def _body_turn(self, arrived: float, wait_s: float) -> Iterator[None]:
        """The turn of bodies held, waited for no longer than leaves the time to read the
        page and put the file there."""
        rest = write_protocol.call_seconds(gets=1, patches=1)
        wait_s = max(0.0, min(wait_s, write_protocol.answer_left(time.monotonic() - arrived)
                              - rest))
        turn = self._client.body_turn
        if not turn.acquire(wait_s, holder="attach_file"):
            raise Refused("busy", f"the file waited {wait_s:.3g} s for the write of a body "
                          f"before it ({turn.holder or 'one that has just ended'}): call again")
        try:
            yield
        finally:
            turn.release()

    def _put(self, journal: Journal, page_id: str, file: Described, kept: dict[str, Any],
             in_time: Callable[[], None]) -> dict:
        """The uploaded file made the last block of the page, by one request, and the row
        `done` with what it `kept` and the block."""
        shown = {"type": file.block, file.block: {
            "type": "file_upload", "file_upload": {"id": kept["upload_id"]}}}
        try:
            with before_repeat(self._client, in_time, also=True):
                answer = self._client.append_block_children(page_id, {"children": [shown]})
        except WriteUncertain as exc:
            lost = Unknown(f"the answer to putting the file on the page was lost ({exc.reason})")
            return then_queued(self._conn, journal, page_id,
                               lambda: outcome_unknown(journal, lost))
        except (NotionHTTPError, RateLimited, NotionUnavailable, Stopped) as exc:
            raise _said_not_put(failure(exc)) from None
        except Failed as exc:  # a look before it was sent again
            raise _said_not_put(exc) from None
        made = {"block_id": answer["results"][0]["id"]}
        then_queued(self._conn, journal, page_id, partial(
            journal.end, "done", after_json=canonical_json({**kept, **made})))
        return {"ok": True, "write_id": journal.id, "created": True, **made}


def _sends_files(profile: Profile) -> None:
    """Refused where the profile names no folder to send files from."""
    if not profile.upload_from:
        raise Refused("forbidden", f"profile {profile.name!r} names no folder in "
                                   f"{UPLOAD_FROM}: it sends no file")


def _created(answer: Mapping[str, Any]) -> tuple[str, str]:
    """The id and the content type of the upload Notion says it created; Failed where
    either is none, before a byte of the file is sent."""
    upload_id, content_type = answer.get("id"), answer.get("content_type")
    if not is_id(upload_id):
        raise Failed("notion_error", "Notion created an upload for the file and gave no id of "
                                     "it, so the file was not sent", answered=True)
    if not isinstance(content_type, str) or not _CONTENT_TYPE.fullmatch(content_type):
        raise Failed("notion_error", "Notion created an upload for the file and gave no content "
                                     "type to send it with, so it was not sent", answered=True)
    return upload_id, content_type


def _in_time(arrived: float, upload_s: float = 0.0) -> None:
    """Refused `busy` where the request that puts the file on the page, after an upload of
    `upload_s`, would end past the caller's wait for its answer."""
    spent = time.monotonic() - arrived
    left = upload_s + write_protocol.call_seconds(gets=0, patches=1)
    if write_protocol.past_answer(spent, left, 1.0):
        raise Refused("busy", f"the call has taken {spent:.0f} s, and the rest of it would end "
                      "past the wait for its answer: call again")


def _said_not_put(exc: Failed) -> Failed:
    """`exc`, saying that the page has nothing of the call; one of a bug of ours is told so
    where every such one is (`WriteService._journaled`)."""
    if isinstance(exc, LookBroke):
        return exc
    return Failed(exc.code, f"{exc.message}; nothing was put on the page", exc.status,
                  answered=exc.answered, reached=exc.reached)


@contextmanager
def _not_put() -> Iterator[None]:
    """What comes before the request that puts the file on the page: whatever breaks it, a
    bug of ours too, the page has nothing (`_said_not_put`)."""
    try:
        with once_sent():
            yield
    except Failed as exc:
        raise _said_not_put(exc) from None
