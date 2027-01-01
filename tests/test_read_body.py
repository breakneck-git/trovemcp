"""`read_body` through the sync daemon: the tree of blocks of any page the token
reads, walked live through
`GET /v1/blocks/{id}/children`, rendered as `trove.body` renders it. Level read:
no profile is needed nor read, a broken profile file does not stop it, and no
row of `writes` is made. Notion is the fake on 127.0.0.1; every id and text is
invented.
"""

from __future__ import annotations

import dataclasses
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from daemon import DS_MAIN, EDITED, NOW, P1, Daemon, page_id
from fake_notion import FakeNotion, database_of
from support import aged
from test_body import block, other

from trove import db, notion
from trove.body import REQUEST_BLOCKS_MAX, render
from trove.catalog import Catalog
from trove.notion import PAGE_SIZE, Stopped
from trove.server import Tools
from trove.settings import BodySettings, Settings
from trove.sync import bodies, body_read
from trove.write_access import Access
from trove.write_base import (
    Refused,
)
from trove.write_protocol import CALL_GETS_MAX

LOOSE = page_id(501)


@pytest.fixture
def daemon(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    fake.put_loose_page({
        "id": LOOSE, "last_edited_time": EDITED,
        "properties": {"title": {"id": "title", "type": "title", "title": []}},
    })
    d = Daemon(short_dir, fake)
    yield d
    d.close()


def _put(fake: FakeNotion, parent: str, blocks: list[dict]) -> None:
    """The blocks under `parent` in the fake, each block's own children under it:
    Notion lists one level per request, the children key is the reader's."""
    fake.put_children(parent, [{k: v for k, v in b.items() if k != "children"} for b in blocks])
    for b in blocks:
        if b.get("children"):
            _put(fake, b["id"], b["children"])


def _read(daemon: Daemon, pid: str, **extra: object) -> dict:
    return daemon.call(op="read_body", page_id=pid, **extra)


def _gets(daemon: Daemon) -> list[str]:
    return [path for method, path in daemon.since_mark() if method == "GET"]


def test_a_body_is_read_through_every_level_and_rendered(
    daemon: Daemon, fake: FakeNotion
) -> None:
    blocks = [
        block("heading_1", "Plan", is_toggleable=False),
        block("bulleted_list_item", "a", children=[
            block("bulleted_list_item", "a1", children=[block("to_do", "deep", checked=True)]),
        ]),
        block("paragraph", "end"),
    ]
    _put(fake, LOOSE, blocks)

    answer = _read(daemon, LOOSE)

    expected = render(blocks)
    assert answer == {"ok": True, "markdown": expected.markdown,
                      "body_version": expected.version, "lossless": True}
    assert "\n    - [x] deep\n" in answer["markdown"]
    assert daemon.writes() == []


def test_a_row_of_a_collection_is_a_page_too(daemon: Daemon, fake: FakeNotion) -> None:
    _put(fake, P1, [block("paragraph", "row body")])

    assert _read(daemon, P1)["markdown"] == "row body\n"


def test_an_empty_body_is_empty_markdown(daemon: Daemon) -> None:
    answer = _read(daemon, LOOSE)

    assert (answer["markdown"], answer["lossless"]) == ("", True)
    assert answer["body_version"] == render([]).version


def test_no_profile_is_needed_and_a_broken_profile_file_does_not_stop_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, LOOSE, [block("paragraph", "x")])
    daemon.profiles_path.write_text("[profiles.editor\n")

    assert _read(daemon, LOOSE)["markdown"] == "x\n"
    assert _read(daemon, LOOSE, profile="nobody")["markdown"] == "x\n"
    refused = daemon.call(op="update_page", page_id=P1, expected_version=daemon.version(P1),
                          properties={"Done": True})
    assert refused["code"] == "config_invalid", refused
    assert [w["op"] for w in daemon.writes()] == ["update_page"]


def test_a_long_level_is_read_page_by_page(daemon: Daemon, fake: FakeNotion) -> None:
    blocks = [block("paragraph", f"p{n}") for n in range(150)]
    _put(fake, LOOSE, blocks)

    answer = _read(daemon, LOOSE)

    assert answer["body_version"] == render(blocks).version
    assert _gets(daemon) == [
        f"/v1/blocks/{LOOSE}",
        f"/v1/blocks/{LOOSE}/children?page_size=100",
        f"/v1/blocks/{LOOSE}/children?page_size=100&start_cursor=100",
    ]


@pytest.mark.parametrize("cut", ["drop_next_cursor", "drop_has_more"])
def test_a_level_notion_left_without_its_next_page_is_a_notion_error(
    daemon: Daemon, fake: FakeNotion, cut: str
) -> None:
    _put(fake, P1, [block("paragraph", f"p{n}") for n in range(101)])
    getattr(fake, cut)()

    answer = _read(daemon, P1)

    assert answer["ok"] is False and answer["code"] == "notion_error", answer
    assert "has_more" in answer["error"]


def test_a_sub_page_and_a_database_inside_are_not_walked_into(
    daemon: Daemon, fake: FakeNotion
) -> None:
    sub = {**other("child_page", {"title": "Sub"}), "has_children": True}
    inline = {**other("child_database", {"title": "Inline"}), "has_children": True}
    toggle = {**other("toggle", {"rich_text": [], "color": "default"}), "has_children": True}
    _put(fake, LOOSE, [sub, inline, toggle])
    fake.put_children(toggle["id"], [block("paragraph", "hidden")])

    answer = _read(daemon, LOOSE)

    assert answer["lossless"] is False
    assert _gets(daemon) == [
        f"/v1/blocks/{LOOSE}",
        f"/v1/blocks/{LOOSE}/children?page_size=100",
        f"/v1/blocks/{toggle['id']}/children?page_size=100",
    ]
    # The text under a toggle is no markdown, but a change to it moves the version.
    before = answer["body_version"]
    fake.put_children(toggle["id"], [block("paragraph", "changed")])
    assert _read(daemon, LOOSE)["body_version"] != before


@pytest.mark.parametrize("target", ["database", "data_source", "block"])
def test_an_id_that_is_not_a_page_is_invalid_value(
    daemon: Daemon, fake: FakeNotion, target: str
) -> None:
    toggle = page_id(777)
    fake.put_block(toggle, {"type": "page_id", "page_id": LOOSE})
    pid = {"database": database_of(DS_MAIN), "data_source": DS_MAIN, "block": toggle}[target]

    answer = _read(daemon, pid)

    assert answer["code"] == "invalid_value", answer
    assert "not a page" in answer["error"]
    assert daemon.writes() == []


def test_a_page_notion_does_not_give_is_its_error_as_it_is(daemon: Daemon) -> None:
    answer = _read(daemon, page_id(9999))

    assert answer["code"] == "notion_error", answer
    assert "404 object_not_found" in answer["error"]


def test_more_than_a_thousand_blocks_are_read_in_one_call(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, LOOSE, [block("paragraph", f"p{n}") for n in range(2500)])

    answer = _read(daemon, LOOSE)

    assert answer["markdown"].count("\n\n") == 2499, answer.get("error")
    assert len(_gets(daemon)) == 26


def _chain(depth: int) -> list[dict]:
    """Items each holding the next: a request for each of `depth`, after the
    page's own two."""
    items = [block("bulleted_list_item", "leaf")]
    for n in range(depth):
        items = [block("bulleted_list_item", f"i{n}", children=items)]
    return items


def test_more_requests_than_one_call_has_is_body_too_large(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, LOOSE, _chain(CALL_GETS_MAX - 1))

    answer = _read(daemon, LOOSE)

    assert answer["code"] == "body_too_large", answer
    assert f"{CALL_GETS_MAX} requests" in answer["error"]
    assert len(_gets(daemon)) == CALL_GETS_MAX


def test_the_requests_of_one_call_are_read(daemon: Daemon, fake: FakeNotion) -> None:
    _put(fake, LOOSE, _chain(CALL_GETS_MAX - 2))

    assert "leaf" in _read(daemon, LOOSE)["markdown"]
    assert len(_gets(daemon)) == CALL_GETS_MAX


def test_the_requests_a_read_is_counted_to_take_are_those_it_makes_at_any_page_size(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count a write is weighed by before it (`body_read.reads`) and the
    listing go by the one size of a page."""
    monkeypatch.setattr(notion, "PAGE_SIZE", 2)
    blocks = [block("paragraph", f"p{n}") for n in range(5)]
    _put(fake, LOOSE, blocks)

    assert _read(daemon, LOOSE)["ok"] is True
    # The page, and its five blocks in three pages of two.
    assert len(_gets(daemon)) == 4
    assert body_read.reads(blocks)[0] == 4


def test_a_body_one_call_reads_and_writes_to_is_fewer_blocks_than_a_read_takes() -> None:
    """No write counts the blocks of the body it leaves: a call reads the page
    and then at most a page of the listing with each request left, and writes
    at most the blocks of one call after them.

    The revert of a delete_blocks writes none and still leaves a body of more
    blocks than it read: the blocks back out of the trash, with all under them
    (`body_revert.undelete`). They are blocks the delete found in the body its
    own call read whole (`body_write._delete_open`), and the revert reads the
    body at the version the delete, or a revert of it before, left: the body
    after is that one body or a part of it, no more than `read` blocks, which
    the sum below is not less than."""
    read = (CALL_GETS_MAX - 1) * PAGE_SIZE

    assert read + REQUEST_BLOCKS_MAX <= body_read.TREE_BLOCKS_MAX, (
        "a write may now leave a body of more blocks than a read takes: bring back "
        "the count of the blocks of the body after, before anything is written "
        "(body_read.readable)")


def test_read_body_takes_no_other_key(daemon: Daemon) -> None:
    answer = _read(daemon, LOOSE, markdown="x")

    assert answer["code"] == "invalid_value" and "markdown" in answer["error"], answer


def test_a_page_id_is_required(daemon: Daemon) -> None:
    assert daemon.call(op="read_body")["code"] == "invalid_value"


@pytest.mark.parametrize("op", ["read_body", "list_comments"])
@pytest.mark.parametrize("page_id", ["../../users/me", "abc", "x" * 32, "a/b?c=d",
                                     "{" + P1, P1 + "}"])
def test_a_page_id_that_is_not_an_id_is_refused_and_nothing_is_asked(
    daemon: Daemon, op: str, page_id: str
) -> None:
    """The id goes into the path of a Notion request: anything but a page id
    could ask for another endpoint."""
    daemon.mark = len(daemon.fake.requests)

    answer = daemon.call(op=op, page_id=page_id)

    assert answer["code"] == "invalid_value" and "page id" in answer["error"], answer
    assert daemon.since_mark() == []


def test_a_data_source_that_cannot_be_asked_now_is_not_called_a_data_source(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(f"/v1/blocks/{DS_MAIN}$", 429, times=50, retry_after="0")

    answer = _read(daemon, DS_MAIN)

    assert answer["code"] == "notion_error" and "rate_limited" in answer["error"], answer


def test_a_daemon_stopping_is_sync_down(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stopped(*_args: object, **_kwargs: object) -> dict:
        raise Stopped()

    monkeypatch.setattr(daemon.client, "get_block", stopped)

    answer = _read(daemon, LOOSE)

    assert answer["code"] == "sync_down" and "stopping" in answer["error"], answer


# -- which failures of Notion the copy answers for ------------------------------


def _synced(daemon: Daemon) -> Settings:
    """A round of the bodies of a sync beside the daemon, by its settings."""
    settings = dataclasses.replace(daemon.settings, bodies=BodySettings(enabled=True, rpm=600))
    worker = aged(bodies.Worker(daemon.conn, daemon.client, settings, db.now_utc))
    worker.start()
    worker.drain(60, threading.Event())
    return settings


def behind(daemon: Daemon, fake: FakeNotion) -> Tools:
    """The tools of a server beside the daemon, whose sync keeps the body of P1, edited since."""
    _put(fake, P1, [block("paragraph", "kept", children=[block("paragraph", "below")])])
    settings = _synced(daemon)
    daemon.conn.execute(
        "INSERT INTO body_queue(page_id, reason, queued_at) VALUES (?, 'edited', ?) "
        "ON CONFLICT(page_id) DO UPDATE SET reason = 'edited'", (P1, db.utc_now()))
    return Tools(Catalog(settings, now=db.now_utc), Access(socket_path=daemon.socket_path))


def _answers(status: int, **how: Any) -> Callable[[Daemon, FakeNotion], None]:
    return lambda _daemon, fake: fake.fail("/blocks/", status, 99, **how)


def _no_connection(daemon: Daemon, fake: FakeNotion) -> None:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    daemon.client._base_url = re.sub(r":\d+", f":{port}", fake.base_url)


@pytest.mark.parametrize(("breaks", "said"), [
    *((_answers(status), str(status)) for status in (400, 401, 408, 409, 500, 503)),
    (_answers(529), "rate_limited"),
    (_answers(429, retry_after="0"), "rate_limited"),
    (_answers(200, raw=b"<html>"), "JSON"),
    (_no_connection, "Notion is unavailable"),
], ids=["400", "401", "408", "409", "500", "503", "529", "429", "not json", "no connection"])
def test_a_copy_behind_answers_where_notion_fails(
    daemon: Daemon, fake: FakeNotion, breaks: Callable[[Daemon, FakeNotion], None], said: str
) -> None:
    tools = behind(daemon, fake)
    assert tools.read_body(P1)["source"] == "live"
    breaks(daemon, fake)

    answer = tools.read_body(P1)

    assert (answer["source"], answer["markdown"], answer["body_stale"]) == (
        "db", "kept\n\nbelow\n", True), answer
    assert said in answer["warning"] and "notion_error" in answer["warning"], answer


@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.parametrize("path", [
    f"/blocks/{P1}$", f"/blocks/{P1}/children", f"/blocks/(?!{P1})",
], ids=["the page", "its blocks", "a block below"])
def test_no_copy_answers_for_a_page_notion_refuses(
    daemon: Daemon, fake: FakeNotion, status: int, path: str
) -> None:
    tools = behind(daemon, fake)
    fake.fail(path, status, 99)

    with pytest.raises(Refused) as refused:
        tools.read_body(P1)

    assert refused.value.code == "notion_error" and f"HTTP {status}" in refused.value.message


@pytest.mark.parametrize("synced", [False, True], ids=["before the sync reads it", "after"])
def test_no_copy_answers_for_a_page_gone_whose_body_reads_empty(
    daemon: Daemon, fake: FakeNotion, synced: bool
) -> None:
    """Notion gives no body for a page deleted for good or closed to the integration, and
    404 for the page: the sync that met it first keeps its copy, and does not hold it."""
    tools = behind(daemon, fake)
    _put(fake, P1, [])
    fake.fail(rf"^/v1/pages/{P1}$", 404, 99, code="object_not_found", method="GET")
    if synced:
        _synced(daemon)
        (error,) = daemon.conn.execute(
            "SELECT last_error FROM body_queue WHERE page_id = ?", (P1,)).fetchone()
        assert "404" in error, error
    kept = daemon.conn.execute("SELECT markdown FROM bodies WHERE page_id = ?", (P1,)).fetchone()
    assert kept[0] == "kept\n\nbelow\n"

    with pytest.raises(Refused) as refused:
        tools.read_body(P1)

    assert (refused.value.code, refused.value.withheld) == ("notion_error", True)
    assert "HTTP 404" in refused.value.message


def _read_again(daemon: Daemon, fake: FakeNotion, status: int | None, *,
                write: bool = True, reason: str = "sweep") -> Tools:
    """The tools of a server whose data is fresh, over a body of a page not edited since it was
    read, which the sync then set to read again for `reason` and, with `status`, could not."""
    _put(fake, P1, [block("paragraph", "kept")])
    settings = _synced(daemon)
    daemon.conn.execute("INSERT INTO body_queue(page_id, reason, queued_at) VALUES (?, ?, ?)",
                        (P1, reason, db.utc_now()))
    if status is not None:
        _put(fake, P1, [])
        fake.fail(rf"^/v1/pages/{P1}$", status, 99, method="GET")
        _synced(daemon)
    soon = datetime.fromisoformat(NOW) + timedelta(seconds=5)
    daemon.mark = len(fake.requests)
    return Tools(Catalog(settings, now=lambda: soon),
                 Access(socket_path=daemon.socket_path if write else None))


@pytest.mark.parametrize("reason", ["sweep", "render"])
@pytest.mark.parametrize("status", [403, 404])
def test_no_copy_answers_for_a_page_the_sync_was_refused_when_it_read_it_again(
    daemon: Daemon, fake: FakeNotion, status: int, reason: str
) -> None:
    tools = _read_again(daemon, fake, status, reason=reason)

    with pytest.raises(Refused) as refused:
        tools.read_body(P1)

    assert (refused.value.code, refused.value.withheld) == ("notion_error", True)
    assert f"HTTP {status}" in refused.value.message


def test_a_copy_the_sync_could_not_read_again_is_not_given_as_current(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = _read_again(daemon, fake, 400).read_body(P1)

    assert (answer["markdown"], answer["source"], answer["body_stale"]) == (
        "kept\n", "db", True), answer
    assert "HTTP 400" in answer["warning"], answer


@pytest.mark.parametrize("status", [400, 403, 404])
def test_with_no_live_read_the_warning_names_what_the_sync_could_not_read(
    daemon: Daemon, fake: FakeNotion, status: int
) -> None:
    answer = _read_again(daemon, fake, status, write=False).read_body(P1)

    assert (answer["markdown"], answer["body_stale"]) == ("kept\n", True), answer
    assert "the sync's last read of it failed: " in answer["warning"], answer
    assert f"HTTP {status}" in answer["warning"] and "no [write]" in answer["warning"], answer
    assert fake.requests[daemon.mark:] == []


@pytest.mark.parametrize("write", [True, False])
def test_a_copy_only_set_to_be_read_again_is_given_as_current(
    daemon: Daemon, fake: FakeNotion, write: bool
) -> None:
    answer = _read_again(daemon, fake, None, write=write).read_body(P1)

    assert (answer["markdown"], answer["source"]) == ("kept\n", "db"), answer
    assert "body_stale" not in answer and "warning" not in answer, answer
    assert fake.requests[daemon.mark:] == []


@pytest.mark.parametrize("synced", [False, True], ids=["before the sync reads it", "after"])
def test_the_copy_answers_for_a_page_in_the_trash(
    daemon: Daemon, fake: FakeNotion, synced: bool
) -> None:
    tools = behind(daemon, fake)
    _put(fake, P1, [])
    fake.trash(P1)
    if synced:
        _synced(daemon)

    answer = tools.read_body(P1)

    assert (answer["source"], answer["markdown"], answer["body_stale"]) == (
        "db", "kept\n\nbelow\n", True), answer
    assert f"restore {P1} from the trash" in answer["warning"], answer


@pytest.mark.parametrize("status", [403, 404])
def test_a_403_for_a_page_above_one_in_the_trash_withholds_the_copy_and_a_404_does_not(
    daemon: Daemon, fake: FakeNotion, status: int
) -> None:
    """A 404 there says nothing of the page itself; a 403 may be of the whole workspace."""
    tools = behind(daemon, fake)
    _put(fake, P1, [])
    fake.trash(P1)
    fake.set_parent(P1, {"type": "page_id", "page_id": TOP})
    fake.fail(rf"^/v1/pages/{TOP}$", status, 99, method="GET")

    if status == 404:
        answer = tools.read_body(P1)
        assert (answer["source"], answer["markdown"], answer["body_stale"]) == (
            "db", "kept\n\nbelow\n", True), answer
        assert f"restore {P1} from the trash" in answer["warning"], answer
        return
    with pytest.raises(Refused) as refused:
        tools.read_body(P1)
    assert (refused.value.code, refused.value.withheld) == ("notion_error", True)
    assert "HTTP 403" in refused.value.message


@pytest.mark.parametrize("with_ids", [False, True], ids=["no copy", "with_ids"])
def test_a_403_for_a_page_above_one_in_the_trash_is_told_where_no_copy_may_answer(
    daemon: Daemon, fake: FakeNotion, with_ids: bool
) -> None:
    """Not `body_not_kept`: whether the page above is in the trash is not known."""
    if with_ids:
        tools = behind(daemon, fake)
    else:
        tools = Tools(Catalog(daemon.settings, now=db.now_utc),
                      Access(socket_path=daemon.socket_path))
    _put(fake, P1, [])
    fake.trash(P1)
    fake.set_parent(P1, {"type": "page_id", "page_id": TOP})
    fake.fail(rf"^/v1/pages/{TOP}$", 403, 99, method="GET")

    with pytest.raises(Refused) as refused:
        tools.read_body(P1, with_ids=with_ids)

    assert refused.value.code == "notion_error"
    assert "HTTP 403" in refused.value.message


# -- reads at once: the daemon takes each call while it lives -------------------


def _send_read(daemon: Daemon, pid: str) -> dict | Refused:
    """read_body as the MCP server asks it: the answer, or what it was refused."""
    try:
        return Access(socket_path=daemon.socket_path).send("read_body", {"page_id": pid})
    except Refused as exc:
        return exc


def test_twelve_reads_at_once_are_all_answered(daemon: Daemon, fake: FakeNotion) -> None:
    _put(fake, LOOSE, [block("paragraph", "held")])
    release = threading.Event()
    fake.hold(f"/v1/blocks/{LOOSE}/children", release)
    answers: list[dict | Refused] = []
    calls = [threading.Thread(target=lambda: answers.append(_send_read(daemon, LOOSE)))
             for _ in range(12)]
    for call in calls:
        call.start()
    time.sleep(0.5)  # every call has connected or been turned away by now
    release.set()
    for call in calls:
        call.join(30)

    refused = [a for a in answers if isinstance(a, Refused)]
    assert refused == [] and len(answers) == 12, [str(r) for r in refused]
    assert [a["markdown"] for a in answers if isinstance(a, dict)] == ["held\n"] * 12


def test_a_read_does_not_wait_for_a_read_under_way(daemon: Daemon, fake: FakeNotion) -> None:
    _put(fake, LOOSE, [block("paragraph", "slow")])
    _put(fake, P1, [block("paragraph", "quick")])
    release = threading.Event()
    fake.hold(f"/v1/blocks/{LOOSE}/children", release)
    slow: list[dict | Refused] = []
    held = threading.Thread(target=lambda: slow.append(_send_read(daemon, LOOSE)))
    held.start()
    deadline = time.monotonic() + 10
    while not any(f"/blocks/{LOOSE}/children" in p for _m, p in daemon.since_mark()):
        assert time.monotonic() < deadline, "the first read did not reach Notion"
        time.sleep(0.01)
    quick: list[dict | Refused] = []
    other = threading.Thread(target=lambda: quick.append(_send_read(daemon, P1)))
    other.start()
    other.join(5)
    answered = list(quick)
    release.set()
    held.join(30)
    other.join(30)

    assert len(answered) == 1 and isinstance(answered[0], dict), answered
    assert answered[0]["markdown"] == "quick\n"
    assert isinstance(slow[0], dict) and slow[0]["markdown"] == "slow\n"


# A page under another in the trash: Notion lists its body empty (the fake does,
# `FakeNotion._above_in_trash`), and the sync keeps no copy of a page outside
# its collections: an empty body read live is no body.
TOP, CHILD = page_id(611), page_id(612)


def _family(fake: FakeNotion, text: str = "kept text") -> None:
    fake.put_loose_page({"id": TOP, "last_edited_time": EDITED,
                         "properties": {"title": {"id": "title", "type": "title", "title": []}}})
    fake.put_loose_page({"id": CHILD, "last_edited_time": EDITED,
                         "properties": {"title": {"id": "title", "type": "title", "title": []}}},
                        {"type": "page_id", "page_id": TOP})
    _put(fake, CHILD, [block("paragraph", text)])


@pytest.mark.parametrize("with_ids", [False, True])
def test_an_empty_body_under_a_page_in_the_trash_is_body_not_kept(
    daemon: Daemon, fake: FakeNotion, with_ids: bool
) -> None:
    _family(fake)
    fake.trash(TOP)

    answer = _read(daemon, CHILD, with_ids=with_ids)

    assert answer["ok"] is False and answer["code"] == "body_not_kept", answer
    assert TOP in answer["error"] and "trash" in answer["error"], answer
    assert "markdown" not in answer and "body_version" not in answer


WIKI, WIKI_DS = page_id(613), "00000000-0000-4000-c000-000000000613"


def _at_look(fake: FakeNotion, pid: str, then: Callable[[], object]) -> None:
    """`then` before the page is read by id, to know whether it is in the trash: the request
    is told to wait, and sent again."""
    fake.fail(rf"^/v1/pages/{pid}$", 429, 1, method="GET", code="rate_limited",
              retry_after="1", then=then)


def _row_of(fake: FakeNotion, kind: str) -> dict:
    """An empty row of a database under TOP, both in the trash, as Notion serves a row
    while its database is there; the database, as the fake holds it."""
    _family(fake)
    _put(fake, CHILD, [])
    fake.add_source(WIKI_DS, {"title": [], "properties": {}}, database_id=WIKI)
    above = {"type": "database_id", "database_id": WIKI}
    if kind == "database":
        above = {"type": "data_source_id", "data_source_id": WIKI_DS, "database_id": WIKI}
    fake.set_parent(CHILD, above)
    fake.trash(CHILD)
    database = fake.database(WIKI)
    database.update(in_trash=True, parent={"type": "page_id", "page_id": TOP})
    return database


@pytest.mark.parametrize("kind", ["wiki", "database"])
def test_a_row_of_a_database_in_the_trash_says_to_restore_the_database(
    daemon: Daemon, fake: FakeNotion, kind: str
) -> None:
    _row_of(fake, kind)

    answer = _read(daemon, CHILD)

    assert answer["ok"] is False and answer["code"] == "body_not_kept", answer
    assert f"restore database {WIKI} from the trash" in answer["error"], answer
    assert CHILD not in answer["error"], answer


def test_a_row_of_a_database_that_went_with_its_page_says_to_restore_the_page(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _row_of(fake, "database")
    fake.trash(TOP)

    answer = _read(daemon, CHILD)

    assert answer["code"] == "body_not_kept", answer
    assert f"restore {TOP} from the trash" in answer["error"], answer


@pytest.mark.parametrize("above", ["live", 404, 403])
def test_a_row_alone_in_the_trash_says_to_restore_the_row(
    daemon: Daemon, fake: FakeNotion, above: Any
) -> None:
    """Its database is not in the trash, or the integration may not read it. The row goes
    there once its body is listed: of one there before, Notion lists none (404)."""
    _row_of(fake, "database")["in_trash"] = False
    fake.restore(CHILD)
    _at_look(fake, CHILD, lambda: fake.trash(CHILD))
    if above != "live":
        fake.fail(rf"^/v1/databases/{WIKI}$", above, times=1, method="GET",
                  code="object_not_found" if above == 404 else "restricted_resource")

    answer = _read(daemon, CHILD)

    assert answer["code"] == "body_not_kept", answer
    assert f"restore {CHILD} from the trash" in answer["error"], answer


@pytest.mark.parametrize(("up", "named"), [
    pytest.param("rd" * 8, "database", id="as long as the reads"),
    pytest.param("rd" * 9, "database", id="longer"),
    pytest.param("p" + "rd" * 8, "row", id="cut before a database"),
])
def test_the_databases_above_count_among_the_reads_of_the_trash(
    daemon: Daemon, fake: FakeNotion, up: str, named: str
) -> None:
    """From the page of the body up, all in the trash: `p` a page under a page, `r` a
    row, `d` its database, under the next. `ABOVE_MAX` reads in all, and the last one
    read is named."""
    _family(fake)
    _put(fake, CHILD, [])
    ids = [CHILD, *(f"00000000-0000-4000-8000-0000000e{n:04d}" for n in range(1, len(up)))]
    for kind, one, above in zip(up, ids, [*ids[1:], None], strict=True):
        parent = ({"type": "workspace", "workspace": True} if above is None
                  else {"type": "database_id", "database_id": above} if kind == "r"
                  else {"type": "page_id", "page_id": above})
        if kind == "d":
            fake.add_source(one.replace("0e", "0c"), {}, one)
            fake.database(one).update(in_trash=True, parent=parent)
        else:
            fake.put_loose_page({"id": one, "last_edited_time": EDITED}, parent)
            fake.trash(one)
    daemon.mark = len(fake.requests)

    answer = _read(daemon, CHILD)

    asked = [path for path in _gets(daemon) if "/blocks/" not in path]
    chain = [f"/v1/{'databases' if kind == 'd' else 'pages'}/{one}"
             for kind, one in zip(up, ids, strict=True)]
    assert asked == chain[:body_read.ABOVE_MAX]
    last = ids[body_read.ABOVE_MAX - 1]
    said = f"database {last}" if named == "database" else last
    assert f"restore {said} from the trash" in answer["error"], answer


def test_an_empty_row_out_of_the_trash_asks_nothing_of_its_database(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _row_of(fake, "database")["in_trash"] = False
    fake.restore(CHILD)
    daemon.mark = len(fake.requests)

    assert _read(daemon, CHILD)["markdown"] == ""
    assert not any(WIKI in path for path in _gets(daemon)), _gets(daemon)


def test_the_pages_above_a_row_of_a_wiki_database_end_at_the_row(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Notion names the parent of such a row by the database, never as a page: no page
    above a body read empty is a page turned into a database, and none is asked for."""
    _family(fake)
    _put(fake, CHILD, [])
    fake.set_parent(CHILD, {"type": "database_id", "database_id": TOP})
    _at_look(fake, CHILD, lambda: fake.trash(CHILD))
    daemon.mark = len(fake.requests)

    answer = _read(daemon, CHILD)

    assert answer["ok"] is False and answer["code"] == "body_not_kept", answer
    assert not any(f"/pages/{TOP}" in path for path in _gets(daemon)), _gets(daemon)


def test_an_empty_body_out_of_the_trash_is_the_empty_body(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _family(fake)
    _put(fake, CHILD, [])

    answer = _read(daemon, CHILD)

    assert answer == {"ok": True, "markdown": "", "body_version": render([]).version,
                      "lossless": True}


def test_an_empty_body_out_of_the_trash_reads_no_page_above_its_own(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Notion serves a page under one in the trash in the trash itself: the page
    read by id out of it, no page above it is in it, and none is read."""
    _family(fake)
    _put(fake, CHILD, [])
    daemon.mark = len(fake.requests)

    assert _read(daemon, CHILD)["markdown"] == ""
    assert [path for path in _gets(daemon) if path.startswith("/v1/pages/")] \
        == [f"/v1/pages/{CHILD}"], _gets(daemon)


def test_a_body_with_text_asks_nothing_of_the_pages_above(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _family(fake)
    daemon.mark = len(fake.requests)

    answer = _read(daemon, CHILD)

    assert answer["markdown"] == "kept text\n", answer
    assert not any(path.startswith("/v1/pages/") for path in _gets(daemon)), _gets(daemon)


def test_a_page_deleted_for_good_is_not_told_to_be_restored(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A page whose body is read empty and which is gone when read by id next (deleted for
    good in between) is not in the trash, which Notion serves: the page itself is refused."""
    _family(fake)
    _put(fake, CHILD, [])
    fake.fail(rf"^/v1/pages/{CHILD}$", 404, times=1, code="object_not_found", method="GET")

    answer = _read(daemon, CHILD)

    assert (answer["ok"], answer["code"], answer["withheld"]) == (
        False, "notion_error", True), answer
    assert "404" in answer["error"] and "restore" not in answer["error"], answer


def test_a_page_in_the_trash_under_one_gone_is_the_one_to_restore(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _family(fake)
    _put(fake, CHILD, [])
    fake.trash(CHILD)
    fake.fail(rf"^/v1/pages/{TOP}$", 404, times=1, code="object_not_found", method="GET")

    answer = _read(daemon, CHILD)

    assert (answer["ok"], answer["code"]) == (False, "body_not_kept"), answer
    assert f"restore {CHILD} from the trash" in answer["error"], answer


@pytest.mark.parametrize("status", [403, 503])
def test_a_page_above_one_in_the_trash_that_could_not_be_read_is_a_failed_read(
    daemon: Daemon, fake: FakeNotion, status: int
) -> None:
    """Whether it is in the trash too is not known, so neither is which page to restore."""
    _family(fake)
    _put(fake, CHILD, [])
    fake.trash(CHILD)
    fake.fail(rf"^/v1/pages/{TOP}$", status, times=99, method="GET")

    answer = _read(daemon, CHILD)

    assert (answer["ok"], answer["code"]) == (False, "notion_error"), answer
    assert f"HTTP {status}" in answer["error"] and "restore" not in answer["error"], answer
