"""Creating pages through the daemon:
`create_page` in a collection of the profile, with an icon and a body of
paragraphs, its idempotency key checked after a lost answer or a daemon that
died between POST and `done`, and its revert to the trash. Also: a newer row is
not marked gone by an older answer, and text is cut by the strictest count of a
character.

The daemon is that of `daemon.py`: a real socket, the sync's own
database, the fake Notion on 127.0.0.1. Every id, name and value is invented.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from broken_connections import writes_meet
from daemon import (
    DS_MAIN,
    DS_OTHER,
    MAIN,
    NOW,
    P1,
    P2,
    PROFILES,
    T11,
    Daemon,
    edited_and_passed_before,
    left_as_passed,
    main_page,
    may_have_landed,
    page_id,
    reopen,
    text,
)
from db_fixtures import ITEM_KEYS
from fake_notion import BOT_ID, FakeNotion
from support import NOTION_VERSION
from test_body import block

from trove import db
from trove.notion import NotionClient, WriteUncertain
from trove.sync import body_read, passes, write
from trove.sync.write_journal import LANDED_THEN_FAILED, Journal

PROFILES_3 = PROFILES + """
[profiles.cleaner]
delete = ["example_db"]

[profiles.keeper]
write = ["example_db"]
delete = ["example_db"]
"""
MAIN_PARENT = {"collection": "example_db"}


@pytest.fixture
def daemon(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    d = Daemon(short_dir, fake)
    d.profiles_path.write_text(PROFILES_3)
    yield d
    d.close()


def create(d: Daemon, profile: str = "editor", **request: object) -> dict:
    request.setdefault("parent", MAIN_PARENT)
    return d.call(op="create_page", profile=profile, **request)


def stored(d: Daemon, pid: str) -> dict | None:
    row = d.conn.execute("SELECT * FROM pages WHERE id = ?", (pid,)).fetchone()
    return None if row is None else dict(row)


def age_page(fake: FakeNotion, page_id: str, seconds: float) -> None:
    """Move a page's creation `seconds` into the past, with the rows `age` moved."""
    page = fake.page(page_id)
    page["created_time"] = db.stamp(
        datetime.fromisoformat(page["created_time"]) - timedelta(seconds=seconds))


def created_ids(fake: FakeNotion) -> list[str]:
    return [pid for pid in fake.children]


def age(d: Daemon, write_id: int, seconds: float) -> None:
    """Move a row's times `seconds` into the past, as if its POST was lost then."""
    row = d.conn.execute("SELECT created_at, finished_at FROM writes WHERE id = ?",
                         (write_id,)).fetchone()
    shift = timedelta(seconds=seconds)

    def back(stamp: str | None) -> str | None:
        return None if stamp is None else db.stamp(datetime.fromisoformat(stamp) - shift)

    with d.conn:
        d.conn.execute("UPDATE writes SET created_at = ?, finished_at = ? WHERE id = ?",
                       (back(row["created_at"]), back(row["finished_at"]), write_id))


def gone_from_schema(d: Daemon, fake: FakeNotion, field: str, option: str | None = None) -> None:
    """The property, or the one option of it, is gone from Notion and from the schema Trove
    holds."""
    (raw,) = d.conn.execute("SELECT schema_json FROM data_sources WHERE id = ?",
                            (DS_MAIN,)).fetchone()
    held = json.loads(raw)
    for schema in (held, fake.source(DS_MAIN)):
        if option is None:
            del schema["properties"][field]
        else:
            of = schema["properties"][field][schema["properties"][field]["type"]]
            of["options"] = [o for o in of["options"] if o["name"] != option]
    with d.conn:
        d.conn.execute("UPDATE data_sources SET schema_json = ? WHERE id = ?",
                       (json.dumps(held), DS_MAIN))


# -- 1. create_page ---------------------------------------------------------------


def test_create_posts_the_page_writes_it_through_and_journals(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = create(
        daemon,
        properties={"Name": "Fresh", "Amount": 5, "Status": "beta", "Owner": [T11]},
        icon="🌱",
    )

    assert answer["ok"] is True, answer
    assert answer["created"] is True
    (body,) = fake.posts()
    assert body == {
        "parent": {"data_source_id": DS_MAIN},
        "properties": {
            "enam": {"title": [{"type": "text", "text": {"content": "Fresh"}}]},
            "eamt": {"number": 5},
            "ests": {"select": {"name": "Beta"}},
            "eown": {"relation": [{"id": T11}]},
        },
        "icon": {"type": "emoji", "emoji": "🌱"},
    }
    (new,) = created_ids(fake)
    assert answer["id"] == new and new.replace("-", "") in answer["url"]
    assert answer["page"]["Name"] == "Fresh" and answer["page"]["Status"] == "Beta"
    assert answer["page"]["version"] == answer["version"]
    assert ITEM_KEYS <= set(answer["page"])
    assert answer["diff"] == {"Name": [None, "Fresh"], "Amount": [None, 5],
                              "Status": [None, "Beta"], "Owner": [None, [T11]]}
    assert answer["db_fresh"] is True

    # Into the database from the POST's own answer, at the time of that answer.
    row = stored(daemon, new)
    assert row is not None and row["version"] == answer["version"]
    assert row["fetched_at"] is not None and row["gone_at"] is None
    assert not [p for m, p in daemon.since_mark() if p == f"/v1/pages/{new}"]
    # The other side of the relation moved with it, at once.
    back = json.loads(stored(daemon, T11)["props_json"])["xbck"]["relation"]  # type: ignore[index]
    assert new in [x["id"] for x in back]

    (w,) = daemon.writes()
    assert w["op"] == "create_page" and w["state"] == "done"
    assert w["profile"] == "editor" and w["collection"] == "example_db"
    assert w["target_kind"] == "page" and w["target_id"] == new
    assert w["id"] == answer["write_id"] and w["version_after"] == answer["version"]
    assert w["idempotency_key"] is None and w["request_hash"]
    assert w["before_json"] is None
    after = json.loads(w["after_json"])
    assert set(after["properties"]) == {"enam", "eamt", "ests", "eown"}
    assert after["icon"] == {"type": "emoji", "emoji": "🌱"}


def test_a_table_in_the_body_is_refused_by_its_line_and_no_page_is_made(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = create(daemon, properties={"Name": "Grid"},
                    body="intro\n\n| a | b |\n| --- | --- |\n| 1 | 2 |\n")

    assert answer["code"] == "invalid_value", answer
    assert "line 3" in answer["error"] and "table" in answer["error"], answer
    assert fake.posts() == []


def test_create_needs_write_on_that_collection(daemon: Daemon, fake: FakeNotion) -> None:
    for profile in ("cleaner", "bystander"):
        answer = create(daemon, profile, properties={"Name": "No"})
        assert answer["ok"] is False and answer["code"] == "forbidden", answer
        assert profile in answer["error"] and "example_db" in answer["error"]
    assert fake.posts() == []
    assert [(r["state"], r["reason"]) for r in daemon.writes()] == [
        ("refused", "forbidden"), ("refused", "forbidden"),
    ]


def test_a_collection_trove_does_not_sync_is_unknown(daemon: Daemon, fake: FakeNotion) -> None:
    answer = create(daemon, parent={"collection": "nowhere"}, properties={"Name": "No"})
    assert answer["code"] == "unknown_collection", answer
    assert fake.posts() == []


@pytest.mark.parametrize("parent", [
    {"page_id": 5},
    "example_db",
    {"collection": "example_db", "page_id": P1},
    None,
])
def test_a_parent_is_a_collection_or_a_page(
    daemon: Daemon, fake: FakeNotion, parent: object
) -> None:
    answer = create(daemon, parent=parent, properties={"Name": "No"})
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert fake.posts() == []


@pytest.mark.parametrize("extra", [
    {"page_id": P1},
    {"expected_version": "x"},
    {"properties": ["Name"]},
    {"icon": 5},
    {"body": 5},
    {"idempotency_key": ""},
    {"idempotency_key": 7},
    {"idempotency_key": "k" * 201},
    {"dry_run": "yes"},
])
def test_create_takes_only_its_own_arguments(
    daemon: Daemon, fake: FakeNotion, extra: dict
) -> None:
    answer = create(daemon, **{"properties": {"Name": "No"}, **extra})
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert fake.posts() == []


def test_values_are_checked_as_an_update_checks_them(daemon: Daemon, fake: FakeNotion) -> None:
    assert create(daemon, properties={"Total": 3})["code"] == "read_only_property"
    assert create(daemon, properties={"Status": "Gamma"})["code"] == "unknown_option"
    assert create(daemon, properties={"Nope": 1})["code"] == "unknown_property"
    assert create(daemon, properties={"Files": [{"name": "a.txt", "url": None}]})[
        "code"] == "api_unsupported"
    assert fake.posts() == []


def test_create_dry_run_sends_nothing_and_holds_no_key(daemon: Daemon, fake: FakeNotion) -> None:
    answer = create(daemon, properties={"Name": "Draft"}, body="One.", idempotency_key="k1",
                    dry_run=True)

    assert answer["ok"] is True and answer["dry_run"] is True, answer
    assert answer["notion_request"]["method"] == "POST"
    assert answer["notion_request"]["path"] == "/v1/pages"
    assert answer["notion_request"]["body"]["children"][0]["type"] == "paragraph"
    assert answer["diff"] == {"Name": [None, "Draft"]}
    assert fake.posts() == []
    (w,) = daemon.writes()
    assert w["state"] == "dry_run" and w["idempotency_key"] is None

    # The key is free: the real call carries it out.
    real = create(daemon, properties={"Name": "Draft"}, body="One.", idempotency_key="k1")
    assert real["ok"] is True and real["created"] is True, real
    assert len(fake.posts()) == 1


@pytest.mark.parametrize(("parent", "properties", "place"), [
    (MAIN_PARENT, {"Name": "One"}, {"data_source_id": DS_MAIN}),
    ({"page_id": P1}, {"title": "One"}, {"page_id": P1}),
], ids=["collection", "page"])
def test_the_answer_says_where_the_page_was_made_as_its_dry_run_does(
    daemon: Daemon, parent: dict, properties: dict, place: dict
) -> None:
    daemon.profiles_path.write_text(PROFILES_3 + '\n[profiles.pager]\nwrite = ["*"]\n')
    dry = create(daemon, "pager", parent=parent, properties=properties, dry_run=True)
    made = create(daemon, "pager", parent=parent, properties=properties)

    assert made["ok"] is True, made
    assert made["parent"] == dry["notion_request"]["body"]["parent"] == place


def test_a_refused_post_is_failed_and_frees_its_key(daemon: Daemon, fake: FakeNotion) -> None:
    fake.fail("^/v1/pages$", 400, times=1, method="POST", code="validation_error")
    answer = create(daemon, properties={"Name": "One"}, idempotency_key="k-fail")
    assert answer["code"] == "notion_error", answer
    (w,) = daemon.writes()
    assert w["state"] == "failed" and w["idempotency_key"] is None

    again = create(daemon, properties={"Name": "One"}, idempotency_key="k-fail")
    assert again["ok"] is True and again["created"] is True, again
    assert len(fake.posts()) == 2


# -- 2. the idempotency key -------------------------------------------------


def test_the_same_key_again_returns_the_same_page_without_notion(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first = create(daemon, properties={"Name": "Report 2026-11"}, idempotency_key="rep:2026-11")
    daemon.mark = len(fake.requests)

    second = create(daemon, properties={"Name": "Report 2026-11"}, idempotency_key="rep:2026-11")

    assert second["ok"] is True and second["created"] is False, second
    assert second["id"] == first["id"] and second["write_id"] == first["write_id"]
    assert second["page"]["Name"] == "Report 2026-11"
    assert second["version"] == first["version"]
    assert second["parent"] == first["parent"] == {"data_source_id": DS_MAIN}
    assert second["url"] == first["url"] and second["diff"] == {} and second["db_fresh"] is True
    assert daemon.since_mark() == []
    assert len(fake.posts()) == 1
    (w,) = daemon.writes()
    assert w["idempotency_key"] == "rep:2026-11" and w["state"] == "done"


def test_the_same_key_with_another_request_is_a_mismatch(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first = create(daemon, properties={"Name": "A"}, idempotency_key="k2")
    answer = create(daemon, properties={"Name": "B"}, idempotency_key="k2")

    assert answer["ok"] is False and answer["code"] == "idempotency_mismatch", answer
    assert str(first["write_id"]) in answer["error"]
    assert len(fake.posts()) == 1
    rows = daemon.writes()
    assert [(r["state"], r["reason"], r["idempotency_key"]) for r in rows] == [
        ("done", None, "k2"), ("refused", "idempotency_mismatch", None),
    ]


@pytest.mark.parametrize("gone", [("Status", "Beta"), ("Status",)], ids=["option", "property"])
def test_a_done_create_answers_its_key_though_what_it_wrote_is_gone_from_the_schema(
    daemon: Daemon, fake: FakeNotion, gone: tuple[str, ...]
) -> None:
    asked = {"Name": "Report", "Status": "Beta"}
    first = create(daemon, properties=asked, idempotency_key="k-schema")
    gone_from_schema(daemon, fake, *gone)
    daemon.mark = len(fake.requests)

    again = create(daemon, properties=asked, idempotency_key="k-schema")

    assert again["ok"] is True and again["created"] is False, again
    assert (again["id"], again["write_id"]) == (first["id"], first["write_id"])
    assert again["page"]["Name"] == "Report"
    assert daemon.since_mark() == [] and len(daemon.writes()) == 1


def test_the_key_of_a_done_create_is_a_mismatch_before_the_values_are_read(
    daemon: Daemon, fake: FakeNotion
) -> None:
    create(daemon, properties={"Name": "A"}, idempotency_key="k-values")
    daemon.mark = len(fake.requests)

    answer = create(daemon, properties={"Name": "A", "Status": "Gamma"},
                    idempotency_key="k-values")

    assert answer["code"] == "idempotency_mismatch", answer
    assert daemon.since_mark() == []


@pytest.mark.parametrize("closed", [True, False], ids=["closed", "left pending"])
def test_a_retry_that_loses_its_answer_too_has_a_minute_of_its_own(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, closed: bool
) -> None:
    """Notion may not list the page of the second POST yet, though the first was lost long
    ago: with the database refusing the end of the row it is `pending`, and says when it
    was sent again."""
    asked: dict[str, Any] = {"properties": {"Name": "Lost"}, "idempotency_key": "k-twice"}
    fake.fail("^/v1/pages$", 503, times=2, method="POST")
    lost = create(daemon, **asked)
    age(daemon, lost["write_id"], 61)

    def refused(self: Journal, state: str, **fields: object) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as broken:
        if not closed:
            broken.setattr(Journal, "close", refused)
        assert create(daemon, **asked)["ok"] is False
    assert len(fake.posts()) == 2
    assert daemon.writes()[0]["state"] == ("unknown" if closed else "pending")

    again = create(daemon, **asked)

    assert again["code"] == "outcome_unknown" and "retry not before" in again["error"], again
    assert len(fake.posts()) == 2


@pytest.mark.parametrize("name", ["Lost", "Another"], ids=["the same request", "another"])
def test_a_retry_refused_for_its_values_leaves_the_row_of_the_key_as_it_was(
    daemon: Daemon, fake: FakeNotion, name: str
) -> None:
    """The page may have been made: a row closed by the refusal of a later call would
    say that it was not, and the key would be lost to it."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    lost = create(daemon, properties={"Name": "Lost", "Status": "Beta"}, idempotency_key="k-left")
    assert lost["code"] == "outcome_unknown", lost
    gone_from_schema(daemon, fake, "Status", "Beta")
    age(daemon, lost["write_id"], 61)
    (before,) = daemon.writes()

    again = create(daemon, properties={"Name": name, "Status": "Beta"}, idempotency_key="k-left")

    assert again["ok"] is False and again["code"] == "unknown_option", again
    left, refused = daemon.writes()
    assert left == before and left["state"] == "unknown"
    assert (refused["state"], refused["idempotency_key"]) == ("refused", None)
    assert len(fake.posts()) == 1


# A client that retries a create regenerates its text:
# another request with the key of a write left without an outcome is looked for
# as that write asked, once Notion lists fresh pages.


def test_a_key_left_unknown_by_a_post_that_did_not_land_moves_to_the_new_request(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    first = create(daemon, properties={"Name": "Draft one"}, idempotency_key="k-redo")
    assert first["code"] == "outcome_unknown", first
    age(daemon, first["write_id"], 3600)

    again = create(daemon, properties={"Name": "Draft two"}, idempotency_key="k-redo")

    assert again["ok"] is True and again["created"] is True, again
    (new,) = created_ids(fake)
    assert again["id"] == new and again["page"]["Name"] == "Draft two"
    assert len(fake.posts()) == 2
    rows = {r["id"]: r for r in daemon.writes()}
    assert (rows[first["write_id"]]["state"], rows[first["write_id"]]["reason"],
            rows[first["write_id"]]["idempotency_key"]) == ("failed", "not_landed", None)
    made = rows[again["write_id"]]
    assert (made["state"], made["idempotency_key"], made["target_id"]) == ("done", "k-redo", new)


def test_a_key_left_unknown_by_a_post_that_landed_answers_that_page(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=3)
    first = create(daemon, properties={"Name": "Draft one", "Amount": 3},
                   idempotency_key="k-landed")
    assert first["code"] == "outcome_unknown", first
    (made,) = created_ids(fake)
    age(daemon, first["write_id"], 61)

    again = create(daemon, properties={"Name": "Draft two"}, idempotency_key="k-landed")

    assert again["ok"] is True and again["created"] is False, again
    assert again["id"] == made and again["write_id"] == first["write_id"]
    assert again["input_differed"] is True
    assert again["page"]["Name"] == "Draft one"
    assert len(fake.posts()) == 1 and created_ids(fake) == [made]
    (w,) = daemon.writes()
    assert (w["state"], w["reason"], w["target_id"]) == ("done", "input_differed", made)


def test_another_request_for_a_row_that_learnt_its_page_takes_it_without_a_look(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=3)
    first = create(daemon, properties={"Name": "Draft one"}, idempotency_key="k-id")
    (made,) = created_ids(fake)
    with daemon.conn:  # as if the daemon died after learning the id
        daemon.conn.execute("UPDATE writes SET state = 'pending', target_id = ?", (made,))
    age(daemon, first["write_id"], 61)
    daemon.mark = len(fake.requests)

    again = create(daemon, properties={"Name": "Draft two"}, idempotency_key="k-id")

    assert again["ok"] is True and again["created"] is False, again
    assert again["id"] == made and again["input_differed"] is True
    assert not [p for m, p in daemon.since_mark() if p.endswith("/query")]
    assert len(fake.posts()) == 1


def test_another_request_whose_earlier_request_is_refused_now_names_that_write(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    first = create(daemon, properties={"Name": "Draft one", "Amount": 3},
                   idempotency_key="k-gone")
    gone_from_schema(daemon, fake, "Amount")
    age(daemon, first["write_id"], 61)
    (before,) = daemon.writes()

    again = create(daemon, properties={"Name": "Draft two"}, idempotency_key="k-gone")

    assert again["ok"] is False, again
    assert f"write {first['write_id']}, which holds this idempotency_key" in again["error"]
    assert len(fake.posts()) == 1
    left, refused = daemon.writes()
    assert left == before and (left["state"], left["idempotency_key"]) == ("unknown", "k-gone")
    assert (refused["state"], refused["idempotency_key"]) == ("refused", None)


def test_a_post_notion_refused_leaves_the_key_to_another_request(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A 400 is known not to have landed: its row is failed and holds no key."""
    fake.fail("^/v1/pages$", 400, times=1, method="POST")
    first = create(daemon, properties={"Name": "Draft one"}, idempotency_key="k-400")
    assert first["code"] == "notion_error", first

    again = create(daemon, properties={"Name": "Draft two"}, idempotency_key="k-400")

    assert again["ok"] is True and again["created"] is True, again
    assert again["page"]["Name"] == "Draft two"
    rows = {r["id"]: r for r in daemon.writes()}
    assert (rows[first["write_id"]]["state"], rows[first["write_id"]]["idempotency_key"]) == (
        "failed", None)
    assert rows[again["write_id"]]["idempotency_key"] == "k-400"


def test_another_request_soon_after_a_lost_post_waits_for_the_listing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    first = create(daemon, properties={"Name": "Draft one"}, idempotency_key="k-wait")
    daemon.mark = len(fake.requests)

    soon = create(daemon, properties={"Name": "Draft two"}, idempotency_key="k-wait")

    assert soon["code"] == "outcome_unknown" and "retry not before" in soon["error"], soon
    assert soon["write_id"] == first["write_id"]
    assert daemon.since_mark() == [] and len(fake.posts()) == 1
    (w,) = daemon.writes()
    assert (w["state"], w["idempotency_key"]) == ("unknown", "k-wait")


def test_another_request_for_a_row_that_holds_no_request_is_a_mismatch(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A row journaled before the request was kept cannot be looked for as it asked."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    first = create(daemon, properties={"Name": "Draft one"}, idempotency_key="k-old")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = NULL WHERE id = ?",
                            (first["write_id"],))
    age(daemon, first["write_id"], 61)

    again = create(daemon, properties={"Name": "Draft two"}, idempotency_key="k-old")

    assert again["code"] == "idempotency_mismatch", again
    assert len(fake.posts()) == 1


# The look after a lost POST is by creator: pages of the
# data source the integration's bot made since the row, that no other row made.
# Values are not compared: a person may edit the page before the retry.


def test_a_landed_page_a_person_edited_is_still_the_one_made(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A landed, its answer lost; a person edits its title;
    an hour later the retry with text B takes A's page and makes none."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=3)
    first = create(daemon, properties={"Name": "A"}, idempotency_key="k-edit")
    assert first["code"] == "outcome_unknown", first
    (made,) = created_ids(fake)
    title = fake.page(made)["properties"]["Name"]["title"][0]
    title["plain_text"] = title["text"]["content"] = "A edited"
    age(daemon, first["write_id"], 3600)
    age_page(fake, made, 3600)

    again = create(daemon, properties={"Name": "B"}, idempotency_key="k-edit")

    assert again["ok"] is True and again["created"] is False, again
    assert again["id"] == made and again["input_differed"] is True
    assert again["page"]["Name"] == "A edited"
    assert created_ids(fake) == [made] and len(fake.posts()) == 1


def test_the_same_request_takes_its_page_a_person_edited(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=3)
    first = create(daemon, properties={"Name": "A"}, idempotency_key="k-edit2")
    (made,) = created_ids(fake)
    title = fake.page(made)["properties"]["Name"]["title"][0]
    title["plain_text"] = title["text"]["content"] = "A edited"
    age(daemon, first["write_id"], 3600)
    age_page(fake, made, 3600)

    again = create(daemon, properties={"Name": "A"}, idempotency_key="k-edit2")

    assert again["ok"] is True and again["created"] is False and again["id"] == made, again
    assert "input_differed" not in again
    assert len(fake.posts()) == 1


def _a_landed_b_did_not(daemon: Daemon, fake: FakeNotion, key_a: str | None) -> tuple[dict, dict]:
    """A lands, its answer lost; B does not land, its answer
    lost too; neither could look then. An hour passes."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=6)
    a = create(daemon, properties={"Name": "A"},
               **({"idempotency_key": key_a} if key_a else {}))
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    b = create(daemon, properties={"Name": "B"}, idempotency_key="kb")
    assert a["code"] == b["code"] == "outcome_unknown", (a, b)
    assert len(created_ids(fake)) == 1
    age(daemon, a["write_id"], 3600)
    age(daemon, b["write_id"], 3600)
    age_page(fake, created_ids(fake)[0], 3600)
    return a, b


def test_a_retry_while_another_write_is_without_an_outcome_is_ambiguous(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The page the bot made may be the other open write's: neither takes it."""
    a, b = _a_landed_b_did_not(daemon, fake, "ka")
    (made,) = created_ids(fake)

    b_again = create(daemon, properties={"Name": "B"}, idempotency_key="kb")
    assert b_again["code"] == "ambiguous_retry", b_again
    assert made in b_again["error"]
    assert f"another write {a['write_id']} left without an outcome may have made it" in (
        b_again["error"]), b_again
    assert "more than one page" not in b_again["error"]

    a_again = create(daemon, properties={"Name": "A"}, idempotency_key="ka")
    assert a_again["code"] == "ambiguous_retry", a_again
    assert f"another write {b['write_id']} left without an outcome may have made it" in (
        a_again["error"]), a_again
    assert created_ids(fake) == [made]
    assert not daemon.conn.execute(
        "SELECT 1 FROM writes WHERE target_id = ?", (made,)).fetchone()


def test_a_retry_while_another_write_sent_again_is_open_still_is_ambiguous(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The row of the other keeps the end of its request before, of long before the page."""
    a, _ = _a_landed_b_did_not(daemon, fake, "ka")
    age(daemon, a["write_id"], 3600)
    reopen(daemon, a["write_id"])

    b_again = create(daemon, properties={"Name": "B"}, idempotency_key="kb")

    assert b_again["code"] == "ambiguous_retry", b_again
    assert f"another write {a['write_id']} left without an outcome" in b_again["error"], b_again


def test_a_retry_while_a_write_without_a_key_is_without_an_outcome_is_ambiguous(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _a_landed_b_did_not(daemon, fake, None)
    (made,) = created_ids(fake)

    b_again = create(daemon, properties={"Name": "B"}, idempotency_key="kb")

    assert b_again["code"] == "ambiguous_retry", b_again
    assert created_ids(fake) == [made]
    assert not daemon.conn.execute(
        "SELECT 1 FROM writes WHERE target_id = ?", (made,)).fetchone()


def test_a_retry_while_a_write_broken_after_its_post_landed_is_without_an_outcome_is_ambiguous(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A, with no key, lands and its daemon breaks before it learns the page's id: its
    row is `failed` after the write landed, with no page. The page may be A's: B, whose
    answer is lost, does not take it."""
    real = daemon.client.create_page

    def answered_without_an_id(body: dict) -> dict:
        real(body)
        return {}

    monkeypatch.setattr(daemon.client, "create_page", answered_without_an_id)
    call = {"op": "create_page", "profile": "editor", "caller": "t",
            "parent": MAIN_PARENT, "properties": {"Name": "A"}}
    may_have_landed(daemon.service.handle(call, os.getuid()))
    monkeypatch.setattr(daemon.client, "create_page", real)
    a = daemon.conn.execute("SELECT * FROM writes ORDER BY id DESC").fetchone()
    assert a["state"] == "failed" and a["target_id"] is None, dict(a)
    (made,) = created_ids(fake)
    fake.fail("^/v1/pages$", 503, times=1, method="POST")

    b = create(daemon, properties={"Name": "B"}, idempotency_key="kb")

    assert b["ok"] is False and b["code"] == "ambiguous_retry", b
    assert f"another write {a['id']} left without an outcome may have made it" in (
        b["error"]), b
    assert created_ids(fake) == [made]


def test_an_open_write_older_than_the_page_found_leaves_it_to_its_own(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A write without an outcome whose window began after the page was made cannot
    have made it: the one row it may be is the one looking."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=3)
    a = create(daemon, properties={"Name": "A"}, idempotency_key="ka")
    (made,) = created_ids(fake)
    age(daemon, a["write_id"], 3600)
    fake.page(made)["created_time"] = db.stamp(datetime.now(UTC) - timedelta(hours=1))
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=3)
    later = create(daemon, properties={"Name": "B"}, idempotency_key="kb")
    assert later["code"] == "outcome_unknown", later

    again = create(daemon, properties={"Name": "A"}, idempotency_key="ka")

    assert again["ok"] is True and again["id"] == made, again


def _lands_with_its_answer_lost(daemon: Daemon, fake: FakeNotion, key: str) -> tuple[dict, str]:
    """A keyed create that lands, its answer and the look after it lost; then an hour
    goes by (the row and the page both), so its retry may look."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=3)
    landed = create(daemon, properties={"Name": "Today"}, idempotency_key=key)
    assert landed["code"] == "outcome_unknown", landed
    made = created_ids(fake)[-1]
    age(daemon, landed["write_id"], 3600)
    age_page(fake, made, 3600)
    return landed, made


def test_a_page_made_a_minute_after_another_write_lost_its_answer_may_be_that_writes(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The upper bound keeps `LOOK_BACK` after `finished_at`: Notion's clock and ours
    differ, so a page stamped a minute after B lost its answer may be B's."""
    _, b = _a_landed_b_did_not(daemon, fake, "ka")
    (made,) = created_ids(fake)
    lost = daemon.conn.execute(
        "SELECT finished_at FROM writes WHERE id = ?", (b["write_id"],)).fetchone()[0]
    fake.page(made)["created_time"] = db.stamp(
        datetime.fromisoformat(lost) + timedelta(seconds=60))

    again = create(daemon, properties={"Name": "A"}, idempotency_key="ka")

    assert again["code"] == "ambiguous_retry", again
    assert f"another write {b['write_id']} left without an outcome" in again["error"]


def test_a_write_left_without_an_outcome_long_before_the_page_was_made_leaves_it_to_its_own(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A row could have made a page only until its POST was lost (finished_at, less
    nothing, plus `LOOK_BACK`): one lost two days ago, never landed, is not a
    candidate for a page made today."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    old = create(daemon, properties={"Name": "Old"})
    assert old["code"] == "outcome_unknown", old
    age(daemon, old["write_id"], 2 * 86400)
    _landed, made = _lands_with_its_answer_lost(daemon, fake, "k-today")

    again = create(daemon, properties={"Name": "Today"}, idempotency_key="k-today")

    assert again["ok"] is True and again["id"] == made, again


def test_a_create_that_failed_does_not_make_a_retry_ambiguous(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A row with an outcome made nothing (a mutant with the state filter dropped)."""
    fake.fail("^/v1/pages$", 400, times=1, method="POST")
    failed = create(daemon, properties={"Name": "Bad"})
    assert failed["ok"] is False and failed["code"] != "outcome_unknown", failed
    _landed, made = _lands_with_its_answer_lost(daemon, fake, "k-after-failed")
    age(daemon, failed["write_id"], 3600)

    again = create(daemon, properties={"Name": "Today"}, idempotency_key="k-after-failed")

    assert again["ok"] is True and again["id"] == made, again


def test_a_write_without_an_outcome_in_another_collection_does_not_make_a_retry_ambiguous(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A page of this collection is not another collection's (a mutant without the
    collection filter)."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    elsewhere = create(daemon, profile="bystander", parent={"collection": "other_db"},
                       properties={"Name": "Elsewhere"})
    assert elsewhere["code"] == "outcome_unknown", elsewhere
    _landed, made = _lands_with_its_answer_lost(daemon, fake, "k-here")
    age(daemon, elsewhere["write_id"], 3600)

    again = create(daemon, properties={"Name": "Today"}, idempotency_key="k-here")

    assert again["ok"] is True and again["id"] == made, again


def test_users_me_that_fails_leaves_the_outcome_unknown(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Without the bot's id the look cannot tell whose a page is (a mutant without
    the creator filter)."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail("^/v1/users/me$", 503, times=3)

    answer = create(daemon, properties={"Name": "A"}, idempotency_key="k-me")

    assert answer["code"] == "outcome_unknown", answer
    assert "/users/me" in answer["error"] or "NotionUnavailable" in answer["error"]
    assert len(created_ids(fake)) == 1 and len(fake.posts()) == 1


def test_a_page_a_person_made_in_the_window_is_not_taken(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    first = create(daemon, properties={"Name": "Same"}, idempotency_key="k-person")
    by_person = "00000000-0000-4000-8000-000000000076"
    fake.put_page(DS_MAIN, {
        "id": by_person, "last_edited_time": db.utc_now(),
        "properties": {"Name": {"id": "enam", "type": "title", "title": [{
            "type": "text", "text": {"content": "Same", "link": None}, "plain_text": "Same",
            "annotations": {}, "href": None}]}},
    })
    age(daemon, first["write_id"], 61)

    again = create(daemon, properties={"Name": "Same"}, idempotency_key="k-person")

    assert again["ok"] is True and again["created"] is True, again
    assert again["id"] != by_person and len(fake.posts()) == 2


def test_two_rows_left_unknown_in_one_window_are_ambiguous(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/pages$", 503, times=2, method="POST", applied=True)
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=6)
    one = create(daemon, properties={"Name": "One"}, idempotency_key="k-one")
    two = create(daemon, properties={"Name": "Two"}, idempotency_key="k-two")
    assert one["code"] == two["code"] == "outcome_unknown", (one, two)
    made = created_ids(fake)
    assert len(made) == 2

    again = create(daemon, properties={"Name": "One"}, idempotency_key="k-one")

    assert again["code"] == "ambiguous_retry", again
    assert all(pid in again["error"] for pid in made)
    assert len(fake.posts()) == 2


def test_the_bot_is_asked_once(daemon: Daemon, fake: FakeNotion) -> None:
    fake.fail("^/v1/pages$", 503, times=2, method="POST")
    create(daemon, properties={"Name": "x"}, idempotency_key="k-b1")
    create(daemon, properties={"Name": "y"}, idempotency_key="k-b2")
    assert fake.users_me == 1


def test_a_lost_answer_to_a_post_that_landed_finds_the_page(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)

    answer = create(daemon, properties={"Name": "Once", "Amount": 3}, idempotency_key="k3")

    assert answer["ok"] is True and answer["created"] is True, answer
    assert len(fake.posts()) == 1
    (new,) = created_ids(fake)
    assert answer["id"] == new and stored(daemon, new) is not None
    # The look is a query of the collection by creation time, from the row's
    # own time less two minutes, cut to the minute as Notion cuts its own.
    (query,) = [b for m, p, b, _h in fake.requests if p == f"/v1/data_sources/{DS_MAIN}/query"
                and m == "POST" and "created_time" in json.dumps(b.get("filter"))]
    (w,) = daemon.writes()
    since = (datetime.fromisoformat(w["created_at"]) - timedelta(minutes=2)).replace(
        second=0, microsecond=0)
    assert query["filter"] == {
        "timestamp": "created_time", "created_time": {"on_or_after": db.stamp(since)},
    }
    assert w["state"] == "done" and w["target_id"] == new


def test_a_lost_answer_finds_the_page_once_though_two_parts_of_the_listing_hold_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The look runs past the result limit: the page made is the last of one part and
    the first of the next, and is still one candidate."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.limit_results(DS_MAIN, 2)

    def neighbours() -> None:
        made = created_ids(fake)
        if made:
            at = datetime.fromisoformat(fake.page(made[0])["created_time"])
            for n, seconds in ((81, -1), (82, 1)):  # made by people around it
                fake.put_page(DS_MAIN, {
                    "id": page_id(n), "last_edited_time": NOW,
                    "created_time": db.stamp(at + timedelta(seconds=seconds))})

    fake.slow("POST", neighbours)

    answer = create(daemon, properties={"Name": "Once"}, idempotency_key="k-parts")

    assert answer["ok"] is True and answer["created"] is True, answer
    assert [answer["id"]] == created_ids(fake) and len(fake.posts()) == 1
    looks = [b for _m, p, b, _h in fake.requests
             if p == f"/v1/data_sources/{DS_MAIN}/query" and "filter" in b]
    assert len(looks) == 2


def test_a_lost_answer_to_a_post_that_did_not_land_is_unknown_and_never_sent_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/pages$", 503, times=1, method="POST")

    answer = create(daemon, properties={"Name": "Twice?"}, idempotency_key="k4")

    assert answer["ok"] is False and answer["code"] == "outcome_unknown", answer
    assert str(answer["write_id"]) in answer["error"]
    assert len(fake.posts()) == 1 and created_ids(fake) == []
    (w,) = daemon.writes()
    assert w["state"] == "unknown" and w["idempotency_key"] == "k4"

    # The caller's retry with the key, once Notion has had time to list a fresh
    # page, looks again, finds nothing, and posts.
    age(daemon, w["id"], 61)
    again = create(daemon, properties={"Name": "Twice?"}, idempotency_key="k4")
    assert again["ok"] is True and again["created"] is True, again
    assert len(fake.posts()) == 2 and len(created_ids(fake)) == 1
    (w,) = daemon.writes()
    assert w["state"] == "done" and w["target_id"] == again["id"]
    assert w["id"] == again["write_id"]


def test_a_lost_answer_and_a_failed_look_then_a_retry_takes_the_page(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=3)

    answer = create(daemon, properties={"Name": "Lost"}, idempotency_key="k5")

    assert answer["code"] == "outcome_unknown", answer
    (new,) = created_ids(fake)

    again = create(daemon, properties={"Name": "Lost"}, idempotency_key="k5")
    assert again["ok"] is True and again["created"] is False, again
    assert again["id"] == new and len(fake.posts()) == 1
    assert stored(daemon, new) is not None
    assert daemon.writes()[0]["state"] == "done"


def _odd(page_id: str) -> str:
    return "-" + page_id.replace("-", "").upper()[:3] + "-" + page_id.replace("-", "")[3:]


@pytest.mark.parametrize("spelled", [str, str.upper, lambda held: held.replace("-", ""), _odd],
                         ids=["as Notion spells it", "in capitals", "with no dashes",
                              "with others"])
@pytest.mark.parametrize("landed", [True, False], ids=["landed", "not landed"])
def test_the_page_of_another_create_is_not_ours_however_its_row_spells_its_id(
    daemon: Daemon, fake: FakeNotion, landed: bool, spelled: Callable[[str], str]
) -> None:
    """Both within the minute Notion's times are cut to. After the digits a row is looked up by
    comes the highest one there is."""
    fake.page_ids = "0a1b2c3d-f000-4000-9000-{:012d}"
    theirs = create(daemon, properties={"Name": "Theirs"})
    with daemon.conn:
        assert daemon.conn.execute(
            "UPDATE writes SET target_id = ? WHERE id = ? AND target_id = ?",
            (spelled(theirs["id"]), theirs["write_id"], theirs["id"])).rowcount == 1
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=landed)

    answer = create(daemon, properties={"Name": "Ours"}, idempotency_key="k-beside")

    if landed:
        assert answer["ok"] is True and answer["id"] != theirs["id"], answer
        assert answer["page"]["Name"] == "Ours" and len(created_ids(fake)) == 2
    else:
        assert (answer["ok"], answer["code"]) == (False, "outcome_unknown"), answer
        assert created_ids(fake) == [theirs["id"]]


def test_a_page_another_write_only_commented_on_since_is_still_the_one_made(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The row of the other names the page too, but not as one it made."""
    lost, made = _lands_with_its_answer_lost(daemon, fake, "k-noted")
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, NOW)
    noted = daemon.call(op="add_comment", profile="editor", page_id=made, text="a note")
    assert noted["ok"] is True and daemon.writes()[-1]["target_id"] == made, noted

    again = create(daemon, properties={"Name": "Today"}, idempotency_key="k-noted")

    assert again["ok"] is True and again["created"] is False, again
    assert (again["id"], again["write_id"]) == (made, lost["write_id"]), again


def test_the_look_for_the_page_of_a_lost_post_does_not_read_the_whole_journal(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A journal is kept for long, and the look holds up every other write."""
    assert create(daemon, properties={"Name": "Theirs"})["ok"] is True
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    said: list[str] = []
    daemon.conn.set_trace_callback(said.append)
    try:
        answer = create(daemon, properties={"Name": "Ours"}, idempotency_key="k-long")
    finally:
        daemon.conn.set_trace_callback(None)

    assert answer["ok"] is True and answer["created"] is True, answer
    asked = [sql for sql in said if re.search(r"^SELECT target_id FROM .*writes", sql)]
    assert asked, said
    plans = [str(step["detail"]) for sql in asked
             for step in daemon.conn.execute(f"EXPLAIN QUERY PLAN {sql}")]
    assert not [step for step in plans if step.startswith("SCAN writes")], plans


def test_a_daemon_that_died_after_the_post_is_followed_by_the_look(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first = create(daemon, properties={"Name": "Crash"}, idempotency_key="k6")
    # As if the process died between the POST and anything after it.
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET state = 'pending', target_id = NULL, finished_at = NULL, "
            "after_json = NULL, version_after = NULL"
        )
        daemon.conn.execute("DELETE FROM pages WHERE id = ?", (first["id"],))
    daemon.mark = len(fake.requests)

    again = create(daemon, properties={"Name": "Crash"}, idempotency_key="k6")

    assert again["ok"] is True and again["created"] is False, again
    assert again["id"] == first["id"] and len(fake.posts()) == 1
    assert stored(daemon, first["id"]) is not None
    (w,) = daemon.writes()
    assert w["state"] == "done" and w["target_id"] == first["id"]


def test_a_daemon_that_died_after_learning_the_id_takes_that_page(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first = create(daemon, properties={"Name": "Known"}, idempotency_key="k7")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = 'pending', finished_at = NULL")
    daemon.mark = len(fake.requests)

    again = create(daemon, properties={"Name": "Known"}, idempotency_key="k7")

    assert again["ok"] is True and again["created"] is False, again
    assert again["id"] == first["id"] and len(fake.posts()) == 1
    # The id is known: no look through the collection.
    assert not [p for m, p in daemon.since_mark() if p.endswith("/query")]
    assert daemon.writes()[0]["state"] == "done"


@pytest.mark.parametrize("after", [
    {"held": {"not_as_asked": [], "body_told": True}}, {},
], ids=["held", "a row kept before"])
def test_a_pass_that_read_the_page_known_by_its_id_since_is_not_written_over(
    daemon: Daemon, fake: FakeNotion, after: dict
) -> None:
    """A row of a wiki is read, then the database its parent names. An edit and a pass
    between the two are later than the page as read, whether or not the row of the write
    keeps how the page was held to what was asked."""
    asked = {"Name": "Known", "Amount": 1}
    first = create(daemon, properties=asked, idempotency_key="k-wiki")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = 'pending', finished_at = NULL, "
                            "after_json = ?", (json.dumps(after),))
    fake.make_wiki(DS_MAIN)
    passed = edited_and_passed_before(daemon, "^/v1/databases/", first["id"])

    again = create(daemon, properties=asked, idempotency_key="k-wiki")

    assert again["ok"] is True and again["created"] is False, again
    left_as_passed(daemon, first["id"], passed)


def test_more_than_one_candidate_is_ambiguous_and_nothing_is_made(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first = create(daemon, properties={"Name": "Twin"}, idempotency_key="k8")
    # A twin the integration's bot made, not through Trove: no row of the journal
    # names it.
    other = {"id": "00000000-0000-4000-8000-000000000078"}
    fake.put_page(DS_MAIN, {
        **other, "last_edited_time": db.utc_now(),
        "created_by": {"object": "user", "id": BOT_ID},
        "properties": {"Name": {"id": "enam", "type": "title", "title": [{
            "type": "text", "text": {"content": "Twin", "link": None}, "plain_text": "Twin",
            "annotations": {}, "href": None}]}},
    })
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET state = 'pending', target_id = NULL WHERE id = ?",
            (first["write_id"],),
        )

    answer = create(daemon, properties={"Name": "Twin"}, idempotency_key="k8")

    assert answer["ok"] is False and answer["code"] == "ambiguous_retry", answer
    assert first["id"] in answer["error"] and other["id"] in answer["error"]
    assert len(fake.posts()) == 1
    w = daemon.writes()[0]
    assert w["state"] == "unknown" and w["reason"] == "ambiguous_retry"
    assert w["idempotency_key"] == "k8"


def test_a_retry_soon_after_a_lost_post_waits_for_the_listing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A page just made may not be listed yet: a retry within 60 s of the
    lost POST that finds nothing posts nothing and says when to come back; the
    wait counts from the lost POST, not from the last retry."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    first = create(daemon, properties={"Name": "Soon"}, idempotency_key="k-soon")
    assert first["code"] == "outcome_unknown", first
    lost_at = daemon.writes()[0]["finished_at"]

    soon = create(daemon, properties={"Name": "Soon"}, idempotency_key="k-soon")

    assert soon["ok"] is False and soon["code"] == "outcome_unknown", soon
    assert soon["write_id"] == first["write_id"]
    assert "retry not before" in soon["error"], soon
    assert len(fake.posts()) == 1
    (w,) = daemon.writes()
    assert w["state"] == "unknown" and w["finished_at"] == lost_at

    # 59 s after the lost POST: still too soon, one second left.
    age(daemon, w["id"], 59)
    edge = create(daemon, properties={"Name": "Soon"}, idempotency_key="k-soon")
    assert edge["code"] == "outcome_unknown" and "retry not before 1 s" in edge["error"], edge
    assert len(fake.posts()) == 1

    # Past 60 s: the look finds nothing, and the page is made.
    age(daemon, w["id"], 2)
    late = create(daemon, properties={"Name": "Soon"}, idempotency_key="k-soon")
    assert late["ok"] is True and late["created"] is True, late
    assert len(fake.posts()) == 2 and len(created_ids(fake)) == 1


def test_a_retry_finds_a_page_whose_relation_comes_cut(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A relation of 25 or more comes cut in a query: the look reads it whole
    before it compares, or the page it made would be made again."""
    fake.cut_long_lists()
    many = [page_id(100 + i) for i in range(30)]
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=3)

    answer = create(daemon, properties={"Name": "Crowd", "Owner": many},
                    idempotency_key="k-cut")
    assert answer["code"] == "outcome_unknown", answer
    (new,) = created_ids(fake)
    age(daemon, answer["write_id"], 61)

    again = create(daemon, properties={"Name": "Crowd", "Owner": many},
                   idempotency_key="k-cut")

    assert again["ok"] is True and again["created"] is False, again
    assert again["id"] == new
    assert len(fake.posts()) == 1 and created_ids(fake) == [new]
    assert sorted(again["diff"]["Owner"][1]) == sorted(many)


def _left_for_a_look(daemon: Daemon, fake: FakeNotion, asked: dict, key: str) -> str:
    """The page of a keyed create that landed, its answer and the look after it lost, once
    a retry may look; Trove does not hold it yet."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=3)
    lost = create(daemon, properties=asked, idempotency_key=key)
    assert lost["code"] == "outcome_unknown", lost
    (new,) = created_ids(fake)
    age(daemon, lost["write_id"], 61)
    assert stored(daemon, new) is None
    return new


def test_a_pass_that_read_the_page_while_the_look_read_its_list_is_not_written_over(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The look lists the page, then reads its long relation. Between the two a person
    edits the page and a pass of the sync writes it as edited: what the look lists is
    older than that row, though its last request is answered later, and stays out."""
    fake.cut_long_lists()
    asked = {"Name": "Crowd", "Amount": 1, "Owner": [page_id(100 + i) for i in range(30)]}
    new = _left_for_a_look(daemon, fake, asked, "k-between")
    passed = edited_and_passed_before(daemon, f"^/v1/pages/{new}/properties/eown", new)

    again = create(daemon, properties=asked, idempotency_key="k-between")

    assert again["ok"] is True and again["created"] is False and again["id"] == new, again
    left_as_passed(daemon, new, passed)


def test_a_pass_that_read_the_page_while_the_look_listed_the_rest_is_not_written_over(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The page is in the first answer of a listing of two. Before the second a person
    edits it and a pass of the sync writes it as edited: the page the look found is as
    old as the answer that listed it, not as the last of the listing, and stays out."""
    asked = {"Name": "First", "Amount": 1}
    new = _left_for_a_look(daemon, fake, asked, "k-paged")
    made = datetime.fromisoformat(fake.page(new)["created_time"])
    for n in range(110):
        fake.put_page(DS_MAIN, {**main_page(5000 + n, edited=db.utc_now()),
                                "created_time": db.stamp(made + timedelta(seconds=1))})
    passed = edited_and_passed_before(
        daemon, f"^/v1/data_sources/{DS_MAIN}/query$", new, after=1)

    again = create(daemon, properties=asked, idempotency_key="k-paged")

    assert again["ok"] is True and again["created"] is False and again["id"] == new, again
    left_as_passed(daemon, new, passed)


def test_a_page_another_write_made_is_no_candidate(daemon: Daemon, fake: FakeNotion) -> None:
    """The look takes no page the journal holds as another write's target: that
    page is someone else's, and taking it would let a revert trash it."""
    a = create(daemon, "keeper", properties={"Name": "Same"}, idempotency_key="ka")
    fake.fail("^/v1/pages$", 503, times=1, method="POST")

    b = create(daemon, "keeper", properties={"Name": "Same"}, idempotency_key="kb")

    assert b["ok"] is False and b["code"] == "outcome_unknown", b
    assert a["id"] not in b["error"]
    _wa, wb = daemon.writes()
    assert wb["state"] == "unknown" and wb["target_id"] is None

    reverted = daemon.call(op="revert", profile="keeper", write_id=b["write_id"])
    assert reverted["ok"] is False, reverted
    assert fake.patches() == [] and fake.page(a["id"])["in_trash"] is False

    # Its retry, in time, makes a page of its own.
    age(daemon, wb["id"], 61)
    again = create(daemon, "keeper", properties={"Name": "Same"}, idempotency_key="kb")
    assert again["ok"] is True and again["created"] is True, again
    assert again["id"] != a["id"] and len(fake.posts()) == 3


def test_a_page_another_write_only_updated_is_still_a_candidate(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Only a page made through Trove is someone else's for sure: a fresh page the
    bot made that Trove later updated may be the one the lost POST made."""
    fresh = "00000000-0000-4000-8000-000000000079"
    fake.put_page(DS_MAIN, {
        "id": fresh, "last_edited_time": db.utc_now(),
        "created_by": {"object": "user", "id": BOT_ID},
        "properties": {"Name": {"id": "enam", "type": "title", "title": []}},
    })
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, NOW)
    updated = daemon.call(profile="editor", page_id=fresh,
                          expected_version=daemon.version(fresh),
                          properties={"Name": "Updated"})
    assert updated["ok"] is True, updated
    fake.fail("^/v1/pages$", 503, times=1, method="POST")

    answer = create(daemon, properties={"Name": "Updated"}, idempotency_key="k-upd")

    assert answer["ok"] is True and answer["id"] == fresh, answer
    assert answer["created"] is True and len(fake.posts()) == 1


def test_a_page_made_before_the_window_is_no_candidate(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A page of the bot made long before the row is another write's."""
    fake.put_page(DS_MAIN, {
        "id": "00000000-0000-4000-8000-000000000077",
        "created_by": {"object": "user", "id": BOT_ID},
        "created_time": "2026-01-01T00:00:00.000Z",
        "last_edited_time": "2026-01-01T00:00:00.000Z",
        "properties": {"Name": {"id": "enam", "type": "title", "title": [{
            "type": "text", "text": {"content": "Old", "link": None}, "plain_text": "Old",
            "annotations": {}, "href": None}]}},
    })
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)

    answer = create(daemon, properties={"Name": "Old"}, idempotency_key="k9")

    assert answer["ok"] is True and answer["id"] in created_ids(fake), answer


def test_a_lost_answer_without_a_key_is_looked_for_too(daemon: Daemon, fake: FakeNotion) -> None:
    fake.fail("^/v1/pages$", 502, times=1, method="POST", applied=True)
    answer = create(daemon, properties={"Name": "Keyless"})
    assert answer["ok"] is True and answer["created"] is True, answer
    assert len(fake.posts()) == 1


def test_a_lost_answer_without_a_key_and_no_page_found_says_a_retry_makes_a_second(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Without a key a retry is a new call with nothing to look for: it posts again."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST")

    answer = create(daemon, properties={"Name": "Keyless"})

    assert answer["ok"] is False and answer["code"] == "outcome_unknown", answer
    assert "a retry without idempotency_key makes a second page; look under the parent " \
        "and in `list_writes` first" in answer["error"], answer
    assert "a retry with the same idempotency_key" not in answer["error"], answer


def test_a_lost_answer_with_a_key_does_not_warn_of_a_second_page(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/pages$", 503, times=1, method="POST")

    answer = create(daemon, properties={"Name": "Keyed"}, idempotency_key="k-warn")

    assert answer["code"] == "outcome_unknown", answer
    assert "makes a second page" not in answer["error"], answer


# -- 3. body: the markdown subset -----------------------------------------


def test_a_body_of_paragraphs_goes_in_the_same_post(daemon: Daemon, fake: FakeNotion) -> None:
    long = "x" * 4500
    answer = create(daemon, properties={"Name": "With body"},
                    body=f"First line\nsame paragraph.\n\n\n{long}\n")

    assert answer["ok"] is True, answer
    (body,) = fake.posts()
    first, second = body["children"]
    assert first == {"object": "block", "type": "paragraph", "paragraph": {"rich_text": [
        {"type": "text", "text": {"content": "First line\nsame paragraph."}}]}}
    assert [len(t["text"]["content"]) for t in second["paragraph"]["rich_text"]] == [
        2000, 2000, 500]
    after = json.loads(daemon.writes()[0]["after_json"])
    assert after["body"] == len(f"First line\nsame paragraph.\n\n\n{long}\n")


def test_the_markdown_subset_goes_in_the_same_post_and_reads_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The body is the converter read_body uses: what read_body gives of the
    page made is the markdown sent, the subset whole."""
    markdown = (
        "# Heading\n\nSome **bold**, *slanted*, ~~gone~~, `code` and "
        "[a link](https://example.com/)\n\n- item\n\n  - [x] done\n\n1. first\n\n"
        "> quote\n\n```python\nx = 1\n```\n\n---\n\n<empty-block/>\n"
    )
    answer = create(daemon, properties={"Name": "Rich"}, body=markdown)

    assert answer["ok"] is True, answer
    (post,) = fake.posts()
    assert [b["type"] for b in post["children"]] == [
        "heading_1", "paragraph", "bulleted_list_item", "numbered_list_item", "quote", "code",
        "divider", "paragraph"]
    assert post["children"][2]["bulleted_list_item"]["children"][0]["type"] == "to_do"
    read = daemon.call(op="read_body", page_id=answer["page"]["id"])
    assert (read["markdown"], read["lossless"]) == (markdown, True)


@pytest.mark.parametrize(("markdown", "says"), [
    ("Text\n\n##### Deep", "level 5"),
    ("An ![image](a.png)", "image"),
    ("Some <b>html</b>", "inline HTML"),
    ("- a\n\n  - b\n\n    - c\n\n      - d", "nested deeper than 2"),
    ("\n\n".join(f"p{n}" for n in range(101)), "101 blocks side by side"),
])
def test_what_the_subset_or_one_request_cannot_carry_is_refused(
    daemon: Daemon, fake: FakeNotion, markdown: str, says: str
) -> None:
    answer = create(daemon, properties={"Name": "No"}, body=markdown)
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert says in answer["error"]
    assert fake.posts() == []


def test_plain_signs_and_escaped_markup_are_text(daemon: Daemon, fake: FakeNotion) -> None:
    markdown = ("5 * 3 = 15, snake_case_name, a - b, 100%\n"
                "\\*not slanted\\*, \\# not a heading, \\`tick\\`, a\\\\b")
    answer = create(daemon, properties={"Name": "Signs"}, body=markdown)
    assert answer["ok"] is True, answer
    ((block,),) = [b["children"] for b in fake.posts()]
    assert block["paragraph"]["rich_text"][0]["text"]["content"] == (
        "5 * 3 = 15, snake_case_name, a - b, 100%\n"
        "*not slanted*, # not a heading, `tick`, a\\b"
    )


def test_an_escaped_block_sign_starts_a_paragraph(daemon: Daemon, fake: FakeNotion) -> None:
    answer = create(daemon, properties={"Name": "Esc"}, body="\\# one\n\n\\- two")
    assert answer["ok"] is True, answer
    texts = [b["paragraph"]["rich_text"][0]["text"]["content"]
             for b in fake.posts()[0]["children"]]
    assert texts == ["# one", "- two"]


def test_more_than_100_paragraphs_is_refused(daemon: Daemon, fake: FakeNotion) -> None:
    answer = create(daemon, properties={"Name": "No"},
                    body="\n\n".join(f"p{i}" for i in range(101)))
    assert answer["code"] == "invalid_value" and "100" in answer["error"], answer
    ok = create(daemon, properties={"Name": "Yes"},
                body="\n\n".join(f"p{i}" for i in range(100)))
    assert ok["ok"] is True, ok


def test_a_body_read_body_could_not_read_back_is_refused_before_the_post(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One request carries it, but read_body would take the page, its top level
    # and one request per item with children: 1 + 1 + 99 past a call's 100.
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 100)
    def items(n: int) -> str:
        return "\n\n".join(f"- i{k}\n\n  - c{k}" for k in range(n))

    answer = create(daemon, properties={"Name": "No"}, body=items(99))
    assert answer["code"] == "body_too_large", answer
    assert "101 requests" in answer["error"] and "read_body" in answer["error"]
    assert fake.posts() == []
    ok = create(daemon, properties={"Name": "Yes"}, body=items(98))
    assert ok["ok"] is True, ok
    assert daemon.call(op="read_body", page_id=ok["page"]["id"])["ok"] is True


def test_a_request_past_500_kb_is_refused(daemon: Daemon, fake: FakeNotion) -> None:
    answer = create(daemon, properties={"Name": "No"},
                    body="\n\n".join("y" * 6000 for _ in range(90)))
    assert answer["code"] == "invalid_value" and "500" in answer["error"], answer
    assert fake.posts() == []


def test_a_paragraph_past_100_text_objects_is_refused(daemon: Daemon, fake: FakeNotion) -> None:
    answer = create(daemon, properties={"Name": "No"}, body="z" * 200_001)
    assert answer["code"] == "invalid_value", answer
    assert fake.posts() == []


# -- 3b. what the look finds, held to what was asked ------------------------------------

OTHERS = "00000000-0000-4000-8000-000000000076"


def put_others(fake: FakeNotion, name: str, *, at: datetime | None = None) -> None:
    """A page the token's bot made, as another install sharing it would: in the
    window of the look, with no row of this journal."""
    when = db.stamp(at or datetime.now(UTC))
    fake.put_page(DS_MAIN, {
        "id": OTHERS, "created_time": when, "last_edited_time": when,
        "created_by": {"object": "user", "id": BOT_ID},
        "properties": {"Name": {"id": "enam", "type": "title", "title": text(name)}},
    })


@pytest.mark.parametrize("key", [None, "k-not-as"], ids=["without a key", "with a key"])
def test_a_lost_post_takes_a_page_of_the_bot_saying_what_is_not_as_asked(
    daemon: Daemon, fake: FakeNotion, key: str | None
) -> None:
    """The POST did not land, and the one page the look finds holds another name:
    nothing proves it is not the one made (a person may have edited it), so it is
    taken, the answer names what differs, and a revert does not trash it."""
    put_others(fake, "Someone else's")
    fake.fail("^/v1/pages$", 503, times=1, method="POST")

    answer = create(daemon, "keeper", properties={"Name": "Mine"}, idempotency_key=key)

    assert answer["ok"] is True and answer["id"] == OTHERS, answer
    assert answer["not_as_asked"] == ["Name"]
    assert len(fake.posts()) == 1
    (w,) = daemon.writes()
    after = json.loads(w["after_json"])
    assert after["not_as_asked"] == ["Name"] and after["body_version"] == "unknown"
    if key is not None:
        again = create(daemon, "keeper", properties={"Name": "Mine"}, idempotency_key=key)
        assert again["id"] == OTHERS and again["not_as_asked"] == ["Name"], again
    reverted = daemon.call(op="revert", profile="keeper", write_id=answer["write_id"])
    assert reverted["ok"] is False and reverted["code"] == "version_conflict", reverted
    assert "trash_page" in reverted["error"]
    assert fake.page(OTHERS)["in_trash"] is False


def test_a_page_of_the_bot_made_after_the_answer_was_lost_and_not_as_asked_is_ambiguous(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The page was made more than the look back after the POST lost its answer:
    not the one it made. Nothing is taken, nothing is made."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    first = create(daemon, properties={"Name": "Mine"}, idempotency_key="k-late")
    assert first["code"] == "outcome_unknown", first
    age(daemon, first["write_id"], 600)
    put_others(fake, "Someone else's")

    again = create(daemon, properties={"Name": "Mine"}, idempotency_key="k-late")

    assert again["ok"] is False and again["code"] == "ambiguous_retry", again
    assert "new idempotency_key" in again["error"]
    assert len(fake.posts()) == 1 and created_ids(fake) == []
    assert fake.page(OTHERS)["in_trash"] is False


def test_a_page_as_asked_made_after_the_answer_was_lost_is_taken(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Late but as asked: nothing tells it apart from the one made, as before."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    first = create(daemon, properties={"Name": "Mine"}, idempotency_key="k-late-same")
    age(daemon, first["write_id"], 600)
    put_others(fake, "Mine")

    again = create(daemon, properties={"Name": "Mine"}, idempotency_key="k-late-same")

    assert again["ok"] is True and again["id"] == OTHERS, again
    assert "not_as_asked" not in again


def test_a_retry_that_found_nothing_keeps_when_the_answer_was_lost(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A retry left without an outcome does not move the time the answer was lost:
    a page made long after that is still told apart from the one made."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    first = create(daemon, properties={"Name": "Mine"}, idempotency_key="k-kept")
    age(daemon, first["write_id"], 600)
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=3)
    unread = create(daemon, properties={"Name": "Mine"}, idempotency_key="k-kept")
    assert unread["code"] == "outcome_unknown", unread
    put_others(fake, "Someone else's")

    again = create(daemon, properties={"Name": "Mine"}, idempotency_key="k-kept")

    assert again["ok"] is False and again["code"] == "ambiguous_retry", again
    assert len(fake.posts()) == 1


def test_a_page_found_as_asked_carries_no_not_as_asked_and_reverts_to_the_trash(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)

    answer = create(daemon, "keeper", properties={"Name": "Mine"}, body="Hello",
                    idempotency_key="k-as")

    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    reverted = daemon.call(op="revert", profile="keeper", write_id=answer["write_id"])
    assert reverted["ok"] is True, reverted
    assert fake.page(answer["id"])["in_trash"] is True


def test_a_page_found_without_the_body_asked_names_the_body(
    daemon: Daemon, fake: FakeNotion
) -> None:
    put_others(fake, "Mine")
    fake.fail("^/v1/pages$", 503, times=1, method="POST")

    answer = create(daemon, properties={"Name": "Mine"}, body="Hello", idempotency_key="k-b")

    assert answer["ok"] is True and answer["id"] == OTHERS, answer
    assert answer["not_as_asked"] == ["body"]


def test_a_body_that_could_not_be_read_is_not_named_and_leaves_its_version_unknown(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail("^/v1/blocks/[^/]+/children", 500, times=50, method="GET")

    answer = create(daemon, properties={"Name": "Mine"}, body="Hello", idempotency_key="k-u")

    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    (w,) = daemon.writes()
    assert json.loads(w["after_json"])["body_version"] == "unknown"


def test_another_request_with_the_key_holds_the_page_to_the_earlier_body(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The key's earlier request is what the page is held to: its body too."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    first = create(daemon, properties={"Name": "Draft one"}, body="Earlier",
                   idempotency_key="k-other")
    assert first["code"] == "outcome_unknown", first
    put_others(fake, "Draft one")
    age(daemon, first["write_id"], 61)

    again = create(daemon, properties={"Name": "Draft two"}, idempotency_key="k-other")

    assert again["ok"] is True and again["id"] == OTHERS, again
    assert again["input_differed"] is True and again["not_as_asked"] == ["body"]


@pytest.mark.parametrize("held", [True, False], ids=["held", "a row kept before"])
def test_a_page_found_not_as_asked_and_broken_after_is_held_so_on_the_retry(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """The row learnt the page's id, then a bug ended the call before the row was done:
    the retry takes that page as the look found it, not as one made as asked, and a
    revert does not trash what may be another's. A row kept before rows kept how the
    page was held tells no body; its fields are held to what was asked anew."""
    put_others(fake, "Someone else's")
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    real = daemon.service._page_writes.learn
    calls = {"n": 0}

    def learn_once_broken(*args: object, **kwargs: object) -> dict:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("a bug of the daemon")
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(daemon.service._page_writes, "learn", learn_once_broken)
    call = {"op": "create_page", "profile": "keeper", "caller": "t", "parent": MAIN_PARENT,
            "properties": {"Name": "Mine"}, "idempotency_key": "k-held"}
    may_have_landed(daemon.service.handle(call, os.getuid()))
    (row,) = daemon.writes()
    assert (row["state"], row["target_id"]) == ("failed", OTHERS)
    if not held:
        with daemon.conn:
            daemon.conn.execute("UPDATE writes SET after_json = json_remove(after_json, "
                                "'$.held') WHERE id = ?", (row["id"],))

    again = create(daemon, "keeper", properties={"Name": "Mine"}, idempotency_key="k-held")

    assert again["ok"] is True and again["id"] == OTHERS, again
    assert again["not_as_asked"] == ["Name"], again
    (row,) = daemon.writes()
    assert json.loads(row["after_json"])["body_version"] == "unknown"
    reverted = daemon.call(op="revert", profile="keeper", write_id=again["write_id"])
    assert reverted["ok"] is False and reverted["code"] == "version_conflict", reverted
    assert fake.page(OTHERS)["in_trash"] is False
    assert len(fake.posts()) == 1


def test_a_page_as_asked_that_a_row_kept_before_learnt_tells_no_body(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The row does not say how the page was held to what was asked: its body may be another's
    though its fields are as asked, and the revert does not trash it."""
    asked = {"Name": "Known", "Amount": 1}
    first = create(daemon, "keeper", properties=asked, body="One.", idempotency_key="k-before")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = 'pending', finished_at = NULL, "
                            "after_json = json_remove(after_json, '$.held')")

    again = create(daemon, "keeper", properties=asked, body="One.", idempotency_key="k-before")

    assert again["ok"] is True and again["id"] == first["id"], again
    assert "not_as_asked" not in again, again
    (row,) = daemon.writes()
    assert json.loads(row["after_json"])["body_version"] == "unknown"
    reverted = daemon.revert(again["write_id"], profile="keeper")
    assert reverted["code"] == "version_conflict", reverted
    assert fake.page(first["id"])["in_trash"] is False


@pytest.mark.parametrize("broken", [False, True], ids=["one call", "broken, then a retry"])
def test_a_body_unread_by_the_look_but_read_after_leaves_its_version_unknown(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, broken: bool
) -> None:
    """The look could not hold the body to what was asked: a body that reads after it
    is no sign the page is the one made, and its revert does not trash it; nor on a
    retry that takes the page by its id after a bug ended the call."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    real = body_read.tree
    calls = {"n": 0}

    def tree_once_broken(*args: object, **kwargs: object) -> list:
        calls["n"] += 1
        if calls["n"] == 1:
            raise body_read.OutOfGets("body_too_large", "spent")
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(body_read, "tree", tree_once_broken)
    if broken:
        real_learn = daemon.service._page_writes.learn
        learnt = {"n": 0}

        def learn_once_broken(*args: object, **kwargs: object) -> dict:
            learnt["n"] += 1
            if learnt["n"] == 1:
                raise RuntimeError("a bug of the daemon")
            return real_learn(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(daemon.service._page_writes, "learn", learn_once_broken)
        call = {"op": "create_page", "profile": "keeper", "caller": "t",
                "parent": MAIN_PARENT, "properties": {"Name": "Mine"}, "body": "Hello",
                "idempotency_key": "k-unread"}
        may_have_landed(daemon.service.handle(call, os.getuid()))

    answer = create(daemon, "keeper", properties={"Name": "Mine"}, body="Hello",
                    idempotency_key="k-unread")

    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    (w,) = daemon.writes()
    assert json.loads(w["after_json"])["body_version"] == "unknown"
    reverted = daemon.call(op="revert", profile="keeper", write_id=answer["write_id"])
    assert reverted["ok"] is False and reverted["code"] == "version_conflict", reverted
    assert fake.page(answer["id"])["in_trash"] is False


def test_another_request_with_the_key_of_a_row_without_its_body_leaves_it_unknown(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A row kept before rows kept the body asked: the page found is not held to a
    body, nor taken for one as asked, and its revert does not trash it."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    first = create(daemon, "keeper", properties={"Name": "Draft one"}, body="Earlier",
                   idempotency_key="k-old")
    assert first["code"] == "outcome_unknown", first
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET after_json = json_remove(after_json, '$.body_plain') "
            "WHERE id = ?", (first["write_id"],))
    put_others(fake, "Draft one")
    age(daemon, first["write_id"], 61)

    again = create(daemon, "keeper", properties={"Name": "Draft two"},
                   idempotency_key="k-old")

    assert again["ok"] is True and again["id"] == OTHERS, again
    assert "not_as_asked" not in again, again
    (w,) = daemon.writes()
    assert json.loads(w["after_json"])["body_version"] == "unknown"
    reverted = daemon.call(op="revert", profile="keeper", write_id=again["write_id"])
    assert reverted["ok"] is False and reverted["code"] == "version_conflict", reverted
    assert fake.page(OTHERS)["in_trash"] is False


def test_a_body_not_known_stays_so_for_the_first_request_after_a_daemon_that_broke(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page was found by another request with the key, which held it to no body: the first
    request, made again, is not to take that for a body as asked."""
    first = {"op": "create_page", "profile": "keeper", "caller": "t", "parent": MAIN_PARENT,
             "properties": {"Name": "Draft one"}, "body": "Earlier", "idempotency_key": "k-old"}
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    lost = daemon.service.handle(first, os.getuid())
    assert lost["code"] == "outcome_unknown", lost
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET after_json = json_remove(after_json, '$.body_plain') "
            "WHERE id = ?", (lost["write_id"],))
    put_others(fake, "Draft one")
    fake.put_children(OTHERS, [block("paragraph", "Earlier")])
    age(daemon, lost["write_id"], 61)

    def broken(*_args: object, **_kwargs: object) -> dict:
        raise RuntimeError("a bug of the daemon")

    with monkeypatch.context() as patched:
        patched.setattr(daemon.service._page_writes, "learn", broken)
        may_have_landed(daemon.service.handle(
            {**first, "properties": {"Name": "Draft two"}, "body": ""}, os.getuid()))

    again = daemon.service.handle(first, os.getuid())

    assert again["ok"] is True and again["id"] == OTHERS, again
    (w,) = daemon.writes()
    assert json.loads(w["after_json"])["body_version"] == "unknown"
    reverted = daemon.call(op="revert", profile="keeper", write_id=again["write_id"])
    assert reverted["ok"] is False and reverted["code"] == "version_conflict", reverted
    assert fake.page(OTHERS)["in_trash"] is False


# -- 4. revert: to the trash ---------------------------------------------------------


def test_revert_of_a_create_moves_the_page_to_the_trash(daemon: Daemon, fake: FakeNotion) -> None:
    made = create(daemon, "keeper", properties={"Name": "Short-lived"})

    answer = daemon.call(op="revert", profile="keeper", write_id=made["write_id"])

    assert answer["ok"] is True, answer
    assert fake.patches() == [(f"/v1/pages/{made['id']}", {"in_trash": True})]
    assert stored(daemon, made["id"])["gone_at"] is not None  # type: ignore[index]
    rows = daemon.writes()
    assert [(r["op"], r["state"]) for r in rows] == [("create_page", "done"), ("revert", "done")]
    assert rows[0]["reverted_by"] == rows[1]["id"]
    # The revert of that revert brings the page back.
    back = daemon.call(op="revert", profile="keeper", write_id=answer["write_id"])
    assert back["ok"] is True and fake.page(made["id"])["in_trash"] is False, back


def test_revert_of_a_create_not_yet_in_trove_says_to_wait_for_a_pass(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The write-through of a made page failed (db_fresh: false): the revert has no
    row to go by until a pass of the sync brings the page in."""
    made = create(daemon, "keeper", properties={"Name": "Unsynced"})
    with daemon.conn:
        daemon.conn.execute("DELETE FROM pages WHERE id = ?", (made["id"],))

    answer = daemon.call(op="revert", profile="keeper", write_id=made["write_id"])

    assert answer["ok"] is False and answer["code"] == "unknown_collection", answer
    assert "the page is not in Trove yet; retry after the next sync pass" in answer["error"]
    assert fake.patches() == []


def test_revert_of_a_create_needs_the_delete_level(daemon: Daemon, fake: FakeNotion) -> None:
    made = create(daemon, properties={"Name": "Stays"})
    answer = daemon.call(op="revert", profile="editor", write_id=made["write_id"])
    assert answer["code"] == "forbidden" and "delete" in answer["error"], answer
    assert fake.patches() == []


def test_the_same_key_after_a_revert_returns_the_page_in_the_trash(
    daemon: Daemon, fake: FakeNotion
) -> None:
    made = create(daemon, "keeper", properties={"Name": "Gone"}, idempotency_key="k10")
    daemon.call(op="revert", profile="keeper", write_id=made["write_id"])

    again = create(daemon, "keeper", properties={"Name": "Gone"}, idempotency_key="k10")

    assert again["ok"] is True and again["created"] is False, again
    assert again["id"] == made["id"] and again["page"]["archived"] is True
    assert len(fake.posts()) == 1


# -- the client: POST is never sent twice on its own ------------------------------


@pytest.mark.parametrize("status", [500, 503, 529])
def test_post_of_a_page_is_not_retried_on_5xx(fake: FakeNotion, status: int) -> None:
    fake.fail("^/v1/pages$", status, times=3, method="POST")
    client = NotionClient("synthetic-token-0000", version=NOTION_VERSION,
                          base_url=fake.base_url, sleep=lambda s: None, rps=1000)
    with pytest.raises(WriteUncertain):
        client.create_page({"parent": {"data_source_id": DS_OTHER}, "properties": {}})
    assert len(fake.posts()) == 1



# -- further cases --------------------------------------------------------------


def test_a_row_newer_than_the_answer_to_a_trash_is_not_marked_gone(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass that read the page after the trash's answer came — the page back in
    use — wrote a row the older answer must not mark gone."""
    real = write.mark_gone

    def read_again_first(conn, source, ids, at, *, fetched_at=None):
        while (now := db.utc_now()) <= fetched_at:  # the pass reads later than the answer
            pass
        conn.execute("UPDATE pages SET fetched_at = ? WHERE id = ?", (now, P1))
        return real(conn, source, ids, at, fetched_at=fetched_at)

    monkeypatch.setattr(write, "mark_gone", read_again_first)

    answer = daemon.call(op="trash_page", profile="cleaner", page_id=P1)

    assert answer["ok"] is True, answer
    assert stored(daemon, P1)["gone_at"] is None  # type: ignore[index]


def test_text_is_cut_by_the_strictest_count_of_a_character(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """2000 characters of a text object, counted in UTF-16 units — the strictest
    count: an emoji outside the basic plane is two of them, one code point."""
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Notes": "😀" * 1500})
    assert answer["ok"] is True, answer
    ((_path, body),) = fake.patches()
    chunks = [t["text"]["content"] for t in body["properties"]["enot"]["rich_text"]]
    assert [len(c.encode("utf-16-le")) // 2 for c in chunks] == [2000, 1000]
    assert "".join(chunks) == "😀" * 1500


def test_text_that_needs_more_than_100_objects_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Notes": "a" * 199_999 + "😀"})
    assert answer["code"] == "invalid_value" and "Notes" in answer["error"], answer
    assert fake.patches() == []


# -- template ------------------------------------------------------


def test_a_default_template_goes_in_the_post_and_the_answer_says_notion_fills_the_body(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = create(daemon, properties={"Name": "From the default"}, template="default")

    assert answer["ok"] is True and answer["created"] is True, answer
    (body,) = fake.posts()
    assert body["template"] == {"type": "default"}
    assert "children" not in body
    # Notion applies the template after it answers; the body is empty in the answer.
    assert answer["template"] == {"type": "default", "body": "filled by Notion after this answer"}


def _p2_a_template(fake: FakeNotion) -> None:
    """P2 stands for a template page of example_db, as list_templates lists it."""
    fake.put_templates(DS_MAIN, [{"id": P2, "name": "Template", "is_default": False}])


def test_a_template_by_id_is_sent_hyphenated(daemon: Daemon, fake: FakeNotion) -> None:
    _p2_a_template(fake)
    answer = create(daemon, properties={"Name": "From one"}, template=P2.replace("-", "").upper())

    assert answer["ok"] is True, answer
    (body,) = fake.posts()
    assert body["template"] == {"type": "template_id", "template_id": P2}
    assert answer["template"]["type"] == "template_id"
    assert answer["template"]["template_id"] == P2


def test_a_dry_run_shows_the_template_it_would_send(daemon: Daemon, fake: FakeNotion) -> None:
    answer = create(daemon, properties={"Name": "Draft"}, template="default", dry_run=True)

    assert list(answer) == ["ok", "dry_run", "write_id", "notion_request", "diff"]
    assert answer["notion_request"]["body"]["template"] == {"type": "default"}
    assert fake.posts() == []


def test_a_template_with_a_body_is_refused_before_notion(daemon: Daemon, fake: FakeNotion) -> None:
    """Notion refuses content with a template — the template provides it."""
    answer = create(daemon, properties={"Name": "Both"}, template="default", body="One.")

    assert answer["code"] == "invalid_value" and "body" in answer["error"], answer
    assert "takes no template" not in answer["error"]
    assert fake.posts() == []


def test_a_template_under_a_page_is_refused(daemon: Daemon, fake: FakeNotion) -> None:
    """A template is one of a data source's: a page under a page takes none."""
    daemon.profiles_path.write_text(PROFILES_3 + '\n[profiles.pager]\nwrite = ["*"]\n')
    answer = create(daemon, profile="pager", parent={"page_id": P1},
                    properties={"title": "Under"}, template="default")

    assert answer["code"] == "invalid_value" and "collection" in answer["error"], answer
    assert "takes no template" not in answer["error"]
    assert fake.posts() == []


@pytest.mark.parametrize("template", [5, "", "nope", {"type": "default"}, "1234"])
def test_a_template_is_default_or_a_page_id(
    daemon: Daemon, fake: FakeNotion, template: object
) -> None:
    answer = create(daemon, properties={"Name": "No"}, template=template)

    assert answer["code"] == "invalid_value" and '"default"' in answer["error"], answer
    assert fake.posts() == []


def test_a_template_the_collection_does_not_list_is_refused_before_the_post(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A template id that is not one of the collection's templates; nothing is made."""
    _p2_a_template(fake)
    answer = create(daemon, properties={"Name": "Lost"},
                    template="0000000000004000a000000000000099")

    assert answer["code"] == "invalid_value" and "list_templates" in answer["error"], answer
    assert fake.posts() == []
    (w,) = daemon.writes()
    assert w["state"] == "refused"


def test_the_same_key_with_another_template_is_a_mismatch(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _p2_a_template(fake)
    first = create(daemon, properties={"Name": "Keyed"}, template="default", idempotency_key="t1")
    assert first["ok"] is True, first

    again = create(daemon, properties={"Name": "Keyed"}, template=P2, idempotency_key="t1")

    assert again["code"] == "idempotency_mismatch", again
    assert len(fake.posts()) == 1


def test_a_request_without_a_template_hashes_as_before_templates(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A request without a template hashes to a fixed key, so a row journalled
    without one keeps it."""
    answer = create(daemon, properties={"Name": "Keyed"}, icon="🌱", body="One.",
                    idempotency_key="old")
    assert answer["ok"] is True, answer

    (w,) = daemon.writes()
    assert w["request_hash"] == (
        "f7945aa8e85b042edd03551ff2fb15cb5a73a604c5c294e24d81ad71e91ccd15")


def test_the_same_key_with_the_same_template_returns_the_same_page(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _p2_a_template(fake)
    first = create(daemon, properties={"Name": "Keyed"}, template=P2, idempotency_key="t2")
    again = create(daemon, properties={"Name": "Keyed"}, template=P2.replace("-", ""),
                   idempotency_key="t2")

    assert first["ok"] is True and first["created"] is True, first
    assert again["ok"] is True and again["created"] is False, again
    assert again["id"] == first["id"] and again["version"] == first["version"]
    assert len(fake.posts()) == 1


# -- a create the daemon broke in ------------------------------------------------
# A bug of the daemon in a create with a key once its POST was sent leaves its row
# as a lost answer does: a retry with the key, another request too, looks for the
# page before it makes one, instead of a mismatch that a client may take for "made".
# One before its POST was sent leaves its row `failed`, nothing made: the key with
# another request is a mismatch, the same request made again makes the page.


def _broken_create(daemon: Daemon, monkeypatch: pytest.MonkeyPatch, *, lands: bool) -> dict:
    """A create with a key that a bug of the daemon breaks, once its request was sent
    (`lands`) or before: then nothing was sent, and the answer says so."""
    real = daemon.client.create_page

    def broken(body: dict) -> dict:
        if lands:
            real(body)
        raise RuntimeError("a bug of the daemon")

    monkeypatch.setattr(daemon.client, "create_page", broken)
    call = {"op": "create_page", "profile": "editor", "caller": "t", "parent": MAIN_PARENT,
            "properties": {"Name": "Draft one"}, "idempotency_key": "k-bug"}
    answer: dict = {}
    if lands:
        may_have_landed(daemon.service.handle(call, os.getuid()))
    else:
        answer = daemon.service.handle(call, os.getuid())
    monkeypatch.setattr(daemon.client, "create_page", real)
    return answer


def test_a_key_a_create_broken_before_its_request_makes_the_page_when_called_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = _broken_create(daemon, monkeypatch, lands=False)
    assert answer["code"] == "internal_error" and "nothing was written" in answer["error"]
    (first,) = daemon.writes()
    assert (first["state"], first["reason"], first["idempotency_key"]) == (
        "failed", "RuntimeError", "k-bug")
    assert created_ids(fake) == []
    age(daemon, first["id"], 61)

    again = create(daemon, properties={"Name": "Draft one"}, idempotency_key="k-bug")

    assert again["ok"] is True and again["created"] is True, again
    (made,) = created_ids(fake)
    assert again["id"] == made and again["page"]["Name"] == "Draft one"


def test_a_key_a_broken_create_left_with_a_page_answers_that_page(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _broken_create(daemon, monkeypatch, lands=True)
    (made,) = created_ids(fake)
    (first,) = daemon.writes()
    age(daemon, first["id"], 61)

    again = create(daemon, properties={"Name": "Draft two"}, idempotency_key="k-bug")

    assert again["ok"] is True and again["created"] is False, again
    assert again["id"] == made and again["input_differed"] is True
    assert len(fake.posts()) == 1 and created_ids(fake) == [made]


# A row a bug ended before any request of it went says so (`write_journal.UNSENT`):
# the same request with its key makes the page at once, with no look and no wait,
# since no POST of it could have made one; once that POST goes, the row no longer
# says so, and a lost answer to it waits for the listing as any other does.


def _unsent(daemon: Daemon, write_id: int) -> bool:
    row = daemon.conn.execute("SELECT after_json FROM writes WHERE id = ?",
                              (write_id,)).fetchone()
    return bool(json.loads(row["after_json"] or "{}").get("unsent"))


def test_the_same_request_right_after_a_create_broken_before_its_post_makes_the_page(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = _broken_create(daemon, monkeypatch, lands=False)
    (first,) = daemon.writes()
    assert _unsent(daemon, first["id"])
    looks = len(fake.requests)

    again = create(daemon, properties={"Name": "Draft one"}, idempotency_key="k-bug")

    assert again["ok"] is True and again["created"] is True, again
    assert again["write_id"] == answer["write_id"]
    (made,) = created_ids(fake)
    assert again["id"] == made and len(fake.posts()) == 1
    assert fake.requests[looks][:2] == ("POST", "/v1/pages"), fake.requests[looks:]
    (row,) = daemon.writes()
    assert (row["state"], row["target_id"]) == ("done", made)
    assert not _unsent(daemon, row["id"])

    # The key is done now: the same request answers that page, no second one.
    third = create(daemon, properties={"Name": "Draft one"}, idempotency_key="k-bug")
    assert third["ok"] is True and third["created"] is False and third["id"] == made
    assert len(fake.posts()) == 1


def test_a_create_broken_twice_before_its_post_still_makes_the_page_at_once(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _broken_create(daemon, monkeypatch, lands=False)
    second = _broken_create(daemon, monkeypatch, lands=False)
    assert second["code"] == "internal_error" and "nothing was written" in second["error"]
    (row,) = daemon.writes()
    assert row["state"] == "failed" and _unsent(daemon, row["id"])

    again = create(daemon, properties={"Name": "Draft one"}, idempotency_key="k-bug")

    assert again["ok"] is True and again["created"] is True, again
    assert len(fake.posts()) == 1 and len(created_ids(fake)) == 1


def test_a_lost_answer_to_the_post_after_an_unsent_row_waits_for_the_listing(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _broken_create(daemon, monkeypatch, lands=False)
    fake.fail("^/v1/pages$", 503, times=1, method="POST")

    lost = create(daemon, properties={"Name": "Draft one"}, idempotency_key="k-bug")
    assert lost["code"] == "outcome_unknown", lost
    (row,) = daemon.writes()
    assert row["state"] == "unknown" and not _unsent(daemon, row["id"])

    soon = create(daemon, properties={"Name": "Draft one"}, idempotency_key="k-bug")

    assert soon["code"] == "outcome_unknown" and "retry not before" in soon["error"], soon
    assert len(fake.posts()) == 1


def test_an_unsent_row_opened_again_and_left_pending_waits_for_the_listing_from_then(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its POST loses the answer and the database refuses the end of the row: the listing
    is waited for from when the row was opened again, not from the failure long before."""
    asked: dict[str, Any] = {"properties": {"Name": "Draft one"}, "idempotency_key": "k-bug"}
    _broken_create(daemon, monkeypatch, lands=False)
    (row,) = daemon.writes()
    age(daemon, row["id"], 3600)
    fake.fail("^/v1/pages$", 503, times=1, method="POST")

    def refused(self: Journal, state: str, **fields: object) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as broken:
        broken.setattr(Journal, "close", refused)
        assert create(daemon, **asked)["ok"] is False
    (row,) = daemon.writes()
    assert row["state"] == "pending", row

    soon = create(daemon, **asked)

    assert soon["code"] == "outcome_unknown" and "retry not before" in soon["error"], soon
    assert len(fake.posts()) == 1


def test_the_same_request_right_after_a_create_broken_after_its_post_looks_for_its_page(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _broken_create(daemon, monkeypatch, lands=True)
    (row,) = daemon.writes()
    assert row["state"] == "unknown" and not _unsent(daemon, row["id"])

    (made,) = created_ids(fake)

    soon = create(daemon, properties={"Name": "Draft one"}, idempotency_key="k-bug")

    # The look of a lost answer, not a second POST: it finds the page the POST made.
    assert soon["ok"] is True and soon["created"] is False and soon["id"] == made, soon
    assert len(fake.posts()) == 1 and created_ids(fake) == [made]


def test_another_request_with_the_key_of_a_create_broken_before_its_post_is_a_mismatch(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _broken_create(daemon, monkeypatch, lands=False)

    other = create(daemon, properties={"Name": "Draft two"}, idempotency_key="k-bug")

    assert other["code"] == "idempotency_mismatch", other
    assert fake.posts() == [] and created_ids(fake) == []


def test_a_row_that_said_unsent_and_then_posted_is_never_posted_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row a bug ended before its POST, then a retry with the key whose POST
    landed and broke after it: the row no longer says no POST went, and the next
    retry takes the page it made rather than making a second one."""
    _broken_create(daemon, monkeypatch, lands=False)
    (row,) = daemon.writes()
    assert row["state"] == "failed" and _unsent(daemon, row["id"])
    real = daemon.service._page_writes.learn
    calls = {"n": 0}

    def learn_once_broken(*args: object, **kwargs: object) -> dict:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("a bug of the daemon")
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(daemon.service._page_writes, "learn", learn_once_broken)
    call = {"op": "create_page", "profile": "editor", "caller": "t", "parent": MAIN_PARENT,
            "properties": {"Name": "Draft one"}, "idempotency_key": "k-bug"}
    may_have_landed(daemon.service.handle(call, os.getuid()))
    (made,) = created_ids(fake)
    (after,) = daemon.writes()
    assert after["state"] == "failed" and not _unsent(daemon, row["id"]), dict(after)
    assert after["reason"] == f"{LANDED_THEN_FAILED}: RuntimeError", dict(after)

    again = create(daemon, properties={"Name": "Draft one"}, idempotency_key="k-bug")

    assert len(fake.posts()) == 1 and created_ids(fake) == [made]
    assert again["ok"] is True and again["id"] == made, again


def test_a_retry_of_a_lost_post_broken_before_its_own_post_still_looks_next_time(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row whose POST lost its answer, taken up by a retry that a bug ends before
    its own POST: a request of it went, so the row does not say none did, and the
    next retry looks for the page and waits for the listing rather than posting."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    lost = create(daemon, properties={"Name": "Draft one"}, idempotency_key="k-bug")
    assert lost["code"] == "outcome_unknown", lost
    (row,) = daemon.writes()
    age(daemon, row["id"], 61)

    broke = _broken_create(daemon, monkeypatch, lands=False)

    # Nor does the answer say that nothing was written: the lost POST may have been.
    assert broke["code"] == "outcome_unknown" and "nothing was" not in broke["error"], broke
    (row,) = daemon.writes()
    assert row["state"] == "unknown" and not _unsent(daemon, row["id"])
    third = create(daemon, properties={"Name": "Draft one"}, idempotency_key="k-bug")
    assert third["code"] == "outcome_unknown" and "retry not before" in third["error"], third
    assert len(fake.posts()) == 1


def test_another_request_after_a_lost_post_that_breaks_before_its_post_says_none_went(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key moved to another request opens a row of its own: broken before its
    POST, that row says none of its requests went, though the row it took did send."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    create(daemon, properties={"Name": "Draft two"}, idempotency_key="k-bug")
    (row,) = daemon.writes()
    age(daemon, row["id"], 61)

    broke = _broken_create(daemon, monkeypatch, lands=False)

    assert broke["code"] == "internal_error", broke
    own = daemon.conn.execute("SELECT * FROM writes WHERE idempotency_key = 'k-bug'"
                              ).fetchone()
    assert own["id"] != row["id"] and _unsent(daemon, own["id"])
    again = create(daemon, properties={"Name": "Draft one"}, idempotency_key="k-bug")
    assert again["ok"] is True and again["created"] is True, again
    assert len(fake.posts()) == 2 and len(created_ids(fake)) == 1


# -- what the look compares: text and emoji as Notion may keep them -----------------


def test_a_text_and_an_emoji_found_in_another_form_are_as_asked(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Composed or not, with blanks at the ends or not; an emoji with its variation
    selector or without: the same text, the same icon."""
    put_others(fake, "Caf\u00e9")
    fake.page(OTHERS)["icon"] = {"type": "emoji", "emoji": "\u2764"}
    fake.fail("^/v1/pages$", 503, times=1, method="POST")

    answer = create(daemon, properties={"Name": " Cafe\u0301 "}, icon="\u2764\ufe0f")

    assert answer["ok"] is True and answer["id"] == OTHERS, answer
    assert "not_as_asked" not in answer, answer


def test_the_icon_of_a_page_made_from_a_template_is_not_held_to_the_one_asked(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A template may set its own icon over the one asked."""
    put_others(fake, "Mine")
    fake.page(OTHERS)["icon"] = {"type": "emoji", "emoji": "\U0001f4cc"}
    fake.fail("^/v1/pages$", 503, times=1, method="POST")

    answer = create(daemon, properties={"Name": "Mine"}, icon="\U0001f4da",
                    template="default")

    assert answer["ok"] is True and answer["id"] == OTHERS, answer
    assert "not_as_asked" not in answer, answer


# -- a page or a user by anything but an id ----------------------------------------


@pytest.mark.parametrize("op", ["create_page", "update_page"])
def test_a_title_in_place_of_an_id_is_refused_before_it_is_sent(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    """A person goes by name too (`test_people_by_name`), a page by its id alone."""
    target = {"parent": MAIN_PARENT} if op == "create_page" else {
        "page_id": P1, "expected_version": daemon.version(P1)}

    answer = daemon.call(op=op, profile="editor", properties={"Owner": [T11, "Some title"]},
                         **target)

    assert (answer["ok"], answer["code"]) == (False, "invalid_value"), answer
    assert "Owner" in answer["error"] and "'Some title'" in answer["error"], answer
    # update_page has read the page by then, as before any refusal of a value.
    assert daemon.sent() == []
    assert op == "update_page" or daemon.requests() == []


_ID_VALUES = (("name", "pid", "kind"),
              [("Owner", "eown", "relation"), ("Who", "ewho", "people")])


def _spelled_write(daemon: Daemon, op: str, name: str, spelled: str, **extra: object) -> dict:
    """A write of `name` as the one id T11, in capitals and without dashes, in `spelled`."""
    target = {"parent": MAIN_PARENT} if op == "create_page" else {
        "page_id": P1, "expected_version": daemon.version(P1)}
    return daemon.call(op=op, profile="editor", **target, **extra,
                       properties={name: [spelled % T11.replace("-", "").upper()]})


@pytest.mark.parametrize("spelled", ["%s", "{%s}", "urn:uuid:%s"])
@pytest.mark.parametrize(*_ID_VALUES)
@pytest.mark.parametrize("op", ["create_page", "update_page"])
def test_a_relation_or_people_value_takes_an_id_in_any_spelling(
    daemon: Daemon, fake: FakeNotion, op: str, name: str, pid: str, kind: str, spelled: str
) -> None:
    dry = _spelled_write(daemon, op, name, spelled, dry_run=True)

    assert dry["ok"] is True, dry
    assert dry["notion_request"]["body"]["properties"][pid] == {kind: [{"id": T11}]}
    assert dry["diff"][name][1] == [T11]


@pytest.mark.parametrize("spelled", ["%s", "{%s}", "urn:uuid:%s"])
@pytest.mark.parametrize(*_ID_VALUES)
@pytest.mark.parametrize("op", ["create_page", "update_page"])
def test_an_id_in_any_spelling_is_found_as_asked_after_a_lost_answer(
    daemon: Daemon, fake: FakeNotion, op: str, name: str, pid: str, kind: str, spelled: str
) -> None:
    """The page read back spells the id one way: what was asked is compared as that."""
    fake.fail("/v1/pages", 502, 1, method="POST" if op == "create_page" else "PATCH",
              applied=True)

    answer = _spelled_write(daemon, op, name, spelled)

    assert answer["ok"] is True, answer
    assert "not_as_asked" not in answer, answer
    assert answer["diff"][name][1] == [T11]


# -- a write whose connection was refused --------------------------------------


def test_a_create_whose_connection_was_refused_was_not_sent_and_frees_its_key(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    with writes_meet(monkeypatch, "refused"):
        answer = create(daemon, properties={"Name": "One"}, idempotency_key="k-refused")

    assert answer["ok"] is False and answer["code"] == "notion_error", answer
    assert "not sent: " in answer["error"] and "landed" not in answer["error"], answer
    (row,) = daemon.writes()
    assert (row["id"], row["state"], row["idempotency_key"]) == \
        (answer["write_id"], "failed", None), row
    assert created_ids(fake) == []

    again = create(daemon, properties={"Name": "One"}, idempotency_key="k-refused")

    assert again["ok"] is True and again["created"] is True, again
    assert created_ids(fake) == [again["id"]]
    assert [(r["state"], r["idempotency_key"]) for r in daemon.writes()] == \
        [("failed", None), ("done", "k-refused")]


def test_an_update_whose_connection_was_refused_was_not_sent(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    with writes_meet(monkeypatch, "refused"):
        answer = daemon.call(profile="editor", page_id=P1, properties={"Amount": 7},
                             expected_version=daemon.version(P1))

    assert answer["code"] == "notion_error" and "not sent: " in answer["error"], answer
    assert daemon.writes()[-1]["state"] == "failed"
    assert daemon.sent() == []
