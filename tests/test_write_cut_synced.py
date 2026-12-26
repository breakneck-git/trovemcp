"""The version of a page with a relation or people list of 25 or more covers the
whole list: the one `query` shows and the one a write checks are both taken from
the list read whole. An edit past the 25th member, synced or not, is a
`version_conflict`. Notion is the fake on 127.0.0.1, answering pages as Notion
does: such a list cut to its first 25, read whole through the property item
endpoint. Every id is invented.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from daemon import DS_MAIN, MAIN, NOW, P4, Daemon, main_page, page_id
from fake_notion import FakeNotion

from trove.catalog import Catalog
from trove.flatten import strip_volatile
from trove.settings import Settings, SyncSettings
from trove.sync import passes, relations, write
from trove.sync.pages import by_id
from trove.version import page_version

LATER = "2026-10-16T11:00:00.000Z"
LATER_PASS = "2026-10-17T08:00:00.000Z"
MANY = [page_id(100 + i) for i in range(30)]
CROWD = [page_id(300 + i) for i in range(30)]


def _mentions(ids: list[str]) -> list[dict]:
    """A text of a mention of each page `ids`, as Notion gives one."""
    return [{"type": "mention", "mention": {"type": "page", "page": {"id": i}},
             "plain_text": "x", "href": None, "annotations": {}} for i in ids]


MENTIONED = _mentions(MANY)


def _page(*, link: list[str] = MANY, who: list[str] = CROWD, edited: str = LATER,
          notes: list[dict] | None = None) -> dict:
    """P4 whole, as the fake keeps it: it answers with the lists cut."""
    page = main_page(4, link=link, edited=edited, notes=notes)
    page["properties"]["Who"]["people"] = [{"object": "user", "id": i} for i in who]
    return page


def _synced(daemon: Daemon) -> None:
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, NOW)


def _start(daemon: Daemon, fake: FakeNotion, link: list[str] = MANY) -> str:
    """P4 with its long lists, synced; the version `query` shows for it."""
    fake.cut_long_lists()
    fake.put_page(DS_MAIN, _page(link=link, edited="2026-10-16T10:00:00.000Z"))
    _synced(daemon)
    return _queried(daemon)


def _queried(daemon: Daemon, pid: str = P4) -> str:
    settings = Settings(sync=SyncSettings(), host=daemon.settings.host,
                        sources=daemon.settings.sources)
    items = Catalog(settings, now=lambda: datetime.now(UTC)).answer().load("example_db").items
    (item,) = [i for i in items if i["id"] == pid]
    return str(item["version"])


def _property_items(daemon: Daemon) -> int:
    return sum(1 for m, p in daemon.since_mark() if m == "GET" and "/properties/" in p)


# -- 1, 2. an edit past the 25th member ------------------------------------------


def test_a_relation_edited_past_its_25th_and_synced_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _start(daemon, fake)
    fake.put_page(DS_MAIN, _page(link=MANY[:29] + [page_id(200)], edited="2026-10-16T12:00:00Z"))
    _synced(daemon)

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Owner": MANY + [page_id(201)]})

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert fake.patches() == []


def test_people_edited_past_their_25th_and_synced_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _start(daemon, fake)
    fake.put_page(DS_MAIN, _page(who=CROWD[:29] + [page_id(400)], edited="2026-10-16T12:00:00Z"))
    _synced(daemon)

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Who": CROWD + [page_id(401)]})

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert fake.patches() == []


def test_people_edited_past_their_25th_and_not_synced_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _start(daemon, fake)
    fake.put_page(DS_MAIN, _page(who=CROWD[:29] + [page_id(400)], edited="2026-10-16T12:00:00Z"))

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Who": CROWD + [page_id(401)]})

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert fake.patches() == []


def test_long_lists_not_edited_are_written_whole(daemon: Daemon, fake: FakeNotion) -> None:
    version = _start(daemon, fake)

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Owner": MANY + [page_id(201)],
                                     "Who": CROWD + [page_id(401)]})

    assert answer["ok"] is True, answer
    ((_path, body),) = fake.patches()
    assert body["properties"]["eown"] == {"relation": [{"id": i} for i in MANY + [page_id(201)]]}
    assert body["properties"]["ewho"] == {"people": [{"id": i} for i in CROWD + [page_id(401)]]}
    # The version of the answer is the one query shows once the write is through.
    assert answer["version"] == _queried(daemon)


# -- 3. the version query shows is the one a write checks ------------------------


def test_the_version_query_shows_is_the_one_a_write_checks(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _start(daemon, fake)

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Done": True})

    assert answer["ok"] is True, answer
    assert answer["version"] == _queried(daemon) != version


def test_a_list_that_could_not_be_read_whole_is_the_same_for_both(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(r"/properties/ewho", 400, times=10_000)
    version = _start(daemon, fake)
    assert json.loads(daemon.conn.execute(
        "SELECT incomplete_json FROM pages WHERE id = ?", (P4,)).fetchone()[0]).keys() == {"ewho"}

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Done": True})

    assert answer["ok"] is True, answer


def test_a_list_that_cannot_be_read_now_does_not_stop_a_write_beside_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _start(daemon, fake)
    fake.fail(r"/properties/ewho", 400, times=10_000)

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Done": True})

    assert answer["ok"] is True, answer
    ((_path, body),) = fake.patches()
    assert body == {"properties": {"edon": {"checkbox": True}}}
    # The version answered marks the list unread, as query shows it now.
    assert answer["version"] == _queried(daemon) != version


def test_a_list_that_cannot_be_read_now_stops_a_write_of_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _start(daemon, fake)
    fake.fail(r"/properties/ewho", 400, times=10_000)

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Who": CROWD + [page_id(401)]})

    assert answer["ok"] is False and answer["code"] == "notion_error", answer
    assert "Who" in answer["error"]
    assert fake.patches() == []


def test_a_list_that_cannot_be_read_now_hides_no_edit_beside_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _start(daemon, fake)
    fake.fail(r"/properties/ewho", 400, times=10_000)
    edited = _page(edited="2026-10-16T12:00:00Z")
    edited["properties"]["Amount"]["number"] = 99
    fake.put_page(DS_MAIN, edited)

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Done": True})

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert fake.patches() == []


def test_a_list_that_cannot_be_read_now_hides_no_edit_synced_since_the_read(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _start(daemon, fake)
    edited = _page(edited="2026-10-16T12:00:00Z")
    edited["properties"]["Amount"]["number"] = 99
    fake.put_page(DS_MAIN, edited)
    _synced(daemon)
    fake.fail(r"/properties/ewho", 400, times=10_000)

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Done": True})

    assert answer["ok"] is False, answer
    assert fake.patches() == []


def _start_mentioned(daemon: Daemon, fake: FakeNotion) -> str:
    fake.cut_long_lists()
    fake.put_page(DS_MAIN, _page(notes=MENTIONED, edited="2026-10-16T10:00:00.000Z"))
    _synced(daemon)
    return _queried(daemon)


def test_a_text_that_cannot_be_read_now_stops_a_write_of_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _start_mentioned(daemon, fake)
    # Someone edits the text past its 25th mention; it cannot be read whole now.
    fake.put_page(DS_MAIN, _page(notes=_mentions(MANY[:29] + [page_id(200)]),
                                 edited="2026-10-16T12:00:00Z"))
    fake.fail(r"/properties/enot", 400, times=10_000)

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Notes": "over"}, allow_flatten=True)

    assert answer["ok"] is False and answer["code"] == "notion_error", answer
    assert "Notes" in answer["error"]
    assert fake.patches() == []


def test_a_text_the_sync_could_not_read_whole_stops_a_write_of_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail(r"/properties/enot", 400, times=10_000)
    version = _start_mentioned(daemon, fake)

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Notes": "over"}, allow_flatten=True)

    assert answer["ok"] is False and answer["code"] == "notion_error", answer
    assert fake.patches() == []


def test_a_text_read_whole_is_written(daemon: Daemon, fake: FakeNotion) -> None:
    version = _start_mentioned(daemon, fake)

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Notes": "over"}, allow_flatten=True)

    assert answer["ok"] is True, answer
    assert answer["version"] == _queried(daemon)


def test_a_text_edited_past_its_25th_mention_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _start_mentioned(daemon, fake)
    fake.put_page(DS_MAIN, _page(notes=_mentions(MANY[:29] + [page_id(200)]),
                                 edited="2026-10-16T12:00:00Z"))

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Notes": "over"}, allow_flatten=True)

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert fake.patches() == []


def test_a_list_whose_reading_always_waits_stops_the_write_before_it_is_sent(
    daemon: Daemon, fake: FakeNotion
) -> None:
    # Each read of the list waits before it fails: the look before the PATCH is
    # taken anew after every wait (`NotionClient.before_repeat`), and none holds.
    fake.fail(r"/properties/ewho", 503, times=10_000)
    version = _start(daemon, fake)

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Done": True})

    assert answer["ok"] is False and answer["code"] == "notion_error", answer
    assert fake.patches() == []


def test_a_list_longer_than_trove_reads_is_the_same_for_both(
    daemon: Daemon, fake: FakeNotion
) -> None:
    pages = daemon.settings.sync.relation_page_limit
    long = [page_id(10_000 + i) for i in range(100 * pages + 1)]
    version = _start(daemon, fake, link=long)
    assert "limit" in json.loads(daemon.conn.execute(
        "SELECT incomplete_json FROM pages WHERE id = ?", (P4,)).fetchone()[0])["eown"]

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Done": True})

    assert answer["ok"] is True, answer


def test_a_create_asked_again_answers_the_version_query_shows(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.cut_long_lists()
    request = {"op": "create_page", "profile": "wide", "parent": {"collection": "example_db"},
               "properties": {"Name": "Made", "Owner": MANY}, "idempotency_key": "k1"}
    made = daemon.call(**request)
    assert made["ok"] is True and made["created"] is True, made

    again = daemon.call(**request)

    assert again["ok"] is True and again["created"] is False, again
    assert again["version"] == made["version"] == _queried(daemon, made["id"])


# -- 4, 5. what it costs -----------------------------------------------------------


def test_a_pass_over_an_unchanged_long_page_reads_no_list(
    daemon: Daemon, fake: FakeNotion
) -> None:
    # Edited at the last pass: the next one lists it again.
    fake.cut_long_lists()
    fake.put_page(DS_MAIN, _page(edited=NOW))
    _synced(daemon)
    column = daemon.column(P4)
    daemon.mark = len(fake.requests)

    # The pass that runs between full ones: a page listed again at the version and
    # edit time it is stored at is not completed again. The full pass completes
    # every page it lists, as it did before.
    counters = passes.incremental_pass(daemon.conn, daemon.client, daemon.settings, MAIN,
                                       LATER_PASS)

    assert counters.pages_read >= 1
    assert _property_items(daemon) == 0
    assert daemon.column(P4) == column


def test_the_requests_of_a_write_to_a_page_with_long_lists(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _start(daemon, fake)
    daemon.mark = len(fake.requests)

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Owner": MANY + [page_id(201)]})

    assert answer["ok"] is True, answer
    # GET, both lists read whole for the version, PATCH, GET after and both lists
    # for the database, whose row gives the version of the answer. Each list takes
    # one request: 30 members, a property item page holds 100.
    page = f"/v1/pages/{P4}"
    lists = [("GET", f"{page}/properties/eown"), ("GET", f"{page}/properties/ewho")]
    sent = [(m, p.split("?")[0]) for m, p in daemon.since_mark()]
    assert sent == [("GET", page), *lists, ("PATCH", page), ("GET", page), *lists]
    assert answer["version"] == _queried(daemon)


# -- 7. what the version does not cover ------------------------------------------


def _held(daemon: Daemon) -> dict:
    """The lists of P4 Trove holds cut."""
    raw = daemon.conn.execute(
        "SELECT incomplete_json FROM pages WHERE id = ?", (P4,)).fetchone()[0]
    return json.loads(raw) if raw else {}


def test_a_write_of_a_list_longer_than_trove_reads_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    pages = daemon.settings.sync.relation_page_limit
    long = [page_id(10_000 + i) for i in range(100 * pages + 1)]
    version = _start(daemon, fake, link=long)

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Owner": [page_id(201)]})

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert "a list of 25 or more, longer than Trove reads" in answer["error"]
    assert fake.patches() == []


def test_a_write_of_a_text_longer_than_trove_reads_is_refused_naming_a_text(
    daemon: Daemon, fake: FakeNotion
) -> None:
    pages = daemon.settings.sync.relation_page_limit
    fake.cut_long_lists()
    long = _mentions([page_id(10_000 + i) for i in range(100 * pages + 1)])
    fake.put_page(DS_MAIN, _page(notes=long, edited="2026-10-16T10:00:00.000Z"))
    _synced(daemon)

    answer = daemon.call(profile="editor", page_id=P4, expected_version=_queried(daemon),
                         properties={"Notes": "over"}, allow_flatten=True)

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert "a text of 25 mentions or more, longer than Trove reads" in answer["error"]
    assert fake.patches() == []


def test_a_write_after_one_that_left_a_list_cut_waits_for_the_sync_to_read_it_whole(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _start(daemon, fake)
    # The second read of the list is the one for the database: it is refused, so
    # the row holds the list cut, and so does the version of the answer.
    fake.fail(r"/properties/eown", 400, times=1, after=1)
    first = daemon.call(profile="editor", page_id=P4, expected_version=version,
                        properties={"Owner": MANY + [page_id(201)]})
    assert first["ok"] is True, first
    assert "eown" in _held(daemon)
    assert first["version"] == _queried(daemon)

    # What the list holds past its 25th is not known: no edit can be told from none.
    refused = daemon.call(profile="editor", page_id=P4, expected_version=first["version"],
                          properties={"Owner": MANY + [page_id(202)]})
    assert refused["ok"] is False and refused["code"] == "version_conflict", refused
    # Reading it again would give the same version: the refusal names what to wait for.
    assert "Owner" in refused["error"] and "wait for a pass of the sync" in refused["error"]

    _synced(daemon)
    answer = daemon.call(profile="editor", page_id=P4, expected_version=_queried(daemon),
                         properties={"Owner": MANY + [page_id(202)]})

    assert answer["ok"] is True, answer


def test_members_removed_past_a_list_trove_holds_cut_are_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _start(daemon, fake)
    fake.fail(r"/properties/eown", 400, times=1)
    _synced(daemon)
    assert "eown" in _held(daemon)
    version = _queried(daemon)
    # What is left is the very 25 the row holds: the version must not be theirs.
    fake.put_page(DS_MAIN, _page(link=MANY[:25]))

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Done": True})

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert fake.patches() == []


def test_the_version_of_an_answer_is_of_what_the_write_read_not_of_a_later_row(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    version = _start(daemon, fake)
    sent = [*MANY, page_id(201)]
    real = relations.reread_reverse

    def meanwhile(*args: object, **kwargs: object) -> None:
        # Between the row the write stored and its answer: someone adds a member
        # past the 25th and a pass of the sync stores it.
        monkeypatch.undo()
        real(*args, **kwargs)  # type: ignore[arg-type]
        fake.put_page(DS_MAIN, _page(link=[*sent, page_id(202)], edited=NOW))
        _synced(daemon)

    monkeypatch.setattr(relations, "reread_reverse", meanwhile)
    first = daemon.call(profile="editor", page_id=P4, expected_version=version,
                        properties={"Owner": sent})
    assert first["ok"] is True, first
    assert first["version"] != _queried(daemon)

    answer = daemon.call(profile="editor", page_id=P4, expected_version=first["version"],
                         properties={"Owner": [*sent, page_id(203)]})

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert len(fake.patches()) == 1


def test_the_version_of_an_answer_is_of_what_the_write_stored_though_a_list_stayed_cut(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _start(daemon, fake)
    sent = [*MANY, page_id(201)]
    # The read of the list for the database is refused; as it is, someone adds a
    # member past the 25th, which a later reading of the list would take in.
    fake.fail(r"/properties/eown", 400, times=1, after=1,
              then=lambda: fake.put_page(DS_MAIN, _page(link=[*sent, page_id(202)], edited=NOW)))
    first = daemon.call(profile="editor", page_id=P4, expected_version=version,
                        properties={"Owner": sent})
    assert first["ok"] is True, first
    assert "eown" in _held(daemon)
    assert first["version"] == _queried(daemon)

    answer = daemon.call(profile="editor", page_id=P4, expected_version=first["version"],
                         properties={"Owner": [*sent, page_id(203)]})

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert len(fake.patches()) == 1


def _held_cut_by_a_failure(daemon: Daemon, fake: FakeNotion) -> str:
    """P4 synced with its Owner held cut, its reading refused once; the version
    `query` shows for it."""
    _start(daemon, fake)
    fake.fail(r"/properties/eown", 400, times=1)
    _synced(daemon)
    assert "eown" in _held(daemon)
    return _queried(daemon)


def test_a_trash_refused_over_a_list_held_cut_says_to_wait_for_the_sync(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _held_cut_by_a_failure(daemon, fake)

    answer = daemon.call(op="trash_page", profile="wide", page_id=P4, expected_version=version)

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert "Owner" in answer["error"] and "wait for a pass of the sync" in answer["error"]
    assert fake.patches() == []


def test_a_write_refused_before_its_patch_goes_again_over_a_list_held_cut_says_to_wait(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _held_cut_by_a_failure(daemon, fake)
    # The first look reads the list cut as the row holds it, so the write goes; the
    # look before the PATCH goes again reads it whole.
    fake.fail(r"/properties/eown", 400, times=1)
    fake.fail(f"/v1/pages/{P4}$", 429, times=1, method="PATCH", retry_after="0")

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Done": True})

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert "Owner" in answer["error"] and "wait for a pass of the sync" in answer["error"]
    assert len(fake.patches()) == 1


def test_a_write_whose_answer_was_lost_over_a_list_held_cut_says_to_wait(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _held_cut_by_a_failure(daemon, fake)
    # The first look reads the list cut as the row holds it, so the write goes; its
    # answer is lost, it did not land, and the look after it reads the list whole.
    fake.fail(r"/properties/eown", 400, times=1)
    fake.fail(f"/v1/pages/{P4}$", 503, times=1, method="PATCH")

    answer = daemon.call(profile="editor", page_id=P4, expected_version=version,
                         properties={"Done": True})

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert "Owner" in answer["error"] and "wait for a pass of the sync" in answer["error"]
    assert "has changed since" not in answer["error"], answer
    assert len(fake.patches()) == 1


def test_a_list_longer_than_trove_reads_is_no_reason_to_wait_for_the_sync(
    daemon: Daemon, fake: FakeNotion
) -> None:
    pages = daemon.settings.sync.relation_page_limit
    _start(daemon, fake, link=[page_id(10_000 + i) for i in range(100 * pages + 1)])
    assert "limit" in _held(daemon)["eown"]

    # A version the page is not at, nothing seen changed: no pass reads that list whole.
    answer = daemon.call(profile="editor", page_id=P4, expected_version="0" * 64,
                         properties={"Done": True})

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert "wait for a pass" not in answer["error"], answer


def _joins_after(monkeypatch: pytest.MonkeyPatch, fake: FakeNotion, module: object,
                 name: str) -> None:
    """Right after `module.name` stores the page a write just made, someone adds
    a member to its Owner past the 25th: a later reading of the list takes it in."""
    real = getattr(module, name)

    def meanwhile(*args: object, **kwargs: object) -> object:
        monkeypatch.undo()
        done = real(*args, **kwargs)
        # write_through(conn, client, settings, source, schema, page, ...)
        pid = args[5]["id"] if name == "write_through" else P4  # type: ignore[index]
        fake.page(pid)["properties"]["Owner"]["relation"].append({"id": page_id(202)})
        return done

    monkeypatch.setattr(module, name, meanwhile)


def test_the_version_of_a_create_is_of_what_it_stored_not_of_a_later_reading(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.cut_long_lists()
    _joins_after(monkeypatch, fake, passes, "write_through")
    made = daemon.call(op="create_page", profile="wide", parent={"collection": "example_db"},
                       properties={"Name": "Made", "Owner": MANY})
    assert made["ok"] is True, made
    assert made["version"] == _queried(daemon, made["id"])

    answer = daemon.call(profile="editor", page_id=made["id"], expected_version=made["version"],
                         properties={"Done": True})

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert fake.patches() == []


def test_the_version_of_a_trash_is_of_the_page_it_checked_not_of_a_later_reading(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    version = _start(daemon, fake)
    _joins_after(monkeypatch, fake, write, "mark_gone")
    trashed = daemon.call(op="trash_page", profile="wide", page_id=P4, expected_version=version)
    assert trashed["ok"] is True, trashed

    # A revert brings the page back only if it is still at the version the trash left.
    answer = daemon.call(op="revert", profile="wide", write_id=trashed["write_id"])

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert len(fake.patches()) == 1


def test_the_version_of_a_restore_is_of_what_it_stored_not_of_a_later_reading(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    version = _start(daemon, fake)
    trashed = daemon.call(op="trash_page", profile="wide", page_id=P4, expected_version=version)
    assert trashed["ok"] is True, trashed
    _joins_after(monkeypatch, fake, passes, "write_through")
    restored = daemon.call(op="restore_page", profile="wide", page_id=P4)
    assert restored["ok"] is True, restored
    assert restored["version"] == _queried(daemon)

    answer = daemon.call(profile="editor", page_id=P4, expected_version=restored["version"],
                         properties={"Done": True})

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert len(fake.patches()) == 2


# -- 6. a row of a version before ---------------------------------------------------


def test_a_revert_of_a_row_with_a_version_of_the_page_cut_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = _start(daemon, fake)
    made = daemon.call(profile="editor", page_id=P4, expected_version=version,
                       properties={"Done": True})
    assert made["ok"] is True, made
    # The row an earlier Trove kept: a version of the lists of the page as it answers, cut,
    # and nothing of the properties the write did not set.
    cut = page_version(strip_volatile(by_id(daemon.client.get_page(P4)["properties"])))
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET version_after = ?, "
            "after_json = json_remove(after_json, '$.fields') WHERE id = ?",
            (cut, made["write_id"]))
    sent = len(fake.patches())

    answer = daemon.call(op="revert", profile="editor", write_id=made["write_id"])

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert len(fake.patches()) == sent
