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
from daemon import DS_PEOPLE, P1, Daemon, page_id, person_page, text
from fake_notion import FakeNotion
from test_check_on_read import add_field
from test_update_edited_since import _once_written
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
from trove.api_limits import REQUEST_BYTES_MAX, wire
from trove.notion import REQUEST_S
from trove.write_base import TEXT_MAX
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


@pytest.mark.parametrize("dry", [True, False])
@pytest.mark.parametrize("status", [403, 400])
def test_a_page_refused_is_asked_for_once_and_told_of_in_one_phrase(
    daemon: Daemon, fake: FakeNotion, status: int, dry: bool
) -> None:
    """The sync has A as linked yet, so the look for the links the revert itself takes out comes
    upon it again."""
    write = _lost(daemon, fake, C, trash=(A, B), to=[])
    _refused(status)(fake)

    done = daemon.revert(write, dry_run=dry)

    gone = (f"Owner: {A} not put back: write {write} took the link out, and Notion gives no such "
            "page now in the database the relation points to: it was deleted for good, closed to "
            "the integration or moved")
    in_trash = "" if dry else (
        "Notion keeps in the relation, and does not show, its pages in the trash "
        f"(Owner: {B}): a list written without them takes them out, and they are not there when "
        "restored; ")
    assert done["warning"] == in_trash + gone, done
    page, patch = ("GET", f"/v1/pages/{P1}"), [] if dry else [
        ("PATCH", f"/v1/pages/{P1}"), ("GET", f"/v1/pages/{P1}"), ("GET", f"/v1/pages/{C}")]
    assert daemon.sent(writes_only=False) == [
        page, ("GET", f"/v1/pages/{A}"), ("GET", f"/v1/pages/{B}"), page, *patch]


def test_a_page_moved_and_in_the_trash_is_told_of_in_one_phrase(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """In its new database it has no such relation, which alone would be a link not known of."""
    write = _lost(daemon, fake, B, to=[])
    fake.set_parent(A, {"type": "data_source_id", "data_source_id": page_id(999)})
    del fake.page(A)["properties"]["Back"]

    done = daemon.revert(write)

    assert done["ok"] is True and A in _said(done), done
    assert done["warning"].count(A) == 1 and "is not known" not in done["warning"], done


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


@pytest.mark.parametrize("dry", [True, False])
def test_a_page_of_two_relations_refused_is_asked_for_once_and_named_for_both(
    daemon: Daemon, fake: FakeNotion, dry: bool
) -> None:
    write = _of_two(daemon, fake)
    _refused(403)(fake)

    done = daemon.revert(write, dry_run=dry)

    assert done["ok"] is True and _asked(daemon, [A]) == [A], done
    for name in ("Owner", "Helper"):
        assert done["warning"].count(f"{name}: {A} not put back") == 1, done
    assert done["warning"].count(A) == 2, done


def test_a_page_refused_is_told_of_for_the_relation_whose_link_the_row_does_not_name(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Of Owner the row tells that the write took the link out; of Helper nobody knows, and one
    refusal is the answer for both."""
    write = _of_two(daemon, fake)
    _spoil(daemon, write, lambda after: after["lost_links"].pop("ehlp"))
    _refused(403)(fake)

    done = daemon.revert(write)

    assert done["ok"] is True and _asked(daemon, [A]) == [A], done
    assert _said(done).startswith(f"Owner: {A}") and "Helper" not in _said(done), done
    assert f"(Helper: {A})" in _said(done, "is not known"), done
    assert done["warning"].count(A) == 2, done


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
    assert _asked(daemon, [A]) == [A], failed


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


def test_past_the_most_a_link_made_anew_in_the_trash_is_kept_by_the_row_of_the_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Another client linked A again: this revert is the one that takes that link out."""
    write, _people = _full(daemon, fake, RELATION_MAX, A)
    _prop(fake, P1, "Owner")["relation"] = [{"id": A}]
    _prop(fake, A, "Back")["relation"] = [{"id": P1}]

    done = daemon.revert(write)

    assert done["ok"] is True and A in _said(done), done
    assert A in _said(done, "takes out the links"), done
    assert _after(daemon, done)["lost_links"] == {"eown": [A]}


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


# -- a write whose revert is sure to be refused --


def _takes_out_a(d: Daemon, fake: FakeNotion, by: str, **fields: Any) -> Callable[..., dict]:
    """What makes the write that takes out of Owner, which shows B, the link to A, in the trash:
    an update_page that writes `fields` too, or the revert of one that did."""
    if by == "update_page":
        _linked(d, fake, A, B)
        _trash(d, fake, A)
        return lambda **more: d.call(
            op="update_page", profile="editor", page_id=P1, expected_version=d.version(P1),
            properties={"Owner": [], **fields}, allow_flatten=True, **more)
    fake.put_page(DS_PEOPLE, person_page(203, []))
    _linked(d, fake, B)
    write = _write(d, Owner=[C], **fields)["write_id"]
    # Linked by another client while A is in the trash: P1 does not show it.
    fake.put_page(DS_PEOPLE, person_page(201, [P1]))
    _passes(d)
    _trash(d, fake, A)
    _prop(fake, P1, "Owner")["relation"].append({"id": A})
    return lambda **more: d.revert(write, **more)


def _promised_to_none(d: Daemon, answer: dict) -> None:
    """The answer says that the link to A is lost for good, and its row keeps the id."""
    assert answer["ok"] is True and A in _said(answer, "takes out for good"), answer
    assert NO_REVERT in answer["warning"] and BRINGS not in answer["warning"], answer
    assert _after(d, answer)["lost_links"] == {"eown": [A]}


def _told_before(write: Callable[..., dict]) -> dict:
    """The answer of the write, whose dry run said of the links what it says."""
    dry = write(dry_run=True)
    answer = write()
    assert dry["warning"] == answer["warning"], (dry, answer)
    return answer


def _by_hand(answer: dict, error: str, *, links: bool = True) -> None:
    """The refusal tells the way by hand, and what does not go back by it."""
    for word in ("nothing was written", f"update_page page_id={P1}",
                 f"'before' of write {answer['write_id']}", f"{REQUEST_BYTES_MAX} bytes",
                 f"{RELATION_MAX} pages",
                 f"{TEXT_MAX} characters", "no formatting", "only in Notion"):
        assert word in error, error
    assert ("'lost_links'" in error) is links, error


def _refused_for_good(d: Daemon, answer: dict) -> str:
    d.mark = len(d.fake.requests)
    for dry in (True, False):
        refused = d.revert(answer["write_id"], dry_run=dry)
        assert refused.get("ok") is not True and d.sent() == [], refused
    error: str = refused["error"]
    return error


BY = pytest.mark.parametrize("by", ["update_page", "revert"])


@BY
def test_of_a_write_not_as_asked_no_revert_is_promised_and_the_way_by_hand_has_the_links(
    daemon: Daemon, fake: FakeNotion, by: str
) -> None:
    """A person wrote another field as the write landed: no revert writes over that."""
    write = _takes_out_a(daemon, fake, by, Amount=5)
    edited = _once_written(fake, lambda: _prop(fake, P1, "Amount").update(number=77))

    answer = write()

    assert edited and answer["not_as_asked"] == ["Amount"], answer
    _promised_to_none(daemon, answer)
    error = _refused_for_good(daemon, answer)
    for word in ("Amount held another value", f"update_page page_id={P1}",
                 f"'before' of write {answer['write_id']}", "'lost_links'"):
        assert word in error, error
    (row,) = [row for row in daemon.writes() if row["id"] == answer["write_id"]]
    before = _ids(json.loads(row["before_json"])["properties"]["eown"])
    _write(daemon, Owner=[*before, *_after(daemon, answer)["lost_links"]["eown"]])
    assert _shown(fake, A) == sorted([A, *before])


def test_the_refusal_of_a_write_that_took_no_link_out_names_no_lost_links(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _once_written(fake, lambda: _prop(fake, P1, "Amount").update(number=77))

    answer = _write(daemon, Amount=5)

    assert answer["not_as_asked"] == ["Amount"] and "warning" not in answer, answer
    assert _refused_for_good(daemon, answer).endswith(
        f"those before it are in 'before' of write {answer['write_id']} (tool list_writes)")


def _with_an_icon(d: Daemon) -> dict:
    return d.call(op="update_page", profile="editor", page_id=P1, expected_version=d.version(P1),
                  properties={"Owner": []}, icon="\N{SEEDLING}")


@pytest.mark.parametrize("theirs", [
    {"type": "file", "file": {"url": "https://files.example/a.png?sig=1",
                              "expiry_time": "2026-10-17"}},
    {"type": "emoji", "emoji": "\N{CACTUS}"}], ids=["an upload", "an emoji"])
def test_an_icon_uploaded_as_the_write_landed_leaves_no_revert_to_promise(
    daemon: Daemon, fake: FakeNotion, theirs: dict
) -> None:
    _linked(daemon, fake, A, B)
    _trash(daemon, fake, A)
    edited = _once_written(fake, lambda: fake.page(P1).update(icon=theirs))

    answer = _with_an_icon(daemon)

    assert edited and "not_as_asked" not in answer, answer
    if theirs["type"] == "file":
        _promised_to_none(daemon, answer)
        error = _refused_for_good(daemon, answer)
        for word in ("the icon was changed", "undo the write by hand",
                     f"'before' of write {answer['write_id']}", "'lost_links'"):
            assert word in error, error
        return
    assert BRINGS in answer["warning"], answer
    assert daemon.revert(answer["write_id"])["ok"] is True and _shown(fake, A) == [A, B]


def test_an_icon_changed_before_the_request_goes_again_names_the_links_as_well(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _linked(daemon, fake, A, B)
    _trash(daemon, fake, A)
    write = _with_an_icon(daemon)["write_id"]
    fake.fail(PAGE, 429, times=1, method="PATCH", retry_after="0", then=lambda: fake.page(
        P1).update(icon={"type": "emoji", "emoji": "\N{CACTUS}"}))

    refused = daemon.revert(write)

    assert refused.get("code") == "version_conflict", refused
    for word in ("the icon was changed", f"'before' of write {write}", "'lost_links'"):
        assert word in refused["error"], refused


def test_with_no_link_taken_out_the_refusal_over_an_icon_is_as_it_was(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write = _with_an_icon(daemon)["write_id"]
    fake.page(P1)["icon"] = {"type": "emoji", "emoji": "\N{CACTUS}"}

    refused = daemon.revert(write)

    assert refused["code"] == "version_conflict", refused
    assert refused["error"].endswith("nothing was written; undo the write by hand"), refused


def test_an_icon_the_write_did_not_touch_does_not_stop_its_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.page(P1)["icon"] = {"type": "file", "file": {
        "url": "https://files.example/a.png?sig=1", "expiry_time": "2026-10-17"}}
    write = _takes_out_a(daemon, fake, "update_page")

    answer = write()

    assert BRINGS in answer["warning"], answer
    assert daemon.revert(answer["write_id"])["ok"] is True and _shown(fake, A) == [A, B]


def _runs(count: int) -> list[dict]:
    """A text of `count` stretches, each of other formatting than the one before."""
    return [one for n in range(count) for one in text(f"{n} ", bold=n % 2 == 0)]


@pytest.mark.parametrize("runs", [100, 101])
def test_a_text_longer_than_a_write_takes_leaves_no_revert_to_promise(
    daemon: Daemon, fake: FakeNotion, runs: int
) -> None:
    """A person may have written one so long; no request puts it back. By hand it goes back
    without its formatting."""
    _prop(fake, P1, "Notes")["rich_text"] = _runs(runs)

    answer = _told_before(_takes_out_a(daemon, fake, "update_page", Notes="short"))

    if runs == 100:
        assert BRINGS in answer["warning"], answer
        assert daemon.revert(answer["write_id"])["ok"] is True and _shown(fake, A) == [A, B]
        return
    _promised_to_none(daemon, answer)
    error = _refused_for_good(daemon, answer)
    assert "Notes: " in error and "101 text objects" in error, error
    _by_hand(answer, error)
    plain = "".join(f"{n} " for n in range(runs))
    _write(daemon, Notes=plain, Owner=[B, *_after(daemon, answer)["lost_links"]["eown"]])
    assert _shown(fake, A) == [A, B]


@pytest.mark.parametrize("live", [RELATION_MAX - 1, RELATION_MAX])
def test_more_pages_than_a_relation_takes_leave_no_revert_to_promise(
    daemon: Daemon, fake: FakeNotion, live: int
) -> None:
    """With C, in the trash, which the write kept there."""
    people = [page_id(400 + n) for n in range(live)]
    fake.cut_long_lists()
    _linked(daemon, fake, A, C, *people)
    _trash(daemon, fake, A, C)

    answer = _write(daemon, Owner=[C])

    if live == RELATION_MAX:
        _promised_to_none(daemon, answer)
        error = _refused_for_good(daemon, answer)
        assert f"{RELATION_MAX + 1} pages to put back" in error, error
        _by_hand(answer, error)
        return
    assert BRINGS in answer["warning"], answer
    assert daemon.revert(answer["write_id"])["ok"] is True


@pytest.mark.parametrize("live", [RELATION_MAX, RELATION_MAX + 1])
def test_a_list_before_longer_than_a_relation_takes_leaves_no_revert_to_promise(
    daemon: Daemon, fake: FakeNotion, live: int
) -> None:
    """A person linked them all; Notion takes no such list in a request."""
    people = [page_id(400 + n) for n in range(live)]
    fake.cut_long_lists()
    _linked(daemon, fake, A, *people)
    _trash(daemon, fake, A)

    answer = _told_before(lambda **more: daemon.call(
        op="update_page", profile="editor", page_id=P1, expected_version=daemon.version(P1),
        properties={"Owner": []}, **more))

    if live == RELATION_MAX:
        assert daemon.revert(answer["write_id"])["ok"] is True
        return
    _promised_to_none(daemon, answer)
    error = _refused_for_good(daemon, answer)
    assert f"Owner: {live} pages to put back" in error, error
    _by_hand(answer, error)


def test_a_field_new_to_the_page_leaves_no_revert_to_promise(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The page held nothing of it, and the journal has no value to put back."""
    add_field(fake, "Term")

    answer = _told_before(_takes_out_a(daemon, fake, "update_page", Term=7))

    assert daemon.props(P1)["enew"]["number"] == 7
    _promised_to_none(daemon, answer)
    assert "holds no value of enew" in _refused_for_good(daemon, answer)


@pytest.mark.parametrize("over", [0, 1])
def test_values_before_of_more_than_a_request_leave_no_revert_to_promise(
    daemon: Daemon, fake: FakeNotion, over: int
) -> None:
    """Counted with the icon and the link to A, which go back with them: to the byte."""
    def held(last: int) -> None:
        _prop(fake, P1, "Notes")["rich_text"] = [
            one for content in (*["\u0436" * 2000] * 99, "x" * last) for one in text(content)]
        _passes(daemon)

    def write(**more: Any) -> dict:
        return daemon.call(
            op="update_page", profile="editor", page_id=P1, expected_version=daemon.version(P1),
            properties={"Owner": [], "Notes": "short", "Name": "short"}, icon="\N{SEEDLING}",
            allow_flatten=True, **more)

    _linked(daemon, fake, A, B)
    _prop(fake, P1, "Name")["title"] = text("\u0436" * 40_000)
    fake.page(P1)["icon"] = {"type": "external", "external": {
        "url": "https://example.com/" + "i" * 200}}
    _trash(daemon, fake, A)
    held(1)
    first = write()["write_id"]
    size = len(wire(daemon.revert(first, dry_run=True)["notion_request"]["body"]))
    assert 0 < REQUEST_BYTES_MAX - size < 1900, size
    assert daemon.revert(first)["ok"] is True
    held(1 + REQUEST_BYTES_MAX - size + over)

    answer = _told_before(write)

    if over:
        _promised_to_none(daemon, answer)
        error = _refused_for_good(daemon, answer)
        assert f"is {REQUEST_BYTES_MAX + 1} bytes" in error, error
        _by_hand(answer, error)
        return
    assert BRINGS in answer["warning"], answer
    assert daemon.revert(answer["write_id"])["ok"] is True and _shown(fake, A) == [A, B]


def test_with_no_link_taken_out_the_way_by_hand_names_no_lost_links(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _prop(fake, P1, "Notes")["rich_text"] = _runs(101)
    _passes(daemon)
    answer = daemon.call(
        op="update_page", profile="editor", page_id=P1, expected_version=daemon.version(P1),
        properties={"Notes": "short"}, allow_flatten=True)

    assert answer["ok"] is True and "warning" not in answer, answer
    _by_hand(answer, _refused_for_good(daemon, answer), links=False)
