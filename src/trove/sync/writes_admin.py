"""The daemon's writes of level `admin`.

`update_schema` changes a collection's data source by one PATCH:
it adds, renames and configures properties, adds options and changes the
colour, description and group of those held, sets the title and the icon.
`update_schema_destructive` deletes a property, changes its type or removes
options — values are lost, so it is a tool of its own that a person confirms.
Both read the data source first and go on only when the hash of its
properties is the `expected_schema_hash` the caller saw; the options of a
select go as the complete list, so a list read just before is what keeps
an option made meanwhile. A files property deleted or converted loses the
files Notion hosts, which only a file upload writes back: they are read live
(the sync's database may be behind), `update_schema` refuses naming them, and
the answer of `update_schema_destructive` counts the pages in `lost_files` and
names the first; the journal row keeps them all.

The answer to an admin write that was lost is never followed by the same write
on its own: the target is read; holding what was asked, the write is done; as it was
before the write, it failed; neither, for someone edited it meanwhile, or not read, the
outcome is unknown.

A change of a schema gives the version the schema has after it only where the data
source read after the PATCH is the one its answer shows, every property of it: else
someone edited it between the two (or Notion gives it in another form, or late), and
a write or a revert at the hash of that read would erase the edit. `version_after` is
then `unknown`, the answer has `schema_hash` and `version` null and a `warning`, and
the revert is refused `version_conflict`. So too where the answer was lost, or held
no properties. What the row and `diff` say a property holds after is of the answer to
the PATCH; where that read failed, the version is too.

After a 429, which says the write did not land, the client sends it again, and the
check made before the first request is made anew first: of the page a database is
made under, of the hash of the schema, of the database of the collection and every
data source in it, of the collection a view shows, and for a revert of the fields
the write it reverts left. So it is before the first request where the client had to
wait on a read since that check (a 429, a 5xx, a network error). What stops the write
then is `failed`. With it a write takes anew what the row keeps from before it, and
the answer gives as `diff`, `deleted` and `lost_files`: all are as the last look before
a request found them. What is sent stays as it was first made.

A revert of a schema change writes back what the row holds from before: a
rename, a configuration, the title, the icon. A change that added a property or
an option is not reverted at all, its renames, title and icon included: taking
the addition away loses data, and the values in Trove are no proof that none
was written. The revert is refused whole before anything is sent: a property
goes by update_schema_destructive, an option by hand in Notion, the rest by
update_schema. A destructive change has no
revert: a deleted property comes back only by hand in Notion; a removed option
by add_options, without the values the pages held.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from trove import sources
from trove.api_limits import check_change, check_new_status, refused
from trove.body import same_text
from trove.flatten import hosted, strip_file
from trove.notion import (
    NotionClient,
    NotionHTTPError,
    NotionUnavailable,
    RateLimited,
    Stopped,
    WriteUncertain,
)
from trove.profiles import OP_LEVEL, Profile
from trove.schema_map import with_name
from trove.settings import Settings, Source, bare, hyphenated, is_id
from trove.sync import discover, passes, write
from trove.sync.write_journal import (
    VERSION_UNKNOWN,
    Failed,
    Journal,
    Unknown,
    allow,
    before_repeat,
    failure,
    whether_landed,
)
from trove.sync.write_journal import read as _read
from trove.version import canonical_json, schema_hash
from trove.write_values import (
    OPTION_KINDS,
    OPTIONS_MAX,
    Refused,
    emoji_icon,
    hosted_names,
    named_by,
    only,
    option_key,
    restore,
    rich_text,
)

_COMMON_KEYS = {"op", "profile", "caller", "dry_run"}
# What update_database writes: a move (`parent`) is not among them.
_DATABASE_FIELDS = ("title", "description", "icon", "cover", "is_inline", "is_locked")
# What update_database would empty by `clear` (the MCP server drops null
# arguments): Notion empties neither, so naming one is refused `api_unsupported`.
_DATABASE_CLEARED = ("icon", "cover")
# What update_view writes; create_view takes them too, but `name`.
_VIEW_FIELDS = ("name", "filter", "sorts", "quick_filters", "configuration")
# What update_view empties by `clear`; a view keeps a name.
_VIEW_CLEARED = tuple(k for k in _VIEW_FIELDS if k != "name")
# The types of a view of one collection; a dashboard holds other views.
VIEW_TYPES = ("table", "board", "list", "calendar", "timeline", "gallery", "form", "chart",
              "map")
# The keys each admin operation takes; anything else is refused.
KEYS: Mapping[str, frozenset[str]] = {
    "update_schema": frozenset(
        _COMMON_KEYS | {"collection", "changes", "expected_schema_hash"}
    ),
    "update_schema_destructive": frozenset(
        _COMMON_KEYS | {"collection", "changes", "expected_schema_hash"}
    ),
    "update_database": frozenset(
        _COMMON_KEYS | {"collection", "clear"} | set(_DATABASE_FIELDS)
    ),
    "create_database": frozenset(_COMMON_KEYS | {"parent", "title", "properties"}),
    "trash_database": frozenset(_COMMON_KEYS | {"collection"}),
    "restore_database": frozenset(_COMMON_KEYS | {"collection"}),
    "list_views": frozenset(_COMMON_KEYS | {"collection"}),
    "create_view": frozenset(
        _COMMON_KEYS | {"collection", "name", "type", "position"} | set(_VIEW_FIELDS)
    ),
    "update_view": frozenset(_COMMON_KEYS | {"view_id", "clear"} | set(_VIEW_FIELDS)),
    "delete_view": frozenset(_COMMON_KEYS | {"view_id"}),
}
# The one that only reads: the journal of writes keeps no row of it, refused or not.
READ_ONLY = "list_views"
# What undoes each admin operation; one missing has no revert.
REVERSE: Mapping[str, str] = {
    "update_schema": "update_schema",
    "update_database": "update_database",
    "create_database": "trash_database",
    "trash_database": "restore_database",
    "restore_database": "trash_database",
    "create_view": "delete_view",
    "update_view": "update_view",
}

# The keys of a relation's config: its target and its mode, nothing else.
_RELATION_KEYS = ("data_source_id", "type", "single_property", "dual_property")
# Properties the API does not make.
_NOT_MADE = ("button", "verification")
# The pages of each property in `lost_files` that an answer or a refusal names;
# the rest are counted. The journal row keeps every one.
LOST_PAGES_SHOWN = 20
_SAFE = {
    "add_property": {"name", "type", "config"},
    "rename_property": {"property", "name"},
    "set_config": {"property", "config"},
    "add_options": {"property", "options"},
    "update_options": {"property", "options"},
    "set_title": {"title"},
    "set_icon": {"icon"},
}
_DESTRUCTIVE = {
    "delete_property": {"property"},
    "change_type": {"property", "type", "config"},
    "remove_options": {"property", "options"},
    # Only a relation pointed elsewhere, or two-way made one-way.
    "set_config": {"property", "config"},
}
_LOSES = (
    "loses the values of the property in every page: it is a change of "
    "update_schema_destructive, which a person confirms"
)


_LOSES_OPTIONS = (
    "takes an option away from every page that holds it — what Notion does with "
    "those values is not documented: take them as lost. It is a change of "
    "update_schema_destructive, which a person confirms"
)


@dataclass
class _Plan:
    """A change of a schema made into one PATCH body: what it sends, what it held
    before, and how to tell from a read of the data source that it landed."""

    body: dict[str, Any] = field(default_factory=dict)
    # Raw property objects by id before the write; `title` and `icon` when set.
    before: dict[str, Any] = field(default_factory=lambda: {"properties": {}})
    # The changes as the row keeps them: op, and the property id it touched.
    changes: list[dict[str, Any]] = field(default_factory=list)
    checks: list[Callable[[dict], bool]] = field(default_factory=list)
    # The files properties the changes delete or convert, as (name, property).
    losing: list[tuple[str, dict]] = field(default_factory=list)
    # Why update_schema does not make these changes, once they are found sound.
    refusal: Refused | None = None

    def props(self) -> dict[str, Any]:
        return self.body.setdefault("properties", {})

    @property
    def lost_files(self) -> dict[str, list[dict]] | None:
        """What a destructive change loses that only a file upload writes back: the
        files Notion hosts, by property name, page by page, as read last. None for
        another change."""
        return self.before.get("lost_files")


class _Sent(NamedTuple):
    """The target as a write left it: as the answer to its request shows it, or, that
    answer `lost` (the words for it), as the read that found the write there does."""

    target: dict
    lost: str | None = None


@dataclass(frozen=True)
class _Check:
    """How a write whose answer was lost is looked for: `read` the target, then whether
    it holds what was sent (`landed`), or else is as it was before (`untouched`)."""

    read: Callable[[], dict]
    landed: Callable[[dict], bool]
    untouched: Callable[[dict], bool]


@dataclass(frozen=True)
class _Look:
    """What a write found at its target before the first request (`first`), and the
    same check made anew (`again`): the target as it is then. `since`: the count of the
    client's pauses before the first was taken."""

    first: dict
    again: Callable[[], dict]
    since: int


class _Before:
    """What a write keeps from its target before it: `take` of the target as the
    first look found it, then as each later look, all before a request that lands,
    finds it: the target that look reads is what is before the write: the row keeps the
    last (`held`) and the answer shows it. `check` is made of each target first: what it
    refuses stops the write."""

    def __init__(self, journal: Journal, look: _Look, take: Callable[[dict], Any],
                 check: Callable[[dict], None] = lambda _seen: None) -> None:
        self._journal, self._look, self._take, self._check = journal, look, take, check
        self._of(look.first)

    def _of(self, seen: dict) -> None:
        self._check(seen)
        self.held = self._take(seen)
        self._journal.update(before_json=canonical_json(self.held))

    def again(self) -> None:
        """The look taken again."""
        self._of(self._look.again())

    def untouched(self, seen: dict) -> bool:
        """Whether the target read after the write holds what it held before it."""
        return self._take(seen) == self.held


class AdminWrites:
    """The admin writes of the daemon's write service, on its connection and client."""

    def __init__(self, conn: sqlite3.Connection, client: NotionClient,
                 settings: Settings) -> None:
        self._conn = conn
        self._client = client
        self._settings = settings

    def call(self, journal: Journal, profile: Profile, op: str, request: dict) -> dict:
        if op in ("update_schema", "update_schema_destructive"):
            return self._update_schema(journal, profile, op, request)
        if op == "update_database":
            body = _database_body(request)
            look = self._database(journal, profile, op, request.get("collection"))
            return self._write_database(journal, look, body, None,
                                        dry_run=bool(request.get("dry_run")),
                                        says_revertible=True)
        if op in ("trash_database", "restore_database"):
            look = self._database(journal, profile, op, request.get("collection"))
            return self._write_database(journal, look, {"in_trash": op == "trash_database"}, None,
                                        dry_run=bool(request.get("dry_run")))
        if op == "list_views":
            return self._list_views(journal, profile, request)
        if op == "create_view":
            return self._create_view(journal, profile, request)
        if op in ("update_view", "delete_view"):
            look = self._view(journal, profile, op, request.get("view_id"))
            if op == "delete_view":
                return self._delete_view(journal, look, dry_run=bool(request.get("dry_run")))
            return self._write_view(journal, look, _view_body(request), None,
                                    dry_run=bool(request.get("dry_run")))
        raise Refused("invalid_value", f"no admin operation {op!r}")

    # -- the schema ---------------------------------------------------------

    def _update_schema(self, journal: Journal, profile: Profile, op: str,
                       request: dict) -> dict:
        source = self._collection(journal, profile, op, request.get("collection"))
        changes = request.get("changes")
        if not isinstance(changes, list) or not changes or not all(
            isinstance(c, dict) for c in changes
        ):
            raise Refused("invalid_value", "changes must be a list of {op: ..., ...}")
        destructive = op == "update_schema_destructive"
        for change in changes:
            if not isinstance(change.get("op"), str):
                raise _no_change(change.get("op"), destructive=destructive)
        expected = request.get("expected_schema_hash")
        if not isinstance(expected, str) or not expected:
            raise Refused(
                "invalid_value",
                "expected_schema_hash is required: the schema_hash describe gives",
            )
        # What the API cannot do is refused before Notion is asked, where the
        # schema Trove holds is the one the caller saw; else by the plan below,
        # on the schema read.
        held = write.stored_schema(self._conn, source).get("properties") or {}
        if schema_hash(held) == expected:
            for change in changes:
                check_change(change, held)
                _check_new_key(change, held)
        def planner(live: dict) -> _Plan:
            plan = _plan(changes, live, destructive=destructive)
            self._other_sides(profile, op, plan.body.get("properties") or {}, live, source)
            lost = self._lost_files(source, plan.losing)
            if lost and not destructive:
                raise Refused("invalid_value", _loses_hosted(lost))
            if plan.refusal is not None:
                raise plan.refusal
            if destructive:
                plan.before["lost_files"] = lost
            return plan

        return self._write_schema(journal, source, expected, planner,
                                  dry_run=bool(request.get("dry_run")),
                                  destructive=destructive)

    def _lost_files(self, source: Source, losing: list[tuple[str, dict]]
                    ) -> dict[str, list[dict]]:
        """The files Notion hosts in the files properties `losing`, read live: the
        sync's database may not hold them yet."""
        lost: dict[str, list[dict]] = {}
        for name, prop in losing:
            flt = {"property": prop["id"], "files": {"is_not_empty": True}}

            def holding(ds_id: str, flt: dict = flt) -> list[dict]:
                return [page for _, page in self._client.iter_query(ds_id, flt)]

            pages = _read(holding, source.data_source_id)
            held = []
            for page in pages:
                raw = next((v for v in (page.get("properties") or {}).values()
                            if v.get("id") == prop["id"]), None)
                names = hosted_names(raw)
                if names:
                    held.append({"page_id": page["id"], "files": names})
            if held:
                lost[name] = held
        return lost

    def _write_schema(
        self, journal: Journal, source: Source, expected: str,
        planner: Callable[[dict], _Plan], *, dry_run: bool, destructive: bool = False,
    ) -> dict:
        """GET, the hash, the plan, PATCH, the write-through of a change of a
        data source's schema. The PATCH holds the complete list of a select's
        options: the hash is looked at again before each repeat, and before the first
        request once the client paused, and what was before the write is taken again
        with it: the title, the icon and the files a change loses are in no hash."""
        ds_id = source.data_source_id
        since = self._client.pauses()

        def look() -> dict:
            live = _read(self._client.get_data_source, ds_id)
            held = live.get("properties") or {}
            if schema_hash(held) != expected:
                stored = write.stored_schema(self._conn, source).get("properties") or {}
                raise Refused("version_conflict", _schema_conflict(stored, held))
            return live

        def planned() -> _Plan:
            plan = planner(look())
            journal.update(before_json=canonical_json(plan.before), version_before=expected)
            return plan

        def look_again() -> None:
            plan.before = planned().before

        journal.open("pending")
        plan = planned()
        if dry_run:
            notion_request = {"method": "PATCH", "path": f"/v1/data_sources/{ds_id}",
                              "body": plan.body}
            return journal.dry_run(schema_hash=expected, notion_request=notion_request,
                                   **_lost_shown(plan))

        def untouched(seen: dict) -> bool:
            # The whole schema: an added property renamed since is not there by name.
            return schema_hash(seen.get("properties") or {}) == expected and all(
                _page_level(seen, key) == plan.before[key]
                for key in ("title", "icon") if key in plan.before)

        check = _Check(lambda: _read(self._client.get_data_source, ds_id),
                       lambda seen: all(holds(seen) for holds in plan.checks), untouched)
        sent = _send(self._client, lambda: self._client.patch_data_source(ds_id, plan.body),
                     look_again, since, check, "the data source")
        with journal.failed_once_sent():
            fresh = passes.schema_read_again(self._conn, self._client, source)
            result = write.stored_schema(self._conn, source) if fresh else sent.target
            after_props = result.get("properties") or {}
            unsure = _not_as_left(sent, after_props)
            after_hash = schema_hash(after_props) if unsure is None else None
            after = _record(plan, sent.target)
            answer = {
                "ok": True, "write_id": journal.id, "collection": source.name,
                "schema": after_props, "schema_hash": after_hash, "version": after_hash,
                "diff": _schema_diff(plan.before, after),
                "collection_diff": _collection_diff(plan.before, after), "db_fresh": fresh,
                **_lost_shown(plan),
            }
            if unsure is not None:
                answer["warning"] = (
                    f"the change landed, but {unsure}; read describe before changing the "
                    "schema again"
                    + ("" if destructive else ". revert does not undo this change"))
            journal.end("done", after_json=canonical_json(after),
                        version_after=after_hash or VERSION_UNKNOWN)
            return answer

    # -- revert -------------------------------------------------------------

    def revert(self, journal: Journal, profile: Profile, row: sqlite3.Row, done: str,
               *, dry_run: bool) -> dict:
        """The reverse of a done admin write, by its row."""
        if done == "update_schema_destructive":
            removed = _removed_options(row)
            if removed:
                raise Refused(
                    "invalid_value",
                    f"write {row['id']} removed options: {removed}. An option comes back "
                    "by add_options under its name and colour; the values the pages held "
                    "do not come back by the API",
                )
            hosted = _lost_named((json.loads(row["before_json"] or "null") or {})
                                 .get("lost_files") or {})
            raise Refused(
                "invalid_value",
                f"write {row['id']} deleted a property or changed its type: its values are "
                "gone from Notion, and only Notion can bring them back — restore the "
                "property by hand there (page history), then write the schema as it was"
                + (f"; the files Notion hosted are attached again by hand: {hosted}"
                   if hosted else ""),
            )
        reverse = REVERSE.get(done)
        if done == "delete_view":
            raise Refused(
                "invalid_value",
                f"write {row['id']} deleted a view: it is not brought back — make it again "
                "with create_view from what the row holds from before it (`before`)",
            )
        if reverse is None:
            raise Refused("invalid_value", f"write {row['id']} ({row['op']}) has no revert")
        dry = dry_run
        if reverse == "delete_view":
            # Before the look: it opens the row, which takes `reverts` then.
            journal.reverts = row["id"]
            look = self._view(journal, profile, reverse, row["target_id"])
            return self._delete_view(journal, look, dry_run=dry)
        before = json.loads(row["before_json"] or "null")
        after = json.loads(row["after_json"] or "null")
        if not isinstance(before, dict) or not isinstance(after, dict):
            raise Refused("invalid_value", f"write {row['id']} holds no state to put back")
        if reverse in ("trash_database", "restore_database"):
            journal.reverts = row["id"]
            look = self._database_named(journal, profile, reverse, row)
            return self._write_database(journal, look,
                                        {"in_trash": reverse == "trash_database"}, None,
                                        dry_run=dry)
        if reverse == "update_view":
            journal.reverts = row["id"]
            look = self._view(journal, profile, reverse, row["target_id"])
            return self._write_view(journal, look, before, after, dry_run=dry)
        if reverse == "update_database":
            _no_hosted(row["id"], before)
            _no_database_icon_removed(row["id"], before)
            journal.reverts = row["id"]
            look = self._database_named(journal, profile, reverse, row)
            body = {key: _database_back(key, value) for key, value in before.items()}
            return self._write_database(journal, look, body, after, dry_run=dry)
        _no_hosted(row["id"], before)
        source = self._collection(journal, profile, reverse, row["collection"])
        for change in after.get("changes") or []:
            if change["op"] == "add_property":
                raise Refused(
                    "invalid_value",
                    f"write {row['id']} added property {change.get('name')!r}: a revert does "
                    "not delete it — deleting a property is update_schema_destructive, "
                    "which a person confirms",
                )
            if change["op"] == "add_options":
                raise Refused(
                    "invalid_value",
                    f"write {row['id']} added options: a revert does not remove them — "
                    "remove an option by hand in Notion",
                )
        if row["version_after"] == VERSION_UNKNOWN:
            raise Refused(
                "version_conflict",
                f"the row of write {row['id']} holds no version of the schema it left: its "
                "answer was lost, or the schema read after it was not the one it left, and "
                "a revert could erase an edit someone made then. Read describe, and write "
                "back by update_schema what should be as it was (the row's before_json)",
            )
        journal.reverts = row["id"]

        def back(live: dict) -> _Plan:
            plan = _plan_back(after, before, live)
            self._other_sides(profile, reverse, plan.body.get("properties") or {}, live, source)
            return plan

        return self._write_schema(
            journal, source, row["version_after"], back,
            dry_run=dry_run,
        )

    # -- the database -------------------------------------------------------

    def create_database(self, journal: Journal, profile: Profile, request: dict,
                        parent_of: Callable[[Any], str]) -> dict:
        """A database under a page, with its first data source of the schema given
        as the API takes it, by one POST; its collection taken into Trove at
        once under the name discovery would give it.
        `parent_of` checks the parent page and the profile's area over it, before the
        POST, again once the client paused since, and before it is sent again after a
        429. No idempotency: a lost answer is not looked for."""
        parent, title = request.get("parent"), request.get("title")
        properties = request.get("properties")
        if not isinstance(parent, dict) or set(parent) != {"page_id"}:
            raise Refused(
                "invalid_value",
                'parent must be {"page_id": "<id>"}: a database is made under a page',
            )
        if not isinstance(title, str) or not title.strip():
            raise Refused("invalid_value",
                          "title must be the database's name: its collection is named after it")
        if not isinstance(properties, dict) or not all(
            isinstance(name, str) and isinstance(config, dict)
            for name, config in properties.items()
        ):
            raise Refused(
                "invalid_value",
                "properties must be an object {name: property configuration}, in the "
                "form of the Notion API, as update_schema's config",
            )
        for name, config in properties.items():
            check_new_status(name, config.get("status"))
        self._other_sides(profile, "create_database", properties, None, None)
        journal.note(target_kind="database", target_id=None)
        since = self._client.pauses()
        parent_id = parent_of(parent["page_id"])
        body = {
            "parent": {"type": "page_id", "page_id": parent_id},
            "title": rich_text("title", title),
            "initial_data_source": {"properties": properties},
        }
        journal.open("pending", before_json=canonical_json({}))
        if request.get("dry_run"):
            return journal.dry_run(
                notion_request={"method": "POST", "path": "/v1/databases", "body": body})
        made = _send(self._client, lambda: self._client.create_database(body),
                     lambda: parent_of(parent_id), since, None, f"page {parent_id}").target
        with journal.failed_once_sent():
            db_id = made["id"]
            journal.update(target_id=db_id)
            if not made.get("data_sources"):  # a partial answer
                made = _read(self._client.get_database, db_id)
            ds_id = made["data_sources"][0]["id"]
            name = discover.adopt(self._conn, self._settings, ds_id, title)
            fresh = passes.schema_read_again(self._conn, self._client,
                                             Source(name=name, data_source_id=ds_id))
            answer = {
                "ok": True, "write_id": journal.id, "collection": name,
                "data_source_id": ds_id, "database": _database_shown(made),
                "db_fresh": fresh,
            }
            journal.end("done", collection=name, after_json=canonical_json(
                {"in_trash": False, "data_source_id": ds_id}))
            return answer

    def _database(self, journal: Journal, profile: Profile, op: str, name: Any) -> _Look:
        """The look at the database that holds the collection, its first one taken."""
        source = self._collection(journal, profile, op, name)
        journal.open("pending")
        since = self._client.pauses()
        db_id = self._database_id(source)
        journal.note(target_kind="database", target_id=db_id)
        journal.update(target_kind="database", target_id=db_id)

        def again() -> dict:
            self._database_id(source, db_id)
            return self._database_held(profile, op, db_id)

        return _Look(self._database_held(profile, op, db_id), again, since)

    def _database_named(self, journal: Journal, profile: Profile, op: str,
                        row: sqlite3.Row) -> _Look:
        """The look at the database a write's row names by its id, for its revert: the
        collection it was written under may go by another name since, so the name is
        not looked at. The level of `op` is the one on its data sources as read now."""
        db_id = row["target_id"]
        if row["target_kind"] != "database" or not is_id(db_id):
            raise Refused("invalid_value",
                          f"write {row['id']} names no database by its id to put back")
        journal.note(target_kind="database", target_id=db_id)
        journal.open("pending")
        since = self._client.pauses()

        def held() -> tuple[dict, str]:
            database = self._database_held(profile, op, db_id)
            return database, self._database_collection(row, database)

        database, name = held()
        journal.note(collection=name)
        journal.update(collection=name)

        def again() -> dict:
            """Read again by the same id after a wait: the level on what it holds now,
            and the collection the row is journaled under still among it."""
            seen, now = held()
            if now != name:
                raise Refused(
                    "version_conflict",
                    f"database {db_id} was changed since: it now holds {now!r}, "
                    f"not {name!r}",
                )
            return seen

        return _Look(database, again, since)

    def _database_collection(self, row: sqlite3.Row, database: dict) -> str:
        """The collection a revert of the database is journaled under, among those it
        holds now (`_database_held` found them all synced): the one the reverted row
        names, where it is one of them, else the only one. None, or several none of
        which is the row's, are refused: the database is not taken for another."""
        synced = {bare(s.data_source_id): s for s in sources.known(self._conn, self._settings)}
        names = [synced[bare(ds.get("id") or "")].name
                 for ds in database.get("data_sources") or []
                 if bare(ds.get("id") or "") in synced]
        if row["collection"] in names:
            return str(row["collection"])
        if len(names) == 1:
            return names[0]
        if not names:
            raise Refused(
                "version_conflict",
                f"database {database.get('id')}, which write {row['id']} wrote, holds no "
                "data source now: nothing to revert under; look at it in Notion",
            )
        raise Refused(
            "invalid_value",
            f"database {database.get('id')}, which write {row['id']} wrote under "
            f"{row['collection']!r}, now holds {', '.join(sorted(names))} and not that "
            "collection: write the database by hand as it should be",
        )

    def _database_held(self, profile: Profile, op: str, db_id: str) -> dict:
        """The database read now; the level of `op` on every data source in it, for a
        write to the database is a write to all of them."""
        database = _read(self._client.get_database, db_id)
        synced = {bare(s.data_source_id): s for s in sources.known(self._conn, self._settings)}
        for held in database.get("data_sources") or []:
            other = synced.get(bare(held.get("id") or ""))
            if other is None:
                raise Refused(
                    "forbidden",
                    f"database {db_id} holds data source {held.get('id')}, which Trove does "
                    "not sync: a write to the database is a write to it too",
                )
            allow(profile, OP_LEVEL[op], other.name)
        return database

    def _database_id(self, source: Source, was: str | None = None) -> str:
        """The id of the database that holds the collection, read now;
        `version_conflict` where it is not the one found before (`was`)."""
        ds = _read(self._client.get_data_source, source.data_source_id)
        parent = ds.get("parent") or {}
        if parent.get("type") != "database_id" or not parent.get("database_id"):
            raise Refused(
                "invalid_value",
                f"collection {source.name!r} is not in a database (its parent is "
                f"{parent.get('type')!r}): there is no database to write",
            )
        if was is not None and bare(parent["database_id"]) != bare(was):
            raise Refused(
                "version_conflict",
                f"collection {source.name!r} was moved since: it is now in database "
                f"{parent['database_id']}, not in {was}",
            )
        return parent["database_id"]

    def _write_database(self, journal: Journal, look: _Look, body: dict,
                        expect: dict | None, *, dry_run: bool,
                        says_revertible: bool = False) -> dict:
        """PATCH the database; with `expect` (a revert), only while it still holds
        what the write being reverted left. `says_revertible`: the answer says
        whether a revert can put back the icon and the cover the write sets — an
        update_database's; a trash, a restore and a revert are writes whose answer
        does not say it."""
        def unchanged(database: dict) -> None:
            _unchanged_flat("database", expect, database)

        def revertible() -> dict[str, bool]:
            return {"revertible": _database_revertible(before.held)} if says_revertible else {}

        db_id = look.first["id"]
        before = _Before(journal, look,
                         lambda database: {key: strip_file(database.get(key)) for key in body},
                         unchanged)
        if dry_run:
            return journal.dry_run(
                notion_request={"method": "PATCH", "path": f"/v1/databases/{db_id}", "body": body},
                **revertible())

        check = _Check(lambda: _read(self._client.get_database, db_id), lambda seen: all(
            _database_holds(k, seen.get(k), v) for k, v in body.items()
        ), before.untouched)
        patched = _send(self._client, lambda: self._client.patch_database(db_id, body),
                        before.again, look.since, check, "the database").target
        with journal.failed_once_sent():
            after = {key: strip_file(patched.get(key)) for key in body}
            answer = {
                "ok": True, "write_id": journal.id, "database": _database_shown(patched),
                "diff": _flat_diff(body, before.held, after), **revertible(),
            }
            journal.end("done", after_json=canonical_json(after))
            return answer

    # -- views ----------------------------------------------------------------

    def _list_views(self, journal: Journal, profile: Profile, request: dict) -> dict:
        """Every view of the collection, linked ones elsewhere too: a read, which the
        journal does not keep, refused or failed either (`READ_ONLY`)."""
        source = self._collection(journal, profile, "list_views", request.get("collection"))
        ids = _read(self._client.list_views, source.data_source_id)
        views = [_view_shown(_read(self._client.get_view, view_id)) for view_id in ids]
        return {"ok": True, "collection": source.name, "views": views}

    def _create_view(self, journal: Journal, profile: Profile, request: dict) -> dict:
        source = self._collection(journal, profile, "create_view", request.get("collection"))
        journal.note(target_kind="view", target_id=None)
        name, kind = request.get("name"), request.get("type")
        if not isinstance(name, str) or not name.strip():
            raise Refused("invalid_value", "create_view takes the name of the view")
        if kind == "dashboard":
            raise Refused(
                "invalid_value",
                "a dashboard holds views of many collections: it is not a view of one",
            )
        if kind not in VIEW_TYPES:
            raise Refused("invalid_value", f"type must be one of {', '.join(VIEW_TYPES)}")
        fields = _view_body({k: v for k, v in request.items() if k in _VIEW_FIELDS},
                            empty_ok=True)
        position = request.get("position")
        if position is not None and not isinstance(position, dict):
            raise Refused("invalid_value", "position must be {type: start|end|after_view}")
        journal.open("pending")
        since = self._client.pauses()
        db_id = self._database_id(source)
        body: dict[str, Any] = {"data_source_id": source.data_source_id, "database_id": db_id,
                                **fields, "type": kind}
        if position is not None:
            follows = position.get("view_id")
            body["position"] = position if not isinstance(follows, str) else {
                **position, "view_id": hyphenated(follows)}
        if request.get("dry_run"):
            return journal.dry_run(
                notion_request={"method": "POST", "path": "/v1/views", "body": body})
        made = _send(self._client, lambda: self._client.create_view(body),
                     lambda: self._database_id(source, db_id), since, None,
                     "the views; see list_views for whether the view was made").target
        with journal.failed_once_sent():
            answer = {"ok": True, "write_id": journal.id, "view": _view_shown(made)}
            journal.end("done", target_id=made["id"], after_json=canonical_json(made))
            return answer

    def _view(self, journal: Journal, profile: Profile, op: str, view_id: Any) -> _Look:
        """The look at the view, its first one taken: the level of `op` on the
        collection it shows, and then that it is the one it showed before."""
        if not is_id(view_id):
            raise Refused("invalid_value", "view_id must be the id of a view, as list_views "
                          "gives it")
        view_id = hyphenated(view_id)
        journal.note(target_kind="view", target_id=view_id)
        journal.open("pending")
        since = self._client.pauses()
        view, source = self._view_shows(view_id)
        journal.note(collection=source.name)
        journal.update(collection=source.name)
        allow(profile, OP_LEVEL[op], source.name)

        def again() -> dict:
            seen, now = self._view_shows(view_id)
            allow(profile, OP_LEVEL[op], now.name)
            if now.name != source.name:
                raise Refused("version_conflict", f"view {view_id} was changed since: it now "
                              f"shows {now.name!r}, not {source.name!r}")
            return seen

        return _Look(view, again, since)

    def _view_shows(self, view_id: str) -> tuple[dict, Source]:
        """The view read now and the collection it shows, one Trove syncs."""
        view = _read(self._client.get_view, view_id)
        ds_id = view.get("data_source_id")
        if not isinstance(ds_id, str):
            raise Refused(
                "invalid_value",
                f"view {view_id} is a dashboard: it is not a view of one collection",
            )
        source = sources.of_data_source(self._conn, self._settings, ds_id)
        if source is None:
            raise Refused(
                "unknown_collection",
                f"view {view_id} shows data source {ds_id}, which Trove does not sync",
            )
        return view, source

    def _write_view(self, journal: Journal, look: _Look, body: dict, expect: dict | None,
                    *, dry_run: bool) -> dict:
        """PATCH a view; with `expect` (a revert), only while it still holds
        what the write being reverted left."""
        def unchanged(view: dict) -> None:
            _unchanged("view", expect, lambda key, value: view.get(key) == value)

        view_id = look.first["id"]
        before = _Before(journal, look, lambda view: {key: view.get(key) for key in body},
                         unchanged)
        if dry_run:
            return journal.dry_run(
                notion_request={"method": "PATCH", "path": f"/v1/views/{view_id}", "body": body})

        check = _Check(lambda: _read(self._client.get_view, view_id),
                       lambda seen: all(seen.get(k) == v for k, v in body.items()),
                       before.untouched)
        patched = _send(self._client, lambda: self._client.patch_view(view_id, body),
                        before.again, look.since, check, "the view").target
        with journal.failed_once_sent():
            after = {key: patched.get(key) for key in body}
            answer = {"ok": True, "write_id": journal.id, "view": _view_shown(patched),
                      "diff": {key: [before.held[key], after[key]] for key in body}}
            journal.end("done", after_json=canonical_json(after))
            return answer

    def _delete_view(self, journal: Journal, look: _Look, *, dry_run: bool) -> dict:
        """DELETE a view; the row keeps the whole view from before it."""
        view_id = look.first["id"]
        before = _Before(journal, look, lambda view: view)
        if dry_run:
            return journal.dry_run(
                notion_request={"method": "DELETE", "path": f"/v1/views/{view_id}"})

        def read() -> dict:
            try:
                return self._client.get_view(view_id)
            except NotionHTTPError as exc:
                if exc.status == 404:
                    return {}
                raise failure(exc) from None
            except (NotionUnavailable, RateLimited, Stopped) as exc:
                raise failure(exc) from None

        # A view still there was not deleted, whoever edited it since.
        check = _Check(read, lambda seen: not seen, lambda _seen: True)
        _send(self._client, lambda: self._client.delete_view(view_id), before.again, look.since,
              check, "the view")
        journal.end("done")
        return {"ok": True, "write_id": journal.id, "deleted": _view_shown(before.held)}

    # -- common -------------------------------------------------------------

    def _collection(self, journal: Journal, profile: Profile, op: str, name: Any) -> Source:
        """The synced collection a request names, the level of `op` on it checked."""
        if not isinstance(name, str) or not name:
            raise Refused("invalid_value", "collection must be the name of a collection")
        source = sources.named(self._conn, self._settings, name)
        if source is None:
            raise Refused("unknown_collection", f"collection {name!r} is not synced")
        if sources.is_pages(source):
            raise Refused("unsupported_type", sources.NO_SCHEMA)
        journal.note(collection=name, target_kind="data_source",
                     target_id=source.data_source_id)
        allow(profile, OP_LEVEL[op], name)
        return source

    def _other_sides(self, profile: Profile, op: str, props: Mapping[str, Any],
                     live: Mapping[str, Any] | None, own: Source | None) -> None:
        """The level of `op` on each collection whose schema a two-way relation in
        `props` changes (`_two_way_targets`), `own` aside; one that is no synced collection is
        refused."""
        for target in sorted(_two_way_targets(props, live)):
            if own is not None and bare(target) == bare(own.data_source_id):
                continue
            other = sources.of_data_source(self._conn, self._settings, target)
            if other is None:
                raise Refused(
                    "forbidden",
                    f"a two-way relation changes the schema of its other side, data source "
                    f"{target}, which is not a collection Trove syncs: a one-way relation "
                    "(single_property) changes no other schema",
                )
            try:
                allow(profile, OP_LEVEL[op], other.name)
            except Refused as exc:
                raise Refused(
                    exc.code,
                    f"a two-way relation changes the schema of its other side, collection "
                    f"{other.name!r}: {exc.message}",
                ) from None


# -- planning a change of the schema -------------------------------------------


def _no_change(op: object, *, destructive: bool) -> Refused:
    known = ", ".join(_DESTRUCTIVE if destructive else _SAFE)
    return Refused("invalid_value", f"no change {op!r}; this tool makes: {known}")


def _plan(changes: list[dict], live: dict, *, destructive: bool) -> _Plan:
    """The PATCH of `changes` on the data source as read now (`live`)."""
    props: dict[str, dict] = live.get("properties") or {}
    names = set(props)
    touched: set[str] = set()
    plan = _Plan()
    for change in changes:
        op = change.get("op")
        check_change(change, props)
        # A change that takes a property's values: update_schema checks it as the
        # destructive one it is, and refuses it only after all are found sound.
        takes_values = op in ("delete_property", "change_type")
        if op in _DESTRUCTIVE and not destructive and op != "set_config":
            loses = _LOSES_OPTIONS if op == "remove_options" else _LOSES
            refusal = Refused("invalid_value", f"{op} {loses}")
            if not takes_values:
                raise refusal
            plan.refusal = plan.refusal or refusal
        if op in _SAFE and destructive and op != "set_config":
            raise Refused(
                "invalid_value",
                f"{op} loses nothing: it is a change of update_schema, not of "
                "update_schema_destructive",
            )
        kinds = _DESTRUCTIVE if destructive or takes_values else _SAFE
        if op not in kinds:
            raise _no_change(op, destructive=destructive)
        only(op, set(change) - {"op"}, kinds[op])
        if op in ("set_title", "set_icon"):
            if op in touched:
                raise Refused("invalid_value", f"{op} is given twice")
            touched.add(op)
            _plan_page_level(plan, op, change, live)
            continue
        if op == "add_property":
            _check_new_key(change, props)
            _plan_add(plan, change, names)
            continue
        name, prop = _resolve(props, change.get("property"))
        if prop["id"] in touched:
            raise Refused("invalid_value", f"{name} is changed twice in one call")
        touched.add(prop["id"])
        plan.before["properties"][prop["id"]] = prop
        plan.changes.append({"op": op, "property": prop["id"]})
        if takes_values and prop.get("type") == "files":
            plan.losing.append((name, prop))
        if op == "rename_property":
            _plan_rename(plan, name, prop, change, names)
        elif op == "set_config":
            _plan_config(plan, name, prop, change.get("config"), destructive=destructive)
        elif op == "add_options":
            _plan_options(plan, name, prop, change.get("options"))
        elif op == "update_options":
            _plan_update_options(plan, name, prop, change.get("options"))
        elif op == "remove_options":
            _plan_remove_options(plan, name, prop, change.get("options"))
        elif op == "delete_property":
            plan.props()[prop["id"]] = None
            plan.checks.append(_gone(prop["id"]))
        else:  # change_type
            _plan_type(plan, name, prop, change)
    return plan


def _resolve(props: Mapping[str, dict], key: Any) -> tuple[str, dict]:
    if not isinstance(key, str) or not key:
        raise Refused("invalid_value", "property must be a property name or id")
    found = named_by(props, key)
    if found is None:
        raise Refused("unknown_property", f"no property {key!r} in the schema")
    name, prop = found
    return name, with_name(name, prop)


def _by_id(source: Mapping[str, Any], pid: str) -> dict | None:
    for name, prop in (source.get("properties") or {}).items():
        if prop.get("id") == pid:
            return with_name(name, prop)
    return None


# The checks of a plan on the schema as read after its PATCH, each bound to its
# own values when made: a lambda made in a loop would see the loop's last.
def _titled(sent: list[dict]) -> Callable[[dict], bool]:
    return lambda s: same_text(sent, s.get("title") or [])


def _with_icon(icon: Any) -> Callable[[dict], bool]:
    return lambda s: s.get("icon") == icon


def _gone(pid: str) -> Callable[[dict], bool]:
    return lambda s: _by_id(s, pid) is None


def _named(pid: str, name: Any) -> Callable[[dict], bool]:
    return lambda s: (_by_id(s, pid) or {}).get("name") == name


def _configured(pid: str, kind: str, config: Any) -> Callable[[dict], bool]:
    return lambda s: ((_by_id(s, pid) or {}).get(kind) or {}) == config


# The id Notion gives the title property of every data source. ASSUMPTION: Notion
# matches it exactly, so another case of it (`Title`) is a name like any other and
# is not refused; not checked against Notion.
_TITLE_ID = "title"


def _check_new_key(change: Mapping[str, Any], props: Mapping[str, dict]) -> None:
    """Refused where an add_property names its property by a key Notion reads as
    the id of one the schema holds: the PATCH would change that one instead. The
    title property's id is `title`, whatever its name."""
    name = change.get("name")
    if change.get("op") != "add_property" or not isinstance(name, str):
        return
    held = next((n for n, p in props.items() if p.get("id") == name), None)
    if held is None and name != _TITLE_ID:
        return
    meant = "the title property" if name == _TITLE_ID else repr(held)
    raise Refused(
        "invalid_value",
        f"add_property {name!r}: Notion reads {name!r} as the id of {meant} and would "
        "change that one; give the new property another name",
    )


def _plan_add(plan: _Plan, change: dict, names: set[str]) -> None:
    name, kind, config = change.get("name"), change.get("type"), change.get("config")
    if not isinstance(name, str) or not name.strip():
        raise Refused("invalid_value", "add_property takes a name")
    if not isinstance(kind, str) or not kind:
        raise Refused("invalid_value", f"add_property {name!r} takes a type")
    if config is not None and not isinstance(config, dict):
        raise Refused("invalid_value", f"config of {name!r} must be an object")
    if kind in _NOT_MADE:
        raise Refused(
            "invalid_value",
            f"a {kind} property is not made through the API",
        )
    if name in names:
        raise Refused(
            "invalid_value",
            f"{name!r} is already a property: changing its type is change_type in "
            "update_schema_destructive",
        )
    names.add(name)
    plan.props()[name] = {kind: config or {}}
    plan.changes.append({"op": "add_property", "name": name})
    plan.checks.append(
        lambda s: (s.get("properties") or {}).get(name, {}).get("type") == kind
    )


def _plan_rename(plan: _Plan, name: str, prop: dict, change: dict, names: set[str]) -> None:
    new = change.get("name")
    if not isinstance(new, str) or not new.strip():
        raise Refused("invalid_value", f"rename_property of {name} takes the new name")
    if new in names and new != name:
        raise Refused("invalid_value", f"{new!r} is already a property")
    names.discard(name)
    names.add(new)
    plan.props()[prop["id"]] = {"name": new}
    plan.checks.append(_named(prop["id"], new))


def _plan_config(plan: _Plan, name: str, prop: dict, config: Any, *,
                 destructive: bool) -> None:
    kind = prop["type"]
    if not isinstance(config, dict):
        raise Refused("invalid_value", f"config of {name} must be an object")
    if kind in OPTION_KINDS and "options" in config:
        raise Refused(
            "invalid_value",
            f"options of {name} are added by add_options: a list of options written "
            "here removes every option it leaves out",
        )
    if kind == "relation" and (unknown := sorted(set(config) - set(_RELATION_KEYS))):
        raise Refused(
            "invalid_value",
            f"config of relation {name} takes {', '.join(_RELATION_KEYS)}, not "
            f"{', '.join(unknown)}: a relation is pointed by data_source_id",
        )
    held = prop.get("relation") or {}
    elsewhere = kind == "relation" and (
        ("data_source_id" in config and config["data_source_id"] != held.get("data_source_id"))
        or any(mode != held.get("type") for mode in _relation_modes(config))
    )
    if elsewhere and not destructive:
        raise Refused(
            "invalid_value",
            f"{name} is a relation: pointing it elsewhere, or a two-way relation into "
            f"one way, loses its values or its other side: it is set_config of "
            "update_schema_destructive, which a person confirms",
        )
    if destructive and not elsewhere:
        raise Refused(
            "invalid_value",
            f"set_config of {name} loses nothing: it is a change of update_schema, not of "
            "update_schema_destructive (which takes only a relation pointed elsewhere)",
        )
    plan.props()[prop["id"]] = {kind: config}
    plan.checks.append(lambda s: all(
        ((_by_id(s, prop["id"]) or {}).get(kind) or {}).get(k) == v for k, v in config.items()
    ))


def two_way(config: Mapping[str, Any]) -> bool:
    """A relation is two-way unless its config says one-way."""
    modes = _relation_modes(config)
    return not (modes & {"single_property"} and not modes & {"dual_property"})


def _two_way_targets(props: Mapping[str, Any], live: Mapping[str, Any] | None) -> set[str]:
    """The data sources whose schema the PATCH of a schema's `props` changes through
    two-way relations, where Notion keeps the property of their other side: the
    target of each two-way relation it asks for, and the target a two-way relation
    of `live` (the schema read) leaves — pointed elsewhere, made one-way, deleted or
    made another type. A relation that names no target points where the property in
    `live` points now."""
    targets: set[str] = set()
    for key, value in props.items():
        held = ((_by_id(live, key) or {}) if live is not None else {}).get("relation")
        was = held.get("data_source_id") if isinstance(held, dict) and two_way(held) else None
        config = value.get("relation") if isinstance(value, dict) else None
        if isinstance(config, dict):
            target = config.get("data_source_id")
            if target is None and isinstance(held, dict):
                target = held.get("data_source_id")
            both_ways = two_way(config)
            if both_ways and isinstance(target, str):
                targets.add(target)
            if isinstance(was, str) and not (
                both_ways and isinstance(target, str) and bare(target) == bare(was)
            ):
                targets.add(was)
        elif isinstance(was, str) and (value is None or set(value) - {"name"}):
            # Deleted, or made another type; a rename keeps its other side.
            targets.add(was)
    return targets


def _relation_modes(config: Mapping[str, Any]) -> set[Any]:
    """The modes a relation config asks for: its `type`, and the shape it
    gives — single_property or dual_property, for `type` is not required."""
    modes = {key for key in ("single_property", "dual_property") if key in config}
    if "type" in config:
        modes.add(config["type"])
    return modes


def _option_kind(name: str, prop: dict) -> str:
    kind = prop["type"]
    if kind not in OPTION_KINDS:
        raise Refused(
            "invalid_value",
            f"{name} is {kind}: options are of select, multi_select and status",
        )
    return kind


def _held_option(name: str, held: list[dict], ref: Any) -> dict:
    """The option of `held` that `ref` names: its id, or its name as Notion
    matches it."""
    for option in held:
        if ref == option["id"] or (
            isinstance(ref, str) and option_key(ref) == option_key(option["name"])
        ):
            return option
    known = ", ".join(o["name"] for o in held)
    raise Refused("unknown_option", f"{name} has no option {ref!r}; known: {known or 'none'}")


def _group_of(config: Mapping[str, Any], option_id: str) -> str | None:
    """The name of the group of a status that holds the option."""
    return next((g.get("name") for g in config.get("groups") or []
                 if option_id in (g.get("option_ids") or [])), None)


def _shown_option(config: Mapping[str, Any], option_id: str) -> dict | None:
    """The option as read, by id, with `group` the name of its group (a status)."""
    for option in config.get("options") or []:
        if option.get("id") == option_id:
            shown = {k: option.get(k) for k in ("color", "description")}
            if "groups" in config:
                shown["group"] = _group_of(config, option_id)
            return shown
    return None


def _same_option(asked: Mapping[str, Any], shown: Mapping[str, Any] | None) -> bool:
    """Whether an option as read holds the colour, description and group asked."""
    if shown is None:
        return False
    for key, value in asked.items():
        now = shown.get(key)
        if key == "group":  # a group is matched by name, as an option is
            if not isinstance(now, str) or option_key(now) != option_key(value):
                return False
        elif now != value:
            return False
    return True


def _plan_update_options(plan: _Plan, name: str, prop: dict, options: Any) -> None:
    """The colour, description and group of options the property holds: the
    complete list, the others by id. A name is how an option is found, not
    changed — a rename is api_unsupported."""
    kind = _option_kind(name, prop)
    changed = {"color", "description"} | ({"group"} if kind == "status" else set())
    if not isinstance(options, list) or not options or not all(
        isinstance(o, dict) and ("id" in o or "name" in o) and set(o) - {"id", "name"}
        and set(o) <= changed | {"id", "name"}
        for o in options
    ):
        raise Refused(
            "invalid_value",
            f"options of {name} must be a list of {{id or name, "
            f"{', '.join(sorted(changed))}}}: an option found by its id or name, and "
            "at least one of the rest",
        )
    held = (prop.get(kind) or {}).get("options") or []
    asked: dict[str, dict] = {}
    for option in options:
        found = _held_option(name, held, option.get("id", option.get("name")))
        if found["id"] in asked:
            raise Refused("invalid_value", f"option {found['name']!r} of {name} is given twice")
        asked[found["id"]] = {k: v for k, v in option.items() if k in changed}
    _write_options(plan, prop["id"], kind, held, asked)
    plan.changes[-1]["options"] = list(asked)


def _write_options(plan: _Plan, pid: str, kind: str, held: list[dict],
                   changes: Mapping[str, Mapping[str, Any]]) -> None:
    """The complete list of the options `held`, those of `changes` (by id) with
    what it gives, and the check that each of them reads so."""
    plan.props()[pid] = {kind: {"options": [
        {"id": o["id"], **changes.get(o["id"], {})} for o in held
    ]}}
    plan.checks.append(lambda s: all(
        _same_option(a, _shown_option((_by_id(s, pid) or {}).get(kind) or {}, i))
        for i, a in changes.items()
    ))


def _plan_remove_options(plan: _Plan, name: str, prop: dict, options: Any) -> None:
    """Options taken away: the complete list without them. Notion takes an
    option left out of the list as removed."""
    kind = _option_kind(name, prop)
    if not isinstance(options, list) or not options or not all(
        isinstance(o, str) and o.strip() for o in options
    ):
        raise Refused("invalid_value", f"options of {name} must be a list of names or ids")
    held = (prop.get(kind) or {}).get("options") or []
    gone = {_held_option(name, held, ref)["id"] for ref in options}
    plan.changes[-1]["options"] = sorted(gone)
    plan.props()[prop["id"]] = {kind: {"options": [
        {"id": o["id"]} for o in held if o["id"] not in gone
    ]}}
    plan.checks.append(lambda s: not gone & {
        o.get("id") for o in (((_by_id(s, prop["id"]) or {}).get(kind) or {}).get("options") or [])
    })


def _plan_options(plan: _Plan, name: str, prop: dict, options: Any) -> None:
    kind = _option_kind(name, prop)
    allowed = {"name", "color", "description"} | ({"group"} if kind == "status" else set())
    if not isinstance(options, list) or not options or not all(
        isinstance(o, dict) and isinstance(o.get("name"), str) and o["name"].strip()
        and set(o) <= allowed
        for o in options
    ):
        raise Refused(
            "invalid_value",
            f"options of {name} must be a list of {{{', '.join(sorted(allowed))}}} "
            "with a name",
        )
    held = (prop.get(kind) or {}).get("options") or []
    taken = {option_key(o["name"]) for o in held}
    for option in options:
        key = option_key(option["name"])
        if key in taken:
            raise Refused("invalid_value", f"{option['name']!r} is already an option of {name}")
        taken.add(key)
    if len(taken) > OPTIONS_MAX:
        raise Refused(
            "invalid_value",
            f"{name} would hold {len(taken)} options; Notion takes at most {OPTIONS_MAX}",
        )
    # The complete list: an option left out would be removed.
    plan.props()[prop["id"]] = {kind: {"options": [{"id": o["id"]} for o in held] + options}}
    wanted = {option_key(o["name"]) for o in options}
    plan.checks.append(lambda s: wanted <= {
        option_key(o["name"])
        for o in (((_by_id(s, prop["id"]) or {}).get(kind) or {}).get("options") or [])
    })


def _plan_type(plan: _Plan, name: str, prop: dict, change: dict) -> None:
    kind, config = change.get("type"), change.get("config")
    if not isinstance(kind, str) or not kind:
        raise Refused("invalid_value", f"change_type of {name} takes the new type")
    if config is not None and not isinstance(config, dict):
        raise Refused("invalid_value", f"config of {name} must be an object")
    if kind in _NOT_MADE:
        raise Refused("invalid_value", f"a {kind} property is not made through the API")
    if kind == prop["type"]:
        raise Refused("invalid_value", f"{name} is {kind} already: set_config changes it")
    plan.props()[prop["id"]] = {kind: config or {}}
    plan.checks.append(lambda s: (_by_id(s, prop["id"]) or {}).get("type") == kind)


def _page_level(source: Mapping[str, Any], key: str) -> Any:
    """The title or the icon (`key`) of a data source as read, in the form a row keeps
    it from before a write."""
    return strip_file(source.get(key)) if key == "icon" else source.get(key) or []


def _plan_page_level(plan: _Plan, op: str, change: dict, live: dict) -> None:
    if op == "set_title":
        title = change.get("title")
        if not isinstance(title, str):
            raise Refused("invalid_value", "set_title takes the title as text")
        plan.body["title"] = rich_text("title", title)
        plan.before["title"] = _page_level(live, "title")
        plan.checks.append(_titled(plan.body["title"]))
    else:
        icon = change.get("icon")
        written = None if icon is None else emoji_icon(icon)
        plan.body["icon"] = written
        plan.before["icon"] = _page_level(live, "icon")
        plan.checks.append(_with_icon(written))
    plan.changes.append({"op": op})


def _plan_back(after: dict, before: dict, live: dict) -> _Plan:
    """The PATCH that puts back what a schema change's row holds from before it:
    each name, configuration, the title and the icon it changed. The title and the
    icon are in no hash: they are compared with what the change left (`after`)."""
    _unchanged_flat("data source", {k: after[k] for k in ("title", "icon") if k in after}, live)
    plan = _Plan()
    held_before = before.get("properties") or {}
    for change in after.get("changes") or []:
        op = change["op"]
        if op in ("set_title", "set_icon"):
            key = "title" if op == "set_title" else "icon"
            raw = before.get(key)
            plan.before[key] = _page_level(live, key)
            if key == "title":
                plan.body["title"] = restore("title", "title", {"type": "title", "title": raw}).api
                plan.checks.append(_titled(plan.body["title"]))
            else:
                plan.body["icon"] = raw
                plan.checks.append(_with_icon(raw))
            plan.changes.append({"op": op})
            continue
        pid = change["property"]
        old = held_before.get(pid)
        now = _by_id(live, pid)
        if not isinstance(old, dict) or now is None:
            raise Refused("invalid_value", f"the journal holds no property {pid} to put back")
        plan.before["properties"][pid] = now
        plan.changes.append({"op": op, "property": pid})
        if op == "rename_property":
            plan.props()[pid] = {"name": old["name"]}
            plan.checks.append(_named(pid, old["name"]))
        elif op == "update_options":
            _plan_options_back(plan, pid, old, now, change.get("options") or [])
        else:  # set_config
            kind = old["type"]
            config = old.get(kind) or {}
            plan.props()[pid] = {kind: config}
            plan.checks.append(_configured(pid, kind, config))
    return plan


def _plan_options_back(plan: _Plan, pid: str, old: dict, now: dict, ids: list[str]) -> None:
    """The colour, description and group the options of an update_options held
    before it; the other options held now, by id."""
    kind = old["type"]
    was, held = old.get(kind) or {}, (now.get(kind) or {}).get("options") or []
    back: dict[str, dict] = {}
    for option_id in ids:
        shown = _shown_option(was, option_id)
        if shown is None or not any(o.get("id") == option_id for o in held):
            raise Refused("invalid_value", f"option {option_id} is not held now: nothing to put back")
        back[option_id] = shown
    _write_options(plan, pid, kind, held, back)


def _database_body(request: dict) -> dict[str, Any]:
    """The PATCH of update_database from its request."""
    body: dict[str, Any] = {}
    for key in ("title", "description"):
        if key in request:
            if not isinstance(request[key], str):
                raise Refused("invalid_value", f"{key} must be text")
            body[key] = rich_text(key, request[key])
    if "icon" in request:
        icon = request["icon"]
        body["icon"] = None if icon is None else emoji_icon(icon)
    if "cover" in request:
        cover = request["cover"]
        if cover is not None and (not isinstance(cover, str)
                                  or not cover.startswith(("https://", "http://"))):
            raise Refused("invalid_value", "cover must be the URL of an image")
        body["cover"] = None if cover is None else {"type": "external",
                                                    "external": {"url": cover}}
    for key in ("is_inline", "is_locked"):
        if key in request:
            if not isinstance(request[key], bool):
                raise Refused("invalid_value", f"{key} must be true or false")
            body[key] = request[key]
    _cleared(request, body, _DATABASE_CLEARED)
    if emptied := [key for key in _DATABASE_CLEARED if key in body and body[key] is None]:
        raise refused("database_icon_cover", " and ".join(emptied))
    if not body:
        raise Refused(
            "invalid_value",
            "nothing to write: give " + ", ".join(_DATABASE_FIELDS),
        )
    return body


def _cleared(request: Mapping[str, Any], body: dict[str, Any],
             clearable: tuple[str, ...]) -> None:
    """The fields a request names in `clear` into `body` as null: the MCP server
    drops null arguments, so `clear` is how a client empties a field. A field
    both given and named is refused, not silently emptied."""
    clear = request.get("clear")
    if clear is None:
        return
    if not isinstance(clear, list) or not set(clear) <= set(clearable):
        raise Refused("invalid_value", "clear names fields of " + ", ".join(clearable))
    if given := sorted(set(clear) & set(body)):
        raise Refused("invalid_value", f"{', '.join(given)}: given and named in clear")
    body.update(dict.fromkeys(clear))


def _view_body(request: Mapping[str, Any], *, empty_ok: bool = False) -> dict[str, Any]:
    """The fields of a view a request writes: those it gives, and those it
    names in `clear`, as null."""
    body: dict[str, Any] = {k: request[k] for k in _VIEW_FIELDS if k in request}
    _cleared(request, body, _VIEW_CLEARED)
    if "name" in body and (not isinstance(body["name"], str) or not body["name"].strip()):
        raise Refused("invalid_value", "name of a view must be text")
    for key, kind in (("filter", dict), ("sorts", list), ("quick_filters", dict),
                      ("configuration", dict)):
        if body.get(key) is not None and not isinstance(body[key], kind):
            raise Refused("invalid_value", f"{key} must be {'a list' if kind is list else 'an object'}")
    if not body and not empty_ok:
        raise Refused("invalid_value", "nothing to write: give " + ", ".join(_VIEW_FIELDS))
    return body


def _view_shown(view: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": view.get("id"), "name": view.get("name"), "type": view.get("type"),
        "database_id": (view.get("parent") or {}).get("database_id"),
        "data_source_id": view.get("data_source_id"),
        **{k: view.get(k) for k in ("filter", "sorts", "quick_filters", "configuration", "url")},
    }


def _unchanged(what: str, expect: Mapping[str, Any] | None,
               holds: Callable[[str, Any], bool]) -> None:
    """`version_conflict` where `what` no longer holds each field the write being
    reverted left (`expect`); nothing to compare for another write."""
    moved = sorted(key for key, value in (expect or {}).items() if not holds(key, value))
    if moved:
        raise Refused(
            "version_conflict",
            f"the {what} changed after the write: {', '.join(moved)}; undo by hand",
        )


def _unchanged_flat(what: str, expect: Mapping[str, Any] | None,
                    held: Mapping[str, Any]) -> None:
    """`_unchanged` of a database or a data source read as `held`: its fields
    compare as an answer shows them, an icon by what tells it from another."""
    def same(key: str, value: Any) -> bool:
        now, left = _database_flat(key, held.get(key)), _database_flat(key, value)
        return now == left or (key == "icon" and _icon_told(now) == _icon_told(left))

    _unchanged(what, expect, same)


def _icon_told(icon: Any) -> Any:
    """What tells an icon from another: the id or the link in it, with its type. The
    answer to a write may give it other fields than a read does."""
    if not isinstance(icon, dict):
        return icon
    kind = icon.get("type")
    held = icon.get(kind) if isinstance(kind, str) else None
    told = (held.get("id") or held.get("url")) if isinstance(held, dict) else None
    return (kind, told) if told else icon


def _database_back(key: str, raw: Any) -> Any:
    """A field of a database as a read gave it, in the form a PATCH takes."""
    if key in ("title", "description"):
        return restore(key, key, {"type": "rich_text", "rich_text": raw}).api
    return raw


def _no_hosted(write_id: int, before: Mapping[str, Any]) -> None:
    """Refused when the row of a write holds, from before it, an icon or a cover
    Notion hosts: no link writes it back."""
    lost = [key for key in ("icon", "cover") if hosted(before.get(key))]
    if lost:
        raise Refused(
            "invalid_value",
            f"write {write_id} replaced {' and '.join(lost)} Notion hosts: Notion cannot "
            "bring an image it hosts back through its API; set it again by hand",
        )


def _database_revertible(before: Mapping[str, Any]) -> bool:
    """Whether a revert of a write to a database, from what it held before it, can
    put back its icon and its cover: not one Notion hosts, which no link writes
    back, nor one the database did not have, which Notion does not remove."""
    return not (_put_where_none(before) or any(hosted(before.get(key))
                                               for key in _DATABASE_CLEARED))


def _put_where_none(before: Mapping[str, Any]) -> list[str]:
    """The icon and the cover a write put on a database that had none."""
    return [key for key in _DATABASE_CLEARED if key in before and before[key] is None]


def _no_database_icon_removed(write_id: int, before: Mapping[str, Any]) -> None:
    """Refused, the whole revert before anything is sent, when the write put an icon
    or a cover on a database that had none: Notion does not remove it."""
    if put := _put_where_none(before):
        rest = [key for key in before if key not in _DATABASE_CLEARED]
        raise Refused(
            "invalid_value",
            f"write {write_id} put {' and '.join(put)} on a database that had none: the "
            "Notion API does not remove it, so the write is not reverted; remove it in the "
            "Notion interface"
            + (f", and give {', '.join(rest)} back by update_database from what the write "
               "held before it" if rest else ""),
        )


def _database_flat(key: str, raw: Any) -> Any:
    """A field of a database as an answer shows it and as two reads compare: an
    image Notion hosts without its signed link."""
    raw = strip_file(raw)
    if key in ("title", "description"):
        return _plain(raw)
    if key == "icon" and isinstance(raw, dict) and raw.get("type") == "emoji":
        return raw.get("emoji")
    if key == "cover" and isinstance(raw, dict):
        kind = raw.get("type")
        return (raw.get(kind) or {}).get("url") if isinstance(kind, str) else raw
    return raw


def _flat_diff(keys: Iterable[str], before: Mapping[str, Any],
               after: Mapping[str, Any]) -> dict[str, list[Any]]:
    """{field: [before, after]} for `keys`, each as an answer shows it."""
    return {key: [_database_flat(key, before[key]), _database_flat(key, after[key])]
            for key in keys}


def _database_holds(key: str, now: Any, sent: Any) -> bool:
    """Whether a field of a database as read holds what was sent: a text with its
    formatting, any other as an answer shows it."""
    if key in ("title", "description"):
        return same_text(sent, now or [])
    return bool(_database_flat(key, now) == _database_flat(key, sent))


def _database_shown(database: dict) -> dict[str, Any]:
    return {"id": database.get("id"), "url": database.get("url"), **{
        key: _database_flat(key, database.get(key))
        for key in (*_DATABASE_FIELDS, "in_trash")
    }}


def _plain(title: Any) -> str:
    return "".join(
        part.get("plain_text") or (part.get("text") or {}).get("content") or ""
        for part in title or [] if isinstance(part, dict)
    )


def _removed_options(row: sqlite3.Row) -> str:
    """The options a destructive schema change took away, as the row holds them
    from before: `Property: 'Name' (colour), ...`; empty when it took none."""
    after = json.loads(row["after_json"] or "null") or {}
    before = (json.loads(row["before_json"] or "null") or {}).get("properties") or {}
    now = after.get("properties") or {}
    parts = []
    for change in after.get("changes") or []:
        if change["op"] != "remove_options":
            continue
        old = before.get(change["property"]) or {}
        kind = old.get("type")
        held = (old.get(kind) or {}).get("options") or []
        if "options" in change:
            gone = [o for o in held if o["id"] in change["options"]]
        else:  # a row of an earlier version: those the property does not hold after
            kept = {o.get("id") for o in ((now.get(change["property"]) or {}).get(kind) or {})
                    .get("options") or []}
            gone = [o for o in held if o["id"] not in kept]
        parts.append(f"{old.get('name')}: " + ", ".join(
            f"{o['name']!r} ({o.get('color')})" for o in gone))
    return "; ".join(parts)


def _lost_shown(plan: _Plan) -> dict[str, Any]:
    """`lost_files` of the answer of a destructive change, by property: how many
    pages lose files and the first of them; nothing for another change."""
    if plan.lost_files is None:
        return {}
    return {"lost_files": {
        name: {"page_count": len(pages), "pages": pages[:LOST_PAGES_SHOWN]}
        for name, pages in plan.lost_files.items()
    }}


def _lost_named(lost: Mapping[str, list[dict]]) -> str:
    """`Property: N pages (page <id>: 'a.pdf'; ...; K more)` for each property in
    `lost`: the first LOST_PAGES_SHOWN pages by name, the others counted."""
    parts = []
    for name, pages in lost.items():
        count = f"{len(pages)} page" + ("s" if len(pages) != 1 else "")
        files = "; ".join(f"page {p['page_id']}: " + ", ".join(repr(n) for n in p["files"])
                          for p in pages[:LOST_PAGES_SHOWN])
        if len(pages) > LOST_PAGES_SHOWN:
            files += f"; {len(pages) - LOST_PAGES_SHOWN} more"
        parts.append(f"{name}: {count} ({files})")
    return "; ".join(parts)


def _loses_hosted(lost: Mapping[str, list[dict]]) -> str:
    return (
        f"the change loses files Notion hosts — {_lost_named(lost)} — which only a file "
        "upload writes back: they are lost, with no revert. It is a change of "
        "update_schema_destructive, which a person confirms"
    )


def _record(plan: _Plan, left: dict) -> dict[str, Any]:
    """`after_json` of a schema change: the changes, what each property it touched
    holds after, and the title and the icon, all as the answer to the write shows the
    data source (`left`): a read after it may hold an edit made meanwhile. An answer
    without the properties leaves them out; the title or the icon it does not give is
    the one sent."""
    after: dict[str, Any] = {"changes": plan.changes, "properties": {}}
    if _properties(left) is not None:
        after["properties"] = {pid: _by_id(left, pid) for pid in plan.before["properties"]}
        for change in plan.changes:
            if change["op"] == "add_property":
                after["properties"][change["name"]] = left["properties"].get(change["name"])
    for key in ("title", "icon"):
        if key in plan.before:
            after[key] = strip_file(left[key] if key in left else plan.body[key])
    return after


def _properties(source: Mapping[str, Any]) -> dict[str, Any] | None:
    """The properties of a data source as an answer gives them; None where it does not."""
    props = source.get("properties")
    return props if isinstance(props, dict) else None


def _not_as_left(sent: _Sent, now: Mapping[str, Any]) -> str | None:
    """Why the properties read after a schema change (`now`) may hold an edit that is
    not the write's, in words; None where they are the ones it left."""
    if sent.lost is not None:
        return (f"{sent.lost}: what else the schema held then is not known, and someone "
                "may have edited it meanwhile")
    left = _properties(sent.target)
    if left is None:
        return ("Notion's answer did not give the properties: whether someone edited the "
                "schema meanwhile is not known")
    if schema_hash(left) == schema_hash(now):
        return None
    moved = _moved(left, now)
    return ("the schema read after it is not the one it left"
            + (f" ({moved})" if moved else "")
            + ": someone edited it meanwhile, or Notion gives it in another form or late")


def _schema_diff(before: dict, after: dict) -> dict[str, list[Any]]:
    """{property name before (or the name it was added by): [before, after]}."""
    diff: dict[str, list[Any]] = {}
    held = before.get("properties") or {}
    for key, now in (after.get("properties") or {}).items():
        old = held.get(key)
        name = old["name"] if isinstance(old, dict) else key
        diff[name] = [old, now]
    return diff


def _collection_diff(before: dict, after: dict) -> dict[str, list[Any]]:
    """{"title" or "icon": [before, after]} for those a schema change set, as an
    answer shows them. Apart from `diff`: a property may bear either name."""
    return _flat_diff((key for key in ("title", "icon") if key in before), before, after)


def _moved(was: Mapping[str, Any], now: Mapping[str, Any]) -> str:
    """The names of the properties that differ between two schemas, as `now` has them,
    or `was` those it lost; "" where none does."""
    ids_was = {p.get("id"): (n, p) for n, p in was.items()}
    ids_now = {p.get("id"): (n, p) for n, p in now.items()}
    return ", ".join(sorted({
        (ids_now.get(pid) or ids_was.get(pid))[0]  # type: ignore[index]
        for pid in set(ids_was) | set(ids_now)
        if (ids_was.get(pid) or (None, None))[1] != (ids_now.get(pid) or (None, None))[1]
    }))


def _schema_conflict(stored: Mapping[str, Any], live: Mapping[str, Any]) -> str:
    """The text of a version conflict: the properties that differ between the
    schema Trove holds and the one read now."""
    changed = _moved(stored, live)
    if not changed:
        return ("the schema is not at expected_schema_hash: read describe again for its "
                "schema_hash")
    return (f"the schema changed after it was read: {changed}"
            "; read describe again for its schema_hash")


# -- Notion ----------------------------------------------------------------------


def _send(client: NotionClient, write_call: Callable[[], dict], look: Callable[[], object],
          since: int, check: _Check | None, what: str) -> _Sent:
    """An admin write. `look`, the check made before the first request, must pass anew
    (`before_repeat`) before the client sends it again after a 429, and before it is sent
    the first time where the client paused since `since`, its count of pauses before
    that check was first made. After a lost answer it is not sent again: `check` reads
    the target. Holding what was sent, the write is done; as it was before, it did not
    land; neither, for someone edited it meanwhile, or a read that fails, or no way to
    read, leaves the outcome unknown."""
    try:
        with before_repeat(client, look, since=since):
            return _Sent(write_call())
    except WriteUncertain as exc:
        lost = f"the answer to the write was lost ({exc.reason})"
    except (NotionHTTPError, RateLimited, NotionUnavailable, Stopped) as exc:
        raise failure(exc) from None
    if check is None:
        raise Unknown(f"{lost}; nothing tells whether it landed: read {what}")
    try:
        seen = check.read()
    except Failed as exc:
        raise Unknown(f"{lost} and {what} could not be read to see whether it landed "
                      f"({exc.message})") from None
    if whether_landed(check.landed(seen), check.untouched(seen), lost, what):
        return _Sent(seen, lost)
    raise Failed("notion_error", f"{lost}; {what} is as it was: the write did not land")
