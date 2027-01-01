"""Where a page is, as Notion has it now and as Trove holds it, and whether a
profile may write there: the collection or the chain of parents a write goes by,
the refusals of a page moved, gone, outside the window or not synced, and the look
taken again before a request is repeated (`Places.held`).
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from functools import partial
from typing import Any, TypeVar

from trove import db, sources, write_protocol
from trove.flatten import page_parent
from trove.notion import (
    LOOKS_MAX,
    REQUEST_S,
    STOPPED,
    NotionClient,
    NotionHTTPError,
    NotionIncomplete,
    NotionUnavailable,
    RateLimited,
    Stopped,
    next_cursor,
)
from trove.profiles import ALL, OP_LEVEL, Profile
from trove.settings import Settings, Source, hyphenated, is_id
from trove.sync import page_values, passes, write, write_area
from trove.sync.pages import (
    before_window,
    database_now,
    flagged_gone,
    is_database,
    same_parent,
    under_held,
)
from trove.sync.write_journal import (
    EarlierLevel,
    Failed,
    Journal,
    allow,
    as_failures,
    before_repeat,
    failure,
    in_trash,
    read,
)
from trove.version import canonical_json
from trove.write_base import Refused
from trove.write_values import page_id_of

T = TypeVar("T")


def template(value: Any) -> dict | None:
    """The `template` of a POST: the data source's default, or a template
    page by its id; None when none is asked."""
    if value is None:
        return None
    if value == "default":
        return {"type": "default"}
    if is_id(value):
        return {"type": "template_id", "template_id": hyphenated(value)}
    raise Refused(
        "invalid_value",
        'template is "default" or the id of a template page of the collection',
    )


def asked_page_id(value: Any, field: str = "page_id") -> str:
    """A page id asked for, read as the read tools read one (`page_id_of`); it
    goes into the path of a request to Notion: nothing else may. One refusal for
    every write."""
    return page_id_of(value, f"{field} must be a page id")


def asked_block_id(value: Any) -> str:
    """A block id asked for, as the API spells it; it goes into the path of a
    request to Notion: nothing else may."""
    if not is_id(value):
        raise Refused("invalid_value", "block_id must be the id of a block, as read_body "
                      "with_ids names it")
    return hyphenated(value)


# How many times at most one write reads Notion up for the page above: as it is first looked
# at, and once more where a later look finds it elsewhere.
_CLIMBS_MAX = 2


# What was read of a chain of parents, by kind and id; None where it cannot be read.
_Links = dict[tuple[str, str], dict | None]


class NoTimeToAsk(Failed):
    """Notion was not asked: the call would have no time for all it may ask of it after."""

    def __init__(self) -> None:
        super().__init__("notion_error", "the call has no time left to ask Notion")


class Above:
    """The pages above what one write changes, whose bodies name it (`Journal.under`), as the
    last look before its request finds them: each look says where the page or the database
    stands (`at`, `of_source`), and what is new goes into the row, before the request does.
    One found by an earlier look stays beside it: its body is read once for nothing.
    `arrived`: when the call came.

    What the write read before those reads is old by then, however they ended: they make the
    look it declares due (`NotionClient.look_due`), for the last read before the request to be
    of what is written. That look asks for no more where it finds the page or the database in
    the same place, or asks before it reads what is written (`before_source`), and none does
    past `_CLIMBS_MAX`, so the looks come to an end wherever a person moves it meanwhile."""

    def __init__(self, places: Places, client: NotionClient, journal: Journal,
                 arrived: float) -> None:
        self._places, self._client, self._journal = places, client, journal
        self._arrived = arrived
        self._parent: Mapping[str, Any] | None = None
        self._source: Mapping[str, Any] | None = None
        self._unread: Mapping[str, Any] | None = None  # the database `before_source` could not
        self._climbs = 0
        self._row: dict[str, Any] = {}

    def at(self, parent: Mapping[str, Any]) -> None:
        """What the write changes stands under `parent`, as Notion names a parent."""
        self._at(parent, self._client.asked())

    def of_source(self, data_source: Mapping[str, Any]) -> None:
        """It is the database that holds `data_source`, one read from Notion, which does not
        say where that stands: the database is read for it, unless `before_source` read that
        one for this look."""
        if self._source is not None and parent_of(self._source) == parent_of(data_source):
            return
        self._source, self._parent = data_source, None
        self._read_database(data_source)

    def before_source(self) -> None:
        """The data source given last (`of_source`) is about to be read again: its database is
        read first, for where it stands now. Each look does so, until a read of it fails: that
        one is asked for no more, another the data source is found in still is."""
        if self._source is not None and parent_of(self._source) != self._unread:
            self._read_database(self._source, ahead=True)

    def _read_database(self, data_source: Mapping[str, Any], *, ahead: bool = False) -> None:
        if self._climbs == _CLIMBS_MAX:
            return
        asked = self._client.asked()
        parent = self._places.database_stands(data_source, self._arrived)
        if parent is not None:
            self._at(parent, asked, ahead=ahead)
            return
        if ahead:
            self._unread = parent_of(data_source)
            return
        self._climbs = _CLIMBS_MAX
        self._due_since(asked)

    def _at(self, parent: Mapping[str, Any], asked: int, *, ahead: bool = False) -> None:
        """`asked`: the client's count of requests before those made for `parent`. `ahead`:
        what is written is read after them, so they make no look due."""
        if parent == self._parent:
            return
        self._parent = parent
        holder: Mapping[str, Any] = {}
        if self._climbs < _CLIMBS_MAX:
            holder = self._places.page_above(parent, self._arrived)
            self._climbs += self._client.asked() != asked
            if not ahead:
                self._due_since(asked)
        row = self._journal.under(parent, holder)
        if row != self._row:
            self._journal.update(after_json=canonical_json(row))
            self._row = row

    def _due_since(self, asked: int) -> None:
        """A look is due where Notion was asked for anything since its count `asked`."""
        if self._client.asked() != asked:
            self._client.look_due()


class Places:
    """The places of pages as Notion and Trove have them, and the profile's right to
    each: what every write of a page asks before it is sent, and before it is sent
    again."""

    def __init__(self, conn: sqlite3.Connection, client: NotionClient,
                 settings: Settings) -> None:
        self._conn = conn
        self._client = client
        self._settings = settings

    def templates(self, source: Source, after: str | None) -> tuple[list[dict], str | None]:
        """One page of the templates of a collection, as Notion answers it, and the
        cursor of the next one (None after the last)."""
        try:
            answer = self._client.list_templates(source.data_source_id, after)
            cursor = next_cursor(answer, after)
        except (NotionHTTPError, RateLimited, NotionUnavailable, NotionIncomplete,
                Stopped) as exc:
            raise failure(exc) from None
        listed = answer.get("templates")
        if not isinstance(listed, list) or not all(isinstance(t, dict) for t in listed):
            raise Failed("notion_error", "the templates answer holds no list of templates")
        return listed, cursor

    def of_collection(self, source: Source, template: dict | None) -> None:
        """A template named by its id is one of the templates of `source`, as
        list_templates lists them; another is refused before anything is written."""
        if template is None or template.get("type") != "template_id":
            return
        wanted = template["template_id"]
        cursor: str | None = None
        while True:
            listed, cursor = self.templates(source, cursor)
            if any(isinstance(t.get("id"), str) and is_id(t["id"])
                   and hyphenated(t["id"]) == wanted for t in listed):
                return
            if cursor is None:
                raise Refused(
                    "invalid_value",
                    f"template {wanted} is not one of the templates of collection "
                    f"{source.name!r}: list_templates gives them",
                )

    def stored(self, page_id: str) -> tuple[Source, sqlite3.Row]:
        """The page's collection and row as Trove holds them; when it holds none, refused
        as `not_stored` says. One the sync marked gone (`gone_at`) is given as any other: the
        page as Notion has it now says whether it is in the trash, to a profile that holds
        its place alone, and it may be out of it again."""
        row = self._conn.execute(
            "SELECT p.*, d.collection, d.schema_json FROM pages p "
            "JOIN data_sources d ON d.id = p.data_source_id "
            "WHERE p.id = ?",
            (page_id,),
        ).fetchone()
        if row is None:
            raise self.not_stored(page_id)
        return self.synced(row["collection"]), row

    def synced(self, name: str) -> Source:
        """The collection of that name; refused when the sync has none, as where
        `[sync] exclude` leaves it out, `pages` too."""
        source = sources.named(self._conn, self._settings, name)
        if source is None:
            raise Refused("unknown_collection", f"collection {name!r} is not synced")
        return source

    def not_stored(self, page_id: str, made: str | None = None) -> Refused:
        """Why Trove holds no row of the page. A window leaves no trace of a page it cut:
        where a collection has one, the page is read once to tell, `outside_window` for a
        page older than the window of its collection; else `unknown_collection`. `made`:
        what to say of a page a write made, unless the read shows why it is not held."""
        unknown = Refused("unknown_collection",
                          f"page {page_id} is not in Trove: no collection it syncs holds it")
        # The id goes into the path of a request to Notion: nothing else may.
        if not is_id(page_id) or not passes.windows_of(self._conn, self._settings, db.utc_now()):
            return Refused("unknown_collection", made) if made is not None else unknown
        try:
            page = self._read_link("page", page_id)
        except Failed as exc:
            return Refused("unknown_collection", f"page {page_id} is not in Trove, and it could "
                           f"not be read to tell why ({exc.message})")
        if page is None or is_database(page) or flagged_gone(page):
            return unknown
        pages = sources.named(self._conn, self._settings, db.PAGES)
        if made is not None and pages is not None and passes.left_source(page, pages) is False:
            return Refused("unknown_collection", made)  # the pass of `pages` brings it
        ds_id = parent_of(page).get("data_source_id")
        source = sources.of_data_source(self._conn, self._settings, ds_id) if ds_id else None
        if source is None:
            return unknown
        window = passes.window_of(self._settings, source, db.utc_now())
        if window is None or not before_window(page, *window):
            return Refused("unknown_collection", made or (
                f"page {page_id} is in {source.name!r}, but Trove has not read it yet"
                f"{self._why_not_read(source, page)}"))
        name, prop = next((n, p) for n, p in page["properties"].items() if p["id"] == window[0])
        return Refused(
            "outside_window",
            f"page {page_id} is in {source.name!r}, which Trove keeps for the last "
            f"{source.window_days} days by {name!r} (window_days in trove.toml); its {name} is "
            f"{prop['date']['start']}. To write it through Trove, raise window_days of this "
            "source, or delete window_days and window_field to keep it whole, then restart "
            "trove-sync and the server",
        )

    def _why_not_read(self, source: Source, page: dict) -> str:
        """What keeps the passes of `source` from reading `page`, which is in it, and
        what to do: the window field as the page itself has it, the stored schema
        may be older; then the last pass, where it failed."""
        field_id = source.window_field
        unusable = passes.window_usable(page, field_id) if field_id is not None else None
        if unusable is not None:
            return (f": its {unusable}, so the sync reads only the pages edited since. Name a date "
                    "field in window_field of this source in trove.toml, or delete window_days "
                    "and window_field to keep it whole, then restart trove-sync and the server")
        row = self._conn.execute(
            "SELECT attempt_error, full_error FROM sync_state WHERE collection = ?",
            (source.name,)).fetchone()
        for which, error in (("pass", row and row["attempt_error"]),
                             ("full pass", row and row["full_error"])):
            if error and error != STOPPED:
                return (f": its last {which} failed ({error}); "
                        "retry after a pass that ends without an error")
        return "; retry after the next sync pass"

    def in_collection(self, journal: Journal | None, profile: Profile, parent: Any,
                      *, level: str = OP_LEVEL["create_page"]) -> Source:
        """The collection a page is made in or moved to, and the profile's level on it."""
        if (
            not isinstance(parent, dict)
            or set(parent) != {"collection"}
            or not isinstance(parent["collection"], str)
        ):
            raise Refused(
                "invalid_value",
                'parent must be {"collection": "<name>"} or {"page_id": "<id>"}',
            )
        source = self.synced(parent["collection"])
        name = source.name
        if sources.is_pages(source):
            raise Refused(
                "invalid_value",
                f"a page outside databases is made under a page: parent "
                f'{{"page_id": "<id>"}}, not the collection {name!r}',
            )
        if journal is not None:
            journal.note(collection=name)
        allow(profile, level, name)
        return source

    def under_page(
        self, journal: Journal | None, profile: Profile, request: Mapping[str, Any],
        parent_id: Any, *, level: str = OP_LEVEL["create_page"],
    ) -> tuple[Source, dict]:
        """A page made under a page is a page outside databases (under a row
        too): Trove must hold the parent, and the profile must
        hold the parent's place. No idempotency key: the look after a lost answer
        is through a collection."""
        parent_id = asked_page_id(parent_id, "parent.page_id")
        if request.get("idempotency_key") is not None:
            raise Refused(
                "invalid_value",
                "idempotency_key is taken only with a collection parent: a page under a "
                "page cannot be looked for after a lost answer",
            )
        self.stored(parent_id)
        source = self.synced(db.PAGES)
        if journal is not None:
            journal.note(collection=source.name)
        self.allow_page(profile, level, parent_id)
        return source, {"page_id": parent_id}

    def database_parent(self, profile: Profile, parent_id: Any) -> str:
        """The page a new database is made under: one Trove holds, within the
        profile's admin over `*` or a page:<id> above it — `pages` is pages outside
        databases, not a new collection."""
        parent_id = asked_page_id(parent_id, "parent.page_id")
        self.stored(parent_id)
        self.allow_page(profile, OP_LEVEL["create_database"], parent_id, every=ALL)
        return parent_id

    def allow_page(self, profile: Profile, level: str, page_id: str, *,
                   every: str = db.PAGES) -> None:
        """Refused `forbidden` unless the profile's area holds the page outside databases
        `page_id`, one another is put under: read last where pages above it are
        (`_read_last`). In the trash it is refused too, once the rights were found. `every` as
        in `write_area.refusal`."""
        page = self._read_last(page_id, None, lambda page: self._climb(
            profile, level, page_id, page, every=every))
        if flagged_gone(self._target(page_id) if page is None else page):
            raise in_trash(page_id)

    def _read_last(self, page_id: str, page: dict | None,
                   climb: Callable[[dict | None], dict | None]) -> dict | None:
        """The page as last read, held to what `climb` asks of it, which may read Notion up from
        it: up to `write_area.MAX_DEPTH` reads, and what a person did meanwhile is not in the
        page read before them. So it is read again after them, and goes by that read: under the
        same parent the rights found hold; under another `climb` is taken anew from there,
        `LOOKS_MAX` times in all. `climb` is given `page`, None where it was not read, and gives
        the page it went up from, None where it had no need of it: neither then has this."""
        for _look in range(LOOKS_MAX):
            asked = self._client.asked()
            began = climb(page)
            # Of a page not read before, the first read is its own.
            if began is None or self._client.asked() == asked + (page is None):
                return began
            page = self._target(page_id)
            if parent_of(page) == parent_of(began):
                return page
        raise failure(NotionUnavailable(f"page {page_id} was moved during each of {LOOKS_MAX} "
                                        "looks at where it is"))

    def _climb(self, profile: Profile, level: str, page_id: str, page: dict | None, *,
               every: str = db.PAGES, links: _Links | None = None) -> dict | None:
        """Refused `forbidden` as `allow_page` says: each link of the chain read once, the page
        itself not again when it was read (`page`). The page it went up from, None where it was
        not read: the rights hang on nothing above it. `links`: those read by one look at the
        page for another level already, and so for this one."""
        cache: _Links = {} if links is None else links
        if page is not None:
            cache["page", page_id] = page

        def read(kind: str, oid: str) -> dict | None:
            if (kind, oid) not in cache:
                seen = self._read_link(kind, oid)
                if (kind, oid) == ("page", page_id) and seen is not None and is_database(seen):
                    raise _a_database(page_id)  # the area is of pages: only the links above
                cache[kind, oid] = seen
            return cache[kind, oid]

        why = write_area.refusal(profile, level, page_id, read, every=every)
        if why is not None:
            raise Refused("forbidden", why)
        return cache.get(("page", page_id))

    def allow_held(self, profile: Profile, level: str, source: Source, page_id: str) -> dict:
        """The page read, and returned for the write to take: refused
        `forbidden` unless the profile holds `level` where Notion has it now — its
        collection, or outside databases its place, read up its chain — and
        `version_conflict` when that is not where Trove holds it: a move the sync
        has not seen yet. A profile with no way to hold the place Trove holds it in
        is refused before the read: the page is written only there."""
        if self.outside_rows(source, page_id):
            why = write_area.nowhere(profile, level, page_id)
            if why is not None:
                raise Refused("forbidden", _no_row(profile, level, source, page_id, why))
        else:
            allow(profile, level, source.name)
        return self.at_place(profile, level, page_id, source)

    def above(self, journal: Journal, arrived: float) -> Above:
        """The pages above what the write of `journal` changes, its call come at `arrived`."""
        return Above(self, self._client, journal, arrived)

    def page_above(self, parent: Mapping[str, Any], arrived: float) -> dict:
        """The page whose body the block `parent`, as Notion names a parent, is in, named as
        a parent too (`Journal.under`); {} for a parent that is no block, where the sync keeps
        no bodies, and where it is not known (`write_area.page_of`). The write it is asked for
        goes on without it: each block is asked for once, with no wait after a 429 or a
        failure, and only where the call, which came at `arrived`, would have time for all a
        call may ask of Notion were that read to hang (`write_protocol.past_answer`)."""
        block_id = parent.get("block_id")
        if (not self._settings.bodies.enabled or parent.get("type") != "block_id"
                or not isinstance(block_id, str)):
            return {}
        page_id = write_area.page_of(
            block_id,
            lambda oid: self.asked_once(partial(self._client.get_block, oid), arrived),
            write_area.MAX_DEPTH)
        return {} if page_id is None else {"page_id": page_id}

    def database_stands(self, data_source: Mapping[str, Any], arrived: float) -> dict | None:
        """The parent of the database that holds `data_source`, one read from Notion, as Notion
        names it: the database is read for it, by the rule of a block in `page_above`. None
        where it is not known, or the sync keeps no bodies."""
        parent = parent_of(data_source)
        db_id = parent.get("database_id")
        if (not self._settings.bodies.enabled or parent.get("type") != "database_id"
                or not isinstance(db_id, str)):
            return None
        database = self.asked_once(partial(self._client.get_database, db_id), arrived)
        return None if database is None else parent_of(database)

    def asked_once(self, ask: Callable[[], T], arrived: float,
                   rest: float = write_protocol.CALL_SECONDS_MAX) -> T | None:
        """What `ask` gives of Notion, asked for as `page_above` says; None where it is not.
        `rest`: the seconds of what the call may ask of Notion after it."""
        try:
            return self._ask_once(ask, arrived, rest)
        except Failed:
            return None

    def _ask_once(self, ask: Callable[[], T], arrived: float, rest: float) -> T:
        """`asked_once`, which says why it was not told (`failure`, `NoTimeToAsk`)."""
        if write_protocol.past_answer(time.monotonic() - arrived, REQUEST_S + rest, 1.0):
            raise NoTimeToAsk
        with as_failures(), self._client.raising_429(repeat_s=0):
            return ask()

    def _parent_held(self, page_id: str) -> str | None:
        """The parent Trove holds the page under (`pages.parent_json`)."""
        row = self._conn.execute(
            "SELECT parent_json FROM pages WHERE id = ?", (page_id,)).fetchone()
        return None if row is None else row[0]

    def outside_rows(self, source: Source, page_id: str) -> bool:
        """Whether the page, which Trove holds in `source`, is no row of a database: one
        of `pages`, or a page under a row of a wiki database, which its collection holds
        to be read. The right to a collection is one to its rows alone."""
        return sources.is_pages(source) or _elsewhere(self._parent_held(page_id))

    @contextmanager
    def held(self, profile: Profile, level: str, source: Source, page_id: str, *,
             now: Callable[[], Profile] | None = None,
             ) -> Iterator[tuple[dict, Callable[[str], None]]]:
        """The page as `allow_held` reads it, for a write sent inside: its place is
        looked at again, the page read anew, before each time a request of the write
        is sent again after a 429, and before any request once the client paused
        since, or read as long as that (`NotionClient.look_if_paused`). With it, `admit`: a write
        that finds it needs another level too asks for it there, `forbidden` where the
        profile does not hold it (`EarlierLevel` where that is of a level it goes by already),
        and from then on the look holds the page to that level as well. What was read before
        the pages above it are read for that level is old by then: a look is due after them
        (`NotionClient.look_due`).

        Whatever was read since, the page is read once more right before the first request that
        writes (`last` of `NotionClient.before_repeat`), one request: under the parent it had
        when its place was looked at, what was found of that place holds; under another the
        whole look is due. In the trash it is refused then, and at a look before a repeat: a
        write that puts the page itself in the trash, or takes it out, declares its own look in
        place of both.

        A read inside of the body, which finds the page in the trash, looks at the page's place
        before it says so (`body_read.cut_by_trash`).

        `now`: the profile as each later look is to go by it, asked before that look; None: the
        call goes to its end by the one it began with."""
        since = self._client.pauses()
        live = self.allow_held(profile, level, source, page_id)
        levels = [level]
        seen, asked_at = live, self._client.asked()

        def admit(needed: str) -> None:
            if needed in levels:
                return
            asked, links = self._client.asked(), _Links()
            self._allow_live(profile, needed, page_id, live, links)
            if self._client.asked() != asked:
                # All that a look at every level reads above the page, no more and no less:
                # what this took is the price of that look (`body_write.admit_trash`).
                for each in levels:
                    try:
                        self._allow_live(profile, each, page_id, live, links)
                    except Refused as exc:
                        raise EarlierLevel(
                            exc.code, f"the call takes level {each} on the page, and {needed} "
                            f"with it; {exc.message}; nothing was written: call by a profile "
                            "that holds both") from None
                self._client.look_due()
            levels.append(needed)

        def look() -> None:
            nonlocal seen, asked_at
            seen = place()
            asked_at = self._client.asked()
            stands(seen)

        def place() -> dict:
            return self.at_place(profile if now is None else now(), level, page_id, source,
                                 also=levels[1:])

        def last() -> None:
            nonlocal seen, asked_at
            if self._client.asked() != asked_at:
                page = self._target(page_id)
                asked_at = self._client.asked()
                if parent_of(page) != parent_of(seen):
                    self._client.look_due()
                    return
                seen = page
            stands(seen)

        def stands(page: dict) -> None:
            if flagged_gone(page):
                raise in_trash(page_id)

        with before_repeat(self._client, look, since=since, last=last), \
                self._client.placed(place):
            yield live, admit

    def at_place(self, profile: Profile, level: str, page_id: str, source: Source,
                 seen: dict | None = None, *, under: dict | None = None,
                 also: Sequence[str] = ()) -> dict:
        """The page, where the profile holds `level`, and each level of `also` before it
        (`forbidden`), and where Trove holds it (`version_conflict`), in that order: the one
        check of its place, before the first request and before each repeat. What it gives is
        the last read, after those of the pages above it (`_read_last`), each read once for all
        the levels: the version and all else the write goes by are to be looked at in that.
        `seen`: the page as just read, if it was. `under`: the Notion parent it must be under,
        in place of where Trove holds it: a move names the parent the page leaves, and pages
        outside databases are one collection to Trove."""
        def climb(page: dict | None) -> dict:
            assert page is not None  # `_read_last` was given one
            links = _Links()
            for each in also:
                self._allow_live(profile, each, page_id, page, links)
            self._allow_at(profile, level, page_id, source, page, links)
            return page

        page = self._read_last(page_id, self._target(page_id) if seen is None else seen, climb)
        assert page is not None
        if under is None:
            self._not_moved(page, source, page_id)
        elif not same_parent(page_parent(parent_of(page)), page_parent(under)):
            raise Refused("version_conflict", f"page {page_id} was moved since: it is now "
                          f"{place_text(self.named(parent_of(page)))}; {page_values.READ_AGAIN}")
        return page

    def read_again(self, profile: Profile, level: str, page_id: str, source: Source, page: dict,
                   *, under: dict | None = None) -> dict:
        """`page`, as `at_place` gave it, read again after other reads: under the same parent
        what was found of its place holds. Under another its place is looked at anew (`under` as
        there), and what those other reads told is old by then: a whole look is due
        (`NotionClient.look_due`)."""
        now = self._target(page_id)
        if parent_of(now) == parent_of(page):
            return now
        self._client.look_due()
        return self.at_place(profile, level, page_id, source, now, under=under)

    def _allow_at(self, profile: Profile, level: str, page_id: str, source: Source,
                  page: dict, links: _Links) -> None:
        """`_allow_live` of a page Trove holds in `source`, which the refusal names where the
        page left it for a place of pages outside databases."""
        try:
            self._allow_live(profile, level, page_id, page, links)
        except Refused as exc:
            parent = parent_of(page)
            if exc.code != "forbidden" or sources.is_pages(source) \
                    or parent.get("type") == "data_source_id":
                raise
            # The collection and the place are told only to a profile that holds the
            # collection: a revert of a move takes no look at it first (`PageMoves.move`).
            try:
                allow(profile, level, source.name)
            except Refused:
                raise exc from None
            if self.outside_rows(source, page_id):
                raise Refused("forbidden", _no_row(profile, level, source, page_id,
                                                   exc.message)) from None
            raise Refused("forbidden", f"page {page_id} is held in collection "
                          f"{source.name!r}, but Notion has it "
                          f"{place_text(self.named(parent))}, in no collection Trove "
                          f"syncs, so it is taken for a page outside databases: "
                          f"{exc.message}") from None

    def _not_moved(self, page: dict, source: Source, page_id: str) -> None:
        """`version_conflict` unless Notion has the page where Trove holds it: in the
        collection, or, of a page a collection holds that is no row of it
        (`outside_rows`), under the same parent."""
        held = self._parent_held(page_id)
        there = (under_held(page, held)
                 if _elsewhere(held) and not sources.is_pages(source)
                 else passes.left_source(page, source) is False)
        if not there:
            raise Refused("version_conflict", f"page {page_id} is not where Trove holds it: "
                          f"it is now {place_text(self.named(parent_of(page)))}; "
                          "wait for the sync")

    def _read_link(self, kind: str, oid: str) -> dict | None:
        """One link of a chain of parents; None when the integration cannot read it
        (404, 403: not shared with it). A page as `_as_row` tells it; the block of one
        that is a wiki database now, which has the database's parent."""
        get = {"page": self._page_or_database, "block": self._client.get_block,
               "data_source": self._client.get_data_source,
               "database": self._client.get_database}[kind]
        seen: dict | None = read(get, oid, unreadable_none=True)
        return self._as_row(seen) if kind == "page" and seen is not None else seen

    def _page_or_database(self, page_id: str) -> dict:
        """The page; the block of one that is a wiki database now (`database_now`). Where
        the block does not say so, or cannot be read, the refusal of the page stands."""
        try:
            return self._client.get_page(page_id)
        except NotionHTTPError as exc:
            try:
                block = database_now(self._client.get_block, page_id, exc)
            except (NotionHTTPError, NotionUnavailable, RateLimited):
                block = None
            if block is None:
                raise
            return block

    def _target(self, page_id: str) -> dict:
        """The page a write is for, as `get` reads it; refused where it is a wiki
        database now."""
        page: dict = read(self._page_or_database, page_id)
        if is_database(page):
            raise _a_database(page_id)
        return self._as_row(page)

    def _allow_live(self, profile: Profile, level: str, page_id: str, page: dict,
                    links: _Links) -> None:
        """Refused `forbidden` unless the profile holds `level` where Notion has the
        page: its collection, or for a page outside databases its place. `page`: the
        page as read now, not read again up the chain; `links` as in `_climb`."""
        parent = parent_of(page)
        if parent.get("type") != "data_source_id":
            self._climb(profile, level, page_id, page, links=links)
            return
        source = sources.of_data_source(self._conn, self._settings,
                                        str(parent.get("data_source_id")))
        if source is None:
            raise Refused("unknown_collection", f"page {page_id} is in data source "
                          f"{parent.get('data_source_id')}, which Trove does not sync")
        allow(profile, level, source.name)

    def named(self, parent: dict) -> dict:
        """A Notion parent as the answers name it: a collection by its name."""
        kind = parent.get("type")
        if kind == "data_source_id":
            source = sources.of_data_source(self._conn, self._settings,
                                            str(parent.get("data_source_id")))
            if source is not None:
                return {"collection": source.name}
        if kind in ("data_source_id", "page_id", "block_id"):
            return {kind: parent.get(kind)}
        if kind == "workspace":
            return {"workspace": True}
        return {"parent": parent}

    def get(self, page_id: str) -> dict:
        return self.get_at(page_id)[0]

    def get_at(self, page_id: str) -> tuple[dict, str | None]:
        """The page, and when its answer came (`NotionClient.received_at`): its database
        may be read after it (`_as_row`)."""
        page: dict = read(self._client.get_page, page_id)
        at = self._client.received_at()
        return self._as_row(page), at

    def gone(self, page_id: str, *, arrived: float, rest: float) -> bool:
        """Whether Notion says that a page is in the trash: a row of Trove marked gone may be
        of one that only left what the sync reads. False where it is not told: the write it is
        asked after is done, and goes on without it."""
        try:
            return self.trashed(page_id, arrived=arrived, rest=rest) is True
        except Failed:
            return False

    def trashed(self, page_id: str, *, arrived: float, rest: float) -> bool | None:
        """`gone`, for a caller that tells its answers apart: whether the page is in the trash,
        None where Notion finds no such page. `Failed` where it is not told (`read_once`)."""
        page = self.read_once(page_id, arrived=arrived, rest=rest)
        return None if page is None else flagged_gone(page)

    def read_once(self, page_id: str, *, arrived: float,
                  rest: float = write_protocol.CALL_SECONDS_MAX) -> dict | None:
        """A page beside the one written, for what it says of itself; None where Notion finds no
        such page (deleted for good, or closed to the integration: it says the same of both).
        `Failed` where it is not told, asked as `_ask_once` asks."""
        try:
            return self._ask_once(partial(self._client.get_page, page_id), arrived, rest)
        except Failed as exc:
            if exc.status == 404:
                return None
            raise

    def _as_row(self, page: dict) -> dict:
        """The page as read, a row of a database named by the data source Trove
        syncs of it. Notion names the parent of a row of a wiki database by the
        database (`database_id`), of any other by its data source: such a page is
        a row of that collection, not a page outside databases. Unchanged when the
        database cannot be read, has more than one data source (the row may be in
        one Trove does not sync), or Trove does not sync its one: its place is then
        not told."""
        parent = parent_of(page)
        db_id = parent.get("database_id")
        if parent.get("type") != "database_id" or not isinstance(db_id, str) or not db_id:
            return page
        database = self._read_link("database", db_id) or {}
        listed = database.get("data_sources") or []
        if len(listed) != 1 or not isinstance(listed[0], dict):
            return page
        source = sources.of_data_source(self._conn, self._settings, str(listed[0].get("id")))
        if source is None:
            return page
        return {**page, "parent": {"type": "data_source_id", "database_id": db_id,
                                   "data_source_id": source.data_source_id}}


def _a_database(page_id: str) -> Refused:
    return Refused("invalid_value", f"{page_id} is a database, not a page")


def _elsewhere(parent_json: str | None) -> bool:
    """Whether the parent Trove holds a page under (`pages.parent_json`) is never a data
    source (`write.ELSEWHERE`). A query of a wiki database gives the pages under its rows
    as well: of a collection to read, and no rows of it. False where no parent is held."""
    return (parent_json is not None
            and json.loads(parent_json).get("type") in write.ELSEWHERE)


def _no_row(profile: Profile, level: str, source: Source, page_id: str, why: str) -> str:
    """The refusal `why` of a page that is no row, with what the profile's right to the
    collection that holds it gives; told only to a profile that has it."""
    if sources.is_pages(source) or not profile.covers(level, source.name):
        return why
    return (f"page {page_id}, held in collection {source.name!r}, is no row of it but a page "
            f"under a page, and the right to a collection is one to its rows alone: {why}")


def parent_of(page: Mapping[str, Any]) -> dict:
    """The Notion parent of the page, database or data source as read; {} when it names none."""
    parent = page.get("parent")
    return parent if isinstance(parent, dict) else {}


def place_text(place: dict) -> str:
    if "collection" in place:
        return f"in collection {place['collection']!r}"
    if place.get("workspace") is True:
        return "at the top of the workspace"
    kind, value = next(iter(place.items()))
    return f"under {kind} {value}"
