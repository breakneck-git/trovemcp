"""The protocol of writes between the MCP server and the sync daemon, with no
input or output of its own: what one call may spend on requests to Notion (the
budget both sides keep), the form of a message on the write socket, its limits,
the keys each operation the daemon reads takes, and the words both sides say of
a create or a comment whose answer is lost. The server's side is `write_access`, the daemon's
`sync.write_socket` and `sync.writes`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Literal

from trove.tool_names import LIST_COMMENTS, LIST_WRITES
from trove.write_base import Refused

# How long the server waits for the daemon's answer to a call: longer than the call's
# own requests may take (`CALL_SECONDS_MAX`), for those of other calls go between them.
# A version before waited 120 s.
ANSWER_TIMEOUT_S = 180.0
# What one request to Notion takes the daemon, measured on a live workspace with
# the sync running beside it (one request at a time goes through the client, and
# each waits for its answer); the worst of the usual run is taken:
# a GET of the children of a block, 0.59-0.77 s;
GET_COST_S = 0.77
# a PATCH appending up to 100 blocks, 1.9-2.5 s (one of 0.8 s and one of 4.0 s
# outside that run);
PATCH_COST_S = 2.5
# and what one of many bytes takes over that: 100 blocks of 191 KB to 512 KB were
# written in 3.6-4.9 s. None between the short ones and 191 KB was measured: one of more
# than LONG_PATCH_BYTES is reckoned long.
LONG_PATCH_BYTES = 100_000
LONG_PATCH_MORE_S = 2.4
# a DELETE of a block to the trash, 0.54-0.62 s alone, about 0.83 s over a long
# run of them (128 DELETEs in 105-110 s), with a margin.
DELETE_COST_S = 0.85
# What is left of the wait for all else in a call.
ANSWER_MARGIN_S = 20.0
# What the requests to Notion of one call of a client may take, each at its price: no
# more than a server of a version before waits for, the margin off.
CALL_SECONDS_MAX = 100.0
# The most times its price a request is reckoned to take beside others (`past_answer`):
# another call with no pause between its requests takes every second turn.
SLOWED_MAX = 2.0
# The requests to Notion of one live read for a client (`sync/body_read.py`).
CALL_GETS_MAX = round(CALL_SECONDS_MAX / GET_COST_S)


def call_seconds(gets: int, patches: int = 0, deletes: int = 0, *, long: int = 0) -> float:
    """What these requests to Notion take, each at its price; `long` of the `patches` are
    of more than LONG_PATCH_BYTES."""
    return (gets * GET_COST_S + patches * PATCH_COST_S + long * LONG_PATCH_MORE_S
            + deletes * DELETE_COST_S)


def trashes_max() -> int:
    """The most blocks one call could send to the trash, its DELETEs alone."""
    return int(CALL_SECONDS_MAX // DELETE_COST_S)


def over_budget(
    seconds: float, waited: float, again: float,
) -> Literal["body_too_large", "busy"] | None:
    """None when requests of `seconds` fit in one call that spent `waited`
    seconds before its first (its turn behind another write, the checks before
    it); otherwise the refusal: `busy` when the wait took what they need, and
    `body_too_large` when they pass a call that waits for nothing too. `again`: what of
    `waited` that one spends as well, reading where the page is and what is above it:
    made again, the call would be refused again."""
    if seconds + waited <= CALL_SECONDS_MAX:
        return None
    return "busy" if seconds + again <= CALL_SECONDS_MAX else "body_too_large"


def past_answer(spent: float, left: float, slowed: float) -> bool:
    """Whether a call that has spent `spent` seconds, with requests of `left` seconds at
    their prices still to send, would end past the wait for its answer, the margin off.
    `slowed`: how many times its price what it has read took, the requests sent again left
    out (after a 429, a 529, another 5xx or a network error): each failed try and the wait
    after it are in `spent` alone, for they say nothing of the requests after them.
    Taken as no less than 1, and no more than `SLOWED_MAX`: nor does one slow answer in a
    short read."""
    slowed = min(max(slowed, 1.0), SLOWED_MAX)
    return left * slowed > answer_left(spent)


def too_late(spent: float, lost: float, usual: float, after: float, slowed: float,
             look: float = 0.0) -> bool:
    """Whether a write about to go, `spent` seconds into its call, would be answered after
    the wait for it, where the same call made again would not: refused where it would be
    too, a call would be refused each time. So it is where the write alone does not fit,
    but for a call whose requests so far take as long at their prices (`usual`, in
    seconds); and where the write with the reads `after` it, of so many seconds at their
    prices, does not fit at the pace `slowed` (`past_answer`), and would had the call not
    `lost` so many of `spent`: on its turn behind other writes, on requests sent again, and on
    what the write goes by read once more for the wait before one. `look`: that read is still
    to come, before the write, so many seconds at their prices."""
    if past_answer(spent, PATCH_COST_S, 1.0) and not past_answer(usual, PATCH_COST_S, 1.0):
        return True
    left = PATCH_COST_S + after
    return past_answer(spent, left + look, slowed) \
        and not past_answer(spent - lost, left, slowed)


def answer_left(spent: float) -> float:
    """How many seconds a call that has spent `spent` still has to answer in, the margin
    off; below 0 where it has none."""
    return ANSWER_TIMEOUT_S - ANSWER_MARGIN_S - spent


# The most characters of JSON the items of one answer of query or list_views, or the rows
# of one of list_writes, take: past it the answer stops sooner and says where to go on.
# The first item comes whatever its size.
ANSWER_CHARS_MAX = 100_000
# An answer is one line; the daemon's are far shorter than this.
MAX_ANSWER = 16 << 20


# The most characters of JSON a `before` or `after` takes in the list of writes;
# a longer one is left out and named, and comes whole with the row's `id`.
WRITE_VALUE_CHARS_MAX = 2000
# The largest file an upload takes: Notion takes one past 20 MiB only in parts.
UPLOAD_MAX = 20 << 20
# What the daemon says when it is ready for the bytes of the file an attach_file described:
# they come after it as they are, and its answer after them. A call it refuses, or carries
# out without them (a dry run), is answered at once.
GO = {"go": True}
# The longest line the daemon reads as a request, its newline counted.
MAX_REQUEST = 1 << 20


def json_line(message: Mapping[str, Any]) -> bytes:
    """A message of the write socket as it crosses, either way: one JSON object
    on one line."""
    return json.dumps(message, ensure_ascii=False).encode() + b"\n"


def request_line(request: Mapping[str, Any]) -> bytes:
    """A request as its line (`json_line`); Refused where a text of it holds half of a
    character, which JSON can spell and UTF-8 cannot: neither the socket, the database nor
    Notion takes it. Both sides hold a request to it, the daemon whoever sent it."""
    try:
        return json_line(request)
    except UnicodeEncodeError as exc:
        before = exc.object[max(exc.start - 40, 0):exc.start]
        raise Refused("invalid_value", "the request holds half of a character (a surrogate "
                      f"with no pair, as a text cut inside an emoji leaves) after {before!r}: "
                      "nothing was done") from None


def no_operation(op: Any) -> str:
    """How a daemon refuses an operation it does not know: a server of a later version
    tells it by these words."""
    return f"no operation {op!r}"


def takes_no(what: Any) -> str:
    """How keys that `what` does not have are refused, before their names. A server sends a
    daemon those of its own version alone, so of an operation the words say that the daemon is
    of an earlier one."""
    return f"{what} takes no "


# What a create_page whose answer is lost says when nothing can find its page
# again: the daemon's, and the server's when the daemon's own answer is lost.
SECOND_PAGE = ("a retry without idempotency_key makes a second page; look under the "
               f"parent and in `{LIST_WRITES}` first")
# So of an add_comment that was given no key.
SECOND_COMMENT = "a retry without idempotency_key adds a second one"
# So of a write of a files property, which goes as a whole list.
LATE_LIST = ("a list of it that lands late takes out what was added since: see that "
             "the other files are there")
# The same after the words of what to do next.
LATE_IN_FILES = f"; in a files property, {LATE_LIST}"


def look_first(what: str) -> str:
    """What to do before `what` is written again, the outcome of a write of it not known."""
    return f"read the {what} before writing it again"


# The operation a question over old data asks with (`[sync] quiet_interval_s`), and, with
# the key or without, one over a field the copy does not know: how long the daemon keeps it waiting, and the most
# collections one names. One query of a data source takes under a second, and the sync sends
# them one after another.
CHECK = "check"
CHECK_WAIT_S = 2.0
# How long the server waits for the answer to one: past it, it answers from the copy.
CHECK_ANSWER_S = CHECK_WAIT_S + 0.5
CHECK_COLLECTIONS_MAX = 3

# The keys of a request the server fills in itself, never a tool's parameter.
SERVER_KEYS = frozenset({"op", "profile", "caller"})
# The keys every request to the daemon may carry.
COMMON_KEYS = SERVER_KEYS | {"dry_run"}
# Reads through the daemon (level read), by the keys each takes: no profile
# decides them, no row of `writes` is made. A profile or caller named is let be.
READ_KEYS: Mapping[str, frozenset[str]] = {
    "read_body": SERVER_KEYS | {"page_id", "with_ids"},
    LIST_COMMENTS: SERVER_KEYS | {"page_id", "anchor", "after"},
    "list_templates": SERVER_KEYS | {"collection", "after"},
    # The edits of the collections of a question read now, with `schema` their schemas
    # too: no tool of a client.
    CHECK: SERVER_KEYS | {"collections", "schema"},
}
# The operations that only read: one whose answer is lost is lost as a read, and the
# journal of writes keeps no row of it, refused or not. Those above, and `list_views`,
# which needs a profile all the same.
READ_OPS = frozenset({*READ_KEYS, "list_views"})
