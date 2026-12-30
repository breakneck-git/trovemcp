"""The kept body of a page after a write that changes what it says of a page or a database
under it: the title of either, set on the collection of the database too, and a database
made, sent to the trash or brought back.

The body of a page names each page and database under it, by its title in the version of the
body, by its id in the markdown. No pass of the sync finds the body changed by such a write,
so the write queues it to be read anew, as one that moves a page does
(`test_body_above_page.py`, whose helpers and daemon these are).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import pytest
from daemon import DS_OTHER, P1, Daemon, text
from fake_notion import FakeNotion, database_of
from test_body_above_page import (  # noqa: F401 - two of them fixtures
    BLOCKS_MAX,
    UNDER,
    _blocks_read,
    _daemon,
    _killed,
    _listed,
    _nested,
    _read_under,
    _refreshed,
    _restarted,
    _short_of_time,
    daemon,
    daemons,
)
from test_conflict_body_copy import _keep, _queue
from test_server_write import CALLER, Session, _config, _payload, _session
from test_write_admin import stored_hash
from test_write_stopped import _row

BASE = database_of(DS_OTHER)  # the database of `other_db`, under P1 here
RENAMES = ("update_page", "update_database", "update_schema")
OPS = (*RENAMES, "trash_database", "restore_database", "create_database")
# Not create_database: a database is made under a page alone.
IN_BLOCKS = OPS[:5]
REQUEST = {
    "update_page": ("PATCH", f"/v1/pages/{UNDER}$"),
    "update_schema": ("PATCH", f"/v1/data_sources/{DS_OTHER}$"),
    "create_database": ("POST", "/v1/databases$"),
    **dict.fromkeys(("update_database", "trash_database", "restore_database"),
                    ("PATCH", f"/v1/databases/{BASE}$")),
}


def _call(d: Daemon, op: str, **more: object) -> dict:
    asked: dict[str, dict] = {
        "update_page": {"page_id": UNDER, "properties": {"title": "Renamed"}},
        "update_database": {"collection": "other_db", "title": "Renamed"},
        "update_schema": {"collection": "other_db",
                          "changes": [{"op": "set_title", "title": "Renamed"}]},
        "trash_database": {"collection": "other_db"},
        "restore_database": {"collection": "other_db"},
        "create_database": {"parent": {"page_id": P1}, "title": "New",
                            "properties": {"Name": {"title": {}}}}}
    if op == "update_page":
        more = {"expected_version": d.version(UNDER), **more}
    if op == "update_schema":
        more = {"expected_schema_hash": stored_hash(d, DS_OTHER), **more}
    return d.call(op=op, profile="whole", **{**asked[op], **more})


def _kept(d: Daemon, fake: FakeNotion, op: str, depth: int = 0) -> list[str]:
    """`UNDER` and `BASE` stand in the body of P1, in the innermost of `depth` blocks of it,
    and the sync keeps the bodies as they are before the write `op`, none queued. The ids
    of the blocks, the first first."""
    blocks = _nested(d, fake, depth) if depth else []
    fake.database(BASE)["parent"] = (
        {"type": "block_id", "block_id": blocks[-1]} if blocks
        else {"type": "page_id", "page_id": P1})
    if op == "restore_database":
        # The bodies of its rows are read first: in the trash they would be held as not read.
        _listed(fake)
        _keep(d)
        assert _call(d, "trash_database")["ok"] is True
    _listed(fake)
    _keep(d)
    d.mark = len(fake.requests)
    return blocks


@pytest.mark.parametrize("op", OPS)
def test_a_write_at_the_version_read_after_a_write_under_the_page_goes_through(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    _kept(daemon, fake, op)
    config = _config(daemon)
    config.write_text(config.read_text() + "\n[bodies]\nenabled = true\n")

    async def body(s: Session) -> None:
        async def version() -> str:
            return str(_payload(await s.call("read_body", page_id=P1))["body_version"])

        before = await version()
        answer = _call(daemon, op)
        assert answer["ok"] is True, answer
        _listed(fake)

        now = await version()

        assert now != before
        added = _payload(await s.call("append_body", page_id=P1, markdown="more",
                                      expected_body_version=now))
        assert added["ok"] is True, added

    _session(config, body, TROVE_PROFILE="whole", TROVE_CALLER=CALLER)


@pytest.mark.parametrize(("op", "depth"), [
    *((op, 0) for op in OPS), *((op, n) for op in IN_BLOCKS for n in (1, 2, BLOCKS_MAX))])
def test_a_write_queues_the_body_of_the_page_above(
    daemon: Daemon, fake: FakeNotion, op: str, depth: int  # noqa: F811
) -> None:
    """Where it is in a block of that body, found up the blocks, one read each."""
    blocks = _kept(daemon, fake, op, depth)

    answer = _call(daemon, op)

    assert answer["ok"] is True, answer
    assert _refreshed(daemon) == {P1}
    assert _blocks_read(daemon) == blocks[::-1]


@pytest.mark.parametrize(("op", "depth"), [
    *((op, 0) for op in OPS), *((op, 2) for op in IN_BLOCKS)])
def test_a_revert_queues_the_body_of_the_page_above(
    daemon: Daemon, fake: FakeNotion, op: str, depth: int  # noqa: F811
) -> None:
    _kept(daemon, fake, op, depth)
    done = _call(daemon, op)
    _listed(fake)
    _keep(daemon)

    back = daemon.revert(done["write_id"], profile="whole")

    assert back["ok"] is True, back
    assert _refreshed(daemon) == {P1}


@pytest.mark.parametrize("op", OPS)
def test_a_write_whose_outcome_is_not_known_queues_the_body_of_the_page_above(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    _kept(daemon, fake, op, 2 if op in IN_BLOCKS else 0)
    method, path = REQUEST[op]
    fake.fail(path, 503, times=1, method=method, applied=True)
    fake.slow(method, lambda: fake.fail(path, 500, times=9, method="GET"))

    answer = _call(daemon, op)

    assert answer["code"] == "outcome_unknown", answer
    assert _refreshed(daemon) == {P1}


@pytest.mark.parametrize("op", OPS)
def test_the_next_daemon_queues_the_body_above_a_killed_write(
    daemons: list[Daemon], short_dir: Path, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    """The row names the page before the request goes: Notion is not asked for it again."""
    d = daemons[0]
    _kept(d, fake, op, 2 if op in IN_BLOCKS else 0)
    write_id = _killed(d, fake, REQUEST[op][0], lambda: _call(d, op), written=True)
    fake.database(BASE)["in_trash"] = False  # the pass `Daemon` starts with reads it
    asked = len(fake.requests)

    d = _restarted(daemons, short_dir, fake)

    assert _row(d, write_id)["reason"] == "daemon_stopped"
    assert _refreshed(d) == {P1}
    assert not [p for _m, p, _b, _h in fake.requests[asked:] if p.startswith("/v1/blocks/")]


@pytest.mark.parametrize("op", OPS)
def test_a_write_that_wrote_nothing_queues_no_body(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    _kept(daemon, fake, op, 1 if op in IN_BLOCKS else 0)

    assert _call(daemon, op, dry_run=True)["ok"] is True
    assert _blocks_read(daemon) == []
    assert daemon.writes()[-1]["after_json"] is None  # it names no page above

    method, path = REQUEST[op]
    fake.fail(path, 400, times=1, method=method)
    refused = _call(daemon, op)
    assert refused["ok"] is False and refused["code"] != "outcome_unknown", refused
    assert _queue(daemon) == {}


# A write of a page or of a database that leaves its title as it is.
UNTITLED: dict[str, Callable[[Daemon], dict]] = {
    "the icon of a page": lambda d: _call(d, "update_page", properties={}, icon="🌵"),
    "the title of a page as it was": lambda d: _call(
        d, "update_page", properties={"title": "Under"}),
    "the title of a database as it was": lambda d: _call(
        d, "update_database", title="New database"),
    "the description of a database": lambda d: d.call(
        op="update_database", profile="whole", collection="other_db", description="Made up"),
}


@pytest.mark.parametrize("what", UNTITLED)
def test_a_write_that_leaves_the_title_queues_no_body_and_reads_no_block(
    daemon: Daemon, fake: FakeNotion, what: str  # noqa: F811
) -> None:
    _kept(daemon, fake, "update_page", 1)

    answer = UNTITLED[what](daemon)

    assert answer["ok"] is True, answer
    assert _refreshed(daemon) == set() and _blocks_read(daemon) == []
    back = daemon.revert(answer["write_id"], profile="whole")
    assert back["ok"] is True, back
    assert _refreshed(daemon) == set() and _blocks_read(daemon) == []


def _base_read(d: Daemon) -> int:
    """How many times `BASE` was read since the mark."""
    return d.since_mark().count(("GET", f"/v1/databases/{BASE}"))


# A change of the schema of a collection titled "Held" that leaves its title as it is.
UNTITLED_SCHEMA: dict[str, dict] = {
    "the title as it was": {"op": "set_title", "title": "Held"},
    "the icon": {"op": "set_icon", "icon": "🌵"},
}


@pytest.mark.parametrize("what", UNTITLED_SCHEMA)
def test_a_change_of_a_schema_that_leaves_the_title_reads_no_database(
    daemon: Daemon, fake: FakeNotion, what: str  # noqa: F811
) -> None:
    fake.source(DS_OTHER)["title"] = text("Held")
    _kept(daemon, fake, "update_schema")

    answer = _call(daemon, "update_schema", changes=[UNTITLED_SCHEMA[what]])

    assert answer["ok"] is True, answer
    back = daemon.revert(answer["write_id"], profile="whole")
    assert back["ok"] is True, back
    assert _refreshed(daemon) == set() and _base_read(daemon) == 0


def test_a_title_of_a_collection_costs_a_read_of_its_database_at_each_look(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """The first look, and the one that read makes due: the data source does not tell where
    its database stands."""
    _kept(daemon, fake, "update_schema")

    assert _call(daemon, "update_schema", dry_run=True)["ok"] is True
    assert _base_read(daemon) == 0
    assert _call(daemon, "update_schema")["ok"] is True
    assert _base_read(daemon) == 2


@pytest.mark.parametrize(("status", "wait"), [(429, "7"), (500, None), (404, None)])
def test_a_title_of_a_collection_is_set_where_its_database_is_not_read(
    daemon: Daemon, fake: FakeNotion, status: int, wait: str | None  # noqa: F811
) -> None:
    _kept(daemon, fake, "update_schema")
    fake.fail(f"/v1/databases/{BASE}$", status, times=1, method="GET", retry_after=wait)

    answer = _call(daemon, "update_schema")

    assert answer["ok"] is True, answer
    assert _refreshed(daemon) == set() and _base_read(daemon) == 1
    method, path = REQUEST["update_schema"]
    assert len([1 for m, p in daemon.since_mark() if m == method and re.search(path, p)]) == 1


def test_a_title_of_a_collection_reads_no_database_where_no_body_is_kept(
    short_dir: Path, fake: FakeNotion
) -> None:
    d = _daemon(short_dir, fake, bodies=False)
    try:
        assert _call(d, "update_schema")["ok"] is True

        assert _base_read(d) == 0
    finally:
        d.close()


@pytest.mark.parametrize("op", IN_BLOCKS)
def test_a_write_goes_on_where_the_block_does_not_tell_its_page(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    blocks = _kept(daemon, fake, op, 2)
    fake.fail(f"/v1/blocks/{blocks[-1]}$", 429, times=1, method="GET", retry_after="7")

    answer = _call(daemon, op)

    assert answer["ok"] is True, answer
    assert _refreshed(daemon) == set()
    assert _blocks_read(daemon) == blocks[-1:]
    method, path = REQUEST[op]
    assert len([1 for m, p in daemon.since_mark() if m == method and re.search(path, p)]) == 1


@pytest.mark.parametrize("op", [op for op in IN_BLOCKS if op != "restore_database"])
def test_a_write_or_its_revert_short_of_time_reads_no_block(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str  # noqa: F811
) -> None:
    _kept(daemon, fake, op, 1)
    _short_of_time(monkeypatch, 0)

    done = _call(daemon, op)

    assert done["ok"] is True, done
    assert daemon.revert(done["write_id"], profile="whole")["ok"] is True
    assert _refreshed(daemon) == set() and _blocks_read(daemon) == []


@pytest.mark.parametrize("reverted", [False, True], ids=["set_title", "its revert"])
def test_a_title_of_a_collection_set_short_of_time_reads_no_database(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, reverted: bool  # noqa: F811
) -> None:
    _kept(daemon, fake, "update_schema")
    done = _call(daemon, "update_schema") if reverted else {}
    _keep(daemon)
    daemon.mark = len(fake.requests)
    _short_of_time(monkeypatch, 0)

    answer = daemon.revert(done["write_id"], profile="whole") if reverted \
        else _call(daemon, "update_schema")

    assert answer["ok"] is True, answer
    assert _base_read(daemon) == 0 and _refreshed(daemon) == set()


def test_a_title_of_a_collection_reads_no_block_once_its_database_took_the_time(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    _kept(daemon, fake, "update_schema", 1)

    def slow() -> None:
        if fake.requests[-1][1] == f"/v1/databases/{BASE}":
            _short_of_time(monkeypatch, 0)

    fake.slow("GET", slow)

    answer = _call(daemon, "update_schema")

    assert answer["ok"] is True, answer
    assert _base_read(daemon) == 1 and _blocks_read(daemon) == []


# A parent of a data source, or of its database, that names no place.
NO_PLACE: dict[str, object] = {
    "none": None, "a text": "x", "no id": {"type": "database_id"},
    "a number": {"type": "database_id", "database_id": 7},
    "a block with no id": {"type": "block_id"},
}


@pytest.mark.parametrize("what", NO_PLACE)
@pytest.mark.parametrize("op", ["update_database", "trash_database"])
def test_a_database_whose_place_is_not_told_is_written(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str,  # noqa: F811
    what: str,
) -> None:
    _kept(daemon, fake, op)
    _read_under(monkeypatch, fake, NO_PLACE[what], f"/v1/databases/{BASE}")

    answer = _call(daemon, op)

    assert answer["ok"] is True, answer
    assert _refreshed(daemon) == set()


@pytest.mark.parametrize("what", NO_PLACE)
@pytest.mark.parametrize("whose", [f"data_sources/{DS_OTHER}", f"databases/{BASE}"])
def test_a_title_of_a_collection_is_set_where_its_place_is_not_told(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, whose: str,  # noqa: F811
    what: str,
) -> None:
    _kept(daemon, fake, "update_schema")
    _read_under(monkeypatch, fake, NO_PLACE[what], f"/v1/{whose}")

    answer = _call(daemon, "update_schema")

    assert answer["ok"] is True, answer
    assert _refreshed(daemon) == set()
