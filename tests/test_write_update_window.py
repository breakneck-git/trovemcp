"""A page edited past the daemon while a change of its properties waits to be sent again.

The PATCH carries no condition (Notion has none), so each time it is sent again the
daemon looks first at the page's version and place, the lists of 25 or more and the
icon the call writes: after a 429, which the client waits out, and after a lost answer.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable

import pytest
from daemon import (
    DS_MAIN,
    DS_OTHER,
    DS_PEOPLE,
    MAIN,
    NOW,
    P1,
    P4,
    Daemon,
    main_page,
    page_id,
    person_page,
)
from fake_notion import PROPERTY_PAGE_SIZE, FakeNotion
from test_write_create import daemon  # noqa: F401
from test_write_files import HOSTED_IMAGE
from test_write_trash_window import (
    FAILURES,
    assert_unknown,
    break_reads,
    fail_the_patch,
    rename,
    sent,
)

from trove.sync import passes


def update(d: Daemon, pid: str = P1, **properties: object) -> dict:
    return d.call(profile="editor", page_id=pid, expected_version=d.version(pid),
                  properties=properties or {"Name": "Ours"})


MANY = [page_id(100 + i) for i in range(30)]


def hold(fake: FakeNotion, ids: list[str]) -> None:
    """The whole Owner of P4, past the 25 its page shows."""
    fake.put_property_items(P4, "eown", [
        {"object": "property_item", "type": "relation", "relation": {"id": i}} for i in ids])


def held_owner(fake: FakeNotion) -> list[str]:
    """The whole Owner of P4 that `hold` left."""
    return [item["relation"]["id"] for item in fake._items[(P4, "eown")]]


def cut_owner(d: Daemon, fake: FakeNotion) -> None:
    fake.put_page(DS_MAIN, main_page(4, link=MANY[:25], capped=True))
    hold(fake, MANY)
    passes.full_pass(d.conn, d.client, d.settings, MAIN, NOW)


def name(fake: FakeNotion) -> str:
    return fake.page(P1)["properties"]["Name"]["title"][0]["text"]["content"]


def assert_stopped(d: Daemon, fake: FakeNotion, answer: dict, code: str) -> None:
    """Not written, said with `code`, and the row says that a request had gone."""
    assert answer.get("code") == code, answer
    assert len(fake.patches()) == 1
    last = d.writes()[-1]
    assert (last["state"], last["reason"]) == ("failed", code)


def assert_edited(d: Daemon, fake: FakeNotion, answer: dict, how: str) -> None:
    """What was to be written was edited before the write went again: after a 429,
    which says that it had not landed, a conflict; after a lost answer it may have
    landed before the edit. Sent once either way."""
    if how == "429":
        assert_stopped(d, fake, answer, "version_conflict")
        return
    assert_unknown(d, answer)
    assert "read the page" in answer["error"] and "did not land" not in answer["error"]
    assert len(fake.patches()) == 1


@pytest.mark.parametrize("how", FAILURES)
def test_a_field_edited_before_the_update_is_sent_again_is_kept(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    fail_the_patch(fake, P1, how, lambda: rename(fake, P1))

    answer = update(daemon)

    assert_edited(daemon, fake, answer, how)
    assert name(fake) == "Edited"


def test_the_conflict_is_said_as_at_the_first_look(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    fail_the_patch(fake, P1, "429", lambda: rename(fake, P1))
    at_the_repeat = update(daemon)
    at_the_first_look = update(daemon)

    assert at_the_first_look["code"] == "version_conflict", at_the_first_look
    assert at_the_repeat["error"] == at_the_first_look["error"]
    assert "Name" in at_the_repeat["error"]


@pytest.mark.parametrize("how", FAILURES)
def test_a_member_moved_past_the_cut_before_the_update_is_sent_again(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    """A relation of 25 or more comes cut, and the page's version does not tell:
    the repeat reads it whole, as the first look did."""
    theirs = [*MANY[:29], page_id(200)]
    cut_owner(daemon, fake)
    fail_the_patch(fake, P4, how, lambda: hold(fake, theirs))

    answer = update(daemon, P4, Owner=[*MANY, page_id(201)])

    assert_edited(daemon, fake, answer, how)
    assert how != "429" or "Owner" in answer["error"]
    assert held_owner(fake) == theirs


def test_a_cut_list_that_landed_though_its_answer_was_lost_is_not_an_edit(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    """The cut page does not show whether the write landed: the whole list does,
    and one that is as asked is the write's own."""
    ours = [*MANY, page_id(201)]
    cut_owner(daemon, fake)
    fail_the_patch(fake, P4, "502", lambda: hold(fake, ours))

    answer = update(daemon, P4, Owner=ours)

    assert answer["ok"], answer


def crowd(d: Daemon, fake: FakeNotion, ids: list[str] = MANY) -> None:
    """P4 with an Owner of 30, or of `ids`, which its page shows cut to 25. The pages a
    write is to add are there, out of the trash."""
    fake.cut_long_lists()
    fake.put_page(DS_MAIN, main_page(4, link=ids))
    passes.full_pass(d.conn, d.client, d.settings, MAIN, NOW)
    for one in OURS:
        fake.put_page(DS_PEOPLE, {**person_page(0, []), "id": one})


def owner(fake: FakeNotion) -> list[str]:
    return [x["id"] for x in fake.page(P4)["properties"]["Owner"]["relation"]]


def set_owner(fake: FakeNotion, ids: list[str]) -> None:
    fake.page(P4)["properties"]["Owner"]["relation"] = [{"id": i} for i in ids]


def lose(fake: FakeNotion, *, landed: bool, then: Callable[[], object] | None = None) -> None:
    """The answer to the next PATCH of P4 is lost, the write in Notion or not."""
    fake.fail(f"^/v1/pages/{P4}$", status=502, times=1, method="PATCH", applied=landed,
              then=then)


OURS = [*MANY, page_id(201)]


@pytest.mark.parametrize("more", [{}, {"Amount": 7}], ids=["alone", "with a number"])
@pytest.mark.parametrize("held", [3, 30])
def test_a_long_list_that_landed_though_its_answer_was_lost_is_done(
        daemon: Daemon, fake: FakeNotion, held: int, more: dict) -> None:  # noqa: F811
    crowd(daemon, fake, MANY[:held])
    lose(fake, landed=True)

    answer = update(daemon, P4, Owner=OURS, **more)

    assert answer["ok"], answer
    assert len(fake.patches()) == 1
    assert daemon.writes()[-1]["state"] == "done"


def test_a_long_list_that_landed_is_done_though_notion_then_answers_429(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    """It is not sent again, so nothing is left for the 429 to refuse."""
    crowd(daemon, fake)
    lose(fake, landed=True)
    fake.fail(f"^/v1/pages/{P4}$", times=99, method="PATCH",
              **FAILURES["429"])  # type: ignore[arg-type]

    answer = update(daemon, P4, Owner=OURS)

    assert answer["ok"], answer
    assert owner(fake) == OURS


def test_a_long_list_that_landed_at_the_second_send_is_done(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    crowd(daemon, fake)
    lose(fake, landed=False)
    lose(fake, landed=True)

    answer = update(daemon, P4, Owner=OURS)

    assert answer["ok"], answer
    assert len(fake.patches()) == 2


def test_a_long_list_whose_answer_was_lost_twice_did_not_land(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    crowd(daemon, fake)
    lose(fake, landed=False)
    lose(fake, landed=False)

    answer = update(daemon, P4, Owner=OURS)

    assert answer.get("code") == "notion_error", answer
    assert "did not land" in answer["error"]
    assert owner(fake) == MANY


def test_a_long_list_edited_while_the_second_answer_was_lost(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    """Not ours and not as it was: the page is not said to be as it was."""
    theirs = [*MANY[:29], page_id(200)]
    crowd(daemon, fake)
    lose(fake, landed=False)
    lose(fake, landed=False, then=lambda: set_owner(fake, theirs))

    answer = update(daemon, P4, Owner=OURS)

    assert_unknown(daemon, answer)
    assert "did not land" not in answer["error"], answer
    assert owner(fake) == theirs
    assert len(fake.patches()) == 2


def test_a_long_list_edited_between_the_two_reads_after_a_lost_answer(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    """As it was when looked at for the write, and at the version asked; another by
    the look before the repeat."""
    theirs = [*MANY[:29], page_id(200)]
    crowd(daemon, fake)
    lose(fake, landed=False)
    mark = len(fake.requests)
    # Owner read whole once to tell whether the write landed, then for the version;
    # the edit is in the read of the look before the repeat, the third.
    whole = -(-len(MANY) // PROPERTY_PAGE_SIZE)

    def edited() -> None:
        sent_at = [i for i, r in enumerate(fake.requests) if i >= mark and r[0] == "PATCH"]
        reads = [r for r in fake.requests[sent_at[0]:] if "/properties/" in r[1]] \
            if sent_at else []
        if len(reads) == 2 * whole + 1:  # the request is counted as it is asked
            set_owner(fake, theirs)

    fake.slow("GET", edited)

    answer = update(daemon, P4, Owner=OURS)

    assert_unknown(daemon, answer)
    assert owner(fake) == theirs
    assert len(fake.patches()) == 1


def test_a_long_list_edited_after_a_lost_answer_is_seen_by_the_version(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    """As it was when looked at for the write, another by the version read next: the
    version covers the whole list, so the page has changed since, as for any field."""
    theirs = [*MANY[:29], page_id(200)]
    crowd(daemon, fake)
    lose(fake, landed=False)
    mark = len(fake.requests)
    whole = -(-len(MANY) // PROPERTY_PAGE_SIZE)

    def edited() -> None:
        sent_at = [i for i, r in enumerate(fake.requests) if i >= mark and r[0] == "PATCH"]
        reads = [r for r in fake.requests[sent_at[0]:] if "/properties/" in r[1]] \
            if sent_at else []
        if len(reads) == whole + 1:  # the request is counted as it is asked
            set_owner(fake, theirs)

    fake.slow("GET", edited)

    answer = update(daemon, P4, Owner=OURS)

    assert answer.get("code") == "version_conflict", answer
    assert "the page changed after it was read: Owner" in answer["error"], answer
    assert owner(fake) == theirs
    assert len(fake.patches()) == 1


def test_a_long_list_cut_to_its_first_25_is_not_taken_for_landed(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    """The page shows the first 25 of 30 as it would show the 25 asked."""
    crowd(daemon, fake)
    lose(fake, landed=False)

    answer = update(daemon, P4, Owner=MANY[:25])

    assert answer["ok"], answer
    assert owner(fake) == MANY[:25]


def test_a_list_made_long_that_cannot_be_read_after_a_lost_answer_is_unknown(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    crowd(daemon, fake, MANY[:3])
    lose(fake, landed=True, then=lambda: fake.fail(
        f"^/v1/pages/{P4}/properties/", status=500, times=99, method="GET"))

    answer = update(daemon, P4, Owner=OURS)
    fake.clear_failures()

    assert_unknown(daemon, answer)


@pytest.mark.parametrize("how", FAILURES)
def test_a_list_grown_past_what_is_read_before_the_update_is_sent_again(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    """Longer than the sync's limit is an edit, not a list that could not be read."""
    long = daemon.settings.sync.relation_page_limit * PROPERTY_PAGE_SIZE + 1
    crowd(daemon, fake)
    fail_the_patch(fake, P4, how, lambda: set_owner(
        fake, [*MANY, *(page_id(1000 + i) for i in range(long - len(MANY)))]))

    answer = update(daemon, P4, Owner=OURS)

    assert_edited(daemon, fake, answer, how)
    assert how != "429" or "Owner" in answer["error"]
    assert len(owner(fake)) == long


@pytest.mark.parametrize("landed", [True, False], ids=["landed", "not landed"])
@pytest.mark.parametrize(("held", "sent_ids"), [
    (MANY[:3], MANY[:25]), (MANY[:25], OURS)], ids=["as sent", "as before"])
def test_a_list_grown_past_what_is_read_is_not_told_by_the_25_its_page_shows(
        daemon: Daemon, fake: FakeNotion, held: list[str], sent_ids: list[str],  # noqa: F811
        landed: bool) -> None:
    """The first 25 are those sent, or those it held: the rest was not read."""
    long = daemon.settings.sync.relation_page_limit * PROPERTY_PAGE_SIZE + 1
    crowd(daemon, fake, held)
    lose(fake, landed=landed)

    def grow() -> None:
        if fake.patches():
            set_owner(fake, [*MANY[:25], *(page_id(1000 + i) for i in range(long - 25))])

    fake.slow("GET", grow)

    answer = update(daemon, P4, Owner=sent_ids)

    assert_unknown(daemon, answer)
    assert len(owner(fake)) == long
    assert len(fake.patches()) == 1


def people(fake: FakeNotion) -> list[str]:
    return [x["id"] for x in fake.page(P4)["properties"]["Who"]["people"]]


def set_people(fake: FakeNotion, ids: list[str]) -> None:
    fake.page(P4)["properties"]["Who"]["people"] = [{"object": "user", "id": i} for i in ids]


def test_a_long_list_of_people_edited_after_a_lost_answer_is_kept(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    """The version marks both lists as cut, which does not make them one."""
    theirs = [*MANY[:29], page_id(200)]
    crowd(daemon, fake, [])
    set_people(fake, MANY)
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, NOW)
    lose(fake, landed=False, then=lambda: set_people(fake, theirs))

    answer = update(daemon, P4, Who=OURS)

    assert_unknown(daemon, answer)
    assert people(fake) == theirs
    assert len(fake.patches()) == 1


@pytest.mark.parametrize("count", [3, 31])
@pytest.mark.parametrize("prop", ["Owner", "Who"])
def test_a_list_that_landed_is_told_in_any_order_and_spelling_of_its_ids(
        daemon: Daemon, fake: FakeNotion, prop: str, count: int) -> None:  # noqa: F811
    """Sent last first and every other id without dashes; Notion answers with them."""
    ids = OURS[:count]
    crowd(daemon, fake, [])
    lose(fake, landed=True)

    def as_notion_spells() -> None:
        if fake.patches():
            (set_owner if prop == "Owner" else set_people)(fake, ids)

    fake.slow("GET", as_notion_spells)

    answer = update(daemon, P4, **{prop: [
        i.replace("-", "") if n % 2 else i for n, i in enumerate(reversed(ids))]})

    assert answer["ok"], answer
    assert len(fake.patches()) == 1


def test_an_option_given_another_colour_meanwhile_is_as_it_was(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    """No edit of the page: the write that did not land is sent again."""
    option = fake.page(P1)["properties"]["Status"]["select"]
    fail_the_patch(fake, P1, "502", lambda: option.update(color="blue"))

    answer = update(daemon, Status="Beta")

    assert answer["ok"], answer
    assert fake.page(P1)["properties"]["Status"]["select"]["name"] == "Beta"
    assert len(fake.patches()) == 2


def test_the_words_it_held_formatted_meanwhile_are_not_as_they_were(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    def bold() -> None:
        fake.page(P1)["properties"]["Name"]["title"][0]["annotations"]["bold"] = True

    fail_the_patch(fake, P1, "502", bold)

    answer = update(daemon)

    assert_unknown(daemon, answer)
    assert fake.page(P1)["properties"]["Name"]["title"][0]["annotations"]["bold"] is True
    assert len(fake.patches()) == 1


# The code and the row of a list that could not be read before the repeat: after a
# 429 the write did not land, after a lost answer nobody can tell.
UNREAD = {"429": ("notion_error", "failed"), "502": ("outcome_unknown", "unknown")}


@pytest.mark.parametrize("read", [500, 429])
@pytest.mark.parametrize("how", FAILURES)
def test_a_list_that_cannot_be_read_again_is_not_an_edit(
        daemon: Daemon, fake: FakeNotion, how: str, read: int) -> None:  # noqa: F811
    ours = [*MANY, page_id(201)]
    crowd(daemon, fake)
    fake.fail(f"^/v1/pages/{P4}$", times=1, method="PATCH", applied=how == "502",
              then=lambda: fake.fail(f"^/v1/pages/{P4}/properties/", status=read, times=99,
                                     method="GET"),
              **FAILURES[how])  # type: ignore[arg-type]

    answer = update(daemon, P4, Owner=ours)
    fake.clear_failures()

    code, state = UNREAD[how]
    assert answer.get("code") == code, answer
    assert "Owner" in answer["error"] and "changed" not in answer["error"]
    assert len(fake.patches()) == 1
    last = daemon.writes()[-1]
    assert (last["state"], last["reason"]) == (state, code)


@pytest.mark.parametrize("read", [500, 429])
def test_a_list_that_cannot_be_read_at_the_first_look_is_not_an_edit(
        daemon: Daemon, fake: FakeNotion, read: int) -> None:  # noqa: F811
    crowd(daemon, fake)
    fake.fail(f"^/v1/pages/{P4}/properties/", status=read, times=99, method="GET")

    answer = update(daemon, P4, Owner=[*MANY, page_id(201)])
    fake.clear_failures()

    assert answer.get("code") == "notion_error", answer
    assert "Owner" in answer["error"] and "changed" not in answer["error"]
    assert fake.patches() == []
    last = daemon.writes()[-1]
    assert (last["state"], last["reason"]) == ("failed", "notion_error")


def test_a_list_that_cannot_be_read_after_a_lost_answer_and_a_429_is_unknown(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    """The 429 is to the second send: the first may have landed after the look at it."""
    crowd(daemon, fake)
    lose(fake, landed=False)
    fail_the_patch(fake, P4, "429", lambda: fake.fail(
        f"^/v1/pages/{P4}/properties/", status=500, times=99, method="GET"))

    answer = update(daemon, P4, Owner=[*MANY, page_id(201)])
    fake.clear_failures()

    assert answer.get("code") == "outcome_unknown", answer
    assert len(fake.patches()) == 2
    assert daemon.writes()[-1]["state"] == "unknown"


@pytest.mark.parametrize("how", FAILURES)
def test_a_stop_while_the_list_is_read_again(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    """`sync_down` after a 429; unknown after a lost answer, as any look is."""
    crowd(daemon, fake)
    stop = threading.Event()
    daemon.client._stop = stop
    fail_the_patch(fake, P4, how, lambda: fake.fail(
        f"^/v1/pages/{P4}/properties/", status=500, times=1, method="GET", then=stop.set))

    answer = update(daemon, P4, Owner=[*MANY, page_id(201)])
    stop.clear()

    if how == "429":
        assert_stopped(daemon, fake, answer, "sync_down")
    else:
        assert_unknown(daemon, answer)


@pytest.mark.parametrize("why", ["fails", "stops"])
def test_a_page_that_cannot_be_read_after_a_lost_answer_is_unknown(
        daemon: Daemon, fake: FakeNotion, why: str) -> None:  # noqa: F811
    """The icon the call writes is read with it."""
    stops: list[threading.Event] = []
    fail_the_patch(fake, P1, "502", lambda: stops.append(
        break_reads(daemon, fake, f"^/v1/pages/{P1}$", why)))

    answer = write_icon(daemon)
    stops[0].clear()
    fake.clear_failures()

    assert_unknown(daemon, answer)


def test_a_stop_while_the_second_send_of_an_update_waits_is_unknown(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    stop = threading.Event()
    daemon.client._stop = stop
    fail_the_patch(fake, P1, "502")
    fail_the_patch(fake, P1, "429", stop.set)

    answer = update(daemon)
    stop.clear()

    assert_unknown(daemon, answer)


def test_a_stop_while_the_list_is_read_at_the_first_look_is_sync_down(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    crowd(daemon, fake)
    stop = threading.Event()
    daemon.client._stop = stop
    fake.fail(f"^/v1/pages/{P4}/properties/", status=500, times=1, method="GET", then=stop.set)

    answer = update(daemon, P4, Owner=[*MANY, page_id(201)])
    stop.clear()

    assert answer.get("code") == "sync_down", answer
    assert fake.patches() == []


def put_icon(fake: FakeNotion, icon: dict) -> None:
    fake.page(P1)["icon"] = icon


def write_icon(d: Daemon, op: str = "update_page") -> dict:
    return d.call(op=op, profile="editor", page_id=P1, expected_version=d.version(P1),
                  icon="🌱")


@pytest.mark.parametrize("how", FAILURES)
def test_an_icon_notion_hosts_put_there_before_the_update_is_sent_again_is_kept(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    """No link puts such an icon back: refused as the first look refuses it."""
    fail_the_patch(fake, P1, how, lambda: put_icon(fake, HOSTED_IMAGE))

    at_the_repeat = write_icon(daemon)
    if how == "429":
        assert_stopped(daemon, fake, at_the_repeat, "invalid_value")
    else:  # it may have landed before the icon was put there
        assert_edited(daemon, fake, at_the_repeat, how)
    at_the_first_look = write_icon(daemon)

    assert how != "429" or at_the_repeat["error"] == at_the_first_look["error"]
    assert "update_page_destructive" in at_the_first_look["error"]
    assert fake.page(P1)["icon"] == HOSTED_IMAGE


def test_the_revert_of_an_update_over_an_icon_notion_hosts_is_refused(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    """A row of an update_page that holds such an icon from before it, however it
    came to: it is kept without its link, and there is none to put back."""
    put_icon(fake, HOSTED_IMAGE)
    done = write_icon(daemon, "update_page_destructive")
    assert done["ok"] is True, done
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET op = 'update_page' WHERE id = ?",
                            (done["write_id"],))
    daemon.mark = len(fake.requests)

    answer = daemon.revert(done["write_id"])

    assert answer["code"] == "invalid_value", answer
    assert "replaced an icon Notion hosts" in answer["error"], answer
    assert daemon.sent() == []
    assert fake.page(P1)["icon"]["emoji"] == "🌱"


def test_an_icon_put_there_meanwhile_does_not_stop_an_update_that_writes_none(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    fail_the_patch(fake, P1, "429", lambda: put_icon(fake, HOSTED_IMAGE))

    assert update(daemon)["ok"]

    assert fake.page(P1)["icon"] == HOSTED_IMAGE


def test_an_icon_put_there_before_a_429_is_what_was_there_before_the_lost_answer(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    """The look after the 429 found it: the second send, its answer lost, left it."""
    theirs = {"type": "emoji", "emoji": "🌵"}
    fail_the_patch(fake, P1, "429", lambda: put_icon(fake, theirs))
    fail_the_patch(fake, P1, "502")

    answer = write_icon(daemon)

    assert answer["ok"], answer
    assert fake.page(P1)["icon"] == {"type": "emoji", "emoji": "🌱"}
    assert len(fake.patches()) == 3
    before = json.loads(daemon.writes()[-1]["before_json"])
    assert before["icon"] == theirs


@pytest.mark.parametrize("how", FAILURES)
def test_an_icon_notion_hosts_put_there_before_a_revert_is_sent_again_is_kept(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    """Said as at the first look, though the revert clears the icon; after a lost answer
    the revert may have landed before the icon was put there."""
    ours = write_icon(daemon)
    fail_the_patch(fake, P1, how, lambda: put_icon(fake, HOSTED_IMAGE))

    at_the_repeat, at_the_first_look = (
        daemon.call(op="revert", profile="editor", write_id=ours["write_id"])
        for _ in range(2))

    assert at_the_first_look.get("code") == "version_conflict", at_the_first_look
    if how == "429":
        assert at_the_repeat["error"] == at_the_first_look["error"]
    else:
        assert at_the_repeat.get("code") == "outcome_unknown", at_the_repeat
    assert [w["state"] for w in daemon.writes()[1:]] == [
        "failed" if how == "429" else "unknown", "refused"]
    assert len(fake.patches()) == 2
    assert fake.page(P1)["icon"] == HOSTED_IMAGE


@pytest.mark.parametrize("meanwhile", [HOSTED_IMAGE, {"type": "emoji", "emoji": "🌵"}],
                         ids=["hosted", "emoji"])
def test_update_page_destructive_still_replaces_the_icon_at_the_second_send(
        daemon: Daemon, fake: FakeNotion, meanwhile: dict) -> None:  # noqa: F811
    put_icon(fake, HOSTED_IMAGE)
    fail_the_patch(fake, P1, "429", lambda: put_icon(fake, meanwhile))

    assert write_icon(daemon, "update_page_destructive")["ok"]

    assert fake.page(P1)["icon"] == {"type": "emoji", "emoji": "🌱"}


@pytest.mark.parametrize("elsewhere", [
    {"type": "data_source_id", "data_source_id": DS_OTHER},
    {"type": "workspace", "workspace": True},
], ids=["another collection", "outside databases"])
@pytest.mark.parametrize(("profile", "code", "says"), [
    ("editor", "forbidden", "has no write on"),
    ("wide", "version_conflict", "not where Trove holds it"),
], ids=["not held", "held"])
def test_a_page_moved_before_the_update_is_sent_again(
        daemon: Daemon, fake: FakeNotion, profile: str, code: str, says: str,  # noqa: F811
        elsewhere: dict) -> None:
    """Told as at the first look: whether the profile holds the new place first."""
    fail_the_patch(fake, P1, "429", lambda: fake.set_parent(P1, elsewhere))

    at_the_repeat = daemon.call(profile=profile, page_id=P1, expected_version=daemon.version(P1),
                                properties={"Name": "Ours"})
    assert_stopped(daemon, fake, at_the_repeat, code)
    at_the_first_look = daemon.call(profile=profile, page_id=P1,
                                    expected_version=daemon.version(P1),
                                    properties={"Name": "Ours"})

    assert says in at_the_repeat["error"]
    assert at_the_repeat["error"] == at_the_first_look["error"]


def test_a_stop_while_the_update_waits_is_sync_down(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    stop = threading.Event()
    daemon.client._stop = stop
    fail_the_patch(fake, P1, "429", stop.set)

    answer = update(daemon)
    stop.clear()

    assert_stopped(daemon, fake, answer, "sync_down")


def test_a_page_that_cannot_be_looked_at_again_is_notion_error(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    fail_the_patch(fake, P1, "429", lambda: fake.fail(
        f"^/v1/pages/{P1}$", status=500, times=99, method="GET"))

    answer = update(daemon)
    fake.clear_failures()

    assert_stopped(daemon, fake, answer, "notion_error")


@pytest.mark.parametrize("how", FAILURES)
def test_an_untouched_page_is_read_once_and_written_at_the_second_send(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    fail_the_patch(fake, P1, how)
    mark = len(fake.requests)

    assert update(daemon)["ok"]

    assert sent(fake, P1, mark) == ["GET", "PATCH", "GET", "PATCH", "GET"]
    assert name(fake) == "Ours"


def test_an_update_sent_once_looks_at_nothing_more(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    mark = len(fake.requests)

    assert update(daemon)["ok"]

    assert sent(fake, P1, mark) == ["GET", "PATCH", "GET"]


@pytest.mark.parametrize("how", FAILURES)
def test_a_field_edited_before_the_revert_of_an_update_is_sent_again_is_kept(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    ours = update(daemon)
    fail_the_patch(fake, P1, how, lambda: rename(fake, P1))

    answer = daemon.call(op="revert", profile="editor", write_id=ours["write_id"])

    if how == "429":
        assert answer.get("code") == "version_conflict", answer
    else:
        assert_unknown(daemon, answer)
    assert len(fake.patches()) == 2
    assert name(fake) == "Edited"
