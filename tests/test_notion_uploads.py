"""Files sent to Notion: the client's create, send and read of a file upload, and
the uploads the fake Notion keeps, as live Notion answered them.

Every id, name and value is invented.
"""

from __future__ import annotations

import logging
import socket
import ssl
import threading
import time
import tracemalloc
from collections.abc import Callable, Iterator
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from fake_notion import FakeNotion
from support import NOTION_VERSION
from test_notion_request_limit import trusted_tls, with_its_head

from trove.notion import NotionClient, NotionHTTPError, RateLimited, WriteUncertain

DS = "00000000-0000-4000-8000-0000000000f1"
PAGE = "00000000-0000-4000-8000-000000000001"
TOKEN = "synthetic-token-0000"
# Every byte there is, line ends and what looks like the end of a part among them.
DATA = bytes(range(256)) * 40 + b"\r\n--\r\n--boundary--\r\n"


@pytest.fixture
def fake() -> Iterator[FakeNotion]:
    with FakeNotion() as fake:
        fake.add_source(DS, {"properties": {"Files": {"id": "file", "type": "files",
                                                      "files": {}}}})
        fake.put_page(DS, {
            "object": "page", "id": PAGE, "created_time": "2026-11-01T00:00:00.000Z",
            "last_edited_time": "2026-11-01T00:00:00.000Z", "icon": None, "in_trash": False,
            "properties": {"Files": {"id": "file", "type": "files", "files": []}}})
        yield fake


@pytest.fixture
def client(fake: FakeNotion) -> NotionClient:
    return NotionClient(TOKEN, version=NOTION_VERSION, base_url=fake.base_url, rps=1000,
                        sleep=lambda _s: None)


def uploaded(client: NotionClient, name: str = "report.pdf", data: bytes = DATA) -> str:
    """The id of a file sent whole."""
    made = client.create_file_upload(name)
    client.send_file_upload(made["id"], name, made["content_type"], data)
    return made["id"]


def sends(fake: FakeNotion) -> list[str]:
    return [path for _, path, _, _ in fake.requests if path.endswith("/send")]


def attached(upload_id: str, kind: str = "file") -> dict:
    return {"children": [{"type": kind, kind: {
        "type": "file_upload", "file_upload": {"id": upload_id}}}]}


def field(*items: dict) -> dict:
    return {"properties": {"Files": {"files": list(items)}}}


def by_id(upload_id: str, name: str) -> dict:
    return {"type": "file_upload", "file_upload": {"id": upload_id}, "name": name}


# -- the client --------------------------------------------------------------


def test_a_file_arrives_with_its_bytes_its_name_and_its_type(
    fake: FakeNotion, client: NotionClient
) -> None:
    made = client.create_file_upload("notes.txt")
    assert (made["status"], made["content_type"]) == ("pending", "text/plain; charset=utf-8")

    sent = client.send_file_upload(made["id"], "notes.txt", made["content_type"], DATA)

    assert (sent["id"], sent["status"]) == (made["id"], "uploaded")
    kept = fake.upload(made["id"])
    assert kept["data"] == DATA
    assert kept["part"] == ("notes.txt", "text/plain; charset=utf-8")
    assert client.get_file_upload(made["id"])["content_length"] == len(DATA)
    assert fake.requests[0][2] == {"filename": "notes.txt"}
    assert client.writes_sent() == 2


@pytest.mark.parametrize(("name", "part"), [
    ('a"b.pdf', "a%22b.pdf"),
    ("a\\b.pdf", "a%5Cb.pdf"),
    ("a.pdf\\", "a.pdf%5C"),
    ('x"\r\nContent-Type: text/html\r\n\r\nevil.pdf',
     "x%22%0D%0AContent-Type: text/html%0D%0A%0D%0Aevil.pdf"),
    ("a\x00\x7f.pdf", "a%00%7F.pdf"),
    ("отчёт 日本.pdf", "отчёт 日本.pdf"),
    ("half\udc80.pdf", "half?.pdf"),
], ids=["quote", "backslash", "backslash-last", "header", "control", "unicode", "surrogate"])
def test_no_sign_in_a_name_breaks_the_header_of_its_part(
    fake: FakeNotion, client: NotionClient, name: str, part: str
) -> None:
    made = client.create_file_upload("a.pdf")
    client.send_file_upload(made["id"], name, "application/pdf", DATA)

    kept = fake.upload(made["id"])
    assert kept["part"] == (part, "application/pdf")
    assert kept["data"] == DATA


@pytest.mark.parametrize("kind", ["text/plain\r\nX-Other: 1", "text/plain\n", "текст/plain", ""],
                         ids=["header", "line-end", "unicode", "empty"])
def test_a_type_that_is_no_header_value_is_never_sent(
    fake: FakeNotion, client: NotionClient, kind: str
) -> None:
    with pytest.raises(ValueError, match="content type"):
        client.send_file_upload("u", "a.txt", kind, DATA)
    assert fake.requests == []


def test_the_boundary_is_never_in_the_file(
    fake: FakeNotion, client: NotionClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    drawn = iter(["taken", "free"])
    monkeypatch.setattr("secrets.token_hex", lambda _n: next(drawn))
    data = b"before\r\n--taken\r\nafter\r\n--taken--\r\n"

    assert fake.upload(uploaded(client, data=data))["data"] == data


def test_an_id_is_one_segment_of_the_path(fake: FakeNotion, client: NotionClient) -> None:
    with pytest.raises(NotionHTTPError):
        client.send_file_upload("../pages/x?y#z", "a.pdf", "application/pdf", DATA)
    assert [path for _, path, _, _ in fake.requests] == [
        "/v1/file_uploads/..%2Fpages%2Fx%3Fy%23z/send"]


def test_a_send_with_no_clear_answer_may_have_landed_and_is_not_repeated(
    fake: FakeNotion, client: NotionClient
) -> None:
    made = client.create_file_upload("report.pdf")
    fake.fail("/send$", 502, 1, applied=True)

    with pytest.raises(WriteUncertain):
        client.send_file_upload(made["id"], "report.pdf", "application/pdf", DATA)

    assert len(sends(fake)) == 1
    assert client.get_file_upload(made["id"])["status"] == "uploaded"


def test_a_create_with_no_clear_answer_is_not_repeated(
    fake: FakeNotion, client: NotionClient
) -> None:
    fake.fail("/file_uploads$", 502, 1)
    with pytest.raises(WriteUncertain):
        client.create_file_upload("report.pdf")
    assert len(fake.requests) == 1


def test_a_read_of_an_upload_is_repeated(fake: FakeNotion, client: NotionClient) -> None:
    made = client.create_file_upload("report.pdf")
    fake.fail(f"/file_uploads/{made['id']}$", 502, 1)
    assert client.get_file_upload(made["id"])["status"] == "pending"
    assert len(fake.requests) == 3


def test_a_send_goes_again_after_a_429_only_under_a_look(
    fake: FakeNotion, client: NotionClient
) -> None:
    made = client.create_file_upload("report.pdf")
    fake.fail("/send$", 429, 2, retry_after="1")

    with pytest.raises(RateLimited):
        client.send_file_upload(made["id"], "report.pdf", "application/pdf", DATA)
    assert len(sends(fake)) == 1

    with client.before_repeat(lambda: None):
        client.send_file_upload(made["id"], "report.pdf", "application/pdf", DATA)
    assert len(sends(fake)) == 3
    assert fake.upload(made["id"])["data"] == DATA


def test_a_read_goes_while_a_file_is_being_sent(fake: FakeNotion, client: NotionClient) -> None:
    made = client.create_file_upload("report.pdf")
    release = threading.Event()
    fake.hold("/send$", release)
    sending = threading.Thread(target=client.send_file_upload, args=(
        made["id"], "report.pdf", "application/pdf", DATA))
    sending.start()
    try:
        while not sends(fake) and sending.is_alive():
            release.wait(0.01)
        assert client.get_page(PAGE)["id"] == PAGE
        assert sending.is_alive()
    finally:
        release.set()
        sending.join()
    assert fake.upload(made["id"])["data"] == DATA


def test_neither_the_token_nor_the_file_is_told(
    fake: FakeNotion, client: NotionClient, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.DEBUG)
    bodies: list[Any] = []
    call = client._call

    def seen(method: str, path: str, body: Any = None, **more: Any) -> dict:
        bodies.append(body)
        return call(method, path, body, **more)

    monkeypatch.setattr(client, "_call", seen)
    made = client.create_file_upload("report.pdf")
    fake.fail("/send$", 502, 1)
    with pytest.raises(WriteUncertain) as unclear:
        client.send_file_upload(made["id"], "report.pdf", "application/pdf", b"private words")
    fake.fail("/send$", 400, 1)
    with pytest.raises(NotionHTTPError) as refused:
        client.send_file_upload(made["id"], "report.pdf", "application/pdf", b"private words")

    assert len(bodies) == 3
    for text in (caplog.text, repr(client), repr(bodies), str(unclear.value),
                 repr(unclear.value), str(refused.value), repr(refused.value)):
        assert "private words" not in text
        assert TOKEN not in text


# -- how long a file is sent -------------------------------------------------

MIB = 1 << 20


class Reader:
    """A server that reads one request at `rate` bytes a second, and none past
    `stops_at`, and answers once all of it came."""

    def __init__(self, tls: Any, rate: float, stops_at: float = float("inf")) -> None:
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._tls, self._rate, self._stops_at = tls, rate, stops_at
        self.got = 0
        self.over = threading.Event()
        port = self._listener.getsockname()[1]
        self.url = f"{'https' if tls else 'http'}://127.0.0.1:{port}/v1"
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        with suppress(OSError):
            conn, _ = self._listener.accept()
            if self._tls is not None:
                conn = self._tls.wrap_socket(conn, server_side=True)
            with conn:
                head, _, body = with_its_head(conn).partition(b"\r\n\r\n")
                size = int(head.lower().partition(b"content-length: ")[2].split(b"\r\n")[0])
                self.got, began = len(body), time.monotonic()
                while self.got < size:
                    if self.got >= self._stops_at:
                        self.over.wait(30)
                        return
                    data = conn.recv(8192)
                    if not data:
                        return
                    self.got += len(data)
                    self.over.wait(max(0.0, self.got / self._rate - time.monotonic() + began))
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")

    def client(self, *, timeout_s: float = 10, request_s: float = 30, upload_s: float = 60
               ) -> NotionClient:
        return NotionClient(TOKEN, version=NOTION_VERSION, base_url=self.url, rps=1000,
                            timeout_s=timeout_s, request_s=request_s, upload_s=upload_s)


@pytest.fixture(params=["http", "tls"])
def reader(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
           ) -> Iterator[Callable[..., Reader]]:
    tls = trusted_tls(tmp_path, monkeypatch) if request.param == "tls" else None
    made: list[Reader] = []

    def make(rate: float, **how: float) -> Reader:
        made.append(Reader(tls, rate, **how))
        return made[-1]

    yield make
    for one in made:
        one.over.set()
        one._listener.close()


@pytest.fixture
def on_sockets(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int, int]]:
    """What this process did to its sockets, in order: `("buffer", port, bytes)`, the most
    it lets the system hold unsent, and `("send", port, bytes)`, one `sendall`, which has
    the timeout of the socket for all of it; `port` is the one at the other end."""
    done: list[tuple[str, int, int]] = []
    limit = socket.socket.setsockopt

    def limited(sock: socket.socket, level: int, option: int, *value: Any) -> None:
        if (level, option) == (socket.SOL_SOCKET, socket.SO_SNDBUF):
            done.append(("buffer", sock.getpeername()[1], value[0]))
        limit(sock, level, option, *value)

    def telling(real: Callable[..., None]) -> Callable[..., None]:
        def sendall(sock: socket.socket, data: Any, *flags: int) -> None:
            done.append(("send", sock.getpeername()[1], len(data)))
            real(sock, data, *flags)
        return sendall

    monkeypatch.setattr(socket.socket, "setsockopt", limited)
    monkeypatch.setattr(ssl.SSLSocket, "sendall", telling(ssl.SSLSocket.sendall))
    monkeypatch.setattr(socket.socket, "sendall", telling(socket.socket.sendall))
    return done


def test_a_file_goes_in_small_pieces_and_little_of_it_waits_in_the_system(
    reader: Callable[..., Reader], on_sockets: list[tuple[str, int, int]]
) -> None:
    """So no piece has long to go, and little is left to go when the wait for the answer
    begins, however slow the network."""
    fast = reader(1000 * MIB)
    port = fast._listener.getsockname()[1]

    fast.client().send_file_upload("u", "a.pdf", "application/pdf", bytes(5 * MIB))

    (first, _, held), *then = [one for one in on_sockets if one[1] == port]
    assert first == "buffer"
    # Enough for some 40 Mbit/s at 100 ms to Notion; at the slowest it goes in 1.5 s.
    assert held == 512 * 1024
    assert {what for what, _, _ in then} == {"send"}
    sizes = [size for _, _, size in then]
    assert sum(sizes) > 5 * MIB
    assert max(sizes) <= 16 * 1024


def test_no_request_but_a_send_has_the_system_hold_little(
    fake: FakeNotion, client: NotionClient, on_sockets: list[tuple[str, int, int]]
) -> None:
    port = urlsplit(fake.base_url).port
    made = client.create_file_upload("a.pdf")
    client.get_file_upload(made["id"])
    client.get_page(PAGE)
    client.append_block_children(PAGE, {"children": [{"type": "divider", "divider": {}}]})
    assert {what for what, to, _ in on_sockets if to == port} == {"send"}

    client.send_file_upload(made["id"], "a.pdf", "application/pdf", DATA)
    client.get_page(PAGE)
    assert [what for what, to, _ in on_sockets if to == port].count("buffer") == 1


def test_a_file_is_sent_for_as_long_as_its_bytes_move(reader: Callable[..., Reader]) -> None:
    """Longer than a socket operation may take, and than another request may.

    The client waits for the answer while the server reads what its system took ahead of
    it. That is more on a busy machine, and macOS heeds no limit on it but its own, of
    4 MiB: a second at this rate, of the three there are."""
    slow = reader(4 * MIB)
    client = slow.client(timeout_s=3, request_s=1, upload_s=30)
    began = time.monotonic()

    assert client.send_file_upload("u", "a.pdf", "application/pdf", bytes(20 * MIB)) == {}

    assert time.monotonic() - began > 4
    assert slow.got > 20 * MIB


def test_a_file_whose_bytes_stop_moving_is_broken_off(reader: Callable[..., Reader]) -> None:
    client = reader(100 * MIB, stops_at=MIB).client(timeout_s=0.5, upload_s=30)
    began = time.monotonic()

    with pytest.raises(WriteUncertain, match="network error"):
        client.send_file_upload("u", "a.pdf", "application/pdf", bytes(8 * MIB))

    assert time.monotonic() - began < 10


def test_a_file_is_sent_no_longer_than_its_own_limit(reader: Callable[..., Reader]) -> None:
    client = reader(MIB).client(timeout_s=5, request_s=30, upload_s=1)
    with pytest.raises(WriteUncertain, match="no whole answer in 1 s"):
        client.send_file_upload("u", "a.pdf", "application/pdf", bytes(8 * MIB))


def test_a_file_is_not_copied_to_be_sent(reader: Callable[..., Reader]) -> None:
    client = reader(1000 * MIB).client()
    data = bytes(8 * MIB)
    tracemalloc.start()
    try:
        client.send_file_upload("u", "a.pdf", "application/pdf", data)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 2 * MIB


# -- what the fake does, as Notion did ---------------------------------------


def test_an_upload_expires_in_an_hour_until_it_is_attached(client: NotionClient) -> None:
    upload_id = uploaded(client)
    before = client.get_file_upload(upload_id)
    left = datetime.fromisoformat(before["expiry_time"]) - datetime.now(UTC)
    assert timedelta(minutes=58) < left <= timedelta(hours=1)

    client.append_block_children(PAGE, attached(upload_id))

    after = client.get_file_upload(upload_id)
    assert (after["status"], after["expiry_time"]) == ("uploaded", None)


def test_the_hour_of_an_upload_ends_on_a_whole_minute(
    fake: FakeNotion, client: NotionClient
) -> None:
    fake.date = lambda: datetime(2026, 11, 1, 11, 51, 3, 217000, tzinfo=UTC)
    made = client.create_file_upload("report.pdf")
    assert (made["created_time"], made["expiry_time"]) == (
        "2026-11-01T11:51:00.000Z", "2026-11-01T12:51:00.000Z")


def test_an_upload_past_its_hour_is_not_attached(fake: FakeNotion, client: NotionClient) -> None:
    upload_id = uploaded(client)
    fake.date = lambda: datetime.now(UTC) + timedelta(hours=2)

    after = client.get_file_upload(upload_id)
    assert (after["status"], after["expiry_time"]) == ("expired", None)
    with pytest.raises(NotionHTTPError):
        client.append_block_children(PAGE, attached(upload_id))
    assert fake.block_ids(PAGE) == []


@pytest.mark.parametrize(("name", "kept"), [
    ("report (1).txt", "report_(1).txt"), ("a\u00a0b.txt", "a_b.txt"), ("a #1.txt", "a_1.txt"),
    ("\u2139\ufe0f n.txt", "_n.txt"), ("1\ufe0f\u20e3.txt", "1.txt"), ("\u2460.txt", ".txt"),
    ("a\u00b2\u00bd\u2167\u00aa\u2122b.txt", "ab.txt"), ("\u00e9e\u0301.txt", "e.txt"),
    ("\u0639\u0928\u093f\u0663\u0969\U0001d400\u00df\u03b1.txt", ".txt"),
    ("\u6f22\ud55c\u3299\uff21\uff11\u3042.txt", "\u6f22\ud55c\u3299\uff21\uff11\u3042.txt"),
    ("\u0416\u0436\u0451\u0439\u044b.txt", "\u0416\u0436\u0451\u0439\u044b.txt"),
], ids=ascii)
def test_an_upload_has_the_name_live_notion_was_seen_to_make_of_it(
    client: NotionClient, name: str, kept: str
) -> None:
    made = client.create_file_upload(name)
    assert made["filename"] == client.get_file_upload(made["id"])["filename"] == kept


def test_a_second_send_is_refused(fake: FakeNotion, client: NotionClient) -> None:
    upload_id = uploaded(client)
    with pytest.raises(NotionHTTPError) as refused:
        client.send_file_upload(upload_id, "report.pdf", "application/pdf", b"other")
    assert refused.value.status == 400
    assert "must be in a `pending` status" in (refused.value.message or "")
    assert fake.upload(upload_id)["data"] == DATA


def limits_told(client: NotionClient) -> dict:
    return client.get_self()["bot"]["workspace_limits"]


def test_a_file_past_the_limit_of_the_plan_is_refused_and_may_be_sent_smaller(
    fake: FakeNotion, client: NotionClient
) -> None:
    assert limits_told(client) == {"max_file_upload_size_in_bytes": 5 * MIB}
    fake.upload_limit = 1000
    assert limits_told(client) == {"max_file_upload_size_in_bytes": 1000}
    made = client.create_file_upload("report.pdf")

    with pytest.raises(NotionHTTPError) as refused:
        client.send_file_upload(made["id"], "report.pdf", "application/pdf", bytes(1001))
    assert (refused.value.status, refused.value.code) == (400, "validation_error")

    client.send_file_upload(made["id"], "report.pdf", "application/pdf", bytes(1000))
    assert fake.upload(made["id"])["content_length"] == 1000


@pytest.mark.parametrize("limit", [None, 5 << 30], ids=["untold", "paid"])
def test_no_plan_takes_more_than_20_mib_in_one_send(
    fake: FakeNotion, client: NotionClient, limit: int | None
) -> None:
    fake.upload_limit = limit
    assert limits_told(client).get("max_file_upload_size_in_bytes") == limit
    made = client.create_file_upload("report.pdf")

    with pytest.raises(NotionHTTPError) as refused:
        client.send_file_upload(made["id"], "report.pdf", "application/pdf", bytes(20 * MIB + 1))
    assert refused.value.status == 400

    client.send_file_upload(made["id"], "report.pdf", "application/pdf", bytes(20 * MIB))
    assert fake.upload(made["id"])["content_length"] == 20 * MIB


@pytest.mark.parametrize(("limit", "size", "said"), [
    # As seen live (probe T8a). The rounding of any other size is the fake's.
    (5 * MIB, 5 * MIB + 1, "File size of 5.001 MiB exceeds the limit of 5 MiB."),
    (5 << 30, 20 * MIB + 1, "File size of 20.001 MiB exceeds the limit of 20 MiB."),
])
def test_a_file_past_the_limit_is_refused_in_the_words_of_notion_and_its_upload_waits(
    fake: FakeNotion, client: NotionClient, limit: int, size: int, said: str
) -> None:
    fake.upload_limit = limit
    made = client.create_file_upload("report.txt")

    with pytest.raises(NotionHTTPError) as refused:
        client.send_file_upload(made["id"], "report.txt", "text/plain", bytes(size))

    assert (refused.value.status, refused.value.code) == (400, "validation_error")
    assert refused.value.message == said
    assert client.get_file_upload(made["id"])["status"] == "pending"


def test_a_name_with_no_extension_is_refused(client: NotionClient) -> None:
    with pytest.raises(NotionHTTPError) as refused:
        client.create_file_upload("report")
    assert (refused.value.status, refused.value.code) == (400, "validation_error")
    assert "missing a valid extension" in (refused.value.message or "")


@pytest.mark.parametrize(("name", "kind", "named"), [
    ("a.txt", "file", True), ("a.png", "image", False), ("a.pdf", "pdf", False),
    ("a.mp3", "audio", False), ("a.mp4", "video", False),
])
def test_only_a_file_block_reads_with_a_name(
    client: NotionClient, name: str, kind: str, named: bool
) -> None:
    made = client.append_block_children(PAGE, attached(uploaded(client, name), kind))

    (block,) = client.block_children(PAGE)["results"]
    assert block["id"] == made["results"][0]["id"]
    assert block["type"] == kind
    assert block[kind]["type"] == "file"
    assert block[kind].get("name") == (name if named else None)
    assert urlsplit(block[kind]["file"]["url"]).path.endswith("/" + name)


def test_one_upload_attached_twice_is_two_blocks_of_one_path(client: NotionClient) -> None:
    upload_id = uploaded(client)
    for _ in range(2):
        client.append_block_children(PAGE, attached(upload_id, "pdf"))
    client.patch_page(PAGE, field(by_id(upload_id, "report.pdf")))

    one, two = client.block_children(PAGE)["results"]
    (held,) = client.get_page(PAGE)["properties"]["Files"]["files"]
    assert one["id"] != two["id"]
    assert len({urlsplit(f["file"]["url"]).path for f in (one["pdf"], two["pdf"], held)}) == 1


def test_a_link_is_signed_anew_each_time_and_its_path_stays(client: NotionClient) -> None:
    first, twin = uploaded(client), uploaded(client)
    answer = client.patch_page(PAGE, field(by_id(first, "report.pdf"), by_id(twin, "report.pdf")))
    reads = [answer, client.get_page(PAGE), client.get_page(PAGE)]
    urls = [[item["file"]["url"] for item in read["properties"]["Files"]["files"]]
            for read in reads]
    assert len({url for pair in urls for url in pair}) == 6
    paths = [[urlsplit(url).path for url in pair] for pair in urls]
    assert paths[0] == paths[1] == paths[2]
    one, two = paths[0]
    assert one != two
    assert one.count("/") == 3


def test_a_hosted_file_is_taken_back_as_read_and_renamed(client: NotionClient) -> None:
    client.patch_page(PAGE, field(by_id(uploaded(client, "old.txt"), "old.txt")))
    (old,) = client.get_page(PAGE)["properties"]["Files"]["files"]

    new = by_id(uploaded(client, "new.txt"), "new.txt")
    answer = client.patch_page(PAGE, field({**old, "name": "renamed"}, new))

    kept, added = answer["properties"]["Files"]["files"]
    assert [kept["name"], added["name"]] == ["renamed", "new.txt"]
    assert urlsplit(kept["file"]["url"]).path == urlsplit(old["file"]["url"]).path


def test_a_hosted_file_given_back_twice_is_there_once(client: NotionClient) -> None:
    """As seen live (probe T13): 200, and one of the two is left, with no word of it. Two
    files of one name are two all the same."""
    ids = [uploaded(client, "a.txt"), uploaded(client, "a.txt")]
    client.patch_page(PAGE, field(*(by_id(one, "a.txt") for one in ids)))
    one, other = client.get_page(PAGE)["properties"]["Files"]["files"]

    answer = client.patch_page(PAGE, field(one, other, one))

    for page in (answer, client.get_page(PAGE)):
        assert [urlsplit(item["file"]["url"]).path
                for item in page["properties"]["Files"]["files"]] == [
            urlsplit(item["file"]["url"]).path for item in (one, other)]


@pytest.mark.parametrize("longest", ["\u0444" * 96 + ".txt", "\U0001f600" + "x" * 94 + ".txt"],
                         ids=["one unit each", "an emoji of two"])
def test_a_name_past_a_hundred_characters_is_refused_as_seen_live(
    client: NotionClient, longest: str
) -> None:
    """Probes T12, T13: the upload of such a file is taken, and the property does not take it.
    The count is of UTF-16 units."""
    one, other = uploaded(client, longest), uploaded(client, "x" + longest)
    client.patch_page(PAGE, field(by_id(one, longest)))
    with pytest.raises(NotionHTTPError) as refused:
        client.patch_page(PAGE, field(by_id(other, "x" + longest)))
    assert refused.value.status == 400
    assert "files[0].name.length should be \u2264 `100`, instead was `101`" in (
        refused.value.message or "")


def test_an_item_with_a_name_alone_is_refused_and_nothing_is_attached(
    client: NotionClient,
) -> None:
    upload_id = uploaded(client)
    with pytest.raises(NotionHTTPError) as refused:
        client.patch_page(PAGE, field(by_id(upload_id, "report.pdf"), {"name": "old.pdf"}))
    assert refused.value.status == 400
    assert "files[1].file should be defined" in (refused.value.message or "")
    assert client.get_page(PAGE)["properties"]["Files"]["files"] == []
    assert client.get_file_upload(upload_id)["expiry_time"] is not None
