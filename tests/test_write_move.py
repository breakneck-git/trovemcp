"""A page moved to another collection or under a page, and moved back.

The daemon is that of `daemon.py`: a real socket, the sync's own
database, the fake Notion on 127.0.0.1. Every id, name and value is invented.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from daemon import (
    DS_MAIN,
    DS_OTHER,
    MAIN,
    NOW,
    OTHER,
    P1,
    P2,
    PROFILES,
    T11,
    Daemon,
    _p,
    may_have_landed,
    page_id,
    text,
)
from db_fixtures import ITEM_KEYS
from fake_notion import FakeNotion
from test_server_write import CALLER, Session, _config, _payload, _session
from test_write_read_after import limited

from trove import db, sources
from trove.sync import outside, page_move, page_values, passes
from trove.sync.write_journal import LANDED_THEN_FAILED
from trove.write_protocol import ANSWER_TIMEOUT_S

FOLDER = page_id(500)  # a page outside databases, under the workspace
MOVE = f"/v1/pages/{P2}/move"

PROFILES_MOVE = PROFILES + """
[profiles.mover]
admin = ["example_db", "other_db", "pages"]

[profiles.old_only]
admin = ["example_db"]

[profiles.old_and_pages]
admin = ["example_db", "pages"]

[profiles.new_only]
admin = ["other_db"]

[profiles.writer]
write = ["example_db", "other_db"]

[profiles.writes_there]
admin = ["example_db"]
write = ["other_db"]

[profiles.writes_pages]
admin = ["example_db"]
write = ["pages"]
"""


@pytest.fixture(name="daemon")
def move_daemon(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    fake.put_loose_page(
        {"id": FOLDER, "last_edited_time": NOW, "properties": {"title": {
            "id": "title", "type": "title", "title": text("Folder")}}},
        {"type": "workspace", "workspace": True})
    d = Daemon(short_dir, fake)
    d.profiles_path.write_text(PROFILES_MOVE)
    pages = sources.named(d.conn, d.settings, db.PAGES)
    assert pages is not None
    outside.outside_pass(d.conn, d.client, d.settings, pages, NOW)
    d.mark = len(fake.requests)
    yield d
    d.close()


def held(d: Daemon, pid: str) -> tuple[str, str | None]:
    """The page's data source and `gone_at` as Trove holds them."""
    row = d.conn.execute("SELECT data_source_id, gone_at FROM pages WHERE id = ?",
                         (pid,)).fetchone()
    return row[0], row[1]


def moves(fake: FakeNotion) -> list[tuple[str, dict]]:
    return [(p, b) for m, p, b, _h in fake.requests if m == "POST" and p.endswith("/move")]


def to_other(d: Daemon, profile: str = "mover", **extra: object) -> dict:
    return d.call(op="move_page", profile=profile, page_id=P2,
                  parent={"collection": "other_db"}, **extra)


# -- the move --------------------------------------------------------------------


def test_a_move_to_a_collection_posts_its_parent_and_writes_through(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = to_other(daemon)

    assert answer["ok"] is True, answer
    assert moves(fake) == [(MOVE, {"parent": {"type": "data_source_id",
                                              "data_source_id": DS_OTHER}})]
    assert answer["moved"] == {"from": {"collection": "example_db"},
                               "to": {"collection": "other_db"}}
    assert answer["page"]["Name"] == "Item 2" and answer["db_fresh"] is True
    assert ITEM_KEYS <= set(answer["page"])
    assert held(daemon, P2) == (DS_OTHER, None)
    (row,) = daemon.writes()
    assert (row["op"], row["state"], row["collection"]) == ("move_page", "done", "other_db")
    assert json.loads(row["before_json"])["parent"]["data_source_id"] == DS_MAIN
    assert json.loads(row["after_json"])["parent"]["data_source_id"] == DS_OTHER


@pytest.mark.parametrize(("pause", "read"), [(300, False), (60, True)],
                         ids=["ends past the wait", "ends within it"])
def test_the_schema_a_move_added_to_is_waited_for_only_while_the_caller_waits(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, pause: int, read: bool
) -> None:
    clock = limited(monkeypatch, daemon, fake, "POST", pause, 1, path="^/v1/data_sources/")
    began = clock.now

    answer = to_other(daemon)

    assert answer["ok"] is True and answer["db_fresh"] is True, answer
    assert (clock.now - began >= pause) is read
    assert clock.now - began < ANSWER_TIMEOUT_S
    assert held(daemon, P2) == (DS_OTHER, None)
    (row,) = daemon.writes()
    assert row["state"] == "done", row


def state_of(d: Daemon, collection: str) -> tuple[int, int]:
    """The `data_rev` and `pages_live` of the collection, as the catalog reads them."""
    row = d.conn.execute("SELECT data_rev, pages_live FROM sync_state WHERE collection = ?",
                         (collection,)).fetchone()
    return row[0], row[1]


def test_a_move_changes_the_state_of_both_collections(daemon: Daemon) -> None:
    """The collection the page left is told as changed as well as the one it
    entered: its data revision moves on and its live count drops."""
    old_rev, old_live = state_of(daemon, "example_db")
    new_rev, new_live = state_of(daemon, "other_db")

    assert to_other(daemon)["ok"] is True

    assert state_of(daemon, "example_db") == (old_rev + 1, old_live - 1)
    # Moved on twice: by the page, and by the properties Notion added to its schema.
    assert state_of(daemon, "other_db") == (new_rev + 2, new_live + 1)


@pytest.mark.parametrize("op", ["move_page", "trash_page", "restore_page"])
def test_a_write_that_landed_and_then_broke_in_the_daemon_is_a_failed_row_that_says_so(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The request went and Notion did it; the daemon broke making the answer. The
    journal, which `list_writes` and `revert` read, must not say it did not land."""
    if op == "restore_page":
        assert daemon.call(op="trash_page", profile="mover", page_id=P2)["ok"] is True
    request: dict[str, object] = {"op": op, "profile": "mover", "caller": "t", "page_id": P2}
    if op == "move_page":
        request["parent"] = {"collection": "other_db"}

    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("the answer could not be made")

    monkeypatch.setattr(page_values, "shown", broken)
    may_have_landed(daemon.service.handle(request, os.getuid()))

    row = daemon.writes()[-1]
    assert (row["op"], row["state"]) == (op, "failed")
    assert row["reason"] == f"{LANDED_THEN_FAILED}: RuntimeError"
    landed = [(m, p) for m, p, _b, _h in fake.requests if m != "GET" and p.startswith("/v1/pages")]
    assert len(landed) == (2 if op == "restore_page" else 1), landed


def test_missing_properties_omit_is_passed_on(daemon: Daemon, fake: FakeNotion) -> None:
    assert to_other(daemon, missing_properties="omit")["ok"] is True
    assert moves(fake)[0][1]["missing_properties"] == "omit"
    # "add" (Notion's default) put the page's unmatched properties into the schema;
    # "omit" left the schema as it was.
    assert set(fake.source(DS_OTHER)["properties"]) == {"Name"}
    # So nothing is read of it again once the page is moved.
    posted = next(i for i, (m, p, *_) in enumerate(fake.requests) if m == "POST" and p == MOVE)
    assert [p for _m, p, *_ in fake.requests[posted:] if p.startswith("/v1/data_sources/")] == []


def test_a_move_under_a_page_goes_to_pages(daemon: Daemon, fake: FakeNotion) -> None:
    answer = daemon.call(op="move_page", profile="mover", page_id=P2,
                         parent={"page_id": FOLDER})

    assert answer["ok"] is True, answer
    assert moves(fake) == [(MOVE, {"parent": {"type": "page_id", "page_id": FOLDER}})]
    assert answer["moved"]["to"] == {"page_id": FOLDER}
    assert held(daemon, P2) == (db.PAGES, None)


def test_dry_run_sends_nothing(daemon: Daemon, fake: FakeNotion) -> None:
    answer = to_other(daemon, dry_run=True)

    assert list(answer) == ["ok", "dry_run", "write_id", "moved", "notion_request", "adds_to_schema",
                            "values_lost"]
    assert answer["ok"] is True and answer["dry_run"] is True
    assert answer["notion_request"] == {
        "method": "POST", "path": MOVE,
        "body": {"parent": {"type": "data_source_id", "data_source_id": DS_OTHER}}}
    assert moves(fake) == []
    assert held(daemon, P2) == (DS_MAIN, None)


def _adds(answer: dict) -> dict[str, dict]:
    return {a["name"]: a for a in answer["adds_to_schema"]}


def _lost(answer: dict) -> dict[str, dict]:
    return {a["name"]: a for a in answer["values_lost"]}


def _give(fake: FakeNotion, **props: dict) -> None:
    """Properties of the page to move as Notion reads it now, `{type, <type>: value}`."""
    page = fake.page(P2)["properties"]
    for name, prop in props.items():
        page[name] = {"id": (page.get(name) or {}).get("id", name.lower()), **prop}


def _pick(*names: str) -> list[dict]:
    return [{"id": f"tag-{n}", "name": n, "color": "gray"} for n in names]


def test_dry_run_lists_what_the_move_adds_to_the_schema_it_goes_into(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _give(fake, Labels={"type": "multi_select", "multi_select": _pick("x")})

    answer = to_other(daemon, dry_run=True)

    # The properties the receiving collection lacks that hold a value on the
    # page, with the options their collection gives them, chosen or not.
    assert _adds(answer) == {
        "Amount": {"name": "Amount", "type": "number"},
        "Due": {"name": "Due", "type": "date"},
        "Done": {"name": "Done", "type": "checkbox"},  # unchecked: seen live
        "Status": {"name": "Status", "type": "select", "options": ["Alpha", "Beta"]},
        "Labels": {"name": "Labels", "type": "multi_select", "options": ["x", "y"]},
        "Notes": {"name": "Notes", "type": "rich_text"},
        "Sum": {"name": "Sum", "type": "rollup"},
    }
    # Not the title, not a formula, and not what is empty on the page: the
    # relation, the files, the url, the people.
    assert _lost(answer) == {"Total": {"name": "Total", "reason": "not_carried"}}


def test_dry_run_lists_what_notion_does_not_carry_as_lost(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _give(fake,
          Ref={"type": "unique_id", "unique_id": {"prefix": "T", "number": 3}},
          Checked={"type": "verification",
                   "verification": {"state": "verified", "verified_by": None, "date": None}},
          Owner={"type": "relation", "relation": [{"id": T11}], "has_more": False})

    answer = to_other(daemon, dry_run=True)

    assert not {"Ref", "Checked", "Owner", "Total"} & set(_adds(answer))
    assert _lost(answer) == {
        "Ref": {"name": "Ref", "reason": "not_carried"},
        "Checked": {"name": "Checked", "reason": "not_carried"},
        "Total": {"name": "Total", "reason": "not_carried"},
        "Owner": {"name": "Owner", "reason": "relation_unpaired"},
    }


@pytest.fixture
def has_options(fake: FakeNotion) -> None:
    """The receiving collection given `Status` and `Labels` with fewer options."""
    fake.source(DS_OTHER)["properties"].update(
        Status=_p("osts", "Status", "select", {"options": [
            {"id": "o-b", "name": "Beta", "color": "blue"}]}),
        Labels=_p("otag", "Labels", "multi_select", {"options": [
            {"id": "o-y", "name": "y", "color": "gray"}]}))


def test_dry_run_lists_an_option_the_receiving_property_lacks_as_lost(
    has_options: None, daemon: Daemon, fake: FakeNotion
) -> None:
    _give(fake, Labels={"type": "multi_select", "multi_select": _pick("x", "y")})

    answer = to_other(daemon, dry_run=True)

    # A property that is there keeps its options: the value goes, the schema stays.
    assert not {"Status", "Labels"} & set(_adds(answer))
    assert _lost(answer)["Status"] == {"name": "Status", "reason": "option_missing",
                                       "options": ["Alpha"]}
    assert _lost(answer)["Labels"] == {"name": "Labels", "reason": "option_missing",
                                       "options": ["x"]}


def _stage(default: str | None) -> dict:
    config: dict = {"options": [
        {"id": "st-t", "name": "Todo", "color": "gray"},
        {"id": "st-d", "name": "Done", "color": "green"}]}
    if default is not None:
        config["default_option"] = default
    return _p("ostg", "Stage", "status", config)


@pytest.fixture(params=["Done", None])
def stage_default(request: pytest.FixtureRequest, fake: FakeNotion) -> str | None:
    """The receiving collection given a status `Stage` with this default option,
    or with none named; asked for before `daemon`."""
    fake.source(DS_OTHER)["properties"]["Stage"] = _stage(request.param)
    return request.param


def test_a_status_whose_option_the_receiving_property_lacks_becomes_its_default(
    stage_default: str | None, daemon: Daemon, fake: FakeNotion
) -> None:
    """Notion adds no option to a status that is there; the page takes the
    status's default option instead of none."""
    _give(fake, Stage={"type": "status",
                       "status": {"id": "st-w", "name": "Doing", "color": "blue"}})

    answer = to_other(daemon, dry_run=True)

    assert "Stage" not in _adds(answer)
    assert _lost(answer)["Stage"] == {"name": "Stage", "reason": "option_replaced",
                                      "options": ["Doing"], "becomes": stage_default}
    if stage_default is not None:
        assert to_other(daemon)["ok"] is True
        assert fake.page(P2)["properties"]["Stage"]["status"]["name"] == stage_default


@pytest.fixture
def has_notes_as_number(fake: FakeNotion) -> None:
    fake.source(DS_OTHER)["properties"]["Notes"] = _p("onot", "Notes", "number")


def test_dry_run_lists_a_property_of_the_same_name_and_another_type_as_new(
    has_notes_as_number: None, daemon: Daemon
) -> None:
    answer = to_other(daemon, dry_run=True)

    assert _adds(answer)["Notes"] == {"name": "Notes", "type": "rich_text",
                                      "as_new_property": True}
    assert "Notes" not in _lost(answer)


def test_dry_run_with_omit_lists_what_the_receiving_collection_lacks_as_lost(
    daemon: Daemon
) -> None:
    answer = to_other(daemon, missing_properties="omit", dry_run=True)

    assert _lost(answer)["Amount"] == {"name": "Amount", "reason": "omitted"}
    assert _lost(answer)["Total"] == {"name": "Total", "reason": "not_carried"}
    assert "Site" not in _lost(answer)  # empty on the page


@pytest.fixture
def has_amount(fake: FakeNotion) -> None:
    """The receiving collection given `Amount`; asked for before `daemon`, whose first
    pass reads the schema."""
    fake.source(DS_OTHER)["properties"]["Amount"] = _p("oamt", "Amount", "number")


def test_dry_run_does_not_list_a_property_the_receiving_collection_has(
    has_amount: None, daemon: Daemon
) -> None:
    adds = _adds(to_other(daemon, dry_run=True))

    assert "Amount" not in adds and "Due" in adds


def test_dry_run_with_omit_adds_nothing_to_the_schema(daemon: Daemon) -> None:
    assert to_other(daemon, missing_properties="omit", dry_run=True)["adds_to_schema"] == []


def test_a_move_adds_to_the_schema_what_its_dry_run_said(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _give(fake, Labels={"type": "multi_select", "multi_select": _pick("x")})
    said = _adds(to_other(daemon, dry_run=True))

    assert to_other(daemon)["ok"] is True
    schema = fake.source(DS_OTHER)["properties"]
    assert set(schema) - {"Name"} == set(said)
    assert [o["name"] for o in schema["Labels"]["multi_select"]["options"]] == ["x", "y"]
    assert fake.page(P2)["properties"]["Labels"]["multi_select"] == _pick("x")


def test_describe_shows_at_once_the_schema_a_move_added_to(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The hash describe gives after the move is the one a schema write checks
    against Notion: no full pass is waited for."""
    _give(fake, Labels={"type": "multi_select", "multi_select": _pick("x")})

    async def body(s: Session) -> tuple[dict, dict, dict]:
        before = _payload(await s.call("describe"))["collections"]["other_db"]
        moved = _payload(await s.call("move_page", page_id=P2,
                                      parent={"collection": "other_db"}))
        after = _payload(await s.call("describe"))["collections"]["other_db"]
        return before, moved, after

    before, moved, after = _session(_config(daemon), body, TROVE_PROFILE="mover",
                                    TROVE_CALLER=CALLER)

    assert moved["ok"] is True, moved
    # The page is written and shown by the schema read again: the property Notion
    # added has its name, not its id.
    assert moved["page"]["Labels"] == ["x"], moved["page"]
    assert "Labels" not in before["properties"] and "Labels" in after["properties"]
    assert after["schema_hash"] != before["schema_hash"]
    deleted = daemon.call(op="update_schema_destructive", profile="mover",
                          collection="other_db", expected_schema_hash=after["schema_hash"],
                          changes=[{"op": "delete_property", "property": "Labels"}])
    assert deleted["ok"] is True, deleted
    assert "Labels" not in fake.source(DS_OTHER)["properties"]


def test_dry_run_into_a_page_has_no_schema_to_add_to(daemon: Daemon) -> None:
    answer = daemon.call(op="move_page", profile="mover", page_id=P2,
                         parent={"page_id": FOLDER}, dry_run=True)

    assert answer["ok"] is True and answer["dry_run"] is True, answer
    assert "adds_to_schema" not in answer and "values_lost" not in answer


@pytest.mark.parametrize(("extra", "says"), [
    ({"parent": {"collection": "example_db"}}, "already"),
    ({"parent": {"page_id": FOLDER}, "missing_properties": "omit"}, "missing_properties"),
    ({"parent": {"collection": "other_db"}, "missing_properties": "drop"}, "missing_properties"),
    ({"parent": {"collection": "other_db", "page_id": FOLDER}}, "parent"),
    ({"parent": "other_db"}, "parent"),
    ({"parent": {"collection": "pages"}}, "page_id"),
])
def test_a_request_that_cannot_be_a_move_is_refused(
    daemon: Daemon, fake: FakeNotion, extra: dict, says: str
) -> None:
    answer = daemon.call(op="move_page", profile="mover", page_id=P2, **extra)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert says in answer["error"]
    assert moves(fake) == []


# -- rights on both places ---------------------------------------------------------


@pytest.mark.parametrize(("profile", "parent"), [
    ("old_only", {"collection": "other_db"}),
    ("new_only", {"collection": "other_db"}),
    ("writer", {"collection": "other_db"}),
    ("writes_there", {"collection": "other_db"}),
    ("writes_pages", {"page_id": FOLDER}),
])
def test_a_move_needs_admin_where_the_page_is_and_where_it_goes(
    daemon: Daemon, fake: FakeNotion, profile: str, parent: dict
) -> None:
    answer = daemon.call(op="move_page", profile=profile, page_id=P2, parent=parent)

    assert answer["code"] == "forbidden", answer
    assert moves(fake) == []
    assert daemon.writes()[-1]["state"] == "refused"


def test_a_page_moved_outside_trove_is_not_moved_from_where_trove_holds_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.set_parent(P2, {"type": "data_source_id", "data_source_id": DS_OTHER})

    answer = daemon.call(op="move_page", profile="mover", page_id=P2,
                         parent={"page_id": FOLDER})

    assert answer["code"] == "version_conflict", answer
    assert moves(fake) == []


def test_a_collection_not_synced_is_unknown(daemon: Daemon, fake: FakeNotion) -> None:
    answer = daemon.call(op="move_page", profile="mover", page_id=P2,
                         parent={"collection": "example_nowhere"})
    assert answer["code"] == "unknown_collection", answer
    assert moves(fake) == []


# -- a lost answer ---------------------------------------------------------------


def test_a_lost_answer_after_the_move_landed_is_done_without_a_second_post(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(f"{MOVE}$", 503, times=1, method="POST", applied=True)

    answer = to_other(daemon)

    assert answer["ok"] is True, answer
    assert len(moves(fake)) == 1
    assert held(daemon, P2) == (DS_OTHER, None)
    assert daemon.writes()[-1]["state"] == "done"


def test_a_lost_answer_that_did_not_land_is_not_sent_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(f"{MOVE}$", 503, times=1, method="POST")

    answer = to_other(daemon)

    assert answer["ok"] is False and answer["code"] == "notion_error", answer
    assert "did not land" in answer["error"]
    assert len(moves(fake)) == 1
    assert fake.page(P2)["parent"]["data_source_id"] == DS_MAIN
    assert daemon.writes()[-1]["state"] == "failed"


def test_a_bug_in_the_look_after_a_lost_answer_leaves_the_move_unknown(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The move landed, its answer was lost, and the look that tells whether it
    landed broke in the daemon: the call and its row say the move may have landed,
    and a revert does not say it did not."""
    fake.fail(f"{MOVE}$", 503, times=1, method="POST", applied=True)

    def broken(*args: object, **kwargs: object) -> bool:
        raise KeyError("parent")

    monkeypatch.setattr(page_move, "whether_landed", broken)

    answer = to_other(daemon)

    assert answer["code"] == "outcome_unknown", answer
    assert "KeyError" in answer["error"], answer
    assert len(moves(fake)) == 1
    row = daemon.writes()[-1]
    assert (row["op"], row["state"]) == ("move_page", "unknown")
    monkeypatch.undo()
    revert = daemon.call(op="revert", profile="mover", write_id=row["id"])
    assert revert["ok"] is False and "did not land" not in revert["error"], revert


def test_a_bug_once_a_lost_move_is_found_landed_keeps_the_row_landed(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The look found the move landed, and the daemon broke after it, outside any
    part of the write that ends its row: the row still says the move landed."""
    fake.fail(f"{MOVE}$", 503, times=1, method="POST", applied=True)

    real = page_move.log

    class Broken:
        def __getattr__(self, name: str) -> object:
            return getattr(real, name)

        def info(self, *args: object) -> None:
            raise RuntimeError("the log broke")

    monkeypatch.setattr(page_move, "log", Broken())
    may_have_landed(daemon.service.handle({"op": "move_page", "profile": "mover", "caller": "t",
                                           "page_id": P2, "parent": {"collection": "other_db"}},
                                          os.getuid()))
    monkeypatch.undo()

    row = daemon.writes()[-1]
    assert (row["op"], row["state"]) == ("move_page", "failed")
    assert row["reason"] == f"{LANDED_THEN_FAILED}: RuntimeError"
    revert = daemon.call(op="revert", profile="mover", write_id=row["id"])
    assert revert["ok"] is False and "did not land" not in revert["error"], revert


def test_a_lost_answer_leaves_a_page_of_the_workspace_where_it_was(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(f"/v1/pages/{FOLDER}/move$", 503, times=1, method="POST")

    answer = daemon.call(op="move_page", profile="mover", page_id=FOLDER,
                         parent={"collection": "other_db"})

    assert answer["ok"] is False and answer["code"] == "notion_error", answer
    assert "did not land" in answer["error"]


def test_a_place_is_the_same_whether_or_not_its_database_is_named(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """An answer may name it for a row; the parent a move asks for does not."""
    fake.name_databases()

    already = daemon.call(op="move_page", profile="mover", page_id=P2,
                          parent={"collection": "example_db"})
    assert already["ok"] is False and already["code"] == "invalid_value", already
    assert "already" in already["error"] and moves(fake) == []

    fake.fail(f"{MOVE}$", 503, times=1, method="POST")
    not_moved = to_other(daemon)
    assert not_moved["code"] == "notion_error", not_moved
    assert "did not land" in not_moved["error"]

    fake.fail(f"{MOVE}$", 503, times=1, method="POST", applied=True)
    moved = to_other(daemon)
    assert moved["ok"] is True, moved
    assert held(daemon, P2) == (DS_OTHER, None)
    # The answers did name it: unnamed, a parent is the same however the two are compared.
    (parent,) = daemon.conn.execute("SELECT parent_json FROM pages WHERE id = ?", (P2,)).fetchone()
    assert json.loads(parent)["database_id"] is not None

    back = daemon.call(op="revert", profile="mover", write_id=moved["write_id"])
    assert back["ok"] is True, back
    assert held(daemon, P2) == (DS_MAIN, None)


def test_a_lost_answer_and_a_failed_look_are_unknown(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(f"{MOVE}$", 503, times=1, method="POST", applied=True)
    fake.fail(f"/v1/pages/{P2}$", 404, times=5, method="GET", after=1)

    answer = to_other(daemon)

    assert answer["code"] == "outcome_unknown", answer
    assert len(moves(fake)) == 1
    assert daemon.writes()[-1]["state"] == "unknown"


@pytest.mark.parametrize("landed", [True, False], ids=["landed", "not landed"])
@pytest.mark.parametrize("what", ["move_page", "revert"])
def test_a_page_moved_on_by_someone_after_a_lost_answer_is_unknown(
    daemon: Daemon, fake: FakeNotion, what: str, landed: bool
) -> None:
    """Neither where it was nor where it went: the move may have landed before."""
    done = to_other(daemon) if what == "revert" else {}
    sends = len(moves(fake)) + 1
    folder = {"type": "page_id", "page_id": FOLDER}
    fake.fail(f"{MOVE}$", 503, times=1, method="POST", applied=landed)

    def moved_on() -> None:
        if len(moves(fake)) == sends:
            fake.set_parent(P2, folder)

    fake.slow("GET", moved_on)

    answer = daemon.call(op="revert", profile="mover", write_id=done["write_id"]) \
        if done else to_other(daemon)

    assert answer["code"] == "outcome_unknown", answer
    assert FOLDER in answer["error"] and "did not land" not in answer["error"], answer
    assert daemon.writes()[-1]["state"] == "unknown"
    assert fake.page(P2)["parent"] == folder
    assert len(moves(fake)) == sends


# -- revert ------------------------------------------------------------------------


@pytest.mark.parametrize("spoiled", ["null", "[]", "{}", '{"parent": '])
def test_a_page_whose_place_before_is_lost_is_moved_back_by_hand(
    daemon: Daemon, fake: FakeNotion, spoiled: str
) -> None:
    moved = to_other(daemon)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?",
                            (spoiled, moved["write_id"]))
    sent = len(fake.requests)

    answer = daemon.call(op="revert", profile="mover", write_id=moved["write_id"])

    assert answer["code"] == "invalid_value", answer
    assert "the place of the page before write" in answer["error"], answer
    assert "is lost" in answer["error"] and "move it back by hand" in answer["error"], answer
    assert [m for m, *_ in fake.requests[sent:] if m != "GET"] == []


def test_revert_moves_the_page_back(daemon: Daemon, fake: FakeNotion) -> None:
    moved = to_other(daemon)

    back = daemon.call(op="revert", profile="mover", write_id=moved["write_id"])

    assert back["ok"] is True, back
    assert moves(fake)[-1] == (MOVE, {"parent": {"type": "data_source_id",
                                                 "data_source_id": DS_MAIN}})
    assert back["moved"] == {"from": {"collection": "other_db"},
                             "to": {"collection": "example_db"}}
    assert held(daemon, P2) == (DS_MAIN, None)
    first, second = daemon.writes()
    assert first["reverted_by"] == second["id"] and second["reverts"] == first["id"]
    # And the revert of the revert moves it once more.
    again = daemon.call(op="revert", profile="mover", write_id=back["write_id"])
    assert again["ok"] is True and held(daemon, P2) == (DS_OTHER, None)


def test_the_dry_run_of_the_revert_of_a_move_says_what_it_adds_and_loses(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Going back is a move as any other: what the page was given where it is goes along into
    the schema it left, and what Notion does not carry is lost."""
    moved = to_other(daemon)
    _give(fake, Extra={"type": "number", "number": 7},
          Ref={"type": "unique_id", "unique_id": {"prefix": "T", "number": 3}})

    answer = daemon.call(op="revert", profile="mover", write_id=moved["write_id"], dry_run=True)

    assert _adds(answer) == {"Extra": {"name": "Extra", "type": "number"}}
    assert _lost(answer)["Ref"] == {"name": "Ref", "reason": "not_carried"}
    assert len(moves(fake)) == 1


def test_revert_needs_admin_on_both_places_too(daemon: Daemon, fake: FakeNotion) -> None:
    moved = to_other(daemon)

    answer = daemon.call(op="revert", profile="new_only", write_id=moved["write_id"])

    assert answer["code"] == "forbidden", answer
    assert len(moves(fake)) == 1


# old_and_pages holds every page outside databases, none of other_db.
@pytest.mark.parametrize("profile", ["old_only", "old_and_pages"])
def test_revert_needs_admin_where_the_page_is_though_trove_holds_it_elsewhere(
    daemon: Daemon, fake: FakeNotion, profile: str
) -> None:
    # The read after the move fails: Trove still holds the page in example_db,
    # though Notion has it in other_db.
    fake.fail(f"/v1/pages/{P2}$", 404, times=1, method="GET", after=1)
    moved = to_other(daemon)
    assert moved["ok"] is True and moved["db_fresh"] is False, moved
    assert held(daemon, P2) == (DS_MAIN, None)

    answer = daemon.call(op="revert", profile=profile, write_id=moved["write_id"])

    assert answer["code"] == "forbidden", answer
    assert len(moves(fake)) == 1
    back = daemon.call(op="revert", profile="mover", write_id=moved["write_id"])
    assert back["ok"] is True, back
    assert fake.page(P2)["parent"]["data_source_id"] == DS_MAIN


def test_revert_of_a_page_moved_since_is_refused(daemon: Daemon, fake: FakeNotion) -> None:
    moved = to_other(daemon)
    fake.set_parent(P2, {"type": "page_id", "page_id": FOLDER})  # by someone else

    answer = daemon.call(op="revert", profile="mover", write_id=moved["write_id"])

    assert answer["code"] == "version_conflict", answer
    assert len(moves(fake)) == 1


def test_revert_of_a_page_from_the_workspace_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    moved = daemon.call(op="move_page", profile="mover", page_id=FOLDER,
                        parent={"collection": "other_db"})
    assert moved["ok"] is True, moved

    answer = daemon.call(op="revert", profile="mover", write_id=moved["write_id"])

    assert answer["code"] == "invalid_value", answer
    assert "moved the page from at the top of the workspace" in answer["error"]
    assert len(moves(fake)) == 1


@pytest.mark.parametrize(("parent", "named"), [
    ({"type": "block_id", "block_id": page_id(501)}, {"block_id": page_id(501)}),
    ({"type": "workspace", "workspace": True}, {"workspace": True}),
])
def test_a_move_says_where_the_page_is_by_the_kind_of_its_parent(
    daemon: Daemon, fake: FakeNotion, parent: dict, named: dict
) -> None:
    fake.page(FOLDER)["parent"] = parent

    answer = daemon.call(op="move_page", profile="mover", page_id=FOLDER,
                         parent={"collection": "other_db"}, dry_run=True)

    assert answer["ok"] is True, answer
    assert answer["moved"]["from"] == named


# -- the sync after a move ------------------------------------------------------------


def test_a_move_rereads_the_other_side_of_a_relation_of_the_collection_it_left(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Item 1 points at Person 11 by a dual relation of example_db that other_db
    lacks: the move drops it, and Notion takes Item 1 off Person 11 with it. The
    write-through reads Person 11 again, though the schema it holds is other_db's."""
    assert [x["id"] for x in daemon.props(T11)["xbck"]["relation"]] == [P1]
    # The fake's move does not reach the other side of a dropped relation; what
    # Notion holds after the move is set ahead of it — nothing reads Person 11 between.
    fake.page(T11)["properties"]["Back"]["relation"] = []

    answer = daemon.call(op="move_page", profile="mover", page_id=P1,
                         parent={"collection": "other_db"})

    assert answer["ok"] is True, answer
    assert held(daemon, P1) == (DS_OTHER, None)
    assert "eown" not in daemon.props(P1)
    assert ("GET", f"/v1/pages/{T11}") in daemon.since_mark()
    assert daemon.props(T11)["xbck"]["relation"] == []


def test_the_version_of_a_move_is_of_what_the_write_stored_not_of_a_later_reading(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.cut_long_lists()
    crowd = [{"object": "user", "id": page_id(300 + i)} for i in range(30)]
    fake.page(P2)["properties"]["Who"]["people"] = crowd
    real = passes.write_through

    def meanwhile(*args: object, **kwargs: object) -> object:
        # Between the row the move stored and its answer: someone adds a person
        # past the 25th, which a later reading of the list would take in.
        written = real(*args, **kwargs)  # type: ignore[arg-type]
        fake.page(P2)["properties"]["Who"]["people"] = [
            *crowd, {"object": "user", "id": page_id(330)}]
        return written

    monkeypatch.setattr(passes, "write_through", meanwhile)
    moved = to_other(daemon)
    assert moved["ok"] is True, moved
    monkeypatch.undo()

    answer = daemon.call(profile="mover", page_id=P2, expected_version=moved["version"],
                         properties={"Name": "Item 2 renamed"})

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert fake.patches() == []


@pytest.mark.parametrize("first", ["left", "joined"])
def test_the_sync_keeps_a_moved_page_where_it_went(
    daemon: Daemon, fake: FakeNotion, first: str
) -> None:
    # The fake's move leaves `last_edited_time` alone: the edit time is no help
    # to an incremental pass.
    edited = fake.page(P2)["last_edited_time"]
    assert to_other(daemon)["ok"] is True
    assert fake.page(P2)["last_edited_time"] == edited
    later = "2026-10-17T08:00:00.000Z"
    order = (MAIN, OTHER) if first == "left" else (OTHER, MAIN)

    for source in order:
        passes.full_pass(daemon.conn, daemon.client, daemon.settings, source, later)
    passes.incremental_pass(daemon.conn, daemon.client, daemon.settings, OTHER,
                            "2026-10-17T08:01:00.000Z")

    assert held(daemon, P2) == (DS_OTHER, None)
    live = {r[0] for r in daemon.conn.execute(
        "SELECT id FROM pages WHERE data_source_id = ? AND gone_at IS NULL", (DS_MAIN,))}
    assert P2 not in live and P1 in live


def test_a_move_made_outside_trove_reaches_both_collections_at_the_pass_that_finds_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.set_parent(P2, {"type": "data_source_id", "data_source_id": DS_OTHER})
    later = "2026-10-17T08:00:00.000Z"

    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, later)
    assert held(daemon, P2) == (DS_OTHER, None)  # left, and live where it went
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, OTHER, later)
    assert held(daemon, P2) == (DS_OTHER, None)


def test_move_page_says_what_notion_kept_comes_back_with_the_page(
    daemon: Daemon,
) -> None:
    """A two-way relation Notion hides while the page is away comes back with a
    revert; the description says so instead of that what was dropped stays
    dropped."""
    async def body(s):
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="mover", TROVE_CALLER=CALLER)
    text = tools["move_page"].description or ""

    assert "stays dropped" not in text
    assert "two-way relation" in text and "comes back" in text


def test_move_page_says_an_option_is_not_added_to_a_property_that_is_there(
    daemon: Daemon,
) -> None:
    async def body(s):
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="mover", TROVE_CALLER=CALLER)
    text = tools["move_page"].description or ""

    assert "values_lost" in text and "formula" in text
    assert "options of a select included" not in text
