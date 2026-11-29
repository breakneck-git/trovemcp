"""Comments of a page: `add_comment`, a comment
on the page or a reply in one of its discussions, and `comments`, those of the
page read live.

The text is markdown of one paragraph, read by the body's converter into the
`rich_text` of `POST /v1/comments` (`trove.body.inline`), and written back by
it when read; Notion's own `markdown` is not sent: its reading changes with
`markdown_version`. The rights are the page's, checked by the caller as
for `update_page`. A reply's discussion is looked for among the comments
Notion lists on that page: the page it is on is Notion's word, not the
caller's.

A comment has no revert: Notion lets an integration delete only its own.
The row keeps the text from the start (`after_json`), the ids once it is
made. The POST is never sent twice: a second one is a second comment, so a
lost answer is `outcome_unknown`.
"""

from __future__ import annotations

from collections.abc import Iterator
from functools import partial
from typing import Any

from trove import body
from trove.notion import (
    NotionClient,
    NotionHTTPError,
    NotionIncomplete,
    RateLimited,
    Stopped,
    WriteUncertain,
    next_cursor,
)
from trove.sync import body_read
from trove.sync.write_journal import (
    LANDED_THEN_FAILED,
    Journal,
    Unknown,
    dumps,
    failure,
    read,
)
from trove.write_values import Refused


def add_comment(client: NotionClient, journal: Journal, page_id: str, request: dict) -> dict:
    """The comment made, on the page or in its discussion `discussion_id`: its
    id and its discussion's."""
    text = request.get("text")
    if not isinstance(text, str):
        raise Refused("invalid_value", "text must be the comment, a text")
    rich = body.inline(text)
    discussion = request.get("discussion_id")
    if discussion is None:
        payload: dict[str, Any] = {"parent": {"page_id": page_id}, "rich_text": rich}
    elif isinstance(discussion, str) and discussion:
        payload = {"discussion_id": _discussion(client, page_id, discussion),
                   "rich_text": rich}
    else:
        raise Refused("invalid_value", "discussion_id must be the id of a discussion of the "
                      "page, as comments gives it")
    journal.open("pending", after_json=dumps({"text": text}))
    if request.get("dry_run"):
        write_id = journal.end("dry_run")
        return {"ok": True, "dry_run": True, "write_id": write_id,
                "notion_request": {"method": "POST", "path": "/v1/comments", "body": payload}}
    try:
        made = client.create_comment(payload)
    except WriteUncertain as exc:
        raise Unknown(f"the answer to the comment was lost ({exc.reason})") from None
    except (NotionHTTPError, RateLimited, Stopped) as exc:
        raise failure(exc) from None
    try:
        done = {"comment_id": made["id"], "discussion_id": made.get("discussion_id")}
        journal.end("done", after_json=dumps({**done, "text": text}))
    except BaseException as exc:
        journal.end("failed", reason=f"{LANDED_THEN_FAILED}: {type(exc).__name__}")
        raise
    return {"ok": True, "write_id": journal.id, **done}


def read_comments(client: NotionClient, page_id: str) -> dict:
    """The unresolved comments on the page, oldest first, each one's text
    as markdown and whether it carries all of it (`lossless`)."""
    out = []
    for c in _listed(client, page_id):
        rendered = body.render([{"type": "paragraph",
                                 "paragraph": {"rich_text": c.get("rich_text") or []}}])
        out.append({"id": c["id"], "discussion_id": c.get("discussion_id"),
                    "created_time": c.get("created_time"),
                    "created_by": (c.get("created_by") or {}).get("id"),
                    "text": rendered.markdown.rstrip("\n"), "lossless": rendered.lossless})
    return {"ok": True, "comments": out}


def _discussion(client: NotionClient, page_id: str, discussion: str) -> str:
    """The discussion as Notion names it, found among the page's comments."""
    wanted = discussion.replace("-", "")
    for comment in _listed(client, page_id):
        if (comment.get("discussion_id") or "").replace("-", "") == wanted:
            return comment["discussion_id"]
    raise Refused("invalid_value", f"no discussion {discussion} on page {page_id}: the "
                  "discussions of a page are those comments gives")


def _listed(client: NotionClient, page_id: str) -> Iterator[dict]:
    """The page's comments, in at most as many requests as a live read takes
    (`body_read.GETS_MAX`): past them, `too_many_comments`."""
    cursor: str | None = None
    for _request in range(body_read.GETS_MAX):
        page = read(partial(client.list_comments, start_cursor=cursor), page_id)
        yield from page.get("results") or []
        try:
            cursor = next_cursor(page)
        except NotionIncomplete as exc:
            raise failure(exc) from None
        if cursor is None:
            return
    raise Refused("too_many_comments", f"the page's comments take more than "
                  f"{body_read.GETS_MAX} requests to read; no more are read in one call")
