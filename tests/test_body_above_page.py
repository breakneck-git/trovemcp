"""The kept body of a page after a write of the page under it: `trash_page`,
`restore_page`, `move_page` and `create_page`, their reverts, one whose outcome is not
known, and one its daemon was stopped in.

The body of a page names each page under it. Notion marks the page above edited when a page
is made under it, and not when one goes to the trash, comes back or is moved (seen live):
no pass of the sync finds the body changed, so the write queues it to be read anew.

The server is a real process over stdio, the daemon that of `daemon.py`, the bodies read
by the sync's own worker; Notion is the fake on 127.0.0.1. Every id and text is invented.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from daemon import NOW, P1, P2, PROFILES, Daemon, page_id, text
from fake_notion import FakeNotion
from test_body import block, other
from test_conflict_body_copy import _drain, _keep, _queue
from test_server_write import CALLER, Session, _config, _payload, _session
from test_write_stopped import _row, _stopped

from trove import db, sources
from trove.sync import body_queue, outside, page_values
from trove.sync.write_journal import LANDED_THEN_FAILED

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


def _daemon(root: Path, fake: FakeNotion) -> Daemon:
    d = Daemon(root, fake)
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
    """The bodies of P1 and P2 name the pages under them that are not in the trash, as
    Notion lists them."""
    for above in (P1, P2):
        fake.put_children(above, [block("paragraph", "said"), *(
            {**other("child_page", {"title": "Under"}), "id": pid, "has_children": False}
            for pid, page in fake._pages.items()
            if page["parent"].get("page_id") == above and not page["in_trash"])])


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
