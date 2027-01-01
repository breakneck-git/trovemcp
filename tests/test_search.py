"""`search`: the text of kept page bodies, across every collection at once.

The same index and the same rule as `where: {"body": {"contains": ...}}` in
`query` (`test_body_search.py`): a substring of the title or the body, case
aside, 3 characters or more. Each hit is the page, its collection, its title, a
fragment of the body around the first match, and its version; the answer says
how many matched and how many it returns, and per collection how many pages it
could not look into (`body_unread`).

`inspect_sync` says per collection how the queue of bodies stands: how many are
queued (`bodies_pending`), when the first read of them all was done
(`bodies_first_done_at`) and when the weekly sweep last queued any
(`bodies_sweep_at`).

The database is a synthetic file (`db_fixtures`), the bodies read by the
sync's own worker from the fake Notion; the tools run in process. Every name,
id and text is invented.
"""

from __future__ import annotations

import dataclasses
import threading
from datetime import UTC, datetime, timedelta

import pytest
from db_fixtures import SyncDb, page_id
from support import aged
from test_body import block, text
from test_body_search import Bodies, empty_fake, kept_settings, tools_for  # noqa: F401 - fixtures

from trove import body_search, db
from trove.describe import WINDOW_NOTE
from trove.errors import BadCondition, CollectionUnavailable
from trove.settings import Settings
from trove.sync import bodies
from trove.write_base import (
    Refused,
)

DRILL, SAW = page_id(11), page_id(12)
ALICE, BOB = page_id(21), page_id(22)
FILLER = "x" * 200


def live(sync_db: SyncDb, name: str) -> int:
    """How many live pages the collection has (the synthetic file holds some)."""
    return sync_db.conn.execute(
        "SELECT count(*) FROM pages p JOIN data_sources d ON d.id = p.data_source_id "
        "WHERE d.collection = ? AND p.gone_at IS NULL", (name,)).fetchone()[0]


def live_ids(sync_db: SyncDb, name: str) -> list[str]:
    return [row[0] for row in sync_db.conn.execute(
        "SELECT p.id FROM pages p JOIN data_sources d ON d.id = p.data_source_id "
        "WHERE d.collection = ? AND p.gone_at IS NULL", (name,))]


def kept_text(sync_db: SyncDb, name: str) -> int:
    """How many live pages of the collection have their body text kept."""
    return sync_db.conn.execute(
        "SELECT count(*) FROM pages p JOIN data_sources d ON d.id = p.data_source_id "
        "JOIN bodies b ON b.page_id = p.id "
        "WHERE d.collection = ? AND p.gone_at IS NULL AND b.markdown IS NOT NULL",
        (name,)).fetchone()[0]


def two_kept(sync_db: SyncDb, *, enabled: bool = True) -> Settings:
    """Bodies on for loans and members."""
    base = kept_settings(sync_db, enabled=enabled)
    return dataclasses.replace(base, sources=tuple(
        dataclasses.replace(s, bodies=s.name in ("loans", "members")) for s in base.sources))


@pytest.fixture
def two(sync_db: SyncDb, fake) -> Bodies:
    sync_db.put("loans", 11, Name="Drill", Status="Open")
    sync_db.put("loans", 12, Name="Saw", Status="Open")
    sync_db.put("members", 21, Name="Alice")
    sync_db.put("members", 22, Name="Bob")
    sync_db.succeed_all()
    return Bodies(sync_db, fake)


def test_one_text_in_the_bodies_of_two_collections_is_two_hits_with_fragments(
    two: Bodies, sync_db
) -> None:
    two.put(DRILL, FILLER, "oil the Hinge twice a year", FILLER)
    two.put(SAW, "blade guard")
    two.put(ALICE, "asked about the hinge of the door")
    two.put(BOB, "nothing here")
    two.read(two_kept(sync_db))

    answer = tools_for(sync_db, two_kept(sync_db)).search("HINGE")

    hits = {hit["id"]: hit for hit in answer["items"]}
    assert set(hits) == {DRILL, ALICE}
    assert (answer["count"], answer["returned"]) == (2, 2)
    drill = hits[DRILL]
    assert (drill["collection"], drill["title"]) == ("loans", "Drill")
    assert "oil the Hinge twice a year" in drill["fragment"]
    # ±80 characters around the match: the filler on both sides is cut.
    assert len(drill["fragment"]) <= 5 + 80 + 2 + 80 + 2
    assert drill["fragment"].startswith("…") and drill["fragment"].endswith("…")
    assert hits[ALICE]["fragment"] == "asked about the hinge of the door"
    version = sync_db.conn.execute(
        "SELECT version FROM pages WHERE id = ?", (DRILL,)).fetchone()[0]
    assert drill["version"] == version
    assert answer["freshness"]["stale"] is False


@pytest.mark.parametrize("limit", [20, 60])
def test_every_page_that_matches_is_counted_however_many_are_returned(
    two: Bodies, sync_db, limit: int
) -> None:
    """More than the 50 a query gives when it is not told how many."""
    many = [page_id(n) for n in range(100, 160)]
    for n, page in zip(range(100, 160), many, strict=True):
        sync_db.put("loans", n, Name=f"Tool {n}", Status="Open")
        two.put(page, "a spare hinge")
    two.read(two_kept(sync_db))

    answer = tools_for(sync_db, two_kept(sync_db)).search("spare hinge", limit=limit)

    assert (answer["count"], answer["returned"]) == (60, limit)
    found = {hit["id"] for hit in answer["items"]}
    assert len(found) == limit and found <= set(many)


@pytest.mark.parametrize("words", ["snake_case", "a[0]", "R&D", r"C:\temp", "call Alice today",
                                   "see the manual now", "example.com/a_b"])
def test_a_fragment_is_the_text_as_it_is_read(two: Bodies, sync_db, words: str) -> None:
    two.fake.put_children(DRILL, [
        block("heading_2", r"snake_case a[0] R&D C:\temp"),
        block("bulleted_list_item", "call ", text("Alice", bold=True), " today"),
        block("quote", "see ", text("the manual", href="https://example.com/a_b"), " now")])
    two.read(two_kept(sync_db))

    (hit,) = tools_for(sync_db, two_kept(sync_db)).search(words)["items"]

    whole = ("snake_case a[0] R&D C:\\temp\ncall Alice today\nsee the manual now\n"
             "https://example.com/a_b")
    assert words in hit["fragment"]
    assert hit["fragment"].strip("…") in whole


def test_a_fragment_is_cut_by_the_characters_read_not_by_those_of_the_markdown(
    two: Bodies, sync_db
) -> None:
    two.put(DRILL, "_" * 200 + " hinge " + "*" * 200)
    two.read(two_kept(sync_db))

    (hit,) = tools_for(sync_db, two_kept(sync_db)).search("hinge")["items"]

    assert hit["fragment"] == "…" + "_" * 79 + " hinge " + "*" * 79 + "…"


@pytest.mark.parametrize(("words", "shown"), [
    ("    return", "    return total"), ("total  ", "return total  "),
    ("return total", "return total")], ids=["before", "after", "neither"])
def test_a_fragment_keeps_the_spaces_of_the_text_looked_for_and_no_others(
    two: Bodies, sync_db, words: str, shown: str
) -> None:
    two.fake.put_children(DRILL, [block("code", "    return total  ", language="plain text")])
    two.read(two_kept(sync_db))

    (hit,) = tools_for(sync_db, two_kept(sync_db)).search(words)["items"]

    assert hit["fragment"] == shown


@pytest.mark.parametrize("markdown", ["nothing here", ""], ids=["another text", "no text"])
def test_a_hit_by_the_title_alone_has_no_fragment(
    two: Bodies, sync_db, markdown: str
) -> None:
    two.put(DRILL, "a body")
    two.read(two_kept(sync_db))
    sync_db.conn.execute("UPDATE bodies SET markdown = ? WHERE page_id = ?", (markdown, DRILL))
    body_search.put(sync_db.conn, DRILL, markdown)

    (hit,) = tools_for(sync_db, two_kept(sync_db)).search("drill")["items"]

    assert (hit["id"], hit["fragment"]) == (DRILL, None)


def test_the_collections_asked_for_and_the_limit_narrow_the_hits(two: Bodies, sync_db) -> None:
    for page in (DRILL, SAW, ALICE):
        two.put(page, "spare key")
    two.read(two_kept(sync_db))
    tools = tools_for(sync_db, two_kept(sync_db))

    only = tools.search("spare", collections=["members"])
    assert [hit["id"] for hit in only["items"]] == [ALICE]

    cut = tools.search("spare", limit=2)
    assert (cut["count"], cut["returned"], len(cut["items"])) == (3, 2, 2)


def test_a_gone_page_is_not_found(two: Bodies, sync_db) -> None:
    two.put(DRILL, "spare key")
    two.put(ALICE, "spare key")
    two.read(two_kept(sync_db))
    sync_db.gone("loans", [DRILL])

    answer = tools_for(sync_db, two_kept(sync_db)).search("spare")
    assert [hit["id"] for hit in answer["items"]] == [ALICE]


def test_a_collection_kept_by_a_window_is_named_with_where_the_window_starts(
    two: Bodies, sync_db
) -> None:
    two.put(DRILL, "spare key")
    two.read(two_kept(sync_db))
    tools = tools_for(sync_db, two_kept(sync_db))
    assert not {"window_start", "window_note"} & set(tools.search("spare"))

    # The start of the window as the sync stamps it on a source with window_days.
    sync_db.conn.execute(
        "UPDATE sync_state SET window_start = '2026-10-11', data_rev = data_rev + 1 "
        "WHERE collection = 'members'")
    answer = tools_for(sync_db, two_kept(sync_db)).search("spare")

    assert answer["window_start"] == {"members": "2026-10-11"}
    assert answer["window_note"] == WINDOW_NOTE
    assert [hit["id"] for hit in answer["items"]] == [DRILL]
    # A collection not searched is not named.
    only = tools_for(sync_db, two_kept(sync_db)).search("spare", collections=["loans"])
    assert "window_start" not in only


def test_pages_whose_body_is_not_read_are_counted_by_collection(two: Bodies, sync_db) -> None:
    two.put(DRILL, "spare key")
    two.read(two_kept(sync_db))
    # Every page has a body read but two: their bodies are not there to look into.
    sync_db.conn.execute("DELETE FROM bodies WHERE page_id IN (?, ?)", (SAW, BOB))

    answer = tools_for(sync_db, two_kept(sync_db)).search("spare")

    assert [hit["id"] for hit in answer["items"]] == [DRILL]
    unread = {name: live(sync_db, name) - kept_text(sync_db, name)
              for name in ("loans", "members")}
    assert unread["loans"] >= 1 and unread["members"] >= 1
    assert answer["body_unread"] == unread


def test_a_text_of_2_characters_is_refused(two: Bodies, sync_db) -> None:
    two.read(two_kept(sync_db))
    with pytest.raises(Refused, match="invalid_value: a body is searched for 3 to 256 characters, 'text' has 2"):
        tools_for(sync_db, two_kept(sync_db)).search("sp")


def test_search_where_bodies_are_off_is_refused(two: Bodies, sync_db) -> None:
    two.read(two_kept(sync_db))
    with pytest.raises(BadCondition, match="not kept on this host"):
        tools_for(sync_db, two_kept(sync_db, enabled=False)).search("spare")
    with pytest.raises(BadCondition, match="not kept for notices"):
        tools_for(sync_db, two_kept(sync_db)).search("spare", collections=["notices"])


def test_search_before_the_sync_built_the_index_is_refused(two: Bodies, sync_db) -> None:
    with pytest.raises(BadCondition, match="index of page bodies is not built"):
        tools_for(sync_db, two_kept(sync_db)).search("spare")


def refused_by_notion(sync_db: SyncDb, *names: str) -> None:
    """Notion answers 404 for these data sources: removed, or no longer shared."""
    with sync_db.conn:
        sync_db.conn.executemany(
            "UPDATE sync_state SET attempt_http = 404 WHERE collection = ?",
            [(name,) for name in names])


@pytest.mark.parametrize("asked", [None, ["members", "loans"]], ids=["every one", "named"])
def test_a_collection_that_cannot_be_read_is_named_and_the_rest_are_searched(
    two: Bodies, sync_db, asked: list[str] | None
) -> None:
    two.put(DRILL, "spare key")
    two.put(ALICE, "spare key")
    two.read(two_kept(sync_db))
    tools = tools_for(sync_db, two_kept(sync_db))
    assert "broken" not in tools.search("spare", asked)
    refused_by_notion(sync_db, "members")

    answer = tools.search("spare", asked)

    assert [hit["id"] for hit in answer["items"]] == [DRILL]
    assert (answer["count"], answer["returned"]) == (1, 1)
    # Said as `describe` says it of the same collection.
    broken = tools.describe()["collections"]["members"]["broken"]
    assert broken and answer["broken"] == {"members": broken}
    assert answer["freshness"]["stale"] is False


@pytest.mark.parametrize(("gone", "asked"), [
    (("members",), ["members"]), (("loans", "members"), ["loans", "members"])],
    ids=["one", "two"])
def test_search_with_no_collection_left_to_read_is_refused(
    two: Bodies, sync_db, gone: tuple[str, ...], asked: list[str]
) -> None:
    """No hits would read as nothing found."""
    two.read(two_kept(sync_db))
    refused_by_notion(sync_db, *gone)

    with pytest.raises(CollectionUnavailable, match=f"'{gone[0]}' cannot be read"):
        tools_for(sync_db, two_kept(sync_db)).search("spare", asked)


# -- status --------------------------------------------------------------------------


BODY_KEYS = {"bodies_pending", "bodies_first_done_at", "bodies_sweep_at"}


def state_of(sync_db: SyncDb, settings: Settings, name: str) -> dict:
    state: dict = tools_for(sync_db, settings).inspect_sync()["sync_state"][name]
    return state


def body_state(sync_db: SyncDb, settings: Settings, name: str) -> tuple:
    state = state_of(sync_db, settings, name)
    return state["bodies_pending"], state["bodies_first_done_at"], state["bodies_sweep_at"]


def test_status_shows_the_bodies_pending_falling_to_0_once_the_queue_is_read(
    two: Bodies, sync_db
) -> None:
    settings = two_kept(sync_db)
    for page in live_ids(sync_db, "loans") + live_ids(sync_db, "members"):
        two.put(page, "spare key")
    assert body_state(sync_db, settings, "loans") == (None, None, None)  # never started

    worker = two.worker(settings)
    worker.start()
    assert body_state(sync_db, settings, "loans") == (live(sync_db, "loans"), None, None)
    assert body_state(sync_db, settings, "members") == (live(sync_db, "members"), None, None)

    worker.drain(60, threading.Event())
    loans = body_state(sync_db, settings, "loans")
    assert loans[0] == 0 and loans[1] is not None and loans[2] is None
    assert body_state(sync_db, settings, "members")[0] == 0
    # A collection that keeps no bodies has none of it.
    assert BODY_KEYS.isdisjoint(state_of(sync_db, settings, "notices"))


def test_status_shows_when_the_sweep_last_queued_bodies(two: Bodies, sync_db) -> None:
    settings = two_kept(sync_db)
    for page in live_ids(sync_db, "loans") + live_ids(sync_db, "members"):
        two.put(page, "spare key")
    two.read(settings)

    later = datetime(2026, 10, 18, 8, 1, tzinfo=UTC) + timedelta(seconds=bodies.SWEEP_S + 60)
    worker = aged(bodies.Worker(sync_db.conn, two.worker(settings)._client, settings,
                                lambda: later))
    worker.drain(60, threading.Event())

    pending, first_done, swept = body_state(sync_db, settings, "loans")
    assert swept == db.stamp(later) and pending == 0 and first_done is not None


# -- the pages outside databases, and the collections asked for ------------------------


LOOSE = page_id(31)


def test_search_with_no_collections_named_finds_a_page_outside_databases(
    two: Bodies, sync_db
) -> None:
    sync_db.put_loose(31, "Workshop rules")
    sync_db.succeed_all()
    two.put(LOOSE, "lock the spare room at night")
    two.put(ALICE, "nothing here")
    two.read(two_kept(sync_db))

    answer = tools_for(sync_db, two_kept(sync_db)).search("spare room")

    (hit,) = answer["items"]
    assert (hit["id"], hit["collection"], hit["title"]) == (LOOSE, db.PAGES, "Workshop rules")
    assert hit["fragment"] == "lock the spare room at night"


def test_search_in_an_empty_list_of_collections_is_refused(two: Bodies, sync_db) -> None:
    two.put(DRILL, "spare key")
    two.read(two_kept(sync_db))

    with pytest.raises(Refused, match="^invalid_value: collections is empty"):
        tools_for(sync_db, two_kept(sync_db)).search("spare", collections=[])


def test_status_with_bodies_turned_off_shows_nothing_of_a_queue_left_standing(
    two: Bodies, sync_db
) -> None:
    on = two_kept(sync_db)
    worker = two.worker(on)
    worker.start()  # every body queued: then the host turns bodies off
    assert body_state(sync_db, on, "loans")[0] == live(sync_db, "loans")

    off = two_kept(sync_db, enabled=False)
    for name in ("loans", "members", "notices"):
        state = state_of(sync_db, off, name)
        assert BODY_KEYS.isdisjoint(state) and "pages_live" in state
