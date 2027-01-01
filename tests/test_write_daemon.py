"""Writes through the sync daemon.

The daemon takes one JSON line per connection on its write socket, decides by
the profile file, journals every call in `writes`, PATCHes the page and writes
the fresh row into the database at once. Notion is the fake on 127.0.0.1, the
database a fresh file per test, filled by the sync's own full pass. Every id,
name and value is invented: the collections are `example_db`,
`example_people` and `other_db`.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

import pytest
from daemon import (
    DS_MAIN,
    EDITED,
    MAIN,
    NOW,
    P1,
    P2,
    P3,
    P4,
    PROFILES,
    T11,
    T12,
    TOKEN,
    Daemon,
    _p,
    ask,
    main_page,
    may_have_landed,
    page_id,
    sending_breaks,
    sha,
    text,
)
from db_fixtures import upsert_one, write_toml
from fake_notion import FakeNotion
from test_write_two_turns import _until

from trove import db, sources, write_access
from trove.notion import Stopped
from trove.sync import db_lock, discover, passes, relations, write_socket
from trove.sync.write_socket import CALL_THREAD, WriteServer, no_file
from trove.write_access import Access
from trove.write_base import (
    Refused,
)
from trove.write_protocol import MAX_REQUEST, WRITE_VALUE_CHARS_MAX, json_line

# -- 1. a write by a profile that may ---------------------------------------


def test_update_patches_writes_through_and_journals(daemon: Daemon, fake: FakeNotion) -> None:
    version = daemon.version(P1)
    answer = daemon.call(
        profile="editor", page_id=P1, expected_version=version,
        properties={
            "Amount": 42,
            "Due": {"start": "2026-10-11T09:00:00+02:00", "end": "2026-10-11T10:00:00+02:00"},
            "Done": True,
            "Owner": [T12],
            "Status": "Beta",
        },
    )

    assert answer["ok"] is True, answer
    assert answer["db_fresh"] is True
    assert fake.patches() == [(f"/v1/pages/{P1}", {"properties": {
        "eamt": {"number": 42},
        "edue": {"date": {"start": "2026-10-11T09:00:00+02:00",
                          "end": "2026-10-11T10:00:00+02:00"}},
        "edon": {"checkbox": True},
        "eown": {"relation": [{"id": T12}]},
        "ests": {"select": {"name": "Beta"}},
    }})]
    # The row is fresh without a pass of the sync: no listing went out.
    assert not [p for m, p in daemon.since_mark() if p.endswith("/query")]
    props = daemon.props(P1)
    assert props["eamt"]["number"] == 42
    assert props["edon"]["checkbox"] is True
    assert props["edue"]["date"]["end"] == "2026-10-11T10:00:00+02:00"
    assert [x["id"] for x in props["eown"]["relation"]] == [T12]
    assert daemon.version(P1) == answer["version"] != version
    assert answer["page"]["Amount"] == 42 and answer["page"]["version"] == answer["version"]
    assert answer["diff"]["Amount"] == [1, 42]
    assert answer["diff"]["Done"] == [False, True]
    assert answer["diff"]["Status"] == ["Alpha", "Beta"]

    (row,) = daemon.writes()
    assert row["state"] == "done" and row["op"] == "update_page"
    assert row["profile"] == "editor" and row["caller"] == "test-caller"
    assert row["profiles_sha"] == sha(daemon.profiles_path)
    assert row["target_kind"] == "page" and row["target_id"] == P1
    assert row["collection"] == "example_db"
    assert row["idempotency_key"] is None
    assert row["version_before"] == version and row["version_after"] == answer["version"]
    assert row["id"] == answer["write_id"]
    before, after = json.loads(row["before_json"]), json.loads(row["after_json"])
    # One form for every update row: the properties, and the icon when one was written.
    # An after says of every property what tells an edit in it.
    assert set(before) == {"properties"} and set(after) == {"properties", "fields"}
    before, after = before["properties"], after["properties"]
    # Raw property objects of the written properties only.
    assert set(before) == set(after) == {"eamt", "edue", "edon", "eown", "ests"}
    assert before["eamt"]["number"] == 1 and after["eamt"]["number"] == 42
    assert row["finished_at"] is not None and row["reason"] is None


def test_one_write_costs_three_requests(daemon: Daemon, fake: FakeNotion) -> None:
    """GET before, PATCH, GET after; a relation that moves adds a read of
    each page on its other side."""
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Amount": 2, "Done": True})
    assert answer["ok"] is True, answer
    assert daemon.since_mark() == [
        ("GET", f"/v1/pages/{P1}"), ("PATCH", f"/v1/pages/{P1}"), ("GET", f"/v1/pages/{P1}"),
    ]


@pytest.mark.parametrize("op", ["update_page", "create_page"])
def test_a_key_that_is_one_property_s_name_and_another_s_id_is_refused(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    """`ests` is the id of Status and the name of another property: no one of
    them is taken for it, and nothing is sent."""
    fake.source(DS_MAIN)["properties"]["ests"] = _p("eamb", "ests", "rich_text")
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, NOW)
    request: dict = {"properties": {"ests": "Beta"}}
    if op == "update_page":
        request |= {"page_id": P1, "expected_version": daemon.version(P1)}
    else:
        request |= {"parent": {"collection": "example_db"}}
    daemon.mark = len(fake.requests)

    answer = daemon.call(op=op, profile="editor", **request)

    assert answer["code"] == "invalid_value", answer
    assert "'Status'" in answer["error"] and "eamb" in answer["error"], answer
    assert daemon.sent() == []


def test_title_and_options_take_the_api_form(daemon: Daemon, fake: FakeNotion) -> None:
    long = "a" * 2500
    answer = daemon.call(
        profile="editor", page_id=P1, expected_version=daemon.version(P1),
        properties={"Name": long, "Status": "  beta ", "Labels": ["Y", "x"], "ests": "Beta",
                    "Site": None, "Who": [page_id(77)]},
    )
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "twice" in answer["error"]
    assert fake.patches() == []

    answer = daemon.call(
        profile="editor", page_id=P1, expected_version=daemon.version(P1),
        properties={"Name": long, "Status": "  beta ", "Labels": ["Y", "x"],
                    "Site": None, "Who": [page_id(77)]},
    )
    assert answer["ok"] is True, answer
    ((_path, body),) = fake.patches()
    assert body["properties"]["enam"] == {"title": [
        {"type": "text", "text": {"content": "a" * 2000}},
        {"type": "text", "text": {"content": "a" * 500}},
    ]}
    # The name as the schema spells it: no new option is ever made.
    assert body["properties"]["ests"] == {"select": {"name": "Beta"}}
    assert body["properties"]["etag"] == {"multi_select": [{"name": "y"}, {"name": "x"}]}
    assert body["properties"]["eurl"] == {"url": None}
    assert body["properties"]["ewho"] == {"people": [{"id": page_id(77)}]}
    assert answer["page"]["Name"] == long


def test_icon_alone(daemon: Daemon, fake: FakeNotion) -> None:
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         icon="🌱")
    assert answer["ok"] is True, answer
    assert fake.patches() == [(f"/v1/pages/{P1}", {"icon": {"type": "emoji", "emoji": "🌱"}})]


# -- 2. someone else's edit after the read ----------------------------------


def test_edit_after_the_read_is_a_version_conflict(daemon: Daemon, fake: FakeNotion) -> None:
    version = daemon.version(P1)
    fake.put_page(DS_MAIN, main_page(1, amount=7, link=[T11], edited="2026-10-16T11:00:00.000Z"))

    answer = daemon.call(profile="editor", page_id=P1, expected_version=version,
                         properties={"Done": True})

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert answer["error"].startswith("version_conflict")
    # The one property that moved, not the formula and rollup Notion recomputes.
    assert "Amount" in answer["error"]
    assert "Total" not in answer["error"] and "Done" not in answer["error"]
    assert fake.patches() == []
    (row,) = daemon.writes()
    assert row["state"] == "refused" and row["reason"] == "version_conflict"


@pytest.mark.parametrize("parent", [
    {"type": "database_id", "database_id": "00000000-0000-4000-8000-00000000d0d0"},
    {"type": "something_new", "something_new": True},
    None,
], ids=["a database without its data source", "a kind of parent not known", "no parent"])
def test_a_page_whose_place_cannot_be_told_is_not_written(
    daemon: Daemon, fake: FakeNotion, parent: dict | None
) -> None:
    """Notion's `parent` of the row says neither that it is still in the data source
    Trove holds it in nor that it left: the write waits for the sync."""
    daemon.profiles_path.write_text(PROFILES + '\n[profiles.anywhere]\nwrite = ["example_db", "pages"]\n')
    version = daemon.version(P1)
    if parent is None:
        fake.drop_key(P1, "parent")
    else:
        fake.set_parent(P1, parent)

    answer = daemon.call(profile="anywhere", page_id=P1, expected_version=version,
                         properties={"Done": True})

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert "is not where Trove holds it" in answer["error"]
    assert fake.patches() == []
    (row,) = daemon.writes()
    assert row["state"] == "refused" and row["reason"] == "version_conflict"


def test_a_cut_relation_is_read_whole_and_checked(daemon: Daemon, fake: FakeNotion) -> None:
    """A relation of 25 or more comes cut: `expected_version` cannot cover it
    (CAPPED), so the daemon reads it whole and compares it with what Trove holds."""
    many = [page_id(100 + i) for i in range(30)]
    fake.put_page(DS_MAIN, main_page(4, link=many[:25], capped=True))
    fake.put_property_items(P4, "eown", [
        {"object": "property_item", "type": "relation", "relation": {"id": i}} for i in many
    ])
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, NOW)
    version = daemon.version(P4)
    # Someone moves the 30th member: the page's 25 stay the same.
    fake.put_property_items(P4, "eown", [
        {"object": "property_item", "type": "relation", "relation": {"id": i}}
        for i in many[:29] + [page_id(200)]
    ])

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Owner": many + [page_id(201)]})

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert "Owner" in answer["error"]
    assert fake.patches() == []

    fake.put_property_items(P4, "eown", [
        {"object": "property_item", "type": "relation", "relation": {"id": i}} for i in many
    ])
    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Owner": many + [page_id(201)]})
    assert answer["ok"] is True, answer


# -- 3. a profile without the collection ------------------------------------


def test_a_collection_discovered_after_the_start_is_written_by_a_profile_naming_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A new database needs nothing but a scope in the profile: the daemon
    knows what the sync discovered since it started, without a restart."""
    ds_fresh = "00000000-0000-4000-8000-0000000000e9"
    fresh_page = page_id(31)
    fake.add_source(ds_fresh, {
        "title": [{"type": "text", "plain_text": "Fresh base", "text": {"content": "Fresh base"}}],
        "properties": {"Name": _p("fnam", "Name", "title")},
    })
    fake.put_page(ds_fresh, {
        "id": fresh_page, "last_edited_time": EDITED,
        "properties": {"Name": {"id": "fnam", "type": "title", "title": text("Before")}},
    })
    daemon.profiles_path.write_text(PROFILES + '\n[profiles.fresh]\nwrite = ["fresh_base"]\n')
    refused = daemon.call(profile="fresh", page_id=fresh_page, properties={"Name": "After"})
    assert refused["code"] == "config_invalid" and "fresh_base" in refused["error"], refused

    discover.discover(daemon.conn, daemon.client, daemon.settings, NOW)
    found = sources.named(daemon.conn, daemon.settings, "fresh_base")
    assert found is not None
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, found, NOW)

    answer = daemon.call(profile="fresh", page_id=fresh_page,
                         expected_version=daemon.version(fresh_page), properties={"Name": "After"})
    assert answer["ok"] is True, answer
    assert daemon.props(fresh_page)["fnam"]["title"][0]["plain_text"] == "After"


def test_a_profile_without_the_collection_is_forbidden(daemon: Daemon, fake: FakeNotion) -> None:
    answer = daemon.call(profile="bystander", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Done": True})

    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    for word in ("bystander", "write", "example_db"):
        assert word in answer["error"]
    assert fake.patches() == []
    (row,) = daemon.writes()
    assert row["state"] == "refused" and row["reason"] == "forbidden"
    assert row["profile"] == "bystander" and row["profiles_sha"] == sha(daemon.profiles_path)


def test_star_covers_every_collection(daemon: Daemon, fake: FakeNotion) -> None:
    """`*` is every collection Trove syncs."""
    answer = daemon.call(profile="wide", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Done": True})
    assert answer["ok"] is True, answer
    assert len(fake.patches()) == 1


def test_a_page_scope_does_not_cover_a_collection(daemon: Daemon, fake: FakeNotion) -> None:
    """`page:<id>` is pages outside databases under that page, never the rows of a
    collection."""
    daemon.profiles_path.write_text(
        PROFILES + '\n[profiles.under]\nwrite = ["page:00000000-0000-4000-8000-000000000099"]\n'
    )
    answer = daemon.call(profile="under", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Done": True})
    assert answer["code"] == "forbidden", answer
    assert "outside databases" in answer["error"]
    assert "carried out yet" not in answer["error"]
    assert fake.patches() == []


def test_a_profile_not_in_the_file_is_config_invalid(daemon: Daemon, fake: FakeNotion) -> None:
    answer = daemon.call(profile="ghost", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Done": True})
    assert answer["code"] == "config_invalid", answer
    assert "ghost" in answer["error"]
    assert fake.patches() == []
    assert daemon.writes()[0]["state"] == "refused"


def test_an_unknown_operation_is_refused(daemon: Daemon) -> None:
    answer = daemon.call(op="delete_page", profile="editor", page_id=P1)
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer


# -- 4. dry_run --------------------------------------------------------------


def test_dry_run_sends_nothing_and_says_what_it_would(daemon: Daemon, fake: FakeNotion) -> None:
    version = daemon.version(P1)
    answer = daemon.call(profile="editor", page_id=P1, expected_version=version,
                         properties={"Amount": 5}, dry_run=True)

    assert list(answer) == ["ok", "dry_run", "write_id", "version", "notion_request", "diff"]
    assert answer["ok"] is True, answer
    assert answer["notion_request"] == {
        "method": "PATCH", "path": f"/v1/pages/{P1}",
        "body": {"properties": {"eamt": {"number": 5}}},
    }
    assert answer["diff"] == {"Amount": [1, 5]}
    assert fake.patches() == []
    assert daemon.version(P1) == version
    (row,) = daemon.writes()
    assert row["state"] == "dry_run" and row["after_json"] is None
    assert json.loads(row["before_json"])["properties"]["eamt"]["number"] == 1


# -- 5. a PATCH whose answer is lost ------------------------------------------


def test_503_after_the_write_landed_is_done_without_a_second_patch(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", applied=True)
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Amount": 9})
    assert answer["ok"] is True, answer
    assert len(fake.patches()) == 1
    assert daemon.props(P1)["eamt"]["number"] == 9
    assert daemon.writes()[0]["state"] == "done"


def test_503_without_the_write_is_retried_once(daemon: Daemon, fake: FakeNotion) -> None:
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH")
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Amount": 9})
    assert answer["ok"] is True, answer
    assert len(fake.patches()) == 2
    assert fake.page(P1)["properties"]["Amount"]["number"] == 9


def test_a_second_lost_answer_is_not_retried_again(daemon: Daemon, fake: FakeNotion) -> None:
    fake.fail(f"/v1/pages/{P1}$", 502, times=5, method="PATCH")
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Amount": 9})
    assert answer["ok"] is False and answer["code"] == "notion_error", answer
    assert "HTTP 502" in answer["error"]
    assert len(fake.patches()) == 2
    assert daemon.writes()[0]["state"] == "failed"


def test_409_conflict_is_taken_as_a_lost_answer(daemon: Daemon, fake: FakeNotion) -> None:
    fake.fail(f"/v1/pages/{P1}$", 409, times=1, method="PATCH", code="conflict_error",
              applied=True)
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Amount": 9})
    assert answer["ok"] is True, answer
    assert len(fake.patches()) == 1


def test_a_refusal_of_notion_is_passed_on_with_its_message(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(f"/v1/pages/{P1}$", 403, times=1, method="PATCH", code="restricted_resource")
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Amount": 9})
    assert answer["code"] == "notion_error", answer
    assert "HTTP 403" in answer["error"] and "restricted_resource" in answer["error"]
    assert "scripted failure" in answer["error"]
    assert len(fake.patches()) == 1
    row = daemon.writes()[0]
    assert row["state"] == "failed" and row["reason"] == "notion_error"


def test_a_page_read_back_with_no_edit_time_is_ok_but_not_fresh_and_not_stored(
    daemon: Daemon, fake: FakeNotion
) -> None:
    before = daemon.props(P1)
    fake.edited_as = "not a time"
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Amount": 9})
    assert answer["ok"] is True and answer["db_fresh"] is False, answer
    assert fake.page(P1)["properties"]["Amount"]["number"] == 9
    assert daemon.props(P1) == before  # the row stays as Trove held it
    assert daemon.writes()[0]["state"] == "done"


def test_a_failed_read_after_the_write_is_ok_but_not_fresh(
    daemon: Daemon, fake: FakeNotion
) -> None:
    # The GET before the write passes; the one after it fails past the retries.
    fake.fail(f"/v1/pages/{P1}$", 500, times=3, method="GET", after=1)
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Amount": 9})
    assert answer["ok"] is True and answer["db_fresh"] is False, answer
    assert len(fake.patches()) == 1
    assert daemon.writes()[0]["state"] == "done"


# -- 6. the profile file ------------------------------------------------------


def test_a_broken_profile_file_refuses_everything_until_mended(
    daemon: Daemon, fake: FakeNotion
) -> None:
    good = daemon.profiles_path.read_text()
    daemon.profiles_path.write_text(good + "\n[profiles.editor\n")

    for profile in ("editor", "bystander"):
        answer = daemon.call(profile=profile, page_id=P1, expected_version=daemon.version(P1),
                             properties={"Done": True})
        assert answer["code"] == "config_invalid", answer
    assert fake.patches() == []

    daemon.profiles_path.write_text(good)
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Done": True})
    assert answer["ok"] is True, answer


def test_a_widened_profile_takes_effect_without_a_restart(
    daemon: Daemon, fake: FakeNotion
) -> None:
    refused = daemon.call(profile="bystander", page_id=P1, expected_version=daemon.version(P1),
                          properties={"Done": True})
    assert refused["code"] == "forbidden"
    daemon.profiles_path.write_text(
        PROFILES.replace('write = ["other_db"]', 'write = ["other_db", "example_db"]')
    )
    answer = daemon.call(profile="bystander", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Done": True})
    assert answer["ok"] is True, answer
    assert daemon.writes()[-1]["profiles_sha"] == sha(daemon.profiles_path)


def test_a_profile_narrowed_in_place_with_its_mtime_put_back_is_read_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    allowed = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                          properties={"Done": True}, dry_run=True)
    st = os.stat(daemon.profiles_path)
    narrowed = PROFILES.replace('write = ["example_db"]', 'write = ["other_db"]  ', 1)
    assert len(narrowed) == len(PROFILES)
    with open(daemon.profiles_path, "r+") as f:
        f.write(narrowed)
    os.utime(daemon.profiles_path, ns=(st.st_atime_ns, st.st_mtime_ns))

    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Done": True}, dry_run=True)

    assert allowed["ok"] is True, allowed
    assert answer["code"] == "forbidden", answer


@pytest.mark.parametrize("text, said", [
    ('[profiles.x]\nwrite = ["nowhere"]\n', "nowhere"),
    ('[profiles.x]\nwirte = ["example_db"]\n', "wirte"),
    ('[profiles.x]\nwrite = "example_db"\n', "list"),
    ('[profiles.x]\nwrite = ["page:"]\n', "page:"),
    ('[other]\n', "other"),
    ('[profiles]\nx = 3\n', "[profiles.x] must be a table"),
])
def test_profile_file_mistakes_are_config_invalid(
    daemon: Daemon, fake: FakeNotion, text: str, said: str
) -> None:
    daemon.profiles_path.write_text(PROFILES + "\n" + text)
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Done": True})
    assert answer["code"] == "config_invalid", answer
    assert said in answer["error"]
    assert fake.patches() == []


def test_profiles_that_are_no_table_are_config_invalid(daemon: Daemon, fake: FakeNotion) -> None:
    daemon.profiles_path.write_text("profiles = 3\n")
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Done": True})
    assert answer["code"] == "config_invalid", answer
    assert "must be written as [profiles.<name>]" in answer["error"], answer
    assert fake.patches() == []


def test_a_missing_profile_file_is_config_invalid(daemon: Daemon, fake: FakeNotion) -> None:
    daemon.profiles_path.unlink()
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Done": True})
    assert answer["code"] == "config_invalid", answer


# -- 7. an older read of the sync does not undo the write ----------------------


def test_a_pass_that_read_before_the_write_does_not_overwrite_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    # P3 is listed before P1 and has a cut relation: the pass stops on reading it
    # whole, with P1 already in the listing it holds, as read before the write.
    fake.put_page(DS_MAIN, main_page(3, link=[T11] * 25, capped=True,
                                     edited="2026-10-16T09:00:00.000Z"))
    fake.put_property_items(P3, "eown", [
        {"object": "property_item", "type": "relation", "relation": {"id": T11}}
    ])
    release = threading.Event()
    fake.hold(f"/v1/pages/{P3}/properties/", release)
    errors: list[BaseException] = []

    def full() -> None:
        try:
            passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN,
                             "2026-10-17T07:05:00.000Z")
        except BaseException as exc:  # noqa: BLE001 - handed to the test thread
            errors.append(exc)

    sync = threading.Thread(target=full)
    sync.start()
    deadline = time.monotonic() + 10
    while not any(f"/pages/{P3}/properties/" in p for _m, p, _b, _h in fake.requests):
        assert time.monotonic() < deadline, "the pass did not reach the held read"
        time.sleep(0.01)

    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Amount": 42})
    assert answer["ok"] is True, answer
    release.set()
    sync.join(30)
    assert not errors
    assert daemon.props(P1)["eamt"]["number"] == 42
    assert daemon.version(P1) == answer["version"]


def test_an_upsert_older_than_the_row_is_skipped(daemon: Daemon) -> None:
    row = daemon.conn.execute(
        "SELECT props_json, fetched_at FROM pages WHERE id = ?", (P1,)
    ).fetchone()
    props = json.loads(row["props_json"])
    props["eamt"] = {"id": "eamt", "type": "number", "number": 1000}
    page = {"id": P1, "created_time": "2026-10-01T09:00:00.000Z", "last_edited_time": EDITED}
    older = "2000-01-01T00:00:00.000Z"
    result = upsert_one(daemon.conn, MAIN, page, props, "v-old", None, NOW,
                        fetched_at=older)
    assert result.changed is False
    assert daemon.props(P1)["eamt"]["number"] == 1
    assert daemon.conn.execute(
        "SELECT fetched_at FROM pages WHERE id = ?", (P1,)
    ).fetchone()[0] == row["fetched_at"]


# -- 8. the other side of a relation -----------------------------------------


def test_a_written_relation_has_its_other_side_read_at_once(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Owner": [T12]})
    assert answer["ok"] is True, answer

    def back(pid: str) -> list[str]:
        return [x["id"] for x in daemon.props(pid)["xbck"]["relation"]]

    assert back(T11) == []
    assert back(T12) == [P1]
    reads = [p for m, p in daemon.since_mark() if m == "GET"]
    assert f"/v1/pages/{T11}" in reads and f"/v1/pages/{T12}" in reads


# -- 9. values that cannot be written ----------------------------------------


@pytest.mark.parametrize("properties, code, said", [
    ({"Total": 3}, "read_only_property", "Total"),
    ({"Sum": 3}, "read_only_property", "Sum"),
    ({"Status": "Gamma"}, "unknown_option", "Gamma"),
    ({"Labels": ["x", "zzz"]}, "unknown_option", "zzz"),
    ({"Files": [{"name": "a.txt", "url": None}]}, "api_unsupported", "a.txt"),
    ({"Nope": 1}, "unknown_property", "Nope"),
    ({"Amount": "many"}, "invalid_value", "number"),
    ({"Amount": 10**400}, "invalid_value", "Amount (number)"),
    ({"Amount": -(10**400)}, "invalid_value", "Amount (number)"),
    ({"Done": "yes"}, "invalid_value", "checkbox"),
    ({"Due": {"end": "2026-10-11"}}, "invalid_value", "start"),
    ({"Owner": [page_id(i) for i in range(101)]}, "invalid_value", "100"),
])
def test_values_that_cannot_be_written_are_refused(
    daemon: Daemon, fake: FakeNotion, properties: dict, code: str, said: str
) -> None:
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties=properties)
    assert answer["ok"] is False and answer["code"] == code, answer
    assert answer["error"].startswith(code)
    assert said in answer["error"]
    assert fake.patches() == []
    row = daemon.writes()[0]
    assert row["state"] == "refused" and row["reason"] == code


def test_formatted_text_needs_allow_flatten(daemon: Daemon, fake: FakeNotion) -> None:
    answer = daemon.call(profile="editor", page_id=P2, expected_version=daemon.version(P2),
                         properties={"Notes": "quiet"})
    assert answer["code"] == "invalid_value", answer
    assert "allow_flatten" in answer["error"]
    assert fake.patches() == []

    answer = daemon.call(profile="editor", page_id=P2, expected_version=daemon.version(P2),
                         properties={"Notes": "quiet"}, allow_flatten=True)
    assert answer["ok"] is True, answer


def test_a_page_trove_does_not_hold_is_unknown_collection(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = daemon.call(profile="editor", page_id=page_id(999), expected_version="x",
                         properties={"Done": True})
    assert answer["code"] == "unknown_collection", answer
    assert fake.patches() == []


@pytest.mark.parametrize(("op", "more", "said"), [
    ("update_page", {"properties": {"Name": "New"}},
     ("expected_version is required: the `version` of the page from query or from the last "
      "write")),
    ("append_body", {"markdown": "One."},
     "expected_body_version is required: the body_version of read_body"),
    ("delete_blocks", {"block_ids": [P2]},
     "expected_body_version is required: the body_version of read_body"),
    ("apply_template_destructive", {"template": "default"},
     "expected_body_version is required: the body_version of read_body, of the body to erase"),
], ids=lambda value: value if isinstance(value, str) and " " not in value else "")
@pytest.mark.parametrize("given", [[], [""], [7]], ids=["none", "empty", "a number"])
def test_a_write_without_the_version_it_is_held_to_is_told_which_one(
    daemon: Daemon, fake: FakeNotion, op: str, more: dict, said: str, given: list
) -> None:
    version = {said.split()[0]: given[0]} if given else {}

    answer = daemon.call(op=op, profile="editor", page_id=P1, **more, **version)

    assert (answer["code"], answer["error"]) == ("invalid_value", f"invalid_value: {said}")
    assert daemon.sent() == []


# -- the socket ----------------------------------------------------------------


def test_the_socket_is_group_writable(daemon: Daemon) -> None:
    mode = stat.S_IMODE(os.stat(daemon.socket_path).st_mode)
    assert mode == 0o660
    assert stat.S_ISSOCK(os.stat(daemon.socket_path).st_mode)


def test_the_socket_is_never_open_to_others_even_before_its_chmod(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Between bind and chmod a socket made under umask 022 would let anyone
    connect: it is bound under a umask that already leaves others out."""

    seen: list[int] = []
    real_chmod = os.chmod

    def spy(path, mode, *args, **kwargs):  # the mode bind gave it, before chmod
        seen.append(stat.S_IMODE(os.stat(path).st_mode))
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", spy)
    folder = Path(tempfile.mkdtemp(prefix="tw", dir="/tmp"))
    old = os.umask(0o022)
    try:
        server = WriteServer(folder / "w.sock", type("S", (), {"handle": lambda self, r, uid: r})())
        after = os.umask(0o022)  # the process umask is given back
        server.close()
    finally:
        os.umask(old)
        shutil.rmtree(folder, ignore_errors=True)

    assert seen and all(mode & 0o007 == 0 for mode in seen), [oct(m) for m in seen]
    assert after == 0o022


@pytest.mark.parametrize(("line", "said"), [
    (b"{nope\n", "not one line of JSON"),
    (b'{"op": "update_page", "properties": ' + b"[" * 200_000 + b"]" * 200_000 + b"}\n",
     "nested too deep"),
    (b"[1]\n", "must be a JSON object"),
], ids=["not JSON", "nested deep", "not an object"])
def test_a_line_that_cannot_be_read_is_answered_not_dropped(
    daemon: Daemon, line: bytes, said: str
) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(10)
        sock.connect(str(daemon.socket_path))
        sock.sendall(line)
        given = sock.makefile("rb").readline()
    assert given, "the connection was closed with no answer"
    answer = json.loads(given)
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert said in answer["error"], answer
    assert daemon.since_mark() == [] and daemon.writes() == []
    # The server goes on.
    assert daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       properties={"Done": True})["ok"] is True


def test_a_line_ended_by_closing_and_not_by_a_line_break_is_answered(daemon: Daemon) -> None:
    request = {"op": "update_page", "profile": "editor", "caller": "test-caller", "page_id": P1,
               "expected_version": daemon.version(P1), "properties": {"Done": True}}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(2 * write_socket.READ_TIMEOUT_S)
        sock.connect(str(daemon.socket_path))
        sock.sendall(json.dumps(request).encode())
        sock.shutdown(socket.SHUT_WR)
        answer = _told(sock)

    assert answer["ok"] is True, answer
    assert [row["state"] for row in daemon.writes()] == ["done"]


def test_a_connection_is_waited_for_no_more_once_its_line_came(daemon: Daemon) -> None:
    """The daemon runs for months: a connection it kept of each call would add up."""
    assert daemon.read_ok(P1)["ok"] is True

    assert daemon.server._server.receiving == set()


@pytest.mark.parametrize("depth", [960, 992, 1000, 9_998, 70_000, 110_000])
def test_a_request_is_answered_however_deep_it_is_nested(daemon: Daemon, depth: int) -> None:
    """How deep Python reads JSON and how deep it writes it differ, and so do its versions."""
    deep = b'{"op": "none_such", "x": ' + b"[" * depth + b"]" * depth + b"}\n"

    answer = daemon.server._server.answer(deep, os.getuid(), no_file)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer


@contextmanager
def _unending(daemon: Daemon, *, drips: bool) -> Iterator[socket.socket]:
    """A connection whose line never ends: it comes a byte at a time, or not at all."""
    over = threading.Event()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(2 * write_socket.READ_TIMEOUT_S)
        sock.connect(str(daemon.socket_path))

        def drip() -> None:
            with suppress(OSError):  # the daemon stops listening before the last of them
                while not over.wait(0.05):
                    sock.sendall(b" ")

        thread = threading.Thread(target=drip)
        if drips:
            thread.start()
        try:
            yield sock
        finally:
            over.set()
            if drips:
                thread.join(10)


def _told(sock: socket.socket) -> dict:
    given = sock.makefile("rb").readline()
    assert given, "the connection was closed with no answer"
    return json.loads(given)


@pytest.mark.parametrize("drips", [True, False], ids=["drips", "silent"])
def test_a_line_that_comes_too_slowly_is_given_up_whatever_each_read_takes(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch, drips: bool
) -> None:
    of_a_read = write_socket.READ_TIMEOUT_S
    monkeypatch.setattr(write_socket, "READ_TIMEOUT_S", 0.5)
    with _unending(daemon, drips=drips) as sock:
        sock.settimeout(2 * of_a_read)
        began = time.monotonic()
        answer = _told(sock)

    assert time.monotonic() - began < of_a_read / 2
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "0.5 s" in answer["error"] and "nothing was written" in answer["error"], answer
    assert daemon.since_mark() == [] and daemon.writes() == []


@pytest.mark.parametrize("drips", [True, False], ids=["drips", "silent"])
def test_a_daemon_that_stops_does_not_wait_for_a_line_that_does_not_end(
    daemon: Daemon, drips: bool
) -> None:
    with _unending(daemon, drips=drips) as sock:
        time.sleep(0.5)  # some of it came, or none, and the call waits for the rest
        closing = threading.Thread(target=daemon.server.close, daemon=True)
        closing.start()
        closing.join(write_socket.READ_TIMEOUT_S / 2)
        stopped = not closing.is_alive()
        answer = _told(sock) if stopped else {}

    assert stopped, "close waits for the line"
    assert answer["ok"] is False and answer["code"] == "sync_down", answer
    assert "stopping" in answer["error"] and daemon.writes() == []


def test_past_the_most_calls_at_once_a_caller_is_told_so_and_a_call_that_ends_makes_room(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(write_socket, "CALLS_MAX", 2)
    asked = {"op": "update_page", "profile": "editor", "page_id": P1,
             "expected_version": daemon.version(P1), "properties": {"Done": True}}
    daemon.mark = len(daemon.fake.requests)

    def ask(**more: Any) -> dict:
        return write_access.ask(daemon.socket_path, {**asked, **more}, reading=False,
                                op="update_page")

    with _unending(daemon, drips=False), _unending(daemon, drips=False) as second:
        _until(lambda: len(daemon.server._server.receiving) == 2, "two calls under way")
        # A line the daemon does not read, short or long: the answer is there all the same.
        refused = [ask(), ask(caller="x" * 900_000)]
        assert daemon.since_mark() == [] and daemon.writes() == []

        second.shutdown(socket.SHUT_WR)
        assert _told(second)["code"] == "invalid_value"
        _until(lambda: ask()["ok"] is True, "room for a call")

    for answer in refused:
        assert answer["ok"] is False and answer["code"] == "busy", answer
        assert "2 calls" in answer["error"] and "nothing was read or written" in answer["error"]
    assert [r.message for r in caplog.records if "calls at once" in r.message] == [
        "2 calls at once are under way: no other is taken until one ends"]


@pytest.fixture(params=[RuntimeError("can't start new thread"), MemoryError()],
                ids=["no thread", "no memory"])
def refused_a_thread(
    request: pytest.FixtureRequest, daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> dict:
    """The answer to a write that came while the system gave the daemon no more threads. It
    gives them again since."""
    started = threading.Thread.start

    def start(self: threading.Thread) -> None:
        if threading.current_thread().name == "trove-sync-write":
            raise request.param
        started(self)

    asked = {"op": "update_page", "profile": "editor", "page_id": P1,
             "expected_version": daemon.version(P1), "properties": {"Done": True}}
    with monkeypatch.context() as patch:
        patch.setattr(write_socket, "CALLS_MAX", 1)
        patch.setattr(threading.Thread, "start", start)
        return write_access.ask(daemon.socket_path, asked, reading=False, op="update_page")


def test_a_call_no_thread_could_be_started_for_is_refused_and_leaves_its_place_to_the_next(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch, refused_a_thread: dict
) -> None:
    answer = refused_a_thread
    assert answer["ok"] is False and answer["code"] == "busy", answer
    assert "no thread" in answer["error"] and "nothing was read or written" in answer["error"]
    assert daemon.writes() == [] and daemon.sent() == []

    monkeypatch.setattr(write_socket, "CALLS_MAX", 1)
    assert daemon.read_ok(P1)["ok"] is True


@pytest.mark.parametrize("later", [False, True], ids=["the last call", "a call since"])
def test_a_daemon_that_stops_waits_for_the_write_under_way(
    daemon: Daemon, fake: FakeNotion, later: bool
) -> None:
    """Its database is closed next: the write has ended in it by then."""
    sent, go_on = threading.Event(), threading.Event()

    def held() -> None:
        sent.set()
        go_on.wait(10)

    fake.slow("PATCH", held)
    answers: dict[str, dict] = {}
    call = _update_in_thread(daemon, P1, answers)
    assert sent.wait(10)
    if later:
        assert ask(daemon.socket_path, {"op": "no such"})["code"] == "invalid_value"
    closing = threading.Thread(target=daemon.server.close, daemon=True)
    closing.start()
    closing.join(1)
    waited = closing.is_alive()
    go_on.set()
    closing.join(10)
    ended = [row["state"] for row in daemon.writes()]
    call.join(10)

    assert waited and ended == ["done"]
    assert answers[P1]["ok"] is True and not daemon.socket_path.exists()


@contextmanager
def _no_memory_once_started(then: Callable[[], object] = lambda: None) -> Iterator[None]:
    """The thread of a call is started and `then` is over, and its starter, which waits to
    hear of it, is out of memory."""
    started = threading.Thread.start

    def start(self: threading.Thread) -> None:
        started(self)
        if self.name == CALL_THREAD:
            then()
            raise MemoryError

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(threading.Thread, "start", start)
        yield


def test_a_call_whose_thread_runs_is_answered_by_it_though_its_starter_had_no_memory(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The write goes through: it is not refused as one of which nothing was read, and the
    daemon waits for it as it stops."""
    sent, go_on = threading.Event(), threading.Event()

    def held() -> None:
        sent.set()
        go_on.wait(10)

    fake.slow("PATCH", held)
    answers: dict[str, dict] = {}
    with _no_memory_once_started(lambda: sent.wait(10)):
        call = _update_in_thread(daemon, P1, answers)
        assert sent.wait(10)
        closing = threading.Thread(target=daemon.server.close, daemon=True)
        closing.start()
        closing.join(1)
        waited = closing.is_alive()
        go_on.set()
        closing.join(10)
        call.join(10)

    assert answers[P1].get("ok") is True, answers
    assert waited and [row["state"] for row in daemon.writes()] == ["done"]


def test_a_call_refused_a_thread_is_not_carried_out_by_one_that_runs_after_all(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The system made it, and it came to run once the call was refused."""
    refused, late = threading.Event(), []
    run = threading.Thread.run

    def runs(self: threading.Thread) -> None:
        if self.name == CALL_THREAD:
            late.append(self)
            refused.wait(10)
        run(self)

    monkeypatch.setattr(threading.Thread, "run", runs)
    with _no_memory_once_started():
        answer = write_access.ask(daemon.socket_path, {
            "op": "update_page", "profile": "editor", "page_id": P1,
            "expected_version": daemon.version(P1), "properties": {"Done": True}},
            reading=False, op="update_page")
    refused.set()
    _until(lambda: late and not late[0].is_alive(), "the end of the thread")

    assert answer["code"] == "busy" and "nothing was read or written" in answer["error"]
    assert daemon.writes() == [] and daemon.sent() == []
    monkeypatch.setattr(write_socket, "CALLS_MAX", 1)
    assert daemon.read_ok(P1)["ok"] is True


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_call_whose_thread_runs_out_of_memory_leaves_its_place_to_the_next(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before it comes to the call."""
    out = threading.Event()

    def take(*_: object) -> None:
        out.set()
        raise MemoryError

    monkeypatch.setattr(write_socket, "CALLS_MAX", 1)
    with monkeypatch.context() as patch, socket.socket(socket.AF_UNIX) as caller:
        patch.setattr(write_socket._Server, "_take", take)
        caller.connect(str(daemon.socket_path))
        assert out.wait(10)

    asked = {"op": "read_body", "page_id": P1}
    _until(lambda: write_access.ask(daemon.socket_path, asked, reading=True, op="read_body")["ok"],
           "room for a call")
def test_a_closed_server_leaves_no_thread_that_takes_connections(
    short_dir: Path, fake: FakeNotion
) -> None:
    before = set(threading.enumerate())

    def taking() -> list[threading.Thread]:
        return [t for t in threading.enumerate()
                if t not in before and t.name == "trove-sync-write"]

    daemon = Daemon(short_dir, fake)
    try:
        assert len(taking()) == 1
    finally:
        daemon.close()

    assert taking() == []


def test_the_threads_of_calls_that_ended_are_not_kept(daemon: Daemon) -> None:
    """The daemon runs for months."""
    def under_way() -> list[threading.Thread]:
        return [t for t in threading.enumerate() if t.name == CALL_THREAD]

    for _ in range(5):
        ask(daemon.socket_path, {"op": "no such"})
        _until(lambda: not under_way(), "the end of the call")

    assert len(daemon.server._server._started) == 1


def test_a_daemon_whose_last_call_got_no_thread_stops_as_ever(
    daemon: Daemon, refused_a_thread: dict
) -> None:
    daemon.server.close()

    assert not daemon.socket_path.exists()
    with db_lock.held(daemon.socket_path):  # another daemon may take the place
        pass


# How a sending fails once the other end stopped taking it: Linux breaks the pipe, and macOS
# may say too that the connection is there no more.
BREAKS = [errno.EPIPE, errno.ECONNRESET, errno.ENOTCONN]


@pytest.mark.parametrize("by", BREAKS, ids=errno.errorcode.get)
def test_a_refusal_given_before_the_line_was_sent_is_told_however_the_sending_fails(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch, by: int
) -> None:
    monkeypatch.setattr(write_socket, "CALLS_MAX", 0)
    sending_breaks(monkeypatch, after=0, by=OSError(by, os.strerror(by)))

    answer = write_access.ask(daemon.socket_path, {"op": "update_page"}, reading=False,
                              op="update_page")

    assert answer["code"] == "busy" and "nothing was read or written" in answer["error"]


@pytest.mark.parametrize("by", BREAKS, ids=errno.errorcode.get)
def test_a_connection_that_breaks_with_no_answer_leaves_the_write_unknown(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch, by: int
) -> None:
    gone = short_dir / "gone.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(gone))
        listener.listen()
        with ThreadPoolExecutor(1) as pool:
            left = pool.submit(lambda: listener.accept()[0].close())
            sending_breaks(monkeypatch, after=0, by=OSError(by, os.strerror(by)))
            with pytest.raises(Refused) as lost:
                write_access.ask(gone, {"op": "update_page"}, reading=False, op="update_page")
            left.result(10)

    assert lost.value.code == "outcome_unknown" and "may have landed" in lost.value.message


def test_a_line_the_daemon_does_not_take_in_time_is_not_waited_for_a_second_time(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("trove.write_access.ANSWER_TIMEOUT_S", 1.0)
    silent = short_dir / "silent.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(silent))
        listener.listen()
        began = time.monotonic()
        with pytest.raises(Refused) as lost:
            write_access.ask(silent, {"op": "append_body", "markdown": "x" * 900_000},
                             reading=False, op="append_body")

    assert time.monotonic() - began < 1.8
    assert lost.value.code == "outcome_unknown" and "TimeoutError" in lost.value.message


def test_a_line_longer_than_the_daemon_takes_is_refused_as_soon_as_it_is_past(
    daemon: Daemon,
) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(2 * write_socket.READ_TIMEOUT_S)
        sock.connect(str(daemon.socket_path))
        sock.sendall(b"x" * (MAX_REQUEST + 1))
        answer = _told(sock)

    assert answer["code"] == "invalid_value" and "longer than one line" in answer["error"], answer


def test_a_line_one_byte_too_long_is_said_to_be_too_long(daemon: Daemon) -> None:
    """Past the check of the server, which sends no such line."""
    request = {"op": "append_body", "caller": "test-caller", "page_id": P1, "markdown": ""}
    line = len(json.dumps(request, ensure_ascii=False)) + 1  # its line break
    request["markdown"] = "a" * (MAX_REQUEST + 1 - line)

    answer = daemon.call(**request)

    assert f"longer than one line of {MAX_REQUEST} bytes" in answer["error"], answer


def test_a_line_as_long_as_the_daemon_takes_is_waited_for_to_its_line_break(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The line break comes once the daemon has read all before it, so in a read of its own."""
    taken, setup = threading.Event(), write_socket._Handler.setup

    class Counted:
        """What the handler reads the line from, and how much it read."""

        def __init__(self, rfile: Any) -> None:
            self._rfile, self._read = rfile, 0

        def __getattr__(self, name: str) -> Any:
            return getattr(self._rfile, name)

        def read(self, size: int) -> bytes:
            data = self._rfile.read(size)
            self._read += len(data)
            if self._read == MAX_REQUEST:
                taken.set()
            return data

    def counted(self: Any) -> None:
        setup(self)
        self.rfile = Counted(self.rfile)

    monkeypatch.setattr(write_socket._Handler, "setup", counted)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(2 * write_socket.READ_TIMEOUT_S)
        sock.connect(str(daemon.socket_path))
        sock.sendall(b"x" * MAX_REQUEST)
        assert taken.wait(write_socket.READ_TIMEOUT_S)
        with suppress(OSError):  # a daemon that did not wait for it has answered and left
            sock.sendall(b"\n")
        answer = _told(sock)

    assert answer["code"] == "invalid_value" and "longer than one line" in answer["error"], answer


@pytest.mark.parametrize("why", ["it stops", "the time is over"])
def test_a_caller_in_the_middle_of_its_line_hears_why_the_daemon_takes_no_more(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """The connection breaks under what it still sends, and the answer is there to read:
    nothing was written, and it is not said that it may have been."""
    begun, before = threading.Event(), write_socket._Handler._before

    def held(self: Any, until: float) -> Any:
        """Some of the line came, and none of it is taken until the daemon stops or the
        time is over: how much a read brings is of the system and of the Python."""
        self.rfile.peek()
        begun.set()
        while not self.server.stopping and time.monotonic() < until:
            time.sleep(0.01)
        return before(self, until)

    monkeypatch.setattr(write_socket._Handler, "_before", held)
    if why == "the time is over":
        monkeypatch.setattr(write_socket, "READ_TIMEOUT_S", 0.5)
    request = {"op": "append_body", "profile": "editor", "page_id": P1,
               "markdown": "x" * 900_000}
    with ThreadPoolExecutor(1) as pool:
        call = pool.submit(write_access.ask, daemon.socket_path, request, reading=False,
                           op="append_body")
        assert begun.wait(10)
        if why == "it stops":
            daemon.server.close()
        answer = call.result(20)

    assert answer["code"] == ("sync_down" if why == "it stops" else "invalid_value"), answer
    assert "nothing was written" in answer["error"] and daemon.writes() == []


@pytest.mark.parametrize("profile", [{"name": "editor"}, ["editor"], 7])
def test_a_profile_that_is_not_a_name_is_answered_not_dropped(
    daemon: Daemon, fake: FakeNotion, profile: object
) -> None:
    answer = daemon.call(profile=profile, page_id=P1, expected_version=daemon.version(P1),
                         properties={"Done": True})

    assert answer["ok"] is False and answer["code"] in ("config_invalid", "forbidden"), answer
    assert fake.patches() == []


def _sized(length: int) -> dict:
    """An append_body whose line, as the server sends it, is `length` bytes."""
    request = {"op": "append_body", "page_id": P1, "profile": "editor",
               "caller": "test-caller", "expected_body_version": "x", "markdown": ""}
    request["markdown"] = "a" * (length - len(json_line(request)))
    assert len(json_line(request)) == length
    return request


@pytest.mark.parametrize("length", [MAX_REQUEST + 1, 3 << 20])
def test_a_request_longer_than_the_daemon_takes_is_refused_before_it_is_sent(
    daemon: Daemon, length: int
) -> None:
    with pytest.raises(Refused) as refused:
        write_access.ask(daemon.socket_path, _sized(length), reading=False, op="append_body")

    assert refused.value.code == "invalid_value"
    assert f"longer than the {MAX_REQUEST} bytes the daemon takes" in refused.value.message
    assert "nothing was sent" in refused.value.message
    assert daemon.writes() == [] and daemon.since_mark() == []


def test_a_request_of_the_whole_length_the_daemon_takes_goes(daemon: Daemon) -> None:
    """It is refused for the length of its text alone, which was read to its end."""
    request = _sized(MAX_REQUEST)

    answer = write_access.ask(daemon.socket_path, request, reading=False, op="append_body")

    assert answer["code"] == "invalid_value", answer
    assert f"{len(request['markdown'])} characters" in answer["error"], answer
    assert [row["op"] for row in daemon.writes()] == ["append_body"]


@pytest.mark.parametrize(("dry_run", "code", "said"), [
    (False, "outcome_unknown", "may have landed"), (True, "sync_down", "nothing was written"),
])
def test_a_daemon_that_takes_the_call_and_says_nothing_is_waited_for_no_longer_than_the_limit(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool, code: str, said: str
) -> None:
    limits: list[float | None] = []

    class Timed(socket.socket):
        def settimeout(self, value: float | None, /) -> None:
            limits.append(value)
            super().settimeout(value)

    monkeypatch.setattr("trove.write_access.ANSWER_TIMEOUT_S", 0.2)
    silent = short_dir / "silent.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(silent))
        listener.listen()
        # A call that would wait for ever ends here, late: the test fails, not hangs.
        hung = threading.Event()

        def end() -> None:
            hung.set()
            listener.close()

        late = threading.Timer(30, end)
        late.start()
        monkeypatch.setattr(socket, "socket", Timed)
        try:
            with pytest.raises(Refused) as lost:
                write_access.ask(silent, {"op": "update_page", "dry_run": dry_run},
                                 reading=False, op="update_page")
        finally:
            late.cancel()

    assert lost.value.code == code
    # A timeout has no `strerror`: its type is the reason.
    assert "gave no answer (TimeoutError)" in lost.value.message and said in lost.value.message
    assert limits == [0.2] and not hung.is_set()


@pytest.mark.parametrize("said", [
    {"ok": False, "code": "forbidden"}, {"ok": False, "error": "forbidden: no"}, {"ok": False},
], ids=["no error", "no code", "neither"])
def test_a_refusal_the_daemon_gives_in_part_is_an_answer_lost(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch, said: dict
) -> None:
    monkeypatch.setattr("trove.write_access.ask", lambda *_args, **_request: said)

    with pytest.raises(Refused) as lost:
        Access(socket_path=short_dir / "w.sock").send("read_body", {"page_id": P1})

    assert lost.value.code == "sync_down"
    assert "answered with no code" in lost.value.message


def test_close_removes_the_socket_and_a_stale_one_is_replaced(
    short_dir: Path, fake: FakeNotion
) -> None:
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(short_dir / "w.sock"))
    stale.close()  # the file stays, nobody listens: as after a crash
    d = Daemon(short_dir, fake)
    try:
        assert d.call(profile="editor", page_id=P1, expected_version=d.version(P1),
                      properties={"Done": True})["ok"] is True
    finally:
        d.close()
    assert not (short_dir / "w.sock").exists()


def test_a_regular_file_at_the_socket_path_is_not_removed(
    short_dir: Path, fake: FakeNotion
) -> None:
    (short_dir / "w.sock").write_text("not a socket")
    with pytest.raises(Exception, match="not a socket"):
        Daemon(short_dir, fake)
    assert (short_dir / "w.sock").read_text() == "not a socket"


def _update_in_thread(daemon: Daemon, pid: str, answers: dict[str, dict]) -> threading.Thread:
    """An update of `pid` sent from a thread of its own; its answer lands in `answers`."""
    version = daemon.version(pid)

    def send() -> None:
        answers[pid] = daemon.call(profile="editor", page_id=pid, expected_version=version,
                                   properties={"Done": True})

    thread = threading.Thread(target=send)
    thread.start()
    return thread


def _wait_for_request(daemon: Daemon, part: str) -> None:
    deadline = time.monotonic() + 10
    while not any(part in path for _m, path in daemon.since_mark()):
        assert time.monotonic() < deadline, f"no request to {part} reached Notion"
        time.sleep(0.01)


def test_a_write_waits_for_the_write_under_way(daemon: Daemon, fake: FakeNotion) -> None:
    """Writes of properties go one at a time: the version checked, the journal and the
    PATCH of one are not interleaved with another's."""
    release = threading.Event()
    fake.hold(f"/v1/pages/{P1}$", release)
    answers: dict[str, dict] = {}
    first = _update_in_thread(daemon, P1, answers)
    _wait_for_request(daemon, f"/pages/{P1}")
    second = _update_in_thread(daemon, P2, answers)
    time.sleep(0.5)
    reached = [path for _m, path in daemon.since_mark() if P2 in path]
    release.set()
    first.join(30)
    second.join(30)

    assert reached == []
    assert answers[P1]["ok"] is True and answers[P2]["ok"] is True, answers
    assert [r["state"] for r in daemon.writes()] == ["done", "done"]


def test_a_write_kept_waiting_too_long_is_busy_and_nothing_is_sent(
    short_dir: Path, fake: FakeNotion
) -> None:
    daemon = Daemon(short_dir, fake, write_wait_s=0.3)
    try:
        release = threading.Event()
        fake.hold(f"/v1/pages/{P1}$", release)
        answers: dict[str, dict] = {}
        first = _update_in_thread(daemon, P1, answers)
        _wait_for_request(daemon, f"/pages/{P1}")
        second = _update_in_thread(daemon, P2, answers)
        second.join(10)
        release.set()
        first.join(30)

        assert answers[P2]["code"] == "busy", answers
        assert "nothing was written" in answers[P2]["error"]
        assert [path for _m, path in daemon.since_mark() if P2 in path] == []
        assert answers[P1]["ok"] is True, answers
        rows = {r["target_id"]: r for r in daemon.writes()}
        assert rows[P2]["state"] == "refused" and rows[P2]["reason"] == "busy"
    finally:
        daemon.close()


# -- the daemon process ----------------------------------------------------------


def _config(root: Path) -> str:
    return f"""
[sync]

[hosts.example-host]
db_path = "unused.db"
incremental_interval_s = 1
{write_toml(root / 'w.sock', root / 'profiles.toml')}
[[sources]]
name = "example_db"
data_source_id = "{DS_MAIN}"
"""


@contextmanager
def _process(root: Path, fake: FakeNotion) -> Iterator[tuple[subprocess.Popen[bytes], str]]:
    """`trove-sync` itself, once it takes writes, and the version of P1 it has read."""
    (root / "trove.toml").write_text(_config(root))
    (root / "profiles.toml").write_text('[profiles.editor]\nwrite = ["example_db"]\n')
    env = {k: v for k, v in os.environ.items() if not k.startswith("TROVE_")}
    env.update(TROVE_CONFIG=str(root / "trove.toml"), TROVE_HOST="example-host",
               TROVE_DB=str(root / "t.db"), TROVE_NOTION_TOKEN=TOKEN,
               TROVE_NOTION_URL=fake.base_url)
    script = Path(sys.executable).parent / "trove-sync"
    proc = subprocess.Popen([str(script)], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    try:
        version = None
        deadline = time.monotonic() + 30
        while version is None and time.monotonic() < deadline:
            if (root / "w.sock").exists():
                try:
                    reader = db.open_reader(root / "t.db")
                    try:
                        row = reader.execute(
                            "SELECT version FROM pages WHERE id = ?", (P1,)
                        ).fetchone()
                    finally:
                        reader.close()
                    version = row[0] if row else None
                except sqlite3.Error:
                    pass
            time.sleep(0.05)
        assert version is not None, "no socket or no synced page"
        yield proc, version
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def _amount(version: str) -> dict:
    return {"op": "update_page", "profile": "editor", "caller": "proc", "page_id": P1,
            "expected_version": version, "properties": {"Amount": 3}}


def test_trove_sync_serves_writes_beside_its_sync(short_dir: Path, fake: FakeNotion) -> None:
    sock = short_dir / "w.sock"
    with _process(short_dir, fake) as (proc, version):
        assert stat.S_IMODE(os.stat(sock).st_mode) == 0o660
        answer = ask(sock, _amount(version))
        assert answer["ok"] is True, answer
        assert fake.page(P1)["properties"]["Amount"]["number"] == 3
        proc.send_signal(signal.SIGTERM)
        _out, err = proc.communicate(timeout=30)
    assert proc.returncode == 0, err.decode()
    assert TOKEN.encode() not in err
    assert not sock.exists()


def test_trove_sync_ends_in_time_while_a_write_it_sent_hangs(
    short_dir: Path, fake: FakeNotion
) -> None:
    """Notion's answer to the write never ends: the caller is told that it may have
    landed, and the process ends within the 20 s launchd gives it."""
    answers: list[dict] = []
    with _process(short_dir, fake) as (proc, version):
        sent = fake.drip("PATCH")
        caller = threading.Thread(
            target=lambda: answers.append(ask(short_dir / "w.sock", _amount(version))))
        caller.start()
        assert sent.wait(10)
        proc.send_signal(signal.SIGTERM)
        _out, err = proc.communicate(timeout=18)
        caller.join(10)
    assert proc.returncode == 0, err.decode()
    (answer,) = answers
    may_have_landed(answer)


# -- further cases --------------------------------------------------------------


def test_a_failure_after_the_patch_leaves_the_before_in_the_journal(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The PATCH landed and the process fails before the end: the row keeps what
    the page held before, to put back by hand, and says it failed. revert refuses
    it: the journal holds no state after the write to check the page against."""
    version = daemon.version(P1)

    complete = relations.complete

    def stopped(*args: Any, **kwargs: Any) -> Any:
        # A page is read whole for its version before the PATCH too.
        if not fake.patches():
            return complete(*args, **kwargs)
        raise Stopped()

    monkeypatch.setattr(relations, "complete", stopped)
    may_have_landed(daemon.service.handle({"op": "update_page", "profile": "editor", "caller": "t",
                                           "page_id": P1, "expected_version": version,
                                           "properties": {"Amount": 42}}, os.getuid()))
    assert fake.page(P1)["properties"]["Amount"]["number"] == 42
    (row,) = daemon.writes()
    assert row["state"] == "failed" and "Stopped" in row["reason"]
    assert row["version_before"] == version
    assert json.loads(row["before_json"])["properties"]["eamt"]["number"] == 1
    monkeypatch.undo()
    answer = daemon.call(op="revert", profile="editor", write_id=row["id"])
    assert answer["code"] == "invalid_value", answer
    assert "holds no state after it to check against" in answer["error"]
    assert fake.page(P1)["properties"]["Amount"]["number"] == 42


def test_the_before_is_in_the_pending_row_before_the_patch(
    daemon: Daemon, fake: FakeNotion
) -> None:
    seen: list[dict] = []

    def look() -> None:
        reader = sqlite3.connect(daemon.root / "t.db")
        reader.row_factory = sqlite3.Row
        seen.extend(dict(r) for r in reader.execute("SELECT * FROM writes"))
        reader.close()

    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", applied=True, then=look)
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Amount": 42})
    assert answer["ok"] is True, answer
    (row,) = seen
    assert row["state"] == "pending"
    assert json.loads(row["before_json"])["properties"]["eamt"]["number"] == 1
    assert row["version_before"] is not None


def test_a_good_file_broken_later_refuses_and_does_not_fall_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    ok = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                     properties={"Done": True})
    assert ok["ok"] is True, ok
    daemon.profiles_path.write_text(PROFILES + "\n[profiles.editor\n")
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Done": False})
    assert answer["code"] == "config_invalid", answer
    assert len(fake.patches()) == 1


def test_a_lost_answer_and_an_edit_meanwhile_is_a_conflict_without_a_second_patch(
    daemon: Daemon, fake: FakeNotion
) -> None:
    def someone_else() -> None:
        fake.page(P1)["properties"]["Done"]["checkbox"] = True

    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", then=someone_else)
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Amount": 42})
    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert len(fake.patches()) == 1
    assert daemon.writes()[0]["state"] == "failed"


@pytest.mark.parametrize("properties", [{"Name": 5}, {"Notes": ["x"]}, {"Name": None}])
def test_text_that_is_not_a_string_is_invalid_value(
    daemon: Daemon, fake: FakeNotion, properties: dict
) -> None:
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties=properties)
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "string" in answer["error"]
    assert fake.patches() == []


def test_a_lost_icon_write_that_did_not_land_goes_once_more(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH")
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         icon="🌱")
    assert answer["ok"] is True, answer
    assert len(fake.patches()) == 2
    assert fake.page(P1)["icon"] == {"type": "emoji", "emoji": "🌱"}


def test_a_lost_icon_write_that_landed_is_not_sent_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", applied=True)
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         icon="🌱")
    assert answer["ok"] is True, answer
    assert len(fake.patches()) == 1


@pytest.mark.parametrize("op", ["list_comments", "update_page"])
def test_a_call_through_the_daemon_is_under_way_until_it_is_answered(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """A read and a write, each from before the first request it sends."""
    seen: list[int] = []
    real = daemon.client._call

    def call(*args: Any, **kwargs: Any) -> dict:
        seen.append(daemon.client.calls_under_way())
        return real(*args, **kwargs)

    monkeypatch.setattr(daemon.client, "_call", call)
    more: dict[str, Any] = {}
    if op == "update_page":
        more = {"profile": "editor", "expected_version": daemon.version(P1),
                "properties": {"Notes": "seen"}}
    answer = daemon.call(op=op, page_id=P1, **more)

    assert answer["ok"] is True, answer
    assert seen and set(seen) == {1}
    assert daemon.client.calls_under_way() == 0


def test_the_daemon_s_write_goes_before_the_sync_s_waiting_reads(
    short_dir: Path, fake: FakeNotion
) -> None:
    """The write side asks for its requests under priority: a write that comes
    while reads of the sync wait for a slot gets the next one."""
    armed = threading.Event()
    gate = threading.Event()
    held = threading.Event()
    turns: list[str] = []

    def sleep(_seconds: float) -> None:
        if not armed.is_set():
            return
        turns.append(threading.current_thread().name)
        if not held.is_set():
            held.set()
            gate.wait(10)

    # One request in 100 s: once armed, every request waits in `sleep`.
    d = Daemon(short_dir, fake, sleep=sleep, rps=0.01)
    try:
        version = d.version(P1)
        armed.set()
        reads = [threading.Thread(target=d.client.get_page, args=(T11,), name="read-0")]
        reads[0].start()
        assert held.wait(10)
        for _ in range(5):
            t = threading.Thread(target=d.client.get_page, args=(T11,), name="read")
            t.start()
            reads.append(t)
        time.sleep(0.2)
        answers: list[dict] = []
        writer = threading.Thread(target=lambda: answers.append(d.call(
            profile="editor", page_id=P1, expected_version=version,
            properties={"Done": True})))
        writer.start()
        deadline = time.monotonic() + 10
        while d.client._priority_waiting == 0:
            assert time.monotonic() < deadline, "the write did not ask for priority"
            time.sleep(0.01)
        gate.set()
        for t in [*reads, writer]:
            t.join(30)
        assert answers and answers[0]["ok"] is True, answers
        assert turns[:2] == ["read-0", CALL_THREAD], turns
    finally:
        gate.set()
        d.close()


def test_the_row_turns_done_only_after_the_answer_is_built(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review backlog: a row closed done before the answer was made would be
    rewritten to failed if making it broke; done is the last thing written."""
    from trove.sync import page_values

    states: list[str] = []
    def watching(*args: Any, **kwargs: Any) -> Any:
        states.append(daemon.writes()[0]["state"])
        raise RuntimeError("the answer could not be made")

    monkeypatch.setattr(page_values, "flatten_page", watching)
    may_have_landed(daemon.service.handle({"op": "update_page", "profile": "editor", "caller": "t",
                                           "page_id": P1, "expected_version": daemon.version(P1),
                                           "properties": {"Amount": 42}}, os.getuid()))
    assert states == ["pending"]
    (row,) = daemon.writes()
    assert row["state"] == "failed" and row["reason"] == "after the write landed: RuntimeError"


def test_a_revert_of_write_true_is_refused_and_not_taken_for_write_1(
    daemon: Daemon, fake: FakeNotion
) -> None:
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       properties={"Amount": 9})
    assert done["ok"] is True and done["write_id"] == 1, done
    daemon.mark = len(fake.requests)

    answer = daemon.revert(True)

    assert answer["code"] == "invalid_value", answer
    assert "write_id must be the id of a row" in answer["error"], answer
    assert daemon.since_mark() == []
    assert daemon.writes()[0]["reverted_by"] is None


@pytest.mark.parametrize("write_id", [0, 2**63 - 1, 2**63, -(2**63) - 1, 10**400],
                         ids=["0", "the largest", "past it", "below the least", "400 digits"])
def test_a_revert_of_a_number_no_row_has_says_there_is_no_such_write(
    daemon: Daemon, write_id: int
) -> None:
    """SQLite takes no number past 2**63 - 1: no row has one."""
    answer = daemon.revert(write_id)

    assert answer["code"] == "invalid_value", answer
    assert f"there is no write {write_id}" in answer["error"], answer
    assert daemon.since_mark() == []


@pytest.mark.parametrize("op", ["update_page", "trash_page"])
def test_a_key_a_write_does_not_take_is_refused_before_notion(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    """A key mistyped — `expected_versoin` — must not let a write go unchecked."""
    request: dict[str, Any] = {"op": op, "profile": "wide", "page_id": P1,
               "expected_versoin": daemon.version(P1)}
    if op == "update_page":
        request |= {"expected_version": daemon.version(P1), "properties": {"Done": True}}

    answer = daemon.call(**request)

    assert answer["code"] == "invalid_value" and "expected_versoin" in answer["error"], answer
    assert fake.patches() == []


def test_a_write_names_a_property_whose_name_is_null_by_its_key(
    short_dir: Path, fake: FakeNotion
) -> None:
    fake.source(DS_MAIN)["properties"]["Done"]["name"] = None
    d = Daemon(short_dir, fake)
    try:
        answer = d.call(profile="editor", page_id=P1, expected_version=d.version(P1),
                        properties={"Done": True})
    finally:
        d.close()

    assert answer["ok"] is True, answer
    assert answer["diff"] == {"Done": [False, True]}


def test_a_revert_of_a_row_in_the_old_form_says_how_to_read_its_values_whole(
    daemon: Daemon, fake: FakeNotion
) -> None:
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       properties={"Done": True})
    # A row of an older version: the properties alone, unwrapped.
    daemon.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?",
                        (json.dumps({"edon": {"type": "checkbox", "checkbox": False}}),
                         done["write_id"]))

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["code"] == "invalid_value", answer
    assert f"`list_writes` with id={done['write_id']}" in answer["error"], answer
    assert f"more than {WRITE_VALUE_CHARS_MAX} characters" in answer["error"], answer


def test_requests_since_a_mark_of_a_log_refilled_alike_are_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Entries equal to the ones cleared are not the ones the mark was set after."""
    daemon.mark = len(fake.requests)
    # Unpacked into a display: `tuple(entry)` would give the same object back.
    fake.requests[:] = [(*entry,) for entry in fake.requests]

    with pytest.raises(AssertionError, match="lost entries"):
        daemon.sent()


@pytest.mark.parametrize("since", [0, 500])
def test_requests_since_a_mark_of_a_cleared_log_are_refused_not_empty(
    daemon: Daemon, fake: FakeNotion, since: int
) -> None:
    """`since` requests come after the clear: fewer than the mark, then more."""
    assert daemon.mark
    fake.requests.clear()
    fake.requests.extend(("GET", "/v1/pages", {}, {}) for _ in range(since))

    with pytest.raises(AssertionError, match="lost entries"):
        daemon.sent()


@pytest.mark.parametrize(("link", "units"), [
    ("https://example.test/" + "a" * 1979, 2000),
    ("https://example.test/" + "a" * 1980, 2001),
    ("https://example.test/a" + "\U0001f600" * 989, 2000),
    ("https://example.test/" + "\U0001f600" * 990, 2001),
], ids=["2000", "2001", "2000 with emoji", "2001 with emoji"])
def test_a_link_longer_than_notion_takes_is_refused_unsent(
    daemon: Daemon, fake: FakeNotion, link: str, units: int
) -> None:
    """Counted as Notion counts it, in UTF-16 units: an emoji is two."""
    assert len(link.encode("utf-16-le")) // 2 == units

    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Site": link})

    if units == 2000:
        assert answer["ok"] is True, answer
        assert len(fake.patches()) == 1
        return
    assert answer["code"] == "invalid_value", str(answer)[:300]
    assert "Site" in answer["error"] and "2000 characters" in answer["error"]
    assert fake.patches() == []
