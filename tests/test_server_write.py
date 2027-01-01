"""Writes as the agent meets them.

The server is a real process speaking the protocol over stdio; the daemon is
that of `daemon.py`, its socket served from this process, its sync
filled from the fake Notion. The server reads `TROVE_PROFILE` and
`TROVE_CALLER`, offers write tools by the profile file, passes a write to the
daemon's socket and reads the journal from the database, read only. Every
name and id is invented: `example_db`, `example_people`, `other_db`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socketserver
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO, cast

import pytest
from daemon import MAIN, OTHER, P1, P2, PEOPLE, PROFILES, T11, Daemon, page_id
from db_fixtures import ITEM_KEYS, settings_toml, spellings, write_toml
from fake_notion import FakeNotion, database_of
from mcp import ClientSession, MCPError, StdioServerParameters, types
from mcp.client import Client
from mcp.client.stdio import stdio_client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools import ToolManager
from pydantic import FileUrl
from test_body import block

from trove import body, write_access, write_tools
from trove.catalog import Catalog
from trove.errors import DatabaseBusy
from trove.notion import Stopped
from trove.profiles import TRASH_LEVEL, ProfileStore
from trove.server import Tools, build_server
from trove.settings import load_settings
from trove.sync import body_read, writes
from trove.write_access import Access
from trove.write_base import (
    Refused,
)
from trove.write_protocol import LATE_LIST, READ_OPS, json_line

# With [write] in trove.toml: read_body reads Notion through the daemon.
READ_TOOLS = {"describe", "query", "aggregate", "inspect_sync",
              "list_writes", "read_body", "list_comments", "list_templates"}
WRITE_TOOLS = {"update_page", "create_page", "append_body", "replace_body", "update_block",
               "delete_blocks", "add_comment",
               "apply_template", "apply_template_destructive", "update_page_destructive",
               "revert"}
CALLER = "nightly-job"


def _config(daemon: Daemon, *, write: bool = True, socket_path: Path | None = None) -> Path:
    text = settings_toml(daemon.root / "t.db", (MAIN, PEOPLE, OTHER))
    if write:
        text += write_toml(socket_path or daemon.socket_path, daemon.profiles_path)
    path = daemon.root / "trove.toml"
    path.write_text(text)
    return path


def _env(config: Path, **extra: str) -> dict[str, str]:
    env = {**os.environ, "TROVE_CONFIG": str(config), "TROVE_HOST": "example-host"}
    for key in ("TROVE_DB", "TROVE_PROFILE", "TROVE_CALLER"):
        env.pop(key, None)
    return {**env, **extra}


class Session:
    """One stdio session: the client, and the notifications it was sent."""

    def __init__(self, client: Any, changed: asyncio.Event) -> None:
        self.client = client
        self.changed = changed

    async def tools(self) -> dict[str, types.Tool]:
        return {t.name: t for t in (await self.client.list_tools()).tools}

    async def call(self, tool: str, **arguments: Any) -> types.CallToolResult:
        return await self.client.call_tool(tool, arguments)


class Roots:
    """The roots the client names when the server asks: `uris` (None answers
    with an error), after `delay` seconds."""

    def __init__(self, *uris: str, delay: float = 0.0) -> None:
        self.uris: list[str] | None = list(uris)
        self.delay = delay
        self.asked = 0

    async def answer(self, context: Any) -> types.ListRootsResult | types.ErrorData:
        self.asked += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.uris is None:
            return types.ErrorData(code=types.INTERNAL_ERROR, message="no roots here")
        # model_construct: a root of another scheme is sent as it is.
        return types.ListRootsResult(roots=[
            types.Root(uri=FileUrl(u)) if u.startswith("file:") else types.Root.model_construct(uri=u)
            for u in self.uris])


def _session(
    config: Path, body: Callable[[Session], Awaitable[Any]], *,
    roots: Roots | None = None, cwd: Path | None = None, protocol: str | None = None,
    errlog: TextIO | None = None, **env: str,
) -> Any:
    """A session of a client that names `roots`; without them it declares no
    roots at all. The server runs in `cwd`, by default the daemon's directory.
    The client opens with the initialize handshake (the server's stderr goes to
    `errlog`), or speaks `protocol` (one of 2026-07-28 on, where a server asks
    only inside a call)."""

    async def run() -> Any:
        changed = asyncio.Event()

        async def on_message(message: Any) -> None:
            if isinstance(message, types.ToolListChangedNotification):
                changed.set()

        params = StdioServerParameters(
            command=sys.executable, args=["-m", "trove.server"], env=_env(config, **env),
            cwd=cwd or config.parent,
        )
        if protocol is not None:
            async with Client(
                stdio_client(params), mode=protocol, message_handler=on_message,
                list_roots_callback=roots.answer if roots else None,
            ) as client:
                assert client.protocol_version == protocol
                return await body(Session(client, changed))
        async with (
            stdio_client(params, errlog=errlog or sys.stderr) as (read, write_),
            ClientSession(
                read, write_, message_handler=on_message,
                list_roots_callback=roots.answer if roots else None,
            ) as session,
        ):
            await session.initialize()
            return await body(Session(session, changed))

    return asyncio.run(run())


def _text(result: types.CallToolResult) -> str:
    """The text of a tool's answer: Trove answers with one text block."""
    (content,) = result.content
    assert isinstance(content, types.TextContent), content
    return content.text


def _payload(result: types.CallToolResult) -> dict[str, Any]:
    assert not result.is_error, _text(result)
    return json.loads(_text(result))


def _refusal(result: types.CallToolResult) -> str:
    assert result.is_error, _text(result)
    return _text(result)


@pytest.fixture
def daemon(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    d = Daemon(short_dir, fake)
    yield d
    d.close()


# -- 10. tools/list by profile ----------------------------------------------


def test_without_a_profile_no_write_tool_is_offered(daemon: Daemon) -> None:
    async def body(s: Session) -> dict[str, types.Tool]:
        return await s.tools()

    tools = _session(_config(daemon), body)

    assert set(tools) == READ_TOOLS
    assert all(t.annotations and t.annotations.read_only_hint for t in tools.values())


def test_without_a_profile_a_write_tool_is_no_tool_to_a_call(
    daemon: Daemon, fake: FakeNotion
) -> None:
    async def body(s: Session) -> list[str]:
        return [_refusal(await s.call(name)) for name in ("update_page", "no_such_tool")]

    write, unknown = _session(_config(daemon), body)

    assert write == unknown.replace("no_such_tool", "update_page")
    assert fake.patches() == [] and daemon.writes() == []


def test_without_a_profile_file_no_write_tool_is_registered(daemon: Daemon) -> None:
    """The second layer under the filter of the list: the server has no such tool
    at all. Read from the SDK's registry, past `_Server.list_tools`."""
    catalog = Catalog(daemon.settings, now=lambda: datetime.now(UTC))
    server = build_server(Tools(catalog, Access()))

    registered = {t.name for t in asyncio.run(MCPServer.list_tools(server))}

    assert registered and not registered & write_access.WRITE_TOOLS


def test_every_tool_of_the_write_module_is_hidden_without_the_right() -> None:
    """The list and a call hide the tools of `write_access.WRITE_TOOLS` alone: a
    tool registered with the write tools and left out of it would be served to all."""
    names: list[str] = []

    def tool(*, name: str, **_: Any) -> Callable[[Any], Any]:
        names.append(name)
        return lambda function: function

    write_tools.register(tool, cast(Any, None))

    assert set(names) == set(write_access.WRITE_TOOLS)


def test_a_profile_that_writes_is_offered_update_page(daemon: Daemon) -> None:
    async def body(s: Session) -> dict[str, types.Tool]:
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="editor")

    assert set(tools) == READ_TOOLS | WRITE_TOOLS
    annotations = tools["update_page"].annotations
    assert annotations is not None and annotations.read_only_hint is False
    assert set(tools["update_page"].input_schema["required"]) == {"page_id", "expected_version"}


def test_a_profile_with_no_level_is_offered_no_write_tool(daemon: Daemon) -> None:
    daemon.profiles_path.write_text(PROFILES + "\n[profiles.reader]\n")

    async def body(s: Session) -> dict[str, types.Tool]:
        return await s.tools()

    assert set(_session(_config(daemon), body, TROVE_PROFILE="reader")) == READ_TOOLS


def test_an_edit_of_the_profile_file_is_announced_as_list_changed(daemon: Daemon) -> None:
    narrowed = PROFILES.replace('[profiles.editor]\nwrite = ["example_db"]',
                                "[profiles.editor]")
    assert narrowed != PROFILES

    async def body(s: Session) -> list[Any]:
        seen = [set(await s.tools())]
        daemon.profiles_path.write_text(narrowed)
        _payload(await s.call("inspect_sync"))
        await asyncio.wait_for(s.changed.wait(), 5)
        seen.append(set(await s.tools()))
        s.changed.clear()
        daemon.profiles_path.write_text(PROFILES)
        _payload(await s.call("inspect_sync"))
        await asyncio.wait_for(s.changed.wait(), 5)
        seen.append(set(await s.tools()))
        return seen

    first, narrowed_set, widened = _session(_config(daemon), body, TROVE_PROFILE="editor")

    assert "update_page" in first
    assert "update_page" not in narrowed_set
    assert "update_page" in widened


def test_a_server_with_no_write_table_announces_no_change_at_its_first_call(
    daemon: Daemon,
) -> None:
    async def body(s: Session) -> bool:
        for _ in range(2):  # what the first had sent before its answer is here by the second's
            _payload(await s.call("inspect_sync"))
        return s.changed.is_set()

    assert _session(_config(daemon, write=False), body) is False


def test_the_tools_offered_at_the_start_are_those_found_then(daemon: Daemon) -> None:
    """The file edited since is a change to announce, not what the server started with."""
    catalog = Catalog(daemon.settings, now=lambda: datetime.now(UTC))
    access = Access.from_env(load_settings(_config(daemon)), {"TROVE_PROFILE": "editor"},
                             lambda: catalog.names)
    daemon.profiles_path.write_text(PROFILES.replace(
        '[profiles.editor]\nwrite = ["example_db"]', "[profiles.editor]"))

    assert "update_page" in access.offered_at_start()
    assert "update_page" not in access.tools()


def test_the_server_says_it_announces_tool_changes(daemon: Daemon) -> None:
    async def body(s: Session) -> Any:
        return s.client.initialize_result

    result = _session(_config(daemon), body, TROVE_PROFILE="editor")

    assert result.capabilities.tools is not None
    assert result.capabilities.tools.list_changed is True


def _start(config: Path, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "trove.server"], env=_env(config, **env),
        input="", check=False, capture_output=True, text=True, timeout=30,
    )


def test_a_profile_not_in_the_file_stops_the_server_at_start(daemon: Daemon) -> None:
    done = _start(_config(daemon), TROVE_PROFILE="nobody")

    assert done.returncode != 0
    assert "no profile 'nobody'" in done.stderr


def test_a_profile_without_a_write_table_stops_the_server_at_start(daemon: Daemon) -> None:
    done = _start(_config(daemon, write=False), TROVE_PROFILE="editor")

    assert done.returncode != 0
    assert "[write]" in done.stderr


def test_a_broken_profile_file_stops_the_server_at_start(daemon: Daemon) -> None:
    daemon.profiles_path.write_text("[profiles.editor\n")

    done = _start(_config(daemon), TROVE_PROFILE="editor")

    assert done.returncode != 0
    assert "profile" in done.stderr


# -- update_page through the daemon -----------------------------------------


def test_update_page_goes_through_the_daemon_and_the_journal_reads_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = daemon.version(P1)
    # A row of another page, which the journal of P1 leaves out.
    daemon.call(profile="editor", page_id=P2, expected_version=daemon.version(P2),
                properties={"Done": True}, dry_run=True)

    async def body(s: Session) -> tuple[dict, dict, dict, dict]:
        dry = _payload(await s.call(
            "update_page", page_id=P1, expected_version=version,
            properties={"Status": "Beta"}, dry_run=True,
        ))
        done = _payload(await s.call(
            "update_page", page_id=P1, expected_version=version,
            properties={"Status": "Beta", "Done": True},
        ))
        journal = _payload(await s.call("list_writes", page_id=P1.replace("-", "")))
        mine = _payload(await s.call("list_writes", caller=CALLER, limit=1))
        return dry, done, journal, mine

    dry, done, journal, mine = _session(
        _config(daemon), body, TROVE_PROFILE="editor", TROVE_CALLER=CALLER
    )

    assert dry["dry_run"] is True
    assert dry["notion_request"]["method"] == "PATCH"
    assert {"method", "path", "body"} <= set(dry["notion_request"])
    assert dry["version"] == version
    assert done["ok"] is True and done["page"]["Status"] == "Beta"
    assert ITEM_KEYS <= set(done["page"])
    assert done["diff"]["Done"] == [False, True]
    assert fake.patches() == [(f"/v1/pages/{P1}", {"properties": {
        "ests": {"select": {"name": "Beta"}}, "edon": {"checkbox": True},
    }})]
    rows = daemon.writes()
    assert [(r["state"], r["profile"], r["caller"]) for r in rows] == [
        ("dry_run", "editor", "test-caller"),
        ("dry_run", "editor", CALLER), ("done", "editor", CALLER),
    ]
    assert "freshness" in journal
    assert [w["id"] for w in journal["writes"]] == [done["write_id"], dry["write_id"]]
    latest = journal["writes"][0]
    assert latest["state"] == "done" and latest["target_id"] == P1
    assert latest["before"]["properties"]["ests"]["select"]["name"] == "Alpha"
    assert latest["after"]["properties"]["ests"]["select"]["name"] == "Beta"
    assert [w["id"] for w in mine["writes"]] == [done["write_id"]]


def test_the_journal_is_read_with_no_profile_whoever_wrote(daemon: Daemon) -> None:
    async def write(s: Session) -> dict[str, Any]:
        return _payload(await s.call("update_page", page_id=P1, properties={"Done": True},
                                     expected_version=daemon.version(P1)))

    async def read(s: Session) -> tuple[set[str], dict[str, Any]]:
        return set(await s.tools()), _payload(await s.call("list_writes"))

    done = _session(_config(daemon), write, TROVE_PROFILE="editor", TROVE_CALLER=CALLER)
    tools, journal = _session(_config(daemon), read)

    assert tools == READ_TOOLS
    assert [(row["id"], row["profile"], row["caller"]) for row in journal["writes"]] == [
        (done["write_id"], "editor", CALLER)]


def test_a_refusal_of_the_daemon_is_a_tool_error_led_by_its_code(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = daemon.version(P1)

    async def body(s: Session) -> str:
        return _refusal(await s.call(
            "update_page", page_id=P1, expected_version=version, properties={"Done": True},
        ))

    text = _session(_config(daemon), body, TROVE_PROFILE="bystander")

    assert text.startswith("forbidden: ")
    assert fake.patches() == []
    assert [r["state"] for r in daemon.writes()] == ["refused"]


def test_a_daemon_that_is_down_is_sync_down(daemon: Daemon, fake: FakeNotion) -> None:
    version = daemon.version(P1)
    config = _config(daemon)
    daemon.server.close()

    async def body(s: Session) -> str:
        return _refusal(await s.call(
            "update_page", page_id=P1, expected_version=version, properties={"Done": True},
        ))

    text = _session(config, body, TROVE_PROFILE="editor")

    assert text.startswith("sync_down: ") and "nothing was sent" in text, text
    assert fake.patches() == []
    assert daemon.writes() == []


def test_the_profile_file_is_read_again_before_a_call(daemon: Daemon) -> None:
    """A write after the file broke reaches the daemon, which refuses it:
    the server does not keep deciding by the file it started with."""
    version = daemon.version(P2)

    async def body(s: Session) -> str:
        daemon.profiles_path.write_text("[profiles.editor\n")
        return _refusal(await s.call(
            "update_page", page_id=P2, expected_version=version, properties={"Done": True},
        ))

    text = _session(_config(daemon), body, TROVE_PROFILE="editor")

    assert text.startswith("config_invalid: ")
    assert text.count("is not usable") == 1, text
    assert str(daemon.profiles_path) in text


def test_without_a_profile_update_page_called_by_name_writes_nothing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = daemon.version(P1)

    async def body(s: Session) -> str:
        return _refusal(await s.call(
            "update_page", page_id=P1, expected_version=version, properties={"Done": True},
        ))

    _session(_config(daemon), body)

    assert fake.patches() == []
    assert daemon.writes() == []


# -- a daemon that answers wrong ---------------------------------------------


class Stub:
    """A socket in place of the daemon's: it reads the request line and sends
    `reply`, then closes."""

    def __init__(self, path: Path, reply: bytes) -> None:
        self.requests: list[bytes] = []
        stub = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                stub.requests.append(self.rfile.readline())
                self.wfile.write(reply)

        self._server = socketserver.UnixStreamServer(str(path), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _stubbed(daemon: Daemon, reply: bytes, tool: str = "update_page",
             profile: str = "editor", **arguments: Any) -> tuple[str, Stub]:
    stub = Stub(daemon.root / "stub.sock", reply)
    asked = arguments or {"page_id": P1, "expected_version": "v",
                          "properties": {"Done": True}}
    try:
        async def body(s: Session) -> types.CallToolResult:
            return await s.call(tool, **asked)

        result = _session(
            _config(daemon, socket_path=daemon.root / "stub.sock"), body, TROVE_PROFILE=profile
        )
    finally:
        stub.close()
    assert result.is_error, result.content[0].text
    return result.content[0].text, stub


@pytest.mark.parametrize("reply", [b"", b"not json\n", b'{"ok": tr'])
def test_a_write_the_daemon_took_and_gave_no_answer_to_is_outcome_unknown(
    daemon: Daemon, reply: bytes
) -> None:
    """The call was sent: it may have landed, so it is not `sync_down`, which is
    a call that never left."""
    text, stub = _stubbed(daemon, reply, "append_body", page_id=P1, markdown="a line",
                          expected_body_version="v")

    assert len(stub.requests) == 1
    assert text.startswith("outcome_unknown: "), text
    assert "see `list_writes`" in text
    assert text.endswith("; a retry may do it twice"), text


@pytest.mark.parametrize("op", [op for op in writes.OPS if op not in READ_OPS])
def test_a_lost_answer_speaks_of_a_key_only_where_the_write_takes_one(
    short_dir: Path, op: str
) -> None:
    stub = Stub(short_dir / "stub.sock", b"")
    try:
        with pytest.raises(Refused) as lost:
            Access(profile="editor", socket_path=short_dir / "stub.sock").send(op, {})
    finally:
        stub.close()

    assert lost.value.code == "outcome_unknown"
    said = lost.value.message
    assert ("idempotency_key" in said) is ("idempotency_key" in writes.KEYS[op]), said
    if op == "add_comment":
        assert said.endswith("; a retry without idempotency_key adds a second one"), said


@pytest.mark.parametrize(("op", "way_on"), [
    ("update_page", "read the page before writing it again"),
    ("update_page_destructive", "read the page before writing it again"),
    ("revert", "revert the same write again: it looks first at what this one did"),
])
def test_a_lost_answer_says_what_to_do_next(short_dir: Path, op: str, way_on: str) -> None:
    stub = Stub(short_dir / "stub.sock", b"")
    try:
        with pytest.raises(Refused) as lost:
            Access(profile="editor", socket_path=short_dir / "stub.sock").send(op, {})
    finally:
        stub.close()

    said = lost.value.message
    assert said.endswith(f"; {way_on}; in a files property, {LATE_LIST}"), said


def _wrote_nothing(text: str) -> None:
    """The tool says so, and sends nobody to look for a write."""
    assert text.startswith("sync_down: ") and "nothing was written" in text, text
    assert "landed" not in text and "`list_writes`" not in text and "retry" not in text, text


@pytest.mark.parametrize("reply", [b"", b"not json\n", b'{"ok": tr', b'{"ok": false}\n'],
                         ids=["closed", "not json", "cut short", "no code"])
def test_a_dry_run_whose_answer_is_lost_wrote_nothing(daemon: Daemon, reply: bytes) -> None:
    text, stub = _stubbed(daemon, reply, page_id=P1, expected_version="v",
                          properties={"Done": True}, dry_run=True)

    assert len(stub.requests) == 1
    _wrote_nothing(text)


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(("tool", "arguments"), [
    ("create_page", {"parent": {"collection": "example_db"}, "properties": {"Name": "New"}}),
    ("append_body", {"page_id": P1, "markdown": "a line", "expected_body_version": "v"}),
    ("revert", {"write_id": 1}),
])
def test_only_a_dry_run_whose_answer_is_lost_is_said_to_have_written_nothing(
    daemon: Daemon, tool: str, arguments: dict[str, Any], dry_run: bool
) -> None:
    text, stub = _stubbed(daemon, b"", tool, **arguments, dry_run=dry_run)

    (sent,) = stub.requests
    assert json.loads(sent)["op"] == tool, sent
    if dry_run:
        _wrote_nothing(text)
    else:
        assert text.startswith("outcome_unknown: ") and "it may have landed" in text, text
        assert "nothing was" not in text, text


def test_a_page_made_without_a_key_whose_answer_is_lost_warns_of_a_second_page(
    daemon: Daemon,
) -> None:
    text, stub = _stubbed(daemon, b"", "create_page", parent={"collection": "example_db"},
                          properties={"Name": "Keyless"})

    assert len(stub.requests) == 1
    assert text.startswith("outcome_unknown: "), text
    assert "a retry without idempotency_key makes a second page; look under the parent " \
        "and in `list_writes` first" in text


def test_add_comment_passes_its_idempotency_key_to_the_daemon(daemon: Daemon) -> None:
    text, stub = _stubbed(daemon, b"", "add_comment", page_id=P1, text="a note",
                          idempotency_key="note-k")

    (sent,) = stub.requests
    assert json.loads(sent)["idempotency_key"] == "note-k", sent
    assert text.startswith("outcome_unknown: "), text


def test_a_write_answered_without_a_code_is_outcome_unknown(daemon: Daemon) -> None:
    text, stub = _stubbed(daemon, b'{"ok": false}\n')

    assert len(stub.requests) == 1
    assert text.startswith("outcome_unknown: "), text


def test_a_read_the_daemon_gave_no_answer_to_is_sync_down(daemon: Daemon) -> None:
    """A read lost is only lost: nothing to look for."""
    text, stub = _stubbed(daemon, b"", "read_body", page_id=P1, with_ids=True)

    assert len(stub.requests) == 1
    assert text.startswith("sync_down: "), text
    assert "nothing was read" in text


# Two tools of one level, `admin`: the first only reads.
VIEW_CALLS = [("list_views", {"collection": "example_db"}),
              ("create_view", {"collection": "example_db", "name": "Open", "type": "table"})]


@pytest.mark.parametrize("reply", [b"", b"not json\n", b'{"ok": tr', b'{"ok": false}\n'],
                         ids=["closed", "not json", "cut short", "no code"])
@pytest.mark.parametrize(("tool", "arguments"), VIEW_CALLS)
def test_of_the_tools_of_views_the_one_that_reads_is_lost_as_a_read(
    daemon: Daemon, tool: str, arguments: dict[str, Any], reply: bytes
) -> None:
    daemon.profiles_path.write_text(PROFILES + OWNER)

    text, stub = _stubbed(daemon, reply, tool, profile="owner", **arguments)

    (sent,) = stub.requests
    assert json.loads(sent)["op"] == tool, sent
    if tool == "list_views":
        assert text.startswith("sync_down: ") and "nothing was read" in text, text
        assert "landed" not in text and "`list_writes`" not in text and "retry" not in text, text
    else:
        assert text.startswith("outcome_unknown: ") and "it may have landed" in text, text
        assert "nothing was" not in text, text


@pytest.mark.parametrize("more", [{}, {"after": P1}], ids=["the first call", "the next one"])
def test_list_views_hands_the_daemon_the_after_it_was_given(
    daemon: Daemon, more: dict[str, Any]
) -> None:
    """Not given, it is not sent: a daemon too old to know it still answers."""
    daemon.profiles_path.write_text(PROFILES + OWNER)

    _text, stub = _stubbed(daemon, b"", "list_views", profile="owner",
                           collection="example_db", **more)

    (sent,) = stub.requests
    assert {k: v for k, v in json.loads(sent).items() if k == "after"} == more


@pytest.mark.parametrize(("tool", "arguments"), VIEW_CALLS)
def test_a_daemon_too_old_for_a_tool_of_views_read_or_wrote_nothing(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any]
) -> None:
    daemon.profiles_path.write_text(PROFILES + OWNER)
    monkeypatch.setattr(writes, "OPS", tuple(op for op in writes.OPS if op != tool))
    older = daemon.service.handle({"op": tool}, None)

    text, _stub = _stubbed(daemon, json_line(older), tool, profile="owner", **arguments)

    assert f"older version than this server and has no {tool}" in text, text
    assert text.endswith("nothing was read" if tool == "list_views" else "nothing was written")


@pytest.mark.parametrize(("tool", "arguments"), VIEW_CALLS)
def test_a_tool_of_views_with_the_daemon_down_says_what_did_not_happen(
    daemon: Daemon, tool: str, arguments: dict[str, Any]
) -> None:
    daemon.profiles_path.write_text(PROFILES + OWNER)
    config = _config(daemon)
    daemon.server.close()

    async def body(s: Session) -> str:
        return _refusal(await s.call(tool, **arguments))

    text = _session(config, body, TROVE_PROFILE="owner")

    assert text.startswith("sync_down: "), text
    assert text.endswith("nothing was read" if tool == "list_views" else "nothing was sent")


@pytest.mark.parametrize(("tool", "arguments"), VIEW_CALLS)
def test_a_tool_of_views_without_a_profile_is_forbidden_before_the_socket(
    daemon: Daemon, tool: str, arguments: dict[str, Any]
) -> None:
    """A read all the same: list_views needs the level `admin`, as the others do."""
    stub = Stub(daemon.root / "stub.sock", b'{"ok": true, "views": []}\n')
    try:
        access = Access(socket_path=daemon.root / "stub.sock")
        tools = Tools(Catalog(daemon.settings, now=lambda: datetime.now(UTC)), access)
        with pytest.raises(Refused) as refused:
            tools.admin(tool, **arguments)
    finally:
        stub.close()

    assert refused.value.code == "forbidden"
    assert stub.requests == []


# -- a page id that is no id ---------------------------------------------------

NO_PAGE_IDS = ["abc", P1[:-1], P1 + "0", f"urn:{P1[1:]}", f"[{P1}]", "{" + P1,
               P1 + "}", "", 7]


@pytest.mark.parametrize("spelled", spellings(P1))
def test_update_page_and_trash_page_take_a_page_id_however_spelled(
    daemon: Daemon, fake: FakeNotion, spelled: str
) -> None:
    """Read as the read tools read it; Notion and the journal get it as the API spells it."""
    daemon.profiles_path.write_text(PROFILES + CLEANER)

    updated = daemon.call(profile="editor", page_id=spelled,
                          expected_version=daemon.version(P1), properties={"Done": True})
    trashed = daemon.call(op="trash_page", profile="cleaner", page_id=spelled)

    assert updated["ok"] is True and trashed["ok"] is True, (updated, trashed)
    assert [path for path, _body in fake.patches()] == [f"/v1/pages/{P1}"] * 2
    assert [row["target_id"] for row in daemon.writes()] == [P1, P1]


@pytest.mark.parametrize("op", ["read_body", "list_comments"])
@pytest.mark.parametrize("spelled", spellings(P1))
def test_the_reads_through_the_daemon_take_a_page_id_however_spelled(
    daemon: Daemon, fake: FakeNotion, op: str, spelled: str
) -> None:
    """Notion is asked by the id as the API spells it, whatever the caller wrote."""
    start = len(fake.requests)
    answer = daemon.call(op=op, page_id=spelled)

    assert answer["ok"] is True, answer
    asked = [path for _m, path, _b, _h in fake.requests[start:]]
    assert asked and all(P1 in path for path in asked), asked


@pytest.mark.parametrize("spelled", spellings(P2))
def test_move_page_takes_a_page_id_however_spelled(
    daemon: Daemon, fake: FakeNotion, spelled: str
) -> None:
    daemon.profiles_path.write_text(PROFILES + '\n[profiles.mover]\nadmin = ["*"]\n')

    moved = daemon.call(op="move_page", profile="mover", page_id=spelled,
                        parent={"collection": "other_db"}, missing_properties="omit")

    assert moved["ok"] is True, moved
    assert [p for m, p, _b, _h in fake.requests
            if m == "POST" and p.endswith("/move")] == [f"/v1/pages/{P2}/move"]
    assert [row["target_id"] for row in daemon.writes()] == [P2]


@pytest.mark.parametrize("op", ["update_page", "update_page_destructive", "trash_page",
                                "restore_page", "move_page", "append_body", "replace_body",
                                "update_block", "delete_blocks", "add_comment",
                                "apply_template", "apply_template_destructive"])
@pytest.mark.parametrize("value", NO_PAGE_IDS)
def test_a_page_id_that_is_no_id_is_refused_alike_by_every_write(
    daemon: Daemon, fake: FakeNotion, op: str, value: Any
) -> None:
    daemon.profiles_path.write_text(PROFILES + CLEANER)

    answer = daemon.call(op=op, profile="cleaner", page_id=value)

    assert (answer["code"], answer["error"]) == ("invalid_value", "invalid_value: page_id must be a page id")
    assert fake.patches() == []


@pytest.mark.parametrize("op", ["create_page", "create_database"])
@pytest.mark.parametrize("value", NO_PAGE_IDS)
def test_a_parent_page_id_that_is_no_id_is_refused_alike(
    daemon: Daemon, op: str, value: Any
) -> None:
    extra = {"title": "Lab", "properties": {}} if op == "create_database" else {}
    answer = daemon.call(op=op, profile="wide", parent={"page_id": value}, **extra)

    assert (answer["code"], answer["error"]) == (
        "invalid_value", "invalid_value: parent.page_id must be a page id")


# -- the journal -------------------------------------------------------------


def test_writes_takes_at_most_a_hundred(daemon: Daemon) -> None:
    async def body(s: Session) -> str:
        return _refusal(await s.call("list_writes", limit=101))

    assert "limit" in _session(_config(daemon), body)


def test_writes_since_leaves_out_what_came_before(daemon: Daemon) -> None:
    version = daemon.version(P1)
    daemon.call(profile="editor", page_id=P1, expected_version=version,
                properties={"Done": True}, dry_run=True)

    async def body(s: Session) -> tuple[dict, dict]:
        return (_payload(await s.call("list_writes", since="2000-01-01T00:00:00Z")),
                _payload(await s.call("list_writes", since="2999-01-01")))

    early, late = _session(_config(daemon), body)

    assert len(early["writes"]) == 1 and early["writes"][0]["state"] == "dry_run"
    assert late["writes"] == []


# -- the trash and revert ------------------------------

DELETE_TOOLS = {"trash_page", "restore_page", "revert"}
CLEANER = '\n[profiles.cleaner]\ndelete = ["example_db"]\n'


def test_a_profile_that_deletes_is_offered_the_trash_and_revert(daemon: Daemon) -> None:
    daemon.profiles_path.write_text(PROFILES + CLEANER)

    async def body(s: Session) -> dict[str, types.Tool]:
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="cleaner")

    assert set(tools) == READ_TOOLS | DELETE_TOOLS
    for name in DELETE_TOOLS:
        annotations = tools[name].annotations
        assert annotations is not None and annotations.read_only_hint is False
    assert set(tools["trash_page"].input_schema["required"]) == {"page_id"}
    assert set(tools["restore_page"].input_schema["required"]) == {"page_id"}
    assert set(tools["revert"].input_schema["required"]) == {"write_id"}
    # The trash keeps a page 30 days, and nothing deletes for good.
    assert "30 days" in (tools["trash_page"].description or "")
    assert "30 days" in (tools["restore_page"].description or "")


def test_trash_and_its_revert_go_through_the_daemon(
    daemon: Daemon, fake: FakeNotion
) -> None:
    daemon.profiles_path.write_text(PROFILES + CLEANER)

    async def body(s: Session) -> tuple[dict, dict, str]:
        trashed = _payload(await s.call("trash_page", page_id=P1))
        reverted = _payload(await s.call("revert", write_id=trashed["write_id"]))
        twice = _refusal(await s.call("revert", write_id=trashed["write_id"]))
        return trashed, reverted, twice

    trashed, reverted, twice = _session(
        _config(daemon), body, TROVE_PROFILE="cleaner", TROVE_CALLER=CALLER
    )

    assert trashed["ok"] is True and trashed["diff"] == {"in_trash": [False, True]}
    assert reverted["ok"] is True and reverted["diff"] == {"in_trash": [True, False]}
    assert twice.startswith("invalid_value: ")
    assert fake.patches() == [(f"/v1/pages/{P1}", {"in_trash": True}),
                              (f"/v1/pages/{P1}", {"in_trash": False})]
    assert [(r["op"], r["state"], r["caller"]) for r in daemon.writes()] == [
        ("trash_page", "done", CALLER), ("revert", "done", CALLER), ("revert", "refused", CALLER),
    ]


def test_an_unknown_outcome_reaches_the_agent_with_its_write_id(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = daemon.version(P1)
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", applied=True)
    fake.fail(f"/v1/pages/{P1}$", 500, times=3, method="GET", after=1)

    async def body(s: Session) -> str:
        return _refusal(await s.call(
            "update_page", page_id=P1, expected_version=version, properties={"Done": True},
        ))

    text = _session(_config(daemon), body, TROVE_PROFILE="editor")

    (row,) = daemon.writes()
    assert text.startswith("outcome_unknown: ")
    assert text.endswith(
        f"; write {row['id']} may have landed: read the page before writing it again"), text
    assert row["state"] == "unknown"


def _created(daemon: Daemon, **properties: Any) -> str:
    """A page made through the tool by a profile that may trash it, with
    `properties` beside its name and amount; its id."""
    async def body(s: Session) -> dict:
        return _payload(await s.call(
            "create_page", parent={"collection": "example_db"},
            properties={"Name": "Made", "Amount": 1, **properties}, body="One.",
        ))

    return _session(_config(daemon), body, TROVE_PROFILE="wide", TROVE_CALLER=CALLER)["id"]


def _revert_of(daemon: Daemon, op: str, calls: tuple[dict, ...] = ({},)) -> list[dict | str]:
    """Calls of revert of the last `op` row, each with its own arguments: each
    one's answer, or its refusal's text."""
    (write_id,) = [r["id"] for r in daemon.writes() if r["op"] == op][-1:]

    async def body(s: Session) -> list[dict | str]:
        answers: list[dict | str] = []
        for extra in calls:
            result = await s.call("revert", write_id=write_id, **extra)
            answers.append(_text(result) if result.is_error else json.loads(_text(result)))
        return answers

    return _session(_config(daemon), body, TROVE_PROFILE="wide", TROVE_CALLER=CALLER)


def _in_trash(fake: FakeNotion, page_id: str) -> bool:
    page = fake.page(page_id)
    return bool(page.get("in_trash") or page.get("archived"))


def _way_out(text: str, page_id: str, *, trash: bool = True) -> None:
    """A revert refused at a version conflict names the call that does it all
    the same, with the page's id; it does not ask to read the page again."""
    way = (f"to trash it all the same, trash_page page_id={page_id} with expected_version "
           "from query") if trash else f"to bring it back all the same, restore_page page_id={page_id}"
    assert text.endswith(f"; {way}"), text
    assert "read it again" not in text, text


def test_a_revert_of_a_create_whose_page_was_edited_after_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A field edited in Notion after the create: the revert, its dry_run and
    the revert again are refused, naming the field and the way out; the page,
    with the edit, stays out of the trash."""
    made = _created(daemon)
    fake.page(made)["properties"]["Amount"]["number"] = 7
    (create,) = [r for r in daemon.writes() if r["op"] == "create_page"]

    answers = _revert_of(daemon, "create_page", calls=({"dry_run": True}, {}, {}))

    for text in answers:
        assert isinstance(text, str) and text.startswith("version_conflict: "), text
        assert "Amount" in text, text
        _way_out(text, made)
    assert not _in_trash(fake, made)
    assert fake.page(made)["properties"]["Amount"]["number"] == 7
    assert [r for r in daemon.writes() if r["id"] == create["id"]] == [create]
    assert [(r["op"], r["state"], r["reason"]) for r in daemon.writes()][1:] == [
        ("revert", "refused", "version_conflict")] * 3


def test_a_revert_of_a_create_whose_body_was_edited_after_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    made = _created(daemon)
    fake.put_children(made, [block("paragraph", "Edited by hand.")])

    (text,) = _revert_of(daemon, "create_page")

    assert isinstance(text, str) and text.startswith("version_conflict: "), text
    assert "body" in text, text
    _way_out(text, made)
    assert not _in_trash(fake, made)


def test_a_revert_of_a_create_whose_field_changes_while_the_body_is_read_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The page is read before its body: a field changed in between is seen by
    a read of the page after the body, and the page is not trashed."""
    made = _created(daemon)
    (create,) = [r for r in daemon.writes() if r["op"] == "create_page"]

    def edit_while_the_body_is_read() -> None:
        _method, path, *_ = fake.requests[-1]
        if path.startswith(f"/v1/blocks/{made}/children"):
            fake.page(made)["properties"]["Amount"]["number"] = 7

    fake.slow("GET", edit_while_the_body_is_read)

    (text,) = _revert_of(daemon, "create_page")

    assert isinstance(text, str) and text.startswith("version_conflict: "), text
    assert "Amount" in text, text
    _way_out(text, made)
    assert not _in_trash(fake, made)
    assert fake.page(made)["properties"]["Amount"]["number"] == 7
    assert [(r["op"], r["state"], r["reason"]) for r in daemon.writes()
            if r["id"] != create["id"]] == [("revert", "refused", "version_conflict")]


def test_a_revert_of_a_create_left_as_it_was_trashes_the_page(
    daemon: Daemon, fake: FakeNotion
) -> None:
    made = _created(daemon)

    (answer,) = _revert_of(daemon, "create_page")

    assert isinstance(answer, dict) and answer["ok"] is True, answer
    assert answer["diff"] == {"in_trash": [False, True]}
    assert _in_trash(fake, made)


def test_a_revert_of_a_create_journaled_without_its_body_version_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A row written before the version of the body was kept: whether the body
    changed cannot be told, and the page is not trashed."""
    made = _created(daemon)
    (create,) = [r for r in daemon.writes() if r["op"] == "create_page"]
    after = json.loads(create["after_json"])
    assert after.pop("body_version")
    daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                        (json.dumps(after), create["id"]))

    answers = _revert_of(daemon, "create_page", calls=({"dry_run": True}, {}))

    for text in answers:
        assert isinstance(text, str) and text.startswith("version_conflict: "), text
        assert f"cannot tell whether the body changed since write {create['id']}" in text
        _way_out(text, made)
    assert not _in_trash(fake, made)


def test_a_revert_of_a_create_from_a_template_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Notion fills a template's body after it answers, so no version of it was
    kept: the revert is refused even of a page nothing has touched, and
    trash_page with the version `query` gives is the way out."""
    async def make(s: Session) -> str:
        return _payload(await s.call(
            "create_page", parent={"collection": "example_db"},
            properties={"Name": "Made"}, template="default",
        ))["id"]

    made = _session(_config(daemon), make, TROVE_PROFILE="wide", TROVE_CALLER=CALLER)
    (create,) = daemon.writes()

    answers = _revert_of(daemon, "create_page", calls=({"dry_run": True}, {}))

    for text in answers:
        assert isinstance(text, str) and text.startswith("version_conflict: "), text
        assert f"cannot tell whether the body changed since write {create['id']}" in text
        _way_out(text, made)
    assert not _in_trash(fake, made)

    async def trash(s: Session) -> dict:
        (item,) = _payload(await s.call(
            "query", collection="example_db", where={"id": made}))["items"]
        return _payload(await s.call(
            "trash_page", page_id=made, expected_version=item["version"]))

    trashed = _session(_config(daemon), trash, TROVE_PROFILE="wide", TROVE_CALLER=CALLER)

    assert trashed["ok"] is True, trashed
    assert _in_trash(fake, made)


def test_a_revert_of_a_restore_whose_page_was_edited_after_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    async def body(s: Session) -> None:
        _payload(await s.call("trash_page", page_id=P1))
        _payload(await s.call("restore_page", page_id=P1))

    _session(_config(daemon), body, TROVE_PROFILE="wide", TROVE_CALLER=CALLER)
    (restore,) = [r for r in daemon.writes() if r["op"] == "restore_page"]
    assert json.loads(restore["after_json"])["body_version"]
    fake.page(P1)["properties"]["Amount"]["number"] = 99

    (text,) = _revert_of(daemon, "restore_page")

    assert isinstance(text, str) and text.startswith("version_conflict: "), text
    assert "Amount" in text, text
    _way_out(text, P1)
    assert not _in_trash(fake, P1)


def _updated(daemon: Daemon, page_id: str, version: str, properties: dict) -> dict:
    """An update_page through the tool, which leaves Trove's copy of the page
    as fresh as Notion: the answer."""
    async def body(s: Session) -> dict:
        return _payload(await s.call("update_page", page_id=page_id,
                                     expected_version=version, properties=properties))

    return _session(_config(daemon), body, TROVE_PROFILE="wide", TROVE_CALLER=CALLER)


def _refused_naming(text: dict | str, *names: str) -> str:
    assert isinstance(text, str) and text.startswith("version_conflict: "), text
    for name in names:
        assert name in text, text
    # The caller of revert passed no expected_version: only the way out names one.
    assert "not at expected_version" not in text, text
    return text


def test_a_revert_of_a_create_names_a_field_updated_through_trove_after_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Trove's copy is as fresh as Notion after the update: the field is named
    from what the create's row holds as the page after it."""
    made = _created(daemon)
    _updated(daemon, made, daemon.version(made), {"Amount": 7})

    (text,) = _revert_of(daemon, "create_page")

    _way_out(_refused_naming(text, "Amount"), made)
    assert "Name" not in text, text
    assert not _in_trash(fake, made)
    assert fake.page(made)["properties"]["Amount"]["number"] == 7


def test_a_revert_of_a_create_names_a_field_and_the_body_edited_after_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    made = _created(daemon)
    _updated(daemon, made, daemon.version(made), {"Amount": 7})
    fake.put_children(made, [block("paragraph", "Edited by hand.")])

    (text,) = _revert_of(daemon, "create_page")

    _way_out(_refused_naming(text, "Amount", "body"), made)
    assert not _in_trash(fake, made)


def test_a_revert_of_a_create_says_a_field_it_did_not_set_changed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A field the create did not set is named too."""
    made = _created(daemon)
    _updated(daemon, made, daemon.version(made), {"Done": True})

    (text,) = _revert_of(daemon, "create_page")

    _way_out(_refused_naming(text, "changed after it was read: Done;"), made)
    assert not _in_trash(fake, made)


def test_a_revert_of_a_create_of_an_older_version_says_a_field_it_did_not_set_changed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The row of such a create does not hold that field, so the refusal says so, by the
    write, rather than naming it."""
    made = _created(daemon)
    (create,) = [r for r in daemon.writes() if r["op"] == "create_page"]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = json_remove(after_json, '$.fields') "
                            "WHERE id = ?", (create["id"],))
    _updated(daemon, made, daemon.version(made), {"Done": True})

    (text,) = _revert_of(daemon, "create_page")

    _way_out(_refused_naming(text, f"a field the row of write {create['id']} does not hold"),
             made)
    assert not _in_trash(fake, made)


def test_a_revert_of_a_create_names_a_field_it_set_past_the_25_a_page_shows(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A field the create set, now of more entries than a page gives: it is read
    whole, as the version is, and compared with the row's: the refusal names it."""
    made = _created(daemon, Owner=[T11])
    whole = [page_id(i) for i in range(100, 130)]
    fake.page(made)["properties"]["Owner"].update(
        relation=[{"id": i} for i in whole[:25]], has_more=True)
    fake.put_property_items(made, "eown", [
        {"object": "property_item", "type": "relation", "relation": {"id": i}}
        for i in whole])

    (text,) = _revert_of(daemon, "create_page")

    _way_out(_refused_naming(text, "changed after it was read: Owner;"), made)
    assert "so not compared" not in text
    assert not _in_trash(fake, made)


def test_a_revert_of_a_restore_names_a_field_changed_after_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    async def body(s: Session) -> dict:
        _payload(await s.call("trash_page", page_id=P1))
        return _payload(await s.call("restore_page", page_id=P1))

    restored = _session(_config(daemon), body, TROVE_PROFILE="wide", TROVE_CALLER=CALLER)
    _updated(daemon, P1, restored["version"], {"Amount": 99})

    (text,) = _revert_of(daemon, "restore_page")

    _way_out(_refused_naming(text, "changed after it was read: Amount;"), P1)
    assert not _in_trash(fake, P1)


def test_a_revert_of_a_trash_checks_the_fields_and_not_the_body(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Bringing a page back loses nothing of its body: only its fields are
    checked against the trash's version."""
    async def trash(s: Session) -> None:
        _payload(await s.call("trash_page", page_id=P1))

    _session(_config(daemon), trash, TROVE_PROFILE="wide", TROVE_CALLER=CALLER)
    fake.put_children(P1, [block("paragraph", "Edited in the trash.")])
    (answer,) = _revert_of(daemon, "trash_page")
    assert isinstance(answer, dict) and answer["ok"] is True, answer
    assert not _in_trash(fake, P1)

    _session(_config(daemon), trash, TROVE_PROFILE="wide", TROVE_CALLER=CALLER)
    fake.page(P1)["properties"]["Amount"]["number"] = 99
    (text,) = _revert_of(daemon, "trash_page")
    assert isinstance(text, str) and text.startswith("version_conflict: "), text
    assert "Amount" in text, text
    _way_out(text, P1, trash=False)
    assert _in_trash(fake, P1)


def _unreadable_after(monkeypatch: pytest.MonkeyPatch) -> None:
    """The body read after a write fails by a bug of ours, not by Notion."""
    def render(*_args: object) -> None:
        raise RuntimeError("render broke")

    monkeypatch.setattr(body, "render", render)


def _logged_unreadable(caplog: pytest.LogCaptureFixture, page_id: str) -> None:
    (record,) = [r for r in caplog.records if "could not be read after" in r.getMessage()]
    assert record.getMessage() == f"the body of {page_id} could not be read after the write"
    assert record.exc_info is not None and record.exc_info[0] is RuntimeError


def test_a_create_whose_body_cannot_be_read_after_is_done_with_its_version_unknown(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture
) -> None:
    """The page was made: the client is told so, the row is done, and a revert
    of it reads the body and trashes the page with the body it was made with."""
    _unreadable_after(monkeypatch)

    with caplog.at_level(logging.ERROR, logger="trove.sync.write"):
        made = _created(daemon)

    (create,) = [r for r in daemon.writes() if r["op"] == "create_page"]
    assert (create["target_id"], create["state"], create["reason"]) == (made, "done", None)
    assert json.loads(create["after_json"])["body_version"] == "unknown"
    _logged_unreadable(caplog, made)
    assert len(fake.posts()) == 1

    monkeypatch.undo()
    (answer,) = _revert_of(daemon, "create_page")
    assert isinstance(answer, dict) and answer["ok"] is True, answer
    assert _in_trash(fake, made)


def test_a_stop_while_the_body_is_read_after_a_create_is_not_taken_for_a_bug(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop of the daemon goes the way it went: the row is not done."""
    def tree(*_args: object) -> None:
        raise Stopped()

    monkeypatch.setattr(body_read, "tree", tree)

    async def body(s: Session) -> str:
        return _refusal(await s.call(
            "create_page", parent={"collection": "example_db"},
            properties={"Name": "Made", "Amount": 1}, body="One.",
        ))

    _session(_config(daemon), body, TROVE_PROFILE="wide", TROVE_CALLER=CALLER)

    (create,) = [r for r in daemon.writes() if r["op"] == "create_page"]
    assert create["state"] == "failed", create


def test_a_restore_whose_body_cannot_be_read_after_is_done_with_its_version_unknown(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture
) -> None:
    async def trash(s: Session) -> None:
        _payload(await s.call("trash_page", page_id=P1))

    async def restore(s: Session) -> dict:
        return _payload(await s.call("restore_page", page_id=P1))

    _session(_config(daemon), trash, TROVE_PROFILE="wide", TROVE_CALLER=CALLER)
    _unreadable_after(monkeypatch)
    with caplog.at_level(logging.ERROR, logger="trove.sync.write"):
        answer = _session(_config(daemon), restore, TROVE_PROFILE="wide", TROVE_CALLER=CALLER)

    assert answer["ok"] is True and answer["diff"] == {"in_trash": [True, False]}, answer
    assert not _in_trash(fake, P1)
    (row,) = [r for r in daemon.writes() if r["op"] == "restore_page"]
    assert (row["state"], row["reason"]) == ("done", None), row
    assert json.loads(row["after_json"])["body_version"] == "unknown"
    _logged_unreadable(caplog, P1)

    monkeypatch.undo()
    (text,) = _revert_of(daemon, "restore_page")
    assert isinstance(text, str) and text.startswith("version_conflict: "), text
    assert f"cannot tell whether the body changed since write {row['id']}" in text
    assert not _in_trash(fake, P1)


def test_the_tools_say_the_revert_of_a_replace_goes_in_parts(daemon: Daemon) -> None:
    async def body(s: Session) -> dict[str, types.Tool]:
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="editor")
    text = tools["revert"].description or ""
    # What is left, the call again, and what the page holds between the calls.
    assert "'left'" in text and "until 'left' is empty" in text
    assert "may hold both bodies" in text
    replace = tools["replace_body"].description or ""
    assert "revert brings back the body before" in replace
    assert "in parts" in replace and "'left'" in replace


def test_the_revert_tool_says_the_revert_of_a_delete_blocks_has_no_revert(
    daemon: Daemon,
) -> None:
    async def body(s: Session) -> dict[str, types.Tool]:
        return await s.tools()

    text = _session(_config(daemon), body, TROVE_PROFILE="editor")["revert"].description or ""
    assert "Nor has the revert of a create_view, a delete_blocks or an attach_file" in text
    assert "nor a write, a revert too, that found the page or the database in the trash, or out " \
        "of it, as it was to leave it" in text
    assert "any other" not in text.partition("What is not undone:")[2].partition("\n\n")[0]


def test_update_block_says_how_an_empty_paragraph_is_written(daemon: Daemon) -> None:
    async def body(s: Session) -> dict[str, types.Tool]:
        return await s.tools()

    text = _session(_config(daemon), body, TROVE_PROFILE="editor")["update_block"].description
    assert "<empty-block/>" in (text or "")


def test_create_page_is_offered_with_its_key_and_goes_through_the_daemon(
    daemon: Daemon, fake: FakeNotion
) -> None:
    async def body(s: Session) -> tuple[dict, dict, dict]:
        tools = await s.tools()
        made = _payload(await s.call(
            "create_page", parent={"collection": "example_db"},
            properties={"Name": "From the agent"}, icon="🌱", body="One.\n\nTwo.",
            idempotency_key="agent:1",
        ))
        again = _payload(await s.call(
            "create_page", parent={"collection": "example_db"},
            properties={"Name": "From the agent"}, icon="🌱", body="One.\n\nTwo.",
            idempotency_key="agent:1",
        ))
        return tools, made, again

    tools, made, again = _session(
        _config(daemon), body, TROVE_PROFILE="editor", TROVE_CALLER=CALLER
    )

    tool = tools["create_page"]
    assert tool.annotations is not None and tool.annotations.read_only_hint is False
    assert set(tool.input_schema["required"]) == {"parent", "properties"}
    # Without a key a create is not idempotent, and the description says so.
    assert "idempotency_key" in (tool.description or "")
    assert "not idempotent" in (tool.description or "")
    # The look after a lost answer holds the page found to what was asked and says
    # what differs.
    assert "not_as_asked" in (tool.description or "")
    assert "values are not compared" not in (tool.description or "")
    # A page under a page is outside databases: its title only, no key.
    assert '{"page_id": "<id>"}' in (tool.description or "")
    assert "outside databases" in (tools["update_page"].description or "")
    assert made["ok"] is True and made["created"] is True, made
    assert again["created"] is False and again["id"] == made["id"]
    assert len(fake.posts()) == 1
    assert len(fake.children[made["id"]]) == 2
    (row,) = daemon.writes()
    assert row["op"] == "create_page" and row["caller"] == CALLER


def test_create_page_takes_a_template_and_says_notion_fills_the_body_later(
    daemon: Daemon, fake: FakeNotion
) -> None:
    async def body(s: Session) -> tuple[dict, dict]:
        tools = await s.tools()
        made = _payload(await s.call(
            "create_page", parent={"collection": "example_db"},
            properties={"Name": "From the template"}, template="default",
        ))
        return tools, made

    tools, made = _session(_config(daemon), body, TROVE_PROFILE="editor")

    tool = tools["create_page"]
    assert "template" in tool.input_schema["properties"]
    assert "template" not in tool.input_schema["required"]
    text = tool.description or ""
    assert "'template'" in text and '"default"' in text and "after" in text
    assert made["ok"] is True and made["template"]["type"] == "default", made
    (post,) = fake.posts()
    assert post["template"] == {"type": "default"}


# -- templates ------------------------------------------------------------------

TEMPLATE = "00000000-0000-4000-8000-0000000000e1"


def _paragraph(block_id: str, text: str) -> dict:
    return {
        "object": "block", "id": block_id, "type": "paragraph", "has_children": False,
        "paragraph": {"color": "default", "rich_text": [{
            "type": "text", "text": {"content": text, "link": None}, "href": None,
            "plain_text": text, "annotations": {
                "bold": False, "italic": False, "strikethrough": False, "underline": False,
                "code": False, "color": "default"}}]},
    }


def test_list_templates_without_a_profile_goes_a_hundred_at_a_time(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.put_templates(MAIN.data_source_id, [
        {"id": f"00000000-0000-4000-8000-0000000{i:05d}", "name": f"Template {i}",
         "is_default": i == 0} for i in range(101)])

    async def body(s: Session) -> tuple[dict, dict, str]:
        first = _payload(await s.call("list_templates", collection="example_db"))
        rest = _payload(await s.call("list_templates", collection="example_db",
                                     after=first["next"]))
        unknown = _refusal(await s.call("list_templates", collection="no_such_db"))
        return first, rest, unknown

    first, rest, unknown = _session(_config(daemon), body)

    assert first["ok"] is True and first["collection"] == "example_db", first
    assert len(first["templates"]) == 100 and first["next"], first
    assert first["templates"][0] == {"id": "00000000-0000-4000-8000-000000000000",
                                     "name": "Template 0", "is_default": True}
    assert [t["name"] for t in rest["templates"]] == ["Template 100"]
    assert "next" not in rest
    assert unknown.startswith("unknown_collection: ")
    assert daemon.writes() == []


def test_apply_template_adds_to_the_body_and_has_no_confirmation(
    daemon: Daemon, fake: FakeNotion
) -> None:
    async def body(s: Session) -> tuple[dict, dict]:
        tools = await s.tools()
        return tools, _payload(await s.call("apply_template", page_id=P1, template="default"))

    tools, done = _session(_config(daemon), body, TROVE_PROFILE="editor", TROVE_CALLER=CALLER)

    assert not (tools["apply_template"].meta or {}).get(CONFIRM)
    assert set(tools["apply_template"].input_schema["required"]) == {"page_id", "template"}
    assert done["ok"] is True and done["template"]["type"] == "default", done
    assert fake.patches() == [(f"/v1/pages/{P1}", {"template": {"type": "default"}})]
    (row,) = daemon.writes()
    assert (row["op"], row["state"], row["caller"]) == ("apply_template", "done", CALLER)
    assert done["write_id"] == row["id"] and done["page_id"] == P1
    assert done["template"]["erase_content"] is False and done["template"]["body"]
    dry = daemon.call(op="apply_template", profile="editor", page_id=P1, template="default",
                      dry_run=True)
    assert {"method", "path", "body"} <= set(dry["notion_request"]), dry


def test_apply_template_destructive_erases_the_body_read_and_has_no_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.put_children(P1, [_paragraph("00000000-0000-4000-8000-000000000611", "old text")])

    async def body(s: Session) -> tuple[dict, dict, str]:
        tools = await s.tools()
        read = _payload(await s.call("read_body", page_id=P1))
        done = _payload(await s.call(
            "apply_template_destructive", page_id=P1, template=TEMPLATE.replace("-", ""),
            expected_body_version=read["body_version"]))
        refused = _refusal(await s.call("revert", write_id=done["write_id"]))
        return tools, done, refused

    fake.put_loose_page({"id": TEMPLATE, "last_edited_time": "2026-11-01T00:00:00.000Z",
                         "properties": {}})
    fake.put_templates(MAIN.data_source_id, [{"id": TEMPLATE, "name": "Template",
                                              "is_default": False}])
    tools, done, refused = _session(_config(daemon), body, TROVE_PROFILE="editor")

    tool = tools["apply_template_destructive"]
    assert (tool.meta or {}).get(CONFIRM) is True
    assert "no revert" in (tool.description or "")
    assert done["ok"] is True, done
    assert fake.patches() == [(f"/v1/pages/{P1}", {
        "template": {"type": "template_id", "template_id": TEMPLATE}, "erase_content": True})]
    assert fake.block_ids(P1) == []
    row = daemon.writes()[0]
    assert done["template"]["template_id"] == TEMPLATE and done["template"]["erase_content"] is True
    assert row["op"] == "apply_template_destructive" and row["state"] == "done"
    # What was erased is kept in the journal: nothing else holds it.
    assert json.loads(row["before_json"]) == "old text\n"
    assert refused.startswith("invalid_value: ") and "erased" in refused, refused


def test_apply_template_destructive_on_a_body_changed_since_erases_nothing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    async def body(s: Session) -> str:
        return _refusal(await s.call(
            "apply_template_destructive", page_id=P1, template="default",
            expected_body_version="0" * 64))

    refused = _session(_config(daemon), body, TROVE_PROFILE="editor")

    assert refused.startswith("version_conflict: "), refused
    assert fake.patches() == []


def test_apply_template_outside_the_profile_is_forbidden(
    daemon: Daemon, fake: FakeNotion
) -> None:
    async def body(s: Session) -> tuple[str, str]:
        plain = _refusal(await s.call("apply_template", page_id=P1, template="default"))
        erase = _refusal(await s.call(
            "apply_template_destructive", page_id=P1, template="default",
            expected_body_version="0" * 64))
        return plain, erase

    plain, erase = _session(_config(daemon), body, TROVE_PROFILE="bystander")

    assert plain.startswith("forbidden: ") and erase.startswith("forbidden: ")
    assert fake.patches() == []
    assert [r["state"] for r in daemon.writes()] == ["refused", "refused"]


def _body_version(d: Daemon) -> str:
    answer = d.call(op="read_body", page_id=P1)
    assert answer["ok"] is True, answer
    return answer["body_version"]


def test_list_templates_that_says_more_without_a_cursor_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """has_more without next_cursor is an answer cut short, not the end of the list."""
    fake.fail(f"/v1/data_sources/{MAIN.data_source_id}/templates", 200, 1, method="GET",
              raw=json.dumps({"templates": [], "has_more": True}).encode())

    async def body(s: Session) -> str:
        return _refusal(await s.call("list_templates", collection="example_db"))

    refused = _session(_config(daemon), body)

    assert refused.startswith("notion_error: ") and "next_cursor" in refused, refused


@pytest.mark.parametrize("op", ["apply_template", "apply_template_destructive"])
def test_a_lost_answer_of_a_template_is_never_sent_again(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    """A second template is a second copy of its content: the outcome is unknown."""
    version = ({"expected_body_version": _body_version(daemon)}
               if op == "apply_template_destructive" else {})
    fake.fail(f"/v1/pages/{P1}$", 502, 1, method="PATCH", applied=True)
    answer = daemon.call(op=op, profile="editor", page_id=P1, template="default", **version)

    assert answer["code"] == "outcome_unknown", answer
    assert len(fake.patches()) == 1
    assert daemon.writes()[0]["state"] == "unknown"


def test_apply_template_destructive_refuses_a_body_markdown_does_not_carry(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """As replace_body: the journal could not keep what the erase takes away."""
    underlined = _paragraph("00000000-0000-4000-8000-000000000612", "marked")
    underlined["paragraph"]["rich_text"][0]["annotations"]["underline"] = True
    fake.put_children(P1, [underlined])

    answer = daemon.call(op="apply_template_destructive", profile="editor", page_id=P1,
                         template="default", expected_body_version=_body_version(daemon))

    assert answer["code"] == "invalid_value", answer
    assert "apply_template_destructive would take it away" in answer["error"], answer
    assert fake.patches() == []


def test_apply_template_destructive_needs_the_body_version(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = daemon.call(op="apply_template_destructive", profile="editor", page_id=P1,
                         template="default")

    assert answer["code"] == "invalid_value", answer
    assert "expected_body_version is required" in answer["error"], answer
    assert fake.patches() == []
    assert daemon.writes()[0]["state"] == "refused"


# -- admin ----------------------------------------------------------------------

ADMIN_TOOLS = {
    "update_schema", "update_schema_destructive", "update_database", "create_database",
    "trash_database", "restore_database", "list_views", "create_view", "update_view",
    "delete_view", "move_page", "revert",
}
OWNER = '\n[profiles.owner]\nadmin = ["example_db"]\n'
CONFIRM = "anthropic/requiresUserInteraction"


def test_admin_is_offered_its_tools_and_those_of_write_and_delete(daemon: Daemon) -> None:
    daemon.profiles_path.write_text(PROFILES + OWNER)

    async def body(s: Session) -> dict[str, types.Tool]:
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="owner")

    assert set(tools) == READ_TOOLS | WRITE_TOOLS | DELETE_TOOLS | ADMIN_TOOLS
    for name in ADMIN_TOOLS:
        annotations = tools[name].annotations
        # list_views reads Notion live; the rest write.
        assert annotations is not None, name
        assert annotations.read_only_hint is (name == "list_views"), name
    # Only the change that loses values asks a person each time.
    destructive = tools["update_schema_destructive"]
    assert (destructive.meta or {}).get(CONFIRM) is True
    assert destructive.annotations is not None and destructive.annotations.destructive_hint
    # And the delete of a view, which nothing brings back.
    assert sorted(n for n, t in tools.items() if (t.meta or {}).get(CONFIRM)) == [
        "apply_template_destructive", "delete_view", "update_page_destructive",
        "update_schema_destructive"]
    assert set(tools["update_schema"].input_schema["required"]) == {
        "collection", "changes", "expected_schema_hash"}
    assert "no revert" in (destructive.description or "")
    assert "describe" in (tools["update_schema"].description or "")
    assert set(tools["update_view"].input_schema["required"]) == {"view_id"}
    assert "clear" in tools["update_view"].input_schema["properties"]


@pytest.mark.parametrize(("write", "bodies", "env"), [
    (True, False, {"TROVE_PROFILE": "owner"}),  # every tool there is, read_body live
    (True, False, {}),  # the reads alone, those through the daemon among them
    (False, True, {}),  # read_body from the database, no daemon
], ids=["admin", "no-profile", "bodies-kept"])
def test_every_tool_listed_carries_all_four_hints(
    daemon: Daemon, write: bool, bodies: bool, env: dict[str, Any]
) -> None:
    daemon.profiles_path.write_text(PROFILES + OWNER)
    config = _config(daemon, write=write)
    if bodies:
        config.write_text(config.read_text() + "\n[bodies]\nenabled = true\n")

    async def body(s: Session) -> dict[str, types.Tool]:
        return await s.tools()

    tools = _session(config, body, **env)

    assert "read_body" in tools
    hints = {name: t.annotations.model_dump(exclude={"title"}) if t.annotations else {}
             for name, t in tools.items()}
    four = {"read_only_hint", "destructive_hint", "idempotent_hint", "open_world_hint"}
    unsaid = {name: missing for name, said in hints.items()
              if (missing := sorted(h for h in four if not isinstance(said.get(h), bool)))}
    assert unsaid == {}, json.dumps(unsaid)
    # A read asked again changes nothing more.
    assert [name for name, said in hints.items()
            if said["read_only_hint"] and not said["idempotent_hint"]] == []


def test_move_page_and_its_revert_go_through_the_daemon(
    daemon: Daemon, fake: FakeNotion
) -> None:
    daemon.profiles_path.write_text(PROFILES + '\n[profiles.mover]\nadmin = ["*"]\n')

    async def body(s: Session) -> tuple[dict, dict, dict]:
        tools = await s.tools()
        moved = _payload(await s.call("move_page", page_id=P2,
                                      parent={"collection": "other_db"},
                                      missing_properties="omit"))
        back = _payload(await s.call("revert", write_id=moved["write_id"]))
        return tools["move_page"].input_schema, moved, back

    schema, moved, back = _session(_config(daemon), body, TROVE_PROFILE="mover")

    assert set(schema["required"]) == {"page_id", "parent"}
    assert moved["moved"] == {"from": {"collection": "example_db"},
                              "to": {"collection": "other_db"}}
    assert back["moved"] == {"from": {"collection": "other_db"},
                             "to": {"collection": "example_db"}}
    posts = [(p, b) for m, p, b, _h in fake.requests if m == "POST" and p.endswith("/move")]
    assert posts == [
        (f"/v1/pages/{P2}/move", {"parent": {"type": "data_source_id",
                                             "data_source_id": OTHER.data_source_id},
                                  "missing_properties": "omit"}),
        (f"/v1/pages/{P2}/move", {"parent": {"type": "data_source_id",
                                             "data_source_id": MAIN.data_source_id}}),
    ]
    assert [(r["op"], r["state"]) for r in daemon.writes()] == [
        ("move_page", "done"), ("revert", "done")]


def test_a_writer_is_offered_no_admin_tool(daemon: Daemon) -> None:
    async def body(s: Session) -> dict[str, types.Tool]:
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="editor")
    assert not (set(tools) & (ADMIN_TOOLS - {"revert"}))


def test_update_schema_takes_the_hash_describe_gives_and_goes_through_the_daemon(
    daemon: Daemon, fake: FakeNotion
) -> None:
    daemon.profiles_path.write_text(PROFILES + OWNER)

    async def body(s: Session) -> tuple[dict, dict]:
        described = _payload(await s.call("describe"))
        changed = _payload(await s.call(
            "update_schema", collection="example_db",
            changes=[{"op": "rename_property", "property": "Notes", "name": "Remarks"}],
            expected_schema_hash=described["collections"]["example_db"]["schema_hash"],
        ))
        views = _payload(await s.call("list_views", collection="example_db"))
        return changed, views

    changed, views = _session(_config(daemon), body, TROVE_PROFILE="owner",
                              TROVE_CALLER=CALLER)

    assert changed["ok"] is True, changed
    assert "Remarks" in fake.source(MAIN.data_source_id)["properties"]
    assert [v["name"] for v in views["views"]] == ["Default view"]
    (row,) = daemon.writes()
    assert row["op"] == "update_schema" and row["caller"] == CALLER


def test_update_database_does_not_clear_the_icon_through_the_server(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A null argument never reaches the daemon: `clear` does, and Notion removes
    no icon of a database."""
    daemon.profiles_path.write_text(PROFILES + OWNER)
    database = fake.database(database_of(MAIN.data_source_id))
    database["icon"] = {"type": "emoji", "emoji": "🗂"}

    async def body(s: Session) -> str:
        return _refusal(await s.call("update_database", collection="example_db",
                                     clear=["icon"]))

    refusal = _session(_config(daemon), body, TROVE_PROFILE="owner")

    assert refusal.startswith("api_unsupported: icon: "), refusal
    assert database["icon"] == {"type": "emoji", "emoji": "🗂"}


# -- read_body --------------------------------------------


def test_without_a_write_table_read_body_is_not_offered(daemon: Daemon) -> None:
    async def body(s: Session) -> dict[str, types.Tool]:
        return await s.tools()

    assert set(_session(_config(daemon, write=False), body)) == READ_TOOLS - {
        "list_writes", "read_body", "list_comments", "list_templates"}


def test_read_body_says_it_reads_notion_through_the_daemon(daemon: Daemon) -> None:
    async def body(s: Session) -> dict[str, types.Tool]:
        return await s.tools()

    tool = _session(_config(daemon), body)["read_body"]

    assert tool.annotations is not None and tool.annotations.read_only_hint is True
    assert tool.annotations.open_world_hint is True
    assert "[write]" in (tool.description or "")
    assert tool.input_schema["required"] == ["page_id"]


def test_read_body_without_a_profile_goes_through_the_daemon(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.put_children(P1, [{
        "object": "block", "id": "00000000-0000-4000-8000-000000000601", "type": "paragraph",
        "has_children": False,
        "paragraph": {"color": "default", "rich_text": [{
            "type": "text", "text": {"content": "row body", "link": None}, "href": None,
            "plain_text": "row body", "annotations": {
                "bold": True, "italic": False, "strikethrough": False, "underline": False,
                "code": False, "color": "default"}}]},
    }])
    daemon.profiles_path.write_text("[profiles.editor\n")

    async def body(s: Session) -> dict[str, Any]:
        return _payload(await s.call("read_body", page_id=P1))

    answer = _session(_config(daemon), body)

    assert answer["markdown"] == "**row body**\n"
    assert answer["lossless"] is True and len(answer["body_version"]) == 64
    assert daemon.writes() == []


def test_read_body_refused_by_the_daemon_is_led_by_its_code(daemon: Daemon) -> None:
    async def body(s: Session) -> str:
        return _refusal(await s.call("read_body", page_id=database_of(MAIN.data_source_id)))

    assert _session(_config(daemon), body, TROVE_PROFILE="editor").startswith("invalid_value: ")


def test_read_body_with_the_daemon_down_is_sync_down_and_nothing_was_read(daemon: Daemon) -> None:
    config = _config(daemon)
    daemon.server.close()

    async def body(s: Session) -> str:
        return _refusal(await s.call("read_body", page_id=P1))

    text = _session(config, body)

    assert text.startswith("sync_down: ") and "nothing was read" in text, text


def test_without_a_profile_a_write_is_forbidden_before_the_socket_and_a_read_goes(
    daemon: Daemon,
) -> None:
    """The guard is the server's own (Access.send): with the socket known for
    read_body, a write without a profile never reaches the daemon."""
    stub = Stub(daemon.root / "stub.sock", b'{"ok": true, "markdown": ""}\n')
    try:
        access = Access(socket_path=daemon.root / "stub.sock")
        tools = Tools(Catalog(daemon.settings, now=lambda: datetime.now(UTC)), access)
        with pytest.raises(Refused) as refused:
            tools.update_page(page_id=P1, expected_version="v", properties={"Done": True})
        assert refused.value.code == "forbidden"
        assert stub.requests == []
        assert tools.read_body(P1) == {"ok": True, "markdown": "", "source": "live",
                                       "offset": 0, "next_offset": None, "total_chars": 0}
    finally:
        stub.close()
    assert [json.loads(line) for line in stub.requests] == [{"op": "read_body", "page_id": P1}]


@pytest.mark.parametrize("profile", [None, "editor"])
@pytest.mark.parametrize(("tool", "arguments"), [
    ("list_comments", {"page_id": P1}), ("list_templates", {"collection": "example_db"})])
def test_a_live_read_goes_while_the_database_the_profiles_are_checked_against_is_busy(
    daemon: Daemon, profile: str | None, tool: str, arguments: dict[str, str]
) -> None:
    """No profile decides it, so the profile file is not read for it."""
    def busy() -> list[str]:
        raise DatabaseBusy("t.db", "SQLITE_BUSY")

    stub = Stub(daemon.root / "stub.sock", b'{"ok": true}\n')
    try:
        access = Access(profile, "nightly", ProfileStore(daemon.profiles_path, busy),
                        daemon.root / "stub.sock")
        tools = Tools(Catalog(daemon.settings, now=lambda: datetime.now(UTC)), access)
        assert getattr(tools, tool)(**arguments) == {"ok": True}
        with pytest.raises(DatabaseBusy):
            tools.update_page(page_id=P1, expected_version="v", properties={"Done": True})
    finally:
        stub.close()
    (asked,) = map(json.loads, stub.requests)
    assert asked == {"op": tool, **arguments}


def test_read_body_with_ids_is_read_live_and_refused_without_a_daemon(daemon: Daemon) -> None:
    """The sync's copy holds no ids: with_ids asks the daemon every time, and
    with no [write] there is none to ask."""
    stub = Stub(daemon.root / "stub.sock", b'{"ok": true, "markdown": "<!-- b:x -->\\np\\n"}\n')
    catalog = Catalog(daemon.settings, now=lambda: datetime.now(UTC))
    try:
        tools = Tools(catalog, Access(socket_path=daemon.root / "stub.sock"))
        answer = tools.read_body(P1, with_ids=True)
    finally:
        stub.close()
    assert answer["source"] == "live" and answer["markdown"] == "<!-- b:x -->\np\n"
    assert [json.loads(line) for line in stub.requests] == [
        {"op": "read_body", "page_id": P1, "with_ids": True}]
    with pytest.raises(Refused) as refused:
        Tools(catalog, Access()).read_body(P1, with_ids=True)
    assert refused.value.code == "sync_down"


# -- comments ------------------------------------------------


def test_a_comment_and_a_reply_are_added_and_read_back_through_the_tools(
    daemon: Daemon,
) -> None:
    async def body(s: Session) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        first = _payload(await s.call("add_comment", page_id=P1, text="a **note**"))
        reply = _payload(await s.call("add_comment", page_id=P1, text="reply",
                                      discussion_id=first["discussion_id"]))
        return first, reply, _payload(await s.call("list_comments", page_id=P1))

    first, reply, listed = _session(_config(daemon), body, TROVE_PROFILE="editor")

    assert reply["discussion_id"] == first["discussion_id"]
    assert [(c["text"], c["discussion_id"]) for c in listed["comments"]] == [
        ("a **note**", first["discussion_id"]), ("reply", first["discussion_id"])]


def test_a_comment_on_a_block_is_added_and_read_back_by_its_anchor_through_the_tools(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.put_children(P1, [
        {"object": "block", "id": "00000000-0000-4000-b000-000000000a01", "type": "paragraph",
         "has_children": False, "paragraph": {"rich_text": [
             {"type": "text", "text": {"content": "one line"}, "plain_text": "one line"}]}},
        {"object": "block", "id": "00000000-0000-4000-b000-000000000a02", "type": "paragraph",
         "has_children": False, "paragraph": {"rich_text": [
             {"type": "text", "text": {"content": "another"}, "plain_text": "another"}]}},
    ])

    async def body(s: Session) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        made = _payload(await s.call("add_comment", page_id=P1, text="here",
                                     anchor="one line"))
        on_block = _payload(await s.call("list_comments", page_id=P1, anchor="one line"))
        return made, on_block, _payload(await s.call("list_comments", page_id=P1))

    made, on_block, on_page = _session(_config(daemon), body, TROVE_PROFILE="editor")

    assert made["block_id"] == "00000000-0000-4000-b000-000000000a01", made
    assert [c["text"] for c in on_block["comments"]] == ["here"]
    # Without an anchor the page's comments are those of its blocks too.
    assert [(c["text"], c["block"]) for c in on_page["comments"]] == [
        ("here", {"id": "00000000-0000-4000-b000-000000000a01", "type": "paragraph",
                  "text": "one line"})]


# -- the profile by the session's roots ---------------------------------------
#
# Without TROVE_PROFILE a write call asks the client for its roots, and they
# pick the profile of that call: on 2026-07-28 on inside the call (a round of
# input_required), before it by a roots/list of its own mid-call. A read asks
# nothing. The list offers what the profiles with roots allow.

MODERN = "2026-07-28"


def _rooted(daemon: Daemon, **dirs: str) -> dict[str, Path]:
    """Directories under the daemon's, and the profile file giving each profile
    named the directory of that name as its root."""
    made = {name: daemon.root / sub for name, sub in dirs.items()}
    for path in made.values():
        path.mkdir(parents=True, exist_ok=True)
    text = PROFILES + OWNER
    for profile in ("editor", "bystander", "owner"):
        if profile in made:
            head = f"[profiles.{profile}]\n"
            text = text.replace(head, f"{head}roots = [{json.dumps(str(made[profile]))}]\n")
    daemon.profiles_path.write_text(text)
    return made


def _uri(path: Path) -> str:
    return path.as_uri()


async def _status(s: Session) -> dict[str, Any]:
    return _payload(await s.call("inspect_sync"))["access"]


PER_CALL = {"profile": None, "chosen_by": "per_call", "roots": None}


def _done(daemon: Daemon, s: Session) -> Awaitable[types.CallToolResult]:
    return s.call("update_page", page_id=P1, expected_version=daemon.version(P1),
                  properties={"Done": True})


@pytest.mark.parametrize("protocol", [MODERN, None])
def test_a_write_in_a_profiles_root_goes_by_it_as_its_directory(
    daemon: Daemon, fake: FakeNotion, protocol: str | None
) -> None:
    dirs = _rooted(daemon, editor="proj", wt="proj/worktrees/wt")
    roots = Roots(_uri(dirs["wt"]))

    async def body(s: Session) -> tuple[set[str], dict[str, Any], dict[str, Any]]:
        tools = set(await s.tools())
        done = _payload(await _done(daemon, s))
        return tools, done, await _status(s)

    tools, done, access = _session(_config(daemon), body, roots=roots, protocol=protocol)

    assert tools == READ_TOOLS | WRITE_TOOLS
    assert done["ok"] is True
    (row,) = daemon.writes()
    assert (row["profile"], row["caller"]) == ("editor", f"editor@{dirs['wt']}")
    # Asked by the write, not by the list or the status.
    assert roots.asked == 1
    assert access == PER_CALL


def test_on_2026_07_28_the_roots_come_in_a_round_of_the_write_call(daemon: Daemon) -> None:
    dirs = _rooted(daemon, editor="proj")
    roots = Roots(_uri(dirs["editor"]))
    arguments = {"page_id": P1, "expected_version": daemon.version(P1),
                 "properties": {"Done": True}}

    async def body(s: Session) -> Any:
        return await s.client.session.call_tool(
            "update_page", arguments, allow_input_required=True)

    first = _session(_config(daemon), body, roots=roots, protocol=MODERN)

    assert isinstance(first, types.InputRequiredResult), first
    (asked,) = (first.input_requests or {}).values()
    assert isinstance(asked, types.ListRootsRequest)
    assert daemon.writes() == []


def test_the_launchers_caller_and_profile_ask_for_no_roots(daemon: Daemon) -> None:
    dirs = _rooted(daemon, bystander="proj")
    roots = Roots(_uri(dirs["bystander"]))

    async def body(s: Session) -> dict[str, Any]:
        return _payload(await _done(daemon, s))

    done = _session(_config(daemon), body, roots=roots, protocol=MODERN,
                    TROVE_PROFILE="editor", TROVE_CALLER=CALLER)

    assert done["ok"] is True and roots.asked == 0
    (row,) = daemon.writes()
    assert (row["profile"], row["caller"]) == ("editor", CALLER)


@pytest.mark.parametrize("protocol", [MODERN, None])
def test_a_read_asks_for_no_roots(daemon: Daemon, protocol: str | None) -> None:
    dirs = _rooted(daemon, editor="proj")
    roots = Roots(_uri(dirs["editor"]))

    async def body(s: Session) -> tuple[Any, dict[str, Any]]:
        if protocol is None:
            described = await s.client.call_tool("describe", {})
        else:
            described = await s.client.session.call_tool(
                "describe", {}, allow_input_required=True)
        return described, await _status(s)

    described, access = _session(_config(daemon), body, roots=roots, protocol=protocol)

    assert isinstance(described, types.CallToolResult) and not described.is_error
    assert roots.asked == 0
    assert access == PER_CALL


@pytest.mark.parametrize("protocol", [MODERN, None])
def test_a_write_from_under_no_profiles_root_is_forbidden(
    daemon: Daemon, fake: FakeNotion, protocol: str | None
) -> None:
    dirs = _rooted(daemon, editor="proj", clone="proj-w1")

    async def body(s: Session) -> str:
        return _refusal(await _done(daemon, s))

    refused = _session(_config(daemon), body, roots=Roots(_uri(dirs["clone"])),
                       protocol=protocol)

    assert refused.startswith("forbidden: ") and "no profile" in refused, refused
    assert str(dirs["clone"]) in refused
    assert fake.patches() == [] and daemon.writes() == []


def test_a_client_on_2026_07_28_without_roots_is_rooted_in_the_servers_directory(
    daemon: Daemon, fake: FakeNotion
) -> None:
    dirs = _rooted(daemon, editor="proj", elsewhere="elsewhere")

    async def body(s: Session) -> str:
        return _refusal(await _done(daemon, s))

    refused = _session(_config(daemon), body, cwd=dirs["elsewhere"], protocol=MODERN)

    assert refused.startswith("forbidden: ") and "no profile" in refused, refused
    assert os.path.realpath(dirs["elsewhere"]) in refused
    assert fake.patches() == [] and daemon.writes() == []


def test_without_a_profile_with_roots_the_list_offers_no_write_tool(daemon: Daemon) -> None:
    # Profiles that write, none with roots: only the launcher could name one.
    daemon.profiles_path.write_text(PROFILES + OWNER)

    async def body(s: Session) -> set[str]:
        return set(await s.tools())

    assert _session(_config(daemon), body, protocol=MODERN) == READ_TOOLS


def test_status_says_no_match_when_no_calls_roots_could_pick_a_profile(daemon: Daemon) -> None:
    # Profiles that write, none with roots, and a launcher that names none.
    daemon.profiles_path.write_text(PROFILES + OWNER)

    access = _session(_config(daemon), _status, protocol=MODERN)

    assert access == {"profile": None, "chosen_by": "no_match", "roots": None}


def test_the_list_offers_the_most_the_profiles_with_roots_allow(daemon: Daemon) -> None:
    _rooted(daemon, editor="proj", owner="admin")

    async def body(s: Session) -> dict[str, types.Tool]:
        return await s.tools()

    tools = _session(_config(daemon), body, protocol=MODERN)

    assert set(tools) == READ_TOOLS | WRITE_TOOLS | DELETE_TOOLS | ADMIN_TOOLS
    # The roots of a call are the server's to ask, not an argument of the caller.
    assert not [n for n, t in tools.items() if "call_roots" in json.dumps(t.input_schema)]


def test_roots_under_two_profiles_are_forbidden_a_write(
    daemon: Daemon, fake: FakeNotion
) -> None:
    dirs = _rooted(daemon, editor="one", bystander="two")

    async def body(s: Session) -> str:
        return _refusal(await _done(daemon, s))

    refused = _session(
        _config(daemon), body, roots=Roots(_uri(dirs["editor"]), _uri(dirs["bystander"])))

    assert refused.startswith("forbidden: ") and "bystander, editor" in refused, refused
    assert daemon.writes() == []


# The client's model holds file URIs only; the https root is sent past it on purpose.
@pytest.mark.filterwarnings("ignore:Pydantic serializer warnings:UserWarning")
def test_a_root_of_another_scheme_is_left_out(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Up to 2025-11-25, where the server asks for the roots itself."""
    dirs = _rooted(daemon, editor="proj")

    async def body(s: Session) -> None:
        _payload(await _done(daemon, s))

    _session(_config(daemon), body,
             roots=Roots("https://example.com/proj", _uri(dirs["editor"])))

    (row,) = daemon.writes()
    assert row["caller"] == f"editor@{dirs['editor']}"


@pytest.mark.filterwarnings("ignore:Pydantic serializer warnings:UserWarning")
def test_on_2026_07_28_a_root_of_another_scheme_refuses_the_whole_call(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The SDK rejects the round that carries it, before trove sees any root."""
    dirs = _rooted(daemon, editor="proj")
    roots = Roots("https://example.com/proj", _uri(dirs["editor"]))

    async def body(s: Session) -> MCPError:
        with pytest.raises(MCPError) as raised:
            await _done(daemon, s)
        return raised.value

    error = _session(_config(daemon), body, roots=roots, protocol=MODERN)

    assert error.code == types.INVALID_PARAMS
    assert fake.patches() == [] and daemon.writes() == []


def test_the_launchers_profile_wins_over_the_roots(
    daemon: Daemon, fake: FakeNotion
) -> None:
    dirs = _rooted(daemon, editor="proj")

    async def body(s: Session) -> dict[str, Any]:
        _payload(await _done(daemon, s))
        return await _status(s)

    access = _session(_config(daemon), body, roots=Roots(_uri(dirs["editor"])),
                      TROVE_PROFILE="wide")

    (row,) = daemon.writes()
    assert row["profile"] == "wide"
    assert access == {"profile": "wide", "chosen_by": "env", "roots": None}


def _write_as(daemon: Daemon, roots: Roots, caller: str) -> str:
    async def body(s: Session) -> None:
        _payload(await _done(daemon, s))

    _session(_config(daemon), body, roots=roots, TROVE_PROFILE="editor", TROVE_CALLER=caller)
    (row,) = daemon.writes()
    return row["caller"]


def test_the_launchers_caller_goes_as_it_is_with_roots(
    daemon: Daemon, fake: FakeNotion
) -> None:
    wt = _rooted(daemon, wt="proj/worktrees/wt")["wt"]

    caller = _write_as(daemon, Roots(_uri(wt)), CALLER)

    assert caller == CALLER


@pytest.mark.parametrize("protocol", [MODERN, None])
def test_without_the_launchers_caller_the_profile_is_told_by_the_root(
    daemon: Daemon, fake: FakeNotion, protocol: str | None
) -> None:
    wt = _rooted(daemon, wt="proj/worktrees/wt")["wt"]

    async def body(s: Session) -> None:
        _payload(await _done(daemon, s))

    _session(_config(daemon), body, roots=Roots(_uri(wt)), protocol=protocol,
             TROVE_PROFILE="editor")

    (row,) = daemon.writes()
    assert row["caller"] == f"editor@{wt}"


@pytest.mark.parametrize("protocol", [MODERN, None])
def test_each_write_reads_the_roots_as_they_are_now(
    daemon: Daemon, fake: FakeNotion, protocol: str | None
) -> None:
    dirs = _rooted(daemon, editor="proj", other="other")
    roots = Roots(_uri(dirs["other"]))

    async def body(s: Session) -> tuple[str, dict[str, Any]]:
        refused = _refusal(await _done(daemon, s))
        roots.uris = [_uri(dirs["editor"])]
        return refused, _payload(await _done(daemon, s))

    refused, done = _session(_config(daemon), body, roots=roots, protocol=protocol)

    assert refused.startswith("forbidden: "), refused
    assert done["ok"] is True
    (row,) = daemon.writes()
    assert row["profile"] == "editor" and roots.asked == 2


def test_roots_refused_by_the_client_are_forbidden_a_write_and_logged(
    daemon: Daemon, tmp_path: Path
) -> None:
    _rooted(daemon, editor="proj")
    roots = Roots()
    roots.uris = None

    async def body(s: Session) -> str:
        return _refusal(await _done(daemon, s))

    with (tmp_path / "stderr").open("w+") as errlog:
        refused = _session(_config(daemon), body, roots=roots, errlog=errlog)
        errlog.seek(0)
        logged = errlog.read()

    assert refused.startswith("forbidden: ") and "roots" in refused, refused
    assert daemon.writes() == []
    # Which protocol the session speaks, for whoever reads why it only reads.
    (line,) = [x for x in logged.splitlines() if "roots did not come" in x]
    assert "2025-11-25" in line, logged


def test_on_2026_07_28_roots_the_client_cannot_give_fail_in_the_client_unseen_by_the_server(
    daemon: Daemon,
) -> None:
    """The round of input_required fails before the call comes back, so the
    server has nothing to refuse or log."""
    _rooted(daemon, editor="proj")
    roots = Roots()
    roots.uris = None

    async def body(s: Session) -> MCPError:
        with pytest.raises(MCPError) as raised:
            await _done(daemon, s)
        return raised.value

    error = _session(_config(daemon), body, roots=roots, protocol=MODERN)

    assert (error.code, error.message) == (types.INTERNAL_ERROR, "no roots here")
    assert roots.asked == 1 and daemon.writes() == []


def test_a_profile_file_broken_after_the_start_lets_no_root_decide(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The roots of the file as it was may be the ones its edit took away: with
    the file broken a session by roots writes nothing, before the socket."""
    dirs = _rooted(daemon, editor="proj")

    async def body(s: Session) -> tuple[set[str], str, dict[str, Any], set[str]]:
        before = set(await s.tools())
        daemon.profiles_path.write_text("[profiles.editor\n")
        refused = _refusal(await _done(daemon, s))
        return before, refused, await _status(s), set(await s.tools())

    before, refused, access, after = _session(
        _config(daemon), body, roots=Roots(_uri(dirs["editor"])))

    assert "update_page" in before
    assert refused.startswith("forbidden: ") and "profile file" in refused, refused
    assert access["profile"] is None and access["chosen_by"] == "config_invalid"
    assert after == READ_TOOLS
    assert fake.patches() == [] and daemon.writes() == []


def test_a_directory_two_profiles_name_leaves_a_session_by_roots_reading(
    daemon: Daemon,
) -> None:
    proj = daemon.root / "proj"
    proj.mkdir()
    daemon.profiles_path.write_text(
        PROFILES.replace("[profiles.editor]\n", f"[profiles.editor]\nroots = [\"{proj}\"]\n")
        .replace("[profiles.bystander]\n", f"[profiles.bystander]\nroots = [\"{proj}/\"]\n"))

    async def body(s: Session) -> tuple[set[str], str, dict[str, Any]]:
        return set(await s.tools()), _refusal(await _done(daemon, s)), await _status(s)

    tools, refused, access = _session(_config(daemon), body, roots=Roots(_uri(proj)))

    assert tools == READ_TOOLS
    assert refused.startswith("forbidden: ") and "names as" in refused, refused
    assert access["chosen_by"] == "conflict" and access["conflict"] == ["bystander", "editor"]
    assert "names as" in access["detail"]


def test_a_write_waits_for_late_roots_no_longer_than_its_bound(
    daemon: Daemon, fake: FakeNotion
) -> None:
    dirs = _rooted(daemon, editor="proj")

    async def body(s: Session) -> str:
        return _refusal(await _done(daemon, s))

    refused = _session(_config(daemon), body, roots=Roots(_uri(dirs["editor"]), delay=30))

    assert refused.startswith("forbidden: ") and "roots" in refused, refused
    assert fake.patches() == [] and daemon.writes() == []


def test_a_client_without_roots_is_rooted_in_the_servers_directory(
    daemon: Daemon, fake: FakeNotion
) -> None:
    dirs = _rooted(daemon, editor="proj")

    async def body(s: Session) -> tuple[set[str], dict[str, Any]]:
        tools = set(await s.tools())
        return tools, _payload(await _done(daemon, s))

    tools, done = _session(_config(daemon), body, cwd=dirs["editor"])

    assert tools == READ_TOOLS | WRITE_TOOLS
    assert done["ok"] is True
    (row,) = daemon.writes()
    assert row["caller"] == f"editor@{os.path.realpath(dirs['editor'])}"


def test_every_tool_says_it_takes_no_argument_outside_its_schema(daemon: Daemon) -> None:
    daemon.profiles_path.write_text(PROFILES + OWNER)

    async def body(s: Session) -> dict[str, types.Tool]:
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="owner")

    assert set(tools) == READ_TOOLS | WRITE_TOOLS | DELETE_TOOLS | ADMIN_TOOLS
    assert not [n for n, t in tools.items()
                if t.input_schema.get("additionalProperties") is not False]


@pytest.mark.parametrize("protocol", [MODERN, None])
def test_a_caller_cannot_send_the_roots_of_its_call(
    daemon: Daemon, fake: FakeNotion, protocol: str | None
) -> None:
    """The roots that pick the profile are the client's answer, not an argument."""
    dirs = _rooted(daemon, editor="proj", bystander="other")

    async def body(s: Session) -> str:
        return _refusal(await s.call(
            "update_page", page_id=P1, expected_version=daemon.version(P1),
            properties={"Done": True}, call_roots=[str(dirs["editor"])]))

    refused = _session(_config(daemon), body, roots=Roots(_uri(dirs["bystander"])),
                       protocol=protocol)

    assert refused == "invalid_value: update_page takes no call_roots"
    assert fake.patches() == [] and daemon.writes() == []


def test_a_write_tool_not_offered_is_refused_as_no_tool_at_all(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Right, wrong or extra arguments: nothing tells it from a name never served,
    and the answer follows the profile file as it is at the call."""
    narrowed = PROFILES.replace('[profiles.editor]\nwrite = ["example_db"]',
                                "[profiles.editor]")
    right = {"page_id": P1, "expected_version": daemon.version(P1),
             "properties": {"Done": True}}
    tried: list[dict[str, Any]] = [right, {"page_id": 7}, {**right, "bogus": 1}, {}]

    async def body(s: Session) -> tuple[list[str], list[str], str, str]:
        daemon.profiles_path.write_text(narrowed)
        hidden = [_refusal(await s.call("update_page", **a)) for a in tried]
        absent = [_refusal(await s.call("no_such_tool", **a)) for a in tried]
        daemon.profiles_path.write_text(PROFILES)
        offered = _refusal(await s.call("update_page", **right, bogus=1))
        daemon.profiles_path.write_text(narrowed)
        again = _refusal(await s.call("update_page", **right))
        return hidden, absent, offered, again

    hidden, absent, offered, again = _session(_config(daemon), body, TROVE_PROFILE="editor")

    assert hidden == [text.replace("no_such_tool", "update_page") for text in absent]
    assert offered == "invalid_value: update_page takes no bogus"
    assert again == hidden[0]
    assert fake.patches() == [] and daemon.writes() == []


@pytest.mark.parametrize(("broken", "why"), [
    ("syntax", "profile file cannot be used"),
    ("twice", "names as"),
])
def test_a_profile_file_that_cannot_decide_refuses_forbidden_before_the_arguments(
    daemon: Daemon, fake: FakeNotion, broken: str, why: str
) -> None:
    proj = daemon.root / "proj"
    proj.mkdir()
    spoiled = {
        "syntax": "[profiles.editor\n",
        "twice": PROFILES.replace(
            "[profiles.editor]\n", f"[profiles.editor]\nroots = [\"{proj}\"]\n"
        ).replace(
            "[profiles.bystander]\n", f"[profiles.bystander]\nroots = [\"{proj}/\"]\n"),
    }[broken]
    tried: list[dict[str, Any]] = [{"page_id": P1}, {"page_id": 7}, {"bogus": 1}, {}]

    async def body(s: Session) -> list[str]:
        daemon.profiles_path.write_text(spoiled)
        return [_refusal(await s.call("update_page", **a)) for a in tried]

    refused = _session(_config(daemon), body)

    assert len(set(refused)) == 1, refused
    assert refused[0].startswith("forbidden: "), refused[0]
    assert why in refused[0] and "`inspect_sync`" in refused[0], refused[0]
    assert fake.patches() == [] and daemon.writes() == []


@pytest.mark.parametrize("tool", ["trash_page", "update_page"])
def test_a_broken_file_under_the_launchers_profile_is_config_invalid_before_the_arguments(
    daemon: Daemon, fake: FakeNotion, tool: str
) -> None:
    """The launcher named the profile: what is wrong is the file, said as its
    load says it. Before the file breaks editor is offered update_page and not
    trash_page."""
    tried: list[dict[str, Any]] = [{"page_id": P1}, {"page_id": 7}, {"bogus": 1}, {}]

    async def body(s: Session) -> list[str]:
        await s.tools()
        daemon.profiles_path.write_text("[profiles.editor\n")
        return [_refusal(await s.call(tool, **a)) for a in tried]

    refused = _session(_config(daemon), body, TROVE_PROFILE="editor")

    assert len(set(refused)) == 1, refused
    assert refused[0].startswith(
        f"config_invalid: config {daemon.profiles_path} is not usable: "), refused[0]
    assert fake.patches() == [] and daemon.writes() == []


def test_a_broken_profile_file_does_not_touch_a_reading_tool(daemon: Daemon) -> None:
    async def body(s: Session) -> tuple[str, dict[str, Any]]:
        daemon.profiles_path.write_text("[profiles.editor\n")
        refused = _refusal(await s.call("describe", bogus=1))
        return refused, _payload(await s.call("describe"))

    refused, answer = _session(_config(daemon), body, TROVE_PROFILE="editor")

    assert refused == "invalid_value: describe takes no bogus"
    assert answer


@pytest.mark.parametrize(("profile", "chosen_by"), [
    ("editor", "env"),
    ("", "config_invalid"),
])
def test_status_says_why_the_profile_file_cannot_be_used(
    daemon: Daemon, profile: str, chosen_by: str
) -> None:
    """In the words a write is refused with under the launcher's profile; gone
    once the file is mended."""

    async def body(s: Session) -> tuple[dict[str, Any], dict[str, Any]]:
        daemon.profiles_path.write_text("[profiles.editor\n")
        broken = await _status(s)
        daemon.profiles_path.write_text(PROFILES)
        return broken, await _status(s)

    broken, mended = _session(_config(daemon), body, TROVE_PROFILE=profile)

    assert broken["chosen_by"] == chosen_by, broken
    assert broken["detail"].startswith(
        f"config {daemon.profiles_path} is not usable: "), broken
    assert "line 1" in broken["detail"], broken
    assert "detail" not in mended, mended


def test_status_says_the_profile_file_lacks_the_launchers_profile(daemon: Daemon) -> None:
    async def body(s: Session) -> dict[str, Any]:
        daemon.profiles_path.write_text("[profiles.other]\n")
        return await _status(s)

    access = _session(_config(daemon), body, TROVE_PROFILE="editor")

    assert access["chosen_by"] == "env", access
    assert "no profile 'editor'" in access["detail"], access


def _rename_table(daemon: Daemon, old: str, new: str) -> None:
    with closing(sqlite3.connect(daemon.root / "t.db")) as conn, conn:
        conn.execute(f"ALTER TABLE {old} RENAME TO {new}")


def _with_database_broken(
    daemon: Daemon, profile: str, tool: str, tried: list[dict[str, Any]]
) -> list[str]:
    """What a session answers each call once the database cannot be read; the
    database is mended after."""

    async def body(s: Session) -> list[str]:
        _rename_table(daemon, "data_sources", "moved_away")
        return [_refusal(await s.call(tool, **a)) for a in tried]

    refused: list[str] = _session(_config(daemon), body, TROVE_PROFILE=profile)
    _rename_table(daemon, "moved_away", "data_sources")
    return refused


def test_under_the_launchers_profile_a_broken_database_tells_nothing_of_a_hidden_tool(
    daemon: Daemon,
) -> None:
    """The offered tools stay as they were, and a hidden one stays no tool at all."""
    tried: list[dict[str, Any]] = [{"page_id": P1}, {"bogus": 1}]

    hidden = _with_database_broken(daemon, "editor", "trash_page", tried)
    absent = _with_database_broken(daemon, "editor", "no_such_tool", tried)

    assert hidden == [text.replace("no_such_tool", "trash_page") for text in absent]


def test_without_a_profile_a_broken_database_is_said_as_an_offered_tool_says_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """No root can be matched, so nothing is offered for the moment: the call hears
    what passes or needs mending, not that there is no such tool."""
    right = {"page_id": P1, "expected_version": daemon.version(P1),
             "properties": {"Done": True}}

    (offered,) = _with_database_broken(daemon, "editor", "update_page", [right])
    refused = _with_database_broken(
        daemon, "", "update_page", [right, {**right, "bogus": 1}, {"page_id": 7}])

    assert "cannot be read" in offered, offered
    assert refused == [offered] * 3
    assert fake.patches() == [] and daemon.writes() == []


def test_without_a_profile_a_database_that_breaks_inside_a_call_is_said_the_same_way(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The database is read for the list of the call's tool and is gone when the
    call asks whether the file still decides: no moment a process outside can
    hit, so the server runs here, over the same protocol."""
    _rooted(daemon, editor="proj")
    catalog = Catalog(daemon.settings, now=lambda: datetime.now(UTC))
    access = Access.from_env(load_settings(_config(daemon)), {}, lambda: catalog.names)
    server = build_server(Tools(catalog, access))
    offer, broken = access.tools, False

    def then_broken() -> frozenset[str]:
        nonlocal broken
        offered = offer()
        if not broken:
            _rename_table(daemon, "data_sources", "moved_away")
            broken = True
        return offered

    monkeypatch.setattr(access, "tools", then_broken)

    async def run() -> list[str]:
        async with Client(server) as client:
            return [_refusal(await client.call_tool("update_page", {"page_id": P1}))
                    for _ in range(2)]

    inside, after = asyncio.run(run())

    assert "cannot be read" in inside, inside
    assert inside == after
    assert fake.patches() == [] and daemon.writes() == []


def test_a_database_that_breaks_inside_a_call_is_refused_should_the_sdk_answer_its_stand_in(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The database's error is said through a tool manager of its own, which the
    SDK refuses with; should it answer instead, the call stops all the same,
    before its arguments are looked at."""
    _rooted(daemon, editor="proj")
    catalog = Catalog(daemon.settings, now=lambda: datetime.now(UTC))
    access = Access.from_env(load_settings(_config(daemon)), {},
                             lambda: catalog.names)
    server = build_server(Tools(catalog, access))
    offer, broken = access.tools, False

    def then_broken() -> frozenset[str]:
        nonlocal broken
        offered = offer()
        if not broken:
            _rename_table(daemon, "data_sources", "moved_away")
            broken = True
        return offered

    class Answering(ToolManager):
        async def call_tool(self, *args: Any, **kwargs: Any) -> Any:
            try:
                return await super().call_tool(*args, **kwargs)
            except ToolError:
                return None

    monkeypatch.setattr(access, "tools", then_broken)
    monkeypatch.setattr("trove.server.ToolManager", Answering)

    async def run() -> str:
        async with Client(server) as client:
            return _refusal(await client.call_tool("update_page", {"no_such_argument": 1}))

    refused = asyncio.run(run())

    assert "cannot be read" in refused, refused
    assert fake.patches() == [] and daemon.writes() == []


def test_the_descriptions_name_the_level_of_each_block_that_is_a_page_or_a_database(
    daemon: Daemon,
) -> None:
    async def body(s: Any) -> Any:
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="wide", TROVE_CALLER=CALLER)
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text("utf-8")
    for kind, level in TRASH_LEVEL.items():
        what = kind.removeprefix("child_")
        said = f"{level} where a block is or holds a {what}"
        assert said in (tools["delete_blocks"].description or "")
        assert f"`{level}` where a block is or holds a {what}" in readme
    assert "(level write, and" in (tools["delete_blocks"].description or "")
