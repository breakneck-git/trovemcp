"""A page a create_page made that a person edited before its row was done: between the POST and
the read of the body after it, or of the rest of a list its page shows cut to 25, while a lost
answer was looked for, or before a retry with the key took the page by the id its row learnt.
The row does not take that edit for what the write left, so its revert does not send the edit to
the trash with the page: it is refused `version_conflict`, naming `trash_page`. So it is where
such a list could not be read whole. A page nobody edited goes to the trash, though Notion fills
some fields of a new page by itself, and keeps a body in a form of its own.

Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from daemon import DS_MAIN, MAIN, Daemon, page_id, read_at_most, text
from fake_notion import FakeNotion
from test_body import block
from test_revert_properties import STAGES
from test_write_create import (  # noqa: F401 - `daemon` is a fixture
    OTHERS,
    age,
    create,
    daemon,
    put_others,
)

from trove import db
from trove.sync import passes
from trove.sync.body_write import version_after
from trove.sync.write_journal import Journal

BODY = "One **bold**, `code` and a [link](https://example.com).\n\n- two\n  - three\n\n1. four\n"
NOT_KNOWN = "cannot tell whether the body changed since write"


def _made(fake: FakeNotion) -> dict:
    """The page the last POST made."""
    return fake.page(list(fake.children)[-1])


def _writes_in(fake: FakeNotion) -> None:
    pid = _made(fake)["id"]
    fake.put_children(pid, [*fake._children[pid], block("paragraph", "mine")])


def _sets(name: str, **value: Any) -> Callable[[FakeNotion], None]:
    def edit(fake: FakeNotion) -> None:
        _made(fake)["properties"][name].update(value)
    return edit


def _state(fake: FakeNotion, state: str) -> None:
    """What the page of a wiki database says of its verification."""
    _made(fake)["properties"]["Verified"] = {"id": "ever", "type": "verification", "verification": {
        "state": state, "verified_by": None, "date": None}}


FILLED: dict[str, Callable[[FakeNotion], None]] = {
    "Amount": _sets("Amount", number=0),
    "Done": _sets("Done", checkbox=True),
    "Notes": _sets("Notes", rich_text=text("mine")),
    "Labels": _sets("Labels", multi_select=[{"id": "l1", "name": "one", "color": "red"}]),
    "Owner": _sets("Owner", relation=[{"id": page_id(31)}]),
    "Who": _sets("Who", people=[{"object": "user", "id": page_id(32)}]),
    "Verified": lambda fake: _state(fake, "verified"),
}


def _once(fake: FakeNotion, path_end: str, then: Callable[[], object], *, nth: int = 1) -> None:
    """`then` right before the `nth` GET of a path that ends so, once a page was made."""
    seen = [0]

    def hook() -> None:
        if fake.children and fake.requests[-1][1].partition("?")[0].endswith(path_end):
            seen[0] += 1
            if seen[0] == nth:
                then()

    fake.slow("GET", hook)


def _lost(fake: FakeNotion, then: Callable[[], object] = lambda: None) -> None:
    """The POST lands and its answer is lost; `then` before anything is read after it."""
    fake.fail("^/v1/pages$", 502, times=1, method="POST", applied=True)
    _once(fake, "", then)


def _known(d: Daemon, fake: FakeNotion, *, otherwise: tuple[str, ...] = (),
           **request: Any) -> int:
    """A create whose daemon stopped once its row learnt the page, held then to be not as
    asked in `otherwise`."""
    made = create(d, "keeper", idempotency_key="k1", **request)
    assert made["ok"] is True, made
    with d.conn:
        d.conn.execute(
            "UPDATE writes SET state = 'pending', finished_at = NULL, after_json = ? WHERE id = ?",
            (json.dumps({"asked": {"parent": {"collection": "example_db"},
                                   "icon": request.get("icon"),
                                   "properties": request["properties"]},
                         "body_plain": "",
                         "held": {"not_as_asked": list(otherwise), "body_told": True}}),
             made["write_id"]))
    return int(made["write_id"])


def _after(d: Daemon, write_id: int) -> dict:
    (row,) = [w for w in d.writes() if w["id"] == write_id]
    after: dict = json.loads(row["after_json"])
    return after


def _stays(d: Daemon, fake: FakeNotion, answer: dict) -> str:
    """The revert is refused with nothing sent, and says how to go on; what it says."""
    assert answer["ok"] is True, answer
    d.mark = len(fake.requests)
    refused = d.revert(answer["write_id"], profile="keeper")
    assert refused.get("code") == "version_conflict", refused
    assert f"trash_page page_id={answer['id']} with expected_version" in refused["error"]
    assert "could not be read" not in refused["error"]
    assert d.sent() == [] and not fake.page(answer["id"])["in_trash"]
    assert "left_as" not in _after(d, answer["write_id"])
    error: str = refused["error"]
    return error


def _goes(d: Daemon, fake: FakeNotion, answer: dict) -> None:
    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    back = d.revert(answer["write_id"], profile="keeper")
    assert back["ok"] is True, back
    assert fake.page(answer["id"])["in_trash"]


# -- the body --


@pytest.mark.parametrize("body", [BODY, None], ids=["a body", "no body"])
@pytest.mark.parametrize("lost", [False, True], ids=["answered", "lost"])
def test_a_body_edited_before_it_is_read_after_the_create_is_not_taken_for_the_one_made(
    daemon: Daemon, fake: FakeNotion, lost: bool, body: str | None  # noqa: F811
) -> None:
    if lost:
        _lost(fake)

    def edited() -> None:
        _writes_in(fake)

    # The look after a lost answer reads the body first: the edit comes after that.
    made_first = f"{1:012d}/children"
    _once(fake, made_first, edited, nth=2 if lost else 1)

    answer = create(daemon, "keeper", properties={"Name": "Made"}, body=body)

    assert "not_as_asked" not in answer, answer
    assert NOT_KNOWN in _stays(daemon, fake, answer)


# -- a field the create did not set --


@pytest.mark.parametrize("name", FILLED)
def test_a_field_filled_in_as_the_answer_was_lost_is_not_taken_for_one_made(
    daemon: Daemon, fake: FakeNotion, name: str  # noqa: F811
) -> None:
    _lost(fake, lambda: FILLED[name](fake))

    answer = create(daemon, "keeper", properties={"Name": "Made"}, body=BODY)

    assert answer["not_as_asked"] == [name], answer
    _stays(daemon, fake, answer)


@pytest.mark.parametrize("held", [True, False], ids=["held", "not in Trove yet"])
@pytest.mark.parametrize("option", ["Waiting", "Doing"])
def test_a_status_is_held_to_the_option_notion_gives_a_new_page(
    daemon: Daemon, fake: FakeNotion, option: str, held: bool  # noqa: F811
) -> None:
    """Of the group "To-do" the first, where the schema names no default. A status Trove does
    not hold yet: its schema is read again."""
    spec = {"id": "estg", "name": "Stage", "type": "status", "status": STAGES}
    fake.source(DS_MAIN)["properties"]["Stage"] = spec
    if held:
        (raw,) = daemon.conn.execute("SELECT schema_json FROM data_sources WHERE id = ?",
                                     (DS_MAIN,)).fetchone()
        schema = json.loads(raw)
        schema["properties"]["Stage"] = spec
        with daemon.conn:
            daemon.conn.execute("UPDATE data_sources SET schema_json = ? WHERE id = ?",
                                (json.dumps(schema), DS_MAIN))
    (value,) = [o for o in STAGES["options"] if o["name"] == option]
    _lost(fake, lambda: _made(fake)["properties"]["Stage"].update(status=value))

    answer = create(daemon, "keeper", properties={"Name": "Made"})

    if option == "Waiting":
        _goes(daemon, fake, answer)
    else:
        assert answer["not_as_asked"] == ["Stage"], answer
        _stays(daemon, fake, answer)


def test_a_field_filled_in_does_not_tell_a_page_of_another_write(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """A page made long after the answer was lost, as asked in all the create set: it is taken
    as before, with the field named."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    first = create(daemon, "keeper", properties={"Name": "Mine"}, idempotency_key="k1")
    assert first["code"] == "outcome_unknown", first
    age(daemon, first["write_id"], 600)
    put_others(fake, "Mine", at=datetime.now(UTC) - timedelta(seconds=60))
    fake.page(OTHERS)["properties"]["Amount"] = {"id": "eamt", "type": "number", "number": 3}

    answer = create(daemon, "keeper", properties={"Name": "Mine"}, idempotency_key="k1")

    assert answer["ok"] is True and answer["id"] == OTHERS, answer
    assert answer["not_as_asked"] == ["Amount"]
    assert len(fake.posts()) == 1
    _stays(daemon, fake, answer)


# -- the page a row learnt --


@pytest.mark.parametrize("same", [True, False], ids=["the same request", "another"])
@pytest.mark.parametrize(("edit", "named"), [
    (_sets("Name", title=text("Theirs")), ["Name"]),
    (_sets("Amount", number=7), ["Amount"]),
    (_writes_in, None),
], ids=["a field asked", "a field not set", "the body"])
def test_an_edit_before_a_retry_takes_the_page_its_row_learnt_is_not_the_creates(
    daemon: Daemon, fake: FakeNotion, edit: Callable[[FakeNotion], None],  # noqa: F811
    named: list[str] | None, same: bool
) -> None:
    write_id = _known(daemon, fake, properties={"Name": "Made"}, body=BODY)
    if not same:
        age(daemon, write_id, 120)
    edit(fake)

    again = create(daemon, "keeper", properties={"Name": "Made" if same else "Other"}, body=BODY,
                   idempotency_key="k1")

    assert again["ok"] is True and again["write_id"] == write_id, again
    assert again.get("not_as_asked") == named, again
    assert ("input_differed" in again) is not same
    assert len(fake.posts()) == 1
    _stays(daemon, fake, again)


def test_a_retry_names_what_the_page_its_row_learnt_was_found_with(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """The body is not held to what was asked anew: what the look found of it is kept."""
    _known(daemon, fake, otherwise=("body",), properties={"Name": "Made"}, body=BODY)

    again = create(daemon, "keeper", properties={"Name": "Made"}, body=BODY,
                   idempotency_key="k1")

    assert again["not_as_asked"] == ["body"], again
    _stays(daemon, fake, again)


def test_a_retry_takes_the_page_its_row_learnt_with_a_long_list_whole(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """A page read by id holds the first 25 of a relation: the rest is read before the page
    is held to what was asked."""
    fake.cut_long_lists()
    owners = [page_id(n) for n in range(100, 130)]
    _known(daemon, fake, properties={"Name": "Made", "Owner": owners}, body=BODY)

    again = create(daemon, "keeper", properties={"Name": "Made", "Owner": owners}, body=BODY,
                   idempotency_key="k1")

    _goes(daemon, fake, again)


# -- a list the page shows cut: its rest is read after the page --

MEMBERS = [page_id(n) for n in range(100, 130)]
ONE_MORE = page_id(131)
# A list by its property: a member as the page holds it.
LISTS: dict[str, tuple[str, Callable[[str], dict]]] = {
    "Owner": ("relation", lambda pid: {"id": pid}),
    "Who": ("people", lambda pid: {"object": "user", "id": pid}),
}


PIDS = {"Owner": "eown", "Who": "ewho"}


def _add_one(fake: FakeNotion, name: str) -> None:
    kind, member = LISTS[name]
    prop = _made(fake)["properties"][name]
    prop[kind] = [*prop[kind], member(ONE_MORE)]


def _before_the_rest(fake: FakeNotion, name: str, nth: int, then: Callable[[], object]) -> None:
    """`then` right before the `nth` read of the whole list `name` of the page made."""
    _once(fake, f"/properties/{PIDS[name]}", then, nth=nth)


@pytest.mark.parametrize(("name", "how", "nth"), [
    ("Owner", "answered", 1), ("Owner", "lost", 1), ("Owner", "learnt", 1),
    ("Who", "answered", 1), ("Who", "lost", 1), ("Who", "learnt", 1),
    ("Who", "lost", 2), ("Who", "learnt", 2),
])
def test_a_list_added_to_before_its_rest_is_read_is_not_taken_for_the_one_made(
    daemon: Daemon, fake: FakeNotion, name: str, how: str, nth: int  # noqa: F811
) -> None:
    """A page read since is held to what was asked with its lists whole, and people are read
    once more as it goes into the database: an edit before either read is told."""
    fake.cut_long_lists()
    asked: dict[str, Any] = {"properties": {"Name": "Made", name: MEMBERS}, "body": BODY}
    if how == "lost":
        _lost(fake)
    if how == "learnt":
        _known(daemon, fake, **asked)
    added = [False]

    def add() -> None:
        added[0] = True
        _add_one(fake, name)

    _before_the_rest(fake, name, nth, add)

    answer = create(daemon, "keeper", idempotency_key="k1", **asked)

    assert added[0]
    assert answer["not_as_asked"] == [name], answer
    assert _after(daemon, answer["write_id"])["not_as_asked"] == [name]
    _stays(daemon, fake, answer)


@pytest.mark.parametrize("how", ["answered", "lost", "learnt"])
@pytest.mark.parametrize("name", LISTS)
def test_a_long_list_nobody_edited_is_as_asked(
    daemon: Daemon, fake: FakeNotion, name: str, how: str  # noqa: F811
) -> None:
    """In whatever order Notion lists it."""
    fake.cut_long_lists()
    asked: dict[str, Any] = {"properties": {"Name": "Made", name: MEMBERS}, "body": BODY}
    if how == "lost":
        _lost(fake)
    if how == "learnt":
        _known(daemon, fake, **asked)

    def turned() -> None:
        prop = _made(fake)["properties"][name]
        prop[LISTS[name][0]].reverse()

    _before_the_rest(fake, name, 1, turned)

    _goes(daemon, fake, create(daemon, "keeper", idempotency_key="k1", **asked))


def as_of_040(d: Daemon, fake: FakeNotion, page: str, write_id: int) -> None:
    """The row of the write as 0.4.0 left it."""
    after = _after(d, write_id)
    del after["fields"]
    after["body_version"] = version_after(d.conn, d.client, Journal(d.conn), fake.page(page))
    assert after["body_version"] != "unknown"
    with d.conn:
        d.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                       (json.dumps(after), write_id))


def _unread(fake: FakeNotion, name: str, status: int, times: int = 500) -> None:
    """Notion refuses the next `times` reads of the rest of the list."""
    fake.fail(f"/properties/{PIDS[name]}", status, times=times, method="GET")


@pytest.mark.parametrize("times", [1, 500], ids=["read later", "never read"])
@pytest.mark.parametrize("status", [400, 403, 404])
@pytest.mark.parametrize("name", LISTS)
def test_a_long_list_that_could_not_be_read_whole_is_not_taken_for_the_one_made(
    daemon: Daemon, fake: FakeNotion, name: str, status: int, times: int  # noqa: F811
) -> None:
    """Whether it was edited is not known, so nothing is said of it, and the page stays: also
    where the revert cannot read it either, and finds the page the same."""
    fake.cut_long_lists()
    _unread(fake, name, status, times)

    answer = create(daemon, "keeper", properties={"Name": "Made", name: MEMBERS}, body=BODY)

    assert "not_as_asked" not in answer, answer
    _add_one(fake, name)
    told = _stays(daemon, fake, answer)
    assert "not read whole" in told and f": {name}; " in told and "body" not in told, told
    assert "the page changed" not in told.replace("whether the page changed", ""), told


@pytest.mark.parametrize("name", LISTS)
def test_a_row_of_an_earlier_version_does_not_let_a_page_with_an_unread_list_go(
    daemon: Daemon, fake: FakeNotion, name: str  # noqa: F811
) -> None:
    """0.4.0 kept the version of the body beside a list it could not read, and no marks of the
    fields."""
    fake.cut_long_lists()
    _unread(fake, name, 404)
    answer = create(daemon, "keeper", properties={"Name": "Made", name: MEMBERS}, body=BODY)
    as_of_040(daemon, fake, answer["id"], answer["write_id"])
    _add_one(fake, name)

    told = _stays(daemon, fake, answer)

    assert "not read whole" in told and f": {name}; " in told, told


def test_an_edit_beside_a_long_list_that_was_not_read_is_named(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """The list is read by the time of the revert."""
    fake.cut_long_lists()
    _unread(fake, "Owner", 404, times=1)
    answer = create(daemon, "keeper", properties={"Name": "Made", "Owner": MEMBERS}, body=BODY)
    fake.page(answer["id"])["properties"]["Name"]["title"] = text("Theirs")

    told = _stays(daemon, fake, answer)

    assert "the page changed after it was read: Name; " in told, told


def _grow(fake: FakeNotion, name: str) -> None:
    """A person adds 100 members: more than one request reads."""
    kind, member = LISTS[name]
    prop = _made(fake)["properties"][name]
    prop[kind] = [*prop[kind], *(member(page_id(n)) for n in range(200, 300))]


@pytest.mark.parametrize("earlier", [False, True], ids=["now", "a row of 0.4.0"])
@pytest.mark.parametrize("name", LISTS)
def test_a_list_not_read_after_the_create_and_longer_than_trove_reads_since_keeps_the_page(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    name: str, earlier: bool
) -> None:
    """A create sends no list longer than one request reads: such a one is an edit, though the
    row of 0.4.0 does not say that the list was not read."""
    fake.cut_long_lists()
    read_at_most(daemon, monkeypatch, 1)
    _unread(fake, name, 404)
    answer = create(daemon, "keeper", properties={"Name": "Made", name: MEMBERS}, body=BODY)
    fake.clear_failures()
    if earlier:
        as_of_040(daemon, fake, answer["id"], answer["write_id"])
    _grow(fake, name)

    told = _stays(daemon, fake, answer)

    assert "not read whole" in told and f": {name}; " in told, told


@pytest.mark.parametrize("name", LISTS)
def test_a_list_read_after_the_create_and_longer_than_trove_reads_since_is_an_edit(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, name: str  # noqa: F811
) -> None:
    fake.cut_long_lists()
    read_at_most(daemon, monkeypatch, 1)
    answer = create(daemon, "keeper", properties={"Name": "Made", name: MEMBERS}, body=BODY)
    _grow(fake, name)

    assert f"the page changed after it was read: {name}; " in _stays(daemon, fake, answer)


@pytest.mark.parametrize("earlier", [False, True], ids=["now", "a row of 0.4.0"])
@pytest.mark.parametrize("status", [400, 403, 404])
@pytest.mark.parametrize("name", LISTS)
def test_a_list_notion_refuses_to_give_at_the_revert_is_named_with_the_way_out(
    daemon: Daemon, fake: FakeNotion, name: str, status: int, earlier: bool  # noqa: F811
) -> None:
    """It was read after the write: another try may be refused the same."""
    fake.cut_long_lists()
    answer = create(daemon, "keeper", properties={"Name": "Made", name: MEMBERS}, body=BODY)
    if earlier:
        as_of_040(daemon, fake, answer["id"], answer["write_id"])
    _unread(fake, name, status)

    told = _stays(daemon, fake, answer)

    assert "not read whole" in told and f": {name}; " in told, told


@pytest.mark.parametrize("name", LISTS)
def test_the_refusal_for_a_list_not_given_says_when_the_way_out_works(
    daemon: Daemon, fake: FakeNotion, name: str  # noqa: F811
) -> None:
    """The version `query` shows is of the list whole until a full pass meets the refusal too."""
    fake.cut_long_lists()
    answer = create(daemon, "keeper", properties={"Name": "Made", name: MEMBERS}, body=BODY)
    _unread(fake, name, 404)

    def way_out() -> dict:
        return daemon.call(op="trash_page", profile="keeper", page_id=answer["id"],
                           expected_version=daemon.version(answer["id"]))

    told = _stays(daemon, fake, answer)

    assert told.endswith("; where that is refused too, call it after the next full pass of "
                         "trove-sync (full_interval_s), with the version query gives then"), told
    assert way_out()["code"] == "notion_error" and not fake.page(answer["id"])["in_trash"]
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, db.utc_now())
    assert way_out()["ok"] is True and fake.page(answer["id"])["in_trash"]


def test_a_list_not_read_after_the_create_is_not_told_by_another_try(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """Notion is down at the revert; back, it would not say what the list held then."""
    fake.cut_long_lists()
    _unread(fake, "Owner", 404)
    answer = create(daemon, "keeper", properties={"Name": "Made", "Owner": MEMBERS}, body=BODY)
    fake.clear_failures()
    _unread(fake, "Owner", 502)

    assert "not read whole" in _stays(daemon, fake, answer)


@pytest.mark.parametrize("status", [404, 429, 502])
@pytest.mark.parametrize("then", ["read", "not read"])
def test_an_edit_beside_a_list_that_cannot_be_read_at_the_revert_is_named(
    daemon: Daemon, fake: FakeNotion, then: str, status: int  # noqa: F811
) -> None:
    """The edit is seen whatever the list holds; of the list nothing is said."""
    fake.cut_long_lists()
    if then == "not read":
        _unread(fake, "Owner", 404)
    answer = create(daemon, "keeper", properties={"Name": "Made", "Owner": MEMBERS}, body=BODY)
    fake.clear_failures()
    fake.page(answer["id"])["properties"]["Name"]["title"] = text("Theirs")
    _unread(fake, "Owner", status)

    assert "the page changed after it was read: Name; " in _stays(daemon, fake, answer)


@pytest.mark.parametrize("earlier", [False, True], ids=["now", "a row of 0.4.0"])
@pytest.mark.parametrize("status", [401, 408, 409, 429, 502])
def test_a_long_list_read_at_the_second_try_is_the_one_made(
    daemon: Daemon, fake: FakeNotion, status: int, earlier: bool  # noqa: F811
) -> None:
    """One the client asks for again by itself; and one the first revert could not read for a
    cause that is not the page's, which is a failure to call again after."""
    fake.cut_long_lists()
    _unread(fake, "Owner", 502, times=1)
    answer = create(daemon, "keeper", properties={"Name": "Made", "Owner": MEMBERS}, body=BODY)
    if earlier:
        as_of_040(daemon, fake, answer["id"], answer["write_id"])
    _unread(fake, "Owner", status)

    failed = daemon.revert(answer["write_id"], profile="keeper")

    assert failed["code"] == "notion_error" and "Owner" in failed["error"], failed
    assert not fake.page(answer["id"])["in_trash"]
    fake.clear_failures()
    _goes(daemon, fake, answer)


def test_the_rest_of_a_long_list_is_asked_for_once(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    fake.cut_long_lists()

    create(daemon, "keeper", properties={"Name": "Made", "Owner": MEMBERS}, body=BODY)

    assert len([path for _method, path, *_ in fake.requests if "/properties/eown" in path]) == 1


def test_a_list_grown_past_what_trove_reads_is_named(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """Its first 25, all that is held of it, are those asked."""
    fake.cut_long_lists()
    read_at_most(daemon, monkeypatch, 1)

    def many() -> None:
        _made(fake)["properties"]["Who"]["people"] += [
            {"object": "user", "id": page_id(n)} for n in range(200, 300)]

    _before_the_rest(fake, "Who", 1, many)

    answer = create(daemon, "keeper", properties={"Name": "Made", "Who": MEMBERS[:25]}, body=BODY)

    assert answer["not_as_asked"] == ["Who"], answer
    _stays(daemon, fake, answer)


# -- the icon --


@pytest.mark.parametrize("how", ["lost", "learnt"])
def test_another_icon_on_the_page_taken_is_named(
    daemon: Daemon, fake: FakeNotion, how: str  # noqa: F811
) -> None:
    asked: dict[str, Any] = {"properties": {"Name": "Made"}, "icon": "\U0001f4da", "body": BODY}

    def another() -> None:
        _made(fake)["icon"] = {"type": "emoji", "emoji": "\U0001f4cc"}

    if how == "lost":
        _lost(fake, another)
    else:
        _known(daemon, fake, **asked)
        another()

    answer = create(daemon, "keeper", idempotency_key="k1", **asked)

    assert answer["not_as_asked"] == ["icon"], answer
    _stays(daemon, fake, answer)


# -- nobody edited it --


@pytest.mark.parametrize("body", [BODY, "", None], ids=["marks and lists", "empty", "none"])
@pytest.mark.parametrize("how", ["answered", "lost", "learnt"])
def test_a_page_nobody_edited_goes_to_the_trash(
    daemon: Daemon, fake: FakeNotion, how: str, body: str | None  # noqa: F811
) -> None:
    """Fields Notion fills in by itself are no edit: a formula, a rollup, and the state of a
    page of a wiki database nobody verified."""
    def by_notion() -> None:
        props = _made(fake)["properties"]
        props["Total"]["formula"]["number"] = 2
        props["Sum"]["rollup"]["number"] = 0
        _state(fake, "unverified")

    asked: dict[str, Any] = {"properties": {"Name": "Made", "Amount": 2}, "body": body}
    if how == "lost":
        _lost(fake, by_notion)
    if how == "learnt":
        _known(daemon, fake, **asked)
        by_notion()

    _goes(daemon, fake, create(daemon, "keeper", idempotency_key="k1", **asked))


@pytest.mark.parametrize("asked", [{}, {"Amount": 2}], ids=["not set", "set to another"])
def test_a_field_notions_answer_came_with_is_no_edit(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    asked: dict[str, Any]
) -> None:
    """The answer to the POST is the page as made, whatever it holds: nobody was there yet."""
    real = fake._create_page

    def filled(body: Any) -> dict:
        page = real(body)
        page["properties"]["Amount"].update(number=5)
        fake.page(page["id"])["properties"]["Amount"].update(number=5)
        return page

    monkeypatch.setattr(fake, "_create_page", filled)

    _goes(daemon, fake, create(daemon, "keeper", properties={"Name": "Made", **asked}, body=BODY))


# -- another request with the key --


@pytest.mark.parametrize("emptied", [False, True], ids=["as made", "emptied"])
@pytest.mark.parametrize("read", [True, False], ids=["read", "not read after"])
def test_a_page_another_request_asked_for_is_not_held_to_a_body_the_row_lacks(
    daemon: Daemon, fake: FakeNotion, read: bool, emptied: bool  # noqa: F811
) -> None:
    """The row keeps the body of its request as plain text alone: a page a person emptied is
    not the one it left."""
    fake.fail("^/v1/pages$", 502, times=1, method="POST", applied=True)
    fake.fail("/query", 401, times=1, method="POST")
    first = create(daemon, "keeper", properties={"Name": "Made"}, body="One.",
                   idempotency_key="k1")
    assert first["code"] == "outcome_unknown", first
    age(daemon, first["write_id"], 61)
    fake.clear_failures()
    if not read:
        fake.fail("/children", 401, times=99, method="GET", after=1)

    answer = create(daemon, "keeper", properties={"Name": "Other"}, body="Else.",
                    idempotency_key="k1")

    fake.clear_failures()
    assert answer["input_differed"] is True and "not_as_asked" not in answer, answer
    if emptied:
        fake.put_children(answer["id"], [])
    assert NOT_KNOWN in _stays(daemon, fake, answer)


def test_a_field_a_template_fills_is_not_named(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _lost(fake, lambda: FILLED["Notes"](fake))

    answer = create(daemon, "keeper", properties={"Name": "Made"}, template="default")

    assert "not_as_asked" not in answer, answer
    assert NOT_KNOWN in _stays(daemon, fake, answer)
