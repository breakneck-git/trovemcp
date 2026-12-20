"""Writes through the sync daemon.

The daemon takes one JSON line per connection on its write socket, decides by
the profile file, journals every call in `writes`, PATCHes the page and writes
the fresh row into the database at once. Notion is the fake on 127.0.0.1, the
database a fresh file per test, filled by the sync's own full pass. Every id,
name and value is invented: the collections are `example_db`,
`example_people` and `other_db`.
"""

from __future__ import annotations

import hashlib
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
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import write_toml
from fake_notion import FakeNotion

from trove import db, sources
from trove.notion import NotionClient, Stopped
from trove.profiles import ProfileStore
from trove.settings import Host, Settings, Source, SyncSettings, WriteSettings
from trove.sync import accounts, discover, passes, relations, write
from trove.sync.write_socket import CALL_THREAD, MAX_REQUEST, WriteServer
from trove.sync.writes import WriteService
from trove.version import stored_version
from trove.write_access import WRITE_VALUE_CHARS_MAX, _ask, json_line
from trove.write_values import Refused

DS_MAIN = "00000000-0000-4000-8000-0000000000e1"
DS_PEOPLE = "00000000-0000-4000-8000-0000000000e2"
DS_OTHER = "00000000-0000-4000-8000-0000000000e3"
TOKEN = "synthetic-token-0000"
EDITED = "2026-10-16T10:00:00.000Z"
NOW = "2026-10-17T07:00:00.000Z"


def page_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


P1, P2, P3, P4 = page_id(1), page_id(2), page_id(3), page_id(4)
T11, T12 = page_id(11), page_id(12)
O21 = page_id(21)

MAIN = Source(name="example_db", data_source_id=DS_MAIN, relations={"eown": "example_people"})
PEOPLE = Source(
    name="example_people", data_source_id=DS_PEOPLE, relations={"xbck": "example_db"}
)
OTHER = Source(name="other_db", data_source_id=DS_OTHER)

PROFILES = """
[profiles.editor]
write = ["example_db"]

[profiles.bystander]
write = ["other_db"]

[profiles.wide]
write = ["*"]
delete = ["example_db"]
admin = ["page:00000000-0000-4000-8000-000000000099"]
"""


def _p(pid: str, name: str, kind: str, config: dict | None = None) -> dict:
    return {"id": pid, "name": name, "type": kind, kind: config or {}}


def main_schema() -> dict:
    return {
        "Name": _p("enam", "Name", "title"),
        "Amount": _p("eamt", "Amount", "number", {"format": "number"}),
        "Due": _p("edue", "Due", "date"),
        "Done": _p("edon", "Done", "checkbox"),
        "Owner": _p("eown", "Owner", "relation", {
            "data_source_id": DS_PEOPLE, "type": "dual_property",
            "dual_property": {"synced_property_id": "xbck", "synced_property_name": "Back"},
        }),
        "Status": _p("ests", "Status", "select", {"options": [
            {"id": "opt-a", "name": "Alpha", "color": "red"},
            {"id": "opt-b", "name": "Beta", "color": "blue"},
        ]}),
        "Labels": _p("etag", "Labels", "multi_select", {"options": [
            {"id": "tag-x", "name": "x", "color": "gray"},
            {"id": "tag-y", "name": "y", "color": "gray"},
        ]}),
        "Notes": _p("enot", "Notes", "rich_text"),
        "Total": _p("etot", "Total", "formula", {"expression": "1 + 1"}),
        "Sum": _p("esum", "Sum", "rollup", {"function": "sum"}),
        "Files": _p("efil", "Files", "files"),
        "Site": _p("eurl", "Site", "url"),
        "Who": _p("ewho", "Who", "people"),
    }


def people_schema() -> dict:
    return {
        "Name": _p("xnam", "Name", "title"),
        "Back": _p("xbck", "Back", "relation", {
            "data_source_id": DS_MAIN, "type": "dual_property",
            "dual_property": {"synced_property_id": "eown", "synced_property_name": "Owner"},
        }),
    }


def text(value: str, **annotations: Any) -> list[dict]:
    return [{
        "type": "text", "text": {"content": value, "link": None},
        "annotations": {"bold": False, "italic": False, "strikethrough": False,
                        "underline": False, "code": False, "color": "default", **annotations},
        "plain_text": value, "href": None,
    }]


def main_page(n: int, *, amount: float = 1, link: list[str] | None = None,
              notes: list[dict] | None = None, capped: bool = False,
              edited: str = EDITED) -> dict:
    return {
        "id": page_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": edited,
        "properties": {
            "Name": {"id": "enam", "type": "title", "title": text(f"Item {n}")},
            "Amount": {"id": "eamt", "type": "number", "number": amount},
            "Due": {"id": "edue", "type": "date",
                     "date": {"start": "2026-10-10", "end": None, "time_zone": None}},
            "Done": {"id": "edon", "type": "checkbox", "checkbox": False},
            "Owner": {"id": "eown", "type": "relation",
                     "relation": [{"id": i} for i in (link or [])], "has_more": capped},
            "Status": {"id": "ests", "type": "select",
                       "select": {"id": "opt-a", "name": "Alpha", "color": "red"}},
            "Labels": {"id": "etag", "type": "multi_select", "multi_select": []},
            "Notes": {"id": "enot", "type": "rich_text",
                      "rich_text": notes if notes is not None else text("plain")},
            "Total": {"id": "etot", "type": "formula",
                      "formula": {"type": "number", "number": 2}},
            "Sum": {"id": "esum", "type": "rollup",
                    "rollup": {"type": "number", "number": 0, "function": "sum"}},
            "Files": {"id": "efil", "type": "files", "files": []},
            "Site": {"id": "eurl", "type": "url", "url": None},
            "Who": {"id": "ewho", "type": "people", "people": []},
        },
    }


def person_page(n: int, back: list[str]) -> dict:
    return {
        "id": page_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": EDITED,
        "properties": {
            "Name": {"id": "xnam", "type": "title", "title": text(f"Person {n}")},
            "Back": {"id": "xbck", "type": "relation",
                     "relation": [{"id": i} for i in back], "has_more": False},
        },
    }


class Daemon:
    """The daemon's write side over a real socket, beside its sync: one writer
    connection and one client for both, as `trove-sync` has them."""

    def __init__(self, root: Path, fake: FakeNotion, *, sleep=lambda s: None,
                 rps: float = 1000, **service: Any) -> None:
        self.fake = fake
        self.root = root
        self.socket_path = root / "w.sock"
        self.profiles_path = root / "profiles.toml"
        self.profiles_path.write_text(PROFILES)
        self.settings = Settings(
            sync=SyncSettings(),
            host=Host(name="example-host", role="replica", db_path=root / "t.db",
                      incremental_interval_s=30, integration="Trove test"),
            sources=(MAIN, PEOPLE, OTHER),
            write=WriteSettings(socket=self.socket_path, profiles=self.profiles_path),
        )
        self.conn = db.open_writer(root / "t.db")
        self.client = NotionClient(TOKEN, version="2026-03-11", base_url=fake.base_url,
                                   sleep=sleep, rps=rps)
        for source in self.settings.sources:
            passes.full_pass(self.conn, self.client, self.settings, source, NOW)
        store = ProfileStore(self.profiles_path, lambda: sources.names(self.conn, self.settings))
        # No [write.accounts] unless a test gives one: the owner of the profile
        # file, the account running the tests, writes.
        service.setdefault("accounts", accounts.Accounts(None))
        self.service = WriteService(self.conn, self.client, self.settings, store, **service)
        self.server = WriteServer(self.socket_path, self.service)
        self.server.start()
        self.mark = len(fake.requests)

    def close(self) -> None:
        self.server.close()
        self.conn.close()

    def call(self, **request: Any) -> dict:
        request.setdefault("op", "update_page")
        request.setdefault("caller", "test-caller")
        return ask(self.socket_path, request)

    def version(self, pid: str) -> str:
        """The version a caller reads for the page, as `query` shows it: its lists of
        25 or more whole (`stored_version`), not the sync's column."""
        row = self.conn.execute(
            "SELECT props_json, incomplete_json, version FROM pages WHERE id = ?", (pid,)
        ).fetchone()
        return stored_version(json.loads(row[0]), row[1], row[2])

    def column(self, pid: str) -> str:
        """The sync's `version` column of the page: the page as listed, its long
        lists CAPPED."""
        return self.conn.execute("SELECT version FROM pages WHERE id = ?", (pid,)).fetchone()[0]

    def props(self, pid: str) -> dict:
        row = self.conn.execute("SELECT props_json FROM pages WHERE id = ?", (pid,)).fetchone()
        return json.loads(row[0])

    def writes(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM writes ORDER BY id")]

    def since_mark(self) -> list[tuple[str, str]]:
        return [(m, p) for m, p, _b, _h in self.fake.requests[self.mark:]]


def ask(path: Path, request: dict) -> dict:
    """One call over the socket: a JSON line out, a JSON line back."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(30)
        sock.connect(str(path))
        sock.sendall(json.dumps(request).encode() + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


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
    assert set(before) == set(after) == {"properties"}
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
    assert [m for m, _path, _b, _h in fake.requests[daemon.mark:] if m != "GET"] == []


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
    assert "502" in answer["error"]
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
    assert "403" in answer["error"] and "restricted_resource" in answer["error"]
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
    result = write.upsert_page(daemon.conn, MAIN, page, props, "v-old", None, NOW,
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


def test_expected_version_is_required(daemon: Daemon, fake: FakeNotion) -> None:
    answer = daemon.call(profile="editor", page_id=P1, properties={"Done": True})
    assert answer["code"] == "invalid_value", answer
    assert "expected_version" in answer["error"]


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
    from trove.sync import write_socket

    seen: list[int] = []
    real_chmod = os.chmod

    def spy(path, mode, *args, **kwargs):  # the mode bind gave it, before chmod
        seen.append(stat.S_IMODE(os.stat(path).st_mode))
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(write_socket.os, "chmod", spy)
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


def test_a_line_that_is_not_json_is_answered_not_dropped(daemon: Daemon) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(10)
        sock.connect(str(daemon.socket_path))
        sock.sendall(b"{nope\n")
        answer = json.loads(sock.makefile("rb").readline())
    assert answer["ok"] is False and answer["code"] == "invalid_value"
    # The server goes on.
    assert daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       properties={"Done": True})["ok"] is True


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
        _ask(daemon.socket_path, _sized(length), reading=False, op="append_body")

    assert refused.value.code == "invalid_value"
    assert f"longer than the {MAX_REQUEST} bytes the daemon takes" in refused.value.message
    assert "nothing was sent" in refused.value.message
    assert daemon.writes() == [] and daemon.since_mark() == []


def test_a_request_of_the_whole_length_the_daemon_takes_goes(daemon: Daemon) -> None:
    answer = _ask(daemon.socket_path, _sized(MAX_REQUEST), reading=False, op="append_body")

    assert "longer than" not in str(answer.get("error")), answer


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
    """Writes go one at a time: the version checked, the journal and the PATCH of
    one are not interleaved with another's."""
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
role = "replica"
db_path = "unused.db"
incremental_interval_s = 1
integration = "Trove test"
{write_toml(root / 'w.sock', root / 'profiles.toml')}
[[sources]]
name = "example_db"
data_source_id = "{DS_MAIN}"
archived_fields = []
"""


def test_trove_sync_serves_writes_beside_its_sync(short_dir: Path, fake: FakeNotion) -> None:
    (short_dir / "trove.toml").write_text(_config(short_dir))
    (short_dir / "profiles.toml").write_text('[profiles.editor]\nwrite = ["example_db"]\n')
    env = {k: v for k, v in os.environ.items() if not k.startswith("TROVE_")}
    env.update(TROVE_CONFIG=str(short_dir / "trove.toml"), TROVE_HOST="example-host",
               TROVE_DB=str(short_dir / "t.db"), TROVE_NOTION_TOKEN=TOKEN,
               TROVE_NOTION_URL=fake.base_url)
    script = Path(sys.executable).parent / "trove-sync"
    proc = subprocess.Popen([str(script)], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    try:
        sock = short_dir / "w.sock"
        version = None
        deadline = time.monotonic() + 30
        while version is None and time.monotonic() < deadline:
            if sock.exists():
                try:
                    reader = db.open_reader(short_dir / "t.db")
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
        assert stat.S_IMODE(os.stat(sock).st_mode) == 0o660
        answer = ask(sock, {"op": "update_page", "profile": "editor", "caller": "proc",
                            "page_id": P1, "expected_version": version,
                            "properties": {"Amount": 3}})
        assert answer["ok"] is True, answer
        assert fake.page(P1)["properties"]["Amount"]["number"] == 3
        proc.send_signal(signal.SIGTERM)
        _out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == 0, err.decode()
    assert TOKEN.encode() not in err
    assert not (short_dir / "w.sock").exists()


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
    with pytest.raises(Stopped):
        daemon.service.handle({"op": "update_page", "profile": "editor", "caller": "t",
                               "page_id": P1, "expected_version": version,
                               "properties": {"Amount": 42}}, os.getuid())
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
        while d.client.waiting_priority() == 0:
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
    from trove.sync import writes

    states: list[str] = []
    def watching(*args: Any, **kwargs: Any) -> Any:
        states.append(daemon.writes()[0]["state"])
        raise RuntimeError("the answer could not be made")

    monkeypatch.setattr(writes, "flatten_page", watching)
    with pytest.raises(RuntimeError):
        daemon.service.handle({"op": "update_page", "profile": "editor", "caller": "t",
                               "page_id": P1, "expected_version": daemon.version(P1),
                               "properties": {"Amount": 42}}, os.getuid())
    assert states == ["pending"]
    (row,) = daemon.writes()
    assert row["state"] == "failed" and row["reason"] == "after the write landed: RuntimeError"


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
    assert f"`writes` with id={done['write_id']}" in answer["error"], answer
    assert f"more than {WRITE_VALUE_CHARS_MAX} characters" in answer["error"], answer
