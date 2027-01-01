"""The Notion client: 3 requests a second, retries, a request count.

It reads, and it writes a page by PATCH and makes one by POST for the daemon's
write side. A read is retried on 5xx, a network error and an answer that is
not JSON; a write never is, for it may have landed: it raises
WriteUncertain and the caller reads the page to see. After a 429 a read is
retried, and a write only where the caller declared what to look at before it
goes again (`before_repeat`); under `raising_429()` neither is, and the caller
waits as long as Notion asked.
A request asked for under `priority()` takes the next free slot before any
request without it. The token goes into one header and nowhere else — not into
an exception, a repr or a log line.

A request is carried out in a thread of its own (`_Exchange`), and the thread that asked
waits for it no longer than `REQUEST_S` (`UPLOAD_S` where it sends a file), or than a stop
lets it: a socket's timeout is between two bytes, and a name being looked up has none at
all. A request given up before its first byte never goes; a write given up after that is
WriteUncertain. A write whose connection was not made did not go either:
NotionUnavailable, "not sent".
"""

from __future__ import annotations

import email.utils
import json
import logging
import math
import re
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.message import Message
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from typing import Any, Protocol
from urllib.parse import quote, urlencode, urlsplit

from trove import db
from trove.api_limits import wire
from trove.errors import TroveError

log = logging.getLogger("trove.notion")

# The longest pause a 429 or 529 is waited out for, whatever Retry-After asks: a
# write holds the turn of writes meanwhile, and the sync stands.
RETRY_AFTER_MAX_S = 300

# The longest one request takes, from its connection to the last byte of its answer.
REQUEST_S = 30.0
# The longest the sending of a file takes, its answer too: 20 MiB at 2.8 Mbit/s.
UPLOAD_S = 60.0
# A file is sent in pieces of this size: the timeout of a socket is of a whole `sendall`,
# over TLS too, so one of the whole file would end at it while its bytes still move.
_PIECE = 16 * 1024
# The most of a file the system holds unsent. Left to itself it takes megabytes ahead of a
# slow network, and the wait for the answer would end before they have gone. At 100 ms to
# Notion and back this much carries some 40 Mbit/s, and it goes in 1.5 s at the slowest a
# file of 20 MiB may go.
_SEND_BUFFER = 512 * 1024
# How long a write that has gone is waited for once a stop is asked for: within the 20 s
# launchd gives a process to end.
STOP_WRITE_S = 10.0
# The most requests given up whose threads still hang: past it none is begun.
HANGING_MAX = 8
# How often the wait for an answer looks at the stop.
_STOP_LOOK_S = 0.1

_BACKOFF_BASE_S = 0.5
# The most 429 pauses kept for `wait_left_since`; past it the oldest goes.
_429_PAUSES_KEPT = 64
API_URL = "https://api.notion.com/v1"
# How many times at most a look is taken before one write, anew each time the client
# paused inside it (`NotionClient.look_before_repeat`).
LOOKS_MAX = 3
# The most items Notion gives in one page of a list; every list here asks for it.
PAGE_SIZE = 100
# How far the host's clock may be ahead of Notion's with nothing said about it. Nothing is
# done about it either where the overlap of the passes covers it (`passes.read_since`).
CLOCK_AHEAD_OK_S = 30.0
# Hosts of this machine, as urlsplit gives them: requests to them skip any proxy.
LOOPBACK = ("127.0.0.1", "::1", "localhost")


# The `incomplete_reason` of an answer Notion cut at its per-query result limit.
RESULT_LIMIT = "query_result_limit_reached"


# What Notion answers where it does not accept the integration token.
UNAUTHORIZED = 401
# How the sync keeps that answer in the database, whatever Notion's code after it.
TOKEN_REFUSED = f"Notion answered {UNAUTHORIZED}"


def token_refused(token_env: str | None) -> str:
    """What to do where Notion does not accept the integration token (a 401), said after
    the refusal wherever one comes to a person or a model. `token_env`: the name of the
    variable that holds the token, None where it is not known; the token is never said."""
    variable = token_env or "the variable `token_env` names"
    return (f"Notion did not accept the integration token: check it, put a valid one in {variable} "
            "in the environment of trove-sync, and restart trove-sync")


# What to look at where Notion answers 404 for a data source: it answers so for one that
# was deleted and for one the integration has no access to, and does not say which.
SOURCE_NOT_FOUND = ("it is deleted, or the integration has no access to it: look in Notion that "
                    "it is there, that the integration is connected to its database, and that "
                    "the token is of that integration")


class NotionHTTPError(TroveError):
    """A 4xx other than 429: a request Notion refuses; retrying cannot help."""

    def __init__(self, status: int, code: str | None, message: str | None = None,
                 advice: str | None = None) -> None:
        super().__init__(
            f"Notion answered {status}" + (f" ({code})" if code else "")
        )
        self.status = status
        self.code = code
        # Notion's own words, as it sent them; not in str(): the sync's
        # journal keeps the short form.
        self.message = message
        # What to do about it (`token_refused`, `SOURCE_NOT_FOUND`), None for a refusal that
        # has no advice; not in str() either: `advised` says it.
        self.advice = advice


def advised(said: str, exc: BaseException) -> str:
    """`said`, the words of the failure `exc`, with what to do about it after them: the
    `advice` of one that has it."""
    advice: str | None = getattr(exc, "advice", None)
    return f"{said}; {advice}" if advice else said


class SourceInTrash(NotionHTTPError):
    """A data source in the trash, or one whose database is: its GET answers 200 with
    `in_trash` true, while a query of its rows is a 404. Taken for the refusal the
    query meets, with a text that says why (`IN_TRASH`)."""

    def __init__(self) -> None:
        super().__init__(404, "object_not_found")

    def __str__(self) -> str:
        return IN_TRASH


# How the reason of a NotionUnavailable begins for a write no byte of which went.
NOT_SENT = "not sent: "
# Why a request of a call is not sent, or not sent again, while there is time for a call made
# again (`NotionClient.answered_by`).
TOO_LATE = ("the answer to this call would come after it is no longer waited for; this call "
            "wrote nothing: make it again")


class NotionUnavailable(TroveError):
    """No attempt got an answer that can be used. `reached`: the last one got as far
    as Notion, which answered a 5xx or no JSON, or nothing in time; False where the
    connection failed (refused, no DNS, broken off), whatever was asked for. `status`:
    the 5xx it was; None for anything else, a 529 too, which is rate limiting."""

    PREFIX = "Notion is unavailable: "

    def __init__(self, reason: str, reached: bool = False, status: int | None = None) -> None:
        super().__init__(f"{self.PREFIX}{reason}")
        self.reason = reason
        self.reached = reached
        self.status = status


class WriteUncertain(TroveError):
    """A write got no answer that says what became of it: 5xx (529 too), a
    network error once its connection was made, or an answer that is not JSON. It may
    have landed, so it is never sent again blindly; the caller reads the page to see.
    One whose connection was not made was not sent: NotionUnavailable."""

    def __init__(self, reason: str, status: int | None = None) -> None:
        super().__init__(f"Notion did not say whether the write landed: {reason}")
        self.reason = reason
        self.status = status


class RateLimited(TroveError):
    """Notion answered 429 on every attempt: the only one, for a write with no look
    declared (`NotionClient.before_repeat`) and under `NotionClient.raising_429`; and one
    after which the wait would be too long for the call (`why`, `TOO_LATE`)."""

    PREFIX = "Notion is rate limiting; "

    def __init__(self, retry_after_s: float, why: str | None = None) -> None:
        super().__init__(f"{self.PREFIX}it asked to wait {retry_after_s:g} s"
                         + ("" if why is None else f", and {why}"))
        self.retry_after_s = retry_after_s


def _network_cause(err: Exception) -> str:
    """A network error named by its type and, where the OS says why, that too
    ("URLError: ConnectionRefusedError, Connection refused"): never the text of
    the error itself, which can carry the URL and its query string."""
    cause = err.reason if isinstance(err, urllib.error.URLError) else err
    named = type(err).__name__
    if cause is not err and isinstance(cause, BaseException):
        named += f": {type(cause).__name__}"
    why = getattr(cause, "strerror", None)
    return f"{named}, {why}" if isinstance(why, str) and why else named


class NotionIncomplete(TroveError):
    """A listing cannot be trusted to be whole: Notion marked it incomplete, or said
    has_more without a next_cursor or with the one asked with, or left has_more out; or
    more rows than a query gives were created in one minute (`NotionClient.iter_query_at`)."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"Notion returned an incomplete listing: {reason}")
        self.reason = reason


class ResultLimit(NotionIncomplete):
    """Notion cut a listing at its per-query result limit, and what it gave was read
    to the end: the rest is there to be asked for another way. A listing incomplete
    for another reason, or for none named, or not read to its end is a plain
    NotionIncomplete."""

    def __init__(self) -> None:
        super().__init__(RESULT_LIMIT)


# The error a pass records when the sync is asked to stop under way: a stop,
# not a failure (`catalog` tells them apart by it).
STOPPED = "the sync was asked to stop"
# The error of a pass over a data source in the trash (`SourceInTrash`), which
# `catalog` quotes as why it is gone.
IN_TRASH = "it is in the trash in Notion"
# What stands in place of IN_TRASH once Trove itself took the data source out of the
# trash, until the next pass ends (`sync/write.py` `brought_back`).
BROUGHT_BACK = "Trove took it out of the trash, and the next pass reads it"

# What Notion answers for an object removed, or not shared with the integration
# (`object_not_found`): the page, its body or the data source is gone.
GONE = (404,)
# What Notion answers when it refuses an object: GONE, or 403
# (`restricted_resource`: the token lacks a permission, or the workspace is past a
# limit), which says nothing of the object being there. A data source answered so
# keeps the mark the schedule leaves out (`Runner._refused`), and the MCP serves a
# 403 one as stale.
REFUSED = (403, 404)


# Refusals for the page, alike (status and code) and in a row, past which they are
# taken for one that answers every page (`PageRefusals`).
REFUSALS_IN_A_ROW = 5


def refused_for_the_page(exc: BaseException) -> bool:
    """Whether Notion refused this page alone: a 4xx other than 401 and 429,
    which would answer every page alike, and 408 and 409, which are of the moment:
    the page is to be read again later. Retrying the page cannot help, and
    neither does stopping the pages after it. A 403 may be this page's own (no
    permission on the object) or every page's (a workspace limit): the refusals in
    a row and the probe of `PageRefusals` tell which."""
    return isinstance(exc, NotionHTTPError) and 400 <= exc.status < 500 \
        and exc.status not in (401, 408, 409, 429)


class PageRefusals:
    """The refusals for the page met while reading pages one by one. A refusal is
    the page's own (`refused_for_the_page`) until REFUSALS_IN_A_ROW alike, by
    status and code, come in a row. Then `probe` is asked to read a page known to
    be there, other than those refused: read, the refusals were the pages' own, and
    the count starts anew; not read, or no probe, they are taken for one that
    answers every page (a header Notion no longer takes), and the reading stops. An
    answer for a page between them (read, or gone) starts the count anew too."""

    def __init__(self, probe: Callable[[set[str]], bool] | None = None) -> None:
        self._probe = probe
        self._last: tuple[int, str | None] | None = None
        self._refused: set[str] = set()

    def read(self) -> None:
        """A page was answered for: the refusals before it were not in a row."""
        self._last = None
        self._refused = set()

    def for_the_page(self, exc: BaseException, page_id: str) -> bool:
        """Whether `exc`, met reading `page_id`, refused that page alone, and the
        next pages are to be read."""
        if not isinstance(exc, NotionHTTPError) or not refused_for_the_page(exc):
            return False
        alike = (exc.status, exc.code)
        if alike != self._last:
            self.read()
        self._last = alike
        self._refused.add(page_id)
        if len(self._refused) < REFUSALS_IN_A_ROW:
            return True
        if self._probe is not None and self._probe(set(self._refused)):
            self.read()
            return True
        return False


class Stopped(TroveError):
    """The sync was asked to stop: a pause was cut short, or a request was
    not sent at all."""

    def __init__(self) -> None:
        super().__init__(STOPPED)


@dataclass(frozen=True)
class Answer:
    """An answer as it came: its Date header as sent (None when there was
    none) and the seconds from sending the request to reading the answer."""

    date: str | None
    rtt_s: float

    def moment(self) -> datetime | None:
        """The time the Date tells; None with none, or one that is no time with a zone."""
        try:
            said = email.utils.parsedate_to_datetime(self.date) if self.date else None
        except (TypeError, ValueError):
            return None
        return said if said is not None and said.tzinfo is not None else None


@dataclass(frozen=True)
class RequestStats:
    requests: int
    http_429: int


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follow nothing: urllib would resend the Authorization header to Location."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class _GivenUp(OSError):
    """The request was given up before its first byte: nothing of it is sent."""


@dataclass(frozen=True)
class _Reply:
    """An answer of Notion, read whole; `payload` None for the body of an error answer
    that could not be read."""

    status: int
    headers: Message
    payload: bytes | None


class _Exchange:
    """One request in a thread of its own. The thread that asked gives it up
    (`give_up`); one lock decides which came first, that or the first byte sent
    (`going`), so a request given up before it was sent is never sent. The thread left
    behind hands its result to nobody and touches nothing of the client but `left`,
    called with 1 when it is left and with -1 when it ends."""

    def __init__(self, left: Callable[[int], None]) -> None:
        self._left = left
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._given_up = False
        self._ended = threading.Event()
        self._result: _Reply | BaseException | None = None

    def start(self, carry_out: Callable[[], _Reply]) -> None:
        # A daemon: one that hangs does not hold the end of the process. `carry_out` is
        # not kept: it knows the request, which knows this, and an answer would stay in
        # that ring until the garbage is collected.
        threading.Thread(target=self._run, args=(carry_out,), name="trove-notion-request",
                         daemon=True).start()

    def _run(self, carry_out: Callable[[], _Reply]) -> None:
        result: _Reply | BaseException
        try:
            result = carry_out()
        except BaseException as exc:  # noqa: BLE001 - raised in the thread that asked
            result = exc
        with self._lock:
            self._result = result
            self._ended.set()
            if self._given_up:
                self._left(-1)

    def going(self, sock: socket.socket) -> None:
        """Called on the connection made, before the first byte of the request."""
        with self._lock:
            if self._given_up:
                raise _GivenUp("given up before it was sent")
            self._sock = sock

    @property
    def sent(self) -> bool:
        with self._lock:
            return self._sock is not None

    def ended(self, within: float) -> bool:
        return self._ended.wait(max(0.0, within))

    def result(self) -> _Reply:
        """What the request came to, once it `ended`, given once; raises what it raised."""
        result, self._result = self._result, None
        if isinstance(result, BaseException):
            raise result
        assert result is not None
        return result

    def give_up(self) -> bool:
        """Leave the thread to itself, its connection broken off; False when the
        request had ended by then."""
        with self._lock:
            if self._ended.is_set():
                return False
            self._given_up = True
            self._left(1)
            if self._sock is not None:
                # The method of the plain socket: that of a TLS one takes the TLS off
                # first, and what the thread sends meanwhile would go in the clear.
                with suppress(OSError):
                    socket.socket.shutdown(self._sock, socket.SHUT_RDWR)
            return True


@dataclass
class _Told:
    """What one `telling` tells of its writes, and whether Notion took one of them, or may
    have: its answer was lost."""

    going: Callable[[], object]
    nothing_done: Callable[[], object]
    may_have_landed: bool = False


@dataclass(frozen=True)
class _Form:
    """The body of a request that is no JSON: `multipart/form-data` of one file, in the
    pieces it is sent in, those of the file no copy of it. Its repr has no byte of it."""

    content_type: str
    length: int
    pieces: list[bytes | memoryview] = field(repr=False)


# What may not stand in a quoted string of a header, as it is: its end, its escape and
# the control characters, line ends among them.
_NOT_QUOTED = re.compile(r'[\x00-\x1f\x7f"\\]')
# A content type, parameters and all: printable ASCII, so that a header can carry it.
CONTENT_TYPE = re.compile(r"[!-.0-~]+/[ -~]+")


def _file_form(name: str, content_type: str, data: bytes) -> _Form:
    """A file as the field `file` of a form. A sign of its name that would break the header
    goes percent-encoded, as browsers send it; the name Notion keeps is the one the upload
    was created with. ValueError for a type that is none (`CONTENT_TYPE`)."""
    if CONTENT_TYPE.fullmatch(content_type) is None:
        raise ValueError("the content type of a file is not one a header can carry")
    quoted = _NOT_QUOTED.sub(lambda sign: f"%{ord(sign[0]):02X}", name)
    boundary = secrets.token_hex(16)
    while boundary.encode() in data:
        boundary = secrets.token_hex(16)
    head = (f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{quoted}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n").encode(errors="replace")
    tail = f"\r\n--{boundary}--\r\n".encode()
    whole = memoryview(data)
    return _Form(
        f"multipart/form-data; boundary={boundary}", len(head) + len(data) + len(tail),
        [head, *(whole[at:at + _PIECE] for at in range(0, len(data), _PIECE)), tail])


class _Request(urllib.request.Request):
    """A request that knows its exchange, for the connection made for it to tell, how long
    it may take, and the most of it the system may hold unsent, None for as it likes."""

    exchange: _Exchange
    limit_s: float
    send_buffer: int | None = None


def _connected(conn: _TellsHTTP | _TellsHTTPS) -> None:
    """Called on a connection made, before the first byte of its request."""
    if conn.send_buffer is not None:
        conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, conn.send_buffer)
    conn.exchange.going(conn.sock)


class _TellsHTTP(HTTPConnection):
    exchange: _Exchange
    send_buffer: int | None

    def connect(self) -> None:
        super().connect()
        _connected(self)


class _TellsHTTPS(HTTPSConnection):
    exchange: _Exchange
    send_buffer: int | None

    def connect(self) -> None:
        super().connect()  # the tunnel of a proxy and the TLS handshake included
        _connected(self)


def _telling(kind: type[_TellsHTTP | _TellsHTTPS], request: Any) -> Callable[..., Any]:
    """Makes the connection urllib asks for, one that tells the exchange of `request`."""

    def make(*args: Any, **kwargs: Any) -> HTTPConnection:
        conn = kind(*args, **kwargs)
        conn.exchange, conn.send_buffer = request.exchange, request.send_buffer
        return conn

    return make


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(_telling(_TellsHTTP, req), req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(_telling(_TellsHTTPS, req), req,
                            context=self._context)  # type: ignore[attr-defined]


class _Retry(Exception):
    """One attempt failed in a way worth another attempt. `reached` and `status`: as
    `NotionUnavailable` has them."""

    def __init__(self, reason: str, pause_s: float, *, limited: bool = False,
                 reached: bool = True, status: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.pause_s = pause_s
        self.limited = limited
        self.reached = reached
        self.status = status


def _backoff(attempt: int) -> float:
    return _BACKOFF_BASE_S * (2**attempt)


# A surrogate in the bytes of an answer: escaped (a pair, which is one character, too), or
# as the bytes UTF-8 does not allow and `json.loads` lets through.
_SURROGATE_BYTES = re.compile(rb"\\u[dD][89a-fA-F]|\xed[\xa0-\xbf]")
_SURROGATE = re.compile("[\ud800-\udfff]")


def _parsed(payload: bytes) -> Any:
    """The JSON of an answer. A lone surrogate, half of a character a text was cut
    in the middle of, becomes U+FFFD: JSON carries it, while UTF-8 cannot, so nothing
    downstream could hash, store or send the text."""
    answer = json.loads(payload)
    return _no_surrogates(answer) if _SURROGATE_BYTES.search(payload) else answer


def _no_surrogates(value: Any) -> Any:
    if isinstance(value, str):
        return _SURROGATE.sub("\ufffd", value)
    if isinstance(value, list):
        return [_no_surrogates(one) for one in value]
    if isinstance(value, dict):
        return {_no_surrogates(key): _no_surrogates(one) for key, one in value.items()}
    return value


def _no_json(write: bool, attempt: int) -> Exception:
    """What an answer that is no JSON object raises (every answer of the API is
    one): a write is uncertain, a read goes again."""
    if write:
        return WriteUncertain("answer is not JSON")
    return _Retry("answer is not JSON", _backoff(attempt))


def _retry_after(raw: str | None, attempt: int) -> float:
    """Seconds Notion asked for, `RETRY_AFTER_MAX_S` at most, or the back-off step if
    it said nothing usable."""
    try:
        seconds = float(raw) if raw is not None else -1.0
    except ValueError:
        seconds = -1.0
    if not 0 <= seconds < math.inf:
        return _backoff(attempt)
    if seconds > RETRY_AFTER_MAX_S:
        log.warning("Notion asked to wait %g s; waiting %d s", seconds, RETRY_AFTER_MAX_S)
        return RETRY_AFTER_MAX_S
    return seconds


def out_of_time(exc: Exception) -> bool:
    """Whether a request was given up for the deadline of its call (`TOO_LATE`)."""
    return str(exc).endswith(TOO_LATE)


class Deadline(Protocol):
    """How long a call has to be answered (`NotionClient.answered_by`)."""

    def too_late(self, client: NotionClient, pause_s: float, look: bool) -> bool:
        """Whether a write sent once `pause_s` more seconds went would be answered too late;
        `look`: what it goes by is read once more before it."""

    def reading(self, client: NotionClient) -> AbstractContextManager[None]:
        """Reads a write takes again once it landed: what they take is reckoned with."""


class WriteTurn:
    """A turn to change pages in Notion: of a client's two (`NotionClient.body_turn`,
    `NotionClient.write_turn`), one. It is taken by a write through the daemon, for the
    whole call; those that wait for it take it in no order. `holder` says who holds
    it, for a write kept waiting to tell; None when nobody does, or it was not said."""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._held = False
        self.holder: str | None = None

    def acquire(self, timeout: float, holder: str | None = None) -> bool:
        """The turn for a write, within `timeout` seconds; False when it did not come."""
        with self._changed:
            if not self._changed.wait_for(lambda: not self._held, timeout):
                return False
            self._held, self.holder = True, holder
            return True

    def release(self) -> None:
        with self._changed:
            self._held, self.holder = False, None
            self._changed.notify_all()


def next_cursor(answer: dict, asked: str | None) -> str | None:
    """The cursor of the next page; None only when Notion says has_more is false. `asked`
    is the cursor the answer was asked for with, None for the first: given again, it would
    bring the same page again, and the listing would never end."""
    has_more = answer.get("has_more")
    if has_more is False:
        return None
    if has_more is not True:
        raise NotionIncomplete("no has_more in the answer")
    cursor = answer.get("next_cursor")
    if not cursor:
        raise NotionIncomplete("has_more without next_cursor")
    if cursor == asked:
        raise NotionIncomplete("next_cursor is the cursor asked with")
    return cursor


# The order every query of rows asks for: a created_time never changes, so where one
# query was cut the next goes on, whatever is edited meanwhile.
_BY_CREATED = [{"timestamp": "created_time", "direction": "ascending"}]


def _created(row: dict) -> str | None:
    """The row's created_time in the database's time format, which sorts as text;
    None for what is no time with a zone."""
    try:
        moment = datetime.fromisoformat(row["created_time"])
    except (KeyError, TypeError, ValueError):
        return None
    return db.stamp(moment) if moment.tzinfo is not None else None


def _created_from(flt: dict | None, start: str) -> dict:
    """`flt`, and created at `start` or later. It joins an `and` that is there: Notion
    takes two levels of a compound filter, and the `or` of a window is one."""
    bound = {"timestamp": "created_time", "created_time": {"on_or_after": start}}
    if flt is None:
        return bound
    return {"and": [*flt.get("and", [flt]), bound]}


class NotionClient:
    def __init__(
        self,
        token: str,
        *,
        version: str,
        base_url: str = API_URL,
        rps: float = 3.0,
        max_retries: int = 3,
        sleep: Callable[[float], object] | None = None,
        clock: Callable[[], float] = time.monotonic,
        timeout_s: float = 10,
        request_s: float = REQUEST_S,
        upload_s: float = UPLOAD_S,
        stop_write_s: float = STOP_WRITE_S,
        stop: threading.Event | None = None,
        token_env: str | None = None,
    ) -> None:
        """`token_env`: the variable `token` came from, for the words of a 401
        (`token_refused`). `stop`, once set, has no request sent and cuts the pause between
        attempts short, both with Stopped; by default the pause is its wait.
        A read already out is given up then too; a write already out is waited for
        `stop_write_s` more. `timeout_s` bounds each socket operation of a request,
        `request_s` the whole of it, `upload_s` that of one that sends a file, by the
        time as it is, not by `clock`."""
        self._token = token
        self._token_env = token_env
        self._version = version
        self._base_url = base_url.rstrip("/")
        self.interval_s = 1.0 / rps  # from one request to the next, at the least
        self._attempts = max_retries
        self._stop = stop
        if sleep is None:
            sleep = stop.wait if stop is not None else time.sleep
        self._sleep = sleep
        self._clock = clock
        self._timeout_s = timeout_s
        self._request_s = request_s
        self._upload_s = upload_s
        self._stop_write_s = stop_write_s
        # How many requests were given up and hang still (`_Exchange`).
        self._hanging = 0
        self._lock = threading.Lock()
        # The turn to write the body of a page, and the turn of every other write
        # (`WriteTurn`): a large body takes a minute, and the others do not wait for
        # it. A write that takes both takes `body_turn` first, always: two that each
        # held one and waited for the other would never end.
        self.body_turn = WriteTurn()
        self.write_turn = WriteTurn()
        # The slot: one request at a time goes through the throttle, a waiting
        # priority request first.
        self._slot = threading.Condition()
        self._slot_busy = False
        self._priority_waiting = 0
        self._calls = 0  # `calls_under_way`
        self._last_sent: float | None = None
        self._requests = 0
        self._http_429 = 0
        self._last_429_seq = 0
        # (seq, when its pause ends on `clock`) of the 429s that no later-numbered 429
        # outlasts: the last end after any mark is among them.
        # Only the latest _429_PAUSES_KEPT stay.
        self._429_until: list[tuple[int, float]] = []
        # How far ahead of Notion's the host's clock was at the last answer, whether that is
        # past `CLOCK_AHEAD_OK_S`, and whether the log has said so (`_clock_seen`).
        self._ahead_s = 0.0
        self._ahead_past = False
        self._ahead_said = False
        self.seq = 0
        # What is of one thread: the number of the last request it sent (`seq` may
        # already count one another thread sent since), how many of its requests
        # write (`writes_sent`).
        self._mine = threading.local()
        # Loopback (the fake Notion in tests) must not go through a proxy.
        host = urlsplit(self._base_url).hostname
        handlers: list[Any] = [_NoRedirect(), _HTTPHandler(), _HTTPSHandler()]
        if host in LOOPBACK:
            handlers.append(urllib.request.ProxyHandler({}))
        self._opener = urllib.request.build_opener(*handlers)

    def __repr__(self) -> str:
        return f"NotionClient(base_url={self._base_url!r}, version={self._version!r})"

    # -- reads --------------------------------------------------------------

    def query_data_source(
        self,
        ds_id: str,
        *,
        filter: dict | None,
        sorts: list[dict] | None = None,
        start_cursor: str | None = None,
    ) -> dict:
        body: dict[str, Any] = {"page_size": PAGE_SIZE}
        if sorts is not None:
            body["sorts"] = sorts
        if filter is not None:
            body["filter"] = filter
        if start_cursor is not None:
            body["start_cursor"] = start_cursor
        return self._call("POST", f"/data_sources/{quote(ds_id, safe='')}/query", body)

    def iter_query_at(
        self, ds_id: str, filter: dict | None
    ) -> Iterator[tuple[int, str, dict]]:
        """Every page of a query, each with the number of the request that brought
        it and when its answer came (`received_at`), in the order of created_time.

        Notion gives so many rows to a query and no more (`ResultLimit`): the rest is
        asked for by another, from the created_time of the last row on, and the rows
        of that time, which come again, are handed over once. A created_time is known
        to the minute. More rows in one minute than a query gives cannot be had: the
        listing goes on past that minute, and ends with NotionIncomplete. So does a
        cut one whose rows are not in order, where going on could pass some over."""
        flt = filter
        start: str | None = None  # the created_time `flt` begins at
        shared: set[str] = set()  # the rows of that time handed over already
        crowded: str | None = None
        while True:
            def send(cursor: str | None, flt: dict | None = flt) -> dict:
                return self.query_data_source(
                    ds_id, filter=flt, sorts=_BY_CREATED, start_cursor=cursor)

            first: str | None = None
            last: str | None = None
            at_last: set[str] = set()
            ordered = True
            try:
                for seq, at, page in self._listing(send):
                    created = _created(page)
                    if created is None or created < (last or start or ""):
                        ordered = False
                    elif created != last:
                        first, last, at_last = first or created, created, set()
                    at_last.add(page["id"])
                    if page["id"] not in shared:
                        yield seq, at, page
            except ResultLimit:
                if last is None or not ordered:
                    raise NotionIncomplete(
                        "cut at the result limit, its rows not in the order of created_time"
                    ) from None
            else:
                if crowded is not None:
                    raise NotionIncomplete(
                        f"more rows than one query gives were created in the minute {crowded}")
                return
            if first == last:
                crowded = crowded or last
                start, shared = db.stamp(
                    datetime.fromisoformat(last) + timedelta(minutes=1)), set()
            else:
                start, shared = last, at_last
            flt = _created_from(filter, start)

    def _listing(
        self, send: Callable[[str | None], dict]
    ) -> Iterator[tuple[int, str, dict]]:
        """Every result of a paged listing, each with the number of the request
        that brought it and when its answer came. `send(cursor)` asks for one
        page. A short listing must never pass as whole: one Notion marked incomplete
        (query and search docs, `request_status`) raises ResultLimit once it is read to
        its end, where its result limit is the reason; for any other, or for none
        named, NotionIncomplete after the results of that page."""
        cursor: str | None = None
        cut = False  # Notion marks every page of a cut listing
        while True:
            answer = send(cursor)
            seq = self._mine.seq
            at = self._mine.at
            for result in answer["results"]:
                yield seq, at, result
            status = answer.get("request_status")
            if isinstance(status, dict) and status.get("type") == "incomplete":
                reason = status.get("incomplete_reason")
                if reason != RESULT_LIMIT:
                    raise NotionIncomplete(str(reason or "no reason given"))
                cut = True
            cursor = next_cursor(answer, cursor)
            if cursor is None:
                if cut:
                    raise ResultLimit
                return

    def get_page(self, page_id: str) -> dict:
        return self._call("GET", f"/pages/{quote(page_id, safe='')}")

    def get_block(self, block_id: str) -> dict:
        """A block: its `parent` leads up the chain of a page."""
        return self._call("GET", f"/blocks/{quote(block_id, safe='')}")

    def block_children(self, block_id: str, start_cursor: str | None = None) -> dict:
        """One page of the children of a page or a block, up to `PAGE_SIZE` (retrieve block
        children): its `next_cursor` asks for the next. One level: a child's own
        children are a request of their own."""
        query: dict[str, Any] = {"page_size": PAGE_SIZE}
        if start_cursor is not None:
            query["start_cursor"] = start_cursor
        return self._call("GET", f"/blocks/{quote(block_id, safe='')}/children?" + urlencode(query))

    def list_comments(self, block_id: str, start_cursor: str | None = None) -> dict:
        """One page of the unresolved comments on a page or a block, up to `PAGE_SIZE`,
        oldest first: its `next_cursor` asks for the next."""
        query: dict[str, Any] = {"block_id": block_id, "page_size": PAGE_SIZE}
        if start_cursor is not None:
            query["start_cursor"] = start_cursor
        return self._call("GET", "/comments?" + urlencode(query))

    def list_templates(self, ds_id: str, start_cursor: str | None = None) -> dict:
        """One page of the templates of a data source, up to `PAGE_SIZE`: `templates`
        ({id, name, is_default}), `has_more`, `next_cursor`."""
        query: dict[str, Any] = {"page_size": PAGE_SIZE}
        if start_cursor is not None:
            query["start_cursor"] = start_cursor
        return self._call("GET", f"/data_sources/{quote(ds_id, safe='')}/templates?"
                          + urlencode(query))

    def get_self(self) -> dict:
        """The user the token is: for an integration, its bot."""
        return self._call("GET", "/users/me")

    def get_file_upload(self, upload_id: str) -> dict:
        """A file upload: its `status`, its `filename`, which Notion makes of the one sent, and
        its `expiry_time`, null once it is attached, and once it is `expired`."""
        return self._call("GET", f"/file_uploads/{quote(upload_id, safe='')}")

    def list_users(self, start_cursor: str | None = None) -> dict:
        """One page of the people and bots of the workspace, up to `PAGE_SIZE`; guests and
        groups are not among them. Each may come with an email: `strip_people`."""
        query: dict[str, Any] = {"page_size": PAGE_SIZE}
        if start_cursor is not None:
            query["start_cursor"] = start_cursor
        return self._call("GET", "/users?" + urlencode(query))

    # -- writes -------------------------------------------------------------

    def patch_page(self, page_id: str, body: dict) -> dict:
        """PATCH a page (patch-page): its answer is the page as it now is.

        Never sent twice on its own: 5xx, 529, a network error or an answer that
        is not JSON raise WriteUncertain at once. After a 429 it waits and goes
        again under a look declared (`before_repeat`); with none it raises
        RateLimited at once."""
        return self._call("PATCH", f"/pages/{quote(page_id, safe='')}", body, write=True)

    def move_page(self, page_id: str, body: dict) -> dict:
        """POST a page's move (move-page): `{parent, missing_properties?}`; the
        answer may be the partial page, its id alone. Never sent twice on its own,
        as `patch_page`."""
        return self._call("POST", f"/pages/{quote(page_id, safe='')}/move", body, write=True)

    def append_block_children(self, block_id: str, body: dict) -> dict:
        """PATCH the children of a page or a block: `{children, position}`;
        the answer lists the new blocks of the first level. Never sent twice on
        its own: a second append is a second copy."""
        return self._call("PATCH", f"/blocks/{quote(block_id, safe='')}/children", body, write=True)

    def update_block(self, block_id: str, body: dict) -> dict:
        """PATCH a block (update-a-block): `{<its type>: {...}}`, its own
        content, or `{"in_trash": false}`; the answer is the block. Never sent
        twice on its own, as `patch_page`."""
        return self._call("PATCH", f"/blocks/{quote(block_id, safe='')}", body, write=True)

    def delete_block(self, block_id: str) -> dict:
        """DELETE a block: to the trash, its children with it; the
        answer is the block. Never sent twice on its own."""
        return self._call("DELETE", f"/blocks/{quote(block_id, safe='')}", None, write=True)

    def create_comment(self, body: dict) -> dict:
        """POST a comment: on a page by `parent.page_id`, or a reply by
        `discussion_id`; the answer is the comment. Never sent twice on its own:
        a second POST is a second comment."""
        return self._call("POST", "/comments", body, write=True)

    def create_page(self, body: dict) -> dict:
        """POST a page (post-page): its answer is the new page. Never sent
        twice on its own, as `patch_page`: a second POST is a second page."""
        return self._call("POST", "/pages", body, write=True)

    def create_file_upload(self, name: str) -> dict:
        """POST a file upload, of one file sent whole: the answer has its `id` and the
        `content_type` Notion takes from the extension of the name. Never sent twice on
        its own."""
        return self._call("POST", "/file_uploads", {"filename": name}, write=True)

    def send_file_upload(self, upload_id: str, name: str, content_type: str, data: bytes) -> dict:
        """POST the bytes of a file to the upload created for it; the answer is the
        upload. It may take `upload_s` as long as its bytes move. Never sent twice on its
        own."""
        return self._call("POST", f"/file_uploads/{quote(upload_id, safe='')}/send",
                          _file_form(name, content_type, data), write=True)

    def patch_data_source(self, ds_id: str, body: dict) -> dict:
        """PATCH a data source: schema, title, icon, trash. Never sent
        twice on its own, as `patch_page`."""
        return self._call("PATCH", f"/data_sources/{quote(ds_id, safe='')}", body, write=True)

    def get_database(self, db_id: str) -> dict:
        return self._call("GET", f"/databases/{quote(db_id, safe='')}")

    def patch_database(self, db_id: str, body: dict) -> dict:
        """PATCH a database. Never sent twice on its own."""
        return self._call("PATCH", f"/databases/{quote(db_id, safe='')}", body, write=True)

    def create_database(self, body: dict) -> dict:
        """POST a database with its first data source and view. Never sent
        twice on its own: a second POST is a second database."""
        return self._call("POST", "/databases", body, write=True)

    def list_views(self, ds_id: str) -> list[str]:
        """The ids of every view of a data source, linked ones too."""
        ids: list[str] = []
        cursor: str | None = None
        while True:
            query = {"data_source_id": ds_id, "page_size": PAGE_SIZE}
            if cursor is not None:
                query["start_cursor"] = cursor
            answer = self._call("GET", "/views?" + urlencode(query))
            ids.extend(item["id"] for item in answer.get("results") or [])
            cursor = next_cursor(answer, cursor)
            if cursor is None:
                return ids

    def get_view(self, view_id: str) -> dict:
        return self._call("GET", f"/views/{quote(view_id, safe='')}")

    def create_view(self, body: dict) -> dict:
        """POST a view. Never sent twice on its own: a second POST is a
        second view."""
        return self._call("POST", "/views", body, write=True)

    def patch_view(self, view_id: str, body: dict) -> dict:
        """PATCH a view. Never sent twice on its own."""
        return self._call("PATCH", f"/views/{quote(view_id, safe='')}", body, write=True)

    def delete_view(self, view_id: str) -> dict:
        """DELETE a view. Never sent twice on its own."""
        return self._call("DELETE", f"/views/{quote(view_id, safe='')}", None, write=True)

    @contextmanager
    def priority(self) -> Iterator[None]:
        """Requests this thread sends inside take the next free slot before any
        request sent without it (a waiting write goes before the sync). A call through
        the daemon is inside from its start to its answer: `calls_under_way` counts it."""
        before = getattr(self._mine, "priority", False)
        self._mine.priority = True
        with self._lock:
            self._calls += 1
        try:
            yield
        finally:
            with self._lock:
                self._calls -= 1
            self._mine.priority = before

    def calls_under_way(self) -> int:
        """How many `priority()` are open now, in any thread."""
        with self._lock:
            return self._calls

    @contextmanager
    def raising_429(self, repeat_s: float | None = None) -> Iterator[None]:
        """A request this thread sends inside is not sent again after a 429 or 529:
        RateLimited at the first, for a caller that waits itself
        (`wait_left_since`). A 5xx and a network error are retried as ever; with
        `repeat_s`, only while the repeat would begin within so many seconds of the entry,
        else NotionUnavailable. The time of one outside holds inside too."""
        before = getattr(self._mine, "raising_429", False)
        self._mine.raising_429 = True
        try:
            with self.repeating_within(math.inf if repeat_s is None else repeat_s):
                yield
        finally:
            self._mine.raising_429 = before

    @contextmanager
    def repeating_within(self, seconds: float) -> Iterator[None]:
        """A request this thread sends inside is sent again, whatever for, only while the
        repeat would begin within so many seconds of the entry: a pause that ends past them
        is not waited out, RateLimited or NotionUnavailable is raised at once. The time of
        one outside holds inside too."""
        until = getattr(self._mine, "repeat_until", math.inf)
        self._mine.repeat_until = min(until, self._clock() + seconds)
        try:
            yield
        finally:
            self._mine.repeat_until = until

    @contextmanager
    def answered_by(self, deadline: Deadline) -> Iterator[None]:
        """What this thread sends inside is held to the `deadline` of its call, until the first
        write of it lands or its answer is lost: that one is not left half way. Till then a
        pause that ends too late is not waited out, of a read too, RateLimited or
        NotionUnavailable raised at once, and a write is not sent too late, looked at right
        before it goes, past every look (`before_repeat`), and before the look that a pause
        made due: NotionUnavailable, `NOT_SENT`."""
        before = self.deadline()
        self._mine.deadline = deadline
        try:
            yield
        finally:
            self._mine.deadline = before

    def deadline(self) -> Deadline | None:
        """The deadline of the call this thread carries out, while nothing of it was
        written (`answered_by`)."""
        return getattr(self._mine, "deadline", None)

    def _too_late(self, pause_s: float = 0.0, *, look: bool = False) -> bool:
        deadline = self.deadline()
        return deadline is not None and deadline.too_late(self, pause_s, look)

    @contextmanager
    def before_repeat(self, look: Callable[[], object], *, also: bool = False,
                      since: int | None = None,
                      last: Callable[[], object] | None = None) -> Iterator[None]:
        """`look` is called before each time a write this thread sends inside is sent
        again after a 429, the pause waited out: what it raises stops the write. Outside
        any such context a write is not sent again: RateLimited at its first 429. An
        inner context's look takes the place of the outer's; with `also` it is taken
        after the outer's, which must be declared (RuntimeError). A read takes none, so
        `look` may read.

        `since`: the count of `pauses` before what `look` looks at was first read. With
        it the look holds for the moment after it only where no pause came inside: else
        it is taken anew, whole, `LOOKS_MAX` times in all, then NotionUnavailable; and
        a write sent inside the first time waits for it too, where one is due
        (`look_if_paused`).

        `last`: taken after every look, and with none due, before the first write inside, and
        before that one is sent again: the last thing read before anything is written
        (`look_last`). Once a write inside landed, or may have, it is taken no more. An inner
        context that takes the place of the outer's look has its own, or none."""
        before = getattr(self._mine, "look", None)
        looked_at = getattr(self._mine, "looked_at", None)
        before_last = getattr(self._mine, "last", None)
        if not also:
            self._mine.looked_at = since
            self._mine.last = last
        if also:
            if before is None:
                raise RuntimeError("a look is declared to follow another, with none declared")
            outer = before

            def both() -> None:
                outer()
                look()

            self._mine.look = both
        else:
            self._mine.look = look
        try:
            yield
        finally:
            self._mine.look = before
            if not also:
                self._mine.looked_at = looked_at
                self._mine.last = before_last

    @contextmanager
    def placed(self, place: Callable[[], object]) -> Iterator[None]:
        """`place` is the look at where the page of the call is and at the rights there, which
        this thread takes inside before it says what became of that page (`look_at_place`)."""
        before = getattr(self._mine, "place", None)
        self._mine.place = place
        try:
            yield
        finally:
            self._mine.place = before

    def look_at_place(self) -> None:
        """Take the look `placed` declared: what it raises is the caller's. With none declared
        nothing is asked: a read of level read goes by no rights, nor does the sync."""
        place = getattr(self._mine, "place", None)
        if place is not None:
            place()

    @contextmanager
    def telling(self, going: Callable[[], object], nothing_done: Callable[[], object]
                ) -> Iterator[None]:
        """Each request that writes and that this thread sends inside is told of, one sent
        again too: `going` right before it goes, past every look, and `nothing_done` as soon
        as it is known to have done nothing: Notion refused it, a 429 before its pause is
        waited out, or it never went. Once Notion took one, or its answer was lost,
        `nothing_done` is told no more, however those after it end. An inner context tells of
        its own requests alone, in place of the outer's."""
        before = getattr(self._mine, "told", None)
        self._mine.told = _Told(going, nothing_done)
        try:
            yield
        finally:
            self._mine.told = before

    @contextmanager
    def _told_of(self) -> Iterator[None]:
        """One request that writes, sent inside, as `telling` tells of it."""
        told = getattr(self._mine, "told", None)
        if told is None:
            yield
            return
        told.going()
        sent = self.writes_sent()
        try:
            yield
        except BaseException as exc:
            # A write is a `_Retry` after a 429 alone (`_send`).
            if not isinstance(exc, (_Retry, NotionHTTPError)) and self.writes_sent() != sent:
                told.may_have_landed = True
            elif not told.may_have_landed:
                told.nothing_done()
            raise
        told.may_have_landed = True

    def look_before_repeat(self) -> None:
        """Take the look this thread declared (`before_repeat`), for a caller that
        sends a write again itself: what it raises is the caller's. RuntimeError
        with none declared."""
        look = getattr(self._mine, "look", None)
        if look is None:
            raise RuntimeError("a write is sent again with no look declared before it")
        if self._mine.looked_at is None:
            with self._anew(self.pauses()):
                look()
            return
        since = self._mine.looked_at
        for _look in range(LOOKS_MAX):
            pauses = self.pauses()
            with self._anew(since):
                look()
                self._take_last()
            if self.pauses() == pauses:
                self._mine.looked_at = pauses
                return
            since = pauses
        raise NotionUnavailable(f"each of {LOOKS_MAX} looks at what is to be written waited "
                                "for it")

    def look_if_paused(self) -> None:
        """Take the look declared with `since` where this thread paused since it was last
        taken whole, or since `since`. Every write sent the first time takes it
        (`_call`); a caller that must know whether a request went takes it sooner.
        RuntimeError with none declared so."""
        if self.looked_at() is None:
            raise RuntimeError("no look is declared with the pauses before it")
        if self.pauses() != self.looked_at():
            self.look_before_repeat()

    def look_last(self) -> None:
        """`look_if_paused`, and the `last` look declared after it, where nothing inside was
        written yet: right before the first write, which takes it itself (`_call`), or by a
        caller that must know whether a request went. A pause inside it, or what it found
        (`look_due`), makes the whole look due."""
        self.look_if_paused()
        self._take_last()
        self.look_if_paused()

    def last_due(self) -> bool:
        """Whether a write sent now has the `last` look declared before it (`look_last`)."""
        return getattr(self._mine, "last", None) is not None

    def _take_last(self) -> None:
        last = getattr(self._mine, "last", None)
        if last is not None:
            last()

    def looked_at(self) -> int | None:
        """The count of `pauses` the look this thread declared holds from: `since`, or
        the last one taken whole; None with none declared so. The `since` of a look
        that takes its place."""
        return getattr(self._mine, "looked_at", None)

    def pauses(self) -> int:
        """How many times this thread has waited to send a request again, a read or a
        write, whatever the reason, or for the answer to a write in vain (WriteUncertain),
        whatever the write is found to have done: what it read before such a wait may have
        changed meanwhile. Counted before the look that follows the wait. Reads that take as
        long as a wait are counted as one by their caller (`look_due`)."""
        return getattr(self._mine, "pauses", 0)

    def look_due(self) -> None:
        """What this thread read so far is looked at again before a write goes, as after a
        pause (`look_if_paused`): said by a caller whose reads since, with no pause among them,
        took long enough for it to change."""
        self._mine.pauses = self._mine.due_at = self.pauses() + 1

    def lost_s(self) -> float:
        """How many seconds of this thread, never zeroed, went on requests it sent again:
        each try with no use, from its sending, and the wait after it (`pauses`). A wait
        is of the thread whose request it follows: the requests of the others go on
        meanwhile."""
        return getattr(self._mine, "lost_s", 0.0)

    def anew_s(self) -> float:
        """How many seconds of this thread, never zeroed, went on looks taken anew for a wait
        alone, one under way too: what a call that waits for nothing does without. Not the time
        in them that is of `lost_s`, nor a look its caller declared due (`look_due`), which
        each call takes."""
        done: float = getattr(self._mine, "anew_s", 0.0)
        began: tuple[float, float] | None = getattr(self._mine, "anew_from", None)
        if began is None:
            return done
        return done + self._clock() - began[0] - (self.lost_s() - began[1])

    @contextmanager
    def _anew(self, since: int) -> Iterator[None]:
        """The look taken inside is of `anew_s`, unless one was declared due (`look_due`) since
        the count `since` of the `pauses`."""
        if getattr(self._mine, "due_at", 0) > since:
            yield
            return
        self._mine.anew_from = self._clock(), self.lost_s()
        try:
            yield
        finally:
            self._mine.anew_s = self.anew_s()
            self._mine.anew_from = None

    def asked(self) -> int:
        """How many requests this thread has made, never zeroed: each once, however many
        times it was sent."""
        return getattr(self._mine, "asked", 0)

    def received_at(self) -> str | None:
        """When the answer to this thread's last request came, in the database's
        time format; None before any."""
        return getattr(self._mine, "at", None)

    def last_answer(self) -> Answer | None:
        """The Date and round trip of the answer to this thread's last request
        that Notion answered with success; None before any."""
        return getattr(self._mine, "answer", None)

    def clock_ahead_s(self) -> float:
        """How many seconds the host's clock is ahead of Notion's, by the Date of the last
        answer to any thread: a time of the host's is so much later than Notion would
        have it. Below 0 where the clock is behind; 0 before any answer, and where the last
        one told no time."""
        with self._lock:
            return self._ahead_s

    def _clock_seen(self, answer: Answer, received_at: str) -> None:
        """Keep how far ahead the host's clock is by an answer that came at `received_at`.
        Past `CLOCK_AHEAD_OK_S` the log says so, once until it is within half of that
        again: about the limit itself it would be said at every other answer. It takes two
        answers in a row: one alone may be from before the host slept, or long on its way."""
        said = answer.moment()
        ahead = 0.0 if said is None else (
            datetime.fromisoformat(received_at) - said).total_seconds()
        with self._lock:
            self._ahead_s = ahead
            past = ahead > CLOCK_AHEAD_OK_S
            new = past and self._ahead_past and not self._ahead_said
            if said is not None:
                self._ahead_past = past
            if new or (said is not None and ahead <= CLOCK_AHEAD_OK_S / 2):
                self._ahead_said = new
        if new:
            log.warning("the clock of this host is %.0f s ahead of the time Notion gave in its "
                        "answer: the sync asks for edits from that much earlier; set the clock",
                        ahead)

    def get_property_item(
        self, page_id: str, property_id: str, start_cursor: str | None = None
    ) -> dict:
        # Ids come back from the API already percent-encoded ("%3AUPp"); '%' stays.
        path = f"/pages/{quote(page_id, safe='')}/properties/{quote(property_id, safe='%')}"
        if start_cursor is not None:
            path += "?" + urlencode({"start_cursor": start_cursor})
        return self._call("GET", path)

    def get_data_source(self, ds_id: str) -> dict:
        return self._call("GET", f"/data_sources/{quote(ds_id, safe='')}")

    def _search(self, body: dict) -> Iterator[tuple[int, str, dict]]:
        def send(cursor: str | None) -> dict:
            page = {**body, "page_size": PAGE_SIZE}
            if cursor is not None:
                page["start_cursor"] = cursor
            return self._call("POST", "/search", page)

        return self._listing(send)

    def search_data_sources(self) -> list[dict]:
        """Every data source search finds. A cut answer raises
        NotionIncomplete: discovery never takes part of the list for all of it."""
        return [
            found
            for _seq, _at, found in self._search(
                {"filter": {"value": "data_source", "property": "object"}}
            )
        ]

    def iter_search_pages(
        self, *, oldest_first: bool = False
    ) -> Iterator[tuple[int, str, dict]]:
        """Every page search finds, last edited first, or last edited last, each with
        the number of the request that brought it and when its answer came; pages of
        data sources among them. One cut at the result limit raises ResultLimit after
        the last page it gives: a search the other way begins at the other end
        (`_listing` for the rest)."""
        yield from self._search(
            {
                "filter": {"value": "page", "property": "object"},
                "sort": {
                    "timestamp": "last_edited_time",
                    "direction": "ascending" if oldest_first else "descending",
                },
            }
        )

    # -- counters -----------------------------------------------------------

    def stats(self) -> RequestStats:
        with self._lock:
            return RequestStats(self._requests, self._http_429)

    def writes_sent(self) -> int:
        """How many requests that write have gone out from this thread, never zeroed:
        counted once past the last point where one can still stop unsent, as its sending
        begins; one given up before its first byte is not counted. The same count before
        and after a call says that the call wrote nothing, whatever a write in another
        thread sent meanwhile."""
        return getattr(self._mine, "writes_sent", 0)

    def saw_429_since(self, mark: int) -> bool:
        """Whether a 429 came back on any request numbered after `mark`."""
        return self._last_429_seq > mark

    def wait_left_since(self, mark: int) -> float:
        """How many seconds are left of the pauses the 429s and 529s numbered after
        `mark` asked for (the back-off step where one named none); 0 if there was none,
        or this client has waited them out before its repeats.

        Of the 429s since a mark more than _429_PAUSES_KEPT back, each pause ending
        before the one that came earlier, the oldest are forgotten: the answer is of
        those kept."""
        with self._lock:
            until = max((end for seq, end in self._429_until if seq > mark), default=None)
        return 0.0 if until is None else max(0.0, until - self._clock())

    # -- transport ----------------------------------------------------------

    def _call(
        self, method: str, path: str, body: dict | _Form | None = None, *, write: bool = False
    ) -> dict:
        """The answer to a request, sent again as the module says: a write only after
        a 429, and only with a look declared (`before_repeat`), taken before each
        repeat, so no write goes again without a look at what it writes to. One declared
        with `since` is taken before the first request too, where it is due, and its `last`
        right before the first that writes."""
        attempts = self._attempts
        if write and getattr(self._mine, "look", None) is None:
            attempts = min(attempts, 1)
        if write and self.looked_at() is not None:
            if self.pauses() != self.looked_at() and self._too_late(look=True):
                raise NotionUnavailable(NOT_SENT + TOO_LATE)
            self.look_last()
        self._mine.asked = self.asked() + 1
        for attempt in range(attempts):
            self._mine.sent = None
            if write and self._too_late():
                raise NotionUnavailable(NOT_SENT + TOO_LATE)
            try:
                with self._told_of() if write else nullcontext():
                    answer = self._send(method, path, body, attempt, write)
                if write:
                    self._mine.last = self._mine.deadline = None
                return answer
            except WriteUncertain:
                self._mine.last = self._mine.deadline = None
                self._mine.pauses = self.pauses() + 1
                raise
            except _Retry as retry:
                if self._too_late(retry.pause_s, look=write):
                    if retry.limited:
                        raise RateLimited(retry.pause_s, TOO_LATE) from None
                    raise NotionUnavailable(f"{retry.reason}; {TOO_LATE}", retry.reached,
                                            retry.status) from None
                if attempt + 1 == attempts or (
                    retry.limited and getattr(self._mine, "raising_429", False)
                ) or self._clock() + retry.pause_s >= getattr(
                    self._mine, "repeat_until", math.inf
                ):
                    if retry.limited:
                        raise RateLimited(retry.pause_s) from None
                    raise NotionUnavailable(retry.reason, retry.reached, retry.status) from None
                self._sleep(retry.pause_s)
                self._mine.pauses = self.pauses() + 1
                # A try that never went lost only the wait after it.
                sent = self._mine.sent
                self._mine.lost_s = self.lost_s() + (
                    retry.pause_s if sent is None else self._clock() - sent)
                if write:
                    self.look_before_repeat()
        raise AssertionError("unreachable: max_retries is at least 1")

    def _check_stop(self) -> None:
        if self._stop is not None and self._stop.is_set():
            raise Stopped()

    def _throttle(self) -> None:
        """Wait until the previous request is at least one interval behind."""
        if self._last_sent is not None:
            wait = self._last_sent + self.interval_s - self._clock()
            if wait > 0:
                self._sleep(wait)
        self._last_sent = self._clock()

    @contextmanager
    def _turn(self) -> Iterator[None]:
        """Hold the slot: wait while another request holds it, or while a priority
        request waits for it and this one is not one."""
        priority = getattr(self._mine, "priority", False)
        with self._slot:
            if priority:
                self._priority_waiting += 1
            try:
                while self._slot_busy or (not priority and self._priority_waiting):
                    self._slot.wait()
                self._slot_busy = True
            finally:
                if priority:
                    self._priority_waiting -= 1
        try:
            yield
        finally:
            with self._slot:
                self._slot_busy = False
                self._slot.notify_all()

    def _send(
        self, method: str, path: str, body: dict | _Form | None, attempt: int,
        write: bool = False,
    ) -> dict:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Notion-Version": self._version,
            "Content-Type": "application/json",
        }
        data: Any = None
        if isinstance(body, _Form):
            data = body.pieces
            headers["Content-Type"] = body.content_type
            headers["Content-Length"] = str(body.length)  # else it would go chunked
        elif body is not None:
            data = wire(body)
        request = _Request(self._base_url + path, data=data, method=method, headers=headers)
        request.limit_s = self._request_s
        if isinstance(body, _Form):
            request.limit_s, request.send_buffer = self._upload_s, _SEND_BUFFER
        with self._turn():
            self._throttle()
            # After the wait: with the stop event's wait it ends at once on a stop.
            self._check_stop()
            with self._lock:
                if self._hanging >= HANGING_MAX:
                    reason = f"{self._hanging} requests are still hanging"
                    if write:
                        raise NotionUnavailable(NOT_SENT + reason)
                    raise _Retry(reason, _backoff(attempt), reached=False)
                self.seq += 1
                self._requests += 1
                seq = self.seq
            if write:
                self._mine.writes_sent = self.writes_sent() + 1
        self._mine.seq = seq
        sent = self._mine.sent = self._clock()
        try:
            reply = self._exchanged(request, write, attempt)
        except (urllib.error.URLError, HTTPException, OSError) as err:
            reason = f"network error ({_network_cause(err)})"
            if write and not request.exchange.sent:
                # Refused, no name, no TLS: not one byte of the request went.
                raise self._not_sent(reason) from None
            if write:
                raise WriteUncertain(reason) from None
            # A connection not made in time comes as a URLError; a bare timeout is of
            # an answer waited for.
            raise _Retry(reason, _backoff(attempt),
                         reached=isinstance(err, TimeoutError)) from None
        except ValueError:
            raise _no_json(write, attempt) from None
        self._mine.at = db.utc_now()
        status = reply.status
        if status < 300:
            told = self._mine.answer = Answer(reply.headers.get("Date"), self._clock() - sent)
            self._clock_seen(told, self._mine.at)
            try:
                answer = _parsed(reply.payload or b"")
            except ValueError:
                raise _no_json(write, attempt) from None
            if not isinstance(answer, dict):
                raise _no_json(write, attempt)
            return answer
        code, message = _error_words(reply.payload) if status < 500 else (None, None)
        if status == 429 and code == "public_api_request_blocked":
            # Not load but a block: waiting does not help, and it is no reason
            # for the sync to slow down, so it is not counted as a 429.
            raise NotionHTTPError(status, code, message)
        if write and (status >= 500 or (status == 409 and code == "conflict_error")):
            # 529 too: that it did not apply the write, nothing says.
            # 409 conflict_error: "potentially due to a data collision".
            raise WriteUncertain(f"HTTP {status}", status)
        if status in (429, 529):  # 529 service_overload is rate limiting too
            pause = _retry_after(reply.headers.get("Retry-After"), attempt)
            until = self._clock() + pause
            with self._lock:
                self._http_429 += 1
                self._last_429_seq = seq
                # Answers of parallel requests may come back out of order.
                while (
                    self._429_until
                    and self._429_until[-1][0] < seq
                    and self._429_until[-1][1] <= until
                ):
                    self._429_until.pop()
                self._429_until.append((seq, until))
                del self._429_until[:-_429_PAUSES_KEPT]
            raise _Retry("rate limited", pause, limited=True)
        if status >= 500:
            raise _Retry(f"HTTP {status}", _backoff(attempt), status=status)
        advice = None
        if status == UNAUTHORIZED:
            advice = token_refused(self._token_env)
        elif status in GONE and "/data_sources/" in request.full_url:
            advice = SOURCE_NOT_FOUND
        raise NotionHTTPError(status, code, message, advice)

    def _exchanged(self, request: _Request, write: bool, attempt: int) -> _Reply:
        """The answer to a request, within its `limit_s` and as the stop lets it."""
        exchange = request.exchange = _Exchange(self._left)
        limit = time.monotonic() + request.limit_s
        try:
            exchange.start(lambda: self._carried_out(request))
        except RuntimeError as err:  # the system gives no thread
            if write:
                raise self._not_sent(str(err)) from None
            raise _Retry(str(err), _backoff(attempt), reached=False) from None
        stopped: float | None = None
        until = limit
        while not exchange.ended(min(_STOP_LOOK_S, until - time.monotonic())):
            now = time.monotonic()
            if stopped is None and self._stop is not None and self._stop.is_set():
                stopped = now
            if stopped is not None:
                # Asked each time: a write may go just after the stop. An answer on its
                # way right now is still taken.
                more = self._stop_write_s if write and exchange.sent else _STOP_LOOK_S
                until = min(limit, stopped + more)
            if now < until or not exchange.give_up():
                continue
            sent = exchange.sent
            if write and not sent:
                not_sent = self._not_sent(f"no connection in {request.limit_s:g} s")
                raise Stopped() if stopped is not None else not_sent
            if stopped is not None and not write:
                raise Stopped()
            waited = f"no whole answer in {request.limit_s:g} s"
            if not write:
                raise _Retry(f"network error ({waited})", _backoff(attempt), reached=sent)
            if until < limit:
                waited = f"no whole answer in {self._stop_write_s:g} s after the stop"
            raise WriteUncertain(f"network error ({waited})")
        return exchange.result()

    def _not_sent(self, reason: str) -> NotionUnavailable:
        """The error of a write no byte of which went, no longer counted as sent."""
        self._mine.writes_sent = self.writes_sent() - 1
        return NotionUnavailable(NOT_SENT + reason)

    def _carried_out(self, request: _Request) -> _Reply:
        """The request sent and its answer read whole, an error's too. In a thread of its
        own: what it answers is all it leaves."""
        try:
            with self._opener.open(request, timeout=self._timeout_s) as response:
                return _Reply(200, response.headers, response.read())
        except urllib.error.HTTPError as err:
            # Its connection is closed here, not when the error is collected: an
            # error kept in a cycle (a traceback) would hold the socket till then.
            with err:
                payload: bytes | None = None
                if err.code < 500:  # the words of the others are not asked for
                    with suppress(ValueError, OSError, HTTPException):
                        payload = err.read()
                return _Reply(err.code, err.headers, payload)

    def _left(self, change: int) -> None:
        with self._lock:
            self._hanging += change


def _error_words(payload: bytes | None) -> tuple[str | None, str | None]:
    """`code` and `message` of an error answer; None for what is not there."""
    try:
        body = _parsed(payload or b"")
    except ValueError:
        return None, None
    if not isinstance(body, dict):
        return None, None
    code, message = body.get("code"), body.get("message")
    return (
        code if isinstance(code, str) else None,
        message if isinstance(message, str) else None,
    )
