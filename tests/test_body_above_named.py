"""The kept body of a page after a write that changes what it says of a page or a database
under it: the title of either, and a database made, sent to the trash or brought back.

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
from daemon import DS_OTHER, P1, Daemon
from fake_notion import FakeNotion, database_of
from test_body_above_page import (  # noqa: F401 - two of them fixtures
    UNDER,
    _blocks_read,
    _killed,
    _listed,
    _nested,
    _refreshed,
    _restarted,
    daemon,
    daemons,
)
from test_conflict_body_copy import _keep, _queue
from test_server_write import CALLER, Session, _config, _payload, _session
from test_write_stopped import _row

from trove.sync.write_area import MAX_DEPTH

BASE = database_of(DS_OTHER)  # the database of `other_db`, under P1 here
RENAMES = ("update_page", "update_database")
OPS = (*RENAMES, "trash_database", "restore_database", "create_database")
# Not create_database: a database is made under a page alone.
IN_BLOCKS = OPS[:4]
REQUEST = {
    "update_page": ("PATCH", f"/v1/pages/{UNDER}$"),
    "create_database": ("POST", "/v1/databases$"),
    **dict.fromkeys(("update_database", "trash_database", "restore_database"),
                    ("PATCH", f"/v1/databases/{BASE}$")),
}


def _call(d: Daemon, op: str, **more: object) -> dict:
    asked: dict[str, dict] = {
        "update_page": {"page_id": UNDER, "properties": {"title": "Renamed"}},
        "update_database": {"collection": "other_db", "title": "Renamed"},
        "trash_database": {"collection": "other_db"},
        "restore_database": {"collection": "other_db"},
        "create_database": {"parent": {"page_id": P1}, "title": "New",
                            "properties": {"Name": {"title": {}}}}}
    if op == "update_page":
        more = {"expected_version": d.version(UNDER), **more}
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
    *((op, 0) for op in OPS), *((op, n) for op in IN_BLOCKS for n in (1, 2, MAX_DEPTH))])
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
