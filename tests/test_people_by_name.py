"""A person written by name: `create_page`, `update_page` and `update_page_destructive`
take in a people property a name in place of an id.

The name is looked for among the users `GET /v1/users` lists and the people and groups
in the pages Trove holds; one bearer of it goes to Notion as an id, any other count is a
refusal that lists who may be meant. The daemon is that of `daemon.py`; every id, name
and address is invented.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

import pytest
from daemon import DS_MAIN, MAIN, P1, P2, Daemon, page_id
from fake_notion import FakeNotion
from test_people_kept import dump
from test_write_create import _left_for_a_look, age, create, created_ids
from test_write_files import BRIEF, HOSTED
from test_write_new_field import SCHEMA

from trove import db
from trove.sync import passes, people_ids
from trove.sync.page_create import PageCreates

ADA, BEN, CLEO, GUEST, GROUP = (page_id(700 + n) for n in range(5))
MAIL = "ada.corran@example.test"
USERS = "^/v1/users$"
RIGHT = "Read user information without email addresses"


def user(uid: str, name: str | None, kind: str = "person") -> dict:
    """One of `GET /v1/users`, as a token with the right to addresses gets it."""
    return {"object": "user", "id": uid, "name": name, "type": kind,
            "avatar_url": f"https://example.test/{uid}.png",
            kind: {"email": MAIL} if kind == "person" else {}}


def group(uid: str, name: str) -> dict:
    return {"object": "group", "id": uid, "name": name}


def on_page(d: Daemon, fake: FakeNotion, pid: str, *people: dict) -> None:
    """The people are in Who of the page, and a pass of the sync has read them there."""
    fake.page(pid)["properties"]["Who"]["people"] = list(people)
    passes.full_pass(d.conn, d.client, d.settings, MAIN, db.utc_now())
    assert [p["id"] for p in d.props(pid)["ewho"]["people"]] == [p["id"] for p in people]
    d.mark = len(fake.requests)


def update(d: Daemon, who: Any, pid: str = P1, **extra: Any) -> dict:
    extra.setdefault("expected_version", d.version(pid))
    return d.call(profile="editor", page_id=pid, **{"properties": {"Who": who}, **extra})


def make(d: Daemon, who: Any, **extra: Any) -> dict:
    return create(d, **{"properties": {"Who": who}, **extra})


BOTH = pytest.mark.parametrize("write", [make, update], ids=["create_page", "update_page"])
Write = Callable[..., dict]


def sent_ids(d: Daemon) -> list[list[str]]:
    """The people of each write sent to Notion since the mark."""
    return [[p["id"] for p in body["properties"]["ewho"]["people"]]
            for method, _path, body, _headers in d.requests() if method in ("POST", "PATCH")
            and "properties" in body]


def looked(d: Daemon) -> int:
    """How many requests for the users of the workspace since the mark."""
    return len(d.sent(writes_only=False, prefix="/v1/users?"))


def refused(d: Daemon, answer: dict, code: str = "invalid_value") -> str:
    """The words of a refusal, with nothing written in Notion."""
    assert (answer["ok"], answer["code"]) == (False, code), answer
    assert d.sent() == []
    return answer["error"]


# -- one bearer of the name ----------------------------------------------------------


@pytest.mark.parametrize("name", ["Ada Corran", "  ada CORRAN "], ids=["as is", "case, spaces"])
@BOTH
def test_a_name_goes_to_notion_as_the_id_of_the_one_who_bears_it(
    daemon: Daemon, fake: FakeNotion, write: Write, name: str
) -> None:
    fake.put_users(user(BEN, "Ben Oduya"), user(ADA, "Ada Corran"))

    answer = write(daemon, [name])

    assert answer["ok"] is True, answer
    assert sent_ids(daemon) == [[ADA]]
    assert answer["page"]["Who"] == [ADA] and answer["diff"]["Who"][1] == [ADA]


def test_update_page_destructive_takes_a_name_too(daemon: Daemon, fake: FakeNotion) -> None:
    fake.put_users(user(ADA, "Ada Corran"))
    fake.page(P1)["properties"]["Files"]["files"] = [HOSTED]
    on_page(daemon, fake, P1)

    answer = daemon.call(op="update_page_destructive", profile="editor", page_id=P1,
                         expected_version=daemon.version(P1),
                         properties={"Files": [BRIEF], "Who": ["Ada Corran"]})

    assert answer["ok"] is True, answer
    assert sent_ids(daemon) == [[ADA]]


def test_a_name_on_the_last_page_of_the_users_is_found(daemon: Daemon, fake: FakeNotion) -> None:
    fake.put_users(*(user(page_id(1000 + n), f"Person {n}") for n in range(230)),
                   user(ADA, "Ada Corran"))

    answer = make(daemon, ["Ada Corran"])

    assert answer["ok"] is True, answer
    assert (sent_ids(daemon), looked(daemon)) == ([[ADA]], 3)


@BOTH
@pytest.mark.parametrize(("who", "name"), [
    (user(GUEST, "Gil Guest"), "gil guest"), (group(GROUP, "Editors"), "Editors"),
], ids=["a guest", "a group"])
def test_one_the_users_do_not_list_is_found_in_the_pages_trove_holds(
    daemon: Daemon, fake: FakeNotion, write: Write, who: dict, name: str
) -> None:
    fake.put_users(user(ADA, "Ada Corran"))
    on_page(daemon, fake, P2, who)

    answer = write(daemon, [name])

    assert answer["ok"] is True, answer
    assert sent_ids(daemon) == [[who["id"]]]


def test_a_person_only_a_page_in_the_trash_holds_is_not_found(
    daemon: Daemon, fake: FakeNotion
) -> None:
    on_page(daemon, fake, P2, user(GUEST, "Gil Guest"))
    with daemon.conn:
        daemon.conn.execute("UPDATE pages SET gone_at = ? WHERE id = ?", (db.utc_now(), P2))

    refused(daemon, make(daemon, ["Gil Guest"]))


@BOTH
def test_ids_and_names_mix_and_each_person_goes_once(
    daemon: Daemon, fake: FakeNotion, write: Write
) -> None:
    fake.put_users(user(ADA, "Ada Corran"), user(BEN, "Ben Oduya"))

    answer = write(daemon, ["Ben Oduya", CLEO, "ada corran", ADA, "Ada Corran"])

    assert answer["ok"] is True, answer
    assert sent_ids(daemon) == [[BEN, CLEO, ADA]]


def test_a_person_renamed_since_a_page_was_read_is_found_by_the_new_name_alone(
    daemon: Daemon, fake: FakeNotion
) -> None:
    on_page(daemon, fake, P2, user(ADA, "Ada Corran"))
    fake.put_users(user(ADA, "Ada Lindqvist"))

    said = refused(daemon, make(daemon, ["Ada Corran"]))
    assert "Ada Lindqvist" not in said and ADA not in said
    assert make(daemon, ["Ada Lindqvist"])["ok"] is True
    assert sent_ids(daemon) == [[ADA]]


def test_the_name_read_last_stands_for_one_the_users_do_not_list(
    daemon: Daemon, fake: FakeNotion
) -> None:
    on_page(daemon, fake, P1, user(GUEST, "Gil Guest"))
    on_page(daemon, fake, P2, user(GUEST, "Gil Harrow"))
    with daemon.conn:
        daemon.conn.execute("UPDATE pages SET fetched_at = '2026-01-01T00:00:00.000Z', "
                            "props_json = replace(props_json, 'Gil Harrow', 'Gil Guest') "
                            "WHERE id = ?", (P1,))

    refused(daemon, make(daemon, ["Gil Guest"]))
    assert make(daemon, ["Gil Harrow"])["ok"] is True


def test_a_user_listed_with_no_name_is_found_by_the_one_a_page_has(
    daemon: Daemon, fake: FakeNotion
) -> None:
    on_page(daemon, fake, P2, user(ADA, "Ada Corran"))
    fake.put_users(user(ADA, None))

    assert make(daemon, ["Ada Corran"])["ok"] is True
    assert sent_ids(daemon) == [[ADA]]


def test_the_people_of_every_page_are_known_however_many_are_read_at_a_time(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_page(daemon, fake, P1, user(GUEST, "Gil Guest"))
    on_page(daemon, fake, P2, group(GROUP, "Editors"))
    monkeypatch.setattr(people_ids, "_BATCH", 1)

    assert make(daemon, ["Editors", "Gil Guest"])["ok"] is True
    assert sent_ids(daemon) == [[GROUP, GUEST]]


# -- none, or more than one ----------------------------------------------------------


@BOTH
def test_no_bearer_of_the_name_is_refused_with_those_whose_name_has_it(
    daemon: Daemon, fake: FakeNotion, write: Write
) -> None:
    fake.put_users(user(ADA, "Ada Corran"), user(BEN, "Ben Oduya"),
                   user(CLEO, "Radar", "bot"))
    on_page(daemon, fake, P2, group(GROUP, "Adar team"))

    said = refused(daemon, write(daemon, ["ADA"]))

    assert "Who" in said and "'ADA'" in said
    for shown in (f"'Ada Corran' (person, {ADA})", f"'Radar' (bot, {CLEO})",
                  f"'Adar team' (group, {GROUP})"):
        assert shown in said, said
    assert BEN not in said


def test_a_name_no_one_has_any_of_is_refused_and_asks_for_an_id(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.put_users(user(ADA, "Ada Corran"), user(CLEO, None))

    said = refused(daemon, make(daemon, ["Nobody"]))

    assert "'Nobody'" in said and " id" in said and ADA not in said


@BOTH
def test_two_of_one_name_are_refused_with_both(
    daemon: Daemon, fake: FakeNotion, write: Write
) -> None:
    fake.put_users(user(ADA, "Ada Corran"), user(BEN, "Ada Corran-Bell"))
    on_page(daemon, fake, P2, user(GUEST, "ada corran"))

    said = refused(daemon, write(daemon, ["Ada Corran"]))

    assert f"'Ada Corran' (person, {ADA})" in said and f"'ada corran' (person, {GUEST})" in said
    assert BEN not in said


@pytest.mark.parametrize("asked", ["Sam", "Sam Lee"], ids=["alike", "of one name"])
def test_of_more_than_ten_the_refusal_lists_ten_and_says_how_many_are_left(
    daemon: Daemon, fake: FakeNotion, asked: str
) -> None:
    ids = [page_id(800 + n) for n in range(13)]
    fake.put_users(*(user(uid, "Sam Lee") for uid in ids))

    said = refused(daemon, make(daemon, [asked]))

    assert sum(uid in said for uid in ids) == 10 and "3 more" in said


@pytest.mark.parametrize("blank", ["", "  "])
@BOTH
def test_a_blank_name_is_refused_with_no_look_for_it(
    daemon: Daemon, fake: FakeNotion, write: Write, blank: str
) -> None:
    fake.put_users(user(ADA, "Ada Corran"))

    assert "Who" in refused(daemon, write(daemon, [ADA, blank]))
    assert looked(daemon) == 0


@pytest.mark.parametrize("who", ["Ada Corran", ["Ada Corran", 5], None])
def test_a_value_that_is_no_list_of_texts_is_refused_with_no_look(
    daemon: Daemon, fake: FakeNotion, who: Any
) -> None:
    fake.put_users(user(ADA, "Ada Corran"))

    assert "a list of user ids or names" in refused(daemon, make(daemon, who))
    assert looked(daemon) == 0


# -- a property made in Notion since the last full pass ----------------------------------


def field_added(fake: FakeNotion, name: str, kind: str, **config: Any) -> None:
    """A person gives the collection one more property."""
    fake.source(DS_MAIN)["properties"][name] = {
        "id": "enew", "name": name, "type": kind, kind: config}


@BOTH
def test_a_name_in_a_people_property_just_added_is_written_at_the_first_call(
    daemon: Daemon, fake: FakeNotion, write: Write
) -> None:
    fake.put_users(user(ADA, "Ada Corran"))
    field_added(fake, "Reviewer", "people")

    answer = write(daemon, [], properties={"Reviewer": ["Ada Corran"]})

    assert answer["ok"] is True, answer
    assert answer["page"]["Reviewer"] == [ADA]
    assert (daemon.since_mark().count(SCHEMA), looked(daemon)) == (1, 1)


@BOTH
def test_a_name_in_a_property_notion_lacks_too_is_refused_after_one_look_for_the_property(
    daemon: Daemon, fake: FakeNotion, write: Write
) -> None:
    fake.put_users(user(ADA, "Ada Corran"))

    answer = write(daemon, [], properties={"Reviewer": ["Ada Corran"]})

    assert "'Reviewer'" in refused(daemon, answer, "unknown_property")
    assert (daemon.since_mark().count(SCHEMA), looked(daemon)) == (1, 0)


def test_a_page_edited_while_the_property_is_looked_for_is_not_written_over(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Texts for a property Trove does not know may be names: it is looked for ahead of them,
    and the page is read after that, whatever the property is."""
    field_added(fake, "Topics", "multi_select", options=[{"id": "l1", "name": "urgent"}])

    def edited() -> None:
        if fake.requests[-1][1] == SCHEMA[1]:
            fake.page(P1)["properties"]["Amount"]["number"] = 7

    fake.slow("GET", edited)

    refused(daemon, update(daemon, [], properties={"Topics": ["urgent"]}), "version_conflict")


# -- the users cannot be read ----------------------------------------------------------


@BOTH
def test_without_the_right_to_users_a_name_is_refused_and_an_id_is_written(
    daemon: Daemon, fake: FakeNotion, write: Write
) -> None:
    on_page(daemon, fake, P2, user(ADA, "Ada Corran"))
    fake.fail(USERS, 403, times=9, code="restricted_resource")

    assert RIGHT in refused(daemon, write(daemon, ["Ada Corran"]))
    assert write(daemon, [ADA])["ok"] is True
    assert sent_ids(daemon) == [[ADA]]


@BOTH
def test_a_list_of_more_than_twenty_pages_is_refused_and_not_read_on(
    daemon: Daemon, fake: FakeNotion, write: Write
) -> None:
    fake.put_users(user(ADA, "Ada Corran"),
                   *(user(page_id(10_000 + n), f"Person {n}") for n in range(2000)))

    said = refused(daemon, write(daemon, ["Ada Corran"]))

    assert " id" in said and looked(daemon) == 20


def test_a_list_of_twenty_pages_is_read_whole(daemon: Daemon, fake: FakeNotion) -> None:
    fake.put_users(*(user(page_id(10_000 + n), f"Person {n}") for n in range(1999)),
                   user(ADA, "Ada Corran"))

    assert make(daemon, ["Ada Corran"])["ok"] is True
    assert looked(daemon) == people_ids.GETS_MAX == 20


@pytest.mark.parametrize("cut", ["server error", "no cursor"])
@BOTH
def test_a_list_cut_in_the_middle_is_a_failure_of_notion_not_a_missing_person(
    daemon: Daemon, fake: FakeNotion, write: Write, cut: str
) -> None:
    fake.put_users(user(ADA, "Ada Corran"),
                   *(user(page_id(1000 + n), f"Person {n}") for n in range(150)))
    if cut == "no cursor":
        fake.drop_next_cursor()
    else:
        fake.fail(USERS, 503, times=9, after=1)

    said = refused(daemon, write(daemon, ["Ada Corran"]), "notion_error")

    assert "named" not in said
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"]) == ("failed", "notion_error")


def test_a_user_whose_name_is_no_text_is_a_failure_of_notion(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.put_users(user(ADA, "Ada Corran"), {**user(BEN, None), "name": 5})

    refused(daemon, make(daemon, ["Ada Corran"]), "notion_error")


# -- what a write asks of Notion --------------------------------------------------------


def test_a_write_by_id_alone_asks_nothing_more(daemon: Daemon, fake: FakeNotion) -> None:
    fake.put_users(user(ADA, "Ada Corran"))

    body = f"/v1/blocks/{make(daemon, [ADA])['id']}"
    assert daemon.since_mark() == [
        ("POST", "/v1/pages"), ("GET", body), ("GET", f"{body}/children?page_size=100")]
    daemon.mark = len(fake.requests)
    assert update(daemon, [ADA])["ok"] is True
    page = f"/v1/pages/{P1}"
    assert daemon.since_mark() == [("GET", page), ("PATCH", page), ("GET", page)]


def test_all_the_names_of_a_write_are_looked_for_once(daemon: Daemon, fake: FakeNotion) -> None:
    schema = fake.source(DS_MAIN)["properties"]
    fake.set_schema(DS_MAIN, {**schema, "Reviewer": {
        "id": "erev", "name": "Reviewer", "type": "people", "people": {}}})
    fake.put_users(user(ADA, "Ada Corran"), user(BEN, "Ben Oduya"))
    on_page(daemon, fake, P2)

    answer = create(daemon, properties={"Who": ["Ada Corran", "Ben Oduya"],
                                        "erev": ["Ben Oduya"]})

    assert answer["ok"] is True, answer
    assert (answer["page"]["Who"], answer["page"]["Reviewer"]) == ([ADA, BEN], [BEN])
    assert looked(daemon) == 1


def test_a_profile_with_no_right_to_write_looks_for_no_one(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.put_users(user(ADA, "Ada Corran"))

    refused(daemon, make(daemon, ["Ada Corran"], profile="bystander"), "forbidden")
    refused(daemon, daemon.call(profile="bystander", page_id=P1, properties={"Who": ["Ada Corran"]},
                                expected_version=daemon.version(P1)), "forbidden")
    assert daemon.since_mark() == []


# -- dry_run, the version and the place --------------------------------------------------


@BOTH
def test_a_dry_run_shows_the_id_found(daemon: Daemon, fake: FakeNotion, write: Write) -> None:
    fake.put_users(user(ADA, "Ada Corran"))

    answer = write(daemon, ["Ada Corran"], dry_run=True)

    assert answer["ok"] is True and daemon.sent() == [], answer
    assert answer["notion_request"]["body"]["properties"]["ewho"] == {"people": [{"id": ADA}]}
    assert answer["diff"]["Who"] == ([[], [ADA]] if write is update else [None, [ADA]])


@pytest.mark.parametrize("dry_run", [False, True], ids=["write", "dry run"])
def test_a_version_not_of_the_page_is_a_conflict_with_a_name_as_with_an_id(
    daemon: Daemon, fake: FakeNotion, dry_run: bool
) -> None:
    fake.put_users(user(ADA, "Ada Corran"))
    asked: dict[str, Any] = {"expected_version": daemon.version(P1), "dry_run": dry_run}
    fake.page(P1)["properties"]["Amount"]["number"] = 7

    by_id, by_name = (update(daemon, who, **asked) for who in ([ADA], ["Ada Corran"]))

    assert refused(daemon, by_name, "version_conflict") == \
        refused(daemon, by_id, "version_conflict")


def test_a_page_edited_while_the_name_is_looked_for_is_not_written_over(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.put_users(user(ADA, "Ada Corran"))
    version = daemon.version(P1)

    def edited() -> None:
        if "/v1/users" in fake.requests[-1][1]:
            fake.page(P1)["properties"]["Who"]["people"] = [user(BEN, "Ben Oduya")]

    fake.slow("GET", edited)

    refused(daemon, update(daemon, ["Ada Corran"], expected_version=version), "version_conflict")
    assert [p["id"] for p in fake.page(P1)["properties"]["Who"]["people"]] == [BEN]


def test_a_page_moved_while_the_name_is_looked_for_is_not_written(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.put_users(user(ADA, "Ada Corran"))

    def moved() -> None:
        if "/v1/users" in fake.requests[-1][1]:
            fake.set_parent(P1, {"type": "workspace", "workspace": True})

    fake.slow("GET", moved)

    refused(daemon, update(daemon, ["Ada Corran"]), "forbidden")
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"]) == ("refused", "forbidden")


@BOTH
def test_no_row_is_open_while_the_name_is_looked_for(
    daemon: Daemon, fake: FakeNotion, write: Write
) -> None:
    """A daemon stopped then leaves no row that says a write may have landed."""
    fake.put_users(user(ADA, "Ada Corran"))
    rows: list[list[dict]] = []
    fake.slow("GET", lambda: rows.append(daemon.writes())
              if "/v1/users" in fake.requests[-1][1] else None)

    assert write(daemon, ["Ada Corran"])["ok"] is True
    assert rows == [[]]


def test_a_pause_while_the_name_is_looked_for_has_the_place_of_the_new_page_looked_at_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What was checked before the wait of the look may have changed in it."""
    fake.put_users(user(ADA, "Ada Corran"))
    fake.fail(USERS, 429, times=1, retry_after="1")
    looks: list[str] = []
    allow = PageCreates._allow_parent

    def looked_again(*args: Any) -> None:
        looks.append(daemon.since_mark()[-1][1])
        allow(*args)

    monkeypatch.setattr(PageCreates, "_allow_parent", looked_again)

    assert make(daemon, ["Ada Corran"])["ok"] is True
    assert len(looks) == 1 and looks[0].startswith("/v1/users?")


# -- a retry with a key ------------------------------------------------------------------


def _lost(d: Daemon, fake: FakeNotion, key: str, who: Any = ("Ada Corran",)) -> dict:
    """A create whose POST did not land and whose answer was lost, once a retry may look."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    lost = make(d, list(who), idempotency_key=key)
    assert lost["code"] == "outcome_unknown", lost
    age(d, lost["write_id"], 61)
    d.mark = len(fake.requests)
    return lost


def test_the_ids_found_are_kept_beside_the_request_until_the_write_is_done(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.put_users(user(ADA, "Ada Corran"), user(BEN, "Ben Oduya"))
    _lost(daemon, fake, "k-kept", ["  Ada CORRAN", BEN])

    (row,) = daemon.writes()
    kept = json.loads(row["after_json"])
    assert kept["people"] == {"ada corran": ADA}
    assert kept["asked"]["properties"] == {"Who": ["  Ada CORRAN", BEN]}

    assert make(daemon, ["  Ada CORRAN", BEN], idempotency_key="k-kept")["ok"] is True
    (row,) = daemon.writes()
    assert row["state"] == "done" and "people" not in json.loads(row["after_json"])


def test_a_create_with_no_name_keeps_no_people(daemon: Daemon, fake: FakeNotion) -> None:
    _lost(daemon, fake, "k-none", [ADA])

    (row,) = daemon.writes()
    assert "people" not in json.loads(row["after_json"])


@pytest.mark.parametrize("who", [["Ada Corran"], ["Ben Oduya"]], ids=["the same", "another"])
def test_the_key_of_a_done_create_with_a_name_asks_notion_nothing(
    daemon: Daemon, fake: FakeNotion, who: list[str]
) -> None:
    fake.put_users(user(ADA, "Ada Corran"))
    first = make(daemon, ["Ada Corran"], idempotency_key="k-done")
    fake.fail(USERS, 403, times=9)
    daemon.mark = len(fake.requests)

    again = make(daemon, who, idempotency_key="k-done")

    if who == ["Ada Corran"]:
        assert (again["ok"], again["created"], again["id"]) == (True, False, first["id"]), again
    else:
        refused(daemon, again, "idempotency_mismatch")
    assert daemon.since_mark() == []


def _renamed_and_a_namesake(fake: FakeNotion) -> None:
    fake.put_users(user(ADA, "Ada Lindqvist"), user(BEN, "Ada Corran"), user(CLEO, "Ada Corran"))


def test_a_retry_after_a_rename_and_a_namesake_takes_the_page_it_made(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.put_users(user(ADA, "Ada Corran"))
    asked = {"Who": ["Ada Corran"]}
    new = _left_for_a_look(daemon, fake, asked, "k-renamed")
    _renamed_and_a_namesake(fake)
    daemon.mark = len(fake.requests)

    again = create(daemon, properties=asked, idempotency_key="k-renamed")

    assert (again["ok"], again["created"], again["id"]) == (True, False, new), again
    assert "not_as_asked" not in again and again["page"]["Who"] == [ADA]
    assert looked(daemon) == 0 and len(fake.posts()) == 1


def test_a_retry_that_makes_the_page_writes_the_person_the_first_call_found(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.put_users(user(ADA, "Ada Corran"))
    _lost(daemon, fake, "k-again")
    _renamed_and_a_namesake(fake)

    again = make(daemon, ["Ada Corran"], idempotency_key="k-again")

    assert again["ok"] is True and again["created"] is True, again
    assert sent_ids(daemon) == [[ADA]] and looked(daemon) == 0


def test_a_dry_run_with_the_key_shows_the_person_the_first_call_found(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.put_users(user(ADA, "Ada Corran"))
    _lost(daemon, fake, "k-dry")
    _renamed_and_a_namesake(fake)

    dry = make(daemon, ["Ada Corran"], idempotency_key="k-dry", dry_run=True)

    assert dry["ok"] is True and dry["diff"]["Who"] == [None, [ADA]], dry
    assert looked(daemon) == 0


@pytest.mark.parametrize(("status", "code"), [
    (None, "invalid_value"), (403, "invalid_value"), (503, "notion_error"),
], ids=["two of the name", "no right to users", "no answer"])
def test_another_request_whose_name_is_not_found_leaves_the_row_of_the_key(
    daemon: Daemon, fake: FakeNotion, status: int | None, code: str
) -> None:
    fake.put_users(user(ADA, "Ada Corran"))
    _lost(daemon, fake, "k-other")
    (before,) = daemon.writes()
    _renamed_and_a_namesake(fake)
    if status is not None:
        fake.fail(USERS, status, times=9)

    refused(daemon, make(daemon, ["ada corran"], idempotency_key="k-other"), code)

    left, row = daemon.writes()
    assert left == before and (left["state"], left["idempotency_key"]) == ("unknown", "k-other")
    assert (row["state"], row["idempotency_key"]) == (
        "failed" if code == "notion_error" else "refused", None)


@pytest.mark.parametrize(("status", "code"), [(None, "invalid_value"), (503, "notion_error")],
                         ids=["no one of the name", "no answer"])
def test_a_name_of_the_earlier_request_not_found_leaves_the_row_of_the_key(
    daemon: Daemon, fake: FakeNotion, status: int | None, code: str
) -> None:
    """The row keeps no id of it where the property has come to hold people since."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    lost = create(daemon, properties={"Labels": ["x"]}, idempotency_key="k-earlier")
    assert lost["code"] == "outcome_unknown", lost
    age(daemon, lost["write_id"], 61)
    (raw,) = daemon.conn.execute("SELECT schema_json FROM data_sources WHERE id = ?",
                                 (DS_MAIN,)).fetchone()
    held = json.loads(raw)
    held["properties"]["Labels"] = {"id": "etag", "name": "Labels", "type": "people", "people": {}}
    with daemon.conn:
        daemon.conn.execute("UPDATE data_sources SET schema_json = ? WHERE id = ?",
                            (json.dumps(held), DS_MAIN))
    (before,) = daemon.writes()
    daemon.mark = len(fake.requests)
    if status is not None:
        fake.fail(USERS, status, times=9)

    said = refused(daemon, create(daemon, properties={"Name": "Draft two"},
                                  idempotency_key="k-earlier"), code)

    assert looked(daemon) >= 1
    assert status is not None or f"write {lost['write_id']}, which holds" in said
    left, _row = daemon.writes()
    assert left == before and (left["state"], left["idempotency_key"]) == ("unknown", "k-earlier")


def test_a_person_found_by_a_retry_stays_the_same_in_the_next(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The property holds people only since the first call, whose row keeps no id of the
    name: the retry that sends the request keeps the one it found."""
    asked = {"Labels": ["Ada Corran"]}
    daemon.profiles_path.write_text(
        '[profiles.editor]\nwrite = ["example_db"]\ncreate_options = ["example_db.Labels"]\n')
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    first = create(daemon, properties=asked, idempotency_key="k-later")
    assert first["code"] == "outcome_unknown", first
    schema = fake.source(DS_MAIN)["properties"]
    fake.set_schema(DS_MAIN, {**schema, "Labels": {
        "id": "etag", "name": "Labels", "type": "people", "people": {}}})
    on_page(daemon, fake, P2)
    fake.put_users(user(ADA, "Ada Corran"))
    age(daemon, first["write_id"], 61)
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=3, after=1)
    lost = create(daemon, properties=asked, idempotency_key="k-later")
    assert lost["code"] == "outcome_unknown", lost
    (row,), (new,) = daemon.writes(), created_ids(fake)
    kept = json.loads(row["after_json"])
    assert kept["asked"]["properties"] == asked and "body_plain" in kept
    fake.put_users(user(ADA, "Ada Lindqvist"), user(BEN, "Ada Corran"))
    age(daemon, lost["write_id"], 61)
    daemon.mark = len(fake.requests)

    again = create(daemon, properties=asked, idempotency_key="k-later")

    assert (again["ok"], again["created"], again["id"]) == (True, False, new), again
    assert "not_as_asked" not in again and again["page"]["Labels"] == [ADA]
    assert looked(daemon) == 0


def test_another_request_is_held_to_the_people_each_request_found(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The page of the earlier request is looked for with the person that request found,
    though the name is another's by now."""
    fake.put_users(user(ADA, "Ada Corran"))
    new = _left_for_a_look(daemon, fake, {"Who": ["Ada Corran"]}, "k-each")
    fake.put_users(user(ADA, "Ada Lindqvist"), user(BEN, "Ada Corran"))

    again = make(daemon, ["ada corran"], idempotency_key="k-each")

    assert again["ok"] is True and again["input_differed"] is True, again
    assert again["id"] == new and "not_as_asked" not in again
    assert again["page"]["Who"] == [ADA]


def test_another_request_after_one_that_did_not_land_keeps_and_writes_its_own_people(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.put_users(user(ADA, "Ada Corran"))
    _lost(daemon, fake, "k-own")
    fake.put_users(user(ADA, "Ada Lindqvist"), user(BEN, "Ada Corran"))
    fake.fail("^/v1/pages$", 503, times=1, method="POST")

    again = make(daemon, ["ada corran"], idempotency_key="k-own")

    assert again["code"] == "outcome_unknown", again
    assert sent_ids(daemon) == [[BEN]] and created_ids(fake) == []
    first, second = daemon.writes()
    assert first["reason"] == "not_landed"
    assert json.loads(second["after_json"])["people"] == {"ada corran": BEN}


# -- the address -------------------------------------------------------------------------


def test_the_address_of_a_user_is_kept_and_told_nowhere(
    daemon: Daemon, fake: FakeNotion, caplog: pytest.LogCaptureFixture
) -> None:
    fake.put_users(user(ADA, "Ada Corran"), user(BEN, "Ben Oduya"), user(CLEO, "Ben Oduya"))

    with caplog.at_level(logging.DEBUG):
        answers = [write(daemon, [name], dry_run=dry_run)
                   for write in (make, update) for name in ("Ada Corran", "Ben Oduya", "Ada")
                   for dry_run in (True, False)]
        _lost(daemon, fake, "k-mail")

    assert [a["ok"] for a in answers].count(True) == 4
    for said in (answers, dump(daemon.conn), caplog.text):
        assert MAIL not in repr(said) and ".png" not in repr(said)
