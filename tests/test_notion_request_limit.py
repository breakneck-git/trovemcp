"""One request to Notion has a limit as a whole, not only between two bytes of it.

An answer that comes a byte at a time, or a name the system looks up for ever, ends as a
network error does. A write given up before its first byte is never sent; one given up
after may have landed. A stop ends the wait for all but a write that was sent. Every id,
name and value is invented.
"""

from __future__ import annotations

import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from email.message import Message
from ipaddress import IPv4Address
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from support import NOTION_VERSION, REFUSED_PORT
from test_sync_runner import process_env

from trove.notion import (
    HANGING_MAX,
    NotionClient,
    NotionUnavailable,
    Stopped,
    WriteUncertain,
    _Exchange,
    _Reply,
)

SENT_PAGE = b'{"object": "page"}'
DRIP = b"HTTP/1.1 %s\r\nContent-Type: application/json\r\nContent-Length: 100000\r\n\r\n"


def with_its_head(conn: socket.socket) -> bytes:
    """What came of a request once its head has, in however many reads that takes."""
    came = b""
    while b"\r\n\r\n" not in came and (data := conn.recv(65536)):
        came += data
    return came


class Server:
    """Answers every request: whole, or (`drips`, a status line) its head at once and then
    a byte of its body at a time. `got` has the first bytes of each request that came."""

    def __init__(self, tls: ssl.SSLContext | None = None) -> None:
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/v1"
        self.drips: bytes | None = None
        self.got: list[bytes] = []
        self.asked = threading.Event()
        # A client broke its connection off while the answer dripped.
        self.broken_off = threading.Event()
        self._tls = tls
        self._over = threading.Event()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._answer, args=(conn,), daemon=True).start()

    def _answer(self, conn: socket.socket) -> None:
        with suppress(OSError):
            if self._tls is not None:
                conn = self._tls.wrap_socket(conn, server_side=True)
            with conn:
                asked = with_its_head(conn)
                if not asked:
                    return
                self.got.append(asked)
                if self.drips is None:
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s"
                                 % (len(SENT_PAGE), SENT_PAGE))
                    return
                conn.sendall(DRIP % self.drips)
                self.asked.set()
                try:
                    while not self._over.wait(0.02):
                        conn.sendall(b" ")
                except OSError:
                    self.broken_off.set()

    def close(self) -> None:
        self._over.set()
        self._listener.close()


@pytest.fixture
def server() -> Iterator[Server]:
    server = Server()
    yield server
    server.close()


@pytest.fixture
def dripping(server: Server) -> Server:
    server.drips = b"200 OK"
    return server


class Lookups:
    """The look-ups of names: each hangs until `answer`, and then goes on."""

    def __init__(self) -> None:
        self.asked, self.answer = threading.Event(), threading.Event()
        self.made = 0
        self._real = socket.getaddrinfo

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.made += 1
        self.asked.set()
        self.answer.wait(60)
        return self._real(*args, **kwargs)


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch) -> Iterator[Lookups]:
    lookups = Lookups()
    monkeypatch.setattr(socket, "getaddrinfo", lookups)
    yield lookups
    lookups.answer.set()


def client(url: str, *, stop: threading.Event | None = None, request_s: float = 1,
           stop_write_s: float = 0.3, max_retries: int = 1) -> NotionClient:
    return NotionClient("synthetic-token-0000", version=NOTION_VERSION, base_url=url,
                        rps=1000, max_retries=max_retries, stop=stop, request_s=request_s,
                        stop_write_s=stop_write_s, sleep=lambda _s: None)


def _until(true: Callable[[], bool], seconds: float = 10) -> None:
    deadline = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < deadline, "it never came"
        time.sleep(0.01)


def _stop_once(asked: threading.Event, stop: threading.Event) -> None:
    def wait() -> None:
        asked.wait(10)
        stop.set()

    threading.Thread(target=wait, daemon=True).start()


def test_a_read_whose_answer_never_ends_fails_and_breaks_its_connection_off(
    dripping: Server,
) -> None:
    c = client(dripping.url, max_retries=2)

    with pytest.raises(NotionUnavailable, match="no whole answer in 1 s") as failed:
        c.get_page("p")

    assert failed.value.reached is True
    assert len(dripping.got) == 2
    assert dripping.broken_off.wait(10)
    _until(lambda: c._hanging == 0)


def test_a_write_whose_answer_never_ends_may_have_landed(dripping: Server) -> None:
    c = client(dripping.url)

    with pytest.raises(WriteUncertain, match="no whole answer in 1 s"):
        c.patch_page("p", {})

    assert c.writes_sent() == 1
    assert dripping.broken_off.wait(10)


@pytest.mark.parametrize("write", [False, True])
def test_an_error_whose_words_never_end_is_cut_too(server: Server, write: bool) -> None:
    server.drips = b"400 Bad Request"
    c = client(server.url)

    with pytest.raises(WriteUncertain if write else NotionUnavailable, match="no whole answer"):
        c.patch_page("p", {}) if write else c.get_page("p")


def test_the_words_of_a_failure_of_notion_are_not_waited_for(server: Server) -> None:
    server.drips = b"503 Service Unavailable"

    with pytest.raises(NotionUnavailable, match="HTTP 503"):
        client(server.url, request_s=30).get_page("p")


def test_a_write_given_up_before_it_was_sent_is_never_sent(
    server: Server, lookups: Lookups
) -> None:
    """The name is found after the limit: the request left behind does not go, so the
    write made again is the only one."""
    c = client(server.url)

    with pytest.raises(NotionUnavailable, match="not sent"):
        c.patch_page("p", {})

    assert c.writes_sent() == 0
    lookups.answer.set()
    _until(lambda: c._hanging == 0)
    assert server.got == []
    c._request_s = 10
    c.patch_page("p", {})
    assert len(server.got) == 1
    assert c.writes_sent() == 1


def test_a_read_whose_name_is_never_found_fails(server: Server, lookups: Lookups) -> None:
    with pytest.raises(NotionUnavailable, match="no whole answer in 1 s") as failed:
        client(server.url).get_page("p")

    assert failed.value.reached is False


def test_past_so_many_requests_that_hang_none_is_begun_until_one_ends(
    server: Server, lookups: Lookups
) -> None:
    c = client(server.url, request_s=0.05)
    for _ in range(HANGING_MAX):
        with pytest.raises(NotionUnavailable, match="no whole answer"):
            c.get_page("p")
    sent = c.stats().requests

    with pytest.raises(NotionUnavailable, match="8 requests are still hanging"):
        c.get_page("p")
    with pytest.raises(NotionUnavailable, match="not sent: 8 requests are still hanging"):
        c.patch_page("p", {})

    assert lookups.made == HANGING_MAX
    assert (c.stats().requests, c.writes_sent()) == (sent, 0)
    lookups.answer.set()
    _until(lambda: c._hanging == 0)
    c._request_s = 10
    assert c.get_page("p") == {"object": "page"}
    assert len(server.got) == 1


def test_a_try_that_never_went_loses_only_the_wait_after_it(
    server: Server, lookups: Lookups
) -> None:
    """Too many requests hang for it to go. The thread has sent others long before: the time
    since then is not lost on this one."""
    now = 0.0

    def wait(seconds: float) -> None:
        nonlocal now
        now += seconds
        lookups.answer.set()
        _until(lambda: c._hanging == 0)
        c._request_s = 10

    c = NotionClient("synthetic-token-0000", version=NOTION_VERSION, base_url=server.url,
                     rps=1000, max_retries=1, request_s=0.05, clock=lambda: now, sleep=wait)
    c._interval_s = 0  # the clock of the test stands still between two requests
    for _ in range(HANGING_MAX):
        with pytest.raises(NotionUnavailable, match="no whole answer"):
            c.get_page("p")
    assert c.lost_s() == 0
    now += 100
    c._attempts = 2

    assert c.get_page("p") == {"object": "page"}

    assert c.lost_s() == now - 100 > 0


def test_a_stop_ends_the_wait_for_a_read_at_once(dripping: Server) -> None:
    stop = threading.Event()
    _stop_once(dripping.asked, stop)
    began = time.monotonic()

    with pytest.raises(Stopped):
        client(dripping.url, stop=stop, request_s=30).get_page("p")

    assert time.monotonic() - began < 5


def test_a_stop_ends_the_wait_for_a_write_not_sent_at_once(
    server: Server, lookups: Lookups
) -> None:
    stop = threading.Event()
    _stop_once(lookups.asked, stop)
    c = client(server.url, stop=stop, request_s=30, stop_write_s=30)
    began = time.monotonic()

    with pytest.raises(Stopped):
        c.patch_page("p", {})

    assert time.monotonic() - began < 5
    assert c.writes_sent() == 0


def test_a_stop_leaves_a_write_that_was_sent_a_while(dripping: Server) -> None:
    stop = threading.Event()
    _stop_once(dripping.asked, stop)
    c = client(dripping.url, stop=stop, request_s=30, stop_write_s=0.5)
    began = time.monotonic()

    with pytest.raises(WriteUncertain, match="0.5 s after the stop"):
        c.patch_page("p", {})

    assert 0.5 <= time.monotonic() - began < 5
    assert c.writes_sent() == 1


def test_a_write_sent_right_after_the_stop_is_left_a_while_too(
    dripping: Server, lookups: Lookups, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The name is found once the wait has seen the stop, before it gives the write up."""
    class Seen(threading.Event):
        def is_set(self) -> bool:
            if super().is_set() and lookups.asked.is_set():
                lookups.answer.set()
            return super().is_set()

    monkeypatch.setattr("trove.notion._STOP_LOOK_S", 0.5)
    stop = Seen()
    _stop_once(lookups.asked, stop)
    began = time.monotonic()

    with pytest.raises(WriteUncertain, match="2 s after the stop"):
        client(dripping.url, stop=stop, request_s=30, stop_write_s=2).patch_page("p", {})

    assert 2 <= time.monotonic() - began < 10


def test_a_stop_leaves_a_write_no_longer_than_its_own_limit(dripping: Server) -> None:
    stop = threading.Event()
    _stop_once(dripping.asked, stop)
    began = time.monotonic()

    with pytest.raises(WriteUncertain, match="no whole answer in 1 s"):
        client(dripping.url, stop=stop, request_s=1, stop_write_s=30).patch_page("p", {})

    assert time.monotonic() - began < 15


def test_an_exchange_that_ended_is_not_given_up() -> None:
    """The answer came between the last look at it and the giving up: it is taken, and
    the thread, which has ended, is not counted as left behind."""
    left: list[int] = []
    exchange = _Exchange(left.append)
    reply = _Reply(200, Message(), SENT_PAGE)
    exchange.start(lambda: reply)
    assert exchange.ended(10)

    assert exchange.give_up() is False

    assert left == []
    assert exchange.result() is reply


def test_a_request_given_up_breaks_its_connection_with_no_word_of_its_own_socket() -> None:
    """A TLS socket's own `shutdown` takes the TLS off first: what the thread sends
    meanwhile, the token in it, would go in the clear."""
    class OverTLS(socket.socket):
        def shutdown(self, how: int) -> None:
            raise AssertionError("the TLS was taken off")

    near, far = socket.socketpair()
    with OverTLS(near.family, near.type, fileno=near.detach()) as sock, far:
        exchange = _Exchange(lambda _n: None)
        exchange.going(sock)

        assert exchange.give_up() is True

        assert far.recv(1) == b""


# -- a request that never went -----------------------------------------------


@pytest.fixture(params=["refused", "no thread"])
def unsent(request: pytest.FixtureRequest, server: Server, monkeypatch: pytest.MonkeyPatch
           ) -> tuple[NotionClient, str]:
    """A client whose requests cannot go, and why."""
    if request.param == "refused":
        return client(f"http://127.0.0.1:{REFUSED_PORT}/v1", request_s=10), "Connection refused"
    c = client(server.url)

    def start(_thread: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", start)
    return c, "can't start new thread"


def test_a_write_that_never_went_says_so(unsent: tuple[NotionClient, str]) -> None:
    c, why = unsent

    with pytest.raises(NotionUnavailable, match=f"not sent: .*{why}") as failed:
        c.patch_page("p", {})

    assert failed.value.reached is False
    assert (c.writes_sent(), c._hanging) == (0, 0)


def test_a_read_that_never_went_is_tried_again(unsent: tuple[NotionClient, str]) -> None:
    c, why = unsent
    c._attempts = 3

    with pytest.raises(NotionUnavailable, match=why) as failed:
        c.get_page("p")

    assert failed.value.reached is False
    assert c.stats().requests == 3


def test_a_write_whose_connection_broke_after_it_began_may_have_landed() -> None:
    listener = socket.create_server(("127.0.0.1", 0))

    def hang_up() -> None:
        conn, _ = listener.accept()
        conn.recv(65536)
        conn.close()

    threading.Thread(target=hang_up, daemon=True).start()
    c = client(f"http://127.0.0.1:{listener.getsockname()[1]}/v1", request_s=10)
    with listener, pytest.raises(WriteUncertain):
        c.patch_page("p", {})

    assert c.writes_sent() == 1


# -- over TLS ----------------------------------------------------------------


def trusted_tls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ssl.SSLContext:
    """What a server on 127.0.0.1 speaks TLS with: a certificate made for this test, which
    the client trusts. It is of the address, not of `localhost`: a client tries that name
    at ::1 first, where the port may be another process's."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "synthetic")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName(
            [x509.IPAddress(IPv4Address("127.0.0.1")), x509.DNSName("api.example")]),
            critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "both.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    monkeypatch.setenv("SSL_CERT_FILE", str(pem))
    return context


@pytest.fixture
def secure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    """A server over TLS."""
    server = Server(trusted_tls(tmp_path, monkeypatch))
    server.url = f"https://127.0.0.1:{server.port}/v1"
    yield server
    server.close()


@pytest.fixture
def through_a_proxy(secure: Server, monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    """The same server by a name only the proxy knows, reached by its CONNECT."""
    listener = socket.create_server(("127.0.0.1", 0))

    def pump(a: socket.socket, b: socket.socket) -> None:
        with suppress(OSError):
            while data := a.recv(65536):
                b.sendall(data)
        with suppress(OSError):
            b.shutdown(socket.SHUT_WR)

    def accept() -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            assert with_its_head(conn).startswith(b"CONNECT api.example:443 ")
            up = socket.create_connection(("127.0.0.1", secure.port))
            conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            for pair in ((conn, up), (up, conn)):
                threading.Thread(target=pump, args=pair, daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    for name in ("no_proxy", "NO_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{listener.getsockname()[1]}")
    secure.url = "https://api.example/v1"
    yield secure
    listener.close()


@pytest.mark.parametrize("way", ["secure", "through_a_proxy"])
def test_over_tls_a_request_is_answered_and_one_that_never_ends_is_broken_off(
    request: pytest.FixtureRequest, way: str
) -> None:
    server: Server = request.getfixturevalue(way)
    c = client(server.url, request_s=10)
    assert c.get_page("p") == {"object": "page"}

    server.drips = b"200 OK"
    c._request_s = 1
    with pytest.raises(WriteUncertain, match="no whole answer in 1 s"):
        c.patch_page("p", {})

    assert [got.split(b" ", 1)[0] for got in server.got] == [b"GET", b"PATCH"]
    _until(lambda: c._hanging == 0)


# -- the whole process -------------------------------------------------------


_LOOKED_UP_FOR_EVER = """
import os, pathlib, socket, time

def getaddrinfo(*args, **kwargs):
    pathlib.Path(os.environ["LOOKED_UP"]).touch()
    time.sleep(3600)

socket.getaddrinfo = getaddrinfo
from trove.sync import runner
runner.main()
"""


@pytest.mark.parametrize("by", ["drip", "lookup"])
def test_the_sync_ends_on_sigterm_while_a_request_hangs(
    tmp_path: Path, dripping: Server, by: str
) -> None:
    code = _LOOKED_UP_FOR_EVER if by == "lookup" else \
        "from trove.sync import runner\nrunner.main()"
    looked_up = tmp_path / "looked_up"
    env = process_env(tmp_path, dripping.url, LOOKED_UP=str(looked_up))
    proc = subprocess.Popen([sys.executable, "-c", code], env=env,
                            stderr=subprocess.PIPE, text=True)
    try:
        if by == "drip":
            assert dripping.asked.wait(20)
        else:
            _until(looked_up.exists, 20)
        assert proc.poll() is None
        proc.send_signal(signal.SIGTERM)
        _out, err = proc.communicate(timeout=15)  # launchd waits 20 s
    finally:
        proc.kill()
        proc.wait()
    assert proc.returncode == 0, err
    assert "the sync was asked to stop" in err
