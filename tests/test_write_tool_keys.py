"""The parameters of each tool that writes, or reads through the daemon, as the
MCP server lists them, are the keys the daemon takes for its operation: two
declarations of one set, which nothing else holds together."""

from __future__ import annotations

from typing import Any

import pytest
from daemon import Daemon
from mcp import types
from test_server_write import Session, _config, _session

from trove import write_protocol
from trove.sync import writes

# Parameters the server takes for itself and does not send on: read_body cuts the
# body the daemon gives whole into pieces (`Tools.read_body` in server.py).
_SERVERS_OWN = {"read_body": {"offset", "max_chars"}}
# Keys the daemon takes that no tool offers: list_views only reads, and a dry run
# of it is the call itself; the daemon takes the keys every admin request does.
_NOT_OFFERED = {"list_views": {"dry_run"}}


def test_each_tool_through_the_daemon_takes_the_keys_of_its_operation(daemon: Daemon) -> None:
    async def body(s: Session) -> dict[str, types.Tool]:
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="wide")
    table: dict[str, Any] = {**writes.KEYS, **write_protocol.READ_KEYS}
    through = {name: tool for name, tool in tools.items() if name in table}

    assert set(table) - set(through) == set(), sorted(set(table) - set(through))
    offered = {name: set(tool.input_schema["properties"]) - _SERVERS_OWN.get(name, set())
               for name, tool in through.items()}
    taken = {name: table[name] - write_protocol.SERVER_KEYS - _NOT_OFFERED.get(name, set()) for name in through}
    differ = {name: (sorted(offered[name] - taken[name]), sorted(taken[name] - offered[name]))
              for name in through if offered[name] != taken[name]}
    assert differ == {}, differ


def _sample(name: str, schema: dict[str, Any]) -> Any:
    """A value of a parameter's type that no default is."""
    if "anyOf" in schema:
        schema = next(s for s in schema["anyOf"] if s.get("type") != "null")
    kind = schema["type"]
    if kind == "array":
        return [_sample(name, schema.get("items") or {"type": "string"})]
    return {"string": f"v-{name}", "integer": 7, "boolean": True, "object": {"k": name}}[kind]


def test_each_tool_through_the_daemon_sends_it_every_parameter(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    got: list[dict[str, Any]] = []

    def record(request: dict[str, Any], peer_uid: int | None) -> dict[str, Any]:
        got.append(request)
        return {"ok": False, "code": "invalid_value", "error": "recorded"}

    # The server was given `service.handle` when it was made.
    monkeypatch.setattr(daemon.server._server, "_handle", record)
    table: dict[str, Any] = {**writes.KEYS, **write_protocol.READ_KEYS}

    async def body(s: Session) -> dict[str, tuple[dict[str, Any], list[dict[str, Any]]]]:
        out = {}
        for name, tool in (await s.tools()).items():
            if name not in table:
                continue
            arguments = {
                key: _sample(key, schema)
                for key, schema in tool.input_schema["properties"].items()
                if key not in _SERVERS_OWN.get(name, set())
            }
            got.clear()
            await s.call(name, **arguments)
            out[name] = (arguments, list(got))
        return out

    calls = _session(_config(daemon), body, TROVE_PROFILE="wide")

    assert set(table) - set(calls) == set(), sorted(set(table) - set(calls))
    for name, (arguments, requests) in calls.items():
        assert len(requests) == 1, (name, requests)
        sent = {k: v for k, v in requests[0].items() if k not in write_protocol.SERVER_KEYS}
        assert (requests[0]["op"], sent) == (name, arguments), name
