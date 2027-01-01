"""The MCP side of the sync database: collections held in memory in flat form.

The file is opened read-only. A collection is reread only when its
`sync_state.data_rev` moved — not on `PRAGMA data_version`, which every commit
of `synced_at` or `success_at` moves too. Freshness is read from `sync_state` anew
for each answer made here.

Consistency with a live writer (WAL: one read transaction is one snapshot):

- An answer takes ONE selection of `sync_state` (`Catalog.answer()`); its
  `data_rev`, stamps and `window_start` all come from it. Reading freshness
  separately after the items would let the sync commit pages and its success
  in between, and the envelope would claim a pass whose pages the items lack.
- A collection whose `data_rev` differs from the cached one is reread in one
  `BEGIN … COMMIT`: its `sync_state` row, its schema, its live pages. The cache
  and the answer take `data_rev` and the stamps from the row read inside that
  transaction, not from the selection.
- A condition on the body reads its searches and the list of the bodies kept in
  one `BEGIN … COMMIT`.
- Every read is `fetchall()` and every transaction is closed in `finally`: a
  half-read cursor keeps its snapshot, and the writer's checkpoint stays busy.
- The MCP server runs a synchronous tool in a worker thread, so answers overlap.
  The one connection and the cache are used under one lock: a selection, and a
  check of the cache with its reread, each hold it whole.

Refusals: no file is `DatabaseNotFound` when the Catalog is made. A file this account
has no right to read is `DatabaseNotReadable`, raised per call. A file the
sync does not hold open in a directory the reader cannot write fails on
the first query, not on connect; that is `DatabaseNotHeld`, raised per call —
the connection is dropped and the next call tries again. A file of a
`db_schema` this code does not read is `DatabaseSchema`, also per answer: older
than `MIN_READ_SCHEMA`, the sync migrates it on start and the next answer reads
it; newer, its writer's `db_read_schema` says whether a reader of this version
reads it still (a migration that only adds). A busy or locked file is
`DatabaseBusy`, to ask again; so is one opened anew, after a refusal that let go
of it, to an answer begun before: another file may be there by then. Any other
refusal of SQLite is `DatabaseUnreadable`: a TroveError, so the client reads the
sentence rather than the SDK's bare "Error executing tool <name>".
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Container, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, NamedTuple

from trove import body, body_held, body_search, db, sync_mark
from trove.config import Collection
from trove.domain import DATE_FORMS, Calendar, instant_of, resolve_bound
from trove.errors import (
    NO_VERSION,
    BadCondition,
    BadGroupBy,
    BadShown,
    BadSort,
    BadValueField,
    CollectionUnavailable,
    DatabaseBusy,
    DatabaseNotHeld,
    DatabaseNotReadable,
    DatabaseSchema,
    DatabaseUnreadable,
    TroveError,
    UnknownCollection,
    UnknownType,
    without_values,
)
from trove.flatten import (
    PAGE_KEYS,
    PERSON_KINDS,
    SHOWN_KEYS,
    PageMeta,
    Person,
    answered_after,
    flatten_page,
    flatten_value,
    ids_in,
    page_url,
    person_of,
    persons,
    shows_pages,
    strip_record,
)
from trove.join import Path as JoinPath
from trove.join import parse_path
from trove.notion import (
    BROUGHT_BACK,
    GONE,
    IN_TRASH,
    REFUSED,
    SOURCE_NOT_FOUND,
    STOPPED,
    TOKEN_REFUSED,
    token_refused,
)
from trove.query import condition_fields, range_on, refuse_archived, refuse_mistyped
from trove.schema_map import (
    BODY,
    DATES_BY_VALUE,
    MAYBE_DATES,
    WINDOW_FIELD,
    WINDOW_FIELD_GONE,
    WINDOW_LINE,
    SchemaMap,
    resolve,
    rollup_sources,
    rollup_targets,
    window_line,
)
from trove.settings import Settings, Source, bare, canonical_id, zone_of
from trove.sources import is_pages, merge, unknown_targets
from trove.version import read_json, schema_hash, stored_version
from trove.write_base import CALLER_MAX, WRITTEN_IDS, Refused, cut
from trove.write_values import page_id_of

# What SQLite reports on the first query when the file has no -wal / -shm and
# the reader may not create them: the sync is not holding the database open.
NOT_HELD = frozenset(
    {
        "SQLITE_READONLY_DIRECTORY",
        "SQLITE_CANTOPEN",
        "SQLITE_READONLY_RECOVERY",
        "SQLITE_READONLY_CANTINIT",
    }
)


# The `degraded` line of a condition on the body in a collection that has a
# property named body: it stays in the items, and no condition reaches it. The
# twin of the line `_flat` gives a property a page's own key shadows, said only
# where the condition asked for the body.
BODY_SHADOWS = f"field {BODY}: not filterable — {BODY} in where is the page body"


# The `degraded` line of a condition on the body answered by an index that is not
# current (`body_search.current`): one of markdown, or of another version of the text. Whether
# it is being built is not said: a sync of the version before builds none.
BODY_REBUILT = ("body index is not of this version yet: some texts may be missed until "
                "trove-sync of the same version has built it")


def shown_only(field_name: str) -> str:
    """Why a key of `SHOWN_KEYS` is refused anywhere but in `fields`."""
    return (f"the page's own {field_name} is answered only in fields: not in where, sort, "
            "group_by, value_field or a path")


def shown_shadowed(field_name: str) -> str:
    """The `degraded` line of a key of `SHOWN_KEYS` asked in `fields` of a collection
    with a property of that name: the twin of the line of a shadowed property,
    said only where `fields` asked for it."""
    return (f"property '{field_name}' is read for {field_name}: the page's own "
            f"{field_name} is not answered in this collection; rename the property in "
            "Notion to get it")


# How the queue of bodies of a collection stands (`sync/body_queue.py` `count`).
BODY_STATE = ("bodies_pending", "bodies_first_done_at", "bodies_sweep_at")
_STATE_COLUMNS = (
    "collection", "attempt_at", "attempt_kind", "attempt_error", "attempt_http",
    "success_at", "full_success_at", "full_error", "full_error_at", "pages_live",
    "window_start", "data_rev",
    *BODY_STATE,
)
# How many pages the last full pass that passed missed and could not confirm as deleted:
# the pages past `gone_check_max`, and those Notion would not give. `write.prune_runs`
# keeps that pass in the journal.
_GONE_UNCHECKED = ("COALESCE((SELECT r.gone_unchecked FROM sync_runs r WHERE r.kind = 'full' "
                   "AND r.collection = sync_state.collection "
                   "AND r.started_at = sync_state.full_success_at "
                   "ORDER BY r.id DESC LIMIT 1), 0)")
_STATES = (f"SELECT {', '.join(_STATE_COLUMNS)}, {db.SCHEMA_AT} AS schema_at, "
           f"{db.BEHIND_SCHEMA} AS behind_schema, {db.GONE_AT} AS gone_at, "
           f"{_GONE_UNCHECKED} AS gone_unchecked FROM sync_state")
# The longest `before_json` or `after_json` the list of `list_writes` reads: a row holds up to
# megabytes, and reading and stripping fifty such takes seconds to show nothing of them.
PARSED_CHARS_MAX = 100_000
# What `inspect_sync` and `list_writes` answer of a row, by name: a column a newer schema
# adds is no key of the answer. Each is in the file from `db.MIN_READ_SCHEMA` on.
_RUN_COLUMNS = (
    "id", "kind", "collection", "started_at", "finished_at", "ok", "error", "requests",
    "http_429", "pages_read", "pages_upserted", "pages_gone", "gone_refuted", "gone_unchecked",
    "pages_pruned", "rel_seen", "rel_moved", "rel_reread", "rel_deferred", "seen_lag_max_s",
    "pages_refused",
)
_WRITE_COLUMNS = (
    "id", "created_at", "finished_at", "profile", "profiles_sha", "caller", "op", "target_kind",
    "target_id", "collection", "idempotency_key", "request_hash", "state", "reason",
    "before_json", "after_json", "version_before", "version_after", "notion_request_id",
    "reverted_by", "reverts", "peer_uid",
)
_RUNS = (f"SELECT {', '.join(_RUN_COLUMNS)} FROM sync_runs "
         "ORDER BY started_at DESC, id DESC LIMIT ?")
# The last search for databases that ended; `write.prune_runs` keeps it in the journal.
_SEARCH = (f"SELECT ok, error, started_at FROM sync_runs WHERE {db.SEARCH_ENDED} "
           "ORDER BY id DESC LIMIT 1")
# The full passes of a collection that failed after a moment, the first one first; both this
# and the next by the index of the starts (`sync_runs_by_start`).
_FULL_FAILURES = ("SELECT id, started_at, error FROM sync_runs WHERE kind = 'full' "
                  "AND collection = ? AND NOT ok AND started_at > ? ORDER BY started_at")
# The end of the first pass of the edits that passed after a moment, and the first row of
# those. The passes of an hour that found no edits have one row: it begins with the hour
# (`write.add_to_hour`), is written with the first of them, and ends when the last was
# recorded, which may be later than that pass ended, but is before a full pass begins
# (`IdleEnds`). When those between the two passed, nothing says.
_EDITS_READ = ("SELECT min(finished_at) AS since, "
               "min(id) AS first_id "
               "FROM sync_runs "
               "WHERE kind IN ('incremental', 'incremental_idle') AND collection = ?1 AND ok "
               "AND started_at >= substr(?2, 1, 13) AND finished_at > ?2")
# A queue row of these says the page was edited or written since its body was
# read; `first`, `sweep` and `render` only check a body that may
# well be current, unless the last try to read it failed (`last_error`), whatever
# the reason: what it is now is then not known. A body made by another version of
# `body.render` is not current either (`KeptBody.current`, set in
# `Answer.kept_body`): its version is not the one a write meets.
_BEHIND = ("edited", "same_minute", "refresh")
# Whether the body `b` kept of the page `p` is the one of before its last edit; it takes
# `_BEHIND`.
_OF_BEFORE = ("(b.page_edited_at IS NOT p.last_edited_time OR EXISTS(SELECT 1 FROM body_queue q "
              f"WHERE q.page_id = p.id AND q.reason IN ({', '.join('?' * len(_BEHIND))})))")
_KEPT = (
    "SELECT p.data_source_id, p.gone_at, b.page_id IS NOT NULL, "
    "b.markdown, b.body_version, b.lossless, b.synced_at, b.too_large, b.render_rev, "
    f"{_OF_BEFORE}, "
    "(SELECT q.last_error FROM body_queue q WHERE q.page_id = p.id) "
    "FROM pages p LEFT JOIN bodies b ON b.page_id = p.id WHERE p.id = ?"
)
# The pages of a data source whose body is kept with text, and of each whether that is the one
# of before. In one query: each pass over the bodies is a large part of the time of a search.
_SEARCHED = (f"SELECT p.id, {_OF_BEFORE} FROM pages p JOIN bodies b ON b.page_id = p.id "
             "WHERE p.data_source_id = ? AND b.markdown IS NOT NULL")


# How long `inspect_sync` says that the database was made anew.
MADE_ANEW_SAID = timedelta(days=7)

# Why no body is kept, said alike to a condition on `body` and to `kept_body`.
_NO_BODIES = ("page bodies are not kept on this host (trove.toml had no enabled = true under "
              "[bodies] when this server started)")


def _no_bodies_of(collection: str) -> str:
    return f"page bodies are not kept for {collection} (bodies = false for it in trove.toml)"


class NotKept(Exception):
    """Why the sync keeps no body of a page: the reason, in words."""


@dataclass(frozen=True)
class KeptBody:
    """A page's body as the sync keeps it (`bodies`), in a collection that keeps
    bodies on this host."""

    collection: str
    # None when the body was past read_body's limits: then `too_large` says
    # where the sync stopped ({"blocks", "gets"}).
    markdown: str | None
    version: str | None
    lossless: bool | None
    synced_at: str
    too_large: dict[str, int] | None
    # Read at the page's last edit as the file knows it, and not queued to be
    # read anew: what a live read of the same tree would answer.
    current: bool
    # Why the sync's last try to read it anew failed; None where none has since the read
    # that made it.
    failed: str | None = None

    @property
    def held(self) -> str | None:
        """The error that holds the body (`body_held.held`): the page or one above is in
        the trash, and Notion gives the body empty. None otherwise."""
        return self.failed if self.failed is not None and body_held.HELD in self.failed else None


class BodyMatches(NamedTuple):
    """What the index of bodies answers of a collection (`Answer.body_matches`)."""

    # The ids of the pages whose title or body holds each text asked for.
    found: dict[str, frozenset[str]]
    # Those whose body is kept with text, the only ones a body can match, and those of
    # them kept with the text of before the last edit of the page.
    read: frozenset[str]
    behind: frozenset[str]
    # Whether the index is current: one that is not may miss some (`BODY_REBUILT`).
    current: bool


@dataclass(frozen=True)
class Loaded:
    items: list[dict[str, Any]]
    # page id -> names of the fields the sync could not read whole.
    incomplete: dict[str, set[str]]
    # What of this collection's answer is degraded by a change of its schema.
    degraded: list[str] = field(default_factory=list)
    # Values whose type in the page is not the schema's (the column was changed and
    # the page not reread yet): counted. They stay in `items` by their own type.
    type_mismatch: int = 0
    # page id -> names of the fields holding such a value.
    mismatched: dict[str, set[str]] = field(default_factory=dict)
    # page id -> the keys of `SHOWN_KEYS` the sync has read for it, by name: what
    # `query` gives when `fields` names them. A key not read yet is missing.
    shown: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Fields of a type the flattener has no rule for -> those types. They are in the
    # schema and in no item, so a condition on one cannot be answered.
    unsupported: dict[str, set[str]] = field(default_factory=dict)
    # The people whose ids the items hold, by id, and the fields that hold them.
    people: dict[str, Person] = field(default_factory=dict)
    people_fields: frozenset[str] = frozenset()
    # The rollups whose values on some page are relations (`shows_pages`).
    page_rollups: frozenset[str] = frozenset()

    def comparable(
        self, where: dict[str, Any], fields: Iterable[str] | None = None
    ) -> list[dict[str, Any]]:
        """The items a condition can be tested on: a row whose value of a field in
        `where` is of another type than the schema's does not satisfy it.
        The caller selects from these and answers with the rows as they are.

        `fields` are the fields the condition stands on when that is not just the names
        in it: a path stands on its first relation (`join.cut_fields`)."""
        if not self.mismatched:
            return self.items
        asked = set(condition_fields(where) if fields is None else fields)
        return [item for item in self.items if not self.mismatched.get(item["id"], set()) & asked]


class _Answers(NamedTuple):
    """The first pass of the edits that passed after a source refused a full pass ended at
    `since`, or before it where not `sure`: with more refusals than one, one passed between
    them, or may have. That is not known where one that found no edits passed before the last
    refusal, in its hour."""

    since: str
    sure: bool


@dataclass(frozen=True)
class Freshness:
    success_at: str | None
    age_minutes: int | None
    stale: bool
    warning: str | None
    full_success_at: str | None
    attempt_error: str | None
    # Why `full_success_at` is old (listing failed, deletions not applied);
    # it does not make the data stale.
    full_error: str | None
    # When the sync last stopped on being asked to, while it stays stopped; its
    # stop is no failure, and the data goes stale by age alone.
    stopped_at: str | None = None

    def envelope(self) -> dict[str, Any]:
        return {
            "success_at": self.success_at,
            "age_minutes": self.age_minutes,
            "stale": self.stale,
            "warning": self.warning,
            "full_success_at": self.full_success_at,
            "attempt_error": self.attempt_error,
            "full_error": self.full_error,
            "stopped_at": self.stopped_at,
        }


@dataclass(frozen=True)
class _Leads:
    """Where the roles of one collection read from the schemas lead. Another set of
    collections moves it, and so does the schema of a database a rollup reads through."""

    # The collections a relation is looked for in (`_targets`).
    targets: dict[str, str]
    # Its rollups that show a relation (`rollup_targets`).
    rollups: dict[str, str]
    # The data source the schemas name for each, bare, synced or not (`rollup_sources`).
    named: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _Cached:
    data_rev: int
    state: dict[str, Any]
    schema: SchemaMap
    spec: Collection
    loaded: Loaded
    # `schema_hash` of the stored properties.
    schema_hash: str
    # `data_sources.id` and the stored properties as the API sent them (describe).
    source_id: str
    properties: dict[str, Any]
    # What it was read as: a collection name may pass to another data source.
    source: Source
    # Where its roles read from the schema lead.
    leads: _Leads


class Catalog:
    def __init__(self, settings: Settings, *, now: Callable[[], datetime]) -> None:
        self._settings = settings
        self._path = Path(settings.host.db_path)
        self._now = now
        # No right to the file is refused per answer: it may be given meanwhile.
        with suppress(DatabaseNotReadable):
            db.check_there(self._path)
        self._conn: sqlite3.Connection | None = None
        self._cache: dict[str, _Cached] = {}
        # Bare data source id -> the collection and its `data_rev`, which every change of
        # the schema moves, and the schema read then; None for one that cannot be read.
        self._schemas: dict[str, tuple[tuple[str, int], SchemaMap | None]] = {}
        # Guards _conn, _cache and _schemas; reentrant, as a refusal inside a read closes.
        self._lock = threading.RLock()

    @property
    def keeps_bodies(self) -> bool:
        """Whether this host keeps page bodies at all ([bodies] enabled)."""
        return self._settings.bodies.enabled

    @property
    def names(self) -> list[str]:
        """The collections synced now (`trove.sources`)."""
        return self.answer().names

    def answer(self) -> Answer:
        """One answer's view: a single selection of `sync_state` shared by every
        call on it. Every read goes through one, so a tool that loads items and
        reports freshness cannot take them from two selections."""
        with self._lock, self._reading() as conn:
            found, needs = _schema_version(conn, self._path)
            if not db.readable(found, needs):
                raise DatabaseSchema(self._path, found, db.MIN_READ_SCHEMA, db.SCHEMA_VERSION)
            # One selection: the states, the set of collections and the schemas agree.
            with _snapshot(conn):
                rows = conn.execute(_STATES).fetchall()
                stored = conn.execute(
                    "SELECT id, collection, schema_json IS NOT NULL FROM data_sources"
                ).fetchall()
                known = merge(self._settings, [(r[0], r[1]) for r in stored])
                states = {row["collection"]: dict(row) for row in rows}
                read = {bare(r[0]): r[0] for r in stored if r[2]}
                targets = _targets(known, states, read)
                schemas = self._schemas_of(conn, targets, states, read)
            cache = self._cache
        # One whose schema cannot be read is no more followed into than one with none.
        targets = {key: name for key, name in targets.items() if key in schemas}
        leads = {name: _Leads(targets, rollup_targets(schemas[key], schemas, targets),
                              rollup_sources(schemas[key], schemas))
                 if key in schemas else _Leads(targets, {})
                 for name, key in ((s.name, bare(s.data_source_id)) for s in known)}
        return Answer(self, states, {s.name: s for s in known}, leads, cache)

    def _schemas_of(
        self, conn: sqlite3.Connection, targets: dict[str, str],
        states: dict[str, dict[str, Any]], read: dict[str, str],
    ) -> dict[str, SchemaMap]:
        """The schemas of the collections `targets` has, by bare data source id, without
        those that cannot be read: the ones not changed since are not parsed again. `read`
        gives each id as `data_sources` holds it."""
        held: dict[str, tuple[tuple[str, int], SchemaMap | None]] = {}
        for key, name in targets.items():
            rev = name, states[name]["data_rev"]
            before = self._schemas.get(key)
            if before is not None and before[0] == rev:
                held[key] = before
                continue
            row = conn.execute(
                "SELECT schema_json FROM data_sources WHERE id = ?", (read[key],)
            ).fetchall()[0]
            try:
                held[key] = rev, SchemaMap.from_json(row["schema_json"], None)
            except ValueError:
                # Its own answers say so (`_reload`).
                held[key] = rev, None
        self._schemas = held
        return {key: schema for key, (_, schema) in held.items() if schema is not None}

    def check_condition(
        self, name: str, where: dict[str, Any], fields: Iterable[str] = ()
    ) -> None:
        """BadCondition for a field the collection's schema does not have."""
        self.answer().check_condition(name, where, fields)

    def problems(self) -> list[str]:
        """What degrades answers right now, one line each, for `inspect_sync`."""
        return self.answer().problems()

    def calendar(self) -> Calendar:
        """The one meaning of "today" and of a day: the date in the `[sync] timezone`
        at this moment. Query and aggregate take it from here, so neither can disagree
        with the other."""
        zone = zone_of(self._settings.sync.timezone)
        return Calendar(zone=zone, today=self._now().astimezone(zone).date())

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _connection(self) -> sqlite3.Connection:
        if self._conn is None:
            conn = db.open_reader(self._path)
            try:
                # connect() succeeds on a file nobody holds; the first query does not.
                conn.execute("SELECT count(*) FROM sqlite_master").fetchall()
            except sqlite3.DatabaseError as exc:
                conn.close()
                raise self._refusal(exc) from None
            # Another file may be at the path by now, its `data_rev` counted from its own start.
            # Not emptied: an answer begun before holds the pages of its file (`Answer`).
            self._cache, self._schemas = {}, {}
            self._conn = conn
        return self._conn

    @contextmanager
    def _reading(self) -> Iterator[sqlite3.Connection]:
        """The connection for one read; a refusal drops it so the next call retries."""
        conn = self._connection()
        try:
            yield conn
        except (sqlite3.DatabaseError, DatabaseUnreadable) as exc:
            refusal = exc if isinstance(exc, DatabaseUnreadable) else self._refusal(exc)
            # A damaged file is moved aside for a whole one, and the connection would hold it.
            if isinstance(refusal, (DatabaseNotHeld, DatabaseUnreadable)):
                self.close()
            raise refusal from None

    def _refusal(self, exc: sqlite3.DatabaseError) -> TroveError:
        """The refusal a client reads for what SQLite raised. A ProgrammingError is
        a bug here, not a state of the file: it is raised as it is."""
        if isinstance(exc, sqlite3.ProgrammingError):
            raise exc
        code = getattr(exc, "sqlite_errorname", None) or ""
        if code in NOT_HELD:
            return DatabaseNotHeld(self._path, code)
        if code.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")):
            return DatabaseBusy(self._path, code)
        found = sync_mark.seen(self._path)
        return DatabaseUnreadable(self._path, without_values(exc),
                                  found[0].failure() if found else None,
                                  damaged=code.startswith(("SQLITE_CORRUPT", "SQLITE_NOTADB")))

    @staticmethod
    def _reload(conn: sqlite3.Connection, name: str, wanted: Source, leads: _Leads) -> _Cached:
        with _snapshot(conn):
            state = conn.execute(_STATES + " WHERE collection = ?", (name,)).fetchall()
            source = conn.execute(
                "SELECT id, schema_json, schema_prev_json FROM data_sources "
                "WHERE collection = ?",
                (name,),
            ).fetchall()
            pages = []
            if source:
                pages = conn.execute(
                    "SELECT id, props_json, last_edited_time, created_time, "
                    "incomplete_json, icon_json, parent_json, fetched_at FROM pages "
                    "WHERE data_source_id = ? AND gone_at IS NULL ORDER BY id",
                    (source[0]["id"],),
                ).fetchall()
        if not state:
            raise CollectionUnavailable(name, "no sync_state row: the sync has not registered it")
        if not source:
            raise CollectionUnavailable(name, "no data_sources row: the sync has not registered it")
        if source[0]["schema_json"] is None:
            raise CollectionUnavailable(name, "the sync has not read its schema yet")
        try:
            schema = SchemaMap.from_json(source[0]["schema_json"], source[0]["schema_prev_json"])
        except ValueError as exc:
            raise CollectionUnavailable(name, f"its schema cannot be read: {exc}") from None
        spec, degraded = resolve(wanted, schema, leads.targets, leads.rollups)
        properties = json.loads(source[0]["schema_json"]).get("properties") or {}
        row = dict(state[0])
        return _Cached(
            data_rev=row["data_rev"],
            state=row,
            schema=schema,
            spec=spec,
            loaded=_flat(name, pages, schema, degraded),
            schema_hash=schema_hash(properties),
            source_id=source[0]["id"],
            properties=properties,
            source=wanted,
            leads=leads,
        )


class Answer:
    """The view of one answer, built on one selection of `sync_state`."""

    def __init__(
        self, catalog: Catalog, states: dict[str, dict[str, Any]], known: dict[str, Source],
        leads: dict[str, _Leads], cache: dict[str, _Cached],
    ) -> None:
        self._catalog = catalog
        # The pages held of the file `states` is of, and the mark of that file: each one
        # opened has a dict of its own (`_reading`).
        self._cache = cache
        self._states = states
        self._known = known
        self._leads = leads

    @contextmanager
    def _reading(self) -> Iterator[sqlite3.Connection]:
        """The connection for one read of this answer, the only way it reads the database.
        DatabaseBusy where the file was opened anew since the answer was begun: another may
        be there by now, and an answer is of one. Asked again, the call is of the new one."""
        with self._catalog._lock, self._catalog._reading() as conn:
            if self._cache is not self._catalog._cache:
                raise DatabaseBusy(self._catalog._path, "opened anew")
            yield conn

    @property
    def names(self) -> list[str]:
        return list(self._known)

    def source(self, name: str) -> Source:
        """What trove.toml says of the collection, or what stands for one it does not
        name; `collection` is the same turned into names by the schema."""
        try:
            return self._known[name]
        except KeyError:
            raise UnknownCollection(name, self.names, self._declared_into(name)) from None

    def _declared_into(self, name: str) -> list[tuple[str, str]]:
        """The relations trove.toml says lead into `name`, which is no collection: each with
        its collection, by name, or by id where the schema does not give it."""
        found = []
        for holder, pid, target in unknown_targets(self._known.values()):
            if target != name:
                continue
            try:
                field_name = self._current(holder).schema.name_of(pid)
            except CollectionUnavailable:
                field_name = None
            found.append((holder, field_name or pid))
        return found

    def load(self, name: str) -> Loaded:
        return self._current(name).loaded

    def coverage(self, name: str) -> str:
        """What of the collection the database holds: `full`, or `window`. A window
        taken off trove.toml stands until a full pass has read the whole collection
        (`window_start` of `sync_state`). Known without loading the collection, and
        for one the sync has not registered yet, by trove.toml alone."""
        source = self.source(name)
        state = self._states.get(name)
        if state is not None and state["window_start"] is not None:
            return "window"
        return source.coverage

    def freshness(self, names: Iterable[str]) -> Freshness:
        """The oldest stamps among the collections; a missing one is the oldest. Refused
        where the sync has no collection at all."""
        rows = [self._state(name) for name in names]
        if not rows:
            if not self._known:
                # `pages` is always there unless [sync] exclude names it.
                raise CollectionUnavailable(db.PAGES, (
                    "it is not synced, and the sync has no database to read: "
                    + (self.search_failure() or (
                        "give the integration access to one, or take a database or "
                        "\"pages\" out of [sync] exclude"))))
            raise ValueError("freshness of no collection")
        threshold = self._catalog._settings.sync.stale_after_minutes
        meta, down = self._of_the_sync()
        stopped_at = meta.get("process_stopped_at") or None
        periods = {name: self._full_period(name) for name in names}
        told = _freshness(rows, self._catalog._now(), threshold, stopped_at, periods,
                          _catching_up_since(meta),
                          {name: self._answers_since(name) for name in periods}, down)
        return replace(told, warning=self._advised(told.warning)) if told.warning else told

    def _of_the_sync(self) -> tuple[dict[str, str], str | None]:
        """`meta`, and that the sync failed or is gone, where so it is (`sync_mark.told`).
        The file is looked at first: one let go of by then has its stop in `meta`."""
        found = sync_mark.seen(self._catalog._path)
        meta = self.meta()
        return meta, sync_mark.told(found, meta)

    def _advised(self, said: str) -> str:
        """`said`, which may quote errors the sync kept, with what to do, once, where one of
        them is that Notion does not accept the token; or that it has accepted one since:
        an error is kept until the next pass of its kind, a day for the pages outside
        databases."""
        if TOKEN_REFUSED not in said:
            return said
        with self._reading() as conn:
            accepted = db.gone_well_since(conn, TOKEN_REFUSED)
        if accepted:
            return f"{said}; Notion has accepted the integration token since"
        return f"{said}; {token_refused(self._catalog._settings.host.token_env)}"

    @property
    def asks_first(self) -> bool:
        """Whether a question over old data has Notion read before it is answered: with
        `[sync] quiet_interval_s`. One over a field the copy does not know needs no key
        (`answers.checked`)."""
        return self._catalog._settings.sync.quiet_interval_s is not None

    def to_check(self, names: Iterable[str]) -> list[str]:
        """Those of `names` to be checked before an answer: with `[sync] quiet_interval_s`,
        the ones last read longer ago than `incremental_interval_s`, or never. None without
        the key."""
        if not self.asks_first:
            return []
        now = self._catalog._now()
        young = now - timedelta(seconds=self._catalog._settings.host.incremental_interval_s)
        return [name for name in dict.fromkeys(names)
                if (read := _moment(_read_at(self._state(name), now))) is None or read < young]

    def _answers_since(self, name: str) -> _Answers | None:
        """Since when the source of a collection whose last full pass it refused answers the
        passes of the edits: the first of them that passed after the first refusal there was
        since a full pass passed. Counted from the last refusal it would move with each, and
        a source that refuses the full pass alone would never be named. None where none passed
        since. The journal, one for all the collections, is not read where the full pass was
        not refused, nor while the source refuses: None there too."""
        state = self._state(name)
        if not _source_refused(state["full_error"]) or state["attempt_http"] is not None:
            return None
        with self._reading() as conn:
            failures = conn.execute(_FULL_FAILURES, (name, state["full_success_at"] or ""))
            refused = [r for r in failures.fetchall() if _source_refused(r["error"])]
            if not refused:
                return None
            since, first_id = conn.execute(
                _EDITS_READ, (name, refused[0]["started_at"])).fetchone()
        if since is None:
            return None
        # The last by the journal, not by the starts: the clock may have been set back.
        last_id = max(r["id"] for r in refused)
        return _Answers(since, sure=len(refused) == 1 or first_id > last_id)

    def _full_period(self, name: str) -> float:
        """How often a full pass of the collection is due, in seconds: the daily sweep
        of the pages outside databases, `full_interval_s` for a database."""
        if is_pages(self.source(name)):
            return db.SWEEP_S
        return self._catalog._settings.sync.full_interval_s

    def calendar(self) -> Calendar:
        return self._catalog.calendar()

    def window_start(self, name: str) -> str | None:
        return self._state(name)["window_start"]

    def state(self, name: str) -> dict[str, Any]:
        return dict(self._state(name))

    def writes(
        self, since: str | None, page_id: str | None, caller: str | None, limit: int,
        *, row_id: int | None = None, before_id: int | None = None,
        value_chars: int | None = None,
    ) -> list[dict[str, Any]]:
        """Rows of the journal of writes, newest first; `before` and `after` are the
        raw property objects the row holds as JSON, by `strip_record`: a row an older
        version wrote may not be cleaned yet; `after` without what a row keeps for the
        daemon (`answered_after`). `row_id` is that row alone, `before_id` the rows older
        than that one. A `before` or `after` that is more than `value_chars` characters of JSON
        as answered is None, with `<key>_cut` and `<key>_chars`; one that cannot be read
        as JSON is left out. Of any other text the bytes that are no UTF-8 are shown as U+FFFD.
        With `value_chars`, the ids of the blocks a write wrote (`WRITTEN_IDS`) are left out of
        `after`, `written_ids_cut` in their place, before it is measured, and one stored as
        more than `PARSED_CHARS_MAX` characters is not read at all: it is None and cut whatever
        it would show or hold, and `<key>_chars` is the length of the stored text."""
        clauses: list[str] = []
        args: list[Any] = []
        if since is not None:
            clauses.append("created_at >= ?")
            args.append(self._moment(since))
        if page_id is not None:
            # The journal holds an id as the API spells it (`Journal`): compared
            # as it is, the index of targets answers.
            clauses.append("target_id = ?")
            args.append(page_id_of(page_id))
        if caller is not None:
            # Cut as the journal keeps a long one (`write_base.cut`).
            clauses.append("caller = ?")
            args.append(cut(caller, CALLER_MAX))
        if row_id is not None:
            clauses.append("id = ?")
            args.append(row_id)
        if before_id is not None:
            clauses.append("id < ?")
            args.append(before_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (f"SELECT {', '.join(_WRITE_COLUMNS)} FROM writes {where} "
               "ORDER BY id DESC LIMIT ?")
        with self._reading() as conn:
            rows = db.rows_read(conn, sql, (*args, limit))
        out = []
        for row in rows:
            item = {key: held if key.endswith("_json") or not isinstance(held, bytes)
                    else held.decode(errors="replace") for key, held in dict(row).items()}
            for key in ("before", "after"):
                raw = item.pop(f"{key}_json")
                answered = answered_after if key == "after" else strip_record
                if raw is not None and value_chars is not None and len(raw) > PARSED_CHARS_MAX:
                    value, chars = None, len(raw)
                else:
                    try:
                        value = None if raw is None else answered(read_json(raw))
                    except (ValueError, RecursionError):
                        continue  # what it said is lost, and the other rows are not
                    if value_chars is not None and isinstance(value, Mapping) \
                            and isinstance(value.get(WRITTEN_IDS), list):
                        # Blocks by their ids: with them the counts beside would be cut too.
                        value = {**{k: held for k, held in value.items() if k != WRITTEN_IDS},
                                 f"{WRITTEN_IDS}_cut": True}
                    # Measured as it is sent (`answers.as_json`), not as the row holds it.
                    chars = (0 if value is None or value_chars is None
                             else len(json.dumps(value, ensure_ascii=False)))
                if value_chars is not None and chars > value_chars:
                    item.update({key: None, f"{key}_cut": True, f"{key}_chars": chars})
                else:
                    item[key] = value
            out.append(item)
        return out

    def _moment(self, text: str) -> str:
        """A bound of `since` in the journal's time format, read as a bound of a
        date in `where` is (`resolve_bound`): a day word counts from today, a date
        is its first moment and a moment without an offset is read, in the sync
        timezone. One that falls outside years 1 to 9999 in UTC is refused, as one
        not read is."""
        calendar = self.calendar()
        try:
            bound = resolve_bound(text, calendar) if isinstance(text, str) else None
        except (OverflowError, ValueError):
            bound = None
        if bound is None:
            raise Refused("invalid_value", f"since takes {DATE_FORMS}, not {text!r}")
        moment = (bound if isinstance(bound, datetime)
                  else datetime.combine(bound, time(), tzinfo=calendar.zone))
        try:
            return db.stamp(moment)
        except OverflowError:
            raise Refused(
                "invalid_value", f"since {text!r} falls outside years 1 to 9999 in UTC"
            ) from None

    def runs(self, limit: int) -> list[dict[str, Any]]:
        """The latest `sync_runs` rows, newest first."""
        with self._reading() as conn:
            return [dict(row) for row in conn.execute(_RUNS, (limit,)).fetchall()]

    def search_failure(self) -> str | None:
        """The failure of the last search for databases, with its time; None when it
        went through, or none has ended yet."""
        with self._reading() as conn:
            rows = conn.execute(_SEARCH, (STOPPED,)).fetchall()
        if not rows or rows[0]["ok"]:
            return None
        return self._advised(
            f"the search for databases failed at {rows[0]['started_at']}: {rows[0]['error']}")

    def meta(self) -> dict[str, str]:
        """`sync_meta` as key -> value; it holds no secret (`db.META_KEYS`)."""
        with self._reading() as conn:
            rows = conn.execute("SELECT key, value FROM sync_meta ORDER BY key").fetchall()
        return {row["key"]: row["value"] for row in rows}

    def collection(self, name: str) -> Collection:
        """How the collection is described, its roles turned from ids into names.

        A role on a field the schema lacks, or of a type it cannot read, is left
        out here; `degraded()` says so.
        """
        return self._current(name).spec

    def schema_hash(self, name: str) -> str:
        """The hash of the collection's stored properties: the
        `expected_schema_hash` of a change of its schema."""
        return self._current(name).schema_hash

    def data_source_id(self, name: str) -> str:
        return self._current(name).source_id

    def configured_source_id(self, name: str) -> str:
        """The data source id of a known collection as the file or the sync's
        discovery spells it; no read of the collection, so a broken one has it."""
        return self.source(name).data_source_id

    def stored_properties(self, name: str) -> dict[str, Any]:
        """The collection's properties as the sync stored them, by name."""
        return self._current(name).properties

    def degraded(
        self, name: str, body_asked: bool = False, shown: Iterable[str] = ()
    ) -> list[str]:
        """What this collection's answer cannot be relied on for. What a schema
        change takes from it: the roles switched off, values of another type, the
        window that stands still; the pages the sync could not confirm as deleted,
        answered as live (read with the state, not with the pages: a pass that
        confirms them live changes no page);
        with `body_asked`, a condition on the page body, the property it hides;
        for each key of `SHOWN_KEYS` in `shown`, the names asked in `fields`, the
        property that hides it.

        The window line also comes from the sync's `full_error`: a field that is
        back keeps the window frozen until the next full pass.
        """
        cached = self._current(name)
        lines = list(cached.loaded.degraded)
        if not any(line.startswith(WINDOW_LINE) for line in lines):
            error = self._state(name)["full_error"] or ""
            pid = self.source(name).window_field
            if pid is not None and error.startswith(WINDOW_FIELD):
                lines.append(window_line(cached.schema, pid, gone=error == WINDOW_FIELD_GONE))
        state = self._state(name)
        if state["gone_unchecked"]:
            lines.append(
                f"pages missing from Notion's listing at {state['full_success_at']} could not "
                f"be confirmed as deleted and are answered as live: up to "
                f"{state['gone_unchecked']}")
        if body_asked and self.has_field(name, BODY):
            lines.append(BODY_SHADOWS)
        wanted = set(shown)
        lines += [shown_shadowed(key) for key in SHOWN_KEYS
                  if key in wanted and key not in self.page_keys_shown(name)]
        return lines

    def page_keys_shown(self, name: str) -> tuple[str, ...]:
        """The keys of `SHOWN_KEYS` this collection answers in `fields`, in that
        order: those no property of its schema is named."""
        schema = self._current(name).schema
        return tuple(key for key in SHOWN_KEYS if schema.id_of(key) is None)

    def has_field(self, name: str, field_name: str) -> bool:
        """Whether the schema of the collection (or the page itself) has the field."""
        return field_name in PAGE_KEYS or self._current(name).schema.id_of(field_name) is not None

    def lacks_property(self, name: str, field_name: str) -> bool:
        """Whether no property of the collection is so named, as Notion spells it; False
        where that is not known, for the collection cannot be read or is gone meanwhile."""
        if name not in self.names:
            return False
        try:
            return self._current(name).schema.id_of(field_name) is None
        except CollectionUnavailable:
            return False

    def holds_page_ids(self, name: str, field_name: str) -> bool:
        """Whether the field is ids of pages: a relation, followed or not, a rollup that
        shows one, or `id`. Of a rollup its values say it: its schema may not."""
        return (field_name == "id" or self._type(name, field_name) == "relation"
                or self.shows_pages(name, field_name))

    def shows_pages(self, name: str, field_name: str) -> bool:
        """Whether the field is a rollup that holds ids of pages."""
        return (self._type(name, field_name) == "rollup"
                and field_name in self.load(name).page_rollups)

    def holds_people(self, name: str, field_name: str) -> bool:
        """Whether the field is people: a people property, or who created or last edited
        the page. Not a rollup of these, which is compared by id alone."""
        return self.kind(name, field_name) in PERSON_KINDS

    def shows_people(self, name: str, field_name: str) -> bool:
        """Whether the field is a rollup that holds ids of people."""
        return (self.kind(name, field_name) == "rollup"
                and field_name in self.load(name).people_fields)

    def by_id_alone(self, name: str, field_name: str) -> bool:
        """Whether the field holds ids that a condition reads by no name: of pages, or a
        rollup of people. Not one followed into a collection, whatever a page of it holds."""
        return (field_name not in PAGE_KEYS
                and field_name not in self.collection(name).relations
                and (self.holds_page_ids(name, field_name)
                     or self.shows_people(name, field_name)))

    def people(self, name: str) -> Mapping[str, Person]:
        """The people the collection names, by id."""
        return self.load(name).people

    def _type(self, name: str, field_name: str) -> str | None:
        """The type the schema gives the property of that name."""
        schema = self._current(name).schema
        return schema.type_of(schema.id_of(field_name) or "")

    def unfollowed(self, name: str, field_name: str) -> bool:
        """Whether the field is a relation, or a rollup that shows one, whose pages have no
        names here: trove.toml gives it no collection, and the schemas lead to none the sync
        holds (`_targets`, `rollup_targets`)."""
        return self.by_id_alone(name, field_name) and self.holds_page_ids(name, field_name)

    def declarable(self, name: str, field_name: str) -> bool:
        """Of an `unfollowed` field: whether [sources.relations] may still name a collection
        for it. The schemas do not say where such a rollup leads, so it may be into one Trove
        syncs. Where they do say, and for a relation, it is into none: nothing to name."""
        cached = self._current(name)
        return (self.shows_pages(name, field_name)
                and cached.schema.id_of(field_name) not in cached.leads.named)

    def unreadable_target(self, name: str, field_name: str) -> CollectionUnavailable | None:
        """Of an `unfollowed` field: the refusal of the collection the schemas lead it to,
        where Trove syncs that one and cannot read it now; None where they lead to none."""
        cached = self._current(name)
        pid = cached.schema.id_of(field_name) or ""
        target = bare(cached.schema.target_of(pid) or cached.leads.named.get(pid) or "")
        for source in self._known.values():
            if target and bare(source.data_source_id) == target:
                try:
                    self._current(source.name)
                except CollectionUnavailable as exc:
                    return exc
        return None

    def field_problem(self, name: str, field_name: str) -> str | None:
        """Why the collection cannot answer for this field, or None when it can: a
        type the flattener has no rule for, or no such field (renamed, with the new
        name, or gone, with the fields there are)."""
        cached = self._current(name)
        if field_name in cached.loaded.unsupported:
            return f"type {', '.join(sorted(cached.loaded.unsupported[field_name]))} is not supported"
        if self.has_field(name, field_name):
            return None
        if field_name in self.page_keys_shown(name):
            return shown_only(field_name)
        return _missing(cached.schema, field_name)

    def lacks(self, name: str, field_name: str) -> bool:
        """Whether what `field_problem` says is that the schema has no such field."""
        return not (field_name in self._current(name).loaded.unsupported
                    or self.has_field(name, field_name)
                    or field_name in self.page_keys_shown(name))

    def path(
        self, name: str, text: str, refusal: type[BadCondition] = BadCondition
    ) -> JoinPath | None:
        """The path a field name stands for (join.py), None for a field; `refusal` for one
        that cannot be followed."""
        return parse_path(self, name, text, refusal)

    def kind(self, name: str, field_name: str) -> str | None:
        """The type of a field in Notion; a key of the page, which shadows the property
        of its name, is its own, but for `archived`, a checkbox like any other."""
        if field_name in PAGE_KEYS:
            return "checkbox" if field_name == "archived" else field_name
        return self._type(name, field_name)

    def check_condition(
        self,
        name: str,
        where: dict[str, Any],
        fields: Iterable[str] = (),
        grouped: Iterable[str] = (),
        sort: str | None = None,
        shown: Iterable[str] = (),
    ) -> None:
        """BadCondition for a field the schema does not have: renamed (with the new
        name) or gone, with the fields there are. `where` is the conditions; `fields`
        are the other names a caller asked for (value_field), checked
        for existence alone and refused as BadValueField, `shown` those of
        `fields`, checked alike and refused as BadShown, `grouped` those of
        group_by, refused as BadGroupBy, and `sort` the field to sort by, checked
        alike and refused as BadSort. Each is a BadCondition that names its argument. A path is a field name
        in `where` and in `grouped`; anywhere else it is refused. The server asks
        before `run_query`.

        The window field of a windowed collection that is no longer a date is refused
        in `where` like a gone column: the window no longer cuts on it, so a
        condition on it would be answered from rows the window does not bound. As a
        field it is still shown, by the type of its own value.

        A range of dates on a field of a type that is never a date is refused
        whatever the pages hold: it would select none, and look like no such items. On
        a text it is refused when pages of the collection hold one and none is a date. So
        is a value of another type than the field's (`refuse_mistyped`), at the end of a
        path too, and what `archived` is on no page (`refuse_archived`).
        """
        cached = self._current(name)
        schema = cached.schema
        source = self.source(name)
        window = source.window_field
        # (name, is a condition, may be a path, what refuses it)
        asked = [(field_name, True, True, BadCondition) for field_name in condition_fields(where)]
        asked += [(field_name, False, True, BadGroupBy) for field_name in grouped]
        asked += [(field_name, False, False, BadValueField) for field_name in fields]
        asked += [(field_name, False, False, BadShown) for field_name in shown]
        if sort:
            asked.append((sort, False, False, BadSort))
        for field_name, is_condition, path_ok, refusal in asked:
            if (path := self.path(name, field_name, refusal)) is not None:
                if is_condition and not self.by_id_alone(path.collection, path.last):
                    refuse_mistyped(where, field_name, self.kind(path.collection, path.last), True)
                    if path.last == "archived":
                        refuse_archived(where, field_name, True)
                if not path_ok:
                    raise refusal(
                        field_name,
                        f"{field_name} is a path through relations; a path works in where "
                        "and group_by only",
                    )
                continue
            if field_name in cached.loaded.unsupported:
                kinds = ", ".join(sorted(cached.loaded.unsupported[field_name]))
                raise refusal(field_name, f"type {kinds} is not supported")
            pid = schema.id_of(field_name)
            if is_condition and pid is not None and pid == window and schema.type_of(pid) != "date":
                raise BadCondition(
                    field_name, f"{window_line(schema, pid, gone=False)}; no condition is taken on it"
                )
            if field_name in PAGE_KEYS or pid is not None:
                kind = self.kind(name, field_name)
                # One compared by id alone is refused by `narrow`, which says why.
                if is_condition and not self.by_id_alone(name, field_name):
                    refuse_mistyped(where, field_name, kind, False)
                    if field_name == "archived":
                        refuse_archived(where, field_name, False)
                operator = range_on(where, field_name) if is_condition else None
                if operator is not None:
                    _refuse_no_date(cached, field_name, kind, operator)
                continue
            if field_name in self.page_keys_shown(name):
                if refusal is BadShown:
                    continue
                raise refusal(field_name, shown_only(field_name))
            raise refusal(field_name, _missing(schema, field_name), lacks=name)

    def problems(self) -> list[str]:
        """That the sync failed or is gone, that the database was made anew
        (`MADE_ANEW_SAID`), every collection's degradation or refusal as
        `<collection>: <line>`, a full pass that has not passed for twice the time it is due
        in (`_full_overdue`), and the last search for databases while it is a failed one:
        `freshness` does not tell it, for the collections known are read as before."""
        out: list[str] = []
        now = self._catalog._now()
        meta, down = self._of_the_sync()
        if down:
            out.append(down)
        made = _moment(meta.get("made_anew_at"))
        if made is not None and now - made < MADE_ANEW_SAID:
            out.append(f"the database was made anew at {meta['made_anew_at']}, for the one before "
                       "was gone or empty: the journal of writes began again, and no write before "
                       "that can be reverted, unless you put the journal back (Trove's README, "
                       '"A damaged database")')
        started_at = _catching_up_since(meta)
        for name in self.names:
            try:
                out.extend(f"{name}: {line}" for line in self.degraded(name))
                overdue = _full_overdue(self._state(name), self._full_period(name), now,
                                        started_at, self._answers_since(name))
            except CollectionUnavailable as exc:
                out.append(f"{name}: {exc.reason}")
                continue
            if overdue:
                out.append(f"{name}: {overdue}")
        if failure := self.search_failure():
            out.append(f"{failure}; a new database is not synced until a search goes "
                       "through, those known already are")
        return out

    def group_names(self, name: str, field_name: str) -> Callable[[Any], list[str]] | None:
        """What turns a value of the field into the groups it is in: the titles of the pages
        a followed relation holds, the ids of those of one not followed; None for a field
        that holds no pages."""
        target = self.collection(name).relations.get(field_name)
        if target is not None:
            return self.title_resolver(target)
        if self.unfollowed(name, field_name):
            return lambda value: list(dict.fromkeys(ids_in(value)))
        return None

    def titles(self, name: str, value: Any) -> list[str]:
        """The titles a relation value points at in collection `name`, the title field
        taken from the schema."""
        return self.title_resolver(name)(value)

    def title_resolver(self, name: str) -> Callable[[Any], list[str]]:
        """`titles` for many values of one collection: the id-to-title map is built
        once, on the first value, not for every value; a collection no value points
        into is never read."""
        known: dict[str, Any] = {}

        def titles(value: Any) -> list[str]:
            if not known:
                cached = self._current(name)
                known["field"] = cached.schema.title_name()
                known["by_id"] = {item["id"]: item for item in cached.loaded.items}
            found: list[str] = []
            for item_id in ids_in(value):
                item = known["by_id"].get(item_id)
                if item is None:
                    continue
                title = item.get(known["field"])
                if title is not None and title not in found:
                    found.append(title)
            return found

        return titles

    def keeps_bodies(self, name: str) -> bool:
        """Whether this host keeps the bodies of the collection's pages."""
        return self._catalog._settings.keeps_bodies(self.source(name))

    def body_matches(self, name: str, texts: Iterable[str]) -> BodyMatches:
        """The pages of the collection whose title or body holds each text. BadCondition
        when this host keeps no bodies of the collection or the sync has not built their
        index yet."""
        settings = self._catalog._settings
        if not settings.bodies.enabled:
            raise BadCondition(BODY, _NO_BODIES)
        if not self.keeps_bodies(name):
            raise BadCondition(BODY, _no_bodies_of(name))
        source_id = self._current(name).source_id
        with self._reading() as conn:
            if not body_search.exists(conn):
                raise BadCondition(BODY, "the index of page bodies is not built on this "
                                         "host: the sync builds it once it has started "
                                         "with [bodies] on")
            # One snapshot: a body the sync reads between the searches and the list
            # of bodies kept would be a page looked into that matches nothing.
            with _snapshot(conn):
                found = {text: body_search.matching(conn, source_id, text) for text in texts}
                kept = conn.execute(_SEARCHED, (*_BEHIND, source_id)).fetchall()
                current = body_search.current(conn)
        return BodyMatches(found, frozenset(page_id for page_id, _ in kept),
                           frozenset(page_id for page_id, before in kept if before), current)

    def body(self, page_id: str) -> KeptBody | None:
        """The body the sync keeps of the page; None where `kept_body` says why
        there is none."""
        try:
            return self.kept_body(page_id)
        except NotKept:
            return None

    def kept_body(self, page_id: str) -> KeptBody:
        """The body the sync keeps of the page; NotKept with the reason when this
        host keeps no bodies, or none of its collection, or the page is not in
        the file, gone, or its body not read yet."""
        settings = self._catalog._settings
        if not settings.bodies.enabled:
            raise NotKept(_NO_BODIES)
        key = canonical_id(page_id)
        if key is None:
            raise NotKept(f"{page_id!r} is not a page id")
        with self._reading() as conn:
            rows = conn.execute(_KEPT, (*_BEHIND, key)).fetchall()
        source_id = rows[0][0] if rows else None
        source = next((s for s in self._known.values() if s.data_source_id == source_id), None)
        if source is None:
            raise NotKept("the page is not in Trove's database: it is in no collection "
                          "the sync reads, or out of its collection's window")
        (_, gone_at, read, markdown, version, lossless, synced_at, too_large, render_rev,
         behind, failed) = tuple(rows[0])
        if gone_at is not None:
            raise NotKept(f"the page of {source.name} is gone: the sync found it "
                          "trashed, archived or deleted in Notion, or moved where the "
                          f"sync does not read, at {gone_at}")
        if not settings.keeps_bodies(source):
            raise NotKept(_no_bodies_of(source.name))
        if not read:
            raise NotKept("the sync has not read the page's body yet")
        # The sync writes a row with text, or with `too_large` and no text
        # (`sync/bodies.py` `_store`); a failed read makes no row.
        return KeptBody(
            collection=source.name,
            markdown=markdown,
            version=version,
            lossless=None if lossless is None else bool(lossless),
            synced_at=synced_at,
            too_large=None if too_large is None else json.loads(too_large),
            current=not behind and failed is None and render_rev == body.RENDER_REV,
            failed=failed,
        )

    def _state(self, name: str) -> dict[str, Any]:
        self.source(name)
        row = self._states.get(name)
        if row is None:
            raise CollectionUnavailable(name, "no sync_state row: the sync has not registered it")
        return row

    def _current(self, name: str) -> _Cached:
        state = self._state(name)
        status = state["attempt_http"]
        # The data source itself, GET or query, answered that it is removed or
        # unshared. A 403, a Notion outage or a 429 leaves it alone: its rows are
        # served as stale, and the warning names a 403 (`_freshness`).
        if status in GONE:
            raise CollectionUnavailable(
                name, self._advised(_gone(status, state["attempt_error"])))
        with self._catalog._lock:
            cache = self._cache
            cached = cache.get(name)
            wanted, leads = self.source(name), self._leads[name]
            if cached is None or cached.data_rev != state["data_rev"] or cached.source != wanted:
                with self._reading() as conn:
                    cached = self._catalog._reload(conn, name, wanted, leads)
                cache[name] = cached
                # The reread is newer than the selection: this answer reports its stamps.
                self._states[name] = cached.state
            elif cached.leads != leads:
                # A collection came or went, or a schema a rollup reads through changed:
                # only where the relations lead is read again, not the pages. It adds no
                # line to `degraded` (`resolve`).
                spec, _ = resolve(wanted, cached.schema, leads.targets, leads.rollups)
                cached = replace(cached, spec=spec, leads=leads)
                cache[name] = cached
        return cached


def _targets(
    known: Iterable[Source], states: dict[str, dict[str, Any]], read: Container[str]
) -> dict[str, str]:
    """The collections a relation read from the schema is followed into: bare data source
    id -> name. One that is not registered, whose schema the sync has not read (`read`
    has the bare ids of those it has) or that is gone is left out: following it would
    refuse a condition by id too, which needs nothing of the target. So `answer` leaves
    out one whose schema, read, says nothing (`_schemas_of`)."""
    return {
        key: source.name for source in known
        if (key := bare(source.data_source_id)) in read
        and (state := states.get(source.name)) is not None
        and state["attempt_http"] not in GONE
    }


@contextmanager
def _snapshot(conn: sqlite3.Connection) -> Iterator[None]:
    """The reads inside see one state of the database: a transaction, committed
    when they end, rolled back when they raise. One the connection no longer holds
    (SQLite ended it on an error) is left as it is."""
    conn.execute("BEGIN")
    done = False
    try:
        yield
        done = True
    finally:
        if conn.in_transaction:
            conn.execute("COMMIT" if done else "ROLLBACK")


def _cause(status: int, error: str | None) -> tuple[str, str | None]:
    """The refusal `status` of a data source as its cause, and the last attempt's
    error left to tell. The status stands while a pass runs or a later attempt ends
    otherwise; the error is quoted in its place only when it is that same answer,
    with Notion's code, as what it says of the trash (`IN_TRASH`) or as what came of
    that (`BROUGHT_BACK`), and left to tell after it when it is another."""
    cause = f"Notion answered {status}"
    error = error or None
    if status in GONE and error in (IN_TRASH, BROUGHT_BACK):
        return error, None
    if error is not None and (error == cause or error.startswith(f"{cause} (")):
        return error, None
    return cause, error


def _gone(status: int, error: str | None) -> str:
    """Why a data source answered with `status` (`GONE`) is refused."""
    cause, error = _cause(status, error)
    if cause == BROUGHT_BACK:
        return f"the data source is not read yet: {cause}"
    if cause == IN_TRASH:
        reason = f"the data source is gone: {cause}"
    else:
        reason = f"Notion does not give the data source: {cause}; {SOURCE_NOT_FOUND}"
    if error is None:
        return reason
    if error == STOPPED:
        return f"{reason}; {error}"
    return f"{reason}; the last sync attempt failed: {error}"


def _refuse_no_date(cached: _Cached, field: str, kind: str | None, operator: str) -> None:
    """BadCondition for a range of dates on a field that holds none: one of a type that is
    never a date, or one that may be a text (`DATES_BY_VALUE`) with values in the
    collection, none of them a date. `kind` is the type of the field in Notion, or the
    field itself, where it is a key of the page. An object or a list is left for
    `run_query` to refuse, which says what to compare instead."""
    hint = ""
    if kind in DATES_BY_VALUE:
        held = [value for item in cached.loaded.items
                if (value := item.get(field)) not in (None, "")]
        texts = [value for value in held if isinstance(value, str)]
        if (not held or any(isinstance(value, (dict, list)) for value in held)
                or any(instant_of(text, None) is not None for text in texts)):
            return
        what = f"is of type {kind} and holds a date on no page"
        if texts:
            hint = '. To look for a month in the text use {"contains": "2026-10"}'
    elif kind in MAYBE_DATES:
        return
    else:
        what = "is no date" if kind == field else f"is of type {kind}, not a date"
        if kind == "rollup":
            hint = ". For a date a rollup gives compare the date property it is made from"
    dates = ", ".join(sorted(cached.spec.date_fields))
    raise BadCondition(field, f"{field} {what}, so {operator} does not select by it; "
                              f"the dates here are: {dates}{hint}")


def _missing(schema: SchemaMap, field_name: str) -> str:
    """What a condition on a field the schema lacks is told: the new name of a renamed
    one, or the fields there are."""
    new = schema.renamed(field_name)
    if new:
        return f"renamed: {field_name} → {new}"
    have = ", ".join(sorted(set(schema.names().values()) | PAGE_KEYS))
    return f"no such field in the schema; there are: {have}"


def _flat(name: str, pages: list[sqlite3.Row], schema: SchemaMap, degraded: list[str]) -> Loaded:
    names = schema.names()
    items: list[dict[str, Any]] = []
    incomplete: dict[str, set[str]] = {}
    mismatched: dict[str, set[str]] = {}
    unsupported: dict[str, set[str]] = {}
    shown: dict[str, dict[str, Any]] = {}
    people: dict[str, Person] = {}
    people_fields: set[str] = set()
    page_rollups: set[str] = set()
    for page in pages:
        props: dict[str, Any] = json.loads(page["props_json"])
        read = {key: json.loads(page[f"{key}_json"]) for key in SHOWN_KEYS
                if page[f"{key}_json"] is not None}
        if read:
            shown[page["id"]] = read
        meta = PageMeta(
            id=page["id"],
            url=page_url(page["id"]),
            created_time=page["created_time"],
            last_edited_time=page["last_edited_time"],
            # A trashed page is stored with gone_at and is not read here.
            in_trash=False,
            # The one a write checks, its lists whole (`stored_version`).
            version=stored_version(props, page["incomplete_json"]),
        )
        try:
            item = _flatten(props, meta, names, unsupported)
        except ValueError as exc:
            raise CollectionUnavailable(name, f"page {page['id']}: {exc}") from None
        # A value of another type than the schema now says stays as the page has it;
        # only a condition on the field passes it by (`Loaded.comparable`).
        for pid, prop in props.items():
            field_name = names.get(pid)
            if field_name not in item or field_name in PAGE_KEYS or not isinstance(prop, dict):
                continue
            if prop.get("type") != schema.type_of(pid):
                mismatched.setdefault(page["id"], set()).add(field_name)
            if shows_pages(prop):
                page_rollups.add(field_name)
            for each in persons(prop):
                named = person_of(each, page["fetched_at"])
                people[each["id"]] = named.over(people.get(each["id"]))
                people_fields.add(field_name)
        items.append(item)
        if page["incomplete_json"]:
            fields = {
                field
                for pid in json.loads(page["incomplete_json"])
                if (field := schema.name_of(pid)) is not None
            }
            if fields:
                incomplete[page["id"]] = fields
    lines = list(degraded)
    # A property named like a key of the page itself is read as that key: said once
    # here, where every answer that tells `degraded` takes it from.
    lines += [
        f"property '{field_name}' is shadowed by the page's own {field_name}: it cannot be "
        "read or filtered (writes by name still reach it); rename it in Notion to read it"
        for field_name in sorted(PAGE_KEYS & set(names.values()))
    ]
    lines += [
        f"{field_name}: type {kind} is not supported"
        for field_name, kinds in unsupported.items()
        for kind in sorted(kinds)
    ]
    count = sum(len(fields) for fields in mismatched.values())
    if count:
        lines.append(f"values of another type: {count} (until the collection is read again)")
    return Loaded(
        items=items, incomplete=incomplete, degraded=lines, type_mismatch=count,
        mismatched=mismatched, unsupported=unsupported, shown=shown,
        people=people, people_fields=frozenset(people_fields),
        page_rollups=frozenset(page_rollups),
    )


def _flatten(
    props: dict[str, Any], meta: PageMeta, names: dict[str, str], unsupported: dict[str, set[str]]
) -> dict[str, Any]:
    """The flat page; a field of a type the flattener has no rule for is left out and
    noted in `unsupported`, the rest of the page is read."""
    try:
        return flatten_page(props, meta, names)
    except UnknownType:
        pass
    readable: dict[str, Any] = {}
    for pid, prop in props.items():
        try:
            flatten_value(prop)
        except UnknownType as exc:
            if pid in names and names[pid] not in PAGE_KEYS:
                unsupported.setdefault(names[pid], set()).add(str(exc.type))
            continue
        readable[pid] = prop
    return flatten_page(readable, meta, names)


def _schema_version(conn: sqlite3.Connection, path: Path) -> tuple[int, int | None]:
    """`db_schema` of the file, 0 for one without `sync_meta`, and the oldest
    schema its writer says a reader needs (`db_read_schema`), None from a
    writer before it. DatabaseUnreadable, of `path`, for one that is no number."""
    meta = db.meta_of(conn, "db_schema", "db_read_schema")
    versions: dict[str, int] = {}
    for key, value in meta.items():
        try:
            versions[key] = int(value)
        except (TypeError, ValueError):
            raise DatabaseUnreadable(path, f"`{key}` {NO_VERSION}", damaged=True) from None
    return versions.get("db_schema", 0), versions.get("db_read_schema")


def _moment(stamp: str | None) -> datetime | None:
    if not isinstance(stamp, str):
        return None
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _oldest(stamps: list[str | None]) -> str | None:
    """The earliest stamp; None when any is missing or unreadable — that one is older."""
    oldest: tuple[datetime, str] | None = None
    for stamp in stamps:
        moment = _moment(stamp)
        if moment is None or stamp is None:
            return None
        if oldest is None or moment < oldest[0]:
            oldest = (moment, stamp)
    return oldest[1] if oldest else None


def _come(stamp: str | None, now: datetime | None) -> datetime | None:
    """The moment of a pass stamped `stamp`. One after `now` was made while the clock was
    ahead, and says nothing of when: None."""
    moment = _moment(stamp)
    return None if moment is None or now is not None and moment > now else moment


def _read_at(row: dict[str, Any], now: datetime) -> str | None:
    """The start of the last pass of the collection that read it whole: the later of
    `success_at` (an incremental one) and `full_success_at` (a full one, the only
    kind a fresh database has had until its first incremental pass), one of a clock that was
    ahead left out (`_come`)."""
    marks = [(m, stamp) for stamp in (row["success_at"], row["full_success_at"])
             if (m := _come(stamp, now)) is not None]
    return max(marks)[1] if marks else None


def _refused(row: dict[str, Any], named: bool, now: datetime) -> str:
    """What the warning tells of a data source Notion refused, not gone (a 403): the
    refusal, its last attempt and when the rows served were read."""
    cause, _ = _cause(row["attempt_http"], row["attempt_error"])
    said = cause.removeprefix("Notion answered ").replace(" (", " ").removesuffix(")")
    read_at = _read_at(row, now) or "no successful pass yet"
    return ((f"{row['collection']}: " if named else "")
            + f"Notion refused the data source ({said}) at {row['attempt_at']}; "
            + f"rows as of {read_at}")


def _errors(rows: list[dict[str, Any]], key: str) -> str | None:
    found = [f"{row['collection']}: {row[key]}" for row in rows if row[key]]
    return "; ".join(found) or None


def _full_overdue(
    row: dict[str, Any], period_s: float, now: datetime | None = None,
    started_at: str | None = None, answers: _Answers | None = None,
) -> str | None:
    """Why the collection's full pass is overdue, or None: passes went on for twice
    `period_s` after the last full one that passed (so not a sync that is down, which
    the rest of the warning tells, nor a full pass late by a tick), or none has passed
    yet and one failed. The edits still come in: what is overdue is the pages that
    went and the values a changed schema left, which a full pass reads.

    A process that started at `started_at` after a stop asked for
    (`_catching_up_since`) catches up on the edits of the time it was down first, and its full pass comes after: until one
    has ended since the start, passed or failed, none is overdue, for twice
    `period_s` from the start at most (a full pass that never gets to end is).

    The full pass of a source that refused it and `answers` the edits since
    (`Answer._answers_since`), one back from the trash say, is due from then on: the time
    before is the refusal's, which is over."""
    error = row["full_error"] if row["full_error"] != STOPPED else None
    last = _moment(row["full_success_at"])
    due_from = (_moment(answers.since) if answers else None) or last
    latest = _come(row["success_at"], now)
    if due_from is not None and (
            latest is None or (latest - due_from).total_seconds() <= 2 * period_s):
        return None
    if last is None:
        return f"no full pass has passed yet, the last failed: {error}" if error else None
    if _catching_up(row, period_s, now, _moment(started_at)):
        return None
    return (f"no full pass has passed since {row['full_success_at']}, one is due every "
            f"{period_s / 60:g} minutes" + (f", the last failed: {error}" if error else ""))


def _answers_again(row: dict[str, Any], answers: _Answers | None) -> bool:
    """Whether the refusal that failed the last full pass is over: the source answers the
    edits since (`Answer._answers_since`), and no full pass begun after that was refused.
    Not where the journal leaves it open: a refusal that goes on is not to be hidden."""
    if answers is None or not answers.sure:
        return False
    since, failed = _moment(answers.since), _moment(row["full_error_at"])
    return since is not None and failed is not None and failed <= since


def _source_refused(error: str | None) -> bool:
    """Whether a full pass failed on a refusal of the data source itself: it is in the
    trash, a 404, a 403. A pass of the edits that passes says that one is over; of what
    else fails a full pass it says nothing."""
    return (error or "").startswith(
        (IN_TRASH, *(f"Notion answered {status}" for status in REFUSED)))


def _catching_up_since(meta: dict[str, str]) -> str | None:
    """When the process started, if the one before it stopped on being asked to: its
    first tick catches up on the edits of the time it was down. One that started after
    a crash is not given the time: a process that keeps crashing before its full pass
    would hide that pass forever."""
    if not meta.get("previous_stopped_at"):
        return None
    return meta.get("process_started_at") or None


def _catching_up(
    row: dict[str, Any], period_s: float, now: datetime | None, started: datetime | None
) -> bool:
    """Whether the process started at `started` has had no full pass end yet (one
    stamped at or after the start, passed or failed), and started less than twice
    `period_s` before `now`."""
    if started is None or now is None or (now - started).total_seconds() >= 2 * period_s:
        return False
    ended = [m for m in (_moment(row["full_success_at"]), _moment(row["full_error_at"]))
             if m is not None]
    return not ended or max(ended) < started


def _freshness(
    rows: list[dict[str, Any]], now: datetime, threshold: float, stopped_at: str | None = None,
    periods: dict[str, float] | None = None, started_at: str | None = None,
    answers: dict[str, _Answers | None] | None = None,
    down: str | None = None,
) -> Freshness:
    """How fresh the collections of `rows` are. An attempt cut short by a stop
    (`STOPPED`) is no failure. With no failure, the warning says why the data is
    not moving: the sync stopped at `stopped_at`, or, when no attempt was made
    within the threshold either, it is not running or not answering. A collection
    whose full pass is overdue by `periods` (its period, in seconds) is named in the
    warning too, though its data is not stale for it (`_full_overdue`), unless the
    process that started at `started_at` has not got to it yet. `down`, that the sync failed
    or is gone, comes first, in place of the reasons seen from the marks alone."""
    success_at = _oldest([_read_at(row, now) for row in rows])
    full_success_at = _oldest([row["full_success_at"] for row in rows])
    refused = {row["collection"]: _refused(row, len(rows) > 1, now) for row in rows
               if row["attempt_http"] is not None and row["attempt_http"] not in GONE}
    failed = [row for row in rows if row["attempt_error"] != STOPPED]
    attempt_error = _errors(failed, "attempt_error")
    # A refusal the warning names already is not told again as the failure.
    failed = [row for row in failed if row["collection"] not in refused
              or _cause(row["attempt_http"], row["attempt_error"])[1] is not None]
    full_error = _errors([
        row for row in rows if row["full_error"] != STOPPED
        and not _answers_again(row, (answers or {}).get(row["collection"]))], "full_error")
    moment = _moment(success_at)
    age = None if moment is None else int((now - moment).total_seconds() // 60)
    too_old = age is not None and age > threshold
    failure = _errors(failed, "attempt_error")
    if failure:
        warning: str | None = f"the last sync attempt failed: {failure}"
    elif age is None:
        missing = [row["collection"] for row in rows if _moment(_read_at(row, now)) is None]
        warning = f"no successful sync pass yet for {', '.join(missing)}: age unknown"
    else:
        why = None
        if stopped_at and not down:
            why = f"the sync was stopped at {stopped_at}"
        elif too_old and not down:
            attempts = [(m, row["attempt_at"]) for row in rows
                        if (m := _moment(row["attempt_at"])) is not None]
            last = max(attempts) if attempts else None
            if last is None or (now - last[0]).total_seconds() > threshold * 60:
                since = f"since {last[1]}" if last else "yet"
                why = f"no sync attempt {since}: the sync is not running or not answering"
        old = f"data is {age} minutes old, threshold is {threshold:g}" if too_old else None
        warning = "; ".join(part for part in (why, old) if part) or None
    behind = [row for row in rows if row["behind_schema"]]
    lag = "; ".join(
        (f"{row['collection']}: " if len(rows) > 1 else "")
        + f"schema changed at {row['schema_at']}; values are read again by the next full pass"
        for row in behind)
    overdue = "; ".join(
        (f"{row['collection']}: " if len(rows) > 1 else "") + line
        for row in rows
        if periods and row["collection"] in periods
        and (line := _full_overdue(row, periods[row["collection"]], now, started_at,
                                   (answers or {}).get(row["collection"]))))
    warning = "; ".join(
        part for part in (down, *refused.values(), warning, lag, overdue) if part) or None
    return Freshness(
        success_at=success_at,
        age_minutes=age,
        stale=bool(attempt_error) or bool(refused) or age is None or too_old
        or bool(behind),
        warning=warning,
        full_success_at=full_success_at,
        attempt_error=attempt_error,
        full_error=full_error,
        stopped_at=stopped_at,
    )
