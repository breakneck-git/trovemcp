"""What users of Trove hold on to, as the code has it: the tools with their arguments,
the keys of `trove.toml` and of the profile file with their defaults, the environment
variables, the keys of an item and of the rows `inspect_sync` and `list_writes` give, and the
commands (README, What stays stable).

`surface.json` beside this file is the last one agreed on; `test_surface.py` compares.
When a change is meant, this writes the new one:

    uv run python tests/surface.py

A description of a tool is no part of it: that is text for people. The refusal codes
have a test of their own (`test_refusal_codes.py`), and so have the exit codes.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import tomllib
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import MISSING, Field, fields, replace
from importlib import import_module
from pathlib import Path
from typing import Any
from unittest import mock

from db_fixtures import NOW, NOW_DT, build, settings_for, settings_toml, write_toml
from mcp.client import Client
from mcp_types import Tool

from trove import flatten, profiles, settings
from trove.catalog import Catalog
from trove.db import now_utc
from trove.server import Tools, build_server
from trove.write_access import Access
from trove.write_protocol import WRITE_VALUE_CHARS_MAX

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "trove"
SNAPSHOT = Path(__file__).with_name("surface.json")

# Read by the code and promised to no one, each with why.
NOT_PROMISED = {
    "TROVE_NOTION_URL": "for the tests: it points the sync at a fake Notion",
    "TROVE_HEARTBEAT_URL": "does nothing but have the log say so",
}
# Keys promised without their default, by table, each with why: the snapshot has the key
# alone, so another default is no break.
DEFAULT_NOT_PROMISED = {
    ("[sync]", "notion_version"): "it goes with the version of the API Trove is written for",
}


def own_environment(**given: str) -> dict[str, str]:
    """The environment with no `TROVE_*` variable but `given`: one set where the tests are
    run would have the code read another config or database."""
    return {name: value for name, value in os.environ.items()
            if not name.startswith("TROVE_")} | given


def listed_tools(
    folder: Path, *, everything: bool = False, writing: bool = False, bodies: bool = False
) -> list[Tool]:
    """What `tools/list` gives a client: of a config with nothing added, with [write] and no
    profile (`writing`), with [bodies], with both, or with both and a profile that holds
    every level and may send files (`everything`)."""
    build(folder / "t.db")
    text = settings_toml(folder / "t.db")
    environ: dict[str, str] = {}
    if everything or writing:
        profile_file = folder / "profiles.toml"
        profile_file.write_text('[profiles.example-admin]\nadmin = ["*"]\n'
                                'upload_from = ["~/reports"]\n')
        # A listing opens no socket; the path only has to fit one.
        text += write_toml("/nonexistent/w.sock", profile_file)
    if everything or bodies:
        text += "[bodies]\nenabled = true\n"
    if everything:
        environ["TROVE_PROFILE"] = "example-admin"
    config = folder / "trove.toml"
    config.write_text(text)
    with mock.patch.dict(os.environ, own_environment(), clear=True):
        loaded = settings.load_settings(config)
    catalog = Catalog(loaded, now=now_utc)
    server = build_server(Tools(catalog, Access.from_env(loaded, environ, lambda: catalog.names)))

    async def listed() -> list[Tool]:
        async with Client(server) as client:
            return (await client.list_tools()).tools

    return asyncio.run(listed())


# -- the parts ----------------------------------------------------------------------


def _plain(value: Any) -> Any:
    """A default as JSON has it. A whole number is one however it is written: 50 and
    50.0 are one default, and which of them a schema prints is its library's affair."""
    if isinstance(value, Mapping):
        return {key: _plain(each) for key, each in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(each) for each in value]
    return int(value) if isinstance(value, float) and value.is_integer() else value


def types(schema: Mapping[str, Any]) -> list[str]:
    """The kinds of value a JSON schema takes, each in words of its own. What else the
    schema demands (an `enum`, a `maximum`) stays in them as it stands. A model of its own
    is refused: its fields are not here but in `$defs`, and a change of them would pass."""
    # Wherever it stands: under `anyOf`, `oneOf`, `prefixItems`, `properties`.
    if model := re.search(r'"\$ref": "([^"]*)"', json.dumps(schema)):
        raise NotImplementedError(
            f"an argument is a model of its own, {model[1]}: the snapshot would not hold "
            "its fields; have `types` read them from $defs first")
    said = {key: value for key, value in schema.items()
            if key not in ("title", "description", "examples", "default")}
    if set(said) == {"anyOf"}:
        return sorted({kind for each in said["anyOf"] for kind in types(each)})
    kind = said.pop("type", "any")
    for key in ("items", "additionalProperties"):
        # True and {} take anything, as no word of it does.
        if said.get(key) in (True, {}):
            del said[key]
        elif isinstance(said.get(key), dict):
            kind += f" of {' or '.join(types(said.pop(key)))}"
    return [f"{kind} {json.dumps(said, sort_keys=True)}" if said else kind]


def _arguments(tool: Tool) -> dict[str, Any]:
    required = tool.input_schema.get("required", [])
    return {
        name: {"types": types(schema), "required": name in required,
               **({"default": _plain(schema["default"])} if "default" in schema else {})}
        for name, schema in tool.input_schema["properties"].items()
    }


def _key(declared: Field[Any] | None) -> dict[str, Any]:
    if declared is None:
        # Still taken, and does nothing (`settings._UNUSED`).
        return {"required": False}
    if declared.default_factory is not MISSING:
        return {"required": False, "default": _plain(declared.default_factory())}
    if declared.default is MISSING:
        return {"required": True}
    return {"required": False, "default": _plain(declared.default)}


def _keys(known: Iterable[str], *classes: type[Any]) -> dict[str, Any]:
    """The keys a table takes, each as the class it is read into declares it."""
    declared = {each.name: each for one in classes for each in fields(one)}
    return {key: _key(declared.get(key)) for key in known}


def _config() -> dict[str, Any]:
    tables: dict[str, Any] = {
        "tables": sorted(settings._TOP_LEVEL),
        "[sync]": _keys(
            [*settings.HOST_KEYS, *(each.name for each in fields(settings.SyncSettings))],
            settings.Host, settings.SyncSettings),
        "[hosts.<name>]": _keys(
            [*settings.HOST_KEYS, *(key for table, key in settings._UNUSED if table == "hosts")],
            settings.Host),
        "[[sources]]": _keys(settings._SOURCE_KEYS, settings.Source),
        '[[sources]] name = "pages"': _keys(settings._PAGES_KEYS, settings.Source),
        "[write]": _keys(settings._WRITE_KEYS, settings.WriteSettings),
        "[bodies]": _keys([each.name for each in fields(settings.BodySettings)],
                          settings.BodySettings),
    }
    for table, key in DEFAULT_NOT_PROMISED:
        tables[table].get(key, {}).pop("default", None)
    return tables


def trees() -> dict[str, ast.Module]:
    return {path.relative_to(SRC).as_posix(): ast.parse(path.read_text("utf-8"))
            for path in sorted(SRC.rglob("*.py"))}


def environment() -> list[str]:
    """The variables the code asks the environment for by name, spelled there or in a
    constant of the module, and the one `token_env` names by default."""
    read = {settings.Host.token_env}
    for tree in trees().values():
        constants = {
            target.id: node.value.value
            for node in tree.body
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
            for target in node.targets if isinstance(target, ast.Name)
        }
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "get"
                    and ast.unparse(node.func.value).endswith("environ")):
                name = node.args[0]
                if isinstance(name, ast.Constant) and isinstance(name.value, str):
                    read.add(name.value)
                elif isinstance(name, ast.Name) and name.id in constants:
                    read.add(constants[name.id])
    return sorted(read - NOT_PROMISED.keys())


def _options(entry: str) -> dict[str, Any]:
    """The options and arguments of the command that starts at `entry`
    ("module:function"), as it gives them to its parser: it is stopped there."""
    module, _, function = entry.partition(":")
    seen: dict[str, Any] = {}

    def stopped(parser: argparse.ArgumentParser, *_: object, **__: object) -> None:
        for action in parser._actions:
            for name in action.option_strings or [action.dest]:
                seen[name] = {"required": action.required}
        raise SystemExit

    # A command that asks no parser finds no config either, and ends.
    with (mock.patch.object(argparse.ArgumentParser, "parse_known_args", stopped),
          mock.patch.dict(os.environ, {"TROVE_CONFIG": "/nonexistent/trove.toml"}),
          suppress(SystemExit)):
        getattr(import_module(module), function)()
    return seen


_INITIALIZE = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {},
    "clientInfo": {"name": "example", "version": "1"}}})


def _starts(entry: str, config: Path) -> str:
    """What the command that starts at `entry` is, by what it does over a config with no
    token about: the server answers a client, the sync ends as it has none."""
    module, _, function = entry.partition(":")
    with subprocess.Popen(
        [sys.executable, "-c", f"import {module} as module; module.{function}()"],
        env=own_environment(TROVE_CONFIG=str(config)), text=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        assert process.stdin is not None and process.stdout is not None
        late = threading.Timer(60, process.kill)
        late.start()
        with suppress(BrokenPipeError):
            process.stdin.write(_INITIALIZE + "\n")
            process.stdin.flush()
        answer = process.stdout.readline()
        _, said = process.communicate()
        late.cancel()
    if '"serverInfo"' in answer:
        return "the MCP server"
    if process.returncode == 2 and settings.Host.token_env in said:
        return "the sync"
    raise RuntimeError(f"{entry} is neither the server nor the sync: {said}")


def _tools(folder: Path) -> dict[str, Any]:
    return {tool.name: _arguments(tool) for tool in listed_tools(folder, everything=True)}


def _profile_file() -> dict[str, Any]:
    return {"tables": [profiles.TABLE],
            "[profiles.<name>]": _keys(profiles.PROFILE_KEYS, profiles.Profile)}


def _item() -> dict[str, Any]:
    return {"keys": sorted(flatten.PAGE_KEYS), "keys in fields": sorted(flatten.SHOWN_KEYS)}


def _rows(folder: Path) -> dict[str, Any]:
    """The keys of the rows `inspect_sync` and `list_writes` give, off their answers over a
    database where each form of a row is found: the keys it always has, and what more it has when."""
    sync = build(folder / "t.db")
    try:
        sync.conn.execute("INSERT INTO sync_runs(kind, started_at) VALUES ('full', ?)", (NOW,))
        long = json.dumps({"p1": "x" * WRITE_VALUE_CHARS_MAX})
        sync.conn.execute("INSERT INTO writes(created_at, op, state, before_json, after_json) "
                          "VALUES (?, 'update_page', 'done', ?, ?)", (NOW, long, long))
        sync.conn.commit()

        def tools(**given: Any) -> Tools:
            return Tools(Catalog(replace(settings_for(sync.path), **given), now=lambda: NOW_DT))

        status = tools().inspect_sync()
        kept = tools(bodies=settings.BodySettings(enabled=True)).inspect_sync()
        ((listed,), (whole,)) = (tools().list_writes(id=one)["writes"] for one in (None, 1))
        sync.conn.execute("DELETE FROM sync_state WHERE collection = 'loans'")
        sync.conn.commit()
        unread = tools().inspect_sync()
    finally:
        sync.close()
    state = status["sync_state"]["loans"].keys()
    return {
        "inspect_sync / sync_state": sorted(state),
        "inspect_sync / sync_state, with [bodies]": sorted(
            kept["sync_state"]["loans"].keys() - state),
        "inspect_sync / sync_state, not read": sorted(unread["sync_state"]["loans"]),
        "inspect_sync / sync_runs": sorted(status["sync_runs"][0]),
        "list_writes": sorted(whole),
        "list_writes, a long value in the list": sorted(listed.keys() - whole.keys()),
    }


def _commands(folder: Path) -> dict[str, Any]:
    build(folder / "t.db").close()
    config = folder / "trove.toml"
    config.write_text('[sync]\ndb_path = "t.db"\n')
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]["scripts"]
    return {name: {"starts": [_starts(entry, config)], "options": _options(entry)}
            for name, entry in scripts.items()}


# The surface as the code has it now, part by part: each is given an empty folder to work
# in. The tools are listed by a server that reads a config, so a key taken away may
# stop it; the other parts are had all the same.
PARTS: Mapping[str, Callable[[Path], Any]] = {
    "tools": _tools,
    "trove.toml": lambda _: _config(),
    "profile file": lambda _: _profile_file(),
    "environment": lambda _: environment(),
    "item": lambda _: _item(),
    "rows": _rows,
    "commands": _commands,
}


# -- the snapshot -------------------------------------------------------------------


def _is_one(value: Any) -> bool:
    """Whether it is one argument or key, not a table of them: an argument may itself
    be named `required`."""
    return isinstance(value, dict) and isinstance(value.get("required"), bool)


def rendered(surface: Mapping[str, Any], indent: str = "") -> str:
    """The text of the snapshot: JSON, an argument or a key a line."""
    lines = [
        f"{indent}  {json.dumps(key)}: "
        + (rendered(value, indent + "  ") if isinstance(value, dict) and value and not _is_one(value)
           else json.dumps(value, sort_keys=True))
        for key, value in sorted(surface.items())
    ]
    return "{\n" + ",\n".join(lines) + f"\n{indent}}}" + ("" if indent else "\n")


def differences(was: Any, now: Any, path: str = "") -> tuple[list[str], list[str]]:
    """What breaks those who hold on to `was`, and what is only new in `now`."""
    broken: list[str] = []
    added: list[str] = []
    if _is_one(was) and _is_one(now):
        if now["required"] and not was["required"]:
            broken.append(f"{path}: required now")
        elif was["required"] and not now["required"]:
            added.append(f"{path}: not required any more")
        elif (old := _said(was)) != (new := _said(now)):
            broken.append(f"{path}: default {old}, now {new}")
        was, now = ({"types": each.get("types", [])} for each in (was, now))
    if isinstance(was, dict) and isinstance(now, dict):
        for key in sorted(was.keys() | now.keys()):
            at = f"{path} / {key}" if path else key
            if key not in now:
                broken.append(at)
            elif key in was:
                for all_of, more in zip((broken, added), differences(was[key], now[key], at),
                                        strict=True):
                    all_of.extend(more)
            elif _is_one(now[key]) and now[key]["required"]:
                broken.append(f"{at}: new and required")
            else:
                added.append(at)
    else:
        broken += [f"{path}: {each}" for each in was if each not in now]
        added += [f"{path}: {each}" for each in now if each not in was]
    return broken, added


def _said(one: Mapping[str, Any]) -> str:
    """The default in the words of JSON, where `false` is not 0."""
    return json.dumps(one["default"], sort_keys=True) if "default" in one else "not said"


def main() -> None:
    logging.disable()
    with tempfile.TemporaryDirectory() as folder:
        now = {name: part(Path(folder)) for name, part in PARTS.items()}
    SNAPSHOT.write_text(rendered(now), encoding="utf-8")


if __name__ == "__main__":
    main()
