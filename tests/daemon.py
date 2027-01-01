"""The daemon the write tests run, and the workspace it writes to.

A real socket, the sync's own full pass over the fake Notion, a fresh database
file per test. Every id, name and value is invented.
"""

from __future__ import annotations

import hashlib
import json
import socket
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import host_settings, page_id
from fake_notion import FakeNotion
from support import NOTION_VERSION

from trove import db, sources
from trove.notion import NotionClient, WriteTurn
from trove.profiles import ProfileStore
from trove.settings import BodySettings, Source, WriteSettings
from trove.sync import accounts, passes, rewrite
from trove.sync.write_socket import WriteServer
from trove.sync.writes import WriteService
from trove.version import stored_version

DS_MAIN = "00000000-0000-4000-8000-0000000000e1"
DS_PEOPLE = "00000000-0000-4000-8000-0000000000e2"
DS_OTHER = "00000000-0000-4000-8000-0000000000e3"
TOKEN = "synthetic-token-0000"
EDITED = "2026-10-16T10:00:00.000Z"
NOW = "2026-10-17T07:00:00.000Z"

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


# How long the answer to a call is waited for, where the test names no other.
ANSWER_S = 30.0


class Daemon:
    """The daemon's write side over a real socket, beside its sync: one writer
    connection and one client for both, as `trove-sync` has them."""

    def __init__(self, root: Path, fake: FakeNotion, *, sleep=lambda s: None,
                 rps: float = 1000, token_env: str | None = None, bodies: bool = False,
                 **service: Any) -> None:
        self.fake = fake
        self.root = root
        self.socket_path = root / "w.sock"
        self.profiles_path = root / "profiles.toml"
        self.profiles_path.write_text(PROFILES)
        self.settings = host_settings(
            MAIN,
            PEOPLE,
            OTHER,
            path=root / "t.db",
            write=WriteSettings(socket=self.socket_path, profiles=self.profiles_path),
            bodies=BodySettings(enabled=bodies),
        )
        self.conn = db.open_writer(root / "t.db")
        self.client = NotionClient(TOKEN, version=NOTION_VERSION, base_url=fake.base_url,
                                   sleep=sleep, rps=rps, token_env=token_env)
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

    def call(self, *, within_s: Any = ANSWER_S, **request: Any) -> dict:
        """The answer to the request, which is to come `within_s`."""
        request.setdefault("op", "update_page")
        request.setdefault("caller", "test-caller")
        return ask(self.socket_path, request, within_s)

    def revert(self, write_id: int, profile: str = "editor", **extra: Any) -> dict:
        return self.call(op="revert", profile=profile, write_id=write_id, **extra)

    def read_ok(self, pid: str = P1, **extra: Any) -> dict:
        """The answer of `read_body` for the page, which must succeed."""
        answer = self.call(op="read_body", page_id=pid, **extra)
        assert answer["ok"] is True, answer
        return answer

    def version(self, pid: str) -> str:
        """The version a caller reads for the page, as `query` shows it: its lists of
        25 or more whole (`stored_version`), not the sync's column."""
        row = self.conn.execute(
            "SELECT props_json, incomplete_json FROM pages WHERE id = ?", (pid,)
        ).fetchone()
        return stored_version(json.loads(row[0]), row[1])

    def column(self, pid: str) -> str:
        """The sync's `version` column of the page: the page as listed, its long
        lists CAPPED."""
        return self.conn.execute("SELECT version FROM pages WHERE id = ?", (pid,)).fetchone()[0]

    def props(self, pid: str) -> dict:
        row = self.conn.execute("SELECT props_json FROM pages WHERE id = ?", (pid,)).fetchone()
        return json.loads(row[0])

    def row(self, pid: str) -> dict:
        """The whole row of the page."""
        return dict(self.conn.execute("SELECT * FROM pages WHERE id = ?", (pid,)).fetchone())

    def writes(self) -> list[dict]:
        return [dict(r) for r in db.rows_read(self.conn, "SELECT * FROM writes ORDER BY id")]

    def spoiled(self, write_id: int, column: str = "after_json") -> None:
        """The row of the write as a start leaves one whose text cannot be read: it says
        nothing (`rewrite.spoiled_write`)."""
        with self.conn:
            assert self.conn.execute(f"UPDATE writes SET {column} = ? WHERE id = ?",
                                     (rewrite.spoiled_write(write_id), write_id)).rowcount == 1

    @property
    def mark(self) -> int:
        """Where in the fake's log `requests` begins."""
        return self._mark

    @mark.setter
    def mark(self, at: int) -> None:
        self._mark = at
        self._last_before = self.fake.requests[at - 1] if at else None

    def requests(self) -> list[tuple]:
        """The requests since the mark, whole: method, path, body, headers."""
        log = self.fake.requests
        # A log cleared since the mark would be cut to nothing, or short of its first
        # requests, and an assertion that nothing was sent would pass on it.
        if self.mark and (len(log) < self.mark or log[self.mark - 1] is not self._last_before):
            raise AssertionError("fake.requests lost entries after daemon.mark was set")
        return log[self.mark:]

    def since_mark(self) -> list[tuple[str, str]]:
        return [(m, p) for m, p, _b, _h in self.requests()]

    def sent(self, writes_only: bool = True, prefix: str | None = None) -> list[tuple[str, str]]:
        """The requests since the mark: those that are not reads (a query of rows is
        one) unless `writes_only` is off, of the paths that start with `prefix`."""
        return [(m, p) for m, p in self.since_mark()
                if not (writes_only and (m == "GET" or p.endswith("/query")))
                and p.startswith(prefix or "")]


def read_at_most(d: Daemon, monkeypatch: pytest.MonkeyPatch, requests: int) -> None:
    """`relation_page_limit` of the writes: a list is read in so many requests, of 100 each."""
    settings = replace(d.settings, sync=replace(d.settings.sync, relation_page_limit=requests))
    for writes in (d.service._page_writes, d.service._page_creates):
        monkeypatch.setattr(writes, "_settings", settings)


def edited_and_passed_before(d: Daemon, path_regex: str, pid: str, *, after: int = 0) -> list[dict]:
    """Before the next request whose path matches is answered (`after` lets that many go
    first), a person sets the Amount of the page to 7, out of the trash if it is there, and
    an incremental pass of the sync writes it. The request itself is answered only when
    sent again. The list returned takes the row as the pass left it."""
    passed: list[dict] = []

    def edited_and_passed() -> None:
        before = db.utc_now()
        while db.utc_now() <= before:  # the pass reads later than any answer so far
            pass
        (amount,) = [p for p in d.fake.page(pid)["properties"].values() if p["id"] == "eamt"]
        amount["number"] = 7
        d.fake.restore(pid)
        passes.incremental_pass(d.conn, d.client, d.settings, MAIN, db.utc_now())
        passed.append(d.row(pid))

    d.fake.fail(path_regex, 503, times=1, after=after, then=edited_and_passed)
    return passed


def left_as_passed(d: Daemon, pid: str, passed: list[dict]) -> None:
    """The row is the one the pass of `edited_and_passed_before` wrote, the edit in it."""
    (by_the_pass,) = passed
    amounts = [json.loads(row["props_json"])["eamt"]["number"]
               for row in (by_the_pass, d.row(pid))]
    assert amounts == [7, 7], f"the pass wrote, the row holds: {amounts}"
    assert d.row(pid) == by_the_pass, (d.row(pid), by_the_pass)


def writes_waiting(turn: WriteTurn) -> int:
    """How many writes wait for the turn."""
    with turn._changed:
        return len(turn._changed._waiters)  # type: ignore[attr-defined]


def ask(path: Path, request: dict, within_s: float = ANSWER_S) -> dict:
    """One call over the socket: a JSON line out, in UTF-8 as the server sends it (but that
    half of a character goes too), a JSON line back, no part of it later than `within_s`."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(within_s)
        sock.connect(str(path))
        sock.sendall(json.dumps(request, ensure_ascii=False).encode(errors="surrogatepass")
                     + b"\n")
        data = bytearray()  # A long body comes in many pieces.
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data)


def sending_breaks(monkeypatch: pytest.MonkeyPatch, *, after: int, by: OSError) -> None:
    """A connection made from here on sends `after` times, and its next sending fails `by`,
    with nothing sent: the other end stopped taking it at that moment."""
    class Breaks(socket.socket):
        left: int | None = None  # of a connection taken, which sends as ever

        def connect(self, address: Any, /) -> None:
            super().connect(address)
            self.left = after

        def sendall(self, data: Any, flags: int = 0, /) -> None:
            if self.left == 0:
                raise by
            if self.left is not None:
                self.left -= 1
            super().sendall(data, flags)

    monkeypatch.setattr(socket, "socket", Breaks)


def may_have_landed(answer: dict) -> None:
    """The answer of a call the daemon broke in once a request of its write was sent."""
    assert answer["ok"] is False and answer["code"] == "outcome_unknown", answer
    assert "may have landed" in answer["error"], answer


def reopen(d: Daemon, write_id: int) -> None:
    """The write was sent again and the daemon could not end its row, which keeps the end of
    the request before."""
    with d.conn:
        d.conn.execute("UPDATE writes SET state = 'pending', reason = NULL WHERE id = ?",
                       (write_id,))


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
