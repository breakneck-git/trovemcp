"""A property named like a key a page has of its own (`url`, `id`, `version`,
`archived`, `created_time`, `last_edited_time`) is read as that key, not as the
property: the answer says so, once, wherever a collection's `degraded` is told.

Every id and value here is invented.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from db_fixtures import SyncDb, page_id, settings_for
from fake_notion import FakeNotion
from test_write_daemon import DS_MAIN, P1, Daemon, _p, main_page, text

from trove.catalog import Catalog
from trove.describe import about, describe
from trove.query import run_query

NOW_DT = datetime(2026, 10, 18, 8, 0, tzinfo=UTC)
LINE = (
    "property 'url' is shadowed by the page's own url: it cannot be read or filtered "
    "(writes by name still reach it); rename it in Notion to read it"
)


@pytest.fixture
def shadowed(tmp_path: Path) -> Iterator[Catalog]:
    folder = tmp_path / "sync"
    folder.mkdir()
    sync = SyncDb(folder / "trove.db", {"loans": {"url": ("p050", "rich_text")}})
    sync.register()
    sync.put("loans", 11, Name="Drill", Status="Open", url="my own text")
    sync.put("loans", 12, Name="Bench saw", Status="Done", url="other")
    sync.succeed_all()
    cat = Catalog(settings_for(sync.path), now=lambda: NOW_DT)
    yield cat
    cat.close()
    sync.close()


def test_describe_names_a_property_the_page_key_shadows_once(shadowed: Catalog) -> None:
    loans = describe(shadowed.answer())["collections"]["loans"]

    assert loans["degraded"].count(LINE) == 1


def test_a_query_answer_names_it_too_and_still_gives_the_page_url(shadowed: Catalog) -> None:
    answer = shadowed.answer()
    items = run_query(answer.load("loans").items, fields=["url"]).items

    assert about(answer, "loans", items)["degraded"].count(LINE) == 1
    assert all(i["url"].startswith("https://") for i in items)
    assert {i["id"] for i in items} == {page_id(11), page_id(12)}


def test_a_collection_without_such_a_name_has_nothing_added(sync_db: SyncDb) -> None:
    cat = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)

    assert describe(cat.answer())["collections"]["loans"]["degraded"] == []


@pytest.fixture
def writable(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    """The main collection given a text property named `url`."""
    fake.source(DS_MAIN)["properties"]["url"] = _p("eurx", "url", "rich_text")
    page = main_page(1)
    page["properties"]["url"] = {"id": "eurx", "type": "rich_text", "rich_text": text("old")}
    fake.put_page(DS_MAIN, page)
    d = Daemon(short_dir, fake)
    yield d
    d.close()


def test_a_write_by_the_name_reaches_the_shadowed_property(writable: Daemon) -> None:
    answer = writable.call(
        profile="editor",
        page_id=P1,
        expected_version=writable.version(P1),
        properties={"url": "kept"},
    )

    assert answer["ok"] is True, answer
    assert writable.props(P1)["eurx"]["rich_text"][0]["plain_text"] == "kept"
