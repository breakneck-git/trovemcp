"""The daemon's write socket.

A unix stream socket at `[write].socket`, mode 0660 set explicitly (the
daemon's umask would leave the group no write). One connection is one call:
a JSON line in, a JSON line out. Each call is taken in a thread of its own,
beside the sync loop, at once: a read of Notion live takes seconds, and a call
left in the listen queue while it ran would be turned away once the queue is
full. The service behind the socket decides and writes, and keeps its writes
one at a time itself.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import socketserver
import stat
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from trove.write_access import json_line

log = logging.getLogger("trove.sync.write")

# A request is one line of JSON; anything longer is no request of ours.
MAX_REQUEST = 1 << 20
# How long a connection may take to send its line.
READ_TIMEOUT_S = 10.0
# The name of the thread a call is carried out in.
CALL_THREAD = "trove-sync-call"


def refusal(code: str, message: str, write_id: int | None = None) -> dict[str, Any]:
    """An answer that refuses: the code first in the text, as the tools show it."""
    return {"ok": False, "code": code, "error": f"{code}: {message}", "write_id": write_id}


class _Handler(socketserver.StreamRequestHandler):
    timeout = READ_TIMEOUT_S

    def handle(self) -> None:
        server: _Server = self.server  # type: ignore[assignment]
        answer = server.answer(self.rfile.readline(MAX_REQUEST + 1))
        try:
            self.wfile.write(json_line(answer))
        except OSError:
            # The caller went away: the write stands in the journal either way.
            log.warning("the caller left before its answer")


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    # Connections that come at once wait here until their thread takes them.
    request_queue_size = 64
    # `close` waits for the calls under way: a write ends before the writer closes.
    daemon_threads = False
    block_on_close = True

    def __init__(self, path: str, handle: Callable[[dict], dict]) -> None:
        self._handle = handle
        super().__init__(path, _Handler)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        threading.current_thread().name = CALL_THREAD
        super().process_request_thread(request, client_address)

    def answer(self, line: bytes) -> dict[str, Any]:
        if len(line) > MAX_REQUEST:
            return refusal("invalid_value", "the request is longer than one line of 1 MiB")
        try:
            request = json.loads(line)
        except ValueError:
            return refusal("invalid_value", "the request is not one line of JSON")
        if not isinstance(request, dict):
            return refusal("invalid_value", "the request must be a JSON object")
        return self._handle(request)


class WriteServer:
    """The socket at `path`, served by `service.handle` until `close`."""

    def __init__(self, path: Path, service: Any) -> None:
        self._path = Path(path)
        self._service = service
        _clear_stale(self._path)
        # Bound under a umask that leaves others out: no moment when anyone may
        # connect before the chmod. The umask is the process's, so it is put back.
        old = os.umask(0o117)
        try:
            self._server = _Server(str(self._path), service.handle)
        finally:
            os.umask(old)
        os.chmod(self._path, 0o660)
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.2},
            name="trove-sync-write", daemon=True,
        )

    def start(self) -> None:
        """`service.open()`, then calls taken: the socket is this process's from the
        bind on (a live one at the path refused it in `__init__`), so what the
        service finds left over is no other process's."""
        self._service.open()
        self._thread.start()
        log.info("taking writes on %s", self._path)

    def close(self) -> None:
        """Stop taking calls, finish those under way, remove the socket."""
        if self._thread.is_alive():
            self._server.shutdown()
            self._thread.join()
        self._server.server_close()
        try:
            self._path.unlink()
        except FileNotFoundError:
            pass


def _clear_stale(path: Path) -> None:
    """Remove a socket left by a process that died; anything else at the path stays."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(mode):
        raise FileExistsError(f"{path} is there and is not a socket")
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.connect(str(path))
    except OSError:
        path.unlink()
    else:
        raise FileExistsError(f"{path}: another process takes writes on it")
    finally:
        probe.close()
