"""The commands answer --help and --version before they read any config."""

from __future__ import annotations

import os
import subprocess
import sys
from importlib import metadata
from pathlib import Path

import pytest

COMMANDS = ["trove", "trovemcp", "trove-sync"]


def _run(command: str, flag: str, home: Path) -> subprocess.CompletedProcess[str]:
    """The command started where there is no config to find."""
    env = {name: value for name, value in os.environ.items()
           if not name.startswith(("TROVE_", "XDG_"))}
    env["HOME"] = str(home)
    return subprocess.run(
        [str(Path(sys.executable).with_name(command)), flag], env=env, cwd=home, input="",
        check=False, capture_output=True, text=True, timeout=60,
    )


@pytest.mark.parametrize("command", COMMANDS)
def test_help_needs_no_config(command: str, tmp_path: Path) -> None:
    done = _run(command, "--help", tmp_path)

    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("usage:")
    assert "TROVE_CONFIG" in done.stdout


@pytest.mark.parametrize("command", COMMANDS)
def test_version_needs_no_config(command: str, tmp_path: Path) -> None:
    done = _run(command, "--version", tmp_path)

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().endswith(metadata.version("trovemcp"))
