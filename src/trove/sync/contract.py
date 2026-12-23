"""The check of an export against its readers' contract.

The contract is the deployment's: [export.contract] of trove.toml names, by
collection, the keys its readers take from an export file and the types each may
have (`settings.Shape`). Trove itself names none: with no [export.contract], every
set is published.

`Exporter.export` checks every answer before it renames anything: a set against the
contract is not published. A collection that cannot be read is no breach of it there
(its file is `broken` and the set goes out), but `trove-export-check DIR` counts
it a problem, as it does a missing file, one of a format it does not know
(`EXPORT_FORMAT`), mixed stamps and, with `--max-age`, a set read too long ago. It ends
with 0 on a set the readers can take, 1 on one they cannot, and 2 where nothing was
checked: no contract to go by, or arguments it does not take.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from stat import S_ISDIR
from time import sleep
from typing import Any

from trove.catalog import moment_of
from trove.config import find_config
from trove.db import now_utc
from trove.errors import ConfigInvalid, ConfigNotFound
from trove.settings import Shape, load_export_contract

Contract = Mapping[str, Shape]

# The form of an export file, by its number: `export.py` writes it into each, and the
# check reads no other. It is here and not there, for that module imports this one.
EXPORT_FORMAT = 1
# A set met between two renames is read again after this long: they take far less.
REREAD_AFTER_S = 1.0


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


def _too_old(called: str, answer: Mapping[str, Any], max_age: int) -> str | None:
    """What is wrong with when the rows of `answer` were read, where that may be
    `max_age` minutes ago at most by the clock here; None when nothing is. A time to
    come is not: the clocks of two machines differ."""
    at = _dig(answer, "freshness.success_at")
    if at is _MISSING:
        return f"{called}: `freshness.success_at` missing"
    moment = moment_of(at)
    if moment is None:
        return f"{called}: freshness.success_at is no time: {json.dumps(at)}"
    if (now_utc() - moment).total_seconds() > max_age * 60:
        return f"{called}: freshness.success_at {at} is more than {max_age} minutes ago"
    return None


def check_dir(contract: Contract, folder: Path, max_age: int | None = None) -> list[str]:
    """What in the export in `folder` keeps the readers from taking it: a contract
    file missing or unreadable, or of a format this version does not know, a breach of
    the contract, stamps that differ, rows read more than `max_age` minutes ago.

    The files are renamed into place one by one, so a set met meanwhile has two stamps,
    or lacks a file the export had not written before: it is read again once, and
    that reading is the one told."""
    try:
        there = S_ISDIR(folder.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        there = False
    except OSError as exc:
        return [f"{folder}: {exc.strerror}"]
    if not there:
        return [f"{folder}: no such folder"]
    problems, between = _look(contract, folder, max_age)
    if between:
        sleep(REREAD_AFTER_S)
        problems, _ = _look(contract, folder, max_age)
    return problems


def _look(contract: Contract, folder: Path, max_age: int | None) -> tuple[list[str], bool]:
    """One reading of the folder: its problems, and whether it may have been between
    two renames of the export."""
    problems: list[str] = []
    missing = False
    stamps: dict[str, Any] = {}
    for collection in contract:
        path = folder / f"{collection}.json"
        try:
            answer = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"{path.name}: {exc}")
            missing = missing or isinstance(exc, FileNotFoundError)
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
        if max_age is not None and "broken" not in answer:
            old = _too_old(path.name, answer, max_age)
            problems += [old] if old is not None else []
    given = list(stamps.values())
    differ = any(stamp != given[0] for stamp in given)
    if differ:
        seen = ", ".join(f"{name} {stamp}" for name, stamp in sorted(stamps.items()))
        problems.append(f"export_generated_at differs: {seen}")
    return problems, differ or missing


def _minutes(text: str) -> int:
    """The value of `--max-age`."""
    try:
        minutes = int(text)
    except ValueError:
        minutes = 0
    if minutes < 1:
        raise argparse.ArgumentTypeError(f"whole minutes, from 1, not {text!r}")
    return minutes


def main(argv: Sequence[str] | None = None) -> int:
    """`trove-export-check [--config FILE] [--max-age MINUTES] DIR`: the problems, one a
    line; rc 1 when there are any, else 0. The contract is [export.contract] of FILE,
    else of the trove.toml `find_config` finds; with none, or no config to read it from,
    rc 2: nothing was checked. argparse ends with 2 alike on arguments it refuses."""
    parser = argparse.ArgumentParser(
        prog="trove-export-check",
        description="Check a Trove export against its readers' contract "
                    "([export.contract] of trove.toml).",
        epilog="It ends with 0 when the export can be read, 1 when something is wrong with "
               "it, 2 when nothing was checked.",
    )
    parser.add_argument("dir", type=Path)
    parser.add_argument("--config", type=Path, help="trove.toml (default: TROVE_CONFIG, "
                                                     "~/.config/trove/trove.toml)")
    parser.add_argument("--max-age", type=_minutes, metavar="MINUTES",
                        help="the most minutes since the rows of each file were read from "
                             "Notion (freshness.success_at), from 1 (default: any age)")
    args = parser.parse_args(argv)
    try:
        path = args.config or find_config()
        contract = load_export_contract(path)
    except (ConfigInvalid, ConfigNotFound) as exc:
        print(exc)
        return 2
    if not contract:
        print(f"{path}: no [export.contract]: nothing to check")
        return 2
    problems = check_dir(contract, args.dir, args.max_age)
    for problem in problems:
        print(problem)
    return 1 if problems else 0
