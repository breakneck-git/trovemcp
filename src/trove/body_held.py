"""What a body held while its page is in the trash says (`held`).

The sync writes it into the queue row of a body it read empty, or in part, while the
page, or one above it, is in the trash (`sync/bodies.py`), and finds it there again
to try the read anew (`sync/body_queue.release`); the server finds it in the
same row to answer the copy kept rather than the empty body (`catalog`). The
words live here, outside the sync, so the server reads them without loading it.
"""

from __future__ import annotations

# What the error of a held body says, after the page it names.
HELD = ", the page or one above it, is in the trash: Notion gives the body empty"

# The words `held` said before, still in the queue rows an earlier version held.
_HELD_BEFORE = ", and the body before is kept"


def database(database_id: str) -> str:
    """How a database in the trash, its rows there with it, is named in place of the id
    of a page in the words below."""
    return f"database {database_id}"


def trashed(page_id: str) -> str:
    """What a body read empty is while `page_id`, the page or one above it, is
    in the trash: said by `held`, and by a live `read_body` of a body the sync
    keeps no copy of."""
    return f"{page_id}{HELD}"


def restore(page_id: str) -> str:
    """How to read again a body read empty while `page_id`, the page or one
    above it, is in the trash: said alike by the daemon's refusal of it and by
    the server's answers of a body the sync holds for it."""
    return (f"restore {page_id} from the trash to read it; a page deleted for good "
            "has no body left to read")


def held_page(held: str) -> str:
    """The page in the trash that `held` (or `held_before`) names, or the `database`."""
    return held.partition(HELD)[0]


def held(page_id: str) -> str:
    """The error of a body read empty while `page_id`, the page or one above it,
    is in the trash: the read is kept nowhere, the copy before (if any) stays as
    it was, and the page stays queued, tried again as a failed read is, and at
    once when the page in the trash is written back live (`release`)."""
    return f"{trashed(page_id)}, and that read is not kept"


def held_before(page_id: str) -> str:
    """`held` of `page_id` in the words an earlier version wrote."""
    return f"{trashed(page_id)}{_HELD_BEFORE}"
