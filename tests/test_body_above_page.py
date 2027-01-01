"""The kept body of a page after a write of the page under it: `trash_page`,
`restore_page`, `move_page` and `create_page`, their reverts, one whose outcome is not
known, and one its daemon was stopped in; where the page stands in a block of that body; and
where Notion still fills that body from a template.

The body of a page names each page under it. Notion marks the page above edited when a page
is made under it, and not when one goes to the trash, comes back or is moved (seen live):
no pass of the sync finds the body changed, so the write queues it to be read anew.

The server is a real process over stdio, the daemon that of `daemon.py`, the bodies read
by the sync's own worker; Notion is the fake on 127.0.0.1. Every id and text is invented.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from daemon import MAIN, NOW, P1, P2, PROFILES, Daemon, page_id, text
from fake_notion import FakeNotion
from support import aged
from test_body import block, other
from test_conflict_body_copy import _drain, _keep, _queue
from test_replace_body import _worker
from test_server_write import CALLER, Session, _config, _payload, _session
from test_write_stopped import _row, _stopped

from trove import body_search, db, sources, write_protocol
from trove.flatten import page_parent
from trove.notion import REQUEST_S
from trove.settings import BodySettings
from trove.sync import bodies, body_queue, outside, page_values, passes
from trove.sync.write_journal import LANDED_THEN_FAILED
from trove.version import canonical_json

UNDER = page_id(501)  # a page under P1
AWAY = page_id(502)  # a page at the top of the workspace
OPS = ("trash_page", "restore_page", "move_page", "create_page")
# The pages above whose bodies each write changes.
ABOVE = {"trash_page": {P1}, "restore_page": {P1}, "move_page": {P1, P2}, "create_page": {P1}}
REQUEST = {
    "trash_page": ("PATCH", f"/v1/pages/{UNDER}$"),
    "restore_page": ("PATCH", f"/v1/pages/{UNDER}$"),
    "move_page": ("POST", f"/v1/pages/{UNDER}/move$"),
    "create_page": ("POST", "/v1/pages$"),
}


def _daemon(root: Path, fake: FakeNotion, *, bodies: bool = True) -> Daemon:
    d = Daemon(root, fake, bodies=bodies)
    d.profiles_path.write_text(PROFILES + '\n[profiles.whole]\nadmin = ["*"]\n')
    return d


@pytest.fixture
def daemons(short_dir: Path, fake: FakeNotion) -> Iterator[list[Daemon]]:
    """The daemons started on one database, the last one live. Trove holds `UNDER` where
    Notion has it, under P1."""
    for pid, title, parent in (
            (UNDER, "Under", {"type": "page_id", "page_id": P1}),
            (AWAY, "Away", {"type": "workspace", "workspace": True})):
        fake.put_loose_page({"id": pid, "last_edited_time": NOW, "properties": {"title": {
            "id": "title", "type": "title", "title": text(title)}}}, parent)
    started = [_daemon(short_dir, fake)]
    d = started[0]
    pages = sources.named(d.conn, d.settings, db.PAGES)
    assert pages is not None
    outside.outside_pass(d.conn, d.client, d.settings, pages, NOW)
    yield started
    started[-1].close()


@pytest.fixture
def daemon(daemons: list[Daemon]) -> Daemon:
    return daemons[0]


def _listed(fake: FakeNotion) -> None:
    """The bodies of P1 and P2, and each block that holds one, name the pages and the
    databases under them that are not in the trash, by their titles, as Notion lists them."""
    held: list[tuple[str, dict, list[dict]]] = [("child_page", page, next(
        (p["title"] for p in page["properties"].values() if p["type"] == "title"), []))
        for page in fake._pages.values()]
    held += [("child_database", base, base["title"]) for base in fake._databases.values()]
    blocks = {one["parent"].get("block_id") for _kind, one, _title in held} - {None}
    for above in (P1, P2, *blocks):
        kept = [b for b in fake._children.get(above, [])
                if b["type"] not in ("child_page", "child_database")]
        fake.put_children(above, [*(kept or [block("paragraph", "said")]), *(
            {**other(kind, {"title": "".join(part["plain_text"] for part in title)}),
             "id": one["id"], "has_children": False}
            for kind, one, title in held
            if above in (one["parent"].get("page_id"), one["parent"].get("block_id"))
            and not one["in_trash"])])


def _nested(d: Daemon, fake: FakeNotion, depth: int) -> list[str]:
    """`UNDER` stands in the innermost of `depth` blocks, each in the one before, the first
    in the body of P1: there in Notion and in Trove. The ids of the blocks, the first first."""
    blocks = [{**other("toggle", {"rich_text": text("Open")}), "has_children": True}
              for _ in range(depth)]
    for holder, held in zip([P1, *(b["id"] for b in blocks)], blocks, strict=False):
        fake.put_children(holder, [held])
    parent = {"type": "block_id", "block_id": blocks[-1]["id"]}
    fake.set_parent(UNDER, parent)
    with d.conn:
        d.conn.execute("UPDATE pages SET parent_json = ? WHERE id = ?",
                       (canonical_json(page_parent(parent)), UNDER))
    return [b["id"] for b in blocks]


def _blocks_read(d: Daemon) -> list[str]:
    """The blocks read by their ids since the mark, in order: not `UNDER`, which a restore
    reads so for its own body."""
    return [path.rsplit("/", 1)[1] for method, path in d.since_mark()
            if method == "GET" and re.fullmatch(f"/v1/blocks/(?!{UNDER})[^/]+", path)]


def _call(d: Daemon, op: str, **more: object) -> dict:
    asked: dict[str, dict] = {
        "trash_page": {"page_id": UNDER}, "restore_page": {"page_id": UNDER},
        "move_page": {"page_id": UNDER, "parent": {"page_id": P2}},
        "create_page": {"parent": {"page_id": P1}, "properties": {"title": "New"}}}
    return d.call(op=op, profile="whole", **asked[op], **more)


def _kept(d: Daemon, fake: FakeNotion, op: str) -> None:
    """The sync keeps the bodies as they are before the write `op`, none queued."""
    if op == "restore_page":
        assert _call(d, "trash_page")["ok"] is True
    _listed(fake)
    _keep(d)


def _refreshed(d: Daemon) -> set[str]:
    return {pid for pid, q in _queue(d).items() if q["reason"] == "refresh"}


@pytest.mark.parametrize("op", OPS)
def test_read_body_of_the_page_above_gives_the_pages_under_it_as_they_are(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    _kept(daemon, fake, op)
    config = _config(daemon)
    config.write_text(config.read_text() + "\n[bodies]\nenabled = true\n")

    async def body(s: Session) -> None:
        async def named(above: str) -> tuple[str, bool]:
            answer = _payload(await s.call("read_body", page_id=above))
            return answer["source"], f"child_page {moved}" in answer["markdown"]

        moved = UNDER
        assert await named(P1) == ("db", op != "restore_page")
        assert await named(P2) == ("db", False)
        answer = _call(daemon, op)
        assert answer["ok"] is True, answer
        moved = answer.get("id", UNDER)
        _listed(fake)
        there = {P1: op in ("restore_page", "create_page"), P2: op == "move_page"}

        for above in ABOVE[op]:
            assert await named(above) == ("live", there[above])
        _drain(daemon)
        for above in (P1, P2):
            assert await named(above) == ("db", there[above])

    _session(config, body, TROVE_PROFILE="whole", TROVE_CALLER=CALLER)


@pytest.mark.parametrize("op", OPS)
def test_a_revert_queues_the_bodies_above_as_the_write_did(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    _kept(daemon, fake, op)
    done = _call(daemon, op)
    _listed(fake)
    _keep(daemon)

    back = daemon.revert(done["write_id"], profile="whole")

    assert back["ok"] is True, back
    assert _refreshed(daemon) == ABOVE[op]


@pytest.mark.parametrize("op", OPS)
def test_a_write_whose_outcome_is_not_known_queues_the_bodies_above(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    """Its request may have landed: the answer is lost, and so is the look after it."""
    _kept(daemon, fake, op)
    method, path = REQUEST[op]
    fake.fail(path, 503, times=1, method=method, applied=True)
    fake.slow(method, lambda: fake.fail(f"/v1/pages/{UNDER}$", 500, times=9, method="GET"))

    answer = _call(daemon, op)

    assert answer["code"] == "outcome_unknown", answer
    assert _refreshed(daemon) == ABOVE[op]


@pytest.mark.parametrize("op", OPS)
def test_a_write_that_wrote_nothing_queues_no_body(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    _kept(daemon, fake, op)
    method, path = REQUEST[op]

    assert _call(daemon, op, dry_run=True)["ok"] is True
    fake.fail(path, 400, times=1, method=method)
    refused = _call(daemon, op)

    assert refused["ok"] is False and refused["code"] != "outcome_unknown", refused
    assert _queue(daemon) == {}
    assert daemon.writes()[-2]["after_json"] is None  # the dry run names no page above


def _refused(d: Daemon, fake: FakeNotion) -> None:
    fake.fail(REQUEST["trash_page"][1], 400, times=1, method="PATCH")
    assert _call(d, "trash_page")["code"] == "notion_error"


def _lost(d: Daemon, fake: FakeNotion) -> None:
    fake.fail(REQUEST["trash_page"][1], 503, times=1, method="PATCH", applied=True)
    fake.slow("PATCH", lambda: fake.fail(f"/v1/pages/{UNDER}$", 500, times=9, method="GET"))
    assert _call(d, "trash_page")["code"] == "outcome_unknown"


def _under_way(d: Daemon, fake: FakeNotion) -> None:
    _killed(d, fake, "PATCH", lambda: _call(d, "trash_page"), written=False)


@pytest.mark.parametrize(("state", "end"), [
    ("failed", _refused), ("unknown", _lost), ("pending", _under_way)])
def test_list_writes_does_not_name_the_pages_above(
    daemon: Daemon, fake: FakeNotion, state: str, end: Callable[[Daemon, FakeNotion], None]
) -> None:
    """The profile that reads the journal may hold no right to them."""
    _kept(daemon, fake, "trash_page")
    end(daemon, fake)
    held = daemon.writes()[-1]
    assert held["state"] == state and P1 in held["after_json"], held

    async def body(s: Session) -> None:
        for asked in ({}, {"id": held["id"]}):
            (row,) = _payload(await s.call("list_writes", **asked))["writes"]
            assert row["id"] == held["id"] and row["after"] is None, row

    _session(_config(daemon), body, TROVE_PROFILE="whole", TROVE_CALLER=CALLER)


@pytest.mark.parametrize("held, told", [
    ({"template": None}, None),
    ({"template": None, "example_key": 1}, {"example_key": 1}),
    ({"template": None, "above": [P1]}, None),
    ({"template": {"type": "default"}}, {"template": {"type": "default"}}),
], ids=["alone", "beside another", "beside the pages above", "a template"])
def test_list_writes_does_not_say_that_a_page_was_made_from_no_template(
    daemon: Daemon, held: dict, told: dict | None
) -> None:
    """The row says so for the sync alone, from before the request."""
    with daemon.conn:
        daemon.conn.execute(
            "INSERT INTO writes(created_at, profile, op, target_kind, target_id, state, "
            "after_json, caller) VALUES (?, 'whole', 'create_page', 'page', ?, 'failed', ?, ?)",
            (db.utc_now(), UNDER, canonical_json(held), CALLER))

    async def body(s: Session) -> None:
        (row,) = _payload(await s.call("list_writes"))["writes"]
        assert row["after"] == told, row

    _session(_config(daemon), body, TROVE_PROFILE="whole", TROVE_CALLER=CALLER)


def test_list_writes_takes_the_pages_above_out_of_after_alone(
    daemon: Daemon, fake: FakeNotion
) -> None:
    held = {"above": [P1]}
    with daemon.conn:
        daemon.conn.execute(
            "INSERT INTO writes(created_at, profile, op, target_kind, target_id, state, "
            "before_json, after_json, caller) VALUES (?, 'whole', 'trash_page', 'page', ?, "
            "'done', ?, ?, ?)",
            (db.utc_now(), UNDER, canonical_json(held), canonical_json(["above"]), CALLER))

    async def body(s: Session) -> None:
        (row,) = _payload(await s.call("list_writes"))["writes"]
        assert (row["before"], row["after"]) == (held, ["above"]), row

    _session(_config(daemon), body, TROVE_PROFILE="whole", TROVE_CALLER=CALLER)


@pytest.mark.parametrize("op", OPS)
def test_a_page_above_whose_body_is_not_kept_is_not_queued(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    _kept(daemon, fake, op)
    with daemon.conn:
        daemon.conn.execute("DELETE FROM bodies")

    assert _call(daemon, op)["ok"] is True

    assert not ABOVE[op] & set(_queue(daemon))


def test_a_page_moved_from_the_top_of_the_workspace_queues_the_one_it_goes_under(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _kept(daemon, fake, "move_page")

    answer = daemon.call(op="move_page", profile="whole", page_id=AWAY,
                         parent={"page_id": P2})

    assert answer["ok"] is True, answer
    assert _refreshed(daemon) == {P2}


def test_a_trash_made_again_leaves_the_queue_as_it_was(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _kept(daemon, fake, "trash_page")
    _call(daemon, "trash_page")
    once = _queue(daemon)

    _call(daemon, "trash_page")

    again = _queue(daemon)
    for queued in (once, again):
        queued[P1].pop("queued_at")
    assert again == once


def _killed(d: Daemon, fake: FakeNotion, method: str, write: Callable[[], dict],
            written: bool) -> int:
    """A `write` as a daemon killed once Notion took its request, sent by `method`, leaves it:
    the row as it was when the request went, nothing queued. The page is in Trove as the
    write left it, or, not `written`, as it was."""
    held, sent = d.row(UNDER), []
    fake.slow(method, lambda: sent.append(d.writes()[-1]))
    write_id = _stopped(d, write())
    fake.slow(method, lambda: None)
    with d.conn:
        d.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                       (sent[0]["after_json"], write_id))
        if not written:
            d.conn.execute("UPDATE pages SET parent_json = ?, gone_at = ? WHERE id = ?",
                           (held["parent_json"], held["gone_at"], UNDER))
        d.conn.execute("DELETE FROM body_queue")
    return write_id


# Not create_page: Notion marks the page above edited itself, and a pass finds it.
@pytest.mark.parametrize("written", [False, True])
@pytest.mark.parametrize("op", OPS[:3])
def test_the_bodies_above_a_killed_write_are_queued_as_the_next_daemon_starts(
    daemons: list[Daemon], short_dir: Path, fake: FakeNotion, op: str, written: bool
) -> None:
    d = daemons[0]
    _kept(d, fake, op)
    write_id = _killed(d, fake, REQUEST[op][0], lambda: _call(d, op), written)

    d = _restarted(daemons, short_dir, fake)

    assert _row(d, write_id)["reason"] == "daemon_stopped"
    assert _refreshed(d) == ABOVE[op]


def test_the_body_above_a_killed_revert_is_queued_as_the_next_daemon_starts(
    daemons: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    d = daemons[0]
    _kept(d, fake, "trash_page")
    done = _call(d, "trash_page")
    _listed(fake)
    _keep(d)
    _killed(d, fake, "PATCH", lambda: d.revert(done["write_id"], profile="whole"), False)

    d = _restarted(daemons, short_dir, fake)

    assert P1 in _refreshed(d)


# What the `after_json` of a row holds, and whether it names P1 as a page above.
SPOILED = {
    "no JSON": ("{oops", False), "nothing": ("", False), "a text": ('"x"', False),
    "a list": ("[1]", False), "a number of pages": ('{"above": 5}', False),
    "a text of pages": (f'{{"above": "{P1}"}}', False),
    "a page that is an object": ('{"above": [{"a": 1}]}', False),
    "a page beside a number": (f'{{"above": [7, "{P1}"]}}', True),
    "a page of no id": (f'{{"above": ["", "no id", "{P1}"]}}', True),
    "half a character": (f'{{"above": ["\\ud800", "{P1}"]}}', False),
    "lists without end": ("[" * 200_000, False),
}


@pytest.mark.parametrize("what", SPOILED)
def test_a_daemon_starts_on_a_stopped_write_whose_row_it_cannot_read(
    daemons: list[Daemon], short_dir: Path, fake: FakeNotion, what: str
) -> None:
    """It ends that row and those after it as any other."""
    after, named = SPOILED[what]
    d = daemons[0]
    _kept(d, fake, "trash_page")
    with d.conn:
        for held in (after, canonical_json({"above": [P2]})):
            d.conn.execute(
                "INSERT INTO writes(created_at, profile, op, target_kind, target_id, state, "
                "after_json, caller) VALUES (?, 'whole', 'trash_page', 'page', ?, 'pending', "
                "?, 'c')", (db.utc_now(), UNDER, held))

    d = _restarted(daemons, short_dir, fake)

    assert [r["state"] for r in d.writes()[-2:]] == ["unknown", "unknown"]
    assert _refreshed(d) == ({P1, P2} if named else {P2})


def _edited(d: Daemon, fake: FakeNotion) -> None:
    """A pass of the sync finds P1 edited, as Notion marks it by the template itself: in a
    minute that is over, so that no read is made again for that alone (`same_minute`)."""
    edited = db.stamp(db.now_utc() - timedelta(minutes=2))
    fake.page(P1)["last_edited_time"] = edited
    passes.full_pass(d.conn, d.client, d.settings, MAIN, db.utc_now())
    assert d.row(P1)["last_edited_time"] == edited


def _done(answer: dict) -> None:
    assert answer["ok"] is True, answer


def _updated(d: Daemon, fake: FakeNotion) -> None:
    _done(d.call(op="update_page", profile="whole", page_id=P1, expected_version=d.version(P1),
                 properties={"Amount": 42}))


def _updated_and_edited(d: Daemon, fake: FakeNotion) -> None:
    _updated(d, fake)
    _edited(d, fake)


# What comes while Notion fills the body of P1 from a template: a write of the page under it,
# of that body or of the page itself, a pass, or both.
MEANWHILE: dict[str, Callable[[Daemon, FakeNotion], None]] = {
    "trash_page": lambda d, _fake: _done(_call(d, "trash_page")),
    "append_body": lambda d, _fake: _done(d.call(
        op="append_body", profile="whole", page_id=P1, markdown="more",
        expected_body_version=d.read_ok()["body_version"])),
    "update_page": _updated,
    "a pass": _edited,
    "update_page and a pass": _updated_and_edited,
}


@pytest.mark.parametrize("op", MEANWHILE)
def test_a_body_notion_fills_from_a_template_is_read_once_filled_whatever_is_written_meanwhile(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    """The page is marked edited by the request that applies the template: read before Notion
    has filled it, the copy would stay as it was then until the weekly sweep."""
    _kept(daemon, fake, "trash_page")
    config = _config(daemon)
    config.write_text(config.read_text() + "\n[bodies]\nenabled = true\n")
    done = daemon.call(op="apply_template", profile="whole", page_id=P1, template="default")
    assert done["ok"] is True, done
    MEANWHILE[op](daemon, fake)
    worker, ahead = _ahead(daemon)

    worker.drain(30, threading.Event())

    async def unfilled(s: Session) -> None:
        answer = _payload(await s.call("read_body", page_id=P1))
        assert answer["source"] == "live", answer

    _session(config, unfilled, TROVE_PROFILE="whole", TROVE_CALLER=CALLER)
    fake._children[P1].append(block("paragraph", "FILLED"))
    ahead[0] = 61
    worker.drain(30, threading.Event())
    kept = daemon.conn.execute("SELECT markdown FROM bodies WHERE page_id = ?", (P1,)).fetchone()
    assert "FILLED" in kept[0]
    assert "refresh" not in {q["reason"] for q in _queue(daemon).values()}


def _ahead(d: Daemon) -> tuple[bodies.Worker, list[float]]:
    """The sync's reader of bodies, and the seconds its clock is ahead of the host's."""
    ahead = [0.0]
    worker = aged(bodies.Worker(
        d.conn, d.client, replace(d.settings, bodies=BodySettings(enabled=True, rpm=600)),
        lambda: datetime.now(UTC) + timedelta(seconds=ahead[0])))
    worker.start()
    return worker, ahead


def _held(d: Daemon) -> str:
    """The sync's copy of the body of P1."""
    return str(d.conn.execute(
        "SELECT markdown FROM bodies WHERE page_id = ?", (P1,)).fetchone()[0])


def test_a_body_queued_before_its_template_is_read_once_filled(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The queuing there already waits for nothing: the template gives it its wait."""
    _kept(daemon, fake, "trash_page")
    _done(_call(daemon, "trash_page"))
    assert _refreshed(daemon) == {P1}
    worker, ahead = _ahead(daemon)
    _done(daemon.call(op="apply_template", profile="whole", page_id=P1, template="default"))

    worker.drain(30, threading.Event())
    fake._children[P1].append(block("paragraph", "FILLED"))
    ahead[0] = 61
    worker.drain(30, threading.Event())

    assert "FILLED" in _held(daemon), _queue(daemon)


def test_an_edit_during_the_read_of_a_filled_body_has_it_read_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page is queued as one that waits for its template still: the edit does not take
    that queuing over, and the read under way must not end it."""
    _kept(daemon, fake, "trash_page")
    worker, ahead = _ahead(daemon)
    _done(daemon.call(op="apply_template", profile="whole", page_id=P1, template="default"))
    ahead[0] = 61
    real, met = daemon.client.block_children, list[str]()

    def listed(block_id: str, **more: Any) -> dict:
        answer = real(block_id, **more)
        if block_id == P1 and not met:
            met.append(_queue(daemon)[P1]["reason"])
            fake._children[P1].append(block("paragraph", "SINCE"))
            _edited(daemon, fake)
        return answer

    monkeypatch.setattr(daemon.client, "block_children", listed)

    worker.drain(30, threading.Event())
    worker.drain(30, threading.Event())

    assert met == ["refresh"]
    assert "SINCE" in _held(daemon), _queue(daemon)


@pytest.mark.parametrize("op", MEANWHILE)
def test_a_wait_for_a_template_that_is_over_is_not_waited_again(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    _kept(daemon, fake, "trash_page")
    _done(daemon.call(op="apply_template", profile="whole", page_id=P1, template="default"))
    with daemon.conn:
        daemon.conn.execute("UPDATE body_queue SET not_before = ? WHERE page_id = ?",
                            (db.stamp(db.now_utc() - timedelta(seconds=1)), P1))
    fake._children[P1].append(block("paragraph", "FILLED"))

    MEANWHILE[op](daemon, fake)
    _drain(daemon)

    kept = daemon.conn.execute("SELECT markdown FROM bodies WHERE page_id = ?", (P1,)).fetchone()
    assert "FILLED" in kept[0]


@pytest.mark.parametrize("op, sends", [
    ("append_body", "append_block_children"), ("update_page", "patch_page")])
def test_a_body_whose_read_met_a_write_is_read_as_the_write_ends(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, sends: str
) -> None:
    """The wait of the read that met it is not that for a template: the end of the write
    ends it."""
    _kept(daemon, fake, "trash_page")
    copy = daemon.conn.execute("SELECT * FROM bodies WHERE page_id = ?", (P1,)).fetchone()
    fake._children[P1].append(block("paragraph", "SINCE"))
    with daemon.conn:
        body_queue.refresh(daemon.conn, P1, db.utc_now())
    worker = _worker(daemon)
    while body_search.building(daemon.conn):  # the build of the index waits for a call to end
        worker.drain(0, threading.Event())
    met: list[dict] = []
    real = getattr(daemon.client, sends)

    def send(*args: object, **kwargs: object) -> dict:
        worker.drain(60, threading.Event())
        met.append(_queue(daemon)[P1])
        return real(*args, **kwargs)

    monkeypatch.setattr(daemon.client, sends, send)

    MEANWHILE[op](daemon, fake)

    kept = daemon.conn.execute("SELECT * FROM bodies WHERE page_id = ?", (P1,)).fetchone()
    assert met[0]["not_before"] is not None and tuple(kept) == tuple(copy)
    worker.drain(60, threading.Event())
    kept = daemon.conn.execute("SELECT markdown FROM bodies WHERE page_id = ?", (P1,)).fetchone()
    assert "SINCE" in kept[0], _queue(daemon)


def _restarted(daemons: list[Daemon], root: Path, fake: FakeNotion) -> Daemon:
    daemons[-1].close()
    daemons.append(_daemon(root, fake))
    return daemons[-1]


@pytest.mark.parametrize("op", OPS)
def test_a_write_that_landed_and_broke_the_daemon_queues_the_bodies_above(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    _kept(daemon, fake, op)

    def broken(*args: object, **kwargs: object) -> None:
        raise KeyError("a bug")

    monkeypatch.setattr(page_values, "shown", broken)
    _call(daemon, op)

    row = daemon.writes()[-1]
    assert row["state"] == "failed" and row["reason"].startswith(LANDED_THEN_FAILED), row
    assert _refreshed(daemon) == ABOVE[op]


def test_a_row_ends_with_the_bodies_above_queued_or_not_at_all(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next start does both, whatever broke between them."""
    _kept(daemon, fake, "trash_page")

    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("killed here")

    with monkeypatch.context() as m:
        m.setattr(body_queue, "refresh", broken)
        _call(daemon, "trash_page")
    assert daemon.writes()[-1]["state"] == "pending"

    daemon.service.open()

    assert daemon.writes()[-1]["state"] == "unknown"
    assert _refreshed(daemon) == {P1}


# -- a page in a block of the body above ------------------------------------------------

# How many blocks up the page is looked for, as the README says: a number here, not the
# constant of the code, so that a change of it is seen.
BLOCKS_MAX = 16
# Not create_page: a page is made under a page alone.
IN_BLOCKS = OPS[:3]


# A toggle; a column, which stands in the list of its columns.
@pytest.mark.parametrize("depth", [1, 2, BLOCKS_MAX])
@pytest.mark.parametrize("op", IN_BLOCKS)
def test_a_write_of_a_page_in_a_block_queues_the_body_the_block_is_in(
    daemon: Daemon, fake: FakeNotion, op: str, depth: int
) -> None:
    """Found up the blocks, one read each, and none of a page."""
    blocks = _nested(daemon, fake, depth)
    _kept(daemon, fake, op)
    daemon.mark = len(fake.requests)

    answer = _call(daemon, op)

    assert answer["ok"] is True, answer
    assert _refreshed(daemon) == ABOVE[op]
    assert _blocks_read(daemon) == blocks[::-1]


@pytest.mark.parametrize("op", IN_BLOCKS[:2])
def test_a_revert_of_a_page_in_a_block_queues_the_body_the_block_is_in(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    _nested(daemon, fake, 2)
    _kept(daemon, fake, op)
    done = _call(daemon, op)
    _listed(fake)
    _keep(daemon)

    back = daemon.revert(done["write_id"], profile="whole")

    assert back["ok"] is True, back
    assert _refreshed(daemon) == {P1}


@pytest.mark.parametrize("op", IN_BLOCKS)
def test_a_write_of_a_page_in_a_block_with_no_known_outcome_queues_the_body_above(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    _nested(daemon, fake, 2)
    _kept(daemon, fake, op)
    method, path = REQUEST[op]
    fake.fail(path, 503, times=1, method=method, applied=True)
    fake.slow(method, lambda: fake.fail(f"/v1/pages/{UNDER}$", 500, times=9, method="GET"))

    answer = _call(daemon, op)

    assert answer["code"] == "outcome_unknown", answer
    assert _refreshed(daemon) == ABOVE[op]


@pytest.mark.parametrize("written", [False, True])
@pytest.mark.parametrize("op", IN_BLOCKS)
def test_the_next_daemon_queues_the_body_above_a_killed_write_of_a_page_in_a_block(
    daemons: list[Daemon], short_dir: Path, fake: FakeNotion, op: str, written: bool
) -> None:
    """The row names the page before the request goes: Notion is not asked for it again."""
    d = daemons[0]
    _nested(d, fake, 2)
    _kept(d, fake, op)
    _killed(d, fake, REQUEST[op][0], lambda: _call(d, op), written)
    asked = len(fake.requests)

    d = _restarted(daemons, short_dir, fake)

    assert _refreshed(d) == ABOVE[op]
    assert not [p for _m, p, _b, _h in fake.requests[asked:] if p.startswith("/v1/blocks/")]


def _trashed(fake: FakeNotion, blocks: list[str]) -> None:
    fake._children[P1][0]["in_trash"] = True


def _failing(status: int, wait: str | None = None) -> Callable[[FakeNotion, list[str]], None]:
    def fail(fake: FakeNotion, blocks: list[str]) -> None:
        fake.fail(f"/v1/blocks/{blocks[-1]}$", status, times=1, method="GET", retry_after=wait)
    return fail


# How the blocks do not tell the page, and how many of the two are read.
UNTOLD: dict[str, tuple[Callable[[FakeNotion, list[str]], None], int]] = {
    "in the trash": (_trashed, 2),
    "not shared": (_failing(404), 1),
    "limited": (_failing(429, "7"), 1),
    "failing": (_failing(503), 1),
}


@pytest.mark.parametrize("why", UNTOLD)
@pytest.mark.parametrize("op", IN_BLOCKS)
def test_a_write_goes_on_where_the_block_does_not_tell_its_page(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, why: str
) -> None:
    """Nothing is asked twice for it, nor waited for."""
    blocks = _nested(daemon, fake, 2)
    _kept(daemon, fake, op)
    spoil, reads = UNTOLD[why]
    spoil(fake, blocks)
    daemon.mark = len(fake.requests)
    waited: list[float] = []
    monkeypatch.setattr(daemon.client, "_sleep", waited.append)

    answer = _call(daemon, op)

    assert answer["ok"] is True, answer
    assert _refreshed(daemon) == ABOVE[op] - {P1}
    assert len(_blocks_read(daemon)) == reads
    assert not [s for s in waited if s > 0.1]  # the pace of the requests apart
    method, path = REQUEST[op]
    assert len([1 for m, p in daemon.since_mark() if m == method and re.search(path, p)]) == 1


# A parent of a block that names no page, as Notion never gave one yet but for a database.
NO_PAGE: dict[str, object] = {
    "none": None, "a text": "x", "a kind of a list": {"type": []}, "an unknown kind":
    {"type": "novel", "novel": P2}, "a page with no id": {"type": "page_id"},
    "a page by a number": {"type": "page_id", "page_id": 7},
    "a page by an empty text": {"type": "page_id", "page_id": ""},
    "a page by a text of no id": {"type": "page_id", "page_id": "x"},
    "a block with no id": {"type": "block_id"},
    "a database": {"type": "database_id", "database_id": page_id(9)},
}


def _read_under(monkeypatch: pytest.MonkeyPatch, fake: FakeNotion, parent: object,
                path_regex: str = "/v1/blocks/[^/]+") -> None:
    """What is read by such a path, each block by its id, says it is under `parent`."""
    route = fake._route

    def answered(method: str, path: str, query: str, body: object) -> tuple[int, dict]:
        status, payload = route(method, path, query, body)
        if method == "GET" and re.fullmatch(path_regex, path):
            payload = {**payload, "parent": parent}
        return status, payload

    monkeypatch.setattr(fake, "_route", answered)


@pytest.mark.parametrize("what", NO_PAGE)
@pytest.mark.parametrize("op", IN_BLOCKS)
def test_a_write_goes_on_where_the_parent_of_the_block_names_no_page(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, what: str
) -> None:
    """Nor does its row name one."""
    _nested(daemon, fake, 1)
    _kept(daemon, fake, op)
    _read_under(monkeypatch, fake, NO_PAGE[what])
    sent: list[dict] = []
    fake.slow(REQUEST[op][0], lambda: sent.append(daemon.writes()[-1]))

    answer = _call(daemon, op)

    assert answer["ok"] is True, answer
    assert _refreshed(daemon) == ABOVE[op] - {P1}
    named = json.loads(sent[0]["after_json"] or "{}").get("above", [])
    assert set(named) == ABOVE[op] - {P1}


@pytest.mark.parametrize("what", NO_PAGE)
def test_a_block_whose_parent_names_no_page_puts_its_page_in_no_area(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    _nested(daemon, fake, 1)
    daemon.profiles_path.write_text(
        PROFILES + f'\n[profiles.whole]\nadmin = ["page:{P1}"]\n')
    assert _call(daemon, "trash_page", dry_run=True)["ok"] is True
    _read_under(monkeypatch, fake, NO_PAGE[what])

    assert _call(daemon, "trash_page")["code"] == "forbidden"


@pytest.mark.parametrize("op", IN_BLOCKS)
def test_a_stop_while_the_blocks_are_read_ends_the_write_as_a_stop(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    _nested(daemon, fake, 2)
    _kept(daemon, fake, op)
    daemon.mark = len(fake.requests)
    stop = daemon.client._stop = threading.Event()
    fake.slow("GET", lambda: stop.set() if _blocks_read(daemon) else None)

    answer = _call(daemon, op)

    assert answer["code"] == "sync_down" and "stopping" in answer["error"], answer
    assert daemon.sent() == []
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"]) == ("failed", "sync_down"), row


def test_a_trash_at_another_version_reads_no_block(daemon: Daemon, fake: FakeNotion) -> None:
    _nested(daemon, fake, 1)
    _kept(daemon, fake, "trash_page")
    daemon.mark = len(fake.requests)

    answer = _call(daemon, "trash_page", expected_version="0" * 16)

    assert answer["code"] == "version_conflict", answer
    assert _blocks_read(daemon) == []


def test_a_revert_stopped_by_an_icon_set_since_reads_no_block(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _nested(daemon, fake, 1)
    _kept(daemon, fake, "restore_page")
    done = _call(daemon, "restore_page")
    assert done["ok"] is True, done
    fake.page(UNDER)["icon"] = {"type": "emoji", "emoji": "\N{CACTUS}"}
    daemon.mark = len(fake.requests)

    answer = daemon.revert(done["write_id"], profile="whole")

    assert answer["code"] == "version_conflict" and "icon" in answer["error"], answer
    assert _blocks_read(daemon) == []


def test_a_page_deeper_in_blocks_than_is_followed_queues_no_body(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _nested(daemon, fake, BLOCKS_MAX + 1)
    _kept(daemon, fake, "trash_page")
    daemon.mark = len(fake.requests)

    assert _call(daemon, "trash_page")["ok"] is True

    assert _refreshed(daemon) == set()
    assert len(_blocks_read(daemon)) == BLOCKS_MAX


def _short_of_time(monkeypatch: pytest.MonkeyPatch, left: float) -> None:
    """A call that comes now has `left` seconds over all that its requests may take."""
    monkeypatch.setattr(write_protocol, "ANSWER_TIMEOUT_S", write_protocol.CALL_SECONDS_MAX
                        + write_protocol.ANSWER_MARGIN_S + left)


# With no time left over, and with less than a read that hangs takes.
@pytest.mark.parametrize("left", [0, REQUEST_S - 1])
@pytest.mark.parametrize("op", IN_BLOCKS)
def test_a_call_short_of_time_does_not_read_the_blocks(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, left: float
) -> None:
    """The client waits for the write: what is left is for it."""
    _nested(daemon, fake, 1)
    _kept(daemon, fake, op)
    daemon.mark = len(fake.requests)
    _short_of_time(monkeypatch, left)

    assert _call(daemon, op)["ok"] is True

    assert _refreshed(daemon) == ABOVE[op] - {P1}
    assert _blocks_read(daemon) == []


@pytest.mark.parametrize("op", IN_BLOCKS[:2])
def test_a_revert_short_of_time_does_not_read_the_blocks(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    _nested(daemon, fake, 1)
    _kept(daemon, fake, op)
    done = _call(daemon, op)
    daemon.mark = len(fake.requests)
    _short_of_time(monkeypatch, 0)

    assert daemon.revert(done["write_id"], profile="whole")["ok"] is True

    assert _blocks_read(daemon) == []


@pytest.mark.parametrize("op", IN_BLOCKS)
def test_a_dry_run_reads_no_block(daemon: Daemon, fake: FakeNotion, op: str) -> None:
    _nested(daemon, fake, 1)
    _kept(daemon, fake, op)
    daemon.mark = len(fake.requests)

    assert _call(daemon, op, dry_run=True)["ok"] is True

    assert _queue(daemon) == {} and _blocks_read(daemon) == []
    assert daemon.writes()[-1]["after_json"] is None  # it names no page above


def test_a_sync_that_keeps_no_bodies_reads_no_block(short_dir: Path, fake: FakeNotion) -> None:
    fake.put_loose_page({"id": UNDER, "last_edited_time": NOW, "properties": {"title": {
        "id": "title", "type": "title", "title": text("Under")}}}, {"type": "page_id",
                                                                       "page_id": P1})
    d = _daemon(short_dir, fake, bodies=False)
    try:
        pages = sources.named(d.conn, d.settings, db.PAGES)
        assert pages is not None
        outside.outside_pass(d.conn, d.client, d.settings, pages, NOW)
        _nested(d, fake, 1)
        d.mark = len(fake.requests)

        assert _call(d, "trash_page")["ok"] is True

        assert _blocks_read(d) == []
    finally:
        d.close()


def test_a_page_in_a_block_of_a_body_not_kept_queues_none(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _nested(daemon, fake, 1)
    _kept(daemon, fake, "trash_page")
    with daemon.conn:
        daemon.conn.execute("DELETE FROM bodies")

    assert _call(daemon, "trash_page")["ok"] is True

    assert P1 not in _queue(daemon)
