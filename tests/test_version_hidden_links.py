"""The version `query` shows for a page whose relation holds pages in the trash is the one a write
checks. Notion takes the first 25 links of a relation (26 in the answer to a query of the
database), leaves out those to pages in the trash and says that there are more: read whole, such a
relation may hold fewer than 25, or none.

Notion is the fake on 127.0.0.1; every id and value is invented.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from daemon import DS_PEOPLE, MAIN, P1, Daemon, page_id
from fake_notion import FakeNotion
from test_update_edited_since import _again, _props, _related
from test_write_create import daemon  # noqa: F401 - a fixture

from trove import db
from trove.catalog import Catalog
from trove.server import Tools
from trove.settings import Settings, SyncSettings
from trove.sync import passes

LINKS = [page_id(3000 + i) for i in range(41)]
# How many links the relation holds, and how many of them are to pages in the trash.
HIDDEN = pytest.mark.parametrize(("links", "hidden"), [
    (26, 2), (26, 24), (26, 25), (26, 26), (40, 25)])
EDITED_SINCE = "2026-10-16T12:00:00.000Z"


def _sync(d: Daemon) -> None:
    passes.full_pass(d.conn, d.client, d.settings, MAIN, db.utc_now())


def _hold(d: Daemon, fake: FakeNotion, links: int, hidden: int, *names: str) -> None:
    """The first `links` pages in the relation Owner, and in each of `names`, a relation made
    here, the first `hidden` of them in the trash; synced."""
    fake.cut_long_lists()
    _related(fake, LINKS)
    held = [{"id": one} for one in LINKS[:links]]
    _props(fake)["Owner"]["relation"] = held
    for name in names:
        _props(fake)[name] = {"id": f"e{name.lower()}", "type": "relation",
                              "relation": list(held), "has_more": False}
    for one in LINKS[:hidden]:
        fake.trash(one)
    _again(d, fake, **{name: {
        "id": f"e{name.lower()}", "name": name, "type": "relation", "relation": {
            "data_source_id": DS_PEOPLE, "type": "single_property", "single_property": {}},
    } for name in names})


def _queried(d: Daemon, pid: str = P1) -> dict[str, Any]:
    """The page as `query` gives it."""
    settings = Settings(sync=SyncSettings(), host=d.settings.host, sources=d.settings.sources)
    tools = Tools(Catalog(settings, now=lambda: datetime.now(UTC)))
    (item,) = [i for i in tools.query("example_db", limit=100)["items"] if i["id"] == pid]
    return dict(item)


def _call(d: Daemon, version: str, **request: Any) -> dict:
    return d.call(**{"profile": "editor", "page_id": P1, "expected_version": version, **request})


@HIDDEN
@pytest.mark.parametrize("properties", [{"Name": "Ours"}, {"Owner": LINKS[40:]}],
                         ids=["another", "relation"])
def test_a_page_with_links_to_the_trash_is_written_at_the_version_query_shows(
    daemon: Daemon, fake: FakeNotion, links: int, hidden: int, properties: dict  # noqa: F811
) -> None:
    _hold(daemon, fake, links, hidden)
    shown = _queried(daemon)
    assert len(shown["Owner"]) == links - hidden

    dry = _call(daemon, shown["version"], properties=properties, dry_run=True)
    first = _call(daemon, shown["version"], properties=properties)

    assert dry["ok"] is True, dry
    assert first["ok"] is True, first
    # The next write takes the version of the answer, and the one after it that of `query`.
    assert first["version"] == _queried(daemon)["version"] != shown["version"]
    second = _call(daemon, first["version"], properties={"Amount": 7})
    assert second["ok"] is True, second
    third = _call(daemon, _queried(daemon)["version"], properties={"Amount": 8})
    assert third["ok"] is True, third


@HIDDEN
def test_a_page_with_links_to_the_trash_is_trashed_at_the_version_query_shows(
    daemon: Daemon, fake: FakeNotion, links: int, hidden: int  # noqa: F811
) -> None:
    _hold(daemon, fake, links, hidden)

    answer = _call(daemon, _queried(daemon)["version"], op="trash_page", profile="cleaner")

    assert answer["ok"] is True, answer
    assert fake.page(P1)["in_trash"] is True


def test_a_page_with_two_such_relations_is_written_at_the_version_query_shows(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _hold(daemon, fake, 26, 3, "Also")
    shown = _queried(daemon)
    assert len(shown["Owner"]) == len(shown["Also"]) == 23

    answer = _call(daemon, shown["version"], properties={"Name": "Ours"})

    assert answer["ok"] is True, answer
    assert answer["version"] == _queried(daemon)["version"]


def test_links_to_the_trash_beside_a_list_not_read_whole(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _props(fake)["Who"]["people"] = [{"object": "user", "id": one} for one in LINKS[:30]]
    fake.fail(r"/properties/ewho", 400, times=10_000)
    _hold(daemon, fake, 26, 25)
    (cut,) = daemon.conn.execute("SELECT incomplete_json FROM pages WHERE id = ?", (P1,)).fetchone()
    assert json.loads(cut).keys() == {"ewho"}

    answer = _call(daemon, _queried(daemon)["version"], properties={"Name": "Ours"})

    assert answer["ok"] is True, answer
    assert answer["version"] == _queried(daemon)["version"]


def test_a_page_with_a_list_never_read_whole_is_written_where_another_is_not_read_now(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """The version shown tells of the list the row holds cut."""
    _props(fake)["Who"]["people"] = [{"object": "user", "id": one} for one in LINKS[:30]]
    fake.fail(r"/properties/ewho", 400, times=10_000)
    _hold(daemon, fake, 26, 2)
    version = _queried(daemon)["version"]
    fake.fail(r"/properties/eown", 400, times=10_000)

    answer = _call(daemon, version, properties={"Name": "Ours"})

    assert answer["ok"] is True, answer


@HIDDEN
@pytest.mark.parametrize("synced", [False, True])
def test_a_relation_with_links_to_the_trash_edited_since_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion, links: int, hidden: int, synced: bool  # noqa: F811
) -> None:
    _hold(daemon, fake, links, hidden)
    version = _queried(daemon)["version"]
    _props(fake)["Owner"]["relation"].append({"id": LINKS[40]})
    fake.page(P1)["last_edited_time"] = EDITED_SINCE
    if synced:
        _sync(daemon)

    answer = _call(daemon, version, properties={"Name": "Ours"})

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert fake.patches() == []


def test_a_create_asked_again_shows_the_version_query_does_where_a_list_is_not_read_whole(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    fake.cut_long_lists()
    request = {"op": "create_page", "profile": "keeper", "parent": {"collection": "example_db"},
               "properties": {"Name": "Made"}, "idempotency_key": "k1"}
    made = daemon.call(**request)
    assert made["ok"] is True, made
    page = fake.page(made["id"])
    page["properties"]["Who"] = {
        "id": "ewho", "type": "people",
        "people": [{"object": "user", "id": one} for one in LINKS[:30]]}
    page["last_edited_time"] = EDITED_SINCE
    fake.fail(r"/properties/ewho", 400, times=10_000)
    _sync(daemon)
    (cut,) = daemon.conn.execute(
        "SELECT incomplete_json FROM pages WHERE id = ?", (made["id"],)).fetchone()
    assert json.loads(cut).keys() == {"ewho"}

    again = daemon.call(**request)

    assert again["ok"] is True and again["created"] is False, again
    assert again["version"] == _queried(daemon, made["id"])["version"]
    answer = _call(daemon, again["version"], page_id=made["id"], properties={"Name": "Ours"})
    assert answer["ok"] is True, answer


def test_a_create_asked_again_shows_the_version_query_does_once_its_links_are_in_the_trash(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    fake.cut_long_lists()
    _related(fake, LINKS)
    request = {"op": "create_page", "profile": "keeper", "parent": {"collection": "example_db"},
               "properties": {"Name": "Made", "Owner": LINKS[:26]}, "idempotency_key": "k1"}
    made = daemon.call(**request)
    assert made["ok"] is True, made
    for one in LINKS[:25]:
        fake.trash(one)
    fake.page(made["id"])["last_edited_time"] = EDITED_SINCE
    _sync(daemon)

    again = daemon.call(**request)

    assert again["ok"] is True and again["created"] is False, again
    assert again["version"] == _queried(daemon, made["id"])["version"]
    answer = _call(daemon, again["version"], page_id=made["id"], properties={"Name": "Ours"})
    assert answer["ok"] is True, answer
