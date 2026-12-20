"""The hints each MCP tool is marked with: three kinds of tool, each with all
four hints set, as one left out is for the client to guess."""

from __future__ import annotations

from mcp.types import ToolAnnotations

# A read of the synced database alone.
READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)

# A read of Notion itself, through the daemon: list_views, read_body, list_templates.
LIVE_READ = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True
)

# A write changes what is there in Notion; the journal can take it back.
WRITES = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
)
