"""Sync, host and source settings, read from trove.toml.

This module reads every table of the file and refuses one it does not know. Every
mistake in them is a ConfigInvalid that names the key and, where there is one, the
source — a traceback would tell the person who mistyped nothing.
"""

from __future__ import annotations

import logging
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
from trove.naming import is_name, lettered, spelled
from trove.profiles import ALL

log = logging.getLogger("trove.settings")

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
    # By property id: how a date is read, and the collection a relation points at.
    date_fields: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    relations: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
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
            frozenset(self.date_fields.items()), frozenset(self.relations.items()),
            self.bodies,
        ))


@dataclass(frozen=True)
class Host:
    """What this machine's process works on: `HOST_KEYS`, wherever the file has them."""

    # That of the [hosts.<name>] read; "" for a file without [hosts].
    name: str
    db_path: Path
    incremental_interval_s: float = 30
    token_env: str = "TROVE_NOTION_TOKEN"


# The keys of `Host` the file sets, in [sync] or, till 1.0, in a [hosts.<name>].
HOST_KEYS = ("db_path", "incremental_interval_s", "token_env")


@dataclass(frozen=True)
class SyncSettings:
    full_interval_s: float = 900
    # Seconds between the passes of edits while nobody asks. With it, a question over data
    # older than `incremental_interval_s` has its collections checked first (`sync.asks`).
    # None: a pass every `incremental_interval_s`, and no question asks for one.
    quiet_interval_s: float | None = None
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
    """Read [sync], the chosen [hosts.*] entry, if the file has any, and every
    [[sources]] entry.

    The host is the argument, else TROVE_HOST, else the only one there is; neither is
    read for a file without [hosts]. TROVE_DB replaces db_path.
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
    loaded = Settings(
        sync=sync,
        host=_host(raw, host, where, path),
        sources=sources,
        write=_write(raw["write"], where, path) if "write" in raw else None,
        bodies=_bodies(raw.get("bodies", {}), where),
    )
    _check_quiet(loaded, where)
    # Once the file is known to be good: a refusal is one line.
    unused = _held(raw, _UNUSED)
    if unused:
        log.warning("%s: what does nothing any more, to delete once you will not go back to "
                    "0.3.2 or older: %s", where, "; ".join(unused))
    if "hosts" in raw:
        log.warning("%s: %s", where, _hosts_leave(raw["hosts"], loaded.host.name))
    if not raw.get("hosts") and os.environ.get("TROVE_HOST"):
        log.warning("TROVE_HOST does nothing: %s has no [hosts.<name>]; unset it", where)
    return loaded


def _check_quiet(loaded: Settings, where: str) -> None:
    """Refuse a [sync] quiet_interval_s that would leave the data old: with no socket to
    ask for a check by, or beside intervals it does not go with."""
    sync, interval = loaded.sync, loaded.host.incremental_interval_s
    quiet = sync.quiet_interval_s
    if quiet is None:
        return
    if loaded.write is None:
        raise ConfigInvalid(
            where, "[sync] quiet_interval_s needs a [write] table: a question asks for its "
            "data to be checked on [write] socket")
    if quiet < interval:
        raise ConfigInvalid(
            where, f"[sync] quiet_interval_s ({quiet}) must not be below "
            f"incremental_interval_s ({interval})")
    if sync.stale_after_minutes * 60 < 2 * quiet:
        raise ConfigInvalid(
            where, f"[sync] stale_after_minutes ({sync.stale_after_minutes}) must be at least "
            f"two quiet_interval_s ({quiet}), {2 * quiet / 60:g} minutes: data nobody asked "
            "for would be said to be stale")


def _hosts_leave(hosts: dict[str, dict[str, Any]], chosen: str) -> str:
    """What to do with [hosts], which still works and 1.0 will refuse, in words that
    hold beside those said of a key in it that does nothing (`_UNUSED`)."""
    if not hosts:
        return "[hosts] is empty: delete it"
    names = _and([f"[hosts.{name}]" for name in hosts])
    keys = [key for key in HOST_KEYS if key in hosts[chosen]]
    if len(hosts) > 1:
        return (f"{names} work as before, and 1.0 will refuse them. Once no machine goes back "
                "to 0.3.2 or older, which read no other form, give each a file of its own, "
                "with the keys of its table in [sync]")
    move = f"move {_and(keys)} to [sync] and delete the table" if keys else "delete the table"
    return (f"{names} works as before, and 1.0 will refuse it. Once you will not go back to "
            f"0.3.2 or older, which read no other form, {move}")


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


# Tables trove.toml may hold at the top level.
_TOP_LEVEL = {"sync", "hosts", "sources", "write", "bodies"}
# What an earlier version took and this one does not: the table it stood in ("" for the
# file itself, "hosts" for each [hosts.*], "sources" for each [[sources]] entry), its
# key there, and what to do instead. The one list of them, for every command that reads
# the file.
_REMOVED = {
    ("", "briefing"): "the tool briefing is removed: ask query or aggregate what each "
                      "section asked",
    ("", "dossier"): "the tool project_dossier is removed: README, What points at a page, "
                     "says what to ask instead",
    ("sync", "writeback_max_per_pass"): "it was the limit of [sources.writeback], which is "
                                        "removed",
    ("sync", "heartbeat_interval_s"): "no monitor is told how the sync does: README, "
                                      "Watching the sync, says what to ask instead",
    ("sources", "writeback"): "the sync fills no dates: let a script of yours call "
                              "update_page under a profile, or an automation of the "
                              "database in Notion do it",
    # Which items are finished: the conditions are README's, "Live items and finished
    # ones", with its names of fields.
    ("sources", "status_field"): "leave the finished out by a condition on the status in "
                                 'where, such as {"Status": {"not_in": ["Resolved"]}}',
    ("sources", "closed_status"): "they are the values of that not_in",
    ("sources", "archived_fields"): "for each a condition, such as "
                                    '{"Shelved": {"not": true}}, or for a formula the one '
                                    "of README, Live items and finished ones",
    ("sources", "archived_rollup"): 'a condition, such as {"Place closed": {"not": true}}',
    ("hosts", "export_dir"): "no files are written any more: let a script of yours ask "
                             "query for the collections it reads",
    ("sources", "export"): "it said whether the collection had a file in export_dir, and "
                           "no files are written any more",
    ("", "export"): "it was the contract of the files in export_dir: a script that asks "
                    "query checks the answer itself",
}
# What is still taken and does nothing, as `_REMOVED` has its keys: the log says so once
# a start. For a key every trove.toml has: a refusal would stop them all.
_UNUSED = {
    ("hosts", "role"): "every host works alike; 0.3.2 and older ask for it",
    ("hosts", "integration"): "it was a label that nothing read",
}
_WRITE_KEYS = {"socket", "profiles", "accounts"}
# sun_path is 104 bytes on macOS, 108 on Linux, the closing NUL included.
_SOCKET_PATH_MAX = 103


def _write(raw: Any, where: str, config: Path) -> WriteSettings:
    table = as_table(raw, "[write]", where)
    reject_unknown(table, _WRITE_KEYS, "[write]", where)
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
            f"host {host.name!r}" if host.name else "trove.toml",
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


def encoded_prop_id(decoded: str) -> str:
    """A decoded property id as the API keys the property by: percent-encoded as
    encodeURIComponent does, with `!'()*` and `-_.~` left bare."""
    return quote(decoded, safe="!'()*")


def _prop_id(value: Any, key: str, label: str, where: str) -> Any:
    """A property id in the form the API sends it, percent-encoded.

    trove.toml may hold an id decoded (`:UPp`) or encoded (`%3AUPp`); pages and
    schemas key it only one way, so a decoded one would match nothing.
    An id that already holds a `%` is taken to be copied from the API and must
    be wholly encoded: it is left as it is, apart from upper-casing the hex
    digits, and anything else (`%3AU:p`, `100%`, `%zz`) is a ConfigInvalid, for
    mending it silently would key the property to something the API never sends.
    Only a decoded one is encoded (`encoded_prop_id`).

    Property ids the API sends that hold a `%` are wholly encoded with upper-case
    hex digits, and encoding their decoded form here gives the id back.
    An id that Notion encodes otherwise would not match the one made here.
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
    return encoded_prop_id(value)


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
    "quiet_interval_s": (False, None),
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
    enabled = table.get("enabled", BodySettings.enabled)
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
    reject_unknown(table, known | set(HOST_KEYS), "[sync]", where)
    table = {key: value for key, value in table.items() if key in known}  # the rest: `_host`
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


def _chosen(hosts: Any, wanted: str | None, where: str) -> tuple[str, dict[str, Any]]:
    """The name of the [hosts.<name>] table this machine's process reads, and what it
    sets; "" and nothing for a file with none."""
    table = as_table(hosts, "[hosts]", where)
    if not table:
        return "", {}
    name = wanted or os.environ.get("TROVE_HOST")
    if not name and len(table) == 1:
        (name,) = table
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
    entry = {key: value for key, value in as_table(table[name], label, where).items()
             if ("hosts", key) not in _UNUSED}
    reject_unknown(
        entry,
        set(HOST_KEYS),
        label,
        where,
    )
    return name, entry


def _host(raw: dict[str, Any], wanted: str | None, where: str, config: Path) -> Host:
    """`HOST_KEYS` of the file, each from [sync] or from the chosen [hosts.<name>]. One
    that stands in both is refused: either may be the one meant, and the wrong db_path
    is another database. `_sync` has checked that [sync] is a table."""
    name, own = _chosen(raw.get("hosts", {}), wanted, where)
    shared = {key: value for key, value in raw.get("sync", {}).items() if key in HOST_KEYS}
    twice = [key for key in HOST_KEYS if key in own and key in shared]
    if twice:
        raise ConfigInvalid(
            where,
            f"{_and(twice)} {'is' if len(twice) == 1 else 'are'} both in [sync] and in "
            f"[hosts.{name}]: leave one of the two, [sync] if you will not go back to "
            "0.3.2 or older",
        )
    entry = {**shared, **own}
    label = {key: f"[hosts.{name}]" if key in own else "[sync]" for key in entry}
    set_here: dict[str, Any] = {}
    if "token_env" in entry:
        token_env = text_value(entry, "token_env", label["token_env"], where)
        if not _TOKEN_ENV.fullmatch(token_env):
            # The value is not quoted: a token pasted here must not reach the message.
            raise ConfigInvalid(
                where,
                f"{label['token_env']} token_env must be the NAME of an environment variable "
                "(capital letters, digits, underscore), not a token",
            )
        set_here["token_env"] = token_env
    if (key := "incremental_interval_s") in entry:
        interval = _number(entry, key, label[key], where)
        _in_range(interval, f"{label[key]} {key}", False, None, where)
        set_here[key] = interval
    if "db_path" in entry:
        db_path = _file_path(text_value(entry, "db_path", label["db_path"], where), config)
    if env_db := os.environ.get("TROVE_DB"):
        db_path = expanded(env_db, "TROVE_DB")
    elif "db_path" not in entry:
        raise ConfigInvalid(
            where,
            '[sync] has no db_path, the path of the database: add one, such as db_path = '
            '"trove.db", which is beside this file, or set TROVE_DB',
        )
    return Host(name=name, db_path=db_path, **set_here)


_SOURCE_KEYS = {
    "name", "data_source_id", "window_field", "window_days", "date_fields", "relations",
    "bodies",
}
# What an override of `pages`, the pages outside databases, takes: it has no data
# source, roles or name of its own to set.
_PAGES_KEYS = {"name", "bodies"}


# How many days a window reached back in 0.2.2 when [sync] window_days was not set.
_WINDOW_DAYS_0_2_2 = 7


# A hundred years back. A start before the year 1 is no date at all.
_WINDOW_DAYS_MAX = 36500


def _is_count(value: Any) -> TypeGuard[int]:
    """A whole number above 0."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _refuse_removed(raw: dict[str, Any], where: str) -> None:
    """Refuse the keys of `_REMOVED`, all the file has at once: it is edited one time.

    Read from the raw tables, before any is checked."""
    held = _held(raw, _REMOVED)
    if held:
        raise ConfigInvalid(where, f"delete what this version no longer takes: {'; '.join(held)}")


def _held(raw: dict[str, Any], keys: Mapping[tuple[str, str], str]) -> list[str]:
    """Those of `keys` (as `_REMOVED` has them) the file has, each with every place it
    stands in and what is said of it. Every host is looked at, not the chosen one alone."""
    held = []
    for (table, key), said in keys.items():
        places = [
            _place(table, label, key, entry[key])
            for label, entry in _entries(raw, table) if key in entry
        ]
        if places:
            held.append(f"{', '.join(places)} ({said})")
    return held


def _entries(raw: dict[str, Any], table: str) -> list[tuple[str, dict[str, Any]]]:
    """The tables that `table` of a key of `_REMOVED` stands for, each with its label.
    One of another shape is passed over: the check of its own table refuses it."""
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


def _name_like(name: str) -> str:
    """The name nearest to one refused, to put in its place."""
    near = lettered(name).strip("_")
    return f", such as {near!r}" if near else ""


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
        name = spelled(name)
        if not is_name(name):
            # The name is a key of the database.
            raise ConfigInvalid(
                where, f"[[sources]] #{index} name {name!r} must be made of lower-case "
                f"letters and digits, of any script, and _ only{_name_like(name)}"
            )
        label = f"source {name!r}"
        bodies = entry.get("bodies", Source.bodies)
        if not isinstance(bodies, bool):
            raise ConfigInvalid(where, f"{label} bodies must be true or false")
        if name == PAGES:
            for key in entry:
                if key not in _PAGES_KEYS:
                    raise ConfigInvalid(
                        where, f"{label} has no key {key!r}: {PAGES!r} is the collection "
                        "of pages outside databases, and its override takes bodies alone"
                    )
            sources.append(Source(name=PAGES, data_source_id=PAGES, bodies=bodies))
            continue
        reject_unknown(entry, _SOURCE_KEYS, label, where)
        data_source_id = text_value(entry, "data_source_id", label, where)
        if not is_id(data_source_id):
            raise ConfigInvalid(
                where, f"{label} data_source_id {data_source_id!r} is no Notion id "
                "(32 hex digits, with dashes or without)")
        window_field = text_value(entry, "window_field", label, where, optional=True)
        window_days = _window_days(entry, window_field, label, where)
        sources.append(
            Source(
                name=name,
                data_source_id=data_source_id,
                window_field=_prop_id(window_field, "window_field", label, where),
                window_days=window_days,
                date_fields=_by_prop_id(
                    _date_kinds(_strings_map(entry, "date_fields", label, where), label, where),
                    "date_fields", label, where,
                ),
                relations=_by_prop_id(
                    {pid: spelled(target) for pid, target
                     in _strings_map(entry, "relations", label, where).items()},
                    "relations", label, where,
                ),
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
