"""A file of the user's disk put at the end of a page: `attach_file`.

The call goes as an agent makes it: to a real server over stdio, which reads the
file, and from it over a real socket to the daemon of `daemon.py` before the fake
Notion. Every id, name and value is invented.
"""

from __future__ import annotations

import errno
import hashlib
import json
import socket
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

import pytest
from daemon import (
    DS_OTHER,
    O21,
    P1,
    P2,
    PROFILES,
    Daemon,
    page_id,
    sending_breaks,
    writes_waiting,
)
from fake_notion import FakeNotion
from mcp import types
from support import link_hash
from test_body import block
from test_read_body import _put
from test_server_write import Session, _config, _payload, _refusal, _session
from test_write_accounts import ME, STRANGER, _accounts, _owned_by
from test_write_two_turns import _done, _reached, _until, held  # noqa: F401 - a fixture

from trove import write_access, write_protocol
from trove.errors import ConfigInvalid
from trove.profiles import parse
from trove.settings import load_settings
from trove.sync import write_socket, writes
from trove.write_base import Refused

PDF = b"%PDF-1.7 the third quarter\n"


@pytest.fixture
def folder(daemon: Daemon) -> Path:
    """The folder the profile `sender` may send files from, with a file in it."""
    folder = daemon.root / "reports"
    folder.mkdir()
    (folder / "q3.pdf").write_bytes(PDF)
    daemon.profiles_path.write_text(PROFILES + _sender(folder))
    return folder


def _sender(folder: Path) -> str:
    """The profile `sender`, as the file gives it."""
    return f"""
[profiles.sender]
write = ["example_db"]
upload_from = ["{folder}"]
"""


def _tools(daemon: Daemon, profile: str = "") -> set[str]:
    """The tools offered to a session whose launcher names `profile`, or none."""
    async def body(s: Session) -> dict[str, types.Tool]:
        return await s.tools()

    return set(_session(_config(daemon), body, TROVE_PROFILE=profile))


def _attach(daemon: Daemon, path: Path | str, page: str = P1, profile: str = "sender",
            **arguments: Any) -> types.CallToolResult:
    async def body(s: Session) -> types.CallToolResult:
        return await s.call("attach_file", path=str(path), page_id=page, **arguments)

    return _session(_config(daemon), body, TROVE_PROFILE=profile)


def _described(**changed: Any) -> dict[str, Any]:
    """The request the server sends for `q3.pdf`, to the daemon itself."""
    return {"op": "attach_file", "profile": "sender", "page_id": P1, "name": "q3.pdf",
            "size": len(PDF), "sha256": hashlib.sha256(PDF).hexdigest(), "dry_run": True,
            **changed}


class Sender:
    """A program that sends a file to the daemon by its socket, as the server does."""

    def __init__(self, daemon: Daemon, **changed: Any) -> None:
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.settimeout(30)
        self._sock.connect(str(daemon.socket_path))
        self._lines = self._sock.makefile("rb")
        self.send(write_protocol.json_line(_described(**{"dry_run": False, **changed})))

    def send(self, data: bytes) -> None:
        self._sock.sendall(data)

    def heard(self) -> dict[str, Any]:
        return json.loads(self._lines.readline())

    def leave(self) -> None:
        self._lines.close()
        self._sock.close()


@pytest.fixture
def sender(daemon: Daemon, folder: Path) -> Iterator[Any]:
    """`sender(**changed)`: a file described to the daemon, no byte of it sent yet."""
    made: list[Sender] = []

    def start(**changed: Any) -> Sender:
        made.append(Sender(daemon, **changed))
        return made[-1]

    yield start
    for one in made:
        one.leave()


def _uploads(daemon: Daemon) -> list[tuple[str, str]]:
    """The requests that write sent to Notion for a file, in order, ids left out."""
    return [(m, "send" if p.endswith("/send") else p.rpartition("/")[2])
            for m, p in daemon.sent()]


ALL_SENT = [("POST", "file_uploads"), ("POST", "send"), ("PATCH", "children")]


def _nothing_put(daemon: Daemon, answer: dict[str, Any], code: str) -> dict[str, Any]:
    """The call was refused `code`, said that the page has nothing of it, and its row did
    not end as a write that may have landed. That row."""
    assert (answer["ok"], answer["code"]) == (False, code), answer
    assert "nothing was " in answer["error"] and "may have landed" not in answer["error"], answer
    row = daemon.writes()[-1]
    assert row["id"] == answer["write_id"] and row["state"] in ("refused", "failed"), row
    assert "landed" not in (row["reason"] or ""), row
    assert daemon.fake.block_ids(P1) == []
    return row


# -- who is offered the tool ---------------------------------------------------


def test_the_tool_is_offered_with_a_folder_to_send_from(daemon: Daemon, folder: Path) -> None:
    assert "attach_file" in _tools(daemon, "sender")


def test_without_a_folder_there_is_no_such_tool(daemon: Daemon, folder: Path) -> None:
    async def body(s: Session) -> tuple[set[str], str, str]:
        arguments = {"path": str(folder / "q3.pdf"), "page_id": P1}
        return (set(await s.tools()), _refusal(await s.call("attach_file", **arguments)),
                _refusal(await s.call("no_such_tool", **arguments)))

    tools, said, unknown = _session(_config(daemon), body, TROVE_PROFILE="editor")

    assert "update_page" in tools and "attach_file" not in tools
    # The words of a tool never served: nothing of the call was looked at, its file least.
    assert said == unknown.replace("no_such_tool", "attach_file")
    assert daemon.writes() == [] and daemon.requests() == []


@pytest.mark.parametrize("level", ["comment", "delete"])
def test_a_folder_without_the_right_to_write_gives_no_tool(
    daemon: Daemon, folder: Path, level: str
) -> None:
    daemon.profiles_path.write_text(
        f'[profiles.sender]\n{level} = ["example_db"]\nupload_from = ["{folder}"]\n')

    offered = _tools(daemon, "sender")
    assert "query" in offered and "attach_file" not in offered


def test_the_right_and_the_folder_of_two_profiles_give_no_tool(
    daemon: Daemon, folder: Path
) -> None:
    """With no profile named by the launcher the list offers the most that the profiles
    with roots allow: here one may write, and the other may send files."""
    one, two = daemon.root / "one", daemon.root / "two"
    text = (f'[profiles.one]\nwrite = ["example_db"]\nroots = ["{one}"]\n'
            f'[profiles.two]\ncomment = ["example_db"]\nupload_from = ["{folder}"]\n'
            f'roots = ["{two}"]\n')
    daemon.profiles_path.write_text(text)
    apart = _tools(daemon)
    daemon.profiles_path.write_text(text.replace("comment", "write"))

    assert {"update_page", "add_comment"} <= apart and "attach_file" not in apart
    assert "attach_file" in _tools(daemon)


@pytest.mark.parametrize("written, said", [
    ('"~/reports"', "must be a list of strings"),
    ("[1]", "must be a list of strings"),
    ('["reports"]', "is not an absolute path"),
    ('[""]', "is not an absolute path"),
])
def test_a_folder_not_written_as_a_path_is_an_error_of_the_file(written: str, said: str) -> None:
    with pytest.raises(ConfigInvalid, match=f"upload_from .*{said}"):
        parse(f"[profiles.sender]\nupload_from = {written}\n", ["example_db"], "profiles.toml")


# -- what may be sent, and where ------------------------------------------------


def test_a_file_outside_the_folders_is_forbidden_and_the_daemon_hears_nothing(
    daemon: Daemon, folder: Path
) -> None:
    outside = daemon.root / "secret.txt"
    outside.write_text("not for Notion")

    said = _refusal(_attach(daemon, outside))

    assert said.startswith("forbidden: ") and "upload_from" in said
    assert daemon.writes() == [] and daemon.requests() == []


def test_the_folders_are_those_of_the_profile_the_call_is_made_by(
    daemon: Daemon, folder: Path
) -> None:
    """The list offers what any profile with roots allows; the call goes by its own."""
    here, there = daemon.root / "here", daemon.root / "there"
    here.mkdir()
    daemon.profiles_path.write_text(
        f'[profiles.one]\nwrite = ["example_db"]\nroots = ["{here}"]\n'
        f'[profiles.two]\nwrite = ["example_db"]\nupload_from = ["{folder}"]\n'
        f'roots = ["{there}"]\n')

    async def body(s: Session) -> types.CallToolResult:
        return await s.call("attach_file", path=str(folder / "q3.pdf"), page_id=P1)

    said = _refusal(_session(_config(daemon), body, cwd=here))

    assert said.startswith("forbidden: ") and "upload_from" in said
    assert daemon.writes() == []


def test_a_profile_file_spoiled_once_the_profile_is_chosen_is_said_to_be_so(
    daemon: Daemon, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file is read for the profile and again for its folders: an edit that comes
    between the two is refused as one that came before both."""
    settings = load_settings(_config(daemon))
    access = write_access.Access.from_env(
        settings, {write_access.PROFILE_ENV: "sender"}, lambda: [s.name for s in settings.sources])
    choice = access.choice

    def spoiled_after() -> write_access.Choice:
        chosen = choice()
        daemon.profiles_path.write_text("[profiles.sender")
        return chosen

    monkeypatch.setattr(access, "choice", spoiled_after)

    with pytest.raises(Refused) as refused:
        access.send_file("attach_file", str(folder / "q3.pdf"), {"page_id": P1})

    assert refused.value.code == "config_invalid"
    assert str(daemon.profiles_path) in refused.value.message
    assert daemon.writes() == []


def test_a_dry_run_says_what_would_be_done_and_writes_nothing(
    daemon: Daemon, fake: FakeNotion, folder: Path
) -> None:
    answer = _payload(_attach(daemon, folder / "q3.pdf", dry_run=True))

    [row] = daemon.writes()
    assert answer == {"ok": True, "dry_run": True, "write_id": row["id"], "page_id": P1,
                      "name": "q3.pdf", "size": len(PDF), "block": "pdf", "created": True}
    assert (row["op"], row["state"], row["target_id"], row["collection"]) == (
        "attach_file", "dry_run", P1, "example_db")
    assert json.loads(row["after_json"]) == {"name": "q3.pdf", "size": len(PDF)}
    # Where the file lies on the user's disk is told to no one.
    assert str(folder) not in json.dumps(row)
    assert {method for method, *_ in daemon.requests()} == {"GET"}


@pytest.mark.parametrize("page, code", [
    (O21, "forbidden"),
    (page_id(999), "unknown_collection"),
    ("no-id", "invalid_value"),
])
def test_a_page_the_profile_may_not_write_is_refused(
    daemon: Daemon, folder: Path, page: str, code: str
) -> None:
    said = _refusal(_attach(daemon, folder / "q3.pdf", page, dry_run=True))

    assert said.startswith(f"{code}: ")
    [row] = daemon.writes()
    assert (row["op"], row["state"], row["reason"]) == ("attach_file", "refused", code)


# -- the daemon by itself ---------------------------------------------------------


def test_the_daemon_takes_no_file_of_a_profile_that_names_no_folder(
    daemon: Daemon, folder: Path
) -> None:
    answer = daemon.call(**_described(profile="editor"))

    assert (answer["ok"], answer["code"]) == (False, "forbidden")
    assert "upload_from" in answer["error"]
    assert daemon.requests() == []


@pytest.mark.parametrize("changed", [
    {"name": None}, {"name": 7}, {"name": ""}, {"name": "a/q3.pdf"}, {"name": "id_rsa"},
    {"name": "q3\n.pdf"}, {"name": "q\ud800.pdf"},
    {"size": 0}, {"size": -1}, {"size": 20 * 2**20 + 1}, {"size": True}, {"size": "9"},
    {"sha256": None}, {"sha256": "ab"}, {"sha256": "g" * 64}, {"sha256": "A" * 64},
    {"sha256": "a" * 65}, {"sha256": "a" * 64 + "\n"},
    {"path": "/etc/q3.pdf"},
])
def test_the_daemon_holds_the_description_of_a_file_to_its_form(
    daemon: Daemon, folder: Path, changed: dict[str, Any]
) -> None:
    answer = daemon.call(**_described(**changed))

    assert (answer["ok"], answer["code"]) == (False, "invalid_value"), answer
    # What was wrong is named, and no operation unknown to the daemon is.
    assert next(iter(changed)) in answer["error"]
    assert daemon.requests() == []


@pytest.mark.parametrize("name", [
    "q" * 900_000 + ".pdf", "." + "q" * 900_000, "q\n" * 300_000, "é" * 449 + ".pdf",
], ids=["long", "hidden", "of many lines", "long in bytes alone"])
def test_a_name_past_the_limit_is_refused_and_not_said_again(
    daemon: Daemon, folder: Path, name: str
) -> None:
    answer = daemon.call(**_described(name=name))

    assert (answer["ok"], answer["code"]) == (False, "invalid_value"), answer
    assert "name" in answer["error"] and "900 bytes" in answer["error"]
    assert len(answer["error"]) < 200 and daemon.requests() == []


def test_a_hidden_name_is_refused_by_the_daemon_too(daemon: Daemon, folder: Path) -> None:
    assert daemon.call(**_described(name=".q3.pdf"))["code"] == "forbidden"
    assert daemon.requests() == []


# -- a file put on a page -------------------------------------------------------------


@pytest.mark.parametrize(("name", "kind"), [
    ("q3.pdf", "pdf"), ("Schéma 1.PNG", "image"), ("talk.mp3", "audio"), ("demo.mp4", "video"),
    ("notes.txt", "file"),
])
def test_the_file_is_the_last_block_of_the_page(
    daemon: Daemon, fake: FakeNotion, folder: Path, name: str, kind: str
) -> None:
    above = block("paragraph", "what was there")
    _put(fake, P1, [above])
    data = bytes(range(256)) * 700 + name.encode()  # more than one read of the socket
    (folder / name).write_bytes(data)

    answer = _payload(_attach(daemon, folder / name))

    first, last = fake.block_ids(P1)
    [row] = daemon.writes()
    assert answer == {"ok": True, "write_id": row["id"], "created": True, "block_id": last}
    assert first == above["id"]
    body = fake._children[P1][-1]
    upload_id = json.loads(row["after_json"])["upload_id"]
    kept = fake.upload(upload_id)
    # Notion has `_` for a blank in the name of an upload, and no accented letter.
    uploaded_as = name.replace(" ", "_").replace("\u00e9", "")
    assert (body["type"], kept["data"], kept["filename"]) == (kind, data, uploaded_as)
    assert (row["op"], row["state"], row["collection"]) == ("attach_file", "done", "example_db")
    # No link to the file, nor its folder: only what a repeat and a revert ask for.
    assert json.loads(row["after_json"]) == {
        "name": name, "size": len(data), "upload_id": upload_id, "block_id": last,
        "path_hash": link_hash(body[kind]),
        # Of the block of a `file` alone: that it was sent with the name.
        **({"sent_named": True} if kind == "file" else {})}
    assert _uploads(daemon) == ALL_SENT


def test_the_name_is_the_one_the_disk_has_not_the_one_the_call_gives(
    daemon: Daemon, fake: FakeNotion, folder: Path
) -> None:
    (folder / "cafe\u0301.png").write_bytes(PDF)

    tried = _payload(_attach(daemon, folder / "cafe\u0301.png", dry_run=True))
    _payload(_attach(daemon, folder / "cafe\u0301.png"))

    assert (tried["name"], tried["block"]) == ("caf\u00e9.png", "image")
    kept = json.loads(daemon.writes()[-1]["after_json"])
    assert kept["name"] == "caf\u00e9.png"
    assert fake.upload(kept["upload_id"])["part"][0] == "caf\u00e9.png"


def test_the_case_of_the_name_is_that_of_the_disk(
    daemon: Daemon, fake: FakeNotion, folder: Path
) -> None:
    if not (folder / "Q3.PDF").exists():
        pytest.skip("the file system tells the cases apart")

    _payload(_attach(daemon, folder / "Q3.PDF"))

    kept = json.loads(daemon.writes()[-1]["after_json"])
    assert kept["name"] == fake.upload(kept["upload_id"])["filename"] == "q3.pdf"


def test_the_row_says_no_request_went_until_the_one_that_puts_the_file(
    daemon: Daemon, fake: FakeNotion, folder: Path
) -> None:
    """What a daemon stopped in the middle leaves: whether the page may have the file."""
    seen: list[dict[str, Any]] = []
    for method in ("POST", "PATCH"):
        fake.slow(method, lambda: seen.append(daemon.writes()[-1]))

    _payload(_attach(daemon, folder / "q3.pdf"))

    assert [row["state"] for row in seen] == ["pending"] * 3
    create, send, put = (json.loads(row["after_json"]) for row in seen)
    assert create == send == {"name": "q3.pdf", "size": len(PDF), "unsent": True}
    assert put == {"name": "q3.pdf", "size": len(PDF), "upload_id": put["upload_id"]}


# -- the limit of the plan ------------------------------------------------------------


@pytest.mark.parametrize("dry_run", [True, False])
def test_a_file_past_the_limit_of_the_plan_is_refused_before_it_is_taken(
    daemon: Daemon, fake: FakeNotion, folder: Path, dry_run: bool
) -> None:
    fake.upload_limit = 10

    said = _refusal(_attach(daemon, folder / "q3.pdf", dry_run=dry_run))

    assert said.startswith("invalid_value: ")
    assert f"{len(PDF)} bytes" in said and "10 bytes" in said and "plan" in said
    assert daemon.sent() == [] and daemon.writes()[-1]["state"] == "refused"


def test_the_limit_is_asked_once_and_again_only_for_a_file_past_it(
    daemon: Daemon, fake: FakeNotion, folder: Path
) -> None:
    fake.upload_limit = len(PDF) - 1
    refused = daemon.call(**_described())
    fake.upload_limit = len(PDF)  # a larger plan was bought since
    taken = daemon.call(**_described())
    after = daemon.call(**_described())

    assert (refused["ok"], taken["ok"], after["ok"]) == (False, True, True)
    assert fake.users_me == 2


@pytest.mark.parametrize("said", [None, "10", True, 0, -1])
def test_a_limit_notion_does_not_say_is_the_one_of_a_file_sent_whole(
    daemon: Daemon, fake: FakeNotion, folder: Path, said: Any
) -> None:
    fake.upload_limit = said

    assert daemon.call(**_described())["ok"] is True


@pytest.mark.parametrize("bot", ["a bot", [], {"workspace_limits": "5 MiB"},
                                 {"workspace_limits": [5]}])
def test_a_limit_notion_tells_in_another_form_is_not_known(
    daemon: Daemon, fake: FakeNotion, folder: Path, bot: Any
) -> None:
    fake.fail("/users/me", 200, times=1, raw=json.dumps({"object": "user", "bot": bot}).encode())

    answer = daemon.call(**_described(size=write_protocol.UPLOAD_MAX))

    assert answer["ok"] is True, answer


# -- the bytes ------------------------------------------------------------------------


def test_the_daemon_asks_for_the_bytes_and_takes_no_more_than_were_described(
    daemon: Daemon, fake: FakeNotion, sender: Any
) -> None:
    one = sender()
    asked = one.heard()
    one.send(PDF + b"and more")

    answer = one.heard()

    assert asked == {"go": True} and answer["ok"] is True, answer
    [block_id] = fake.block_ids(P1)
    assert block_id == answer["block_id"]
    [row] = daemon.writes()
    assert fake.upload(json.loads(row["after_json"])["upload_id"])["data"] == PDF


def test_bytes_that_are_not_those_described_are_not_sent_to_notion(
    daemon: Daemon, sender: Any
) -> None:
    one = sender()
    one.heard()
    one.send(PDF[::-1])

    _nothing_put(daemon, answer := one.heard(), "invalid_value")
    assert "sha256" in answer["error"]
    assert daemon.sent() == []


def test_a_file_cut_off_on_its_way_leaves_nothing_and_holds_nobody(
    daemon: Daemon, folder: Path, sender: Any
) -> None:
    one = sender()
    one.heard()
    one.send(PDF[:9])
    one.leave()
    _until(daemon.writes, "the row of the call cut off")

    [row] = daemon.writes()
    assert (row["state"], row["reason"]) == ("refused", "invalid_value")
    assert daemon.sent() == []
    assert _payload(_attach(daemon, folder / "q3.pdf"))["created"] is True


def test_a_file_that_comes_too_slowly_is_given_up_whatever_each_read_takes(
    daemon: Daemon, sender: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(write_socket, "RECEIVE_S", 0.3)
    one = sender()
    one.heard()
    began = time.monotonic()
    with suppress(ConnectionError):  # it stops listening before the last of them
        for n in range(len(PDF)):
            one.send(PDF[n:n + 1])
            time.sleep(0.05)

    answer = one.heard()

    _nothing_put(daemon, answer, "invalid_value")
    assert f"of {len(PDF)} bytes" in answer["error"] and "0.3 s" in answer["error"]
    assert time.monotonic() - began < 5
    assert daemon.sent() == []


def test_a_refusal_given_while_a_file_is_sent_is_told_where_the_connection_is_there_no_more(
    daemon: Daemon, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As macOS may say it to one that still sends."""
    monkeypatch.setattr(write_socket, "RECEIVE_S", 0.3)
    sending_breaks(monkeypatch, after=1, by=OSError(errno.ENOTCONN, "Socket is not connected"))

    answer = write_access.ask(daemon.socket_path, _described(dry_run=False), reading=False,
                              op="attach_file", data=PDF)

    _nothing_put(daemon, answer, "invalid_value")
    assert f"0 of {len(PDF)} bytes" in answer["error"], answer


def test_a_sender_that_falls_silent_is_waited_for_no_longer_than_the_time_of_the_file(
    daemon: Daemon, sender: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One read alone may take all of it: the timeout of the connection is longer."""
    monkeypatch.setattr(write_socket, "RECEIVE_S", 0.3)
    one = sender()
    one.heard()
    one.send(PDF[:9])
    began = time.monotonic()

    assert "0.3 s" in one.heard()["error"]
    assert time.monotonic() - began < write_socket.READ_TIMEOUT_S / 2


def test_what_comes_after_the_bytes_of_a_file_sent_in_parts_is_not_read(
    daemon: Daemon, sender: Any
) -> None:
    one = sender()
    one.heard()
    one.send(PDF[:9])
    time.sleep(0.5)  # it took them, and waits for the rest
    one.send(PDF[9:] + b"more")

    assert one.heard()["ok"] is True


def test_a_file_cut_off_is_not_said_to_have_come_too_slowly(daemon: Daemon, sender: Any) -> None:
    """The row keeps no words, so they are asked of a sender that still listens."""
    one = sender()
    one.heard()
    one.send(PDF[:9])
    one._sock.shutdown(socket.SHUT_WR)

    said = one.heard()["error"]

    assert f"9 of {len(PDF)} bytes" in said and "before the connection was closed" in said, said


@pytest.mark.parametrize("comes", [PDF, PDF[:9]], ids=["whole", "in part"])
def test_the_connection_has_its_own_timeout_back_once_the_file_came_or_did_not(
    daemon: Daemon, sender: Any, monkeypatch: pytest.MonkeyPatch, comes: bytes
) -> None:
    """The answer is written by it: the rest of the time of the file may be next to none."""
    monkeypatch.setattr(write_socket, "RECEIVE_S", 1.0)
    real, left = write_socket._Server.answer, []

    def answer(self: Any, line: bytes, peer: int | None, receive: Any) -> dict[str, Any]:
        said = real(self, line, peer, receive)
        left.append(receive.__self__.connection.gettimeout())
        return said

    monkeypatch.setattr(write_socket._Server, "answer", answer)
    one = sender()
    one.heard()
    one.send(comes)

    assert one.heard()["ok"] is (comes == PDF)
    assert left == [write_socket.READ_TIMEOUT_S]


def test_a_daemon_that_stops_does_not_wait_for_a_file_that_does_not_come(
    daemon: Daemon, sender: Any
) -> None:
    one = sender()
    one.heard()
    one.send(PDF[:9])
    time.sleep(0.5)  # it took them, and waits for the rest
    began = time.monotonic()

    daemon.server.close()

    assert time.monotonic() - began < write_socket.RECEIVE_S / 4
    answer = one.heard()
    _nothing_put(daemon, answer, "sync_down")
    assert "stopping" in answer["error"] and daemon.sent() == []


def test_a_daemon_already_stopping_as_it_comes_to_the_file_does_not_wait_for_it(
    daemon: Daemon, sender: Any, held: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """There was no connection to end as it began to stop: the call was not there yet."""
    monkeypatch.setattr(write_socket, "RECEIVE_S", 10.0)
    release = held(f"/pages/{P1}$")
    one = sender()
    _until(lambda: _reached(daemon, "GET", f"/pages/{P1}"), "the page is read")
    closing = threading.Thread(target=daemon.server.close)
    closing.start()
    _until(lambda: daemon.server._server.stopping, "the server stops")
    began = time.monotonic()
    release.set()

    assert one.heard() == write_protocol.GO
    answer = one.heard()
    closing.join(20)

    assert time.monotonic() - began < write_socket.RECEIVE_S / 2 and not closing.is_alive()
    _nothing_put(daemon, answer, "sync_down")
    assert daemon.sent() == []


def test_a_sender_told_no_hears_why_before_its_bytes_are_asked_for(sender: Any) -> None:
    one = sender(page_id=O21)

    assert one.heard()["code"] == "forbidden"


# -- beside other writes ----------------------------------------------------------------


def test_other_writes_go_while_a_file_is_uploaded(
    daemon: Daemon, fake: FakeNotion, sender: Any, held: Any  # noqa: F811
) -> None:
    release = held("/send$")
    one = sender()
    one.heard()
    one.send(PDF)
    _until(lambda: _reached(daemon, "POST", "/send"), "the file on its way to Notion")

    property_ = daemon.call(**{"profile": "wide", **_done(daemon, P1)})
    body = daemon.call(op="append_body", profile="wide", page_id=P1, markdown="beside",
                       expected_body_version=daemon.read_ok(P1)["body_version"])
    beside = fake.block_ids(P1)
    release.set()
    answer = one.heard()

    assert property_["ok"] is True and body["ok"] is True, (property_, body)
    assert len(beside) == 1
    assert fake.block_ids(P1) == [*beside, answer["block_id"]]


def test_files_go_one_at_a_time_and_the_next_is_not_asked_for(
    daemon: Daemon, sender: Any, held: Any  # noqa: F811
) -> None:
    release = held("/send$")
    first = sender()
    first.heard()
    first.send(PDF)
    _until(lambda: _reached(daemon, "POST", "/send"), "the file on its way to Notion")
    daemon.service._write_wait_s = 0.05

    second = sender(page_id=P2).heard()
    release.set()

    assert second["code"] == "busy" and "attach_file" in second["error"]
    assert first.heard()["ok"] is True


def test_the_file_waits_for_a_write_of_a_body_and_is_not_put_on_the_page_beside_it(
    daemon: Daemon, sender: Any
) -> None:
    daemon.service._write_wait_s = 0.05
    assert daemon.client.body_turn.acquire(0, holder="append_body")
    try:
        one = sender()
        one.heard()
        one.send(PDF)
        answer = one.heard()
    finally:
        daemon.client.body_turn.release()

    _nothing_put(daemon, answer, "busy")
    assert "append_body" in answer["error"]
    assert _uploads(daemon) == ALL_SENT[:2]
    again = sender()
    again.heard()
    again.send(PDF)
    assert again.heard()["ok"] is True


def test_the_file_waits_for_a_write_of_a_body_no_longer_than_its_call_has_time(
    daemon: Daemon, sender: Any, held: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    daemon.service._write_wait_s = 10.0
    release = held("/send$")
    one = sender()
    one.heard()
    one.send(PDF)
    _until(lambda: _reached(daemon, "POST", "/send"), "the file on its way to Notion")
    # What the page and the file need, and half a second to wait in.
    rest = write_protocol.call_seconds(gets=1, patches=1) + 0.5
    monkeypatch.setattr(write_protocol, "ANSWER_TIMEOUT_S",
                        write_protocol.ANSWER_MARGIN_S + rest)
    assert daemon.client.body_turn.acquire(0, holder="append_body")
    try:
        began = time.monotonic()
        release.set()
        answer = one.heard()
        waited = time.monotonic() - began
    finally:
        daemon.client.body_turn.release()

    assert waited < daemon.service._write_wait_s / 2
    _nothing_put(daemon, answer, "busy")
    assert "append_body" in answer["error"] and _uploads(daemon) == ALL_SENT[:2]


def test_a_page_moved_while_its_file_was_uploaded_gets_none(
    daemon: Daemon, fake: FakeNotion, sender: Any, held: Any  # noqa: F811
) -> None:
    release = held("/send$")
    one = sender()
    one.heard()
    one.send(PDF)
    _until(lambda: _reached(daemon, "POST", "/send"), "the file on its way to Notion")
    fake.page(P1)["parent"] = {"type": "data_source_id", "data_source_id": DS_OTHER}
    release.set()

    _nothing_put(daemon, one.heard(), "forbidden")
    assert _uploads(daemon) == ALL_SENT[:2]


def _written(change: Callable[[str], str]) -> Callable[..., None]:
    """The profile file rewritten as `change` makes it of the text of `sender`."""
    def take(daemon: Daemon, folder: Path, _patch: pytest.MonkeyPatch) -> None:
        daemon.profiles_path.write_text(PROFILES + change(_sender(folder)))
    return take


def _another_owner(_daemon: Daemon, _folder: Path, patch: pytest.MonkeyPatch) -> None:
    _owned_by(patch, lambda _st: STRANGER)


def _out_of_the_table(daemon: Daemon, _folder: Path, patch: pytest.MonkeyPatch) -> None:
    patch.setattr(daemon.service, "_accounts", _accounts({ME: ("wide",)}))


TAKEN = [
    pytest.param(_written(lambda text: text.replace('write = ["example_db"]', "")),
                 "forbidden", "sender", id="write"),
    pytest.param(_written(lambda text: text[:text.index("upload_from")]),
                 "forbidden", "upload_from", id="upload_from"),
    pytest.param(_written(lambda _text: ""), "config_invalid", "no profile", id="the profile"),
    pytest.param(_written(lambda _text: "[profiles.sender"), "config_invalid", "profiles.toml",
                 id="the file broken"),
    pytest.param(_another_owner, "forbidden", "may not write", id="the owner of the file"),
    pytest.param(_out_of_the_table, "forbidden", "may not write", id="the account"),
]


def _named(folder: str) -> Callable[..., None]:
    """The profile names `folder` in place of its own."""
    return _written(lambda text: f'{text[:text.index("upload_from")]}upload_from = ["{folder}"]\n')


# Of a file whose folder the request says, too.
TAKEN_OR_FOLDER = [
    *TAKEN, pytest.param(_named("/srv/reports"), "forbidden", "upload_from", id="the folder")]


@pytest.mark.parametrize("waits", ["for the upload", "for the turn of bodies"])
@pytest.mark.parametrize(("take", "code", "why"), TAKEN_OR_FOLDER)
def test_a_right_taken_back_while_the_file_is_on_its_way_stops_it(
    daemon: Daemon, fake: FakeNotion, folder: Path, held: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch, take: Callable[..., None], code: str, why: str, waits: str
) -> None:
    release = held("/send$")
    bodies = daemon.client.body_turn
    with ThreadPoolExecutor(1) as pool, monkeypatch.context() as patch:
        call = pool.submit(_attach, daemon, folder / "q3.pdf")
        # A server is started for the call: on a busy machine that takes seconds.
        _until(lambda: _reached(daemon, "POST", "/send"), "the file on its way to Notion", 60)
        if waits == "for the upload":
            take(daemon, folder, patch)
            release.set()
        else:
            assert bodies.acquire(0, holder="append_body")
            release.set()
            _until(lambda: writes_waiting(bodies), "the file waiting for the turn of bodies")
            take(daemon, folder, patch)
            bodies.release()
        said = _refusal(call.result(60))
        asked_by = daemon.service._profiles.load().sha

    assert said.startswith(f"{code}: ") and why in said, said
    assert "nothing was put on the page" in said and "may have landed" not in said
    assert _uploads(daemon) == ALL_SENT[:2] and fake.block_ids(P1) == []
    [row] = daemon.writes()
    assert (row["state"], row["reason"], row["profiles_sha"]) == ("failed", code, asked_by)
    assert json.loads(row["after_json"])["unsent"] is True
    # Every turn was given back: the next call goes, the right given again.
    daemon.profiles_path.write_text(PROFILES + _sender(folder))
    assert _payload(_attach(daemon, folder / "q3.pdf"))["ok"] is True


@pytest.mark.parametrize(("take", "code", "why"), TAKEN_OR_FOLDER)
def test_a_right_taken_back_while_notion_asks_to_wait_stops_the_file(
    daemon: Daemon, fake: FakeNotion, folder: Path, sender: Any,
    monkeypatch: pytest.MonkeyPatch, take: Callable[..., None], code: str, why: str
) -> None:
    with monkeypatch.context() as patch:
        fake.fail("/children$", 429, times=1, retry_after="1", method="PATCH",
                  then=lambda: take(daemon, folder, patch))
        answer = _sent(sender, folder=str(folder))
        refused_by = daemon.service._profiles.load().sha

    row = _nothing_put(daemon, answer, code)
    assert why in answer["error"], answer
    assert _uploads(daemon) == ALL_SENT  # the last one is the one Notion did not take
    assert (row["state"], row["reason"], row["profiles_sha"]) == ("failed", code, refused_by)


def test_the_row_names_the_profile_file_the_last_request_was_let_by(
    daemon: Daemon, fake: FakeNotion, folder: Path, sender: Any, held: Any  # noqa: F811
) -> None:
    """The one the call began with, too, put back meanwhile."""
    as_it_began = daemon.profiles_path.read_text()
    release = held("/send$")
    fake.fail("/children$", 429, times=1, retry_after="1", method="PATCH",
              then=lambda: daemon.profiles_path.write_text(as_it_began))
    one = sender()
    one.heard()
    one.send(PDF)
    _until(lambda: _reached(daemon, "POST", "/send"), "the file on its way to Notion")
    daemon.profiles_path.write_text(f"{as_it_began}\n# changed\n")
    release.set()

    assert one.heard()["ok"] is True
    sha = hashlib.sha256(as_it_began.encode()).hexdigest()
    assert daemon.writes()[-1]["profiles_sha"] == sha


def test_a_server_that_does_not_say_the_folder_sends_from_the_profile_that_names_another(
    daemon: Daemon, fake: FakeNotion, folder: Path, sender: Any, held: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch
) -> None:
    """One of 0.4.0, at work until its client is started again."""
    release = held("/send$")
    one = sender()
    assert one.heard() == write_protocol.GO
    one.send(PDF)
    _until(lambda: _reached(daemon, "POST", "/send"), "the file on its way to Notion")
    _named("/srv/reports")(daemon, folder, monkeypatch)
    release.set()

    answer = one.heard()

    assert answer["ok"] is True and fake.block_ids(P1) == [answer["block_id"]], answer


@pytest.mark.parametrize(("said", "code"), [
    ("/srv/reports", "forbidden"), (7, "invalid_value"), ("", "invalid_value")])
def test_a_folder_the_profile_does_not_name_is_refused_before_the_bytes(
    daemon: Daemon, folder: Path, sender: Any, said: Any, code: str
) -> None:
    answer = sender(folder=said).heard()

    assert (answer.get("ok"), answer.get("code")) == (False, code), answer
    assert "folder" in answer["error"] and daemon.sent() == []


def test_a_profile_file_changed_meanwhile_that_still_gives_the_right_stops_nothing(
    daemon: Daemon, fake: FakeNotion, folder: Path, sender: Any, held: Any  # noqa: F811
) -> None:
    release = held("/send$")
    one = sender()
    one.heard()
    one.send(PDF)
    _until(lambda: _reached(daemon, "POST", "/send"), "the file on its way to Notion")
    was = daemon.writes()[-1]["profiles_sha"]
    daemon.profiles_path.write_text(
        PROFILES + _sender(folder).replace('"example_db"', '"example_db", "other_db"'))
    release.set()

    answer = one.heard()

    assert answer["ok"] is True and fake.block_ids(P1) == [answer["block_id"]], answer
    # The row names the file the write was let by.
    sha = hashlib.sha256(daemon.profiles_path.read_bytes()).hexdigest()
    assert daemon.writes()[-1]["profiles_sha"] == sha != was


def test_an_upload_that_could_outlast_the_wait_for_the_answer_is_not_begun(
    daemon: Daemon, sender: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(write_protocol, "ANSWER_TIMEOUT_S", write_protocol.ANSWER_MARGIN_S + 50)

    _nothing_put(daemon, _sent(sender), "busy")

    assert daemon.sent() == []


def test_with_no_time_left_to_put_it_there_the_file_is_not_put(
    daemon: Daemon, sender: Any, held: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    release = held("/send$")
    one = sender()
    one.heard()
    one.send(PDF)
    _until(lambda: _reached(daemon, "POST", "/send"), "the file on its way to Notion")
    monkeypatch.setattr(write_protocol, "ANSWER_TIMEOUT_S", write_protocol.ANSWER_MARGIN_S + 2)
    release.set()

    _nothing_put(daemon, one.heard(), "busy")
    assert _uploads(daemon) == ALL_SENT[:2]


# -- what breaks on the way -------------------------------------------------------------


def _sent(sender: Any, **changed: Any) -> dict[str, Any]:
    one = sender(**changed)
    assert one.heard() == {"go": True}
    one.send(PDF)
    return one.heard()


@pytest.mark.parametrize(("path", "status", "applied", "said"), [
    ("/file_uploads$", 400, False, "HTTP 400"), ("/file_uploads$", 503, True, "lost"),
    ("/send$", 400, False, "HTTP 400"), ("/send$", 503, False, "lost"),
    ("/children$", 400, False, "HTTP 400"),
])
def test_what_notion_does_not_take_leaves_nothing_on_the_page(
    daemon: Daemon, fake: FakeNotion, sender: Any, path: str, status: int, applied: bool,
    said: str,
) -> None:
    fake.fail(path, status, times=1, applied=applied)

    answer = _sent(sender)

    _nothing_put(daemon, answer, "notion_error")
    assert said in answer["error"]
    assert _sent(sender)["ok"] is True


@pytest.mark.parametrize(("status", "said"), [(404, "HTTP 404"), (503, "HTTP 503")])
def test_an_upload_lost_that_notion_cannot_be_asked_about_puts_nothing_there(
    daemon: Daemon, fake: FakeNotion, sender: Any, status: int, said: str
) -> None:
    """The bytes may all be there: that is not known, and the file is not put on the page."""
    fake.fail("/send$", 503, times=1, applied=True)
    fake.fail("/file_uploads/[^/]+$", status, times=9, method="GET")

    answer = _sent(sender)

    _nothing_put(daemon, answer, "notion_error")
    assert "the upload of the file was lost" in answer["error"], answer
    assert "could not be asked whether it has the file" in answer["error"], answer
    assert said in answer["error"].partition("could not be asked")[2], answer
    fake.clear_failures()
    assert _sent(sender)["ok"] is True


@pytest.mark.parametrize("path", ["/file_uploads$", "/send$", "/children$"])
def test_a_request_notion_asks_to_wait_with_goes_again(
    daemon: Daemon, fake: FakeNotion, sender: Any, path: str
) -> None:
    fake.fail(path, 429, times=1, retry_after="1")

    answer = _sent(sender)

    assert answer["ok"] is True, answer
    assert fake.block_ids(P1) == [answer["block_id"]]


@pytest.mark.parametrize("path", ["/file_uploads$", "/send$", "/children$"])
def test_a_request_notion_keeps_asking_to_wait_with_is_refused(
    daemon: Daemon, fake: FakeNotion, sender: Any, path: str
) -> None:
    fake.fail(path, 429, times=9, retry_after="1")

    answer = _sent(sender)

    _nothing_put(daemon, answer, "notion_error")
    assert "rate_limited" in answer["error"]


@pytest.mark.parametrize("path", ["/file_uploads$", "/send$", "/children$"])
def test_a_wait_that_took_the_time_of_the_call_is_the_last(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    fake.fail(path, 429, times=1, retry_after="1", then=lambda: monkeypatch.setattr(
        write_protocol, "ANSWER_TIMEOUT_S", write_protocol.ANSWER_MARGIN_S + 2))

    _nothing_put(daemon, _sent(sender), "busy")

    assert daemon.sent()[-1][1].endswith(path.rstrip("$"))


@pytest.mark.parametrize("path", ["/file_uploads$", "/send$"])
def test_an_upload_that_could_outlast_the_wait_for_the_answer_is_not_begun_again(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """There is time to put the file on the page, but not to send it for as long as it may
    take: the caller would be gone before it is told that nothing was put there."""
    fake.fail(path, 429, times=1, retry_after="1", then=lambda: monkeypatch.setattr(
        write_protocol, "ANSWER_TIMEOUT_S", write_protocol.ANSWER_MARGIN_S + 50))

    _nothing_put(daemon, _sent(sender), "busy")

    assert daemon.sent()[-1][1].endswith(path.rstrip("$"))


UPLOAD = "00000000-0000-4000-a000-000000000001"


@pytest.mark.parametrize("created", [
    {"id": UPLOAD},
    {"id": UPLOAD, "content_type": None},
    {"id": UPLOAD, "content_type": "application/pdf\nX-Other: 1"},
    {"id": UPLOAD, "content_type": "application/pdf\n"},
    {"id": UPLOAD, "content_type": "pdf"},
    {"content_type": "application/pdf"},
    {"id": 7, "content_type": "application/pdf"},
    {"id": "../users/me", "content_type": "application/pdf"},
])
def test_an_upload_notion_does_not_tell_of_as_it_should_gets_no_bytes(
    daemon: Daemon, fake: FakeNotion, folder: Path, created: dict[str, Any]
) -> None:
    fake.fail("/file_uploads$", 200, times=1, raw=json.dumps(created).encode())

    said = _refusal(_attach(daemon, folder / "q3.pdf"))

    assert said.startswith("notion_error: ") and "nothing was put on the page" in said
    assert ("no content type" if created.get("id") == UPLOAD else "no id") in said
    assert "X-Other" not in said
    assert _uploads(daemon) == ALL_SENT[:1] and fake.block_ids(P1) == []
    [row] = daemon.writes()
    assert row["state"] == "failed" and json.loads(row["after_json"])["unsent"] is True


def test_a_bug_of_ours_before_the_file_is_put_there_says_that_it_is_not(
    daemon: Daemon, sender: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requests that write have gone by then, but none to the page."""
    def breaks() -> None:
        raise KeyError("a bug")

    monkeypatch.setattr(daemon.client, "look_if_paused", breaks)

    row = _nothing_put(daemon, _sent(sender), "internal_error")

    assert row["reason"] == "KeyError"
    assert _uploads(daemon) == ALL_SENT[:2]


def _slow(conn: socket.socket) -> None:
    while conn.recv(1 << 13):
        time.sleep(0.01)  # 5 MiB in over 6 s


def _stands(conn: socket.socket) -> None:
    conn.recv(1024)
    time.sleep(10)


def _refuses_early(conn: socket.socket) -> None:
    conn.recv(1024)
    conn.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 2\r\n\r\n{}")


@pytest.mark.parametrize(("meets", "timeout_s", "upload_s", "why"), [
    (_slow, 10.0, 2.0, "no whole answer in 2 s"), (_stands, 1.0, 60.0, "TimeoutError"),
    (_refuses_early, 10.0, 60.0, "network error"),
])
def test_bytes_notion_did_not_take_to_the_end_leave_nothing_on_the_page(
    daemon: Daemon, sender: Any, monkeypatch: pytest.MonkeyPatch,
    meets: Callable[[socket.socket], None], timeout_s: float, upload_s: float, why: str,
) -> None:
    """The limit of an upload ran out; the bytes stood still; Notion refused them unread and
    closed, its answer lost with the connection."""
    data = bytes(5 << 20)  # more than the system holds unsent
    client = daemon.client
    real = client.send_file_upload

    def serve() -> None:
        with suppress(OSError):
            conn, _ = listener.accept()
            with conn:
                meets(conn)

    def send(*args: Any) -> dict[str, Any]:
        with monkeypatch.context() as patch:
            patch.setattr(client, "_base_url", f"http://127.0.0.1:{listener.getsockname()[1]}/v1")
            patch.setattr(client, "_timeout_s", timeout_s)
            patch.setattr(client, "_upload_s", upload_s)
            return real(*args)

    with socket.create_server(("127.0.0.1", 0)) as listener:
        threading.Thread(target=serve, daemon=True).start()
        monkeypatch.setattr(client, "send_file_upload", send)
        one = sender(size=len(data), sha256=hashlib.sha256(data).hexdigest())
        assert one.heard() == {"go": True}
        one.send(data)
        answer = one.heard()

    _nothing_put(daemon, answer, "notion_error")
    assert "the upload of the file was lost" in answer["error"] and why in answer["error"]
    assert ("PATCH", "children") not in _uploads(daemon)


@pytest.mark.parametrize("fails", [
    {"status": 503, "applied": True}, {"status": 200, "applied": True, "raw": b"{}"},
], ids=["the answer lost", "an answer that names no block"])
def test_a_file_that_may_be_on_the_page_is_said_to_be_so(
    daemon: Daemon, fake: FakeNotion, sender: Any, fails: dict[str, Any]
) -> None:
    fake.fail("/children$", times=1, method="PATCH", **fails)
    fake.fail("/file_uploads/[^/]+$", 503, times=99, method="GET")

    answer = _sent(sender)

    assert (answer["ok"], answer["code"]) == (False, "outcome_unknown"), answer
    assert "may have landed: read the page" in answer["error"]
    [row] = daemon.writes()
    assert answer["write_id"] == row["id"] and row["state"] in ("unknown", "failed")
    # What a call that looks for it later asks Notion by.
    kept = json.loads(row["after_json"])
    assert fake.upload(kept["upload_id"])["data"] == PDF and "unsent" not in kept
    assert daemon.client.body_turn.acquire(0)
    daemon.client.body_turn.release()


@pytest.mark.parametrize("lost", [None, {"status": 503}, {"status": 200, "raw": b"{}"}],
                         ids=["put", "the answer lost", "an answer that names no block"])
def test_the_copy_of_the_body_is_read_anew_after_a_file_was_put_or_may_have_been(
    daemon: Daemon, fake: FakeNotion, sender: Any, lost: dict[str, Any] | None
) -> None:
    with daemon.conn:
        daemon.conn.execute("INSERT INTO body_queue(page_id, reason, queued_at) "
                            "VALUES (?, 'sweep', '2026-10-01T00:00:00.000Z')", (P1,))
    if lost:
        fake.fail("/children$", times=1, applied=True, method="PATCH", **lost)
        fake.fail("/file_uploads/[^/]+$", 503, times=99, method="GET")

    assert _sent(sender)["ok"] is (lost is None)

    queued = daemon.conn.execute("SELECT reason FROM body_queue WHERE page_id = ?", (P1,))
    assert queued.fetchone()[0] == "refresh"


# -- the server before another daemon ---------------------------------------------------


@contextmanager
def _daemon_that(path: Path, *answers: bytes) -> Iterator[list[bytes]]:
    """A daemon at `path` that takes one call: to its line, and then to what comes after
    each of `answers` but the last, it says the next one, and at the end it closes. What it
    was sent, by the answer it came before; the last, what came after them all."""
    got: list[bytes] = []

    def serve() -> None:
        conn, _ = listener.accept()
        with conn, conn.makefile("rb") as stream:
            got.append(stream.readline())
            for n, answer in enumerate(answers):
                conn.sendall(answer)
                if n + 1 < len(answers) or answer == write_protocol.json_line({"go": True}):
                    got.append(stream.read(len(PDF)))
            with suppress(OSError):  # the caller has left already
                conn.shutdown(socket.SHUT_WR)
            got.append(stream.read())

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        listener.listen()
        listener.settimeout(30)
        thread = threading.Thread(target=serve)
        thread.start()
        yield got
        thread.join(30)


def _attach_to(daemon: Daemon, folder: Path, *answers: bytes,
               **arguments: Any) -> tuple[str, list[bytes]]:
    """What the tool says before a daemon that answers so, and what that daemon was sent."""
    path = daemon.root / "other.sock"

    async def body(s: Session) -> types.CallToolResult:
        return await s.call("attach_file", path=str(folder / "q3.pdf"), page_id=P1,
                            **arguments)

    with _daemon_that(path, *answers) as got:
        said = _refusal(_session(_config(daemon, socket_path=path), body,
                                 TROVE_PROFILE="sender"))
    return said, got


def test_a_daemon_of_an_older_version_gets_no_byte_and_is_told_of(
    daemon: Daemon, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(writes, "OPS", tuple(op for op in writes.OPS if op != "attach_file"))
    older = daemon.service.handle({"op": "attach_file"}, None)
    assert older["error"].startswith("invalid_value: no operation 'attach_file'")

    spelled = f"{folder}/"
    _named(spelled)(daemon, folder, monkeypatch)

    said, (line, after) = _attach_to(daemon, folder, write_protocol.json_line(older))

    # Of where the file lies the daemon hears the folder alone, as the profile spells it.
    assert after == b"" and str(folder / "q3.pdf") not in line.decode()
    assert json.loads(line)["folder"] == spelled
    assert "older" in said and "update" in said and "nothing was sent" not in said


def test_a_daemon_that_knows_no_folder_of_a_file_is_told_to_be_older_too(
    daemon: Daemon, folder: Path, sender: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One of 0.4.0: it has the tool, and the request says more than it takes."""
    monkeypatch.setitem(writes.KEYS, "attach_file", writes.KEYS["attach_file"] - {"folder"})
    older = sender(folder=str(folder)).heard()
    assert older["error"] == "invalid_value: attach_file takes no folder"

    said, (_line, after) = _attach_to(daemon, folder, write_protocol.json_line(older))

    assert after == b"" and said == (
        "invalid_value: trove-sync is of an older version than this server and its attach_file "
        "takes no folder: update it and restart it; nothing was written")


def _may_be_there(said: str) -> None:
    """The tool says that the file may be on the page, and what a call again does."""
    assert said.startswith("outcome_unknown: ") and "see `list_writes`" in said, said
    assert "nothing was" not in said, said
    assert "idempotency_key" not in said, said  # the tool takes none
    assert "looked for on the page first" in said and "a second time" in said, said


def test_a_daemon_gone_before_it_asks_for_the_file_may_have_put_it_there(
    daemon: Daemon, folder: Path
) -> None:
    """It asks for no bytes where it puts there the upload of an earlier call."""
    said, (_line, after) = _attach_to(daemon, folder)

    _may_be_there(said)
    assert after == b""


@pytest.mark.parametrize("answers", [(), (b"not json\n",), (b'{"ok": false}\n',)],
                         ids=["closed", "not json", "no code"])
def test_a_dry_run_whose_answer_is_lost_wrote_nothing(
    daemon: Daemon, folder: Path, answers: tuple[bytes, ...]
) -> None:
    said, (_line, after) = _attach_to(daemon, folder, *answers, dry_run=True)

    assert said.startswith("sync_down: ") and "nothing was written" in said, said
    assert "landed" not in said and "`list_writes`" not in said, said
    assert after == b""


def test_a_daemon_gone_once_it_has_the_file_may_have_put_it_there(
    daemon: Daemon, folder: Path
) -> None:
    said, (_line, data, _after) = _attach_to(
        daemon, folder, write_protocol.json_line({"go": True}))

    _may_be_there(said)
    assert data == PDF


def test_a_daemon_that_stops_taking_the_file_is_heard_out(
    daemon: Daemon, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It refuses with bytes still on their way: the reason is what the tool says."""
    (folder / "q3.pdf").write_bytes(bytes(4 << 20))
    monkeypatch.setattr(write_socket, "RECEIVE_S", 0.0)

    said = _refusal(_attach(daemon, folder / "q3.pdf"))

    assert said.startswith("invalid_value: ") and f"of {4 << 20} bytes" in said
    assert daemon.sent() == []
