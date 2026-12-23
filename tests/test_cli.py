"""The commands answer --help and --version before they read any config, and end with
2 on one they cannot begin with."""

from __future__ import annotations

import os
import subprocess
import sys
from importlib import metadata
from pathlib import Path

import pytest

COMMANDS = ["trove", "trovemcp", "trove-sync"]


def _run(command: str, *flags: str, home: Path) -> subprocess.CompletedProcess[str]:
    """The command started where there is no config to find."""
    env = {name: value for name, value in os.environ.items()
           if not name.startswith(("TROVE_", "XDG_"))}
    env["HOME"] = str(home)
    return subprocess.run(
        [str(Path(sys.executable).with_name(command)), *flags], env=env, cwd=home, input="",
        check=False, capture_output=True, text=True, timeout=60,
    )


@pytest.mark.parametrize("command", COMMANDS)
def test_help_needs_no_config(command: str, tmp_path: Path) -> None:
    done = _run(command, "--help", home=tmp_path)

    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("usage:")
    assert "TROVE_CONFIG" in done.stdout


@pytest.mark.parametrize("command", COMMANDS)
def test_version_needs_no_config(command: str, tmp_path: Path) -> None:
    done = _run(command, "--version", home=tmp_path)

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().endswith(metadata.version("trovemcp"))


@pytest.mark.parametrize("text", [
    pytest.param(None, id="no-config"),
    pytest.param("[sync", id="no-toml"),
    pytest.param("[nothing]\n", id="unknown-key"),
])
@pytest.mark.parametrize("command", COMMANDS)
def test_a_config_it_cannot_begin_with_ends_the_command_with_2(
    command: str, text: str | None, tmp_path: Path
) -> None:
    if text is not None:
        folder = tmp_path / ".config" / "trove"
        folder.mkdir(parents=True)
        (folder / "trove.toml").write_text(text)

    done = _run(command, home=tmp_path)

    assert done.returncode == 2, done.stderr
    assert "trove.toml" in done.stderr
    assert "Traceback" not in done.stderr
    assert done.stdout == ""
