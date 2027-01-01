"""The revert of a write that took out of a relation the links to pages in the trash puts them
back. The row of the write keeps those pages in `lost_links`, and Notion is asked for each before
anything is sent: in the trash or out of it, its link goes back with the list, for it was the
write that took it out. One Notion finds no more, or has in another database by now, is named in
`warning`, and the rest goes back without it.

Notion is the fake on 127.0.0.1; every id and value is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest
from daemon import DS_PEOPLE, P1, Daemon, page_id, person_page
from fake_notion import FakeNotion
from test_write_lost_links import (
    A,
    B,
    C,
    _after,
    _asked,
    _ids,
    _linked,
    _passes,
    _prop,
    _second_relation,
    _trash,
    _write,
)

from trove import write_protocol
from trove.notion import REQUEST_S
from trove.write_values import RELATION_MAX

PAGE = f"^/v1/pages/{P1}$"
NOT_PUT_BACK = "not put back"
# What the write leaves of a list that shows B, and B alone, before it.
LISTS = pytest.mark.parametrize("to", [[], [B]], ids=["emptied", "the same to see"])


def _lost(d: Daemon, fake: FakeNotion, *live: str, trash: tuple[str, ...] = (A,),
          to: list[str]) -> int:
    """A write of Owner, which held `live` and, in the trash, `trash`: it leaves `to` there."""
    _linked(d, fake, *trash, *live)
    _trash(d, fake, *trash)
    answer = _write(d, Owner=to)
    assert set(_after(d, answer)["lost_links"]["eown"]) == set(trash)
    d.mark = len(fake.requests)
    write_id: int = answer["write_id"]
    return write_id


def _held(fake: FakeNotion, name: str = "Owner") -> list[str]:
    """What the relation shows, each link as many times as it is there."""
    return sorted(_ids(_prop(fake, P1, name)))


def _shown(fake: FakeNotion, *restored: str, name: str = "Owner") -> list[str]:
    """What the relation shows with the pages `restored` from the trash."""
    for one in restored:
        fake.restore(one)
    return _held(fake, name)


def _said(answer: dict, words: str = NOT_PUT_BACK) -> str:
    """The parts of the warning that hold `words`."""
    return "; ".join(part for part in answer.get("warning", "").split("; ") if words in part)


def _sent_ids(answer: dict, pid: str = "eown") -> list[str]:
    return [one["id"] for one in
            answer["notion_request"]["body"]["properties"][pid]["relation"]]


def _spoil(d: Daemon, write: int, change: Callable[[dict], object]) -> None:
    (row,) = [row for row in d.writes() if row["id"] == write]
    after = json.loads(row["after_json"])
    change(after)
    d.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?", (json.dumps(after), write))
    d.conn.commit()


# -- where the page is by the time of the revert --


@LISTS
def test_a_page_in_the_trash_yet_gets_its_link_back(
    daemon: Daemon, fake: FakeNotion, to: list[str]
) -> None:
    write = _lost(daemon, fake, B, to=to)

    done = daemon.revert(write)

    assert done["ok"] is True and "not_as_asked" not in done, done
    assert not _said(done) and A in _said(done, "does not show, its pages in the trash"), done
    assert _after(daemon, done)["in_trash"] == {"eown": [A]}
    assert _asked(daemon, [A]) == [A]
    assert _shown(fake, A) == [A, B] and _ids(_prop(fake, A, "Back")) == [P1]


@LISTS
def test_a_page_restored_since_gets_its_link_back(
    daemon: Daemon, fake: FakeNotion, to: list[str]
) -> None:
    """Out of the trash and not in the relation: the write took it out, no person did."""
    write = _lost(daemon, fake, B, to=to)
    fake.restore(A)

    done = daemon.revert(write)

    assert done["ok"] is True and "warning" not in done and _held(fake) == [A, B], done


def _deleted(fake: FakeNotion) -> None:
    fake.delete(A)


def _closed(fake: FakeNotion) -> None:
    fake.fail(f"^/v1/pages/{A}$", 404, times=99, method="GET", code="object_not_found")


def _refused(status: int) -> Callable[[FakeNotion], None]:
    def since(fake: FakeNotion) -> None:
        fake.fail(f"^/v1/pages/{A}$", status, times=99, method="GET")

    since.__name__ = f"refused {status}"
    return since


def _moved(fake: FakeNotion) -> None:
    fake.restore(A)
    fake.set_parent(A, {"type": "data_source_id", "data_source_id": page_id(999)})


def _moved_to_another_database(fake: FakeNotion) -> None:
    """One whose rows Notion names by the database."""
    fake.restore(A)
    fake.set_parent(A, {"type": "database_id", "database_id": page_id(998)})


def _moved_under_a_page(fake: FakeNotion) -> None:
    fake.restore(A)
    fake.set_parent(A, {"type": "page_id", "page_id": page_id(997)})


@LISTS
@pytest.mark.parametrize("since", [
    _deleted, _closed, _refused(403), _refused(400), _moved, _moved_to_another_database,
    _moved_under_a_page])
def test_a_page_not_there_to_link_is_named_and_the_rest_goes_back(
    daemon: Daemon, fake: FakeNotion, since: Callable[[FakeNotion], None], to: list[str]
) -> None:
    write = _lost(daemon, fake, C, trash=(A, B), to=to and [C])
    since(fake)

    done = daemon.revert(write)

    assert done["ok"] is True, done
    said = _said(done)
    assert A in said and B not in said and "Owner" in said and f"write {write}" in said, done
    assert _shown(fake, B) == [B, C]


def test_where_none_of_the_pages_is_there_the_list_before_goes_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write = _lost(daemon, fake, B, to=[])
    fake.delete(A)

    done = daemon.revert(write)

    assert done["ok"] is True and A in _said(done) and _held(fake) == [B], done


def test_a_row_of_a_wiki_database_gets_its_link_back(daemon: Daemon, fake: FakeNotion) -> None:
    """Notion names its parent by the database, not by the data source."""
    write = _lost(daemon, fake, B, to=[])
    fake.make_wiki(DS_PEOPLE)
    assert fake.page(A)["parent"]["type"] == "database_id"

    done = daemon.revert(write)

    assert done["ok"] is True and not _said(done) and _shown(fake, A) == [A, B], done


# -- a person linked it meanwhile --


def test_a_page_restored_and_linked_by_hand_stops_the_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write = _lost(daemon, fake, B, to=[])
    fake.restore(A)
    _prop(fake, P1, "Owner")["relation"] = [{"id": A}]

    refused = daemon.revert(write)

    assert refused.get("code") == "version_conflict" and daemon.sent() == [], refused
    assert _held(fake) == [A]


def test_a_page_linked_by_hand_in_the_trash_is_linked_once(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """P1 does not show it, so its version is the one the write left."""
    write = _lost(daemon, fake, B, to=[])
    _prop(fake, P1, "Owner")["relation"] = [{"id": A}]

    done = daemon.revert(write)

    assert done["ok"] is True and _shown(fake, A) == [A, B], done


# -- Notion does not tell --


@pytest.mark.parametrize("dry", [True, False])
@pytest.mark.parametrize("status", [401, 429, 500, 503])
def test_a_page_not_told_of_stops_the_revert_until_it_is(
    daemon: Daemon, fake: FakeNotion, status: int, dry: bool
) -> None:
    write = _lost(daemon, fake, B, to=[])
    fake.fail(f"^/v1/pages/{A}$", status, times=99, method="GET", retry_after="30")

    failed = daemon.revert(write, dry_run=dry)

    assert failed.get("code") == "notion_error" and daemon.sent() == [], failed
    for word in ("Owner", A, "nothing was written", "revert again"):
        assert word in failed["error"], failed
    fake.clear_failures()
    done = daemon.revert(write)
    assert done["ok"] is True and _shown(fake, A) == [A, B], done


@pytest.mark.parametrize("dry", [True, False])
@pytest.mark.parametrize("status", [401, 403])
def test_where_the_page_of_the_write_is_refused_as_well_nothing_is_written(
    daemon: Daemon, fake: FakeNotion, status: int, dry: bool
) -> None:
    """The token lost its rights, and not to the page of the link alone."""
    write = _lost(daemon, fake, B, to=[])
    fake.fail(f"^/v1/pages/{A}$", status, times=99, method="GET", then=lambda: fake.fail(
        PAGE, status, times=99, method="GET"))

    failed = daemon.revert(write, dry_run=dry)

    assert failed.get("code") == "notion_error" and daemon.sent() == [], failed
    fake.clear_failures()
    done = daemon.revert(write)
    assert done["ok"] is True and _shown(fake, A) == [A, B], done


@pytest.mark.parametrize("dry", [True, False])
def test_with_no_time_left_to_ask_nothing_is_written(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, dry: bool
) -> None:
    write = _lost(daemon, fake, B, to=[])
    with monkeypatch.context() as short:
        short.setattr(write_protocol, "ANSWER_TIMEOUT_S",
                      write_protocol.ANSWER_MARGIN_S + 2 * REQUEST_S - 1)

        failed = daemon.revert(write, dry_run=dry)

    assert failed.get("code") == "notion_error" and daemon.sent() == [], failed
    assert _asked(daemon, [A]) == []
    # By hand `before` alone would lose the link: where its page is kept is told.
    for word in ("Owner", A, "no time left", "nothing was written", "revert again later",
                 f"'before' of write {write}", "'lost_links'"):
        assert word in failed["error"], failed
    done = daemon.revert(write)
    assert done["ok"] is True and _shown(fake, A) == [A, B], done


def test_the_way_by_hand_names_lost_links_only_where_the_row_has_them(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _linked(daemon, fake, A, B)
    _trash(daemon, fake, A)
    write = _write(daemon, Owner=[A])["write_id"]
    monkeypatch.setattr(write_protocol, "ANSWER_TIMEOUT_S",
                        write_protocol.ANSWER_MARGIN_S + 2 * REQUEST_S - 1)

    failed = daemon.revert(write)

    assert failed.get("code") == "notion_error" and "lost_links" not in failed["error"], failed


# -- beside the pages the write kept, and of two relations --


def _kept_and_lost(d: Daemon, fake: FakeNotion) -> int:
    """A write that kept the link to B, in the trash, and took out that to A."""
    _linked(d, fake, A, B, C)
    _trash(d, fake, A, B)
    answer = _write(d, Owner=[B])
    after = _after(d, answer)
    assert (after["lost_links"], after["in_trash"]) == ({"eown": [A]}, {"eown": [B]})
    d.mark = len(fake.requests)
    write_id: int = answer["write_id"]
    return write_id


def test_a_page_the_write_kept_and_one_it_took_out_go_back_together(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write = _kept_and_lost(daemon, fake)

    done = daemon.revert(write)

    assert done["ok"] is True and sorted(_asked(daemon, [A, B])) == [A, B], done
    assert _shown(fake, A, B) == [A, B, C]


def test_of_two_restored_pages_the_one_a_person_took_out_stays_out(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """B was in the relation after the write, so a person took it out; A was not."""
    write = _kept_and_lost(daemon, fake)
    fake.restore(A)
    fake.restore(B)
    _prop(fake, P1, "Owner")["relation"] = []

    done = daemon.revert(write)

    assert done["ok"] is True and _held(fake) == [A, C], done
    assert B in _said(done, "taken out of the relation since") and A not in _said(done), done


def test_a_page_the_write_kept_that_notion_finds_no_more_still_stops_the_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write = _kept_and_lost(daemon, fake)
    fake.delete(B)

    refused = daemon.revert(write)

    assert refused.get("code") == "invalid_value" and daemon.sent() == [], refused
    assert B in refused["error"] and A not in refused["error"]
    assert "'lost_links'" in refused["error"], refused


def _of_two(d: Daemon, fake: FakeNotion) -> int:
    """A write that took A, in the trash, out of both Owner and Helper."""
    _linked(d, fake, A, B)
    _second_relation(d, fake, "dual_property", A, B)
    _trash(d, fake, A)
    answer = _write(d, Owner=[], Helper=[])
    assert _after(d, answer)["lost_links"] == {"eown": [A], "ehlp": [A]}
    d.mark = len(fake.requests)
    write_id: int = answer["write_id"]
    return write_id


def test_a_page_of_two_relations_is_asked_for_once_and_goes_back_to_both(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write = _of_two(daemon, fake)
    fake.restore(A)

    dry = daemon.revert(write, dry_run=True)

    assert dry["ok"] is True and _asked(daemon, [A]) == [A], dry
    done = daemon.revert(write)
    assert done["ok"] is True and _held(fake) == _held(fake, "Helper") == [A, B], done


def test_a_page_of_two_relations_found_no_more_is_asked_for_once_and_named_for_both(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write = _of_two(daemon, fake)
    fake.delete(A)

    done = daemon.revert(write)

    assert done["ok"] is True and _asked(daemon, [A]) == [A], done
    assert f"Owner: {A}" in done["warning"] and f"Helper: {A}" in done["warning"], done
    assert _held(fake) == _held(fake, "Helper") == [B]


def test_a_page_found_no_more_that_one_relation_kept_stops_the_revert_of_both(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Helper lost the link and Owner kept it: one answer, and each goes by its own rule."""
    _linked(daemon, fake, A, B)
    _second_relation(daemon, fake, "dual_property", A, B)
    _trash(daemon, fake, A)
    write = _write(daemon, Owner=[A], Helper=[])["write_id"]
    fake.delete(A)
    daemon.mark = len(fake.requests)

    refused = daemon.revert(write)

    assert refused.get("code") == "invalid_value" and daemon.sent() == [], refused
    assert "Owner" in refused["error"] and _asked(daemon, [A]) == [A], refused


@pytest.mark.parametrize("dry", [True, False])
@pytest.mark.parametrize(("kept", "lost"), [("Owner", "Helper"), ("Helper", "Owner")])
def test_a_page_refused_that_one_relation_kept_stops_the_revert_of_both(
    daemon: Daemon, fake: FakeNotion, kept: str, lost: str, dry: bool
) -> None:
    """A refusal is no word that the page is gone, whichever relation asks first."""
    _linked(daemon, fake, A, B)
    _second_relation(daemon, fake, "dual_property", A, B)
    _trash(daemon, fake, A)
    fields: dict[str, Any] = {kept: [A], lost: []}
    write = _write(daemon, **fields)["write_id"]
    _refused(403)(fake)
    daemon.mark = len(fake.requests)

    failed = daemon.revert(write, dry_run=dry)

    assert failed.get("code") == "notion_error" and daemon.sent() == [], failed
    for word in (f"{kept}: page {A}", "revert again", "by hand", "'lost_links'"):
        assert word in failed["error"], failed


# -- the most a relation takes --


def _full(d: Daemon, fake: FakeNotion, live: int, *trash: str) -> tuple[int, list[str]]:
    people = [page_id(400 + n) for n in range(live)]
    fake.cut_long_lists()
    return _lost(d, fake, *people, trash=trash, to=[]), people


def test_past_the_most_a_relation_takes_the_page_is_named_and_the_rest_goes_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write, people = _full(daemon, fake, RELATION_MAX, A)

    done = daemon.revert(write)

    assert done["ok"] is True and A in _said(done) and str(RELATION_MAX) in _said(done), done
    assert _shown(fake, A) == people


def test_the_last_place_of_a_relation_goes_to_the_first_page(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write, people = _full(daemon, fake, RELATION_MAX - 1, A, B)

    done = daemon.revert(write)

    assert done["ok"] is True and B in _said(done) and A not in _said(done), done
    assert _shown(fake, A, B) == [A, *people]


def test_a_page_the_write_kept_takes_its_place_first(daemon: Daemon, fake: FakeNotion) -> None:
    people = [page_id(400 + n) for n in range(RELATION_MAX - 1)]
    fake.cut_long_lists()
    _linked(daemon, fake, A, B, *people)
    _trash(daemon, fake, A, B)
    write = _write(daemon, Owner=[B])["write_id"]

    done = daemon.revert(write)

    assert done["ok"] is True and A in _said(done) and B not in _said(done), done
    assert _shown(fake, A, B) == [B, *people]


def test_where_the_pages_the_write_kept_are_too_many_the_refusal_names_them_alone(
    daemon: Daemon, fake: FakeNotion
) -> None:
    people = [page_id(400 + n) for n in range(RELATION_MAX)]
    fake.cut_long_lists()
    _linked(daemon, fake, A, B, C, *people)
    _trash(daemon, fake, A, B, C)
    write = _write(daemon, Owner=[C])["write_id"]
    daemon.mark = len(fake.requests)

    refused = daemon.revert(write)

    assert refused.get("code") == "invalid_value" and daemon.sent() == [], refused
    assert f"{RELATION_MAX + 1} pages to put back" in refused["error"], refused
    assert C in refused["error"] and A not in refused["error"] and B not in refused["error"]


# -- a revert of the revert --


def test_reverted_there_and_back_the_link_of_a_page_in_the_trash_stays(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The revert of the revert keeps it, as any link its row names in `in_trash`."""
    first = daemon.revert(_lost(daemon, fake, B, to=[]))
    second = daemon.revert(first["write_id"])
    assert second["ok"] is True and "lost_links" not in _after(daemon, second), second
    assert _held(fake) == [A]
    third = daemon.revert(second["write_id"])

    assert third["ok"] is True and _shown(fake, A) == [A, B], third


def test_reverted_there_and_back_the_link_of_a_restored_page_goes_with_the_list(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write = _lost(daemon, fake, B, to=[])
    fake.restore(A)
    first = daemon.revert(write)
    second = daemon.revert(first["write_id"])
    assert second["ok"] is True and _held(fake) == [], second
    third = daemon.revert(second["write_id"])

    assert third["ok"] is True and _held(fake) == [A, B], third


# -- a dry run, a lost answer, a row without the key --


def test_a_dry_run_sends_nothing_and_shows_the_links_it_would_put_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write = _lost(daemon, fake, C, trash=(A, B), to=[])
    fake.delete(A)

    dry = daemon.revert(write, dry_run=True)

    assert dry["ok"] is True and daemon.sent() == [], dry
    assert sorted(_sent_ids(dry)) == [B, C]
    done = daemon.revert(write)
    assert _said(dry) == _said(done) and A in _said(dry), (dry, done)


@LISTS
@pytest.mark.parametrize("applied", [True, False], ids=["landed", "not landed"])
@pytest.mark.parametrize("times", [1, 2])
def test_after_a_lost_answer_the_link_is_there_once(
    daemon: Daemon, fake: FakeNotion, to: list[str], applied: bool, times: int
) -> None:
    write = _lost(daemon, fake, B, to=to)
    fake.fail(PAGE, 502, times=times, method="PATCH", applied=applied)

    first = daemon.revert(write)

    if times == 1 or (applied and not to):
        assert first["ok"] is True, first
    else:
        # The page shows the same with the link and without.
        assert first["code"] == ("outcome_unknown" if to else "notion_error"), first
        again = daemon.revert(write)
        assert again["ok"] is True, again
    assert _shown(fake, A) == [A, B]


@LISTS
def test_a_row_without_the_key_takes_the_requests_of_a_plain_revert(
    daemon: Daemon, fake: FakeNotion, to: list[str]
) -> None:
    """That of a write journaled before the key was kept."""
    write = _lost(daemon, fake, B, to=to)
    _spoil(daemon, write, lambda after: after.pop("lost_links"))
    page = ("GET", f"/v1/pages/{P1}")

    done = daemon.revert(write)

    assert done["ok"] is True and "warning" not in done and _shown(fake, A) == [B], done
    # The sync has A as linked yet, so Notion is asked whether the revert takes that link out,
    # and the page is looked at again. After the PATCH, the page, and the one the list takes
    # in, for its other side.
    reread = [] if to else [("GET", f"/v1/pages/{B}")]
    assert daemon.sent(writes_only=False) == [
        page, ("GET", f"/v1/pages/{A}"), page, ("PATCH", page[1]), page, *reread]


@pytest.mark.parametrize("spoiled", [
    [], "x", {"eown": "x"}, {"eown": [1]}, {"": None}], ids=str)
@pytest.mark.parametrize("dry", [True, False])
def test_a_row_with_the_key_spoiled_is_refused(
    daemon: Daemon, fake: FakeNotion, spoiled: Any, dry: bool
) -> None:
    write = _lost(daemon, fake, B, to=[])
    _spoil(daemon, write, lambda after: after.update(lost_links=spoiled))

    refused = daemon.revert(write, dry_run=dry)

    assert refused.get("code") == "invalid_value" and daemon.sent() == [], refused
    for word in ("'lost_links'", f"write {write}", "nothing was written", "by hand"):
        assert word in refused["error"], refused
    assert _asked(daemon, [A]) == []


# -- what the write says of its revert --


BRINGS = "The revert of this write puts them back"
NO_REVERT = "no revert brings them back"
UNKNOWN_LOST = "no revert brings back a link lost so"


@pytest.mark.parametrize("dry", [True, False])
def test_an_update_page_says_that_its_revert_puts_the_links_back(
    daemon: Daemon, fake: FakeNotion, dry: bool
) -> None:
    _linked(daemon, fake, A, B)
    _trash(daemon, fake, A)

    answer = _write(daemon, Owner=[B], dry_run=dry)

    assert BRINGS in answer["warning"] and NO_REVERT not in answer["warning"], answer
    assert "takes out the links to these pages in the trash" in answer["warning"], answer
    assert UNKNOWN_LOST not in answer["warning"]


def test_the_revert_of_an_update_page_says_the_same_and_its_own_revert_does_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    for n in (201, 203):
        fake.put_page(DS_PEOPLE, person_page(n, []))
    _linked(daemon, fake, B)
    write = _write(daemon, Owner=[C])["write_id"]
    # Linked by another client while A is in the trash: P1 does not show it.
    fake.put_page(DS_PEOPLE, person_page(201, [P1]))
    _passes(daemon)
    _trash(daemon, fake, A)
    _prop(fake, P1, "Owner")["relation"].append({"id": A})

    first = daemon.revert(write)
    assert first["ok"] is True and BRINGS in first["warning"] and A in first["warning"], first
    assert _after(daemon, first)["lost_links"] == {"eown": [A]}
    second = daemon.revert(first["write_id"])

    assert second["ok"] is True and _shown(fake, A) == [A, C], second


def test_a_destructive_write_says_that_no_revert_brings_the_links_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _linked(daemon, fake, A, B)
    _prop(fake, P1, "Files")["files"] = [{
        "name": "plan.pdf", "type": "file",
        "file": {"url": "https://files.example/plan.pdf?sig=1", "expiry_time": "2026-10-17"}}]
    fake.page(P1)["last_edited_time"] = "2026-10-16T11:00:00.000Z"
    _passes(daemon)
    _trash(daemon, fake, A)

    answer = _write(daemon, op="update_page_destructive", Owner=[B], Files=[])

    assert NO_REVERT in answer["warning"] and BRINGS not in answer["warning"], answer
    assert "takes out for good" in answer["warning"], answer


@pytest.mark.parametrize("why", ["not told", "not asked", "past the ten"])
def test_of_links_not_known_of_it_is_said_that_no_revert_brings_them_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    people = [page_id(300 + n) for n in range(11)] if why == "past the ten" else [A]
    _linked(daemon, fake, *people, C)
    _trash(daemon, fake, *people)
    if why == "not told":
        fake.fail(f"^/v1/pages/{A}$", 500, times=99, method="GET")
    elif why == "not asked":
        monkeypatch.setattr(write_protocol, "ANSWER_TIMEOUT_S",
                            write_protocol.ANSWER_MARGIN_S + write_protocol.CALL_SECONDS_MAX)
    else:
        for one in people:
            fake.delete(one)

    answer = _write(daemon, Owner=[C])

    assert "is not known" in answer["warning"] and BRINGS not in answer["warning"], answer
    assert answer["warning"].count(UNKNOWN_LOST) == 1, answer
    assert "lost_links" not in _after(daemon, answer)
