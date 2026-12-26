"""What a person does in Notion while a write looks for the page whose body it is to have read
anew.

A write of a page or a database in a block, and one that sets the title of a collection, reads
Notion up from it before the request goes (`Places.page_above`): up to sixteen reads after the
place, the rights and the version were looked at. They are looked at again after it, as after a
pause of the client (`test_write_first_request.py`), however those reads ended. The page whose
body is read anew is the one the last look found above.

The daemon and the pages are those of `test_body_above_page.py`. Every id and text is invented.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass

import pytest
import test_body_above_named as named
import test_body_above_page as paged
from daemon import DS_MAIN, DS_OTHER, P1, P2, PROFILES, Daemon, text
from fake_notion import FakeNotion
from test_body import other
from test_body_above_named import BASE
from test_body_above_page import (  # noqa: F401 - two of them fixtures
    AWAY,
    UNDER,
    _blocks_read,
    _listed,
    _refreshed,
    daemon,
    daemons,
)
from test_conflict_body_copy import _keep
from test_write_admin_repeat import DB_MAIN, _put_into

EDITED = "Edited by a person"
AREA = [f"page:{P1}", f"page:{P2}"]
# How the last read of the climb ends.
ENDS = ("answered", "limited", "failing", "hung")
STATUS = {"limited": 429, "failing": 503}


def _page_edited(fake: FakeNotion) -> None:
    fake.page(UNDER)["properties"]["title"]["title"] = text(EDITED)


def _page_out(fake: FakeNotion) -> None:
    fake.set_parent(UNDER, {"type": "workspace", "workspace": True})


def _page_moved(fake: FakeNotion) -> None:
    fake.set_parent(UNDER, {"type": "page_id", "page_id": AWAY})


def _another_in(fake: FakeNotion) -> None:
    _put_into(fake, DS_MAIN, BASE)


def _collection_moved(fake: FakeNotion) -> None:
    _put_into(fake, DS_OTHER, DB_MAIN)


def _base_edited(fake: FakeNotion) -> None:
    fake.database(BASE)["title"] = text(EDITED)


def _source_edited(fake: FakeNotion) -> None:
    fake.source(DS_OTHER)["title"] = text(EDITED)


def _property_added(fake: FakeNotion) -> None:
    fake.source(DS_OTHER)["properties"]["Extra"] = {
        "id": "eext", "name": "Extra", "type": "checkbox", "checkbox": {}}


def _source_hidden(fake: FakeNotion) -> None:
    fake.fail(f"/v1/data_sources/{DS_OTHER}$", 404, times=9, method="GET")


@dataclass(frozen=True)
class Case:
    """A write `op`, or the revert of one, by a profile with admin on `scopes`, and what a
    person does meanwhile, which refuses it with `code`."""

    op: str
    meanwhile: Callable[[FakeNotion], None]
    code: str
    scopes: tuple[str, ...] = ("*",)
    reverted: bool = False
    # `refused` where the write itself reads the page again before any request is due.
    state: str = "failed"


CASES = {
    "update_page, edited": Case("update_page", _page_edited, "version_conflict"),
    "update_page, moved out": Case("update_page", _page_out, "forbidden", tuple(AREA)),
    "revert of an update_page, edited":
        Case("update_page", _page_edited, "version_conflict", reverted=True),
    "trash_page, edited": Case("trash_page", _page_edited, "version_conflict"),
    "trash_page, moved out": Case("trash_page", _page_out, "forbidden", tuple(AREA)),
    "restore_page, moved out": Case("restore_page", _page_out, "forbidden", tuple(AREA)),
    "revert of a trash_page, edited":
        Case("trash_page", _page_edited, "version_conflict", reverted=True),
    "revert of a restore_page, edited":
        Case("restore_page", _page_edited, "version_conflict", reverted=True, state="refused"),
    "move_page, moved": Case("move_page", _page_moved, "version_conflict"),
    "move_page, moved out": Case("move_page", _page_out, "forbidden", tuple(AREA)),
    "update_database, another in":
        Case("update_database", _another_in, "forbidden", ("other_db",)),
    "revert of an update_database, edited":
        Case("update_database", _base_edited, "version_conflict", reverted=True),
    "trash_database, another in":
        Case("trash_database", _another_in, "forbidden", ("other_db",)),
    "trash_database, its collection moved":
        Case("trash_database", _collection_moved, "version_conflict"),
    "restore_database, another in":
        Case("restore_database", _another_in, "forbidden", ("other_db",)),
    "set_title, a property added": Case("update_schema", _property_added, "version_conflict"),
    # The right to a collection does not hang on where it is: what is taken away is the
    # integration's.
    "set_title, no longer shared": Case("update_schema", _source_hidden, "notion_error"),
    "revert of a set_title, edited":
        Case("update_schema", _source_edited, "version_conflict", reverted=True),
}


def _rights(d: Daemon, scopes: tuple[str, ...]) -> None:
    d.profiles_path.write_text(f"{PROFILES}\n[profiles.whole]\nadmin = {json.dumps(scopes)}\n")


def _ready(d: Daemon, fake: FakeNotion, op: str, *, depth: int = 2, reverted: bool = False
           ) -> tuple[list[str], Callable[[], dict]]:
    """The page or the database in the innermost of `depth` blocks, the ids of the blocks, and
    what sends the write `op`, or its revert."""
    of_page = op in paged.OPS
    if of_page:
        blocks = paged._nested(d, fake, depth) if depth else []
        paged._kept(d, fake, op)
    else:
        blocks = named._kept(d, fake, op, depth)
    more = {"expected_version": d.version(UNDER)} if op == "trash_page" else {}

    def send() -> dict:
        return (paged if of_page else named)._call(d, op, **more)

    if reverted:
        done = send()
        assert done["ok"] is True, done
        _listed(fake)
        _keep(d)
    d.mark = len(fake.requests)
    return blocks, (lambda: d.revert(done["write_id"], profile="whole")) if reverted else send


def _as_the_climb_ends(d: Daemon, fake: FakeNotion, op: str, blocks: list[str], end: str,
                       then: Callable[[FakeNotion], None], *, before: int = 0
                       ) -> threading.Event:
    """`then` as Notion answers the last read of the climb, which ends as `end` says; the same
    was read `before` times for the rights. The event lets a hung read go."""
    path = f"/v1/databases/{BASE}" if op == "update_schema" else f"/v1/blocks/{blocks[0]}"
    release, seen = threading.Event(), [0]
    if end in STATUS:
        fake.fail(f"{path}$", STATUS[end], times=1, method="GET", after=before, retry_after="7")
    if end == "hung":
        d.client._request_s = 1.0

    def hook() -> None:
        if fake.requests[-1][1] != path:
            return
        seen[0] += 1
        if seen[0] == before + 1:
            then(fake)
            if end == "hung":
                release.wait(30)

    fake.slow("GET", hook)
    return release


@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("what", CASES)
def test_what_changed_while_the_page_above_was_looked_for_stops_the_write(
    daemon: Daemon, fake: FakeNotion, what: str, end: str  # noqa: F811
) -> None:
    """With the refusal it has after a pause, and nothing sent."""
    case = CASES[what]
    blocks, send = _ready(daemon, fake, case.op, reverted=case.reverted)
    _rights(daemon, case.scopes)
    release = _as_the_climb_ends(daemon, fake, case.op, blocks, end, case.meanwhile,
                                 before=int(case.scopes == tuple(AREA)))

    answer = send()

    release.set()
    assert answer.get("code") == case.code, answer
    assert daemon.sent() == []
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"]) == (case.state, case.code), row


TITLED: dict[str, Callable[[FakeNotion], list[dict]]] = {
    "update_database": lambda fake: fake.database(BASE)["title"],
    "update_schema": lambda fake: fake.source(DS_OTHER)["title"],
}


@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("op", TITLED)
def test_a_title_given_while_the_page_above_was_looked_for_is_the_one_a_revert_puts_back(
    daemon: Daemon, fake: FakeNotion, op: str, end: str  # noqa: F811
) -> None:
    """No hash or version tells of it: the write goes, over the title held then."""
    blocks, send = _ready(daemon, fake, op)
    edit = _base_edited if op == "update_database" else _source_edited
    release = _as_the_climb_ends(daemon, fake, op, blocks, end, edit)

    done = send()

    release.set()
    assert done["ok"] is True, done
    fake.slow("GET", lambda: None)
    assert "".join(t["plain_text"] for t in TITLED[op](fake)) == "Renamed"
    assert json.loads(daemon.writes()[-1]["before_json"])["title"][0]["plain_text"] == EDITED
    back = daemon.revert(done["write_id"], profile="whole")
    assert back["ok"] is True, back
    assert "".join(t["plain_text"] for t in TITLED[op](fake)) == EDITED


def _read_before_the_patch(d: Daemon, path: str) -> int:
    asked = d.since_mark()
    upto = next(n for n, (method, _p) in enumerate(asked) if method != "GET")
    return len([p for _m, p in asked[:upto] if re.fullmatch(path, p)])


@pytest.mark.parametrize("depth", [0, 2])
def test_a_page_is_looked_at_once_more_only_where_blocks_were_read(
    daemon: Daemon, fake: FakeNotion, depth: int  # noqa: F811
) -> None:
    _blocks, send = _ready(daemon, fake, "trash_page", depth=depth)

    assert send()["ok"] is True

    assert _read_before_the_patch(daemon, f"/v1/pages/{UNDER}") == (2 if depth else 1)


@pytest.mark.parametrize("depth", [0, 2])
def test_a_revert_that_reads_the_body_after_the_blocks_reads_nothing_twice_for_them(
    daemon: Daemon, fake: FakeNotion, depth: int  # noqa: F811
) -> None:
    """The page is read again after its body as it is: one look for both."""
    _blocks, send = _ready(daemon, fake, "restore_page", depth=depth, reverted=True)

    assert send()["ok"] is True

    assert _read_before_the_patch(daemon, f"/v1/blocks/{UNDER}/children.*") == 1
    assert _read_before_the_patch(daemon, f"/v1/pages/{UNDER}") == 2


# The writes that may go on wherever the page or the database stands: a move is held to the very
# parent it was found under ("move_page, moved").
ANYWHERE = ("update_page", "trash_page", "restore_page", "update_database", "trash_database",
            "restore_database", "update_schema")
REQUEST = {**named.REQUEST, **paged.REQUEST}
# When a person does it: as the last block is read, or while the client waits after a 429.
WHEN = ("climbing", "limited")


def _put_under(fake: FakeNotion, op: str, parent: dict) -> None:
    """What `op` writes, or the database of the collection it does, stands under `parent`."""
    if op in ("update_page", *paged.OPS):
        fake.set_parent(UNDER, parent)
    else:
        fake.database(BASE)["parent"] = parent


def _meanwhile(fake: FakeNotion, op: str, blocks: list[str], when: str,
               then: Callable[[], None]) -> None:
    if when == "climbing":
        fake.fail(f"/v1/blocks/{blocks[0]}$", 503, times=1, method="GET", then=then)
    else:
        method, path = REQUEST[op]
        fake.fail(path, 429, times=1, method=method, retry_after="1", then=then)


@pytest.mark.parametrize("reverted", [False, True], ids=["write", "revert"])
@pytest.mark.parametrize("when", WHEN)
@pytest.mark.parametrize("op", ANYWHERE)
def test_a_page_or_a_database_moved_meanwhile_queues_the_body_it_went_to(
    daemon: Daemon, fake: FakeNotion, op: str, when: str, reverted: bool  # noqa: F811
) -> None:
    blocks, send = _ready(daemon, fake, op, reverted=reverted)
    _meanwhile(fake, op, blocks, when,
               lambda: _put_under(fake, op, {"type": "page_id", "page_id": P2}))

    answer = send()

    assert answer["ok"] is True, answer
    assert P2 in _refreshed(daemon)


@pytest.mark.parametrize("op", ANYWHERE)
def test_one_moved_into_a_block_meanwhile_queues_the_body_the_block_is_in(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    """With the row naming it before the request goes, for the next daemon."""
    _blocks, send = _ready(daemon, fake, op, depth=0)
    into = {**other("toggle", {"rich_text": text("Open")}), "has_children": True}
    fake.put_children(P2, [into])
    _meanwhile(fake, op, [], "limited",
               lambda: _put_under(fake, op, {"type": "block_id", "block_id": into["id"]}))
    rows: list[str] = []
    fake.slow(REQUEST[op][0], lambda: rows.append(daemon.writes()[-1]["after_json"]))

    answer = send()

    assert answer["ok"] is True, answer
    assert _refreshed(daemon) == {P1, P2}
    assert json.loads(rows[-1])["above"] == sorted([P1, P2])


@pytest.mark.parametrize("op", ANYWHERE)
def test_one_moved_at_every_look_is_looked_for_twice_and_written(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    """The reads up from it make a look due, and that look may find it moved again."""
    blocks, send = _ready(daemon, fake, op, depth=1)
    others = [{**other("toggle", {"rich_text": text("Open")}), "has_children": True}
              for _ in range(6)]
    fake.put_children(P2, others)
    left = iter(others)

    def hook() -> None:
        if fake.requests[-1][1].startswith("/v1/blocks/") and fake.requests[-1][1].count("/") == 3:
            _put_under(fake, op, {"type": "block_id", "block_id": next(left)["id"]})

    fake.slow("GET", hook)

    answer = send()

    fake.slow("GET", lambda: None)
    assert answer["ok"] is True, answer
    assert _blocks_read(daemon) == [blocks[0], others[0]["id"]]
    assert _refreshed(daemon) == {P1, P2}


@pytest.mark.parametrize("depth", [0, 2])
@pytest.mark.parametrize("op", TITLED)
def test_a_title_set_over_the_one_a_person_gave_meanwhile_queues_the_body_above(
    daemon: Daemon, fake: FakeNotion, op: str, depth: int  # noqa: F811
) -> None:
    """The first look found it as asked: no body was to be read anew for it."""
    TITLED[op](fake)[:] = text("As asked")
    blocks, _send = _ready(daemon, fake, op, depth=depth)
    _meanwhile(fake, op, blocks, "limited",
               lambda: (_base_edited if op == "update_database" else _source_edited)(fake))
    title: dict[str, object] = {"title": "As asked"} if op == "update_database" else {
        "changes": [{"op": "set_title", "title": "As asked"}]}

    answer = named._call(daemon, op, **title)

    assert answer["ok"] is True, answer
    assert "".join(t["plain_text"] for t in TITLED[op](fake)) == "As asked"
    assert _refreshed(daemon) == {P1}
