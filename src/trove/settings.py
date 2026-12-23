"""Sync, host and source settings, read from trove.toml.

This module reads every table of the file and refuses one it does not know. Every
mistake in them is a ConfigInvalid that names the key and, where there is one, the
source — a traceback would tell the person who mistyped nothing.
"""

from __future__ import annotations

import math
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import datetime, tzinfo
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, TypeGuard
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from trove.db import PAGES
from trove.errors import ConfigInvalid, UnknownCollection
from trove.profiles import ALL

# Notion gives `last_edited_time` to the minute: an edit is dated up to this
# long before it was made.
EDIT_TIME_STEP_S = 60


def bare(notion_id: str) -> str:
    """An id as compared: trove.toml may spell one without dashes or in capitals;
    the API does not."""
    return notion_id.replace("-", "").lower()


def is_id(value: object) -> TypeGuard[str]:
    """A text of 32 hex digits, with dashes or without, in either case: what may
    go into the path of a request to Notion as an id."""
    if not isinstance(value, str):
        return False
    hexes = bare(value)
    return len(hexes) == 32 and all(c in "0123456789abcdef" for c in hexes)


def canonical_id(value: str) -> str | None:
    """The id as the API spells it, dashed and in lower case, or None when the
    text is no id. Also takes one in braces or after `urn:uuid:`, which `is_id`
    does not. What it gives back is an id `is_id` takes, so it may go into a
    request's path; the text it was given may not."""
    text = value.removeprefix("urn:").removeprefix("uuid:")
    # Braces come in a pair: a lone one stays and makes the text no id.
    if text.startswith("{") and text.endswith("}"):
        text = text[1:-1]
    if not is_id(text):
        return None
    h = bare(text)
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def canonical_or_same(value: str) -> str:
    """The id as `canonical_id` spells it; text that is no id comes back as it is."""
    return canonical_id(value) or value


def hyphenated(value: str) -> str:
    """An id as the API and the database spell it: 8-4-4-4-12, lower case
    (`canonical_id`); text that is no id as it is, braces too: it goes into a
    request's path."""
    return canonical_or_same(value) if is_id(value) else value


@dataclass(frozen=True)
class Source:
    name: str
    data_source_id: str
    # Only the pages whose date `window_field` (a property id) falls within the last
    # `window_days` days are kept, and those without the date. Both or neither:
    # without them the collection is kept whole.
    window_field: str | None = None
    window_days: int | None = None
    # Property ids. None: the source has no archive, and only its status and
    # `archived_rollup` close a page of it.
    archived_fields: tuple[str, ...] = ()
    archived_rollup: str | None = None
    status_field: str | None = None
    closed_status: tuple[str, ...] = ()
    date_fields: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    relations: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    # Whether the Trove export writes a file for it.
    export: bool = True
    # Property id of the date the sync's writeback fills on a page closed by its
    # status ([sources.writeback] completed_field); None: off.
    writeback_field: str | None = None
    # False: the sync keeps none of its bodies, [bodies] on or not
    # (`Settings.keeps_bodies`).
    bodies: bool = True

    def __post_init__(self) -> None:
        if (self.window_field is None) != (self.window_days is None):
            raise ValueError(f"{self.name}: window_field and window_days go together")

    @property
    def coverage(self) -> Literal["full", "window"]:
        return "full" if self.window_field is None else "window"

    def __hash__(self) -> int:
        # The generated one would hash the mappings, which are not hashable; the
        # frozensets keep it equal for equal mappings whatever their key order.
        return hash((
            self.name, self.data_source_id, self.window_field, self.window_days,
            self.archived_fields, self.archived_rollup, self.status_field,
            self.closed_status, frozenset(self.date_fields.items()), frozenset(self.relations.items()),
            self.export, self.writeback_field, self.bodies,
        ))


@dataclass(frozen=True)
class Host:
    name: str
    role: Literal["primary", "replica"]
    db_path: Path
    incremental_interval_s: float
    # A label kept in the database (`sync_meta`); "" for none.
    integration: str = ""
    token_env: str = "TROVE_NOTION_TOKEN"
    # Where the Trove export goes; None: this host writes none.
    export_dir: Path | None = None


@dataclass(frozen=True)
class SyncSettings:
    full_interval_s: float = 900
    overlap_s: float = 120
    reverse_reread_max: int = 25
    backoff_floor_s: float = 120
    backoff_cap_s: float = 480
    backoff_recover_s: float = 600
    timezone: str = "+00:00"
    stale_after_minutes: float = 20
    runs_keep_days: int = 7
    # How long the journal of writes keeps what a write overwrote and wrote
    # (`before_json`, `after_json`); past it a closed row keeps its metadata
    # alone and has no revert (`write_journal.trim_past_keep`). None: kept
    # whole, for ever.
    writes_keep_days: int | None = None
    # Pages missing from a listing that one full pass reads by id.
    gone_check_max: int = 25
    relation_page_limit: int = 25
    rps: float = 3.0
    # Pages the writeback writes after one full pass at most.
    writeback_max_per_pass: int = 50
    # The heartbeat: at most one per this many seconds while the
    # state stays the same; the first after a start and a change up <-> down at once.
    heartbeat_interval_s: float = 60
    # The Notion-Version header the sync sends; [sync] notion_version in trove.toml
    # overrides it.
    notion_version: str = "2026-03-11"
    # Data sources the sync leaves out though the integration sees them, as bare ids
    # (`bare`).
    exclude: tuple[str, ...] = ()


@dataclass(frozen=True)
class BodySettings:
    """[bodies]: whether the sync keeps the bodies of pages, and how many
    requests a minute it spends reading them. Off unless the file turns it on:
    the first reading of every body takes hours of requests."""

    enabled: bool = False
    rpm: float = 60


@dataclass(frozen=True)
class WriteSettings:
    """The daemon's write side: where its socket is, where the profile file is,
    and which account writes with which profiles (`[write.accounts]`: an account
    name to profile names, `("*",)` all of them; None with no table, when only
    the owner of the profile file writes). The names are the daemon's to turn
    into uids (`trove.sync.accounts`); the MCP server only takes the table."""

    socket: Path
    profiles: Path
    accounts: Mapping[str, tuple[str, ...]] | None = None


# The types a key of the export may have: JSON's, a bool apart from a
# number.
EXPORT_TYPES = ("str", "bool", "number", "list", "dict", "null")


@dataclass(frozen=True)
class Shape:
    """What the readers of one export file take: the keys of the file
    itself (`wrapper`, a dotted key reads into a nested object) and of every element
    of its `items`, each with the types (`EXPORT_TYPES`) its value may have."""

    wrapper: Mapping[str, tuple[str, ...]]
    item: Mapping[str, tuple[str, ...]]


@dataclass(frozen=True)
class Settings:
    sync: SyncSettings
    host: Host
    # The [[sources]]: overrides of the data sources they name. The
    # sync syncs every data source the integration sees; `trove.sources.known` is
    # the whole set.
    sources: tuple[Source, ...]
    # None: no [write] table, the daemon takes no writes.
    write: WriteSettings | None = None
    # [export.contract]: by collection, what the export's readers take; a set that
    # breaks it is not published. Empty: the deployment names no readers.
    export_contract: Mapping[str, Shape] = field(
        default_factory=lambda: MappingProxyType({})
    )
    bodies: BodySettings = field(default_factory=BodySettings)

    def keeps_bodies(self, source: Source) -> bool:
        """Whether the sync keeps the bodies of the collection's pages."""
        return self.bodies.enabled and source.bodies

    def source(self, name: str) -> Source:
        """The [[sources]] entry of that name."""
        for source in self.sources:
            if source.name == name:
                return source
        raise UnknownCollection(name, [s.name for s in self.sources])


def load_settings(path: Path, host: str | None = None) -> Settings:
    """Read [sync], the chosen [hosts.*] entry and every [[sources]] entry.

    The host is the argument, else TROVE_HOST, else the only one there is.
    TROVE_DB replaces its db_path.
    A path in the file is read from the file's folder (see _file_path); a path
    from the environment is the process's own: `~` expanded, relative to the cwd.
    """
    where = str(path)
    raw = read_toml(path)
    _refuse_removed(raw, where)
    reject_unknown(raw, _TOP_LEVEL, "the file", where)
    _refuse_old_window_keys(raw, where)
    sources = _sources(raw.get("sources"), where)
    sync = _sync(raw.get("sync", {}), where)
    for source in sources:
        if bare(source.data_source_id) in sync.exclude:
            raise ConfigInvalid(
                where,
                f"source {source.name!r} is in [sync] exclude too: "
                "an excluded data source is not synced",
            )
    return Settings(
        sync=sync,
        host=_host(raw.get("hosts", {}), host, where, path),
        sources=sources,
        write=_write(raw["write"], where, path) if "write" in raw else None,
        export_contract=_export(raw.get("export", {}), where),
        bodies=_bodies(raw.get("bodies", {}), where),
    )


def load_export_contract(path: Path) -> Mapping[str, Shape]:
    """The [export.contract] of a trove.toml alone, for a check that runs with no
    host chosen (`trove-export-check`)."""
    raw = read_toml(path)
    _refuse_removed(raw, str(path))
    reject_unknown(raw, _TOP_LEVEL, "the file", str(path))
    return _export(raw.get("export", {}), str(path))


def expanded(text: str, where: str) -> Path:
    """The path `text` with `~` as the home folder; ConfigInvalid, naming `where` it was
    given, when the system knows none for it."""
    try:
        return Path(text).expanduser()
    except RuntimeError:
        raise ConfigInvalid(where, f"no home folder for {text!r}") from None


def _file_path(text: str, config: Path) -> Path:
    """The one rule for a path written in trove.toml: `~` is the home folder, a
    relative path starts at the folder of the file, never at the working
    directory (a client may start the server anywhere)."""
    return (config.parent / expanded(text, str(config))).absolute()


def read_toml(path: Path) -> dict[str, Any]:
    where = str(path)
    try:
        return tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigInvalid(where, str(exc)) from None
    except UnicodeDecodeError:
        raise ConfigInvalid(where, "not UTF-8") from None
    except OSError as exc:
        raise ConfigInvalid(where, exc.strerror or str(exc)) from None


def _export(raw: Any, where: str) -> Mapping[str, Shape]:
    table = as_table(raw, "[export]", where)
    reject_unknown(table, {"contract"}, "[export]", where)
    contract = as_table(table.get("contract", {}), "[export.contract]", where)
    shapes: dict[str, Shape] = {}
    for collection, entry in contract.items():
        label = f"[export.contract.{collection}]"
        entry = as_table(entry, label, where)
        reject_unknown(entry, {"wrapper", "item"}, label, where)
        shapes[collection] = Shape(
            wrapper=_types(entry.get("wrapper", {}), f"{label} wrapper", where),
            item=_types(entry.get("item", {}), f"{label} item", where),
        )
    return MappingProxyType(shapes)


def _types(raw: Any, label: str, where: str) -> Mapping[str, tuple[str, ...]]:
    table = as_table(raw, label, where)
    keys: dict[str, tuple[str, ...]] = {}
    for key, types in table.items():
        if (
            not isinstance(types, list) or not types
            or not all(isinstance(t, str) and t in EXPORT_TYPES for t in types)
        ):
            raise ConfigInvalid(
                where,
                f"{label} {key!r} must be a non-empty list of {', '.join(EXPORT_TYPES)}",
            )
        keys[key] = tuple(types)
    return MappingProxyType(keys)


# Tables trove.toml may hold at the top level.
_TOP_LEVEL = {"sync", "hosts", "sources", "write", "export", "bodies"}
# What an earlier version took and this one does not: the table it stood in ("" for the
# file itself, "hosts" for each [hosts.*], "sources" for each [[sources]] entry), its
# key there, and what to do instead. The one list of them, for every command that reads
# the file.
_REMOVED = {
    ("", "briefing"): "the tool briefing is removed: ask query or aggregate what each "
                      "section asked",
    ("", "dossier"): "the tool project_dossier is removed: README, What points at a page, "
                     "says what to ask instead",
}
# sun_path is 104 bytes on macOS, 108 on Linux, the closing NUL included.
_SOCKET_PATH_MAX = 103


def _write(raw: Any, where: str, config: Path) -> WriteSettings:
    table = as_table(raw, "[write]", where)
    reject_unknown(table, {"socket", "profiles", "accounts"}, "[write]", where)
    socket = _file_path(text_value(table, "socket", "[write]", where), config)
    if len(str(socket).encode()) > _SOCKET_PATH_MAX:
        raise ConfigInvalid(
            where, f"[write] socket is too long for a unix socket: at most {_SOCKET_PATH_MAX} bytes"
        )
    return WriteSettings(
        socket=socket,
        profiles=_file_path(text_value(table, "profiles", "[write]", where), config),
        accounts=_accounts(table["accounts"], where) if "accounts" in table else None,
    )


def _accounts(raw: Any, where: str) -> Mapping[str, tuple[str, ...]]:
    """`[write.accounts]`: account name = list of profile names, `["*"]` or `[]`."""
    table = as_table(raw, "[write.accounts]", where)
    accounts: dict[str, tuple[str, ...]] = {}
    for name in table:
        if not name:
            raise ConfigInvalid(where, "[write.accounts] names an empty account")
        given = _strings(table, name, "[write.accounts]", where)
        if "" in given:
            raise ConfigInvalid(where, f"[write.accounts] {name} names an empty profile")
        if ALL in given and len(given) > 1:
            raise ConfigInvalid(
                where, f'[write.accounts] {name}: "{ALL}" stands alone, as all profiles'
            )
        accounts[name] = given
    return MappingProxyType(accounts)


def token(host: Host) -> str:
    """The integration token. Only its variable's name is ever reported."""
    value = os.environ.get(host.token_env)
    if not value:
        raise ConfigInvalid(
            f"host {host.name!r}",
            f"environment variable {host.token_env} (token_env) is not set",
        )
    return value


_TOKEN_ENV = re.compile(r"[A-Z_][A-Z0-9_]*")
_OFFSET = re.compile(r"[+-]\d{2}:\d{2}")


def named_zone(name: Any) -> ZoneInfo | None:
    """The IANA zone of that name ("Europe/Athens"); None when it is no zone, or none
    the machine's time zone database (or the package `tzdata`) has."""
    if not isinstance(name, str) or not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        # OSError: the name of a folder of the database, "Europe", on Python 3.11.
        return None


def zone_of(text: str) -> tzinfo:
    """The zone of `[sync] timezone`: a fixed offset `±HH:MM` ("+02:00") or a zone name
    ("Europe/Athens"), whose offset is that of the date asked about; ValueError for
    anything else."""
    if not _OFFSET.fullmatch(text):
        named = named_zone(text)
        if named is None:
            raise ValueError(f"{text!r} is neither an offset nor a known zone name")
        return named
    if int(text[4:]) >= 60:
        raise ValueError(f"{text!r} is not an offset such as +02:00")
    zone = datetime.fromisoformat(f"2000-01-01T00:00:00{text}").tzinfo
    assert zone is not None
    return zone


def as_table(value: Any, label: str, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigInvalid(where, f"{label} must be a table")
    return value


def reject_unknown(entry: dict[str, Any], known: set[str], label: str, where: str) -> None:
    for key in entry:
        if key not in known:
            raise ConfigInvalid(
                where, f"{label} has no key {key!r}; known: {', '.join(sorted(known))}"
            )


def text_value(entry: dict[str, Any], key: str, label: str, where: str, *, optional: bool = False) -> Any:
    value = entry.get(key)
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value:
        raise ConfigInvalid(where, f"{label} {key} must be a non-empty string")
    return value


def _number(entry: dict[str, Any], key: str, label: str, where: str) -> float:
    value = entry[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigInvalid(where, f"{label} {key} must be a number")
    return value


def _strings(entry: dict[str, Any], key: str, label: str, where: str) -> tuple[str, ...]:
    """A list of strings. A bare string is refused: tuple("Done") is four letters."""
    value = entry.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigInvalid(where, f"{label} {key} must be a list of strings")
    return tuple(value)


def _strings_map(entry: dict[str, Any], key: str, label: str, where: str) -> Mapping[str, str]:
    value = entry.get(key, {})
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise ConfigInvalid(where, f"{label} {key} must be a table of strings")
    return MappingProxyType(dict(value))


_ENCODED_PROP_ID = re.compile(r"(?:%[0-9A-Fa-f]{2}|[A-Za-z0-9\-_.~!'()*])+")


def _prop_id(value: Any, key: str, label: str, where: str) -> Any:
    """A property id in the form the API sends it, percent-encoded.

    trove.toml may hold an id decoded (`:UPp`) or encoded (`%3AUPp`); pages and
    schemas key it only one way, so a decoded one would match nothing.
    An id that already holds a `%` is taken to be copied from the API and must
    be wholly encoded: it is left as it is, apart from upper-casing the hex
    digits, and anything else (`%3AU:p`, `100%`, `%zz`) is a ConfigInvalid, for
    mending it silently would key the property to something the API never sends.
    Only a decoded one is encoded, with `!'()*` and `-_.~` left bare as
    encodeURIComponent does.

    Property ids the API sends that hold a `%` are wholly encoded with upper-case
    hex digits, and encoding their decoded form here gives the id back.
    Encoded as encodeURIComponent does, leaving `!'()*` bare; an id that Notion
    encodes otherwise would not match the one made here.
    """
    if not isinstance(value, str):
        return value
    if "%" in value:
        if not _ENCODED_PROP_ID.fullmatch(value):
            raise ConfigInvalid(
                where,
                f"{label} {key} {value!r} holds a '%' but is not a property id as the "
                "API sends it (every '%' must start two hex digits, and no other "
                "character may need encoding); write it decoded or copy it whole",
            )
        return re.sub(r"%[0-9a-fA-F]{2}", lambda m: m.group().upper(), value)
    return quote(value, safe="!'()*")


# How [sources.date_fields] may say a date is read: by a key of the object a date
# property holds, or as the text a created or last edited time is.
_DATE_KINDS = ("start", "end", "")


def _date_kinds(table: Mapping[str, str], label: str, where: str) -> Mapping[str, str]:
    """`table` of date_fields, as it is; ConfigInvalid for a kind no date is read by,
    which would find no date on any page, and so none in any range."""
    for prop, kind in table.items():
        if kind not in _DATE_KINDS:
            raise ConfigInvalid(
                where, f"{label} date_fields: {prop!r} is {kind!r}; known: "
                '"start", "end", or "" for a created or last edited time')
    return table


def _by_prop_id(table: Mapping[str, str], key: str, label: str, where: str) -> Mapping[str, str]:
    out: dict[str, str] = {}
    for k, v in table.items():
        pid = _prop_id(k, key, label, where)
        if pid in out:
            # `:U` and `%3AU` are one id; the later would silently replace the earlier.
            raise ConfigInvalid(where, f"{label} {key} names the property {pid!r} twice")
        out[pid] = v
    return MappingProxyType(out)


# key -> (whole number?, lowest allowed value). A rate or an interval of 0 divides
# by zero or spins; a count of 0 means "none" and is allowed. The overlap is at
# least the minute Notion dates edits to: an incremental bound inside the minute
# of an edit would not list it.
_SYNC_RANGES: dict[str, tuple[bool, float | None]] = {
    "full_interval_s": (False, None),
    "overlap_s": (False, EDIT_TIME_STEP_S),
    "reverse_reread_max": (True, 0),
    "backoff_floor_s": (False, None),
    "backoff_cap_s": (False, None),
    "backoff_recover_s": (False, None),
    "stale_after_minutes": (False, None),
    "runs_keep_days": (True, 1),
    "writes_keep_days": (True, 1),
    "gone_check_max": (True, 0),
    "relation_page_limit": (True, 1),
    "rps": (False, None),
    "writeback_max_per_pass": (True, 0),
    "heartbeat_interval_s": (False, 0),
}


def _in_range(value: Any, label: str, whole: bool, lowest: float | None, where: str) -> None:
    """lowest None: above 0. Fractions and nan/inf are refused where a count is wanted."""
    if whole and not isinstance(value, int):
        raise ConfigInvalid(where, f"{label} must be a whole number")
    if not math.isfinite(value):
        raise ConfigInvalid(where, f"{label} must be a finite number")
    if lowest is None and value <= 0:
        raise ConfigInvalid(where, f"{label} must be above 0")
    if lowest is not None and value < lowest:
        raise ConfigInvalid(where, f"{label} must be at least {lowest}")


def _bodies(raw: Any, where: str) -> BodySettings:
    table = as_table(raw, "[bodies]", where)
    reject_unknown(table, {f.name for f in fields(BodySettings)}, "[bodies]", where)
    enabled = table.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigInvalid(where, "[bodies] enabled must be true or false")
    rpm = table.get("rpm", BodySettings.rpm)
    if isinstance(rpm, bool) or not isinstance(rpm, (int, float)):
        raise ConfigInvalid(where, "[bodies] rpm must be a number")
    _in_range(rpm, "[bodies] rpm", False, None, where)
    return BodySettings(enabled=enabled, rpm=rpm)


def _sync(raw: Any, where: str) -> SyncSettings:
    table = as_table(raw, "[sync]", where)
    known = {f.name for f in fields(SyncSettings)}
    reject_unknown(table, known, "[sync]", where)
    defaults = SyncSettings()
    for key, value in table.items():
        if key == "exclude":
            continue
        # A key unset by default holds a whole number once set.
        default = getattr(defaults, key)
        wanted = int if default is None else type(default)
        ok = isinstance(value, str) if wanted is str else (
            isinstance(value, (int, float)) and not isinstance(value, bool)
        )
        if not ok:
            raise ConfigInvalid(where, f"[sync] {key} must be a {wanted.__name__}")
    for key, (whole, lowest) in _SYNC_RANGES.items():
        if key in table:
            _in_range(table[key], f"[sync] {key}", whole, lowest, where)
    floor = table.get("backoff_floor_s", defaults.backoff_floor_s)
    cap = table.get("backoff_cap_s", defaults.backoff_cap_s)
    if cap < floor:
        raise ConfigInvalid(
            where, f"[sync] backoff_cap_s ({cap}) must not be below backoff_floor_s ({floor})"
        )
    if "timezone" in table:
        try:
            zone_of(table["timezone"])
        except ValueError:
            raise ConfigInvalid(
                where,
                "[sync] timezone must be an offset such as +02:00 or a zone name such as "
                f"Europe/Athens, not {table['timezone']!r}; names come from the system's time "
                "zone database or, where it has none, from the Python package tzdata",
            ) from None
    if "exclude" in table:
        excluded = table["exclude"]
        if not isinstance(excluded, list) or not all(isinstance(v, str) and v for v in excluded):
            raise ConfigInvalid(where, "[sync] exclude must be a list of data source ids")
        for value in excluded:
            if value != PAGES and not is_id(value):
                # A typo would leave the data source synced, without a word.
                raise ConfigInvalid(
                    where, f"[sync] exclude {value!r} is no Notion id (32 hex digits) "
                    f"nor {PAGES!r}")
        table = {**table, "exclude": tuple(bare(v) for v in excluded)}
    return SyncSettings(**table)


def _host(hosts: Any, wanted: str | None, where: str, config: Path) -> Host:
    table = as_table(hosts, "[hosts]", where)
    name = wanted or os.environ.get("TROVE_HOST")
    if not name and len(table) == 1:
        (name,) = table
    if not table:
        raise ConfigInvalid(where, f"[hosts] has no host: add [hosts.{name or '<name>'}]")
    if not name:
        raise ConfigInvalid(
            where,
            "no host chosen: set TROVE_HOST to one of: " + ", ".join(sorted(table)),
        )
    if name not in table:
        raise ConfigInvalid(
            where, f"no host {name!r} in [hosts]; available: {', '.join(sorted(table))}"
        )
    label = f"[hosts.{name}]"
    entry = as_table(table[name], label, where)
    reject_unknown(
        entry,
        {"role", "db_path", "incremental_interval_s", "integration", "token_env", "export_dir"},
        label,
        where,
    )
    for key in ("role", "db_path", "incremental_interval_s"):
        if key not in entry:
            raise ConfigInvalid(where, f"{label} has no {key}")
    role = text_value(entry, "role", label, where)
    if role not in ("primary", "replica"):
        raise ConfigInvalid(where, f"{label} role must be 'primary' or 'replica'")
    db_path = text_value(entry, "db_path", label, where)
    token_env = text_value({"token_env": entry.get("token_env", "TROVE_NOTION_TOKEN")}, "token_env", label, where)
    if not _TOKEN_ENV.fullmatch(token_env):
        # The value is not quoted: a token pasted here must not reach the message.
        raise ConfigInvalid(
            where,
            f"{label} token_env must be the NAME of an environment variable "
            "(capital letters, digits, underscore), not a token",
        )
    interval = _number(entry, "incremental_interval_s", label, where)
    _in_range(interval, f"{label} incremental_interval_s", False, None, where)
    export_dir = text_value(entry, "export_dir", label, where, optional=True)
    return Host(
        name=name,
        role=role,
        db_path=(
            expanded(env_db, "TROVE_DB") if (env_db := os.environ.get("TROVE_DB"))
            else _file_path(db_path, config)
        ),
        incremental_interval_s=interval,
        integration=text_value(entry, "integration", label, where, optional=True) or "",
        token_env=token_env,
        export_dir=None if export_dir is None else _file_path(export_dir, config),
    )


_SOURCE_KEYS = {
    "name", "data_source_id", "window_field", "window_days", "archived_fields",
    "archived_rollup", "status_field", "closed_status", "date_fields", "relations",
    "export", "writeback", "bodies",
}
# What [sources.writeback] takes: the date the sync fills on a closed page.
_WRITEBACK_KEYS = {"completed_field"}
# What an override of `pages`, the pages outside databases, takes: it has no data
# source, roles or name of its own to set, only whether it is exported.
_PAGES_KEYS = {"name", "export", "bodies"}


def _writeback(
    entry: dict[str, Any], status_field: str | None, closed_status: tuple[str, ...],
    label: str, where: str,
) -> str | None:
    """`completed_field` of [sources.writeback], or None when the table is absent:
    the writeback is off. It fills the date on a page closed by its status, so the
    source must say which status and which of its values close a page."""
    if "writeback" not in entry:
        return None
    table = as_table(entry["writeback"], f"{label} [sources.writeback]", where)
    reject_unknown(table, _WRITEBACK_KEYS, f"{label} [sources.writeback]", where)
    if not status_field or not closed_status:
        raise ConfigInvalid(
            where, f"{label} [sources.writeback] needs status_field and closed_status: "
            "the date is filled on a page its status closes"
        )
    return text_value(table, "completed_field", f"{label} [sources.writeback]", where)


# How many days a window reached back in 0.2.2 when [sync] window_days was not set.
_WINDOW_DAYS_0_2_2 = 7


# A hundred years back. A start before the year 1 is no date at all.
_WINDOW_DAYS_MAX = 36500


def _is_count(value: Any) -> TypeGuard[int]:
    """A whole number above 0."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _refuse_removed(raw: dict[str, Any], where: str) -> None:
    """Refuse the keys of `_REMOVED`, all the file has at once, each with every place it
    stands in and what to do instead: the file is edited one time. So every host is
    looked at, not the chosen one alone.

    Read from the raw tables, before any is checked."""
    held = []
    for (table, key), instead in _REMOVED.items():
        places = [
            _place(table, label, key, entry[key])
            for label, entry in _entries(raw, table) if key in entry
        ]
        if places:
            held.append(f"{', '.join(places)} ({instead})")
    if held:
        raise ConfigInvalid(where, f"delete what this version no longer takes: {'; '.join(held)}")


def _entries(raw: dict[str, Any], table: str) -> list[tuple[str, dict[str, Any]]]:
    """The tables `table` of `_REMOVED` stands for, each with its label. One of another
    shape is passed over: the check of its own table refuses it."""
    if not table:
        return [("", raw)]
    value = raw.get(table)
    labelled: list[tuple[str, Any]]
    if table == "sources":
        labelled = [
            (f"source {entry['name']!r}" if isinstance(entry, dict) and entry.get("name")
             else f"[[sources]] #{index}", entry)
            for index, entry in enumerate(value if isinstance(value, list) else [], start=1)
        ]
    elif table == "hosts":
        labelled = [
            (f"[hosts.{name}]", entry)
            for name, entry in (value.items() if isinstance(value, dict) else ())
        ]
    else:
        labelled = [(f"[{table}]", value)]
    return [(label, entry) for label, entry in labelled if isinstance(entry, dict)]


def _place(table: str, label: str, key: str, value: Any) -> str:
    """Where a removed key stands, as the file writes it."""
    if not table:
        return f"[{key}]"
    return f"{label} [{table}.{key}]" if isinstance(value, dict) else f"{label} {key}"


def _refuse_old_window_keys(raw: dict[str, Any], where: str) -> None:
    """Refuse `coverage` and [sync] `window_days`, the keys of 0.2.2, saying how much
    each source was kept for and what to write now: taking them for either meaning
    would change what the database holds without a word.

    Read from the raw tables, before any is checked: what a source was kept for
    stands in two of them. The windows are named all at once, since the message has
    [sync] window_days deleted, and a source left for the next start could then be
    told no more than the default.
    """
    sync, sources = raw.get("sync"), raw.get("sources")
    old_days = sync.get("window_days") if isinstance(sync, dict) else None
    # The override of `pages` never took these keys: `_sources` refuses them there.
    covered = [
        entry for entry in (sources if isinstance(sources, list) else [])
        if isinstance(entry, dict) and "coverage" in entry and entry.get("name") != PAGES
    ]
    windowed = [
        repr(entry.get("name")) for entry in covered
        if entry["coverage"] == "window" and "window_days" not in entry
    ]
    if windowed:
        one = len(windowed) == 1
        was = f"{'This source was' if one else 'Each of these was'} kept for the last"
        if _is_count(old_days):
            kept = f"{was} {old_days} days; to keep it so, put " \
                   f"window_days = {min(old_days, _WINDOW_DAYS_MAX)}"
            leave = " Delete window_days from [sync]."
        else:
            # [sync] window_days may have been deleted already, for a source
            # changed before: then 7 is not what this one was kept for.
            kept = (
                f"{was} {_WINDOW_DAYS_0_2_2} days, unless [sync] window_days, if you have "
                "deleted it, said another number; to keep it so, put "
                f"window_days = {_WINDOW_DAYS_0_2_2}, or that number,"
            )
            leave = "" if old_days is None else " Delete window_days from [sync]."
        raise ConfigInvalid(
            where,
            f"{_named(windowed)}: coverage is not a key any more. {kept} beside its "
            "window_field and delete coverage. To keep the whole database, delete coverage "
            f"and window_field.{leave}",
        )
    if covered:
        deletions = []
        for entry in covered:
            # A window that has its own days already needs nothing but `coverage` gone.
            keys = ["coverage"] if entry["coverage"] == "window" else [
                key for key in ("coverage", "window_field", "window_days") if key in entry
            ]
            deletions.append(f"{_and(keys)} from {entry.get('name')!r}")
        raise ConfigInvalid(
            where,
            f"{_named([repr(entry.get('name')) for entry in covered])}: coverage is not a key "
            "any more: a source is kept whole unless it has window_field and window_days. "
            f"Delete {'; '.join(deletions)}.",
        )
    if old_days is not None:
        raise ConfigInvalid(
            where,
            "[sync] window_days is not a key any more: a source is kept whole unless it has "
            "window_field and window_days of its own. Delete it from [sync].",
        )


def _named(names: list[str]) -> str:
    return f"source{'' if len(names) == 1 else 's'} {', '.join(names)}"


def _and(words: list[str]) -> str:
    return " and ".join(filter(None, [", ".join(words[:-1]), words[-1]]))


def _window_days(entry: dict[str, Any], window_field: str | None, label: str, where: str) -> int | None:
    """`window_days` of a source, checked against its `window_field`: both or neither."""
    days = entry.get("window_days")
    # 0 or less puts the window's start at or after today: every dated page would be cut.
    if days is not None and not (_is_count(days) and days <= _WINDOW_DAYS_MAX):
        raise ConfigInvalid(
            where,
            f"{label} window_days must be a whole number from 1 to {_WINDOW_DAYS_MAX}; "
            "to keep the whole database, set neither window_days nor window_field",
        )
    if window_field is not None and days is None:
        raise ConfigInvalid(
            where,
            f"{label} has window_field but no window_days: add window_days, how many days "
            "back to keep, or delete window_field to keep the whole database "
            "(0.2.2 kept such a source whole)",
        )
    if window_field is None and days is not None:
        raise ConfigInvalid(
            where,
            f"{label} has window_days but no window_field: add window_field, the date the "
            "days are counted by, or delete window_days to keep the whole database",
        )
    return days


_SOURCE_NAME = re.compile(r"[a-z0-9_]+")


def _sources(raw: Any, where: str) -> tuple[Source, ...]:
    """The [[sources]] entries; none is fine: every data source is discovered.

    A relation may point at a collection no entry names, one the sync discovers:
    the name is checked where it is used (`UnknownCollection`)."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigInvalid(where, "sources must be written as [[sources]], one block per source")
    sources = []
    for index, entry in enumerate(raw, start=1):
        entry = as_table(entry, f"[[sources]] #{index}", where)
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise ConfigInvalid(where, f"[[sources]] #{index} has no name")
        if not _SOURCE_NAME.fullmatch(name):
            # The name is a file name in the export folder, and a key of the database.
            raise ConfigInvalid(
                where, f"[[sources]] #{index} name {name!r} must be made of [a-z0-9_] only"
            )
        label = f"source {name!r}"
        export = entry.get("export", True)
        if not isinstance(export, bool):
            raise ConfigInvalid(where, f"{label} export must be true or false")
        bodies = entry.get("bodies", True)
        if not isinstance(bodies, bool):
            raise ConfigInvalid(where, f"{label} bodies must be true or false")
        if name == PAGES:
            for key in entry:
                if key not in _PAGES_KEYS:
                    raise ConfigInvalid(
                        where, f"{label} has no key {key!r}: {PAGES!r} is the collection "
                        "of pages outside databases, and its override takes export and "
                        "bodies alone"
                    )
            sources.append(Source(name=PAGES, data_source_id=PAGES, export=export,
                                  bodies=bodies))
            continue
        reject_unknown(entry, _SOURCE_KEYS, label, where)
        data_source_id = text_value(entry, "data_source_id", label, where)
        if not is_id(data_source_id):
            raise ConfigInvalid(
                where, f"{label} data_source_id {data_source_id!r} is no Notion id "
                "(32 hex digits, with dashes or without)")
        window_field = text_value(entry, "window_field", label, where, optional=True)
        window_days = _window_days(entry, window_field, label, where)
        archived_rollup = text_value(entry, "archived_rollup", label, where, optional=True)
        status_field = text_value(entry, "status_field", label, where, optional=True)
        closed_status = _strings(entry, "closed_status", label, where)
        writeback_field = _writeback(entry, status_field, closed_status, label, where)
        sources.append(
            Source(
                name=name,
                data_source_id=data_source_id,
                window_field=_prop_id(window_field, "window_field", label, where),
                window_days=window_days,
                archived_fields=tuple(
                    _prop_id(p, "archived_fields", label, where)
                    for p in _strings(entry, "archived_fields", label, where)
                ),
                archived_rollup=_prop_id(archived_rollup, "archived_rollup", label, where),
                status_field=_prop_id(status_field, "status_field", label, where),
                closed_status=closed_status,
                date_fields=_by_prop_id(
                    _date_kinds(_strings_map(entry, "date_fields", label, where), label, where),
                    "date_fields", label, where,
                ),
                relations=_by_prop_id(
                    _strings_map(entry, "relations", label, where), "relations", label, where
                ),
                export=export,
                writeback_field=_prop_id(writeback_field, "completed_field", label, where),
                bodies=bodies,
            )
        )
    names = [s.name for s in sources]
    for name in names:
        if names.count(name) > 1:
            raise ConfigInvalid(where, f"two [[sources]] share the name {name!r}")
    by_id: dict[str, str] = {}
    for source in sources:
        # One id has two spellings in Notion: with hyphens and without, in any case.
        key = bare(source.data_source_id)
        if key in by_id:
            raise ConfigInvalid(
                where,
                f"sources {by_id[key]!r} and {source.name!r} "
                f"share the data_source_id {source.data_source_id!r}",
            )
        by_id[key] = source.name
    return tuple(sources)
