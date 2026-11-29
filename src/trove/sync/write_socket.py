"""The daemon's write socket.

A unix stream socket at `[write].socket`, mode 0660 set explicitly (the
daemon's umask would leave the group no write). One connection is one call:
a JSON line in, a JSON line out. Calls are taken one at a time in a thread of
their own, beside the sync loop; the service behind them decides and writes.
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

log = logging.getLogger("trove.sync.write")

# A request is one line of JSON; anything longer is no request of ours.
MAX_REQUEST = 1 << 20
# How long a connection may take to send its line.
READ_TIMEOUT_S = 10.0


def refusal(code: str, message: str, write_id: int | None = None) -> dict[str, Any]:
    """An answer that refuses: the code first in the text, as the tools show it."""
    return {"ok": False, "code": code, "error": f"{code}: {message}", "write_id": write_id}


class _Handler(socketserver.StreamRequestHandler):
    timeout = READ_TIMEOUT_S

    def handle(self) -> None:
        server: _Server = self.server  # type: ignore[assignment]
        answer = server.answer(self.rfile.readline(MAX_REQUEST + 1))
        try:
            self.wfile.write(json.dumps(answer, ensure_ascii=False).encode() + b"\n")
        except OSError:
            # The caller went away: the write stands in the journal either way.
            log.warning("the caller left before its answer")


class _Server(socketserver.UnixStreamServer):
    def __init__(self, path: str, handle: Callable[[dict], dict]) -> None:
        self._handle = handle
        super().__init__(path, _Handler)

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
        self._thread.start()
        log.info("taking writes on %s", self._path)

    def close(self) -> None:
        """Stop taking calls, finish the one under way, remove the socket."""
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
