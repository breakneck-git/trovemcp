"""The revert of a write of a relation that lacks pages in the trash: Notion keeps the link to
such a page and does not show it, so whether it still stands is told by the page alone. Each is
asked for before anything is sent: one in the trash yet goes back with the list, one out of it
that the relation does not show was taken out since, and one Notion does not find would have the
whole write refused. Then the page of the write is looked at once more.

Notion is the fake on 127.0.0.1; every id and value is invented.
"""

from __future__ import annotations

import copy
import json
import time
from collections.abc import Callable

import pytest
from daemon import (
    DS_OTHER,
    DS_PEOPLE,
    MAIN,
    P1,
    PEOPLE,
    T11,
    Daemon,
    page_id,
    read_at_most,
)
from fake_notion import PROPERTY_PAGE_SIZE, FakeNotion
from support import link_hash
from test_attach_file_property import _by_hand
from test_update_edited_since import (
    LOST,
    OURS,
    SIZE,
    THEIRS,
    _again,
    _asked_of,
    _held,
    _loses,
    _once_written,
    _props,
    _related,
    _start,
    _update,
)
from test_write_create import daemon  # noqa: F401 - a fixture

from trove import db, write_protocol
from trove.notion import REQUEST_S
from trove.sync import passes
from trove.write_values import RELATION_MAX

PAGE = f"^/v1/pages/{P1}$"
DEPTH = pytest.mark.parametrize("depth", ["revert", "revert of a revert"])


def _taken_out(fake: FakeNotion, *pages: str) -> None:
    """Each page out of the trash, and then out of the relation: Notion shows what it did."""
    for one in pages:
        fake.restore(one)
    held = _props(fake)["Owner"]
    held["relation"] = [x for x in held["relation"] if x["id"] not in pages]


def _to_revert(d: Daemon, fake: FakeNotion, ids: list[str], depth: str) -> tuple[int, list[str]]:
    """A write whose relation keeps a link to `ids[1]`, in the trash, and what the relation
    holds once it is reverted."""
    *before, _added = ids
    _start(d, fake, ids, before)
    answer, back = _update(d, Owner=ids), before
    if depth != "revert":
        answer, back = d.revert(answer["write_id"]), ids
    assert answer["ok"] is True and ids[1] in answer["warning"], answer
    d.mark = len(fake.requests)
    return answer["write_id"], back


def _sent_ids(answer: dict) -> list[str]:
    (value,) = answer["notion_request"]["body"]["properties"].values()
    return [x["id"] for x in value["relation"]]


@SIZE
@DEPTH
def test_a_page_in_the_trash_yet_is_asked_for_once_and_goes_back_with_the_list(
    daemon: Daemon, fake: FakeNotion, ids: list[str], depth: str  # noqa: F811
) -> None:
    write, back = _to_revert(daemon, fake, ids, depth)

    dry = daemon.revert(write, dry_run=True)

    assert dry["ok"] is True and set(_sent_ids(dry)) == set(back), dry
    assert _asked_of(daemon, ids[1]) == 1 and daemon.sent() == []
    done = daemon.revert(write)
    assert done["ok"] is True and set(_held(fake)) == set(back), done
    assert "taken out of the relation" not in done["warning"]


@SIZE
@DEPTH
def test_a_page_restored_and_taken_out_of_the_relation_since_is_not_put_back(
    daemon: Daemon, fake: FakeNotion, ids: list[str], depth: str  # noqa: F811
) -> None:
    write, back = _to_revert(daemon, fake, ids, depth)
    _taken_out(fake, ids[1])

    dry = daemon.revert(write, dry_run=True)
    done = daemon.revert(write)

    left = set(back) - {ids[1]}
    assert dry["ok"] is True and set(_sent_ids(dry)) == left, dry
    assert done["ok"] is True and set(_held(fake)) == left, done
    for told in (dry, done):
        assert "Owner" in told["warning"] and ids[1] in told["warning"]
        assert "taken out of the relation" in told["warning"]
        assert "someone" not in told["warning"] and "person" not in told["warning"]
    again = daemon.revert(done["write_id"])
    assert again["ok"] is True and ids[1] not in _held(fake) and "warning" not in again, again


@DEPTH
@pytest.mark.parametrize("dry", [True, False])
def test_a_page_notion_does_not_find_stops_the_revert_before_anything_is_sent(
    daemon: Daemon, fake: FakeNotion, depth: str, dry: bool  # noqa: F811
) -> None:
    ids = OURS[:3]
    write, back = _to_revert(daemon, fake, ids, depth)
    fake.fail(f"^/v1/pages/{ids[1]}$", 404, times=1, method="GET", code="object_not_found")

    refused = daemon.revert(write, dry_run=dry)

    assert refused.get("code") == "invalid_value" and daemon.sent() == [], refused
    for word in ("Owner", ids[1], "deleted for good", "closed to the integration",
                 "revert again", f"update_page page_id={P1}", f"write {write}", "is lost"):
        assert word in refused["error"], refused
    # Opened to the integration, it goes back.
    done = daemon.revert(write)
    assert done["ok"] is True and set(_held(fake)) == set(back), done


def test_past_a_page_deleted_for_good_the_values_before_are_written_by_hand(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    ids = OURS[:4]
    write, _back = _to_revert(daemon, fake, ids, "revert")
    fake.delete(ids[1])
    assert daemon.revert(write).get("code") == "invalid_value"
    assert daemon.sent() == []

    answer = _update(daemon, Owner=[ids[0], ids[2]])

    assert answer["ok"] is True and _held(fake) == [ids[0], ids[2]], answer


@DEPTH
@pytest.mark.parametrize("dry", [True, False])
@pytest.mark.parametrize("status", [403, 429, 500, 503])
def test_a_page_not_told_of_stops_the_revert_until_it_is(
    daemon: Daemon, fake: FakeNotion, depth: str, status: int, dry: bool  # noqa: F811
) -> None:
    ids = OURS[:3]
    write, back = _to_revert(daemon, fake, ids, depth)
    fake.fail(f"^/v1/pages/{ids[1]}$", status, times=99, method="GET", retry_after="30")

    failed = daemon.revert(write, dry_run=dry)

    assert failed.get("code") == "notion_error" and daemon.sent() == [], failed
    for word in ("Owner", ids[1], "nothing was written", "revert again", "by hand",
                 f"update_page page_id={P1}", f"'before' of write {write}", "are lost"):
        assert word in failed["error"], failed
    assert failed["error"].index("revert again") < failed["error"].index("by hand")
    if status == 429:
        assert _asked_of(daemon, ids[1]) == 1
    fake.clear_failures()
    done = daemon.revert(write)
    assert done["ok"] is True and set(_held(fake)) == set(back), done


@pytest.mark.parametrize(("ids", "left"), [
    (OURS[:3], -1), (OURS[:3], 15), (OURS, 15), (OURS, 25)],
    ids=["none", "short", "none for a long list", "long"])
def test_a_page_is_asked_for_only_while_the_call_has_time_to_write(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    ids: list[str], left: float
) -> None:
    """After it comes a look at the page, which reads all the call read before, the page and the
    rest of a list past its 25, with time for one request that hangs."""
    write, back = _to_revert(daemon, fake, ids, "revert")
    monkeypatch.setattr(write_protocol, "ANSWER_TIMEOUT_S",
                        write_protocol.ANSWER_MARGIN_S + 2 * REQUEST_S + left)
    monkeypatch.setattr(write_protocol, "GET_COST_S", 10.0)

    answer = daemon.revert(write)

    if left > 10 * (1 + (ids is OURS)):
        assert answer["ok"] is True and set(_held(fake)) == set(back), answer
        return
    assert answer.get("code") == "notion_error" and "time" in answer["error"], answer
    for word in ("Owner", ids[1], "nothing was written", "many such pages", "long lists",
                 "Notion is slow", "revert again later", "by hand", f"update_page page_id={P1}", f"'before' of write {write}", "are lost"):
        assert word in answer["error"], answer
    assert answer["error"].index("revert again later") < answer["error"].index("by hand")
    assert _asked_of(daemon, ids[1]) == 0 and daemon.sent() == []


def test_a_page_asked_for_of_one_relation_is_not_reckoned_in_the_look_after_that_of_another(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    ids = OURS[:4]
    _start(daemon, fake, ids, ids[:2])
    fake.trash(ids[2])
    _props(fake)["Also"] = {"id": "eals", "type": "relation", "relation": [{"id": ids[2]}],
                            "has_more": False}
    _again(daemon, fake, Also={"id": "eals", "name": "Also", "type": "relation", "relation": {
        "data_source_id": DS_PEOPLE, "type": "single_property", "single_property": {}}})
    answer = _update(daemon, Owner=[*ids[:2], ids[3]], Also=ids[2:])
    assert answer["ok"] is True, answer
    # Time for the look to read the page, and not for one request more.
    monkeypatch.setattr(write_protocol, "ANSWER_TIMEOUT_S",
                        write_protocol.ANSWER_MARGIN_S + 2 * REQUEST_S + 15)
    monkeypatch.setattr(write_protocol, "GET_COST_S", 10.0)
    daemon.mark = len(fake.requests)

    done = daemon.revert(answer["write_id"])

    assert done["ok"] is True, done
    assert [_asked_of(daemon, one) for one in ids[1:3]] == [1, 1]


def _takes(fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, get: float, patch: float) -> None:
    """Each GET takes `get` seconds from here on and each PATCH `patch`: counted, not waited."""
    real, spent = time.monotonic, [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: real() + spent[0])
    fake.slow("GET", lambda: spent.append(spent.pop() + get))
    fake.slow("PATCH", lambda: spent.append(spent.pop() + patch))


def _reverted_there_and_back(d: Daemon, fake: FakeNotion, write: int, ids: list[str],
                             before: list[str]) -> None:
    """`write`, which left `ids` in the relation, reverted, and its revert reverted: each as
    asked, and each page in the trash, all but the first of `before`, asked for once in a call."""
    for back in (before, ids):
        d.mark = len(fake.requests)
        answer = d.revert(write)
        assert answer["ok"] is True and "not_as_asked" not in answer, answer
        assert set(_held(fake)) == set(back)
        assert all(one in answer["warning"] for one in before[1:])
        assert {_asked_of(d, one) for one in before[1:]} == {1}
        write = answer["write_id"]


@pytest.mark.parametrize(("hidden", "requests"), [(1, 25), (2, 54), (1, 60), (2, 60)])
def test_a_revert_beside_a_long_list_ends_as_asked_and_is_itself_reverted(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    hidden: int, requests: int
) -> None:
    """A list of the page, not of the write, is read in `requests` requests, each time the page
    is looked at."""
    read_at_most(daemon, monkeypatch, 100)
    daemon.settings = daemon.service._page_writes._settings
    ids = OURS[:hidden + 2]
    _props(fake)["Who"]["people"] = [{"object": "user", "id": page_id(10000 + n)}
                                     for n in range(requests * PROPERTY_PAGE_SIZE)]
    _start(daemon, fake, ids, ids[:-1])
    for one in ids[2:-1]:
        fake.trash(one)
    fake.page(P1)["last_edited_time"] = "2026-10-16T11:00:00.000Z"
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, db.utc_now())
    answer = _update(daemon, Owner=ids)
    assert answer["ok"] is True, answer
    _takes(fake, monkeypatch, write_protocol.GET_COST_S, write_protocol.PATCH_COST_S)

    _reverted_there_and_back(daemon, fake, answer["write_id"], ids, ids[:-1])


def test_a_revert_with_many_pages_in_the_trash_ends_as_asked_and_is_itself_reverted(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """The write held one of them: the others are put in its row."""
    ids, more = OURS[:3], [page_id(3000 + n) for n in range(89)]
    write, before = _to_revert(daemon, fake, ids, "revert")
    held = _props(fake)["Owner"]["relation"]
    _related(fake, more)
    _props(fake)["Owner"]["relation"] = held
    for one in more:
        fake.trash(one)
    row = next(row for row in daemon.writes() if row["id"] == write)
    after = json.loads(row["after_json"])
    after["in_trash"]["eown"] += more
    daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                        (json.dumps(after), write))
    daemon.conn.commit()
    _takes(fake, monkeypatch, write_protocol.GET_COST_S, write_protocol.PATCH_COST_S)

    _reverted_there_and_back(daemon, fake, write, [*ids, *more], [*before, *more])


@SIZE
def test_a_live_page_taken_out_right_after_the_revert_is_not_as_asked(
    daemon: Daemon, fake: FakeNotion, ids: list[str]  # noqa: F811
) -> None:
    """Notion was asked in the call about another page, and not about this one."""
    write, _back = _to_revert(daemon, fake, ids, "revert")
    ran = _once_written(fake, lambda: _props(fake)["Owner"]["relation"].remove({"id": ids[0]}))

    done = daemon.revert(write)

    assert ran and done["ok"] is True and done["not_as_asked"] == ["Owner"], done
    assert (_asked_of(daemon, ids[0]), _asked_of(daemon, ids[1])) == (1, 1)


@pytest.mark.parametrize("turned", [False, True], ids=["first", "last"])
def test_each_of_two_pages_goes_by_what_notion_says_of_it(
    daemon: Daemon, fake: FakeNotion, turned: bool  # noqa: F811
) -> None:
    ids = OURS[:4]
    _start(daemon, fake, ids, ids[:3])
    fake.trash(ids[2])
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, db.utc_now())
    answer = _update(daemon, Owner=ids)
    assert all(i in answer["warning"] for i in ids[1:3]), answer
    stays, other = (ids[2], ids[1]) if turned else (ids[1], ids[2])

    fake.fail(f"^/v1/pages/{other}$", 404, times=1, method="GET", code="object_not_found")
    daemon.mark = len(fake.requests)
    refused = daemon.revert(answer["write_id"])
    assert refused.get("code") == "invalid_value" and daemon.sent() == [], refused
    assert other in refused["error"] and stays not in refused["error"]

    _taken_out(fake, other)
    done = daemon.revert(answer["write_id"])
    assert done["ok"] is True and set(_held(fake)) == {ids[0], stays}, done
    assert stays in done["warning"] and other in done["warning"]


def test_a_page_told_live_for_one_relation_and_taken_out_of_another_is_not_as_asked(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """The page was restored since the write, so Notion told it live for Owner. Also shows it,
    and a person takes it out of there right after the PATCH: it is not taken for one in the
    trash, which a relation lacks as asked."""
    ids = OURS[:4]
    _start(daemon, fake, ids, ids[:3])
    _props(fake)["Also"] = {"id": "eals", "type": "relation", "relation": [{"id": ids[2]}],
                            "has_more": False}
    _again(daemon, fake, Also={"id": "eals", "name": "Also", "type": "relation", "relation": {
        "data_source_id": DS_PEOPLE, "type": "single_property", "single_property": {}}})
    answer = _update(daemon, Owner=[*ids[:2], ids[3]], Also=[])
    assert answer["ok"] is True, answer
    (row,) = [w for w in daemon.writes() if w["id"] == answer["write_id"]]
    before, after = json.loads(row["before_json"]), json.loads(row["after_json"])
    # As the row is where Owner held the page in the trash and did not show it.
    after["in_trash"] = {"eown": [ids[2]]}
    before.get("properties", before)["eown"]["relation"] = [{"id": one} for one in ids[:2]]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ?, before_json = ? WHERE id = ?",
                            (json.dumps(after), json.dumps(before), row["id"]))
    ran = _once_written(fake, lambda: _props(fake)["Also"]["relation"].clear())

    done = daemon.revert(row["id"])

    assert ran and done["ok"] is True and done["not_as_asked"] == ["Also"], done


@pytest.mark.parametrize("turned", [False, True], ids=["first", "last"])
def test_a_page_not_found_stops_the_revert_beside_one_taken_out(
    daemon: Daemon, fake: FakeNotion, turned: bool  # noqa: F811
) -> None:
    ids = OURS[:4]
    _start(daemon, fake, ids, ids[:3])
    fake.trash(ids[2])
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, db.utc_now())
    answer = _update(daemon, Owner=ids)
    out, unfound = (ids[2], ids[1]) if turned else (ids[1], ids[2])
    _taken_out(fake, out)
    fake.fail(f"^/v1/pages/{unfound}$", 404, times=1, method="GET", code="object_not_found")
    daemon.mark = len(fake.requests)

    refused = daemon.revert(answer["write_id"])

    assert refused.get("code") == "invalid_value" and daemon.sent() == [], refused
    assert unfound in refused["error"] and out not in refused["error"]


def test_a_page_taken_out_does_not_count_to_the_most_a_relation_takes(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    ids = [page_id(200 + i) for i in range(RELATION_MAX + 1)]
    _start(daemon, fake, ids, [ids[0], *ids[2:]])
    answer = _update(daemon, Owner=ids[:2])
    assert daemon.revert(answer["write_id"]).get("code") == "invalid_value"
    _taken_out(fake, ids[1])

    done = daemon.revert(answer["write_id"])

    assert done["ok"] is True and set(_held(fake)) == {ids[0], *ids[2:]}, done


def test_exactly_the_most_a_relation_takes_goes_back_with_the_page_in_the_trash(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    ids = [page_id(200 + i) for i in range(RELATION_MAX)]
    _start(daemon, fake, ids, [ids[0], *ids[2:]])
    answer = _update(daemon, Owner=[i.replace("-", "") for i in ids[:2]])

    done = daemon.revert(answer["write_id"])

    assert done["ok"] is True and set(_held(fake)) == set(ids), done
    assert len(_held(fake)) == RELATION_MAX


def test_a_page_the_list_before_names_is_not_asked_for(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """It went to the trash as the write landed."""
    ids = OURS[:3]
    _start(daemon, fake, ids, ids)
    fake.restore(ids[1])
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, db.utc_now())
    ran = _once_written(fake, lambda: fake.trash(ids[1]))
    answer = _update(daemon, Owner=ids[:2])
    assert ran and ids[1] in answer["warning"], answer
    daemon.mark = len(fake.requests)

    dry = daemon.revert(answer["write_id"], dry_run=True)

    assert dry["ok"] is True and _sent_ids(dry) == ids, dry
    assert _asked_of(daemon, ids[1]) == 0


@LOST
def test_two_relations_keep_each_its_pages_in_the_trash(
    daemon: Daemon, fake: FakeNotion, lost: bool  # noqa: F811
) -> None:
    ids = OURS[:6]
    a, x, y, b, z, c = ids
    _start(daemon, fake, ids, [a, x])
    fake.trash(y)
    fake.trash(z)
    _props(fake)["Also"] = {"id": "eals", "type": "relation", "relation": [{"id": z}],
                            "has_more": False}
    _again(daemon, fake, Also={"id": "eals", "name": "Also", "type": "relation", "relation": {
        "data_source_id": DS_PEOPLE, "type": "single_property", "single_property": {}}})
    _loses(fake, lost)
    answer = _update(daemon, Owner=[a, x, y, b], Also=[z, c])

    for owner, also in (({a, x, y}, {z}), ({a, b, x, y}, {c, z}), ({a, x, y}, {z})):
        fake.clear_failures()
        _loses(fake, lost)
        answer = daemon.revert(answer["write_id"])
        assert answer["ok"] is True, answer
        assert set(_held(fake)) == owner
        assert {r["id"] for r in _props(fake)["Also"]["relation"]} == also
        assert all(i in answer["warning"] for i in (x, y, z))


# -- the page looked at once more, after the pages in the trash were asked for --


def _while_asked(fake: FakeNotion, one: str, then: Callable[[], object]) -> list[bool]:
    """`then` while Notion is asked for the page `one`, before it answers; what is filled once
    it ran."""
    ran: list[bool] = []

    def hook() -> None:
        if not ran and fake.requests[-1][1] == f"/v1/pages/{one}":
            ran.append(True)
            then()

    fake.slow("GET", hook)
    return ran


def _adds_a_page(fake: FakeNotion, _ids: list[str]) -> None:
    _props(fake)["Owner"]["relation"].append({"id": THEIRS})


def _edits_another_field(fake: FakeNotion, _ids: list[str]) -> None:
    _props(fake)["Amount"]["number"] = 77


def _restores_the_page_asked_for(fake: FakeNotion, ids: list[str]) -> None:
    fake.restore(ids[1])


DRY = pytest.mark.parametrize("dry", [True, False], ids=["dry", "sent"])


def _refused_unsent(d: Daemon, write: int, answer: dict, code: str) -> None:
    """Refused with `code`, nothing sent, and `write` reverted by none."""
    assert answer["ok"] is False and answer["code"] == code, answer
    assert d.sent() == []
    rows = {row["id"]: row for row in d.writes()}
    last = rows[max(rows)]
    assert (last["op"], last["state"], last["reason"]) == ("revert", "refused", code)
    assert rows[write]["reverted_by"] is None


@SIZE
@DEPTH
@DRY
@pytest.mark.parametrize(("edit", "field"), [
    (_restores_the_page_asked_for, "Owner"), (_adds_a_page, "Owner"),
    (_edits_another_field, "Amount"),
])
def test_an_edit_made_while_the_pages_are_asked_for_stops_the_revert(
    daemon: Daemon, fake: FakeNotion, ids: list[str], depth: str, dry: bool,  # noqa: F811
    edit: Callable[[FakeNotion, list[str]], None], field: str
) -> None:
    write, back = _to_revert(daemon, fake, ids, depth)
    was = copy.deepcopy(_props(fake))
    ran = _while_asked(fake, ids[1], lambda: edit(fake, ids))

    refused = daemon.revert(write, dry_run=dry)

    assert ran and field in refused["error"], refused
    _refused_unsent(daemon, write, refused, "version_conflict")
    # The link is there, and so is what the person did.
    fake.restore(ids[1])
    assert ids[1] in _held(fake)
    assert (THEIRS in _held(fake)) is (edit is _adds_a_page)
    assert _props(fake)["Amount"]["number"] == (77 if edit is _edits_another_field else 1)
    # Undone, the edit does not stop the revert called again.
    _props(fake).update(was)
    fake.trash(ids[1])
    done = daemon.revert(write)
    assert done["ok"] is True and set(_held(fake)) == set(back), done


@DRY
@DEPTH
@pytest.mark.parametrize(("profile", "code"), [
    ("editor", "forbidden"), ("wide", "version_conflict")])
def test_a_page_moved_while_the_pages_are_asked_for_is_not_written(
    daemon: Daemon, fake: FakeNotion, depth: str, dry: bool, profile: str,  # noqa: F811
    code: str
) -> None:
    """Moved to a database the profile holds no right to, it is refused for that."""
    ids = OURS[:3]
    write, _back = _to_revert(daemon, fake, ids, depth)
    ran = _while_asked(fake, ids[1], lambda: fake.set_parent(
        P1, {"type": "data_source_id", "data_source_id": DS_OTHER}))

    refused = daemon.revert(write, profile=profile, dry_run=dry)

    assert ran
    _refused_unsent(daemon, write, refused, code)


@DRY
@DEPTH
def test_a_page_put_in_the_trash_while_the_pages_are_asked_for_is_not_written(
    daemon: Daemon, fake: FakeNotion, depth: str, dry: bool  # noqa: F811
) -> None:
    ids = OURS[:3]
    write, back = _to_revert(daemon, fake, ids, depth)
    ran = _while_asked(fake, ids[1], lambda: fake.trash(P1))

    refused = daemon.revert(write, dry_run=dry)

    assert ran and f"page {P1} is in the trash" in refused["error"], refused
    _refused_unsent(daemon, write, refused, "invalid_value")
    fake.restore(P1)
    done = daemon.revert(write)
    assert done["ok"] is True and set(_held(fake)) == set(back), done


@DRY
@pytest.mark.parametrize("by", ["revert", "update_page"])
def test_a_page_in_the_trash_that_trove_holds_as_live_is_not_written(
    daemon: Daemon, fake: FakeNotion, by: str, dry: bool  # noqa: F811
) -> None:
    """No page of a relation is asked for: the first look at the page tells."""
    done = _update(daemon, Amount=5)
    assert done["ok"] is True, done
    fake.trash(P1)
    daemon.mark = len(fake.requests)

    refused = daemon.revert(done["write_id"], dry_run=dry) if by == "revert" else daemon.call(
        profile="editor", page_id=P1, expected_version=done["version"],
        properties={"Amount": 7}, dry_run=dry)

    assert refused.get("code") == "invalid_value", refused
    assert f"page {P1} is in the trash: restore it first" in refused["error"]
    assert daemon.sent() == [] and daemon.writes()[-1]["state"] == "refused"
    fake.restore(P1)
    back = daemon.revert(done["write_id"])
    assert back["ok"] is True and _props(fake)["Amount"]["number"] == 1, back


@DRY
def test_a_page_not_read_again_after_the_pages_in_the_trash_is_not_written(
    daemon: Daemon, fake: FakeNotion, dry: bool  # noqa: F811
) -> None:
    ids = OURS[:3]
    write, _back = _to_revert(daemon, fake, ids, "revert")
    ran = _while_asked(fake, ids[1], lambda: fake.fail(PAGE, 500, times=99, method="GET"))

    failed = daemon.revert(write, dry_run=dry)

    assert ran and failed.get("code") == "notion_error" and daemon.sent() == [], failed


def test_the_page_and_its_long_lists_are_read_again_after_the_last_page_asked_for(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    # Else the sync has T11 as linked to P1 yet, and the revert asks about it too.
    fake.page(T11)["properties"]["Back"]["relation"] = []
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, PEOPLE, db.utc_now())
    write, _back = _to_revert(daemon, fake, OURS, "revert")
    page = f"/v1/pages/{P1}"

    assert daemon.revert(write)["ok"] is True

    paths = [path.split("?")[0] for _method, path in daemon.since_mark()]
    whole = [page, f"{page}/properties/eown"]
    # Before the PATCH, and the PATCH.
    assert paths[:6] == [*whole, f"/v1/pages/{OURS[1]}", *whole, page]
    assert daemon.since_mark()[5][0] == "PATCH"


def test_a_revert_with_no_page_in_the_trash_reads_the_page_once_before_it_writes(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    answer = _update(daemon, Amount=5)
    daemon.mark = len(fake.requests)

    assert daemon.revert(answer["write_id"])["ok"] is True

    page = f"/v1/pages/{P1}"
    assert daemon.since_mark() == [("GET", page), ("PATCH", page), ("GET", page)]


def test_a_file_put_in_place_of_its_namesake_while_the_pages_are_asked_for_stays(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """No version tells one from the other, and Notion takes back a file it hosts by the link
    of its last read alone."""
    ids, theirs = OURS[:3], _by_hand("a.pdf", 77)
    _props(fake)["Files"]["files"] = [_by_hand("a.pdf", 1)]
    fake.last_links_only = True
    _start(daemon, fake, ids, ids[:2])
    answer = _update(daemon, Owner=ids, Files=[
        {"name": "a.pdf", "url": None}, {"name": "b", "url": "https://files.example.test/b"}])
    assert answer["ok"] is True, answer
    ran = _while_asked(fake, ids[1],
                       lambda: _props(fake)["Files"]["files"].__setitem__(0, theirs))

    done = daemon.revert(answer["write_id"])

    assert ran and done["ok"] is True, done
    assert [link_hash(one) for one in _props(fake)["Files"]["files"]] == [link_hash(theirs)]


def test_a_page_two_relations_hold_is_asked_for_once(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    ids = OURS[:3]
    _start(daemon, fake, ids, ids[:2])
    _props(fake)["Also"] = {"id": "eals", "type": "relation", "relation": [{"id": ids[1]}],
                            "has_more": False}
    _again(daemon, fake, Also={"id": "eals", "name": "Also", "type": "relation", "relation": {
        "data_source_id": DS_PEOPLE, "type": "single_property", "single_property": {}}})
    daemon.mark = len(fake.requests)

    answer = _update(daemon, Owner=ids, Also=ids[1:])

    assert answer["warning"].count(ids[1]) == 2, answer
    assert _asked_of(daemon, ids[1]) == 1
    daemon.mark = len(fake.requests)
    assert daemon.revert(answer["write_id"], dry_run=True)["ok"] is True
    assert _asked_of(daemon, ids[1]) == 1
    _taken_out(fake, ids[1])
    also = _props(fake)["Also"]
    also["relation"] = [x for x in also["relation"] if x["id"] != ids[1]]
    done = daemon.revert(answer["write_id"])
    # Out of the trash, it is told of both.
    assert done["ok"] is True and done["warning"].count(ids[1]) == 2, done
    assert "Owner: " in done["warning"] and "Also: " in done["warning"]


# -- a write whose answer was lost, and whose page does not tell whether it landed --


@pytest.mark.parametrize("applied", [True, False])
@pytest.mark.parametrize("status", [404, 429, 500])
def test_a_write_lost_twice_is_not_known_where_the_page_it_lacks_is_not_told_of(
    daemon: Daemon, fake: FakeNotion, status: int, applied: bool  # noqa: F811
) -> None:
    ids = OURS[:2]
    _start(daemon, fake, ids, ids[:1])
    fake.fail(PAGE, 502, times=2, method="PATCH", applied=applied)
    fake.fail(f"^/v1/pages/{ids[1]}$", status, times=99, method="GET", retry_after="30")

    answer = _update(daemon, Owner=ids)

    assert answer.get("code") == "outcome_unknown" and ids[1] in answer["error"], answer
    assert "did not land" not in answer["error"] and "someone" not in answer["error"]


@pytest.mark.parametrize("untold", [1, 2])
def test_one_page_not_told_of_beside_one_in_the_trash_leaves_a_lost_write_not_known(
    daemon: Daemon, fake: FakeNotion, untold: int  # noqa: F811
) -> None:
    ids = OURS[:4]
    _start(daemon, fake, ids, ids[:1])
    fake.trash(ids[2])
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, db.utc_now())
    fake.fail(PAGE, 502, times=1, method="PATCH", applied=True)
    fake.fail(f"^/v1/pages/{ids[untold]}$", 500, times=99, method="GET")

    answer = _update(daemon, Owner=ids)

    assert answer.get("code") == "outcome_unknown", answer
    assert ids[untold] in answer["error"] and ids[3 - untold] not in answer["error"], answer
    assert "is not known" in answer["error"] and len(daemon.sent()) == 1


def test_a_write_lost_twice_is_not_known_though_a_page_after_the_one_not_told_of_is_there(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """The second page, out of the trash, says that the write did not land: the first is asked
    for before it, and not told of."""
    ids = OURS[:3]
    _start(daemon, fake, ids, ids[:1])
    fake.fail(PAGE, 502, times=2, method="PATCH", applied=False)
    fake.fail(f"^/v1/pages/{ids[1]}$", 500, times=99, method="GET")

    answer = _update(daemon, Owner=ids)

    assert answer.get("code") == "outcome_unknown" and ids[1] in answer["error"], answer
    assert "did not land" not in answer["error"], answer


def test_a_write_refused_429_and_then_lost_is_sent_once_more(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """Only a lost answer makes the next look the last."""
    ids = OURS[:2]
    _start(daemon, fake, ids, ids[:1])
    fake.fail(PAGE, 429, times=1, method="PATCH", retry_after="0")
    fake.fail(PAGE, 502, times=1, method="PATCH", applied=True)

    answer = _update(daemon, Owner=ids)

    assert answer["ok"] is True and ids[1] in answer["warning"], answer
    assert _held(fake) == ids
