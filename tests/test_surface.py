"""What users hold on to is what `surface.json` says, and README promises no other.

A name taken away or a default changed by accident is red here before a release; one
meant is written into the changelog and into the snapshot (`surface.py`). The keys and
the defaults of the config are compared with what a config that is read answers, too: the
snapshot takes them from the classes and the sets that reading it goes by.
"""

from __future__ import annotations

import ast
import json
import os
import re
from dataclasses import fields
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from db_fixtures import NOW, NOW_DT, SyncDb, build, settings_for
from surface import (
    DEFAULT_NOT_PROMISED,
    NOT_PROMISED,
    PARTS,
    ROOT,
    SNAPSHOT,
    differences,
    own_environment,
    rendered,
    trees,
    types,
)

from trove import db, profiles, settings
from trove.catalog import Catalog
from trove.errors import ConfigInvalid
from trove.server import Tools

COMMAND = "uv run python tests/surface.py"
# Those README names beside the promised ones: for who works on Trove, and one gone.
OTHERS_IN_README = {"TROVE_DEPLOYMENT_GUARD", "TROVE_TEST_WORKERS", "TROVE_HEARTBEAT_URL"}
ID = "00000000-0000-4000-8000-0000000000a1"


def _snapshot() -> dict[str, Any]:
    held: dict[str, Any] = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    return held


def _report(broken: list[str], added: list[str]) -> str:
    groups = [
        ("removed, renamed, made required or given another default — Breaking:", broken),
        ("added — update the snapshot and the changelog:", added),
    ]
    return "\n\n".join([
        "tests/surface.json does not hold what the code offers.",
        *("\n".join([title, *(f"  {line}" for line in lines)]) for title, lines in groups if lines),
        ("If it is meant, write it into CHANGELOG.md, what is in the first group marked "
         f"**Breaking**, and update the snapshot:\n  {COMMAND}"),
    ])


@pytest.mark.parametrize("part", PARTS)
def test_the_surface_is_the_one_agreed_on(part: str, tmp_path: Path) -> None:
    broken, added = differences(_snapshot()[part], PARTS[part](tmp_path), part)

    if broken or added:
        pytest.fail(_report(broken, added), pytrace=False)


def test_the_snapshot_is_as_the_command_writes_it() -> None:
    held = _snapshot()

    assert held.keys() == PARTS.keys()
    assert SNAPSHOT.read_text(encoding="utf-8") == rendered(held), f"written by hand? {COMMAND}"


# -- the comparison ------------------------------------------------------------------

LIMIT = {"types": ["integer"], "required": False, "default": 50}
TEXT = {"types": ["string"], "required": True}
WAS = {"tools": {"find": {"limit": LIMIT, "text": TEXT}}, "names": ["A", "B"]}


def _find(**arguments: Any) -> dict[str, Any]:
    return {**WAS, "tools": {"find": {"limit": LIMIT, "text": TEXT, **arguments}}}


@pytest.mark.parametrize(("now", "broken", "added"), [
    pytest.param(WAS, [], [], id="the-same"),
    pytest.param({**WAS, "tools": {"seek": WAS["tools"]["find"]}},  # type: ignore[index]
                 ["tools / find"], ["tools / seek"], id="a-tool-renamed"),
    pytest.param({**WAS, "tools": {"find": {"most": LIMIT, "text": TEXT}}},
                 ["tools / find / limit"], ["tools / find / most"], id="an-argument-renamed"),
    pytest.param(_find(limit={**LIMIT, "default": 20}),
                 ["tools / find / limit: default 50, now 20"], [], id="another-default"),
    pytest.param(_find(limit={**LIMIT, "default": None}),
                 ["tools / find / limit: default 50, now null"], [], id="a-default-of-null"),
    pytest.param(_find(limit={"types": ["integer"], "required": False}),
                 ["tools / find / limit: default 50, now not said"], [], id="a-default-unsaid"),
    pytest.param(_find(limit={"types": ["integer"], "required": True}),
                 ["tools / find / limit: required now"], [], id="made-required"),
    pytest.param(_find(more=TEXT),
                 ["tools / find / more: new and required"], [], id="a-new-one-required"),
    pytest.param(_find(limit={**LIMIT, "types": ["string"]}),
                 ["tools / find / limit / types: integer"],
                 ["tools / find / limit / types: string"], id="another-type"),
    pytest.param(_find(limit={**LIMIT, "types": ["integer", "null"]}),
                 [], ["tools / find / limit / types: null"], id="one-more-type"),
    pytest.param(_find(more=LIMIT), [], ["tools / find / more"], id="a-new-optional-one"),
    pytest.param(_find(text={**TEXT, "required": False, "default": ""}),
                 [], ["tools / find / text: not required any more"], id="made-optional"),
    pytest.param({**WAS, "tools": {**WAS["tools"], "seek": {"required": TEXT}}},  # type: ignore[dict-item]
                 [], ["tools / seek"], id="a-new-tool-with-a-required-argument"),
    pytest.param({**WAS, "names": ["B", "C"]}, ["names: A"], ["names: C"], id="a-name-renamed"),
])
def test_what_breaks_is_told_from_what_is_new(
    now: dict[str, Any], broken: list[str], added: list[str]
) -> None:
    assert differences(WAS, now) == (broken, added)


def test_false_and_zero_are_two_defaults() -> None:
    assert differences({"a": {"required": False, "default": False}},
                       {"a": {"required": False, "default": 0}}) == (
        ["a: default false, now 0"], [])


def test_the_two_groups_are_told_apart_with_the_command_that_updates() -> None:
    said = _report(["tools / find"], ["tools / seek"])

    breaking, new = said.index("— Breaking:\n  tools / find\n"), said.index("added — ")
    assert breaking < new < said.index("\n  tools / seek\n") < said.index(COMMAND)


@pytest.mark.parametrize(("schema", "said"), [
    ({"type": "integer", "title": "Limit", "description": "how many", "default": 5}, ["integer"]),
    ({"anyOf": [{"type": "string"}, {"type": "null"}]}, ["null", "string"]),
    ({"type": "object", "additionalProperties": True}, ["object"]),
    ({"type": "object"}, ["object"]),
    ({"type": "object", "additionalProperties": {"type": "string"}}, ["object of string"]),
    ({"type": "array", "items": {"type": "object", "additionalProperties": True}},
     ["array of object"]),
    ({"type": "string", "enum": ["a", "b"]}, ['string {"enum": ["a", "b"]}']),
])
def test_a_type_is_told_without_the_words_for_people(
    schema: dict[str, Any], said: list[str]
) -> None:
    assert types(schema) == said


MODEL = {"$ref": "#/$defs/Place"}


@pytest.mark.parametrize("schema", [
    MODEL,
    {"type": "array", "items": {"anyOf": [MODEL, {"type": "null"}]}},
    {"oneOf": [MODEL, {"type": "null"}], "discriminator": {"propertyName": "kind"}},
    {"allOf": [MODEL]},
    {"type": "array", "prefixItems": [{"type": "string"}, MODEL]},
    {"type": "object", "properties": {"place": MODEL}},
])
def test_an_argument_that_is_a_model_of_its_own_is_not_passed_by(schema: dict[str, Any]) -> None:
    with pytest.raises(NotImplementedError, match=r"#/\$defs/Place.*would not hold its fields"):
        types(schema)


# -- the config as it is read -----------------------------------------------------------

SOURCE = f'[[sources]]\nname = "example_db"\ndata_source_id = "{ID}"\n'
SYNC = '[sync]\ndb_path = "t.db"\n'
# An absolute path: one in the test's folder may be too long for a socket.
WRITE = '[write]\nsocket = "/w.sock"\nprofiles = "profiles.toml"\n'


def _load(folder: Path, text: str) -> settings.Settings:
    config = folder / "trove.toml"
    config.write_text(text)
    with mock.patch.dict(os.environ, own_environment(), clear=True):
        return settings.load_settings(config)


@pytest.mark.parametrize(("table", "text"), [
    ("tables", "nothing = 1\n"),
    ("[sync]", SYNC + "nothing = 1\n"),
    ("[hosts.<name>]", "[hosts.here]\nnothing = 1\n"),
    ("[[sources]]", SOURCE + "nothing = 1\n"),
    ("[write]", SYNC + "[write]\nnothing = 1\n"),
    ("[bodies]", SYNC + "[bodies]\nnothing = 1\n"),
])
def test_the_snapshot_has_the_keys_a_refused_config_is_told_of(
    tmp_path: Path, table: str, text: str
) -> None:
    with pytest.raises(ConfigInvalid) as refused:
        _load(tmp_path, text)

    known = str(refused.value).split("; known: ")[1].split(", ")
    # Those that do nothing are taken, and a refusal does not offer them.
    idle = {key for held, key in settings._UNUSED if table.startswith(f"[{held}.")}
    assert sorted(known) == sorted(set(_snapshot()["trove.toml"][table]) - idle)


@pytest.mark.parametrize(("table", "text"), [
    ("tables", "[nothing]\n"),
    ("[profiles.<name>]", "[profiles.example]\nnothing = 1\n"),
])
def test_the_snapshot_has_the_keys_a_refused_profile_file_is_told_of(
    table: str, text: str
) -> None:
    with pytest.raises(ConfigInvalid) as refused:
        profiles.parse(text, [], "profiles.toml")

    known = str(refused.value).split("; known: ")[1].split(", ")
    assert sorted(known) == sorted(_snapshot()["profile file"][table])


def test_a_file_of_the_required_keys_alone_is_read_as_the_defaults_say(tmp_path: Path) -> None:
    """What the classes declare, which the snapshot takes, is what a config gets."""
    loaded = _load(tmp_path, f"{SYNC}{SOURCE}{WRITE}"
                             '[[sources]]\nname = "pages"\n[bodies]\n')

    assert loaded.sync == settings.SyncSettings()
    assert loaded.host == settings.Host(name="", db_path=tmp_path / "t.db")
    assert loaded.sources == (
        settings.Source(name="example_db", data_source_id=ID),
        settings.Source(name="pages", data_source_id="pages"))
    assert loaded.write == settings.WriteSettings(
        socket=Path("/w.sock"), profiles=tmp_path / "profiles.toml")
    assert loaded.bodies == settings.BodySettings()
    assert _load(tmp_path, SYNC).bodies == settings.BodySettings()
    assert profiles.parse("[profiles.example]\n", [], "profiles.toml") == {
        "example": profiles.Profile(name="example")}


def test_every_key_that_does_something_has_its_default_or_is_required() -> None:
    """A key the class it is read into does not declare would stand in the snapshot with
    no default, and a change of it would pass."""
    held = _snapshot()
    idle = {key for _, key in settings._UNUSED}
    unsaid = [
        key for file in ("trove.toml", "profile file")
        for table, keys in held[file].items() if table != "tables"
        for key, one in keys.items()
        if not one["required"] and "default" not in one and key not in idle
        and (table, key) not in DEFAULT_NOT_PROMISED
    ]
    assert unsaid == []
    assert {field.name for field in fields(settings.Source)} == set(held["trove.toml"]["[[sources]]"])


# -- the rows of `inspect_sync` and `list_writes` ---------------------------------------


def _rows_answered(sync: SyncDb) -> list[Any]:
    tools = Tools(Catalog(settings_for(sync.path), now=lambda: NOW_DT))
    status = tools.inspect_sync()
    return [status["sync_state"], status["sync_runs"], tools.list_writes()["writes"]]


def test_a_column_a_later_version_adds_is_in_no_answer(sync_db: SyncDb) -> None:
    """A server reads the database of a newer sync whose schema only adds."""
    sync_db.conn.execute("INSERT INTO sync_runs(kind, started_at) VALUES ('full', ?)", (NOW,))
    sync_db.conn.execute(
        "INSERT INTO writes(created_at, op, state) VALUES (?, 'update_page', 'done')", (NOW,))
    sync_db.conn.commit()
    before = _rows_answered(sync_db)
    assert all(before)

    for table in ("sync_state", "sync_runs", "writes"):
        sync_db.conn.execute(f"ALTER TABLE {table} ADD COLUMN extra TEXT DEFAULT 'x'")
    sync_db.conn.commit()

    assert json.dumps(_rows_answered(sync_db)) == json.dumps(before)


def test_the_oldest_schema_a_server_reads_has_every_column_it_asks_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A column named in the answers and added by a later migration would have the server
    fail on a database it says it reads: `MIN_READ_SCHEMA` goes up with it."""
    with monkeypatch.context() as m:
        m.setattr(db, "SCHEMA_VERSION", db.MIN_READ_SCHEMA)
        old = build(tmp_path / "t.db")
    try:
        assert old.conn.execute("SELECT value FROM sync_meta WHERE key = 'db_schema'").fetchone()[
            0] == str(db.MIN_READ_SCHEMA)
        states, runs, writes = _rows_answered(old)
    finally:
        old.close()
    assert states and (runs, writes) == ([], [])


# -- the environment and README ----------------------------------------------------------


def test_a_variable_the_code_names_is_one_it_is_seen_to_read() -> None:
    """The snapshot has what is asked for by `environ.get(...)`: a variable read any other
    way would be missing from it, and is seen here by its name."""
    named = {node.value for tree in trees().values() for node in ast.walk(tree)
             if isinstance(node, ast.Constant) and isinstance(node.value, str)
             and re.fullmatch(r"TROVE_[A-Z0-9_]+", node.value)}
    assert named == {*_snapshot()["environment"], *NOT_PROMISED}


def test_readme_promises_the_variables_the_keys_and_the_commands_of_the_snapshot() -> None:
    held = _snapshot()
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("\n## What stays stable\n")[1].split("\n## ")[0]

    assert set(re.findall(r"TROVE_[A-Z_]+", section)) == set(held["environment"])
    assert set(re.findall(r"TROVE_[A-Z_]+", readme)) == {*held["environment"], *OTHERS_IN_README}
    (items,) = [each for each in section.split("\n- ") if each.startswith("**Items**")]
    assert set(re.findall(r"`(\w+)`", items)) - {"query", "fields"} == {
        *held["item"]["keys"], *held["item"]["keys in fields"]}
    (commands,) = [each for each in section.split("\n- ") if each.startswith("**Commands**")]
    assert set(re.findall(r"`([\w-]+)`", commands)) == set(held["commands"])


def test_the_links_of_the_promise_lead_to_a_heading() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("\n## What stays stable\n")[1].split("\n## ")[0]
    headings = {re.sub(r"[^\w\- ]", "", line.lstrip("# ").lower()).replace(" ", "-")
                for line in readme.splitlines() if re.match(r"#{2,6} ", line)}

    links = re.findall(r"\]\(#([\w-]+)\)", section)
    assert links and set(links) <= headings
