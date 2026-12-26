"""A listing whose answer gives the cursor it was asked with ends in an error.

Asked again with it, Notion would give the same page again, and the listing would never
end: the sync would stand still with no word of why. Whether Notion ever does so is not
known. Every listing Trove reads is here.

Nothing is sent: the client's one request is replaced. Every id is invented.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from support import NOTION_VERSION

from trove.notion import NotionClient, NotionIncomplete, next_cursor
from trove.sync import body_read, comments, people_ids, relations, write_place
from trove.sync.write_journal import Failed

ID = "00000000-0000-4000-8000-000000000001"
SAID = "Notion returned an incomplete listing: next_cursor is the cursor asked with"

LISTINGS: dict[str, Callable[[NotionClient], object]] = {
    "query": lambda c: list(c.iter_query_at(ID, None)),
    "search of pages": lambda c: list(c.iter_search_pages()),
    "search of data sources": lambda c: c.search_data_sources(),
    "views": lambda c: c.list_views(ID),
    "property": lambda c: relations._read_all(c, ID, "p001", "relation", 25),
    "body": lambda c: body_read.Reader(c).children(ID),
    "comments": lambda c: list(comments._listed(c, ID, body_read.Reader(c))),
    "users": people_ids._users,
    "templates": lambda c: _templates(c),
}


def _templates(client: NotionClient) -> None:
    places = write_place.Places(None, client, None)  # type: ignore[arg-type]
    cursor = None
    while True:
        _listed, cursor = places.templates(
            SimpleNamespace(data_source_id=ID), cursor)  # type: ignore[arg-type]


@pytest.mark.parametrize("listing", LISTINGS)
def test_a_cursor_given_again_ends_the_listing(
    monkeypatch: pytest.MonkeyPatch, listing: str
) -> None:
    client = NotionClient("not-a-token", version=NOTION_VERSION)
    client._mine.seq, client._mine.at = 1, "2026-10-17T07:00:00.000Z"
    asked: list[str | None] = []

    def answer(_method: str, path: str, body: Any = None, **_kw: Any) -> dict:
        asked.append((body or {}).get("start_cursor")
                     or parse_qs(urlsplit(path).query).get("start_cursor", [None])[0])
        if len(asked) > 5:
            pytest.fail("still asking")
        return {"results": [], "templates": [], "has_more": True,
                "next_cursor": "first" if asked[-1] is None else "second"}

    monkeypatch.setattr(client, "_call", answer)
    with pytest.raises((NotionIncomplete, Failed), match=re.escape(SAID)):
        LISTINGS[listing](client)

    assert asked == [None, "first", "second"]  # another cursor each time is no fault


def test_a_cursor_given_again_beside_no_more_rows_is_the_end() -> None:
    assert next_cursor({"has_more": False, "next_cursor": "same"}, "same") is None
