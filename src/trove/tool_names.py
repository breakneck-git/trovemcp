"""The names of the tools that other parts of Trove name: a refusal, a description, the
log. Each is spelled here and nowhere else. No imports: the sync takes them too, and it
runs without the MCP server's SDK."""

from __future__ import annotations

INSPECT_SYNC = "inspect_sync"
LIST_WRITES = "list_writes"
# The operation the server sends the daemon too, as the name of every tool it asks by.
LIST_COMMENTS = "list_comments"
