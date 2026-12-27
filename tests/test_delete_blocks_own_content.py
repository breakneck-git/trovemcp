"""`delete_blocks` and a block whose content is not the page's body: a sub-page
(`child_page`) or a database (`child_database`). Sent to the trash, a block takes
them with it, at any depth: the call needs the level that trashes them — `delete`
for a page (`trash_page`), `admin` for a database (`trash_database`) — where the
page is, before the first request and before one sent again. Profile `editor` holds
`write` on `example_db`, `wide` `delete` too, `full` every level. Notion is the fake
on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest
from daemon import DS_OTHER, NOW, P1, PROFILES, Daemon, page_id, text
from fake_notion import FakeNotion
from test_append_body import priced
from test_body import block, other
from test_read_body import _put

from trove import db, profiles, sources
from trove.sync import body_read, outside, write_place
from trove.write_base import Refused

FULL = PROFILES + """
[profiles.full]
admin = ["example_db"]
"""
# Pages outside databases: the one written to, and two it may be under.
LOOSE, HERE, THERE = page_id(500), page_id(501), page_id(502)


@pytest.fixture(autouse=True)
def _profiles(daemon: Daemon) -> None:
    daemon.profiles_path.write_text(FULL)


def _delete(daemon: Daemon, block_ids: list[str], profile: str, pid: str = P1,
            **extra: object) -> dict:
    return daemon.call(op="delete_blocks", page_id=pid, block_ids=block_ids, profile=profile,
                       expected_body_version=daemon.read_ok(pid)["body_version"], **extra)


def _own(kind: str) -> dict:
    title = "Sub" if kind == "child_page" else "Inline"
    return {**other(kind, {"title": title}), "has_children": True}


def _folded(*inside: dict) -> dict:
    """A toggle that holds another, the blocks `inside` that one."""
    return block("toggle", "outer", children=[
        block("paragraph", "beside"), block("toggle", "inner", children=list(inside))])


def _assert_refused(daemon: Daemon, answer: dict, level: str, *said: str) -> None:
    """`forbidden` naming the level, nothing but reads sent, its row refused."""
    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    for word in (f"level {level}", *said):
        assert word in answer["error"], answer
    assert daemon.sent() == []
    row = daemon.writes()[-1]
    assert (row["op"], row["state"], row["reason"]) == ("delete_blocks", "refused", "forbidden")


NEEDS = [("child_page", "delete", "a page"), ("child_database", "admin", "a database")]


# -- the level before the first request ------------------------------------------


@pytest.mark.parametrize(("kind", "level", "what"), NEEDS)
def test_what_a_copy_of_a_synced_block_shows_takes_the_level_too(
    daemon: Daemon, fake: FakeNotion, kind: str, level: str, what: str
) -> None:
    """It lives on the page of the original; the level is asked for all the same."""
    copy = {**other("synced_block", {"synced_from": {"block_id": "x"}}), "has_children": True}
    _put(fake, P1, [copy])
    fake.put_children(copy["id"], [_own(kind)])

    answer = _delete(daemon, [copy["id"]], "editor")

    _assert_refused(daemon, answer, level, what)


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(("kind", "level", "what"), NEEDS)
def test_a_profile_without_delete_does_not_send_a_sub_page_or_database_to_the_trash(
    daemon: Daemon, fake: FakeNotion, kind: str, level: str, what: str, dry_run: bool
) -> None:
    own = _own(kind)
    _put(fake, P1, [block("paragraph", "p0"), own])
    daemon.mark = len(fake.requests)

    answer = _delete(daemon, [own["id"]], "editor", dry_run=dry_run)

    _assert_refused(daemon, answer, level, f"block {own['id']} is {what}")


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(("kind", "level", "what"), NEEDS)
def test_a_profile_without_delete_does_not_trash_a_block_holding_a_sub_page_or_database(
    daemon: Daemon, fake: FakeNotion, kind: str, level: str, what: str, dry_run: bool
) -> None:
    """Two levels down in the block named: its trash takes them with it. The
    block that holds it is named, not the one beside."""
    plain, holder = block("paragraph", "p0"), _folded(_own(kind))
    _put(fake, P1, [plain, holder])
    daemon.mark = len(fake.requests)

    answer = _delete(daemon, [plain["id"], holder["id"]], "editor", dry_run=dry_run)

    _assert_refused(daemon, answer, level, f"block {holder['id']} holds {what}")


def test_a_profile_with_delete_sends_a_sub_page_to_the_trash(
    daemon: Daemon, fake: FakeNotion
) -> None:
    own = _own("child_page")
    _put(fake, P1, [block("paragraph", "p0"), own])

    answer = _delete(daemon, [own["id"]], "wide")

    assert answer["ok"] is True, answer
    assert fake.deletes() == [own["id"]]


def test_a_profile_with_delete_does_not_send_a_database_to_the_trash(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Beside a sub-page the profile may trash: the strongest of the two counts."""
    page, base = _own("child_page"), _own("child_database")
    _put(fake, P1, [block("paragraph", "p0"), page, base])
    daemon.mark = len(fake.requests)

    answer = _delete(daemon, [page["id"], base["id"]], "wide")

    _assert_refused(daemon, answer, "admin", f"block {base['id']} is a database")


def test_a_profile_with_admin_sends_a_database_to_the_trash(
    daemon: Daemon, fake: FakeNotion
) -> None:
    own = _own("child_database")
    _put(fake, P1, [block("paragraph", "p0"), own])

    answer = _delete(daemon, [own["id"]], "full")

    assert answer["ok"] is True, answer
    assert fake.deletes() == [own["id"]]


def test_a_profile_without_delete_sends_a_block_of_the_body_to_the_trash(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A sub-page beside it stays, and takes no level."""
    kept, gone = block("paragraph", "p0"), block("paragraph", "p1")
    _put(fake, P1, [kept, gone, _own("child_page")])

    answer = _delete(daemon, [gone["id"]], "editor")

    assert answer["ok"] is True, answer
    assert fake.deletes() == [gone["id"]]


def test_a_level_refused_in_a_write_is_refused_when_asked_for_again(daemon: Daemon) -> None:
    """A refusal leaves nothing behind that the next question would take for a yes."""
    store = profiles.ProfileStore(
        daemon.profiles_path, lambda: sources.names(daemon.conn, daemon.settings))
    places = write_place.Places(daemon.conn, daemon.client, daemon.settings)
    source, _row = places.stored(P1)

    with places.held(store.load().profile("editor"), "write", source, P1) as (_live, admit):
        for _ in range(2):
            with pytest.raises(Refused, match="delete") as refused:
                admit("delete")
            assert refused.value.code == "forbidden"


def test_the_levels_are_of_every_type_that_is_a_page_or_a_database_of_its_own() -> None:
    assert {kind: profiles.trash_level({kind}) for kind in body_read.OWN_CONTENT} == {
        "child_page": "delete", "child_database": "admin"}
    assert profiles.trash_level(frozenset()) == "write"


# -- the journal ------------------------------------------------------------------


@pytest.mark.parametrize(("inside", "own"), [
    ([], []),
    (["child_page"], ["child_page"]),
    (["child_page", "child_database", "child_page"], ["child_database", "child_page"]),
])
def test_the_row_keeps_the_types_the_trash_takes_before_the_first_is_sent(
    daemon: Daemon, fake: FakeNotion, inside: list[str], own: list[str]
) -> None:
    holder = _folded(*(_own(kind) for kind in inside))
    _put(fake, P1, [block("paragraph", "p0"), holder])
    at_the_request: list[str | None] = []

    def look() -> None:
        path = daemon.conn.execute("PRAGMA database_list").fetchone()[2]
        with closing(sqlite3.connect(path)) as conn:
            at_the_request.extend(
                conn.execute("SELECT after_json FROM writes ORDER BY id DESC LIMIT 1").fetchone())

    fake.fail(rf"^/v1/blocks/{holder['id']}$", 400, 1, method="DELETE", then=look,
              code="validation_error")
    failed = _delete(daemon, [holder["id"]], "full")
    assert failed["ok"] is False, failed

    (kept,) = at_the_request
    assert kept is not None and json.loads(kept)["own"] == own
    assert json.loads(daemon.writes()[-1]["after_json"])["own"] == own

    answer = _delete(daemon, [holder["id"]], "full")

    assert answer["ok"] is True, answer
    assert json.loads(daemon.writes()[-1]["after_json"])["own"] == own


# -- the look before a request is sent again ------------------------------------------


def _moved_in_the_wait(fake: FakeNotion, moved: str, parent: dict) -> None:
    """The first DELETE is rate limited, and `moved` goes under `parent` meanwhile."""
    fake.fail("^/v1/", 429, 1, method="DELETE", code="rate_limited", retry_after="30",
              then=lambda: fake.set_parent(moved, parent))


def _assert_stopped(daemon: Daemon, fake: FakeNotion, answer: dict, block_id: str) -> None:
    """One DELETE went out, refused by the 429, and no second."""
    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    assert fake.deletes() == [block_id]
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"]) == ("failed", "forbidden")


def test_a_page_moved_to_a_collection_held_at_write_alone_is_not_written_at_the_repeat(
    daemon: Daemon, fake: FakeNotion
) -> None:
    daemon.profiles_path.write_text(PROFILES + """
[profiles.deletes_here]
write = ["example_db", "other_db"]
delete = ["example_db"]
""")
    own = _own("child_page")
    _put(fake, P1, [block("paragraph", "p0"), own])
    _moved_in_the_wait(fake, P1, {"type": "data_source_id", "data_source_id": DS_OTHER})

    answer = _delete(daemon, [own["id"]], "deletes_here")

    _assert_stopped(daemon, fake, answer, own["id"])


@pytest.mark.parametrize(("write", "delete"), [((HERE, THERE), (HERE,)), ((HERE,), (HERE, THERE))],
                         ids=["write alone there", "delete alone there"])
def test_a_page_moved_under_one_not_held_at_both_levels_is_not_written_at_the_repeat(
    daemon: Daemon, fake: FakeNotion, write: tuple[str, ...], delete: tuple[str, ...]
) -> None:
    """Pages outside databases are one collection to Trove: only the level stops
    the repeat. `delete` does not include `write`, so both are looked at."""
    workspace = {"type": "workspace", "workspace": True}
    for pid, parent in ((HERE, workspace), (THERE, workspace),
                        (LOOSE, {"type": "page_id", "page_id": HERE})):
        fake.put_loose_page({"id": pid, "last_edited_time": NOW, "properties": {"title": {
            "id": "title", "type": "title", "title": text("Loose")}}}, parent)
    pages = sources.named(daemon.conn, daemon.settings, db.PAGES)
    assert pages is not None
    outside.outside_pass(daemon.conn, daemon.client, daemon.settings, pages, NOW)
    daemon.profiles_path.write_text(PROFILES + f"""
[profiles.area]
write = {json.dumps([f"page:{p}" for p in write])}
delete = {json.dumps([f"page:{p}" for p in delete])}
""")
    own = _own("child_page")
    _put(fake, LOOSE, [block("paragraph", "p0"), own])
    _moved_in_the_wait(fake, LOOSE, {"type": "page_id", "page_id": THERE})

    answer = _delete(daemon, [own["id"]], "area", LOOSE)

    _assert_stopped(daemon, fake, answer, own["id"])


def test_a_page_that_stays_is_written_at_the_repeat(daemon: Daemon, fake: FakeNotion) -> None:
    own = _own("child_page")
    _put(fake, P1, [block("paragraph", "p0"), own])
    fake.fail("^/v1/", 429, 1, method="DELETE", code="rate_limited", retry_after="30")

    answer = _delete(daemon, [own["id"]], "wide")

    assert answer["ok"] is True, answer
    assert fake.deletes() == [own["id"]] * 2


# -- the time the level takes -----------------------------------------------------


@pytest.mark.parametrize(("took", "lands"), [(10, True), (10.5, False)])
def test_the_reads_of_the_pages_above_come_off_the_call_and_are_named(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    took: float, lands: bool,
) -> None:
    """The page lies under THERE, which lies under HERE, held at `delete`: that
    level alone needs THERE read. The call has 18 s, its own requests take 3, and the look
    after that read 5: the page, THERE once for the two levels, the page, the body in 2."""
    under: dict = {"type": "workspace", "workspace": True}
    for pid in (HERE, THERE, LOOSE):
        fake.put_loose_page({"id": pid, "last_edited_time": NOW, "properties": {"title": {
            "id": "title", "type": "title", "title": text("Loose")}}}, under)
        under = {"type": "page_id", "page_id": pid}
    pages = sources.named(daemon.conn, daemon.settings, db.PAGES)
    assert pages is not None
    outside.outside_pass(daemon.conn, daemon.client, daemon.settings, pages, NOW)
    daemon.profiles_path.write_text(PROFILES + f"""
[profiles.area]
write = ["page:{THERE}"]
delete = ["page:{HERE}"]
""")
    own = _own("child_page")
    _put(fake, LOOSE, [block("paragraph", "p0"), own])
    version = daemon.read_ok(LOOSE)["body_version"]
    clock = priced(monkeypatch, 18)
    above: list[str] = []

    def reads() -> None:
        path = fake.requests[-1][1]
        if path.startswith(f"/v1/pages/{THERE}"):
            above.append(path)
            clock.now += took

    fake.slow("GET", reads)

    answer = daemon.call(op="delete_blocks", page_id=LOOSE, block_ids=[own["id"]],
                         profile="area", expected_body_version=version, dry_run=True)

    assert len(above) == 1, above
    if lands:
        assert answer["ok"] is True, answer
        return
    assert answer["code"] == "busy", answer
    assert "15.5 s reading the pages above it" in answer["error"], answer
    assert "0.0 s" not in answer["error"] and "write before it" not in answer["error"], answer
