"""Pages outside databases are written: their title by `update_page`, a new one
under a page by `create_page`.
The area is `pages`, `*`, or `page:<id>` of a page up the chain of parents — through
blocks, and through a row and its database; a collection's area gives no right
to the pages under its rows. `trash_page`, `restore_page` and `revert` take level
`delete` (a revert, the level of its reverse) over the same area; the schema never."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

import db_fixtures
import pytest
from daemon import DS_MAIN, NOW, P1, P2, PROFILES, Daemon
from db_fixtures import spellings
from fake_notion import FakeNotion
from test_append_body import priced
from test_body import block
from test_sync_pages import turned_into_a_wiki

from trove import db, sources
from trove.settings import SyncSettings
from trove.sync import outside, write


def _id(n: int) -> str:
    return f"00000000-0000-4000-8000-0000000a{n:04d}"


ROOT = _id(1)        # under the workspace
CHILD = _id(2)       # ROOT > CHILD
BLOCK = _id(3)       # ROOT > a toggle block
DEEP = _id(4)        # ROOT > BLOCK > DEEP
STRAY = _id(5)       # under the workspace, beside ROOT
UNDER_ROW = _id(6)   # ROOT > database of example_db > row P1 > UNDER_ROW
WORKSPACE = {"type": "workspace", "workspace": True}

PROFILE_TEXT = PROFILES + f"""
[profiles.loose]
write = ["pages"]

[profiles.star]
write = ["*"]

[profiles.root]
write = ["page:{ROOT}"]

[profiles.bare_root]
write = ["page:{ROOT.replace("-", "")}"]

[profiles.rows]
write = ["example_db"]
delete = ["example_db"]

[profiles.root_delete]
write = ["page:{ROOT}"]
delete = ["page:{ROOT}"]

[profiles.all]
write = ["pages"]
delete = ["pages"]
admin = ["pages"]
"""


def _title(text: str) -> dict:
    return {"title": {"id": "title", "type": "title", "title": [
        {"type": "text", "plain_text": text, "text": {"content": text}}]}}


@pytest.fixture(name="daemon")
def outside_daemon(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    def loose(pid: str, text: str, parent: dict) -> None:
        fake.put_loose_page({"id": pid, "last_edited_time": NOW, "properties": _title(text)},
                            parent)

    loose(ROOT, "Root", WORKSPACE)
    loose(CHILD, "Child", {"type": "page_id", "page_id": ROOT})
    fake.put_block(BLOCK, {"type": "page_id", "page_id": ROOT})
    loose(DEEP, "Deep", {"type": "block_id", "block_id": BLOCK})
    loose(STRAY, "Stray", WORKSPACE)
    loose(UNDER_ROW, "Under a row", {"type": "page_id", "page_id": P1})
    parent = ROOT  # a chain of 17 under ROOT: _id(100) … _id(116)
    for n in range(17):
        loose(_id(100 + n), "Link", {"type": "page_id", "page_id": parent})
        parent = _id(100 + n)
    fake.database(fake.source(DS_MAIN)["parent"]["database_id"])["parent"] = {
        "type": "page_id", "page_id": ROOT}
    d = Daemon(short_dir, fake)
    d.profiles_path.write_text(PROFILE_TEXT)
    pages = sources.named(d.conn, d.settings, db.PAGES)
    assert pages is not None
    outside.outside_pass(d.conn, d.client, d.settings, pages, NOW)
    d.mark = len(fake.requests)
    yield d
    d.close()


def asked_after_setup(d: Daemon) -> list[tuple[str, str]]:
    return d.since_mark()


def retitle(d: Daemon, pid: str, profile: str, text: str = "Renamed") -> dict:
    return d.call(op="update_page", profile=profile, page_id=pid,
                  expected_version=d.version(pid), properties={"title": text})


def stored_title(d: Daemon, pid: str) -> str:
    props = d.props(pid)
    return "".join(part["plain_text"] for part in props["title"]["title"])


# -- update_page --------------------------------------------------------------


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("op", ["create_page", "update_page"])
def test_a_character_left_out_of_a_title_whose_name_is_its_id_is_said_once(
    daemon: Daemon, op: str, dry_run: bool
) -> None:
    where = ({"profile": "root", "parent": {"page_id": ROOT}} if op == "create_page" else
             {"profile": "loose", "page_id": STRAY, "expected_version": daemon.version(STRAY)})

    answer = daemon.call(op=op, properties={"title": "a\u200bb"}, dry_run=dry_run, **where)

    assert answer["ok"] is True, answer
    assert answer["warning"] == ("title: U+200B: not kept, for Notion leaves such a character "
                                 "out of a text")


@pytest.mark.parametrize("profile", ["loose", "star"])
def test_pages_or_star_retitle_a_page_outside_databases(daemon: Daemon, profile: str) -> None:
    answer = retitle(daemon, STRAY, profile)

    assert answer["ok"] is True, answer
    assert [p for p, _b in daemon.fake.patches()] == [f"/v1/pages/{STRAY}"]
    assert stored_title(daemon, STRAY) == "Renamed"
    assert answer["version"] == daemon.version(STRAY)
    (row,) = daemon.writes()
    assert row["state"] == "done" and row["collection"] == db.PAGES


@pytest.mark.parametrize("pid", [ROOT, CHILD, DEEP, UNDER_ROW])
def test_a_page_scope_covers_the_page_and_all_under_it(daemon: Daemon, pid: str) -> None:
    """Up the chain of parents: pages, blocks, a row and its database."""
    answer = retitle(daemon, pid, "root")

    assert answer["ok"] is True, answer
    assert stored_title(daemon, pid) == "Renamed"


def test_a_page_scope_is_matched_without_hyphens_too(daemon: Daemon) -> None:
    assert retitle(daemon, CHILD, "bare_root")["ok"] is True


def test_a_page_scope_does_not_cover_a_page_beside_it(daemon: Daemon) -> None:
    answer = retitle(daemon, STRAY, "root")

    assert answer["code"] == "forbidden", answer
    assert answer["error"] == (
        f"forbidden: profile 'root' has no write on page {STRAY}: it is not under "
        f"page:{ROOT}"
    )
    assert daemon.fake.patches() == []


def test_the_area_of_a_collection_gives_no_right_to_pages_under_its_rows(
    daemon: Daemon,
) -> None:
    answer = retitle(daemon, UNDER_ROW, "rows")

    assert answer["code"] == "forbidden", answer
    assert asked_after_setup(daemon) == []


@pytest.mark.parametrize("pid, link", [
    (UNDER_ROW, "database"),   # the page:<id> names the database the row is in
    (DEEP, "block"),           # … or the block the page is under
])
def test_a_page_scope_naming_a_link_that_is_no_page_gives_no_right_below_it(
    daemon: Daemon, pid: str, link: str,
) -> None:
    """`page:<id>` is for pages outside databases: an id of a database or a block up
    the chain is no root, though it is met on the way up."""
    link_id = (
        daemon.fake.source(DS_MAIN)["parent"]["database_id"] if link == "database" else BLOCK
    )
    daemon.profiles_path.write_text(
        daemon.profiles_path.read_text() + f'\n[profiles.link]\nwrite = ["page:{link_id}"]\n'
    )

    answer = retitle(daemon, pid, "link")

    assert answer["code"] == "forbidden", answer
    assert answer["error"] == (
        f"forbidden: profile 'link' has no write on page {pid}: it is not under "
        f"page:{link_id}"
    )
    assert daemon.fake.patches() == []


def test_a_chain_longer_than_16_parents_is_not_covered(daemon: Daemon) -> None:
    """The chain is followed no deeper than 16 levels: _id(115) is 16 parents
    below ROOT, _id(116) is 17."""
    assert retitle(daemon, _id(115), "root")["ok"] is True
    answer = retitle(daemon, _id(116), "root")
    assert answer["code"] == "forbidden", answer
    assert "16" in answer["error"]


@pytest.mark.parametrize(("status", "code"),
                         [(404, "object_not_found"), (403, "restricted_resource")])
def test_a_parent_the_integration_cannot_read_ends_the_chain(
    daemon: Daemon, fake: FakeNotion, status: int, code: str
) -> None:
    """A link Notion refuses, 404 or 403, is not known to be in the area: forbidden,
    not a notion_error."""
    fake.fail(f"^/v1/blocks/{BLOCK}$", status, times=1, method="GET", code=code)

    answer = retitle(daemon, DEEP, "root")

    assert answer["code"] == "forbidden", answer
    assert f"block {BLOCK}" in answer["error"]
    assert fake.patches() == []


def _wiki(fake: FakeNotion, pid: str, parent: dict) -> None:
    """The page is a wiki database now, its id the same, where it stood."""
    turned_into_a_wiki(fake, pid, "00000000-0000-4000-8000-0000000000e7")
    fake.database(pid)["parent"] = parent


def test_a_page_scope_covers_a_page_under_a_page_turned_into_a_wiki_database(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The chain goes on through it as through any database: ROOT > _id(100), a
    database now > _id(101)."""
    _wiki(fake, _id(100), {"type": "page_id", "page_id": ROOT})

    answer = retitle(daemon, _id(101), "root")

    assert answer["ok"] is True, answer


def test_a_page_scope_does_not_cover_a_page_under_a_wiki_database_beside_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _wiki(fake, _id(100), WORKSPACE)

    answer = retitle(daemon, _id(101), "root")

    assert answer["code"] == "forbidden", answer
    assert f"it is not under page:{ROOT}" in answer["error"]
    assert fake.patches() == []


def test_a_parent_refused_that_is_no_database_fails_the_write(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(f"^/v1/pages/{_id(100)}$", 400, times=1, method="GET", code="validation_error")

    answer = retitle(daemon, _id(101), "root")

    assert answer["code"] == "notion_error", answer
    assert "validation_error" in answer["error"]
    assert fake.patches() == []


@pytest.mark.parametrize("status", [403, 404, 429, 500])
def test_a_parent_whose_kind_cannot_be_read_fails_the_write_as_its_refusal_did(
    daemon: Daemon, fake: FakeNotion, status: int
) -> None:
    _wiki(fake, _id(100), {"type": "page_id", "page_id": ROOT})
    fake.fail(f"^/v1/blocks/{_id(100)}$", status, times=10, method="GET", retry_after="0")

    answer = retitle(daemon, _id(101), "root")

    assert answer["code"] == "notion_error", answer
    assert "HTTP 400 validation_error" in answer["error"]
    assert fake.patches() == []


@pytest.mark.parametrize("op", ["update_page", "trash_page", "create_page", "move_page",
                                "create_database"])
def test_a_write_for_a_page_turned_into_a_wiki_database_is_refused(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    """The page itself, or the one a new or moved page goes under: the area of the
    profile is of pages, and nothing is sent."""
    _wiki(fake, _id(100), {"type": "page_id", "page_id": ROOT})
    daemon.profiles_path.write_text(
        daemon.profiles_path.read_text() + f'\n[profiles.root_admin]\nadmin = ["page:{ROOT}"]\n')
    under = {"page_id": _id(100)}
    asked: dict[str, dict] = {
        "update_page": {"page_id": _id(100), "expected_version": daemon.version(_id(100)),
                        "properties": {"title": "New"}},
        "trash_page": {"page_id": _id(100)},
        "create_page": {"parent": under, "properties": {"title": "New"}},
        "move_page": {"page_id": CHILD, "parent": under},
        "create_database": {"parent": under, "title": "New",
                            "properties": {"Name": {"title": {}}}},
    }
    daemon.mark = len(fake.requests)

    answer = daemon.call(op=op, profile="root_admin", **asked[op])

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert f"{_id(100)} is a database, not a page" in answer["error"]
    assert {m for m, _p in daemon.since_mark()} == {"GET"}


def test_a_chain_of_pages_is_read_a_request_a_link(daemon: Daemon, fake: FakeNotion) -> None:
    daemon.mark = len(fake.requests)

    assert retitle(daemon, _id(101), "root")["ok"] is True

    sent = daemon.since_mark()
    assert sent[:2] == [("GET", f"/v1/pages/{_id(101)}"), ("GET", f"/v1/pages/{_id(100)}")]
    assert not any(p.startswith("/v1/blocks/") for _m, p in sent), sent


def test_a_parent_rate_limited_is_no_refusal_of_the_area(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A 429 past the retries on a link says nothing of the area: notion_error,
    not forbidden, and nothing written."""
    fake.fail(f"^/v1/blocks/{BLOCK}$", 429, times=10, method="GET", retry_after="0",
              code="rate_limited")

    answer = retitle(daemon, DEEP, "root")

    assert answer["code"] == "notion_error", answer
    assert "rate_limited" in answer["error"]
    assert fake.patches() == []


# -- create_page --------------------------------------------------------------


def created(d: Daemon) -> list[dict]:
    return [body for m, p, body, _h in d.requests()
            if m == "POST" and p == "/v1/pages"]


@pytest.mark.parametrize("parent", [ROOT, CHILD, UNDER_ROW])
def test_a_page_is_made_under_a_page_of_the_area(daemon: Daemon, parent: str) -> None:
    answer = daemon.call(op="create_page", profile="root", parent={"page_id": parent},
                         properties={"title": "New"}, icon="🌱")

    assert answer["ok"] is True and answer["created"] is True, answer
    (body,) = created(daemon)
    assert body["parent"] == {"page_id": parent}
    assert body["properties"] == {"title": {"title": [
        {"type": "text", "text": {"content": "New"}}]}}
    assert stored_title(daemon, answer["id"]) == "New"
    (row,) = daemon.writes()
    assert row["state"] == "done" and row["collection"] == db.PAGES
    assert row["target_id"] == answer["id"]


@pytest.mark.parametrize("spelled", spellings(ROOT))
def test_a_page_is_made_under_a_parent_page_id_however_spelled(
    daemon: Daemon, spelled: str
) -> None:
    answer = daemon.call(op="create_page", profile="root", parent={"page_id": spelled},
                         properties={"title": "New"})

    assert answer["ok"] is True, answer
    (body,) = created(daemon)
    assert body["parent"] == {"page_id": ROOT}


def test_a_page_under_a_row_is_not_made_by_the_area_of_its_collection(
    daemon: Daemon,
) -> None:
    answer = daemon.call(op="create_page", profile="rows", parent={"page_id": P1},
                         properties={"title": "New"})

    assert answer["code"] == "forbidden", answer
    assert created(daemon) == []


def test_a_page_is_not_made_under_a_page_out_of_the_area(daemon: Daemon) -> None:
    answer = daemon.call(op="create_page", profile="root", parent={"page_id": STRAY},
                         properties={"title": "New"})

    assert answer["code"] == "forbidden", answer
    assert created(daemon) == []


def test_a_parent_trove_does_not_hold_is_unknown(daemon: Daemon) -> None:
    answer = daemon.call(op="create_page", profile="star", parent={"page_id": _id(999)},
                         properties={"title": "New"})

    assert answer["code"] == "unknown_collection", answer
    assert asked_after_setup(daemon) == []


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("request_of", [
    {"op": "create_page", "properties": {"title": "New"}},
    {"op": "move_page", "page_id": P2},
], ids=lambda r: r["op"])
def test_no_page_goes_under_a_page_where_pages_are_left_out(
    short_dir: Path, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, request_of: dict,
    dry_run: bool,
) -> None:
    """`[sync] exclude = ["pages"]`: the page would be one of a collection not synced."""
    monkeypatch.setattr(db_fixtures, "SyncSettings",
                        lambda: SyncSettings(exclude=(db.PAGES,)))
    d = Daemon(short_dir, fake)
    try:
        d.profiles_path.write_text('[profiles.all]\nadmin = ["*"]\n')

        answer = d.call(profile="all", parent={"page_id": P1}, dry_run=dry_run, **request_of)

        assert answer["ok"] is False and answer["code"] == "unknown_collection", answer
        assert answer["error"].endswith("collection 'pages' is not synced")
        assert [m for m, _p in d.since_mark() if m != "GET"] == []
        (row,) = d.writes()
        assert (row["id"], row["state"], row["reason"]) == (
            answer["write_id"], "refused", "unknown_collection")
    finally:
        d.close()


def test_an_idempotency_key_under_a_page_is_refused(daemon: Daemon) -> None:
    """The look after a lost answer is by collection; under a page there is none."""
    answer = daemon.call(op="create_page", profile="star", parent={"page_id": ROOT},
                         properties={"title": "New"}, idempotency_key="k1")

    assert answer["code"] == "invalid_value", answer
    assert "idempotency_key" in answer["error"]
    assert asked_after_setup(daemon) == []


def test_a_lost_answer_under_a_page_is_outcome_unknown_without_a_look(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """No key, no look; the outcome stays unknown."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)

    answer = daemon.call(op="create_page", profile="star", parent={"page_id": ROOT},
                         properties={"title": "New"})

    assert answer["code"] == "outcome_unknown", answer
    assert "a retry without idempotency_key makes a second page; look under the parent " \
        "and in `list_writes` first" in answer["error"], answer
    assert [m for m, _p in asked_after_setup(daemon)].count("POST") == 1
    assert not any("/query" in p or p == "/v1/search" for _m, p in asked_after_setup(daemon))
    (row,) = daemon.writes()
    assert row["state"] == "unknown"


def test_a_page_is_not_made_in_the_collection_pages_itself(daemon: Daemon) -> None:
    answer = daemon.call(op="create_page", profile="all", parent={"collection": db.PAGES},
                         properties={"title": "New"})

    assert answer["code"] == "invalid_value", answer
    assert "page_id" in answer["error"]
    assert asked_after_setup(daemon) == []


# -- trash_page, restore_page, revert -----------------------------------------


def gone(d: Daemon, pid: str) -> bool:
    row = d.conn.execute("SELECT gone_at FROM pages WHERE id = ?", (pid,)).fetchone()
    return row[0] is not None


def trash(d: Daemon, pid: str, profile: str) -> dict:
    return d.call(op="trash_page", profile=profile, page_id=pid,
                  expected_version=d.version(pid))


@pytest.mark.parametrize(("profile", "pid"), [
    ("all", STRAY), ("root_delete", CHILD), ("root_delete", UNDER_ROW),
])
def test_a_page_of_the_area_is_trashed_and_restored(
    daemon: Daemon, profile: str, pid: str
) -> None:
    answer = trash(daemon, pid, profile)

    assert answer["ok"] is True, answer
    assert daemon.fake.patches() == [(f"/v1/pages/{pid}", {"in_trash": True})]
    assert gone(daemon, pid)
    assert daemon.fake.page(pid)["in_trash"] is True

    back = daemon.call(op="restore_page", profile=profile, page_id=pid)

    assert back["ok"] is True, back
    assert daemon.fake.patches()[-1] == (f"/v1/pages/{pid}", {"in_trash": False})
    assert not gone(daemon, pid)
    assert [r["collection"] for r in daemon.writes()] == [db.PAGES, db.PAGES]


@pytest.mark.parametrize(("profile", "pid"), [
    ("root_delete", STRAY),   # beside the page:<id>
    ("root", CHILD),          # write, not delete
    ("rows", UNDER_ROW),      # a collection's area, not the pages under its rows
    ("loose", STRAY),         # `pages` at write only
])
def test_a_page_out_of_the_delete_area_is_not_trashed(
    daemon: Daemon, profile: str, pid: str
) -> None:
    answer = trash(daemon, pid, profile)

    assert answer["code"] == "forbidden", answer
    assert daemon.fake.patches() == []
    assert not gone(daemon, pid)


def test_a_page_out_of_the_delete_area_is_not_restored(daemon: Daemon) -> None:
    assert trash(daemon, CHILD, "all")["ok"] is True

    answer = daemon.call(op="restore_page", profile="root", page_id=CHILD)

    assert answer["code"] == "forbidden", answer
    assert len(daemon.fake.patches()) == 1
    assert gone(daemon, CHILD)


def test_a_row_trashed_through_the_daemon_takes_the_page_under_it_in_the_next_pass(
    daemon: Daemon,
) -> None:
    """The row goes to the trash and the page under it with it, in Notion: the next
    pass of the pages once search lists what went (`write.SEARCH_LAG_S` after the
    trash, by the clock the write read) reads the whole list (a sweep), not the
    edits since its mark alone, and marks that page gone too."""
    assert trash(daemon, P1, "rows")["ok"] is True
    assert not gone(daemon, UNDER_ROW)

    pages = sources.named(daemon.conn, daemon.settings, db.PAGES)
    assert pages is not None
    later = db.stamp(db.now_utc() + timedelta(seconds=write.SEARCH_LAG_S))
    assert later > db.stamp(datetime.fromisoformat(NOW) + timedelta(hours=1))
    outside.outside_pass(daemon.conn, daemon.client, daemon.settings, pages, later)

    kind = daemon.conn.execute(
        "SELECT kind FROM sync_runs WHERE collection = ? ORDER BY id DESC", (db.PAGES,)
    ).fetchone()[0]
    assert kind == "full"
    assert gone(daemon, UNDER_ROW)
    assert not gone(daemon, ROOT)

def test_a_trash_outside_databases_is_reverted(daemon: Daemon) -> None:
    done = trash(daemon, CHILD, "root_delete")

    answer = daemon.call(op="revert", profile="root_delete", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert daemon.fake.patches()[-1] == (f"/v1/pages/{CHILD}", {"in_trash": False})
    assert not gone(daemon, CHILD)


def test_a_retitle_outside_databases_is_reverted(daemon: Daemon) -> None:
    done = retitle(daemon, CHILD, "root")

    answer = daemon.call(op="revert", profile="root", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert stored_title(daemon, CHILD) == "Child"
    assert daemon.fake.page(CHILD)["properties"]["title"]["title"][0]["plain_text"] == "Child"


def test_a_page_made_under_a_page_is_reverted_to_the_trash(daemon: Daemon) -> None:
    made = daemon.call(op="create_page", profile="root_delete", parent={"page_id": ROOT},
                       properties={"title": "New"})

    answer = daemon.call(op="revert", profile="root_delete", write_id=made["write_id"])

    assert answer["ok"] is True, answer
    assert daemon.fake.patches() == [(f"/v1/pages/{made['id']}", {"in_trash": True})]
    assert gone(daemon, made["id"])


@pytest.mark.parametrize(("profile", "what"), [
    ("root", "create"),        # the revert of a create is a trash: level delete
    ("root_delete", "stray"),  # the page is beside the page:<id>
])
def test_a_revert_outside_databases_needs_the_area_of_its_reverse(
    daemon: Daemon, profile: str, what: str
) -> None:
    if what == "create":
        done = daemon.call(op="create_page", profile="root", parent={"page_id": ROOT},
                           properties={"title": "New"})
    else:
        done = retitle(daemon, STRAY, "loose")
    assert done["ok"] is True, done
    patches = len(daemon.fake.patches())

    answer = daemon.call(op="revert", profile=profile, write_id=done["write_id"])

    assert answer["code"] == "forbidden", answer
    assert len(daemon.fake.patches()) == patches


# -- never --------------------------------------------------------------------


def test_the_schema_of_pages_is_not_changed(daemon: Daemon) -> None:
    answer = daemon.call(op="update_schema", profile="all", collection=db.PAGES,
                         changes=[{"op": "add_property", "name": "X", "type": "rich_text"}],
                         expected_schema_hash="any")

    assert answer["ok"] is False and answer["code"] == "unsupported_type", answer
    assert asked_after_setup(daemon) == []


# -- apply_template -------------------------------------------------------------


def test_a_page_outside_databases_takes_no_template(daemon: Daemon) -> None:
    answer = daemon.call(op="apply_template", profile="loose", page_id=ROOT,
                         template="default")

    assert answer["code"] == "invalid_value", answer
    assert "outside databases" in answer["error"], answer
    assert daemon.fake.patches() == []


def test_a_page_under_the_root_of_the_profile_is_read_once(daemon: Daemon) -> None:
    """The page read for where it is now starts the chain up to the root: it is
    not read a second time for the chain before the PATCH."""
    assert retitle(daemon, CHILD, "root")["ok"] is True

    asked = asked_after_setup(daemon)
    before = asked[:asked.index(("PATCH", f"/v1/pages/{CHILD}"))]
    assert before.count(("GET", f"/v1/pages/{CHILD}")) == 1, asked


@pytest.mark.parametrize(("op", "kind", "sent", "wait", "holds"), [
    ("delete_blocks", "child_page", 2, 0, 12),
    ("delete_blocks", "child_page", 1, 0, 12),
    ("delete_blocks", "child_page", 2, 60, 12),
    # Room for the pages above read for its place, not for the level of its blocks too.
    ("delete_blocks", "child_page", 2, 0, 25),
    ("delete_blocks", "paragraph", 2, 0, 12),   # they are read for its place alone
    ("replace_body", "paragraph", 2, 0, 12),
    ("append_body", "paragraph", 0, 0, 12),
    ("update_block", "paragraph", 1, 0, 12),
], ids=["two pages", "one page", "a long wait", "read twice", "two paragraphs", "a replace",
        "an append", "an update"])
def test_a_write_the_pages_above_leave_no_room_for_is_refused_for_good(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch, op: str, kind: str, sent: int, wait: int,
    holds: int
) -> None:
    """The pages above are read in every call: made again with nothing before it, the write
    is refused so again, and it is not told to be."""
    page = _id(115)
    held = [block("paragraph", f"p{n}") if kind == "paragraph" else
            {"object": "block", "id": _id(900 + n), "type": "child_page",
             "child_page": {"title": "Sub"}, "has_children": False} for n in range(2)]
    daemon.fake.put_children(page, [*held, block("paragraph", "kept")])
    version = daemon.read_ok(page)["body_version"]
    clock = priced(monkeypatch, holds)
    waits = [wait]

    def takes() -> None:
        clock.now += 1 + (waits.pop() if waits else 0)

    daemon.fake.slow("GET", takes)
    what: dict = ({"block_ids": [each["id"] for each in held[:sent]]} if op == "delete_blocks"
                  else {"markdown": "new"})
    if op == "update_block":
        what["block_id"] = held[0]["id"]

    for _again in range(2):
        answer = daemon.call(op=op, profile="root_delete", page_id=page,
                             expected_body_version=version, **what)

        assert answer.get("code") == "body_too_large", answer
        assert "to read where the page is, the pages above it with it" in answer["error"], answer
        assert "call again" not in answer["error"], answer
    assert daemon.fake.deletes() == [] and daemon.fake.appends() == []
    assert daemon.fake.patches() == []
