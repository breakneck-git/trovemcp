"""A write to a page its collection's window has cut (`window_days`): the database
holds no row of it, and the refusal says why, `outside_window`.

The daemon is that of `daemon.py`, its `example_db` kept for the last 90
days by Due. Every id, name and value is invented.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import daemon as write_daemon
import db_fixtures
import pytest
from daemon import DS_MAIN, DS_OTHER, MAIN, NOW, P1, P2, P3, Daemon, main_page, page_id
from fake_notion import FakeNotion, database_of
from test_sync_pages import turned_into_a_wiki

from trove import db, sources
from trove.notion import NotionHTTPError
from trove.settings import SyncSettings
from trove.sync import outside, passes

PROFILES = """
[profiles.owner]
admin = ["*"]

[profiles.reader]
"""
WINDOWED = replace(MAIN, window_field="edue", window_days=90)
OLD = "2020-01-05"
NOT_SYNCED = "00000000-0000-4000-8000-0000000000e9"


def _due(page: dict, start: str | None) -> dict:
    page["properties"]["Due"]["date"] = start and {"start": start, "end": None,
                                                   "time_zone": None}
    return page


@pytest.fixture(name="daemon")
def windowed_daemon(short_dir: Path, fake: FakeNotion,
                    monkeypatch: pytest.MonkeyPatch) -> Iterator[Daemon]:
    """P1 is in the window, P2 was cut by it."""
    monkeypatch.setattr(write_daemon, "MAIN", WINDOWED)
    _due(fake.page(P2), OLD)
    d = Daemon(short_dir, fake)
    d.profiles_path.write_text(PROFILES)
    yield d
    d.close()


def _refused(d: Daemon, answer: dict, code: str) -> str:
    """The text of a refusal that sent nothing and closed its row with `code`."""
    assert answer["ok"] is False and answer["code"] == code, answer
    assert [m for m, _p in d.since_mark() if m != "GET"] == []
    row = d.writes()[-1]
    assert (row["id"], row["state"], row["reason"]) == (answer["write_id"], "refused", code)
    return str(answer["error"]).removeprefix(f"{code}: ")


def _update(d: Daemon, pid: str) -> dict:
    return d.call(profile="owner", page_id=pid, expected_version="x", properties={"Done": True})


@pytest.mark.parametrize("request_of", [
    {"op": "update_page", "page_id": P2, "expected_version": "x", "properties": {"Done": True}},
    {"op": "append_body", "page_id": P2, "markdown": "x", "expected_body_version": "x"},
    {"op": "trash_page", "page_id": P2},
    {"op": "restore_page", "page_id": P2},
    {"op": "add_comment", "page_id": P2, "text": "x"},
    {"op": "move_page", "page_id": P2, "parent": {"collection": "other_db"}},
    {"op": "create_page", "parent": {"page_id": P2}, "properties": {"title": "Under it"}},
    {"op": "create_database", "parent": {"page_id": P2}, "title": "Under it",
     "properties": {"Name": {"type": "title"}}},
], ids=lambda r: r["op"])
def test_a_write_to_a_page_the_window_cut_says_so(daemon: Daemon, request_of: dict) -> None:
    said = _refused(daemon, daemon.call(profile="owner", **request_of), "outside_window")

    assert said == (
        f"page {P2} is in 'example_db', which Trove keeps for the last 90 days by 'Due' "
        f"(window_days in trove.toml); its Due is {OLD}. To write it through Trove, raise "
        "window_days of this source, or delete window_days and window_field to keep it "
        "whole, then restart trove-sync and the server"
    )
    assert daemon.since_mark() == [("GET", f"/v1/pages/{P2}")]


def test_a_revert_on_a_page_the_window_cut_since_says_so(
    daemon: Daemon, fake: FakeNotion
) -> None:
    done = daemon.call(profile="owner", page_id=P1, expected_version=daemon.version(P1),
                       properties={"Done": True})
    assert done["ok"] is True, done
    _due(fake.page(P1), OLD)
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, WINDOWED, NOW)
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="revert", profile="owner", write_id=done["write_id"])

    assert "its Due is 2020-01-05" in _refused(daemon, answer, "outside_window")
    assert daemon.since_mark() == [("GET", f"/v1/pages/{P1}")]


def _made(d: Daemon, *, under_a_page: bool = False) -> dict:
    asked = ({"parent": {"page_id": P1}, "properties": {"title": "New"}} if under_a_page else
             {"parent": {"collection": "example_db"},
              "properties": {"Name": "New", "Due": {"start": "2099-01-01"}}})
    made = d.call(op="create_page", profile="owner", **asked)
    assert made["ok"] is True, made
    return made


def _forget(d: Daemon, pid: str) -> None:
    """The database without the page, as a write-through that failed leaves it."""
    with d.conn:
        d.conn.execute("DELETE FROM pages WHERE id = ?", (pid,))
    d.mark = len(d.fake.requests)


def test_a_revert_of_a_create_whose_page_the_window_cut_since_says_so(
    daemon: Daemon, fake: FakeNotion
) -> None:
    made = _made(daemon)
    _due(fake.page(made["id"]), OLD)
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, WINDOWED, NOW)
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="revert", profile="owner", write_id=made["write_id"])

    assert "its Due is 2020-01-05" in _refused(daemon, answer, "outside_window")
    assert daemon.since_mark() == [("GET", f"/v1/pages/{made['id']}")]


@pytest.mark.parametrize("under_a_page", [False, True])
@pytest.mark.parametrize("trashed", [False, True])
def test_a_revert_of_a_create_no_window_cut_waits_for_a_pass_only_if_one_would_bring_it(
    daemon: Daemon, fake: FakeNotion, trashed: bool, under_a_page: bool
) -> None:
    made = _made(daemon, under_a_page=under_a_page)
    fake.page(made["id"])["in_trash"] = trashed
    _forget(daemon, made["id"])

    answer = daemon.call(op="revert", profile="owner", write_id=made["write_id"])

    assert _refused(daemon, answer, "unknown_collection") == (
        f"page {made['id']} is not in Trove: no collection it syncs holds it" if trashed else
        f"write {made['write_id']} made page {made['id']}, but the page is not in Trove yet; "
        "retry after the next sync pass")


def test_a_revert_of_a_create_under_a_page_passes_once_a_pass_brought_the_page(
    daemon: Daemon, fake: FakeNotion
) -> None:
    made = _made(daemon, under_a_page=True)
    _forget(daemon, made["id"])
    early = daemon.call(op="revert", profile="owner", write_id=made["write_id"])
    assert "retry after the next sync pass" in _refused(daemon, early, "unknown_collection")

    pages = sources.named(daemon.conn, daemon.settings, db.PAGES)
    assert pages is not None
    outside.outside_pass(daemon.conn, daemon.client, daemon.settings, pages, NOW)
    answer = daemon.call(op="revert", profile="owner", write_id=made["write_id"])

    assert answer["ok"] is True, answer
    assert fake.page(made["id"])["in_trash"] is True


@pytest.mark.parametrize("parent", [None, {"type": "agent_id", "agent_id": "x"}])
def test_a_revert_of_a_create_whose_place_cannot_be_told_promises_no_pass(
    daemon: Daemon, fake: FakeNotion, parent: dict | None
) -> None:
    """No pass is known to bring a page of no parent, or of a kind Trove does not know."""
    made = _made(daemon, under_a_page=True)
    fake.page(made["id"])["parent"] = parent
    _forget(daemon, made["id"])

    answer = daemon.call(op="revert", profile="owner", write_id=made["write_id"])

    assert _refused(daemon, answer, "unknown_collection") == (
        f"page {made['id']} is not in Trove: no collection it syncs holds it")


def test_a_revert_of_a_create_whose_page_is_a_wiki_database_now_promises_no_pass(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The database stands where the page stood, under a page: it is no page to bring."""
    made = _made(daemon, under_a_page=True)
    turned_into_a_wiki(fake, made["id"], NOT_SYNCED)
    _forget(daemon, made["id"])

    answer = daemon.call(op="revert", profile="owner", write_id=made["write_id"])

    assert _refused(daemon, answer, "unknown_collection") == (
        f"page {made['id']} is not in Trove: no collection it syncs holds it")


def test_a_revert_of_a_create_under_a_page_promises_no_pass_where_pages_are_left_out(
    short_dir: Path, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daemon started again with `[sync] exclude = ["pages"]` after the create: no
    pass reads the pages outside databases any more."""
    monkeypatch.setattr(write_daemon, "MAIN", WINDOWED)
    before = Daemon(short_dir, fake)
    try:
        before.profiles_path.write_text(PROFILES)
        made = _made(before, under_a_page=True)
        _forget(before, made["id"])
    finally:
        before.close()
    monkeypatch.setattr(db_fixtures, "SyncSettings",
                        lambda: SyncSettings(exclude=(db.PAGES,)))
    d = Daemon(short_dir, fake)
    try:
        d.profiles_path.write_text(PROFILES)

        answer = d.call(op="revert", profile="owner", write_id=made["write_id"])

        assert _refused(d, answer, "unknown_collection") == (
            f"page {made['id']} is not in Trove: no collection it syncs holds it")
    finally:
        d.close()


@pytest.mark.parametrize("due", [None, "2099-01-01"])
def test_a_page_in_the_window_not_read_yet_is_to_be_tried_again(
    daemon: Daemon, fake: FakeNotion, due: str | None
) -> None:
    fake.put_page(DS_MAIN, _due(main_page(3), due))

    said = _refused(daemon, _update(daemon, P3), "unknown_collection")

    assert "'example_db'" in said and "retry after the next sync pass" in said


def test_a_page_not_read_yet_of_a_collection_kept_whole_is_to_be_tried_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The window is of `example_db`; the page is in `other_db`, which has none."""
    fake.put_page(DS_OTHER, main_page(3))

    said = _refused(daemon, _update(daemon, P3), "unknown_collection")

    assert said == (f"page {P3} is in 'other_db', but Trove has not read it yet; "
                    "retry after the next sync pass")


@pytest.mark.parametrize(("change", "named"), [
    ("deleted", "its window field deleted"), ("made a text", "its window field: type changed")])
def test_a_page_not_read_for_a_window_field_that_cannot_cut_names_the_field(
    daemon: Daemon, fake: FakeNotion, change: str, named: str
) -> None:
    """The full pass lists nothing while the field is so, and the others list only
    the pages edited since: no later pass brings the page."""
    page = main_page(3)
    schema = fake.source(DS_MAIN)["properties"]
    if change == "deleted":
        del schema["Due"], page["properties"]["Due"]
    else:
        schema["Due"] = {"id": "edue", "name": "Due", "type": "rich_text", "rich_text": {}}
        page["properties"]["Due"] = {"id": "edue", "type": "rich_text", "rich_text": []}
    fake.put_page(DS_MAIN, page)
    before = _refused(daemon, _update(daemon, P3), "unknown_collection")
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, WINDOWED, NOW)

    after = _refused(daemon, _update(daemon, P3), "unknown_collection")

    assert before == after
    assert f"page {P3} is in 'example_db'" in after and named in after, after
    assert "next sync pass" not in after, after
    for way_out in ("window_field", "window_days", "restart trove-sync"):
        assert way_out in after, after


@pytest.mark.parametrize("kind", ["full", "incremental"])
def test_a_page_not_read_for_a_pass_that_failed_names_the_failure(
    daemon: Daemon, fake: FakeNotion, kind: str
) -> None:
    fake.put_page(DS_MAIN, main_page(3))
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 400, 1, method="POST",
              code="validation_error")
    with pytest.raises(NotionHTTPError) as failed:
        if kind == "full":
            passes.full_pass(daemon.conn, daemon.client, daemon.settings, WINDOWED, NOW)
        else:
            passes.incremental_pass(daemon.conn, daemon.client, daemon.settings, WINDOWED, NOW)

    daemon.mark = len(fake.requests)
    said = _refused(daemon, _update(daemon, P3), "unknown_collection")

    assert "'example_db'" in said and passes.describe(failed.value) in said, said
    assert "retry after a pass that ends without an error" in said, said


@pytest.mark.parametrize("why", ["not there", "in the trash", "not synced", "under a page"])
def test_a_page_trove_would_not_hold_is_unknown_as_before(
    daemon: Daemon, fake: FakeNotion, why: str
) -> None:
    pid = P2
    if why == "not there":
        pid = page_id(999)
    elif why == "in the trash":
        fake.page(P2)["in_trash"] = True
    elif why == "not synced":
        fake.add_source(NOT_SYNCED, {"title": [], "properties": {}})
        fake.page(P2)["parent"] = {"type": "data_source_id", "data_source_id": NOT_SYNCED}
    else:
        fake.page(P2)["parent"] = {"type": "page_id", "page_id": P1}

    said = _refused(daemon, _update(daemon, pid), "unknown_collection")

    assert said == f"page {pid} is not in Trove: no collection it syncs holds it"
    assert daemon.since_mark() == [("GET", f"/v1/pages/{pid}")]


@pytest.mark.parametrize("why", ["rate limited", "refused", "stopped"])
def test_a_page_that_cannot_be_read_is_unknown_and_says_so(
    daemon: Daemon, fake: FakeNotion, why: str
) -> None:
    stop = threading.Event()
    daemon.client._stop = stop
    fake.fail(f"^/v1/pages/{P2}$", 500 if why == "refused" else 429, times=99, method="GET",
              then=stop.set if why == "stopped" else None)

    said = _refused(daemon, _update(daemon, P2), "unknown_collection")

    assert said.startswith(f"page {P2} is not in Trove, and it could not be read to tell why (")


def test_what_is_no_id_is_not_asked_of_notion(daemon: Daemon) -> None:
    """The id goes into the path of the request."""
    _refused(daemon, _update(daemon, "../users/me"), "invalid_value")

    assert daemon.since_mark() == []


def test_with_no_window_anywhere_notion_is_not_asked(short_dir: Path, fake: FakeNotion) -> None:
    d = Daemon(short_dir, fake)
    d.profiles_path.write_text(PROFILES)
    try:
        said = _refused(d, _update(d, page_id(999)), "unknown_collection")
        assert said == f"page {page_id(999)} is not in Trove: no collection it syncs holds it"
        assert d.since_mark() == []
    finally:
        d.close()


def test_a_wiki_row_the_window_cut_says_so(daemon: Daemon, fake: FakeNotion) -> None:
    """Notion names the parent of a row of a wiki database by the database: the
    row is told to be in its collection all the same."""
    fake.set_parent(P2, {"type": "database_id", "database_id": database_of(DS_MAIN)})

    said = _refused(daemon, _update(daemon, P2), "outside_window")

    assert said.startswith(f"page {P2} is in 'example_db', which Trove keeps")
