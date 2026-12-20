"""The parameters of each tool that writes, or reads through the daemon, as the
MCP server lists them, are the keys the daemon takes for its operation: two
declarations of one set, which nothing else holds together."""

from __future__ import annotations

from typing import Any

from daemon import Daemon
from mcp import types
from test_server_write import Session, _config, _session

from trove import write_protocol
from trove.sync import writes

# Keys of a request the server fills in itself, never a tool's parameter.
_FILLED = {"op", "profile", "caller"}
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
    taken = {name: table[name] - _FILLED - _NOT_OFFERED.get(name, set()) for name in through}
    differ = {name: (sorted(offered[name] - taken[name]), sorted(taken[name] - offered[name]))
              for name in through if offered[name] != taken[name]}
    assert differ == {}, differ
