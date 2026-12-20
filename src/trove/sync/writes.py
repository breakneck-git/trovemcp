"""The daemon's writes to Notion.

One call through the write socket is one `writes` row, a refusal and a dry run
included; `list_views`, which only reads, has none (`writes_admin.READ_ONLY`). `update_page` goes:

    profile → rights → journal `pending` → GET → `page_version` against
    `expected_version` → the request body → PATCH → GET → upsert → `done`

`trash_page` and `restore_page` (level `delete`) PATCH `in_trash` and take
the page into the database from the PATCH's own answer: the trash is out of
every listing of the sync. `revert` carries out the reverse of a done
write from its row: an update goes back to the raw `before`, at the version the
update left; a trash is restored, a restore trashed; a revert is reverted the
same way. Its rights are those of the reverse.

`create_page` (level `write`) POSTs one page into a collection, its body in
the same request (`trove.body`: the markdown subset, one request's worth), and takes it into the database from the POST's
answer; its revert is the trash. Its `idempotency_key` is held by one row from
before the POST: the same request again answers the page that row made; a row
left without an outcome is followed by a look through the collection for the
pages the token's bot made since that no other row made (by creator, not
values: a person may edit the page before the retry) — one is taken, none is
made again, more is `ambiguous_retry`; so is one another create left without an
outcome may have made. The one taken is held to what was asked: what it holds not
as asked is named (`not_as_asked`) and leaves its body version unknown, so its
revert does not trash it; one that holds it and was made too long after the answer
was lost is another's, `ambiguous_retry` (`held_to_asked`). A POST whose answer was lost is never
sent again in the same call: a page just made may not be listed yet. Another
request with the key of a row done is `idempotency_mismatch`; of a row left
without an outcome, the same look: found, that page, answered as that row asked
(kept in its `after_json` as `asked` until it is done) with `input_differed`;
none, the row is `failed` `not_landed` and the key goes to the new request.

`append_body` (level `write`) is `body_write`'s: markdown appended to the body
of a page Trove holds, against the `body_version` the caller read.
`add_comment` (level `comment`, which `write` and `admin` include) is
`comments`'; it has no revert. `apply_template` (level `write`) PATCHes a
template of the page's collection onto it, which Notion applies after it
answers; `apply_template_destructive` erases the body first, read at the
`body_version` the caller gave and kept in `before_json`. Neither has a revert:
Notion cannot bring an erased body back, nor take a template's content out.

A files write replaces the whole list, and a file Notion hosts is written back
only by a file upload: `update_page` refuses a write that would lose one — in a
files property or as the page's icon — and `update_page_destructive`, which a
person confirms, makes it and has no revert.

`move_page` (level `admin`, on the place the page leaves and on the one it
goes to) POSTs the page's move under a page or into a collection; the parent
it left is written into the row before the request, and the revert moves it
back there. What a move drops — a unique id, a verification, a relation
Notion does not match — no revert brings back. Its answer lost, the page is
read: where it went, the move is done; where it was, it failed, and it is not
sent again in the same call.

The profile is the daemon's to decide, from the profile file; the request only
names it; the level each operation needs is the profile file's `OP_LEVEL`. A
level on a collection is held by naming it, by `*`, or by a level that includes
it (`INCLUDED_BY`); `page:<id>`
covers pages outside databases only. The writes of level `admin` — the
schema, the database, the views — are `writes_admin`'s.

A PATCH is never sent again blindly: after a 5xx, a 409 `conflict_error`,
a broken connection or an answer that is not JSON the page is read, a list of 25
or more that was written whole; if it holds
what was asked the write is done; if what was to be written is as it was, the write
did not land: the PATCH goes once more to a page still at the version read, and is a
version conflict at one edited elsewhere. If it is neither, someone edited it, before
the write or after it landed, and nobody can tell which: the row is `unknown` and the
answer `outcome_unknown` (`whether_landed`). So it is too when that look — at the page,
its body or a list of 25 or more — fails or is stopped, a stop while the PATCH waits to
go once more included.

After a 429, which says the write did not land, any write to a page Trove holds
— of the page, its body, a template or a comment — looks at the place of the page
before it is sent again, by the rules of the first look: it goes again only where
the profile holds the page and Trove has it (`_at_place`); a PATCH that was asked a
version, only to a page still at it. A move goes again only while the page is under
the parent it was found under, and the profile holds that place and the one it goes
to; a new page, while the profile holds the page or the collection it is made in
(`_allow_parent`); a write of level `admin`, while the check made before its first
request passes anew (`writes_admin`). What stops it is `failed`, a request having
gone: `forbidden`, `unknown_collection`, `version_conflict`, or `notion_error` or
`sync_down` for a look that fails or is stopped, unless an answer was lost before.
The same look is taken before the first request of each of these writes where a read of
the call had to wait since (`NotionClient.look_if_paused`).

After the write the page is read again and written into the database with the
time of that answer (`fetched_at`), so the next read is fresh without a pass of
the sync and an older read of the sync cannot put the old values back. A
relation written moves its other side, which Notion does without moving that
page's edit time: those pages are read at once. A read after the write that
fails leaves the write done and the answer `db_fresh: false`.

Every request to Notion goes under the client's priority: a waiting write gets
the next slot before the sync.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import sqlite3
import time
import unicodedata
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from typing import Any, NamedTuple, overload

from trove import body as body_blocks
from trove import db, sources, write_access
from trove.errors import ConfigInvalid, UnknownType
from trove.flatten import (
    READ_ONLY_TYPES,
    PageMeta,
    capped,
    flatten_page,
    flatten_value,
    hosted,
    page_url,
    strip_file,
    strip_volatile,
)
from trove.notion import (
    STOPPED,
    NotionClient,
    NotionHTTPError,
    NotionIncomplete,
    NotionUnavailable,
    RateLimited,
    Stopped,
    WriteUncertain,
    next_cursor,
)
from trove.profiles import (
    ALL,
    OP_LEVEL,
    REVERT_LEVELS,
    TRASH_LEVEL,
    Profile,
    ProfileStore,
    trash_level,
)
from trove.settings import (
    Settings,
    Source,
    bare,
    hyphenated,
    is_id,
)
from trove.sync import (
    body_read,
    body_write,
    comments,
    passes,
    relations,
    write,
    write_area,
    writes_admin,
)
from trove.sync.accounts import Accounts
from trove.sync.pages import before_window, by_id, flagged_gone
from trove.sync.write_journal import LANDED_THEN_FAILED as _LANDED_THEN_FAILED
from trove.sync.write_journal import (
    LIST_DELAY,
    LOOK_BACK,
    UNKNOWN,
    UNSENT,
    VERSION_UNKNOWN,
    before_repeat,
    close_stopped,
    held_to_asked,
    key_checked,
    key_mismatch,
    landed_after,
    look_failed,
    once_sent,
    one_made,
    other_listed,
    past_keep,
    retry_keyed,
    target_name,
    whether_landed,
)
from trove.sync.write_journal import STOPPED as _STOPPED
from trove.sync.write_journal import Ambiguous as _Ambiguous
from trove.sync.write_journal import Failed as _Failed
from trove.sync.write_journal import Journal as _Journal
from trove.sync.write_journal import LookBroke as _LookBroke
from trove.sync.write_journal import Unknown as _Unknown
from trove.sync.write_journal import allow as _allow
from trove.sync.write_journal import failure as _failure
from trove.sync.write_journal import open_before as _open_before
from trove.sync.write_journal import read as _read
from trove.sync.write_socket import refusal
from trove.version import (
    CAPPED,
    canonical_json,
    normalize_whole,
    normalize_writable,
    page_version,
    stored_version,
)
from trove.write_access import WRITE_VALUE_CHARS_MAX
from trove.write_values import (
    OPTION_KINDS,
    REQUEST_BYTES_MAX,
    Planned,
    Refused,
    emoji_icon,
    hosted_names,
    landed,
    only,
    option_key,
    page_id_of,
    plain,
    plan,
    resolve,
    restore,
)

log = logging.getLogger("trove.sync.write")

_COMMON_KEYS = {"op", "profile", "caller", "dry_run"}
# The keys each operation takes; anything else is refused.
KEYS: Mapping[str, frozenset[str]] = {
    # The one that may lose files Notion hosts takes the same.
    **dict.fromkeys(("update_page", "update_page_destructive"), frozenset(
        _COMMON_KEYS | {"page_id", "properties", "icon", "expected_version", "allow_flatten"}
    )),
    "trash_page": frozenset(_COMMON_KEYS | {"page_id", "expected_version"}),
    "restore_page": frozenset(_COMMON_KEYS | {"page_id"}),
    "revert": frozenset(_COMMON_KEYS | {"write_id"}),
    "create_page": frozenset(
        _COMMON_KEYS | {"parent", "properties", "icon", "body", "template", "idempotency_key"}
    ),
    "append_body": frozenset(
        _COMMON_KEYS | {"page_id", "markdown", "expected_body_version", "position"}
    ),
    "replace_body": frozenset(_COMMON_KEYS | {"page_id", "markdown", "expected_body_version"}),
    "update_block": frozenset(
        _COMMON_KEYS | {"page_id", "block_id", "markdown", "expected_body_version"}
    ),
    "delete_blocks": frozenset(_COMMON_KEYS | {"page_id", "block_ids", "expected_body_version"}),
    "add_comment": frozenset(_COMMON_KEYS | {"page_id", "text", "discussion_id", "anchor",
                                             "idempotency_key"}),
    "apply_template": frozenset(_COMMON_KEYS | {"page_id", "template"}),
    "apply_template_destructive": frozenset(
        _COMMON_KEYS | {"page_id", "template", "expected_body_version"}
    ),
    "move_page": frozenset(_COMMON_KEYS | {"page_id", "parent", "missing_properties"}),
    **writes_admin.KEYS,
}
# Reads through the daemon (level read): no profile decides them, no row
# of `writes` is made. A profile or caller named is let be.
READS: Mapping[str, frozenset[str]] = {
    "read_body": frozenset({"op", "profile", "caller", "page_id", "with_ids"}),
    "comments": frozenset({"op", "profile", "caller", "page_id", "anchor", "after"}),
    "list_templates": frozenset({"op", "profile", "caller", "collection", "after"}),
}
OPS = (*KEYS, *READS)
# The level of a profile each operation needs: the profile file's table, which
# the MCP server offers its tools by. Every operation but `revert` has one.
LEVEL: Mapping[str, str] = OP_LEVEL
# Notion fills a template into the page after it answers: the sync's copy of the
# body is read again no sooner than this, or it may keep the body still empty.
TEMPLATE_FILL_S = 60
# The icon of an update not written: absent from its rows, left alone by its PATCH.
_KEEP = object()
# The way out of a version_conflict when no other is named.
_READ_AGAIN = "read it again"
# The writes that keep the page's version and what they change in their row before
# their PATCH is sent (`_carry_out`, `_flip`): a page that still holds it shows the
# write did not land.
_BEFORE_SENT = frozenset({"update_page", "trash_page", "restore_page"})
# Where a delete_blocks has no revert, or its revert no way on, for the blocks
# it sent to the trash: the one wording of every refusal that says so.
_DELETE_FROM_HISTORY = "bring back from the page history in Notion what is left of the delete"
# What undoes each operation.
REVERSE: Mapping[str, str] = {
    "update_page": "update_page", "trash_page": "restore_page", "restore_page": "trash_page",
    "create_page": "trash_page",
    # A body goes back by its markdown before; an append, by its blocks to the trash.
    "append_body": "replace_body", "replace_body": "replace_body",
    # A block goes back by its markdown before.
    "update_block": "update_block",
    # Blocks trashed come out of the trash, an operation of the same level, raised
    # alike by the pages and databases among them (`_admit_restore`,
    # `body_write.undelete`); a revert of that is refused once done, and
    # carried on, as the delete's revert again, after it stopped part way.
    "delete_blocks": "delete_blocks",
    # Back to the parent it left.
    "move_page": "move_page",
    **writes_admin.REVERSE,
}


def _check_tables() -> None:
    """The profile file's tables against the daemon's: an operation without a
    level, or a level offered `revert` without a reverse, stops the import. A
    revert takes the level of the reverse it carries out: the levels are those
    of the reverses, not of the operations reverted."""
    ops = set(KEYS) - {"revert"}
    if ops != set(LEVEL):
        raise RuntimeError(f"operations and their levels differ: {sorted(ops ^ set(LEVEL))}")
    reverted = {LEVEL[op] for op in REVERSE.values()}
    if reverted != set(REVERT_LEVELS):
        raise RuntimeError(
            "the levels with a reverse and REVERT_LEVELS differ: "
            f"{sorted(reverted ^ set(REVERT_LEVELS))}"
        )
    if set(TRASH_LEVEL) != body_read.OWN_CONTENT:
        raise RuntimeError("the blocks that are a page or a database and TRASH_LEVEL differ: "
                           f"{sorted(set(TRASH_LEVEL) ^ body_read.OWN_CONTENT)}")


_check_tables()
# How long a write waits for the one under way before it is refused `busy`: well
# inside the client's wait for an answer (`write_access.ANSWER_TIMEOUT_S`), so a
# write kept waiting is told so and is never an answer lost.
WRITE_WAIT_S = 60.0


@dataclass(frozen=True)
class _Create:
    """One page to make, checked: the request to POST and what it should hold."""

    source: Source
    schema: dict
    names: Mapping[str, str]
    api: dict
    planned: list[Planned]
    icon: dict | None
    body: str | None
    # The blocks the body makes, parsed once.
    tree: list[dict]
    # The template Notion applies after it answers, as the POST names it.
    template: dict | None
    # The request as asked, but its body: what its request_hash and a retry
    # with its key and another request look for.
    asked: dict
    # The client's count of pauses before its place was first looked at.
    since: int


class _Found(NamedTuple):
    """A page a create made, as read, and what it holds not as asked where it was
    found by a look after a lost answer (`_look`)."""

    page: dict
    fetched_at: str | None
    not_as_asked: tuple[str, ...] = ()
    # False: its body could not be read to be held to what was asked.
    body_told: bool = True


def _body_plain(create: _Create) -> str | None:
    """The body asked, as a page found is held to it (`body.plain_text_of`); None
    where a template fills it after Notion answers."""
    if create.template is not None:
        return None
    return body_blocks.plain_text_of(create.tree)


def _unknown(journal: _Journal, exc: _Unknown) -> dict:
    """The row of a write whose outcome is not known closed, and its refusal."""
    write_id = journal.end(UNKNOWN, reason="outcome_unknown")
    return refusal(
        "outcome_unknown",
        f"{exc}; write {write_id} may have landed: {journal.next_step()}",
        write_id,
    )


def _template(value: Any) -> dict | None:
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


def _page_id(value: Any, field: str = "page_id") -> str:
    """A page id asked for, read as the read tools read one (`page_id_of`); it
    goes into the path of a request to Notion: nothing else may. One refusal for
    every write."""
    return page_id_of(value, f"{field} must be a page id")


def _block_id(value: Any) -> str:
    """A block id asked for, as the API spells it; it goes into the path of a
    request to Notion: nothing else may."""
    if not is_id(value):
        raise Refused("invalid_value", "block_id must be the id of a block, as read_body "
                      "with_ids names it")
    return hyphenated(value)


def _block_ids(value: Any) -> list[str]:
    """The blocks a delete_blocks names, as the API spells them: at most as
    many as one call can trash, none twice."""
    most = write_access.trashes_max()
    if not isinstance(value, list) or not 1 <= len(value) <= most:
        raise Refused("invalid_value", f"block_ids must be a list of 1 to {most} ids of "
                      "blocks, as read_body with_ids names them")
    ids = [_block_id(v) for v in value]
    for n, block_id in enumerate(ids):
        if block_id in ids[:n]:
            raise Refused("invalid_value", f"block {block_id} is named twice")
    return ids


# What a refusal says of a revert that keeps no version of the body it left.
_NOT_KNOWN = "the body it left is not known"


def _broke(journal: _Journal, exc: Exception) -> dict:
    """The answer to a call a bug of ours ended before any request of it was sent:
    `internal_error`, nothing written. Its row, unless a way out ended it already,
    says the type of the error, and the row of a write with a key that no request
    of it went (`UNSENT`): a create_page or an add_comment that asks the same again
    makes it at once (`Journal.again_unsent`). The error is in the log."""
    log.exception("a write failed in the daemon before any request of it was sent")
    if journal.id is None or journal.pending():
        after = journal.sent_none()
        write_id = journal.end("failed", reason=type(exc).__name__,
                               **({"after_json": after} if after is not None else {}))
    else:
        write_id = journal.id
    return refusal("internal_error", f"internal error: {type(exc).__name__}; "
                   "nothing was written", write_id)


def _unended(journal: _Journal, exc: BaseException, *, sent: bool) -> None:
    """A bug of ours once a request was sent, or a stop: no row is left pending, which
    would hold the page's body back from the sync (`bodies.Worker._written`). `sent`:
    whether a request of the write went (`Journal.fail`)."""
    if not journal.pending():
        return
    if journal.keyed():
        # A create with a key may have made its page: its row is left as
        # a lost answer leaves it, so a retry with the key looks for the
        # page before it makes one (`_create_again`, `_create_instead`)
        # rather than being refused as another request's.
        journal.end(UNKNOWN, reason=type(exc).__name__)
    else:
        journal.fail(exc, sent=sent)


class WriteService:
    """Carries out the calls of the write socket on the daemon's own connection
    and client."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        client: NotionClient,
        settings: Settings,
        profiles: ProfileStore,
        *,
        accounts: Accounts,
        write_wait_s: float = WRITE_WAIT_S,
    ) -> None:
        self._conn = conn
        self._client = client
        self._settings = settings
        self._profiles = profiles
        # Which account writes with which profile: decided on the uid of each
        # connection, never on what an earlier call's row says.
        self._accounts = accounts
        self._admin = writes_admin.AdminWrites(conn, client, settings)
        # The id of the token's bot, asked at the first look and kept: the
        # daemon starts while Notion cannot be reached too.
        self._bot_id: str | None = None
        # Writes go one at a time, the sync's write-back a page at a time among
        # them, a write waiting before its next page (`WriteTurn`): what one
        # checks (the version, an idempotency key, a row left without an
        # outcome) holds until it is done. Reads take no turn.
        self._one_write = client.write_turn
        self._write_wait_s = write_wait_s

    def open(self) -> None:
        """Called by `WriteServer.start`, the socket bound by this process and no
        call taken yet: the rows an earlier daemon left pending are closed
        (`close_stopped`). Before the socket is held they may be a live daemon's
        writes under way."""
        stopped = close_stopped(self._conn)
        if stopped:
            log.warning("journal: %d writes an earlier daemon stopped in are unknown",
                        stopped)

    def handle(self, request: dict, peer_uid: int | None) -> dict:
        """One call; `peer_uid` is the uid the kernel gave for the connection
        (None when it did not say), journaled in the call's own row."""
        op = request.get("op")
        if op not in OPS:
            return refusal(
                "invalid_value", f"no operation {op!r}; this daemon carries out: {', '.join(OPS)}"
            )
        with self._client.priority():
            if op in READS:
                return self._level_read(op, request)
            return self._call(op, request, peer_uid)

    def _level_read(self, op: str, request: dict) -> dict:
        """A read of level read: no profile, no journal."""
        try:
            only(op, request, READS[op])
            if op == "list_templates":
                return self._list_templates(request.get("collection"), request.get("after"))
            page_id = _page_id(request.get("page_id"))
            if op == "comments":
                return comments.read_comments(self._conn, self._client, page_id,
                                              request.get("anchor"), request.get("after"))
            with_ids = request.get("with_ids", False)
            if not isinstance(with_ids, bool):
                raise Refused("invalid_value", "with_ids must be true or false")
            return body_read.read_body(self._conn, self._client, page_id, with_ids=with_ids)
        except (Refused, _Failed) as exc:
            return refusal(exc.code, exc.message)

    def _list_templates(self, name: Any, after: Any) -> dict:
        """One page of the templates of a collection, up to 100; `next` goes on."""
        if not isinstance(name, str) or not name:
            raise Refused("invalid_value", "collection must be the name of a collection")
        if after is not None and (not isinstance(after, str) or not after):
            raise Refused("invalid_value", "after must be the next a list_templates answer gave")
        source = self._synced(name)
        if sources.is_pages(source):
            raise Refused("unsupported_type", sources.NO_SCHEMA)
        listed, cursor = self._templates(source, after)
        templates = [{"id": t.get("id"), "name": t.get("name"),
                      "is_default": t.get("is_default") is True} for t in listed]
        return {"ok": True, "collection": name, "templates": templates,
                **({"next": cursor} if cursor is not None else {})}

    def _templates(self, source: Source, after: str | None) -> tuple[list[dict], str | None]:
        """One page of the templates of a collection, as Notion answers it, and the
        cursor of the next one (None after the last)."""
        try:
            answer = self._client.list_templates(source.data_source_id, after)
            cursor = next_cursor(answer)
        except (NotionHTTPError, RateLimited, NotionUnavailable, NotionIncomplete,
                Stopped) as exc:
            raise _failure(exc) from None
        listed = answer.get("templates")
        if not isinstance(listed, list) or not all(isinstance(t, dict) for t in listed):
            raise _Failed("notion_error", "the templates answer holds no list of templates")
        return listed, cursor

    def _of_collection(self, source: Source, template: dict | None) -> None:
        """A template named by its id is one of the templates of `source`, as
        list_templates lists them; another is refused before anything is written."""
        if template is None or template.get("type") != "template_id":
            return
        wanted = template["template_id"]
        cursor: str | None = None
        while True:
            listed, cursor = self._templates(source, cursor)
            if any(isinstance(t.get("id"), str) and is_id(t["id"])
                   and hyphenated(t["id"]) == wanted for t in listed):
                return
            if cursor is None:
                raise Refused(
                    "invalid_value",
                    f"template {wanted} is not one of the templates of collection "
                    f"{source.name!r}: list_templates gives them",
                )

    def _call(self, op: str, request: dict, peer_uid: int | None) -> dict:
        """One write, in its turn: the profile is read once the turn is taken."""
        # The client waits from here: what goes before the write's first request
        # comes off what the call has for them (`write_access.over_budget`).
        arrived = time.monotonic()
        # Before the turn: a large body takes seconds to parse, no other write waits.
        parse = body_write.parsed_ahead(op, request)
        held = self._one_write.acquire(timeout=self._write_wait_s)
        # Who kept it, as the wait ended: a write, or the sync's write-back.
        holder = None if held else self._one_write.holder
        try:
            return self._journaled(op, request, peer_uid, held=held, arrived=arrived,
                                   holder=holder, parse=parse)
        finally:
            if held:
                self._one_write.release()

    def _journaled(self, op: str, request: dict, peer_uid: int | None, *, held: bool,
                   arrived: float, holder: str | None = None,
                   parse: Callable[[str], list[dict[str, Any]]]) -> dict:
        """One call, from the profile to its row's last state; `busy` without its turn,
        saying who kept it (`WriteTurn.holder`). `parse`: the markdown of a body,
        parsed before the turn (`body_write.parsed_ahead`)."""
        profile_name = request.get("profile")
        caller = request.get("caller") or "interactive"
        loaded = self._profiles.load()
        page_id = request.get("page_id")
        journal = _Journal(
            self._conn, op=op,
            profile=profile_name if isinstance(profile_name, str | None) else str(profile_name),
            profiles_sha=loaded.sha,
            caller=caller if isinstance(caller, str) else str(caller), peer_uid=peer_uid,
            target_kind="page",
            target_id=page_id if isinstance(page_id, str) else None,  # spelled by `Journal`
        )
        sent = self._client.writes_sent()

        def went() -> bool:
            """Whether a request of the write went in this call. A row taken up from an
            earlier call holds a key, and ends as a lost answer leaves it whatever
            this says (`_unended`)."""
            return self._client.writes_sent() != sent

        try:
            if not held:
                raise Refused("busy", f"{holder or 'another write'} held the daemon for "
                              f"{self._write_wait_s:g} s; nothing was written: call again")
            name = profile_name if isinstance(profile_name, str) else ""
            # The account is checked first, before the profile file is asked for
            # the name: one that may not write is `forbidden` whatever the file
            # holds. An earlier row taken up by its key, a revert, a dry run all
            # go to the account that connected now. With no table and no file
            # there is no owner to tell it by: the call goes on, to
            # `config_invalid`.
            if self._accounts.table is not None or loaded.owner is not None:
                refused = self._accounts.refusal(peer_uid, name, loaded.owner)
                if refused is not None:
                    raise Refused("forbidden", refused)
            try:
                profile = loaded.profile(name)
            except ConfigInvalid as exc:
                raise Refused("config_invalid", str(exc)) from None
            only(op, request, KEYS[op])
            for flag in ("dry_run", "allow_flatten"):
                if not isinstance(request.get(flag, False), bool):
                    raise Refused("invalid_value", f"{flag} must be true or false")
            if op == "revert":
                return self._revert(journal, profile, request, arrived)
            if op == "create_page":
                return self._create(journal, profile, request, parse)
            if op == "create_database":
                return self._admin.create_database(
                    journal, profile, request,
                    lambda parent_id: self._database_parent(profile, parent_id),
                )
            if op in writes_admin.KEYS:
                return self._admin.call(journal, profile, op, request)
            if op == "move_page":
                return self._move_page(journal, profile, request)
            page_id = _page_id(page_id)
            source, stored = self._stored(
                page_id, gone_too=op not in ("update_page", "update_page_destructive",
                                             "append_body", "replace_body",
                                             "update_block", "delete_blocks",
                                             "add_comment", "apply_template",
                                             "apply_template_destructive"))
            journal.note(collection=source.name)
            with self._held(profile, LEVEL[op], source, page_id) as (live, admit):
                if op in ("update_page", "update_page_destructive"):
                    return self._update_page(journal, profile, request, page_id, source, stored,
                                             live)
                if op == "append_body":
                    return body_write.append_body(self._conn, self._client, journal, page_id,
                                                  request, arrived=arrived, parse=parse)
                if op == "replace_body":
                    return body_write.replace_body(self._conn, self._client, journal, page_id,
                                                   request, admit=admit, arrived=arrived,
                                                   parse=parse)
                if op == "update_block":
                    return body_write.update_block(self._conn, self._client, journal, page_id,
                                                   _block_id(request.get("block_id")), request,
                                                   arrived=arrived)
                if op == "delete_blocks":
                    return body_write.delete_blocks(self._conn, self._client, journal, page_id,
                                                    _block_ids(request.get("block_ids")), request,
                                                    admit=admit, arrived=arrived)
                if op == "add_comment":
                    return comments.add_comment(self._conn, self._client, journal, page_id,
                                                request, self._bot)
                if op in ("apply_template", "apply_template_destructive"):
                    return self._apply_template(journal, request, page_id, source,
                                                erase=op == "apply_template_destructive")
                expected = request.get("expected_version")
                if expected is not None and (not isinstance(expected, str) or not expected):
                    raise Refused("invalid_value", "expected_version must be a version from query")
                journal.open("pending")
                return self._flip(
                    journal, page_id, source, stored, live, profile=profile, level=LEVEL[op],
                    trash=op == "trash_page", expected=expected,
                    dry_run=bool(request.get("dry_run")),
                )
        except (Refused, _Failed) as exc:
            if op == writes_admin.READ_ONLY:
                return refusal(exc.code, exc.message)
            if isinstance(exc, Refused):
                return refusal(exc.code, exc.message, journal.end("refused", reason=exc.code))
            # Raised to here only where no answer was lost (`look_failed`).
            said = "; nothing was written" if isinstance(exc, _LookBroke) else ""
            return refusal(exc.code, f"{exc.message}{said}",
                           journal.end("failed", reason=exc.reason))
        except _Ambiguous as exc:
            write_id = journal.end(UNKNOWN, reason="ambiguous_retry")
            if exc.not_as_asked is not None:
                why = (f"write {write_id} lost its answer, and {exc.made} {exc}, made by "
                       f"the same token since, is not what it asked "
                       f"({', '.join(exc.not_as_asked)}): it was made after the answer was "
                       f"lost, by another; nothing is made: retry with a new idempotency_key")
            elif exc.other is not None:
                why = (f"write {write_id} lost its answer, and {exc.made} {exc} could be "
                       f"the one it made, but another write {exc.other} left without an "
                       f"outcome may have made it; nothing is made: look at the {exc.made}")
            else:
                why = (f"write {write_id} lost its answer, and more than one {exc.made} "
                       f"made since could be the one it made: {exc}; nothing is made: "
                       "look at them and keep one")
            return refusal("ambiguous_retry", why, write_id)
        except _Unknown as exc:
            return _unknown(journal, exc)
        except Exception as exc:
            # A bug of ours before any request of the write went (`writes_sent`), in a
            # call that takes up no row an earlier one left: nothing was written.
            if (op != writes_admin.READ_ONLY and not isinstance(exc, Stopped)
                    and not journal.keeps_lost_at and self._client.writes_sent() == sent):
                return _broke(journal, exc)
            _unended(journal, exc, sent=went())
            raise
        except BaseException as exc:
            _unended(journal, exc, sent=went())
            raise

    # -- update_page ------------------------------------------------------

    def _update_page(
        self, journal: _Journal, profile: Profile, request: dict, page_id: str,
        source: Source, stored: sqlite3.Row, page: dict,
    ) -> dict:
        expected = request.get("expected_version")
        if not isinstance(expected, str) or not expected:
            raise Refused(
                "invalid_value",
                "expected_version is required: the `version` of the page from query "
                "or from the last write",
            )
        properties = request.get("properties") or {}
        icon = request.get("icon")
        if not isinstance(properties, dict):
            raise Refused("invalid_value", "properties must be an object {name or id: value}")
        icon_object = None if icon is None else emoji_icon(icon)
        if not properties and icon is None:
            raise Refused("invalid_value", "nothing to write: give properties or icon")
        journal.open("pending")
        return self._carry_out(
            journal, page_id, source, stored, page, expected,
            lambda schema, live, icon_now: self._plan(
                properties, schema, live, request, icon_now,
                option_fields=profile.option_fields(source.name)),
            profile=profile, level=LEVEL["update_page"],
            icon=_KEEP if icon_object is None else icon_object,
            dry_run=bool(request.get("dry_run")),
            refuse_lost=(None if request.get("op") == "update_page_destructive"
                         else _refuse_lost),
        )

    # -- apply_template ---------------------------------------------------

    def _apply_template(self, journal: _Journal, request: dict, page_id: str, source: Source,
                        *, erase: bool) -> dict:
        """A template of the page's collection applied to it by one PATCH: its content
        after the body, or, with `erase`, in place of the body read at
        `expected_body_version`. Notion applies it after it answers; nothing tells
        when, and nothing undoes an erase: the body before is kept in `before_json`."""
        if sources.is_pages(source):
            raise Refused("invalid_value", "a template is one of a data source's: a page "
                          "outside databases takes none")
        template = _template(request.get("template"))
        if template is None:
            raise Refused("invalid_value", 'template is required: "default" or the id of a '
                          "template page of the collection")
        self._of_collection(source, template)
        api: dict[str, Any] = {"template": template}
        expected: str | None = None
        if erase:
            expected = request.get("expected_body_version")
            if not isinstance(expected, str) or not expected:
                raise Refused("invalid_value", "expected_body_version is required: the "
                              "body_version of read_body, of the body to erase")
            api["erase_content"] = True
        journal.open("pending")
        if expected is not None:
            body_write.read_before(self._conn, self._client, journal, page_id, expected,
                                   erased_by=("apply_template_destructive", "apply_template"))
        notion_request = {"method": "PATCH", "path": f"/v1/pages/{page_id}", "body": api}
        if request.get("dry_run"):
            return journal.dry_run(notion_request=notion_request)
        try:
            if expected is None:
                self._client.patch_page(page_id, api)
            else:
                with body_write.body_kept(self._conn, self._client, page_id, expected):
                    self._client.patch_page(page_id, api)
        except WriteUncertain as exc:
            # Never sent again: a second template is a second copy of its content.
            lost = _Unknown(f"the answer to the template was lost ({exc.reason})")
            return body_write.then_queued(self._conn, journal, page_id,
                                          lambda: _unknown(journal, lost),
                                          after_s=TEMPLATE_FILL_S)
        except (NotionHTTPError, RateLimited, NotionUnavailable, Stopped) as exc:
            raise _failure(exc) from None
        done = {**template, "erase_content": erase}

        def applied() -> dict:
            journal.end("done", after_json=canonical_json({"template": done}))
            return {"ok": True, "write_id": journal.id, "page_id": page_id,
                    "template": {**done, "body": "filled by Notion after this answer"}}

        return body_write.then_queued(self._conn, journal, page_id, applied,
                                      after_s=TEMPLATE_FILL_S)

    def _stored(self, page_id: str, *, gone_too: bool = False) -> tuple[Source, sqlite3.Row]:
        """The page's collection and row as Trove holds them; when it holds none, refused
        as `_not_stored` says. A page gone to the trash counts only with `gone_too`."""
        row = self._conn.execute(
            "SELECT p.*, d.collection, d.schema_json FROM pages p "
            "JOIN data_sources d ON d.id = p.data_source_id "
            "WHERE p.id = ?" + ("" if gone_too else " AND p.gone_at IS NULL"),
            (page_id,),
        ).fetchone()
        if row is None:
            raise self._not_stored(page_id)
        return self._synced(row["collection"]), row

    def _synced(self, name: str) -> Source:
        """The collection of that name; refused when the sync has none, as where
        `[sync] exclude` leaves it out, `pages` too."""
        source = sources.named(self._conn, self._settings, name)
        if source is None:
            raise Refused("unknown_collection", f"collection {name!r} is not synced")
        return source

    def _not_stored(self, page_id: str, made: str | None = None) -> Refused:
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
        except _Failed as exc:
            return Refused("unknown_collection", f"page {page_id} is not in Trove, and it could "
                           f"not be read to tell why ({exc.message})")
        if page is None or flagged_gone(page):
            return unknown
        pages = sources.named(self._conn, self._settings, db.PAGES)
        if made is not None and pages is not None and passes.left_source(page, pages) is False:
            return Refused("unknown_collection", made)  # the pass of `pages` brings it
        ds_id = _parent_of(page).get("data_source_id")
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

    # -- create_page ------------------------------------------------------

    def _create(self, journal: _Journal, profile: Profile, request: dict,
                parse: Callable[[str], list[dict[str, Any]]]) -> dict:
        """A new page in a collection, by one POST with its body (`parse`: its
        markdown's, `body_write.parsed_ahead`); its idempotency key looked up first."""
        key = key_checked(request.get("idempotency_key"))
        create = self._checked(journal, profile, request, parse=parse)
        request_hash = hashlib.sha256(canonical_json({
            "op": "create_page", **create.asked, "body": create.body,
        }).encode()).hexdigest()
        journal.note(request_hash=request_hash)
        if request.get("dry_run"):
            self._of_collection(create.source, create.template)
            notion_request = {"method": "POST", "path": "/v1/pages", "body": create.api}
            return journal.dry_run(notion_request=notion_request,
                                   diff={p.name: [None, p.flat] for p in create.planned},
                                   **_made_key(_to_make(create.planned)))
        if key is not None:
            earlier = self._conn.execute(
                "SELECT * FROM writes WHERE idempotency_key = ?", (key,)
            ).fetchone()
            if earlier is not None:
                return self._create_again(journal, profile, earlier, create, request_hash)
        self._open_create(journal, create, key)
        return self._post(journal, profile, create)

    def _open_create(self, journal: _Journal, create: _Create, key: str | None) -> None:
        """The pending row of a create that makes a page; with a key it keeps what was
        asked, for a retry with the key and another request looks for the page as
        asked. Its template is looked for in the collection first: a retry that
        answers a page made before looks at none."""
        self._of_collection(create.source, create.template)
        fields: dict[str, Any] = {"idempotency_key": key}
        if key is not None:
            fields["after_json"] = canonical_json({"asked": create.asked,
                                                   "body_plain": _body_plain(create)})
        journal.open("pending", **fields)

    def _checked(
        self, journal: _Journal | None, profile: Profile, request: Mapping[str, Any], *,
        parse: Callable[[str], list[dict[str, Any]]],
    ) -> _Create:
        """The page a create request asks for, checked against the collection's
        schema and the profile's level on it."""
        since = self._client.pauses()
        parent = request.get("parent")
        template = _template(request.get("template"))
        if template is not None and not (isinstance(parent, dict) and "collection" in parent):
            raise Refused(
                "invalid_value",
                "a template is one of a data source's: template is taken only with a "
                'collection parent {"collection": "<name>"}',
            )
        if template is not None and request.get("body"):
            raise Refused(
                "invalid_value",
                "a template provides the page's content: body is not taken with "
                "template; write it after the template is applied, with append_body",
            )
        if isinstance(parent, dict) and set(parent) == {"page_id"}:
            source, api_parent = self._under_page(journal, profile, request, parent["page_id"])
        else:
            source = self._in_collection(journal, profile, parent)
            api_parent = {"data_source_id": source.data_source_id}
        name = source.name
        properties = request.get("properties") or {}
        icon, body = request.get("icon"), request.get("body")
        if not isinstance(properties, dict):
            raise Refused("invalid_value", "properties must be an object {name or id: value}")
        icon_object = None if icon is None else emoji_icon(icon)
        if body is not None and not isinstance(body, str):
            raise Refused("invalid_value", "body must be markdown text")
        held = self._conn.execute(
            "SELECT schema_json FROM data_sources WHERE id = ?", (source.data_source_id,)
        ).fetchone()
        if held is None:
            raise Refused("unknown_collection", f"collection {name!r} is not synced yet")
        schema = json.loads(held["schema_json"] or "{}")
        planned = self._plan(properties, schema, {}, request,
                             option_fields=profile.option_fields(name))
        api: dict[str, Any] = {
            "parent": api_parent,
            "properties": {p.pid: {p.kind: p.api} for p in planned},
        }
        if icon_object is not None:
            api["icon"] = icon_object
        if template is not None:
            api["template"] = template
        tree = parse(body) if body else []
        children = body_blocks.one_request(tree)
        body_read.readable(tree, "create")
        if children:
            api["children"] = children
        size = len(json.dumps(api, ensure_ascii=False).encode())
        if size > REQUEST_BYTES_MAX:
            raise Refused(
                "invalid_value",
                f"the request is {size} bytes; Notion takes at most 500 KB "
                f"({REQUEST_BYTES_MAX} bytes) in one",
            )
        return _Create(
            source=source, schema=schema,
            names={p["id"]: n for n, p in (schema.get("properties") or {}).items()},
            api=api, planned=planned, icon=icon_object, body=body, tree=tree,
            template=template,
            asked={"parent": parent, "properties": properties, "icon": icon,
                   **({"template": template.get("template_id", "default")}
                      if template is not None else {})},
            since=since,
        )

    def _in_collection(self, journal: _Journal | None, profile: Profile, parent: Any,
                       *, level: str = LEVEL["create_page"]) -> Source:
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
        name = parent["collection"]
        source = self._synced(name)
        if sources.is_pages(source):
            raise Refused(
                "invalid_value",
                f"a page outside databases is made under a page: parent "
                f'{{"page_id": "<id>"}}, not the collection {name!r}',
            )
        if journal is not None:
            journal.note(collection=name)
        _allow(profile, level, name)
        return source

    def _allow_parent(self, profile: Profile, create: _Create) -> None:
        """Refused `forbidden` unless the profile still holds the place the page is
        made in, by the check `_checked` made of it: the page it goes under, read up
        its chain; a collection asks Notion nothing."""
        level = LEVEL["create_page"]
        under = create.api["parent"].get("page_id")
        if under is None:
            _allow(profile, level, create.source.name)
        else:
            self._allow_page(profile, level, under)

    def _under_page(
        self, journal: _Journal | None, profile: Profile, request: Mapping[str, Any],
        parent_id: Any, *, level: str = LEVEL["create_page"],
    ) -> tuple[Source, dict]:
        """A page made under a page is a page outside databases (under a row
        too): Trove must hold the parent, and the profile must
        hold the parent's place. No idempotency key: the look after a lost answer
        is through a collection."""
        parent_id = _page_id(parent_id, "parent.page_id")
        if request.get("idempotency_key") is not None:
            raise Refused(
                "invalid_value",
                "idempotency_key is taken only with a collection parent: a page under a "
                "page cannot be looked for after a lost answer",
            )
        self._stored(parent_id)
        source = self._synced(db.PAGES)
        if journal is not None:
            journal.note(collection=source.name)
        self._allow_page(profile, level, parent_id)
        return source, {"page_id": parent_id}

    def _database_parent(self, profile: Profile, parent_id: Any) -> str:
        """The page a new database is made under: one Trove holds, within the
        profile's admin over `*` or a page:<id> above it — `pages` is pages outside
        databases, not a new collection."""
        parent_id = _page_id(parent_id, "parent.page_id")
        self._stored(parent_id)
        self._allow_page(profile, LEVEL["create_database"], parent_id, every=ALL)
        return parent_id

    def _allow_page(
        self, profile: Profile, level: str, page_id: str, *, every: str = db.PAGES,
        page: dict | None = None,
    ) -> None:
        """Refused `forbidden` unless the profile's area holds the page outside
        databases `page_id`: each link of its chain read once in the call, the
        page itself not again when it was read (`page`).
        `every` as in `write_area.refusal`."""
        cache: dict[tuple[str, str], dict | None] = {}
        if page is not None:
            cache["page", page_id] = page

        def read(kind: str, oid: str) -> dict | None:
            if (kind, oid) not in cache:
                cache[kind, oid] = self._read_link(kind, oid)
            return cache[kind, oid]

        why = write_area.refusal(profile, level, page_id, read, every=every)
        if why is not None:
            raise Refused("forbidden", why)

    def _allow_held(self, profile: Profile, level: str, source: Source, page_id: str) -> dict:
        """The page read once, and returned for the write to take: refused
        `forbidden` unless the profile holds `level` where Notion has it now — its
        collection, or outside databases its place, read up its chain — and
        `version_conflict` when that is not where Trove holds it: a move the sync
        has not seen yet. A profile with no way to hold the place Trove holds it in
        is refused before the read: the page is written only there."""
        if sources.is_pages(source):
            why = write_area.nowhere(profile, level, page_id)
            if why is not None:
                raise Refused("forbidden", why)
        else:
            _allow(profile, level, source.name)
        return self._at_place(profile, level, page_id, source)

    @contextmanager
    def _held(self, profile: Profile, level: str, source: Source,
              page_id: str) -> Iterator[tuple[dict, Callable[[str], None]]]:
        """The page as `_allow_held` reads it, for a write sent inside: its place is
        looked at again, the page read anew, before each time a request of the write
        is sent again after a 429, and before any request once the client paused
        since (`NotionClient.look_if_paused`). With it, `admit`: a write
        that finds it needs another level too asks for it there, `forbidden` where the
        profile does not hold it, and from then on the look holds the page to that level
        as well."""
        since = self._client.pauses()
        live = self._allow_held(profile, level, source, page_id)
        levels = [level]

        def admit(needed: str) -> None:
            if needed not in levels:
                self._allow_live(profile, needed, page_id, live)
                levels.append(needed)

        def look() -> None:
            # Every level is asked for before whether the page was moved.
            page = self._get(page_id)
            for held in levels[1:]:
                self._allow_live(profile, held, page_id, page)
            self._at_place(profile, level, page_id, source, page)

        with before_repeat(self._client, look, since=since):
            yield live, admit

    def _at_place(self, profile: Profile, level: str, page_id: str, source: Source,
                  seen: dict | None = None, *, under: dict | None = None) -> dict:
        """The page, where the profile holds `level` (`forbidden`) and where Trove
        holds it (`version_conflict`), in that order: the one check of its place,
        before the first request and before each repeat. `seen`: the page as just
        read, if it was. `under`: the Notion parent it must be under, in place of
        where Trove holds it: a move names the parent the page leaves, and pages
        outside databases are one collection to Trove."""
        page = self._get(page_id) if seen is None else seen
        try:
            self._allow_live(profile, level, page_id, page)
        except Refused as exc:
            parent = _parent_of(page)
            if exc.code != "forbidden" or sources.is_pages(source) \
                    or parent.get("type") == "data_source_id":
                raise
            # The collection and the place are told only to a profile that holds the
            # collection: a revert of a move takes no look at it first (`_move`).
            try:
                _allow(profile, level, source.name)
            except Refused:
                raise exc from None
            raise Refused("forbidden", f"page {page_id} is held in collection "
                          f"{source.name!r}, but Notion has it "
                          f"{_place_text(self._place(parent))}, in no collection Trove "
                          f"syncs, so it is taken for a page outside databases: "
                          f"{exc.message}") from None
        if under is None:
            self._not_moved(page, source, page_id)
        elif not _same_parent(_parent_of(page), under):
            raise Refused("version_conflict", f"page {page_id} was moved since: it is now "
                          f"{_place_text(self._place(_parent_of(page)))}; {_READ_AGAIN}")
        return page

    def _not_moved(self, page: dict, source: Source, page_id: str) -> None:
        """`version_conflict` unless Notion has the page where Trove holds it."""
        if passes.left_source(page, source) is not False:
            raise Refused("version_conflict", f"page {page_id} is not where Trove holds it: "
                          f"it is now {_place_text(self._place(_parent_of(page)))}; "
                          "wait for the sync")

    def _read_link(self, kind: str, oid: str) -> dict | None:
        """One link of a chain of parents; None when the integration cannot read it
        (404, 403: not shared with it). A page as `_as_row` tells it."""
        get = {"page": self._client.get_page, "block": self._client.get_block,
               "data_source": self._client.get_data_source,
               "database": self._client.get_database}[kind]
        seen: dict | None = _read(get, oid, unreadable_none=True)
        return self._as_row(seen) if kind == "page" and seen is not None else seen

    def _create_again(
        self, journal: _Journal, profile: Profile, earlier: sqlite3.Row, create: _Create,
        request_hash: str,
    ) -> dict:
        """A key seen before, by the one rule of a retry with a key (`retry_keyed`):
        done, it answers that page; with the page's id known, it takes that page;
        otherwise it looks for the page in the collection and makes it only when there
        is none. Another request goes as `_create_instead` says."""
        def known() -> dict:
            return self._take_made(journal, create, self._known(earlier), created=False)

        def look() -> dict | None:
            found = self._look(journal, create,
                               f"write {earlier['id']} was left without an outcome",
                               _body_plain(create))
            return None if found is None else self._take_made(journal, create, found,
                                                               created=False)

        return retry_keyed(
            journal, earlier, request_hash, made="page", made_id=earlier["target_id"] or None,
            done=lambda: self._made_before(earlier, create),
            send=lambda: self._post(journal, profile, create), look=look,
            other=lambda: self._create_instead(journal, profile, earlier, create), known=known,
        )

    def _create_instead(
        self, journal: _Journal, profile: Profile, earlier: sqlite3.Row, create: _Create
    ) -> dict:
        """Another request with the key of a write: a
        client that retries regenerates its text. A write done keeps its key. A
        write left without an outcome is looked for as it asked, once Notion lists
        a page that fresh: found, it answers that page; none, it did not land, and
        the key goes to the new request."""
        mismatch = key_mismatch(earlier, "page")
        if earlier["state"] not in ("pending", UNKNOWN):
            raise mismatch
        asked = (json.loads(earlier["after_json"] or "null") or {}).get("asked")
        if not isinstance(asked, dict):
            raise mismatch
        other_listed(journal, earlier, "page")
        try:
            before = self._checked(None, profile, asked, parse=body_blocks.parse)
        except Refused as exc:
            raise Refused(
                exc.code,
                f"write {earlier['id']}, which holds this idempotency_key, asked what "
                f"is refused now: {exc.message}",
            ) from None
        journal.take(earlier)
        lost = f"write {earlier['id']} was left without an outcome"
        if earlier["target_id"]:
            found: _Found | None = self._known(earlier)
        else:
            # The earlier request's body, where its row keeps it, not that of this one;
            # a row kept before rows kept it holds the page to no body, nor tells it.
            kept = json.loads(earlier["after_json"])
            found = self._look(journal, before, lost, kept.get("body_plain"),
                               body_kept="body_plain" in kept)
        if found is not None:
            return self._take_made(journal, before, found, created=False, differed=True)
        journal.not_landed()
        self._open_create(journal, create, earlier["idempotency_key"])
        return self._post(journal, profile, create)

    def _known(self, earlier: sqlite3.Row) -> _Found:
        """The page `earlier` learnt it made, read now, as it was held to what was asked
        when its id was learnt (`_take_made`): the same answer as then. A row that
        keeps no such hold (kept before rows did) tells no body: its version stays
        unknown."""
        try:
            page = self._get(earlier["target_id"])
        except _Failed as exc:
            raise _Unknown(
                f"write {earlier['id']} made page {earlier['target_id']}, which could "
                f"not be read now ({exc.message})"
            ) from None
        held = (json.loads(earlier["after_json"] or "null") or {}).get("held")
        if not isinstance(held, dict):
            return _Found(page, self._client.received_at(), (), body_told=False)
        return _Found(page, self._client.received_at(),
                      tuple(held.get("not_as_asked") or ()), held.get("body_told") is True)

    def _made_before(self, earlier: sqlite3.Row, create: _Create) -> dict:
        """The answer to a key whose write is done: the page as Trove holds it, no
        request to Notion."""
        page_id = earlier["target_id"]
        row = self._conn.execute("SELECT * FROM pages WHERE id = ?", (page_id,)).fetchone()
        if row is None:
            page = self._get(page_id)
            shown, version = _shown(page_id, page, create.names, self._version(page))
        else:
            version = stored_version(json.loads(row["props_json"]), row["incomplete_json"],
                                     row["version"])
            meta = PageMeta(
                id=page_id, url=page_url(page_id), created_time=row["created_time"],
                last_edited_time=row["last_edited_time"], in_trash=row["gone_at"] is not None,
                version=version,
            )
            shown = flatten_page(_readable(json.loads(row["props_json"])), meta,
                                 dict(create.names))
        not_as_asked = json.loads(earlier["after_json"] or "{}").get("not_as_asked")
        return {"ok": True, "write_id": earlier["id"], "id": page_id, "url": page_url(page_id),
                "created": False, "page": shown, "version": version, "diff": {},
                "db_fresh": row is not None,
                **({"not_as_asked": not_as_asked} if not_as_asked else {})}

    def _post(self, journal: _Journal, profile: Profile, create: _Create) -> dict:
        """POST the page, its place looked at again before it is sent again after a
        429, or sent the first time once the client paused since (`_allow_parent`), and
        never twice on its own: after a lost answer the collection is looked through; no
        page there leaves the outcome unknown, for a page just made may not be listed yet
        — a retry with the key looks again before it makes one. Its row stops saying
        that no POST went (`UNSENT`) before the first goes."""
        journal.keeps_lost_at = False
        journal.lost_at = None
        journal.sending()
        try:
            with before_repeat(self._client, lambda: self._allow_parent(profile, create),
                               since=create.since):
                page = self._client.create_page(create.api)
            made = _Found(page, self._client.received_at())
        except WriteUncertain as exc:
            lost = f"the answer to the write was lost ({exc.reason})"
            if sources.is_pages(create.source):
                raise _Unknown(
                    f"{lost}; a page under a page has no key to be looked for by: "
                    f"{write_access.SECOND_PAGE}"
                ) from None
            keyed = journal.keyed()
            try:
                found = self._look(journal, create, lost, _body_plain(create))
            except _Unknown as unknown:
                if keyed:
                    raise
                raise _Unknown(f"{unknown}; {write_access.SECOND_PAGE}") from None
            if found is None and not keyed:
                raise _Unknown(
                    f"{lost}, and no page made since is the one it made, yet; "
                    f"{write_access.SECOND_PAGE}"
                ) from None
            if found is None:
                raise _Unknown(
                    f"{lost}, and no page made since is the one it made, yet; a retry "
                    "with the same idempotency_key looks again before making one, and "
                    f"makes one only {LIST_DELAY.seconds} s after this"
                ) from None
            made = found
        except (NotionHTTPError, RateLimited, NotionUnavailable, Stopped, _Failed) as exc:
            # Notion refused, it was never sent, or the look before it was sent
            # stopped it (_Failed), or waited itself each time it was taken
            # (NotionUnavailable): the key is free again.
            journal.update(idempotency_key=None)
            raise (exc if isinstance(exc, _Failed) else _failure(exc)) from None
        return self._take_made(journal, create, made, created=True)

    def _look(
        self, journal: _Journal, create: _Create, lost: str, body_plain: str | None,
        *, body_kept: bool = True,
    ) -> _Found | None:
        """The page a POST of `create` may have made, by its creator, not its values
        (a person may edit the page before the retry): the
        collection's pages made since the row (less `LOOK_BACK`) by the
        token's bot that no other create of the journal made — such a
        page is another write's (its revert targets the same page, so it is left
        out with it). One is taken, none is None, more is `_Ambiguous`. So is one
        that another create of the collection left without an outcome may have
        made: one opened before the page was made and lost after it (each less or
        plus `LOOK_BACK`) whose page is not known (else a page
        is answered as another's and the values asked are lost)."""
        assert journal.created_at is not None
        since = datetime.fromisoformat(journal.created_at) - LOOK_BACK
        flt = {"timestamp": "created_time", "created_time": {"on_or_after": db.stamp(since)}}
        try:
            bot = self._bot()
            candidates = []
            for _seq, page in self._client.iter_query(create.source.data_source_id, flt):
                if (page.get("created_by") or {}).get("id") != bot:
                    continue
                if self._conn.execute(
                    "SELECT 1 FROM writes WHERE target_id = ? AND id != ? "
                    "AND op = 'create_page'",
                    (page["id"], journal.id),
                ).fetchone():
                    continue
                candidates.append(page)
        except (NotionHTTPError, NotionUnavailable, RateLimited, NotionIncomplete,
                Stopped) as exc:
            raise _Unknown(
                f"{lost}, and the collection could not be read to see whether the page "
                f"was made ({type(exc).__name__}: {exc})"
            ) from None
        found = one_made(candidates, partial(self._open_before, journal, create), "page")
        if found is None:
            return None
        fetched_at = self._client.received_at()
        page = self._whole(found, create, lost)
        body_told, differs = self._not_as_asked(create, page, body_plain, body_kept)
        return _Found(page, fetched_at,
                      tuple(held_to_asked(page, differs, journal.lost_at, "page")), body_told)

    def _not_as_asked(self, create: _Create, page: dict, body_plain: str | None,
                      body_kept: bool = True) -> tuple[bool, list[str]]:
        """What the page found holds not as `create` asked — its fields by name, its
        icon, its body as `body_plain` (None: not held to one) — and whether its body
        was read: one that could not be is not named, nor one whose body asked is not
        kept (`body_kept` False)."""
        props = by_id(page.get("properties") or {})
        differs = [p.name for p in create.planned if not _found_as(p, props.get(p.pid))]
        # A template may set its own icon over the one asked, as it fills the body.
        if create.icon is not None and create.template is None \
                and not _icon_as(page, create.icon):
            differs.append("icon")
        if not body_kept:
            return False, differs
        if body_plain is None:
            return True, differs
        try:
            read = body_read.tree(self._conn, self._client, page["id"])
        except (_Failed, body_read.OutOfGets, NotionHTTPError, NotionUnavailable, RateLimited,
                NotionIncomplete, Stopped):
            return False, differs
        if body_blocks.plain_text_of(read) != body_plain:
            differs.append("body")
        return True, differs

    def _open_before(self, journal: _Journal, create: _Create, page: dict) -> int | None:
        """Another create of the collection without an outcome that may have made
        `page`, or None (`open_before`)."""
        return _open_before(self._conn.execute(
            "SELECT id, created_at, finished_at FROM writes WHERE op = 'create_page' "
            f"AND id != ? AND collection = ? AND state IN ('pending', '{UNKNOWN}') "
            "AND target_id IS NULL ORDER BY id",
            (journal.id, create.source.name),
        ), datetime.fromisoformat(page["created_time"]))

    def _whole(self, page: dict, create: _Create, lost: str) -> dict:
        """The page found with the lists it was asked to hold whole: one of 25 or
        more comes cut in a query."""
        props = by_id(page.get("properties") or {})
        cut = _cut(props, create.planned)
        if not cut:
            return page
        try:
            whole, incomplete = relations.complete(
                self._client, page, self._settings.sync.relation_page_limit
            )
        except (NotionHTTPError, NotionUnavailable, RateLimited, NotionIncomplete,
                Stopped) as exc:
            raise _Unknown(
                f"{lost}, and page {page['id']}, the one made, could not be read whole "
                f"({type(exc).__name__}: {exc})"
            ) from None
        if cut & set(incomplete or {}):
            raise _Unknown(
                f"{lost}, and page {page['id']}, the one made, could not be read whole"
            )
        return {**page, "properties": {
            name: whole.get(prop.get("id"), prop) for name, prop in page["properties"].items()
        }}

    def _bot(self) -> str:
        """The id of the user the token is, asked once."""
        if self._bot_id is not None:
            return self._bot_id
        me = self._client.get_self()
        bot = me.get("id")
        if not isinstance(bot, str) or not bot:
            raise NotionIncomplete(f"/v1/users/me answered no id: {me!r}")
        self._bot_id = bot
        return bot

    def _take_made(
        self, journal: _Journal, create: _Create, found: _Found,
        *, created: bool, differed: bool = False,
    ) -> dict:
        """The made page into the row at once, then into the database from the
        answer it came in, then the row done. One found holding something not as
        asked, or whose body could not be read, keeps no body version: its revert
        does not trash what may be another's."""
        page, fetched_at = found.page, found.fetched_at
        page_id = page["id"]
        # The id and how the page was held, in one UPDATE: a retry that takes the page
        # by its id answers as this call would have (`_known`).
        kept = self._conn.execute("SELECT after_json FROM writes WHERE id = ?",
                                  (journal.id,)).fetchone()
        journal.update(target_id=page_id, after_json=canonical_json({
            **(json.loads(kept[0] or "null") or {}),
            "held": {"not_as_asked": list(found.not_as_asked), "body_told": found.body_told},
        }))
        with journal.failed_once_sent():
            schema = self._learn(create.source, create.schema, create.planned, page)
            written = self._write_through(create.source, schema, page, fetched_at, None)
            fresh = written is not None
            shown, version = _shown(page_id, page, create.names,
                                    self._version_written(page, written))
            live = strip_volatile(by_id(page["properties"]))
            after: dict[str, Any] = {"properties": {p.pid: live.get(p.pid)
                                                    for p in create.planned}}
            if create.icon is not None:
                after["icon"] = strip_file(page.get("icon"))
            if create.body:
                after["body"] = len(create.body)
            if create.template is not None:
                after["template"] = create.template
            # Notion fills a template's body after it answers: no version to keep.
            after["body_version"] = VERSION_UNKNOWN if create.template is not None \
                or found.not_as_asked or not found.body_told \
                else body_write.version_after(self._conn, self._client, page_id)
            if found.not_as_asked:
                after["not_as_asked"] = list(found.not_as_asked)
            made = _to_make(create.planned)
            if made:
                after["options_created"] = made
            answer = {
                "ok": True, "write_id": journal.id, "id": page_id, "url": page_url(page_id),
                "created": created, "page": shown, "version": version,
                "diff": {p.name: [None, _flat(live.get(p.pid))] for p in create.planned},
                "db_fresh": fresh,
                **_made_key(made),
            }
            if create.template is not None:
                # The body is empty in Notion's answer; the template fills it later.
                answer["template"] = {**create.template,
                                      "body": "filled by Notion after this answer"}
            if differed:
                # The key's page, made by another request than this one.
                answer["input_differed"] = True
            if found.not_as_asked:
                answer["not_as_asked"] = list(found.not_as_asked)
            journal.end("done", after_json=canonical_json(after), version_after=version,
                        reason="input_differed" if differed else None)
            return answer

    # -- trash_page / restore_page -----------------------------------------

    def _flip(
        self,
        journal: _Journal,
        page_id: str,
        source: Source,
        stored: sqlite3.Row,
        page: dict,
        *,
        profile: Profile,
        level: str,
        trash: bool,
        expected: str | None,
        dry_run: bool,
        body_since: tuple[int, Any] | None = None,
        then: str = _READ_AGAIN,
        reverts: tuple[int, dict] | None = None,
    ) -> dict:
        """PATCH `in_trash` and take the page from the PATCH's answer. `page`: the
        page as `_allow_held` read it, of `profile` at `level`. `body_since`: a write
        and the version of the body it left, which the body must still be at
        (`unknown` or none: whether it is cannot be told). `then`: the way out a
        version_conflict names. `reverts`: the write a revert undoes and the properties its row
        holds as the page after it, by id; a field changed since that the row
        does not hold is told by the write, not named.

        The PATCH carries no condition (Notion takes none), so an edit made past
        the daemon after the last look goes with the page. The look is taken again
        before each time the PATCH is sent again, at its place alone with no version
        asked: the pause after a 429 is as long as Notion asks. A page brought back
        keeps the version of its body in the row, for a revert that trashes it to
        check."""
        schema = json.loads(stored["schema_json"] or "{}")
        names = {p["id"]: n for n, p in (schema.get("properties") or {}).items()}
        read = self._read_whole(page)
        version = _version_of(read)
        if body_since is not None and body_since[1] in (None, VERSION_UNKNOWN):
            raise Refused("version_conflict", "cannot tell whether the body changed since "
                          f"write {body_since[0]}; {then}")
        moved = expected is not None and _moved(page, read, expected)

        def body_edited(since: tuple[int, Any]) -> bool:
            # Not `version_after`, which answers `unknown` for any failure: a body
            # that cannot be read fails as that, not as an edit.
            now = body_read.read_body(self._conn, self._client, page_id)["body_version"]
            return bool(now != since[1])

        edited = body_since is not None and body_edited(body_since)
        if body_since is not None and not (moved or edited):
            # The page was read before its body: a move, or a field changed, while
            # the body was read is seen only by reading the page again.
            page = self._at_place(profile, level, page_id, source)
            read = self._read_whole(page)
            version = _version_of(read)
            moved = expected is not None and _moved(page, read, expected)

        def conflict(read: _Read, moved: bool, edited: bool) -> str:
            changed = _changed(read, json.loads(stored["props_json"]), _held_cut(stored),
                               names) if moved else []
            if moved and reverts is not None:
                since, held = reverts
                live = read[0]
                changed = sorted(set(changed).union(
                    _changed(({pid: live.get(pid) for pid in held}, read[1]), held, None,
                             names)))
                # Moved, yet no field it holds was seen to differ: one it does not
                # hold did, or one `_changed` left out as not whole.
                if not changed:
                    cut = sorted(names.get(pid, pid) for pid in held if CAPPED in (
                        normalize_whole(pid, live.get(pid) or {}, read[1]),
                        normalize_whole(pid, held[pid] or {}, None)))
                    other = f"a field the row of write {since} does not hold"
                    changed = [f"{', '.join(cut)} (cut in the page, so not compared) or {other}"
                               if cut else other]
            return _conflict(changed + ["body"] * edited, then,
                             _held_unread(stored, names) if moved else ())

        if moved or edited:
            raise Refused("version_conflict", conflict(read, moved, edited))
        was = flagged_gone(page)
        body = {"in_trash": trash}
        journal.update(before_json=canonical_json({"in_trash": was}), version_before=version)
        diff = {"in_trash": [was, trash]}
        if dry_run:
            notion_request = {"method": "PATCH", "path": f"/v1/pages/{page_id}", "body": body}
            return journal.dry_run(version=version, notion_request=notion_request, diff=diff)

        def holds(seen: dict) -> tuple[bool, bool]:
            # Of two values, one not sent is the one before.
            return flagged_gone(seen) is trash, flagged_gone(seen) is not trash

        def still(seen: dict | None, _lost: bool) -> None:
            """The page still as asked, before the PATCH goes again. `seen`: the
            page as just read, if it was."""
            if body_since is not None:
                if body_edited(body_since):
                    raise _Failed("version_conflict", conflict(read, False, True))
                seen = None  # reading the body took time: look at the page after it
            self._still_at(profile, level, page_id, source, expected, seen,
                           lambda now: conflict(now, True, False))

        patched = self._send(page_id, body, holds, expected, still=still,
                             conflict=lambda now: conflict(now, True, False))
        # The time of the answer the page is taken from, before any other request.
        fetched_at = self._client.received_at()
        with journal.failed_once_sent():
            fresh, version_after = self._take_flipped(source, schema, patched, stored, trash,
                                                      fetched_at, version)
            shown, version_after = _shown(page_id, patched, names, version_after)
            answer = {
                "ok": True,
                "write_id": journal.id,
                "page": shown,
                "version": version_after,
                "diff": {"in_trash": [was, flagged_gone(patched)]},
                "db_fresh": fresh,
            }
            after: dict[str, Any] = {"in_trash": flagged_gone(patched)}
            if not trash:
                after["body_version"] = body_write.version_after(self._conn, self._client,
                                                                  page_id)
            journal.end("done", after_json=canonical_json(after), version_after=version_after)
            return answer

    def _take_flipped(
        self,
        source: Source,
        schema: dict,
        page: dict,
        stored: sqlite3.Row,
        trash: bool,
        fetched_at: str | None,
        checked: str,
    ) -> tuple[bool, str]:
        """The page into the database as the PATCH answered it, at the time of that
        answer: gone, or back with its properties. Whether the row is fresh, and
        the version of the answer, of no reading after the PATCH: of what was
        written (`_version_written`) for a page back, the one the page was
        `checked` at for one gone, whose properties the PATCH did not touch."""
        if trash:
            write.mark_gone(self._conn, source, [page["id"]], db.utc_now(),
                            fetched_at=fetched_at)
            return True, checked
        written = self._write_through(source, schema, page, fetched_at, stored)
        return written is not None, self._version_written(page, written)

    # -- move_page -----------------------------------------------------------

    def _move_page(self, journal: _Journal, profile: Profile, request: dict) -> dict:
        page_id = _page_id(request.get("page_id"))
        missing = request.get("missing_properties")
        if missing is not None and missing not in ("add", "omit"):
            raise Refused("invalid_value", 'missing_properties is "add" or "omit"')
        return self._move(journal, profile, page_id, request.get("parent"),
                          missing=missing, expected=None, dry_run=bool(request.get("dry_run")))

    def _move(
        self, journal: _Journal, profile: Profile, page_id: str, parent: Any, *,
        missing: str | None, expected: dict | None, dry_run: bool,
    ) -> dict:
        """The page moved to `parent` ({"collection"} or {"page_id"}), with level
        admin where Trove holds it and where it goes; the parent it leaves is in
        the row before the POST. `expected` is the Notion parent a revert finds it
        under; otherwise it must be where Trove holds it. A revert takes the level
        where Notion has the page: Trove may hold it where it was before. Both
        places are looked at again before the POST is sent again after a 429, or sent
        the first time once the client paused since, the page under the very parent it
        was found under."""
        level = LEVEL["move_page"]
        since = self._client.pauses()
        source, stored = self._stored(page_id)
        journal.note(collection=source.name)
        held = None if expected is not None else self._allow_held(profile, level, source,
                                                                   page_id)
        target, to = self._move_target(profile, parent, missing, level)
        journal.note(collection=target.name)
        journal.open("pending")
        page = held if held is not None else self._at_place(profile, level, page_id, source,
                                                            under=expected)
        was = _parent_of(page)
        if _same_parent(was, to):
            raise Refused("invalid_value", f"page {page_id} is already "
                          f"{_place_text(self._place(to))}")
        body: dict[str, Any] = {"parent": to}
        if missing is not None:
            body["missing_properties"] = missing
        journal.update(before_json=canonical_json({"parent": was}),
                       version_before=self._version(page))
        moved = {"from": self._place(was), "to": self._place(to)}
        if dry_run:
            planned = journal.dry_run(
                moved=moved, notion_request={"method": "POST",
                                             "path": f"/v1/pages/{page_id}/move", "body": body})
            if to["type"] == "data_source_id":
                planned["adds_to_schema"], planned["values_lost"] = _move_effects(
                    page, write.stored_schema(self._conn, source),
                    write.stored_schema(self._conn, target), add=missing != "omit")
            return planned

        def look() -> None:
            self._at_place(profile, level, page_id, source, under=was)
            self._move_target(profile, parent, missing, level)

        try:
            with before_repeat(self._client, look, since=since):
                self._client.move_page(page_id, body)
        except WriteUncertain as exc:
            self._move_landed(page_id, was, to, exc.reason)
        except (NotionHTTPError, RateLimited, NotionUnavailable, Stopped) as exc:
            raise _failure(exc) from None
        with journal.failed_once_sent():
            after, fetched_at = self._read_after(page_id)
            answer: dict[str, Any] = {"ok": True, "write_id": journal.id, "moved": moved,
                                      "db_fresh": False}
            version_after = None
            if to["type"] == "data_source_id" and missing != "omit":
                # Notion added to the schema what the page held and it lacked.
                passes.schema_read_again(self._conn, self._client, target)
            if after is not None:
                schema = write.stored_schema(self._conn, target)
                names = {p["id"]: n for n, p in (schema.get("properties") or {}).items()}
                written = self._write_through(target, schema, after, fetched_at, stored)
                answer["db_fresh"] = written is not None
                answer["page"], version_after = _shown(page_id, after, names,
                                                       self._version_written(after, written))
                answer["version"] = version_after
            journal.end("done", after_json=canonical_json({"parent": to}), version_after=version_after)
            return answer

    def _allow_live(self, profile: Profile, level: str, page_id: str, page: dict) -> None:
        """Refused `forbidden` unless the profile holds `level` where Notion has the
        page: its collection, or for a page outside databases its place. `page`: the
        page as read now, not read again up the chain."""
        parent = _parent_of(page)
        if parent.get("type") != "data_source_id":
            self._allow_page(profile, level, page_id, page=page)
            return
        source = sources.of_data_source(self._conn, self._settings,
                                        str(parent.get("data_source_id")))
        if source is None:
            raise Refused("unknown_collection", f"page {page_id} is in data source "
                          f"{parent.get('data_source_id')}, which Trove does not sync")
        _allow(profile, level, source.name)

    def _move_target(
        self, profile: Profile, parent: Any, missing: str | None, level: str
    ) -> tuple[Source, dict]:
        """The collection the page goes to and the parent of the POST."""
        if not isinstance(parent, dict) or len(parent) != 1 \
                or not set(parent) <= {"collection", "page_id"}:
            raise Refused("invalid_value",
                          'parent must be {"collection": "<name>"} or {"page_id": "<id>"}')
        if "collection" in parent:
            source = self._in_collection(None, profile, parent, level=level)
            return source, {"type": "data_source_id",
                            "data_source_id": hyphenated(source.data_source_id)}
        if missing is not None:
            raise Refused("invalid_value", "missing_properties is for a move into a "
                          "collection: under a page a page keeps its title alone")
        source, under = self._under_page(None, profile, {}, parent["page_id"], level=level)
        return source, {"type": "page_id", "page_id": under["page_id"]}

    def _move_landed(self, page_id: str, was: dict, to: dict, lost: str) -> None:
        """After a lost answer: the page read to see where it is. Where it went, the
        move is done; where it was, it did not land; anywhere else, someone moved it
        meanwhile and nobody can tell (`whether_landed`). It is not sent again. A bug
        of ours in the look leaves it unknown too (`once_sent`, `look_failed`): the
        move may have landed."""
        try:
            with once_sent():
                try:
                    now = _parent_of(self._get(page_id))
                except _Failed as exc:
                    raise _Unknown(f"the answer to the move was lost ({lost}) and the page "
                                   f"could not be read to see where it is ({exc.message})"
                                   ) from None
                landed = whether_landed(_same_parent(now, to), _same_parent(now, was),
                                        f"the answer to the move was lost ({lost})",
                                        f"the page, now {_place_text(self._place(now))},")
        except _Failed as exc:
            raise look_failed(exc, lost) from None
        if landed:
            log.info("%s: the move landed though its answer was lost (%s)", page_id, lost)
            return
        raise _Failed("notion_error", f"the answer to the move was lost ({lost}) and the "
                      "page is where it was: the move did not land; call again")

    def _place(self, parent: dict) -> dict:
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

    def _stopped(self, profile: Profile, row: sqlite3.Row) -> None:
        """A write of `_BEFORE_SENT` an earlier daemon stopped in (`close_stopped`):
        the page read, within the profile's level for its revert, to tell whether
        it landed. Still as before the write, it did not: the row is closed
        `failed`. Otherwise it landed, or the page was edited since: the row stays
        `unknown`. Refused either way: there is nothing to revert, or nothing
        journaled after the write to check a revert against. A list of 25 or more
        that cannot be read whole does not tell: `outcome_unknown`, and the row stays
        as it is for the next revert to look again."""
        write_id, page_id = row["id"], row["target_id"]
        done = self._done_op(row)
        source, stored = self._stored(page_id, gone_too=True)
        page = self._allow_held(profile, LEVEL[REVERSE[done]], source, page_id)
        try:
            as_before = row["version_before"] is None or (
                not _moved(page, self._read_whole(page), row["version_before"])
                and _holds_before(row, done, page)
                and self._holds_lists_before(row, stored, page))
        except _Failed as exc:
            if exc.code != "notion_error":
                raise
            # `failed`, not `_Unknown`: this revert has sent nothing.
            raise _Failed("outcome_unknown", f"write {write_id} may have landed: its daemon "
                          f"stopped in the middle of it, and {exc.message}; call again to "
                          "look at it again") from None
        if as_before:
            stopped = _Journal(self._conn)
            stopped.id = write_id
            stopped.close("failed", reason="not_landed")
            raise Refused("invalid_value", f"write {write_id} did not land: its daemon "
                          f"stopped before it, and page {page_id} holds what it held "
                          "before the write; nothing to revert")
        raise Refused("invalid_value", f"write {write_id} may have landed: its daemon "
                      f"stopped in the middle of it, and page {page_id} is not as it was "
                      "before the write, by it or by another edit; look at the page and "
                      "write what it should hold")

    def _holds_lists_before(self, row: sqlite3.Row, stored: sqlite3.Row, page: dict) -> bool:
        """Whether the lists of 25 or more in `page` that the row's write changes are
        as the row kept them, whole: the version `_holds_before` goes by does not
        cover them. Fails `notion_error` where one cannot be read."""
        record = _read_record(row["before_json"])
        before = {} if record is None else {
            pid: raw for pid, raw in record[0].items() if isinstance(raw, dict)}
        schema = json.loads(stored["schema_json"] or "{}")
        names = {p["id"]: n for n, p in (schema.get("properties") or {}).items()}
        # Compared with what they were, not with what was sent, which no row keeps.
        # Not `_planned_before`: it refuses a list longer than one write puts back,
        # and nothing is put back here.
        lists = [Planned(pid, names.get(pid, pid), raw["type"], api=None, flat=None)
                 for pid, raw in before.items() if raw.get("type") in ("relation", "people")]
        if not _cut(by_id(page["properties"]), lists):
            return True
        whole, unread, over = self._lists(page, lists)
        if over or any(flatten_value(whole[p.pid]) != flatten_value(before[p.pid])
                       for p in lists if p.pid in whole and p.name not in unread):
            return False
        if unread:
            raise _Failed("notion_error", _unread(unread))
        return True

    def _parent_asked(self, parent: dict, write_id: int) -> dict:
        """The parent a revert moves a page back to, as `move_page` takes it."""
        place = self._place(parent)
        if "collection" in place or "page_id" in place:
            return place
        if "data_source_id" in place:
            raise Refused("unknown_collection", f"write {write_id} moved the page out of data "
                          f"source {place['data_source_id']}, which Trove does not sync")
        raise Refused("invalid_value", f"write {write_id} moved the page from "
                      f"{_place_text(place)}: Notion moves a page only under a page or into "
                      "a data source, so it has no revert; move it back by hand")

    # -- revert --------------------------------------------------------------

    def _revert(self, journal: _Journal, profile: Profile, request: dict,
                arrived: float) -> dict:
        """The reverse of a done write, by its row."""
        write_id = request.get("write_id")
        if isinstance(write_id, bool) or not isinstance(write_id, int):
            raise Refused("invalid_value", "write_id must be the id of a row of `writes`")
        row = self._conn.execute("SELECT * FROM writes WHERE id = ?", (write_id,)).fetchone()
        if row is None:
            raise Refused("invalid_value", f"there is no write {write_id}")
        journal.note(target_kind=row["target_kind"], target_id=row["target_id"],
                     collection=row["collection"])
        if row["op"] == "revert" and row["state"] in ("failed", UNKNOWN) \
                and row["reverts"] is not None and self._done_op(row) == "delete_blocks":
            # A revert of a delete_blocks that stopped part way: the delete's
            # revert again, which takes up what it left in the trash.
            return self._revert(journal, profile, {**request, "write_id": row["reverts"]},
                                arrived)
        if row["state"] == UNKNOWN and row["reason"] == _STOPPED \
                and self._done_op(row) in _BEFORE_SENT:
            self._stopped(profile, row)
        if row["state"] == UNKNOWN:
            raise Refused(
                "invalid_value",
                f"write {write_id} is unknown: it may or may not have landed; look at the "
                f"{target_name(row['target_kind'])} first and write what it should hold",
            )
        if past_keep(row):
            raise Refused("invalid_value", f"journal row {write_id} past writes_keep_days: "
                          "what it overwrote is no longer kept")
        partly = _body_partly_written(row, self._done_op(row))
        if partly and row["version_after"] in (None, VERSION_UNKNOWN) \
                and self._done_op(row) == "delete_blocks":
            progress = json.loads(row["after_json"] or "{}")
            raise Refused(
                "invalid_value",
                f"write {write_id} sent blocks to the trash and failed part way, and "
                f"{_NOT_KNOWN}: read_body, and bring back from the page "
                "history in Notion those it trashed "
                f"({', '.join(progress.get('trashed_ids') or [])}); "
                f"it left {', '.join(progress.get('left') or [])}",
            )
        if partly and row["version_after"] in (None, VERSION_UNKNOWN):
            # An edit of someone else's, a trash of its own that landed late, or a body
            # not read after: the row does not tell.
            progress = json.loads(row["after_json"] or "{}")
            if "made" not in progress:
                then = ("read_body, then replace_body with this row's before_json, any edit "
                        "of the body carried over into it")
            elif progress.get("made_whole"):
                then = ('read_body with_ids, then delete_blocks the blocks "made" in this '
                        "row's after_json names that nobody has edited since")
            else:  # `made` is not all it made, or (an older row) not only that
                then = "read_body and remove what it wrote by hand"
            changed = row["reason"] == "version_conflict"
            raise Refused(
                "invalid_value",
                f"write {write_id} is partly written"
                + (", stopped as the body was not as it had read it" if changed else "")
                + f": {then}",
            )
        # A body partly written, with the body it left known, is reverted as a
        # done row is: the version check keeps it safe.
        if not partly and row["state"] == "failed" and _failed_once_sent(row):
            raise Refused(
                "invalid_value",
                f"write {write_id} landed in Notion, but the daemon failed after it "
                f"({row['reason']}), so the journal holds no state after it to check "
                "against: look at the page and write what it should hold",
            )
        if row["state"] != "done" and not partly:
            raise Refused(
                "invalid_value",
                f"write {write_id} is {row['state']}: it did not land, nothing to revert",
            )
        if row["reverted_by"] is not None:
            # The revert of a delete_blocks has no revert of its own (below).
            again = ("to trash the blocks again, delete_blocks them"
                     if row["op"] == "delete_blocks" else "revert that one to do it again")
            raise Refused(
                "invalid_value",
                f"write {write_id} is already reverted by write {row['reverted_by']}; {again}",
            )
        done = self._done_op(row)
        if done == "update_page_destructive":
            raise Refused(
                "invalid_value",
                f"write {write_id} replaced files Notion hosts ({_lost(row)}): Notion "
                "cannot bring them back through its API; attach them again by hand",
            )
        if done == "apply_template_destructive":
            raise Refused(
                "invalid_value",
                f"write {write_id} erased the body of the page: Notion cannot bring it back "
                "through its API — the row holds the body before as markdown "
                "(`before`), to write again with append_body or by hand from page history",
            )
        if row["target_kind"] != "page":
            return self._admin.revert(journal, profile, row, done,
                                      dry_run=bool(request.get("dry_run")))
        reverse = REVERSE.get(done)
        if reverse is None or row["target_kind"] != "page" or not row["target_id"]:
            raise Refused("invalid_value", f"write {write_id} ({row['op']}) has no revert")
        page_id = row["target_id"]
        if done == "create_page" and self._conn.execute(
            "SELECT 1 FROM pages WHERE id = ?", (page_id,)
        ).fetchone() is None:
            # Made, but its write-through failed (db_fresh: false), or a window cut it.
            raise self._not_stored(
                page_id,
                f"write {write_id} made page {page_id}, but the page is not in Trove yet; "
                "retry after the next sync pass",
            )
        if reverse == "move_page":
            journal.reverts = write_id
            before = json.loads(row["before_json"] or "{}").get("parent") or {}
            after = json.loads(row["after_json"] or "{}").get("parent") or {}
            return self._move(journal, profile, page_id, self._parent_asked(before, write_id),
                              missing=None, expected=after,
                              dry_run=bool(request.get("dry_run")))
        source, stored = self._stored(page_id, gone_too=True)
        journal.note(collection=source.name)
        with self._held(profile, LEVEL[reverse], source, page_id) as (live, admit):
            journal.reverts = write_id
            dry_run = bool(request.get("dry_run"))
            progress = json.loads(row["after_json"] or "{}")
            made: list[str] | None = progress.get("made")
            # A revert of a part of its revert wrote the body anew: the blocks it
            # made are others now, and it goes back by the body before it, below.
            # The blocks it made are kept by an append, and by the revert that put
            # back the row a revert of one took out (`body_write.unreplace`).
            if made is not None and not self._begun_anew(write_id):
                if not progress.get("made_whole", row["state"] == "done"):
                    # A row that failed before `made_whole` was kept may list blocks
                    # after the new ones: the answer to a put not at the end names them.
                    raise Refused(
                        "invalid_value",
                        f"write {write_id} failed part way, and its journal cannot tell the "
                        "blocks it made from those beside them: its blocks are not sent to "
                        "the trash, which could take away blocks it did not write; read_body "
                        "and remove what it wrote by hand",
                    )
                # Only the blocks the append made and no revert of it trashed yet, at
                # the version the last write to take some of them left.
                left, version, gone = self._left_by_reverts(
                    write_id, page_id, made, row["version_after"],
                    partial(body_write.left_by_hand, "append"), in_body=True)
                return body_write.unappend(self._conn, self._client, journal, page_id, left,
                                           version, admit=admit, dry_run=dry_run,
                                           arrived=arrived, gone=gone)
            if done == "delete_blocks":
                if row["op"] == "revert":
                    raise Refused("invalid_value", f"write {write_id} took blocks out of the trash "
                                  "that a delete_blocks trashed; to trash them again, "
                                  "delete_blocks them")
                # What no level reverts is said before the level is asked for: the
                # refusal of a level sends the caller to a profile that holds it.
                siblings = progress.get("siblings")
                # Notion brings a block out of the trash to the end of its parent:
                # only blocks that stood there come back where they were.
                if siblings is None:
                    raise Refused(
                        "invalid_value",
                        f"write {write_id} was journaled before where its blocks stood was "
                        "kept: Notion brings a block out of the trash to the end of its "
                        "parent, and whether that is where they stood is not known; they stay "
                        f"in the trash: {_DELETE_FROM_HISTORY}")
                trashed = progress.get("trashed_ids") or []
                if not body_write.revertible(trashed, siblings):
                    raise Refused(
                        "invalid_value",
                        f"write {write_id} trashed blocks that did not stand at the end of "
                        f"their parent ({', '.join(trashed)}): Notion brings a block out of "
                        "the trash to the end of its parent, not where it stood; they stay in "
                        f"the trash: {_DELETE_FROM_HISTORY}")
                _admit_restore(write_id, progress.get("own"), admit)
                # The blocks it trashed and no revert of it restored yet, at the
                # version the last write to restore some of them left.
                left, version, _gone = self._left_by_reverts(
                    write_id, page_id, trashed, row["version_after"],
                    lambda left: f"read_body, then {_DELETE_FROM_HISTORY}: {', '.join(left)}",
                    in_body=False, siblings=siblings)
                left = body_write.as_they_stood(left, siblings)
                return body_write.undelete(self._conn, self._client, journal, page_id, left,
                                           siblings, version, progress.get("reads"),
                                           dry_run=dry_run, arrived=arrived)
            if reverse == "update_block":
                # The block's markdown before, at the version the update left.
                return body_write.update_block(
                    self._conn, self._client, journal, page_id, _block_id(progress.get("block_id")),
                    {"markdown": json.loads(row["before_json"]),
                     "expected_body_version": row["version_after"], "dry_run": dry_run},
                    arrived=arrived)
            if reverse == "replace_body":
                whose = done.removesuffix("_body")
                # The body to bring back is the one before the write: where the row
                # is the last of the reverts of a write made in several calls, the
                # one the first of them found, not what the last still had to trash.
                began = self._began(row)
                # What an earlier revert of it left to trash, at the version that
                # one left: this one goes on with it, as that of an append does.
                rest, version, gone = self._left_by_reverts(
                    write_id, page_id, None, row["version_after"],
                    partial(body_write.left_by_hand, whose), in_body=True,
                    whose=whose, began=began["id"])
                if rest is not None:
                    return body_write.unappend(self._conn, self._client, journal, page_id, rest,
                                               version, admit=admit, dry_run=dry_run,
                                               arrived=arrived, gone=gone, whose=whose,
                                               written=0)
                # The markdown before, at the version the write left (an append
                # journaled before its blocks were kept by id too), or the one a
                # revert broken off while it wrote that body back left.
                back = {"markdown": json.loads(began["before_json"]),
                        "expected_body_version": version, "dry_run": dry_run}
                # None of the blocks before it went to the trash: where they still
                # stand, only what it wrote goes there, and they keep their ids. A
                # revert that wrote the body before back found all it left to trash.
                # One that moved no block found the body it left, all of it: its
                # `of_old`, where it keeps one, counts what it was to trash.
                stood = None if progress.get("trashed") else (
                    len(progress.get("left") or []) if "copied" in progress
                    else None if row["op"] == "revert" and not _moved_blocks(progress)
                    else progress.get("of_old", 0), began["version_before"])
                # The last revert of it, broken off with a part of the body before
                # written: that part stands at the end, at the version it left. All of
                # it, where only the read of it back was not made.
                last = self._last_revert(write_id, False)
                part_by = (last[0]["id"], last[1]["written"] == last[1].get("of")) \
                    if last is not None and last[1].get("copied") is False \
                    and last[1].get("written") else None
                try:
                    return body_write.unreplace(
                        self._conn, self._client, journal, page_id, back, stood, admit=admit,
                        arrived=arrived, began=began["id"], whose=whose, part_by=part_by,
                        row_out=began["version_before"] if self._took_a_row(row, progress)
                        else None)
                except Refused as exc:
                    if done != "append_body" or made is not None or exc.code != "invalid_value":
                        raise
                    raise Refused(exc.code, f"{exc.message}; write {write_id} was journaled "
                                  "before the ids of its blocks were kept: revert it by hand") \
                        from None
                except _Failed as exc:
                    unsure = self._put_back_unknown(write_id) \
                        if exc.code == "version_conflict" else None
                    if unsure is None:
                        raise
                    raise _Failed(exc.code, (
                        f"{exc.message}; the body may have been changed by write {unsure}, "
                        f"a revert of write {write_id} whose outcome is not known (it was to "
                        f"put back the blocks write {write_id} took out): read_body and look "
                        f"at the page; where those blocks stand, write {write_id} is undone "
                        "already"), exc.status, answered=exc.answered) from None
            journal.open("pending")
            if reverse != "update_page":
                # A page goes to the trash only as the write left it, fields and body;
                # one comes back from it as the write left its fields.
                trash = reverse == "trash_page"
                return self._flip(
                    journal, page_id, source, stored, live, profile=profile, level=LEVEL[reverse],
                    trash=trash, expected=row["version_after"], dry_run=dry_run,
                    body_since=(write_id, progress.get("body_version")) if trash else None,
                    reverts=(write_id, progress.get("properties") or {}),
                    then=(f"to trash it all the same, trash_page page_id={page_id} with "
                          "expected_version from query") if trash
                    else "to bring it back all the same, restore_page it")
            if stored["gone_at"] is not None:
                raise Refused("invalid_value", f"page {page_id} is in the trash: restore it first")
            record = _read_record(row["before_json"])
            if record is None:
                raise Refused(
                    "invalid_value",
                    f"write {write_id} keeps its values before in a form a revert does not "
                    "read (raw objects by property id): put them back by hand from `writes` "
                    f"with id={write_id}, which gives them whole, where the list of `writes` "
                    f"leaves out one of more than {WRITE_VALUE_CHARS_MAX} characters (null)",
                )
            before, icon = record
            if hosted(icon):
                raise Refused(
                    "invalid_value",
                    f"write {write_id} replaced an icon Notion hosts: Notion cannot bring it "
                    "back through its API; set it again by hand",
                )
            return self._carry_out(
                journal, page_id, source, stored, live, row["version_after"],
                lambda schema, live, icon_now: _planned_before(before, schema),
                profile=profile, level=LEVEL[reverse], icon=icon, dry_run=dry_run,
                refuse_lost=lambda lost: _refuse_uploaded_since(write_id, lost),
            )

    def _taken_up(self, write_id: int, by: int, page_id: str, made: list[str], version: str,
                  left: list[str], siblings: dict[str, list[str]] | None, *,
                  in_body: bool, whose: str = "append") -> tuple[list[str], str] | None:
        """Where revert `by` of write `write_id` left its body unread
        (`unknown`), the body as read now, if that revert can have left it: what
        of the write is still to carry back and its version. The revert of an
        append, by the versions its row keeps (`versions`); of a delete_blocks
        (`siblings`, where its blocks stood), by the body the delete left,
        `version`. A row with neither: None, the caller refuses as before. A body
        neither can have left is `version_conflict`; one Notion does not read,
        `Failed`; nothing is sent either way."""
        if in_body:
            row = self._conn.execute("SELECT after_json FROM writes WHERE id = ?",
                                     (by,)).fetchone()
            progress = json.loads(row["after_json"] or "{}")
            versions = progress.get("versions") if isinstance(progress, dict) else None
            if not versions:
                return None
            now = body_write.unappended_at(self._conn, self._client, page_id, versions)
            if now is not None:
                return left, now
            still = f"the first of these may be in the trash already; " \
                    f"{body_write.left_by_hand(whose, left)}"
        elif siblings is None:
            return None  # journaled before where its blocks stood was kept
        else:
            taken = body_write.undeleted_at(self._conn, self._client, page_id, made,
                                            siblings, version)
            if taken is not None:
                return taken
            still = ("the delete's blocks to carry back (the first may have landed already): "
                     + ", ".join(block_id for block_id in made if block_id in left))
        raise _Failed(
            "version_conflict",
            f"the body has changed since write {by}, a revert of write {write_id} whose "
            f"outcome is not known: read it again with read_body; nothing was written; {still}")

    @overload
    def _left_by_reverts(self, write_id: int, page_id: str, made: list[str], version: str,
                         by_hand: Callable[[list[str]], str], *, in_body: bool,
                         siblings: dict[str, list[str]] | None = None,
                         whose: str = "append") -> tuple[list[str], str, int]: ...

    @overload
    def _left_by_reverts(self, write_id: int, page_id: str, made: None, version: str,
                         by_hand: Callable[[list[str]], str], *, in_body: bool,
                         siblings: dict[str, list[str]] | None = None,
                         whose: str = "append",
                         began: int | None = None) -> tuple[list[str] | None, str, int]: ...

    def _left_by_reverts(self, write_id: int, page_id: str, made: list[str] | None,
                         version: str, by_hand: Callable[[list[str]], str], *,
                         in_body: bool,
                         siblings: dict[str, list[str]] | None = None,
                         whose: str = "append",
                         began: int | None = None) -> tuple[list[str] | None, str, int]:
        """What of write `write_id` (an append or a replace, `whose` blocks to
        trash, or a delete_blocks, its blocks to restore) is still to carry back,
        and the version of the body to find it at: those the last revert of it
        that may have moved the body left (`left`), at the version it left; with
        none, `made` at the version the write left. `made` None: a replace, whose
        blocks are told from the body, not from its row (`body_write.unreplace`).
        A revert may have moved the body when it trashed or restored blocks, read
        the body after them (a request whose answer was lost may have landed), or
        failed after one was sent; one that did none of these stopped before any,
        and is passed over. Its body after `unknown`, the body is read now and
        taken up from where that revert can have left it (`_taken_up`); else, or
        its body after not known otherwise, refused: the caller is told what to do
        by hand with the blocks left (`by_hand`). Last, how many of the first of the blocks to trash may be in the
        trash already (`_gone`).

        The last such revert of a replace may have stopped before the body before
        stood written back and read (`copied` false in its row:
        `body_write._copy_then_trash`): a part of that body stands at the end, or
        none. With the version of the body it left known, no blocks are left and
        that version is given: the body before is written whole anew after all
        that stands there, the part among it (`body_write.unreplace`). Its body
        after not known, no revert takes it up: refused, with the way by hand
        (`body_write.by_hand`) from the row that holds the body before, `began`.

        A revert left `pending`, or closed `unknown` as its daemon stopped
        (`close_stopped`), was under way when its daemon stopped (a write
        holds the daemon alone: none of this process is under way now). One
        whose row still says that no request of it went (`UNSENT`) moved
        nothing: it is closed `failed` with no read of the body, and passed
        over; the revert goes on from the one before it, and a body changed
        since is its `version_conflict`. A row that does not say so (one
        journaled before rows did, or one that sent a request) goes by the rest
        of this. With the
        body as the reverts before it left it, and each of their `left` in the
        body (`in_body`: the blocks of an append) or none (those of a delete),
        it moved nothing: it is closed `failed` and passed over. Else it may
        have moved the body: it is closed `unknown`, its body after not known,
        with what the reverts before it left, or, none of them having left blocks
        to trash (a replace), with `copied` false; so it is refused, now and after.
        But for one that left nothing to carry back, told by the body read being
        the one before the write (below, and `_close_stopped`): the blocks it had
        to trash not known (a replace, none left by a revert before), that is
        told with no block to look for.
        A read of the body Notion fails leaves it as it was, looked at again.

        One that had written the body before back kept that in its row before its
        first trash (`copied`, its own `left`, the version of that body), and these
        stay its own. The body at that version with each of those blocks in it, it
        trashed none: it is closed `failed`, and the next revert goes on from it.
        The body with none of those blocks in it, and the one before the write (at
        the `version_before` of the row the revert of the write begins from:
        `began`, else the write), it trashed them all: it is closed `failed` too,
        with none left at the version of the body read, and the next revert is
        done with nothing to trash, where the row keeps the body it read
        (`_close_stopped`). Else it is closed
        `unknown`, and that revert is refused with those blocks: it was stopped
        before or while it sent them to the trash. The call that closes it has
        read the body and names those of them still in it; one after reads no
        body, and names all of them, of which any number of the first may be in
        the trash (`_stopped_trashing`). The same holds, and is said, of a revert
        stopped before or while it trashed the blocks of an append, or those of a
        replace whose old blocks all stood, with the blocks the reverts before it
        had left. A revert that ended by itself, the body it
        left not known, is not said to have been stopped: its row tells what it
        left, and the refusal names that.

        One closed `unknown` with `copied` false and nothing else kept nothing of
        its own: it may have been writing the body before back, or, the blocks
        before the write all standing, only trashing those of the write
        (`body_write.unreplace`). The refusal says of it no more than that.
        Such a one is not closed so where the body read is the one before the
        write and its row keeps the body it read, at the version it went on
        from: nothing is left to carry back, whichever way the body came to be
        so, and the row does not tell which. It only trashed, and trashed all
        the write made; or it wrote the body before back whole with no block to
        trash after it (the write had left an empty body) and stopped before
        its row kept that; or the body was brought to the one before the write
        by hand since. It is closed `failed` with none left and no `copied`,
        and the next revert is done with nothing to write and nothing to trash
        (`_close_stopped`)."""
        # Of the reverts closed here as stopped among their trashes, the blocks
        # each had left that are in the body as just read; None, that body not read.
        in_the_body: dict[int, list[str] | None] = {}
        # The version of the body before the write: where its blocks are of the
        # body, a revert stopped that left none of them left that body.
        before = self._conn.execute(
            "SELECT version_before FROM writes WHERE id = ?",
            (write_id if began is None else began,)).fetchone()["version_before"] \
            if in_body else None
        for row in self._conn.execute(
            "SELECT id, after_json, version_after FROM writes WHERE op = 'revert' "
            f"AND reverts = ? AND (state = 'pending' OR (state = '{UNKNOWN}' AND reason = ?)) "
            "ORDER BY id", (write_id, _STOPPED)
        ).fetchall():
            own = json.loads(row["after_json"] or "{}")
            if isinstance(own, dict) and own.get(UNSENT):
                # It sent no request: it moved nothing, whatever the body reads now.
                stopped = _Journal(self._conn)
                stopped.id = row["id"]
                stopped.close("failed", reason="not_landed")
                continue
            if isinstance(own, dict) and own.get("copied"):
                moved, there = self._close_stopped(
                    row["id"], page_id, own["left"], row["version_after"], in_body=True,
                    unmoved=_STOPPED, before=before)
            else:
                earlier = self._last_revert(write_id, made is not None, below=row["id"])
                left = made if earlier is None or earlier[1].get("left") is None \
                    else earlier[1]["left"]
                moved, there = self._close_stopped(
                    row["id"], page_id, left,
                    version if earlier is None else earlier[0]["version_after"],
                    in_body=in_body, unmoved="not_landed", before=before,
                    kept_unmoved=None if left is None else {"left": left},
                    kept_moved={"copied": False} if left is None else {"left": left})
            if moved:
                in_the_body[row["id"]] = there
        last = self._last_revert(write_id, made is not None)
        if last is None:
            return made, version, 0
        left, after, by = last[1].get("left"), last[0]["version_after"], last[0]["id"]
        if last[1].get("copied") is False:
            if after not in (None, VERSION_UNKNOWN):
                assert made is None  # only the revert of a replace writes a body back
                return None, after, 0
            # A row that ended by itself says what it wrote; one closed for a daemon
            # stopped keeps nothing, and may have written none: it only trashed.
            how = ("stopped before it had the body before written back and read"
                   if "written" in last[1] else
                   "was stopped under way (its row keeps nothing of what it did: blocks "
                   "sent to the trash, or a part of the body before written back)")
            raise Refused(
                "invalid_value",
                f"write {write_id} was reverted in part by write {by}, which {how}, and "
                f"{_NOT_KNOWN}: "
                f"{body_write.by_hand(write_id if began is None else began)}",
            )
        if left is None:  # journaled before `left` was kept: all the append made
            assert made is not None
            left = made
        if after == VERSION_UNKNOWN:
            taken = self._taken_up(write_id, by, page_id, made or [], version, left, siblings,
                                   in_body=in_body, whose=whose)
            if taken is not None:
                return (*taken, self._gone(by, taken[1], left))
        if after is None or after == VERSION_UNKNOWN:
            # Closed for a daemon stopped, here or at a call before: the one `unknown`
            # left here. `_taken_up` has answered for a row with versions of its
            # own, and for that of a delete, whose body after is never without one.
            stopped_at = last[0]["state"] == UNKNOWN
            raise Refused(
                "invalid_value",
                f"write {write_id} was reverted in part by write {by}, "
                + (self._stopped_trashing(
                    left, in_the_body.get(by), by_hand,
                    "the blocks that stood before the body before, written back whole"
                    if last[1].get("copied") else f"the blocks of the {whose}")
                   if stopped_at else
                   f"and {_NOT_KNOWN}: {by_hand(left)}"),
            )
        return left, after, self._gone(by, after, left)

    def _close_stopped(self, row_id: int, page_id: str, blocks: list[str] | None,
                       version: str | None, *, in_body: bool, unmoved: str,
                       before: str | None,
                       kept_unmoved: dict[str, Any] | None = None,
                       kept_moved: dict[str, Any] | None = None,
                       ) -> tuple[bool, list[str] | None]:
        """The row of a revert under way when its daemon stopped, closed by the
        body as read now (`body_write.still_there`): at `version` with each of
        `blocks` in it (`in_body`) or none, the revert moved nothing, and the row
        is `failed`, its reason `unmoved`; else `unknown`, its body after not
        known. `kept_unmoved`, `kept_moved`: the `after_json` either leaves it
        (None: its own stays). Whether it may have moved the body, and those of
        `blocks` in the body now, where it was read.

        Between the two, a revert that had blocks of the body to trash and
        trashed them all. `before`: the version of the body before the write it
        reverts (None: its blocks are not of the body, those of a delete, and
        there is no such end). It is told by all of these: the body as read
        holds none of `blocks`; it is at `before`, the body before the write and
        no other, which no id of a block tells and the version does; and the row
        keeps the body before it (`before_json`: a revert stopped before its
        read kept none), read at `version`, the one it went on from. The body
        before is kept ahead of the look at its version (`body_write.read_before`),
        so a row may hold another: only one that had written the body before back
        (`copied`) read at a version of its own, before that. Then the row is
        `failed`, its reason that its daemon stopped, with no block left (`left`
        empty, beside what `kept_moved` or its own keeps) at the version read:
        the call sends nothing for it. The revert after it goes on from there,
        with nothing to trash, and it is that one that reverts the write; a
        revert of that one brings back the body the write left: the one this
        row keeps, or, where it went on from reverts before it, the one the
        first of those keeps (`_began`). With any of them not so, none of the
        blocks being in the body tells nothing of what else was done to it:
        `unknown`.

        `blocks` None: the blocks it had to trash are not known, those of a
        replace whose row and whose reverts before keep none (the blocks before
        the replace all standing, its revert only trashes what the replace
        wrote, and keeps nothing in its row before it ends:
        `body_write.unreplace`; or it was stopped while it wrote the body
        before back, its row not yet keeping that). The same end is told with
        no block to look for, by the rest: the body is at `before`, and the row
        keeps the body before it, read at `version`; so it is where that revert
        only trashed and trashed all, where it wrote the body before back whole
        and had no block to trash after it, and where the body was brought to
        the one before the write by hand. Its row is then left with no block and
        nothing else (`left` empty, and no `copied`, which `kept_moved` holds
        for a row closed `unknown`: one that failed with `copied` and no block
        moved is passed over, `_moved_by_reverts`, and the revert after would
        not go on from this one). A list, though empty (a revert before it had
        left none), is not that: it has no such end."""
        stopped = _Journal(self._conn)
        stopped.id = row_id
        still, there, now = body_write.still_there(
            self._conn, self._client, page_id, blocks or [], version, in_body=in_body)
        kept = kept_unmoved if still else kept_moved
        after = {} if kept is None else {"after_json": canonical_json(kept)}
        if still:
            stopped.close("failed", reason=unmoved, **after)
            return False, there
        all_gone = blocks is None or (bool(blocks) and there == [])
        if before is not None and all_gone and now == before:
            own = self._conn.execute(
                "SELECT after_json, before_json, version_before FROM writes WHERE id = ?",
                (row_id,)).fetchone()
            progress = json.loads(own["after_json"] or "{}")
            if not isinstance(progress, dict):
                progress = {}
            if own["before_json"] is not None and (
                    progress.get("copied") or own["version_before"] == version):
                keeps = {} if blocks is None else progress if kept is None else kept
                stopped.close("failed", reason=_STOPPED, version_after=now,
                              after_json=canonical_json({**keeps, "left": []}))
                return False, there
        stopped.close(UNKNOWN, reason="outcome_unknown", version_after=VERSION_UNKNOWN, **after)
        return True, there

    @staticmethod
    def _stopped_trashing(left: list[str], there: list[str] | None,
                          by_hand: Callable[[list[str]], str], what: str) -> str:
        """What the refusal says of a revert whose daemon stopped with blocks to
        send to the trash (`what` they are: those of an append or a replace, or
        those that stood before the body before a revert of a replace had written
        back): it ended before the first of its trashes or among them, of `left`,
        with no telling which of them landed (one stopped before the first is
        said so too where the body was edited since: the row does not tell an
        edit from a trash). `there`: those of `left` in the body, where this call has
        read it (`_left_by_reverts`); None: it has not, and of `left` any number
        of the first in a row, from none to all, may be in the trash already,
        where `delete_blocks` refuses them: how many, only a read of the body
        tells, and with all of them there the list that follows names nothing to
        trash, which is said.
        With `left` empty (the revert before it had left none) there is no block
        to say that of: only that none is to trash by hand.

        A revert that ended by itself is not said so: its row tells what it
        trashed, and only the body it left is not known."""
        said = f"which was stopped before or while it sent to the trash {what}: "
        if there is None:
            if not left:  # it went on from one that left none: no block to speak of
                return said + by_hand(left)
            return (f"{said}any number of the first of these in a row, from none to all "
                    "of them, may be in the trash already, and how many is not known "
                    "without a read of the body: read_body with_ids first, and trash only "
                    "those that stand in the body (delete_blocks refuses a block that is "
                    "not in the body), and with none of them in the body nothing is left to "
                    f"trash; {by_hand(left)}")
        if not there:
            return (f"{said}none of the blocks it had left to trash is in the body now, and "
                    "nothing of them is left to trash")
        return said + by_hand(there)

    def _gone(self, by: int, version: str, left: list[str]) -> int:
        """How many of the first of `left`, the blocks revert `by` left to trash,
        may be in the trash already with the body at `version`
        (`body_write._to_trash`): one where the answer to its last trash was lost
        and the body is as with that trash landed, the second of the `versions`
        its row keeps; none otherwise. Any of them for a row journaled before
        `left` was kept: `left` is all the append made, of which what it trashed
        is no longer in the body."""
        row = self._conn.execute("SELECT after_json FROM writes WHERE id = ?", (by,)).fetchone()
        progress = json.loads(row["after_json"] or "{}")
        if "left" not in progress:
            return len(left)
        versions = progress.get("versions") or []
        return int(len(versions) == 2 and version == versions[1])

    def _last_revert(self, write_id: int, unkept: bool, *,
                     below: int | None = None) -> tuple[sqlite3.Row, dict[str, Any]] | None:
        """The last revert of write `write_id` (below row `below`) that may have
        moved the body (`_moved_by_reverts`): its row, where the version it left
        is, and its `after_json`, where what it left (`left`) is; None with no
        such revert."""
        return next(self._moved_by_reverts(write_id, unkept, below), None)

    def _moved_by_reverts(self, write_id: int, unkept: bool, below: int | None = None,
                          ) -> Iterator[tuple[sqlite3.Row, dict[str, Any]]]:
        """The reverts of write `write_id` (below row `below`) that may have moved
        the body, the last first, each row with its `after_json`: those that go
        on from one another (`_left_by_reverts`).

        None from before the last revert of one of them (`reverted_by`): that put
        the body as the write left it, and the revert of the write starts from the
        row of the write again, what was done before it counting for nothing, by
        the revert reverted or by one after it that failed.

        A row that keeps no `left` counts where the write is an append or a delete
        (`unkept`), whose row was journaled before `left` was kept; it is passed
        over where it is a replace, whose revert then wrote the body before again
        in one call, another way that leaves nothing to take up. One that keeps
        `copied` was to write the body before back first: failed with nothing of it
        written and no block trashed, it moved nothing, and is passed over: so
        is one that sent no request (`UNSENT`), which has neither `left` nor a
        version after."""
        for row in self._conn.execute(
            "SELECT * FROM writes WHERE op = 'revert' AND reverts = ? AND id < ? "
            f"AND state IN ('done', 'failed', '{UNKNOWN}') AND id > ? ORDER BY id DESC",
            (write_id, below if below is not None else 2**63 - 1,
             self._since_reverted(write_id)),
        ):
            progress = json.loads(row["after_json"]) if row["after_json"] else {}
            if not isinstance(progress, dict) \
                    or not (unkept or "left" in progress or "copied" in progress):
                continue
            landed = _failed_once_sent(row)
            if row["version_after"] is None and not landed \
                    and not (progress.get("trashed") or progress.get("restored_ids")):
                continue
            if "copied" in progress and row["state"] == "failed" and not landed \
                    and not _moved_blocks(progress):
                continue
            yield row, progress

    def _since_reverted(self, write_id: int) -> int:
        """The row of the last revert of a revert of write `write_id` (0: none):
        that put the body back as the write left it, and no revert of the write
        before it counts for one after."""
        return int(self._conn.execute(
            "SELECT COALESCE(MAX(reverted_by), 0) FROM writes WHERE op = 'revert' "
            "AND reverts = ?", (write_id,)).fetchone()[0])

    def _began(self, row: sqlite3.Row) -> sqlite3.Row:
        """The row whose `before_json` and `version_before` are the body before
        what `row` did: its own, but for a revert that went on from others of the
        same write (`_moved_by_reverts`), where it is the first of those: each
        after it read a body the ones before had moved already."""
        first = row
        if row["op"] == "revert" and row["reverts"] is not None:
            for earlier, _progress in self._moved_by_reverts(
                    row["reverts"], self._made_by(row["reverts"]), row["id"]):
                first = earlier
        return first

    def _made_by(self, write_id: int) -> bool:
        """Whether the row of write `write_id` keeps the blocks it made by their
        ids (`made`): an append, or the revert that put back a row of them."""
        undone = self._conn.execute(
            "SELECT after_json FROM writes WHERE id = ?", (write_id,)).fetchone()
        kept = json.loads(undone["after_json"] or "{}") if undone is not None else {}
        return isinstance(kept, dict) and "made" in kept

    def _put_back_unknown(self, write_id: int) -> int | None:
        """The last revert of write `write_id` that puts back the blocks it took
        out (`_took_a_row`, journaled as an append: `made`) and whose outcome is
        not known (`unknown`), since the last revert of it that was itself
        reverted: it may have moved the body. None with no such revert."""
        for row in self._conn.execute(
            "SELECT id, after_json FROM writes WHERE op = 'revert' AND reverts = ? "
            f"AND state = '{UNKNOWN}' AND id > ? ORDER BY id DESC",
            (write_id, self._since_reverted(write_id)),
        ):
            progress = json.loads(row["after_json"] or "{}")
            if isinstance(progress, dict) and "made" in progress:
                return int(row["id"])
        return None

    def _took_a_row(self, row: sqlite3.Row, progress: dict[str, Any]) -> bool:
        """Whether `row` is the revert that took the last of the blocks the write
        it reverts made (kept by their ids, `made`) out of the body, and did only
        that: it trashed some, wrote none, and wrote no body back (`copied`). Its
        revert puts back those the reverts of the write took (`_began`), where
        they stood (`body_write.unreplace`). One that left blocks of the write
        standing is reverted as before: the write is not reverted yet, and its
        revert goes on by its blocks."""
        if row["op"] != "revert" or row["reverts"] is None or not progress.get("trashed") \
                or progress.get("written") or "copied" in progress:
            return False
        undone = self._conn.execute(
            "SELECT reverted_by FROM writes WHERE id = ?", (row["reverts"],)).fetchone()
        return undone is not None and undone["reverted_by"] == row["id"] \
            and self._made_by(row["reverts"])

    def _begun_anew(self, write_id: int) -> bool:
        """Whether a revert of write `write_id` was itself reverted by calls that
        moved the body: it is written anew since, by its markdown, and no block of
        it is the one the write made. A revert reverted with nothing written and
        no block sent to the trash (it had trashed none itself, and every block
        stood) left the blocks of the write as they were: not so.

        The calls are every revert below the one reverted, however far down: the
        revert of a revert that moved no block may itself write the body anew."""
        return any(
            _failed_once_sent(row)
            or _moved_blocks(json.loads(row["after_json"] or "{}"))
            for row in self._conn.execute(
                "WITH RECURSIVE undone(id) AS ("
                "SELECT id FROM writes WHERE op = 'revert' AND reverts = ? "
                "AND reverted_by IS NOT NULL "
                "UNION SELECT again.id FROM writes AS again "
                "JOIN undone ON again.op = 'revert' AND again.reverts = undone.id) "
                "SELECT again.reason, again.after_json FROM writes AS again "
                "JOIN undone ON again.op = 'revert' AND again.reverts = undone.id",
                (write_id,)))

    def _done_op(self, row: sqlite3.Row) -> str:
        """What a row did to its page: its own op, or for a revert the reverse of
        what the row it reverts did, by `reverts`; a row older than it, by
        `reverted_by`, which only a revert done left. A revert's row comes after
        the one it reverts, so the chain ends."""
        if row["op"] != "revert":
            return row["op"]
        if row["reverts"] is not None:
            undone = self._conn.execute(
                "SELECT * FROM writes WHERE id = ?", (row["reverts"],)).fetchone()
        else:
            undone = self._conn.execute(
                "SELECT * FROM writes WHERE reverted_by = ?", (row["id"],)).fetchone()
        return "" if undone is None else REVERSE.get(self._done_op(undone), "")

    def _carry_out(
        self,
        journal: _Journal,
        page_id: str,
        source: Source,
        stored: sqlite3.Row,
        page: dict,
        expected: str,
        planner: Callable[[dict, dict, Any], list[Planned]],
        *,
        profile: Profile,
        level: str,
        icon: Any,
        dry_run: bool,
        refuse_lost: Callable[[list[str]], None] | None,
    ) -> dict:
        """GET, the version, the planned values, PATCH and the write-through of a
        change of properties; `planner(schema, live, icon_now)` makes the values
        from the page's properties and icon as read now. `icon` is
        the page's icon object to write (None clears it), or `_KEEP`. `page`: the
        page as `_allow_held` read it. `refuse_lost`: called at each look with what
        the icon written would lose (`_icon_lost`), it refuses if that is anything;
        None lets it be lost."""
        schema = json.loads(stored["schema_json"] or "{}")
        stored_props = json.loads(stored["props_json"])
        live = by_id(page["properties"])
        read = self._read_whole(page)
        names = {p["id"]: n for n, p in (schema.get("properties") or {}).items()}

        def conflict(now: _Read) -> str:
            """The words of a version_conflict, for the page as read `now`."""
            return _conflict(_changed(now, stored_props, _held_cut(stored), names),
                             unread=_held_unread(stored, names))

        beside = _Beside(stored_props, _held_cut(stored),
                         stored_version(stored_props, stored["incomplete_json"],
                                        stored["version"]))
        _at_version(page, read, expected, lambda: conflict(read), Refused, beside)
        version = expected

        planned = planner(schema, live, page.get("icon"))
        if refuse_lost is not None:
            refuse_lost(_icon_lost(icon, page.get("icon")))
        whole = _check_cut(page, planned, read)
        body: dict[str, Any] = {}
        if planned:
            body["properties"] = {p.pid: {p.kind: p.api} for p in planned}
        if icon is not _KEEP:
            body["icon"] = icon
        if not body:
            raise Refused("invalid_value", "nothing to write")
        # A list of 25 or more goes in whole, as read before the write: a revert
        # puts back every member, not the 25 the page shows.
        before = strip_volatile({p.pid: whole.get(p.pid, live.get(p.pid)) for p in planned})
        diff = {p.name: [_flat(before[p.pid]), p.flat] for p in planned}

        # What the page held goes into the row before anything is sent: a write
        # that lands and a process that dies after it can still be undone.
        journal.update(
            before_json=canonical_json(_record(
                before, strip_file(page.get("icon")) if "icon" in body else _KEEP)),
            version_before=version,
        )
        if dry_run:
            notion_request = {"method": "PATCH", "path": f"/v1/pages/{page_id}", "body": body}
            return journal.dry_run(version=version, notion_request=notion_request, diff=diff,
                                   **_made_key(_to_make(planned)))

        icon_before = strip_file(page.get("icon"))

        def holds(seen: dict) -> tuple[bool, bool]:
            """Whether the page holds all that was sent, and whether it holds all that
            was there before. A list of 25 or more is judged whole, never by its cut in
            the page, and read only where the rest does not tell that it is neither."""
            properties = strip_volatile(by_id(seen["properties"]))
            cut = _cut(properties, planned)
            short = [p for p in planned if p.pid not in cut]
            sent = _icon_landed(seen, body) and all(
                landed(p, properties.get(p.pid)) for p in short)
            as_before = ("icon" not in body or strip_file(seen.get("icon")) == icon_before) \
                and all(_unchanged(before[p.pid], properties.get(p.pid)) for p in short)
            if cut and (sent or as_before):
                whole, unread, over = self._lists(seen, planned)
                if unread:
                    raise _Failed("notion_error", _unread(unread))
                # One longer than Trove reads is neither: no such list is written,
                # nor written over.
                lists = [p for p in planned if p.pid in cut]
                sent = sent and not over and all(landed(p, whole[p.pid]) for p in lists)
                as_before = as_before and not over and all(
                    _unchanged(before[p.pid], whole[p.pid]) for p in lists)
            return sent, as_before

        def still(seen: dict | None, lost: bool) -> None:
            """Before the PATCH goes again: the version and the place of the page,
            the lists of 25 or more the version does not cover, and the icon where
            one Notion hosts is not to be lost. `seen`: the page as just read, if it
            was. The version does not cover the icon either: the one the page holds
            now is what is before the write, unless it is the one sent, which a
            request whose answer was `lost` may have left. After such a request
            another icon stops the write: it may have been put over the one sent."""
            nonlocal icon_before
            seen, read = self._still_at(profile, level, page_id, source, expected, seen,
                                        conflict, beside)
            if refuse_lost is not None:
                refuse_lost(_icon_lost(icon, seen.get("icon")))
            _check_cut(seen, planned, read)
            if not _icon_landed(seen, body):
                now = strip_file(seen.get("icon"))
                if lost and now != icon_before:
                    raise _Failed("version_conflict", _conflict(["icon"]))
                icon_before = now
                journal.update(before_json=canonical_json(_record(before, now)))

        patched = self._send(page_id, body, holds, expected, still=still, conflict=conflict)
        with journal.failed_once_sent():
            return self._after_patch(
                journal, page_id, source, schema, stored, names, planned, diff, patched,
                "icon" in body,
            )

    def _after_patch(
        self,
        journal: _Journal,
        page_id: str,
        source: Source,
        schema: dict,
        stored: sqlite3.Row,
        names: Mapping[str, str],
        planned: list[Planned],
        diff: dict,
        patched: dict,
        icon_written: bool,
    ) -> dict:
        """Read the page back, write it through, close the row, answer."""
        fresh, fetched_at = self._read_after(page_id)
        result = fresh if fresh is not None else patched
        after_live = strip_volatile(by_id(result["properties"]))
        schema = self._learn(source, schema, planned, result)
        written = None if fresh is None else self._write_through(
            source, schema, fresh, fetched_at, stored)
        diff = {p.name: [diff[p.name][0], _flat(after_live.get(p.pid))] for p in planned}
        version = self._version_written(result, written)
        shown, version_after = _shown(page_id, result, names, version)
        answer = {
            "ok": True,
            "write_id": journal.id,
            "page": shown,
            "version": version_after,
            "diff": diff,
            "db_fresh": written is not None,
            **_made_key(_to_make(planned)),
        }
        # Last: a row is done only once its answer is made.
        journal.end(
            "done",
            after_json=canonical_json(_record(
                {p.pid: after_live.get(p.pid) for p in planned},
                strip_file(result.get("icon")) if icon_written else _KEEP,
                _to_make(planned),
            )),
            version_after=version_after,
        )
        return answer

    def _plan(
        self, properties: Mapping[str, Any], schema: dict, live: dict,
        request: Mapping[str, Any], icon_now: Any = None, *,
        option_fields: Collection[str] = frozenset(),
    ) -> list[Planned]:
        """The values of a write; `icon_now` is the page's icon as read now, which
        an icon in `request` replaces. In `option_fields`, the names of the
        properties where the profile may make an option (`create_options`)."""
        planned: list[Planned] = []
        seen: dict[str, str] = {}
        # The files Notion hosts that the write replaces: a link cannot put them back.
        replaced: list[str] = []
        for key, value in properties.items():
            prop = resolve(schema, key)
            if prop["id"] in seen:
                raise Refused(
                    "invalid_value",
                    f"{prop['name']} is given twice (as {seen[prop['id']]!r} and {key!r})",
                )
            seen[prop["id"]] = key
            one = plan(prop, value, create=prop["name"] in option_fields)
            current = live.get(one.pid)
            if one.kind == "files":
                lost = hosted_names(current)
                if lost:
                    replaced.append(f"{one.name}: {', '.join(repr(n) for n in lost)}")
            if (
                one.kind in ("title", "rich_text")
                and isinstance(current, dict)
                and not plain(current)
                and not request.get("allow_flatten")
            ):
                raise Refused(
                    "invalid_value",
                    f"{one.name} holds formatting, links or mentions that a string would "
                    "wipe; pass allow_flatten: true to write it as plain text",
                )
            planned.append(one)
        icon = request.get("icon")
        replaced += _icon_lost(_KEEP if icon is None else icon, icon_now)
        destructive = request.get("op") == "update_page_destructive"
        if not destructive:
            _refuse_lost(replaced)
        if destructive and not replaced:
            raise Refused(
                "invalid_value",
                "the write loses nothing: it is a write of update_page, not of "
                "update_page_destructive",
            )
        return planned

    def _lists(
        self, page: dict, planned: list[Planned]
    ) -> tuple[dict[str, Any], list[str], set[str]]:
        """The relation and people lists of `planned` that come cut in the page, read
        whole, by property id; the names of those that could not be read; the ids of
        those longer than Trove reads."""
        cut = _cut(by_id(page["properties"]), planned)
        whole, incomplete = self._read_whole(page)
        over = _over(incomplete)
        unread = _not_read(((p.pid, p.name) for p in planned if p.pid in cut), incomplete)
        return {pid: whole[pid] for pid in cut}, unread, over & cut

    def _read_whole(self, page: dict) -> _Read:
        """The page's properties by id, each relation and people list of 25 or more
        read whole (`relations.complete`), and those that could not be, by id."""
        try:
            whole, incomplete = relations.complete(
                self._client, page, self._settings.sync.relation_page_limit
            )
        except Stopped as exc:
            raise _failure(exc) from None
        return whole, incomplete or {}

    def _version(self, page: dict) -> str:
        """The version of the page as read now, its lists whole: the one `query`
        shows and a write checks (`stored_version`)."""
        return _version_of(self._read_whole(page))

    def _version_written(self, page: dict, written: tuple[str, dict] | None) -> str:
        """`_version` of a page just written through, as `passes.write_through`
        took it from what it wrote, `written`, a list cut by a reading that failed
        too: it is the one `query` shows for the row (`stored_version`), and a
        later reading could take in an edit the answer does not show. Read anew
        (`_version`) only when the page was not written."""
        if written is not None:
            return written[0]
        return self._version(page)

    # -- Notion --------------------------------------------------------------

    def _get(self, page_id: str) -> dict:
        page: dict = _read(self._client.get_page, page_id)
        return self._as_row(page)

    def _as_row(self, page: dict) -> dict:
        """The page as read, a row of a database named by the data source Trove
        syncs of it. Notion names the parent of a row of a wiki database by the
        database (`database_id`), of any other by its data source: such a page is
        a row of that collection, not a page outside databases. Unchanged when the
        database cannot be read, has more than one data source (the row may be in
        one Trove does not sync), or Trove does not sync its one: its place is then
        not told."""
        parent = _parent_of(page)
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

    def _still_at(
        self,
        profile: Profile,
        level: str,
        page_id: str,
        source: Source,
        expected: str | None,
        seen: dict | None,
        conflict: Callable[[_Read], str],
        beside: _Beside | None = None,
    ) -> tuple[dict, _Read]:
        """The page, where Trove holds it and at `expected` (None: at any version),
        before its PATCH goes again: its place (`_at_place`), then the version, else
        `version_conflict`, in the words `conflict` has for the page as read now,
        its lists whole. `seen`: the page as just read, if it was. A look that cannot be taken
        fails as that (`notion_error`, `sync_down`), not as an edit."""
        seen = self._at_place(profile, level, page_id, source, seen)
        read = self._read_whole(seen)
        if expected is not None:
            _at_version(seen, read, expected, lambda: conflict(read), _Failed, beside)
        return seen, read

    def _send(
        self,
        page_id: str,
        body: dict,
        holds: Callable[[dict], tuple[bool, bool]],
        expected: str | None,
        *,
        still: Callable[[dict | None, bool], None],
        conflict: Callable[[_Read], str],
    ) -> dict:
        """PATCH, and after an answer that leaves it open, look before going again:
        `holds` says whether a page read since has all that was sent, and whether it
        has all that was there before. With the first the write is done; with the second
        the PATCH goes once more, to a page still at `expected` (or with no version
        asked); with neither the outcome is unknown (`whether_landed`).
        `holds` may read more of the page, and raise as `still` does.
        `still` is called before the PATCH goes again, after a 429 too (in place of
        the look of `_held`), and before it goes the first time once the client paused
        since the page was read (`look_if_paused`), and raises to stop it; it is given
        the page where it was just read, and whether an answer was lost. What stops it
        is `failed`, not `refused`. A page not at `expected` after a lost answer
        is a version_conflict in the words `conflict` has for it, as read then.
        Once an answer was lost, a look that fails
        or is stopped leaves the outcome unknown (`look_failed`), and after a send again
        that ends otherwise than answered the page is read once more, by the same rule
        (`landed_after`)."""
        lost: str | None = None

        def there(page: dict) -> bool:
            """Whether the write, its answer lost, is in the page read since."""
            if not whether_landed(*holds(page), f"the answer to the write was lost ({lost})",
                                  "the page"):
                return False
            log.info("%s: the write landed though its answer was lost (%s)", page_id, lost)
            return True

        def after(stop: _Failed) -> dict:
            def look(_lost: str) -> dict | None:
                page = self._get(page_id)
                return page if there(page) else None

            return landed_after(stop, lost, look)

        @contextmanager
        def looking() -> Iterator[None]:
            try:
                with once_sent():
                    yield
            except _Failed as exc:
                raise look_failed(exc, lost) from None

        def look_again(seen: dict | None = None) -> None:
            with looking():
                still(seen, lost is not None)

        since = self._client.looked_at()
        for attempt in (1, 2):
            try:
                with before_repeat(self._client, look_again, since=since):
                    return self._client.patch_page(page_id, body)
            except WriteUncertain as exc:
                lost = exc.reason
            except Stopped as exc:
                # Before the look, or before any PATCH.
                raise look_failed(_failure(exc), lost) from None
            except (NotionHTTPError, RateLimited, NotionUnavailable) as exc:
                return after(_failure(exc))  # NotionUnavailable: each look waited itself
            except _Failed as exc:  # the look before it was sent, or sent again
                return after(exc)
            since = self._client.pauses()
            with looking():
                page = self._get(page_id)
                landed_there = there(page)
                read = None if landed_there or expected is None else self._read_whole(page)
                moved = read is not None and expected is not None and _moved(
                    page, read, expected)
            if landed_there:
                return page
            if moved and read is not None:
                raise _Failed("version_conflict",
                              f"the answer to the write was lost ({lost}) and {conflict(read)}")
            if attempt == 2:
                raise _Failed(
                    "notion_error",
                    f"{lost}, twice; the page is as it was, the write did not land",
                )
            try:
                look_again(page)
            except _Failed as exc:
                return after(exc)
            log.info("%s: the write did not land (%s); once more", page_id, lost)
        raise AssertionError("unreachable")

    def _read_after(self, page_id: str) -> tuple[dict | None, str | None]:
        try:
            page = self._client.get_page(page_id)
        except (NotionHTTPError, NotionUnavailable, RateLimited, Stopped) as exc:
            log.warning("%s: written, but not read back: %s", page_id, exc)
            return None, None
        return page, self._client.received_at()

    def _write_through(
        self,
        source: Source,
        schema: dict,
        page: dict,
        fetched_at: str | None,
        stored: sqlite3.Row | None,
    ) -> tuple[str, dict] | None:
        """The fresh page into the database (`passes.write_through`)."""
        return passes.write_through(
            self._conn, self._client, self._settings, source, schema, page, fetched_at, stored
        )

    def _learn(self, source: Source, schema: dict, planned: list[Planned], page: dict) -> dict:
        """The options the write made, from `page` as Notion answered with it,
        added to the schema Trove holds now — read again in the transaction that
        keeps it, for the sync may have read the schema anew while the write was
        under way — and that schema; `schema` when it made none."""
        if not any(p.created for p in planned):
            return schema
        properties = by_id(page.get("properties") or {})
        learnt: list[dict] = []

        def add(held: dict | None) -> dict | None:
            made = _with_made(held, planned, properties)
            if made is not None:
                learnt.append(made)
            return made

        write.change_schema(self._conn, source, add, db.utc_now())
        return learnt[0] if learnt else schema


# A formula is not carried: seen live. A unique id and a verification:
# ASSUMPTION, not seen live (Notion's documentation of the move says so).
_NOT_CARRIED = frozenset({"formula", "unique_id", "verification"})


def _move_effects(
    page: dict, left: dict, entered: dict, *, add: bool
) -> tuple[list[dict], list[dict]]:
    """What a move into a collection does to it and to the page's values: the
    properties it adds to the schema, and the values it loses — of the page as
    read, its properties with a value alone, for Notion adds a property only
    for a value the page has.

    Added, with `add` (missing_properties "add", Notion's default): a property
    the collection has no property of the name of, with the options the page's
    collection gives it, chosen or not; one whose name it has with another type
    as well, `as_new_property`, for Notion adds it under a new name and leaves the
    property there empty. A rollup is listed: whether Notion adds one is not
    known, and a list that says too much warns where one that says too little
    does not.

    Lost, `reason`: "not_carried", a formula (unless the collection has a formula
    of the name: it computes its own), a unique id, a verification;
    "relation_unpaired", a relation but into a one-way relation of the name that
    points where it points, from a one-way one; "option_missing", with `options`,
    the chosen options a property of the name and type has not, for Notion does
    not add them to it; "option_replaced", of a status, with `options` and
    `becomes`, the option the page takes instead: the status's default option
    (seen live), None where the schema names none (ASSUMPTION, not seen live:
    what Notion gives then); "omitted", without `add`,
    what the collection has no
    property of the name and type of. The title is always kept."""
    have = entered.get("properties") or {}
    known = left.get("properties") or {}
    added: list[dict] = []
    lost: list[dict] = []
    for name, prop in (page.get("properties") or {}).items():
        kind = prop.get("type")
        if kind == "title" or not _has_value(prop):
            continue
        there: dict = have.get(name) or {}
        same = there.get("type") == kind
        if kind in _NOT_CARRIED:
            if not (kind == "formula" and same):
                lost.append({"name": name, "reason": "not_carried"})
        elif kind == "relation":
            if not (same and _one_way_pair(known.get(name), there)):
                lost.append({"name": name, "reason": "relation_unpaired"})
        elif same:
            missing = _options_missing(prop, there)
            if missing and kind == "status":
                lost.append({"name": name, "reason": "option_replaced", "options": missing,
                             "becomes": _default_option(there)})
            elif missing:
                lost.append({"name": name, "reason": "option_missing", "options": missing})
        elif not add:
            lost.append({"name": name, "reason": "omitted"})
        else:
            entry: dict[str, Any] = {"name": name, "type": kind}
            # Every option of the collection it leaves, under a new name as well:
            # seen live.
            options = ((known.get(name) or {}).get(kind) or {}).get("options")
            if kind in OPTION_KINDS and options:
                entry["options"] = [o["name"] for o in options]
            if there:
                entry["as_new_property"] = True
            added.append(entry)
    return added, lost


def _has_value(prop: dict) -> bool:
    """Whether a page property as Notion reads it holds a value: of a formula
    or a rollup, its result. A checkbox always does, unchecked too: seen live,
    Notion adds an unchecked one."""
    kind = prop.get("type")
    value = prop.get(kind) if isinstance(kind, str) else None
    if kind in ("formula", "rollup") and isinstance(value, dict):
        inner = value.get("type")
        value = value.get(inner) if isinstance(inner, str) else None
    return value not in (None, [], "", {})


def _one_way_pair(left: dict | None, entered: dict | None) -> bool:
    """Two relation properties, both one-way, that point to one collection."""
    a, b = ((p or {}).get("relation") for p in (left, entered))
    if not (isinstance(a, dict) and isinstance(b, dict)) \
            or writes_admin.two_way(a) or writes_admin.two_way(b):
        return False
    return bare(str(a.get("data_source_id"))) == bare(str(b.get("data_source_id")))


def _default_option(there: dict) -> str | None:
    """The name of the option a status gives a page that has none of its own:
    its `default_option`; None where the schema read names none."""
    default = (there.get("status") or {}).get("default_option")
    return default if isinstance(default, str) else None


def _options_missing(prop: dict, there: dict) -> list[str]:
    """The options chosen on the page that the collection's property has not."""
    kind = prop["type"]
    if kind not in OPTION_KINDS:
        return []
    value = prop.get(kind)
    chosen = value if isinstance(value, list) else [value]
    offered = {o.get("name") for o in ((there.get(kind) or {}).get("options") or [])}
    return [c["name"] for c in chosen if isinstance(c, dict) and c.get("name") not in offered]


def _parent_of(page: dict) -> dict:
    """The Notion parent of the page as read; {} when it names none."""
    parent = page.get("parent")
    return parent if isinstance(parent, dict) else {}


def _same_parent(a: dict, b: dict) -> bool:
    """Two Notion parents of one place: the same type and id, any spelling."""
    kind = a.get("type")
    if kind != b.get("type"):
        return False
    if kind == "workspace":
        return True
    x, y = a.get(kind), b.get(kind)
    return isinstance(x, str) and isinstance(y, str) and hyphenated(x) == hyphenated(y)


def _place_text(place: dict) -> str:
    if "collection" in place:
        return f"in collection {place['collection']!r}"
    if place.get("workspace") is True:
        return "at the top of the workspace"
    kind, value = next(iter(place.items()))
    return f"under {kind} {value}"


def _changed(read: _Read, held: Mapping[str, Any], held_cut: Mapping[str, Any] | None,
             names: Mapping[str, str]) -> list[str]:
    """The properties whose writable value differs between the page as `read` now,
    its lists whole, and `held`: what the caller did not see. `held_cut`: the
    lists of `held` that could not be read whole, as `page_version` takes them;
    None for `held` as a page object gives it, its lists of 25 or more cut. A list
    not whole on either side cannot be told apart and is left out, unless it is
    longer than Trove reads on one side alone."""
    live, cut_now = read
    over = _over(cut_now) ^ _over(held_cut or {})
    changed = []
    for pid in set(live) | set(held):
        now, was = live.get(pid) or {}, held.get(pid) or {}
        if (now.get("type") or was.get("type")) in READ_ONLY_TYPES:
            continue
        both = (normalize_whole(pid, now, cut_now), normalize_whole(pid, was, held_cut))
        # Longer than Trove reads on one side alone: not the same list.
        if pid in over or (CAPPED not in both and both[0] != both[1]):
            changed.append(names.get(pid, pid))
    return sorted(changed)


def _held_cut(stored: sqlite3.Row) -> dict[str, Any]:
    """The lists of a stored page that the sync could not read whole."""
    return json.loads(stored["incomplete_json"]) if stored["incomplete_json"] else {}


def _held_unread(stored: sqlite3.Row, names: Mapping[str, str]) -> list[str]:
    """The names of the lists a stored page holds cut by a reading that failed:
    not one longer than Trove reads (`_not_read`)."""
    cut = _held_cut(stored)
    return _not_read(((pid, names.get(pid, pid)) for pid in cut), cut)


def _shown(page_id: str, page: dict, names: Mapping[str, str], version: str) -> tuple[dict, str]:
    """A page object as `query` shows it, and its `version` (`WriteService._version`):
    the answer of a write."""
    props = strip_volatile(by_id(page["properties"]))
    meta = PageMeta(
        id=page_id, url=page_url(page_id), created_time=page.get("created_time", ""),
        last_edited_time=page.get("last_edited_time", ""), in_trash=flagged_gone(page),
        version=version,
    )
    return flatten_page(_readable(props), meta, dict(names)), version


def _readable(props: dict) -> dict:
    """The properties the flattener has a rule for; a type it lacks is left out of
    the answer, as `query` leaves it out."""
    readable = {}
    for pid, prop in props.items():
        try:
            flatten_value(prop)
        except UnknownType:
            continue
        readable[pid] = prop
    return readable


# A page's properties by id with its lists of 25 or more read whole, and the ids of
# those that could not be, with why (`relations.complete`): `WriteService._read_whole`.
_Read = tuple[dict[str, Any], dict[str, dict[str, int]]]


def _version_of(read: _Read) -> str:
    whole, incomplete = read
    return page_version(strip_volatile(whole), incomplete)


def _over(incomplete: Mapping[str, Mapping[str, int]]) -> set[str]:
    """The ids of the lists longer than Trove reads."""
    return {pid for pid, why in incomplete.items() if "limit" in why}


@dataclass(frozen=True)
class _Beside:
    """The page as Trove holds it, for a write that checks it against the version a
    caller read there: `props` and `cut` of its row, `version` the one `query` shows
    for it."""

    props: Mapping[str, Any]
    cut: Mapping[str, Any]
    version: str

    def moved(self, read: _Read, expected: str) -> bool | None:
        """Whether the page `read` now, with lists that could not be read whole,
        is at another version than `expected` beside them; None where the caller
        read another version than the row's, which cannot be told. Each such list
        is taken as cut on both sides; a write that sends one is refused by
        `_check_cut`, which needs it whole."""
        unread = set(read[1]) - _over(read[1])
        if self.version != expected:
            return None
        held = page_version(self.props, {**self.cut, **{pid: read[1][pid] for pid in unread}})
        return held != _version_of(read)


def _moved(page: dict, read: _Read, expected: str, beside: _Beside | None = None) -> bool:
    """Whether `page`, `read` whole, is at another version than `expected`: every
    check of a page against a version a caller or a row holds. Not at it with a
    list that could not be read whole (but for one longer than Trove reads, which
    is CAPPED on both sides) tells no edit: failed `notion_error`, unless the write
    leaves every such list as it is and `beside` tells the rest (`_Beside.moved`)."""
    if _version_of(read) == expected:
        return False
    unread = _not_read(((prop.get("id"), name) for name, prop in page["properties"].items()),
                       read[1])
    if unread:
        told = None if beside is None else beside.moved(read, expected)
        if told is None:
            raise _Failed("notion_error", _unread(unread))
        return told
    return True


def _not_read(fields: Iterable[tuple[str | None, str]],
              incomplete: Mapping[str, Mapping[str, int]]) -> list[str]:
    """The names of `fields` (id, name) that could not be read whole, by
    `incomplete`: not one longer than Trove reads (`_over`), which is no failure."""
    over = _over(incomplete)
    return [name for pid, name in fields if pid in incomplete and pid not in over]


def _at_version(page: dict, read: _Read, expected: str, conflict: Callable[[], str],
                error: Callable[[str, str], Exception], beside: _Beside | None = None) -> None:
    """Raise `error` `version_conflict` (in the words of `conflict`) when `page`,
    `read` whole, is not at `expected` (`_moved`)."""
    if _moved(page, read, expected, beside):
        raise error("version_conflict", conflict())


def _check_cut(page: dict, planned: list[Planned], read: _Read) -> dict[str, Any]:
    """The values of `planned` that may come cut in the page (`_cut`), as the page
    at its version read them whole (`read`), by property id. The one check that a
    write sends no value it could not read whole, whatever `_Beside` let by. One longer than
    Trove reads is not covered by the version, which is CAPPED for it on both
    sides: `version_conflict`; one that could not be read is no edit:
    `notion_error`."""
    cut_now = _cut(by_id(page["properties"]), planned)
    if not cut_now:
        return {}
    whole, incomplete = read
    over = _over(incomplete)
    moved = [p for p in planned if p.pid in cut_now and p.pid in over]
    if moved:
        what = sorted({"a text of 25 mentions or more" if p.kind in ("title", "rich_text")
                       else "a list of 25 or more" for p in moved})
        raise Refused(
            "version_conflict",
            _conflict(sorted(p.name for p in moved))
            + f" ({' or '.join(what)}, longer than Trove reads)",
        )
    unread = _not_read(((p.pid, p.name) for p in planned if p.pid in cut_now), incomplete)
    if unread:
        raise _Failed("notion_error", _unread(unread))
    return {pid: whole[pid] for pid in cut_now}


def _cut(properties: Mapping[str, Any], planned: list[Planned]) -> set[str]:
    """The ids of the values of a write that may come cut in the page (`properties`
    by id), by the rule the sync reads them whole by (`capped`): a relation or
    people list of 25 or more, a title or text with 25 page or user mentions."""
    return {p.pid for p in planned if capped(properties.get(p.pid) or {})}


def _flat(prop: Any) -> Any:
    return flatten_value(prop) if isinstance(prop, dict) else None


def _icon_lost(icon: Any, icon_now: Any) -> list[str]:
    """What writing `icon` (None clears it, `_KEEP` leaves it) over `icon_now`
    loses: an icon Notion hosts, which no link puts back."""
    return ["the icon"] if icon is not _KEEP and hosted(icon_now) else []


def _refuse_lost(replaced: list[str]) -> None:
    """Refused if the write replaces files Notion hosts, named in `replaced`."""
    if replaced:
        raise Refused(
            "invalid_value",
            f"the write replaces files Notion hosts ({'; '.join(replaced)}), which no "
            "link puts back: they are lost, with no revert. It is a write of "
            "update_page_destructive, which a person confirms",
        )


def _refuse_uploaded_since(write_id: int, lost: list[str]) -> None:
    """`version_conflict` if the revert of write `write_id` loses the icon
    (`_icon_lost`): no write leaves one Notion hosts, so it was put there after."""
    if lost:
        raise Refused(
            "version_conflict",
            f"the icon was changed after write {write_id}: Notion hosts the one there "
            "now, which no link puts back, so the revert does not replace it; undo the "
            "write by hand",
        )


def _unread(names: list[str]) -> str:
    return ("a list of 25 or more, or a text of 25 mentions or more, could not be read "
            "whole: " + ", ".join(sorted(names)))


def _unchanged(before: Any, now: Any) -> bool:
    """Whether a property as read now holds what it held `before` a write, by what a
    person edits. A list of 25 or more, read whole on both sides, by its members: the
    version has no more than a mark for it."""
    if not isinstance(before, Mapping) or not isinstance(now, Mapping):
        return before is None and now is None
    if before.get("type") != now.get("type"):
        return False
    if now.get("type") in ("relation", "people"):
        was, held = (sorted(bare(i) for i in flatten_value(prop)) for prop in (before, now))
        return bool(was == held)
    return bool(normalize_writable(before) == normalize_writable(now))


def _icon_as(page: dict, icon: Any) -> bool:
    """Whether the page's icon is `icon`, as asked: the one rule of an icon, a file's
    signed link left out (`strip_file`), an emoji with its variation selector or
    without."""
    return _one_emoji(strip_file(page.get("icon"))) == _one_emoji(strip_file(icon))


def _one_emoji(icon: Any) -> Any:
    if not isinstance(icon, dict) or icon.get("type") != "emoji":
        return icon
    emoji = unicodedata.normalize("NFC", icon.get("emoji") or "").replace("\ufe0f", "")
    return {**icon, "emoji": emoji}


def _found_as(planned: Planned, prop: dict | None) -> bool:
    """`landed` for a page found after a lost answer: a text is compared composed
    (NFC) and without the blanks at its ends."""
    if planned.kind not in ("title", "rich_text") or not prop:
        return landed(planned, prop)
    return landed(
        replace(planned, api=_compared_runs(planned.api)),
        {**prop, planned.kind: _compared_runs(prop.get(planned.kind) or [])},
    )


def _compared_runs(rich: list[dict]) -> list[dict]:
    """A rich text with each text composed, and no blanks at the ends of the whole."""
    out = []
    for item in rich:
        if (item.get("type") or "text") == "text":
            content = (item.get("text") or {}).get("content", item.get("plain_text", ""))
            item = {**item, "text": {**(item.get("text") or {}),
                                     "content": unicodedata.normalize("NFC", content)}}
            item.pop("plain_text", None)
        out.append(item)
    for index, strip in ((0, str.lstrip), (-1, str.rstrip)):
        if out and (out[index].get("type") or "text") == "text":
            text = out[index]["text"]
            out[index] = {**out[index], "text": {**text, "content": strip(text["content"])}}
    return out


def _icon_landed(page: dict, body: dict) -> bool:
    return "icon" not in body or _icon_as(page, body["icon"])


def _conflict(changed: list[str], then: str = _READ_AGAIN, unread: Iterable[str] = ()) -> str:
    """The words of a version_conflict: what changed, if seen, and the way out
    (`then`). With nothing seen changed, the lists the row holds cut by a reading
    that failed (`_held_unread`) are named: no reading of the page tells whether
    they changed, and the version `query` shows stays apart from the page's until
    a pass of the sync reads them whole."""
    if not changed:
        if cut := sorted(unread):
            return (f"the page is not at expected_version: {', '.join(cut)} held cut, "
                    "a list of 25 or more the sync could not read whole; wait for a pass "
                    f"of the sync to read it whole, then {then}")
        return f"the page is not at expected_version: {then}"
    return "the page changed after it was read: " + ", ".join(changed) + f"; {then}"


def _planned_before(before: Mapping[str, Any], schema: dict) -> list[Planned]:
    """The values a revert writes: the raw objects a row holds from before its
    write, each in its type's write form."""
    names = {p.get("id"): n for n, p in (schema.get("properties") or {}).items()}
    planned = []
    for pid, raw in before.items():
        if not isinstance(raw, dict) or not isinstance(raw.get("type"), str):
            raise Refused("invalid_value", f"the journal holds no value of {pid} to put back")
        planned.append(restore(pid, names.get(pid, pid), raw))
    return planned


def _record(
    properties: Mapping[str, Any], icon: Any = _KEEP,
    options_created: Mapping[str, list[str]] | None = None,
) -> dict[str, Any]:
    """The one form of `before_json` and `after_json` of an update: the raw
    objects of the written properties by id, the page's icon object when the
    write set one (None: the page had none), and in an after the options the
    write made, by property name."""
    record: dict[str, Any] = {"properties": dict(properties)}
    if icon is not _KEEP:
        record["icon"] = icon
    if options_created:
        record["options_created"] = dict(options_created)
    return record


def _to_make(planned: list[Planned]) -> dict[str, list[str]]:
    """The options a write makes, by property name: those its schema lacks."""
    return {p.name: list(p.created) for p in planned if p.created}


def _made_key(made: Mapping[str, list[str]]) -> dict[str, Any]:
    """`options_created` of an answer, when the write makes any."""
    return {"options_created": dict(made)} if made else {}


def _with_made(
    schema: dict | None, planned: list[Planned], properties: Mapping[str, Any]
) -> dict | None:
    """`schema` with the options a write made, as the page Notion answered with
    holds them (`properties` by id): id, name and colour; None when it made none
    or there is no schema. A name the page does not hold is left for the sync's
    next read of the schema."""
    making = [p for p in planned if p.created]
    if not making or schema is None:
        return None
    schema = copy.deepcopy(schema)
    for p in making:
        entry = next((e for e in (schema.get("properties") or {}).values()
                      if isinstance(e, dict) and e.get("id") == p.pid), None)
        if entry is None:
            continue
        if not isinstance(entry.get(p.kind), dict):
            entry[p.kind] = {}
        if not isinstance(entry[p.kind].get("options"), list):
            entry[p.kind]["options"] = []
        options = entry[p.kind]["options"]
        held = {o.get("id") for o in options if isinstance(o, dict)}
        wanted = {option_key(n) for n in p.created}
        value = (properties.get(p.pid) or {}).get(p.kind)
        for option in value if isinstance(value, list) else [value]:
            if (isinstance(option, dict) and option.get("id") not in held
                    and option_key(str(option.get("name", ""))) in wanted):
                options.append({k: option[k] for k in ("id", "name", "color") if k in option})
                held.add(option.get("id"))
    return schema


def _admit_restore(write_id: int, own: list[str] | None,
                   admit: Callable[[str], None]) -> None:
    """The level the revert of delete_blocks `write_id` needs, whether it starts or
    goes on, asked of `admit`: that which trashes the pages and databases in the
    blocks it named, the types its row keeps (`own`), whether or not it got to them
    before it stopped. A row journaled before they were kept (None) may have named
    any."""
    level = trash_level(TRASH_LEVEL if own is None else own)
    try:
        admit(level)
    except Refused as exc:
        what, trash = next(body_write.TRASHED_AS[k] for k, v in TRASH_LEVEL.items() if v == level)
        restore = REVERSE[trash]
        if own is None:
            why = (f"write {write_id} was journaled before what its blocks held was kept: "
                   f"they may be or hold {what}")
            out = (f"call by a profile that holds {level}, or bring the blocks back from the "
                   "page history in Notion")
        else:
            why = f"write {write_id} was asked to trash blocks that are or hold {what}"
            out = "call by a profile that holds the level"
        raise Refused(exc.code, f"{why}, and its revert takes level {level}, as {restore} "
                      f"does; {exc.message}; nothing was written: {out}") from None


def _body_partly_written(row: sqlite3.Row, op: str) -> bool:
    """A body write, `op` what the row did (a revert's the reverse it carried
    out), that failed after some of it landed: blocks written or old
    ones trashed by its `after_json`, or the daemon failed after a request was
    sent."""
    if op not in ("append_body", "replace_body", "delete_blocks") or row["state"] != "failed":
        return False
    if _failed_once_sent(row):
        return True
    progress = json.loads(row["after_json"]) if row["after_json"] else {}
    return _moved_blocks(progress) or bool(progress.get("trashed_ids"))


def _failed_once_sent(row: sqlite3.Row) -> bool:
    """Whether the row's reason says that its daemon broke once a request of the
    write was sent (`write_journal.landed_then_failed`): its `after_json` may
    say less than landed."""
    return (row["reason"] or "").startswith(_LANDED_THEN_FAILED)


def _moved_blocks(progress: Any) -> bool:
    """Whether the `after_json` of a write of a body says that a block of it
    landed: one written, or one sent to the trash."""
    return isinstance(progress, dict) and bool(
        progress.get("written") or progress.get("trashed"))


def _lost(row: sqlite3.Row) -> str:
    """The files Notion hosts that a row's write replaced, from its before."""
    held = _read_record(row["before_json"])
    names = [repr(n) for raw in (held[0] if held else {}).values() for n in hosted_names(raw)]
    if held and hosted(held[1]):
        names.append("the icon")
    return ", ".join(names)


def _holds_before(row: sqlite3.Row, done: str, page: dict) -> bool:
    """Whether `page` as read now, at the row's `version_before` (`_moved`), holds
    what the row of a `_BEFORE_SENT` write kept before its PATCH that the version
    does not cover: its trash flag or the icon the write would have changed."""
    if done in ("trash_page", "restore_page"):
        before = json.loads(row["before_json"] or "null")
        return isinstance(before, dict) and before.get("in_trash") == flagged_gone(page)
    record = _read_record(row["before_json"])
    icon = _KEEP if record is None else record[1]
    return icon is _KEEP or strip_file(page.get("icon")) == icon


def _read_record(text: str | None) -> tuple[dict[str, Any], Any] | None:
    """The properties and icon (or `_KEEP`) of a row written by `_record`; None
    for an older row, which held the properties alone, unwrapped."""
    record = json.loads(text or "null")
    if (
        not isinstance(record, dict)
        or not isinstance(record.get("properties"), dict)
        or not set(record) <= {"properties", "icon"}
    ):
        return None
    return record["properties"], record.get("icon", _KEEP)
