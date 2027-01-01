"""What every write of the daemon shares: its row of the
journal `writes`, the ways a call ends, a read of Notion and the text of its
refusal, and the check of a profile's level on a collection."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, TypeVar

from trove import body_held, db, write_protocol
from trove.flatten import strip_record
from trove.notion import (
    CLOCK_AHEAD_OK_S,
    NOT_SENT,
    REFUSED,
    NotionClient,
    NotionHTTPError,
    NotionIncomplete,
    NotionUnavailable,
    RateLimited,
    Stopped,
    WriteUncertain,
    advised,
)
from trove.profiles import PAGE_PREFIX, Profile
from trove.settings import bare, canonical_or_same, is_id, spelled_starts
from trove.sync import body_queue, write
from trove.sync.rewrite import rewrite, spoiled_write
from trove.sync.row_form import Form, is_count, is_flag, missing, spoiled
from trove.version import canonical_json, object_of, read_json
from trove.write_base import (
    ABOVE,
    Refused,
    cut,
    refusal,
)

log = logging.getLogger("trove.sync.write")

T = TypeVar("T")

# The reason of a row whose write landed and whose daemon broke after it.
LANDED_THEN_FAILED = "after the write landed"
# The reason of a row an earlier daemon left `pending`: stopped in the middle of
# the write, it may have sent its request and never ended the row.
STOPPED = "daemon_stopped"
# Notion fills a template into the page after it answers: the sync's copy of the
# body is read again no sooner than this, or it may keep the body still empty.
TEMPLATE_FILL_S = 60
# The operations that may have it fill one (`_from_template`).
_TEMPLATE_OPS = ("apply_template", "apply_template_destructive", "create_page")
# The operations that may have changed the body of the page their row names. Of a `revert` its
# row alone does not say what it reverts: a body read once too often is safe.
_BODY_OPS = ("append_body", "replace_body", "update_block", "delete_blocks", "attach_file",
             "revert", *_TEMPLATE_OPS)
# The operations that may put pages in the trash, or take them out, with pages under them,
# which only a sweep of the pages outside databases meets (`sweep_after`,
# `Journal.carries_pages`). What the blocks of a delete_blocks held, and what a `revert`
# reverts, is not looked at: a sweep once too often is safe. Not those that take the whole
# body away (replace_body, apply_template_destructive): they refuse one with a page or a
# database in it.
_CARRY_PAGES = ("trash_page", "restore_page", "delete_blocks", "trash_database",
                "restore_database", "revert")
# The key of `after_json` a delete_blocks, a revert of a body, and an attach_file whose file
# is still on its way to Notion, open their row with: no request that changes the page has
# gone yet. Taken off before the first goes (`Journal.sending`, or an `after_json` written
# in its place): a row stopped with it changed no page, whatever the page reads since. A
# create or a comment with a key that a bug ends before its POST has its `failed` row say it
# too (`Journal.sent_none`): the same request again makes it at once
# (`Journal.again_unsent`).
UNSENT = "unsent"
# The state of a row whose write may or may not have landed: its outcome is not
# known. Written to the journal and answered as it is.
UNKNOWN = "unknown"
# A version a row or a body was left at that is not known (`version_after`, a
# body version): a revert of it is refused, or checks the body anew.
VERSION_UNKNOWN = "unknown"
# The most of Notion's own words a refusal passes on.
_WORDS_MAX = 500
# An idempotency key (of a create_page, of an add_comment) is at most this long.
KEY_MAX = 200
# The look for what a lost POST may have made starts this long before its row:
# the clocks of the daemon and of Notion may differ.
LOOK_BACK = timedelta(minutes=2)
# What a POST just made may not be listed yet: a retry with the key that finds
# nothing posts only this long after the POST whose answer was lost. A new page
# is listed from the first query, ~0.5 s: 60 s is margin.
LIST_DELAY = timedelta(seconds=60)


class Failed(Exception):
    """The call ends as `failed`: Notion refused or could not be reached.
    `status` is the HTTP status of a refusal, None for any other failure.
    `answered`: Notion's answer came — a refusal, or a listing it left
    incomplete — rather than none at all (network, 5xx, 429, a stop).
    `reached`: not answered, but the request got to Notion (`NotionUnavailable`).
    `cut_off`: it did not, the connection failed: neither a 429 nor a stop.
    `kept`: `message` as the sync keeps it, without what to do about it (`advised`).
    `reason`: what its row says, the code."""

    def __init__(self, code: str, message: str, status: int | None = None,
                 *, answered: bool | None = None, reached: bool = False,
                 cut_off: bool = False, kept: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.reason = code
        self.message = message
        self.kept = message if kept is None else kept
        self.status = status
        self.answered = status is not None if answered is None else answered
        self.reached = reached
        self.cut_off = cut_off


class LookBroke(Failed):
    """A bug of ours in a look taken once the write was under way (`once_sent`): the
    request it was taken for is not sent. The row says the type of the error, its
    traceback is in the log."""

    def __init__(self, exc: Exception) -> None:
        super().__init__("internal_error", f"internal error: {type(exc).__name__}")
        self.reason = type(exc).__name__


class CutByTrash(Failed):
    """A body read while `found`, its page or one above it, is in the trash
    (`body_read.in_trash`): what Notion gives of it then is not the body, a part of it or
    nothing. `kept` holds the body in the sync until that one is back (`body_held.held`).
    `instead`: the refusal of a call that may not know what became of the page, told in place
    of that; the row says it all the same (`reason`)."""

    def __init__(self, found: str, instead: Refused | None = None) -> None:
        super().__init__(
            "body_not_kept", f"{body_held.trashed(found)}; {body_held.restore(found)}",
            answered=True, kept=body_held.held(found))
        if instead is not None:
            self.code, self.message = instead.code, instead.message
            self.args = (instead.message,)  # `str` of it tells no more than the refusal does


class Unknown(Exception):
    """The call ends as `unknown`: the answer to the write was lost and the read
    that would tell whether it landed failed, or found neither what was there before
    nor what was sent."""


class Ambiguous(Exception):
    """More than one page (or comment: `made`) could be the one a lost POST made,
    or the one page could be `other`'s, another write left without an outcome, or one made
    `before` the call: nothing is made, the row stays `unknown`."""

    def __init__(self, ids: list[str], other: int | None = None, made: str = "page",
                 not_as_asked: list[str] | None = None, *, before: bool = False) -> None:
        super().__init__(", ".join(ids))
        self.ids = ids
        self.other = other
        self.made = made
        # The one found holds this not as asked, and was made too late to be the
        # lost POST's, or maybe `before` it (`Journal.held_to_asked`).
        self.not_as_asked = not_as_asked
        self.before = before


def landed_then_failed(exc: BaseException) -> str:
    """The reason of a row whose write was sent, and whose daemon then broke
    on `exc`: `LANDED_THEN_FAILED` and the type of `exc`."""
    broke = exc.reason if isinstance(exc, LookBroke) else type(exc).__name__
    return f"{LANDED_THEN_FAILED}: {broke}"


def broke_once_sent(row: sqlite3.Row | Mapping[str, Any]) -> bool:
    """Whether the row's reason says that its daemon broke once a request of the
    write was sent (`landed_then_failed`): its `after_json` may say less than
    landed. `WITHOUT_OUTCOME` says it in SQL, and so of a reason that cannot be read whole
    (`db.rows_read`)."""
    reason = row["reason"] or ""
    return (reason.decode(errors="replace") if isinstance(reason, bytes) else reason
            ).startswith(LANDED_THEN_FAILED)


# A row of a write left without an outcome, as SQL: pending, `unknown`, or `failed` once
# its request went (`broke_once_sent`). Such a row that names nothing it made may
# have made what a look of another write finds (`open_before`).
WITHOUT_OUTCOME = (f"(state IN ('pending', '{UNKNOWN}') OR (state = 'failed' "
                   f"AND reason LIKE '{LANDED_THEN_FAILED}%'))")

# Whether no call but the one that opened it sent the request of a create_page or an
# add_comment, as SQL: with a key, a later one may have (`retry_keyed`). An attach_file has no
# key, and may be sent again all the same (`Journal.send_again`).
SENT_ONCE = "idempotency_key IS NULL AS sent_once"


# The key of `after_json` of a create_page or an add_comment left open: how many whole seconds
# the clock of this machine was ahead of Notion's as the row was opened, below 0 where it was
# behind. The times of the row are of that clock, and Notion dates what it made by its own.
CLOCK_AHEAD = "clock_ahead_s"
# The same as its request was last sent again by a later call with its key (`Journal.again`):
# `finished_at` is of the clock of then, `created_at` of that of the opening. Not there, the
# row was not sent again, or by a version that did not say so.
CLOCK_AHEAD_AGAIN = "clock_ahead_again_s"
# A row that says more, three centuries, is spoiled: a time so far off may be none.
_CLOCK_AHEAD_MAX_S = 10**10


def clock_off(client: NotionClient) -> float:
    """How many seconds the clock of this machine is ahead of Notion's now, as a row keeps it
    and as its times are read by: zero where no answer told of it, and where it is as good as
    right, for `LOOK_BACK` covers that."""
    ahead = client.clock_ahead_s()
    return ahead if abs(ahead) > CLOCK_AHEAD_OK_S else 0.0


def clock_kept(client: NotionClient) -> dict[str, int]:
    """What a row opened now keeps of the clock (`CLOCK_AHEAD`): nothing where it is right."""
    ahead = clock_off(client)
    return {CLOCK_AHEAD: round(ahead)} if ahead else {}


def _is_clock_ahead(held: Any) -> bool:
    return is_count(held) and abs(held) <= _CLOCK_AHEAD_MAX_S


def _clock_ahead(row: sqlite3.Row, *, ended: bool = False) -> float | None:
    """How many seconds ahead the clock was as the row was opened (`CLOCK_AHEAD`), or, `ended`,
    as its last request went (`CLOCK_AHEAD_AGAIN`), zero where the row does not say; None where
    either cannot be read."""
    if any(unlike_kept(row, key, _is_clock_ahead) is not None
           for key in (CLOCK_AHEAD, CLOCK_AHEAD_AGAIN)):
        return None
    after = after_of(row)
    opened = after.get(CLOCK_AHEAD, 0)
    return after.get(CLOCK_AHEAD_AGAIN, opened) if ended else opened


def made_from(row: sqlite3.Row, ahead_s: float) -> datetime | None:
    """The earliest time Notion may give what a request of the row made: `LOOK_BACK` before it
    was opened, cut to the minute as Notion cuts its own. By Notion's clock: that of this
    machine was ahead by what the row keeps, or by `ahead_s`, whichever is more: it may have
    been set since, or the row opened before any answer told of it. None where the row does
    not tell its time."""
    opened, ahead = moment_of(row["created_at"]), _clock_ahead(row)
    if opened is None or ahead is None:
        return None
    return (opened - timedelta(seconds=max(ahead, ahead_s)) - LOOK_BACK).replace(
        second=0, microsecond=0)


def lost_long_before(lost_at: datetime | None, made: datetime) -> bool:
    """Whether a request that lost its answer at `lost_at` (None: not known, or it is still
    open) did so too long before `made` to have made what Notion made then: more than
    `LOOK_BACK`."""
    return lost_at is not None and lost_at + LOOK_BACK < made


def moment_of(held: str | bytes | None) -> datetime | None:
    """A time a row of the journal holds; None where it holds none, or none that can be read: no
    time, one with no zone, or no text (`db.rows_read`)."""
    try:
        moment = datetime.fromisoformat(held)  # type: ignore[arg-type]
    except (TypeError, ValueError):  # TypeError: None, or bytes
        return None
    return moment if moment.tzinfo is not None else None


def version_held(held: str | bytes | None) -> str | None:
    """The version of a body a row of the journal holds; `VERSION_UNKNOWN` where it cannot be
    read (`db.rows_read`): no body is told by it, and none is edited for not being at it."""
    return VERSION_UNKNOWN if isinstance(held, bytes) else held


def ended_at(row: sqlite3.Row) -> datetime | None:
    """When the row ended, None for one that has not, or whose time cannot be read
    (`moment_of`): it is not known then. A `pending` one that was sent again has
    a `finished_at` too, and has not ended: with an `idempotency_key` it is when it was sent
    again (`Journal.again`, `Journal.again_unsent`), and for an attach_file, when it ended
    before that (`Journal.send_again`)."""
    return None if row["state"] == "pending" else moment_of(row["finished_at"])


def latest_end(row: sqlite3.Row, moment: datetime | None, ahead_s: float) -> datetime | None:
    """The latest time by Notion's clock that `moment`, when the row ended by that of this
    machine, may be: for another write, which must not take what this one made. The clock may
    have been set between the last answer that told of it and the end, or a later daemon have
    ended the row (`close_stopped`), so by the least of what the row keeps, of `ahead_s`, what
    it is now, and of none. None where it is not known."""
    ahead = _clock_ahead(row, ended=True)
    return None if moment is None or ahead is None else \
        moment - timedelta(seconds=min(ahead, ahead_s, 0.0))


def earliest_end(row: sqlite3.Row, ahead_s: float) -> datetime | None:
    """When the row ended by Notion's clock, for the row's own look, which must not take what
    another made later (`Journal.held_to_asked`): by what the row keeps, and where that says
    the clock was behind, no further behind than it is now. None where it is not known."""
    moment, ahead = ended_at(row), _clock_ahead(row, ended=True)
    return None if moment is None or ahead is None else \
        moment - timedelta(seconds=max(ahead, min(ahead_s, 0.0)))


def open_before(rows: Iterable[sqlite3.Row], made: datetime,
                ahead_s: float = 0.0) -> int | None:
    """The first of `rows` (other writes left without an outcome, each with its
    `id`, `state`, `created_at`, `finished_at`, `after_json` and `sent_once`) that may have
    made what Notion made at `made`, or None: one opened before it and, unless it is still
    pending, whose POST was lost after it (each less or plus `LOOK_BACK`) — a row lost long
    before cannot have made it now. `ahead_s`: how far ahead of Notion's the clock of this
    machine is now (`made_from`, `latest_end`). One whose time cannot be read (`moment_of`) may
    have, but for a row `sent_once`, by one call alone (`SENT_ONCE`): it was lost within a day of
    its opening, `db.SWEEP_S`. The longest a call lasts after it is what it waits after 429s
    (`RETRY_AFTER_MAX_S` each, two for a request): a quarter of an hour for a create, and
    hours for a comment on a block whose every parent is read again before each repeat.
    Which rows could have made it at all is the caller's: a create of the same collection, a
    comment on the same page or block."""
    for row in rows:
        since = made_from(row, max(ahead_s, 0.0))
        opened = latest_end(row, moment_of(row["created_at"]), ahead_s)
        ended = latest_end(row, ended_at(row), ahead_s)
        if since is not None and since > made:
            continue
        if ended is None and opened is not None and row["sent_once"] and row["state"] != "pending":
            ended = opened + timedelta(seconds=db.SWEEP_S)
        if ended is not None and opened is not None:
            # No row ends before it is opened: where it seems so, a later daemon ended it
            # (`close_stopped`) by a clock set back since.
            ended = max(ended, opened)
        if lost_long_before(ended, made):
            continue
        return int(row["id"])
    return None


def one_made(candidates: list[dict], open_other: Callable[[dict], int | None],
             made: str) -> dict | None:
    """The one of `candidates` (pages, comments or blocks: `made`) a lost POST may have made,
    or None when there are none: more than one is `Ambiguous`, and so is one that
    another write left without an outcome may have made (`open_other`, `open_before`)."""
    if len(candidates) > 1:
        raise Ambiguous(sorted(c["id"] for c in candidates), made=made)
    if not candidates:
        return None
    (found,) = candidates
    other = open_other(found)
    if other is not None:
        raise Ambiguous([found["id"]], other, made=made)
    return found


def made_since(conn: sqlite3.Connection, row_id: int | None, listed: Iterable[dict], me: str,
               since: datetime, *, op: str, named: str, indexed: bool = False) -> list[dict]:
    """Of the pages, comments or blocks `listed`, those the lost request of the row `row_id`
    may have made: by the token's user `me`, no sooner than `since`, and named by no other
    row of `op` as the one it made, however the row spells the id. `named`: what a row names it
    by, an SQL expression written in the code; `indexed`, a column with an index, by which only
    the rows that may name one are read. The rows are read once all is listed: a write may
    end while it is."""
    made = [one for one in listed
            if (one.get("created_by") or {}).get("id") == me
            and datetime.fromisoformat(one["created_time"]) >= since]
    if not made:
        return []
    ids = {bare(one["id"]) for one in made}
    rows, args = "writes", [op, row_id, json.dumps(sorted(ids))]
    if indexed:
        # `~` sorts after any digit and the dash.
        rows = (f"json_each(?) AS start CROSS JOIN writes "
                f"ON {named} >= start.value AND {named} < start.value || '~'")
        args.insert(0, json.dumps(sorted(set().union(*map(spelled_starts, ids)))))
    # The ids are compared as `bare` does, but by SQLite: to read each row here takes longer.
    theirs = {bare(held) for (held,) in db.rows_read(
        conn, f"SELECT {named} FROM {rows} WHERE op = ? AND writes.id != ? "
        f"AND replace({named}, '-', '') COLLATE NOCASE IN (SELECT value FROM json_each(?))",
        tuple(args))}
    return [one for one in made if bare(one["id"]) not in theirs]


def key_checked(key: Any) -> str | None:
    """An idempotency key as asked: None, or a text of 1 to `KEY_MAX` characters."""
    if key is not None and (not isinstance(key, str) or not 0 < len(key) <= KEY_MAX):
        raise Refused(
            "invalid_value", f"idempotency_key must be a string of 1 to {KEY_MAX} characters"
        )
    return key


def keyed_before(conn: sqlite3.Connection, key: str | None) -> sqlite3.Row | None:
    """The row of the write that holds the idempotency key; None with no key, or none."""
    return None if key is None else next(iter(db.rows_read(
        conn, "SELECT * FROM writes WHERE idempotency_key = ?", (key,))), None)


def refuse_unread_time(earlier: sqlite3.Row, made: str) -> None:
    """Refused where the time of `earlier`, a write left without an outcome, cannot be read, or
    how far the clock it is of was from Notion's (`CLOCK_AHEAD`): what its lost POST may have
    made is looked for from when it was sent, and made anew only once Notion lists one that
    fresh (`listing_wait`), and neither can be told."""
    for key in (CLOCK_AHEAD, CLOCK_AHEAD_AGAIN):
        kept_by_key(earlier, key, _is_clock_ahead, made)
    if moment_of(earlier["created_at"]) is None or (
            earlier["finished_at"] is not None and moment_of(earlier["finished_at"]) is None):
        raise Refused(
            "invalid_value",
            f"write {earlier['id']}, which holds this idempotency_key, was left without an "
            f"outcome, and when it was sent cannot be read in its journal row, so the {made} it "
            f"may have made cannot be looked for; {_with_a_new_key(made)}")


def _with_a_new_key(made: str) -> str:
    """The way on by hand from a key whose row does not tell what its write made."""
    return (f"nothing was written: see whether the {made} is there, and only where it is not, make "
            "it with a new idempotency_key")


def kept_by_key(earlier: sqlite3.Row, key: str, form: Form, made: str, *,
                needed: bool = False) -> Any:
    """What the `after_json` of `earlier`, the row of an idempotency key, holds under `key`, None
    where it has no such key; refused where that is of no `form`, what its write keeps there, or,
    `needed`, is not there: gone by, it would break the call, go to Notion or be answered as it is,
    or have a second `made` sent. To be asked before the row is taken up (`Journal.take`): a
    refusal after would end it."""
    if (what := unlike_kept(earlier, key, form, needed=needed)) is not None:
        raise spoiled_by_key(what, made)
    return after_of(earlier).get(key)


def spoiled_by_key(what: str, made: str) -> Refused:
    """The refusal of a call that makes a `made` with a key whose row is spoiled: `what` says
    where (`row_form`)."""
    return Refused("invalid_value", f"{what}, and that write holds this idempotency_key; "
                   f"{_with_a_new_key(made)}")


def unlike_kept(row: sqlite3.Row, key: str, form: Form, *, needed: bool = False) -> str | None:
    """What a refusal says of `key` in the `after_json` of `row` where that is of no `form`, or,
    `needed`, is not there; None where it is as a write keeps it."""
    after = after_of(row)
    if key not in after:
        return missing(repr(key), "after", row["id"]) if needed else None
    return None if form(after[key]) else spoiled(repr(key), "after", row["id"])


def listing_wait(earlier: sqlite3.Row) -> float:
    """Seconds until Notion lists what the row's lost POST may have made, the last where
    it was sent again: a row that could not be closed after it is `pending` still."""
    lost_at = datetime.fromisoformat(earlier["finished_at"] or earlier["created_at"])
    return (lost_at + LIST_DELAY - datetime.fromisoformat(db.utc_now())).total_seconds()


def key_mismatch(earlier: sqlite3.Row, made: str) -> Refused:
    """The key of `earlier` refused to a call that makes a `made` of another request."""
    return Refused("idempotency_mismatch",
                   f"idempotency_key was used by write {earlier['id']} for another "
                   f"request; a new {made} takes a new key")


def in_trash(page_id: str) -> Refused:
    """The refusal of a write to a page that is in the trash: by itself, or with a page or a
    database above it, whose restore alone brings it back. Which, the look at the page does
    not say."""
    return Refused("invalid_value", f"page {page_id} is in the trash: restore it first, or the "
                   "page or the database above it that it went there with")


def other_listed(journal: Journal, earlier: sqlite3.Row, made: str) -> None:
    """`Unknown`, `earlier` taken (`take`), until Notion lists a `made` as fresh as
    `earlier`'s lost POST may have made, for another request with its key to look for
    it."""
    refuse_unread_time(earlier, made)
    wait = listing_wait(earlier)
    if wait > 0:
        journal.take(earlier)
        raise Unknown(
            f"write {earlier['id']} with this idempotency_key, for another request, lost "
            f"the answer to its POST; Notion may not list a {made} that fresh yet: retry "
            f"not before {math.ceil(wait)} s from now with the same idempotency_key"
        )


def by_itself(earlier: sqlite3.Row, request_hash: str, *, made: str,
              done: Callable[[], T]) -> T | None:
    """What the row of a key answers a call that makes a `made` with no more asked of the
    call, or None where the call goes on: the same request, done, is answered from the
    journal (`done`); another is refused (`key_mismatch`) unless the row was left without
    an outcome."""
    if earlier["request_hash"] == request_hash:
        return done() if earlier["state"] == "done" else None
    if earlier["state"] not in ("pending", UNKNOWN):
        raise key_mismatch(earlier, made)
    return None


def dry_run_keyed(journal: Journal, earlier: sqlite3.Row, request_hash: str, *, op: str,
                  made: str, done: Callable[[], dict], other: Callable[[], object],
                  shown: Callable[[], dict], refused: Refused | None = None,
                  made_id: str | None = None) -> dict:
    """A dry run with the key of `earlier`: what `retry_keyed` would do with the call, that
    row and Notion left as they are. The same request, done, is answered `created` False with
    what the key made (`done`) and no request, for none would go. Another request is refused
    where the call would be, by `op` or by `other`, which raises then. Else the dry run
    answers as one with no key does (`shown`, with no warning of its own), and warns that what
    `earlier` may have made is looked for first, unless no request of that one went: whether
    it made any is not asked of Notion, for the answer would be old by the call. `refused`:
    why the request is not sent though the call may answer what `earlier` made; the warning
    says it then, and there is no request to show. `made_id`, as `retry_keyed` takes it: with
    none, a row whose time cannot be read is refused here as there (`refuse_unread_time`)."""
    if earlier["op"] != op:
        raise key_mismatch(earlier, made)
    answered = by_itself(earlier, request_hash, made=made, done=done)
    if answered is not None:
        return journal.dry_run(**{k: v for k, v in answered.items()
                                  if k not in ("ok", "write_id")})
    if earlier["request_hash"] != request_hash:
        other()  # looks for what `earlier` made whatever its flag says
    else:
        kept_by_key(earlier, UNSENT, is_flag, made)
    if ended_unsent(earlier):
        return shown()
    if made_id is None or earlier["request_hash"] != request_hash:
        refuse_unread_time(earlier, made)
    answer = shown() if refused is None else journal.dry_run()
    then = "sends this request only when there is none." if refused is None else \
        f"only when there is none is refused: {refused.code}: {refused.message}"
    return {**answer, "warning": (
        f"write {earlier['id']}, which holds this idempotency_key, was left without an outcome: "
        f"the call looks for the {made} it may have made first, and {then}")}


def retry_keyed(journal: Journal, earlier: sqlite3.Row, request_hash: str, *, made: str,
                made_id: str | None, done: Callable[[], T], send: Callable[[], T],
                look: Callable[[], T | None], other: Callable[[], T],
                ahead_s: Callable[[], float], known: Callable[[], T] | None = None) -> T:
    """A call with the key of `earlier`, a write that makes a page or a comment
    (`made`), whatever it makes: the one rule of a retry with a key. A row that answers
    `by_itself` does. Another request goes as `other` says. The same request goes on with
    `earlier`'s row. One that failed before any request of it went (`UNSENT`) made
    nothing, and is sent at once; one that learnt the id of what it made (`made_id`)
    answers that (`known`, where the write reads it back); otherwise what its lost request
    may have made is looked for (`look`), and sent again only when none is there once
    Notion lists one that fresh; refused where when it was sent, or whether it was, cannot be
    read (`refuse_unread_time`, `kept_by_key`), the row left as it is."""
    answered = by_itself(earlier, request_hash, made=made, done=done)
    if answered is not None:
        return answered
    if earlier["request_hash"] != request_hash:
        return other()
    kept_by_key(earlier, UNSENT, is_flag, made)
    if made_id is None and not ended_unsent(earlier):
        refuse_unread_time(earlier, made)
    journal.take(earlier)
    if made_id is None and journal.again_unsent(earlier, ahead_s()):
        # No request of it went: none made anything to look for.
        return send()
    if made_id is not None and known is not None:
        return known()
    found = look()
    if found is not None:
        return found
    wait = listing_wait(earlier)
    if wait > 0:
        raise Unknown(
            f"write {earlier['id']} lost the answer to its POST, and no {made} made since "
            f"is the one it made; Notion may not list a {made} that fresh yet: retry not "
            f"before {math.ceil(wait)} s from now with the same idempotency_key"
        )
    journal.again(ahead_s())
    return send()


# The columns of a row that say whose call it is of (`Journal.by_this_call`).
_CALLED_BY = ("caller", "profile", "profiles_sha", "peer_uid")

# The key of `after_json` a closed row holds once its bodies are gone past
# [sync] writes_keep_days (`trim_past_keep`): when they went. Such a row has no
# revert (`past_keep`).
PAST_KEEP = "past_writes_keep_days"
# Of `after_json`, what a row keeps past the keep: ids, no body, that a call with
# the key of a done row answers again (`retry_keyed`), that no request of it went, and how far
# the clock was, by which a look of another write tells whether a `failed` row with no key may
# have made what it found (`open_before`). Not `CLOCK_AHEAD_AGAIN`: a row with a key that is not
# done is not trimmed (`_TRIMMABLE`), and one that says it and has none lost the key as Notion
# refused its last request, or it was not sent: no look goes by such a row (`WITHOUT_OUTCOME`).
_KEPT_PAST_KEEP = ("comment_id", "discussion_id", "block_id", "not_as_asked", UNSENT,
                   CLOCK_AHEAD)
# The key of the row of an attach_file into a files property that says its file was told by
# its name alone, its answer lost: a person may have put it there (`attach_repeat`).
BY_NAME = "by_name"
# The key of the row of an attach_file whose `file` block went with the name of the file, so
# has that one and never the one Notion made of it for the upload (`attach_repeat`).
SENT_NAMED = "sent_named"
# And of an attach_file, what a call with the same file asks Notion by where the row was
# left without an outcome (`attach_repeat`), and whether it is to: one interrupted before its
# request went is closed as one that may have landed. Of that write alone: a `name` in the row
# of another may be what it wrote.
_KEPT_OF_A_FILE = (*_KEPT_PAST_KEEP, "upload_id", "name", "property", "path_hash", "namesakes",
                   BY_NAME, SENT_NAMED)
# Rows a transaction of `trim_past_keep` takes: the writer's lock is held that
# long, and the daemon's writes wait.
TRIM_BATCH = 500
# A closed row: what became of its call is known.
_CLOSED = f"state NOT IN ('pending', '{UNKNOWN}')"


def says(key: str) -> str:
    """What the `after_json` of a row holds under `key`, as SQL; NULL where it is no JSON:
    `json_extract` alone fails the whole statement for one such row."""
    return f"CASE WHEN json_valid(after_json) THEN json_extract(after_json, '$.{key}') END"


# Closed rows created and ended before the cut that still hold a body, after the row
# (`created_at`, `id`) the last batch ended on: a write begun long ago may have been ended
# by a later call (`Journal.take`). `created_at < ?` says nothing more, but where the clock was
# set back since: it bounds the part of the index that is read. A row with a key that is not done
# is left whole: a call with its key takes it up again (`retry_keyed`).
_TRIMMABLE = (
    "SELECT id, created_at, after_json, op FROM writes WHERE created_at < ? "
    "AND finished_at < ? "
    f"AND (created_at, id) > (CAST(? AS TEXT), ?) AND {_CLOSED} "
    "AND (idempotency_key IS NULL OR state = 'done') "
    f"AND (before_json IS NOT NULL OR (after_json IS NOT NULL AND {says(PAST_KEEP)} IS NULL)) "
    "ORDER BY created_at, id LIMIT ?"
)
# The row as it was read, by its bytes (`db.rows_read`), and still closed: a row taken up
# since (`Journal.take`) may be `pending` again, or its `after_json` changed; then it waits.
_TRIM = ("UPDATE writes SET before_json = NULL, after_json = ? WHERE id = ? "
         f"AND CAST(after_json AS BLOB) IS CAST(? AS BLOB) AND {_CLOSED}")


def trim_past_keep(conn: sqlite3.Connection, older_than: str, now: str) -> int:
    """Take the bodies out of the closed rows created and ended before `older_than`:
    `before_json` goes, `after_json` keeps the ids of `_kept` and says when
    (`PAST_KEEP`); the rest of the row stands. A row left `pending` or `unknown`
    is never touched, nor one with a key that a call may take up again. The rows are found outside the writer's lock, and written
    in transactions of `TRIM_BATCH` rows; one stopped between them leaves whole
    rows, and the next call goes on where it stopped. How many rows changed."""
    total, at = 0, ("", 0)
    while True:
        found = db.rows_read(conn, _TRIMMABLE, (older_than, older_than, *at, TRIM_BATCH))
        if found:
            with write.transaction(conn):
                for rid, _created, after, op in found:
                    total += conn.execute(
                        _TRIM, (canonical_json(_kept(op, after, now)), rid, after)).rowcount
        if len(found) < TRIM_BATCH:
            return total
        at = (found[-1][1], found[-1][0])


def says_no_more(row: sqlite3.Row) -> bool:
    """Whether what the revert `row` did is lost with its `after_json`: spoiled in the file, left
    as `null` by a start since (`rewrite.spoiled_write`), or none where every revert of a body
    that ended so keeps one: done, or with the version of the body it left. One refused before its
    first request, by an older daemon, has none and says all by that; so does one done that has
    nothing to keep, of a `create_view`: it has no revert, and no other asks this of it."""
    if row["after_json"] is not None:
        return object_of(row["after_json"]) is None
    return row["state"] == "done" or row["version_after"] is not None


def before_of(row: Mapping[str, Any] | sqlite3.Row) -> Any:
    """`before_json` of a row of the journal parsed, None where it has none or it cannot be
    read (`read_json`): the state before is lost then, and no refusal sends to it."""
    try:
        return read_json(row["before_json"] or "null")
    except ValueError:
        return None


# What a row holds from before its write and from after it, as `list_writes` names it for the
# reader of a refusal.
ROW_BEFORE = "the row's `before`"
ROW_AFTER = "the row's `after`"
# The way on where what a write changed is lost (`lost_before`).
BRING_BACK = "bring it back from the page history in Notion"


def lost_before(write_id: int, what: str = "the body") -> str:
    """What the refusal of a revert says where the row of the write does not hold `what` from
    before it, or it cannot be read (`before_of`): no way by that row follows."""
    return (f"{what} before write {write_id} is lost: its journal row says nothing of it, for "
            "what it held could not be read")


# The reverses that put a page or a database in the trash, or take it out: what each does.
_BY_TRASH = {"trash_page": "trash it", "trash_database": "trash it",
             "restore_page": "bring it back", "restore_database": "bring it back"}


def all_the_same(reverse: str, target: str) -> str:
    """The way on from a refused revert that `reverse` was to carry out on the page `target`,
    or on the database of the collection `target`: the tool that does it all the same."""
    asked = {"trash_page": f"page_id={target} with expected_version from query",
             "restore_page": f"page_id={target}"}.get(reverse, f"collection={target}")
    return f"to {_BY_TRASH[reverse]} all the same, {reverse} {asked}"


def changed_nothing(row: sqlite3.Row, reverse: str) -> str | None:
    """Of a write that `reverse` undoes, by its row: where it was to put a page or a database in
    the trash, or to take it out, and found it there, or out, already, the way to do by the tool
    what its revert would (`all_the_same`). Whoever put it there, it was not the write, and it
    has no revert. None of any other, and where the row does not say where the page or the
    database was."""
    if reverse not in _BY_TRASH:
        return None
    left_out = _BY_TRASH[reverse] == "trash it"  # the write was to leave it out of the trash
    if _said(row["before_json"]).get("in_trash") is not (not left_out):
        return None
    return all_the_same(
        reverse, row["target_id" if reverse.endswith("_page") else "collection"])


def moved_in_or_out(row: sqlite3.Row, reverse: str, what: str) -> None:
    """Refuse the revert, by `reverse`, of a write that found `what` as it was to leave it
    (`changed_nothing`)."""
    then = changed_nothing(row, reverse)
    if then is not None:
        there = "in" if before_of(row)["in_trash"] else "out of"
        raise Refused("invalid_value", f"write {row['id']} changed nothing: {what} was {there} "
                      f"the trash before it; nothing to revert; {then}")


def after_of(row: Mapping[str, Any] | sqlite3.Row) -> Any:
    """The object `after_json` of a row of the journal holds, {} where it says nothing (`_said`)."""
    return _said(row["after_json"])


# The row, those it undoes up to the write, and every revert below that one: what a revert goes
# by is in no other. A revert is told by `reverts`, which no other write has: its `op` may be no
# text that can be read (`db.rows_read`).
_CHAIN = """
WITH RECURSIVE undone(id) AS (
    SELECT ?
    UNION SELECT one.reverts FROM writes AS one JOIN undone ON one.id = undone.id
    WHERE one.reverts IS NOT NULL),
chain(id) AS (
    SELECT id FROM undone
    UNION SELECT one.id FROM writes AS one JOIN chain ON one.reverts = chain.id)
SELECT * FROM writes WHERE id IN (SELECT id FROM chain) ORDER BY id
"""


# Every row the chain of a write names, and those these name: in a journal nobody spoiled, the
# chain.
_NAMED = """
WITH RECURSIVE named(id) AS (
    SELECT ?
    UNION SELECT one.id FROM writes AS one JOIN named ON one.reverts = named.id
    UNION SELECT one.reverts FROM writes AS one JOIN named ON one.id = named.id
    UNION SELECT one.reverted_by FROM writes AS one JOIN named ON one.id = named.id)
SELECT * FROM writes WHERE id IN (SELECT id FROM named)
"""


def chain_of(conn: sqlite3.Connection, write_id: int) -> list[sqlite3.Row]:
    """The rows of the write `write_id` is, or in the end undoes, and of every revert below
    that write, the first made first."""
    return db.rows_read(conn, _CHAIN, (write_id,))


@contextmanager
def chain_aside(conn: sqlite3.Connection, write_id: int) -> Iterator[sqlite3.Connection]:
    """The rows a revert of write `write_id` goes by (`_NAMED`) as they stand, in a journal of
    their own in memory: what is written there the journal never holds. Its columns are of no
    type, so that a cell is there what it was read as, a spoiled one too."""
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as aside:
        aside.row_factory = sqlite3.Row
        columns = [column[1] for column in conn.execute("PRAGMA table_info(writes)")]
        aside.execute(f"CREATE TABLE writes({', '.join(columns)}, PRIMARY KEY (id))")
        aside.executemany(f"INSERT INTO writes VALUES ({', '.join('?' * len(columns))})",
                          map(tuple, db.rows_read(conn, _NAMED, (write_id,))))
        yield aside


def row_of(conn: sqlite3.Connection, write_id: int) -> sqlite3.Row | None:
    """The row of write `write_id`; None where there is none."""
    if not 0 < write_id <= ROW_ID_MAX:
        return None
    return next(iter(db.rows_read(conn, "SELECT * FROM writes WHERE id = ?", (write_id,))), None)


def _said(held: str | None) -> dict[str, Any]:
    """The `before_json` or the `after_json` of any row, one spoiled too: {} where it is no
    JSON or no object."""
    return object_of(held) or {}


def _kept(op: str, after: str | None, now: str) -> dict[str, Any]:
    """What the `after_json` of a row of `op` is once its bodies are gone."""
    held = _said(after)
    keys = _KEPT_OF_A_FILE if op == "attach_file" else _KEPT_PAST_KEEP
    return {**{k: held[k] for k in keys if k in held}, PAST_KEEP: now}


def past_keep(row: sqlite3.Row) -> bool:
    """Whether the row's bodies are gone past [sync] writes_keep_days."""
    return PAST_KEEP in _said(row["after_json"])


# The sync_meta key of the last row of `writes` the scrub went through.
# `writes.id` has no AUTOINCREMENT: an id is reused only once the rows above
# it are deleted. Whatever comes to delete rows of `writes` resets this mark,
# or the table moves to AUTOINCREMENT, or a reused id is never scrubbed.
SCRUBBED_THROUGH = "journal.scrubbed_through"
# The largest id a row can have: SQLite takes no larger number.
ROW_ID_MAX = 2**63 - 1


def scrub_signed_links(conn: sqlite3.Connection,
                       stop: threading.Event | None = None) -> int:
    """Take the signed links of files Notion hosts out of the rows an older
    daemon wrote, as `strip_record` keeps them now; return how many rows changed.
    Only the rows written since the last scrub are read: it marks the last row
    it went through (`SCRUBBED_THROUGH`), so a row an older daemon writes after
    a downgrade is scrubbed at the next start. The mark moves with each batch, in
    its transaction: run again, or after a `stop` half way, it ends the same, and a
    row already scrubbed is not read again. A mark that is no number, or one no row it went
    through could have (below 0, past the last), says nothing: the scrub goes from the first
    row. The daemon runs it before it writes anything else."""
    mark = conn.execute("SELECT value FROM sync_meta WHERE key = ?",
                        (SCRUBBED_THROUGH,)).fetchone()
    try:
        through = int(mark[0]) if mark else 0
    except ValueError:
        through = 0
    last = conn.execute("SELECT MAX(id) FROM writes").fetchone()[0] or 0
    if not 0 <= through <= last:
        through = 0

    def marked(_changed: list[int], through: int) -> None:
        db.set_meta(conn, SCRUBBED_THROUGH, str(through), db.utc_now())

    columns = ("before_json", "after_json")
    linked = " OR ".join(f"{c} LIKE '%expiry_time%' OR {c} LIKE '%\"url\"%'" for c in columns)
    return rewrite(conn, "writes", columns, linked, strip_record, marked,
                   after=through, stop=stop, spoiled=spoiled_write)


@contextmanager
def sweep_after(conn: sqlite3.Connection) -> Iterator[None]:
    """Around the request that puts a page outside databases, or a database, in the trash or
    takes it out: the pages under it go and come with it, and search gives none of them as
    edited. Once it landed, or its outcome is not known (`Unknown`), the pages outside
    databases are to be swept (`write.note_sweep`). A database busy or locked is logged, not
    raised: the write is told as it ended, and the daily sweep is left."""
    def note() -> None:
        try:
            with write.transaction(conn):
                write.note_sweep(conn, db.utc_now())
        except sqlite3.OperationalError:
            log.exception("no sweep of the pages outside databases could be asked for")

    try:
        yield
    except Unknown:
        note()
        raise
    note()


def _from_template(row: sqlite3.Row) -> bool:
    """Whether the write of `row` may have had Notion fill a template into its page. The row of
    a `create_page` says what template it makes the page from, None with none (`template`). One
    that does not say, of an older daemon, trimmed (`trim_past_keep`) or spoiled, may have: a
    body read a minute late is safe."""
    return row["op"] in _TEMPLATE_OPS and not (
        row["op"] == "create_page" and after_of(row).get("template", "unsaid") is None)


# The rows of `writes` whose write may have Notion still filling a template, as SQL, by the time
# of `_filled_by`.
_MAY_FILL = (f"(state = 'done' OR {WITHOUT_OUTCOME}) "
             "AND (state = 'pending' OR finished_at > ?)")


def _filled_by(now: datetime) -> str:
    """What a write applied that ended by then, Notion has filled into its page by `now`."""
    return db.stamp(now - timedelta(seconds=TEMPLATE_FILL_S))


def filling_until(conn: sqlite3.Connection, page_id: str) -> str | None:
    """Until when Notion may still fill the body of the page from a template, by the writes
    that applied one to it, or may have; None where that is over, or none did. This alone
    tells of that wait, whatever the queue says: there it is lost where the daemon stopped, or
    found the database busy, before it was queued, and once the page was in the trash, and is
    another time where the clock was set back since. A write whose end cannot be read
    (`ended_at`) puts nothing off, or it might for ever."""
    now = db.now_utc()
    ends = [now if row["state"] == "pending" else ended_at(row) for row in db.rows_read(
        conn, "SELECT op, state, finished_at, after_json FROM writes WHERE target_id = ? "
        f"AND {_MAY_FILL}", (page_id, _filled_by(now))) if _from_template(row)]
    # One that ended after now did by a clock set back since.
    ended = [min(end, now) for end in ends if end is not None]
    return db.stamp(max(ended) + timedelta(seconds=TEMPLATE_FILL_S)) if ended else None


def read_anew(conn: sqlite3.Connection, page_id: str) -> None:
    """The sync's copy of the page's body is read anew before any other
    (`body_queue.refresh`), once Notion had time to fill a template into it
    (`filling_until`). Inside the caller's transaction, the write's own row ended in it or
    before."""
    body_queue.refresh(conn, page_id, db.utc_now(), filling_until(conn, page_id))


def read_behind(conn: sqlite3.Connection, page_id: str, version: str) -> None:
    """The sync's copy of the page's body is read anew where it is not at `version`, the one
    Notion was just read at (`body_queue.behind`), as `read_anew` does: once Notion had time to
    fill a template into it. Inside the caller's transaction."""
    body_queue.behind(conn, page_id, version, db.utc_now(), filling_until(conn, page_id))


def queue_first(conn: sqlite3.Connection, data_source_ids: Iterable[str], now: str) -> int:
    """`body_queue.first` of the pages of these data sources; how many. One that Notion may
    still fill from a template (`filling_until`) waits for it: `[bodies]` may be turned on, or a
    lost queuing be found, within that minute. Inside the caller's transaction; run again, it
    changes none."""
    queued = body_queue.first(conn, data_source_ids, now)
    ops = ", ".join("?" * len(_TEMPLATE_OPS))
    for (page_id,) in db.rows_read(
            conn, f"SELECT DISTINCT target_id FROM writes WHERE op IN ({ops}) "
            f"AND {_MAY_FILL} "
            "AND target_id IN (SELECT page_id FROM body_queue WHERE reason = 'first')",
            (*_TEMPLATE_OPS, _filled_by(db.now_utc()))):
        if filling_until(conn, page_id) is not None:
            read_anew(conn, page_id)
    return queued


def sweep_after_start(conn: sqlite3.Connection, swept_at: str) -> None:
    """Ask anew for the sweep the writes of earlier daemons asked for (`write.note_sweep`):
    a note is in memory alone, and went with its process. Once, where a write of
    `_CARRY_PAGES` that may have landed ended after `swept_at`, when the last sweep that read
    the whole list began, or so little before that search may not have listed what went with
    it yet. Where that sweep is stamped after now, the clock was ahead, and when it began is
    not known: any such write asks. One that ended after now is taken to have ended now, not
    to put off the sweep for those after it; one whose end cannot be read (`ended_at`) asks for
    none, and the daily sweep is left. Called after `close_stopped`, which ends the
    rows left `pending`."""
    now = db.now_utc()
    began = datetime.fromisoformat(swept_at)
    since = "" if began > now else db.stamp(began - timedelta(seconds=write.SEARCH_LAG_S))
    ends = [end for row in db.rows_read(
        conn, "SELECT state, finished_at FROM writes "
        f"WHERE op IN ({', '.join('?' * len(_CARRY_PAGES))}) "
        "AND state NOT IN ('refused', 'dry_run') AND finished_at > ?",
        (*_CARRY_PAGES, since)) if (end := ended_at(row)) is not None]
    if ends:
        with write.transaction(conn):
            write.note_sweep(conn, db.stamp(min(max(ends), now)))


def close_stopped(conn: sqlite3.Connection) -> int:
    """The rows earlier daemons left `pending` closed `unknown` (`STOPPED`): their
    write may have landed. Called once the write socket is this process's and
    before it takes a call (`WriteServer.start`): no other daemon takes writes on
    the database then, and no row of this process is pending yet; once more
    closes none. The body of a page such a write may have changed is queued with it to be
    read anew, as at the end of any write of a body (`body_write.then_queued`): Notion may
    not mark the page edited by it. So are the bodies of the pages above a page or a database
    that may have been made, moved, sent to the trash, brought back or given another title
    (`Journal.under`), with no request to Notion. The number closed."""
    with write.transaction(conn):
        stopped = db.rows_read(
            conn, "SELECT op, target_id, after_json FROM writes WHERE state = 'pending' "
            "ORDER BY id")
        conn.execute(
            f"UPDATE writes SET state = '{UNKNOWN}', reason = ?, finished_at = ? "
            "WHERE state = 'pending'", (STOPPED, db.utc_now()))
        for row in stopped:
            page_id = row["target_id"]
            for above in _above(row):
                read_anew(conn, above)
            if row["op"] in _BODY_OPS and page_id is not None:
                read_anew(conn, page_id)
    return len(stopped)


def _above(row: sqlite3.Row) -> list[str]:
    """The pages the `pending` row names as those whose bodies its write may have changed by
    what it did to the page or the database under them (`ABOVE`). What names no page is
    passed by: a spoiled row is ended as any other, or no daemon would start on it."""
    named = _said(row["after_json"]).get(ABOVE)
    return [p for p in named if is_id(p)] if isinstance(named, list) else []


def outcome_unknown(journal: Journal, exc: Unknown) -> dict:
    """The row of a write whose outcome is not known closed, and its refusal."""
    write_id = journal.end(UNKNOWN, reason="outcome_unknown")
    return refusal(
        "outcome_unknown",
        f"{exc}; write {write_id} may have landed: {journal.next_step()}",
        write_id,
    )


def revert_again(write_id: int) -> str:
    """The way on from a revert of the attach_file `write_id` whose outcome is not known."""
    return (f"revert write {write_id} again: it looks first whether the file is off the page, "
            "and takes it off only where it is not")


def target_name(kind: str | None) -> str:
    """The target of a row in words, by its `target_kind`."""
    return (kind or "page").replace("_", " ")


class Journal:
    """The `writes` row of one call."""

    def __init__(self, conn: sqlite3.Connection, *, arrived: float = math.inf,
                 **fields: Any) -> None:
        self._conn = conn
        self.id: int | None = None
        self._fields = fields
        # When the call came (`time.monotonic`): its client waits from there. A row written
        # beside that of the call is none's.
        self.arrived = arrived
        self.created_at: str | None = None
        # The row this call reverts: its own row's `reverts` when it opens, and
        # the reverted row's `reverted_by` when this one is done.
        self.reverts: int | None = None
        # What to do once the outcome is not known, where the target alone does not say it
        # (`next_step`).
        self.way_on: str | None = None
        # Whether the write sends a files property as a whole list that a file Notion hosts is
        # in or is lost by (`attach_field.FileList`, `PageWrites.carry_out`).
        self.sends_list = False
        # Whether pages or databases go to the trash, or come out of it, with the blocks
        # this write of a body is to put there or take out: asked for, not landed
        # (`body_write.then_queued`).
        self.carries_pages = False
        # The pages whose bodies the write changes by what it does to the page or the database
        # under them (`under`).
        self._above: set[str] = set()
        # A taken row keeps the time it ended, `unknown` or `failed`, until this
        # call sends a POST of its own.
        self.keeps_lost_at = False
        # A taken row as it was, `unknown` or `failed`, until this call sends a POST of its own:
        # none went after it ended (`held_to_asked`).
        self.lost: sqlite3.Row | None = None
        # Whether a request of the row went before this call took it up: all but
        # one a bug ended before any went (`UNSENT`).
        self.sent_before = False
        # Whose call a taken row was of when it was taken (`by_this_call`).
        self._was_by: dict[str, Any] = {}

    def next_step(self) -> str:
        """What to look at before a write whose outcome is not known is made again: its
        target, or, for one that makes a database or a view, whether it was made. An
        attach_file looks itself, and so does the revert of one (`way_on`). Nothing is read
        for it: it is said where the database fails too."""
        late = write_protocol.LATE_IN_FILES if self.sends_list else ""
        if self._fields.get("op") == "attach_file":
            return ("read the page; the same file sent again is looked for there first, and put "
                    f"there only where Notion says it is not{late}")
        if self.way_on is not None:
            return self.way_on + late
        what = target_name(self._fields.get("target_kind"))
        if what != "page" and self._fields.get("target_id") is None:
            return f"see whether the {what} was made before making it again"
        return write_protocol.look_first(what) + late

    def _made_from(self, ahead_s: float) -> datetime:
        """`made_from` of the open row. A row whose time cannot be read is never taken up
        (`refuse_unread_time`)."""
        (row,) = db.rows_read(
            self._conn, "SELECT id, created_at, after_json FROM writes WHERE id = ?", (self.id,))
        since = made_from(row, ahead_s)
        assert since is not None
        return since

    def look_from(self, ahead_s: float) -> datetime:
        """From when on what a request of the open row made is looked for, the clock `ahead_s`
        ahead of Notion's now (`clock_off`): by what the row keeps of it, by now, and by a
        right one, whichever is the earliest. To look too far back may end in `Ambiguous`
        (`held_to_asked`), where to look too little makes a second one."""
        return self._made_from(max(ahead_s, 0.0))

    def held_to_asked(self, found: dict, not_as_asked: list[str], ahead_s: float,
                      made: str) -> list[str]:
        """What `found`, the one candidate of the lost POST of the row, holds not as asked,
        where it may still be the one made: a person may have edited it since. Else it is
        `Ambiguous`, nothing is taken and nothing made. `ahead_s`: as `look_from` takes it.

        It may be one of before the call, of another program with the token, where only one of
        the clocks `look_from` goes by finds it: where the clock is ahead now, one a right
        clock would not have found, unless it is all as asked; where it is behind now, and was
        as the row was opened, any that such a clock would not.

        One that holds something not as asked and was made more than `LOOK_BACK` after the POST
        lost its answer is another's. When that was is not known where the POST is of this
        call (`lost`), or the row does not tell it (`earliest_end`). Notion gives the time of
        `found` cut to the minute, down: it was made no sooner."""
        at = datetime.fromisoformat(found["created_time"])
        if (not_as_asked or ahead_s < 0) and at < self._made_from(min(ahead_s, 0.0)):
            raise Ambiguous([found["id"]], made=made, not_as_asked=not_as_asked, before=True)
        lost_at = None if self.lost is None else earliest_end(self.lost, ahead_s)
        if not_as_asked and lost_long_before(lost_at, at):
            raise Ambiguous([found["id"]], made=made, not_as_asked=not_as_asked)
        return not_as_asked

    def may_be_of_before(self, found: dict) -> bool:
        """Whether `found`, taken for the one the lost POST of the row made (`held_to_asked`), may
        be one that another program with the token made before the call all the same: only a
        clock ahead now finds it, not a right one nor that the row tells of. The row's own is no
        different where the clock was ahead at the call and no answer had told of it yet. In a
        row this call opened itself (not by `take`), the clock of now is that of its opening."""
        return bool(self._was_by) and (
            datetime.fromisoformat(found["created_time"]) < self._made_from(0.0))

    def again(self, ahead_s: float) -> None:
        """The taken row, whose lost request made nothing, is `pending` again: its request goes
        now, by a clock `ahead_s` ahead of Notion's (`CLOCK_AHEAD_AGAIN`), in one UPDATE. An
        `after_json` that is no JSON stays as it is: `json_set` would fail the call."""
        with write.transaction(self._conn):
            self._conn.execute(
                "UPDATE writes SET state = 'pending', reason = NULL, finished_at = ?, "
                "after_json = CASE WHEN json_valid(after_json) THEN json_set(after_json, ?, ?) "
                "ELSE after_json END WHERE id = ?",
                (db.utc_now(), f"$.{CLOCK_AHEAD_AGAIN}", round(ahead_s), self.id))

    def take(self, row: sqlite3.Row) -> None:
        """Go on with a row an earlier call left open, instead of a row of its own."""
        self.id, self.created_at = row["id"], row["created_at"]
        self.keeps_lost_at = True
        self.lost = row
        self.sent_before = not says_unsent(row)
        self._was_by = {key: row[key] for key in _CALLED_BY}

    @contextmanager
    def by_this_call(self, client: NotionClient) -> Iterator[None]:
        """Whose call a taken row (`take`) is of, whichever write this call makes inside: that
        of the one whose request made what it is of, or may have. So it names this call while
        a request of it is on its way, should the daemon stop then, and stays so once Notion
        took it or its answer was lost, however a later one ends. Refused, a 429 too, or never
        sent, with none such before it, the request did nothing: the row is of the call it was
        of before, whose request may land yet; as it is where this call only finds what that
        one made. A row of its own names it from the start."""
        def named(by: Mapping[str, Any]) -> None:
            if self._was_by:
                self.update(**{key: by[key] for key in self._was_by})

        with client.telling(lambda: named(self._fields), lambda: named(self._was_by)):
            yield

    def let_by(self, profiles_sha: str | None) -> None:
        """The profile file the call was let by, or refused by, last, for its row, open or
        still to be opened. A taken row (`take`) names it once a request of this call goes
        (`by_this_call`)."""
        if self._fields.get("profiles_sha") == profiles_sha:
            return
        self.note(profiles_sha=profiles_sha)
        if self.id is not None and not self._was_by:
            self.update(profiles_sha=profiles_sha)

    def again_unsent(self, row: sqlite3.Row, ahead_s: float) -> bool:
        """Whether the taken row `row` (`take`) ended `failed` before any request of
        it went (`UNSENT`, `sent_none`): then it made nothing, and it is `pending`
        again, no longer saying so, in one UPDATE, so the call sends its request at
        once, with no look and no wait. No lost answer of it has a time a later one
        keeps."""
        if not ended_unsent(row):
            return False
        with write.transaction(self._conn):
            again = self._conn.execute(
                "UPDATE writes SET state = 'pending', reason = NULL, finished_at = ?, "
                "after_json = json_set(json_remove(after_json, ?), ?, ?) "
                "WHERE id = ? AND state = 'failed' "
                "AND json_type(after_json, ?) = 'true'",
                (db.utc_now(), f"$.{UNSENT}", f"$.{CLOCK_AHEAD_AGAIN}", round(ahead_s),
                 self.id, f"$.{UNSENT}"),
            ).rowcount
        if again:
            self.keeps_lost_at = False
        return bool(again)

    def send_again(self) -> None:
        """The taken row (`take`), whose lost request made nothing so far, is `pending`
        again: its request goes now, and a lost answer to it has a time of its own."""
        self.update(state="pending", reason=None)
        self.keeps_lost_at = False
        self.lost = None

    def not_landed(self) -> None:
        """The taken row (`take`), whose lost request this call, another request, found
        made nothing, ends `failed` `not_landed` and frees its key for this request:
        the journal holds no row until it opens its own, nor a lost answer of one."""
        self.close("failed", reason="not_landed", idempotency_key=None)
        self.id = None
        self.keeps_lost_at = False
        self.lost = None
        self.sent_before = False
        self._was_by = {}

    def under(self, *parents: Mapping[str, Any]) -> dict[str, Any]:
        """The write puts its page or database under `parents`, takes it from there, or gives
        it another title there, each as Notion names a parent: the body of a page among them
        names the pages and databases under it, by their titles in its version, so once the
        write landed, or may have, it is queued to be read anew with the end of the row
        (`close`). Notion marks that page edited when a page is made under it, and not when
        one goes to the trash, comes back or is moved (seen live); of a title and of a
        database it was not asked. A page whose body the sync
        does not keep is not queued (`body_queue.refresh`). One in a block (`block_id`) does
        not say whose body it is in: that page is found before the write is sent, where it can
        be (`write_place.Above`), and given here beside it. What the `after_json` of the row is
        to hold before the request goes, for the next daemon should this one stop
        (`close_stopped`); {} where no page is named."""
        self._above.update(p["page_id"] for p in parents if is_id(p.get("page_id")))
        return {ABOVE: sorted(self._above)} if self._above else {}

    def note(self, **fields: Any) -> None:
        """Fields of the row learnt along the way, written with it."""
        self._fields.update(fields)

    def open(self, state: str, **fields: Any) -> int:
        row = {**_spelled({**self._fields, **fields}), "state": state,
               "created_at": db.utc_now(),
               **({"reverts": self.reverts} if self.reverts is not None else {})}
        self.created_at = row["created_at"]
        if state != "pending":
            row["finished_at"] = row["created_at"]
        columns = ", ".join(row)
        with write.transaction(self._conn):
            cursor = self._conn.execute(
                f"INSERT INTO writes({columns}) VALUES ({', '.join('?' * len(row))})",
                tuple(row.values()),
            )
        assert cursor.lastrowid is not None
        self.id = cursor.lastrowid
        self.sent_before = False
        return self.id

    def open_unsent(self, **kept: Any) -> int:
        """Open the row `pending`, saying that no request of it has gone yet
        (`UNSENT`), beside what else its `after_json` is to keep."""
        return self.open("pending", after_json=canonical_json({**kept, UNSENT: True}))

    def sending(self, **learnt: Any) -> None:
        """A request of the write goes now: the row no longer says none has
        (`UNSENT`), whatever else its `after_json` keeps, and keeps `learnt` too.
        Written before the request, so a row that still says so sent none. One that keeps
        nothing yet, as that of a replace_body till it ends, keeps `learnt` from now on."""
        with write.transaction(self._conn):
            self._conn.execute(
                "UPDATE writes SET after_json = json_patch("
                "json_remove(COALESCE(after_json, '{}'), ?), ?) "
                "WHERE id = ? AND json_type(COALESCE(after_json, '{}')) = 'object'",
                (f"$.{UNSENT}", canonical_json(learnt), self.id))

    def sent_none(self) -> str | None:
        """The open row's `after_json` saying that no request of it went (`UNSENT`),
        whatever else it keeps, to end the row with: for a row with a key, none of
        whose requests went before this call took it up either; else None."""
        if self.sent_before or not self.keyed():
            return None
        kept: dict[str, Any] = next(map(after_of, db.rows_read(
            self._conn, "SELECT after_json FROM writes WHERE id = ?", (self.id,))), {})
        return canonical_json({**kept, UNSENT: True})

    def pending(self) -> bool:
        """Whether the row is open and still `pending`: no way out has ended it."""
        if self.id is None:
            return False
        row = self._conn.execute("SELECT state FROM writes WHERE id = ?",
                                 (self.id,)).fetchone()
        return row is not None and row[0] == "pending"

    def keyed(self) -> bool:
        """Whether the open row holds an idempotency key (a create_page's or an
        add_comment's)."""
        if self.id is None:
            return False
        return bool(self._conn.execute(
            "SELECT 1 FROM writes WHERE id = ? AND idempotency_key IS NOT NULL",
            (self.id,)).fetchone())

    def update(self, **fields: Any) -> None:
        """Write fields into the open row, its state left as it is. A text of a row that cannot
        be read (`db.rows_read`) goes back as the text it was."""
        fields = _spelled(fields)
        sets = ", ".join(f"{k} = CAST(? AS TEXT)" if isinstance(value, bytes) else f"{k} = ?"
                         for k, value in fields.items())
        with write.transaction(self._conn):
            self._conn.execute(
                f"UPDATE writes SET {sets} WHERE id = ?",
                (*fields.values(), self.id),
            )

    def close(self, state: str, **fields: Any) -> None:
        row = {**_spelled(fields), "state": state}
        if not (state == UNKNOWN and self.keeps_lost_at):
            row["finished_at"] = db.utc_now()
        # What tells a file from those of its name while the outcome is not known, no longer.
        may_be = state in ("done", UNKNOWN) or (state == "failed" and broke_once_sent(row))
        known = self.sends_list and state == "failed" and not may_be
        if known and row.get("after_json") is not None:
            row["after_json"] = canonical_json(
                {key: held for key, held in after_of(row).items() if key != "namesakes"})
        with write.transaction(self._conn):
            self._conn.execute(
                f"UPDATE writes SET {', '.join(f'{k} = ?' for k in row)}"
                f"{_NO_NAMESAKES if known and 'after_json' not in row else ''} WHERE id = ?",
                (*row.values(), self.id),
            )
            # A revert that leaves some of what it reverts for the next call
            # (`left`, the revert of an append) has not reverted it yet. A row still
            # `unknown`, a delete_blocks one block of which may go to the trash yet, is
            # closed: no revert of it looks for that block any more.
            if state == "done" and self.reverts is not None and not _left(fields):
                self._conn.execute(
                    "UPDATE writes SET reverted_by = ?, state = CASE state "
                    f"WHEN '{UNKNOWN}' THEN 'failed' ELSE state END WHERE id = ?",
                    (self.id, self.reverts)
                )
            for page_id in self._above if may_be else ():
                read_anew(self._conn, page_id)

    def end(self, state: str, **fields: Any) -> int:
        """Close the open row, or write the call's only row when none is open."""
        if self.id is None:
            return self.open(state, **fields)
        self.close(state, **fields)
        return self.id

    def dry_run(self, **answer: Any) -> dict:
        """End the row `dry_run` and give the call's answer: what the write would
        do (`answer`, in its order) after the keys every dry run answers with."""
        return {"ok": True, "dry_run": True, "write_id": self.end("dry_run"), **answer}

    def fail(self, exc: BaseException, *, sent: bool, **fields: Any) -> int:
        """End the row `failed` by what broke the call in the daemon, the one rule of
        its reason: once a request of the write was `sent`, `landed_then_failed`, for
        it may have landed and a revert must not take it for one that did not; before,
        the type of the error."""
        return self.end("failed", reason=landed_then_failed(exc) if sent
                        else type(exc).__name__, **fields)

    @contextmanager
    def failed_once_sent(self) -> Iterator[None]:
        """The part of a write after its request landed. A read of Notion that fails in it
        (`Failed`) is raised `Unknown`, the row left open for the one that ends it so
        (`outcome_unknown`): `failed` would say that the write did not land. Whatever else
        breaks it, a bug of ours or a stop, ends the row by `fail` and is raised."""
        try:
            yield
        except Failed as exc:
            raise Unknown("Notion took the write, and a read after it failed "
                          f"({exc.message})") from None
        except BaseException as exc:
            self.fail(exc, sent=True)
            raise


_NO_NAMESAKES = ", after_json = json_remove(after_json, '$.namesakes')"


def _spelled(fields: dict[str, Any]) -> dict[str, Any]:
    """The fields of a row as the journal keeps them: `before_json` and `after_json`
    with no more of a person than `strip_record` leaves, whichever write made them, and
    `target_id` as the API spells an id, however the request spelled it:
    `list_writes` compares it as it is stored."""
    fields = {key: canonical_json(strip_record(json.loads(value)))
              if key in ("before_json", "after_json") and value and '"user"' in value
              else value for key, value in fields.items()}
    target = fields.get("target_id")
    if not isinstance(target, str):
        return fields
    return {**fields, "target_id": canonical_or_same(target)}


def says_unsent(row: sqlite3.Row) -> bool:
    """Whether a row says that no request of it went (`UNSENT`): what is not true there says
    nothing of it, and one may have."""
    return after_of(row).get(UNSENT) is True


def ended_unsent(row: sqlite3.Row) -> bool:
    """Whether the row ended `failed` before any request of it went: it made nothing."""
    return row["state"] == "failed" and says_unsent(row)


def _left(fields: dict[str, Any]) -> bool:
    """Whether a row's `after_json` among `fields` names blocks left to trash."""
    after = after_of({"after_json": None, **fields})
    return isinstance(after, dict) and bool(after.get("left"))


def read(call: Callable[[str], Any], oid: str, *, unreadable_none: bool = False) -> Any:
    """One read of Notion for a write; its failure ends the call `failed`
    (`notion_error`, or `sync_down` when the daemon stops). With `unreadable_none`
    a 403 or 404 — the integration cannot read it — is None instead."""
    try:
        return call(oid)
    except NotionHTTPError as exc:
        if unreadable_none and exc.status in REFUSED:
            return None
        raise failure(exc) from None
    except (RateLimited, NotionUnavailable, NotionIncomplete, Stopped) as exc:
        raise failure(exc) from None


def failure(
    exc: NotionHTTPError | RateLimited | NotionUnavailable | NotionIncomplete | Stopped,
) -> Failed:
    """What a request Notion refused, or that was never sent, ends a call as: the
    one mapping of the daemon's reads and writes. A write's lost answer
    (WriteUncertain) is its caller's to look into."""
    if isinstance(exc, NotionHTTPError):
        return Failed("notion_error", notion_error(exc), exc.status, kept=_refusal(exc))
    if isinstance(exc, RateLimited):
        return Failed("notion_error", f"rate_limited: {exc}")
    if isinstance(exc, Stopped):
        return Failed("sync_down", "the daemon is stopping")
    if isinstance(exc, NotionIncomplete):
        return Failed("notion_error", str(exc), answered=True)
    return Failed("notion_error", str(exc), reached=exc.reached, cut_off=not exc.reached)


@contextmanager
def as_failures() -> Iterator[None]:
    """A request of a write sent inside that Notion refuses, or that is never sent, ends the
    call as `failure` says. A lost answer (WriteUncertain) goes on to the caller."""
    try:
        yield
    except (NotionHTTPError, RateLimited, NotionUnavailable, Stopped) as exc:
        raise failure(exc) from None


def of_the_next(said: str) -> str:
    """The words of a failure (`failure`) that ends a call once part of it landed. "not
    sent" is of the last request alone, and beside what landed would be read of the call:
    it is said of the next request."""
    unsent = NotionUnavailable.PREFIX + NOT_SENT
    if not said.startswith(unsent):
        return said
    return (f"{NotionUnavailable.PREFIX}the next request was {NOT_SENT}"
            f"{said.removeprefix(unsent)}")


@contextmanager
def once_sent() -> Iterator[None]:
    """A look taken once a request of the write has gone: what it refuses ends the
    call `failed`, never `refused`, which says that nothing was sent. A bug of ours in
    it is logged and ends the call too (`LookBroke`): the caller knows what became of
    the request before."""
    try:
        yield
    except Refused as exc:
        raise Failed(exc.code, exc.message) from None
    except (Failed, Unknown, Ambiguous):
        raise
    except Exception as exc:
        log.exception("a write's look before its request, or after a lost answer, failed "
                      "in the daemon")
        raise LookBroke(exc) from exc


@contextmanager
def before_repeat(client: NotionClient, look: Callable[[], object], *,
                  also: bool = False, since: int | None = None,
                  last: Callable[[], object] | None = None) -> Iterator[None]:
    """`look` taken before each time a write sent inside is sent again after a 429
    (`NotionClient.before_repeat`, `since` and `last` as there), with `also` after the look
    declared around it; what stops the write is `Failed` (`once_sent`)."""
    def stops(take: Callable[[], object]) -> Callable[[], None]:
        def taken() -> None:
            with once_sent():
                take()
        return taken

    with client.before_repeat(stops(look), also=also, since=since,
                              last=None if last is None else stops(last)):
        yield


def found_changed(exc: Failed | Unknown) -> bool:
    """Whether what ended a write once a request had gone is what a look at the page
    found: the page not where it was, or not as it was read. Not a failure of Notion's,
    a stop or a bug of ours, nor a body cut by the trash, which does not say what is in it."""
    return isinstance(exc, Failed) and not isinstance(exc, (LookBroke, CutByTrash)) \
        and exc.code not in ("notion_error", "sync_down")


def look_failed(exc: Failed, lost: str | None) -> Failed | Unknown:
    """What a look at the page once a request has gone ends the call as, `lost` the
    reason an answer to it was lost (None: none was): `exc`, where it found the page
    changed or no answer was lost; unknown, where it could not be taken."""
    if lost is None or found_changed(exc):
        return exc
    return Unknown(f"the answer to the write was lost ({lost}) and the page could not be "
                   f"read to see whether it landed ({exc.message})")


def whether_landed(sent: bool, before: bool, said: str, what: str) -> bool:
    """Whether a write whose answer was lost landed, by its target read since: one that
    holds all that was `sent`, it did; one that holds all it held `before`, it did not.
    One that holds neither tells nothing, for someone edited it meanwhile: Unknown.
    `said`: what became of the write; `what`: the target, in words."""
    if sent or before:
        return sent
    raise Unknown(f"{said}; {what} is neither as it was nor as the write leaves it, so "
                  "someone may have edited it meanwhile")


def landed_after(stop: Failed | Unknown, lost: str | None,
                 look: Callable[[str], T | None], as_it_was: Failed | None = None) -> T:
    """What a write ends as whose last request ended in `stop` (a 429 waited out to
    the last, a refusal, a look before the repeat that stops it), `lost` the reason
    the answer to an earlier request of it was lost (None: none was). With none
    lost, `stop`. Else that request may have landed late, and the last one too:
    `look(lost)` reads once more whether the write is there, and gives what it
    read where it is, the write done, or None: `as_it_was`, else `stop`. A look that
    cannot be taken leaves the outcome unknown (`look_failed`), and so does one that
    raises Unknown (`whether_landed`), and the answer names `stop` too; a `stop`
    unknown stays so.
    Called as the error `stop` was made of is handled: that one is not shown with it."""
    if lost is None or isinstance(stop, Unknown):
        raise stop from None
    try:
        with once_sent():
            found = look(lost)
    except (Failed, Unknown) as exc:
        ended = look_failed(exc, lost) if isinstance(exc, Failed) else exc
        if isinstance(ended, Unknown):
            ended = Unknown(f"{ended}; what stopped the write when it was to be sent again: "
                            f"{stop.code}: {stop.message}")
        raise ended from None
    if found is None:
        raise as_it_was or stop from None
    return found


@dataclass(frozen=True)
class NotLanded:
    """What `send_write` gives when every request of a write lost its answer and the
    read after the last found the target as it was: `lost`, the reason the last answer
    was lost."""

    lost: str


def _nothing(*_args: object) -> None:
    """No look, nothing told."""


def send_write(
    send: Callable[[], T],
    landed: Callable[[str], T | None],
    *,
    times: int,
    again: Callable[[], object] = _nothing,
    late: Callable[[str], T | None] | None = None,
    going: Callable[[], object] = _nothing,
    stopped: Callable[[Failed | Unknown], object] = _nothing,
    unavailable_late: bool = False,
) -> T | NotLanded:
    """A write's request sent, and sent again: look, send, landed, and the guard against
    a repeat that lands twice. Not every request comes this way: one whose lost answer is
    settled otherwise (a page made or moved, a template, a comment, blocks appended, a
    block updated, a file put on a page) is sent by the module that settles it.

    `send` sends the request once and gives what it answered. `going` is told before
    each request goes, and `again` is the look taken before each one past the first: a
    look that does not pass stops the write. After an answer lost, `landed(lost)` reads
    the target: what it read where the write is there (done), None where the target is
    as it was (the request goes once more, `times` in all), and it raises where it tells
    neither. Once every answer was lost and the last read found nothing, NotLanded.

    A request that ends otherwise than answered after an answer was lost may have landed
    late, past the read (`landed_after`, by `late`, else `landed`): a refusal of Notion's,
    a 429 waited out to the last, a look that stops it — the last two telling `stopped`
    what stopped it where the write landed all the same — and, with `unavailable_late`,
    Notion unavailable. Without it Notion unavailable, as the daemon stopping, leaves the
    outcome unknown once an answer was lost; with none lost, each ends the write as what
    it is (`failure`). Notion unavailable is of the last request alone, "not sent" too:
    once an answer was lost the write ends in words that tell the two apart."""
    look_late = landed if late is None else late
    lost: str | None = None
    for attempt in range(1, times + 1):
        going()
        try:
            if attempt > 1:
                again()
            return send()
        except WriteUncertain as exc:
            lost = exc.reason
        except NotionHTTPError as exc:
            return landed_after(failure(exc), lost, look_late)
        except (RateLimited, Failed) as exc:  # Failed: a look before it was sent
            if isinstance(exc, Failed) and lost is None:
                raise  # nothing may land late: the stop as it was made, its cause kept
            stop = failure(exc) if isinstance(exc, RateLimited) else look_failed(exc, lost)
            late_found = landed_after(stop, lost, look_late)
            stopped(stop)
            return late_found
        except NotionUnavailable as exc:
            if lost is None:
                raise failure(exc) from None
            first = f"the answer to the write was lost ({lost})"
            not_again = f"it could not be sent again: {exc.reason.removeprefix(NOT_SENT)}"
            if not unavailable_late:
                raise Unknown(f"{first}; {not_again}") from None
            return landed_after(
                Failed("notion_error", not_again), lost, look_late,
                Failed("notion_error", f"{first} and the write did not land when last read; "
                                       f"{not_again}"))
        except Stopped as exc:
            raise look_failed(failure(exc), lost) from None
        found = landed(lost)
        if found is not None:
            return found
    assert lost is not None, "times must be at least 1"
    return NotLanded(lost)


def by_type(exc: BaseException) -> str:
    """The failure of a look at Notion, for the words of an outcome not known: its type,
    its text and what to do about it (`advised`)."""
    return advised(f"{type(exc).__name__}: {exc}", exc)


def notion_error(exc: NotionHTTPError) -> str:
    """The refusal in words (`_refusal`), and what to do where there is advice (`advised`)."""
    said = _refusal(exc)
    # The advice goes on after Notion's words.
    return advised(said.removesuffix(".") if exc.advice else said, exc)


def _refusal(exc: NotionHTTPError) -> str:
    """`HTTP 400 code: Notion's words`; a part Notion did not send is left out, and words
    past `_WORDS_MAX` are cut: Notion may list every value it would have taken, tens of
    kilobytes of them."""
    text = f"HTTP {exc.status}" + (f" {exc.code}" if exc.code else "")
    words = exc.message or ""
    words = cut(words, _WORDS_MAX)
    return text + (f": {words}" if words else "")


def forbidden(name: Any, profile: Profile, collection: str, level: str) -> str:
    text = f"profile {name!r} has no {level} on {collection!r}"
    pages = [scope for scope in profile.scopes(level) if scope.startswith(PAGE_PREFIX)]
    if pages:
        text += (
            "; " + ", ".join(repr(scope) for scope in pages)
            + " covers pages outside databases only, not the rows of a collection"
        )
    return text


class EarlierLevel(Refused):
    """The refusal of a level the write went by before it found it needs another too, looked at
    again with that one (`Places.held`): it names the level that lacks, and is told as it is."""


def allow(profile: Profile, level: str, collection: str) -> None:
    """Refused `forbidden` unless the profile covers the collection at `level`."""
    if not profile.covers(level, collection):
        raise Refused("forbidden", forbidden(profile.name, profile, collection, level))
