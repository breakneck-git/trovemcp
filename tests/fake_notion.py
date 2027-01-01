"""A fake Notion that answers real HTTP on 127.0.0.1.

It speaks the slice of the API the sync reads — data source queries, search,
and page, data source and property item reads — and two writes: PATCH of a
page's properties and icon (patch-page) and POST of a new page in a data
source, with paragraphs for its body (post-page), each answered with
the page object. Any other
method or path is a 400 `validation_error`, so a client that wanders off that
path fails loudly. Every id and value is invented.
"""

from __future__ import annotations

import base64
import copy
import email.utils
import hashlib
import json
import math
import mimetypes
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Self
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit
from zoneinfo import ZoneInfo

from trove.write_base import kept_text, units

MAX_PAGE_SIZE = 100
# A property item list comes in pages of 100 when no page_size is asked for
# (live Notion 2026-03-11, measured).
PROPERTY_PAGE_SIZE = 100
# What Notion says of an edit of a block in the trash, and of a page there (seen live).
_ARCHIVED = "Can't edit block that is archived. You must unarchive the block before editing."


class _Rejected(Exception):
    def __init__(self, status: int, code: str | int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _whole_minute(stamp: str) -> str:
    """A created_time or last_edited_time as Notion gives it: to the minute."""
    return stamp[:16] + ":00.000Z"


def _when(text: str) -> datetime:
    """A date or date-time as an aware datetime; a bare date is midnight UTC."""
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _compare(op: str, have: str | None, want: Any) -> bool:
    if op == "is_empty":
        return have is None
    if op == "is_not_empty":
        return have is not None
    if have is None:
        return False
    if op == "on_or_after":
        return _when(have) >= _when(want)
    if op == "on_or_before":
        return _when(have) <= _when(want)
    raise _Rejected(400, "validation_error", f"unsupported date condition {op!r}")


def _matches(page: dict, flt: dict) -> bool:
    if "and" in flt:
        return all(_matches(page, part) for part in flt["and"])
    if "or" in flt:
        return any(_matches(page, part) for part in flt["or"])
    if flt.get("timestamp") in ("last_edited_time", "created_time"):
        stamp = flt["timestamp"]
        ((op, want),) = flt[stamp].items()
        return _compare(op, page[stamp], want)
    if "property" in flt and "date" in flt:
        # A filter names a property by its name or by its id.
        prop: dict[str, Any] = next(
            (p for name, p in page["properties"].items()
             if flt["property"] in (name, p.get("id"))),
            {},
        )
        value = prop.get("date")
        have = value["start"] if value else None
        ((op, want),) = flt["date"].items()
        return _compare(op, have, want)
    if "property" in flt and "files" in flt:
        prop = next(
            (p for name, p in page["properties"].items()
             if flt["property"] in (name, p.get("id"))),
            {},
        )
        ((op, want),) = flt["files"].items()
        if op not in ("is_empty", "is_not_empty") or want is not True:
            raise _Rejected(400, "validation_error", f"unsupported files condition {op!r}")
        return bool(prop.get("files")) == (op == "is_not_empty")
    raise _Rejected(400, "validation_error", "unsupported filter")


def _incomplete(reason: str | None) -> dict:
    """The `request_status` of a cut answer; with no reason, none is named."""
    status = {"type": "incomplete"}
    return status if reason is None else {**status, "incomplete_reason": reason}


def _sorted(rows: list[dict], sorts: Any) -> list[dict]:
    """The rows in the order `sorts` asks, those equal by it by the edit time; with
    none, by the edit time: Notion promises no order then. The timestamps are the
    sorts known here; any other is refused, not passed over."""
    if not isinstance(sorts, list):
        raise _Rejected(400, "validation_error", "sorts should be an array")
    rows = sorted(rows, key=lambda p: (p["last_edited_time"], p["id"]))
    for sort in reversed(sorts):
        if (
            not isinstance(sort, dict) or set(sort) != {"timestamp", "direction"}
            or sort["timestamp"] not in ("created_time", "last_edited_time")
            or sort["direction"] not in ("ascending", "descending")
        ):
            raise _Rejected(400, "validation_error", f"unsupported sort {sort!r}")
        by = sort["timestamp"]
        # A page served without the time (`drop_key`) counts as the oldest.
        rows = sorted(rows, key=lambda p: p.get(by) or "",
                      reverse=sort["direction"] == "descending")
    return rows


def _check_filter(flt: dict, schema: dict) -> None:
    """Refuse a filter on a property the schema lacks or types otherwise, as Notion does."""
    for part in flt.get("and", []) + flt.get("or", []):
        _check_filter(part, schema)
    if "property" not in flt:
        return
    prop = next(
        (p for name, p in schema.items() if flt["property"] in (name, p.get("id"))), None
    )
    if prop is None:
        raise _Rejected(
            400, "validation_error",
            f"Could not find property with name or id: {flt['property']}",
        )
    kind = next(k for k in flt if k != "property")
    if prop.get("type") != kind:
        raise _Rejected(
            400, "validation_error",
            f"database property {prop.get('type')} does not match filter {kind}",
        )


class FakeNotion:
    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self.requests: list[tuple[str, str, Any, dict[str, str]]] = []
        # How many bytes of JSON each of them brought.
        self.lengths: list[int] = []
        # Set by a test that sends a request Trove would not: one of more than
        # TROVE_BYTES_LIMIT otherwise fails it, whatever it is about (`__exit__`).
        self.takes_longer = False
        # When `clock` is given, the time of each request on that clock.
        self.request_times: list[float] = []
        self._clock = clock
        # When set, the moment each answer's Date header names, as Notion's
        # clock says it; None: the real time.
        self.date: Callable[[], datetime | str] | None = None
        # A verified value whose end is before this moment is stored `expired`,
        # as Notion turns it by the clock; None, never.
        self.expires_before: datetime | None = None
        self._sources: dict[str, dict] = {}
        self._databases: dict[str, dict] = {}
        # POST /v1/databases answers {object, id} alone, as the API allows.
        self.partial_database_answer = False
        self._views: dict[str, dict] = {}
        self._made_props = 0
        # The templates of each data source, as GET .../templates lists them.
        self._templates: dict[str, list[dict]] = {}
        self._custom_emojis: dict[str, dict] = {}
        self._pages: dict[str, dict] = {}
        # Blocks that are not pages, by id: only their parent is kept.
        self._blocks: dict[str, dict] = {}
        self._trashed_blocks: dict[str, dict] = {}
        self._on_update: list[tuple[Callable[[dict], object], bool]] = []
        # Where each trashed block stood: its parent; restore puts it at the end of it.
        self._trashed_from: dict[str, str] = {}
        # Comments, oldest first: each one's `parent` a page or a block.
        self._comments: list[dict] = []
        self._children: dict[str, list[dict]] = {}
        self._append_answers: list[list[str]] = []
        self._block_seq = 0
        self._items: dict[tuple[str, str], list[dict]] = {}
        self._failures: list[dict] = []
        # Data source -> the most rows a query of it gives, and the reason it says.
        self._limits: dict[str, tuple[int, str | None]] = {}
        # Data sources whose queries come in an order of their own, whatever is asked.
        self._unsorted: set[str] = set()
        # Data sources whose database is a wiki (`make_wiki`).
        self._wikis: set[str] = set()
        self._cursorless = False
        self._flagless = False
        self._resultless = False
        self._cut_lists = False
        self._databases_named = False
        self._stale: dict[str, tuple[dict, int]] = {}
        self._hidden: set[str] = set()
        # Pages a relation may name, and no test reads (`elsewhere`).
        self._elsewhere: set[str] = set()
        self._deleted: set[str] = set()
        # Data sources search does not return (search gives no complete inventory).
        self._unsearchable: set[str] = set()
        # Search answers with partial data sources: id and properties only,
        # and partial pages: id only.
        self._partial_search = False
        self._partial_pages: set[str] = set()
        # Search gives so many results and marks its answers incomplete: the most it
        # gives (None: all there are) and the reason it says.
        self._search_cut: tuple[int | None, str | None] | None = None
        # The direction of the search of pages that comes out of order, and the places
        # of the two results changed over.
        self._search_muddled: tuple[str, int, int] | None = None
        # The direction of the search of pages that ends early, and the results it gives.
        self._search_ended: tuple[str, int] | None = None
        self._held: list[tuple[re.Pattern[str], threading.Event]] = []
        # The methods answered a byte at a time (`drip`).
        self._drips: dict[str, threading.Event] = {}
        # What runs before each request of a method is answered (`slow`).
        self._slow: dict[str, Callable[[], object]] = {}
        # (data source, property id) -> (data source, property id) of the other side.
        self._duals: dict[tuple[str, str], tuple[str, str]] = {}
        self._edits = 0
        # The `last_edited_time` an update stamps, as given, in place of the
        # one counted from its edits: a page Notion answers broken.
        self.edited_as: str | None = None
        self._created = 0
        self.users_me = 0  # GET /v1/users/me answered
        # File uploads by id: as an answer gives them, and `data`, `part`, `path`.
        self._uploads: dict[str, dict] = {}
        self._signed_links = 0
        # The link last given to each uploaded file, by its path; with `last_links_only` a
        # files property takes a hosted file back by that link alone: one of a read before
        # was not seen live once it expired.
        self._links: dict[str, str] = {}
        self.last_links_only = False
        # The most bytes of one file, by the plan of the workspace, as GET /v1/users/me
        # tells it: by default as live Notion told of a free one; None, it tells none.
        self.upload_limit: int | None = 5 * 1024 * 1024
        self._users: list[dict] = []
        # The body each created page was given: its `children` as sent.
        self.children: dict[str, list[dict]] = {}
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # -- life cycle ---------------------------------------------------------

    def __enter__(self) -> Self:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                fake._handle(self, "GET")

            def do_POST(self) -> None:
                fake._handle(self, "POST")

            def do_PATCH(self) -> None:
                fake._handle(self, "PATCH")

            def do_DELETE(self) -> None:
                fake._handle(self, "DELETE")

            def do_PUT(self) -> None:
                fake._handle(self, "PUT")

            def log_message(self, *args: Any) -> None:
                pass

            def date_time_string(self, timestamp: float | None = None) -> str:
                if fake.date is None:
                    return super().date_time_string(timestamp)
                said = fake.date()
                if isinstance(said, str):  # sent as it is, a header of no date
                    return said
                return email.utils.format_datetime(said, usegmt=True)

        class Server(ThreadingHTTPServer):
            # The default backlog of 5 refuses a burst of parallel requests.
            request_queue_size = 64

        self._server = Server(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        assert self._server is not None and self._thread is not None
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
        if exc[0] is None and not self.takes_longer:
            longest = max(self.lengths, default=0)
            assert longest <= TROVE_BYTES_LIMIT, f"a request of {longest} bytes was sent"

    @property
    def base_url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    # -- data ---------------------------------------------------------------

    def add_source(self, ds_id: str, schema: dict, database_id: str | None = None) -> None:
        """A data source and the database that holds it: `database_id`, or one
        database of its own, with one table view (a database keeps a view)."""
        db_id = database_id or database_of(ds_id)
        self._sources[ds_id] = {
            "object": "data_source", "id": ds_id, "in_trash": False, "icon": None, **schema,
            "parent": {"type": "database_id", "database_id": db_id},
        }
        database = self._databases.get(db_id)
        if database is None:
            database = self._databases[db_id] = {
                "object": "database", "id": db_id, "title": [], "description": [],
                "icon": None, "cover": None, "is_inline": False, "is_locked": False,
                "in_trash": False, "data_sources": [],
                "parent": {"type": "page_id", "page_id": "00000000-0000-4000-8000-0000000000f0"},
            }
            self._new_view({"data_source_id": ds_id, "database_id": db_id,
                            "name": "Default view", "type": "table"})
        database["data_sources"].append({"id": ds_id, "name": ""})

    def make_wiki(self, ds_id: str) -> None:
        """The database of the source is a wiki from now on. Notion names the parent of
        its rows by the database, and a query of the source gives, beside the rows, the
        pages under them, each with its own parent and the properties of the wiki; a
        read by id and search give the same page (seen live, one level down).
        ASSUMPTION, not seen live: a page deeper, or under a block of a row, is not
        given."""
        self._wikis.add(ds_id)
        for page in self._pages.values():
            if page["parent"].get("data_source_id") == ds_id:
                page["parent"] = dict(self._sources[ds_id]["parent"])

    def _in_source(self, ds_id: str, page: dict) -> bool:
        """Whether a query of the source gives the page, by its parent."""
        parent = page["parent"]
        if parent.get("data_source_id") == ds_id:
            return True
        if ds_id not in self._wikis:
            return False
        db_id = self._sources[ds_id]["parent"]["database_id"]
        above = self._pages.get(parent.get("page_id", ""))
        return parent.get("database_id") == db_id or (
            above is not None and above["parent"].get("database_id") == db_id)

    def database(self, db_id: str) -> dict:
        """The database as stored, for a test to look at."""
        return self._databases[db_id]

    def source_in_trash(self, ds_id: str) -> bool:
        """Whether the data source, or the database that holds it, is in the trash. Its
        GET then answers 200 with `in_trash` true, a query of its rows 404, and search
        leaves it out (measured on a database put in the trash: at once, after 30, 60 and
        90 s, and live again within 30 s of being restored)."""
        source = self._sources[ds_id]
        database = self._databases.get((source.get("parent") or {}).get("database_id", ""))
        return bool(source["in_trash"] or (database is not None and database["in_trash"]))

    def source(self, ds_id: str) -> dict:
        """The data source as stored, for a test to look at."""
        return self._sources[ds_id]

    def views(self) -> dict[str, dict]:
        """Every view as stored, by id."""
        return self._views

    def set_schema(self, ds_id: str, properties: dict) -> None:
        """Replace the source's properties, keyed by name as the API sends them.

        Once a source lists properties, a query filter on a property it lacks, or
        of another type, is a 400 validation_error; with none listed any filter
        goes, for tests that do not care about the schema.
        """
        self._sources[ds_id]["properties"] = properties

    def stale_schema(self, ds_id: str, properties: dict, times: int = 1) -> None:
        """Answer the next `times` reads of the source with `properties`, not its own.

        A schema read just before the schema changed; queries still check the
        current one.
        """
        self._stale[ds_id] = (properties, times)

    def put_page(self, ds_id: str, page: dict) -> None:
        """Add or replace a page. `id` and `last_edited_time` are required."""
        stored = {
            "object": "page",
            "created_time": page["last_edited_time"],
            "created_by": {"object": "user", "id": PERSON_ID},
            "in_trash": False,
            "properties": {},
            **page,
            "parent": {"type": "data_source_id", "data_source_id": ds_id},
        }
        self._pages[page["id"]] = stored

    def put_property_items(
        self, page_id: str, property_id: str, results: list[dict]
    ) -> None:
        """The full value of a paginated property, one `property_item` per element.

        `property_id` is the decoded id, as it is after the path is unquoted.
        """
        self._items[(page_id, property_id)] = results

    def unsearchable(self, ds_id: str) -> None:
        """Search no longer returns the data source; it is still there."""
        self._unsearchable.add(ds_id)

    def partial_search(self) -> None:
        """Search answers with partial data sources and pages from now on."""
        self._partial_search = True

    def cut_search(
        self, limit: int | None = None, reason: str | None = "query_result_limit_reached"
    ) -> None:
        """Search gives its first `limit` results and says it is incomplete, for
        `reason` (None: with none named), where there are more; with no limit it gives
        them all and says so always."""
        self._search_cut = (limit, reason)

    def partial_page(self, page_id: str) -> None:
        """Search answers with this page partial from now on."""
        self._partial_pages.add(page_id)

    def muddle_search(self, direction: str, one: int, other: int) -> None:
        """A search of pages sorted in `direction` gives the results at `one` and
        `other` each in the place of the other."""
        self._search_muddled = (direction, one, other)

    def end_search(self, direction: str, after: int) -> None:
        """A search of pages sorted in `direction` ends after `after` results, as if
        there were no more: nothing in the answer says it is incomplete."""
        self._search_ended = (direction, after)

    def put_loose_page(self, page: dict, parent: dict | None = None) -> None:
        """Add or replace a page outside every data source: under another page
        unless `parent` says otherwise. `id` and `last_edited_time` are required;
        its one property is `title`."""
        self.put_page("", page)
        self._pages[page["id"]]["parent"] = parent or {
            "type": "page_id", "page_id": "00000000-0000-4000-8000-00000000f00d"}

    def put_block(self, block_id: str, parent: dict) -> None:
        """Add a block that is not a page (a column, a toggle…) under `parent`."""
        self._blocks[block_id] = {"object": "block", "id": block_id, "type": "toggle",
                                  "parent": parent, "in_trash": False, "has_children": True}

    def custom_emoji(self, emoji_id: str, **told: str) -> dict:
        """The icon that is the custom emoji `emoji_id` of the workspace, its name and link as
        `told`: a page, a data source or a database that has it shows them from now on."""
        held = self._custom_emojis.setdefault(emoji_id, {"id": emoji_id})
        held.update(told)
        for one in (*self._pages.values(), *self._sources.values(), *self._databases.values()):
            one["icon"] = self._icon(one.get("icon"))
        return self._icon({"type": "custom_emoji", "custom_emoji": held})

    def _icon(self, icon: Any) -> Any:
        """An icon as Notion keeps it: a custom emoji is told by its id, whatever else is
        sent with it, and shown with the name and the link it has."""
        if not isinstance(icon, dict) or icon.get("type") != "custom_emoji":
            return icon
        sent = icon["custom_emoji"]
        return {"type": "custom_emoji",
                "custom_emoji": {**sent, **self._custom_emojis.get(sent["id"], {})}}

    def put_templates(self, ds_id: str, templates: list[dict]) -> None:
        """The templates of a data source: each {id, name, is_default}, in order."""
        self._templates[ds_id] = list(templates)

    def put_children(self, parent_id: str, blocks: list[dict]) -> None:
        """The blocks under a page or a block, in order, as `GET /v1/blocks/{id}/children`
        lists them: each as Notion gives it, `has_children` its own to set. One that was in the
        trash is out of it: Notion lists none that is there."""
        self._children[parent_id] = list(blocks)
        for block in blocks:
            self._trashed_blocks.pop(block.get("id", ""), None)

    def limit_results(
        self, ds_id: str, limit: int, reason: str | None = "query_result_limit_reached"
    ) -> None:
        """Cut the answer to every query of the source, filtered and sorted, at `limit`
        rows and say it is incomplete, for `reason`; None: with none named."""
        self._limits[ds_id] = (limit, reason)

    def ignore_sorts(self, ds_id: str) -> None:
        """Answer the queries of the source newest first, whatever order they ask."""
        self._unsorted.add(ds_id)

    def drop_next_cursor(self) -> None:
        """Answer every listing that has more rows with has_more=true and next_cursor=null."""
        self._cursorless = True

    def drop_has_more(self) -> None:
        """Answer every listing that has more rows without the has_more key at all."""
        self._flagless = True

    def cut_long_lists(self) -> None:
        """Answer pages as Notion does: a relation or people list past 25 comes
        cut to its first 25, a relation with has_more true, and a title or text
        with more than 25 page or user mentions ends at the 25th; the whole value
        is read through the property item endpoint, one rich text a property item."""
        self._cut_lists = True

    def name_databases(self) -> None:
        """Answer the parent of a row with the database beside the data source, which a
        request names alone. Seen live of two rows of one database; ASSUMPTION: Notion
        does so for every row."""
        self._databases_named = True

    def drop_item_results(self) -> None:
        """Answer every property item listing without the results key at all."""
        self._resultless = True

    def elsewhere(self, page_ids: Iterable[str]) -> None:
        """Pages of the workspace that a relation may name, in no database here: reading one is
        a 404 all the same, for nothing of it is told."""
        self._elsewhere.update(page_ids)

    def trash(self, page_id: str) -> None:
        """The page stays readable by id but leaves every query."""
        self._pages[page_id]["in_trash"] = True

    def flag(self, page_id: str, name: str) -> None:
        """Set one of the page's deletion flags (`in_trash`, `is_archived` or the
        older `archived`) as a read by id returns it."""
        self._pages[page_id][name] = True

    def restore(self, page_id: str) -> None:
        """Take the page out of the trash: queries list it again."""
        self._pages[page_id]["in_trash"] = False

    def hide(self, page_id: str) -> None:
        """Leave the page out of every query while it stays live when read by id."""
        self._hidden.add(page_id)

    def show(self, page_id: str) -> None:
        """Have queries list a page `hide` left out again, as search's index does
        some seconds after a page changed."""
        self._hidden.discard(page_id)

    def set_parent(self, page_id: str, parent: dict) -> None:
        """Give the page another `parent` as is: it leaves every query of its old source."""
        self._pages[page_id]["parent"] = parent

    def drop_key(self, page_id: str, key: str) -> None:
        """Serve the page without `key` at all: an answer the reader cannot use."""
        del self._pages[page_id][key]

    def delete(self, page_id: str) -> None:
        """The page is gone: reading it by id is a 404, and so is a write of a relation that
        names it. A relation that held it is taken not to show it: not seen live."""
        del self._pages[page_id]
        self._elsewhere.discard(page_id)
        self._deleted.add(page_id)

    def fail(
        self,
        path_regex: str,
        status: int,
        times: int,
        retry_after: str | None = None,
        code: str = "scripted_failure",
        location: str | None = None,
        after: int = 0,
        method: str | None = None,
        applied: bool = False,
        raw: bytes | None = None,
        then: Callable[[], object] | None = None,
    ) -> None:
        """Answer the next `times` requests whose path matches with `status`.

        `code` is the error code in the body; `location` makes it a redirect;
        `after` lets that many matching requests through first; `method` limits
        it to one method; `applied` carries the request out first and only then
        answers with the failure, as a write that landed but whose answer was lost;
        `raw` is the body sent instead of the JSON error, as it is; `then` runs
        once the failure is chosen, before it is answered: an edit by someone else
        that lands meanwhile.
        """
        self._failures.append(
            {
                "pattern": re.compile(path_regex),
                "status": status,
                "times": times,
                "after": after,
                "retry_after": retry_after,
                "code": code,
                "location": location,
                "method": method,
                "applied": applied,
                "raw": raw,
                "then": then,
            }
        )

    def slow(self, method: str, passes: Callable[[], object]) -> None:
        """Before answering each request of `method`, run `passes`: the time the
        request takes, on a clock the test keeps."""
        self._slow[method] = passes

    def on_update(self, then: Callable[[dict], object], *, answered: bool = True) -> None:
        """Once the next PATCH of a block has landed, run `then` with the block as it is
        listed: the form Notion keeps what it was sent in, or an edit by someone else.
        The answer holds what it did; with `answered` false it was made before that."""
        self._on_update.append((then, answered))

    def drip(self, method: str) -> threading.Event:
        """Answer the requests of `method` a byte at a time, never to the end; the event
        is set once one is being answered so."""
        self._drips[method] = threading.Event()
        return self._drips[method]

    def hold(self, path_regex: str, release: threading.Event) -> None:
        """Keep the answer to every request whose path matches until `release` is set."""
        self._held.append((re.compile(path_regex), release))

    def link_dual(self, ds_a: str, prop_a: str, ds_b: str, prop_b: str) -> None:
        """Make relation `prop_a` (an id) of `ds_a` and `prop_b` of `ds_b` two sides of one
        dual relation: a PATCH of one side moves the other, and leaves the other
        page's `last_edited_time` alone, as Notion does."""
        self._duals[(ds_a, prop_a)] = (ds_b, prop_b)
        self._duals[(ds_b, prop_b)] = (ds_a, prop_a)

    def page(self, page_id: str) -> dict:
        """The page as stored, for a test to look at."""
        return self._pages[page_id]

    def patches(self) -> list[tuple[str, Any]]:
        """(path, body) of every PATCH received, in order."""
        return [(path, body) for method, path, body, _ in self.requests if method == "PATCH"]

    def posts(self) -> list[Any]:
        """The body of every POST of a page received, in order."""
        return [body for method, path, body, _ in self.requests
                if method == "POST" and urlsplit(path).path == "/v1/pages"]

    def clear_failures(self) -> None:
        """Forget every scripted failure: Notion answers as it should again."""
        self._failures.clear()

    # -- serving ------------------------------------------------------------

    def _handle(self, handler: BaseHTTPRequestHandler, method: str) -> None:
        split = urlsplit(handler.path)
        length = int(handler.headers.get("Content-Length") or 0)
        raw = handler.rfile.read(length) if length else b""
        body: Any
        form = (handler.headers.get("Content-Type") or "").startswith("multipart/")
        try:
            if form:
                body = _form_file(handler.headers["Content-Type"], raw)
            else:
                body = json.loads(raw) if raw else None
        except ValueError:
            body = raw.decode("utf-8", "replace")
        with self._lock:
            self.requests.append((method, handler.path, body, dict(handler.headers)))
            self.lengths.append(0 if form else length)
            if self._clock is not None:
                self.request_times.append(self._clock())
            failure = self._next_failure(method, split.path)
        if method in self._drips:
            handler.send_response(200)
            handler.send_header("Content-Length", "100000")
            handler.end_headers()
            self._drips[method].set()
            with suppress(OSError):
                for _ in range(1000):
                    handler.wfile.write(b" ")
                    time.sleep(0.05)
            return
        if method in self._slow:
            self._slow[method]()
        for pattern, release in self._held:
            if pattern.search(split.path):
                release.wait(30)
        if failure is not None:
            if failure["then"] is not None:
                failure["then"]()
            if failure["applied"]:
                try:
                    self._route(method, split.path, split.query, body)
                except _Rejected:
                    pass
            if failure["raw"] is not None:
                handler.send_response(failure["status"])
                handler.send_header("Content-Length", str(len(failure["raw"])))
                handler.end_headers()
                handler.wfile.write(failure["raw"])
                return
            self._reply(
                handler,
                failure["status"],
                {
                    "object": "error",
                    "status": failure["status"],
                    "code": failure["code"],
                    "message": "scripted failure",
                },
                failure["retry_after"],
                failure["location"],
            )
            return
        try:
            if not form and length > REQUEST_BYTES_LIMIT:
                raise _Rejected(413, 413, "Request body too large.")
            status, payload = self._route(method, split.path, split.query, body)
        except _Rejected as exc:
            status = exc.status
            payload = {
                "object": "error",
                "status": exc.status,
                "code": exc.code,
                "message": exc.message,
            }
        self._reply(handler, status, self._signed(payload)
                    if self._uploads or self.last_links_only else payload)

    def _next_failure(self, method: str, path: str) -> dict | None:
        for rule in self._failures:
            if rule["method"] is not None and rule["method"] != method:
                continue
            if rule["times"] > 0 and rule["pattern"].search(path):
                if rule["after"] > 0:
                    rule["after"] -= 1
                    continue
                rule["times"] -= 1
                return rule
        return None

    @staticmethod
    def _reply(
        handler: BaseHTTPRequestHandler,
        status: int,
        payload: dict,
        retry_after: str | None = None,
        location: str | None = None,
    ) -> None:
        data = json.dumps(payload).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        if retry_after is not None:
            handler.send_header("Retry-After", retry_after)
        if location is not None:
            handler.send_header("Location", location)
        handler.end_headers()
        handler.wfile.write(data)

    def _route(
        self, method: str, path: str, query: str, body: Any
    ) -> tuple[int, dict]:
        prefix = "/v1/"
        # A real server decodes path segments; ids arrive percent-encoded.
        parts = (
            [unquote(part) for part in path[len(prefix) :].split("/")]
            if path.startswith(prefix)
            else []
        )
        if method == "POST" and parts[:1] == ["data_sources"] and parts[2:] == ["query"]:
            return 200, self._query(parts[1], body or {})
        if parts == ["comments"] and method == "POST":
            with self._lock:
                return 200, self._create_comment(body)
        if parts == ["comments"] and method == "GET":
            return 200, self._list_comments(parse_qs(query))
        if method == "GET" and parts == ["users", "me"]:
            self.users_me += 1
            return 200, {"object": "user", "id": BOT_ID, "type": "bot", "name": "Example bot",
                         "avatar_url": None, "bot": {"workspace_limits": (
                             {} if self.upload_limit is None else
                             {"max_file_upload_size_in_bytes": self.upload_limit})}}
        if method == "GET" and parts == ["users"]:
            return 200, self._without_cursor(
                {**_listed(self._users, parse_qs(query)), "type": "user", "user": {}})
        if method == "POST" and parts == ["file_uploads"]:
            with self._lock:
                return 200, self._create_upload(body)
        if method == "POST" and len(parts) == 3 and parts[0] == "file_uploads" \
                and parts[2] == "send":
            with self._lock:
                return 200, self._send_upload(parts[1], body)
        if method == "GET" and len(parts) == 2 and parts[0] == "file_uploads":
            return 200, self._upload_answer(parts[1])
        if method == "POST" and parts == ["search"]:
            return 200, self._search(body or {})
        if method == "POST" and parts == ["pages"]:
            with self._lock:
                return 200, self._answer(self._create_page(body))
        if method == "POST" and parts == ["databases"]:
            with self._lock:
                return 200, self._create_database(body)
        if method == "GET" and len(parts) == 3 and parts[0] == "data_sources" \
                and parts[2] == "templates":
            if parts[1] not in self._sources:
                raise _Rejected(404, "object_not_found", "no such data source")
            listed = _listed(self._templates.get(parts[1], []), parse_qs(query))
            return 200, {"templates": listed["results"], "has_more": listed["has_more"],
                         "next_cursor": listed["next_cursor"]}
        if method == "GET" and len(parts) == 2 and parts[0] == "data_sources":
            if parts[1] not in self._sources:
                raise _Rejected(404, "object_not_found", "no such data source")
            source = {**self._sources[parts[1]], "in_trash": self.source_in_trash(parts[1])}
            stale = self._stale.get(parts[1])
            if stale is not None and stale[1] > 0:
                self._stale[parts[1]] = (stale[0], stale[1] - 1)
                source["properties"] = stale[0]
            # Notion names each answer anew, in the object itself.
            return 200, {**source, "request_id": str(uuid.uuid4())}
        if method == "PATCH" and len(parts) == 2 and parts[0] == "data_sources":
            with self._lock:
                return 200, self._patch_data_source(parts[1], body)
        if len(parts) == 2 and parts[0] == "databases" and method in ("GET", "PATCH"):
            with self._lock:
                return 200, self._database(parts[1], body if method == "PATCH" else None)
        if parts[:1] == ["views"]:
            with self._lock:
                return 200, self._view_request(method, parts[1:], parse_qs(query), body)
        if method == "GET" and len(parts) == 3 and parts[0] == "blocks" and parts[2] == "children":
            return 200, self._block_children(parts[1], parse_qs(query))
        if method == "PATCH" and len(parts) == 3 and parts[0] == "blocks" and parts[2] == "children":
            with self._lock:
                return 200, self._append_children(parts[1], body)
        if method == "DELETE" and len(parts) == 2 and parts[0] == "blocks":
            with self._lock:
                trashed = self._trash_block(parts[1])
                return 200, {"parent": self._parent_in_body(parts[1]), **trashed}
        if method == "PATCH" and len(parts) == 2 and parts[0] == "blocks":
            with self._lock:
                return 200, self._updated_answer(self._update_block(parts[1], body))
        if method == "GET" and len(parts) == 2 and parts[0] == "blocks":
            block = self._blocks.get(parts[1]) or self._block_in_body(parts[1])
            if block is None and parts[1] in self._pages:
                page = self._pages[parts[1]]
                block = {"object": "block", "id": page["id"], "type": "child_page",
                         "parent": page["parent"], "in_trash": page["in_trash"]}
            if block is None and parts[1] in self._databases:
                database = self._databases[parts[1]]
                block = {"object": "block", "id": parts[1], "type": "child_database",
                         "parent": database.get("parent"),
                         "in_trash": database.get("in_trash", False)}
            if block is None:
                raise _Rejected(404, "object_not_found", "no such block")
            return 200, {"parent": self._parent_in_body(parts[1]), **block,
                         **({"in_trash": True} if self._in_trashed_block(parts[1]) else {})}
        if method == "GET" and len(parts) == 2 and parts[0] == "pages":
            if parts[1] not in self._pages:
                raise _Rejected(404, "object_not_found", "no such page")
            page = self._pages[parts[1]]
            if self._above_in_trash(parts[1], rows=True):
                # As Notion does: a page under one in the trash, a row of a
                # database too, is served in the trash itself, its parent as it
                # was, until that one is restored.
                page = {**page, "in_trash": True}
            return 200, self._answer(page)
        if method == "PATCH" and len(parts) == 2 and parts[0] == "pages":
            with self._lock:
                return 200, self._answer(self._patch_page(parts[1], body))
        if method == "POST" and len(parts) == 3 and parts[0] == "pages" and parts[2] == "move":
            with self._lock:
                return 200, self._move_page(parts[1], body)
        if (
            method == "GET"
            and len(parts) == 4
            and parts[0] == "pages"
            and parts[2] == "properties"
        ):
            return 200, self._property_item(parts[1], parts[3], parse_qs(query))
        raise _Rejected(400, "validation_error", f"unsupported request {method} {path}")

    def _patch_page(self, page_id: str, body: Any) -> dict:
        """Apply a PATCH of a page: its properties, by name or id, its icon, and
        `in_trash`, which moves it to the trash or out of it; one whose block
        (`child_page`) went to the trash comes back to the end of its parent, as Notion
        did live."""
        if body == {"in_trash": False} and page_id not in self._pages \
                and (block := self._block_in_body(page_id)) is not None \
                and block["type"] == "child_page":
            self._out_of_the_trash(page_id)
            return {"object": "page", "id": page_id, "parent": self._parent_in_body(page_id),
                    "in_trash": False, "properties": {}}
        if page_id not in self._pages:
            raise _Rejected(404, "object_not_found", "no such page")
        if not isinstance(body, dict):
            raise _invalid("body failed validation")
        _only_keys(body, _PATCH_PAGE_KEYS)
        if "in_trash" in body and not isinstance(body["in_trash"], bool):
            raise _invalid("body.in_trash should be a boolean")
        page = self._pages[page_id]
        if body.get("in_trash") is not False:
            self._editable(page_id, itself="in_trash" not in body)
        self._links_known(body)
        ds_id = page["parent"].get("data_source_id")
        schema = (self._sources.get(ds_id) or {}).get("properties") or {}
        moved: list[tuple[str, list[str], list[str]]] = []
        for key, value in (body.get("properties") or {}).items():
            name, prop = next(
                ((n, p) for n, p in page["properties"].items() if key in (n, p.get("id"))),
                (None, None),
            )
            if prop is None:
                name, spec = next(
                    ((n, p) for n, p in schema.items() if key in (n, p.get("id"))), (None, None)
                )
                if spec is None:
                    raise _invalid(f"{key} is not a property that exists.")
                prop = {"id": spec["id"], "type": spec["type"]}
                page["properties"][name] = prop
            assert name is not None  # found with its property
            kind = prop["type"]
            if kind in _READ_ONLY:
                raise _invalid(f"{name} is a read-only property")
            if not isinstance(value, dict) or kind not in value:
                raise _invalid(f"{name} is expected to be {kind}")
            before = [x["id"] for x in prop.get("relation") or []] if kind == "relation" else []
            prop[kind] = self._files(name, value[kind], prop.get("files") or []) \
                if kind == "files" else _patch_value(self, ds_id, name, kind, value[kind])
            if kind == "relation":
                prop["has_more"] = False
                moved.append((prop["id"], before, [x["id"] for x in prop["relation"]]))
        if "icon" in body:
            page["icon"] = self._icon(body["icon"])
        if "template" in body:
            # Notion merges the template in after it answers: the body is as it was.
            self._check_template(body["template"], [])
        if "erase_content" in body:
            if not isinstance(body["erase_content"], bool):
                raise _invalid("body.erase_content should be a boolean")
            if body["erase_content"]:
                self._children[page_id] = []
        if "in_trash" in body:
            page["in_trash"] = body["in_trash"]
            if not body["in_trash"]:
                self._out_of_the_trash(page_id)
        self._edits += 1
        page["last_edited_time"] = self.edited_as or _whole_minute(
            f"2026-11-01T00:{self._edits // 60:02d}:{self._edits % 60:02d}.000Z")
        # Seen live: of a page brought back too. A block deleted through the API moves neither.
        page["last_edited_by"] = {"object": "user", "id": BOT_ID}
        for pid, before, after in moved:
            self._move_other_side(ds_id, pid, page_id, before, after)
        return page

    def _links_known(self, body: dict) -> None:
        """Seen live: a relation that names an id that is no page Notion knows, a database or a
        block too, refuses the whole request, and what the page held stays. One in the trash is
        a page."""
        for value in (body.get("properties") or {}).values():
            ids = value.get("relation") if isinstance(value, dict) else None
            for one in ids if isinstance(ids, list) else []:
                gone = str(uuid.UUID(one["id"]))
                if gone not in self._pages and gone not in self._elsewhere:
                    raise _Rejected(404, "object_not_found",
                                    f"Could not find page with ID: {gone}. Make sure the relevant "
                                    "pages and databases are shared with your integration.")

    def _move_page(self, page_id: str, body: Any) -> dict:
        """POST /v1/pages/{id}/move: a page under another page or into another data
        source. Into a data source the page keeps the properties matched by name and
        type — a formula, a unique id and a verification never, a relation only when
        both sides are one-way to the same data source, a select or a multi-select
        only the options the property there has; `missing_properties` "add" (the
        default) puts the rest that holds a value into the schema, with the options
        its old schema gives it — under a new name, "<name> 1", where the name is
        taken by another type — and "omit" drops them. Under a page it
        keeps its title alone. `last_edited_time` is left as it was. The answer is
        the partial page, `{object, id}`, which the API allows."""
        if page_id in self._databases or page_id in self._sources:
            raise _invalid("a database cannot be moved")
        if page_id not in self._pages:
            raise _Rejected(404, "object_not_found", "no such page")
        if not isinstance(body, dict) or not set(body) <= {"parent", "missing_properties"}:
            raise _invalid("body failed validation")
        missing = body.get("missing_properties", "add")
        if missing not in ("add", "omit"):
            raise _invalid("body.missing_properties should be `add` or `omit`")
        parent = body.get("parent")
        if not isinstance(parent, dict):
            parent = {}
        kind = parent.get("type")
        page = self._pages[page_id]
        if kind == "data_source_id":
            ds_id = parent.get("data_source_id")
            if ds_id not in self._sources:
                raise _Rejected(404, "object_not_found", "no such data source")
            old = (self._sources.get(page["parent"].get("data_source_id")) or {}).get(
                "properties") or {}
            schema = self._sources[ds_id].setdefault("properties", {})
            kept: dict[str, dict] = {}
            for name, prop in page["properties"].items():
                kind_of = prop.get("type")
                # A formula: seen live. A unique id and a verification:
                # ASSUMPTION, not seen live.
                if kind_of in ("formula", "unique_id", "verification"):
                    continue
                spec = schema.get(name)
                if kind_of == "relation":
                    one_way = [(s or {}).get("relation", {}).get("type") == "single_property"
                               for s in (spec, old.get(name))]
                    same = spec is not None and (spec.get("relation") or {}).get(
                        "data_source_id") == (old.get(name) or {}).get(
                        "relation", {}).get("data_source_id")
                    if spec is not None and all(one_way) and same:
                        kept[name] = {**prop, "id": spec["id"]}
                    continue
                if spec is not None and spec.get("type") == kind_of:
                    kept[name] = {**prop, "id": spec["id"],
                                  kind_of: _offered(prop[kind_of], spec)}
                elif missing == "add" and _has_value(prop):
                    new = name if spec is None else f"{name} 1"
                    # Every option of the old schema, under a new name too: seen live.
                    config = (old.get(name) or {}).get(kind_of) or {}
                    schema[new] = {"id": prop["id"], "name": new, "type": kind_of,
                                   kind_of: copy.deepcopy(config)}
                    kept[new] = prop
            page["properties"] = kept
            page["parent"] = {"type": "data_source_id", "data_source_id": ds_id}
        elif kind == "page_id":
            if "missing_properties" in body:
                raise _invalid("missing_properties applies to a move into a data source")
            target = parent.get("page_id")
            if target not in self._pages:
                raise _Rejected(404, "object_not_found", "no such page")
            if target == page_id:
                raise _invalid("a page cannot be moved under itself")
            title = next((p for p in page["properties"].values() if p.get("type") == "title"),
                         {"type": "title", "title": []})
            page["properties"] = {"title": {**title, "id": "title"}}
            page["parent"] = {"type": "page_id", "page_id": target}
        else:
            raise _invalid("body.parent.type should be `page_id` or `data_source_id`")
        return {"object": "page", "id": page_id}

    # The id of each page created, by its number.
    page_ids = "00000000-0000-4000-9000-{:012d}"

    def _create_page(self, body: Any) -> dict:
        """POST a page into a data source or under a page: every property of
        the schema, empty unless given — under a page, the title alone — the icon,
        and paragraphs as its body (at most 100)."""
        if not isinstance(body, dict) or not isinstance(body.get("parent"), dict):
            raise _invalid("body.parent should be defined")
        _only_keys(body, _POST_PAGE_KEYS)
        under = body["parent"].get("page_id")
        ds_id = body["parent"].get("data_source_id")
        if under is not None:
            if under not in self._pages or set(body["parent"]) - {"page_id", "type"}:
                raise _Rejected(404, "object_not_found", "no such page")
            parent = {"type": "page_id", "page_id": under}
            schema = {"title": {"id": "title", "name": "title", "type": "title", "title": {}}}
        elif ds_id in self._sources:
            parent = {"type": "data_source_id", "data_source_id": ds_id}
            schema = self._sources[ds_id].get("properties") or {}
        else:
            raise _Rejected(404, "object_not_found", "no such data source")
        children = body.get("children") or []
        self._check_template(body.get("template"), children)
        _within_levels(children, 0)
        stored = self._new_blocks(children, depth=0)
        self._created += 1
        page_id = self.page_ids.format(self._created)
        self._children[page_id] = stored
        made = _whole_minute(_stamp(self._now()))
        self._pages[page_id] = {
            "object": "page", "id": page_id, "created_time": made, "last_edited_time": made,
            "created_by": {"object": "user", "id": BOT_ID},
            "in_trash": False, "parent": parent,
            "properties": {name: _empty(spec) for name, spec in schema.items()},
        }
        self.children[page_id] = children
        rest = {k: v for k, v in body.items() if k in ("properties", "icon")}
        try:
            page = self._patch_page(page_id, rest)
        except _Rejected:
            # Notion makes nothing of a request it refuses.
            for held in (self._pages, self._children, self.children):
                held.pop(page_id, None)
            self._created -= 1
            raise
        page["created_time"], page["last_edited_time"] = made, made
        return page


    def _check_template(self, template: Any, children: list) -> None:
        """The template of a POST, as Notion refuses it; one it takes
        leaves the body empty in the answer, for Notion applies it later."""
        if template is None:
            return
        kind = template.get("type") if isinstance(template, dict) else None
        if kind not in ("none", "default", "template_id"):
            raise _invalid(
                f'body.template.type should be "none", "default", or "template_id", '
                f"instead was {kind!r}."
            )
        if kind != "none" and children:
            raise _invalid(
                "Cannot specify 'content', 'children', or 'markdown' when using a template."
            )
        if kind == "template_id" and template.get("template_id") not in self._pages:
            raise _Rejected(404, "object_not_found",
                            f"Could not find page with ID: {template.get('template_id')}.")

    def _option(self, ds_id: str, name: str, kind: str, value: Any) -> dict:
        """The option a select, status or multi_select write names, by `name` or `id`.

        An unknown select or multi_select name becomes a new option, as Notion does;
        an unknown status is refused."""
        if not isinstance(value, dict):
            raise _invalid(f"{name} is expected to be {kind}")
        spec = next(
            (p for n, p in ((self._sources.get(ds_id) or {}).get("properties") or {}).items()
             if n == name),
            None,
        )
        options = ((spec or {}).get(kind) or {}).setdefault("options", []) if spec else []
        for option in options:
            if value.get("id") == option["id"] or value.get("name") == option["name"]:
                return {"id": option["id"], "name": option["name"], "color": option.get("color")}
        if kind == "status" or "name" not in value:
            raise _invalid(f"{name}: no option {value!r}")
        option = {"id": f"new-{len(options)}", "name": value["name"], "color": "default"}
        options.append(option)
        return dict(option)

    def _given_status(self, ds_id: str, name: str) -> dict | None:
        """What a status reads once written null. Seen live: not null but its default option,
        the one its schema names, else the first of its group "To-do"."""
        config = self._sources[ds_id]["properties"][name]["status"]
        first = [g["option_ids"][0] for g in config.get("groups") or []
                 if g["name"] == "To-do" and g["option_ids"]]
        return next((dict(o) for o in config.get("options") or []
                     if o["name"] == config.get("default_option")
                     or "default_option" not in config and o["id"] in first), None)

    # -- data sources, databases, views ---------------------------------------

    def _patch_data_source(self, ds_id: str, body: Any) -> dict:
        """PATCH a data source: title, icon, in_trash and the
        properties by name or id — null removes one, `name` renames it, a type's
        settings add it or change its type; the pages follow. The title goes to the
        database too where this is its one data source (seen live; one of several was not
        asked, and is left out)."""
        source = self._sources.get(ds_id)
        if source is None:
            raise _Rejected(404, "object_not_found", "no such data source")
        if not isinstance(body, dict):
            raise _invalid("body should be an object")
        unknown = set(body) - {"title", "icon", "properties", "in_trash", "parent"}
        if unknown:
            raise _invalid(f"body has no {sorted(unknown)}")
        props: dict = dict(source.get("properties") or {})
        # Seen live: whether a name is taken is told by the schema before the request, in any
        # order of its keys, and one that another property holds is given as "<name> 1".
        held = {n: p["id"] for n, p in props.items()}
        given: set[str] = set()
        for key, spec in (body.get("properties") or {}).items():
            pid = next((i for n, i in held.items() if key in (i, n)), None)
            if pid in given:
                raise _invalid(f"Cannot set property with id {pid} multiple times")
            if pid is not None:
                given.add(pid)
            name = next((n for n, p in props.items() if p["id"] == pid), None)
            if spec is None:
                if name is None:
                    raise _invalid(f"no property {key!r}")
                if props[name]["type"] == "title":
                    raise _invalid("the title property cannot be removed")
                props.pop(name)
                for page_props in self._props_of_pages(ds_id):
                    page_props.pop(name, None)
                continue
            if not isinstance(spec, dict):
                raise _invalid(f"properties.{key} should be an object or null")
            kinds = [k for k in spec if k not in _SCHEMA_KEYS]
            if len(kinds) > 1:
                raise _invalid(f"properties.{key} names more than one type")
            _pointed(f"body.properties.{key}", spec)
            if name is None:
                if not kinds:
                    raise _invalid(f"properties.{key}: a new property needs its type")
                self._made_props += 1
                new_name = spec.get("name", key)
                kind = kinds[0]
                prop = {"id": f"np{self._made_props}", "name": new_name, "type": kind,
                        kind: self._config(kind, [], spec[kind])}
                props[new_name] = prop
                for page_props in self._props_of_pages(ds_id):
                    page_props[new_name] = _empty(prop)
                continue
            prop = dict(props[name])
            if kinds:
                kind = kinds[0]
                if kind != prop["type"] and "title" in (kind, prop["type"]):
                    raise _invalid("the title property cannot be converted")
                if kind != prop["type"] and "place" in (kind, prop["type"]):
                    raise _invalid("a place property cannot be converted")
                old = (prop.get(kind) or {}).get("options", []) if kind == prop["type"] else []
                if kind != prop["type"]:
                    prop.pop(prop["type"], None)
                    prop["type"] = kind
                    for page_props in self._props_of_pages(ds_id):
                        page_props[name] = _empty(prop)
                prop[kind] = self._config(kind, old, spec[kind], prop.get(kind))
            if "name" in spec:
                new_name = spec["name"]
                if held.get(new_name, pid) != pid:
                    new_name = f"{new_name} 1"
                del props[name]
                prop["name"] = new_name
                for page_props in self._props_of_pages(ds_id):
                    page_props[new_name] = page_props.pop(name)
                name = new_name
            props[name] = prop
        source["properties"] = props
        if "title" in body:
            source["title"] = _title_text(body["title"], "title")
            database = self._databases.get(source["parent"].get("database_id", ""))
            if database is not None and len(database["data_sources"]) == 1:
                database["title"] = source["title"]
        if "icon" in body:
            source["icon"] = self._icon(body["icon"])
        if "in_trash" in body:
            source["in_trash"] = bool(body["in_trash"])
        return source

    @staticmethod
    def _config(kind: str, old: list[dict], asked: Any, held: Any = None) -> dict:
        if not isinstance(asked, dict):
            raise _invalid(f"{kind} should be an object")
        if kind in _OPTION_KINDS:
            config = dict(held or {})
            if "options" in asked:
                config["options"] = _kept_options(kind, old, asked["options"])
            config.setdefault("options", [])
            if kind == "status":
                config["groups"] = _grouped(config.get("groups"), config["options"])
            return config
        return dict(asked)

    def _props_of_pages(self, ds_id: str) -> Iterator[dict]:
        """The properties of each page of a data source, to change in place."""
        for page in self._pages.values():
            if page["parent"].get("data_source_id") == ds_id:
                yield page["properties"]

    def _now(self) -> datetime:
        """The moment by the fake's clock (`date`), or the real one."""
        said = self.date() if self.date is not None else None
        return said if isinstance(said, datetime) else datetime.now(UTC)

    def upload(self, upload_id: str) -> dict:
        """A file upload as kept: what an answer gives of it, and `data`, the bytes sent,
        and `part`, the name and the type the form carried, both None before the send."""
        return self._uploads[upload_id]

    def _create_upload(self, body: Any) -> dict:
        """POST /v1/file_uploads for one file sent whole, by its name alone: the type is
        told by the extension, and a name with none is refused."""
        if not isinstance(body, dict) or set(body) != {"filename"} \
                or not isinstance(body["filename"], str):
            raise _invalid("only a filename is understood here")
        name = _name_kept(body["filename"])
        extension = name.rpartition(".")[2].lower() if "." in name else ""
        content_type = _UPLOAD_TYPES.get(extension) or _TYPES.guess_type(f"a.{extension}")[0]
        if content_type is None:
            raise _invalid("Provided `filename` is missing a valid extension or `content_type`.")
        n = len(self._uploads) + 1
        upload_id = f"00000000-0000-4000-a000-{n:012d}"
        now = self._now()
        made = _whole_minute(_stamp(now))
        self._uploads[upload_id] = {
            "object": "file_upload", "id": upload_id, "created_time": made,
            "created_by": {"id": BOT_ID, "type": "bot"}, "last_edited_time": made,
            "expiry_time": _whole_minute(_stamp(now + timedelta(hours=1))), "in_trash": False,
            "status": "pending", "filename": name, "content_type": content_type,
            "content_length": None, "data": None, "part": None,
            # Its own for each upload, of one name and the same bytes too.
            "path": f"/{WORKSPACE_ID}/00000000-0000-4000-a100-{n:012d}/{quote(name, safe='')}",
        }
        return {**self._upload_answer(upload_id),
                "upload_url": f"{self.base_url}/file_uploads/{upload_id}/send"}

    def _upload_answer(self, upload_id: str) -> dict:
        """GET /v1/file_uploads/{id}. One not attached within its hour is `expired`, and has
        no `expiry_time` then, as an attached one has none; its name stays (seen live)."""
        kept = self._uploads.get(upload_id)
        if kept is None:
            raise _Rejected(404, "object_not_found", "no such file upload")
        if kept["expiry_time"] is not None and _when(kept["expiry_time"]) <= self._now():
            kept.update(status="expired", expiry_time=None)
        return {k: v for k, v in kept.items() if k not in ("data", "part", "path")}

    def _send_upload(self, upload_id: str, body: Any) -> dict:
        """POST /v1/file_uploads/{id}/send: the bytes, once. The name stays the one the
        upload was created with."""
        status = self._upload_answer(upload_id)["status"]
        if status != "pending":
            raise _invalid(
                f"File upload with ID `{upload_id}` has a status of `{status}`. File uploads "
                "must be in a `pending` status to use the send API. Attach your file upload to "
                "a page, block, or database to use it.")
        if not isinstance(body, dict) or set(body) != {"file"}:
            raise _invalid("body.file should be defined")
        sent = body["file"]
        most = min(SEND_MAX, SEND_MAX if self.upload_limit is None else self.upload_limit)
        if len(sent["data"]) > most:
            # A byte past a plan of 5 MiB, seen live: these words, and the upload stays
            # `pending`. ASSUMPTION: the same past 20 MiB in one part, which the documentation
            # says is refused, and any other size rounded up as that one was.
            raise _invalid(f"File size of {_mib(len(sent['data']))} exceeds the limit of "
                           f"{_mib(most)}.")
        self._uploads[upload_id].update(
            status="uploaded", content_type=sent["content_type"].partition(";")[0],
            content_length=len(sent["data"]), data=sent["data"],
            part=(sent["filename"], sent["content_type"]))
        return self._upload_answer(upload_id)

    def _attachable(self, item: Any, where: str) -> str:
        """The id of the upload `{type: file_upload, file_upload: {id}}` names, one that
        can be attached; attached before or not."""
        upload_id = (item.get("file_upload") or {}).get("id")
        if upload_id not in self._uploads:
            raise _Rejected(404, "object_not_found", f"{where}: no such file upload")
        status = self._upload_answer(upload_id)["status"]
        if status != "uploaded":
            # In words of the fake: not seen live.
            raise _invalid(f"{where}: a file upload with a status of {status} is not attached")
        return upload_id

    def _attached(self, upload_id: str) -> dict:
        """The upload attached: it expires no more, and reads as a file Notion hosts."""
        kept = self._uploads[upload_id]
        kept["expiry_time"] = None
        return {"type": "file", "file": {"url": FILES_HOST + kept["path"], "expiry_time": None}}

    def _files(self, name: str, value: Any, held: list[dict]) -> list[dict]:
        """What a files property that holds `held` holds after a write of `value`: links,
        uploads, and the files Notion hosts there now, given back as they were read, under
        another name too. Such a file, or a link, given twice by one name is there once, with
        no word of it, seen live; by two names it was not seen, and both are kept. Nothing is
        attached by a write that is refused."""
        if not isinstance(value, list) or len(value) > 100:
            raise _invalid(f"{name} is expected to be files, at most 100")
        by_path = {urlsplit(item["file"]["url"]).path: item["file"]
                   for item in held if item.get("type") == "file"}
        uploads: dict[int, str] = {}
        for n, item in enumerate(value):
            where = f"body.properties.{name}.files[{n}]"
            if not isinstance(item, dict) or not {"file", "external", "file_upload"} & set(item):
                raise _invalid("body failed validation. Fix one:\n" + "\n".join(
                    f"{where}.{kind} should be defined, instead was `undefined`."
                    for kind in ("file", "external", "file_upload")))
            if not isinstance(item.get("name"), str):
                raise _invalid(f"{where}: an item with no name was not seen live")
            if (length := len(item["name"].encode("utf-16-le")) // 2) > 100:
                raise _invalid(f"body failed validation: {where}.name.length should be \u2264 "
                               f"`100`, instead was `{length}`.")
            if item.get("type") == "file_upload":
                uploads[n] = self._attachable(item, where)
            elif item.get("type") == "file":
                if urlsplit(item["file"]["url"]).path not in by_path:
                    raise _invalid(f"{where}: a hosted file is taken only where it is held")
                if self.last_links_only and item["file"]["url"] != self._links.get(
                        urlsplit(item["file"]["url"]).path):
                    raise _invalid(f"{where}: the link is of a read before the last")
            elif item.get("type") != "external" or not str(
                    (item.get("external") or {}).get("url")).startswith("https://"):
                raise _invalid(f"{where}: a file is expected to be external with an https url")
        out = []
        for n, item in enumerate(value):
            if n in uploads:
                now: dict = self._attached(uploads[n])
            elif item["type"] == "file":
                now = {"type": "file", "file": by_path[urlsplit(item["file"]["url"]).path]}
            else:
                now = {"type": "external", "external": {"url": item["external"]["url"]}}
            one = {"name": kept_text(item["name"]), **now}  # as a text (seen live)
            if n in uploads or one not in out:
                out.append(one)
        return out

    def _file_block(self, n: int, kind: str, payload: dict) -> dict:
        """What a block of a file reads back as: a file block by its name too, the others
        without it. Who made it and when, as a block of a body carries it live."""
        if payload.get("type") != "file_upload":
            raise _invalid(f"body.children: a {kind} is made of a file upload here")
        upload_id = self._attachable(payload, f"body.children.{kind}")
        content = {"caption": _rich_text(payload.get("caption") or [], "caption"),
                   **self._attached(upload_id)}
        said, where = payload.get("name"), f"body.children[{n}].{kind}"
        length = len((said or "").encode("utf-16-le")) // 2
        if kind == "file" and length > 100:
            raise _invalid(f"body failed validation: {where}.name.length should be \u2264 `100`, "
                           f"instead was `{length}`.")
        if said is not None and (kind != "file" or not said):
            should = "populated or `undefined`" if kind == "file" else "not present"
            raise _invalid(f"body failed validation. Fix one:\n{where}.external should be "
                           f"defined, instead was `undefined`.\n{where}.name should be {should}, "
                           f'instead was `"{said}"`.')
        if kind == "file":  # Seen live: the name sent, as a text, else that of the upload.
            content["name"] = kept_text(said or "") or self._uploads[upload_id]["filename"]
        made, by = _whole_minute(_stamp(self._now())), {"object": "user", "id": BOT_ID}
        return {"created_time": made, "last_edited_time": made, "created_by": by,
                "last_edited_by": by, kind: content}

    def _signed(self, value: Any) -> Any:
        """An answer with each link to an uploaded file signed anew for an hour: its path
        stays, the rest of it is new in every answer."""
        if isinstance(value, list):
            return [self._signed(one) for one in value]
        if not isinstance(value, dict):
            return value
        url = value.get("url")
        if isinstance(url, str) and url.startswith(FILES_HOST) and "expiry_time" in value:
            with self._lock:
                self._signed_links += 1
                n = self._signed_links
                signed = self._links[urlsplit(url).path] = f"{url}?{_signature(n)}"
            return {"url": signed,
                    "expiry_time": _stamp(self._now() + timedelta(hours=1))}
        return {key: self._signed(one) for key, one in value.items()}

    def _new_blocks(self, blocks: Any, *, depth: int) -> list[dict]:
        """Blocks of a request (at most 100 in an array, 2 levels of
        nesting in a request) as Notion keeps them: an id, `has_children`, rich
        text as it reads back; their children kept under their own ids."""
        if not isinstance(blocks, list) or len(blocks) > 100:
            raise _invalid("body.children.length should be <= 100")
        if depth == 0 and _block_count(blocks) > REQUEST_BLOCKS_LIMIT:
            raise _invalid(f"body.children: a request holds at most {REQUEST_BLOCKS_LIMIT} "
                           "block elements, nested ones included")
        if depth > 2 and blocks:  # the top is 0: two levels of nesting under it
            raise _invalid("body.children: at most two levels of nesting in one request")
        out = []
        for n, block in enumerate(blocks):
            kind = block.get("type") if isinstance(block, dict) else None
            if kind not in _WRITABLE_BLOCKS | _FILE_BLOCKS:
                raise _invalid(f"block type {kind!r} is not understood here")
            payload = dict(block.get(kind) or {})
            children = payload.pop("children", [])
            of_file = self._file_block(n, kind, payload) if kind in _FILE_BLOCKS else {}
            if kind != "divider" and not of_file:
                payload["rich_text"] = _rich_text(payload.get("rich_text"), kind, joined=True)
                payload.setdefault("color", "default")
            if kind == "code":
                payload["caption"] = _rich_text(payload.get("caption") or [], "caption")
            self._block_seq += 1
            block_id = f"00000000-0000-4000-b000-{self._block_seq:012d}"
            self._children[block_id] = self._new_blocks(children, depth=depth + 1)
            out.append({"object": "block", "id": block_id, "type": kind, kind: payload,
                        "has_children": bool(self._children[block_id]), "in_trash": False,
                        **of_file})
        return out

    def _level(self, block_id: str) -> int:
        """How deep a block stands in its page: one of the top level is 1, a page 0."""
        above = {b["id"]: parent for parent, blocks in self._children.items() for b in blocks}
        level = 0
        while block_id not in self._pages and block_id in above:
            level += 1
            block_id = above[block_id]
        return level

    def _append_children(self, parent_id: str, body: Any) -> dict:
        """Append block children: `children` ≤ 100 put at `position` — start,
        end (by default) or after a child of the parent. The answer lists the new
        blocks of the first level, their own children not in it, and after them
        the children of the parent that follow them, 100 in all at most, at the
        start as after a block: so Notion answered, read live. Its `has_more` and
        `next_cursor` past the hundred were not seen (ASSUMPTION)."""
        if parent_id not in self._children and parent_id not in self._pages:
            raise _Rejected(404, "object_not_found", "no such block")
        if not isinstance(body, dict) or set(body) - {"children", "position"}:
            raise _Rejected(400, "validation_error", "body: unknown key")
        self._editable(parent_id)
        position = body.get("position") or {"type": "end"}
        siblings = self._children.setdefault(parent_id, [])
        if position.get("type") == "start":
            at = 0
        elif position.get("type") == "end":
            at = len(siblings)
        elif position.get("type") == "after_block":
            ids = [b["id"] for b in siblings]
            anchor = (position.get("after_block") or {}).get("id")
            if anchor not in ids:
                raise _invalid(f"after_block {anchor} is not a child of {parent_id}")
            at = ids.index(anchor) + 1
        else:
            raise _invalid(f"position {position!r} is not understood here")
        _within_levels(body.get("children"), self._level(parent_id))
        made = self._new_blocks(body.get("children"), depth=0)
        siblings[at:at] = made
        for block in (b for blocks in self._children.values() for b in blocks):
            if block["id"] == parent_id:
                block["has_children"] = True
        listed = siblings[at:at + 100]
        more = at + 100 < len(siblings)
        self._append_answers.append([b["id"] for b in listed])
        return {"object": "list", "results": listed,
                "next_cursor": siblings[at + 100]["id"] if more else None, "has_more": more}

    def _parent_in_body(self, block_id: str) -> dict | None:
        """The page or the block a block of a body is listed under, or was when it went
        to the trash."""
        under = self._trashed_from.get(block_id) or next(
            (oid for oid, blocks in self._children.items()
             if any(block["id"] == block_id for block in blocks)), None)
        if under is None:
            return None
        kind = "page_id" if under in self._pages else "block_id"
        return {"type": kind, kind: under}

    def _block_in_body(self, block_id: str) -> dict | None:
        """A block of a body, listed under its parent or in the trash."""
        if block_id in self._trashed_blocks:
            return self._trashed_blocks[block_id]
        for blocks in self._children.values():
            for block in blocks:
                if block["id"] == block_id:
                    return block
        return None

    def _trash_block(self, block_id: str) -> dict:
        """Delete a block: out of its parent's children, `in_trash`, its own
        children kept with it, and its parent kept for a restore. One in the trash already is
        refused (measured, a paragraph and a toggle, at once and a minute later), in the words
        for a page there."""
        self._editable(block_id)
        if block_id in self._trashed_blocks:
            raise _invalid(_ARCHIVED)
        for parent_id, blocks in self._children.items():
            for n, block in enumerate(blocks):
                if block["id"] == block_id:
                    del blocks[n]
                    self._trashed_blocks[block_id] = {**block, "in_trash": True}
                    self._trashed_from[block_id] = parent_id
                    if block_id in self._pages:
                        self.trash(block_id)
                    return self._trashed_blocks[block_id]
        raise _Rejected(404, "object_not_found", "no such block")

    def _out_of_the_trash(self, block_id: str) -> None:
        """A block in the trash to the end of the children of the parent it had; one that
        is not there stays where it is."""
        if block_id in self._trashed_blocks:
            block = {**self._trashed_blocks.pop(block_id), "in_trash": False}
            self._children.setdefault(self._trashed_from.pop(block_id), []).append(block)

    def _update_block(self, block_id: str, body: Any) -> dict:
        """Update a block (PATCH /v1/blocks/{id}): `{"in_trash": false}` takes it
        out of the trash to the end of its parent's children, not where it stood,
        its children with it (as Notion did live: A B C D, B and C trashed, then
        restored B first, reads A D B C), but a page, refused in the words Notion
        used live; `{<its type>: {...}}` replaces the fields given of
        its own content, its children and the fields not given left alone: the first item of
        a numbered list keeps `list_start_index` and `list_format`, and the answer holds
        both, in the trash and out of it too, the next item never (read live). Another
        type than the block's is refused (ASSUMPTION: the reference updates a block's content by its
        own type and names no change of type); the cells of a row are as many
        as it has (ASSUMPTION: a table keeps its width)."""
        if not isinstance(body, dict) or not body:
            raise _invalid("body failed validation")
        self._editable(block_id)
        if "in_trash" in body:
            if set(body) != {"in_trash"} or body["in_trash"] is not False:
                raise _invalid("only in_trash: false is understood here")
            block = self._block_in_body(block_id)
            if block is None:
                raise _Rejected(404, "object_not_found", "no such block")
            if block["type"] == "child_page":
                raise _invalid("Updating a page via the blocks endpoint unsupported. Call "
                               "patch /v1/pages/:page_id instead")
            self._out_of_the_trash(block_id)
            block = self._block_in_body(block_id)
            assert block is not None
            return block
        block = self._block_in_body(block_id)
        if block is None or block_id in self._trashed_blocks:
            raise _Rejected(404, "object_not_found", "no such block")
        kind = block["type"]
        if set(body) != {kind}:
            raise _invalid(f"body.{min(set(body) - {kind} or set(body))}: a block of type "
                           f"{kind} is updated by its own type")
        asked = dict(body[kind] or {})
        payload = dict(block[kind])
        if kind == "table_row":
            cells = asked.get("cells")
            if not isinstance(cells, list) or len(cells) != len(payload.get("cells") or []):
                raise _invalid("table_row.cells: as many cells as the table is wide")
            payload["cells"] = [_rich_text(c, "cells") for c in cells]
        else:
            if kind not in _WRITABLE_BLOCKS or kind == "divider":
                raise _invalid(f"block type {kind!r} is not updated here")
            if "children" in asked:
                raise _invalid("body.children should be not present")
            for key, value in asked.items():
                payload[key] = _rich_text(value, key, joined=key == "rich_text") \
                    if key in ("rich_text", "caption") else value
        block[kind] = payload
        return block

    def _updated_answer(self, block: dict) -> dict:
        """The answer to a PATCH of a block: the block as a read of it by its id gives it,
        without its children, as Notion answered live (`on_update`)."""
        def answer() -> dict:
            return copy.deepcopy({"parent": self._parent_in_body(block["id"]), **block})

        then, answered = self._on_update.pop(0) if self._on_update else (lambda _b: None, True)
        if answered:
            then(block)
            return answer()
        before = answer()
        then(block)
        return before

    def _create_comment(self, body: Any) -> dict:
        """Create a comment: exactly one of `parent.page_id`,
        `parent.block_id`, `discussion_id`; exactly one of `rich_text` and
        `markdown` (only `rich_text` is understood here)."""
        if not isinstance(body, dict):
            raise _invalid("body failed validation")
        unknown = set(body) - {"parent", "discussion_id", "rich_text", "markdown",
                               "attachments", "display_name", "markdown_version"}
        if unknown:
            raise _invalid(f"body.{min(unknown)} should be not present")
        parent = body.get("parent") or {}
        where = [k for k in ("page_id", "block_id") if k in parent] + (
            ["discussion_id"] if "discussion_id" in body else [])
        if len(where) != 1:
            raise _invalid("Exactly one of parent.page_id, parent.block_id, or "
                           "discussion_id should be provided")
        if ("rich_text" in body) == ("markdown" in body) or "rich_text" not in body:
            raise _invalid("exactly one of rich_text and markdown should be provided")
        rich = _rich_text(body["rich_text"], "rich_text")
        if where == ["discussion_id"]:
            thread = [c for c in self._comments if c["discussion_id"] == body["discussion_id"]]
            if not thread:
                raise _Rejected(404, "object_not_found", "no such discussion")
            on, discussion = thread[0]["parent"], body["discussion_id"]
        else:
            key = where[0]
            target = parent[key]
            if target not in self._pages and self._blocks.get(target) is None \
                    and self._block_in_body(target) is None:
                raise _Rejected(404, "object_not_found", f"no such {key.removesuffix('_id')}")
            self._editable(target, itself=False)
            on = {"type": key, key: target}
            discussion = f"00000000-0000-4000-d000-{len(self._comments) + 1:012d}"
        now = _whole_minute(_stamp(self._now()))
        comment = {
            "object": "comment", "id": f"00000000-0000-4000-c000-{len(self._comments) + 1:012d}",
            "parent": on, "discussion_id": discussion, "created_time": now,
            "last_edited_time": now, "created_by": {"object": "user", "id": BOT_ID},
            "rich_text": rich, "display_name": {"type": "integration",
                                                "resolved_name": "Example bot"},
        }
        self._comments.append(comment)
        return comment

    def _list_comments(self, query: dict[str, list[str]]) -> dict:
        """The comments on a page or a block, oldest first; not on its blocks."""
        block_id = (query.get("block_id") or [""])[0]
        if block_id not in self._pages and self._blocks.get(block_id) is None \
                and self._block_in_body(block_id) is None:
            raise _Rejected(404, "object_not_found", "no such block")
        on = [c for c in self._comments
              if block_id in (c["parent"].get("page_id"), c["parent"].get("block_id"))]
        return self._without_cursor({**_listed(on, query), "type": "comment", "comment": {}})

    def put_users(self, *users: dict) -> None:
        """The people and bots `GET /v1/users` lists, as given, with the email a token may
        be let to read: never guests nor groups, as Notion leaves them out."""
        self._users = list(users)

    def comments(self) -> list[dict]:
        """Every comment made, oldest first."""
        return list(self._comments)

    def block_ids(self, parent_id: str) -> list[str]:
        """The ids of the children of a page or a block, in order."""
        return [block["id"] for block in self._children.get(parent_id, [])]

    def deletes(self) -> list[str]:
        """The id of each block deleted, in order."""
        return [path.split("/")[3] for method, path, _body, _ in self.requests
                if method == "DELETE" and path.startswith("/v1/blocks/")]

    def block_updates(self) -> list[tuple[str, Any]]:
        """(block id, body) of each update of a block itself, in order."""
        return [(path.split("/")[3], body) for method, path, body, _ in self.requests
                if method == "PATCH" and path.startswith("/v1/blocks/")
                and not path.endswith("/children")]

    def append_answers(self) -> list[list[str]]:
        """The ids each answer to an append listed, in order."""
        return [list(ids) for ids in self._append_answers]

    def appends(self) -> list[tuple[str, dict]]:
        """(parent id, body) of each append of block children, in order."""
        return [(path.split("/")[3], body) for method, path, body, _ in self.requests
                if method == "PATCH" and path.endswith("/children")]

    def _block_children(self, block_id: str, query: dict[str, list[str]]) -> dict:
        """The children of a page or a block (retrieve block children)."""
        if block_id not in self._children and block_id not in self._pages \
                and block_id not in self._blocks:
            raise _Rejected(404, "object_not_found", "no such block")
        if self._in_trashed_block(block_id):
            raise _Rejected(404, "object_not_found", f"Could not find block with ID: {block_id}.")
        gone = self._original_in_trash(block_id)
        if gone is not None and gone == self._copied(block_id):
            raise _Rejected(404, "object_not_found", f"Could not find block with ID: {gone}.")
        page = self._page_round(block_id)
        if gone is not None or page is not None and self._above_in_trash(page):
            # As live Notion answers a page under one in the trash: its body
            # listed empty (read by id, the page is in the trash too).
            return self._without_cursor(_listed([], query))
        if page is not None and self._pages[page]["in_trash"]:
            if page == block_id:
                raise _Rejected(404, "object_not_found",
                                f"Could not find block with ID: {block_id}.")
            return self._without_cursor(_listed([], query))
        return self._without_cursor(_listed(self._children.get(block_id, []), query))

    def _page_round(self, block_id: str) -> str | None:
        """The page the block is in, at any depth, or the page itself, looked for only while
        a page or a database is in the trash: live Notion lists the body of a page in the
        trash 404, and answers the listing of a block in it 200 with nothing, though the
        block says `has_children` as before (measured, a toggle); all of it as before once
        the page is back. Under a page or a database in the trash the first listing is 200
        and empty too (measured)."""
        if not any(one.get("in_trash") for one in (*self._pages.values(),
                                                   *self._databases.values())):
            return None
        within: str | None = block_id
        while within is not None and within not in self._pages:
            within = next((oid for oid, blocks in self._children.items()
                           if any(b["id"] == within for b in blocks)), None)
        return within

    def _editable(self, target: str, *, itself: bool = True) -> None:
        """A page in the trash takes no write, seen live of blocks put on it, a files property
        and a title: nothing of it lands. Nor does one under a page or a database in the trash,
        in other words, seen live of blocks put on the page, a block of it updated or sent to
        the trash, a title, `in_trash` true and a comment; a block taken out of the trash there
        is refused the same (ASSUMPTION). `target`: the page, or a block of it at any depth.
        `itself` False: the page's own trash refuses nothing here, for a write not seen there."""
        page = self._page_round(self._trashed_from.get(target, target))
        if page is None:
            return
        if self._above_in_trash(page, rows=True):
            raise _invalid("Can't edit page on block with an archived ancestor. You must "
                           "unarchive the ancestor before editing page.")
        if itself and page == target and self._pages[page]["in_trash"]:
            raise _invalid(_ARCHIVED)

    def _in_trashed_block(self, block_id: str) -> bool:
        """Whether the block is in the trash, or is in a block that is. Live Notion serves both by
        id, `in_trash`, the text and `has_children` as before, and answers the listing of the one
        deleted 404, with blocks in it or none (measured, a paragraph and a toggle); that of a
        block inside it is taken to be answered the same (ASSUMPTION)."""
        above: str | None = block_id
        while self._trashed_blocks and above is not None and above not in self._trashed_blocks:
            above = next((oid for oid, blocks in self._children.items() if oid not in self._pages
                          and any(b["id"] == above for b in blocks)), None)
        return above in self._trashed_blocks

    def _original_in_trash(self, block_id: str) -> str | None:
        """The block that was deleted, where the block is a copy of a synced block: its
        original, or one round that. Live Notion answers the listing of the copy 404 in the
        first case, with an empty list in the second, and as before once the block is back,
        from the first read after the change on (seen on one connection). `has_children` of the
        copy stays true in the first; in the second that was not asked, and is left so here.
        The second was seen of a toggle round the original. Of an original round the original
        it was not: that it is answered the same is assumed."""
        if not self._trashed_blocks:
            return None
        above = self._copied(block_id)
        while above is not None and above not in self._trashed_blocks:
            above = next((oid for oid, blocks in self._children.items()
                          if any(b["id"] == above for b in blocks) and not self._copied(oid)),
                         None)
        return above

    def _copied(self, block_id: str) -> str | None:
        """The id of the original where the block is a copy of a synced block."""
        payload = (self._block_in_body(block_id) or {}).get("synced_block") or {}
        return (payload.get("synced_from") or {}).get("block_id")

    def _above_in_trash(self, page_id: str, *, rows: bool = False) -> bool:
        """Whether a page above this one, at any depth, is in the trash: a page
        outside databases, a row of one too with `rows`. Notion serves a page under
        a page in the trash in the trash too (measured, a child and a grandchild),
        and one under a row in the trash (measured, read by id); its body listed
        empty was measured under a page only, so under a row it is listed as it is."""
        seen = {page_id}
        parent = (self._pages.get(page_id) or {}).get("parent") or {}
        while parent.get("type") == "page_id" and parent.get("page_id") not in seen:
            above = self._pages.get(parent["page_id"])
            if above is None:
                return False
            row = (above.get("parent") or {}).get("type") in ("data_source_id", "database_id")
            if above["in_trash"] and (rows or not row):
                return True
            seen.add(above["id"])
            parent = above.get("parent") or {}
        # A row of a database in the trash (measured, read by id and its body listed; a row
        # of a wiki database, read by id).
        if parent.get("type") == "data_source_id" and parent.get("data_source_id") in self._sources:
            return self.source_in_trash(parent["data_source_id"])
        database = self._databases.get(parent.get("database_id", "")) \
            if parent.get("type") == "database_id" else None
        return database is not None and database.get("in_trash") is True

    def _database(self, db_id: str, body: Any) -> dict:
        """GET or PATCH a database."""
        database = self._databases.get(db_id)
        if database is None:
            raise _Rejected(404, "object_not_found", "no such database")
        if body is None:
            shown = self._database_shown(database)
            return {**shown, **{key: _as_database_read(shown[key])
                                for key in ("title", "description")}}
        if not isinstance(body, dict):
            raise _invalid("body should be an object")
        known = {"title", "description", "icon", "cover", "is_inline", "is_locked", "in_trash",
                 "parent", "show_data_source_title"}
        if set(body) - known:
            raise _invalid(f"body has no {sorted(set(body) - known)}")
        # Notion's own words (API 2026-03-11): the icon and the cover of a database
        # take an object, never null.
        for key in ("icon", "cover"):
            if key in body and body[key] is None:
                raise _invalid(f"body.{key} should be an object or undefined, instead was "
                               "`null`.")
        for key in ("title", "description"):
            if key in body:
                database[key] = _title_text(body[key], key)
        for key in ("icon", "cover", "is_inline", "is_locked", "in_trash", "parent"):
            if key in body:
                database[key] = self._icon(body[key])
        return self._database_shown(database)

    @staticmethod
    def _database_shown(database: dict) -> dict:
        """The database as an answer has it: one with an empty title is called `New database`
        there, in the answer to the PATCH that emptied it already, while the title of its data
        source is empty (seen live). An empty description stays so."""
        return {**database, "title": database["title"] or _title_text(
            [{"type": "text", "text": {"content": "New database"}}], "title")}

    def _create_database(self, body: Any) -> dict:
        """POST a database: under a page, with its first data source of the
        `initial_data_source` properties and a first view, in one call. A schema
        without a title property gets one named "Name": a database needs one title
        property, and the fake supplies the default name so tests can rely on it."""
        if not isinstance(body, dict) or not isinstance(body.get("parent"), dict):
            raise _invalid("body.parent should be defined")
        known = {"parent", "title", "description", "is_inline", "icon", "cover",
                 "initial_data_source", "show_data_source_title", "database_type"}
        if set(body) - known:
            raise _invalid(f"body has no {sorted(set(body) - known)}")
        if "database_type" in body and "initial_data_source" in body:
            raise _invalid("database_type cannot be given with initial_data_source")
        parent = body["parent"]
        if parent.get("type") != "page_id" or parent.get("page_id") not in self._pages:
            raise _Rejected(404, "object_not_found", "no such page")
        title = _title_text(body.get("title") or [], "title")
        properties: dict[str, dict] = {}
        for n, (name, config) in enumerate(
            ((body.get("initial_data_source") or {}).get("properties") or {}).items()
        ):
            (kind,) = [k for k in config if k not in ("name", "description", "type")]
            _pointed(f"body.initial_data_source.properties.{name}", config)
            properties[name] = {"id": "title" if kind == "title" else f"p{n}", "name": name,
                                "type": kind, kind: config[kind]}
        if not any(p["type"] == "title" for p in properties.values()):
            properties["Name"] = {"id": "title", "name": "Name", "type": "title", "title": {}}
        self._created += 1
        db_id = f"00000000-0000-4000-e000-{self._created:012d}"
        ds_id = f"00000000-0000-4000-c000-{self._created:012d}"
        self._databases[db_id] = {
            "object": "database", "id": db_id, "title": title, "description": [],
            "icon": body.get("icon"), "cover": None, "is_inline": False,
            "is_locked": False, "in_trash": False, "data_sources": [],
            "parent": {"type": "page_id", "page_id": parent["page_id"]},
            "url": f"https://www.notion.so/{db_id.replace('-', '')}",
        }
        self.add_source(ds_id, {"title": title, "properties": properties}, db_id)
        self._databases[db_id]["data_sources"][-1]["name"] = "".join(
            part["plain_text"] for part in title)
        self._new_view({"data_source_id": ds_id, "database_id": db_id,
                        "name": "Default view", "type": "table"})
        if self.partial_database_answer:
            return {"object": "database", "id": db_id}
        return self._databases[db_id]

    def _new_view(self, body: dict) -> dict:
        view_id = f"00000000-0000-4000-a000-{len(self._views) + 1:012d}"
        view = {"object": "view", "id": view_id,
                "parent": {"type": "database_id", "database_id": body["database_id"]},
                "data_source_id": body["data_source_id"], "name": body["name"],
                "type": body["type"], "filter": body.get("filter"), "sorts": body.get("sorts"),
                "quick_filters": body.get("quick_filters"),
                "configuration": body.get("configuration"),
                "url": f"https://www.notion.so/{view_id.replace('-', '')}"}
        self._views[view_id] = view
        return view

    def _view_request(self, method: str, rest: list[str], query: dict, body: Any) -> dict:
        """The views API."""
        if method == "GET" and not rest:
            db_ids, ds_ids = query.get("database_id"), query.get("data_source_id")
            if not db_ids and not ds_ids:
                raise _invalid("database_id or data_source_id is required")
            found = [
                {"object": "view", "id": v["id"]} for v in self._views.values()
                if (db_ids and v["parent"]["database_id"] == db_ids[0])
                or (ds_ids and v["data_source_id"] == ds_ids[0])
            ]
            return _listed(found, query, "view")
        if method == "POST" and not rest:
            if not isinstance(body, dict):
                raise _invalid("body should be an object")
            for key in ("data_source_id", "name", "type"):
                if key not in body:
                    raise _invalid(f"body.{key} should be defined")
            if body["type"] not in _VIEW_TYPES:
                raise _invalid(f"body.type should be one of {_VIEW_TYPES}")
            if sum(k in body for k in ("database_id", "view_id", "create_database")) != 1:
                raise _invalid("give exactly one of database_id, view_id, create_database")
            if body.get("database_id") not in self._databases:
                raise _Rejected(404, "object_not_found", "no such database")
            return self._new_view(body)
        if len(rest) != 1:
            raise _invalid(f"unsupported views request {method} {rest}")
        view = self._views.get(rest[0])
        if view is None:
            raise _Rejected(404, "object_not_found", "no such view")
        if method == "GET":
            return view
        if method == "PATCH":
            if not isinstance(body, dict) or set(body) - set(_VIEW_FIELDS):
                raise _invalid("body takes only " + ", ".join(_VIEW_FIELDS))
            view.update(body)
            return view
        if method == "DELETE":
            db_id = view["parent"]["database_id"]
            if sum(v["parent"]["database_id"] == db_id for v in self._views.values()) == 1:
                raise _invalid("the last view of a database cannot be deleted")
            del self._views[rest[0]]
            return {"object": "view", "id": view["id"]}
        raise _invalid(f"unsupported views request {method}")


    def _move_other_side(
        self, ds_id: str, pid: str, page_id: str, before: list[str], after: list[str]
    ) -> None:
        other = self._duals.get((ds_id, pid))
        if other is None:
            return
        _ds_b, pid_b = other
        for target, joined in [(b, False) for b in before if b not in after] + [
            (b, True) for b in after if b not in before
        ]:
            page = self._pages.get(target)
            if page is None:
                continue
            prop = next((p for p in page["properties"].values() if p.get("id") == pid_b), None)
            if prop is None:
                continue
            ids = [x["id"] for x in prop.get("relation") or [] if x["id"] != page_id]
            if joined:
                ids.append(page_id)
            prop["relation"] = [{"id": i} for i in ids]
            prop["has_more"] = False

    @staticmethod
    def _paginate(
        rows: list[dict],
        cursor: str | None,
        page_size: Any,
        object_type: str,
        incomplete: dict | None = None,
    ) -> dict:
        if not isinstance(page_size, int) or not 1 <= page_size <= MAX_PAGE_SIZE:
            raise _Rejected(400, "validation_error", "page_size must be 1..100")
        try:
            start = int(cursor.removeprefix("cursor-")) if cursor else 0
        except ValueError:
            raise _Rejected(400, "validation_error", "bad start_cursor") from None
        chunk = rows[start : start + page_size]
        more = start + page_size < len(rows)
        answer = {
            "object": "list",
            "type": object_type,
            "results": chunk,
            "has_more": more,
            "next_cursor": f"cursor-{start + page_size}" if more else None,
        }
        if incomplete is not None:
            # Notion marks every page of a cut result, not only the last one.
            answer["request_status"] = incomplete
        return answer

    def _without_cursor(self, answer: dict) -> dict:
        if self._cursorless and answer["has_more"]:
            answer["next_cursor"] = None
        if self._flagless and answer["has_more"]:
            del answer["has_more"]
        return answer

    def _query(self, ds_id: str, body: dict) -> dict:
        if ds_id not in self._sources or self.source_in_trash(ds_id):
            raise _Rejected(404, "object_not_found", "no such data source")
        rows = [
            page
            for page in self._pages.values()
            if self._in_source(ds_id, page)
            and not page["in_trash"]
            and page["id"] not in self._hidden
        ]
        if body.get("filter"):
            schema = self._sources[ds_id].get("properties") or {}
            if schema:
                _check_filter(body["filter"], schema)
            rows = [page for page in rows if _matches(page, body["filter"])]
        rows = _sorted(rows, body.get("sorts", []))
        if ds_id in self._unsorted:
            rows.sort(key=lambda p: p["created_time"], reverse=True)
        limit, reason = self._limits.get(ds_id, (len(rows), None))
        cut = _incomplete(reason) if len(rows) > limit else None
        rows = rows[:limit]
        rows = [self._answer(row, queried=True) for row in rows]
        return self._without_cursor(
            self._paginate(
                rows,
                body.get("start_cursor"),
                body.get("page_size", MAX_PAGE_SIZE),
                "page",
                incomplete=cut,
            )
        )

    def _search(self, body: dict) -> dict:
        value = body.get("filter", {}).get("value")
        if value == "data_source":
            rows = sorted(
                (s for s in self._sources.values()
                 if s["id"] not in self._unsearchable and not self.source_in_trash(s["id"])),
                key=lambda s: s["id"],
            )
            if self._partial_search:
                rows = [
                    {"object": "data_source", "id": s["id"],
                     "properties": s.get("properties") or {}}
                    for s in rows
                ]
        elif value == "page":
            rows = self._searched_pages(body.get("sort"))
        else:
            raise _Rejected(400, "validation_error", "filter.value must be page or data_source")
        cut = None
        if self._search_cut is not None:
            limit, reason = self._search_cut
            if limit is None or len(rows) > limit:
                cut = _incomplete(reason)
                rows = rows[:limit]
        return self._without_cursor(
            self._paginate(
                rows,
                body.get("start_cursor"),
                body.get("page_size", MAX_PAGE_SIZE),
                value,
                incomplete=cut,
            )
        )

    def _searched_pages(self, sort: Any) -> list[dict]:
        """Every live page search finds, those of data sources too, in the order
        `sort` asks (both keys required), else by id."""
        rows = [
            p for p in self._pages.values()
            if not p["in_trash"] and p["id"] not in self._unsearchable
            and p["id"] not in self._hidden
        ]
        if sort is None:
            rows.sort(key=lambda p: p["id"])
        elif (
            not isinstance(sort, dict) or sort.get("timestamp") != "last_edited_time"
            or sort.get("direction") not in ("ascending", "descending")
        ):
            raise _Rejected(400, "validation_error", "sort needs timestamp and direction")
        else:
            rows.sort(key=lambda p: (p["last_edited_time"], p["id"]),
                      reverse=sort["direction"] == "descending")
            if self._search_muddled and self._search_muddled[0] == sort["direction"]:
                _direction, one, other = self._search_muddled
                rows[one], rows[other] = rows[other], rows[one]
            if self._search_ended and self._search_ended[0] == sort["direction"]:
                rows = rows[:self._search_ended[1]]
        if self._partial_search:
            return [{"object": "page", "id": p["id"]} for p in rows]
        return [
            {"object": "page", "id": p["id"]} if p["id"] in self._partial_pages
            else self._answer(p) for p in rows
        ]

    def _answer(self, page: dict, *, queried: bool = False) -> dict:
        """A page as an answer carries it: cut long lists under `cut_long_lists`, the
        database of a row under `name_databases`. Seen live: a relation cut in a query of
        a data source (`queried`) is its first 26 links without those to the trash, no more
        than 25 of them; in a page read by id, its first 25 without those."""
        parent = page.get("parent") or {}  # none under `drop_key`
        if self._databases_named and parent.get("type") == "data_source_id":
            of_source = self._sources[parent["data_source_id"]]["parent"]
            page = {**page, "parent": {**parent, "database_id": of_source["database_id"]}}
        props = {}
        for name, prop in page["properties"].items():
            if not self._cut_lists:
                props[name] = self._shown(prop)
                continue
            kind = prop.get("type")
            if kind == "relation" and len(prop.get(kind) or []) > 25:
                taken = {**prop, kind: prop[kind][:26 if queried else 25]}
                prop = {**taken, kind: self._without_trashed(taken)[kind][:25], "has_more": True}
            if kind == "people" and len(prop.get(kind) or []) > 25:
                prop = {**prop, kind: prop[kind][:25]}
            if kind in ("title", "rich_text"):
                at = [n for n, x in enumerate(prop.get(kind) or []) if _referring(x)]
                if len(at) > 25:
                    prop = {**prop, kind: prop[kind][:at[24] + 1]}
            props[name] = self._shown(prop)
        return {**page, "properties": props}

    def _shown(self, prop: dict) -> dict:
        """A property as a page shows it. Seen live: a relation written with a page twice shows
        it once, and its list read by the property has it twice."""
        prop = self._without_trashed(prop)
        if prop.get("type") != "relation":
            return prop
        held = prop.get("relation") or []
        once = list({x.get("id"): x for x in held}.values())
        return prop if len(once) == len(held) else {**prop, "relation": once}

    def _without_trashed(self, prop: dict) -> dict:
        """A relation as Notion answers it, without its pages in the trash. Seen live: a write
        of one is taken, no answer holds it, a list cut to 25 is short by it, and it is there
        again once the page is back. A page whose database, or a page above it, is in the trash
        stays in the relation, though a read of it says `in_trash`."""
        held = prop.get("relation") if prop.get("type") == "relation" else None
        there = [x for x in held or []
                 if not self._pages.get(x.get("id"), {}).get("in_trash")
                 and x.get("id") not in self._deleted]
        return prop if len(there) == len(held or []) else {**prop, "relation": there}

    def _whole_items(self, page_id: str, prop_id: str) -> list[dict] | None:
        prop = next((p for p in self._pages[page_id]["properties"].values()
                     if p.get("id") == prop_id), None)
        if prop is None or prop.get("type") not in ("relation", "people", "title",
                                                     "rich_text"):
            return None
        kind = prop["type"]
        return [{"object": "property_item", "type": kind, kind: item}
                for item in self._without_trashed(prop).get(kind) or []]

    def _property_item(self, page_id: str, prop_id: str, query: dict) -> dict:
        if page_id not in self._pages:
            raise _Rejected(404, "object_not_found", "no such page")
        results = self._items.get((page_id, prop_id))
        if results is None and self._cut_lists:
            results = self._whole_items(page_id, prop_id)
        if results is None:
            raise _Rejected(404, "object_not_found", "no such property")
        size = int(query.get("page_size", [PROPERTY_PAGE_SIZE])[0])
        cursor = query.get("start_cursor", [None])[0]
        answer = self._paginate(results, cursor, size, "property_item")
        kind = results[0].get("type") if results else None
        answer["property_item"] = {"id": prop_id, "type": kind, "next_url": None}
        if kind:
            answer["property_item"][kind] = {}
        if self._resultless:
            del answer["results"]
        return answer


def _referring(rich: dict) -> bool:
    """Whether a rich text is a mention of a page or a person: Notion gives 25 of
    them in a page's title or text, the rest through the property item endpoint."""
    return rich.get("type") == "mention" and (rich.get("mention") or {}).get("type") in (
        "page", "user")


_READ_ONLY = frozenset({
    "formula", "rollup", "created_time", "created_by", "last_edited_time",
    "last_edited_by", "unique_id", "button",
})
_DEFAULT_ANNOTATIONS = {
    "bold": False, "italic": False, "strikethrough": False, "underline": False,
    "code": False, "color": "default",
}


# The bot of the token the fake answers to, and a person: a page POSTed
# is the bot's, a page put by a test is a person's unless it says otherwise.
BOT_ID = "00000000-0000-4000-8000-0000000000b0"
PERSON_ID = "00000000-0000-4000-8000-0000000000b1"
PERSON_NAME = "Example Person"


def database_of(ds_id: str) -> str:
    """The id of the database a data source added on its own gets: its own id
    with the `e` before the last digit made `d`."""
    return ds_id[:-2] + "d" + ds_id[-1]


_SCHEMA_KEYS = {"name", "description", "type"}
_OPTION_KINDS = ("select", "multi_select", "status")
_VIEW_TYPES = ("table", "board", "list", "calendar", "timeline", "gallery", "form", "chart",
               "map", "dashboard")
_VIEW_FIELDS = ("name", "filter", "sorts", "quick_filters", "configuration")


def _kept_options(kind: str, old: list[dict], asked: Any) -> list[dict]:
    """The options of a select, multi_select or status after a write of the
    complete list: one named by id or name (case and spaces aside) is kept
    with its id and name, a new name is added, an option left out is removed."""
    if not isinstance(asked, list) or len(asked) > 100:
        raise _invalid(f"{kind}.options should be an array of at most 100")
    kept: list[dict] = []
    for item in asked:
        if not isinstance(item, dict):
            raise _invalid(f"{kind}.options items should be objects")
        same = next(
            (o for o in old if o["id"] == item.get("id")
             or (isinstance(item.get("name"), str)
                 and o["name"].strip().lower() == item["name"].strip().lower())),
            None,
        )
        if same is not None:
            option = {**same, **{k: item[k] for k in ("color", "description") if k in item}}
            if kind == "status" and "group" in item:
                option["group"] = item["group"]
        elif "name" in item:
            option = {"id": f"opt-new-{len(old) + len(kept)}", "name": item["name"],
                      "color": item.get("color", "default")}
            if kind == "status" and "group" in item:
                option["group"] = item["group"]
        else:
            raise _invalid(f"{kind}: no option {item.get('id')!r}")
        kept.append(option)
    return kept


def _grouped(groups: Any, options: list[dict]) -> list[dict]:
    """The groups of a status as Notion reads them, by `option_ids`: an option
    a write placed (`group`, a group's name, case aside) moves there, a new one
    without a group goes to "To-do" if there is such a group, else to the first,
    one left out leaves its group. A group that is none of them, null and an empty
    one too, is refused (seen live). An option holds no `group` of its own."""
    held = [dict(g, option_ids=list(g["option_ids"])) for g in groups or []] or [
        {"id": f"grp-{n}", "name": n, "color": "default", "option_ids": []}
        for n in ("To-do", "In progress", "Complete")
    ]
    ids = {o["id"] for o in options}
    for group in held:
        group["option_ids"] = [i for i in group["option_ids"] if i in ids]
    for option in options:
        given = "group" in option
        asked = option.pop("group", None)
        where = next((g for g in held if option["id"] in g["option_ids"]), None)
        if not given and where is not None:
            continue
        wanted = str(asked).strip().lower() if given else "to-do"
        target = next((g for g in held if g["name"].lower() == wanted),
                      None if given else held[0])
        if target is None:
            raise _invalid(f"status: no group {asked!r}")
        if where is not None:
            where["option_ids"].remove(option["id"])
        target["option_ids"].append(option["id"])
    return held


def _has_value(prop: dict) -> bool:
    """Whether a page property holds a value; a checkbox always does, unchecked
    too (seen live)."""
    value = prop.get(prop["type"])
    if prop["type"] in ("formula", "rollup") and isinstance(value, dict):
        value = value.get(value.get("type"))
    return value not in (None, [], "", {})


def _offered(value: Any, spec: dict) -> Any:
    """A select or multi-select value kept to the options `spec` has; a status
    that names another becomes the default option of `spec` (seen live)."""
    kind = spec["type"]
    if kind not in ("select", "multi_select", "status"):
        return value
    config = spec.get(kind) or {}
    options = {o["name"]: o for o in config.get("options") or []}
    if isinstance(value, list):
        return [o for o in value if o.get("name") in options]
    if value is None or value.get("name") in options:
        return value
    return options.get(config.get("default_option")) if kind == "status" else None


def _once(value: list) -> list[str]:
    """The ids of a relation or people list as Notion keeps them: dashed, lower case,
    each once, in the order it first came (a relation measured live; people taken
    to be the same)."""
    ids = [str(uuid.UUID(v["id"])) for v in value]
    return list(dict.fromkeys(ids))


def _empty(spec: dict) -> dict:
    """A property of a new page that no write gave a value: as a page reads it."""
    kind = spec["type"]
    empty: Any = {
        "title": [], "rich_text": [], "multi_select": [], "relation": [], "people": [],
        "files": [], "checkbox": False,
        "formula": {"type": "number", "number": None},
        "rollup": {"type": "number", "number": None,
                   "function": (spec.get("rollup") or {}).get("function")},
    }.get(kind)
    prop = {"id": spec["id"], "type": kind, kind: empty}
    if kind == "relation":
        prop["has_more"] = False
    return prop


# The blocks a write may send (the subset of trove.body).
_WRITABLE_BLOCKS = frozenset({
    "paragraph", "heading_1", "heading_2", "heading_3", "heading_4", "bulleted_list_item",
    "numbered_list_item", "to_do", "quote", "code", "divider",
})


# The blocks a file upload is put in.
_FILE_BLOCKS = frozenset({"file", "image", "pdf", "audio", "video"})
WORKSPACE_ID = "00000000-0000-4000-a200-000000000001"
# The most bytes sent in one part: past it a file goes in many (the documentation).
SEND_MAX = 20 * 1024 * 1024
FILES_HOST = "https://files.example.test"
# The types live Notion told by the extension; of another, the table of Python has it, not
# that of the machine.
_UPLOAD_TYPES = {
    "txt": "text/plain; charset=utf-8", "pdf": "application/pdf", "png": "image/png",
    "svg": "image/svg+xml", "tiff": "image/tiff", "webp": "image/webp", "heic": "image/heic",
    "mp3": "audio/mpeg", "m4a": "audio/mp4", "mp4": "application/mp4",
    "mov": "video/quicktime", "key": "application/vnd.apple.keynote",
}
_TYPES = mimetypes.MimeTypes()


def _stamp(moment: datetime) -> str:
    """A moment as Notion writes one, to the millisecond."""
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _form_file(content_type: str, raw: bytes) -> dict:
    """`{"file": {filename, content_type, data}}` of a multipart body, read strictly:
    exactly one part, of the headers a file has and no other. ValueError for any else."""
    boundary = content_type.partition("boundary=")[2].encode()
    parts = (b"\r\n" + raw).split(b"\r\n--" + boundary)
    if not boundary or len(parts) != 3 or parts[0] or parts[2] != b"--\r\n":
        raise ValueError("not one part between its boundaries")
    head, empty_line, data = parts[1].partition(b"\r\n\r\n")
    told = re.fullmatch(
        r'\r\nContent-Disposition: form-data; name="file"; filename="([^"\\\x00-\x1f\x7f]*)"'
        r"\r\nContent-Type: ([\x20-\x7e]+)", head.decode())
    if not empty_line or told is None:
        raise ValueError("not the headers of a file")
    return {"file": {"filename": told[1], "content_type": told[2], "data": data}}


def _listed(results: list[dict], query: dict[str, list[str]], of: str = "block") -> dict:
    """One page of a listing by `start_cursor` (an offset here) and `page_size` ≤ 100."""
    size = int((query.get("page_size") or ["100"])[0])
    if not 1 <= size <= 100:
        raise _invalid("page_size should be ≤ 100")
    start = int((query.get("start_cursor") or ["0"])[0])
    chunk = results[start:start + size]
    more = start + size < len(results)
    return {"object": "list", "results": chunk, "has_more": more,
            "next_cursor": str(start + size) if more else None, "type": of, of: {}}


def _mib(size: int) -> str:
    """A count of bytes as a refusal of Notion says it: 5 MiB, and a byte more 5.001 MiB."""
    return f"{math.ceil(size * 1000 / (1 << 20)) / 1000:g} MiB"


def _signature(n: int) -> str:
    """What the link of a file is signed with, the `n`th time: the keys of S3, invented values."""
    signed = hashlib.sha256(str(n).encode()).hexdigest()
    return urlencode({
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256", "X-Amz-Content-Sha256": "UNSIGNED-PAYLOAD",
        "X-Amz-Credential": f"EXAMPLEKEY{n:08d}/20260101/us-west-2/s3/aws4_request",
        "X-Amz-Date": "20260101T000000Z", "X-Amz-Expires": "3600",
        "X-Amz-Security-Token": base64.b64encode(f"example token {signed}".encode()).decode(),
        "X-Amz-Signature": signed, "X-Amz-SignedHeaders": "host", "x-id": "GetObject"})

def _invalid(message: str) -> _Rejected:
    return _Rejected(400, "validation_error", message)


def _pointed(where: str, asked: dict) -> None:
    """A property of a schema request, refused where it is a relation that names no data
    source, a new one or one held (seen live, in these words)."""
    if "relation" in asked and (asked["relation"] or {}).get("data_source_id") is None:
        raise _invalid(f"body failed validation: {where}.relation.data_source_id should be "
                       "defined, instead was `undefined`.")


# The levels of blocks a page holds, one of the top level being 1: the 40th is a
# 400, whatever its type (seen live, API 2026-03-11).
BLOCK_LEVELS_LIMIT = 39


def _within_levels(blocks: Any, under: int) -> None:
    """Rejected when `blocks`, put under a block of the level `under`, or what is
    nested in them stand deeper than a page holds."""
    if not isinstance(blocks, list) or not blocks:
        return
    if under >= BLOCK_LEVELS_LIMIT:
        raise _invalid("Nested block depth exceeded.")
    for block in blocks:
        kind = block.get("type") if isinstance(block, dict) else None
        _within_levels(((block.get(kind) if kind else None) or {}).get("children"), under + 1)


# The top-level body parameters Notion documents for POST /v1/pages and PATCH
# /v1/pages/{id} (API 2026-03-11: `additionalProperties: false`): a key outside
# them is a 400, whether or not the fake does anything with it.
_POST_PAGE_KEYS = frozenset({
    "parent", "custom_page", "properties", "icon", "cover", "content", "children", "markdown",
    "allow_async", "markdown_version", "template", "position", "notifications"})
_PATCH_PAGE_KEYS = frozenset({
    "properties", "custom_page", "icon", "cover", "is_locked", "template", "erase_content",
    "notifications", "in_trash", "is_archived"})
# "Payloads have a maximum size of 1000 block elements and 500KB overall."
REQUEST_BLOCKS_LIMIT = 1000
# Seen live on 2026-12-25 (API 2026-03-11): the bytes of the request as they come are
# counted, a letter sent as `\uXXXX` being six of them. One of 512 000 bytes passes, one of
# 513 234 is a 413 whose `code` is a number; where between them the limit is was not seen.
REQUEST_BYTES_LIMIT = 512_000
# The most Trove sends in one: what Notion documents, at its strictest reading.
TROVE_BYTES_LIMIT = 500_000


def _only_keys(body: dict, allowed: frozenset[str]) -> None:
    for key in body:
        if key not in allowed:
            raise _invalid(f"body.{key} should be not present")


def _block_count(blocks: Any) -> int:
    """Blocks of a request with the ones nested in them, as Notion counts its limit."""
    total = 0
    for block in blocks if isinstance(blocks, list) else []:
        total += 1
        if isinstance(block, dict) and isinstance(block.get(block.get("type")), dict):
            total += _block_count(block[block["type"]].get("children"))
    return total


def _only_named(item: Any, where: str) -> None:
    """Rejected when the person a rich text item mentions has more than `object` and
    `id`: Notion gives a name and a type in a read and takes neither in a write, in
    these words (seen live, API 2026-03-11)."""
    mention = item.get("mention") if isinstance(item, dict) else None
    user = mention.get("user") if isinstance(mention, dict) else None
    for key, value in user.items() if isinstance(user, dict) else ():
        if key not in ("object", "id"):
            raise _invalid(f"body.{where}.mention.user.{key} should be not present, "
                           f"instead was `{json.dumps(value)}`.")


def _title_text(value: Any, name: str) -> list[dict]:
    """The title or the description of a database or a data source as sent in a write,
    as the answer to that write gives it back: a person mentioned by name."""
    out = []
    for n, part in enumerate(value):
        _only_named(part, f"{name}[{n}]")
        part = {**part, "plain_text": ""}
        if "text" in part:  # One that nothing is left of is kept empty: seen live.
            part["plain_text"] = _content_kept(part["text"], name)
            part["text"] = {**part["text"], "content": part["plain_text"]}
        if user := (part.get("mention") or {}).get("user"):
            part["mention"] = {"type": "user", "user": {
                **user, "name": PERSON_NAME, "type": "person"}}
            part["plain_text"] = f"@{PERSON_NAME}"
        out.append(part)
    return out


def _as_database_read(rich: list[dict]) -> list[dict]:
    """The title or the description of a database as a GET of it gives it: a person
    mentioned has no name there, unlike in the answer to a PATCH (seen live)."""
    return [{**part, "mention": {"type": "user", "user": {
                "object": "user", "id": part["mention"]["user"]["id"]}},
             "plain_text": "@Anonymous"}
            if (part.get("mention") or {}).get("user") else part for part in rich]


def _bound_kept(bound: str | None) -> str | None:
    """A day in a form other than `YYYY-MM-DD` is kept as its midnight: seen live of
    `20260115`, of a day by its week not asked. A time is kept to the minute, its seconds left
    out: seen live."""
    if bound is None or re.fullmatch(r"\d{4,}-\d\d-\d\d|.*[T ].*", bound):
        return bound and re.sub(
            r"(T\d\d:\d\d):(?!00(\.0*)?(\D|$))\d\d(\.\d+)?", r"\1:00.000", bound)
    return f"{datetime.fromisoformat(bound).date()}T00:00:00.000+00:00"


# What Notion was seen to leave out of the name of an upload, of ASCII, and the signs beyond
# it that it was seen to keep. It left out each other one asked of: accented and Greek letters,
# Arabic and Indic ones with their digits, superscripts, enclosed signs, emoji. ASSUMPTION: the
# letters of Russian not asked of stay, as each one asked of did, and any other sign goes.
_NOT_IN_A_FILENAME = "#%/:\x07"
_KEPT_IN_A_FILENAME = "\u6f22\ud55c\u3299\uff21\uff11\u3042\u0401\u0451" + "".join(
    map(chr, range(0x410, 0x450)))


def _name_kept(name: str) -> str:
    """The name of an upload as live Notion keeps it, in the answer that makes it already:
    much cleaner than a text."""
    name = re.sub("[ \xa0\u2028\u2029\ufeff]", "_", name)
    return "".join(c for c in name if c in _KEPT_IN_A_FILENAME
                   or (c.isascii() and c not in _NOT_IN_A_FILENAME))


def _content_kept(text: dict, name: str) -> str:
    """The content of one text object of a write as live Notion keeps it: each "\r\n" as
    "\n", without the characters it leaves out (`kept_text`). Refused past 2000 UTF-16
    units, as seen live of the title and of a rich text of a page."""
    if (length := units(text["content"])) > 2000:
        raise _invalid(f"body failed validation: body.{name}.text.content.length should be "
                       f"\u2264 `2000`, instead was `{length}`.")
    return kept_text(text["content"].replace("\r\n", "\n"))


def _rich_text(value: Any, name: str, *, joined: bool = False) -> list[dict]:
    """A rich text array as sent in a write, as a page object carries it back:
    text objects with their annotations, each as `_content_kept`, and mentions as they are.
    With `joined`, those of the same marks side by side come back as one, longer than an
    object of a write may be too: seen live on 2026-12-26 of the title of a page, a
    paragraph and a code block, and taken so of the text of any block. The other places
    were seen to keep them apart: a rich text property, a caption, a cell, a comment, the
    title and the description of a database."""
    if not isinstance(value, list):
        raise _invalid(f"{name} should be an array")
    if len(value) > 100:
        raise _invalid(f"{name}.length should be <= 100")
    out: list[dict[str, Any]] = []
    for n, item in enumerate(value):
        if not isinstance(item, dict):
            raise _invalid(f"{name}: a rich text item should be an object")
        _only_named(item, f"{name}[{n}]")
        annotations = {**_DEFAULT_ANNOTATIONS, **(item.get("annotations") or {})}
        if item.get("type") == "mention" and isinstance(item.get("mention"), dict):
            out.append({"type": "mention", "mention": item["mention"],
                        "annotations": annotations, "plain_text": "@mention", "href": None})
            continue
        text = item.get("text")
        if not isinstance(text, dict) or not isinstance(text.get("content"), str):
            raise _invalid(f"{name}: only text objects and mentions are understood here")
        content = _content_kept(text, name)
        # Seen live on 2026-12-25: a link of 2000 UTF-16 units is taken, one of 2001 is not.
        if units((text.get("link") or {}).get("url") or "") > 2000:
            raise _invalid(f"{name}: text.link.url.length should be <= 2000")
        if not content:  # Seen live on 2026-12-25: an object nothing is left of is not kept.
            continue
        now: dict[str, Any] = {
            "type": "text",
            "text": {"content": content, "link": text.get("link")},
            "annotations": annotations,
            "plain_text": content,
            "href": (text.get("link") or {}).get("url"),
        }
        last: dict[str, Any] = out[-1] if joined and out else {"type": None}
        if last["type"] == "text" and (last["annotations"], last["text"]["link"]) == (
                annotations, now["text"]["link"]):
            last["text"]["content"] = last["plain_text"] = last["plain_text"] + content
        else:
            out.append(now)
    return out


def _patch_value(fake: FakeNotion, ds_id: str, name: str, kind: str, value: Any) -> Any:
    """What a property of `kind` holds after a write of `value` (page-property-values)."""
    if kind in ("title", "rich_text"):
        return _rich_text(value, name, joined=kind == "title")
    if kind == "number":
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
            raise _invalid(f"{name} is expected to be number")
        # Seen live: it is kept as a double, and read in the fewest digits that name it.
        return value if value is None or isinstance(value, float) else int(
            Decimal(repr(float(value))))
    if kind == "checkbox":
        if not isinstance(value, bool):
            raise _invalid(f"{name} is expected to be checkbox")
        return value
    if kind in ("url", "email", "phone_number"):
        if value is not None and not isinstance(value, str):
            raise _invalid(f"{name} is expected to be {kind}")
        # Seen live of an email of Latin letters, and of a phone number of emoji too, each two.
        if kind != "url" and value and (length := len(value.encode("utf-16-le")) // 2) > 100:
            raise _invalid(f"body failed validation: body.properties.{name}.{kind}.length "
                           f"should be \u2264 `100`, instead was `{length}`.")
        # Seen live of U+0007, U+200B and U+2029; of the others, not asked.
        return value and kept_text(value)
    if kind in ("select", "status"):
        if value is None:
            return None if kind == "select" else fake._given_status(ds_id, name)
        return fake._option(ds_id, name, kind, value)
    if kind == "multi_select":
        if not isinstance(value, list):
            raise _invalid(f"{name} is expected to be multi_select")
        return [fake._option(ds_id, name, kind, v) for v in value]
    if kind == "date":
        if value is None:
            return None
        if not isinstance(value, dict) or not isinstance(value.get("start"), str):
            raise _invalid(f"{name}: date.start should be defined")
        date: dict[str, Any] = {
            "start": _bound_kept(value["start"]), "end": _bound_kept(value.get("end")),
            "time_zone": value.get("time_zone")}
        timed = [k for k in ("start", "end") if date[k] and "T" in date[k]]
        if len(timed) == 1 and date["end"]:
            # A day beside a time is kept as its midnight at the offset of that time (seen
            # live).
            day = "end" if timed == ["start"] else "start"
            offset = _when(date[timed[0]]).isoformat()[-6:]
            date[day] = f"{date[day]}T00:00:00.000{offset}"
        elif len(timed) == 2 and not date["time_zone"]:
            # Seen live: the hours of the end are kept, and its offset is that of the start.
            start, end = _when(date["start"]), _when(date["end"])
            if start.utcoffset() != end.utcoffset():
                date["end"] = end.replace(tzinfo=start.tzinfo).isoformat(timespec="milliseconds")
        if date["time_zone"] and any(date[k] and "T" in date[k] for k in ("start", "end")):
            # A time written with `time_zone` reads back as the local time there
            # with its offset, and no time_zone (measured live).
            zone = ZoneInfo(date["time_zone"])
            for key in ("start", "end"):
                if date[key] and "T" in date[key]:
                    moment = datetime.fromisoformat(date[key])
                    moment = (moment.replace(tzinfo=zone) if moment.tzinfo is None
                              else moment.astimezone(zone))
                    date[key] = moment.isoformat(timespec="milliseconds")
            date["time_zone"] = None
        return date
    if kind == "verification":
        # Writes take `verified` (with a date, optional) or `unverified` (alone).
        state = value.get("state") if isinstance(value, dict) else None
        allowed = {"state", "date"} if state == "verified" else {"state"}
        if state not in ("verified", "unverified") or set(value) - allowed:
            raise _invalid(f"{name} is expected to be verification")
        date = value.get("date")
        if date is not None:
            if any(date.get(k) is not None and "T" not in date[k] for k in ("start", "end")):
                raise _invalid(f"{name}: verification dates require timestamps")
            date = {"start": date["start"], "end": date.get("end"),
                    "time_zone": date.get("time_zone")}
        elif state == "verified":  # Seen live: with no date asked, since when it is so.
            date = {"start": _whole_minute(_stamp(fake._now())), "end": None,
                    "time_zone": None}
        by = {"object": "user", "id": BOT_ID} if state == "verified" else None
        until = (date or {}).get("end")
        if (state == "verified" and until and fake.expires_before is not None
                and datetime.fromisoformat(until) < fake.expires_before):
            state = "expired"
        return {"state": state, "date": date, "verified_by": by}
    if kind == "place":
        if value is None:
            return None
        optional = ("name", "address", "aws_place_id", "google_place_id")
        if not isinstance(value, dict) or not {"lat", "lon"} <= set(value) <= {
                "lat", "lon", *optional}:
            raise _invalid(f"{name} is expected to be place")
        return {"lat": value["lat"], "lon": value["lon"],
                **{k: value.get(k) for k in optional}}
    if kind == "relation":
        if not isinstance(value, list) or len(value) > 100:
            raise _invalid(f"{name} is expected to be relation, at most 100")
        return [{"id": v} for v in _once(value)]
    if kind == "people":
        if not isinstance(value, list):
            raise _invalid(f"{name} is expected to be people")
        return [{"object": "user", "id": v} for v in _once(value)]
    raise _invalid(f"{name}: writing a {kind} is not supported")
