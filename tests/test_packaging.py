"""The package as someone installing it from an index meets it.

Built with `uv build` from a copy of the tracked files, with files planted beside
them that a working clone holds and a release must not: so these need `uv`, and
the package index for the build backend and the dependencies.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import tarfile
import tomllib
import zipfile
from email import message_from_string
from pathlib import Path

import pytest
from db_fixtures import build, settings_toml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parent.parent
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]

# Files git does not track and a build from a working clone could pick up.
PLANTED = (
    "CLAUDE.local.md",
    "notes.md",
    "scratch/README.md",
    ".assistant/settings.json",
    ".assistant/copy/src/trove/server.py",
    "trove.toml",
    "profiles.toml",
)


@pytest.fixture(scope="module")
def dist(tmp_path_factory: pytest.TempPathFactory) -> Path:
    clone = tmp_path_factory.mktemp("clone")
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
    ).stdout.decode().split("\0")
    for name in filter(None, listed):
        if (ROOT / name).is_file():
            (clone / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, clone / name)
    for name in PLANTED:
        (clone / name).parent.mkdir(parents=True, exist_ok=True)
        (clone / name).write_text("not for a release\n")
    out = tmp_path_factory.mktemp("dist")
    subprocess.run(["uv", "build", "-o", str(out)], cwd=clone, check=True, capture_output=True)
    return out


def _wheel(dist: Path) -> Path:
    (wheel,) = dist.glob("*.whl")
    return wheel


def _sdist_names(dist: Path) -> set[str]:
    (sdist,) = dist.glob("*.tar.gz")
    with tarfile.open(sdist) as tar:
        return {m.name.split("/", 1)[1] for m in tar.getmembers() if m.isfile()}


def _metadata(dist: Path):
    with zipfile.ZipFile(_wheel(dist)) as wheel:
        name = f"{PROJECT['name']}-{PROJECT['version']}.dist-info/METADATA"
        return message_from_string(wheel.read(name).decode("utf-8"))


def test_the_sdist_holds_the_product_and_nothing_else(dist: Path) -> None:
    names = _sdist_names(dist)

    assert "src/trove/server.py" in names
    assert {n for n in names if not n.startswith("src/trove/")} == {
        ".gitignore",  # hatchling puts it in whatever the config says
        "CHANGELOG.md",
        "LICENSE",
        "PKG-INFO",
        "README.md",
        "pyproject.toml",
        "trove.example.toml",
    }


def test_the_wheel_holds_the_package_alone(dist: Path) -> None:
    with zipfile.ZipFile(_wheel(dist)) as wheel:
        names = wheel.namelist()

    info = f"{PROJECT['name']}-{PROJECT['version']}.dist-info/"
    assert "trove/server.py" in names
    assert [n for n in names if not n.startswith(("trove/", info))] == []


def test_the_page_on_the_index_links_nowhere_relative(dist: Path) -> None:
    """The index shows README away from the repository: a relative link there
    leads nowhere."""
    targets = re.findall(r"\]\(([^)\s]+)\)", str(_metadata(dist).get_payload()))

    assert targets
    assert [t for t in targets if not t.startswith(("https://", "#"))] == []


def test_the_command_named_like_the_package_serves_mcp(dist: Path, tmp_path: Path) -> None:
    """`uvx <package>` runs the command of that name: from the built wheel, in an
    environment of its own, over stdio."""
    build(tmp_path / "t.db")
    config = tmp_path / "trove.toml"
    config.write_text(settings_toml(tmp_path / "t.db"))
    env = {**os.environ, "TROVE_CONFIG": str(config), "TROVE_HOST": "example-host"}
    env.pop("TROVE_DB", None)
    env.pop("TROVE_PROFILE", None)
    params = StdioServerParameters(
        command="uvx",
        args=["--isolated", "--from", str(_wheel(dist)), PROJECT["name"]],
        env=env,
    )

    async def run():
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as session,
        ):
            started = await session.initialize()
            tools = await session.list_tools()
            return started.server_info.version, {tool.name for tool in tools.tools}

    version, tools = asyncio.run(run())

    assert version == PROJECT["version"]
    assert {"describe", "query", "status"} <= tools


def _server_json() -> dict:
    return json.loads((ROOT / "server.json").read_text(encoding="utf-8"))


def test_the_registry_entry_names_this_release_of_this_package() -> None:
    entry = _server_json()
    (package,) = entry["packages"]

    assert entry["version"] == PROJECT["version"]
    assert package["version"] == PROJECT["version"]
    assert package["registryType"] == "pypi"
    assert package["identifier"] == PROJECT["name"]
    assert package["transport"] == {"type": "stdio"}


def test_the_page_on_the_index_claims_the_registry_name(dist: Path) -> None:
    """The registry takes a PyPI package for a name only if the package's page
    says so."""
    assert f"mcp-name: {_server_json()['name']}" in _metadata(dist).get_payload()
