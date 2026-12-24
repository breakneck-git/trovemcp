"""Files sent to Notion: the client's create, send and read of a file upload, and
the uploads the fake Notion keeps, as live Notion answered them.

Every id, name and value is invented.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import pytest
from fake_notion import FakeNotion
from support import NOTION_VERSION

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


# -- what the fake does, as Notion did ---------------------------------------


def test_an_upload_expires_in_an_hour_until_it_is_attached(client: NotionClient) -> None:
    upload_id = uploaded(client)
    before = client.get_file_upload(upload_id)
    left = datetime.fromisoformat(before["expiry_time"]) - datetime.now(UTC)
    assert timedelta(minutes=58) < left <= timedelta(hours=1)

    client.append_block_children(PAGE, attached(upload_id))

    after = client.get_file_upload(upload_id)
    assert (after["status"], after["expiry_time"]) == ("uploaded", None)


def test_an_upload_past_its_hour_is_not_attached(fake: FakeNotion, client: NotionClient) -> None:
    upload_id = uploaded(client)
    fake.date = lambda: datetime.now(UTC) + timedelta(hours=2)

    assert client.get_file_upload(upload_id)["status"] == "expired"
    with pytest.raises(NotionHTTPError):
        client.append_block_children(PAGE, attached(upload_id))
    assert fake.block_ids(PAGE) == []


def test_a_second_send_is_refused(fake: FakeNotion, client: NotionClient) -> None:
    upload_id = uploaded(client)
    with pytest.raises(NotionHTTPError) as refused:
        client.send_file_upload(upload_id, "report.pdf", "application/pdf", b"other")
    assert refused.value.status == 400
    assert "must be in a `pending` status" in (refused.value.message or "")
    assert fake.upload(upload_id)["data"] == DATA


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
