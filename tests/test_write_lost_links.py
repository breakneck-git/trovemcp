"""A write of a two-way relation whose list leaves out a page in the trash takes the link to it
out for good, and Notion does not show such a page there. The other side of the relation, as the
sync keeps it, tells which pages may be linked so, and Notion is asked about each: `warning`
names those whose link the write takes out, in a dry run too, and those not known of.

Notion is the fake on 127.0.0.1; every id and value is invented.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Iterable
from typing import Any

import pytest
from daemon import (
    DS_MAIN,
    DS_PEOPLE,
    MAIN,
    P1,
    P2,
    P3,
    PEOPLE,
    T11,
    Daemon,
    main_page,
    main_schema,
    page_id,
    people_schema,
    person_page,
)
from fake_notion import FakeNotion

from trove import db, write_protocol
from trove.sync import passes

# Pages of example_people: in the order of their ids.
A, B, C = (page_id(n) for n in (201, 202, 203))
MANY = [page_id(300 + n) for n in range(30)]
FOR_GOOD = "for good"
NOT_KNOWN = "not known"
NOT_TOLD = "Notion did not tell"
NOT_ASKED = "Notion was not asked"


def _passes(d: Daemon) -> None:
    for source in (MAIN, PEOPLE):
        passes.full_pass(d.conn, d.client, d.settings, source, db.utc_now())


def _prop(fake: FakeNotion, page: str, name: str) -> dict[str, Any]:
    prop: dict[str, Any] = fake.page(page)["properties"][name]
    return prop


def _ids(prop: dict[str, Any]) -> list[str]:
    return [one["id"] for one in prop["relation"]]


def _linked(d: Daemon, fake: FakeNotion, *people: str) -> None:
    """P1 linked to `people` and each of them to P1, as the sync read both sides."""
    for one in people:
        fake.put_page(DS_PEOPLE, person_page(int(one[-12:]), [P1]))
    _prop(fake, P1, "Owner")["relation"] = [{"id": one} for one in people]
    _prop(fake, T11, "Back")["relation"] = []  # linked to P1 in the workspace of every test
    _passes(d)
    d.mark = len(fake.requests)


def _trash(d: Daemon, fake: FakeNotion, *people: str) -> None:
    """Each page into the trash. The sync has read P1 since, whose relation shows them no more
    (before that the write is a version_conflict), and not yet the collection they are of."""
    for one in people:
        fake.trash(one)
    passes.full_pass(d.conn, d.client, d.settings, MAIN, db.utc_now())
    d.mark = len(fake.requests)


def _write(d: Daemon, *, dry_run: bool = False, op: str = "update_page",
           **properties: Any) -> dict:
    answer = d.call(op=op, profile="editor", page_id=P1, expected_version=d.version(P1),
                    properties=properties, dry_run=dry_run)
    assert answer["ok"] is True, answer
    return answer


def _after(d: Daemon, answer: dict) -> dict:
    (row,) = [row for row in d.writes() if row["id"] == answer["write_id"]]
    after: dict = json.loads(row["after_json"] or "{}")
    return after


def _asked(d: Daemon, pages: Iterable[str]) -> list[str]:
    """Those of `pages` Notion was asked for since the mark, once for each request."""
    paths = [path for _method, path in d.sent(writes_only=False)]
    return [one for one in pages for path in paths if path == f"/v1/pages/{one}"]


def _part(answer: dict, words: str) -> str:
    """The part of the warning that holds `words`; "" where none does."""
    return next((part for part in answer.get("warning", "").split("; ") if words in part), "")


def _named(answer: dict, words: str, pages: Iterable[str]) -> list[str]:
    return [one for one in pages if one in _part(answer, words)]


@pytest.mark.parametrize("noticed", [True, False], ids=["marked gone", "not seen by the sync"])
def test_a_page_in_the_trash_the_list_leaves_out_is_named(
    daemon: Daemon, fake: FakeNotion, noticed: bool
) -> None:
    _linked(daemon, fake, A, B)
    _trash(daemon, fake, A)
    if noticed:
        _passes(daemon)
    assert (daemon.row(A)["gone_at"] is not None) is noticed

    answer = _write(daemon, Owner=[B])

    lost = _part(answer, FOR_GOOD)
    assert A in lost and "Owner" in lost and B not in lost, answer
    assert "not_as_asked" not in answer
    assert _after(daemon, answer)["lost_links"] == {"eown": [A]}
    fake.restore(A)
    assert _ids(_prop(fake, P1, "Owner")) == [B] and _ids(_prop(fake, A, "Back")) == []


def test_a_page_in_the_trash_that_the_list_names_is_not_told_lost(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _linked(daemon, fake, A, B, C)
    _trash(daemon, fake, A, B)

    answer = _write(daemon, Owner=[A, C])

    assert _named(answer, FOR_GOOD, [A, B, C]) == [B], answer
    assert _after(daemon, answer)["lost_links"] == {"eown": [B]}
    assert _after(daemon, answer)["in_trash"] == {"eown": [A]}
    assert "does not show, its pages in the trash" in answer["warning"]
    assert _asked(daemon, [B]) == [B]


def test_the_id_added_as_the_warning_says_keeps_the_link(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _linked(daemon, fake, A, B)
    _trash(daemon, fake, A)
    dry = _write(daemon, Owner=[B], dry_run=True)
    assert _named(dry, FOR_GOOD, [A]) == [A], dry

    answer = _write(daemon, Owner=[B, A])

    assert "lost_links" not in _after(daemon, answer) and not _part(answer, FOR_GOOD), answer
    fake.restore(A)
    assert set(_ids(_prop(fake, P1, "Owner"))) == {A, B}


def _out_since(fake: FakeNotion, one: str) -> None:
    """A person takes the link out while the page is in the trash, by a list without it."""
    _prop(fake, one, "Back")["relation"] = []
    owner = _prop(fake, P1, "Owner")
    owner["relation"] = [x for x in owner["relation"] if x["id"] != one]


def _restored_and_out(fake: FakeNotion, one: str) -> None:
    fake.restore(one)
    _out_since(fake, one)


def _restored_with_its_side(fake: FakeNotion, one: str) -> None:
    """Out of the trash, and its own side not behind: what it holds loses nothing."""
    side = list(_prop(fake, one, "Back")["relation"])
    _restored_and_out(fake, one)
    _prop(fake, one, "Back")["relation"] = side


@pytest.mark.parametrize("since", [
    _out_since, _restored_and_out, _restored_with_its_side, FakeNotion.delete],
    ids=["taken out before", "out of the trash", "live, its side left", "found no more"])
def test_a_link_that_is_there_no_more_is_not_told_of(
    daemon: Daemon, fake: FakeNotion, since: Any
) -> None:
    """The database is behind: it holds the link yet. The other page is in the trash."""
    _linked(daemon, fake, A, B, C)
    _trash(daemon, fake, A, B)
    since(fake, A)

    answer = _write(daemon, Owner=[C])

    assert _asked(daemon, [A, B]) == [A, B]
    assert _named(answer, FOR_GOOD, [A, B, C]) == [B] and A not in answer["warning"], answer
    assert _after(daemon, answer)["lost_links"] == {"eown": [B]}


def test_a_page_whose_list_comes_cut_without_the_link_is_not_known_of(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.cut_long_lists()
    _linked(daemon, fake, A, B, C)
    _trash(daemon, fake, A, B)
    for n in range(26):
        fake.put_page(DS_MAIN, main_page(400 + n))
    _prop(fake, A, "Back")["relation"] = [{"id": page_id(400 + n)} for n in range(26)] + [
        {"id": P1}]

    answer = _write(daemon, Owner=[C])

    assert _named(answer, NOT_KNOWN, [A, B]) == [A], answer
    assert _named(answer, FOR_GOOD, [A, B]) == [B], answer
    assert _after(daemon, answer)["lost_links"] == {"eown": [B]}


def test_a_page_moved_to_where_it_has_no_such_relation_is_not_known_of(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _linked(daemon, fake, A, B)
    _trash(daemon, fake, A)
    del fake.page(A)["properties"]["Back"]

    answer = _write(daemon, Owner=[B])

    assert _named(answer, NOT_KNOWN, [A, B]) == [A] and not _part(answer, FOR_GOOD), answer


@pytest.mark.parametrize("dry", [True, False])
def test_where_no_page_may_be_lost_notion_is_asked_for_nothing_more(
    daemon: Daemon, fake: FakeNotion, dry: bool
) -> None:
    """The requests are those of a write of a field that is no relation, and a live page the
    list takes out is none to ask about."""
    _linked(daemon, fake, A, B)
    _write(daemon, Amount=7, dry_run=dry)
    plain = daemon.sent(writes_only=False)
    daemon.mark = len(fake.requests)

    answer = _write(daemon, Owner=[B], dry_run=dry)

    # Last, after the PATCH, the page taken out is read again for its other side.
    reread = [] if dry else [("GET", f"/v1/pages/{A}")]
    assert daemon.sent(writes_only=False) == plain + reread and "warning" not in answer, answer


@pytest.mark.parametrize("status", [403, 429, 500])
def test_a_page_notion_does_not_tell_of_is_not_known_and_the_write_goes_on(
    daemon: Daemon, fake: FakeNotion, status: int
) -> None:
    _linked(daemon, fake, A, B)
    _trash(daemon, fake, A)
    fake.fail(f"^/v1/pages/{A}$", status, times=1, method="GET", retry_after="0")

    answer = _write(daemon, Owner=[B])

    assert _named(answer, NOT_KNOWN, [A, B]) == [A], answer
    assert not _part(answer, FOR_GOOD) and "lost_links" not in _after(daemon, answer)
    assert _ids(_prop(fake, P1, "Owner")) == [B]


def test_after_a_429_no_more_pages_are_asked_for(daemon: Daemon, fake: FakeNotion) -> None:
    _linked(daemon, fake, A, B, C)
    _trash(daemon, fake, A, B, C)
    fake.fail(f"^/v1/pages/{B}$", 429, times=1, method="GET", retry_after="0")

    answer = _write(daemon, Owner=[])

    assert _asked(daemon, [A, B, C]) == [A, B], answer
    assert _named(answer, FOR_GOOD, [A, B, C]) == [A], answer
    assert _named(answer, NOT_TOLD, [A, B, C]) == [B], answer
    assert _named(answer, NOT_ASKED, [A, B, C]) == [C], answer
    assert NOT_KNOWN in _part(answer, NOT_TOLD) and NOT_KNOWN in _part(answer, NOT_ASKED)


def test_past_a_page_refused_the_others_are_asked_for(daemon: Daemon, fake: FakeNotion) -> None:
    _linked(daemon, fake, A, B)
    _trash(daemon, fake, A, B)
    fake.fail(f"^/v1/pages/{A}$", 403, times=1, method="GET")

    answer = _write(daemon, Owner=[])

    assert _named(answer, NOT_KNOWN, [A, B]) == [A], answer
    assert _named(answer, FOR_GOOD, [A, B]) == [B], answer


def test_with_no_time_left_the_page_is_not_asked_for_and_the_write_goes_on(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _linked(daemon, fake, A, B)
    _trash(daemon, fake, A)
    monkeypatch.setattr(write_protocol, "ANSWER_TIMEOUT_S",
                        write_protocol.ANSWER_MARGIN_S + write_protocol.CALL_SECONDS_MAX)

    answer = _write(daemon, Owner=[B])

    assert _named(answer, NOT_ASKED, [A, B]) == [A] and NOT_KNOWN in answer["warning"], answer
    assert not _part(answer, FOR_GOOD) and not _part(answer, NOT_TOLD), answer
    assert _asked(daemon, [A]) == [] and _ids(_prop(fake, P1, "Owner")) == [B]


def _second_relation(d: Daemon, fake: FakeNotion, kind: str, *people: str) -> None:
    """`Helper`, one more relation of example_db to example_people, holding `people`: two-way,
    `Helps` its other side, or one-way, with a `Helps` that is no side of it."""
    both = kind == "dual_property"
    config = {"synced_property_id": "xhlp", "synced_property_name": "Helps"} if both else {}
    fake.set_schema(DS_MAIN, main_schema() | {"Helper": {
        "id": "ehlp", "name": "Helper", "type": "relation",
        "relation": {"data_source_id": DS_PEOPLE, "type": kind, kind: config}}})
    fake.set_schema(DS_PEOPLE, people_schema() | {"Helps": {
        "id": "xhlp", "name": "Helps", "type": "relation", "relation": {
            "data_source_id": DS_MAIN, "type": "dual_property",
            "dual_property": {"synced_property_id": "ehlp", "synced_property_name": "Helper"}}}})
    if both:
        fake.link_dual(DS_MAIN, "ehlp", DS_PEOPLE, "xhlp")
    fake.page(P1)["properties"]["Helper"] = {
        "id": "ehlp", "type": "relation", "relation": [{"id": one} for one in people],
        "has_more": False}
    for one in people:
        fake.page(one)["properties"]["Helps"] = {
            "id": "xhlp", "type": "relation", "relation": [{"id": P1}], "has_more": False}
    _passes(d)
    d.mark = len(fake.requests)


def test_a_page_linked_by_another_relation_is_not_asked_for(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _linked(daemon, fake, A)
    fake.put_page(DS_PEOPLE, person_page(202, []))
    _second_relation(daemon, fake, "dual_property", B)
    _trash(daemon, fake, A, B)

    answer = _write(daemon, Owner=[])

    assert _asked(daemon, [A, B]) == [A] and _named(answer, FOR_GOOD, [A, B]) == [A], answer


def test_a_page_of_another_database_with_a_property_of_the_same_id_is_not_asked_for(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """An id of a property is its database's own: `xbck` is the other side in example_people
    alone."""
    _linked(daemon, fake, A, B)
    fake.set_schema(DS_MAIN, main_schema() | {"After": {
        "id": "xbck", "name": "After", "type": "relation", "relation": {
            "data_source_id": DS_MAIN, "type": "single_property", "single_property": {}}}})
    fake.page(P2)["properties"]["After"] = {
        "id": "xbck", "type": "relation", "relation": [{"id": P1}], "has_more": False}
    _passes(daemon)
    _trash(daemon, fake, A, P2)

    answer = _write(daemon, Owner=[B])

    assert daemon.props(P2)["xbck"]["relation"] == [{"id": P1}]
    assert _asked(daemon, [A, P2]) == [A] and _named(answer, FOR_GOOD, [A, P2]) == [A], answer


def _spoiled(**back: Any) -> bytes:
    return json.dumps({"xbck": {"id": "xbck", "type": "relation", **back}}).encode()


# Rows that hold the id of P1 and cannot be read, or not the relation in them.
SPOILED = {
    "cut short": b'{"xbck": "%s"' % P1.encode(),
    "cut at the id": b'{"xbck": {"relation": [{"id": "%s' % P1.encode(),
    "a list": json.dumps([P1]).encode(),
    "the property a text": json.dumps({"xbck": P1}).encode(),
    "the relation a text": _spoiled(relation=P1),
    "a list of texts": _spoiled(relation=[P1]),
    "the relation an object": _spoiled(relation={"id": P1}),
    "an id that is none": _spoiled(relation=[{"id": [P1]}]),
    "no relation in it": _spoiled(related=[{"id": P1}]),
    "no UTF-8": _spoiled(relation=[{"id": P1}])[:-1] + b', "n": "\xff"}',
}


def _spoil(d: Daemon, page: str, held: bytes, kind: str = "TEXT") -> None:
    assert d.conn.execute(f"UPDATE pages SET props_json = CAST(? AS {kind}) WHERE id = ?",
                          (held, page)).rowcount == 1
    d.conn.commit()


@pytest.mark.parametrize("dry", [True, False])
@pytest.mark.parametrize("held", SPOILED.values(), ids=SPOILED)
def test_a_page_whose_row_cannot_be_read_is_asked_about_with_the_others(
    daemon: Daemon, fake: FakeNotion, held: bytes, dry: bool
) -> None:
    """A full pass does not read a page in the trash anew, so its row stays spoiled."""
    _linked(daemon, fake, A, B, C)
    _trash(daemon, fake, A, C)
    _passes(daemon)
    _spoil(daemon, A, held)
    _passes(daemon)
    daemon.mark = len(fake.requests)

    answer = _write(daemon, Owner=[B], dry_run=dry)

    assert _asked(daemon, [A, B, C])[:2] == [A, C]
    assert _named(answer, FOR_GOOD, [A, B, C]) == [A, C], answer
    assert not _part(answer, NOT_KNOWN)


def test_a_page_whose_row_is_kept_as_bytes_is_asked_about(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _linked(daemon, fake, A, B)
    _trash(daemon, fake, A)
    _spoil(daemon, A, _spoiled(relation=[{"id": P1}]), "BLOB")

    assert _named(_write(daemon, Owner=[B]), FOR_GOOD, [A, B]) == [A]


@pytest.mark.parametrize("held", SPOILED.values(), ids=SPOILED)
def test_a_live_page_whose_row_cannot_be_read_is_asked_about_and_not_told_of(
    daemon: Daemon, fake: FakeNotion, held: bytes
) -> None:
    _linked(daemon, fake, A, B)
    _trash(daemon, fake, A)
    _spoil(daemon, T11, held)

    answer = _write(daemon, Owner=[B])

    assert _asked(daemon, [T11, A]) == [T11, A]
    assert _named(answer, FOR_GOOD, [A, B, T11]) == [A] and T11 not in answer["warning"], answer


@pytest.mark.parametrize("back", [{"xbck": {"type": "relation", "relation": []}}, {}],
                         ids=["an empty list", "read before it had the relation"])
def test_a_row_with_the_id_elsewhere_than_in_the_relation_is_not_asked_about(
    daemon: Daemon, fake: FakeNotion, back: dict
) -> None:
    """Another field holds it, spoiled: that one is none to read here."""
    _linked(daemon, fake, A, B)
    _trash(daemon, fake, A)
    _spoil(daemon, T11, json.dumps({**back, "xoth": P1}).encode())

    assert _named(_write(daemon, Owner=[B]), FOR_GOOD, [A]) == [A]
    assert _asked(daemon, [T11]) == []


def test_of_more_than_ten_pages_the_rest_are_a_number(daemon: Daemon, fake: FakeNotion) -> None:
    """Of two relations together, a page both lose asked for once, and counted once."""
    people = MANY[:13]
    _linked(daemon, fake, *people)
    _second_relation(daemon, fake, "dual_property", *people[:2], people[12])
    _trash(daemon, fake, *people)

    answer = _write(daemon, Owner=[], Helper=[])

    assert _asked(daemon, people) == people[:10]
    assert _named(answer, FOR_GOOD, people) == people[:10], answer
    assert "3 more" in answer["warning"] and answer["warning"].endswith("(Owner, Helper)"), answer
    assert not any(one in answer["warning"] for one in people[10:])
    assert _after(daemon, answer)["lost_links"] == {"eown": people[:10], "ehlp": people[:2]}


def test_where_only_the_rest_are_left_to_tell_of_the_words_stand_alone(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The ten asked about are found no more; of the rest, the number and the relation."""
    people = MANY[:13]
    _linked(daemon, fake, *people, C)
    _trash(daemon, fake, *people)
    for one in people:
        fake.delete(one)

    answer = _write(daemon, Owner=[C])

    assert _asked(daemon, people) == people[:10]
    assert answer["warning"] == (
        "whether the list written takes out the links to 3 more pages is not known, for Notion "
        "is asked about 10 pages at most in a call (Owner)")


def test_two_relations_share_the_ten(daemon: Daemon, fake: FakeNotion) -> None:
    people = MANY[:12]
    _linked(daemon, fake, *people)
    _second_relation(daemon, fake, "dual_property", *people[6:])
    for one in people[6:]:
        _prop(fake, one, "Back")["relation"] = []
    _prop(fake, P1, "Owner")["relation"] = [{"id": one} for one in people[:6]]
    _passes(daemon)
    _trash(daemon, fake, *people)

    answer = _write(daemon, Owner=[], Helper=[])

    assert _after(daemon, answer)["lost_links"] == {"eown": people[:6], "ehlp": people[6:10]}
    assert _asked(daemon, people) == people[:10], answer
    assert "2 more" in answer["warning"] and answer["warning"].endswith("(Helper)"), answer


def test_a_one_way_relation_is_neither_asked_about_nor_told_of(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _linked(daemon, fake, A, B)
    _second_relation(daemon, fake, "single_property", B)
    _trash(daemon, fake, A, B)

    answer = _write(daemon, Owner=[B], Helper=[])

    assert _after(daemon, answer)["lost_links"] == {"eown": [A]}
    assert _named(answer, FOR_GOOD, [A, B]) == [A] and "Helper" not in answer["warning"], answer


def test_a_relation_to_a_database_that_is_not_synced_is_neither_asked_about_nor_told_of(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _linked(daemon, fake, A, B)
    elsewhere = main_schema()["Owner"]
    elsewhere["relation"]["data_source_id"] = page_id(77)
    fake.set_schema(DS_MAIN, main_schema() | {"Owner": elsewhere})
    _trash(daemon, fake, A)

    answer = _write(daemon, Owner=[B])

    assert "warning" not in answer and _asked(daemon, [A]) == [], answer


def test_a_write_of_a_page_in_the_trash_itself_asks_about_no_other(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _linked(daemon, fake, A, B)
    _trash(daemon, fake, A)
    version = daemon.version(P1)
    fake.trash(P1)

    refused = daemon.call(profile="editor", page_id=P1, expected_version=version,
                          properties={"Owner": [B]})

    assert refused.get("code") == "invalid_value" and "in the trash" in refused["error"], refused
    assert _asked(daemon, [A]) == []


def test_a_relation_of_a_database_to_itself(daemon: Daemon, fake: FakeNotion) -> None:
    sides = {"Next": ("enxt", "eprv", "Prev"), "Prev": ("eprv", "enxt", "Next")}
    fake.set_schema(DS_MAIN, main_schema() | {name: {
        "id": pid, "name": name, "type": "relation", "relation": {
            "data_source_id": DS_MAIN, "type": "dual_property", "dual_property": {
                "synced_property_id": other, "synced_property_name": other_name}}}
        for name, (pid, other, other_name) in sides.items()})
    fake.link_dual(DS_MAIN, "enxt", DS_MAIN, "eprv")
    fake.put_page(DS_MAIN, main_page(3))
    held = {P1: ([P2, P3, P1], [P1]), P2: ([], [P1]), P3: ([], [P1])}
    for page, lists in held.items():
        for (name, (pid, *_)), ids in zip(sides.items(), lists, strict=True):
            fake.page(page)["properties"][name] = {
                "id": pid, "type": "relation", "relation": [{"id": one} for one in ids],
                "has_more": False}
    _passes(daemon)
    _trash(daemon, fake, P2)

    answer = _write(daemon, Next=[P3])

    assert _named(answer, FOR_GOOD, [P1, P2, P3]) == [P2] and "Next" in answer["warning"], answer
    assert _after(daemon, answer)["lost_links"] == {"enxt": [P2]}


def test_the_live_pages_of_a_long_list_are_not_asked_about(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The page shows its first 25, and the rest are read by the property."""
    fake.cut_long_lists()
    _linked(daemon, fake, *MANY)
    _trash(daemon, fake, MANY[29])

    answer = _write(daemon, Owner=MANY[:2], dry_run=True)

    assert _asked(daemon, MANY) == [MANY[29]]
    assert _named(answer, FOR_GOOD, MANY) == [MANY[29]], answer


def test_a_list_that_is_not_read_whole_stops_the_write_and_no_page_is_asked_about(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.cut_long_lists()
    _linked(daemon, fake, *MANY)
    _trash(daemon, fake, MANY[29])
    version = daemon.version(P1)
    fake.fail(f"^/v1/pages/{P1}/properties/eown", 403, times=1, method="GET")

    refused = daemon.call(profile="editor", page_id=P1, expected_version=version,
                          properties={"Owner": MANY[:2]})

    assert refused["ok"] is False and daemon.sent() == [], refused
    assert _asked(daemon, MANY) == []


def test_a_dry_run_gives_the_warning_of_the_write(daemon: Daemon, fake: FakeNotion) -> None:
    _linked(daemon, fake, A, B)
    _trash(daemon, fake, A)

    dry = _write(daemon, Owner=[B], dry_run=True)

    assert daemon.sent() == [] and "lost_links" not in _after(daemon, dry)
    done = _write(daemon, Owner=[B])
    assert dry["warning"] == done["warning"] and A in dry["warning"]


def _linked_since(d: Daemon, fake: FakeNotion, one: str, name: str, back: tuple[str, str]) -> None:
    """Another client links P1 and `one`, in the trash, which moves no version: P1 does not
    show it. The sync has the other side of the link, `back` its name and id."""
    _prop(fake, P1, name)["relation"].append({"id": one})
    held = {"id": back[1], "type": "relation", "relation": [{"id": P1}], "has_more": False}
    fake.page(one)["properties"][back[0]] = held
    d.conn.execute("UPDATE pages SET props_json = ? WHERE id = ?",
                   (json.dumps({**d.props(one), back[1]: held}), one))
    d.conn.commit()


def test_the_revert_of_a_write_warns_the_same(daemon: Daemon, fake: FakeNotion) -> None:
    for n in (201, 203):
        fake.put_page(DS_PEOPLE, person_page(n, []))
    _linked(daemon, fake, B)
    write = _write(daemon, Owner=[C])["write_id"]
    _trash(daemon, fake, A)
    _linked_since(daemon, fake, A, "Owner", ("Back", "xbck"))

    dry = daemon.revert(write, dry_run=True)
    done = daemon.revert(write)

    assert done["ok"] is True and _ids(_prop(fake, P1, "Owner")) == [B], done
    assert dry["warning"] == done["warning"] and _named(done, FOR_GOOD, [A, B, C]) == [A], done
    assert _after(daemon, done)["lost_links"] == {"eown": [A]}


def test_a_page_the_revert_asked_about_for_one_relation_is_not_asked_for_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A is kept in Owner by the write and goes back there; the other relation loses it."""
    _linked(daemon, fake, A, B)
    _second_relation(daemon, fake, "dual_property", B)
    _trash(daemon, fake, A)
    write = _write(daemon, Owner=[A], Helper=[])["write_id"]
    _linked_since(daemon, fake, A, "Helper", ("Helps", "xhlp"))
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write, dry_run=True)

    assert answer["ok"] is True and _asked(daemon, [A]) == [A], answer
    lost = _part(answer, FOR_GOOD)
    assert f"Helper: {A}" in lost and "Owner" not in lost, answer


def test_a_destructive_write_warns_the_same(daemon: Daemon, fake: FakeNotion) -> None:
    _linked(daemon, fake, A, B)
    _prop(fake, P1, "Files")["files"] = [{
        "name": "plan.pdf", "type": "file",
        "file": {"url": "https://files.example/plan.pdf?sig=1", "expiry_time": "2026-10-17"}}]
    fake.page(P1)["last_edited_time"] = "2026-10-16T11:00:00.000Z"
    _passes(daemon)
    _trash(daemon, fake, A)

    answer = _write(daemon, op="update_page_destructive", Owner=[B], Files=[])

    assert _named(answer, FOR_GOOD, [A, B]) == [A], answer
    assert _after(daemon, answer)["lost_links"] == {"eown": [A]}


def test_an_edit_made_while_notion_is_asked_stops_the_write(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _linked(daemon, fake, A, B)
    _trash(daemon, fake, A)
    version = daemon.version(P1)
    fake.fail(f"^/v1/pages/{A}$", 403, times=1, method="GET",
              then=lambda: _prop(fake, P1, "Amount").update(number=77))

    refused = daemon.call(profile="editor", page_id=P1, expected_version=version,
                          properties={"Owner": [B]})

    assert refused.get("code") == "version_conflict" and daemon.sent() == [], refused


@pytest.mark.parametrize("spoiled", [
    None, [], "x", {"eown": "x"}, {"eown": [1]}, {"": None}])
def test_a_row_without_the_key_or_with_a_spoiled_one_is_reverted_as_before(
    daemon: Daemon, fake: FakeNotion, spoiled: Any
) -> None:
    """None: the row of a write before the key was kept."""
    _linked(daemon, fake, A, B)
    _trash(daemon, fake, A)
    write = _write(daemon, Owner=[])["write_id"]
    (row,) = [row for row in daemon.writes() if row["id"] == write]
    after = json.loads(row["after_json"])
    assert after.pop("lost_links") == {"eown": [A]}
    if spoiled is not None:
        after["lost_links"] = copy.deepcopy(spoiled)
    daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                        (json.dumps(after), write))
    daemon.conn.commit()

    answer = daemon.revert(write)

    assert answer["ok"] is True and "warning" not in answer, answer
    assert _ids(_prop(fake, P1, "Owner")) == [B]
