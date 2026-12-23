"""Connections to Notion that fail under the requests that write; reads are answered."""

from __future__ import annotations

import socket
import struct
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Literal

import pytest

from trove.notion import NotionClient

Fate = Literal["served", "broken", "refused"]


@contextmanager
def writes_meet(monkeypatch: pytest.MonkeyPatch, *fates: Fate,
                refusing: Callable[[], object] = lambda: None) -> Iterator[list[Fate]]:
    """The nth request that writes meets the nth of `fates`, and every one past them the
    last: `served` by the fake; `broken`, taken whole by a server that then resets the
    connection (RST); `refused`, sent to a port nobody listens on, `refusing` called just
    before. Yields what each request met."""
    met: list[Fate] = []
    with socket.create_server(("127.0.0.1", 0)) as closed:
        nobody = closed.getsockname()[1]
    real = NotionClient._send

    def send(self: NotionClient, method: str, path: str, body: dict | None,
             attempt: int, write: bool = False) -> dict:
        if not write:
            return real(self, method, path, body, attempt, write)
        fate = fates[min(len(met), len(fates) - 1)]
        met.append(fate)
        if fate == "served":
            return real(self, method, path, body, attempt, write)
        if fate == "refused":
            refusing()
        url = self._base_url
        self._base_url = f"http://127.0.0.1:{resets if fate == 'broken' else nobody}/v1"
        try:
            return real(self, method, path, body, attempt, write)
        finally:
            self._base_url = url

    with socket.create_server(("127.0.0.1", 0)) as listener, monkeypatch.context() as patch:
        resets = listener.getsockname()[1]
        threading.Thread(target=_reset_each, args=(listener,), daemon=True).start()
        patch.setattr(NotionClient, "_send", send)
        yield met


def _reset_each(listener: socket.socket) -> None:
    while True:
        try:
            conn, _ = listener.accept()
        except OSError:  # closed: the test ended
            return
        with conn:
            request = conn.makefile("rb")
            length = 0
            while (line := request.readline()) not in (b"\r\n", b""):
                name, _, value = line.partition(b":")
                if name.lower() == b"content-length":
                    length = int(value)
            request.read(length)
            request.close()
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
