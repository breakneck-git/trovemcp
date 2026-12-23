"""The collections Trove syncs: every data source registered in the database,
[[sources]] overriding the ones they name, [sync] exclude left out.

The sync registers a data source in `data_sources` when its search finds one
(`sync/discover.py`) and an override at its start; every reader of the set —
the sync's passes, the write side and the MCP server — takes it from here, by its
own connection, so a data source discovered after a process started is known to it
without a restart.

A discovered data source has no roles of trove.toml: it is kept whole, and its dates and
relations are read from its schema (`schema_map.resolve`). Its collection name is made
once, from its title, and kept: the key is its id, so renaming the database in Notion
does not rename the collection.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from collections.abc import Collection, Iterable
from dataclasses import replace

from trove.db import PAGES
from trove.naming import is_letter, lettered, spelled
from trove.settings import Settings, Source, bare

# No data source is named as the pseudo-collection of pages outside databases.
RESERVED = frozenset({PAGES})

_CYRILLIC = dict(zip(
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюяіїєґ",
    ["a", "b", "v", "g", "d", "e", "yo", "zh", "z", "i", "y", "k", "l", "m", "n", "o",
     "p", "r", "s", "t", "u", "f", "kh", "ts", "ch", "sh", "shch", "", "y", "", "e", "yu",
     "ya", "i", "yi", "ye", "g"],
    strict=True,
))
_NOT_WORD = re.compile(r"[^a-z0-9]+")


def slug(title: str) -> str:
    """The title as a name: in lower-case Latin letters, digits and `_` when that
    loses no letter or digit of it, Cyrillic transliterated and accents dropped;
    else the whole of it in its own letters (`naming.lettered`). "untitled" when
    nothing of it is left.

    Decided by the whole title, not by each letter: a word half in Latin and half in
    its own script is no word."""
    if any(_lost(ch) for ch in title):
        name = lettered(title)
    else:
        name = _NOT_WORD.sub("_", _latin(title).encode("ascii", "ignore").decode())
    return re.sub("_+", "_", name).strip("_") or "untitled"


def _latin(text: str) -> str:
    """The text in lower case, its Cyrillic transliterated, and its letters apart
    from their accents."""
    return unicodedata.normalize("NFKD", "".join(_CYRILLIC.get(ch, ch) for ch in text.lower()))


def _lost(ch: str) -> bool:
    """Whether `ch` is a letter or a digit that Latin letters and digits do not hold."""
    return is_letter(ch) and any(
        is_letter(part) and _NOT_WORD.match(part) for part in _latin(ch))


def collection_name(title: str, ds_id: str, taken: Collection[str]) -> str:
    """The name a newly discovered data source gets: the slug of its title, and,
    when another collection has it, the last eight digits of the id after it."""
    base = slug(title)
    for name in (base, f"{base}_{bare(ds_id)[-8:]}", f"{base}_{bare(ds_id)}"):
        if name not in taken and name not in RESERVED:
            return name
    raise ValueError(f"no free collection name for data source {ds_id}")


def merge(settings: Settings, rows: Iterable[tuple[str, str]]) -> tuple[Source, ...]:
    """The collections of `data_sources` rows `(id, collection)` and the overrides:
    the overrides first, in their order, then the discovered by name. An override
    takes the id as the database spells it, so one data source is one row."""
    rows = list(rows)
    stored = {bare(ds_id): ds_id for ds_id, _name in rows}
    excluded = {bare(ds_id) for ds_id in settings.sync.exclude}
    overrides = {bare(s.data_source_id): s for s in settings.sources}
    out = [
        replace(s, data_source_id=stored.get(key, s.data_source_id))
        for key, s in overrides.items()
        if key not in excluded
    ]
    for ds_id, name in sorted(rows, key=lambda row: row[1]):
        key = bare(ds_id)
        if key in overrides or key in excluded:
            continue
        out.append(Source(name=name, data_source_id=ds_id))
    return tuple(out)


def known(conn: sqlite3.Connection, settings: Settings) -> tuple[Source, ...]:
    """Every collection synced now."""
    rows = [(r[0], r[1]) for r in conn.execute("SELECT id, collection FROM data_sources")]
    return merge(settings, rows)


def is_pages(source: Source) -> bool:
    """Whether `source` is the pseudo-collection of pages outside databases: read by
    search, not by a query of a data source; no schema of theirs is written."""
    return source.data_source_id == PAGES


NO_SCHEMA = (
    "pages outside databases are no data source: they have no schema, database or "
    "view to change"
)


def names(conn: sqlite3.Connection, settings: Settings) -> list[str]:
    return [s.name for s in known(conn, settings)]


def named(conn: sqlite3.Connection, settings: Settings, name: str) -> Source | None:
    """The collection of that name, as a caller spells it. What is said or decided of it
    goes by the `name` of the answer, which is the one spelling of it."""
    name = spelled(name)
    return next((s for s in known(conn, settings) if s.name == name), None)


def of_data_source(conn: sqlite3.Connection, settings: Settings, ds_id: str) -> Source | None:
    key = bare(ds_id)
    return next((s for s in known(conn, settings) if bare(s.data_source_id) == key), None)


def unknown_targets(known: Iterable[Source]) -> list[tuple[str, str, str]]:
    """The relations `(collection, property, target)` whose target is no collection."""
    known = list(known)
    have = {s.name for s in known}
    return [
        (s.name, pid, target)
        for s in known for pid, target in s.relations.items()
        if target not in have
    ]
