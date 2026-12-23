"""README's tables against what they describe, and trove.example.toml with them.

Both ways: a tool the server lists has a row, and a row names a tool the server
lists. The rows offered "always" are the list of a session whose config has
none of [write], [bodies], [[briefing.sections]] and [dossier]
projects_collection. The table of [sync] keys is written into a config and
loaded, and so are the keys trove.example.toml shows commented out: both must
give the settings of a file that sets nothing.
"""

from __future__ import annotations

import asyncio
import re
import tomllib
from dataclasses import fields
from pathlib import Path

from db_fixtures import build, settings_toml, write_toml
from mcp.client import Client

from trove import scenarios as scenario_keys
from trove import settings
from trove.catalog import Catalog
from trove.db import now_utc
from trove.scenarios import load_scenarios
from trove.server import Tools, build_server
from trove.settings import SyncSettings, load_settings
from trove.write_access import Access
from trove.write_protocol import ANSWER_TIMEOUT_S

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
EXAMPLE = ROOT / "trove.example.toml"


def _table(heading: str, text: str | None = None) -> list[list[str]]:
    """The cells of each row of the table under `heading` in README (or `text`),
    up to the next heading of level 2 to 6: a line `# ` is a comment in a code
    block too, and README's one level-1 heading is its title."""
    whole = README.read_text(encoding="utf-8") if text is None else text
    section = re.split(r"\n#{2,6} ", whole.split(f"\n{heading}\n")[1])[0]
    lines = [line for line in section.splitlines() if line.startswith("|")]
    # past the header and its rule
    return [[cell.strip() for cell in line.strip("|").split("|")] for line in lines[2:]]


def _rows() -> dict[str, str]:
    """Each tool of README's table with what its row says in "offered"."""
    rows: dict[str, str] = {}
    for cells in _table("## Tools"):
        for name in re.findall(r"`([a-z_]+)`", cells[0]):
            rows[name] = cells[-1]
    return rows


def _listed(tmp_path: Path, *, everything: bool) -> set[str]:
    """What `tools/list` gives a client: of a config with nothing added, or with
    [write], [bodies], a briefing section, a
    dossier's collection and a profile that holds every level."""
    build(tmp_path / "t.db")
    text = settings_toml(tmp_path / "t.db")
    environ: dict[str, str] = {}
    if everything:
        profiles = tmp_path / "profiles.toml"
        profiles.write_text('[profiles.example-admin]\nadmin = ["*"]\n')
        # A listing opens no socket; the path only has to fit one.
        text += write_toml("/nonexistent/w.sock", profiles) + "[bodies]\nenabled = true\n"
        text += '[[briefing.sections]]\ntitle = "loans"\ncollection = "loans"\n'
        text += '[dossier]\nprojects_collection = "members"\n'
        environ["TROVE_PROFILE"] = "example-admin"
    config = tmp_path / "trove.toml"
    config.write_text(text)
    settings = load_settings(config, "example-host")
    catalog = Catalog(settings, now=now_utc)
    access = Access.from_env(settings, environ, lambda: catalog.names)
    server = build_server(Tools(catalog, load_scenarios(config), access))

    async def listed() -> set[str]:
        async with Client(server) as client:
            return {tool.name for tool in (await client.list_tools()).tools}

    return asyncio.run(listed())


def test_the_table_names_every_tool_the_server_can_list(tmp_path: Path) -> None:
    assert set(_rows()) == _listed(tmp_path, everything=True)


def test_the_rows_offered_always_are_the_list_with_nothing_added(tmp_path: Path) -> None:
    always = {name for name, offered in _rows().items() if offered == "always"}
    assert always == _listed(tmp_path, everything=False)


def _loaded(tmp_path: Path, assignments: list[str]) -> SyncSettings:
    """[sync] as a config with these lines in it loads."""
    config = tmp_path / "trove.toml"
    config.write_text(settings_toml(tmp_path / "t.db") + "\n[sync]\n" + "\n".join(assignments))
    return load_settings(config, "example-host").sync


# The default of a key unset unless the file sets it: no TOML value says it.
UNSET = "not set"


def _assert_the_defaults(tmp_path: Path, assignments: list[str]) -> None:
    named = [line.split("=")[0].strip() for line in assignments]
    assert sorted(named) == sorted(f.name for f in fields(SyncSettings))
    unset = [line for line in assignments if line.split("=", 1)[1].strip() == UNSET]
    assert all(getattr(SyncSettings(), line.split("=")[0].strip()) is None for line in unset)
    assert _loaded(tmp_path, [a for a in assignments if a not in unset]) == SyncSettings()


def test_a_table_is_read_up_to_the_next_heading_of_any_level() -> None:
    text = ("# Doc\n\n### First\n\n| a | b |\n|---|---|\n| one | 1 |\n\n"
            "### Second\n\n| a | b |\n|---|---|\n| two | 2 |\n\n## Next\n")

    assert _table("### First", text) == [["one", "1"]]


def test_the_table_of_sync_keys_names_every_key_with_its_default(tmp_path: Path) -> None:
    _assert_the_defaults(tmp_path, [
        f"{key.strip('`')} = {default.strip('`')}"
        for key, default, _ in _table("### The `[sync]` keys")
    ])


def test_the_example_config_shows_every_sync_key_with_its_default(tmp_path: Path) -> None:
    text = EXAMPLE.read_text(encoding="utf-8")
    assert tomllib.loads(text)["sync"] == {}  # shown, none set
    section = text.split("\n[sync]\n")[1].split("\n# -- ")[0]
    shown = re.findall(r"^# ([a-z_]+ = .+)$", section, re.MULTILINE)
    # A key unset by default is shown with a value to try, and its comment says so.
    unset = {f.name for f in fields(SyncSettings) if f.default is None}
    for n, line in enumerate(shown):
        if (key := line.split(" = ")[0]) in unset:
            assert UNSET in line.split("#")[1]
            shown[n] = f"{key} = {UNSET}"
    _assert_the_defaults(tmp_path, shown)


def _keys(table: object) -> set[str]:
    """Every key of a parsed TOML file, at any depth."""
    if isinstance(table, list):
        return {key for each in table for key in _keys(each)}
    if not isinstance(table, dict):
        return set()
    return set(table) | {key for value in table.values() for key in _keys(value)}


def test_the_example_config_loads_with_every_comment_sign_taken_off_and_shows_every_key(
    tmp_path: Path,
) -> None:
    text = re.sub(r'^# (\[+[\w.]+\]+$|[\w"]+ = )', r"\1", EXAMPLE.read_text(encoding="utf-8"), flags=re.MULTILINE)
    config = tmp_path / "trove.toml"
    config.write_text(text, encoding="utf-8")

    loaded = load_settings(config, "laptop")
    scenarios = load_scenarios(config)

    assert loaded.write is not None and loaded.write.accounts
    assert scenarios.briefing_sections and scenarios.projects_collection
    taken = (
        settings._SOURCE_KEYS | settings._WRITEBACK_KEYS | settings._PAGES_KEYS
        | {f.name for f in fields(settings.Host)} | {f.name for f in fields(settings.BodySettings)}
        | {f.name for f in fields(settings.WriteSettings)} | {f.name for f in fields(SyncSettings)}
        | scenario_keys._BRIEFING_KEYS | scenario_keys._DOSSIER_KEYS | scenario_keys._section_keys()
    ) - {"name"}
    assert taken - _keys(tomllib.loads(text)) == set()


def test_readme_says_how_long_the_server_waits_for_the_daemon() -> None:
    text = " ".join(README.read_text(encoding="utf-8").split())
    assert f"waits up to {ANSWER_TIMEOUT_S:g} s for the daemon's answer" in text


def test_readme_says_what_stands_for_today_in_a_briefing() -> None:
    assert "today_token" in README.read_text(encoding="utf-8")
