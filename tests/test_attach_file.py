"""A file of the user's disk put at the end of a page: `attach_file`.

The call goes as an agent makes it: to a real server over stdio, which reads the
file, and from it over a real socket to the daemon of `daemon.py` before the fake
Notion. Every id, name and value is invented.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from daemon import O21, P1, PROFILES, Daemon, page_id
from fake_notion import FakeNotion
from mcp import types
from test_server_write import Session, _config, _payload, _refusal, _session

from trove.errors import ConfigInvalid
from trove.profiles import parse

PDF = b"%PDF-1.7 the third quarter\n"


@pytest.fixture
def folder(daemon: Daemon) -> Path:
    """The folder the profile `sender` may send files from, with a file in it."""
    folder = daemon.root / "reports"
    folder.mkdir()
    (folder / "q3.pdf").write_bytes(PDF)
    daemon.profiles_path.write_text(PROFILES + f"""
[profiles.sender]
write = ["example_db"]
upload_from = ["{folder}"]
""")
    return folder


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

    assert "attach_file" not in _tools(daemon, "sender")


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


def test_a_dry_run_says_what_would_be_done_and_writes_nothing(
    daemon: Daemon, fake: FakeNotion, folder: Path
) -> None:
    answer = _payload(_attach(daemon, folder / "q3.pdf", dry_run=True))

    [row] = daemon.writes()
    assert answer == {"ok": True, "dry_run": True, "write_id": row["id"], "page_id": P1,
                      "name": "q3.pdf", "size": len(PDF), "block": "pdf"}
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


def test_a_hidden_name_is_refused_by_the_daemon_too(daemon: Daemon, folder: Path) -> None:
    assert daemon.call(**_described(name=".q3.pdf"))["code"] == "forbidden"
    assert daemon.requests() == []
