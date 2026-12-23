"""The check of an export against its readers' contract.

The contract is the deployment's: [export.contract] of trove.toml names, by
collection, the keys its readers take from an export file and the types each may
have (`settings.Shape`). Trove itself names none: with no [export.contract], every
set is published.

`Exporter.export` checks every answer before it renames anything: a set against the
contract is not published. A collection that cannot be read is no breach of it there
(its file is `broken` and the set goes out), but `trove-export-check DIR` counts
it a problem, as it does a missing file, one of a format it does not know
(`EXPORT_FORMAT`) and mixed stamps: rc 0 is a set the readers can take.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from trove.config import find_config
from trove.errors import ConfigInvalid, ConfigNotFound
from trove.settings import Shape, load_export_contract

Contract = Mapping[str, Shape]

# The form of an export file, by its number: `export.py` writes it into each, and the
# check reads no other. It is here and not there, for that module imports this one.
EXPORT_FORMAT = 1


def _type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):  # before number: a bool is an int to Python
        return "bool"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "str"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "dict"
    return type(value).__name__


_MISSING = object()


def _dig(answer: Mapping[str, Any], dotted: str) -> Any:
    value: Any = answer
    for part in dotted.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return _MISSING
        value = value[part]
    return value


def _breach(
    called: str, where: str, key: str, value: Any, types: tuple[str, ...]
) -> str | None:
    if value is _MISSING:
        return f"{called}: {where}`{key}` missing"
    if _type(value) not in types:
        return (f"{called}: {where}`{key}` is {_type(value)}, "
                f"not {' or '.join(types)}")
    return None


def check(
    contract: Contract, collection: str, answer: Mapping[str, Any], called: str | None = None
) -> list[str]:
    """What in `answer`, the content of `<collection>.json`, breaks `contract`, each
    line begun with `called`, else the collection.

    A key of the items is reported once, with how many items break it and the id of
    the first. A collection the contract does not name has no problems; one that
    cannot be read (`broken`) has the reason for one. An empty list of items is no
    problem; no list, where the contract names keys of the items, is one."""
    called = called or collection
    shape = contract.get(collection)
    if shape is None:
        return []
    if "broken" in answer:
        return [f"{called}: broken: {answer['broken']}"]
    wrapper = {**({"items": ("list",)} if shape.item else {}), **shape.wrapper}
    problems = [
        p for key, spec in wrapper.items()
        if (p := _breach(called, "", key, _dig(answer, key), spec)) is not None
    ]
    items = answer.get("items")
    if not isinstance(items, list):
        return problems
    for key, spec in shape.item.items():
        bad = [
            (item, p) for item in items
            if (p := _breach(called, "item ", key,
                             item.get(key, _MISSING) if isinstance(item, Mapping) else _MISSING,
                             spec)) is not None
        ]
        if bad:
            first, problem = bad[0]
            ident = first.get("id") if isinstance(first, Mapping) else None
            problems.append(f"{problem} in {len(bad)} of {len(items)} (first {ident})")
    return problems


def check_dir(contract: Contract, folder: Path) -> list[str]:
    """What in the export in `folder` keeps the readers from taking it: a contract
    file missing or unreadable, or of a format this version does not know, a breach of
    the contract, stamps that differ."""
    if not folder.is_dir():
        return [f"{folder}: no such folder"]
    problems: list[str] = []
    stamps: dict[str, Any] = {}
    for collection in contract:
        path = folder / f"{collection}.json"
        try:
            answer = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"{path.name}: {exc}")
            continue
        if not isinstance(answer, dict):
            problems.append(f"{path.name}: not an object")
            continue
        stamps[path.name] = answer.get("export_generated_at")
        # A file that states no format is of a version before the first to state one.
        stated = answer.get("export_format", EXPORT_FORMAT)
        if type(stated) is not int or stated != EXPORT_FORMAT:
            problems.append(f"{path.name}: export_format {json.dumps(stated)}: "
                            f"this version of Trove reads {EXPORT_FORMAT}")
            continue
        problems += check(contract, collection, answer, path.name)
    if len(set(stamps.values())) > 1:
        seen = ", ".join(f"{name} {stamp}" for name, stamp in sorted(stamps.items()))
        problems.append(f"export_generated_at differs: {seen}")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    """`trove-export-check [--config FILE] DIR`: the problems, one a line; rc 0 when
    there are none. The contract is [export.contract] of FILE, else of the trove.toml
    `find_config` finds; a config that names none is a problem: nothing was checked."""
    parser = argparse.ArgumentParser(
        prog="trove-export-check",
        description="Check a Trove export against its readers' contract "
                    "([export.contract] of trove.toml).",
    )
    parser.add_argument("dir", type=Path)
    parser.add_argument("--config", type=Path, help="trove.toml (default: TROVE_CONFIG, "
                                                     "~/.config/trove/trove.toml)")
    args = parser.parse_args(argv)
    try:
        path = args.config or find_config()
        contract = load_export_contract(path)
    except (ConfigInvalid, ConfigNotFound) as exc:
        print(exc)
        return 1
    problems = (check_dir(contract, args.dir) if contract
                else [f"{path}: no [export.contract]: nothing to check"])
    for problem in problems:
        print(problem)
    return 1 if problems else 0
