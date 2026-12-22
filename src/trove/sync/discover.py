"""What the sync syncs: the data sources the integration sees.

`discover` begins every full pass: a search for data sources, one request a
hundred results, registers each one Trove does not know yet under a collection
name made from its title (`sources.collection_name`). A partial result, without
a title, costs one read of that data source. A data source the search does
not return stays: search "can't provide a complete inventory", and one
Notion no longer gives is marked by its own pass: a 404 gone, a 403 refused
for now, its rows served as stale.

`register` puts the [[sources]] overrides in `data_sources` at the start, taking
an override's name from a discovered collection that had it.

Each step is a transaction of its own and asks only for what is not there yet,
so one cut off midway is finished by the next.
"""

from __future__ import annotations

import logging
import sqlite3

from trove import db
from trove.errors import TroveError
from trove.notion import NotionClient, NotionHTTPError
from trove.settings import Settings, Source, bare
from trove.sources import collection_name, known
from trove.sync import write
from trove.sync.passes import title_text

log = logging.getLogger("trove.sync")


def _stored(conn: sqlite3.Connection) -> dict[str, tuple[str, str]]:
    """bare id -> (id as stored, collection) of every `data_sources` row."""
    return {
        bare(r[0]): (r[0], r[1])
        for r in conn.execute("SELECT id, collection FROM data_sources")
    }


def register(conn: sqlite3.Connection, settings: Settings) -> None:
    """Every override in `data_sources` under its own name."""
    overridden = {bare(s.data_source_id) for s in settings.sources}
    for source in known(conn, settings):
        key = bare(source.data_source_id)
        if key not in overridden:
            continue
        holder = next(
            (pair for k, pair in _stored(conn).items() if pair[1] == source.name and k != key),
            None,
        )
        if holder is not None:
            _free(conn, settings, *holder)
        write.ensure_source(conn, source, None)


def _taken(conn: sqlite3.Connection, settings: Settings) -> set[str]:
    """Every collection name held: by a `data_sources` row or by an override."""
    return {pair[1] for pair in _stored(conn).values()} | {s.name for s in settings.sources}


def adopt(conn: sqlite3.Connection, settings: Settings, ds_id: str, title: str) -> str:
    """Register a data source found or just made under the name its title gives
    (`collection_name`); its name. One already stored keeps the name it has. The
    name is chosen and stored under the writer's lock: a write and the sync's tick
    taking in a data source of the same title at once get two names."""
    with db.locked(conn):
        held = _stored(conn).get(bare(ds_id))
        if held is not None:
            return held[1]
        name = collection_name(title, ds_id, _taken(conn, settings))
        write.ensure_source(conn, Source(name=name, data_source_id=ds_id), title)
        return name


def _free(conn: sqlite3.Connection, settings: Settings, ds_id: str, name: str) -> None:
    """Give the data source holding `name` another one: an override wants it."""
    new = collection_name(name, ds_id, _taken(conn, settings))
    log.warning("collection %r is renamed %r: [[sources]] gives its name to another", name, new)
    write.ensure_source(conn, Source(name=new, data_source_id=ds_id), None)


def discover(
    conn: sqlite3.Connection, client: NotionClient, settings: Settings, now: str
) -> list[str]:
    """Search for data sources and register the new ones; their collection names.

    A failure is recorded as a failed `discover` run and logged, not raised: the
    collections already known are synced all the same."""
    excluded = {bare(ds_id) for ds_id in settings.sync.exclude}
    overridden = {bare(s.data_source_id) for s in settings.sources}
    counters = write.RunCounters()
    before = client.stats()
    added: list[str] = []
    error: str | None = None
    try:
        for found in client.search_data_sources():
            ds_id = found.get("id")
            if not isinstance(ds_id, str) or not ds_id:
                continue
            key = bare(ds_id)
            stored = _stored(conn)
            if key in excluded or key in overridden or key in stored:
                continue
            title = title_text(found if "title" in found else client.get_data_source(ds_id))
            name = adopt(conn, settings, ds_id, title)
            added.append(name)
            log.info("discovered data source %s as collection %r", ds_id, name)
    except TroveError as exc:
        error = f"{type(exc).__name__}: {exc}"
        hint = ""
        if isinstance(exc, NotionHTTPError) and exc.status in (401, 403):
            hint = ("; check the token, and that the integration is connected to the "
                    "databases in Notion")
        log.warning("discovery of data sources failed: %s%s", error, hint)
    counters.charge(before, client.stats())
    with write.transaction(conn):
        write.write_run(conn, "discover", None, now, db.utc_now(), error is None, error, counters)
    return added


def last_error(conn: sqlite3.Connection) -> str | None:
    """Why the last search for data sources failed, by whichever process made it;
    None when it went through, or none was made."""
    row = conn.execute(
        "SELECT error FROM sync_runs WHERE kind = 'discover' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row[0] if row is not None else None
