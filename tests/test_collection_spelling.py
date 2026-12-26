"""One collection, two spellings of its name: an accent typed as a character of its own
(NFD) names what the same letter with it (NFC) does, for the tools that read the
database and for the daemon, whose profile file may spell it either way too.

Every id, name and value is invented.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import daemon as daemon_module
import pytest
from daemon import DS_OTHER, OTHER, P2, Daemon
from db_fixtures import NOW_DT, SyncDb, page_id, settings_for
from fake_notion import FakeNotion
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent
from test_body_search import Bodies, kept_settings, tools_for

from trove.catalog import Catalog
from trove.server import Tools, _names_spelled, build_server
from trove.settings import BodySettings, Settings
from trove.version import schema_hash
from trove.write_access import Access

NAME = "stra\u00dfe_\u00e9"
APART = "stra\u00dfe_e\u0301"


# -- the tools that read ----------------------------------------------------------


def renamed(sync_db: SyncDb, settings: Settings) -> Settings:
    """`settings` and the synthetic database, its `loans` under `NAME`."""
    with sync_db.conn:
        for table in ("data_sources", "sync_state"):
            sync_db.conn.execute(
                f"UPDATE {table} SET collection = ? WHERE collection = 'loans'", (NAME,))
    return replace(settings, sources=tuple(
        replace(s, name=NAME) if s.name == "loans" else s for s in settings.sources))


def called(tools: Tools, name: str, **arguments: Any) -> dict[str, Any]:
    """The answer of a call as the server takes it from a client."""
    result = asyncio.run(build_server(tools).call_tool(name, arguments))
    assert isinstance(result, CallToolResult)
    (content,) = result.content
    assert isinstance(content, TextContent)
    return json.loads(content.text)


def test_query_and_aggregate_find_the_collection_by_either_spelling(sync_db: SyncDb) -> None:
    tools = tools_for(sync_db, renamed(sync_db, settings_for(sync_db.path)))
    asked = called(tools, "query", collection=APART)
    assert asked["count"] == 2
    assert asked == called(tools, "query", collection=NAME)
    assert called(tools, "aggregate", collection=APART, group_by="Status") == called(
        tools, "aggregate", collection=NAME, group_by="Status")


def test_search_takes_two_spellings_for_one_collection(
    sync_db: SyncDb, fake: FakeNotion
) -> None:
    settings = renamed(sync_db, kept_settings(sync_db))
    kept = Bodies(sync_db, fake)
    kept.put(page_id(11), "check the chuck")
    kept.read(settings)
    answer = called(tools_for(sync_db, settings), "search", text="chuck",
                    collections=[APART, NAME])
    assert [(hit["id"], hit["collection"]) for hit in answer["items"]] == [(page_id(11), NAME)]


@pytest.mark.parametrize("escaped", [True, False], ids=["escaped", "as typed"])
def test_search_takes_either_spelling_in_a_list_sent_as_the_text_of_its_json(
    sync_db: SyncDb, fake: FakeNotion, escaped: bool
) -> None:
    """Some clients send a list so, and the SDK reads it."""
    settings = renamed(sync_db, kept_settings(sync_db))
    kept = Bodies(sync_db, fake)
    kept.put(page_id(11), "check the chuck")
    kept.read(settings)
    tools = tools_for(sync_db, settings)
    listed = called(tools, "search", text="chuck", collections=[APART])
    assert [hit["collection"] for hit in listed["items"]] == [NAME]

    sent = json.dumps([APART], ensure_ascii=escaped)
    assert called(tools, "search", text="chuck", collections=sent) == listed


@pytest.mark.parametrize("sent", [
    f'["{APART}"', APART, f'"{APART}"', f'{{"name": "{APART}"}}', "5", "[" * 100_000,
], ids=["broken", "a name", "a text", "an object", "a number", "too deep"])
def test_a_text_that_is_the_json_of_no_list_is_refused_as_what_was_sent(
    sync_db: SyncDb, sent: str
) -> None:
    tools = tools_for(sync_db, renamed(sync_db, kept_settings(sync_db)))
    with pytest.raises(ToolError, match="invalid_value: .*collections") as refused:
        called(tools, "search", text="drill", collections=sent)
    assert NAME not in str(refused.value)


# -- the daemon -------------------------------------------------------------------


@pytest.fixture(name="daemon")
def spelled_daemon(
    short_dir: Path, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Daemon]:
    """The daemon with the third collection under `NAME`, and a profile that spells it apart."""
    monkeypatch.setattr(daemon_module, "OTHER", replace(OTHER, name=NAME))
    d = Daemon(short_dir, fake)
    d.profiles_path.write_text(
        f'[profiles.owner]\nadmin = ["{APART}", "example_db"]\n', encoding="utf-8")
    yield d
    d.close()


def test_every_argument_that_names_a_collection_is_one_the_server_spells(
    daemon: Daemon,
) -> None:
    """A tool that takes such a name under another key would pass it on as typed."""
    settings = replace(daemon.settings, bodies=BodySettings(enabled=True))
    catalog = Catalog(settings, now=lambda: NOW_DT)
    access = Access.from_env(settings, {"TROVE_PROFILE": "owner"}, lambda: catalog.names)
    server = build_server(Tools(catalog, access))
    tools = asyncio.run(MCPServer.list_tools(server))
    keys = {tool.name: {key for key in tool.input_schema["properties"]
                        if "collection" in key or key == "parent"} for tool in tools}
    assert {name: found for name, found in keys.items() if found} == {
        "query": {"collection"}, "aggregate": {"collection"}, "search": {"collections"},
        "list_templates": {"collection"}, "create_page": {"parent"}, "move_page": {"parent"},
        "create_database": {"parent"},
        **{name: {"collection"} for name in (
            "update_schema", "update_schema_destructive", "update_database",
            "trash_database", "restore_database", "list_views", "create_view")},
    }
    assert _names_spelled({"collection": APART, "collections": [APART], "parent": {
        "collection": APART}, "text": APART}) == {
        "collection": NAME, "collections": [NAME], "parent": {"collection": NAME},
        "text": APART}


def test_a_write_finds_the_collection_and_its_profile_by_either_spelling(
    daemon: Daemon, fake: FakeNotion
) -> None:
    listed = daemon.call(op="list_templates", collection=APART)
    assert listed["ok"] is True and listed["collection"] == NAME, listed
    viewed = daemon.call(op="list_views", profile="owner", collection=APART)
    assert viewed["ok"] is True and viewed["collection"] == NAME, viewed
    moved = daemon.call(op="move_page", profile="owner", page_id=P2,
                        parent={"collection": APART})
    assert moved["ok"] is True and moved["moved"]["to"] == {"collection": NAME}, moved

    held = daemon.conn.execute("SELECT schema_json FROM data_sources WHERE id = ?",
                               (DS_OTHER,)).fetchone()[0]
    changed = daemon.call(
        op="update_schema", profile="owner", collection=APART,
        changes=[{"op": "add_property", "name": "Size", "type": "number"}],
        expected_schema_hash=schema_hash(json.loads(held)["properties"]))
    assert changed["ok"] is True, changed
    assert {row["collection"] for row in daemon.writes()} == {NAME}


def test_a_create_repeated_in_the_other_spelling_is_the_same_request(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first, again = (
        daemon.call(op="create_page", profile="owner", parent={"collection": name},
                    properties={"Name": "One"}, idempotency_key="k1")
        for name in (APART, NAME))
    assert first["ok"] is True and again["ok"] is True, (first, again)
    assert again["page"]["id"] == first["page"]["id"] and "input_differed" not in again, again
    assert len(fake.children) == 1


NAMED: dict[str, dict[str, Any]] = {
    "create_page": {"parent": {"collection": APART}, "properties": {"Name": "One"}},
    "move_page": {"parent": {"collection": APART}, "page_id": P2},
    "update_schema": {"collection": APART},
    "update_schema_destructive": {"collection": APART},
    "update_database": {"collection": APART, "title": "Other"},
    "trash_database": {"collection": APART},
    "restore_database": {"collection": APART},
    "list_views": {"collection": APART},
    "create_view": {"collection": APART},
}


@pytest.mark.parametrize("op", NAMED)
def test_the_other_spelling_gets_past_no_profile(daemon: Daemon, op: str) -> None:
    """The right is looked for under the name of the collection found, and the refusal
    and the journal say that name."""
    daemon.profiles_path.write_text(
        '[profiles.owner]\nadmin = ["example_db"]\n', encoding="utf-8")
    refused = daemon.call(op=op, profile="owner", **NAMED[op])
    assert refused["ok"] is False and refused["code"] == "forbidden", refused
    assert repr(NAME) in refused["error"] and APART not in refused["error"], refused
    assert daemon.sent() == []
