"""The daemon's write socket.

A unix stream socket at `[write].socket`, mode 0660 set explicitly (the
daemon's umask would leave the group no write). One connection is one call:
a JSON line in, a JSON line out. The bytes of a file are no JSON: the call that sends one
describes it in its line, is told to go on (`write_protocol.GO`), and sends them then
(`_Handler._received`). Each call is taken in a thread of its own,
beside the sync loop, at once: a read of Notion live takes seconds, and a call
left in the listen queue while it ran would be turned away once the queue is
full. No more than `CALLS_MAX` are carried out at once: one past them is refused `busy`.
The service behind the socket decides and writes, and keeps its writes
in their turns itself (`NotionClient.body_turn`, `NotionClient.write_turn`).

Who connected is the kernel's word, asked of each connection before its line
is read (`kernel_peer`): the uid goes to the service beside the request, and
no field of the request can stand for it. A system that cannot tell takes no
writes: the server refuses to start.
"""

from __future__ import annotations

import io
import json
import logging
import os
import socket
import socketserver
import stat
import struct
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from trove.errors import ConfigInvalid, SocketNotTaken
from trove.sync import db_lock
from trove.write_base import Refused, refusal
from trove.write_protocol import GO, MAX_REQUEST, json_line, request_line

log = logging.getLogger("trove.sync.write")

# How long a connection may take to send its line, all of it.
READ_TIMEOUT_S = 10.0
# How long all the bytes of a file may take to come, once asked for: the next file waits.
RECEIVE_S = 20.0
# The most of them taken at a time.
_CHUNK = 1 << 20
# The most calls carried out at once, each a thread and a file descriptor. One that writes
# takes several requests to Notion, which go one at a time: of so many waiting for their
# turn the last would be refused `busy` anyway (`writes.WRITE_WAIT_S`). And the daemon stays
# far from the 256 descriptors launchd lets a process open, past which it could open neither
# its database nor a connection to Notion.
CALLS_MAX = 64
_TAKEN = "another process takes writes on it; give each sync a socket of its own"
_STOPPING = "the daemon is stopping; nothing was written"
# The name of the thread a call is carried out in.
CALL_THREAD = "trove-sync-call"

# The uid of the account on the other end of a connection; None when the
# kernel did not say.
Peer = Callable[[socket.socket], int | None]
# Asks the caller for the bytes of the file it described, this many, and gives them.
Receive = Callable[[int], bytes]

# macOS: `struct xucred` at level 0 (SOL_LOCAL, which `socket` does not name).
_SOL_LOCAL = 0
_XUCRED_VERSION = 0
_XUCRED = struct.Struct("IIh16I")  # cr_version, cr_uid, cr_ngroups, cr_groups
_XUCRED_HEAD = struct.Struct("II")  # cr_version, cr_uid
# Linux: `struct ucred` at SOL_SOCKET. Another system may name the option and
# lay its answer out otherwise (OpenBSD: uid first), so only these are read.
_UCRED = struct.Struct("=iII")  # pid, uid, gid
_UCRED_PLATFORMS = ("linux", "android")


def kernel_peer(socket_path: Path) -> Peer:
    """How this system tells who connected to a unix socket; ConfigInvalid
    where it cannot, since writes nobody can be named for are none to take."""
    if hasattr(socket, "LOCAL_PEERCRED"):
        option = socket.LOCAL_PEERCRED

        def xucred(conn: socket.socket) -> int | None:
            try:
                raw = conn.getsockopt(_SOL_LOCAL, option, _XUCRED.size)
            except OSError as exc:
                log.warning("the kernel did not say who connected: %s", exc)
                return None
            if len(raw) < _XUCRED_HEAD.size:
                log.warning("the kernel told who connected in %d bytes", len(raw))
                return None
            version, uid = _XUCRED_HEAD.unpack_from(raw)
            if version != _XUCRED_VERSION:
                log.warning("the kernel told who connected in xucred version %d", version)
                return None
            return uid

        return xucred
    if sys.platform in _UCRED_PLATFORMS and hasattr(socket, "SO_PEERCRED"):
        option = socket.SO_PEERCRED

        def ucred(conn: socket.socket) -> int | None:
            try:
                raw = conn.getsockopt(socket.SOL_SOCKET, option, _UCRED.size)
            except OSError as exc:
                log.warning("the kernel did not say who connected: %s", exc)
                return None
            if len(raw) < _UCRED.size:
                log.warning("the kernel told who connected in %d bytes", len(raw))
                return None
            return _UCRED.unpack(raw)[1]

        return ucred
    raise ConfigInvalid(
        str(socket_path),
        "the write socket is set, but this system cannot tell which account connected "
        "to it (neither LOCAL_PEERCRED, as on macOS, nor SO_PEERCRED as Linux "
        "answers it): it takes no writes; "
        "without [write] the sync runs alone",
    )


def no_file(_size: int) -> bytes:
    """The `Receive` of a call that came with no connection to take a file by."""
    raise Refused("invalid_value", "the call has no connection to send a file by")


class _Handler(socketserver.StreamRequestHandler):
    timeout = READ_TIMEOUT_S
    rfile: io.BufferedReader  # as `rbufsize` has it made: `peek` is of no other

    def handle(self) -> None:
        server: _Server = self.server  # type: ignore[assignment]
        # Asked before the line is read: nothing the caller sends comes first.
        peer_uid = server.peer(self.request)
        try:
            line = self._line()
        except Refused as exc:
            answer = refusal(exc.code, exc.message)
        else:
            answer = server.answer(line, peer_uid, self._received)
        try:
            self.wfile.write(json_line(answer))
        except OSError:
            # The caller went away: the write stands in the journal either way.
            log.warning("the caller left before its answer")

    def _line(self) -> bytes:
        """The line of the call, no more than a byte past `MAX_REQUEST`; what came of it
        where the caller ended it so. Refused where it does not come within
        `READ_TIMEOUT_S`, or the server closes meanwhile (`_Server.stop_receiving`)."""
        server: _Server = self.server  # type: ignore[assignment]
        line = bytearray()
        until = time.monotonic() + READ_TIMEOUT_S
        try:
            with self._waiting():
                while len(line) <= MAX_REQUEST and not line.endswith(b"\n"):
                    came = self._before(until).peek()
                    if not came:
                        if server.stopping:
                            raise ConnectionError
                        break
                    end = came.find(b"\n") + 1 or len(came)
                    line += self.rfile.read(min(end, MAX_REQUEST + 1 - len(line)))
        except OSError as exc:
            if server.stopping:
                raise Refused("sync_down", _STOPPING) from None
            why = (f"in {READ_TIMEOUT_S:g} s" if isinstance(exc, TimeoutError)
                   else "before the connection was closed")
            raise Refused("invalid_value", f"the line of the request did not come {why}; "
                          "nothing was written") from None
        return bytes(line)

    @contextmanager
    def _waiting(self) -> Iterator[None]:
        """What the caller sends is waited for: `_Server.stop_receiving` ends the wait."""
        server: _Server = self.server  # type: ignore[assignment]
        server.receiving.add(self.connection)
        try:
            yield
        finally:
            server.receiving.discard(self.connection)
            self.connection.settimeout(self.timeout)

    def _before(self, until: float) -> io.BufferedReader:
        """The connection to read once from, no longer than `until`; ConnectionError where
        the server closes. A timeout of the connection is of one read: a slow sender
        passes each."""
        server: _Server = self.server  # type: ignore[assignment]
        if server.stopping:
            raise ConnectionError
        left = until - time.monotonic()
        if left <= 0:
            raise TimeoutError
        self.connection.settimeout(left)
        return self.rfile

    def _received(self, size: int) -> bytes:
        """The `size` bytes the caller sends once told to; what it sends past them is not
        read. Refused where they do not all come, or not within `RECEIVE_S`, or the server
        closes meanwhile (`_Server.stop_receiving`)."""
        server: _Server = self.server  # type: ignore[assignment]
        data = bytearray()
        until = time.monotonic() + RECEIVE_S
        try:
            with self._waiting():
                self.wfile.write(json_line(GO))
                while len(data) < size:
                    chunk = self._before(until).read1(min(size - len(data), _CHUNK))
                    if not chunk:
                        raise ConnectionError
                    data += chunk
            if server.stopping:
                raise ConnectionError
        except OSError as exc:
            if server.stopping:
                raise Refused("sync_down", _STOPPING) from None
            why = (f"came in {RECEIVE_S:g} s" if isinstance(exc, TimeoutError)
                   else "came before the connection was closed")
            raise Refused("invalid_value", f"{len(data)} of {size} bytes of the file {why}; "
                          "nothing was written: call again") from None
        return bytes(data)


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    # Connections that come at once wait here until their thread takes them.
    request_queue_size = 64

    def __init__(self, path: str, handle: Callable[[dict, int | None, Receive], dict],
                 peer: Peer) -> None:
        self._handle = handle
        self.peer = peer
        self.stopping = False
        # The connections a line or a file is waited for by.
        self.receiving: set[socket.socket] = set()
        # The threads of the calls, those that ended left out as another starts.
        self._started: list[threading.Thread] = []
        self._calls = 0  # those under way, under `_counted`
        self._full = False  # whether the last connection was one too many
        self._counted = threading.Lock()
        super().__init__(path, _Handler)

    def stop_receiving(self) -> None:
        """Have the calls that wait for their line or for the bytes of a file end, and none
        wait after them: `close` waits for the calls, and a caller may send nothing."""
        self.stopping = True
        for conn in tuple(self.receiving):
            with suppress(OSError):  # the caller left, or the call ended meanwhile
                conn.shutdown(socket.SHUT_RD)

    def process_request(self, request: Any, client_address: Any) -> None:
        """A thread for the call, or a refusal where `CALLS_MAX` are under way or the system
        gives no thread."""
        # Whoever holds it answers the call: its thread, or this one to refuse it. An error of
        # the start does not tell whether the thread runs.
        taken = threading.Lock()
        with self._counted:
            told, self._full = self._full, self._calls >= CALLS_MAX
            if not self._full:
                self._calls += 1
        if self._full:
            if not told:
                log.warning("%d calls at once are under way: no other is taken until one ends",
                            CALLS_MAX)
            self._turn_away(request, f"trove-sync carries out {CALLS_MAX} calls at once and as "
                                     "many are under way")
            return
        try:
            # No daemon, as the thread that starts it is: the process ends after it.
            thread = threading.Thread(target=self._take, name=CALL_THREAD,
                                      args=(taken, request, client_address), daemon=False)
            # Before the start: past it nothing may fail, for the call may be under way.
            self._started = [t for t in self._started if t.is_alive()] + [thread]
            thread.start()
        except (RuntimeError, MemoryError) as exc:
            if not taken.acquire(blocking=False):
                return  # the thread runs: the memory ran out as its start was waited for
            self._ended()  # no thread will count the call off
            log.error("a call is refused: no thread could be started for it: %r", exc)
            self._turn_away(request, "the system gives trove-sync no thread for the call")

    def _take(self, taken: threading.Lock, request: Any, client_address: Any) -> None:
        """The thread of a call: nothing, where the call was refused before it came to run."""
        if taken.acquire(blocking=False):
            self.process_request_thread(request, client_address)

    def _turn_away(self, request: Any, why: str) -> None:
        """Refuse the call `busy`: told by the thread that takes connections, so without a
        wait, and before its line is read."""
        with suppress(OSError):  # the caller left
            request.setblocking(False)
            request.sendall(json_line(refusal(
                "busy", f"{why}; nothing was read or written: call again")))
        self.shutdown_request(request)

    def server_close(self) -> None:
        """Take no more connections, and wait for the calls under way: a write ends before
        the writer closes."""
        super().server_close()
        for thread in self._started:
            if thread.is_alive():  # one that never started cannot be joined
                thread.join()

    def _ended(self) -> None:
        with self._counted:
            self._calls -= 1

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._ended()

    def answer(self, line: bytes, peer_uid: int | None, receive: Receive) -> dict[str, Any]:
        if len(line) > MAX_REQUEST:
            return refusal("invalid_value", f"the request is longer than one line of {MAX_REQUEST} bytes")
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                return refusal("invalid_value", "the request must be a JSON object")
            request_line(request)
        except Refused as exc:
            return refusal(exc.code, exc.message)
        except ValueError:
            return refusal("invalid_value", "the request is not one line of JSON")
        except RecursionError:
            # Of the reading or of the writing: which gives up first is the Python's.
            return refusal("invalid_value", "the request is nested too deep to be read")
        return self._handle(request, peer_uid, receive)


class Place:
    """The place of the socket at `path`, this process's alone from here to `release`;
    SocketNotTaken where another process takes writes on it, or something else is there.

    Nothing listens yet: a call made meanwhile is refused at once, not left waiting for
    a server that may answer after the caller gave up."""

    def __init__(self, path: Path) -> None:
        # Held until the socket is removed: a sync that starts meanwhile would find it
        # refusing connections, before it listens or after, and take it for a dead one's.
        self._lock: int | None = _lock(path)
        try:
            _clear_stale(path)
        except BaseException:
            self.release()
            raise

    @property
    def held(self) -> bool:
        return self._lock is not None

    def release(self) -> None:
        """Give the place back; again, nothing."""
        lock, self._lock = self._lock, None
        if lock is not None:
            db_lock.give_back(lock)


class WriteServer:
    """The socket at `path`, served by `service.handle(request, peer_uid, receive)` until
    `close`; `peer` tells the uid of each connection (`kernel_peer` unless given).
    `place` is that of `path`, taken here unless given; `close` releases it, and so does
    a server that could not be made."""

    def __init__(self, path: Path, service: Any, peer: Peer | None = None,
                 place: Place | None = None) -> None:
        self._path = Path(path)
        # Before anything at the path is touched: a system that cannot tell
        # who connected gets no socket.
        peer = peer if peer is not None else kernel_peer(self._path)
        self._service = service
        self._place = place if place is not None else Place(self._path)
        try:
            self._server = self._bound(peer)
        except BaseException:
            self._place.release()
            raise
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.2},
            name="trove-sync-write", daemon=True,
        )

    def _bound(self, peer: Peer) -> _Server:
        """The server, listening at the path; SocketNotTaken where it cannot."""
        # Again: a sync of a version that takes no lock may have come since.
        _clear_stale(self._path)
        # Bound under a umask that leaves others out: no moment when anyone may
        # connect before the chmod. The umask is the process's, so it is put back.
        old = os.umask(0o117)
        try:
            server = _Server(str(self._path), self._service.handle, peer)
        except OSError as exc:
            raise SocketNotTaken(self._path, exc.strerror or str(exc)) from exc
        finally:
            os.umask(old)
        os.chmod(self._path, 0o660)
        return server

    def start(self) -> None:
        """`service.open()`, then calls taken: the socket is this process's from the
        bind on (a live one at the path refused it in `__init__`), so what the
        service finds left over is no other process's."""
        self._service.open()
        self._thread.start()
        log.info("taking writes on %s", self._path)

    def close(self) -> None:
        """Stop taking calls, finish those under way, remove the socket. Once closed, what
        is at the path may be another's: closing again does nothing."""
        if not self._place.held:
            return
        self._server.stop_receiving()
        if self._thread.is_alive():
            self._server.shutdown()
            self._thread.join()
        self._server.server_close()
        try:
            self._path.unlink(missing_ok=True)
        finally:
            self._place.release()


def _lock(path: Path) -> int:
    try:
        return db_lock.take(path)
    except db_lock.Taken:
        raise SocketNotTaken(path, _TAKEN) from None
    except OSError as exc:
        why = exc.strerror or type(exc).__name__
        raise SocketNotTaken(path, why, lock=db_lock.lock_path(path)) from exc


def _clear_stale(path: Path) -> None:
    """Remove a socket left by a process that died, which refuses a connection; anything
    else at the path stays: SocketNotTaken."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SocketNotTaken(path, exc.strerror or str(exc)) from exc
    if not stat.S_ISSOCK(mode):
        raise SocketNotTaken(path, "what is there is not a socket")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        try:
            probe.connect(str(path))
        except ConnectionRefusedError:
            path.unlink(missing_ok=True)
        except OSError as exc:
            # It may be alive: one this account may not connect to, say.
            raise SocketNotTaken(path, exc.strerror or str(exc)) from exc
        else:
            # A sync of a version that takes no lock, or another program.
            raise SocketNotTaken(path, _TAKEN)
