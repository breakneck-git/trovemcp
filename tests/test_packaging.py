"""The package as someone installing it from an index meets it.

Built with `uv build` from a copy of the tracked files, with files planted beside
them that a working clone holds and a release must not: so these need `uv`, and
the package index for the build backend and the dependencies.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from email import message_from_string
from importlib import metadata
from pathlib import Path

import pytest
from db_fixtures import build, settings_toml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from surface import environment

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
    built = subprocess.run(
        ["uv", "build", "-o", str(out)], cwd=clone, check=False, capture_output=True, text=True,
        env=_no_cache(),
    )
    assert built.returncode == 0, built.stderr
    return out


def _no_cache() -> dict[str, str]:
    """The environment of a uv that keeps nothing: each run would leave 32 MB in the cache
    of whoever runs the tests."""
    return {**os.environ, "UV_NO_CACHE": "1"}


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
    env = {**_no_cache(), "TROVE_CONFIG": str(config), "TROVE_HOST": "example-host"}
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
    assert {"describe", "query", "inspect_sync"} <= tools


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


def test_the_registry_entry_names_every_variable_the_server_reads() -> None:
    """A client sets the server up from the entry: a variable it leaves out is not offered."""
    (package,) = _server_json()["packages"]
    of_the_sync = {"TROVE_NOTION_TOKEN", "TROVE_SYNC_VERSION"}

    assert {v["name"] for v in package["environmentVariables"]} \
        == set(environment()) - of_the_sync


def test_the_page_on_the_index_claims_the_registry_name(dist: Path) -> None:
    """The registry takes a PyPI package for a name only if the package's page
    says so."""
    claim = f"mcp-name: {re.escape(_server_json()['name'])}"
    # The name has to end there: at a space, a line break, a tag or the end of a
    # comment. Glued to a full stop it is another name to the registry.
    assert re.search(claim + r"(?=\s|<|-->|\Z)", str(_metadata(dist).get_payload()))


# The two places where README names the version its worked example upgrades from;
# anywhere else an older version is a stale one.
UPGRADED_FROM = ("from `v0.1.0`", "git checkout v0.1.0")


def test_readme_installs_the_version_of_the_package() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for place in UPGRADED_FROM:
        assert readme.count(place) == 1, place
        readme = readme.replace(place, "")

    assert set(re.findall(r"\bv\d+\.\d+\.\d+\b", readme)) == {f"v{PROJECT['version']}"}
    # `uvx trovemcp@0.3.2`: every command from PyPI is pinned, and to this version.
    assert set(re.findall(r"\btrovemcp@(\d[\w.]*\w)", readme)) == {PROJECT["version"]}
    assert not re.search(r"uvx (--from )?trovemcp(?!@)", readme)


def test_every_package_the_product_imports_is_a_dependency_it_declares() -> None:
    """An import that comes in only as a dependency of a dependency breaks the
    day that one drops it."""
    imported: set[str] = set()
    for path in (ROOT / "src" / "trove").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imported |= {alias.name.partition(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.partition(".")[0])
    outside = imported - set(sys.stdlib_module_names) - {"trove"}
    providers = metadata.packages_distributions()
    needed = {_canonical(d) for module in outside for d in providers.get(module, [module])}
    declared = {_canonical(re.split(r"[<>=!~;\[ ]", d, maxsplit=1)[0])
                for d in PROJECT["dependencies"]}

    assert needed <= declared, sorted(needed - declared)


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def test_the_changelog_has_the_version_of_the_package_and_its_links() -> None:
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    version = PROJECT["version"]
    repository = PROJECT["urls"]["Repository"]

    heading = rf"^## \[{re.escape(version)}\] - \d{{4}}-\d\d-\d\d$"

    assert re.search(heading, changelog, re.MULTILINE)
    assert f"\n[Unreleased]: {repository}/compare/v{version}...HEAD\n" in changelog
    assert f"\n[{version}]: {repository}/releases/tag/v{version}\n" in changelog


def test_the_security_policy_supports_the_minor_version_of_the_package_alone() -> None:
    """Fixes come out in a new version only, so no older one is supported."""
    policy = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    minor = ".".join(PROJECT["version"].split(".")[:2])

    supported = re.findall(r"^\| (.+?) \| yes \|$", policy, re.MULTILINE)

    assert supported == [f"{minor}.x"]
