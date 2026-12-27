"""What Trove keeps of a person: `object`, `id`, `name` and `type`, nothing else.

An integration with the right to read email addresses gets them inside every
person object Notion gives, with the avatar and, for a bot, its owner. None of it
reaches the database or an answer, and the start of the sync takes it
out of the rows an older version wrote. The objects below are in the form Notion
gives them; every id, name and address is invented.
"""

from __future__ import annotations

import json
import signal
import sqlite3
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from daemon import DS_MAIN, P1, P2, T11, Daemon, _p, main_page, main_schema, text
from db_fixtures import SyncDb, write_toml
from fake_notion import BOT_ID, PERSON_ID, FakeNotion, database_of
from test_server_stdio import _calls, _payload
from test_sync_runner import CONFIG, DS_A, process_env, trove_sync, wait_for_runs

from trove import db
from trove.flatten import strip_record, strip_volatile
from trove.sync import people, rewrite, write, write_journal
from trove.version import canonical_json, page_version, schema_hash

MAIL = "ada.corran@example.test"
AVATAR = "https://example.test/avatar-ada.png"
PERSON = {"object": "user", "id": PERSON_ID, "name": "Ada Corran", "avatar_url": AVATAR,
          "type": "person", "person": {"email": MAIL}}
KEPT = {"object": "user", "id": PERSON_ID, "name": "Ada Corran", "type": "person"}
SENT = {"object": "user", "id": PERSON_ID}  # all Notion takes of a person in a text
BOT = {"object": "user", "id": BOT_ID, "name": "Example bot", "avatar_url": None,
       "type": "bot", "bot": {"owner": {"type": "user", "user": PERSON},
                              "workspace_name": "Example"}}
CHECKED = {"state": "verified", "verified_by": PERSON,
           "date": {"start": "2026-10-01T09:00:00.000Z", "end": None, "time_zone": None}}


def mention(person: dict = PERSON) -> dict:
    return {"type": "mention", "mention": {"type": "user", "user": person},
            "annotations": text("")[0]["annotations"], "plain_text": "@Ada Corran", "href": None}


def paragraph() -> dict:
    return {"object": "block", "id": "00000000-0000-4000-9000-000000000001",
            "type": "paragraph", "has_children": False, "created_by": PERSON,
            "last_edited_by": PERSON,
            "paragraph": {"rich_text": [mention()], "color": "default"}}


def properties() -> dict[str, dict]:
    """A property of each type that holds a person, by id."""
    return {
        "ewho": {"id": "ewho", "type": "people", "people": [PERSON, BOT]},
        "enot": {"id": "enot", "type": "rich_text", "rich_text": [*text("ask "), mention()]},
        "echk": {"id": "echk", "type": "verification", "verification": CHECKED},
        "emad": {"id": "emad", "type": "created_by", "created_by": PERSON},
        "eedt": {"id": "eedt", "type": "last_edited_by", "last_edited_by": BOT},
        "ecrw": {"id": "ecrw", "type": "rollup", "rollup": {
            "type": "array", "function": "show_original",
            "array": [{"type": "people", "people": [PERSON]},
                      {"type": "created_by", "created_by": PERSON}]}},
    }


def dump(conn: sqlite3.Connection) -> dict[str, list[tuple]]:
    """Every row of every table of the database."""
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return {name: [tuple(r) for r in conn.execute(f'SELECT * FROM "{name}"')] for name in names}


def holds_no_mail(value: Any) -> None:
    said = repr(value)
    assert MAIL not in said
    assert AVATAR not in said


# -- the rule ------------------------------------------------------------------


def test_a_person_is_kept_by_four_keys_wherever_a_property_holds_one() -> None:
    kept = strip_volatile(properties())

    holds_no_mail(kept)
    assert kept["ewho"]["people"] == [KEPT, {k: BOT[k] for k in ("object", "id", "name", "type")}]
    assert kept["enot"]["rich_text"] == [*text("ask "), mention(KEPT)]
    assert kept["echk"]["verification"] == {**CHECKED, "verified_by": KEPT}
    assert kept["emad"]["created_by"] == KEPT
    assert kept["ecrw"]["rollup"]["array"][0]["people"] == [KEPT]


def test_a_key_notion_adds_to_a_person_later_is_not_kept() -> None:
    later = {**PERSON, "contact": {"address": MAIL}}
    kept = strip_volatile({"p": {"id": "p", "type": "people", "people": [later]}})
    assert kept["p"]["people"] == [KEPT]


def test_a_person_with_the_id_alone_and_an_email_property_stay_as_they_are() -> None:
    given: dict[str, dict] = {
        "a": {"id": "a", "type": "people", "people": [{"object": "user", "id": PERSON_ID}]},
        "b": {"id": "b", "type": "email", "email": MAIL},
    }
    assert strip_volatile(given) == given


def test_the_version_of_a_page_is_the_same_without_the_addresses() -> None:
    assert page_version(strip_volatile(properties())) == page_version(properties())


def test_a_record_loses_a_person_in_any_key_but_what_the_caller_asked() -> None:
    """`asked` holds what the caller sent, its values by the names of the properties:
    a database may have properties called `object` and `id`."""
    asked = {"properties": {"object": "user", "id": "7", "Site": "https://example.test"}}
    kept = strip_record({"asked": asked, "description": [mention()], "created_by": PERSON})
    assert kept == {"asked": asked, "description": [mention(KEPT)], "created_by": KEPT}


# -- the sync and the writes ---------------------------------------------------


@pytest.fixture
def daemon(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    """The daemon over a collection with a person in every place Notion puts one."""
    fake.add_source(DS_MAIN, {
        "title": [*text("Example "), mention()], "description": [mention()],
        "created_by": PERSON, "last_edited_by": PERSON,
        "properties": {
            **main_schema(),
            "Check": _p("echk", "Check", "verification"),
            "Made by": _p("emad", "Made by", "created_by"),
            "Edited by": _p("eedt", "Edited by", "last_edited_by"),
            "Crew": _p("ecrw", "Crew", "rollup", {"function": "show_original"}),
        }})
    held = properties()
    page = main_page(1, link=[T11])
    page["created_by"] = page["last_edited_by"] = PERSON
    for name, pid in (("Who", "ewho"), ("Notes", "enot"), ("Check", "echk"),
                      ("Made by", "emad"), ("Edited by", "eedt"), ("Crew", "ecrw")):
        page["properties"][name] = held[pid]
    fake.put_page(DS_MAIN, page)
    d = Daemon(short_dir, fake)
    yield d
    d.close()


def test_no_column_holds_an_address_after_a_pass(daemon: Daemon) -> None:
    assert daemon.props(P1)["ewho"]["people"][0] == KEPT
    holds_no_mail(dump(daemon.conn))


def test_a_write_of_a_page_keeps_and_answers_no_address(daemon: Daemon) -> None:
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       allow_flatten=True, properties={
                           "Notes": "plain now", "Who": [PERSON_ID],
                           "Check": {"state": "unverified"}})

    assert done["ok"] is True, done
    assert done["diff"]["Check"][0]["verified_by"] == KEPT
    holds_no_mail(done)
    holds_no_mail(dump(daemon.conn))


def test_a_revert_puts_back_a_mention_though_notion_gives_the_address_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The row holds the text without the address, the page read now has it: that is
    no edit, neither before the write nor after it."""
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       properties={"Amount": 5, "Notes": "plain"}, allow_flatten=True)
    assert done["ok"] is True, done
    fake.page(P1)["properties"]["Who"]["people"] = [
        {**PERSON, "avatar_url": AVATAR + "?2"}, BOT]

    back = daemon.revert(done["write_id"])

    assert back["ok"] is True, back
    sent = fake.patches()[-1][1]["properties"]["enot"]["rich_text"]
    assert sent[1]["mention"] == {"type": "user", "user": SENT}
    holds_no_mail(back)
    holds_no_mail(dump(daemon.conn))


@pytest.mark.parametrize("held", [KEPT, PERSON, BOT], ids=["kept", "older row", "bot"])
def test_a_revert_names_a_person_by_id_alone_and_its_dry_run_shows_that(
    daemon: Daemon, fake: FakeNotion, held: dict
) -> None:
    """Whatever the row holds of the person (a row of an older version has it whole),
    the request has what Notion takes, and the row stays as it was."""
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       properties={"Notes": "plain"}, allow_flatten=True)
    assert done["ok"] is True, done
    row = daemon.writes()[-1]
    before = json.loads(row["before_json"])
    texts = _mentioning(before)
    assert texts, before
    for item in texts:
        item["mention"]["user"] = held
    with write.transaction(daemon.conn):
        daemon.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?",
                            (canonical_json(before), row["id"]))

    shown = daemon.revert(done["write_id"], dry_run=True)
    back = daemon.revert(done["write_id"])

    assert shown["ok"] is True, shown
    assert back["ok"] is True, back
    body = fake.patches()[-1][1]
    assert body["properties"]["enot"]["rich_text"][1]["mention"]["user"] == {
        "object": "user", "id": held["id"]}
    assert shown["notion_request"]["body"] == body
    kept = daemon.conn.execute("SELECT before_json FROM writes WHERE id = ?",
                               (row["id"],)).fetchone()[0]
    assert kept == canonical_json(before)


def _mentioning(value: Any) -> list[dict]:
    """The rich text items in a JSON `value` that mention a person."""
    if isinstance(value, list):
        return [found for v in value for found in _mentioning(v)]
    if not isinstance(value, dict):
        return []
    if value.get("type") == "mention":
        return [value]
    return [found for v in value.values() for found in _mentioning(v)]


def test_a_revert_of_a_title_and_a_description_names_a_person_by_id_alone(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _owned(daemon)
    fake.database(database_of(DS_MAIN)).update(
        title=[*text("Example "), mention()], description=[mention()])
    for request, keys in (
        ({"op": "update_database", "title": "Plain", "description": "Plain"},
         {"title", "description"}),
        ({"op": "update_schema", "expected_schema_hash": _schema_hash(daemon),
          "changes": [{"op": "set_title", "title": "Renamed"}]}, {"title"}),
    ):
        done = daemon.call(profile="owner", collection="example_db", **request)
        assert done["ok"] is True, done
        undo = {"op": "revert", "profile": "owner", "write_id": done["write_id"]}

        shown = daemon.call(**undo, dry_run=True)
        back = daemon.call(**undo)

        assert back["ok"] is True, back
        body = fake.patches()[-1][1]
        assert set(body) == keys
        for key in keys:
            assert [i["mention"]["user"] for i in _mentioning(body[key])] == [SENT]
        assert shown["notion_request"]["body"] == body


@pytest.mark.parametrize("key", ["title", "description"])
def test_a_revert_of_a_revert_takes_a_person_named_otherwise_for_the_same(
    daemon: Daemon, fake: FakeNotion, key: str
) -> None:
    """Notion names a person in the answer to a write of a database, and calls them
    "@Anonymous" in a read of it: no edit made since. A text edited since is one, and
    so is another person in the same place."""
    _owned(daemon)
    held = fake.database(database_of(DS_MAIN))
    held[key] = [*text("Ask "), mention()]
    done = daemon.call(op="update_database", profile="owner", collection="example_db",
                       **{key: "Plain"})
    for _ in range(3):
        assert done["ok"] is True, done
        done = daemon.call(op="revert", profile="owner", write_id=done["write_id"])
    assert done["ok"] is True, done
    assert [i["mention"]["user"]["id"] for i in _mentioning(held[key])] == [PERSON_ID]

    now = held[key]
    for edited in ([*text("Tell "), now[1]], [now[0], mention({**PERSON, "id": BOT_ID})]):
        held[key] = edited
        back = daemon.call(op="revert", profile="owner", write_id=done["write_id"])
        assert back["code"] == "version_conflict" and key in back["error"], back
        assert held[key] == edited


def test_a_revert_of_a_revert_of_the_title_of_a_data_source_goes_by_the_person(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _owned(daemon)
    done = daemon.call(op="update_schema", profile="owner", collection="example_db",
                       expected_schema_hash=_schema_hash(daemon),
                       changes=[{"op": "set_title", "title": "Renamed"}])
    assert done["ok"] is True, done
    back = daemon.call(op="revert", profile="owner", write_id=done["write_id"])
    assert back["ok"] is True, back
    held = fake.source(DS_MAIN)
    (item,) = _mentioning(held["title"])
    item["mention"]["user"], item["plain_text"] = SENT, "@Anonymous"

    again = daemon.call(op="revert", profile="owner", write_id=back["write_id"])

    assert again["ok"] is True, again


def _owned(d: Daemon) -> None:
    (d.root / "profiles.toml").write_text(
        '[profiles.owner]\nwrite = ["*"]\ndelete = ["*"]\nadmin = ["*"]\n')


def test_a_lost_answer_is_told_apart_by_the_text_without_the_address(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The PATCH did not land and its answer was lost: the page holds what it held,
    its address too, so the write goes again."""
    fake.fail(path_regex=f"/v1/pages/{P1}$", method="PATCH", status=502, times=1)
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       properties={"Notes": "plain"}, allow_flatten=True)
    assert done["ok"] is True, done
    holds_no_mail(dump(daemon.conn))


def test_writes_of_a_database_and_of_a_view_keep_no_address(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _owned(daemon)
    fake.database(database_of(DS_MAIN)).update(
        title=[*text("Example "), mention()], description=[mention()], created_by=PERSON)
    made = daemon.call(op="create_view", profile="owner", collection="example_db",
                       name="By owner", type="table")
    assert made["ok"] is True, made
    fake.views()[made["view"]["id"]].update(created_by=PERSON, last_edited_by=PERSON)

    answers = [made]
    for request in (
        {"op": "update_database", "collection": "example_db", "description": "Plain"},
        {"op": "update_schema", "collection": "example_db",
         "expected_schema_hash": _schema_hash(daemon),
         "changes": [{"op": "set_title", "title": "Renamed"}]},
        {"op": "list_views", "collection": "example_db"},
        {"op": "delete_view", "view_id": made["view"]["id"]},
    ):
        answers.append(daemon.call(profile="owner", **request))
        assert answers[-1]["ok"] is True, answers[-1]

    rows = daemon.writes()
    assert json.loads(rows[1]["before_json"])["description"] == [
        {**mention(SENT), "plain_text": "@Anonymous"}]
    assert json.loads(rows[-1]["before_json"])["created_by"] == KEPT
    holds_no_mail(answers)
    holds_no_mail(dump(daemon.conn))
    back = daemon.call(op="revert", profile="owner", write_id=rows[1]["id"])
    assert back["ok"] is True, back


def _schema_hash(d: Daemon) -> str:
    held = d.conn.execute("SELECT schema_json FROM data_sources WHERE id = ?",
                          (DS_MAIN,)).fetchone()[0]
    return schema_hash(json.loads(held)["properties"])


def test_bodies_and_comments_name_a_person_and_give_no_address(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.put_children(P1, [paragraph()])
    added = daemon.call(op="add_comment", profile="editor", page_id=P1, text="hello",
                        idempotency_key="k1")
    assert added["ok"] is True, added
    fake.comments()[0].update(created_by=PERSON, rich_text=[mention()])

    body = daemon.read_ok(P1)
    said = daemon.call(op="list_comments", page_id=P1)
    changed = daemon.call(op="append_body", profile="wide", page_id=P1, markdown="new text",
                          expected_body_version=body["body_version"])

    assert "@Ada Corran" in body["markdown"]
    assert said["comments"][0]["created_by"] == PERSON_ID
    assert changed["ok"] is True, changed
    holds_no_mail([body, said, changed])
    holds_no_mail(dump(daemon.conn))


def test_an_answer_without_the_id_of_the_integration_is_not_repeated_in_the_error(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(daemon.client, "get_self",
                        lambda: {k: v for k, v in BOT.items() if k != "id"})
    with pytest.raises(Exception, match="answered no id") as told:
        daemon.service._page_creates.bot()
    holds_no_mail(str(told.value))


# -- the rows an older version wrote -------------------------------------------


def older_rows(conn: sqlite3.Connection, ids: list[str]) -> None:
    """Rows as a version before this one wrote them: the pages `ids`, the schema of
    the first collection, two rows of the journal."""
    with write.transaction(conn):
        for one in ids:
            held = json.loads(conn.execute(
                "SELECT props_json FROM pages WHERE id = ?", (one,)).fetchone()[0])
            conn.execute("UPDATE pages SET props_json = ? WHERE id = ?",
                         (canonical_json({**held, **properties()}), one))
        conn.execute("UPDATE data_sources SET schema_json = json_set(schema_json, "
                     "'$.description', json(?)) WHERE rowid = 1", (json.dumps([mention()]),))
        for value in ({"properties": properties()}, {"description": [mention()]}):
            conn.execute(
                "INSERT INTO writes(created_at, op, state, before_json, after_json) "
                "VALUES ('2026-12-01T00:00:00Z', 'update_page', 'done', ?, ?)",
                (canonical_json(value), canonical_json(value)))


def started(conn: sqlite3.Connection, at: str) -> None:
    """The process of this version that starts at `at`, as the runner records it."""
    with write.transaction(conn):
        people.claim(conn, at)
        write.record_process_start(conn, at)


def revs(conn: sqlite3.Connection) -> dict[str, int]:
    return dict(tuple(r) for r in conn.execute("SELECT collection, data_rev FROM sync_state"))


@pytest.fixture
def old(sync_db: SyncDb) -> sqlite3.Connection:
    """A database with addresses in rows of `loans`, one of them gone."""
    conn = sync_db.conn
    ids = [r[0] for r in conn.execute(
        "SELECT p.id FROM pages p JOIN data_sources d ON d.id = p.data_source_id "
        "WHERE d.collection = 'loans' ORDER BY p.id")]
    assert len(ids) > 1
    older_rows(conn, ids)
    conn.execute("UPDATE pages SET gone_at = '2026-10-18T00:00:00.000Z' WHERE id = ?", (ids[0],))
    assert MAIL in repr(dump(conn))
    return conn


def test_the_start_takes_the_addresses_out_of_old_rows_and_a_second_changes_nothing(
    old: sqlite3.Connection,
) -> None:
    def rest() -> list[tuple]:
        return [tuple(r) for r in old.execute(
            "SELECT id, version, last_edited_time, synced_at, gone_at, fetched_at FROM pages")]

    before, was = rest(), revs(old)

    assert people.scrub(old) > 0

    holds_no_mail(dump(old))
    assert KEPT["name"] in repr(dump(old))
    assert rest() == before
    # A server that holds the collection in memory reads it anew; the others are left.
    now = revs(old)
    assert {name for name in now if now[name] != was[name]} == {"loans"}

    held = dump(old)
    assert people.scrub(old) == 0
    assert dump(old) == held


def test_a_start_stopped_part_way_is_made_whole_by_the_next(
    old: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole = sqlite3.connect(":memory:")
    old.backup(whole)
    monkeypatch.setattr(rewrite, "BATCH", 1)
    commit = write.transaction

    def with_mail(conn: sqlite3.Connection) -> int:
        return conn.execute("SELECT count(*) FROM pages WHERE instr(props_json, ?)",
                            (MAIL,)).fetchone()[0]

    first = with_mail(old)

    def stopping(conn: sqlite3.Connection) -> Any:
        if with_mail(conn) < first:
            raise KeyboardInterrupt
        return commit(conn)

    monkeypatch.setattr(write, "transaction", stopping)
    with pytest.raises(KeyboardInterrupt):
        people.scrub(old)
    monkeypatch.setattr(write, "transaction", commit)
    assert with_mail(old) == first - 1

    people.scrub(old)

    holds_no_mail(dump(old))
    kept = {t: rows for t, rows in dump(old).items() if t != "sync_state"}
    people.scrub(whole)
    assert kept == {t: rows for t, rows in dump(whole).items() if t != "sync_state"}


UNREADABLE = pytest.mark.parametrize(
    "spoiled", ['{"object": "user", "email": "' + MAIL, '["user", "' + MAIL + '", ' + "[" * 200_000,
                '{"object": "user", "email": "' + MAIL + '", "name": "\\ud800"}'],
    ids=["cut short", "too deep", "half a character"])


@UNREADABLE
def test_a_text_the_scrub_cannot_read_stops_no_start(
    old: sqlite3.Connection, spoiled: str
) -> None:
    """Nothing reads anew a row of the journal or a page marked gone: what such a text holds
    of a person goes with all of it. That of a live page or of a collection stands until a
    full pass reads it anew: emptied, it would answer for no value where there is one. The
    rows after it are gone through."""
    gone, live = (old.execute(
        f"SELECT min(rowid) FROM pages WHERE gone_at IS {null}").fetchone()[0]
        for null in ("NOT NULL", "NULL"))
    old.execute("UPDATE pages SET props_json = ? WHERE rowid IN (?, ?)", (spoiled, gone, live))
    old.execute("UPDATE data_sources SET schema_json = ? WHERE rowid = 1", (spoiled,))
    old.execute("UPDATE writes SET before_json = ? WHERE id = (SELECT min(id) FROM writes)",
                (spoiled,))

    assert people.scrub(old) > 0

    held = dump(old)
    assert old.execute("SELECT before_json FROM writes ORDER BY id").fetchone()[0] == "null"
    texts = dict(old.execute("SELECT rowid, props_json FROM pages").fetchall())
    assert (texts.pop(gone), texts.pop(live)) == ("{}", spoiled)
    schemas = dict(old.execute("SELECT rowid, schema_json FROM data_sources").fetchall())
    assert schemas.pop(1) == spoiled
    holds_no_mail([texts, schemas, held["writes"]])
    assert people.scrub(old) == 0
    assert dump(old) == held


@UNREADABLE
@pytest.mark.parametrize("spelled", [str, str.upper, lambda i: i.replace("-", "")],
                         ids=["dashed", "in capitals", "without dashes"])
def test_a_text_the_scrub_cannot_read_goes_from_a_collection_left_out(
    old: sqlite3.Connection, spelled: Callable[[str], str], spoiled: str
) -> None:
    """However [sync] exclude and the row spell the id."""
    ds_id, live = old.execute(
        "SELECT data_source_id, id FROM pages WHERE gone_at IS NULL LIMIT 1").fetchone()
    old.execute("UPDATE pages SET props_json = ? WHERE id = ?", (spoiled, live))
    old.execute("UPDATE data_sources SET schema_json = ? WHERE id = ?", (spoiled, ds_id))

    people.scrub(old, exclude=[spelled(ds_id)])

    assert old.execute(
        "SELECT p.props_json, d.schema_json FROM pages p JOIN data_sources d "
        "ON d.id = p.data_source_id WHERE p.id = ?", (live,)).fetchone()[:] == ("{}", "{}")


SIGNED: dict[str, Any] = {"type": "file", "file": {
    "url": "https://files.example.test/a?sig=1", "expiry_time": "2026-12-01T01:00:00.000Z"}}


@pytest.mark.parametrize("held", [
    {"icon": {**SIGNED, "type": ["file"]}},
    {"properties": {"f": {"type": "files", "files": [{**SIGNED, "type": {"file": 1}}]}}},
], ids=["icon", "file"])
@pytest.mark.parametrize("scrub", [people.scrub, write_journal.scrub_signed_links],
                         ids=["people", "links"])
def test_a_file_of_no_type_notion_has_in_a_row_of_the_journal_stops_no_start(
    old: sqlite3.Connection, scrub: Any, held: dict
) -> None:
    """Whether it holds a signed link cannot be told: the text goes as one not read."""
    old.execute("UPDATE writes SET before_json = ? WHERE id = (SELECT min(id) FROM writes)",
                (canonical_json({**held, "by": PERSON}),))

    assert scrub(old) > 0

    assert old.execute("SELECT before_json FROM writes ORDER BY id").fetchone()[0] == "null"
    assert scrub(old) == 0


@pytest.mark.parametrize(("table", "scrub"), [
    ("pages", people.scrub), ("writes", people.scrub),
    ("writes", write_journal.scrub_signed_links),
], ids=["people-pages", "people-writes", "links-writes"])
def test_what_another_process_writes_during_the_scrub_is_kept(
    sync_db: SyncDb, table: str, scrub: Any
) -> None:
    """A daemon of 0.3.2 or older takes no lock on the database, so it may be at work
    beside this one. Here it writes the row right before the first transaction of the
    scrub begins, the last moment SQLite lets it."""
    conn = sync_db.conn
    column, where = ("props_json", "id") if table == "pages" else ("before_json", "rowid")

    def value(text_: str) -> str:
        return canonical_json({**properties(), "left": {"id": "left", "type": "rich_text",
                                                         "rich_text": text(text_)},
                               "icon": SIGNED})

    if table == "pages":
        row = conn.execute("SELECT id FROM pages ORDER BY rowid LIMIT 1").fetchone()[0]
        conn.execute("UPDATE pages SET props_json = ? WHERE id = ?", (value("first"), row))
    else:
        row = conn.execute(
            "INSERT INTO writes(created_at, op, state, before_json) "
            "VALUES ('2026-12-01T00:00:00Z', 'update_page', 'pending', ?)",
            (value("first"),)).lastrowid
    other = sqlite3.connect(sync_db.path, isolation_level=None, timeout=1)
    wrote: list[str] = []

    def meanwhile(sql: str) -> None:
        if sql.startswith("BEGIN") and not wrote:
            other.execute(f"UPDATE {table} SET {column} = ? WHERE {where} = ?",
                          (value("second"), row))
            wrote.append(sql)

    conn.set_trace_callback(meanwhile)
    changed = scrub(conn)
    conn.set_trace_callback(None)
    other.close()

    assert wrote and changed == 1
    held = conn.execute(f"SELECT {column} FROM {table} WHERE {where} = ?", (row,)).fetchone()[0]
    assert json.loads(held)["left"]["rich_text"] == text("second")
    holds_no_mail(held)


def test_a_start_after_one_of_this_version_reads_no_row(old: sqlite3.Connection) -> None:
    people.scrub(old)
    started(old, "2026-12-20T00:00:00.000Z")
    asked: list[str] = []
    old.set_trace_callback(asked.append)

    assert people.scrub(old) == 0

    old.set_trace_callback(None)
    assert asked and all("sync_meta" in sql for sql in asked)


def test_what_an_older_daemon_wrote_after_a_downgrade_goes_at_the_next_start(
    old: sqlite3.Connection,
) -> None:
    """The older daemon writes pages, new rows of the journal and, taking up a call
    again, a row from before the downgrade."""
    people.scrub(old)
    started(old, "2026-12-20T00:00:00.000Z")
    with write.transaction(old):
        write.record_process_start(old, "2026-12-21T00:00:00.000Z")
    older_rows(old, [r[0] for r in old.execute("SELECT id FROM pages LIMIT 3")])
    old.execute("UPDATE writes SET after_json = ? WHERE id = (SELECT MIN(id) FROM writes)",
                (canonical_json({"properties": properties()}),))

    assert people.scrub(old) > 0

    holds_no_mail(dump(old))


def _body_kept(path: Path, page_id: str, deadline_s: float = 30) -> bool:
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        reader = db.open_reader(path)
        try:
            if reader.execute("SELECT 1 FROM bodies WHERE page_id = ? AND markdown IS NOT NULL",
                              (page_id,)).fetchone():
                return True
        finally:
            reader.close()
        time.sleep(0.05)
    return False


@UNREADABLE
def test_the_process_leaves_no_address_in_the_database_or_the_answers(
    tmp_path: Path, short_dir: Path, fake: FakeNotion, spoiled: str
) -> None:
    """`trove-sync` over a database of an older version and a Notion that gives the
    addresses: neither the file nor an answer has one. Nor does the file where a collection
    taken out of the sync since holds a text that cannot be read: no pass reads it anew."""
    schema = {"Name": _p("title", "Name", "title"), **{
        name: _p(pid, name, prop["type"]) for name, (pid, prop) in zip(
            ("Who", "Notes", "Check", "Made by", "Edited by", "Crew"),
            properties().items(), strict=True)}}
    fake.add_source(DS_A, {"title": [mention()], "description": [mention()],
                           "properties": schema})
    names = {entry["id"]: name for name, entry in schema.items()}
    fake.put_page(DS_A, {
        "id": P2, "last_edited_time": "2026-10-16T10:00:00.000Z", "created_by": PERSON,
        "properties": {"Name": {"id": "title", "type": "title", "title": [mention()]},
                       **{names[pid]: prop for pid, prop in properties().items()}}})
    fake.put_children(P2, [paragraph()])
    path = tmp_path / "t.db"
    conn = db.open_writer(path)
    older_rows(conn, [])
    with write.transaction(conn):
        conn.execute("INSERT INTO data_sources(id, collection, schema_json) VALUES (?, ?, ?)",
                     (DS_MAIN, "left_out", spoiled))
        conn.execute(
            "INSERT INTO pages(id, data_source_id, props_json, version, last_edited_time, "
            "created_time, synced_at) VALUES (?, ?, ?, '', ?, ?, ?)",
            (P1, DS_MAIN, spoiled, *["2026-10-16T10:00:00.000Z"] * 3))
    db.close_writer(conn, path)
    config = (CONFIG.replace("[sync]\n", f'[sync]\nexclude = ["{DS_MAIN.upper()}"]\n')
              + "\n[bodies]\nenabled = true\n")
    proc = subprocess.Popen([trove_sync()], env=process_env(tmp_path, fake.base_url, config),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        seen = wait_for_runs(path, {"full", "incremental_idle"})
        assert _body_kept(path, P2), "the body was not read"
        proc.send_signal(signal.SIGTERM)
        said, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == 0 and "full" in seen, err.decode()
    holds_no_mail([said.decode(), err.decode()])

    check = sqlite3.connect(path)
    holds_no_mail(dump(check))
    env = {"TROVE_HOST": "example-host", "TROVE_DB": str(path)}
    _names, results = _calls(tmp_path / "trove.toml", [
        ("query", {"collection": "loans"}), ("read_body", {"page_id": P2}),
        ("describe", {}), ("inspect_sync", {}), ("search", {"text": "Ada"}),
        ("aggregate", {"collection": "loans", "group_by": "Who"}),
    ], env)
    # The journal is a tool of a server with `[write]` alone.
    writing = tmp_path / "writing.toml"
    writing.write_text(config + write_toml(short_dir / "absent.sock", tmp_path / "absent.toml"))
    _names, journal = _calls(writing, [("list_writes", {}), ("list_writes", {"id": 1})], env)
    told = [_payload(result) for result in [*results, *journal]]
    assert told[0]["items"][0]["Check"]["verified_by"] == KEPT
    assert told[0]["items"][0]["Who"] == sorted([PERSON_ID, BOT_ID])
    holds_no_mail(told)
