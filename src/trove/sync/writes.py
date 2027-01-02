"""The daemon's writes to Notion.

One call through the write socket is one `writes` row, a refusal and a dry run
included; `list_views`, which only reads, has none (`write_protocol.READ_OPS`). `update_page` goes:

    profile → rights → journal `pending` → GET → `page_version` against
    `expected_version` → the request body → PATCH → GET → upsert → `done`

A person may be named in place of an id, in `create_page` too: the names are looked for
before the row is opened (`people_ids`), and the page is read again after, so that an edit
made meanwhile is told by its version.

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
was lost is another's, `ambiguous_retry`, and one that may be of before the call, where
the clock was set since, is answered so too (`Journal.held_to_asked`). A POST whose
answer was lost is never
sent again in the same call: a page just made may not be listed yet. Another
request with the key of a row done is `idempotency_mismatch`; of a row left
without an outcome, the same look: found, that page, answered as that row asked
(kept in its `after_json` as `asked` until it is done) with `input_differed`;
none, the row is `failed` `not_landed` and the key goes to the new request.

`append_body` (level `write`) is `body_write`'s: markdown appended to the body
of a page Trove holds, against the `body_version` the caller read.
`attach_file` (level `write`, and `upload_from` in the profile) is `attach`'s: a file of
the caller's machine uploaded, then put at the end of the body by one request, and once
however often the same file is sent there. Its revert is `attach_revert`'s: the block it
made goes to the trash, where nobody changed it since.
`add_comment` (level `comment`, which `write` and `admin` include) is
`comments`'; it has no revert. `apply_template` (level `write`) PATCHes a
template of the page's collection onto it, which Notion applies after it
answers; `apply_template_destructive` erases the body first, read at the
`body_version` the caller gave and kept in `before_json`. Neither has a revert:
Notion cannot bring an erased body back, nor take a template's content out.

A files write replaces the whole list. A file Notion hosts goes back in it as the page
just read has it, an icon not at all: `update_page` refuses a write that would lose one,
and `update_page_destructive`, which a person confirms, makes it and has no revert. A
list over such files goes once: its answer lost, it may land over one put there since.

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
did not land when read (it may land later): the PATCH goes once more to a page still
at the version read, and is a version conflict at one edited elsewhere. If it is
neither, someone edited it, before the write or after it landed, and nobody can tell
which: the row is `unknown` and the answer `outcome_unknown` (`whether_landed`). So
it is too when that look — at the page, its body or a list of 25 or more — fails or is
stopped, a stop while the PATCH waits to go once more included.

After a 429, which says the write did not land, any write to a page Trove holds
— of the page, its body, a template or a comment — looks at the place of the page
before it is sent again, by the rules of the first look: it goes again only where
the profile holds the page and Trove has it (`Places.at_place`); a PATCH that was asked a
version, only to a page still at it. A move goes again only while the page is under
the parent it was found under, and the profile holds that place and the one it goes
to; a new page, while the profile holds the page or the collection it is made in
(`PageCreates._allow_parent`); a write of level `admin`, while the check made before its first
request passes anew (`writes_admin`). What stops it is `failed`, a request having
gone: `forbidden`, `unknown_collection`, `version_conflict`, or `notion_error` or
`sync_down` for a look that fails or is stopped, unless an answer was lost before.
The same look is taken before the first request of each of these writes where a read of
the call had to wait since (`NotionClient.look_if_paused`), or where it read which page the
block is in that holds the page or the database (`write_place.Above`).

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

import json
import logging
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from typing import Any

from trove import body as body_blocks
from trove import db, sources, write_protocol
from trove.errors import ConfigInvalid, kind_without_values
from trove.notion import (
    REFUSED,
    NotionClient,
    Stopped,
    WriteTurn,
    WriteUncertain,
)
from trove.profiles import (
    OP_LEVEL,
    REVERT_LEVELS,
    TRASH_LEVEL,
    Loaded,
    Profile,
    ProfileStore,
)
from trove.settings import (
    Settings,
    Source,
    canonical_id,
)
from trove.sync import (
    attach,
    body_read,
    body_revert,
    body_write,
    comments,
    outside,
    page_values,
    people_ids,
    write_place,
    writes_admin,
)
from trove.sync.accounts import Accounts
from trove.sync.asks import Asks
from trove.sync.attach_revert import TAKE_OFF
from trove.sync.page_create import PageCreates
from trove.sync.page_move import PageMoves
from trove.sync.page_revert import REVERSE_LEVEL, PageReverts
from trove.sync.page_write import PageWrites
from trove.sync.pages import flagged_gone
from trove.sync.write_journal import (
    UNKNOWN,
    as_failures,
    close_stopped,
    in_trash,
    outcome_unknown,
    sweep_after_start,
)
from trove.sync.write_journal import Ambiguous as _Ambiguous
from trove.sync.write_journal import Failed as _Failed
from trove.sync.write_journal import Journal as _Journal
from trove.sync.write_journal import LookBroke as _LookBroke
from trove.sync.write_journal import Unknown as _Unknown
from trove.sync.write_place import Places
from trove.sync.write_socket import Receive, no_file
from trove.tool_names import LIST_COMMENTS
from trove.version import (
    canonical_json,
)
from trove.write_base import (
    CALLER_MAX,
    Refused,
    cut,
    left_out,
    refusal,
    required_text,
)
from trove.write_protocol import (
    CHECK,
    CHECK_COLLECTIONS_MAX,
    COMMON_KEYS,
    READ_KEYS,
    READ_OPS,
)
from trove.write_values import (
    Planned,
    emoji_icon,
    only,
)

log = logging.getLogger("trove.sync.write")

# The keys each operation takes; anything else is refused.
KEYS: Mapping[str, frozenset[str]] = {
    # The one that may lose files Notion hosts takes the same.
    **dict.fromkeys(("update_page", "update_page_destructive"), frozenset(
        COMMON_KEYS | {"page_id", "properties", "icon", "expected_version", "allow_flatten"}
    )),
    "trash_page": frozenset(COMMON_KEYS | {"page_id", "expected_version"}),
    "restore_page": frozenset(COMMON_KEYS | {"page_id"}),
    "revert": frozenset(COMMON_KEYS | {"write_id"}),
    "create_page": frozenset(
        COMMON_KEYS | {"parent", "properties", "icon", "body", "template", "idempotency_key"}
    ),
    "append_body": frozenset(
        COMMON_KEYS | {"page_id", "markdown", "expected_body_version", "position"}
    ),
    "replace_body": frozenset(COMMON_KEYS | {"page_id", "markdown", "expected_body_version"}),
    "update_block": frozenset(
        COMMON_KEYS | {"page_id", "block_id", "markdown", "expected_body_version"}
    ),
    "delete_blocks": frozenset(COMMON_KEYS | {"page_id", "block_ids", "expected_body_version"}),
    "add_comment": frozenset(COMMON_KEYS | {"page_id", "text", "discussion_id", "anchor",
                                             "idempotency_key"}),
    "attach_file": frozenset(COMMON_KEYS | {"page_id", "name", "size", "sha256", "property",
                                             "folder"}),
    "apply_template": frozenset(COMMON_KEYS | {"page_id", "template"}),
    "apply_template_destructive": frozenset(
        COMMON_KEYS | {"page_id", "template", "expected_body_version"}
    ),
    "move_page": frozenset(COMMON_KEYS | {"page_id", "parent", "missing_properties"}),
    **writes_admin.KEYS,
}
OPS = (*KEYS, *READ_KEYS)
# The level of a profile each operation needs: the profile file's table, which
# the MCP server offers its tools by. Every operation but `revert` has one.
LEVEL: Mapping[str, str] = OP_LEVEL


def _check_tables() -> None:
    """The profile file's tables against the daemon's: an operation without a
    level, or a level offered `revert` without a reverse, stops the import. A
    revert takes the level of the reverse it carries out: the levels are those
    of the reverses, not of the operations reverted."""
    ops = set(KEYS) - {"revert"}
    if ops != set(LEVEL):
        raise RuntimeError(f"operations and their levels differ: {sorted(ops ^ set(LEVEL))}")
    reverted = set(REVERSE_LEVEL.values())
    if reverted != set(REVERT_LEVELS):
        raise RuntimeError(
            "the levels with a reverse and REVERT_LEVELS differ: "
            f"{sorted(reverted ^ set(REVERT_LEVELS))}"
        )
    if set(TRASH_LEVEL) != body_read.OWN_CONTENT:
        raise RuntimeError("the blocks that are a page or a database and TRASH_LEVEL differ: "
                           f"{sorted(set(TRASH_LEVEL) ^ body_read.OWN_CONTENT)}")


_check_tables()
# The writes of a body alone: they take the turn of bodies (`NotionClient.body_turn`)
# and leave the others theirs (`NotionClient.write_turn`).
_BODY_ALONE = frozenset({
    "append_body", "replace_body", "update_block", "delete_blocks", TAKE_OFF})
# Those that change the body of a page and more, or take a page away with its body, or
# to another place: they take both turns. create_page is one of them under a page, whose
# body gets a block of it (`_turns`). Every other write takes `write_turn` alone.
_BODY_AND_MORE = frozenset({
    "apply_template", "apply_template_destructive", "move_page", "trash_page", "restore_page",
    "create_database", "trash_database", "restore_database",
})
# How long a write waits for those under way before it is refused `busy`, for all the
# turns it takes together: well inside the client's wait for an answer
# (`write_protocol.ANSWER_TIMEOUT_S`), so a write kept waiting is told so and is never
# an answer lost.
WRITE_WAIT_S = 60.0


@dataclass(frozen=True)
class Call:
    """A request off the socket, read once (`of`): what its row and its rights are
    told by. `args` is the request as it came, for `only` and the values; a write goes
    on with its flags in it, each true or false (`_journaled`)."""

    op: str
    # The profile as its row keeps it: None when none is named, text as it is,
    # anything else as its text; `profile_name` is the name the rights are asked for.
    profile: str | None
    profile_name: str
    caller: str
    # The page as the API spells its id; None when the request names none or
    # names no id (refused where the operation needs one).
    page_id: str | None
    peer_uid: int | None
    args: dict

    @classmethod
    def of(cls, op: str, request: dict, peer_uid: int | None) -> Call:
        profile = request.get("profile")
        caller = request.get("caller") or "interactive"
        # One that is no text is kept as its text; past `CALLER_MAX` it is kept cut,
        # and the call goes on.
        caller = cut(caller if isinstance(caller, str) else str(caller), CALLER_MAX)
        page_id = request.get("page_id")
        return cls(
            op=op,
            profile=profile if isinstance(profile, str | None) else str(profile),
            profile_name=profile if isinstance(profile, str) else "",
            caller=caller,
            page_id=canonical_id(page_id) if isinstance(page_id, str) else None,
            peer_uid=peer_uid,
            args=request,
        )

    def page(self) -> str:
        """The page the operation is carried out on: refused as `write_place.asked_page_id` refuses
        when the request names no page id."""
        if self.page_id is not None:
            return self.page_id
        return write_place.asked_page_id(self.args.get("page_id"))


def _block_ids(value: Any) -> list[str]:
    """The blocks a delete_blocks names, as the API spells them: at most as
    many as one call can trash, none twice."""
    most = write_protocol.trashes_max()
    if not isinstance(value, list) or not 1 <= len(value) <= most:
        raise Refused("invalid_value", f"block_ids must be a list of 1 to {most} ids of "
                      "blocks, as read_body with_ids names them")
    ids = [write_place.asked_block_id(v) for v in value]
    for n, block_id in enumerate(ids):
        if block_id in ids[:n]:
            raise Refused("invalid_value", f"block {block_id} is named twice")
    return ids


def _in_words(exc: Exception) -> str:
    """What broke a call in the daemon, for its caller: the type of the error, and of one
    of SQLite its words too ("database or disk is full")."""
    if isinstance(exc, Stopped):
        return "the daemon is stopping"
    return f"internal error: {kind_without_values(exc)}"


def _read_failed(exc: Exception) -> dict:
    """The answer to a read that broke in the daemon, told as one whose answer is lost:
    of a read_body the server gives the copy it has."""
    log.error("a read failed in the daemon", exc_info=exc)
    return refusal("sync_down", f"{_in_words(exc)}; nothing was read")


def _nothing_written(journal: _Journal, args: Mapping[str, Any]) -> str:
    """What a call says that ended before any request of it went. One with a key that
    ended with no row of its own, nor an earlier one taken up, may have ended before it
    looked for that: it cannot say that an earlier call with the key made nothing. Nor can an
    attach_file or a revert, which goes on with an earlier write left without an outcome."""
    if journal.id is None and args.get("idempotency_key") is not None:
        return ("nothing was written by this call; an earlier one with its idempotency_key "
                "may have landed: retry with the same key")
    if args.get("op") in ("attach_file", "revert"):
        return "nothing was written by this call"
    return "nothing was written"


def _broke(journal: _Journal, args: Mapping[str, Any], exc: Exception) -> dict:
    """The answer to a call a bug of ours ended before any request of it was sent:
    `internal_error`, nothing written. Its row, unless a way out ended it already,
    says the type of the error, and the row of a write with a key that no request
    of it went (`UNSENT`): a create_page or an add_comment that asks the same again
    makes it at once (`Journal.again_unsent`). The error is in the log."""
    log.exception("a write failed in the daemon before any request of it was sent")
    said = _nothing_written(journal, args)  # before the call gets its row
    if journal.id is None or journal.pending():
        after = journal.sent_none()
        write_id = journal.end("failed", reason=type(exc).__name__,
                               **({"after_json": after} if after is not None else {}))
    else:
        write_id = journal.id
    return refusal("internal_error", f"{_in_words(exc)}; {said}", write_id)


def _unanswered(call: Call, journal: _Journal, exc: Exception, *, sent: bool) -> dict:
    """The answer to a call that ended with none of its own: what broke it broke outside
    its row, or kept the row from being ended (no space left for it), or came once a
    request of it was `sent`. The row stays as it is."""
    log.error("a write ended in the daemon with no answer of its own", exc_info=exc)
    if sent or journal.keeps_lost_at or journal.sent_before:
        which = "the write" if journal.id is None else f"write {journal.id}"
        then = write_protocol.SECOND_PAGE if call.op == "create_page" else journal.next_step()
        return refusal("outcome_unknown", f"{_in_words(exc)}; {which} may have landed: {then}",
                       journal.id)
    return refusal("sync_down" if isinstance(exc, Stopped) else "internal_error",
                   f"{_in_words(exc)}; {_nothing_written(journal, call.args)}", journal.id)


def _untold(answer: dict, since: body_write.Came) -> dict:
    """`answer`, of a call whose row could not be ended, with what the row was to tell the calls
    after: the blocks that went to the trash with an edit, and those a trash of a delete_blocks
    may take there again once it is reverted. No other answer has it."""
    late = body_revert.trash_may_land(answer.get("write_id"), since.late)
    for said in (since.gone.words(), late and f"once it is reverted, {late}"):
        answer = body_write.gone_told(answer, said)
    return answer


def _unended(journal: _Journal, exc: BaseException, *, sent: bool) -> None:
    """A bug of ours once a request was sent, or a stop: no row is left pending, which
    would hold the page's body back from the sync (`bodies.Worker._written`). `sent`:
    whether a request of the write went (`Journal.fail`)."""
    if not journal.pending():
        return
    if journal.keyed():
        # A create with a key may have made its page: its row is left as
        # a lost answer leaves it, so a retry with the key looks for the
        # page before it makes one (`PageCreates._create_again`, `PageCreates._create_instead`)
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
        asks: Asks | None = None,
    ) -> None:
        self._conn = conn
        self._client = client
        self._settings = settings
        self._profiles = profiles
        # Which account writes with which profile: decided on the uid of each
        # connection, never on what an earlier call's row says.
        self._accounts = accounts
        # The questions that wait for a check, which the runner makes; None: none is made.
        self._asks = asks
        self._places = Places(conn, client, settings)
        self._page_writes = PageWrites(conn, client, settings, self._places)
        self._page_moves = PageMoves(conn, client, self._places, self._page_writes)
        self._page_creates = PageCreates(conn, client, settings, self._places,
                                         self._page_writes)
        self._admin = writes_admin.AdminWrites(conn, client, settings, self._places)
        self._attachments = attach.Attachments(conn, client, self._places, self._page_writes,
                                               self._page_creates.bot)
        self._page_reverts = PageReverts(conn, client, self._places, self._page_writes,
                                         self._page_moves, self._admin,
                                         self._page_creates.bot)
        # Writes of bodies go one at a time, and so do the others (`WriteTurn`,
        # `_turns`): what one checks (the version, an idempotency key, a row left
        # without an outcome) holds until it is done. Reads take no turn.
        self._write_wait_s = write_wait_s

    def open(self) -> None:
        """Called by `WriteServer.start`, the socket bound by this process and no
        call taken yet: the rows an earlier daemon left pending are closed
        (`close_stopped`). Before the socket is held they may be a live daemon's
        writes under way. The sweep of the pages outside databases an earlier daemon was
        to make for its writes is asked for again (`sweep_after_start`)."""
        stopped = close_stopped(self._conn)
        if stopped:
            log.warning("journal: %d writes an earlier daemon stopped in are unknown",
                        stopped)
        pages = sources.named(self._conn, self._settings, db.PAGES)
        swept_at = outside.list_read_at(self._conn, pages) if pages is not None else None
        if swept_at is not None:
            sweep_after_start(self._conn, swept_at)

    def handle(self, request: dict, peer_uid: int | None, receive: Receive = no_file) -> dict:
        """One call; `peer_uid` is the uid the kernel gave for the connection
        (None when it did not say), journaled in the call's own row. `receive` takes the
        bytes of a file off that connection: an attach_file alone is given it."""
        op = request.get("op")
        if op not in OPS:
            return refusal(
                "invalid_value", f"{write_protocol.no_operation(op)}; this daemon carries out: "
                                 f"{', '.join(OPS)}"
            )
        if op == CHECK:
            # Outside `priority`: one that waits is no call the sync should make way for.
            return self._check(request)
        call = Call.of(op, request, peer_uid)
        with self._client.priority():
            if op in READ_KEYS:
                return self._level_read(call)
            return self._call(call, receive)

    def _check(self, request: dict) -> dict:
        """Have the edits of the collections of a question read, with `schema` their
        schemas first, and wait for it (`Asks.check`); `checked` names those read, or
        young enough."""
        try:
            only(CHECK, request, READ_KEYS[CHECK])
            names = request.get("collections")
            if (not isinstance(names, list) or not 1 <= len(names) <= CHECK_COLLECTIONS_MAX
                    or not all(isinstance(name, str) for name in names)):
                raise Refused("invalid_value", "collections must be a list of 1 to "
                              f"{CHECK_COLLECTIONS_MAX} names of collections")
            schema = request.get("schema", False)
            if not isinstance(schema, bool):
                raise Refused("invalid_value", "schema is true or false")
        except Refused as exc:
            return refusal(exc.code, exc.message)
        return {"ok": True, "checked": [] if self._asks is None
                else self._asks.check(names, schema=schema)}

    def _level_read(self, call: Call) -> dict:
        """A read of level read: no profile, no journal."""
        op, request = call.op, call.args
        try:
            only(op, request, READ_KEYS[op])
            if op == "list_templates":
                return self._list_templates(request.get("collection"), request.get("after"))
            page_id = call.page()
            if op == LIST_COMMENTS:
                return comments.read_comments(self._conn, self._client, page_id,
                                              request.get("anchor"), request.get("after"))
            with_ids = request.get("with_ids", False)
            if not isinstance(with_ids, bool):
                raise Refused("invalid_value", "with_ids must be true or false")
            try:
                return body_read.read_body_asked(self._conn, self._client, page_id,
                                                 with_ids=with_ids)
            except _Failed as exc:
                # Whether the server may give its copy instead (`server._copy_serves`).
                return {**refusal(exc.code, exc.message), "withheld": exc.status in REFUSED}
        except (Refused, _Failed) as exc:
            return refusal(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - logged and answered there
            return _read_failed(exc)

    def _list_templates(self, name: Any, after: Any) -> dict:
        """One page of the templates of a collection, up to 100; `next` goes on."""
        if not isinstance(name, str) or not name:
            raise Refused("invalid_value", "collection must be the name of a collection")
        if after is not None and (not isinstance(after, str) or not after):
            raise Refused("invalid_value", "after must be the next a list_templates answer gave")
        source = self._places.synced(name)
        if sources.is_pages(source):
            raise Refused("unsupported_type", sources.NO_SCHEMA)
        listed, cursor = self._places.templates(source, after)
        templates = [{"id": t.get("id"), "name": t.get("name"),
                      "is_default": t.get("is_default") is True} for t in listed]
        return {"ok": True, "collection": source.name, "templates": templates,
                **({"next": cursor} if cursor is not None else {})}

    def _call(self, call: Call, receive: Receive) -> dict:
        """One write, in its turns. What the account that connected and the profile file say
        of it is asked before its body is parsed and before it waits for them: a refusal is
        the answer. It is asked again once they are taken (`_journaled`), for the file may
        have changed."""
        # The client waits from here: what goes before the write's first request
        # comes off what the call has for them (`write_protocol.over_budget`).
        arrived = time.monotonic()
        journal = _Journal(
            self._conn, op=call.op, profile=call.profile, caller=call.caller,
            peer_uid=call.peer_uid, target_kind="page", target_id=call.page_id,
            arrived=arrived,
        )
        sent = self._client.writes_sent()
        since: body_write.Came | None = None
        try:
            loaded = self._profiles.load()
            journal.note(profiles_sha=loaded.sha)
            try:
                self._allowed(call, loaded)
            except Refused as exc:
                return self._refused(call, journal, exc)
            # Before the turns: a large body takes seconds to parse, no other write waits.
            # By the time of this thread: the work of others is no part of what a call made
            # again spends on it.
            began = time.thread_time()
            parse = body_write.parsed_ahead(call.op, call.args)
            parsed = time.thread_time() - began
            with self._in_turn(call) as kept_by, journal.by_this_call(self._client):
                since = body_write.Came.now(self._client, arrived, parsed)
                # A read is asked for again as ever: it leaves nothing half way.
                with (nullcontext() if call.op in READ_OPS
                      else self._client.answered_by(since)):
                    return self._journaled(call, journal, kept_by=kept_by, since=since,
                                           parse=parse, receive=receive)
        except Exception as exc:  # noqa: BLE001 - logged and answered there
            if call.op in READ_OPS:
                return _read_failed(exc)
            answer = _unanswered(call, journal, exc,
                                 sent=self._client.writes_sent() != sent)
            return answer if since is None else _untold(answer, since)

    @contextmanager
    def _in_turn(self, call: Call) -> Iterator[str | None]:
        """The turns of the call held (`_turns`), within `_write_wait_s` for all of them:
        None; or, when one did not come, who held it as the wait ended (others may have
        held it before), those taken
        given back at once. Whatever ends the call, they are given back."""
        until = time.monotonic() + self._write_wait_s
        kept_by: str | None = None
        with ExitStack() as taken:
            for turn in self._turns(call):
                if not turn.acquire(max(0.0, until - time.monotonic()),
                                    holder=call.op):
                    kept_by = turn.holder or "one that has just ended"
                    taken.close()
                    break
                taken.callback(turn.release)
            yield kept_by

    def _turns(self, call: Call) -> tuple[WriteTurn, ...]:
        """The turns the call takes, in the one order they are taken in: that of bodies
        first. An attach_file takes that of files alone, and holds no other write back
        while it uploads one: it takes the one of bodies itself, once that is done. A
        revert takes those of the reverse it carries out, told by its row before the turns
        are taken: what a row did never changes. Of a row that has no reverse, or that
        there is none of, both: more than enough is safe. A list_views, a read, takes none."""
        bodies, others = self._client.body_turn, self._client.write_turn
        op: str | None = call.op
        if op in READ_OPS:
            return ()
        if op == "attach_file":
            return (self._attachments.turn,)
        if op == "revert":
            op = self._page_reverts.reverse_asked(call.args.get("write_id"))
        elif op == "create_page":
            parent = call.args.get("parent")
            under_page = isinstance(parent, dict) and "page_id" in parent
            return (bodies, others) if under_page else (others,)
        if op in _BODY_ALONE:
            return (bodies,)
        return (bodies, others) if op is None or op in _BODY_AND_MORE else (others,)

    def _journaled(self, call: Call, journal: _Journal, *, kept_by: str | None,
                   since: body_write.Came, parse: Callable[[str], body_blocks.Parsed],
                   receive: Receive) -> dict:
        """One call, from the profile to its row's last state (`journal`); `busy` where a turn it
        takes did not come, `kept_by` another (`_in_turn`). `since`: the call from when
        its client's wait began, and its turn. `parse`: the markdown of a
        body, parsed before the turns (`body_write.parsed_ahead`); `receive`: the bytes of
        a file, taken off the caller."""
        op, request = call.op, call.args
        loaded = self._profiles.load()
        journal.note(profiles_sha=loaded.sha)
        sent = self._client.writes_sent()

        def went() -> bool:
            """Whether a request of the write went, in this call or in the earlier one
            whose row this call took up: that one may land still, whatever breaks here."""
            return journal.sent_before or self._client.writes_sent() != sent

        def allowed() -> Profile:
            """The profile as its file gives it now, which the row of the call is to name."""
            now = self._profiles.load()
            journal.let_by(now.sha)
            return self._allowed(call, now)

        try:
            # Before `busy`: one that may not write is not told to call again.
            profile = self._allowed(call, loaded)
            if kept_by is not None:
                raise Refused("busy", f"waited {self._write_wait_s:g} s for the writes before "
                              f"it, the last of them {kept_by}; nothing was written: "
                              "call again")
            only(op, request, KEYS[op])
            # Below each is there, and true or false.
            request = {"dry_run": False, "allow_flatten": False, **request}
            for flag in ("dry_run", "allow_flatten"):
                if not isinstance(request[flag], bool):
                    raise Refused("invalid_value", f"{flag} must be true or false")
            call = replace(call, args=request)
            if op == "revert":
                return self._page_reverts.revert(journal, profile, request, since)
            if op == "create_page":
                return self._page_creates.create(journal, profile, request, parse, since.at)
            if op == "create_database":
                return self._admin.create_database(
                    journal, profile, request,
                    lambda parent_id: self._places.database_parent(profile, parent_id),
                )
            if op in writes_admin.KEYS:
                return self._admin.call(journal, profile, op, request, since.at)
            if op == "move_page":
                return self._move_page(journal, profile, call, since.at)
            if op == "attach_file":
                answer = self._attachments.attach(journal, profile, call.page(), request,
                                                  allowed=allowed, receive=receive,
                                                  arrived=since.at,
                                                  wait_s=self._write_wait_s)
                return body_write.warned(answer, left_out("name", request["name"]))
            page_id = call.page()
            source, stored = self._places.stored(page_id)
            journal.note(collection=source.name)
            with self._places.held(profile, LEVEL[op], source, page_id) as (live, admit):
                if op in ("update_page", "update_page_destructive"):
                    return self._update_page(journal, profile, call, page_id, source, stored,
                                             live, since.at)
                if op == "append_body":
                    return body_write.append_body(self._conn, self._client, journal, page_id,
                                                  request, since=since, parse=parse)
                if op == "replace_body":
                    return body_write.replace_body(self._conn, self._client, journal, page_id,
                                                   request, admit=admit, since=since,
                                                   parse=parse)
                if op == "update_block":
                    return body_write.update_block(self._conn, self._client, journal, page_id,
                                                   write_place.asked_block_id(
                                                       request.get("block_id")),
                                                   request, since=since, parse=parse)
                if op == "delete_blocks":
                    return body_write.delete_blocks(self._conn, self._client, journal, page_id,
                                                    _block_ids(request.get("block_ids")), request,
                                                    admit=admit, since=since)
                if op == "add_comment":
                    return comments.add_comment(self._conn, self._client, journal, page_id,
                                                request, self._page_creates.bot,
                                                gone=flagged_gone(live))
                if op in ("apply_template", "apply_template_destructive"):
                    return self._apply_template(journal, request, page_id, source, live,
                                                erase=op == "apply_template_destructive")
                expected = request.get("expected_version")
                if expected is not None and (not isinstance(expected, str) or not expected):
                    raise Refused("invalid_value", "expected_version must be a version from query")
                journal.open("pending")
                return self._page_writes.flip(
                    journal, page_id, source, stored, live, profile=profile, level=LEVEL[op],
                    trash=op == "trash_page", expected=expected,
                    dry_run=request["dry_run"], arrived=since.at,
                )
        except (Refused, _Failed) as exc:
            if isinstance(exc, Refused):
                return self._refused(call, journal, exc)
            if op in READ_OPS:
                return refusal(exc.code, exc.message)
            # Raised to here only where no answer of this call was lost (`look_failed`): that
            # of an earlier one, which it was to take up, may have been.
            said = "; nothing was written by this call" if isinstance(exc, _LookBroke) else ""
            return refusal(exc.code, f"{exc.message}{said}",
                           journal.end("failed", reason=exc.reason))
        except _Ambiguous as exc:
            write_id = journal.end(UNKNOWN, reason="ambiguous_retry")
            if exc.before:
                differs = (f", and it is not what was asked ({', '.join(exc.not_as_asked)})"
                           if exc.not_as_asked else "")
                why = (f"write {write_id} lost its answer, and {exc.made} {exc} could be the "
                       f"one it made, or one made before the call by another program with the "
                       f"token: the clock of this host is off or was set since{differs}; nothing is "
                       f"made: look at the {exc.made}, and only where it is not the one asked "
                       f"for, retry with a new idempotency_key")
            elif exc.not_as_asked is not None:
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
            return outcome_unknown(journal, exc)
        except Exception as exc:
            # A bug of ours before any request of the write went, in this call or in the
            # one whose row it took up: nothing was written.
            if (op not in READ_OPS and not isinstance(exc, Stopped)
                    and not journal.keeps_lost_at and not went()):
                return _broke(journal, request, exc)
            _unended(journal, exc, sent=went())
            raise
        except BaseException as exc:
            _unended(journal, exc, sent=went())
            raise

    def _refused(self, call: Call, journal: _Journal, exc: Refused) -> dict:
        """The answer to a call refused, its row ended so; a read has none."""
        return refusal(exc.code, exc.message, None if call.op in READ_OPS
                       else journal.end("refused", reason=exc.code))

    def _allowed(self, call: Call, loaded: Loaded) -> Profile:
        """The profile the call names, off the file `loaded`; Refused where the account
        that connected may not write with it, or the file does not give it."""
        name = call.profile_name
        # The account is checked first, before the profile file is asked for
        # the name: one that may not write is `forbidden` whatever the file
        # holds. An earlier row taken up by its key, a revert, a dry run all
        # go to the account that connected now. With no table and no file
        # there is no owner to tell it by: the call goes on, to
        # `config_invalid`.
        if self._accounts.table is not None or loaded.owner is not None:
            refused = self._accounts.refusal(call.peer_uid, name, loaded.owner)
            if refused is not None:
                raise Refused("forbidden", refused)
        try:
            return loaded.profile(name)
        except ConfigInvalid as exc:
            raise Refused("config_invalid", str(exc)) from None

    # -- update_page ------------------------------------------------------

    def _update_page(
        self, journal: _Journal, profile: Profile, call: Call, page_id: str,
        source: Source, stored: sqlite3.Row, page: dict, arrived: float,
    ) -> dict:
        request, destructive = call.args, call.op == "update_page_destructive"
        expected = required_text(request, "expected_version", "the `version` of the page from "
                                 "query or from the last write")
        properties = request.get("properties") or {}
        icon = request.get("icon")
        if not isinstance(properties, dict):
            raise Refused("invalid_value", "properties must be an object {name or id: value}")
        icon_object = None if icon is None else emoji_icon(icon)
        if not properties and icon is None:
            raise Refused("invalid_value", "nothing to write: give properties or icon")
        schema = json.loads(stored["schema_json"] or "{}")
        lacked = people_ids.lacked(properties, schema)
        if lacked is not None:
            schema = self._page_writes.schema_anew(source, lacked)
            if (still := people_ids.lacked(properties, schema)) is not None:
                raise still
            stored = self._places.stored(page_id)[1]
        people = people_ids.found(self._conn, self._client, properties, schema)
        if people or lacked is not None:
            # The page as it is after the looks for the property and the names: an edit
            # made during them is held to `expected_version` too.
            page = self._places.at_place(profile, LEVEL[call.op], page_id, source)
        properties = people_ids.put_in(properties, schema, people)
        journal.open("pending")
        cut: list[str] = []

        def planner(schema: dict, live: dict, icon_now: Any) -> list[Planned]:
            cut[:] = page_values.cut_signs(properties, schema)
            return page_values.plan_values(
                properties, schema, live, request, icon_now,
                option_fields=profile.option_fields(source.name), destructive=destructive)

        return body_write.warned(self._page_writes.carry_out(
            journal, page_id, source, stored, page, expected, planner,
            profile=profile, level=LEVEL["update_page"],
            icon=page_values.KEEP if icon_object is None else icon_object,
            dry_run=request["dry_run"], arrived=arrived,
            refuse_lost=None if destructive else page_values.refuse_lost,
        ), cut)

    # -- apply_template ---------------------------------------------------

    def _apply_template(self, journal: _Journal, request: dict, page_id: str, source: Source,
                        page: dict, *, erase: bool) -> dict:
        """A template of the page's collection applied to it by one PATCH: its content
        after the body, or, with `erase`, in place of the body read at
        `expected_body_version`. Notion applies it after it answers; nothing tells
        when, and nothing undoes an erase: the body before is kept in `before_json`."""
        if self._places.outside_rows(source, page_id):
            raise Refused("invalid_value", "a template is one of a data source's, for its "
                          "rows: a page outside databases, or under a row of one, takes none")
        template = write_place.template(request.get("template"))
        if template is None:
            raise Refused("invalid_value", 'template is required: "default" or the id of a '
                          "template page of the collection")
        self._places.of_collection(source, template)
        if not erase and flagged_gone(page):  # with `erase` the read of the body says so
            raise in_trash(page_id)
        api: dict[str, Any] = {"template": template}
        expected: str | None = None
        if erase:
            expected = required_text(request, "expected_body_version",
                                     "the body_version of read_body, of the body to erase")
            api["erase_content"] = True
        journal.open("pending")
        if expected is not None:
            body_write.read_before(self._conn, journal, page_id, expected,
                                   body_read.whole(self._conn, self._client, page_id),
                                   erased_by=("apply_template_destructive", "apply_template"))
        notion_request = {"method": "PATCH", "path": f"/v1/pages/{page_id}", "body": api}
        if request["dry_run"]:
            return journal.dry_run(notion_request=notion_request)
        try:
            with as_failures(), (nullcontext() if expected is None else body_write.body_kept(
                    self._conn, self._client, page_id, expected)):
                self._client.patch_page(page_id, api)
        except WriteUncertain as exc:
            # Never sent again: a second template is a second copy of its content.
            lost = _Unknown(f"the answer to the template was lost ({exc.reason})")
            return body_write.then_queued(self._conn, journal, page_id,
                                          lambda: outcome_unknown(journal, lost))
        done = {**template, "erase_content": erase}

        def applied() -> dict:
            journal.end("done", after_json=canonical_json({"template": done}))
            return {"ok": True, "write_id": journal.id, "page_id": page_id,
                    "template": {**done, "body": "filled by Notion after this answer"}}

        return body_write.then_queued(self._conn, journal, page_id, applied)

    # -- move_page -----------------------------------------------------------

    def _move_page(self, journal: _Journal, profile: Profile, call: Call,
                   arrived: float) -> dict:
        page_id, request = call.page(), call.args
        missing = request.get("missing_properties")
        if missing is not None and missing not in ("add", "omit"):
            raise Refused("invalid_value", 'missing_properties is "add" or "omit"')
        return self._page_moves.move(journal, profile, page_id, request.get("parent"),
                                     missing=missing, expected=None,
                                     dry_run=request["dry_run"], arrived=arrived)
