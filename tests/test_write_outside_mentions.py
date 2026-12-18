"""A page outside databases whose title holds more page or user mentions than a page
object shows (25): the pass over such pages reads the title whole, as a pass over
a collection does, and the version `query` shows for it is the one a write checks.
Notion is the fake on 127.0.0.1; every id is invented."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime

import pytest
from fake_notion import FakeNotion
from test_write_daemon import NOW, Daemon
from test_write_outside import ROOT, _id, outside_daemon  # noqa: F401

from trove import db, sources
from trove.catalog import Catalog
from trove.flatten import strip_volatile
from trove.settings import Settings, SyncSettings
from trove.sync import outside
from trove.sync.pages import by_id
from trove.sync.write import RunCounters

MENTIONED = _id(200)
LATER = "2026-10-17T09:00:00.000Z"


def _mention(n: int) -> dict:
    user = f"00000000-0000-4000-8000-0000000b{n:04d}"
    return {"type": "mention", "plain_text": "@A", "href": None,
            "mention": {"type": "user", "user": {"object": "user", "id": user}},
            "annotations": {"bold": False, "italic": False, "strikethrough": False,
                            "underline": False, "code": False, "color": "default"}}


WHOLE = [_mention(i) for i in range(30)]


def _title(fake: FakeNotion, mentions: list[dict], edited: str = NOW) -> None:
    """MENTIONED under ROOT with a title of `mentions`: cut to 25 in the page, whole
    through the property item endpoint."""
    fake.put_loose_page({"id": MENTIONED, "last_edited_time": edited, "properties": {
        "title": {"id": "title", "type": "title", "title": mentions[:25]}}},
        {"type": "page_id", "page_id": ROOT})
    fake.put_property_items(MENTIONED, "title", [
        {"object": "property_item", "type": "title", "title": m} for m in mentions])


def _pass(d: Daemon) -> RunCounters:
    pages = sources.named(d.conn, d.settings, db.PAGES)
    assert pages is not None
    return outside.outside_pass(d.conn, d.client, d.settings, pages, NOW)


def _queried(d: Daemon) -> dict:
    settings = Settings(sync=SyncSettings(), host=d.settings.host, sources=d.settings.sources)
    items = Catalog(settings, now=lambda: datetime.now(UTC)).answer().load(db.PAGES).items
    (item,) = [i for i in items if i["id"] == MENTIONED]
    return item


def _property_items(d: Daemon, mark: int) -> int:
    return sum(1 for m, p, *_ in d.fake.requests[mark:] if m == "GET" and "/properties/" in p)


def _update(d: Daemon, version: str) -> dict:
    return d.call(op="update_page", profile="root_delete", page_id=MENTIONED,
                  expected_version=version, properties={"title": "Renamed"},
                  allow_flatten=True)


def _trash(d: Daemon, version: str) -> dict:
    return d.call(op="trash_page", profile="root_delete", page_id=MENTIONED,
                  expected_version=version)


@pytest.mark.parametrize("write", [_update, _trash], ids=["update_page", "trash_page"])
def test_a_title_of_more_mentions_than_a_page_shows_is_written_at_the_version_read(
    daemon: Daemon, fake: FakeNotion, write: Callable[[Daemon, str], dict]
) -> None:
    _title(fake, WHOLE)
    _pass(daemon)
    item = _queried(daemon)
    assert len(daemon.props(MENTIONED)["title"]["title"]) == 30

    answer = write(daemon, str(item["version"]))

    assert answer["ok"] is True, answer


@pytest.mark.parametrize("edit", [
    [*WHOLE, _mention(99)],                   # a 31st mention
    [*WHOLE[:10], _mention(98), *WHOLE[11:]],  # the 11th, before the 25th
], ids=["past the 25th", "before the 25th"])
def test_a_title_edited_after_it_was_read_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion, edit: list[dict]
) -> None:
    _title(fake, WHOLE)
    _pass(daemon)
    version = str(_queried(daemon)["version"])
    _title(fake, edit, edited=LATER)
    sent = len([r for r in fake.requests if r[0] == "PATCH"])

    answer = _update(daemon, version)

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert len([r for r in fake.requests if r[0] == "PATCH"]) == sent


def test_a_row_held_as_the_page_showed_it_is_read_whole_by_the_next_pass(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _title(fake, WHOLE)
    _pass(daemon)
    # As an earlier pass left it: the title as the page shows it, cut, and
    # nothing that says so; at the version and edit time of the page as listed.
    cut = strip_volatile(by_id(fake.page(MENTIONED)["properties"]))
    with daemon.conn:
        daemon.conn.execute("UPDATE pages SET props_json = ?, incomplete_json = NULL "
                            "WHERE id = ?", (json.dumps(cut), MENTIONED))
    mark = len(fake.requests)

    _pass(daemon)

    assert _property_items(daemon, mark) == 1
    assert len(daemon.props(MENTIONED)["title"]["title"]) == 30
    assert _update(daemon, str(_queried(daemon)["version"]))["ok"] is True


@pytest.mark.parametrize("mentions", [WHOLE[:3], WHOLE], ids=["3", "30"])
def test_a_pass_over_an_unchanged_page_reads_no_property_item(
    daemon: Daemon, fake: FakeNotion, mentions: list[dict]
) -> None:
    _title(fake, mentions)
    _pass(daemon)
    mark = len(fake.requests)

    counters = _pass(daemon)

    assert counters.pages_read >= 1
    assert _property_items(daemon, mark) == 0


def test_a_title_of_exactly_25_mentions_is_read_again_at_each_pass(
    daemon: Daemon, fake: FakeNotion
) -> None:
    # Held whole, it is the 25 the page shows: nothing tells it from a row an
    # earlier release left cut, so it is read again; one request.
    _title(fake, WHOLE[:25])
    _pass(daemon)
    mark = len(fake.requests)

    _pass(daemon)

    assert _property_items(daemon, mark) == 1
