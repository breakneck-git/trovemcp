"""The sync does not load the MCP server: the daemon runs without its SDK.

Every module of `trove.sync` is imported in a fresh interpreter, and neither
`trove.server` nor any module of the `mcp` package may be loaded on the way,
however indirectly.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SYNC = Path(__file__).resolve().parents[1] / "src" / "trove" / "sync"

_PROBE = """
import importlib, sys
for name in sys.argv[1:]:
    importlib.import_module(name)
loaded = sorted(m for m in sys.modules
                if m == "trove.server" or m == "mcp" or m.startswith("mcp."))
print("\\n".join(loaded))
"""


def test_no_module_of_the_sync_loads_the_mcp_server() -> None:
    modules = sorted(f"trove.sync.{path.stem}" for path in SYNC.glob("*.py")
                     if path.stem != "__init__")
    assert "trove.sync.export" in modules
    run = subprocess.run([sys.executable, "-c", _PROBE, *modules],
                         capture_output=True, text=True, check=True)
    assert run.stdout.split() == []
