"""`create_database` makes a database under a page: level admin over `*` or a
`page:<id>` up the parent's chain —
`pages` is pages outside databases, not a new collection. The new collection is
taken into Trove at once under the name discovery would give it, which the answer
returns: writing into it takes that name in the profile. No idempotency: a lost
answer is `outcome_unknown`. Its revert is `trash_database`, with that op's rights."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from daemon import Daemon, may_have_landed
from fake_notion import FakeNotion
from test_write_outside import CHILD, ROOT, STRAY, _id, outside_daemon  # noqa: F401 - fixtures

from trove import sources
from trove.sync import discover, writes_admin

ADMIN = f"""
[profiles.star_admin]
admin = ["*"]

[profiles.star_write]
write = ["*"]

[profiles.root_admin]
admin = ["page:{ROOT}"]

[profiles.pages_admin]
admin = ["pages"]
"""

PROPERTIES = {
    "Title": {"title": {}},
    "Author": {"rich_text": {}},
    "State": {"select": {"options": [{"name": "To read"}, {"name": "Read"}]}},
}


@pytest.fixture(name="d")
def admins_daemon(daemon: Daemon) -> Daemon:
    daemon.profiles_path.write_text(daemon.profiles_path.read_text() + ADMIN)
    return daemon


def make(d: Daemon, profile: str, parent: str = ROOT, title: str = "Reading list",
         **extra: object) -> dict:
    return d.call(op="create_database", profile=profile, parent={"page_id": parent},
                  title=title, properties=PROPERTIES, **extra)


def posted(d: Daemon) -> list[dict]:
    return [body for m, p, body, _h in d.requests()
            if m == "POST" and p == "/v1/databases"]


def test_a_database_longer_than_one_request_is_refused_unsent(d: Daemon) -> None:
    answer = make(d, "star_admin", title="\u5b57" * 170_000)

    assert answer["code"] == "invalid_value", str(answer)[:300]
    assert "500000 bytes" in answer["error"] and posted(d) == [], str(answer)[:300]


@pytest.mark.parametrize("dry_run", [False, True], ids=["done", "dry run"])
def test_a_character_notion_leaves_out_of_the_title_of_a_new_database_alone_is_said(
    d: Daemon, dry_run: bool
) -> None:
    """The names and the descriptions in its schema Notion keeps as sent."""
    answer = d.call(
        op="create_database", profile="star_admin", parent={"page_id": ROOT}, dry_run=dry_run,
        title="Rea\u200bding", properties={
            "Title": {"title": {}, "description": "a\u200bb"},
            "Au\u200bthor": {"rich_text": {}},
            "State": {"type": "select", "select": {"options": [{"name": "Re\u200bad"}]}}})

    assert answer["ok"] is True, answer
    assert answer["warning"] == (
        "title: U+200B: not kept, for Notion leaves such a character out of a text")


def test_a_database_is_made_under_a_page_and_taken_into_trove(d: Daemon) -> None:
    answer = make(d, "star_admin")

    assert answer["ok"] is True, answer
    (body,) = posted(d)
    assert body == {
        "parent": {"type": "page_id", "page_id": ROOT},
        "title": [{"type": "text", "text": {"content": "Reading list"}}],
        "initial_data_source": {"properties": PROPERTIES},
    }
    assert answer["collection"] == "reading_list"
    source = sources.named(d.conn, d.settings, "reading_list")
    assert source is not None
    (held,) = d.fake.database(answer["database"]["id"])["data_sources"]
    assert source.data_source_id == held["id"] == answer["data_source_id"]
    schema = json.loads(d.conn.execute(
        "SELECT schema_json FROM data_sources WHERE id = ?", (held["id"],)).fetchone()[0])
    assert set(schema["properties"]) == {"Title", "Author", "State"}
    assert answer["db_fresh"] is True
    (row,) = d.writes()
    assert (row["op"], row["state"], row["target_kind"], row["target_id"],
            row["collection"]) == ("create_database", "done", "database",
                                   answer["database"]["id"], "reading_list")


def test_a_name_taken_gets_the_tail_of_the_id(d: Daemon) -> None:
    """The name discovery gives (`collection_name`): example_db is taken."""
    answer = make(d, "star_admin", title="Example DB")

    assert answer["ok"] is True, answer
    assert answer["collection"].startswith("example_db_"), answer


@pytest.mark.parametrize("parent", [ROOT, CHILD])
def test_a_page_scope_makes_a_database_under_the_page_and_below(
    d: Daemon, parent: str
) -> None:
    assert make(d, "root_admin", parent=parent)["ok"] is True


@pytest.mark.parametrize(("profile", "parent"), [
    ("root_admin", STRAY),    # beside the page:<id>
    ("pages_admin", STRAY),   # `pages` is pages outside databases, not a new collection
    ("star_write", ROOT),     # write, not admin
])
def test_a_database_out_of_the_admin_area_is_not_made(
    d: Daemon, profile: str, parent: str
) -> None:
    answer = make(d, profile, parent=parent)

    assert answer["code"] == "forbidden", answer
    assert posted(d) == []
    (row,) = d.writes()
    assert row["state"] == "refused"


@pytest.mark.parametrize(("request_", "word"), [
    ({"parent": {"collection": "example_db"}}, "page_id"),
    ({"title": ""}, "title"),
    ({"title": "\u200b"}, "title"),
    ({"title": 5}, "title"),
    ({"properties": ["Title"]}, "properties"),
    ({"properties": {"Title": {"title": {}}, "R": {"relation": {"type": {}}}}}, "relation R"),
    ({"database_type": "jobs"}, "database_type"),
])
def test_a_malformed_request_is_refused_before_any_request(
    d: Daemon, request_: dict, word: str
) -> None:
    request = {"op": "create_database", "profile": "star_admin",
               "parent": {"page_id": ROOT}, "title": "Reading list",
               "properties": PROPERTIES, **request_}

    answer = d.call(**request)

    assert answer["code"] == "invalid_value", answer
    assert word in answer["error"]
    assert d.since_mark() == []


def test_a_parent_trove_does_not_hold_is_unknown(d: Daemon) -> None:
    answer = make(d, "star_admin", parent=_id(999))

    assert answer["code"] == "unknown_collection", answer
    assert d.since_mark() == []


def test_a_dry_run_returns_the_request_and_makes_nothing(d: Daemon) -> None:
    answer = make(d, "star_admin", dry_run=True)

    assert list(answer) == ["ok", "dry_run", "write_id", "notion_request"]
    assert answer["ok"] is True and answer["dry_run"] is True, answer
    assert answer["notion_request"]["method"] == "POST"
    assert answer["notion_request"]["path"] == "/v1/databases"
    assert answer["notion_request"]["body"]["parent"] == {"type": "page_id", "page_id": ROOT}
    # The name waits for the id: a name taken gets the tail of it.
    assert "collection" not in answer
    assert posted(d) == []
    assert sources.named(d.conn, d.settings, "reading_list") is None


def test_a_lost_answer_is_outcome_unknown_and_not_sent_again(
    d: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/databases$", 503, times=1, method="POST", applied=True)

    answer = make(d, "star_admin")

    assert answer["code"] == "outcome_unknown", answer
    assert answer["error"].endswith(
        "see whether the database was made before making it again"), answer
    assert len(posted(d)) == 1
    (row,) = d.writes()
    assert row["state"] == "unknown"
    assert sources.named(d.conn, d.settings, "reading_list") is None


def test_the_revert_trashes_the_database(d: Daemon) -> None:
    made = make(d, "star_admin")

    answer = d.call(op="revert", profile="star_admin", write_id=made["write_id"])

    assert answer["ok"] is True, answer
    db_id = made["database"]["id"]
    assert d.fake.patches()[-1] == (f"/v1/databases/{db_id}", {"in_trash": True})
    assert d.fake.database(db_id)["in_trash"] is True
    assert d.writes()[0]["reverted_by"] == answer["write_id"]


def test_a_revert_that_found_the_database_in_the_trash_is_not_reverted(d: Daemon) -> None:
    """A person put it there, not the revert."""
    made = make(d, "star_admin")
    database = d.fake.database(made["database"]["id"])
    database["in_trash"] = True
    undone = d.call(op="revert", profile="star_admin", write_id=made["write_id"])
    assert undone["ok"] is True, undone

    answer = d.call(op="revert", profile="star_admin", write_id=undone["write_id"])

    assert answer.get("code") == "invalid_value" and "nothing to revert" in answer["error"], answer
    assert database["in_trash"] is True


def test_the_revert_takes_admin_on_the_new_collection(d: Daemon) -> None:
    """A revert has the rights of its reverse, trash_database — admin on the
    collection; a page:<id> does not cover a collection's rows nor name it."""
    made = make(d, "root_admin")
    assert made["ok"] is True, made

    answer = d.call(op="revert", profile="root_admin", write_id=made["write_id"])

    assert answer["code"] == "forbidden", answer
    assert d.fake.patches() == []


def fill(d: Daemon, ds_id: str, rows: int, first: int = 100) -> None:
    """`rows` pages a person made in the data source."""
    for n in range(first, first + rows):
        d.fake.put_page(ds_id, {"id": _id(n), "last_edited_time": "2026-10-17T08:00:00.000Z",
                                "properties": {}})


def counted(d: Daemon) -> list[tuple[str, Any]]:
    """The queries of rows since the mark: the path and the body of each."""
    return [(p, body) for m, p, body, _h in d.requests() if p.endswith("/query")]


def both(d: Daemon, write_id: int) -> tuple[dict, dict]:
    """The answers to a dry run of the revert of `write_id` and to the revert, the log
    marked before the second."""
    dry = d.call(op="revert", profile="star_admin", write_id=write_id, dry_run=True)
    assert d.fake.patches() == []
    d.mark = len(d.fake.requests)
    return dry, d.call(op="revert", profile="star_admin", write_id=write_id)


@pytest.mark.parametrize("rows", [0, 3, 100])
def test_the_revert_says_how_many_rows_go_with_the_database(d: Daemon, rows: int) -> None:
    """As Notion holds them: none of them was read by the sync yet."""
    made = make(d, "star_admin")
    fill(d, made["data_source_id"], rows)

    dry, answer = both(d, made["write_id"])

    for said in (dry, answer):
        assert said["ok"] is True, said
        assert said["rows"] == rows
        assert "rows_more" not in said and "warning" not in said, said
    assert d.fake.database(made["database"]["id"])["in_trash"] is True
    assert counted(d) == [
        (f"/v1/data_sources/{made['data_source_id']}/query", {"page_size": 100})]


def test_the_revert_counts_no_more_than_the_first_hundred_rows(d: Daemon) -> None:
    made = make(d, "star_admin")
    fill(d, made["data_source_id"], 101)

    for said in both(d, made["write_id"]):
        assert (said["ok"], said["rows"], said["rows_more"]) == (True, 100, True), said
        assert said["warning"] == "more than 100 rows go to the trash with the database"
    assert len(counted(d)) == 1


@pytest.mark.parametrize(("status", "times", "asked"), [(400, 1, 1), (429, 1, 1), (502, 3, 3)])
def test_rows_that_cannot_be_counted_do_not_hold_the_revert(
    d: Daemon, status: int, times: int, asked: int
) -> None:
    """Told to wait, the count is given up: it is not worth the time of the write."""
    made = make(d, "star_admin")
    fill(d, made["data_source_id"], 3)
    d.mark = len(d.fake.requests)
    d.fake.fail("/query$", status, times, retry_after="30")

    answer = d.call(op="revert", profile="star_admin", write_id=made["write_id"])

    assert answer["ok"] is True, answer
    assert answer["rows"] is None and "rows_more" not in answer
    assert answer["warning"] == ("how many rows go to the trash with the database is not known: "
                                 "Notion did not say")
    assert d.fake.database(made["database"]["id"])["in_trash"] is True
    assert len(counted(d)) == asked


def test_rows_whose_count_failed_once_are_counted(d: Daemon) -> None:
    """A failure that comes at once is asked again: the number is worth that."""
    made = make(d, "star_admin")
    fill(d, made["data_source_id"], 3)
    d.mark = len(d.fake.requests)
    d.fake.fail("/query$", 502, 1)

    answer = d.call(op="revert", profile="star_admin", write_id=made["write_id"])

    assert (answer["ok"], answer["rows"], "warning" in answer) == (True, 3, False), answer
    assert len(counted(d)) == 2


def test_a_count_whose_time_is_over_is_not_asked_again(
    d: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three requests that never end, on each of three data sources, would outlast the
    call, and the database would be in the trash with nobody told."""
    made = make(d, "star_admin")
    d.mark = len(d.fake.requests)
    over = threading.Event()
    d.fake.fail("/query$", 502, 9, then=lambda: over.wait(30))
    query = d.client.query_data_source

    def cut_soon(*args: Any, **kwargs: Any) -> dict:
        with monkeypatch.context() as short:
            short.setattr(d.client, "_request_s", 0.3)
            return query(*args, **kwargs)

    monkeypatch.setattr(d.client, "query_data_source", cut_soon)
    monkeypatch.setattr(writes_admin, "COUNT_S", 0.1, raising=False)
    try:
        answer = d.call(op="revert", profile="star_admin", write_id=made["write_id"])
        asked = len(counted(d))
    finally:
        over.set()

    assert answer["ok"] is True and answer["rows"] is None, answer
    assert "is not known: Notion did not say" in answer["warning"]
    assert d.fake.database(made["database"]["id"])["in_trash"] is True
    assert asked == 1


def test_past_the_time_of_the_count_the_next_data_source_is_not_asked(
    d: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = together(d, [1, 1])
    d.mark = len(d.fake.requests)
    d.fake.fail("/query$", 200, 1, raw=b'{"object": "list", "results": [], "has_more": false}',
                then=lambda: time.sleep(0.2))
    monkeypatch.setattr(writes_admin, "COUNT_S", 0.1, raising=False)

    answer = d.call(op="revert", profile="star_admin", write_id=made["write_id"])

    assert answer["ok"] is True and answer["rows"] is None, answer
    assert "is not known: Notion did not say" in answer["warning"]
    assert len(counted(d)) == 1


@pytest.mark.parametrize("cut", ["said to be incomplete", "no word of more"])
def test_a_count_that_may_be_short_is_not_given(d: Daemon, cut: str) -> None:
    made = make(d, "star_admin")
    if cut == "no word of more":
        fill(d, made["data_source_id"], 101)
        d.fake.drop_has_more()
    else:
        fill(d, made["data_source_id"], 9)
        d.fake.limit_results(made["data_source_id"], 5)

    for said in both(d, made["write_id"]):
        assert said["ok"] is True and said["rows"] is None, said
        assert "is not known" in said["warning"]


def test_a_count_of_an_answer_with_no_rows_in_it_is_not_known(d: Daemon) -> None:
    made = make(d, "star_admin")
    d.fake.fail("/query$", 200, 1, raw=b'{"object": "list", "has_more": false}')

    answer = d.call(op="revert", profile="star_admin", write_id=made["write_id"])

    assert answer["ok"] is True and answer["rows"] is None, answer
    assert "is not known" in answer["warning"]


def together(d: Daemon, rows: list[int]) -> dict:
    """The answer to a create_database whose database holds as many data sources as `rows`
    names, each with that many rows."""
    made = [make(d, "star_admin", title=f"Shelf {n}") for n in range(len(rows))]
    base = d.fake.database(made[0]["database"]["id"])
    base["data_sources"] = [{"id": m["data_source_id"], "name": ""} for m in made]
    for n, (m, count) in enumerate(zip(made, rows, strict=True)):
        fill(d, m["data_source_id"], count, first=1000 * (n + 1))
    return made[0]


@pytest.mark.parametrize(("rows", "told", "asked"), [
    ([2, 0, 3], {"rows": 5}, 3),
    ([60, 60, 1], {"rows": 100, "rows_more": True}, 2),   # enough is known by then
    ([1, 1, 1, 1], {"rows": None}, 0),
])
def test_the_rows_of_every_data_source_of_the_database_are_counted(
    d: Daemon, rows: list[int], told: dict, asked: int
) -> None:
    made = together(d, rows)

    for said in both(d, made["write_id"]):
        assert said["ok"] is True, said
        assert {k: v for k, v in said.items() if k.startswith("rows")} == told
        assert ("warning" in said) is (told["rows"] != 5)
    assert len(counted(d)) == asked


@pytest.mark.parametrize("held", [[], None], ids=["none", "not said"])
def test_a_database_said_to_hold_no_data_source_is_not_one_of_no_rows(
    d: Daemon, held: list | None
) -> None:
    """Refused by the first look, so `rows` is never a 0 that nobody counted."""
    made = make(d, "star_admin")
    d.fake.database(made["database"]["id"])["data_sources"] = held

    for said in both(d, made["write_id"]):
        assert said.get("code") == "version_conflict" and "rows" not in said, said
    assert counted(d) == [] and d.fake.patches() == []


def test_a_database_in_the_trash_already_takes_no_rows_there(d: Daemon) -> None:
    made = make(d, "star_admin")
    fill(d, made["data_source_id"], 3)
    d.fake.database(made["database"]["id"])["in_trash"] = True

    for said in both(d, made["write_id"]):
        assert (said["ok"], said["rows"]) == (True, 0), said
        assert "rows_more" not in said and "warning" not in said, said
    assert counted(d) == []


def test_the_rows_are_counted_once_though_the_revert_is_sent_again(d: Daemon) -> None:
    made = make(d, "star_admin")
    fill(d, made["data_source_id"], 2)
    d.mark = len(d.fake.requests)
    d.fake.fail("/v1/databases/", 429, 1, retry_after="1", method="PATCH",
                then=lambda: fill(d, made["data_source_id"], 1, first=900))

    answer = d.call(op="revert", profile="star_admin", write_id=made["write_id"])

    assert (answer["ok"], answer["rows"], len(counted(d))) == (True, 2, 1), answer
    assert len(d.fake.patches()) == 2


def test_only_a_revert_that_trashes_a_database_counts_its_rows(d: Daemon) -> None:
    made = make(d, "star_admin")
    fill(d, made["data_source_id"], 3)

    def call(**request: Any) -> tuple[dict, int]:
        d.mark = len(d.fake.requests)
        answer = d.call(profile="star_admin", **request)
        assert answer["ok"] is True, answer
        return answer, len(counted(d))

    named = {"collection": made["collection"]}
    trashed, asked = call(op="trash_database", **named)
    assert "rows" not in trashed and asked == 0
    back, asked = call(op="revert", write_id=trashed["write_id"])
    assert "rows" not in back and asked == 0
    # The revert of what brought it back trashes it: of that revert, and of a restore.
    again, asked = call(op="revert", write_id=back["write_id"])
    assert again["rows"] == 3 and asked == 1
    restored, asked = call(op="restore_database", **named)
    assert "rows" not in restored and asked == 0
    again, asked = call(op="revert", write_id=restored["write_id"])
    assert again["rows"] == 3 and asked == 1


def test_the_profile_file_may_name_the_new_collection(d: Daemon, short_dir: Path) -> None:
    """The name the answer gives is a collection the profile file may name now."""
    made = make(d, "star_admin")
    d.profiles_path.write_text(d.profiles_path.read_text() + (
        f'\n[profiles.readers]\nwrite = ["{made["collection"]}"]\n'))

    answer = d.call(op="create_page", profile="readers",
                    parent={"collection": made["collection"]},
                    properties={"Title": "Dune", "State": "To read"})

    assert answer["ok"] is True, answer


# -- a partial answer -----------------------------------------------------------


def test_a_partial_answer_is_read_again(d: Daemon, fake: FakeNotion) -> None:
    """The answer may be {object, id} alone; the database is read for its
    data source."""
    fake.partial_database_answer = True

    answer = make(d, "star_admin")

    assert answer["ok"] is True, answer
    assert answer["collection"] == "reading_list"
    db_id = answer["database"]["id"]
    assert ("GET", f"/v1/databases/{db_id}") in d.since_mark()
    (held,) = fake.database(db_id)["data_sources"]
    assert answer["data_source_id"] == held["id"]


def test_a_database_made_by_a_partial_answer_and_not_read_since_may_have_landed(
    d: Daemon, fake: FakeNotion
) -> None:
    """Not `failed`: the call made again would make a second one."""
    fake.partial_database_answer = True
    fake.fail("^/v1/databases/", 403, times=9, method="GET")

    answer = make(d, "star_admin")

    assert len(posted(d)) == 1
    may_have_landed(answer)
    assert "see whether the database was made before making it again" in answer["error"], answer
    (row,) = d.writes()
    assert (row["state"], row["reason"]) == ("unknown", "outcome_unknown") and row["target_id"]
    refused = d.revert(row["id"], profile="star_admin")
    assert f"write {row['id']} is unknown: it may or may not have landed; look at the database" \
        in refused["error"], refused


def test_a_data_source_stored_keeps_its_name(d: Daemon) -> None:
    made = make(d, "star_admin")

    again = discover.adopt(d.conn, d.settings, made["data_source_id"], "Reading list")

    assert again == made["collection"] == "reading_list"
    count = d.conn.execute(
        "SELECT COUNT(*) FROM data_sources WHERE id = ?", (made["data_source_id"],)
    ).fetchone()[0]
    assert count == 1


def test_a_failure_after_the_database_is_made_ends_the_row_failed(
    d: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("the collection could not be taken in")

    monkeypatch.setattr(discover, "adopt", broken)
    may_have_landed(d.service.handle({"op": "create_database", "profile": "star_admin", "caller": "t",
                                      "parent": {"page_id": ROOT}, "title": "Reading list",
                                      "properties": PROPERTIES}, os.getuid()))

    assert len(posted(d)) == 1
    (row,) = d.writes()
    assert row["state"] == "failed" and row["reason"] == "after the write landed: RuntimeError"


def test_two_data_sources_of_one_title_get_two_names(
    d: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The name is chosen and stored under the writer's lock: another thread that
    takes in a data source of the same title meanwhile waits, then takes the next
    name, never the same one (UNIQUE data_sources.collection)."""
    other_ds = _id(900)
    choose = sources.collection_name
    names: dict[str, str] = {}
    errors: list[sqlite3.Error] = []
    racers: list[threading.Thread] = []

    def other() -> None:
        try:
            names["other"] = discover.adopt(d.conn, d.settings, other_ds, "Twin")
        except sqlite3.Error as exc:
            errors.append(exc)

    def in_the_window(title: str, ds_id: str, taken: Any) -> str:
        name = choose(title, ds_id, taken)
        if ds_id != other_ds:
            racers.append(threading.Thread(target=other))
            racers[0].start()
            racers[0].join(timeout=0.5)  # with the lock held it waits, past this
        return name

    monkeypatch.setattr(discover, "collection_name", in_the_window)
    names["mine"] = discover.adopt(d.conn, d.settings, _id(901), "Twin")
    racers[0].join(timeout=5)

    assert errors == []
    assert names["mine"] == "twin"
    assert names["other"].startswith("twin_")
