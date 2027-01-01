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

import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from functools import partial
from types import MappingProxyType
from typing import Any, NamedTuple
from urllib.parse import unquote

from trove import sources
from trove.api_limits import check_change, check_new_status, check_size, refused
from trove.body import same_text
from trove.flatten import hosted, strip_file
from trove.notion import (
    PAGE_SIZE,
    NotionClient,
    NotionHTTPError,
    NotionIncomplete,
    NotionUnavailable,
    RateLimited,
    Stopped,
    next_cursor,
    refused_for_the_page,
)
from trove.profiles import OP_LEVEL, Profile
from trove.settings import Settings, Source, bare, hyphenated, is_id
from trove.sync import discover, passes, schema_plan, write
from trove.sync.body_write import in_time, warned
from trove.sync.page_values import (
    LOOKS,
    hosted_text,
    look_told,
    look_untold,
    look_untold_text,
)
from trove.sync.write_journal import (
    ROW_BEFORE,
    VERSION_UNKNOWN,
    Failed,
    Journal,
    NotLanded,
    Unknown,
    after_of,
    allow,
    before_of,
    before_repeat,
    failure,
    lost_before,
    moved_in_or_out,
    notion_error,
    send_write,
    sweep_after,
    whether_landed,
)
from trove.sync.write_journal import read as _read
from trove.sync.write_place import Places, parent_of
from trove.version import canonical_json, schema_hash
from trove.write_base import (
    OPTION_KINDS,
    Refused,
    left_out,
    line_breaks,
    rich_text,
)
from trove.write_protocol import ANSWER_CHARS_MAX, COMMON_KEYS, SERVER_KEYS
from trove.write_values import (
    emoji_icon,
    hosted_names,
    restore,
)

# What update_database writes: a move (`parent`) is not among them.
DATABASE_FIELDS = ("title", "description", "icon", "cover", "is_inline", "is_locked")
# What update_database would empty by `clear` (the MCP server drops null
# arguments): Notion empties neither, so naming one is refused `api_unsupported`.
_DATABASE_CLEARED = ("icon", "cover")
# What update_view empties by `clear`, and the type of each that is not null; a view keeps
# a name.
VIEW_CLEARED: Mapping[str, type] = {
    "filter": dict, "sorts": list, "quick_filters": dict, "configuration": dict}
# What update_view writes; create_view takes them too, but `name`.
_VIEW_FIELDS = ("name", *VIEW_CLEARED)
# What the revert of a create_view compares: all of a view that a person changes in it.
# Its link and the times Notion keeps are no edit of it.
_VIEW_MADE = ("data_source_id", "type", *_VIEW_FIELDS)
# The types of a view of one collection; a dashboard holds other views.
VIEW_TYPES = ("table", "board", "list", "calendar", "timeline", "gallery", "form", "chart",
              "map")
# The keys each admin operation takes; anything else is refused.
KEYS: Mapping[str, frozenset[str]] = {
    "update_schema": frozenset(
        COMMON_KEYS | {"collection", "changes", "expected_schema_hash"}
    ),
    "update_schema_destructive": frozenset(
        COMMON_KEYS | {"collection", "changes", "expected_schema_hash"}
    ),
    "update_database": frozenset(
        COMMON_KEYS | {"collection", "clear"} | set(DATABASE_FIELDS)
    ),
    "create_database": frozenset(COMMON_KEYS | {"parent", "title", "properties"}),
    "trash_database": frozenset(COMMON_KEYS | {"collection"}),
    "restore_database": frozenset(COMMON_KEYS | {"collection"}),
    "list_views": frozenset(SERVER_KEYS | {"collection", "after"}),  # a read: no dry_run
    "create_view": frozenset(
        COMMON_KEYS | {"collection", "name", "type", "position"} | set(_VIEW_FIELDS)
    ),
    "update_view": frozenset(COMMON_KEYS | {"view_id", "clear"} | set(_VIEW_FIELDS)),
    "delete_view": frozenset(COMMON_KEYS | {"view_id"}),
}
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

# The pages of each property in `lost_files` that an answer or a refusal names;
# the rest are counted. The journal row keeps every one.
LOST_PAGES_SHOWN = 20
# Of how many data sources of one database the rows are counted, a request each.
COUNTED_SOURCES_MAX = 3
# How long the count of the rows goes on asking, over all of them: past it no request is
# sent again and no other data source is asked, so that the count, with the request then
# under way (`notion.REQUEST_S`), ends well within the wait for the answer to the call.
COUNT_S = 10.0
# How long one list_views goes on asking for views, a request each: they go before those of
# the sync (`NotionClient.priority`), and between those of a write under way.
VIEWS_S = 30.0
# Whether a relation is two-way, as writes of pages read it here: the plan's rule.
two_way = schema_plan.two_way


class _Sent(NamedTuple):
    """The target as a write left it: as the answer to its request shows it, or, that
    answer `lost` (the words for it), as the read that found the write there does."""

    target: dict
    lost: str | None = None


@dataclass(frozen=True)
class _Check:
    """How a write whose answer was lost is looked for: `read` the target, then whether
    it holds what was sent (`landed`), or else is as it was before (`untouched`), but for
    what does not tell (`untold`, `_untold`)."""

    read: Callable[[], dict]
    landed: Callable[[dict], bool]
    untouched: Callable[[dict], bool]
    untold: Callable[[dict], list[str]] = lambda _seen: []


@dataclass(frozen=True)
class _Target:
    """What a PATCH of a database or of a view differs by (`_patch_target`): its
    `kind`, which names its path, its words and its key in the answer; how it is read
    and written; a field of it as the row keeps it (`taken`); what a revert refuses in
    it (`unchanged`); whether a field as read holds what was sent, or was there before
    (`holds`); how the answer shows it whole (`shown`) and a field of it in the diff (`flat`); what
    else the answer says, from what it held before (`extra`); what is done with it
    once the write landed, before the answer (`then`); and what is done with it at each
    look before the request, the first one too, but for a dry run (`looked`)."""

    kind: str
    get: Callable[[str], dict]
    patch: Callable[[str, dict], dict]
    taken: Callable[[dict, str], Any]
    unchanged: Callable[[dict], None]
    holds: Callable[[str, Any, Any], bool]
    shown: Callable[[dict], dict[str, Any]]
    flat: Callable[[str, Any], Any]
    extra: Callable[[dict], dict[str, Any]]
    then: Callable[[dict], None]
    looked: Callable[[dict], None] = lambda _target: None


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
    last (`held`) and the answer shows it; `seen` is that target whole. `check` is made of
    each target first: what it refuses stops the write."""

    def __init__(self, journal: Journal, look: _Look, take: Callable[[dict], Any],
                 check: Callable[[dict], None] = lambda _seen: None) -> None:
        self._journal, self._look, self._take, self._check = journal, look, take, check
        self._of(look.first)

    def _of(self, seen: dict) -> None:
        self._check(seen)
        self.seen, self.held = seen, self._take(seen)
        self._journal.update(before_json=canonical_json(self.held))

    def again(self) -> dict:
        """The look taken again: the target as it is then."""
        seen = self._look.again()
        self._of(seen)
        return seen


class AdminWrites:
    """The admin writes of the daemon's write service, on its connection and client."""

    def __init__(self, conn: sqlite3.Connection, client: NotionClient,
                 settings: Settings, places: Places) -> None:
        self._conn = conn
        self._client = client
        self._settings = settings
        self._places = places

    def call(self, journal: Journal, profile: Profile, op: str, request: dict,
             arrived: float) -> dict:
        """`arrived`: when the call came."""
        if op in ("update_schema", "update_schema_destructive"):
            return self._update_schema(journal, profile, op, request, arrived)
        if op == "update_database":
            body = _database_body(request)
            look = self._database(journal, profile, op, request.get("collection"))
            return warned(self._write_database(journal, look, body, None,
                                               dry_run=request["dry_run"], arrived=arrived,
                                               says_revertible=True), _texts_cut(request))
        if op in ("trash_database", "restore_database"):
            look = self._database(journal, profile, op, request.get("collection"))
            return self._write_database(journal, look, {"in_trash": op == "trash_database"}, None,
                                        dry_run=request["dry_run"], arrived=arrived)
        if op == "list_views":
            return self._list_views(journal, profile, request)
        if op == "create_view":
            return self._create_view(journal, profile, request)
        if op in ("update_view", "delete_view"):
            look = self._view(journal, profile, op, request.get("view_id"))
            if op == "delete_view":
                return self._delete_view(journal, look, None,
                                         dry_run=request["dry_run"])
            return self._write_view(journal, look, _view_body(request), None,
                                    dry_run=request["dry_run"])
        raise Refused("invalid_value", f"no admin operation {op!r}")

    # -- the schema ---------------------------------------------------------

    def _update_schema(self, journal: Journal, profile: Profile, op: str,
                       request: dict, arrived: float) -> dict:
        source = self._collection(journal, profile, op, request.get("collection"))
        changes = request.get("changes")
        if not isinstance(changes, list) or not changes or not all(
            isinstance(c, dict) for c in changes
        ):
            raise Refused("invalid_value", "changes must be a list of {op: ..., ...}")
        destructive = op == "update_schema_destructive"
        for change in changes:
            if not isinstance(change.get("op"), str):
                raise schema_plan.no_change(change.get("op"), destructive=destructive)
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
                schema_plan.check_new_key(change, held)
        def planner(live: dict) -> schema_plan.Plan:
            plan = schema_plan.plan_changes(changes, live, destructive=destructive)
            self._other_sides(profile, op, plan.body.get("properties") or {}, live, source)
            return plan

        def lost_by(plan: schema_plan.Plan) -> dict[str, list[dict]]:
            lost = self._lost_files(source, plan.losing)
            if lost and not destructive:
                raise Refused("invalid_value", _loses_hosted(lost))
            if plan.refusal is not None:
                raise plan.refusal
            return lost

        return self._write_schema(journal, source, expected, planner, lost_by,
                                  dry_run=request["dry_run"], arrived=arrived,
                                  destructive=destructive)

    def _lost_files(self, source: Source, losing: list[tuple[str, dict]]
                    ) -> dict[str, list[dict]]:
        """The files Notion hosts in the files properties `losing`, read live: the
        sync's database may not hold them yet."""
        lost: dict[str, list[dict]] = {}
        for name, prop in losing:
            flt = {"property": prop["id"], "files": {"is_not_empty": True}}

            def holding(ds_id: str, flt: dict = flt) -> list[dict]:
                return [page for _, _, page in self._client.iter_query_at(ds_id, flt)]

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
        planner: Callable[[dict], schema_plan.Plan],
        lost_by: Callable[[schema_plan.Plan], dict[str, list[dict]]] = lambda _plan: {},
        *, dry_run: bool, arrived: float, destructive: bool = False,
    ) -> dict:
        """GET, the hash, the plan, PATCH, the write-through of a change of a
        data source's schema. The PATCH holds the complete list of a select's
        options: the hash is looked at again before each repeat, and before the first
        request once the client paused, and what was before the write is taken again
        with it: the title, the icon and the files a change loses are in no hash.
        `lost_by` reads those files, row after row, so the data source is read once more after
        them: it is what is read last before the request.

        The title of a data source is the one of its database too (seen live of a database of
        one): the body of the page above that database is read anew after a write that gives
        another (`Journal.under`). `arrived`: when the call came."""
        ds_id = source.data_source_id
        since = self._client.pauses()

        def look() -> dict:
            live = _read(self._client.get_data_source, ds_id)
            held = live.get("properties") or {}
            if schema_hash(held) != expected:
                stored = write.stored_schema(self._conn, source).get("properties") or {}
                raise Refused("version_conflict", _schema_conflict(stored, held))
            return live

        def planned() -> tuple[dict, schema_plan.Plan]:
            live = look()
            plan = planner(live)
            lost = lost_by(plan)
            if plan.losing and not dry_run:
                look()  # a schema at the hash expected still: the plan stands
            check_size("the change of the schema", plan.body)
            if destructive:
                plan.before["lost_files"] = lost
            journal.update(before_json=canonical_json(plan.before), version_before=expected)
            return live, plan

        above = self._places.above(journal, arrived)

        def name_above(live: dict) -> None:
            if "title" in plan.body and not same_text(plan.body["title"], plan.before["title"]):
                above.of_source(live)

        journal.open("pending")
        last, plan = planned()
        if dry_run:
            notion_request = {"method": "PATCH", "path": f"/v1/data_sources/{ds_id}",
                              "body": plan.body}
            return warned(journal.dry_run(schema_hash=expected, notion_request=notion_request,
                                          **_lost_shown(plan)), plan.cut)
        name_above(last)

        def look_again() -> None:
            nonlocal last
            above.before_source()
            last, anew = planned()
            plan.before = anew.before
            name_above(last)

        def untouched(seen: dict) -> bool:
            # The whole schema: an added property renamed since is not there by name.
            return schema_hash(seen.get("properties") or {}) == expected and all(
                _database_holds(key, schema_plan.page_level(seen, key), plan.before[key])
                for key in ("title", "icon") if key in plan.before)

        check = _Check(lambda: _read(self._client.get_data_source, ds_id),
                       lambda seen: all(holds(seen) for holds in plan.checks), untouched,
                       lambda seen: _untold(plan.before, last, seen))
        sent = _send(self._client, lambda: self._client.patch_data_source(ds_id, plan.body),
                     look_again, since, check, "the data source")
        with journal.failed_once_sent():
            fresh = self._schema_after(journal, source)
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
            return warned(answer, plan.cut)

    def _schema_after(self, journal: Journal, source: Source) -> bool:
        """The schema of a data source the write changed into the database, while the caller
        waits (`body_write.in_time`): whether it was read (`passes.schema_read_again`)."""
        with in_time(self._client, journal):
            return passes.schema_read_again(self._conn, self._client, source)

    # -- revert -------------------------------------------------------------

    def within_rights(self, journal: Journal, profile: Profile, row: sqlite3.Row,
                      done: str) -> None:
        """Refused as `revert` is for a profile with no right to what `row` wrote, by the look
        it takes, for a row it cannot go by (`held_row`)."""
        reverse = REVERSE.get(done)
        if reverse is None:
            return  # nobody has a revert of it
        if reverse == "update_schema":
            self._written(journal, profile, reverse, row)
            return
        # Before the look: it opens the row, which takes `reverts` then.
        journal.reverts = row["id"]
        if reverse == "update_view":
            self._view(journal, profile, reverse, row["target_id"])
        else:
            self._database_named(journal, profile, reverse, row)

    def revert(self, journal: Journal, profile: Profile, row: sqlite3.Row, done: str,
               *, dry_run: bool, arrived: float) -> dict:
        """The reverse of a done admin write, by its row. `arrived`: when the call came."""
        # What the write found is an object, whatever it changed: anything else is no state.
        before = before_of(row)
        if not isinstance(before, dict):
            before = None
        if done == "update_schema_destructive":
            raise Refused("invalid_value", _not_brought_back(row, before or {}))
        reverse = REVERSE.get(done)
        if done == "delete_view":
            raise Refused(
                "invalid_value",
                f"write {row['id']} deleted a view: it is not brought back — make it again "
                + (f"with create_view from {ROW_BEFORE}"
                   if before else
                   f"by hand with create_view: {lost_before(row['id'], 'the view')}"),
            )
        if reverse is None:
            raise Refused("invalid_value", f"write {row['id']} ({row['op']}) has no revert")
        if reverse == "delete_view":
            # Before the look: it opens the row, which takes `reverts` then.
            journal.reverts = row["id"]
            made = _view_made(row)
            look = self._view(journal, profile, reverse, row["target_id"])
            return self._delete_view(journal, look, made, dry_run=dry_run)
        after = after_of(row) if row["after_json"] else None
        if before is None or after is None:
            raise Refused("invalid_value", f"write {row['id']} holds no state to put back")
        if reverse in ("trash_database", "restore_database"):
            journal.reverts = row["id"]
            look = self._database_named(journal, profile, reverse, row)
            trashes = reverse == "trash_database"
            moved_in_or_out(row, reverse, f"database {row['target_id']}")
            return self._write_database(journal, look, {"in_trash": trashes}, None, dry_run=dry_run,
                                        arrived=arrived,
                                        says=self._rows_of(look.first) if trashes else {})
        # What the write left is all an edit made since is known by. The trash above has no
        # need of it: the op says what was done.
        if not after or before.keys() - after.keys():
            raise Refused(
                "invalid_value",
                f"write {row['id']} holds no state it left to compare with: whether someone "
                "changed it since is not known, and a revert could erase that. Write back by "
                f"hand what should be as it was ({ROW_BEFORE})")
        if reverse == "update_view":
            journal.reverts = row["id"]
            look = self._view(journal, profile, reverse, row["target_id"])
            return self._write_view(journal, look, before, after, dry_run=dry_run)
        if reverse == "update_database":
            _no_hosted(row["id"], before)
            _no_database_icon_removed(row["id"], before)
            journal.reverts = row["id"]
            look = self._database_named(journal, profile, reverse, row)
            body = {key: _database_back(key, value) for key, value in before.items()}
            return self._write_database(journal, look, body, after, dry_run=dry_run,
                                        arrived=arrived)
        # The changes name what is put back: with none, the PATCH would be empty, and the row
        # told as reverted.
        if not schema_plan.says_changes(after):
            raise Refused(
                "invalid_value",
                f"write {row['id']} holds no state to put back: its row does not say what it "
                f"changed. Write back by hand what should be as it was ({ROW_BEFORE})")
        _no_hosted(row["id"], before)
        source = self._written(journal, profile, reverse, row)
        for change in after["changes"]:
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
                f"back by update_schema what should be as it was ({ROW_BEFORE})",
            )
        journal.reverts = row["id"]

        def back(live: dict) -> schema_plan.Plan:
            # The title and the icon are in no hash: compared with what the change left.
            _unchanged_flat("data source",
                            {k: after[k] for k in ("title", "icon") if k in after}, live)
            plan = schema_plan.plan_back(after, before, live)
            self._other_sides(profile, reverse, plan.body.get("properties") or {}, live, source)
            return plan

        return self._write_schema(
            journal, source, row["version_after"], back,
            dry_run=dry_run, arrived=arrived,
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
        parent = request.get("parent")
        properties = request.get("properties")
        if not isinstance(parent, dict) or set(parent) != {"page_id"}:
            raise Refused(
                "invalid_value",
                'parent must be {"page_id": "<id>"}: a database is made under a page',
            )
        title = schema_plan.check_title(request.get("title"))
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
        properties = {
            name: {**config, "relation": schema_plan.relation_config(name, config.get("relation"))}
            if "relation" in config or config.get("type") == "relation" else config
            for name, config in properties.items()}
        self._other_sides(profile, "create_database", properties, None, None)
        journal.note(target_kind="database", target_id=None)
        since = self._client.pauses()
        parent_id = parent_of(parent["page_id"])
        body = {
            "parent": {"type": "page_id", "page_id": parent_id},
            "title": rich_text("title", title),
            "initial_data_source": {"properties": properties},
        }
        check_size("the database asked for", body)
        cut = _texts_cut(request)
        journal.open("pending", before_json=canonical_json({}))
        if request["dry_run"]:
            return warned(journal.dry_run(
                notion_request={"method": "POST", "path": "/v1/databases", "body": body}), cut)
        journal.update(after_json=canonical_json(journal.under({"page_id": parent_id})))
        made = _send(self._client, lambda: self._client.create_database(body),
                     lambda: parent_of(parent_id), since, None, f"page {parent_id}").target
        with journal.failed_once_sent():
            db_id = made["id"]
            journal.update(target_id=db_id)
            if not made.get("data_sources"):  # a partial answer
                made = _read(self._client.get_database, db_id)
            ds_id = made["data_sources"][0]["id"]
            name = discover.adopt(self._conn, self._settings, ds_id, title)
            fresh = self._schema_after(journal, Source(name=name, data_source_id=ds_id))
            answer = {
                "ok": True, "write_id": journal.id, "collection": name,
                "data_source_id": ds_id, "database": _database_shown(made),
                "db_fresh": fresh,
            }
            journal.end("done", collection=name, after_json=canonical_json(
                {"in_trash": False, "data_source_id": ds_id}))
            return warned(answer, cut)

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
                        expect: dict | None, *, dry_run: bool, arrived: float,
                        says_revertible: bool = False,
                        says: Mapping[str, Any] = MappingProxyType({})) -> dict:
        """PATCH the database; with `expect` (a revert), only while it still holds
        what the write being reverted left. `says_revertible`: the answer says
        whether a revert can put back the icon and the cover the write sets — an
        update_database's; a trash, a restore and a revert are writes whose answer
        does not say it. `says`: what else the answer and the dry run say.

        The body of the page above names the database, by its title in the version of the
        body: it is read anew after a write that gives another title, puts the database in the
        trash or takes it out (`Journal.under`). `arrived`: when the call came.

        One taken out of the trash is no longer confirmed gone (`db.GONE_AT`), for which
        the passes between two full ones leave it out: the answer to the PATCH says so,
        whatever Notion, late to show it, answers next, or told the pass under way
        (`write.brought_back`). The schema of each of its
        collections is read again, to take back the 404 kept of it at once; one not read
        is left to the next pass, and the answer is the same. One put in the trash is no
        longer said to be back (`write.trashed_again`). Either way the pages under its rows
        go or come with it (`sweep_after`), those of a data source Trove does not sync too:
        asked for once a call, not a data source. That Notion serves them in the trash with
        the database was seen of a wiki database alone. Were one served live, the sweep would
        leave it live."""
        def follow(database: dict) -> None:
            if "in_trash" not in body:
                return
            for held in database.get("data_sources") or []:
                source = sources.of_data_source(self._conn, self._settings, held["id"])
                if source is None:
                    continue
                if body["in_trash"]:
                    write.trashed_again(self._conn, source.data_source_id)
                else:
                    self._schema_after(journal, source)
                    write.brought_back(self._conn, source.data_source_id)

        def extra(held: dict) -> dict[str, Any]:
            return {**({"revertible": _database_revertible(held)} if says_revertible else {}),
                    **says}

        above = self._places.above(journal, arrived)

        def name_above(database: dict) -> None:
            if "in_trash" in body or ("title" in body and not _database_holds(
                    "title", database.get("title"), body["title"])):
                above.at(parent_of(database))

        with sweep_after(self._conn) if "in_trash" in body and not dry_run else nullcontext():
            return self._patch_target(
                journal, look, body, _Target(
                    "database", self._client.get_database, self._client.patch_database,
                    lambda database, key: strip_file(database.get(key)),
                    lambda database: _unchanged_flat("database", expect, database),
                    _database_holds, _database_shown, _database_flat, extra, follow, name_above),
                dry_run=dry_run)

    def _rows_of(self, database: dict) -> dict[str, Any]:
        """How many rows go to the trash with the database, for the answer: `rows`, as
        Notion counts them, for the sync may not have read them yet, and `rows_more` where
        there are more, for no more than the first page of each data source is asked for.
        None go of a database in the trash already, which is not asked. Null where the
        number is not known. The write waits for the count to end, and goes on without it
        where it failed; a 429 is not waited out for it, nor is it gone on with past
        `COUNT_S`. The database was looked at before the count: a look is due after it
        (`NotionClient.look_due`)."""
        def unknown(why: str) -> dict[str, Any]:
            return {"rows": None, "warning": "how many rows go to the trash with the database "
                    f"is not known: {why}"}

        if database.get("in_trash") is True:
            return {"rows": 0}
        held = database.get("data_sources") or []
        if len(held) > COUNTED_SOURCES_MAX:
            return unknown(f"it holds {len(held)} data sources, and those of more than "
                           f"{COUNTED_SOURCES_MAX} are not counted")
        rows, more = 0, False
        if held:
            self._client.look_due()
        until = time.monotonic() + COUNT_S
        for nth, source in enumerate(held):
            left = until - time.monotonic()
            if nth and left <= 0:
                return unknown("Notion did not say")
            try:
                with self._client.raising_429(repeat_s=left):
                    answer = self._client.query_data_source(source["id"], filter=None)
                more = next_cursor(answer, None) is not None
            except (NotionHTTPError, NotionUnavailable, NotionIncomplete, RateLimited, Stopped):
                return unknown("Notion did not say")
            found = answer.get("results")
            cut = (answer.get("request_status") or {}).get("type") == "incomplete"
            if not isinstance(found, list) or (cut and not more):
                return unknown("Notion did not say")
            rows += len(found)
            if more or rows > PAGE_SIZE:
                rows = min(rows, PAGE_SIZE)
                return {"rows": rows, "rows_more": True,
                        "warning": f"more than {rows} rows go to the trash with the database"}
        return {"rows": rows}

    # -- views ----------------------------------------------------------------

    def _list_views(self, journal: Journal, profile: Profile, request: dict) -> dict:
        """Every view of the collection, linked ones elsewhere too: a read, which the
        journal does not keep, refused or failed either (`READ_OPS`). `property_ids`: the id
        of each property, by which a configuration names it, of the schema the sync holds.
        Notion gives it encoded in a schema and as it is in a view: so here too.

        Notion lists ids alone, so a view is a request. One it refuses by itself stays in
        `unread` by its id, with the reason. Past `VIEWS_S`, or `ANSWER_CHARS_MAX` of
        views, the call stops: `next`, given back as `after`, goes on. So it does at a view
        Notion does not serve now: no 429 is waited out, nor a request repeated past
        `VIEWS_S`, but for the first view, without which no call would get further. The
        views are read in the order of their ids, for Notion promises none of its own, and
        answered as it listed them."""
        source = self._collection(journal, profile, "list_views", request.get("collection"))
        after = request.get("after")
        if after is not None and not is_id(after):
            raise Refused("invalid_value", "after must be the next a list_views answer gave")
        until = time.monotonic() + VIEWS_S
        ids = _read(self._client.list_views, source.data_source_id)
        left = sorted((i for i in ids if after is None or bare(i) > bare(after)), key=bare)
        views: dict[str, dict] = {}
        unread: list[dict] = []
        size, last = 0, None
        for view_id in left:
            seconds = until - time.monotonic()
            if last is not None and (seconds <= 0 or size >= ANSWER_CHARS_MAX):
                break
            try:
                with (nullcontext() if last is None
                      else self._client.raising_429(repeat_s=seconds)):
                    shown, why = self._view_or_why(view_id)
            except (RateLimited, NotionUnavailable) as exc:
                if last is None:
                    raise failure(exc) from None
                break
            if shown is None:
                unread.append({"id": view_id, "error": why})
            else:
                views[view_id] = shown
                size += len(canonical_json(shown))
            last = view_id
        more = bool(left) and last != left[-1]
        held = write.stored_schema(self._conn, source).get("properties") or {}
        return {"ok": True, "collection": source.name,
                "views": [views[i] for i in ids if i in views],
                **({"unread": unread} if unread else {}),
                **({"next": last} if more else {}),
                "property_ids": {name: unquote(prop["id"]) for name, prop in held.items()}}

    def _view_or_why(self, view_id: str) -> tuple[dict[str, Any] | None, str]:
        """The view as an answer shows it; or None and why Notion did not give it, where
        that is of this view alone. Any other failure ends the call, but for one of the
        moment (RateLimited, NotionUnavailable), which is the caller's."""
        try:
            view = self._client.get_view(view_id)
        except NotionHTTPError as exc:
            if refused_for_the_page(exc):
                return None, notion_error(exc)
            raise failure(exc) from None
        except (NotionIncomplete, Stopped) as exc:
            raise failure(exc) from None
        if "name" not in view:
            return None, f"Notion gave only the type of the view: {view.get('type')}"
        return _view_shown(view), ""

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
        fields = _view_body(request)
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
        check_size("the view asked for", body)
        if request["dry_run"]:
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
        return self._patch_target(
            journal, look, body, _Target(
                "view", self._client.get_view, self._client.patch_view,
                lambda view, key: view.get(key),
                lambda view: _unchanged_view(expect, view, "undo by hand"),
                lambda key, now, sent: bool(now == sent), _view_shown,
                lambda _key, raw: raw, lambda _held: {}, lambda _view: None),
            dry_run=dry_run)

    def _patch_target(self, journal: Journal, look: _Look, body: dict, target: _Target, *,
                      dry_run: bool) -> dict:
        """PATCH a database or a view (`target`) with `body`: what it held before is
        taken by each look, the write is looked for where its answer is lost, and the
        answer gives it as it is after and the `diff` of each field written."""
        check_size(f"what is to be written to the {target.kind}", body)
        target_id = look.first["id"]
        before = _Before(journal, look,
                         lambda seen: {key: target.taken(seen, key) for key in body},
                         target.unchanged)
        if dry_run:
            return journal.dry_run(
                notion_request={"method": "PATCH", "path": f"/v1/{target.kind}s/{target_id}",
                                "body": body},
                **target.extra(before.held))
        target.looked(look.first)

        check = _Check(lambda: _read(target.get, target_id), lambda seen: all(
            target.holds(k, seen.get(k), v) for k, v in body.items()
        ), lambda seen: all(
            target.holds(k, target.taken(seen, k), v) for k, v in before.held.items()),
            lambda seen: _untold(body, before.seen, seen))
        patched = _send(self._client, lambda: target.patch(target_id, body),
                        lambda: target.looked(before.again()), look.since, check,
                        f"the {target.kind}").target
        with journal.failed_once_sent():
            target.then(look.first)
            after = {key: target.taken(patched, key) for key in body}
            answer = {
                "ok": True, "write_id": journal.id, target.kind: target.shown(patched),
                "diff": _flat_diff(body, before.held, after, target.flat),
                **target.extra(before.held),
            }
            journal.end("done", after_json=canonical_json(after))
            return answer

    def _delete_view(self, journal: Journal, look: _Look, expect: dict | None, *,
                     dry_run: bool) -> dict:
        """DELETE a view; the row keeps the whole view from before it. With `expect` (the
        revert of a create_view), only while it is still as it was made."""
        view_id = look.first["id"]
        before = _Before(journal, look, lambda view: view, lambda view: _unchanged_view(
            expect, view, "delete_view deletes it all the same"))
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
        return self._admitted(journal, profile, op, source)

    def _written(self, journal: Journal, profile: Profile, op: str, row: sqlite3.Row) -> Source:
        """The synced collection whose schema the write of `row` changed, for its revert: by
        the id of its data source, under the name it goes by now, for that of the row may be
        another's since. The level of `op` is the one on it now."""
        ds_id = row["target_id"]
        if row["target_kind"] != "data_source" or not is_id(ds_id):
            raise Refused("invalid_value",
                          f"write {row['id']} names no data source by its id to put back")
        source = sources.of_data_source(self._conn, self._settings, ds_id)
        if source is None:
            raise Refused("unknown_collection", f"write {row['id']} changed data source {ds_id}, "
                          "which Trove does not sync now")
        return self._admitted(journal, profile, op, source)

    def _admitted(self, journal: Journal, profile: Profile, op: str, source: Source) -> Source:
        """The collection a call goes to, noted in its row, the level of `op` on it checked."""
        journal.note(collection=source.name, target_kind="data_source",
                     target_id=source.data_source_id)
        allow(profile, OP_LEVEL[op], source.name)
        return source

    def _other_sides(self, profile: Profile, op: str, props: Mapping[str, Any],
                     live: Mapping[str, Any] | None, own: Source | None) -> None:
        """The level of `op` on each collection whose schema a two-way relation in
        `props` changes (`schema_plan.two_way_targets`), `own` aside; one that is no
        synced collection is refused."""
        for target in sorted(schema_plan.two_way_targets(props, live)):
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


def _texts_cut(request: Mapping[str, Any]) -> list[str]:
    """`left_out` of the title and the description a request gives a database."""
    return [said for key in ("title", "description") if key in request
            for said in left_out(key, line_breaks(request[key]))]


def _database_body(request: dict) -> dict[str, Any]:
    """The PATCH of update_database from its request."""
    body: dict[str, Any] = {}
    if "title" in request:
        body["title"] = rich_text("title", schema_plan.check_title(request["title"]))
    if "description" in request:
        if not isinstance(request["description"], str):
            raise Refused("invalid_value", "description must be text")
        body["description"] = rich_text("description", request["description"])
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
            "nothing to write: give " + ", ".join(DATABASE_FIELDS),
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
    if not isinstance(clear, list) or not all(field in clearable for field in clear):
        raise Refused("invalid_value", "clear names fields of " + ", ".join(clearable))
    if given := sorted(set(clear) & set(body)):
        raise Refused("invalid_value", f"{', '.join(given)}: given and named in clear")
    body.update(dict.fromkeys(clear))


def _view_body(request: Mapping[str, Any]) -> dict[str, Any]:
    """The fields of a view a request writes: those it gives, and those it
    names in `clear`, as null."""
    body: dict[str, Any] = {k: request[k] for k in _VIEW_FIELDS if k in request}
    _cleared(request, body, tuple(VIEW_CLEARED))
    if "name" in body and (not isinstance(body["name"], str) or not body["name"].strip()):
        raise Refused("invalid_value", "name of a view must be a text, and not an empty one")
    for key, kind in VIEW_CLEARED.items():
        if body.get(key) is not None and not isinstance(body[key], kind):
            raise Refused("invalid_value", f"{key} must be {'a list' if kind is list else 'an object'}")
    if not body:
        raise Refused("invalid_value", "nothing to write: give " + ", ".join(_VIEW_FIELDS))
    return body


def _view_shown(view: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": view.get("id"), "name": view.get("name"), "type": view.get("type"),
        "database_id": (view.get("parent") or {}).get("database_id"),
        "data_source_id": view.get("data_source_id"),
        **{k: view.get(k) for k in ("filter", "sorts", "quick_filters", "configuration", "url")},
    }


def _view_made(row: sqlite3.Row) -> dict[str, Any]:
    """What the create_view of `row` left of its view, as Notion answered it: a field
    not in the answer is as one that is null. A row that does not hold the view is
    refused: whether someone changed it since is not known."""
    made = after_of(row)
    if not isinstance(made, dict) or "name" not in made:
        raise Refused(
            "invalid_value",
            f"write {row['id']} holds no view as it was made: whether it was changed since "
            "is not known. Look at it (list_views); delete_view deletes it",
        )
    return {key: made.get(key) for key in _VIEW_MADE}


_BY_HAND = "undo by hand"


def _unchanged(what: str, expect: Mapping[str, Any] | None,
               holds: Callable[[str, Any], bool], instead: str = _BY_HAND) -> None:
    """`version_conflict` where `what` no longer holds each field the write being
    reverted left (`expect`), with what to do `instead`; nothing to compare for another
    write."""
    moved = sorted(key for key, value in (expect or {}).items() if not holds(key, value))
    if moved:
        raise Refused(
            "version_conflict",
            f"the {what} changed after the write: {', '.join(moved)}; {instead}",
        )


def _unchanged_view(expect: Mapping[str, Any] | None, held: Mapping[str, Any],
                    instead: str) -> None:
    """`_unchanged` of a view read as `held`: a property its configuration names is told by
    its id, for beside it Notion gives the name the property has now."""
    def same(key: str, value: Any) -> bool:
        now = held.get(key)
        return now == value or (key == "configuration" and _by_ids(now) == _by_ids(value))

    _unchanged("view", expect, same, instead)


def _by_ids(value: Any) -> Any:
    """A configuration without each `…property_name` that stands beside the
    `…property_id` of the same property."""
    if isinstance(value, list):
        return [_by_ids(each) for each in value]
    if not isinstance(value, dict):
        return value
    return {key: _by_ids(each) for key, each in value.items()
            if not (key.endswith("property_name")
                    and value.get(key.removesuffix("name") + "id") is not None)}


def _unchanged_flat(what: str, expect: Mapping[str, Any] | None,
                    held: Mapping[str, Any]) -> None:
    """`_unchanged` of a database or a data source read as `held`: its fields
    compare as an answer shows them, an icon by what tells it from another, a text by
    its words and what it mentions: the answer to a write names a person, a read of a
    database may not. An icon or a cover Notion hosts, then and now, does not tell, for the
    row keeps no link of it: refused in the words of a page."""
    def same(key: str, value: Any) -> bool:
        if key in ("title", "description"):
            return same_text(_unmarked(value), _unmarked(held.get(key)))
        return _database_same(key, held.get(key), value)

    _unchanged(what, expect, same)
    if expect and (untold := _untold(expect, expect, held)):
        raise Refused("version_conflict", look_untold_text(untold, _BY_HAND))


def _unmarked(rich: Any) -> list[dict[str, Any]]:
    """A rich text without its marks and links."""
    return [{**{k: v for k, v in part.items() if k != "annotations"},
             **({"text": {"content": (part.get("text") or {}).get("content") or ""}}
                if part.get("type", "text") == "text" else {})}
            for part in rich or []]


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


def _flat_diff(keys: Iterable[str], before: Mapping[str, Any], after: Mapping[str, Any],
               flat: Callable[[str, Any], Any] = _database_flat) -> dict[str, list[Any]]:
    """{field: [before, after]} for `keys`, each as an answer shows it (`flat`)."""
    return {key: [flat(key, before[key]), flat(key, after[key])] for key in keys}


def _database_holds(key: str, now: Any, sent: Any) -> bool:
    """Whether a field of a database as read holds what was sent, or what was there before:
    a text with its formatting, any other by `_database_same`."""
    if key in ("title", "description"):
        return same_text(sent or [], now or [])
    return _database_same(key, now, sent)


def _untold(written: Iterable[str], before: Mapping[str, Any],
            seen: Mapping[str, Any]) -> list[str]:
    """Which of the icon and the cover among the fields `written` may be, as `seen` now, the
    one that was there `before` the write and may be another (`look_untold`)."""
    return [key for key in LOOKS
            if key in written and look_untold(seen.get(key), before.get(key))]


def _database_same(key: str, now: Any, left: Any) -> bool:
    """Whether two reads of a field of a database, or a read and what was sent, compare as
    the same: as an answer shows them, an icon or a cover by what tells it from another, for
    an answer shows a cover Notion hosts as none."""
    told = look_told if key in LOOKS else partial(_database_flat, key)
    return bool(told(now) == told(left))


def _database_shown(database: dict) -> dict[str, Any]:
    return {"id": database.get("id"), "url": database.get("url"), **{
        key: _database_flat(key, database.get(key))
        for key in (*DATABASE_FIELDS, "in_trash")
    }}


def _plain(title: Any) -> str:
    return "".join(
        part.get("plain_text") or (part.get("text") or {}).get("content") or ""
        for part in title or [] if isinstance(part, dict)
    )


def _not_brought_back(row: sqlite3.Row, before: Mapping[str, Any]) -> str:
    """Why an update_schema_destructive has no revert, and how to go on by hand: all it did, as
    its row says (`schema_plan.says_changes`), and what it holds from before it (`before`)."""
    write_id, after = row["id"], after_of(row)
    changes = after["changes"] if schema_plan.says_changes(after) else []
    ops = {change["op"] for change in changes}
    did = []
    if "remove_options" in ops:
        did.append(f"write {write_id} removed options{_removed_options(row, before)}. An option "
                   "comes back by add_options under its name and colour; the values the pages "
                   "held do not come back by the API")
    if "set_config" in ops:
        held = schema_plan.held_properties(before)
        did.append(f"write {write_id} pointed a relation elsewhere, or made a two-way one "
                   "one-way: the values the pages held, and the other side of a two-way one, do "
                   "not come back by the API — point it back with set_config"
                   + (f" ({ROW_BEFORE})" if any(change["property"] in held for change in changes
                                                if change["op"] == "set_config") else "")
                   + ", then restore the values by hand in Notion (page history)")
    if ops & {"delete_property", "change_type"}:
        did.append(f"write {write_id} deleted a property or changed its type: its values are "
                   "gone from Notion, and only Notion can bring them back — restore the "
                   "property by hand there (page history), then write the schema as it was"
                   + _files_gone(before))
    return ". ".join(did) or (
        f"what write {write_id} did to the schema cannot be read in its journal row: it deleted "
        "a property, changed its type, removed options of it or pointed a relation elsewhere. "
        "The values the pages held do not come back by the API — restore them by hand in Notion "
        "(page history), then write the schema as it was"
        + (f" ({ROW_BEFORE})" if before else "") + _files_gone(before))


def _files_gone(before: Mapping[str, Any]) -> str:
    """What the refusal of a revert says of the files Notion hosted that a schema change lost,
    as its row holds them from before it (`_loses_hosted`): nothing where it lost none."""
    lost = before.get("lost_files") or {}
    held = {name: pages for name, pages in lost.items()
            if isinstance(pages, list) and all(map(_is_lost_page, pages))} \
        if isinstance(lost, dict) else {}
    return (f"; the files Notion hosted are attached again by hand: {_lost_named(held)}"
            if held else "") + (
        "" if held == lost else f"; it lost {'other ' if held else ''}files Notion hosted, and "
        "its journal row does not say which")


def _is_lost_page(page: Any) -> bool:
    return (isinstance(page, dict) and isinstance(page.get("page_id"), str)
            and isinstance(page.get("files"), list)
            and all(isinstance(name, str) for name in page["files"]))


def _removed_options(row: sqlite3.Row, held_before: Mapping[str, Any]) -> str:
    """The options a destructive schema change took away, as its row, which says what it
    changed (`schema_plan.says_changes`), holds them from before (`held_before`):
    `: Property: 'Name' (colour), ...`; then the properties of which it does not hold them all,
    and those of which it does and does not say which went."""
    after = after_of(row)
    before = schema_plan.held_properties(held_before)
    now = schema_plan.held_properties(after)
    parts, lost, unsaid = [], [], []
    for change in after["changes"]:
        if change["op"] != "remove_options":
            continue
        old, left = before.get(change["property"]), now.get(change["property"])
        known = old or left
        name = repr(known["name"]) if known else "a property"
        ids, held = change.get("options"), _options_of(old) or []
        gone = _options_gone(ids, held, old, left)
        if gone:
            parts.append(f"{(old or {}).get('name')}: " + ", ".join(
                f"{o['name']!r} ({o.get('color')})" for o in gone))
        if not held or (ids is not None and len(gone) < len(ids)):
            lost.append(name)
        elif not gone:
            unsaid.append(name)
    what = f"what {' and '.join(lost)} held"
    return (f": {'; '.join(parts)}" if parts else "") + (
        f"; {lost_before(row['id'], what)}" if lost else "") + (
        f"; which of those of {' and '.join(unsaid)} it took, its journal row does not say: "
        f"{ROW_BEFORE} holds all there were" if unsaid else "")


def _options_gone(ids: list[str] | None, held: list[dict], old: dict | None, left: dict | None
                  ) -> list[dict]:
    """The options a change took of those `held` by a property that was `old` before it and
    `left` after: those it names (`ids`). A row of an earlier version names none, and took
    those the property does not hold after; none here where that is not known."""
    if ids is not None:
        return [o for o in held if o["id"] in ids]
    kept = _options_of(left) if old and left and old["type"] == left["type"] else None
    return [] if kept is None else [o for o in held if o["id"] not in {k["id"] for k in kept}]


def _options_of(prop: dict | None) -> list[dict] | None:
    """The options of a property a row holds (`schema_plan.held_properties`); None where the
    row does not say them."""
    if prop is None or prop["type"] not in OPTION_KINDS:
        return None
    return (prop.get(prop["type"]) or {}).get("options")


def _lost_shown(plan: schema_plan.Plan) -> dict[str, Any]:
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


def _record(plan: schema_plan.Plan, left: dict) -> dict[str, Any]:
    """`after_json` of a schema change: the changes, what each property it touched
    holds after, and the title and the icon, all as the answer to the write shows the
    data source (`left`): a read after it may hold an edit made meanwhile. An answer
    without the properties leaves them out; the title or the icon it does not give is
    the one sent."""
    after: dict[str, Any] = {"changes": plan.changes, "properties": {}}
    if _properties(left) is not None:
        after["properties"] = {pid: schema_plan.by_id(left, pid)
                               for pid in plan.before["properties"]}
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
    read, leaves the outcome unknown (`send_write`, sent once)."""
    def send() -> _Sent:
        with before_repeat(client, look, since=since):
            return _Sent(write_call())

    def landed(reason: str) -> _Sent | None:
        lost = said(reason)
        if check is None:
            raise Unknown(f"{lost}; nothing tells whether it landed: read {what}")
        try:
            seen = check.read()
        except Failed as exc:
            raise Unknown(f"{lost} and {what} could not be read to see whether it landed "
                          f"({exc.message})") from None
        done = check.landed(seen)
        if not done and (untold := check.untold(seen)):
            raise Unknown(f"{lost}; {what} does not hold what was sent, and "
                          + hosted_text(untold))
        if whether_landed(done, check.untouched(seen), lost, what):
            return _Sent(seen, lost)
        return None

    def said(reason: str) -> str:
        return f"the answer to the write was lost ({reason})"

    sent = send_write(send, landed, times=1)
    if isinstance(sent, NotLanded):
        raise Failed("notion_error", f"{said(sent.lost)}; {what} is as it was: the write "
                     "did not land when last read")
    return sent
