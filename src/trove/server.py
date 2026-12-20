"""The MCP surface: tools over stdio, every answer wrapped in an envelope.

Nothing here reaches the network and nothing here writes. The server reads the
sync database through one `Catalog`; each tool call takes one `Answer`,
so its items and its freshness come from one selection of `sync_state`. A write
tool, offered only to a profile that may write (`write_access`), passes its call
to the sync daemon's socket.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import wraps
from importlib import metadata
from typing import Annotated, Any, NoReturn

from mcp import MCPError
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel.server import NotificationOptions
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.server.mcpserver.resolve import ListRoots, Resolve
from mcp.server.mcpserver.tools import ToolManager
from mcp.server.stdio import stdio_server
from mcp.shared.message import ServerMessageMetadata
from mcp.types import (
    CallToolResult,
    InputRequiredResult,
    ListRootsRequest,
    ListRootsResult,
    ListToolsResult,
    PaginatedRequestParams,
    Result,
    ToolAnnotations,
)
from mcp.types import Tool as MCPTool
from mcp_types.version import is_version_at_least
from pydantic import ValidationError

from trove.catalog import BODY_STATE, Answer, Catalog, KeptBody, NotKept
from trove.cli import answer_flags
from trove.config import Scenarios, find_config, load_scenarios
from trove.db import PAGES, now_utc
from trove.describe import describe as describe_database
from trove.domain import DATE_FORMS
from trove.errors import (
    BadCondition,
    CollectionUnavailable,
    NothingRegistered,
    TroveError,
)
from trove.profiles import TRASH_LEVEL
from trove.query import BODY_TEXT_MAX, body_texts
from trove.scenarios import briefing as build_briefing
from trove.scenarios import project_dossier as build_dossier
from trove.schema_map import BODY
from trove.selection import aggregated, queried
from trove.settings import canonical_or_same, load_settings
from trove.write_access import WRITE_TOOLS, Access, root_paths
from trove.write_protocol import (
    CALL_GETS_MAX,
    CALL_SECONDS_MAX,
    DELETE_COST_S,
    GET_COST_S,
    PATCH_COST_S,
    WRITE_VALUE_CHARS_MAX,
    trashes_max,
)
from trove.write_values import Refused, only

log = logging.getLogger("trove.server")

# Each of the three sets all four hints: one left out is for the client to guess.
READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
# A write changes what is there in Notion; the journal can take it back.
WRITES = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
)

# A read of Notion itself, through the daemon: list_views, read_body, list_templates.
LIVE_READ = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True
)
# A change that loses data asks a person each time (delete_view too): the mark is
# on the tool.
CONFIRM = {"anthropic/requiresUserInteraction": True}
# The most of a body one answer of read_body carries, in characters.
PIECE_CHARS_MAX = 40000
# The most characters of JSON the items of one answer of query, or the rows of one
# of writes, take: past it the answer stops sooner than its limit and says where
# to page on. The first item comes whatever its size.
ANSWER_CHARS_MAX = 100_000
# What each request of a body write takes, as the tools say it.
_PRICES = (f"a read of a list of blocks about {GET_COST_S:g} s, a write of up to 100 "
           f"blocks {PATCH_COST_S:g} s, a block to the trash {DELETE_COST_S:g} s")

# How many `sync_runs` rows `status` reports.
RUNS_IN_STATUS = 10
# The most items one answer of query or search lists: past it, page with offset.
LIMIT_MAX = 1000
# The most rows of the journal one answer of `writes` lists: past it, page with before_id.
WRITES_MAX = 100
# The most of one text of the caller's that a refusal repeats, in characters;
# past it the text is cut to its head and the length of what was cut.
ECHO_MAX = 100
# The most argument errors a refusal of the arguments names.
ARGUMENT_ERRORS_SHOWN = 5
# How long a write call of a client before 2026-07-28 waits for its roots;
# without them it has no profile but the launcher's.
ROOTS_TIMEOUT_S = 5.0
# From this protocol on a server asks its client only inside a call, by a round
# of input_required; before it, by a request of its own.
ASKS_IN_CALL = "2026-07-28"


class Tools:
    """The six tools as plain functions of one Catalog, each returning its answer.

    The envelope's `freshness` is that of the oldest collection the answer
    touched, and is taken after the items: a collection reread on the way is
    reported by the stamps of that reread.
    """

    def __init__(self, catalog: Catalog, scenarios: Scenarios, access: Access | None = None) -> None:
        self._catalog = catalog
        self._scenarios = scenarios
        self.access = access or Access()

    @property
    def offers_read_body(self) -> bool:
        """Whether read_body is here: a daemon to read Notion live, or the
        sync's copy of bodies to answer from."""
        return self.access.reads_live or self._catalog.keeps_bodies

    @property
    def offers_briefing(self) -> bool:
        """Whether briefing is here: the config declares a section of it."""
        return bool(self._scenarios.briefing_sections)

    @property
    def offers_dossier(self) -> bool:
        """Whether project_dossier is here: the config names the collection that
        holds projects."""
        return self._scenarios.projects_collection is not None

    def describe(self) -> dict[str, Any]:
        answer = self._catalog.answer()
        payload = describe_database(answer)
        return _wrap(answer, _registered(answer), payload)

    def query(
        self,
        collection: str,
        where: dict[str, Any] | None = None,
        fields: list[str] | None = None,
        sort: str | None = None,
        order: str = "asc",
        limit: int | None = 50,
        offset: int = 0,
        state: str = "any",
        answer_chars: int | None = ANSWER_CHARS_MAX,
    ) -> dict[str, Any]:
        """`answer_chars` None answers every item up to `limit`: the export's
        file is the whole collection."""
        _check_limit(limit, 0)
        answer = self._catalog.answer()
        found = self._query(answer, collection, where or {}, fields, sort, order, limit,
                            offset, state)
        payload = found.payload
        kept = _within(payload["items"], answer_chars)
        if kept < len(payload["items"]):
            payload = {**payload, "items": payload["items"][:kept], "returned": kept,
                       "cut": "chars", "next_offset": offset + kept}
        return _wrap(answer, found.touched, payload)

    def search(
        self, text: str, collections: list[str] | None = None, limit: int = 20
    ) -> dict[str, Any]:
        """The pages whose title or body holds `text`, across the collections
        (all that keep bodies by default): `where: {"body": {"contains": text}}`
        of `query` in each, the same index and rule, with a fragment of the
        body around the first match."""
        body_texts({BODY: {"contains": text}}, "text")  # refused as query refuses it
        _check_limit(limit, 1)
        if collections is not None and not collections:
            raise BadCondition("collections", "is empty: name one or more, or leave "
                                              "it out to search every one")
        answer = self._catalog.answer()
        names = collections if collections is not None else [
            name for name in answer.names if answer.keeps_bodies(name)]
        if not names:
            # None keeps bodies: the first refuses, saying why.
            names = answer.names[:1]
        touched: list[str] = []
        hits: list[dict[str, Any]] = []
        unread: dict[str, int] = {}
        for name in dict.fromkeys(names):
            title = answer.collection(name).title_field
            found = self._query(answer, name, {BODY: {"contains": text}}, [title], None, "asc",
                                None, 0, "any")
            touched += found.touched
            if found.body_unread:
                unread[name] = found.body_unread
            hits += [{"id": item["id"], "collection": name, "title": item.get(title),
                      "version": item.get("version")} for item in found.payload["items"]]
        returned = hits[:limit]
        for hit in returned:
            kept = answer.body(hit["id"])
            hit["fragment"] = fragment(kept.markdown if kept else None, text)
        return _wrap(answer, touched, {
            "count": len(hits),
            "returned": len(returned),
            "items": returned,
            **({"body_unread": unread} if unread else {}),
        })

    def _query(
        self,
        answer: Answer,
        collection: str,
        where: dict[str, Any],
        fields: list[str] | None,
        sort: str | None,
        order: str,
        limit: int | None,
        offset: int,
        state: str,
    ) -> _Queried:
        """`query` of one collection, before the envelope."""
        found = queried(answer, collection, where, fields=fields, sort=sort, limit=limit,
                        calendar=answer.calendar(), order=order, offset=offset, state=state)
        return _Queried(_touched(answer, [found.block]) + found.read, {
            **_own_freshness(found.block),
            "count": found.result.count,
            "returned": found.result.returned,
            "items": found.result.items,
            **({"fields_not_returned": found.left_out} if found.left_out else {}),
        }, found.body_unread)

    def aggregate(
        self,
        collection: str,
        group_by: str | list[str],
        metric: str = "count",
        value_field: str | None = None,
        where: dict[str, Any] | None = None,
        state: str = "any",
        include_empty: bool = False,
        bucket: str | None = None,
    ) -> dict[str, Any]:
        answer = self._catalog.answer()
        found = aggregated(answer, collection, where or {}, group_by,
                           calendar=answer.calendar(), metric=metric, value_field=value_field,
                           state=state, include_empty=include_empty, bucket=bucket)
        result, block = found.result, found.block
        touched = _touched(answer, [block]) + found.targets + found.read
        return _wrap(answer, touched, {
            **_own_freshness(block),
            "group_by": result.group_by,
            "metric": result.metric,
            "item_count": result.item_count,
            "without_value": result.without_value,
            "unresolved": result.unresolved,
            "groups": result.groups,
            **({"bucket": result.bucket} if result.bucket else {}),
            **({"partly_unresolved": result.partly_unresolved} if result.partly_unresolved else {}),
            **(
                {"counted_in_several_groups": result.counted_in_several_groups}
                if result.counted_in_several_groups else {}
            ),
        })

    def briefing(self, today: str | None = None) -> dict[str, Any]:
        answer = self._catalog.answer()
        today = today or answer.calendar().today.isoformat()
        payload = build_briefing(answer, self._scenarios, today)
        touched = _touched(answer, payload["sections"])
        return _wrap(answer, touched or _registered(answer), payload)

    def project_dossier(self, project: str) -> dict[str, Any]:
        answer = self._catalog.answer()
        payload = build_dossier(answer, self._scenarios, project)
        touched = [self._scenarios.projects()]
        return _wrap(answer, touched + _touched(answer, payload["related"].values()), payload)

    def writes(
        self,
        since: str | None = None,
        page_id: str | None = None,
        caller: str | None = None,
        limit: int = 50,
        id: int | None = None,
        before_id: int | None = None,
    ) -> dict[str, Any]:
        """The journal of writes, newest first: in the list a long `before` or
        `after` is left out (`WRITE_VALUE_CHARS_MAX`), the row asked for by `id`
        has them whole; the rows stop past `ANSWER_CHARS_MAX`, saying where to
        page on with `before_id`."""
        for name, value in (("id", id), ("before_id", before_id)):
            if value is not None and (isinstance(value, bool) or not isinstance(value, int)
                                      or value < 1):
                raise Refused("invalid_value",
                              f"{name} is the id of a row of writes, 1 or more, not {value!r}")
        if id is not None and before_id is not None:
            raise Refused("invalid_value", "id names one row: give it without before_id")
        _check_limit(limit, 1, WRITES_MAX)
        answer = self._catalog.answer()
        rows = answer.writes(since, page_id, caller, limit, row_id=id, before_id=before_id,
                             value_chars=None if id is not None else WRITE_VALUE_CHARS_MAX)
        kept = _within(rows, None if id is not None else ANSWER_CHARS_MAX)
        payload: dict[str, Any] = {"count": kept, "writes": rows[:kept]}
        if kept < len(rows):
            payload.update(cut="chars", next_before_id=rows[kept - 1]["id"])
        return _wrap(answer, _registered(answer), payload)

    def read_body(self, page_id: str, offset: int = 0,
                  max_chars: int = PIECE_CHARS_MAX, with_ids: bool = False) -> dict[str, Any]:
        """A piece of the body of a page from `offset` (`_piece`): the whole
        body is read each time, so its `body_version` is in every piece. With
        the ids of its blocks it is read live: the sync's copy holds none."""
        if not 1 <= max_chars <= PIECE_CHARS_MAX:
            raise Refused("invalid_value",
                          f"max_chars is from 1 to {PIECE_CHARS_MAX}, not {max_chars}")
        if with_ids:
            if not self.access.reads_live:
                raise Refused("sync_down", f"with_ids reads the body live; {_NO_WRITE}")
            whole = {**self.access.send("read_body", {"page_id": page_id, "with_ids": True}),
                     "source": "live"}
            return _piece(whole, offset, max_chars)
        return _piece(self._whole_body(page_id), offset, max_chars)

    def _whole_body(self, page_id: str) -> dict[str, Any]:
        """The body of a page: the sync's copy while it is current and the sync
        has not fallen behind on the page's collection, else read live by the
        daemon; with the daemon down or the body past one live read, a copy
        behind is answered as stale. With no daemon at all (no [write]) only
        the copy answers, never Notion. An id in braces or after `urn:uuid:`
        is read as the page id it names, from the copy and live alike."""
        page_id = canonical_or_same(page_id)
        answer = self._catalog.answer()
        if not self.access.reads_live:
            return _copy_only(answer, page_id)
        kept = answer.body(page_id)
        if kept is not None and kept.held is not None and kept.markdown is not None:
            # Read live, it would be the empty body Notion gives under the trash.
            return _wrap(answer, [kept.collection], {
                **_kept(kept), "body_stale": True,
                "warning": _stale(kept, f"the sync holds it: {kept.held}"),
            })
        if kept is not None and kept.current and not answer.freshness([kept.collection]).stale:
            if kept.markdown is None:
                raise Refused("body_too_large", _too_large(kept))
            return _wrap(answer, [kept.collection], _kept(kept))
        try:
            live = self.access.send("read_body", {"page_id": page_id})
        except Refused as exc:
            if exc.code not in ("sync_down", "body_too_large"):
                raise
            if kept is None or kept.markdown is None:
                if exc.code != "body_too_large":
                    raise
                # The sync keeps the body and stopped reading it itself, or keeps none.
                raise Refused(exc.code, _too_large(kept) if kept is not None
                              else f"{exc.message}; {_KEEP_IT}") from None
            return _wrap(answer, [kept.collection], {
                **_kept(kept), "body_stale": True,
                "warning": _stale(kept, f"reading it now failed ({exc})"),
            })
        return {**live, "source": "live"}

    def comments(self, page_id: str, anchor: str | None = None,
                 after: str | None = None) -> dict[str, Any]:
        """The comments of a page, or of the block of `anchor`, read live by the
        daemon; `after` goes on from the `next` of an answer."""
        arguments: dict[str, Any] = {"page_id": page_id}
        if anchor is not None:
            arguments["anchor"] = anchor
        if after is not None:
            arguments["after"] = after
        return self.access.send("comments", arguments)

    def list_templates(self, collection: str, after: str | None = None) -> dict[str, Any]:
        """The templates of a collection, read live by the daemon."""
        return self.access.send("list_templates", {"collection": collection, "after": after})

    def update_page(self, op: str = "update_page", **arguments: Any) -> dict[str, Any]:
        """A change to a page's properties, decided and done by the daemon; `op`
        says whether it may lose files Notion hosts."""
        return self.access.send(op, arguments)

    def create_page(self, **arguments: Any) -> dict[str, Any]:
        """A new page, made by the daemon."""
        return self.access.send("create_page", arguments)

    def append_body(self, **arguments: Any) -> dict[str, Any]:
        """Markdown appended to a page's body, by the daemon."""
        return self.access.send("append_body", arguments)

    def replace_body(self, **arguments: Any) -> dict[str, Any]:
        """A page's body replaced with markdown, by the daemon."""
        return self.access.send("replace_body", arguments)

    def update_block(self, **arguments: Any) -> dict[str, Any]:
        """One block of a page's body made the markdown, by the daemon."""
        return self.access.send("update_block", arguments)

    def delete_blocks(self, **arguments: Any) -> dict[str, Any]:
        """Blocks of a page's body to Notion's trash, by the daemon."""
        return self.access.send("delete_blocks", arguments)

    def apply_template(self, op: str, **arguments: Any) -> dict[str, Any]:
        """A template applied to a page, by the daemon; `op` says whether it erases."""
        return self.access.send(op, arguments)

    def add_comment(self, **arguments: Any) -> dict[str, Any]:
        """A comment added to a page, by the daemon."""
        return self.access.send("add_comment", arguments)

    def trash_page(self, **arguments: Any) -> dict[str, Any]:
        """A page moved to the trash, by the daemon."""
        return self.access.send("trash_page", arguments)

    def restore_page(self, **arguments: Any) -> dict[str, Any]:
        """A page taken out of the trash, by the daemon."""
        return self.access.send("restore_page", arguments)

    def revert(self, **arguments: Any) -> dict[str, Any]:
        """A journalled write undone, by the daemon."""
        return self.access.send("revert", arguments)

    def admin(self, op: str, **arguments: Any) -> dict[str, Any]:
        """The schema, the database and the views of a collection."""
        return self.access.send(op, arguments)

    def status(self) -> dict[str, Any]:
        """`sync_state` of every collection, the latest `sync_runs`,
        `sync_meta` and what degrades answers now. The queue of bodies of a
        collection whose bodies this host does not keep is left out: what stands
        in the database is from when it kept them, and nothing works it."""
        answer = self._catalog.answer()
        states: dict[str, Any] = {}
        for name in answer.names:
            try:
                state = answer.state(name)
            except CollectionUnavailable as exc:
                states[name] = {"broken": exc.reason}
                continue
            if not answer.keeps_bodies(name):
                for key in BODY_STATE:
                    del state[key]
            states[name] = state
        return _wrap(answer, _registered(answer), {
            "sync_state": states,
            "sync_runs": answer.runs(RUNS_IN_STATUS),
            "sync_meta": answer.meta(),
            "problems": answer.problems(),
            "access": self.access.state(),
        })


def _registered(answer: Answer) -> list[str]:
    """The collections the sync has a `sync_state` row for; one without is named
    in its own block, and the envelope is of the rest. None at all is a refusal
    that says so (`NothingRegistered`).

    `pages` is not among them while any other is: its own block says how it
    stands, and a lag of its search must not mark every answer stale."""
    held = []
    for name in answer.names:
        try:
            answer.state(name)
        except CollectionUnavailable:
            continue
        held.append(name)
    if answer.names and not held:
        raise NothingRegistered(answer.names)
    return [name for name in held if name != PAGES] or held


def _touched(answer: Answer, blocks: Iterable[dict[str, Any]]) -> list[str]:
    """The collections behind these collection blocks: each block's own, and the
    windowed one its `outside_window` read. A block that is `broken` touched none."""
    names: list[str] = []
    for block in blocks:
        if "broken" in block:
            continue
        names.append(block["collection"])
        relations = answer.collection(block["collection"]).relations
        # A key that is a path (join.Notes) is read through collections in `joined_with`
        # or the answer's own `read`.
        names += [relations[field] for field, ids in (block.get("outside_window") or {}).items()
                  if ids is not None and field in relations]
        names += block.get("joined_with") or []
    return names


@dataclass(frozen=True)
class _Queried:
    """`query` of one collection: the collections it read, its answer before
    the envelope, and how many pages a condition on the body could not look
    into (None: no such condition)."""

    touched: list[str]
    payload: dict[str, Any]
    body_unread: int | None


# How much of the body `search` shows on each side of the first match.
FRAGMENT_SIDE = 80


def fragment(markdown: str | None, text: str) -> str | None:
    """The body around the first place it holds `text`, case aside, as the
    index finds it: up to `FRAGMENT_SIDE` characters on each side, `…` where
    it is cut. None when there is no body text, or only the title holds it."""
    if not markdown:
        return None
    # casefold may lengthen a character (ß → ss): find the match in the
    # casefolded text, then where it starts and ends in the body.
    ends: list[int] = []
    folded = ""
    for char in markdown:
        folded += char.casefold()
        ends.append(len(folded))
    at = folded.find(text.casefold())
    if at < 0:
        return None
    start = bisect_right(ends, at)
    stop = bisect_left(ends, at + len(text.casefold())) + 1
    left, right = max(0, start - FRAGMENT_SIDE), min(len(markdown), stop + FRAGMENT_SIDE)
    return (("…" if left else "") + markdown[left:right].strip()
            + ("…" if right < len(markdown) else ""))


def _own_freshness(block: dict[str, Any]) -> dict[str, Any]:
    """A collection block for the top level of an answer: query and aggregate answer
    with it there, where `freshness` is the oldest the answer touched, so the
    collection's own goes as `collection_freshness`."""
    out = dict(block)
    out["collection_freshness"] = out.pop("freshness")
    return out


def _wrap(answer: Answer, touched: list[str], payload: dict[str, Any]) -> dict[str, Any]:
    """The answer under the envelope of the oldest collection it touched."""
    names = list(dict.fromkeys(touched))
    envelope = answer.freshness(names).envelope()
    return {"freshness": envelope, **{k: v for k, v in payload.items() if k != "freshness"}}


def _kept(kept: KeptBody) -> dict[str, Any]:
    """read_body's answer from the sync's copy of the body."""
    return {"ok": True, "markdown": kept.markdown, "body_version": kept.version,
            "lossless": kept.lossless, "source": "db", "body_synced_at": kept.synced_at}


# Said by a body too large for one live read when the sync keeps no copy of it.
_KEEP_IT = ("the sync reads bodies far larger in the background: turn on [bodies] in "
            "trove.toml for the page's collection, and read_body answers from its copy")


def _piece(whole: dict[str, Any], offset: int, max_chars: int) -> dict[str, Any]:
    """The answer of `whole` cut to its markdown from `offset`, ending at the end
    of a line within `max_chars` (a line longer than that whole); `next_offset`
    goes on from there, None after the last piece."""
    text: str = whole["markdown"]
    total = len(text)
    if not 0 <= offset <= total:
        raise Refused("invalid_value", f"offset is from 0 to the body's {total} "
                      f"characters, not {offset}")
    end = offset + max_chars
    if end < total:
        cut = text.rfind("\n", offset, end)
        if cut < 0:
            cut = text.find("\n", end)
        end = total if cut < 0 else cut + 1
    end = min(end, total)
    return {**whole, "markdown": text[offset:end], "offset": offset,
            "next_offset": end if end < total else None, "total_chars": total}


# Said by every answer of read_body with no daemon to read Notion live.
_NO_WRITE = "with no [write] in trove.toml there is no live read of Notion"


def _copy_only(answer: Answer, page_id: str) -> dict[str, Any]:
    """read_body's answer with no daemon: the sync's copy, stale when it may
    be behind Notion; refused when there is none or it is too large."""
    try:
        kept = answer.kept_body(page_id)
    except NotKept as exc:
        raise Refused("body_not_kept", f"{exc}; {_NO_WRITE}") from None
    if kept.markdown is None:
        raise Refused("body_too_large", _too_large(kept))
    if kept.current and not answer.freshness([kept.collection]).stale:
        return _wrap(answer, [kept.collection], _kept(kept))
    return _wrap(answer, [kept.collection], {
        **_kept(kept), "body_stale": True,
        "warning": _stale(kept, _NO_WRITE),
    })


def _stale(kept: KeptBody, why: str) -> str:
    """The warning on a copy answered though not current: `why` no live read."""
    return ("the body may be behind Notion, or made by another version of Trove (its "
            f"body_version is not the one a write meets): it was read at {kept.synced_at}, "
            f"and {why}")


def _too_large(kept: KeptBody) -> str:
    stop = kept.too_large or {}
    return (f"the sync stopped reading this body at {stop.get('blocks')} blocks in "
            f"{stop.get('gets')} requests, past what read_body reads in one call")


def _check_limit(limit: int | None, least: int, most: int = LIMIT_MAX) -> None:
    """Refused `invalid_value` unless `limit` is from `least` to `most`: the one
    refusal of a limit in every tool. None, every item, is asked only inside
    Trove (the export): the tools take no null."""
    if limit is None:
        return
    if isinstance(limit, bool) or not isinstance(limit, int) or not least <= limit <= most:
        raise Refused("invalid_value", f"limit is from {least} to {most}, not {limit!r}")


def _echo_cut(message: str, arguments: Any) -> str:
    """`message` with each text of the caller's `arguments` longer than
    `ECHO_MAX` cut to its head wherever it is repeated: as it was sent, quoted
    by repr or by JSON. The one rule for every refusal a tool sends back."""
    long = {text for text in _texts(arguments) if len(text) > ECHO_MAX}
    for text in sorted(long, key=len, reverse=True):
        head = text[:ECHO_MAX]
        for form, cut in ((json.dumps(text)[1:-1], json.dumps(head)[1:-1]),
                          (json.dumps(text, ensure_ascii=False)[1:-1],
                           json.dumps(head, ensure_ascii=False)[1:-1]),
                          (repr(text)[1:-1], repr(head)[1:-1]),
                          (text, head)):
            message = message.replace(form, f"{cut}… ({len(text) - ECHO_MAX} more characters)")
    return message


def _texts(value: Any) -> Iterable[str]:
    """Every text in `value`: itself, the keys and the values of a mapping, the
    elements of a list, all the way down."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _texts(key)
            yield from _texts(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _texts(item)


def _wrong_arguments(exc: ValidationError) -> str:
    """The arguments the tool's schema refused, by name and why, without the
    values sent: at most `ARGUMENT_ERRORS_SHOWN` of them."""
    errors = exc.errors(include_url=False, include_input=False)
    named = [f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
             for error in errors[:ARGUMENT_ERRORS_SHOWN]]
    more = len(errors) - len(named)
    return "; ".join(named) + (f"; and {more} more" if more else "")


def _within(items: list[dict[str, Any]], chars: int | None) -> int:
    """How many of `items`, from the first, fit in `chars` characters of JSON;
    the first always does. None: every one."""
    if chars is None:
        return len(items)
    total = 0
    for n, item in enumerate(items):
        total += len(_json(item)) + 2
        if n and total > chars:
            return n
    return len(items)


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


class _Coded(ToolError):
    """A refusal of a write: its text leads with its code, so it
    crosses without the `Error executing tool <name>: ` the SDK puts before others."""


class _Roots(Result):
    """A client's answer to `roots/list`, read loosely: a root of a scheme other
    than `file` is left out later (`root_paths`), not a reason to drop them all."""

    roots: list[dict[str, Any]]


async def _asked_roots(ctx: Context) -> ListRoots | list[str] | None:
    """What a write call asks of its client: its roots (`ListRoots`, which the SDK
    carries as a round of input_required from 2026-07-28 on); before 2026-07-28
    asked here, mid-call, bound by `ROOTS_TIMEOUT_S`. A client that declared no
    roots is rooted in the server's working directory. None: the roots did not
    come, which is logged with the session's protocol."""
    server = ctx.mcp_server
    if isinstance(server, _Server) and not server.access.needs_roots:
        return None
    capabilities = ctx.client_capabilities
    if capabilities is None or capabilities.roots is None:
        return [os.getcwd()]
    protocol = ctx.protocol_version
    if protocol is not None and is_version_at_least(protocol, ASKS_IN_CALL):
        return ListRoots()
    session = ctx.request_context.session
    if not session.can_send_request:
        log.warning("the client's roots did not come (protocol %s): the server cannot "
                    "ask it in this call", protocol)
        return None
    try:
        answer = await session.send_request(
            ListRootsRequest(), _Roots, request_read_timeout_seconds=ROOTS_TIMEOUT_S,
            metadata=ServerMessageMetadata(related_request_id=ctx.request_id),
        )
    # MCPError: an error, or no answer in time; ValueError: an answer that is
    # no list of roots (pydantic's ValidationError).
    except (MCPError, ValueError) as exc:
        log.warning("the client's roots did not come (protocol %s): %r", protocol, exc)
        return None
    return root_paths(uri for root in answer.roots if isinstance(uri := root.get("uri"), str))


async def _call_roots(asked: Annotated[Any, Resolve(_asked_roots)]) -> list[str] | None:
    """The paths of the roots a write call's client named; None: they did not come."""
    if isinstance(asked, ListRootsResult):
        return root_paths(str(root.uri) for root in asked.roots)
    return asked


# The parameter every write tool takes: filled by the SDK before the call, never
# by the caller, and out of the tool's input schema.
CallRoots = Annotated[list[str] | None, Resolve(_call_roots)]


def _with_call_roots(fn: Callable[..., str], access: Access) -> Callable[..., str]:
    """`fn` with one more keyword, the call's roots, under which it runs
    (`Access.calling`)."""

    @wraps(fn)
    def rooted(*args: Any, call_roots: list[str] | None = None, **kwargs: Any) -> str:
        with access.calling(call_roots):
            return fn(*args, **kwargs)

    signature = inspect.signature(fn)
    extra = inspect.Parameter("call_roots", inspect.Parameter.KEYWORD_ONLY, annotation=CallRoots)
    rooted.__signature__ = signature.replace(  # type: ignore[attr-defined]
        parameters=[*signature.parameters.values(), extra])
    rooted.__annotations__ = {**fn.__annotations__, "call_roots": CallRoots}
    return rooted


class _Server(MCPServer):
    """The server whose list of tools follows the profile file.

    It asks the client nothing outside a write call: each write tool takes the
    call's roots (`CallRoots`), and they pick its profile when the launcher named
    none (`write_access.choose`). The list offers what the launcher's profile
    allows, else the most the profiles with roots allow.

    The file is read again on `tools/list` and before every call; a call that
    finds the write tools offered changed sends `notifications/tools/list_changed`
    first, and the client lists the tools again. A write tool not offered is, to
    a call, no tool at all; while the file cannot say which are
    (`Access.check_decides`), the refusal says why instead. So it is for a write
    tool still offered then, before its arguments are looked at.

    A tool takes the arguments of its input schema and no other: the SDK would
    drop the rest unsaid, and a misspelt condition would answer unfiltered.
    """

    def __init__(self, access: Access, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.access = access
        self._offered = access.offered_at_start()
        lowlevel = self._lowlevel_server
        lowlevel.add_request_handler("tools/list", PaginatedRequestParams, self._on_list_tools)

    async def _on_list_tools(
        self, ctx: ServerRequestContext[Any], params: PaginatedRequestParams
    ) -> ListToolsResult:
        return ListToolsResult(tools=await self.list_tools())

    async def list_tools(self) -> list[MCPTool]:
        self._offered = self.access.tools()
        hidden = WRITE_TOOLS - self._offered
        return [
            t.model_copy(update={
                "input_schema": {**t.input_schema, "additionalProperties": False}})
            for t in await super().list_tools() if t.name not in hidden
        ]

    async def _check_arguments(self, name: str, arguments: dict[str, Any]) -> None:
        """Refused `invalid_value` for an argument not in the tool's schema. A
        name that is no tool's is left to the SDK to refuse."""
        for tool in await super().list_tools():
            if tool.name == name:
                only(name, arguments, tool.input_schema.get("properties", {}))

    async def _check_decides(self, name: str) -> None:
        """`Access.check_decides` for a call of `name`: what is no refusal of its
        own, the database that cannot be read, is said as a failed call of the
        tool says it, by a manager of its own so that the words are the SDK's."""
        try:
            self.access.check_decides()
        except Refused:
            raise
        except TroveError as exc:
            why = str(exc)

            def failed() -> str:
                raise ToolError(why)

            stand_in = ToolManager()
            stand_in.add_tool(failed, name=name)
            await stand_in.call_tool(name, {}, Context(mcp_server=self))
            # Closed should the SDK ever answer instead of refusing.
            raise Refused("forbidden", why) from None

    async def _refuse_hidden(self, name: str) -> NoReturn:
        """A call of a write tool not offered, refused before anything of its
        arguments is looked at: by what `_check_decides` says, or else in the
        SDK's words for a name never served, from a manager with no tool."""
        await self._check_decides(name)
        await ToolManager().call_tool(name, {}, Context(mcp_server=self))
        # Closed should the SDK ever answer instead of refusing.
        raise Refused("forbidden", f"{name} is not offered")

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        offered = self.access.tools()
        if offered != self._offered:
            self._offered = offered
            if context is not None:
                await context.request_context.session.send_tool_list_changed()
        try:
            if name in WRITE_TOOLS - offered:
                await self._refuse_hidden(name)
            if name in WRITE_TOOLS:
                await self._check_decides(name)
            await self._check_arguments(name, arguments)
            return await super().call_tool(name, arguments, context)
        except Refused as exc:
            raise _Coded(_echo_cut(str(exc), [name, arguments])) from None
        except UnexpectedToolError:
            raise
        except ToolError as exc:
            # Whatever it is refused for, the refusal repeats little of the input,
            # the tool's name among it.
            sent = [name, arguments]
            cause = exc.__cause__
            if isinstance(cause, ValidationError):
                raise _Coded(_echo_cut(f"invalid_value: {_wrong_arguments(cause)}",
                                       sent)) from None
            if isinstance(cause, _Coded):
                raise _Coded(_echo_cut(str(cause), sent)) from None
            raise ToolError(_echo_cut(str(exc), sent)) from None

    async def run_stdio_async(self) -> None:
        # MCPServer's own run says nothing of list_changed in its capabilities.
        lowlevel = self._lowlevel_server
        async with stdio_server() as (read_stream, write_stream):
            await lowlevel.run(
                read_stream, write_stream,
                lowlevel.create_initialization_options(NotificationOptions(tools_changed=True)),
            )


def build_server(tools: Tools) -> MCPServer:
    server = _Server(
        tools.access,
        name="trove",
        version=metadata.version("trovemcp"),
        instructions=(
            "Answers questions over the local database of a Notion sync. "
            "It holds page properties, and page bodies where the sync keeps them: "
            "use the id and url in a result to read a page body through `read_body` "
            "where it is offered, "
            "or through a Notion client. Every answer "
            "carries `freshness` — when the sync last read the data without error, "
            "how old that is, and a warning when it has fallen behind — and each "
            "collection block says what a schema change took from it (`degraded`)."
        ),
    )

    def tool(**registration: Any) -> Callable[[Callable[..., str]], Callable[..., str]]:
        """`server.tool`, with refusals delivered as text.

        The SDK hands a client the message of a `ToolError` and hides any
        other exception behind `Error executing tool <name>`. A refusal is an
        answer — it names the collection, the field or the operator that was
        wrong — so it has to cross as a `ToolError`, or the agent learns only
        that something failed.
        """
        register = server.tool(**registration)

        def decorate(fn: Callable[..., str]) -> Callable[..., str]:
            @wraps(fn)
            def guarded(*args: Any, **kwargs: Any) -> str:
                try:
                    return fn(*args, **kwargs)
                except Refused as exc:
                    raise _Coded(str(exc)) from None
                except TroveError as exc:
                    raise ToolError(str(exc)) from None

            # A write learns its profile from the roots its client names with it.
            if registration["name"] in WRITE_TOOLS:
                return register(_with_call_roots(guarded, tools.access))
            return register(guarded)

        return decorate

    @tool(
        name="describe",
        description=(
            "The shape of the database: which collections exist, how many items "
            "each holds, what fields they carry, whether a collection covers "
            "the whole corpus or a time window, and which collections cannot be "
            "read. Each collection also gives its Notion data_source_id and, per "
            "stored property, `properties`: the Notion type, `options` of a select, "
            "multi_select or status, and the `target` of a relation (a collection "
            "name, else the data source id). `api_limits` lists what the Notion "
            "API cannot do at any level (a write that asks for it is refused "
            "api_unsupported). Call this before querying an unfamiliar workspace."
        ),
        annotations=READ_ONLY,
    )
    def describe() -> str:
        return _json(tools.describe())

    @tool(
        name="query",
        description=(
            "Select items from one collection. 'where' maps a field to a value "
            "for equality, or to an operator object: {\"in\": [...]}, "
            "{\"contains\": \"text\"} (a part of a text, ignoring case; on a list, "
            "such as tags, one whole element; on a relation, a part of the title of "
            "a related page, ignoring case, or its whole id; \"\" is refused), "
            "{\"exists\": true}, {\"before\": \"2026-01-01\"}, {\"after\": ...}, "
            "and the inclusive {\"on_or_before\": ...}, {\"on_or_after\": ...}. "
            "null (or {\"eq\": null}) finds the items with no value, as "
            "{\"exists\": false} does, an empty text too; {\"not\": null} the rest. "
            "A date bound may be a day word counted from today in the sync "
            "timezone: today, today+7d, today-30d, start_of_week (Monday), "
            "start_of_month, start_of_quarter; any other text that is not a "
            "date is refused. A stored date with a time is compared as the day "
            "it falls on in that timezone, by the offset there on that date "
            "(23:30Z is the next day at +02:00), "
            "which changes what before/after answer on a datetime field "
            "compared with a date; a bound with a time compares instants. "
            "A lone value (or eq) on a field that holds a list, such as tags, is "
            "refused rather than answered with nothing: use {\"contains\": value}. "
            "'id' is the page's id, with dashes or without, in either case, in braces "
            "or after urn:uuid:; a value of eq, in, not or not_in that is no page id "
            "is refused (invalid_value). "
            "A relation field is compared with the title of the page it points at "
            "as well as with its id: {\"Author\": \"Ada Corran\"}, {\"Author\": "
            "{\"in\": [\"Ada Corran\", \"Hal Brierley\"]}}, with every operator here. "
            "There and at the end of a path the id may be spelled in any way 'id' takes; "
            "a text that is no id is compared as it is. A text of 32 hex "
            "digits that is the title of one page and the id of another matches both, and "
            "not excludes both. "
            "A path through relations, field names joined by dots, reads a value of "
            "another collection: on reviews {\"Manuscript.Author\": \"Ada Corran\"} "
            "is the author of the reviewed manuscript, {\"Manuscript.Author.Imprint\": "
            "...} that author's imprint. A path reaches a set of values (a manuscript "
            "may have several authors) and is read like a list field, except that "
            "contains reads each value reached as it reads the end field itself: a "
            "part of a title, text or select, a whole element of a multi-select. A path "
            "that ends in a relation is compared as a relation field is: with the titles "
            "and the ids of the pages at its end, contains with a part of a title or a "
            "whole id, a whole list with the list of those titles or of those ids, in the "
            "order the path meets them, each relation on the way in the order query "
            "returns its ids (a title once; the id of a missing page stands after the "
            "titles). A page the database lacks "
            "on the way of a path hides what lies behind it, and its own id is no value "
            "of the path. A date at its end cannot be selected here. A path works in "
            "where and group_by only. "
            "Negations, the opposite of eq and of in: {\"not\": value} (for a list "
            "field: no element is that value; an item with no value passes) and "
            "{\"not_in\": [...]}. They compare whole values, so a part of a title that "
            "contains accepts passes not as well. "
            "An item a negation keeps although a link of it leads to a page the "
            "database lacks stays in the answer, and is named in 'undetermined' "
            "(present only then): the condition's 'fields' it hangs on, 'count' of "
            "all such matched items, a sample of their 'ids' and 'truncated'; whether "
            "they satisfy the condition is not known. The id of a missing page that a "
            "relation field or the end of a path points at is known, so a negation of "
            "ids spelled as the database holds them, alone or in a list, is not in "
            "doubt over it. "
            "Alternatives: {\"any_of\": [{...}, {...}]} keeps an item that "
            "satisfies any one of the listed conditions (inside one, all must "
            "hold); it sits beside other fields, which still all must hold. "
            "Where the sync keeps page bodies ([bodies] in trove.toml), "
            "{\"body\": {\"contains\": \"text\"}} keeps the pages whose title or body "
            f"holds the text (a part of it, ignoring case, 3 to {BODY_TEXT_MAX} characters; "
            "no other operator); 'body' in where is always the body, never a property of "
            "that name, which stays in the items and is named in 'degraded'. A page whose body the sync has not read yet matches no such "
            "condition, not even by its title, and is counted in 'degraded' "
            "(body_unread); contains on the title field finds it by title. Where bodies are "
            "not kept, or their index not built yet, the condition is refused. "
            "'state' is active, closed or any; 'order' is asc or desc, and a "
            "date field sorts by its date rather than by the object around it. "
            f"'limit' is 0 to {LIMIT_MAX}; page on with 'offset'. "
            "The answer reports how many items "
            "matched as well as how many were returned, so a truncated result is "
            "never mistaken for the whole of it. Items past "
            f"{ANSWER_CHARS_MAX} characters of JSON stop the answer before 'limit': "
            "it then says 'cut': 'chars' and 'next_offset', the offset to page on "
            "with (the first item comes whatever its size); a result cut by 'limit' "
            "alone has neither. A field in 'fields' of a type "
            "Trove does not read is left out of the items and named, with why, in "
            "'fields_not_returned'; the other fields are answered. As a condition "
            "or a sort such a field is refused."
        ),
        annotations=READ_ONLY,
    )
    def query(
        collection: str,
        where: dict[str, Any] | None = None,
        fields: list[str] | None = None,
        sort: str | None = None,
        order: str = "asc",
        limit: int = 50,
        offset: int = 0,
        state: str = "any",
    ) -> str:
        return _json(tools.query(collection, where, fields, sort, order, limit, offset, state))

    @tool(
        name="search",
        description=(
            "Find pages by the text of their title or body across collections at "
            "once: every collection whose page bodies the sync keeps ([bodies] in "
            "trove.toml), pages outside databases among them, or only those named in "
            "'collections'. The text is found as a part, ignoring case, 3 to "
            f"{BODY_TEXT_MAX} characters: the same as "
            "{\"body\": {\"contains\": text}} in query's where, "
            "with no other condition; deleted pages are not found. Each item is "
            "the page's 'id', its 'collection', its 'title', 'version', and a "
            "'fragment' of the body up to 80 characters on each side of the first "
            "place it holds the text ('…' where the body goes on; null when only "
            "the title holds it). A copy of a synced block is found by what it held "
            "when the body was last read, which may be behind its original until the "
            "weekly sweep, as in read_body. 'count' is how many pages matched, 'returned' how "
            f"many are listed, at most 'limit' (1 to {LIMIT_MAX}). A page whose body "
            "the sync has not "
            "read yet matches nothing: 'body_unread' counts them by collection. "
            "Where bodies are not kept, or a collection named keeps none, or their "
            "index is not built yet, search is refused; so is an empty "
            "'collections'. To narrow by properties "
            "too, use query with a condition on body."
        ),
        annotations=READ_ONLY,
    )
    def search(text: str, collections: list[str] | None = None, limit: int = 20) -> str:
        return _json(tools.search(text, collections, limit))

    @tool(
        name="aggregate",
        description=(
            "Group a whole collection and measure each group: metric is count, "
            "sum, min, max, avg or median, and anything but count needs a "
            "value_field of numbers: each of them reads only the items of a group "
            "that hold a number there, and a group with none gives null, sum 0. "
            "'group_by' is a "
            "field or a list of two, e.g. [\"Imprint\", \"Stage\"]: with a list "
            "each group is {\"key\": {\"Imprint\": ..., \"Stage\": ...}, \"value\": n}, "
            "a field holding several values (a relation, a multi-select) puts the "
            "item in each pair it makes, and an item empty in either field is "
            "counted in 'without_value'. "
            "Grouping by a relation field keys the groups by the name of what "
            "the relation points at rather than by its id. An item belonging to "
            "several groups is counted in each, so group totals can exceed "
            "item_count. An item whose reference leads to a page the database lacks is "
            "counted in 'unresolved'; one that also has a reference that leads somewhere "
            "stays in its groups and is counted in 'partly_unresolved' (present when "
            "not 0). Rows a 'where' negation kept for such a reference are named in "
            "'undetermined', as by query. 'group_by' may also be a path through relations, field "
            "names joined by dots: on reviews \"Manuscript.Author\" groups by the "
            "author of the reviewed manuscript and \"Manuscript.Author.Imprint\" by "
            "that author's imprint (a review of a manuscript with two authors is counted "
            "in both, and the answer says how many reviews in "
            "'counted_in_several_groups'); a path ending "
            "in a date can take a 'bucket'. This is the tool for questions about the shape of the "
            "whole corpus. For a date field, 'bucket' groups by when instead of "
            "by the stored text: day (\"2026-10-21\"), week (the Monday it starts "
            "on, \"2026-10-19\"), month (\"2026-10\"), quarter (\"2026-Q4\"), "
            "weekday (1..7, Monday is 1) or hour (0..23), read in the sync "
            "timezone as 'where' dates are, and listed in calendar order. A "
            "date with no time has no hour. An item with no date is counted in "
            "'without_value'. 'bucket' on a field that is not a date is refused."
        ),
        annotations=READ_ONLY,
    )
    def aggregate(
        collection: str,
        group_by: str | list[str],
        metric: str = "count",
        value_field: str | None = None,
        where: dict[str, Any] | None = None,
        state: str = "any",
        include_empty: bool = False,
        bucket: str | None = None,
    ) -> str:
        return _json(tools.aggregate(
            collection, group_by, metric, value_field, where, state, include_empty, bucket
        ))

    if tools.offers_briefing:
        @tool(
            name="briefing",
            description=(
                "The standing sections the config declares — what is live, what is "
                "overdue, what is waiting. Which sections exist is a property of the "
                "config rather than of the server. 'today' defaults to the "
                "current date in the sync timezone and is what date conditions are "
                "measured against."
            ),
            annotations=READ_ONLY,
        )
        def briefing(today: str | None = None) -> str:
            return _json(tools.briefing(today))

    if tools.offers_dossier:
        @tool(
            name="project_dossier",
            description=(
                "Everything pointing at one project, named by id or by title. Built "
                "from the items that point back to it; a field the sync could not "
                "read whole is named in 'truncated'. Each collection lists the fields "
                "that point at the project in 'fields' (one count over all of them; "
                "'field' is the first of them, kept for compatibility)."
            ),
            annotations=READ_ONLY,
        )
        def project_dossier(project: str) -> str:
            return _json(tools.project_dossier(project))

    @tool(
        name="status",
        description=(
            "When the sync last ran and how: its state per collection, its "
            "latest runs, its own metadata, and what degrades answers now. "
            "A collection whose page bodies the sync keeps ([bodies] in "
            "trove.toml) also has 'bodies_pending' (pages queued for their body), "
            "'bodies_first_done_at' (when none was left to read a first time) and "
            "'bodies_sweep_at' (when the weekly sweep last queued any); null "
            "until its bodies were first queued. "
            "'access' is this session's: the profile it writes by and "
            "'chosen_by' — env (the launcher named it), per_call (each write "
            "takes the profile its client's roots lie under when it is called; "
            "the journal of `writes` shows which), config_invalid (the profile "
            "file cannot be used now), conflict (the file names one directory "
            "in two profiles: no write goes by roots) or no_match (no profile "
            "has roots); 'detail', where there is one, says what is wrong with "
            "the profile file (why it cannot be used, that it lacks the "
            "launcher's profile, or which directory two profiles name); "
            "'roots' is null, for roots come only with a write."
        ),
        annotations=READ_ONLY,
    )
    def status() -> str:
        return _json(tools.status())

    @tool(
        name="writes",
        description=(
            "The journal of writes made through Trove, newest first: one row a "
            "call that reached trove-sync, refusals and dry runs included. A call "
            "the server refuses before that has no row: arguments the tool's "
            "schema does not take, a tool not offered, no profile to write by "
            "(forbidden), a broken profile file (config_invalid), a daemon that "
            "cannot be reached (sync_down). What trove-sync itself refuses has a "
            "row, forbidden for a collection the profile may not write included; "
            "list_views, which only reads, has none, refused or not. "
            "A row says who asked (profile, "
            "caller, and peer_uid: the uid of the account that connected to "
            "trove-sync, as the kernel told it), what it touched, its state "
            "(pending, done, refused, failed, unknown, dry_run) and the reason of a refusal, the write that "
            "reverted it, and the raw property objects before and after. A caller "
            "is the launcher's name, or else the profile's, '@' and the session's "
            f"directory as `status` names it. 'since' is {DATE_FORMS}, as in query's "
            "'where' (read in the sync timezone without an offset); 'page_id' and "
            "'caller' narrow the rows, 'caller' to the exact name; 'limit' is 1 to "
            f"{WRITES_MAX}. A 'before' or 'after' "
            f"of more than {WRITE_VALUE_CHARS_MAX} characters of JSON is null in the "
            "list, with '<before|after>_cut': true and '<before|after>_chars', its "
            "length; 'id', the id of a row, answers that row alone with both whole "
            "(none such: an empty list). Rows past "
            f"{ANSWER_CHARS_MAX} characters of JSON stop the answer before 'limit': it "
            "then says 'cut': 'chars' and 'next_before_id', to pass as 'before_id' "
            "for the older rows. 'id' and 'before_id' do not go together."
        ),
        annotations=READ_ONLY,
    )
    def writes(
        since: str | None = None,
        page_id: str | None = None,
        caller: str | None = None,
        limit: int = 50,
        id: int | None = None,
        before_id: int | None = None,
    ) -> str:
        return _json(tools.writes(since, page_id, caller, limit, id, before_id))

    if tools.offers_read_body:
        @tool(
            name="read_body",
            description=(
                "The body of one page as markdown. Where the sync keeps bodies "
                "([bodies] in trove.toml), a copy that is current comes from Trove's "
                "database with no request to Notion: 'source': 'db' and "
                "'body_synced_at'. A copy of a synced block in it holds what its original "
                "held when the body was last read: an edit of the original marks no edit "
                "of this page, so it may be behind until the weekly sweep reads the body "
                "again ('bodies_sweep_at' in status); read live, 'with_ids' too, it is "
                "current. Where trove.toml has a [write] table naming the sync "
                "daemon's socket (no profile is needed), any page Notion lets the "
                "sync's token read — a row of a collection or a page outside "
                "databases — is otherwise read from Notion now ('source': 'live'); "
                "with the daemon down, a copy that may be behind comes with "
                "'body_stale': true and a 'warning'. With no [write] only the copy "
                "answers: one that may be behind comes with 'body_stale': true and a "
                "'warning', and a page whose body the sync does not keep is refused "
                "with body_not_kept and why (not a page id, not in the database or "
                "out of its window, gone, its collection keeps no bodies, not read "
                "yet); 'body_version' is then only to know the version by, as there is "
                "nothing to write with. "
                "The answer: 'markdown' (paragraphs, headings 1-4, lists, to-dos, "
                "quotes, code, rules, bold, italic, strikethrough, code spans, links; "
                "a toggle, a callout, columns, a table, an image or a file and a block "
                "with children it cannot write back are rendered to be read: a line "
                "and its children, a quote, the content in turn, a GFM table, a link; "
                "a file Notion hosts is its placeholder <!-- notion:<type> <id> --> and "
                "its caption or name, with no link: its URL is signed for an hour; "
                "a block with nothing to read is a placeholder <!-- notion:<type> <id> -->), "
                "'body_version' to pass to a write of the body, and 'lossless': false "
                "when the markdown does not carry all of the body (a block rendered "
                "only to be read, a placeholder, a "
                "colour, underline, a mention). "
                f"A body comes in pieces of at most max_chars characters (at most "
                f"{PIECE_CHARS_MAX}, the default), cut at the end of a line, each "
                "line counted with its line break; a line longer than that alone "
                "comes whole, the one piece past max_chars: 'offset' where the piece begins, "
                "'next_offset' to pass as offset for the next one (null after the "
                "last) and 'total_chars' of the whole body. Every piece is cut from "
                "the whole body as it is read for that call, and carries the "
                "'body_version' of the whole: if a piece's body_version differs from "
                "the first one's, the body changed in between; start again with "
                f"offset=0. A body that takes more than {CALL_GETS_MAX} requests to "
                "Notion to read live is refused with body_too_large where the sync "
                "keeps no copy of it; a copy that may be behind is answered instead "
                "with 'body_stale': true and a 'warning'. 'with_ids': true reads the "
                "body live through the daemon (refused with sync_down without one) and "
                "puts the id of each block in the markdown, to name it to update_block: "
                "a line <!-- b:<id> --> before the block at its indent, at any depth, and "
                "for a row of a table at the end of its line; that markdown is for "
                "reading, not to write back, and its body_version is the same."
            ),
            annotations=LIVE_READ if tools.access.reads_live else READ_ONLY,
        )
        def read_body(page_id: str, offset: int = 0,
                      max_chars: int = PIECE_CHARS_MAX, with_ids: bool = False) -> str:
            return _json(tools.read_body(page_id, offset, max_chars, with_ids))

    if tools.access.reads_live:
        @tool(
            name="comments",
            description=(
                "The unresolved comments on one page, oldest first, read live from "
                "Notion by the sync daemon (the tool is here only when trove.toml has "
                "a [write] table naming its socket; no profile is needed). Notion "
                "gives 'created_time' to the minute: those of one minute stand as "
                "they were listed, not as they were made: the page's own first, then "
                "block by block, each list in Notion's order. Each one: "
                "'id', 'discussion_id' (the thread it is in: add_comment answers in "
                "it), 'created_time', 'created_by' (a user id), 'text' as markdown "
                "of one paragraph and 'lossless': false when the markdown does not "
                "carry all of it (a colour, underline, a mention). Without 'anchor' "
                "the threads on the page itself and on every block of its body are "
                "listed (not inside a sub-page or a database), one request to Notion "
                "a block; a comment on a block carries 'block': its 'id', 'type' and "
                "'text' (plain, cut at 80 characters). With 'anchor', a "
                "fragment of the text of exactly one block of the page as read_body "
                "gives it (markdown or plain text; not inside a sub-page or a "
                "database), the threads on that block are listed instead; copies of "
                "synced blocks are not searched, their blocks belong to another "
                "page; an anchor "
                "found in no block or in more than one is refused with invalid_value. "
                f"One call makes at most {CALL_GETS_MAX} requests to Notion, the body's "
                "and the "
                "lists' together: the page's list first, then the body as it is walked, "
                "each block's list in order. When they are spent the answer is what was read "
                "and 'next'; call again with after=<next> to go on (not with "
                "'anchor') from there, without reading again what was passed, so a "
                "body of any size is listed in turns; oldest first holds within one "
                "answer, not across them. Blocks put in above where it stands are not "
                "read when it goes on: to see them, start again without 'after'. An "
                "'after' whose block, or one it is under, is no longer where it "
                "was is refused with invalid_value: start again without it. The comments of one page or "
                "block that alone take more than a call's requests are refused with "
                "too_many_comments. With 'anchor' the body is read whole: one of more "
                f"than {CALL_GETS_MAX} requests is refused with body_too_large."
            ),
            annotations=LIVE_READ,
        )
        def comments(page_id: str, anchor: str | None = None, after: str | None = None) -> str:
            return _json(tools.comments(page_id, anchor, after))

        @tool(
            name="list_templates",
            description=(
                "The templates of one collection Trove syncs, read live from Notion by "
                "the sync daemon (here only when trove.toml has a [write] table naming "
                "its socket; no profile is needed): each 'id', 'name' and 'is_default'. "
                "Up to 100 an answer; when there are more, 'next': call again with "
                "after=<next>. An id or \"default\" goes as 'template' to create_page "
                "and apply_template."
            ),
            annotations=LIVE_READ,
        )
        def list_templates(collection: str, after: str | None = None) -> str:
            return _json(tools.list_templates(collection, after))

    if not tools.access.writes:
        return server

    @tool(
        name="update_page",
        description=(
            "Change properties or the icon of one page through the sync daemon, "
            "as the profile this server runs under allows. 'properties' maps a "
            "property name or id (a key that is the name of one and the id of "
            "another is refused, invalid_value) to a value in the form query "
            "answers with: text "
            "for title and rich_text, a number, true/false, an option name for "
            "select and status (an option the schema lacks is refused, "
            "unknown_option, unless the profile's create_options names that "
            "select or multi_select: then the name goes to Notion as given, which "
            "makes the option, and the answer's options_created lists it; a name "
            "with a comma is refused, a status option is never made), a list of "
            "names for multi_select, {start, end?, time_zone?} "
            "or null for a date, a list of page ids for a relation or people, "
            "{lat, lon, name?, address?, aws_place_id?, google_place_id?} or null "
            "for a place (no lookup from a name or address), {state: \"verified\", "
            "date?} (start and end with a time) or {state: \"unverified\"} for a "
            "verification (wiki databases only; Notion sets verified_by), a list "
            "of {name, url} for files, each an https link, the whole list replaced "
            "(a file Notion hosts, which query shows with url null, is not written "
            "by its link: api_unsupported; a write that would lose one is "
            "update_page_destructive). "
            "Formulas, rollups and other computed properties are refused. "
            "'expected_version' is the version query gave for the page; if the "
            "page changed since, nothing is written (version_conflict). The version "
            "is of the properties: the body, the cover and comments are not "
            "compared, nor the icon but for one Notion hosts. Notion takes no condition on a write, so an edit made in "
            "Notion at the same moment, after the daemon's last look, to a field "
            "this call writes is written over. 'icon' is "
            "one emoji (over an icon Notion hosts, which no link puts back, it is "
            "update_page_destructive). A page outside databases has one property, its title. "
            "'dry_run' checks everything and returns the request it "
            "would send, writing nothing. 'allow_flatten' lets a write replace "
            "formatted text with plain text. The answer carries the page as "
            "query would show it now, its new version and what changed; a "
            "refusal starts with its code."
        ),
        annotations=WRITES,
    )
    def update_page(
        page_id: str,
        expected_version: str,
        properties: dict[str, Any] | None = None,
        icon: str | None = None,
        dry_run: bool = False,
        allow_flatten: bool = False,
    ) -> str:
        return _json(tools.update_page(
            page_id=page_id, expected_version=expected_version, properties=properties,
            icon=icon, dry_run=dry_run, allow_flatten=allow_flatten,
        ))

    @tool(
        name="update_page_destructive",
        description=(
            "The write of update_page, in the same arguments, for one that replaces "
            "files Notion hosts — in a files property, whose write replaces the whole "
            "list, or the page's icon: Notion takes such a file back only by a file "
            "upload, so they are lost. A "
            "person confirms each call. There is no revert. An edit made in Notion at "
            "the same moment is written over, as by update_page. A write that loses no "
            "such file is refused here (invalid_value): it is update_page."
        ),
        annotations=WRITES,
        meta=CONFIRM,
    )
    def update_page_destructive(
        page_id: str,
        expected_version: str,
        properties: dict[str, Any] | None = None,
        icon: str | None = None,
        dry_run: bool = False,
        allow_flatten: bool = False,
    ) -> str:
        return _json(tools.update_page(
            "update_page_destructive", page_id=page_id, expected_version=expected_version,
            properties=properties, icon=icon, dry_run=dry_run, allow_flatten=allow_flatten,
        ))

    # Said by each tool that takes a template: Notion applies it after it answers,
    # so no check of the write sees the body it leaves.
    _template_unweighed = (
        "The template's content is not weighed: the body it leaves may take more than "
        f"{CALL_GETS_MAX} requests to Notion to read, more than one call makes. read_body "
        "then answers only from the sync's copy (body_too_large without one), and "
        "append_body, replace_body, update_block and delete_blocks refuse the page with "
        "body_too_large: such a body is edited in Notion."
    )

    @tool(
        name="create_page",
        description=(
            "Make one page in a collection Trove syncs, or under a page, through "
            "the sync daemon, as the profile this server runs under allows (level "
            "write). 'parent' is {\"collection\": \"<name>\"} or "
            "{\"page_id\": \"<id>\"}: a page under a page (a row's too) is a page "
            "outside databases, whose one property is its title, and takes no "
            "'idempotency_key' — after a lost answer it is not looked for. "
            "'properties' maps a property name or "
            "id (a key that is the name of one and the id of another is refused) "
            "to a value in the same form as update_page takes. 'icon' is one "
            "emoji. 'body' is the page's text in markdown, the subset read_body "
            "gives: paragraphs, headings 1-4, lists, to-dos (- [ ]), quotes, fenced "
            "code with a language, rules (---), bold, italic, strikethrough, code "
            "spans, links, <empty-block/> for an empty paragraph; a backslash before "
            "a sign writes the sign itself. Anything else (an image, HTML, a heading "
            "of level 5) is refused by its line, and so is a body one request cannot "
            "carry: more than 100 blocks side by side or nesting deeper than 2 levels; "
            f"one read_body could not read back (more than {CALL_GETS_MAX} requests to Notion, "
            "about one per block with children) is body_too_large. "
            "'idempotency_key' (up to 200 "
            "characters, chosen from what the page means, e.g. '<import-batch>:<row>') "
            "makes a repeat return the same page with created: false instead of "
            "a second one, even after a lost answer; without it a create is not "
            "idempotent and a repeat makes another page. After a lost answer the "
            "page is looked for among the collection's fresh pages that this "
            "integration made and no other write did, then held to what was asked "
            "(fields, icon, the plain text of the body): one a person edited since is "
            "still taken, with not_as_asked naming what differs, and its revert does "
            "not trash it; one that differs and was made over two minutes after the "
            "answer was lost is another's (two installs on one token): "
            "ambiguous_retry, nothing made, use a new key. A repeat with the key and other "
            "values: after a page made, idempotency_mismatch; after a lost answer, "
            "the same look — found, that page with input_differed: true; none, the "
            "new values are made. "
            "'template' is \"default\" (the collection's default template) or the "
            "id of a template page of the collection; only with a collection "
            "parent and without 'body', for the template provides the content. "
            "Notion applies it after it answers: the body is empty at first and "
            "filled within seconds, so read_body or append_body after that; the "
            "answer's 'template' says so. " + _template_unweighed + " A collection "
            "without a default template, "
            "or an id Notion does not have, is Notion's refusal. "
            "'dry_run' checks "
            "everything and returns the request it would send. The answer carries "
            "the page's id, url, the page as query would show it and its version; "
            "revert moves it to the trash while its fields and body are as made; it "
            "is version_conflict if they changed, and always for a page made from a "
            "template or whose body could not be read after: then trash_page with "
            "expected_version. A refusal starts with its code."
        ),
        annotations=WRITES,
    )
    def create_page(
        parent: dict[str, Any],
        properties: dict[str, Any],
        icon: str | None = None,
        body: str | None = None,
        template: str | None = None,
        idempotency_key: str | None = None,
        dry_run: bool = False,
    ) -> str:
        return _json(tools.create_page(
            parent=parent, properties=properties, icon=icon, body=body,
            template=template, idempotency_key=idempotency_key, dry_run=dry_run,
        ))

    # What the answer of a write of a body says when the body read after it is not
    # the one it left (`sync/body_write.py`, `_finished`).
    _not_as_left = (
        "'body_version' is null where the body could not be read after the write, and, "
        "with a 'warning' that says so, where the body read is not the one the write left: "
        "someone edited it meanwhile, or Notion keeps the text in another form. The write "
        "landed, but revert does not undo it: read_body before writing again."
    )

    def _looked_at(what: str, lost: str) -> str:
        """When a write that erases `what` reads the body, and what an edit then meets."""
        return (f"The body is read before the first request, and again before a request is "
                f"sent again (after a 429, or a lost answer): {what} changed meanwhile is "
                "left as it is, and the write stops. With no such repeat, or after its last "
                f"look, an edit made in Notion {lost}. ")

    @tool(
        name="append_body",
        description=(
            "Add markdown to the body of one page through the sync daemon, as the "
            "profile this server runs under allows (level write). 'markdown' is "
            "the subset create_page takes for 'body'; anything else is refused by "
            "its line. 'expected_body_version' is the body_version read_body gave: "
            "a body changed since is not written (version_conflict). 'position' is "
            "\"end\" (the default), \"start\" or {\"after_block\": \"<id>\"} with "
            "the id of a block of the body's top level, as a placeholder of "
            "read_body names it. A long text goes in several requests to Notion, "
            "in order; at most 1000 blocks in one call, none to a body read_body "
            "does not read before the write and none after which "
            f"read_body could not read the body back (more than {CALL_GETS_MAX} "
            "requests to Notion), and none whose requests together (reading the "
            "body, writing the markdown, reading it back) take longer than the "
            f"{CALL_SECONDS_MAX:.0f} s of one call, {_PRICES}: body_too_large, "
            "before anything is sent, and the refusal says whether a smaller "
            "piece of the markdown still fits (blocks of the top level, each "
            "whole with what is under it) or not even the smallest, which is "
            "then added by hand in Notion; one that fits only without the wait for "
            "another write under way is refused with busy: call again. If a "
            "request fails in the middle, what was written stays: the refusal "
            "(partial_write) and the journal say how many blocks of how many, and "
            "a call again with "
            "the same expected_body_version is a version_conflict — read the body "
            "first. 'dry_run' checks everything and returns the first request it "
            "would send. The answer carries 'written' and the new 'body_version'. "
            f"{_not_as_left} "
            "revert puts back the body as it was before, if it has not changed "
            "since. A refusal starts with its code."
        ),
        annotations=WRITES,
    )
    def append_body(
        page_id: str,
        markdown: str,
        expected_body_version: str,
        position: str | dict[str, str] = "end",
        dry_run: bool = False,
    ) -> str:
        return _json(tools.append_body(
            page_id=page_id, markdown=markdown, expected_body_version=expected_body_version,
            position=position, dry_run=dry_run,
        ))

    @tool(
        name="replace_body",
        description=(
            "Make the body of one page the given markdown through the sync daemon, "
            "as the profile allows (level write): the markdown (the subset "
            "append_body takes; empty empties the body) is appended at the end, "
            "then every block of the body before it goes to Notion's trash, its "
            "children with it — restorable there, not deleted. "
            "'expected_body_version' is the body_version read_body gave: a body "
            "changed since is not written (version_conflict). A body read_body "
            "gives with 'lossless': false (a placeholder, a sub-page, a database, "
            "a colour, underline, a mention) is refused: replacing it would trash "
            "what markdown cannot write back; use append_body. "
            + _looked_at("an old block", "goes to the trash with the old block")
            + "A body read_body "
            f"could not read back (more than {CALL_GETS_MAX} requests to Notion), "
            "or a replace whose requests together (reading the body, writing the "
            "new one, a request to trash each old block of the top level, reading "
            f"it back) take longer than the {CALL_SECONDS_MAX:.0f} s of one call, "
            f"{_PRICES}, is refused with body_too_large before "
            "anything is sent; one that fits only without the wait for another "
            "write under way, with busy: call again. If a request fails "
            "in the middle, the refusal (partial_write once something landed) "
            "and the journal say how many new blocks "
            "were written and how many old ones trashed. 'dry_run' checks "
            "everything and returns the first request it would send. The answer "
            "carries 'written', 'trashed' and the new 'body_version'. "
            f"{_not_as_left} revert brings back the body before, if it has not "
            "changed since, in parts where one call does not hold it: its answer's "
            "'left' lists the blocks still to trash, and revert again goes on (see "
            "revert). The blocks then are new ones, but where the replace stopped "
            "before it trashed an old one. A refusal starts with its code."
        ),
        annotations=WRITES,
    )
    def replace_body(
        page_id: str, markdown: str, expected_body_version: str, dry_run: bool = False
    ) -> str:
        return _json(tools.replace_body(
            page_id=page_id, markdown=markdown, expected_body_version=expected_body_version,
            dry_run=dry_run,
        ))

    @tool(
        name="update_block",
        description=(
            "Make one block of the body of one page the given markdown through the "
            "sync daemon, as the profile allows (level write), its children left as "
            "they are. 'block_id' is the id read_body with_ids names, at any depth; "
            "a block inside a copy of a synced block belongs to the page of the "
            "original and is refused with invalid_value: write it there. "
            "'markdown' is one block of the subset append_body takes, without "
            "children, of the block's own type: a paragraph, a heading 1-4 that does "
            "not fold, a list item, a to-do, a quote, code; a row of a table is one "
            "line of a GFM table, | a | b |, as many cells as the table is wide, "
            "<br> for a line break in a cell; an empty paragraph is <empty-block/>, "
            "and an empty markdown is refused. Refused with invalid_value: another "
            "type (delete the block and append_body the new one after_block), more "
            "than one block, a block of another type (a rule, a toggle, a callout, "
            "a table itself, columns, a file), and a block holding what markdown "
            "does not carry (a colour, underline, a mention), which the write would "
            "take away. 'expected_body_version' is the body_version read_body gave: "
            "a body changed since is not written (version_conflict). "
            + _looked_at("a block", "to the block is written over")
            + "The answer "
            "carries the new 'body_version', to write the next block without "
            f"reading again. {_not_as_left} 'dry_run' checks everything and returns the request it "
            "would send. revert puts the block's markdown before back, if the body "
            "has not changed since. A refusal starts with its code."
        ),
        annotations=WRITES,
    )
    def update_block(
        page_id: str, block_id: str, markdown: str, expected_body_version: str,
        dry_run: bool = False,
    ) -> str:
        return _json(tools.update_block(
            page_id=page_id, block_id=block_id, markdown=markdown,
            expected_body_version=expected_body_version, dry_run=dry_run,
        ))

    # What a trash of blocks needs beside write, by the table the daemon decides by.
    _trash_levels = ", and ".join(
        f"{level} where a block is or holds a {kind.removeprefix('child_')}"
        for kind, level in TRASH_LEVEL.items()) \
        + "; what is inside such a page or database goes with it and adds no level"

    @tool(
        name="delete_blocks",
        description=(
            "Send blocks of the body of one page to Notion's trash through the sync "
            f"daemon, as the profile allows (level write, and {_trash_levels}), each "
            "with its children — restorable there, not deleted. What a block holds is "
            "read before the first request, and again before a request is sent again (after "
            "a 429, or a lost answer): blocks changed meanwhile are left as they are, and "
            "the call stops (version_conflict, or partial_write once a block is in the "
            "trash). With no such repeat, or after its last look, an edit made in Notion "
            "goes to the trash with the block, and a page or database put in it goes "
            "with it at the level already held. 'block_ids' are the ids read_body "
            "with_ids names, at any depth, none twice and none inside another named "
            f"(at most {trashes_max()}); a block inside a copy of a synced block "
            "belongs to the page of the original and is refused with invalid_value, "
            "the copy itself is a block of this page. 'expected_body_version' is the "
            "body_version "
            "read_body gave: a body changed since is not touched (version_conflict). "
            "One call is one write of the journal, one request to Notion a block; a "
            "call whose requests together (reading the body, a request to trash each "
            "block, reading it back) take longer than the "
            f"{CALL_SECONDS_MAX:.0f} s of one call, {_PRICES}, is refused with "
            "body_too_large before anything is sent. Requests slower than their price, "
            "or a wait Notion asks for (429), stop it by the clock: no request is sent that would end past those "
            "seconds, 'left' in the answer names the blocks not trashed, and a call "
            "again with them and the new body_version trashes them; a revert stopped "
            "so names in 'left' the blocks still in the trash, and a revert again "
            "takes them out. If a request fails in the "
            "middle, the refusal and the journal name the blocks trashed and those "
            "left, and a call again with the same expected_body_version is a "
            "version_conflict. The answer carries 'trashed', 'left', the new 'body_version' "
            f"and 'revertible'. {_not_as_left} 'dry_run' checks everything, sends nothing and says "
            "'revertible' too. revert takes the blocks out of the trash, if the body "
            "has not changed since; Notion puts each at the end of its parent, so "
            "revert is refused (the blocks stay in the trash, the page history in "
            "Notion brings them back) unless each stood at the end of its parent, "
            "after it only blocks trashed by the same call: 'revertible' says which. "
            "A refusal starts with its code."
        ),
        annotations=WRITES,
    )
    def delete_blocks(
        page_id: str, block_ids: list[str], expected_body_version: str, dry_run: bool = False,
    ) -> str:
        return _json(tools.delete_blocks(
            page_id=page_id, block_ids=block_ids, expected_body_version=expected_body_version,
            dry_run=dry_run,
        ))

    _template_applied = (
        "'template' is \"default\" (the collection's default template) or the id of a "
        "template page of the collection (list_templates gives them). Notion applies it "
        "after it answers, its content and its properties, within seconds to a minute; "
        "nothing says when: read_body to see it. " + _template_unweighed + " A lost "
        "answer is not sent again "
        "(outcome_unknown: read the page). 'dry_run' checks everything and returns the "
        "request it would send. A refusal starts with its code."
    )

    @tool(
        name="apply_template",
        description=(
            "Apply a template to one page of a collection through the sync daemon, as "
            "the profile allows (level write): the template's content goes after the "
            "body the page has. " + _template_applied + " There is no revert: what the "
            "template added is taken away by hand or with replace_body."
        ),
        annotations=WRITES,
    )
    def apply_template(page_id: str, template: str, dry_run: bool = False) -> str:
        return _json(tools.apply_template(
            "apply_template", page_id=page_id, template=template, dry_run=dry_run))

    @tool(
        name="apply_template_destructive",
        description=(
            "Erase the body of one page of a collection and apply a template in its "
            "place, through the sync daemon (level write). A person confirms each call. "
            "There is no revert: Notion cannot bring an erased body back through its API; "
            "the journal keeps the body as it was as markdown ('before' in writes). "
            "The erase takes everything in the body, sub-pages and databases in it "
            "too, so a body holding what markdown does not carry (a placeholder, a "
            "sub-page, a database, a colour, underline, a mention) is refused "
            "(invalid_value), as by replace_body. 'expected_body_version' is the "
            "body_version read_body gave: a body changed since is not erased "
            "(version_conflict). " + _template_applied
        ),
        annotations=WRITES,
        meta=CONFIRM,
    )
    def apply_template_destructive(
        page_id: str, template: str, expected_body_version: str, dry_run: bool = False
    ) -> str:
        return _json(tools.apply_template(
            "apply_template_destructive", page_id=page_id, template=template,
            expected_body_version=expected_body_version, dry_run=dry_run))

    @tool(
        name="add_comment",
        description=(
            "Add a comment to one page through the sync daemon, as the profile "
            "allows (level comment on that page, which write and admin include); with "
            "'discussion_id', one that comments gives for that page, it is a reply "
            "in that thread. With 'anchor', a fragment of the text of exactly one "
            "block of the page as read_body gives it (markdown or plain text; not "
            "inside a sub-page or a database; copies of synced blocks are not "
            "searched, their blocks belong to another page), the comment is on "
            "that block, and "
            "a reply in a thread of that block takes the same anchor; an anchor "
            "found in no block or in more than one is refused with invalid_value "
            "and nothing is sent. 'text' is markdown "
            "of one paragraph: bold, italic, strikethrough, code spans and links; "
            "a heading, a list, a quote, code or a second paragraph is refused by "
            "its line. The answer carries 'comment_id' and 'discussion_id', and "
            "'block_id' with an anchor. A "
            "comment has no revert; the journal keeps its text. 'dry_run' checks "
            "everything and returns the request it would send. If the answer from "
            "Notion is lost, the comment may or may not be there "
            "(outcome_unknown). 'idempotency_key' (up to 200 characters, chosen "
            "from what the comment means) makes a repeat of the same request "
            "return the same comment with created: false instead of a second one, "
            "even after a lost answer: the comments the integration made since "
            "on that page or block (in that thread for a reply) that no other "
            "write made are looked through, by their author; one resolved in the "
            "meantime is not listed by Notion and so not found. The one found is "
            "held to the plain text asked: one that differs is still taken, with "
            "not_as_asked: [\"text\"]; one that differs and was made over two minutes "
            "after the answer was lost is another's (two installs on one token): "
            "ambiguous_retry, nothing sent, use a new key. A repeat with the key and "
            "another text: after a comment made, idempotency_mismatch; after a lost "
            "answer, the earlier text is looked for — found, that comment with "
            "input_differed: true; none, the new text is sent. Without it "
            "look before adding it again. A refusal starts with its code."
        ),
        annotations=WRITES,
    )
    def add_comment(
        page_id: str, text: str, discussion_id: str | None = None,
        anchor: str | None = None, idempotency_key: str | None = None,
        dry_run: bool = False,
    ) -> str:
        arguments: dict[str, Any] = {"page_id": page_id, "text": text, "dry_run": dry_run}
        if discussion_id is not None:
            arguments["discussion_id"] = discussion_id
        if anchor is not None:
            arguments["anchor"] = anchor
        if idempotency_key is not None:
            arguments["idempotency_key"] = idempotency_key
        return _json(tools.add_comment(**arguments))

    @tool(
        name="trash_page",
        description=(
            "Move one page to Notion's trash through the sync daemon, as the "
            "profile allows (level delete). Notion keeps a page in the trash for "
            "30 days and then deletes it for good; until then restore_page or "
            "revert brings it back. Nothing in Trove deletes a page for good. "
            "'expected_version', if given, is the version query gave: a page "
            "changed since is not trashed (version_conflict). The version is of the "
            "properties: the body, the icon, the cover and comments are not "
            "compared. Notion takes no condition on a write, so an edit made in "
            "Notion at the same moment, after the daemon's last look, goes to the "
            "trash with the page: restore_page brings it back. 'dry_run' checks "
            "everything and returns the request it would send."
        ),
        annotations=WRITES,
    )
    def trash_page(
        page_id: str, expected_version: str | None = None, dry_run: bool = False
    ) -> str:
        return _json(tools.trash_page(
            page_id=page_id, expected_version=expected_version, dry_run=dry_run,
        ))

    @tool(
        name="restore_page",
        description=(
            "Take one page out of Notion's trash through the sync daemon, as the "
            "profile allows (level delete). A page more than 30 days in the trash "
            "is deleted for good by Notion and cannot be restored: Notion's "
            "refusal comes back as notion_error. 'dry_run' checks everything and "
            "returns the request it would send."
        ),
        annotations=WRITES,
    )
    def restore_page(page_id: str, dry_run: bool = False) -> str:
        return _json(tools.restore_page(page_id=page_id, dry_run=dry_run))

    @tool(
        name="revert",
        description=(
            "Undo one done write from the journal ('writes'), by its write_id: an "
            "update_page gets back the values the page held before it, formatting "
            "included, if the page has not changed since (else version_conflict: "
            "undo by hand; so too where it wrote the icon and Notion hosts the "
            "one there now); a create_page goes to the trash; an option either of "
            "them made (options_created) stays in the schema; a trash_page is "
            "restored, a restore_page trashed; a "
            "revert is undone the same way. A revert that trashes a page (of a "
            "create_page or a restore_page) is version_conflict if the page's fields "
            "or body changed after the write, or if the write kept no version of "
            "the body: to trash it all the same, trash_page with expected_version "
            "from query. The icon, the cover and comments are not compared: a page "
            "where only they changed still goes to the trash. Notion takes no "
            "condition on a write, so an edit made in Notion at the same moment, "
            "after the daemon's last look, goes to the trash with the page: "
            "restore_page brings it back. "
            "A revert that restores a page is version_conflict if its "
            "fields changed in the trash. "
            "A move_page moves the page back to the parent it left, if it is still "
            "where the move put it. "
            "An append_body sends the blocks it made to the trash, as many as one "
            "call holds: the answer's 'left' lists those still to trash, and a "
            "revert of the same write_id again goes on with them, until 'left' is "
            "empty; a failure part way names them the same way. The revert of that "
            "revert puts back only the blocks it took out, where they stood, by one "
            "append, the blocks around them left as they are; its own revert sends the "
            "blocks it made to the trash. "
            "A replace_body gets back the body before it, in parts the same way: where "
            "the replace stopped before it trashed an old block, only its own blocks go "
            "to the trash and the old ones keep their ids; else the body before is "
            "written whole at the end, as new blocks, and read back, and only then the "
            "blocks that stood before it go to the trash, as many as the call still "
            "holds. 'left' lists the blocks still to trash, and a revert of the same "
            "write_id again goes on with them, until 'left' is empty; between the calls "
            "the page holds both bodies. A body before that one call does not write "
            "back (more blocks than a call writes, or requests past its seconds) is "
            "refused with body_too_large and the way to put it back by hand; where the "
            "body was edited between the calls (version_conflict), the refusal names "
            "the blocks left and how to trash them by delete_blocks; where a revert "
            "broken off had left a part of the body before at the end of the page, "
            "or all of it, "
            "the refusal says so and names the way to put the body back by hand. "
            "The body is read "
            "before "
            "the first request of a revert of a write of a body, and again before one is "
            "sent again (but by that of a delete_blocks: a block taken out of the trash "
            "twice takes no edit away): a body changed since the write is version_conflict, and so is one "
            "whose write answered with 'body_version' null. The revert of a replace_body, "
            "an update_block or a delete_blocks is such a write itself: its 'body_version' "
            "is null, with a 'warning', in the same cases. A revert of an "
            "append_body or a delete_blocks whose outcome is unknown no longer "
            "blocks the next revert of it: that one reads the body and goes on from "
            "it, where "
            "it is a body the one unknown can have left; else version_conflict, "
            "nothing sent. "
            "A change of a schema gets back its names, configurations, title and "
            "icon; a change that added a property or an option is refused whole "
            "(invalid_value), nothing of it put back: an added property goes by "
            "update_schema_destructive, an added option by hand in Notion, the rest "
            "by update_schema. A change that answered with 'schema_hash' null is "
            "version_conflict (invalid_value where it added a property or an "
            "option). The answer of a revert of a schema change carries "
            "'collection_diff' as update_schema's does ({title or icon: [what the "
            "write left, what the revert put back]}). A database gets back its "
            "fields, a trash of it is restored; a made view is deleted, an updated one gets back its "
            "fields; a destructive schema change, a deleted view and an applied "
            "template have none. "
            "The profile needs the level of what "
            "the revert does (write for an update, delete for the trash, a create "
            "included, admin for a schema, a database, a view or a move). Blocks of a "
            "delete_blocks taken out of the trash, and those of an append_body sent "
            f"there, need write, and {_trash_levels}; a delete_blocks whose row does "
            "not say what it took (journaled by an earlier version), admin. The revert "
            "of a delete_blocks has no revert of its own (invalid_value): to trash its "
            "blocks again, delete_blocks them. A write "
            "already reverted, or one whose outcome is unknown, is refused. "
            "'dry_run' checks everything and returns the request it would send."
        ),
        annotations=WRITES,
    )
    def revert(write_id: int, dry_run: bool = False) -> str:
        return _json(tools.revert(write_id=write_id, dry_run=dry_run))

    _schema_changes = (
        "'changes' is a list, each {\"op\": ...}: add_property {name, type, config?} — "
        "config in the API's schema form, e.g. {\"format\": \"percent\"} for a number; "
        "rename_property {property, name}; set_config {property, config} — a formula's "
        "expression, a rollup's function, a number's format (not the options of a select: "
        "add_options; not what a relation points to: update_schema_destructive); add_options {property, options: "
        "[{name, color?, description?, group?}]} for select, multi_select and status "
        "(group: To-do, In progress or Complete); update_options {property, options: "
        "[{id or name, color?, description?, group?}]} changes options held — found by "
        "id or name, never renamed (api_unsupported); set_title {title}; set_icon {icon: "
        "emoji or null}. 'property' is a name or an id; a key that is the name of one "
        "property and the id of another is refused (invalid_value). add_property under "
        "a name Notion reads as an id — 'title', or the id of a property the schema "
        "holds — is refused (invalid_value): Notion would change that property. "
        "'expected_schema_hash' is the "
        "schema_hash describe gives for the collection: a schema changed since is "
        "version_conflict and nothing is written. What describe lists in api_limits "
        "is refused (api_unsupported). Up to 100 options; Notion's own "
        "limits (a schema of 50 KB) come back as notion_error. "
        "A relation not single_property is two-way: Notion adds its other side to the "
        "target's schema, so the profile needs admin on the target collection too, "
        "and on the collection a two-way relation leaves (retarget, one-way, removal) "
        "(forbidden otherwise). "
    )

    @tool(
        name="update_schema",
        description=(
            "Change the schema of one collection Trove syncs, through the sync daemon, "
            "as the profile allows (level admin): one PATCH of its data source. "
            + _schema_changes
            + "'dry_run' checks everything and returns the request it would send. The "
            "answer carries the new schema and its schema_hash, 'diff' ({property name "
            "before: [before, after]}) and 'collection_diff' ({title or icon: [before, "
            "after]} for those the call set, the title as plain text, {} for none); "
            "'schema_hash' null with a "
            "'warning' is a change that landed while the schema read after it is not "
            "the one it left (someone edited it, or Notion gives it otherwise or late), "
            "or whose answer was lost: read describe before the next change; revert "
            "does not undo it: version_conflict (invalid_value where it added a property "
            "or an option). revert puts back names, "
            "configurations, the title and the icon, and the colour, description and "
            "group of options; a change that added a property or an option is refused "
            "whole (invalid_value), its names, title and icon included: an added "
            "property goes by update_schema_destructive, an added option by hand in "
            "Notion, the rest by update_schema. A refusal starts with its code."
        ),
        annotations=WRITES,
    )
    def update_schema(
        collection: str, changes: list[dict[str, Any]], expected_schema_hash: str,
        dry_run: bool = False,
    ) -> str:
        return _json(tools.admin(
            "update_schema", collection=collection, changes=changes,
            expected_schema_hash=expected_schema_hash, dry_run=dry_run,
        ))

    @tool(
        name="update_schema_destructive",
        description=(
            "Delete a property of a collection, change its type or remove options, "
            "through the sync daemon, as the profile allows (level admin). Values can "
            "be lost: a deleted property takes its values out of every page, a changed "
            "type can leave them unreadable, and a removed option is cleared from the "
            "pages that hold it. A person confirms each call. There is no revert: a "
            "deleted property comes back only by hand in Notion; a removed option by "
            "add_options of the same name, which makes a new id and has given the pages "
            "their values back (Notion documents neither way: do not count on it). "
            "'changes' is a list of "
            "{\"op\": \"delete_property\", property}, {\"op\": \"change_type\", "
            "property, type, config?}, {\"op\": \"remove_options\", property, options: "
            "[name or id]} of a select, multi_select or status, and "
            "{\"op\": \"set_config\", property, config} "
            "of a relation pointed at another data source or made one-way; the title "
            "is neither deleted nor converted. A deleted or converted files property "
            "loses the files Notion hosts, which only a file upload writes back: they "
            "are read live from Notion just before the request is sent, and again "
            "before it is sent again, and the answer gives them in lost_files "
            "({property: {page_count, pages: [{page_id, files}]}}: pages holds only "
            "the first ones, the write's row keeps all), a dry_run too. "
            "'collection_diff' of the answer is always {}: no such change sets the "
            "title or the icon. "
            "'expected_schema_hash' is the schema_hash describe gives. An answer with "
            "'schema_hash' null and a 'warning': the change landed, but someone may have "
            "edited the schema meanwhile; read describe before the next change. 'dry_run' "
            "returns the request it would send."
        ),
        annotations=WRITES,
        meta=CONFIRM,
    )
    def update_schema_destructive(
        collection: str, changes: list[dict[str, Any]], expected_schema_hash: str,
        dry_run: bool = False,
    ) -> str:
        return _json(tools.admin(
            "update_schema_destructive", collection=collection, changes=changes,
            expected_schema_hash=expected_schema_hash, dry_run=dry_run,
        ))

    @tool(
        name="update_database",
        description=(
            "Change the database that holds a collection: its title, description, "
            "icon (one emoji), cover (an image URL), is_inline, is_locked (locked from "
            "editing in the Notion app). Notion does not remove the icon or the cover "
            "of a database: 'clear' naming icon or cover is refused api_unsupported; "
            "remove them in Notion. Level admin on every collection of that "
            "database: a database holding a data source Trove does not sync is "
            "refused. revert puts back what it changed, but not an icon or a cover "
            "put where none was: 'revertible' in the answer says so before. "
            "'dry_run' returns the request it would send and 'revertible'."
        ),
        annotations=WRITES,
    )
    def update_database(
        collection: str, title: str | None = None, description: str | None = None,
        icon: str | None = None, cover: str | None = None, is_inline: bool | None = None,
        is_locked: bool | None = None, clear: list[str] | None = None,
        dry_run: bool = False,
    ) -> str:
        return _json(tools.admin(
            "update_database", collection=collection, title=title, description=description,
            icon=icon, cover=cover, is_inline=is_inline, is_locked=is_locked, clear=clear,
            dry_run=dry_run,
        ))

    @tool(
        name="create_database",
        description=(
            "Make a database under a page through the sync daemon (level admin over "
            "'*', or over a page:<id> at or above the parent; 'pages' is not enough). "
            "'parent' is {\"page_id\": \"<id>\"} of a page Trove holds. 'title' "
            "names the database, and its collection is named after it. 'properties' "
            "is the schema in the form of the Notion API, {name: {<type>: "
            "<configuration>}}, as update_schema's config, with one title property; "
            "a relation not single_property needs admin on its target collection too. "
            "Trove syncs the new collection at once; the answer gives its name: to "
            "write its pages, name it in the profile. A lost answer is not looked "
            "for: outcome_unknown, look in Notion before making it again. revert "
            "moves the database to the trash. 'dry_run' returns the request it "
            "would send."
        ),
        annotations=WRITES,
    )
    def create_database(
        parent: dict[str, Any], title: str, properties: dict[str, Any],
        dry_run: bool = False,
    ) -> str:
        return _json(tools.admin(
            "create_database", parent=parent, title=title, properties=properties,
            dry_run=dry_run,
        ))

    @tool(
        name="trash_database",
        description=(
            "Move the database that holds a collection to Notion's trash, with every "
            "collection in it, through the sync daemon (level admin on each of them). "
            "A database inline in the body of a page is part of that page: delete_blocks "
            "of its block (admin on the page) or trash_page of the page (delete on it) "
            "takes it along, with no level on its own collection asked. "
            "restore_database or revert brings it back while Notion keeps it. "
            "'dry_run' returns the request it would send."
        ),
        annotations=WRITES,
    )
    def trash_database(collection: str, dry_run: bool = False) -> str:
        return _json(tools.admin("trash_database", collection=collection, dry_run=dry_run))

    @tool(
        name="restore_database",
        description=(
            "Take the database that holds a collection out of Notion's trash (level "
            "admin on each collection in it). 'dry_run' returns the request it would send."
        ),
        annotations=WRITES,
    )
    def restore_database(collection: str, dry_run: bool = False) -> str:
        return _json(tools.admin("restore_database", collection=collection, dry_run=dry_run))

    @tool(
        name="move_page",
        description=(
            "Move one page into another collection or under another page through the "
            "sync daemon (level admin both where the page is and where it goes). "
            "'parent' is {\"collection\": \"<name>\"} or {\"page_id\": \"<id>\"}; a "
            "database or a block is not moved. Into a collection Notion keeps the "
            "values of properties matched by name and type, of a select only the "
            "options the property there has: it adds none to it, and a value whose "
            "option it lacks is lost, of a status replaced by its default option. "
            "'missing_properties' \"add\" (Notion's default, "
            "and what a call without it does) EXTENDS THE SCHEMA of the receiving "
            "collection with the rest that holds a value on the page (an empty one is "
            "not added), a new select with every option of the one it comes from; a "
            "property whose name is taken by another type is added under a new name "
            "Notion picks, and the one there is left empty; \"omit\" leaves them "
            "out. A formula, a unique id and a verification are not carried over, and "
            "a relation only when one one-way relation of the same name points to the "
            "same collection. Under a page a page keeps its title alone. revert moves "
            "the page back to the parent it left and writes no value itself: what "
            "Notion kept of a value the move dropped comes back with the page (a "
            "two-way relation, empty while the page is away, does), what it did not "
            "keep stays lost. A page moved from the top of the workspace or from under "
            "a block has no revert. 'dry_run' checks everything and returns the "
            "request it would send, and into a collection 'adds_to_schema', the "
            "properties the move would add to its schema (\"as_new_property\": under "
            "a new name), and 'values_lost', the values of the page it would lose "
            "(\"reason\": not_carried, relation_unpaired, option_missing with its "
            "\"options\", option_replaced of a status with its \"options\" and the "
            "option it \"becomes\", null where the schema names no default, omitted)."
        ),
        annotations=WRITES,
    )
    def move_page(
        page_id: str, parent: dict[str, str], missing_properties: str | None = None,
        dry_run: bool = False,
    ) -> str:
        arguments: dict[str, Any] = {"page_id": page_id, "parent": parent, "dry_run": dry_run}
        if missing_properties is not None:
            arguments["missing_properties"] = missing_properties
        return _json(tools.admin("move_page", **arguments))

    @tool(
        name="list_views",
        description=(
            "Every view of a collection as Notion holds it now — linked views in other "
            "pages too: id, name, type, filter, sorts, quick_filters, configuration "
            "(level admin). Views are not in Trove's database: this reads Notion."
        ),
        annotations=LIVE_READ,
    )
    def list_views(collection: str) -> str:
        return _json(tools.admin("list_views", collection=collection))

    @tool(
        name="create_view",
        description=(
            "Make a view of a collection in the database that holds it (level admin). "
            "'type': table, board, list, calendar, timeline, gallery, form, chart or "
            "map. 'filter' in the form of a query filter of the Notion API, 'sorts' a "
            "list of {property, direction}, 'configuration' the view type's layout, "
            "'position' {type: start|end|after_view, view_id?}. A lost answer is not "
            "sent again: see list_views. revert deletes the view. 'dry_run' returns "
            "the request it would send."
        ),
        annotations=WRITES,
    )
    def create_view(
        collection: str, name: str, type: str, filter: dict[str, Any] | None = None,
        sorts: list[dict[str, Any]] | None = None,
        quick_filters: dict[str, Any] | None = None,
        configuration: dict[str, Any] | None = None, position: dict[str, Any] | None = None,
        dry_run: bool = False,
    ) -> str:
        return _json(tools.admin(
            "create_view", collection=collection, name=name, type=type, filter=filter,
            sorts=sorts, quick_filters=quick_filters, configuration=configuration,
            position=position, dry_run=dry_run,
        ))

    @tool(
        name="update_view",
        description=(
            "Change a view's name, filter, sorts, quick_filters or configuration "
            "(level admin on the collection it shows). Only the fields given are "
            "written; 'clear' lists the fields to empty (filter, sorts, quick_filters, "
            "configuration). revert puts back what it changed, if the view has not "
            "changed since. 'dry_run' returns the request it would send."
        ),
        annotations=WRITES,
    )
    def update_view(
        view_id: str, name: str | None = None, filter: dict[str, Any] | None = None,
        sorts: list[dict[str, Any]] | None = None,
        quick_filters: dict[str, Any] | None = None,
        configuration: dict[str, Any] | None = None, clear: list[str] | None = None,
        dry_run: bool = False,
    ) -> str:
        return _json(tools.admin(
            "update_view", view_id=view_id, name=name, filter=filter, sorts=sorts,
            quick_filters=quick_filters, configuration=configuration, clear=clear,
            dry_run=dry_run,
        ))

    @tool(
        name="delete_view",
        description=(
            "Delete a view (level admin on the collection it shows). A person "
            "confirms each call. There is no revert: the journal keeps the view as it was ('before' in writes), from "
            "which create_view can make it again. Notion refuses to delete a "
            "database's last view. 'dry_run' returns the request it would send."
        ),
        annotations=WRITES,
        meta=CONFIRM,
    )
    def delete_view(view_id: str, dry_run: bool = False) -> str:
        return _json(tools.admin("delete_view", view_id=view_id, dry_run=dry_run))

    return server


def main() -> None:
    answer_flags("The MCP server over stdio: answers questions over a local Notion "
                 "sync database.")
    try:
        path = find_config()
        settings = load_settings(path)
        scenarios = load_scenarios(path)
        catalog = Catalog(settings, now=now_utc)
        access = Access.from_env(settings, os.environ, lambda: catalog.names)
    except TroveError as exc:
        raise SystemExit(str(exc)) from None
    build_server(Tools(catalog, scenarios, access)).run(transport="stdio")


if __name__ == "__main__":
    main()
