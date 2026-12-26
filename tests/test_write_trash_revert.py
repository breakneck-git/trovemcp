"""The trash, the way out of it, and the undoing of a write; also text
past what one write can carry, a write whose outcome nobody can tell.

The daemon is that of `daemon.py`: a real socket, the sync's own
database, the fake Notion on 127.0.0.1. Every id, name and value is invented.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from daemon import (
    DS_MAIN,
    MAIN,
    NOW,
    P1,
    P2,
    P4,
    PROFILES,
    T11,
    T12,
    Daemon,
    edited_and_passed_before,
    left_as_passed,
    main_page,
    may_have_landed,
    page_id,
)
from db_fixtures import ITEM_KEYS, upsert_one
from fake_notion import FakeNotion
from test_body import block, other

from trove import db
from trove.sync import passes

PROFILES_2 = PROFILES + """
[profiles.cleaner]
delete = ["example_db"]

[profiles.keeper]
write = ["example_db"]
delete = ["example_db"]
"""


@pytest.fixture
def daemon(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    d = Daemon(short_dir, fake)
    d.profiles_path.write_text(PROFILES_2)
    yield d
    d.close()


def gone_at(d: Daemon, pid: str) -> str | None:
    return d.conn.execute("SELECT gone_at FROM pages WHERE id = ?", (pid,)).fetchone()[0]


def row(d: Daemon, write_id: int) -> dict:
    return next(r for r in d.writes() if r["id"] == write_id)


# -- 1. trash_page and restore_page -------------------------------------------


def test_trash_moves_the_page_to_the_trash_and_marks_it_gone(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = daemon.version(P1)
    answer = daemon.call(op="trash_page", profile="cleaner", page_id=P1)

    assert answer["ok"] is True, answer
    assert fake.patches() == [(f"/v1/pages/{P1}", {"in_trash": True})]
    assert fake.page(P1)["in_trash"] is True
    # Written through from the answer of the PATCH: no read of the page after it.
    assert daemon.since_mark() == [("GET", f"/v1/pages/{P1}"), ("PATCH", f"/v1/pages/{P1}")]
    assert gone_at(daemon, P1) is not None
    assert answer["db_fresh"] is True
    assert answer["diff"] == {"in_trash": [False, True]}
    assert answer["version"] == version
    assert ITEM_KEYS <= set(answer["page"])
    (r,) = daemon.writes()
    assert r["op"] == "trash_page" and r["state"] == "done"
    assert r["profile"] == "cleaner" and r["target_id"] == P1
    assert r["collection"] == "example_db" and r["id"] == answer["write_id"]
    assert json.loads(r["before_json"]) == {"in_trash": False}
    after = json.loads(r["after_json"])
    assert after["in_trash"] is True and set(after) == {"in_trash", "fields"}
    assert r["version_before"] == r["version_after"] == version


def test_restore_takes_the_page_out_of_the_trash_and_back_into_trove(
    daemon: Daemon, fake: FakeNotion
) -> None:
    props = daemon.props(P1)
    assert daemon.call(op="trash_page", profile="cleaner", page_id=P1)["ok"] is True

    answer = daemon.call(op="restore_page", profile="cleaner", page_id=P1)

    assert answer["ok"] is True, answer
    assert fake.patches()[-1] == (f"/v1/pages/{P1}", {"in_trash": False})
    assert fake.page(P1)["in_trash"] is False
    assert gone_at(daemon, P1) is None
    assert daemon.props(P1) == props
    assert answer["diff"] == {"in_trash": [True, False]}
    assert answer["page"]["Amount"] == 1
    assert ITEM_KEYS <= set(answer["page"])
    assert daemon.writes()[-1]["op"] == "restore_page"


def test_a_page_the_sync_saw_go_can_be_restored(daemon: Daemon, fake: FakeNotion) -> None:
    fake.trash(P1)
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, NOW)
    assert gone_at(daemon, P1) is not None

    answer = daemon.call(op="restore_page", profile="cleaner", page_id=P1)

    assert answer["ok"] is True, answer
    assert gone_at(daemon, P1) is None


def test_trash_and_restore_need_the_delete_level(daemon: Daemon, fake: FakeNotion) -> None:
    for op in ("trash_page", "restore_page"):
        answer = daemon.call(op=op, profile="editor", page_id=P1)
        assert answer["ok"] is False and answer["code"] == "forbidden", answer
        for word in ("editor", "delete", "example_db"):
            assert word in answer["error"]
    assert fake.patches() == []
    assert [(r["op"], r["state"], r["reason"]) for r in daemon.writes()] == [
        ("trash_page", "refused", "forbidden"), ("restore_page", "refused", "forbidden"),
    ]


def test_delete_on_another_collection_is_forbidden(daemon: Daemon, fake: FakeNotion) -> None:
    daemon.profiles_path.write_text(PROFILES + '\n[profiles.cleaner]\ndelete = ["other_db"]\n')
    answer = daemon.call(op="trash_page", profile="cleaner", page_id=P1)
    assert answer["code"] == "forbidden", answer
    assert fake.patches() == []


def test_trash_with_a_stale_expected_version_is_a_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = daemon.version(P1)
    fake.put_page(DS_MAIN, main_page(1, amount=7, link=[T11], edited="2026-10-16T11:00:00.000Z"))

    answer = daemon.call(op="trash_page", profile="cleaner", page_id=P1,
                         expected_version=version)

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert "Amount" in answer["error"]
    assert fake.patches() == []
    assert daemon.writes()[0]["state"] == "refused"


def test_trash_dry_run_sends_nothing(daemon: Daemon, fake: FakeNotion) -> None:
    answer = daemon.call(op="trash_page", profile="cleaner", page_id=P1, dry_run=True)
    assert list(answer) == ["ok", "dry_run", "write_id", "version", "notion_request", "diff"]
    assert answer["ok"] is True and answer["dry_run"] is True, answer
    assert answer["notion_request"] == {
        "method": "PATCH", "path": f"/v1/pages/{P1}", "body": {"in_trash": True},
    }
    assert answer["diff"] == {"in_trash": [False, True]}
    assert fake.patches() == []
    assert gone_at(daemon, P1) is None
    (r,) = daemon.writes()
    assert r["state"] == "dry_run" and json.loads(r["before_json"]) == {"in_trash": False}


@pytest.mark.parametrize("op,extra", [
    ("trash_page", {"properties": {"Done": True}}),
    ("restore_page", {"expected_version": "x"}),
    ("trash_page", {"expected_version": 5}),
    ("trash_page", {"dry_run": "yes"}),
])
def test_trash_and_restore_take_only_their_own_arguments(
    daemon: Daemon, fake: FakeNotion, op: str, extra: dict
) -> None:
    answer = daemon.call(op=op, profile="cleaner", page_id=P1, **extra)
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert fake.patches() == []


def test_a_page_trove_does_not_hold_cannot_be_trashed(daemon: Daemon, fake: FakeNotion) -> None:
    answer = daemon.call(op="trash_page", profile="cleaner", page_id=page_id(999))
    assert answer["code"] == "unknown_collection", answer
    assert fake.patches() == []


def test_a_lost_answer_to_a_trash_that_landed_is_done(daemon: Daemon, fake: FakeNotion) -> None:
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", applied=True)
    answer = daemon.call(op="trash_page", profile="cleaner", page_id=P1)
    assert answer["ok"] is True, answer
    assert len(fake.patches()) == 1
    assert gone_at(daemon, P1) is not None
    assert daemon.writes()[0]["state"] == "done"


def test_a_pass_that_read_the_page_since_a_lost_restore_is_not_written_over(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The answer to the restore of a row of a wiki is lost: the page is read to see
    whether it landed, then the database its parent names. An edit and a pass between the
    two are later than the page as read."""
    fake.make_wiki(DS_MAIN)
    assert daemon.call(op="trash_page", profile="cleaner", page_id=P1)["ok"] is True
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", applied=True)
    # The first read of the database is of the look before the PATCH.
    passed = edited_and_passed_before(daemon, "^/v1/databases/", P1, after=1)

    answer = daemon.call(op="restore_page", profile="cleaner", page_id=P1)

    assert answer["ok"] is True, answer
    left_as_passed(daemon, P1, passed)


def test_a_pass_that_read_the_page_since_a_restore_landed_late_is_not_written_over(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The answer to the restore of a row of a wiki is lost and the page is still in the
    trash when read; sent again, it is refused, and the page read once more is out of the
    trash. An edit and a pass between that reading and the one of the database its parent
    names are later than the page as read."""
    fake.make_wiki(DS_MAIN)
    assert daemon.call(op="trash_page", profile="cleaner", page_id=P1)["ok"] is True
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH")
    fake.fail(f"/v1/pages/{P1}$", 409, times=1, method="PATCH", applied=True)
    # The first two are of the look before the PATCH and the one after its lost answer.
    passed = edited_and_passed_before(daemon, "^/v1/databases/", P1, after=2)

    answer = daemon.call(op="restore_page", profile="cleaner", page_id=P1)

    assert answer["ok"] is True, answer
    left_as_passed(daemon, P1, passed)


def test_a_page_restored_since_a_lost_trash_is_not_marked_gone(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The answer to the trash of a row of a wiki is lost: the page is read in the trash,
    then the database its parent names. A person takes the page out of the trash between
    the two and a pass writes it: it is not gone."""
    fake.make_wiki(DS_MAIN)
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", applied=True)
    # The first read of the database is of the look before the PATCH.
    passed = edited_and_passed_before(daemon, "^/v1/databases/", P1, after=1)

    answer = daemon.call(op="trash_page", profile="cleaner", page_id=P1)

    assert answer["ok"] is True, answer
    assert gone_at(daemon, P1) is None
    left_as_passed(daemon, P1, passed)


def test_a_lost_answer_to_a_trash_that_did_not_land_goes_once_more(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH")
    answer = daemon.call(op="trash_page", profile="cleaner", page_id=P1)
    assert answer["ok"] is True, answer
    assert len(fake.patches()) == 2
    assert fake.page(P1)["in_trash"] is True


# -- 3b. an outcome nobody can tell ------------------------------------


@pytest.mark.parametrize("request_", [
    {"op": "update_page", "profile": "editor", "properties": {"Amount": 9}},
    {"op": "trash_page", "profile": "cleaner"},
])
def test_a_lost_answer_and_a_failed_check_is_outcome_unknown(
    daemon: Daemon, fake: FakeNotion, request_: dict
) -> None:
    # The GET before the write passes; the PATCH's answer is lost; the GET that
    # would tell whether it landed fails past the client's retries.
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", applied=True)
    fake.fail(f"/v1/pages/{P1}$", 500, times=3, method="GET", after=1)
    if request_["op"] == "update_page":
        request_ = {**request_, "expected_version": daemon.version(P1)}

    answer = daemon.call(page_id=P1, **request_)

    assert answer["ok"] is False and answer["code"] == "outcome_unknown", answer
    assert answer["error"].startswith("outcome_unknown: ")
    assert f"write {answer['write_id']}" in answer["error"]
    assert len(fake.patches()) == 1
    (r,) = daemon.writes()
    assert r["state"] == "unknown" and r["reason"] == "outcome_unknown"
    assert r["finished_at"] is not None and r["before_json"] is not None


def test_a_refusal_of_notion_is_still_failed(daemon: Daemon, fake: FakeNotion) -> None:
    fake.fail(f"/v1/pages/{P1}$", 403, times=1, method="PATCH", code="restricted_resource")
    answer = daemon.call(op="trash_page", profile="cleaner", page_id=P1)
    assert answer["code"] == "notion_error", answer
    assert daemon.writes()[0]["state"] == "failed"


# -- 3a. text past what one write carries -----------------------------


def test_text_past_200000_characters_is_refused_before_the_patch(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Notes": "a" * 200_001})
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "200000" in answer["error"] and "Notes" in answer["error"]
    assert fake.patches() == []


def test_text_of_200000_characters_is_a_hundred_objects(daemon: Daemon, fake: FakeNotion) -> None:
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Notes": "a" * 200_000})
    assert answer["ok"] is True, answer
    ((_path, body),) = fake.patches()
    assert len(body["properties"]["enot"]["rich_text"]) == 100


# -- 2. revert ---------------------------------------------------------------------


def update(d: Daemon, pid: str, profile: str = "editor", **properties: object) -> dict:
    answer = d.call(profile=profile, page_id=pid, expected_version=d.version(pid),
                    properties=properties, allow_flatten=True)
    assert answer["ok"] is True, answer
    return answer


def test_revert_of_an_update_puts_the_raw_before_back(daemon: Daemon, fake: FakeNotion) -> None:
    """P2's Notes are bold: the update flattens them, the revert brings the bold
    back, for the journal keeps the raw objects."""
    version = daemon.version(P2)
    done = update(daemon, P2, Notes="flat", Amount=42, Status="Beta", Labels=["x"])

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    _path, body = fake.patches()[-1]
    assert body == {"properties": {
        "enot": {"rich_text": [{
            "type": "text", "text": {"content": "loud", "link": None},
            "annotations": {"bold": True, "italic": False, "strikethrough": False,
                            "underline": False, "code": False, "color": "default"},
        }]},
        "eamt": {"number": 1},
        "ests": {"select": {"id": "opt-a"}},
        "etag": {"multi_select": []},
    }}
    notes = fake.page(P2)["properties"]["Notes"]["rich_text"]
    assert notes[0]["annotations"]["bold"] is True
    assert daemon.version(P2) == answer["version"] == version
    assert answer["diff"]["Amount"] == [42, 1]
    revert_row, original = row(daemon, answer["write_id"]), row(daemon, done["write_id"])
    assert revert_row["op"] == "revert" and revert_row["state"] == "done"
    assert revert_row["target_id"] == P2 and revert_row["collection"] == "example_db"
    assert revert_row["version_before"] == done["version"]
    assert original["reverted_by"] == revert_row["id"]


def test_revert_of_a_relation_moves_its_other_side_back(daemon: Daemon, fake: FakeNotion) -> None:
    done = update(daemon, P1, Owner=[T12])
    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert answer["ok"] is True, answer
    assert fake.patches()[-1][1] == {"properties": {"eown": {"relation": [{"id": T11}]}}}
    back = daemon.props(T11)["xbck"]["relation"]
    assert [x["id"] for x in back] == [P1]


def test_revert_after_another_edit_is_a_version_conflict(daemon: Daemon, fake: FakeNotion) -> None:
    done = update(daemon, P1, Amount=42)
    fake.page(P1)["properties"]["Done"]["checkbox"] = True

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert len(fake.patches()) == 1
    assert row(daemon, done["write_id"])["reverted_by"] is None
    assert row(daemon, answer["write_id"])["state"] == "refused"


def test_revert_of_a_revert_does_the_write_again(daemon: Daemon, fake: FakeNotion) -> None:
    done = update(daemon, P1, Amount=42)
    first = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert first["ok"] is True, first

    second = daemon.call(op="revert", profile="editor", write_id=first["write_id"])

    assert second["ok"] is True, second
    assert fake.page(P1)["properties"]["Amount"]["number"] == 42
    assert daemon.version(P1) == done["version"]
    assert row(daemon, first["write_id"])["reverted_by"] == second["write_id"]
    assert row(daemon, second["write_id"])["op"] == "revert"


def test_a_reverted_write_is_not_reverted_twice(daemon: Daemon, fake: FakeNotion) -> None:
    done = update(daemon, P1, Amount=42)
    first = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert first["ok"] is True, first

    again = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert again["ok"] is False and again["code"] == "invalid_value", again
    assert f"write {first['write_id']}" in again["error"]
    assert len(fake.patches()) == 2


def test_revert_of_a_trash_restores_and_its_revert_trashes_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    trashed = daemon.call(op="trash_page", profile="cleaner", page_id=P1)
    restored = daemon.call(op="revert", profile="cleaner", write_id=trashed["write_id"])
    assert restored["ok"] is True, restored
    assert fake.patches()[-1] == (f"/v1/pages/{P1}", {"in_trash": False})
    assert gone_at(daemon, P1) is None

    again = daemon.call(op="revert", profile="cleaner", write_id=restored["write_id"])
    assert again["ok"] is True, again
    assert fake.patches()[-1] == (f"/v1/pages/{P1}", {"in_trash": True})
    assert gone_at(daemon, P1) is not None


def test_revert_of_a_restore_trashes(daemon: Daemon, fake: FakeNotion) -> None:
    fake.trash(P1)
    restored = daemon.call(op="restore_page", profile="cleaner", page_id=P1)
    assert restored["ok"] is True, restored
    answer = daemon.call(op="revert", profile="cleaner", write_id=restored["write_id"])
    assert answer["ok"] is True, answer
    assert fake.page(P1)["in_trash"] is True


# -- 2a. what is inside a page a revert sends to the trash ---------------------------------


INSIDE_WARNING = ("the page goes to the trash with what is inside it, as it is now: {}, not looked "
                  "into; of a linked view of a database only the view goes")


def inner(title: str, kind: str = "child_page") -> dict:
    """The block of a page or a database inside a page."""
    return {**other(kind, {"title": title}), "has_children": True}


def holding(fake: FakeNotion, kind: str, payload: dict, *blocks: dict) -> dict:
    """A block of the type `kind` with `blocks` in it."""
    holder = {**other(kind, payload), "has_children": True}
    fake.put_children(holder["id"], list(blocks))
    return holder


def restored(d: Daemon, fake: FakeNotion, *blocks: dict) -> int:
    """P1 with the body `blocks`, sent to the trash and brought back: the write that did."""
    fake.put_children(P1, list(blocks))
    assert d.call(op="trash_page", profile="keeper", page_id=P1)["ok"] is True
    answer = d.call(op="restore_page", profile="keeper", page_id=P1)
    assert answer["ok"] is True and "inside" not in answer, answer
    return answer["write_id"]


def created(d: Daemon, fake: FakeNotion) -> tuple[int, str]:
    """A page made with a paragraph: the write that did, and its id."""
    answer = d.call(op="create_page", profile="keeper", parent={"collection": "example_db"},
                    properties={"Name": "Made"}, body="One.")
    assert answer["ok"] is True, answer
    return answer["write_id"], answer["id"]


def test_the_revert_of_a_restore_lists_what_is_inside_the_page(
    daemon: Daemon, fake: FakeNotion
) -> None:
    page, base, deep = inner("Sub"), inner("Base", "child_database"), inner("Deep")
    # The order is that of the body, not of the last edits.
    for day, each in enumerate((deep, page, base), start=1):
        each["last_edited_time"] = f"2026-07-0{day}T00:00:00.000Z"
    toggle = holding(fake, "toggle", {"rich_text": []}, deep)
    write_id = restored(daemon, fake, block("paragraph", "a"), page, toggle, base)

    dry = daemon.revert(write_id, "keeper", dry_run=True)
    done = daemon.revert(write_id, "keeper")

    assert dry["ok"] is True and done["ok"] is True, (dry, done)
    assert fake.page(P1)["in_trash"] is True
    for answer in (dry, done):
        assert answer["inside"] == [
            {"type": "page", "id": page["id"], "title": "Sub"},
            {"type": "page", "id": deep["id"], "title": "Deep"},
            {"type": "database", "id": base["id"], "title": "Base"},
        ]
        assert "inside_more" not in answer
        assert answer["warning"] == INSIDE_WARNING.format("3 pages and databases")


def test_a_revert_that_trashes_a_page_takes_the_edits_inside_it_along(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """An edit in a page inside is no change of the page: the revert goes on, and the page is
    named."""
    sub = inner("Sub")
    fake.put_children(sub["id"], [block("paragraph", "before")])
    write_id = restored(daemon, fake, block("paragraph", "a"), sub)
    fake.put_children(sub["id"], [block("paragraph", "EDITED"), block("paragraph", "more")])

    answer = daemon.revert(write_id, "keeper")

    assert answer["ok"] is True, answer
    assert [each["id"] for each in answer["inside"]] == [sub["id"]]
    assert fake.page(P1)["in_trash"] is True


def test_no_more_than_100_are_listed_and_the_warning_has_the_number(
    daemon: Daemon, fake: FakeNotion
) -> None:
    many = [inner(f"Sub {n}") for n in range(100)]
    whole = daemon.revert(restored(daemon, fake, *many), "keeper", dry_run=True)
    cut = daemon.revert(restored(daemon, fake, *many, inner("One more")), "keeper", dry_run=True)

    assert [each["id"] for each in whole["inside"]] == [each["id"] for each in many]
    assert "inside_more" not in whole and "100 pages and databases" in whole["warning"]
    assert cut["inside"] == whole["inside"]
    assert cut["inside_more"] is True and "101 pages and databases" in cut["warning"]


def test_a_long_title_of_a_page_inside_is_cut(daemon: Daemon, fake: FakeNotion) -> None:
    write_id = restored(daemon, fake, inner("t" * 200), inner("t" * 900))

    whole, cut = daemon.revert(write_id, "keeper", dry_run=True)["inside"]

    assert whole["title"] == "t" * 200
    assert len(cut["title"]) == 200 and cut["title"].endswith("(cut: 900 characters in all)")


def test_a_page_with_nothing_inside_says_so(daemon: Daemon, fake: FakeNotion) -> None:
    for write_id in (restored(daemon, fake, block("paragraph", "a")), created(daemon, fake)[0]):
        for answer in (daemon.revert(write_id, "keeper", dry_run=True),
                       daemon.revert(write_id, "keeper")):
            assert answer["ok"] is True and answer["inside"] == [], answer
            assert "warning" not in answer and "inside_more" not in answer


def test_a_revert_that_sends_no_page_to_the_trash_says_nothing_of_what_is_inside(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.put_children(P1, [inner("Sub")])
    trashed = daemon.call(op="trash_page", profile="keeper", page_id=P1)
    dry = daemon.revert(trashed["write_id"], "keeper", dry_run=True)
    back = daemon.revert(trashed["write_id"], "keeper")

    for answer in (trashed, dry, back):
        assert answer["ok"] is True and "inside" not in answer, answer


@pytest.mark.parametrize("op", ["create_page", "restore_page"])
def test_a_page_put_inside_since_the_write_stops_the_revert(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    write_id, pid = created(daemon, fake) if op == "create_page" \
        else (restored(daemon, fake, block("paragraph", "a")), P1)
    fake.put_children(pid, [*fake._children[pid], inner("Theirs")])

    answer = daemon.revert(write_id, "keeper")

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert "body" in answer["error"] and "inside" not in answer
    assert fake.page(pid)["in_trash"] is False


@pytest.mark.parametrize("edit", ["renamed", "added"])
def test_a_page_inside_renamed_in_the_wait_of_a_429_stops_the_revert(
    daemon: Daemon, fake: FakeNotion, edit: str
) -> None:
    """What is inside is told of the body at the version the write left; at another there is
    no revert, so what the first look told is never out of date."""
    sub = inner("Sub")
    write_id = restored(daemon, fake, sub)
    since = [{**sub, "child_page": {"title": "Renamed"}}] if edit == "renamed" \
        else [sub, inner("Theirs")]
    fake.fail(f"^/v1/pages/{P1}$", 429, times=1, method="PATCH", code="rate_limited",
              retry_after="30", then=lambda: fake.put_children(P1, since))
    before = len(fake.patches())

    answer = daemon.revert(write_id, "keeper")

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert "body" in answer["error"] and "inside" not in answer
    assert len(fake.patches()) == before + 1
    assert fake.page(P1)["in_trash"] is False


def test_a_page_in_a_copy_of_a_synced_block_is_not_listed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """It lives on the page of the original, and stays there."""
    own = inner("Own")
    original = holding(fake, "synced_block", {"synced_from": None}, own)
    copy = holding(fake, "synced_block", {"synced_from": {"block_id": "x"}}, inner("Elsewhere"))
    write_id = restored(daemon, fake, original, copy)

    answer = daemon.revert(write_id, "keeper", dry_run=True)

    assert [each["id"] for each in answer["inside"]] == [own["id"]], answer
    assert answer["warning"] == INSIDE_WARNING.format("1 page or database")


def test_a_page_in_a_copy_of_a_synced_block_deeper_in_the_body_is_not_listed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    own = inner("Own")
    copy = holding(fake, "synced_block", {"synced_from": {"block_id": "x"}}, inner("Elsewhere"))
    write_id = restored(daemon, fake, holding(fake, "toggle", {"rich_text": []}, own, copy))

    answer = daemon.revert(write_id, "keeper", dry_run=True)

    assert [each["id"] for each in answer["inside"]] == [own["id"]], answer


def test_inside_costs_no_request(daemon: Daemon, fake: FakeNotion) -> None:
    toggle = holding(fake, "toggle", {"rich_text": []}, inner("Deep"))
    write_id = restored(daemon, fake, inner("Sub"), toggle)
    daemon.mark = len(fake.requests)

    assert daemon.revert(write_id, "keeper", dry_run=True)["ok"] is True

    # The page, its body to compare, and the page again: what a revert read before it said
    # what is inside.
    assert [path.partition("?")[0] for _, path in daemon.since_mark()] == [
        f"/v1/pages/{P1}", f"/v1/blocks/{P1}", f"/v1/blocks/{P1}/children",
        f"/v1/blocks/{toggle['id']}/children", f"/v1/pages/{P1}",
    ]


def test_revert_needs_the_level_of_the_reverse_operation(
    daemon: Daemon, fake: FakeNotion
) -> None:
    trashed = daemon.call(op="trash_page", profile="cleaner", page_id=P1)
    answer = daemon.call(op="revert", profile="editor", write_id=trashed["write_id"])
    assert answer["code"] == "forbidden" and "delete" in answer["error"], answer

    done = update(daemon, P2, Amount=3)
    answer = daemon.call(op="revert", profile="cleaner", write_id=done["write_id"])
    assert answer["code"] == "forbidden" and "write" in answer["error"], answer
    assert len(fake.patches()) == 2


def test_revert_dry_run_sends_nothing_and_marks_nothing(daemon: Daemon, fake: FakeNotion) -> None:
    done = update(daemon, P1, Amount=42)
    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"], dry_run=True)
    assert answer["ok"] is True and answer["dry_run"] is True, answer
    assert answer["notion_request"]["body"] == {"properties": {"eamt": {"number": 1}}}
    assert answer["diff"] == {"Amount": [42, 1]}
    assert len(fake.patches()) == 1
    assert row(daemon, done["write_id"])["reverted_by"] is None
    assert row(daemon, answer["write_id"])["state"] == "dry_run"


def test_only_a_done_write_is_reverted(daemon: Daemon, fake: FakeNotion) -> None:
    dry = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                      properties={"Amount": 2}, dry_run=True)
    refused = daemon.call(profile="bystander", page_id=P1, expected_version=daemon.version(P1),
                          properties={"Amount": 2})
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", applied=True)
    fake.fail(f"/v1/pages/{P1}$", 500, times=3, method="GET", after=1)
    unknown = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                          properties={"Amount": 2})
    fake.clear_failures()
    assert unknown["code"] == "outcome_unknown", unknown

    for write_id in (dry["write_id"], refused["write_id"], unknown["write_id"], 999):
        answer = daemon.call(op="revert", profile="editor", write_id=write_id)
        assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    answer = daemon.call(op="revert", profile="editor", write_id=unknown["write_id"])
    assert "unknown" in answer["error"] and "page" in answer["error"]
    assert len(fake.patches()) == 1


@pytest.mark.parametrize("write_id", ["1", True, None, 1.5])
def test_revert_takes_a_write_id(daemon: Daemon, fake: FakeNotion, write_id: object) -> None:
    answer = daemon.call(op="revert", profile="editor", write_id=write_id)
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer


def test_revert_of_a_cut_relation_puts_back_every_member(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The page shows 25 of a relation of 30: the before in the journal is
    the whole list, read whole before the write, so the revert loses none."""
    many = [page_id(100 + i) for i in range(30)]
    fake.put_page(DS_MAIN, main_page(4, link=many[:25], capped=True))
    fake.put_property_items(P4, "eown", [
        {"object": "property_item", "type": "relation", "relation": {"id": i}} for i in many
    ])
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, NOW)
    done = update(daemon, P4, Owner=[T12])
    before = json.loads(row(daemon, done["write_id"])["before_json"])
    assert [x["id"] for x in before["properties"]["eown"]["relation"]] == many

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert fake.patches()[-1][1] == {"properties": {"eown": {"relation": [
        {"id": i} for i in many
    ]}}}




def test_revert_puts_the_icon_back(daemon: Daemon, fake: FakeNotion) -> None:
    """The row of an update holds the icon beside the properties when the write
    set one: a revert puts back the icon, and none where there was none."""
    seed = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       icon="🌱")
    assert seed["ok"] is True, seed
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       icon="🌵", properties={"Amount": 5})
    assert done["ok"] is True, done
    r = row(daemon, done["write_id"])
    assert json.loads(r["before_json"])["icon"] == {"type": "emoji", "emoji": "🌱"}
    assert json.loads(r["after_json"])["icon"] == {"type": "emoji", "emoji": "🌵"}

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert fake.patches()[-1][1] == {"properties": {"eamt": {"number": 1}},
                                     "icon": {"type": "emoji", "emoji": "🌱"}}
    assert fake.page(P1)["icon"] == {"type": "emoji", "emoji": "🌱"}


@pytest.mark.parametrize("since", [{"type": "emoji", "emoji": "🔥"}, None],
                         ids=["another", "taken off"])
def test_an_icon_changed_since_stops_the_revert(
    daemon: Daemon, fake: FakeNotion, since: dict | None
) -> None:
    fake.page(P1)["icon"] = {"type": "emoji", "emoji": "🌵"}
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       icon="🌱")
    assert done["ok"] is True, done
    fake.page(P1)["icon"] = since
    sent = len(fake.patches())

    for dry_run in (True, False):
        answer = daemon.revert(done["write_id"], dry_run=dry_run)
        assert answer["code"] == "version_conflict", answer
        assert f"the icon was changed after write {done['write_id']}" in answer["error"], answer

    assert len(fake.patches()) == sent and fake.page(P1)["icon"] == since


def test_an_icon_uploaded_as_the_write_was_read_back_stops_the_revert(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row holds it as the icon after the write; no link puts it back."""
    theirs = {"type": "file", "file": {"url": "https://files.example.com/a.png",
                                       "expiry_time": "2026-01-01T00:00:00.000Z"}}
    real = daemon.client.patch_page

    def then_uploaded(page_id: str, body: dict) -> dict:
        answer = real(page_id, body)
        fake.page(P1)["icon"] = theirs
        return answer

    monkeypatch.setattr(daemon.client, "patch_page", then_uploaded)
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       icon="🌱")
    assert done["ok"] is True, done
    monkeypatch.undo()

    answer = daemon.revert(done["write_id"])

    assert answer["code"] == "version_conflict", answer
    assert fake.page(P1)["icon"] == theirs


def test_an_icon_the_write_did_not_set_does_not_stop_its_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       properties={"Amount": 5})
    fake.page(P1)["icon"] = {"type": "emoji", "emoji": "🔥"}

    answer = daemon.revert(done["write_id"])

    assert answer["ok"] is True, answer
    assert fake.page(P1)["icon"] == {"type": "emoji", "emoji": "🔥"}


def test_an_icon_changed_before_the_revert_is_sent_again_stops_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       icon="🌱")
    theirs = {"type": "emoji", "emoji": "🔥"}
    fake.fail(f"/v1/pages/{P1}", 429, 1, method="PATCH",
              then=lambda: fake.page(P1).update(icon=theirs))

    answer = daemon.revert(done["write_id"])

    assert answer["code"] == "version_conflict" and "the icon" in answer["error"], answer
    assert fake.page(P1)["icon"] == theirs


def test_revert_of_an_icon_set_on_a_page_without_one_clears_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       icon="🌱")
    assert done["ok"] is True, done
    assert json.loads(row(daemon, done["write_id"])["before_json"]) == {
        "properties": {}, "icon": None,
    }
    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert answer["ok"] is True, answer
    assert fake.patches()[-1][1] == {"icon": None}
    assert fake.page(P1)["icon"] is None


def test_revert_of_a_row_in_the_old_journal_format_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """An older row keeps the raw objects by property id, without the
    wrapper: it is refused out loud, not read wrong."""
    done = update(daemon, P1, Amount=42)
    daemon.conn.execute(
        "UPDATE writes SET before_json = ? WHERE id = ?",
        (json.dumps({"eamt": {"id": "eamt", "type": "number", "number": 1}}), done["write_id"]),
    )
    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "a form a revert does not read" in answer["error"]
    assert len(fake.patches()) == 1


# -- 3c. a date with time_zone reads back as local time with its offset ----

ZONED = {"start": "2026-12-15T09:00:00", "time_zone": "America/Los_Angeles"}
ZONED_READ = {"start": "2026-12-15T09:00:00.000-08:00", "end": None, "time_zone": None}


def test_a_zoned_date_lands_in_the_form_notion_reads_it_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Written with time_zone, the date reads back as the local time there with
    its offset, and no time_zone; the write is done, not a version conflict."""
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Due": ZONED})

    assert answer["ok"] is True, answer
    assert fake.page(P1)["properties"]["Due"]["date"] == ZONED_READ
    assert answer["diff"]["Due"][1] == ZONED_READ
    assert daemon.writes()[-1]["state"] == "done"


def test_a_lost_answer_to_a_zoned_date_that_landed_is_done(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The read after a lost answer sees the date in its read form: it landed, so
    the write is done and nothing is sent again — no false version_conflict."""
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", applied=True)

    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Due": ZONED})

    assert answer["ok"] is True, answer
    assert len(fake.patches()) == 1
    assert daemon.writes()[-1]["state"] == "done"


TIMED_READ, DAY_READ = "2026-01-15T09:00:00.000+00:00", "2026-01-15"


@pytest.mark.parametrize(("start", "read", "same"), [
    ("2026-01-15 09:00", TIMED_READ, True),
    ("2026-01-15 09:00:00+00:00", TIMED_READ, True),
    ("20260115T090000Z", TIMED_READ, True),
    ("20260115", DAY_READ, True),
    ("2026-01-15 09:30", TIMED_READ, False),
    ("20260116", DAY_READ, False),
    ("2026-01-15 00:00", DAY_READ, False),
    ("20260115", "2026-01-15T00:00:00.000+00:00", False),
])
def test_a_lost_answer_to_a_date_spelled_otherwise_is_done_only_where_it_landed(
    daemon: Daemon, fake: FakeNotion, start: str, read: str, same: bool
) -> None:
    """Notion reads a date back in a spelling of its own: it is compared as a date, and a
    day without a time is not its midnight."""
    def lands() -> None:
        fake.page(P1)["properties"]["Due"]["date"] = {
            "start": read, "end": None, "time_zone": None}

    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", then=lands)

    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Due": {"start": start}})

    assert answer["ok"] is same, answer
    assert len(fake.patches()) == 1
    assert (daemon.writes()[-1]["state"] == "done") is same


@pytest.mark.parametrize("start", ["2026-01-15", "2026-01-15T09:00:00Z"])
@pytest.mark.parametrize("read", ["12026-01-15", "12026-01-15T09:00:00.000+00:00",
                                  "0001-01-01T00:00:00.000+05:00"])
def test_a_date_python_cannot_hold_is_another_date(
    daemon: Daemon, fake: FakeNotion, start: str, read: str
) -> None:
    """A person set it while the answer was lost: that is said, and no error of the daemon."""
    def theirs() -> None:
        fake.page(P1)["properties"]["Due"]["date"] = {
            "start": read, "end": None, "time_zone": None}

    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", then=theirs)

    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Due": {"start": start}})

    assert answer["code"] == "outcome_unknown", answer
    assert "someone may have edited it meanwhile" in answer["error"], answer


def test_a_date_python_cannot_hold_is_known_by_its_spelling_after_a_lost_answer(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The write of it landed: the page reads as it was sent."""
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", applied=True)

    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Due": {"start": "0001-01-01T00:00:00.000+05:00"}})

    assert answer["ok"] is True, answer
    assert len(fake.patches()) == 1


def test_a_write_over_a_date_python_cannot_hold_goes_again_after_a_lost_answer(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.page(P1)["properties"]["Due"]["date"] = {
        "start": "12026-01-15T09:00:00.000+00:00", "end": None, "time_zone": None}
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, db.utc_now())
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH")

    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Due": {"start": "2026-01-15T09:00:00Z"}})

    assert answer["ok"] is True, answer
    assert len(fake.patches()) == 2


def test_revert_puts_a_zoned_date_back_in_its_read_form_at_the_same_moment(
    daemon: Daemon, fake: FakeNotion
) -> None:
    update(daemon, P1, Due=ZONED)
    version = daemon.version(P1)
    later = update(daemon, P1, Due={"start": "2026-12-20"})

    answer = daemon.call(op="revert", profile="editor", write_id=later["write_id"])

    assert answer["ok"] is True, answer
    (_path, body) = fake.patches()[-1]
    assert body["properties"]["edue"] == {"date": {"start": ZONED_READ["start"]}}
    assert fake.page(P1)["properties"]["Due"]["date"] == ZONED_READ
    # The same moment, and the same version as before the later write.
    assert daemon.version(P1) == version


# -- further cases -------------------------------------------------------------------


def _sync_upsert_read_before(d: Daemon, page: dict, read_at: str) -> None:
    """A pass of the sync that listed `page` live before the write and writes
    it after: its answer is older than the write's, and so is its
    `last_edited_time`."""
    from trove.flatten import strip_volatile
    from trove.sync.pages import by_id
    from trove.version import page_version

    props = strip_volatile(by_id(page["properties"]))
    upsert_one(d.conn, MAIN, page, props, page_version(props), None, read_at,
               fetched_at=read_at)


def fake_page_live(d: Daemon, pid: str) -> dict:
    page = json.loads(json.dumps(d.fake.page(pid)))
    page["in_trash"] = False
    return page


def test_a_pass_that_read_before_a_trash_does_not_bring_the_page_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    time.sleep(0.01)
    read_at = db.utc_now()
    listed = fake_page_live(daemon, P1)
    time.sleep(0.01)
    assert daemon.call(op="trash_page", profile="cleaner", page_id=P1)["ok"] is True

    _sync_upsert_read_before(daemon, listed, read_at)

    assert gone_at(daemon, P1) is not None


def test_a_pass_that_read_before_a_restore_does_not_undo_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    assert daemon.call(op="trash_page", profile="cleaner", page_id=P1)["ok"] is True
    time.sleep(0.01)
    read_at = db.utc_now()
    time.sleep(0.01)
    assert daemon.call(op="restore_page", profile="cleaner", page_id=P1)["ok"] is True
    amount_after = daemon.props(P1)["eamt"]["number"]
    stale = fake_page_live(daemon, P1)
    stale["properties"]["Amount"]["number"] = 999
    from trove.flatten import strip_volatile
    from trove.sync.pages import by_id

    props = strip_volatile(by_id(stale["properties"]))
    upsert_one(daemon.conn, MAIN, stale, props, "old", None, read_at, fetched_at=read_at)

    assert gone_at(daemon, P1) is None
    assert daemon.props(P1)["eamt"]["number"] == amount_after


def test_revert_after_a_later_write_through_trove_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first = update(daemon, P1, Amount=42)
    update(daemon, P1, Done=True)
    answer = daemon.call(op="revert", profile="editor", write_id=first["write_id"])
    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert len(fake.patches()) == 2


def test_revert_of_an_update_on_a_page_in_the_trash_asks_to_restore_it_first(
    daemon: Daemon, fake: FakeNotion
) -> None:
    done = update(daemon, P1, Amount=42)
    assert daemon.call(op="trash_page", profile="keeper", page_id=P1)["ok"] is True
    answer = daemon.call(op="revert", profile="keeper", write_id=done["write_id"])
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "restore it first" in answer["error"]
    assert len(fake.patches()) == 2


def test_revert_of_a_failed_write_is_refused(daemon: Daemon, fake: FakeNotion) -> None:
    fake.fail(f"/v1/pages/{P1}$", 403, times=1, method="PATCH", code="restricted_resource")
    failed = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Amount": 2})
    assert failed["code"] == "notion_error", failed
    answer = daemon.call(op="revert", profile="editor", write_id=failed["write_id"])
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    # A row failed did not land as far as the daemon saw, or was undone since.
    assert f"write {failed['write_id']} is failed: it did not land as far as the daemon " \
        "saw, or was undone since; nothing to revert" in answer["error"], answer


def test_a_refused_revert_names_in_its_row_what_the_write_was_of(daemon: Daemon) -> None:
    """A write refused has no revert: its row still says of which page it is."""
    refused = daemon.call(profile="bystander", page_id=P1, properties={"Amount": 2},
                          expected_version=daemon.version(P1))
    of = daemon.writes()[-1]
    assert (of["id"], of["collection"]) == (refused["write_id"], "example_db"), of

    daemon.revert(refused["write_id"])

    revert_row = daemon.writes()[-1]
    assert (revert_row["op"], revert_row["state"]) == ("revert", "refused"), revert_row
    assert (revert_row["target_kind"], revert_row["target_id"], revert_row["collection"]) == (
        "page", P1, "example_db"), revert_row


def test_the_revert_of_a_write_of_a_page_moved_since_names_where_the_page_is(
    daemon: Daemon,
) -> None:
    daemon.profiles_path.write_text(
        daemon.profiles_path.read_text() + '\n[profiles.both]\nadmin = ["example_db", "other_db"]\n')
    done = daemon.call(op="append_body", profile="both", page_id=P2, markdown="new",
                       expected_body_version=daemon.read_ok(P2)["body_version"])
    assert done["ok"] is True, done
    moved = daemon.call(op="move_page", profile="both", page_id=P2,
                        parent={"collection": "other_db"})
    assert moved["ok"] is True, moved

    answer = daemon.revert(done["write_id"], "both")

    assert answer["ok"] is True, answer
    assert daemon.writes()[-1]["collection"] == "other_db"


def test_the_revert_of_an_unknown_write_of_values_sends_to_the_page_not_to_a_file(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = daemon.version(P1)
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", applied=True)
    fake.fail(f"/v1/pages/{P1}$", 500, times=3, method="GET", after=1)
    unknown = daemon.call(profile="editor", page_id=P1, expected_version=version,
                          properties={"Amount": 2})
    fake.clear_failures()
    assert unknown["code"] == "outcome_unknown", unknown

    said = daemon.revert(unknown["write_id"])["error"]

    assert "look at the page first" in said and "file" not in said, said


def test_revert_of_a_write_that_landed_and_failed_after_says_it_landed(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trove.sync import page_values

    def broken(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("the answer could not be made")

    with monkeypatch.context() as m:
        m.setattr(page_values, "flatten_page", broken)
        may_have_landed(daemon.service.handle({"op": "update_page", "profile": "editor", "caller": "t",
                                               "page_id": P1, "expected_version": daemon.version(P1),
                                               "properties": {"Amount": 42}}, os.getuid()))
    (r,) = daemon.writes()
    answer = daemon.call(op="revert", profile="editor", write_id=r["id"])
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "landed" in answer["error"] and "nothing of it landed" not in answer["error"]
    assert len(fake.patches()) == 1


def test_restore_puts_back_at_most_100_pages_and_100_text_objects() -> None:
    from trove.write_base import Refused as WriteRefused
    from trove.write_values import restore

    relation = {"id": "eown", "type": "relation",
                "relation": [{"id": page_id(i)} for i in range(101)]}
    assert len(restore("eown", "Owner", {**relation, "relation": relation["relation"][:100]}).api) == 100
    with pytest.raises(WriteRefused) as caught:
        restore("eown", "Owner", relation)
    assert caught.value.code == "invalid_value"

    item = {"type": "text", "text": {"content": "a", "link": None}}
    notes = {"id": "enot", "type": "rich_text", "rich_text": [item] * 101}
    assert len(restore("enot", "Notes", {**notes, "rich_text": [item] * 100}).api) == 100
    with pytest.raises(WriteRefused) as caught:
        restore("enot", "Notes", notes)
    assert caught.value.code == "invalid_value"


def test_revert_of_a_write_still_pending_says_it_may_still_land(
    daemon: Daemon, fake: FakeNotion
) -> None:
    done = update(daemon, P1, Amount=42)
    daemon.conn.execute("UPDATE writes SET state = 'pending' WHERE id = ?", (done["write_id"],))

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "may still land" in answer["error"] and "did not land" not in answer["error"]
    assert len(fake.patches()) == 1
