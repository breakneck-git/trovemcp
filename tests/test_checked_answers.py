"""An answer over data older than `incremental_interval_s`, with `[sync] quiet_interval_s`
set: the server has the collections it is of checked, and reads the copy once more.

The server's half of the check. Against a stub socket: when the daemon is asked, what of,
how often, and what the answer is when it cannot check. Against a daemon in this process
(`test_check_on_read.Sync`): the edit made in Notion just now is in the answer. Every id,
name and value is invented.
"""

from __future__ import annotations

import dataclasses
import json
import os
import socketserver
import threading
import time
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from daemon import DS_MAIN, DS_PEOPLE, P1, T11
from db_fixtures import NOW_DT, SyncDb, page_id, schema, settings_for
from fake_notion import FakeNotion
from test_body import block
from test_body_search import Bodies
from test_check_on_read import (
    Sync,
    add_field,
    edit,
    of,
    source_of,
    started,  # noqa: F401 - fixture
    until,
)
from test_degradation import add_sparkle

from trove import db
from trove.catalog import Catalog
from trove.errors import BadCondition
from trove.server import Tools
from trove.settings import BodySettings, Settings
from trove.sync import write
from trove.write_access import Access
from trove.write_base import Refused
from trove.write_protocol import no_operation

LOAN = page_id(11)
# The data of `sync_db` is of NOW_DT; the interval of its settings is 30 s.
OLD, YOUNG = timedelta(minutes=5), timedelta(seconds=10)


def quiet(path: Path, *, key: float | None = 600) -> Settings:
    base = settings_for(path)
    return dataclasses.replace(
        base, sync=dataclasses.replace(base.sync, quiet_interval_s=key),
        bodies=BodySettings(enabled=True, rpm=600))


class Socket:
    """A socket in place of the daemon's: it says a `check` was made of all it names, and
    answers a live read with one body. `do` runs before a check is answered."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.asked: list[dict[str, Any]] = []
        self.do: Callable[[], object] = lambda: None
        self.reply: Callable[[dict[str, Any]], bytes] = lambda request: _line(
            {"ok": True, "checked": request["collections"]})
        self.live: dict[str, Any] = {"ok": True, "markdown": "live text\n",
                                     "body_version": "v", "lossless": True}
        stub = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                request = json.loads(self.rfile.readline())
                stub.asked.append(request)
                if request["op"] == "check":
                    stub.do()
                    self.wfile.write(stub.reply(request))
                else:
                    self.wfile.write(_line(stub.live))

        class Server(socketserver.UnixStreamServer):
            def handle_error(self, request: Any, client_address: Any) -> None:
                """The caller that gave up waiting is gone: nothing to print."""

        self._server = Server(str(path), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def checks(self) -> list[list[str]]:
        return [request["collections"] for request in self.asked if request["op"] == "check"]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _line(message: dict[str, Any]) -> bytes:
    return json.dumps(message).encode() + b"\n"


@pytest.fixture
def daemon(short_dir: Path) -> Iterator[Socket]:
    stub = Socket(short_dir / "w.sock")
    yield stub
    stub.close()


def tools(sync_db: SyncDb, path: Path, *, age: timedelta = OLD, key: float | None = 600) -> Tools:
    catalog = Catalog(quiet(sync_db.path, key=key), now=lambda: NOW_DT + age)
    return Tools(catalog, Access(socket_path=path))


def fees(answer: dict[str, Any]) -> list[Any]:
    return [item["Fee"] for item in answer["items"] if item["id"] == LOAN]


# -- whether the daemon is asked ----------------------------------------------


READS: dict[str, Callable[[Tools], dict[str, Any]]] = {
    "query": lambda t: t.query("loans"),
    "aggregate": lambda t: t.aggregate("loans", "Status"),
    "search": lambda t: t.search("kept", ["loans"]),
    "read_body": lambda t: t.read_body(LOAN),
}


@pytest.fixture
def kept(sync_db: SyncDb, fake: FakeNotion) -> SyncDb:
    """`sync_db` with the body of a loan kept."""
    bodies = Bodies(sync_db, fake)
    bodies.put(LOAN, "kept text")
    bodies.read(quiet(sync_db.path))
    return sync_db


@pytest.mark.parametrize("read", READS)
def test_without_the_key_old_data_answer_and_nobody_is_asked(
    kept: SyncDb, daemon: Socket, read: str
) -> None:
    answer = READS[read](tools(kept, daemon.path, key=None))

    assert daemon.asked == []
    assert answer["freshness"]["age_minutes"] == 5
    assert "checked" not in answer["freshness"]


@pytest.mark.parametrize("read", READS)
def test_data_younger_than_the_interval_answer_and_nobody_is_asked(
    kept: SyncDb, daemon: Socket, read: str
) -> None:
    answer = READS[read](tools(kept, daemon.path, age=YOUNG))

    assert daemon.asked == []
    assert "checked" not in answer["freshness"]


@pytest.mark.parametrize("read", READS)
def test_old_data_are_checked_once_and_read_again(
    kept: SyncDb, daemon: Socket, read: str
) -> None:
    daemon.do = lambda: kept.succeed("loans", db.stamp(NOW_DT + OLD))

    answer = READS[read](tools(kept, daemon.path))

    assert daemon.asked == [{"op": "check", "collections": ["loans"]}]
    assert answer["freshness"]["age_minutes"] == 0
    assert "checked" not in answer["freshness"]


def test_the_answer_is_what_the_check_brought(sync_db: SyncDb, daemon: Socket) -> None:
    daemon.do = lambda: sync_db.put("loans", 11, Name="Drill", Fee=41,
                                    edited="2026-10-18T08:04:00.000Z")

    assert fees(tools(sync_db, daemon.path).query("loans")) == [41]


def test_a_check_that_leaves_the_stamps_old_is_not_asked_for_again(
    sync_db: SyncDb, daemon: Socket
) -> None:
    """One round, whatever the stamps say after it."""
    answer = tools(sync_db, daemon.path).query("loans")

    assert daemon.checks == [["loans"]]
    assert answer["freshness"]["age_minutes"] == 5


def test_a_question_through_a_relation_has_both_collections_checked(
    sync_db: SyncDb, daemon: Socket
) -> None:
    tools(sync_db, daemon.path).query("loans", {"Member.Status": "Active"})

    assert [sorted(names) for names in daemon.checks] == [["loans", "members"]]


def test_a_young_collection_of_a_question_is_not_asked_for(
    sync_db: SyncDb, daemon: Socket
) -> None:
    sync_db.succeed("members", db.stamp(NOW_DT + OLD))

    tools(sync_db, daemon.path).query("loans", {"Member.Status": "Active"})

    assert daemon.checks == [["loans"]]


@pytest.mark.parametrize("collections", [None, ["loans", "members", "notices", "branches"]])
def test_a_search_of_every_collection_or_of_more_than_three_is_not_checked(
    kept: SyncDb, daemon: Socket, collections: list[str] | None
) -> None:
    answer = tools(kept, daemon.path).search("kept", collections)

    assert daemon.asked == []
    assert answer["freshness"]["checked"] is False
    assert answer["freshness"]["age_minutes"] == 5


def test_the_pages_outside_databases_are_not_asked_for(sync_db: SyncDb, daemon: Socket) -> None:
    """No pass of edits is of them: the daemon would only keep the question waiting."""
    sync_db.put_loose(61, "Loose note")

    answer = tools(sync_db, daemon.path).query("pages")

    assert answer["count"] == 1
    assert daemon.asked == []
    assert answer["freshness"]["checked"] is False


def test_a_collection_never_read_is_asked_for(sync_db: SyncDb, daemon: Socket) -> None:
    """Its age is not known: it is not taken for a young one."""
    sync_db.conn.execute("UPDATE sync_state SET success_at = NULL, full_success_at = NULL"
                         " WHERE collection = 'loans'")
    daemon.reply = _says({"ok": True, "checked": []})

    answer = tools(sync_db, daemon.path, age=YOUNG).query("loans")

    assert daemon.checks == [["loans"]]
    assert answer["freshness"]["checked"] is False


# -- a field the copy does not know -------------------------------------------


def _with_new_field(sync_db: SyncDb, collection: str = "loans") -> Callable[[], object]:
    """Notion has given the collection a field, and the daemon reads its schema."""
    changed = schema(collection, {"Term": ("term", "number")})
    return lambda: write.store_schema(sync_db.conn, sync_db.sources[collection], changed,
                                      db.stamp(NOW_DT))


UNKNOWN: dict[str, tuple[str, Callable[[Tools], dict[str, Any]]]] = {
    "where": ("loans", lambda t: t.query("loans", {"Term": {"exists": False}})),
    "sort": ("loans", lambda t: t.query("loans", sort="Term")),
    "fields": ("loans", lambda t: t.query("loans", fields=["Term"])),
    "group_by": ("loans", lambda t: t.aggregate("loans", "Term")),
    "value_field": ("loans", lambda t: t.aggregate(
        "loans", "Status", metric="sum", value_field="Term")),
    "the end of a path": ("members", lambda t: t.query(
        "loans", {"Member.Term": {"exists": False}})),
}


@pytest.mark.parametrize("key", [600, None], ids=["quiet", "no key"])
@pytest.mark.parametrize("age", [OLD, YOUNG], ids=["old", "young"])
@pytest.mark.parametrize("how", UNKNOWN)
def test_a_field_the_copy_does_not_know_has_the_schema_read_and_is_answered(
    sync_db: SyncDb, daemon: Socket, how: str, age: timedelta, key: float | None
) -> None:
    collection, read = UNKNOWN[how]
    daemon.do = _with_new_field(sync_db, collection)

    answer = read(tools(sync_db, daemon.path, age=age, key=key))

    assert answer["collection"] == "loans"
    # One round, whatever the age of the data.
    assert daemon.asked == [{"op": "check", "collections": [collection], "schema": True}]


def test_a_field_notion_does_not_have_either_is_refused_after_one_question(
    sync_db: SyncDb, daemon: Socket
) -> None:
    with pytest.raises(BadCondition, match="no such field in the schema"):
        tools(sync_db, daemon.path).query("loans", {"No such field": 1})

    assert len(daemon.asked) == 1


@pytest.mark.parametrize("name", ["No such field", "Member.No such field"])
def test_a_field_whose_schema_was_not_read_is_refused_as_before(
    sync_db: SyncDb, daemon: Socket, name: str
) -> None:
    """A daemon of a version that takes no such question, too."""
    with pytest.raises(BadCondition) as alone:
        Tools(Catalog(quiet(sync_db.path), now=lambda: NOW_DT)).query("loans", {name: 1})
    daemon.reply = _says({"ok": False, "code": "invalid_value",
                          "error": "invalid_value: check takes no schema"})

    with pytest.raises(BadCondition) as asked:
        tools(sync_db, daemon.path).query("loans", {name: 1})

    assert str(asked.value) == str(alone.value)
    assert len(daemon.asked) == 1


@pytest.mark.parametrize("where", [
    {"Fee": "three"}, {"icon": "x"}, {"Member.icon": "x"},
    {"Sparkle": "x"}, {"Loans.Sparkle": "x"},
], ids=str)
def test_another_refusal_asks_for_no_check(
    sync_db: SyncDb, daemon: Socket, where: dict[str, Any]
) -> None:
    """A field that is there, and cannot be asked of so: no schema read again mends it."""
    add_sparkle(sync_db)
    collection = "members" if "Loans.Sparkle" in where else "loans"

    with pytest.raises(BadCondition):
        tools(sync_db, daemon.path).query(collection, where)

    assert daemon.asked == []


# -- a daemon that cannot check -----------------------------------------------


def _says(message: dict[str, Any]) -> Callable[[dict[str, Any]], bytes]:
    return lambda request: _line(message)


@pytest.mark.parametrize("reply", [
    _says({"ok": True, "checked": []}),
    _says({"ok": False, "code": "invalid_value",
           "error": f"invalid_value: {no_operation('check')}"}),
    _says({"ok": False, "code": "busy", "error": "busy: later"}),
    _says({"ok": True}),
    _says({"ok": True, "checked": None}),
    lambda request: b"",
    lambda request: b"not json\n",
], ids=["unchecked", "older", "refused", "no list", "null", "closed", "no json"])
def test_what_the_daemon_did_not_check_is_answered_from_the_copy(
    sync_db: SyncDb, daemon: Socket, reply: Callable[[dict[str, Any]], bytes]
) -> None:
    daemon.reply = reply

    answer = tools(sync_db, daemon.path).query("loans")

    assert fees(answer) == [3]
    assert answer["freshness"]["checked"] is False
    assert answer["freshness"]["age_minutes"] == 5
    assert len(daemon.asked) == 1


def test_a_collection_the_daemon_left_out_makes_the_answer_unchecked(
    sync_db: SyncDb, daemon: Socket
) -> None:
    daemon.reply = _says({"ok": True, "checked": ["loans"]})

    answer = tools(sync_db, daemon.path).query("loans", {"Member.Status": "Active"})

    assert answer["freshness"]["checked"] is False


def test_with_no_socket_there_the_copy_answers(sync_db: SyncDb, short_dir: Path) -> None:
    answer = tools(sync_db, short_dir / "none.sock").query("loans")

    assert (fees(answer), answer["freshness"]["checked"]) == ([3], False)


@pytest.mark.skipif(os.geteuid() == 0, reason="root may open any socket")
def test_with_a_socket_it_may_not_open_the_copy_answers(
    sync_db: SyncDb, daemon: Socket
) -> None:
    daemon.path.chmod(0)

    answer = tools(sync_db, daemon.path).query("loans")

    assert (fees(answer), answer["freshness"]["checked"]) == ([3], False)
    assert daemon.asked == []


def test_a_silent_daemon_holds_the_answer_two_and_a_half_seconds(
    sync_db: SyncDb, daemon: Socket
) -> None:
    release = threading.Event()
    daemon.do = lambda: release.wait(20)

    began = time.monotonic()
    answer = tools(sync_db, daemon.path).query("loans")
    took = time.monotonic() - began
    release.set()

    assert (fees(answer), answer["freshness"]["checked"]) == ([3], False)
    assert 2.0 < took < 5.0  # 2.5 s, and what a loaded machine adds


# -- a body -------------------------------------------------------------------


def test_a_body_whose_collection_could_not_be_checked_is_read_live(
    kept: SyncDb, daemon: Socket
) -> None:
    """The copy may be behind an edit nobody has seen: it is not given for a fresh one."""
    daemon.reply = _says({"ok": True, "checked": []})

    answer = tools(kept, daemon.path).read_body(LOAN)

    assert (answer["markdown"], answer["source"]) == ("live text\n", "live")


def test_a_body_neither_checked_nor_read_live_is_a_stale_copy(
    kept: SyncDb, short_dir: Path
) -> None:
    answer = tools(kept, short_dir / "none.sock").read_body(LOAN)

    assert answer["markdown"] == "kept text\n"
    assert answer["body_stale"] is True
    assert answer["freshness"]["checked"] is False


@pytest.mark.parametrize("code", ["notion_error", "busy", "sync_down"])
def test_a_live_read_refused_after_a_failed_check_gives_the_copy(
    kept: SyncDb, daemon: Socket, code: str
) -> None:
    """The question went live for want of a check: that does not cost it the copy."""
    daemon.reply = _says({"ok": True, "checked": []})
    daemon.live = {"ok": False, "code": code, "error": f"{code}: HTTP 503"}

    answer = tools(kept, daemon.path).read_body(LOAN)

    assert (answer["markdown"], answer["body_stale"]) == ("kept text\n", True)
    assert "HTTP 503" in answer["warning"]
    assert answer["freshness"]["checked"] is False


def _behind(kept: SyncDb) -> None:
    """The sync has fallen behind on the loans: a body of theirs is read live, no check asked."""
    kept.fail("loans", db.stamp(NOW_DT), "Notion is unavailable: HTTP 503")


def _failed(*, withheld: bool) -> dict[str, Any]:
    """A live read that Notion failed; `withheld`: it refused the page itself."""
    return {"ok": False, "code": "notion_error", "error": "notion_error: HTTP 5xx",
            "withheld": withheld}


def test_a_live_read_that_notion_fails_gives_the_copy(kept: SyncDb, daemon: Socket) -> None:
    _behind(kept)
    daemon.live = _failed(withheld=False)

    answer = tools(kept, daemon.path, key=None).read_body(LOAN)

    assert (answer["markdown"], answer["source"], answer["body_stale"]) == (
        "kept text\n", "db", True)
    assert "HTTP 5xx" in answer["warning"]


def test_a_page_notion_refuses_is_refused_though_a_copy_is_kept(
    kept: SyncDb, daemon: Socket
) -> None:
    _behind(kept)
    daemon.live = _failed(withheld=True)

    with pytest.raises(Refused) as refused:
        tools(kept, daemon.path, key=None).read_body(LOAN)

    assert (refused.value.code, refused.value.message) == ("notion_error", "HTTP 5xx")


def test_a_page_notion_refuses_is_refused_after_a_failed_check_too(
    kept: SyncDb, daemon: Socket
) -> None:
    daemon.reply = _says({"ok": True, "checked": []})
    daemon.live = _failed(withheld=True)

    with pytest.raises(Refused) as refused:
        tools(kept, daemon.path).read_body(LOAN)

    assert refused.value.code == "notion_error"


def test_a_read_with_ids_that_notion_fails_gives_no_copy(kept: SyncDb, daemon: Socket) -> None:
    _behind(kept)
    daemon.live = _failed(withheld=False)

    with pytest.raises(Refused) as refused:
        tools(kept, daemon.path, key=None).read_body(LOAN, with_ids=True)

    assert refused.value.code == "notion_error"


def test_a_read_that_notion_fails_with_no_copy_kept_is_refused_in_its_words(
    kept: SyncDb, daemon: Socket
) -> None:
    daemon.live = _failed(withheld=False)

    with pytest.raises(Refused) as refused:
        tools(kept, daemon.path, key=None).read_body(page_id(9999))

    assert (refused.value.code, refused.value.message) == ("notion_error", "HTTP 5xx")


@pytest.mark.parametrize("said", [{}, {"withheld": None}, {"withheld": "no"}],
                         ids=["no key", "null", "a text"])
@pytest.mark.parametrize(("key", "age"), [(None, OLD), (600, YOUNG)])
def test_a_live_read_refused_by_a_daemon_that_does_not_say_of_what_is_refused(
    kept: SyncDb, daemon: Socket, key: float | None, age: timedelta, said: dict[str, Any]
) -> None:
    """One of an older version: it does not tell a failure of Notion from a page refused."""
    _behind(kept)
    daemon.live = {"ok": False, "code": "notion_error", "error": "notion_error: HTTP 503", **said}

    with pytest.raises(Refused) as refused:
        tools(kept, daemon.path, key=key, age=age).read_body(LOAN)

    assert refused.value.code == "notion_error"


def test_a_live_read_with_ids_asks_for_no_check(kept: SyncDb, daemon: Socket) -> None:
    tools(kept, daemon.path).read_body(LOAN, with_ids=True)

    assert [request["op"] for request in daemon.asked] == ["read_body"]


# -- with the sync ------------------------------------------------------------


def over(sync: Sync) -> Tools:
    return Tools(Catalog(sync.settings, now=db.now_utc), Access(socket_path=sync.path))


def test_an_edit_made_in_notion_is_in_the_next_answer(started) -> None:  # noqa: F811
    sync = started(interval=2).run().grown_old()
    edit(sync.fake, 41)

    answer = over(sync).query("example_db", {"id": P1})

    assert [item["Amount"] for item in answer["items"]] == [41]
    assert "checked" not in answer["freshness"]
    assert sync.since() == [of(DS_MAIN)]


def test_a_question_through_a_relation_is_two_requests(started) -> None:  # noqa: F811
    sync = started(interval=2).run().grown_old()

    answer = over(sync).query("example_db", {"Owner.id": T11})

    assert sorted(sync.since()) == sorted([of(DS_MAIN), of(DS_PEOPLE)])
    assert "checked" not in answer["freshness"]


def test_a_body_edited_in_notion_is_not_answered_with_the_old_copy(
    started, fake: FakeNotion  # noqa: F811
) -> None:
    fake.put_children(P1, [block("paragraph", "before")])
    sync = started(bodies=BodySettings(enabled=True, rpm=60_000), interval=2).run()
    until(lambda: sync.conn.execute(
        "SELECT 1 FROM bodies WHERE page_id = ? AND markdown IS NOT NULL", (P1,)).fetchone())
    sync.grown_old()
    fake.put_children(P1, [block("paragraph", "after")])
    edit(fake, 1)

    assert over(sync).read_body(P1)["markdown"] == "after\n"


def test_a_field_added_in_notion_is_known_to_the_next_question(started) -> None:  # noqa: F811
    sync = started(interval=600).run()
    mark = len(sync.fake.requests)
    add_field(sync.fake, "Term")

    answer = over(sync).query("example_db", {"Term": {"exists": False}, "id": P1})

    assert [item["id"] for item in answer["items"]] == [P1]
    # The values come with a full pass, and the answer says so.
    assert answer["freshness"]["stale"] is True
    assert "schema changed at" in answer["freshness"]["warning"]
    assert sync.fake.requests[mark][1] == f"/v1/data_sources/{DS_MAIN}"


@pytest.mark.parametrize("fails", [None, 400, 429])
def test_a_schema_read_whose_edits_were_not_leaves_the_answer_unchecked(
    started, fails: int | None  # noqa: F811
) -> None:
    """The field is known now; what was edited in Notion since is not."""
    sync = started(interval=2).run().grown_old()
    add_field(sync.fake, "Term")
    if fails is not None:
        sync.fake.fail(of(DS_MAIN), fails, times=99)

    answer = over(sync).query("example_db", {"Term": {"exists": False}, "id": P1})

    assert [item["id"] for item in answer["items"]] == [P1]
    assert sync.since()[:2] == [source_of(DS_MAIN), of(DS_MAIN)]
    assert answer["freshness"].get("checked") is (None if fails is None else False)
