"""The `revert` of a `delete_blocks` whose blocks took a sub-page (`child_page`) or
a database (`child_database`) to the trash brings them back: it needs the level that
restores them — `delete` for a page (`restore_page`), `admin` for a database
(`restore_database`) — by the types the row of the delete keeps (`own`), `admin` when
it keeps none. Profile `editor` holds `write` on `example_db`, `wide` `delete` too,
`full` every level. Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json

import pytest
from daemon import DS_OTHER, P1, Daemon
from fake_notion import FakeNotion
from test_body import block
from test_delete_blocks_own_content import (
    FULL,
    _delete,
    _folded,
    _own,
    _profiles,  # noqa: F401 - fixture
)
from test_read_body import _put


def _deleted(daemon: Daemon, fake: FakeNotion, *gone: dict) -> int:
    """A delete of `gone`, the last blocks of the body, done; its row."""
    _put(fake, P1, [block("paragraph", "p0"), *gone])
    answer = _delete(daemon, [b["id"] for b in gone], "full")
    assert answer["ok"] is True, answer
    daemon.mark = len(fake.requests)
    write_id: int = answer["write_id"]
    return write_id


def _without_own(daemon: Daemon, write_id: int) -> None:
    """The row as one journaled before `own` was kept."""
    _without(daemon, write_id, "own")


def _without(daemon: Daemon, write_id: int, key: str) -> None:
    """The row as one journaled before `key` was kept in its `after_json`."""
    (row,) = [r for r in daemon.writes() if r["id"] == write_id]
    progress = json.loads(row["after_json"])
    del progress[key]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(progress), write_id))


def _path(gone: dict) -> str:
    """Where Notion takes a block out of the trash: a page by its own endpoint alone."""
    return f"/v1/{'pages' if gone['type'] == 'child_page' else 'blocks'}/{gone['id']}"


def _restored(*blocks: dict) -> list[tuple[str, str]]:
    return [("PATCH", _path(b)) for b in blocks]


def _assert_refused(daemon: Daemon, answer: dict, *said: str) -> None:
    """`forbidden`, nothing but reads sent, its row refused."""
    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    for words in said:
        assert words in answer["error"], answer
    assert daemon.sent() == []
    row = daemon.writes()[-1]
    assert (row["op"], row["state"], row["reason"]) == ("revert", "refused", "forbidden")


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("inside", [False, True], ids=["itself", "held by a block"])
@pytest.mark.parametrize(("kind", "profile", "said"), [
    ("child_page", "editor", ("a page", "level delete", "restore_page")),
    ("child_database", "editor", ("a database", "level admin", "restore_database")),
    ("child_database", "wide", ("a database", "level admin", "restore_database")),
])
def test_a_profile_without_the_level_does_not_bring_it_out_of_the_trash(
    daemon: Daemon, fake: FakeNotion, kind: str, profile: str, said: tuple[str, ...],
    inside: bool, dry_run: bool
) -> None:
    write_id = _deleted(daemon, fake, _folded(_own(kind)) if inside else _own(kind))

    answer = daemon.revert(write_id, profile, dry_run=dry_run)

    _assert_refused(daemon, answer, *said)


@pytest.mark.parametrize(("kind", "profile"), [("child_page", "wide"), ("child_page", "full"),
                                               ("child_database", "full")])
def test_a_profile_with_the_level_brings_it_out_of_the_trash(
    daemon: Daemon, fake: FakeNotion, kind: str, profile: str
) -> None:
    own = _own(kind)
    write_id = _deleted(daemon, fake, own)

    answer = daemon.revert(write_id, profile)

    assert answer["ok"] is True, answer
    assert daemon.sent() == _restored(own)
    assert daemon.writes()[-1]["state"] == "done"


@pytest.mark.parametrize("inside", [False, True], ids=["of the page", "in a toggle"])
def test_a_page_among_other_blocks_comes_back_where_it_stood(
    daemon: Daemon, fake: FakeNotion, inside: bool
) -> None:
    gone = [block("paragraph", "p1"), _own("child_page"), block("paragraph", "p2")]
    kept = block("paragraph", "p0")
    _put(fake, P1, [block("toggle", "outer", children=[kept, *gone])] if inside
         else [kept, *gone])
    before = daemon.read_ok()
    write_id = _delete(daemon, [b["id"] for b in gone], "full")["write_id"]
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id, "wide")

    assert answer["ok"] is True and answer["restored"] == 3, answer
    assert answer["left"] == [] and "warning" not in answer, answer
    assert daemon.sent() == _restored(*gone)
    after = daemon.read_ok()
    assert (after["markdown"], after["body_version"]) \
        == (before["markdown"], before["body_version"])
    assert answer["body_version"] == before["body_version"]


def test_a_page_in_a_toggle_comes_back_with_the_toggle(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The block the delete named is no page: Notion brings back what it holds with it."""
    gone = _folded(_own("child_page"))
    write_id = _deleted(daemon, fake, gone)

    answer = daemon.revert(write_id, "wide")

    assert answer["ok"] is True and "warning" not in answer, answer
    assert daemon.sent() == _restored(gone)


@pytest.mark.parametrize(("landed", "times"), [(True, 1), (False, 2)])
def test_a_page_whose_answer_was_lost_is_sent_again_only_where_it_is_still_in_the_trash(
    daemon: Daemon, fake: FakeNotion, landed: bool, times: int
) -> None:
    own = _own("child_page")
    write_id = _deleted(daemon, fake, own)
    fake.fail(rf"^{_path(own)}$", 502, 1, method="PATCH", applied=landed)

    answer = daemon.revert(write_id, "wide")

    assert answer["ok"] is True and answer["restored"] == 1, answer
    assert daemon.sent() == _restored(own) * times


def test_a_page_moved_after_it_was_read_is_named_with_where_it_came_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    toggle, own = block("toggle", "elsewhere"), _own("child_page")
    _put(fake, P1, [toggle, own])
    write_id = _delete(daemon, [own["id"]], "full")["write_id"]

    def moved() -> None:
        if fake.requests[-1][1] == _path(own):
            fake._trashed_from[own["id"]] = toggle["id"]

    fake.slow("PATCH", moved)

    answer = daemon.revert(write_id, "wide")

    assert answer["ok"] is True, answer
    assert f"block {own['id']} came back under block {toggle['id']}" in answer["warning"]


def test_a_profile_with_write_alone_brings_back_blocks_of_the_body(
    daemon: Daemon, fake: FakeNotion
) -> None:
    gone = _folded()
    write_id = _deleted(daemon, fake, gone)

    answer = daemon.revert(write_id, "editor")

    assert answer["ok"] is True, answer
    assert daemon.sent() == _restored(gone)


def test_the_refusal_is_true_of_a_delete_that_stopped_before_the_page(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The sub-page never went to the trash: the refusal says what the delete
    named, not what it took."""
    plain, own = block("paragraph", "p1"), _own("child_page")
    _put(fake, P1, [own, plain])  # the paragraph, trashed first, stood at the end
    fake.fail(rf"^/v1/blocks/{own['id']}$", 400, 1, method="DELETE", code="validation_error")
    stopped = _delete(daemon, [plain["id"], own["id"]], "full")
    assert stopped["code"] == "partial_write", stopped
    daemon.mark = len(fake.requests)

    answer = daemon.revert(stopped["write_id"], "editor")

    _assert_refused(daemon, answer, f"write {stopped['write_id']} was asked to trash blocks "
                    "that are or hold a page", "level delete")
    assert " took " not in answer["error"], answer


# -- a row journaled before `own` was kept ------------------------------------------


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("profile", ["editor", "wide"])
def test_a_delete_whose_row_does_not_say_what_it_took_is_reverted_at_admin_alone(
    daemon: Daemon, fake: FakeNotion, profile: str, dry_run: bool
) -> None:
    """A paragraph, but the row does not say so: it may have been a database."""
    gone = block("paragraph", "p1")
    write_id = _deleted(daemon, fake, gone)
    _without_own(daemon, write_id)

    answer = daemon.revert(write_id, profile, dry_run=dry_run)

    _assert_refused(daemon, answer, "journaled before", "level admin", "page history in Notion")

    undone = daemon.revert(write_id, "full")

    assert undone["ok"] is True, undone
    assert daemon.sent() == _restored(gone)


# -- a revert taken up --------------------------------------------------------------------


@pytest.mark.parametrize("keeps_own", [True, False])
@pytest.mark.parametrize("by", ["the delete again", "the failed revert"])
def test_a_revert_that_stopped_part_way_goes_on_at_the_level_of_the_delete(
    daemon: Daemon, fake: FakeNotion, by: str, keeps_own: bool
) -> None:
    """The sub-page came back, the paragraph is left: the level is still that of
    the row of the delete, not of what is left nor of the row of the revert."""
    own, plain = _own("child_page"), block("paragraph", "p1")
    write_id = _deleted(daemon, fake, own, plain)
    if not keeps_own:
        _without_own(daemon, write_id)
    fake.fail(rf"^/v1/blocks/{plain['id']}$", 400, 1, method="PATCH", code="validation_error")
    failed = daemon.revert(write_id, "full")
    assert failed["ok"] is False and daemon.sent() == _restored(own, plain), failed
    again = write_id if by == "the delete again" else failed["write_id"]
    daemon.mark = len(fake.requests)

    _assert_refused(daemon, daemon.revert(again, "editor"))
    if not keeps_own:
        _assert_refused(daemon, daemon.revert(again, "wide"))
    undone = daemon.revert(again, "wide" if keeps_own else "full")

    assert undone["ok"] is True, undone
    assert daemon.sent() == _restored(plain)


def test_a_revert_that_stopped_at_the_page_goes_on_with_it_and_what_is_after(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first, own, last = block("paragraph", "p1"), _own("child_page"), block("paragraph", "p2")
    write_id = _deleted(daemon, fake, first, own, last)
    fake.fail(rf"^{_path(own)}$", 400, 1, method="PATCH", code="validation_error")

    stopped = daemon.revert(write_id, "wide")

    assert stopped["code"] == "partial_write" and daemon.sent() == _restored(first, own), stopped
    daemon.mark = len(fake.requests)
    undone = daemon.revert(write_id, "wide")
    assert undone["ok"] is True and undone["restored"] == 2, undone
    assert daemon.sent() == _restored(own, last)
    assert [b["id"] for b in fake._children[P1]][1:] == [first["id"], own["id"], last["id"]]


# -- the look before a request is sent again ------------------------------------------------


def test_a_page_moved_where_write_alone_is_held_is_not_written_at_the_repeat(
    daemon: Daemon, fake: FakeNotion
) -> None:
    daemon.profiles_path.write_text(FULL + """
[profiles.deletes_here]
write = ["example_db", "other_db"]
delete = ["example_db"]
""")
    own = _own("child_page")
    write_id = _deleted(daemon, fake, own)
    fake.fail("^/v1/", 429, 1, method="PATCH", code="rate_limited", retry_after="30",
              then=lambda: fake.set_parent(
                  P1, {"type": "data_source_id", "data_source_id": DS_OTHER}))

    answer = daemon.revert(write_id, "deletes_here")

    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    assert daemon.sent() == _restored(own)
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"]) == ("failed", "forbidden")


# -- what is refused whatever the level --------------------------------------------------


@pytest.mark.parametrize("why", ["not at the end", "not kept where they stood"])
@pytest.mark.parametrize("profile", ["editor", "full"])
def test_a_delete_no_level_reverts_is_refused_for_that_and_not_for_the_level(
    daemon: Daemon, fake: FakeNotion, profile: str, why: str
) -> None:
    """A refusal that names a level sends the caller to a profile refused as well."""
    own, after = _own("child_page"), block("paragraph", "p1")
    _put(fake, P1, [own, after] if why == "not at the end" else [after, own])
    write_id = _delete(daemon, [own["id"]], "full")["write_id"]
    if why == "not kept where they stood":
        _without(daemon, write_id, "siblings")
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id, profile)

    assert answer["code"] == "invalid_value", answer
    assert "page history in Notion" in answer["error"] and "level" not in answer["error"]
    assert daemon.sent() == []
    row = daemon.writes()[-1]
    assert (row["op"], row["state"], row["reason"]) == ("revert", "refused", "invalid_value")


def test_a_delete_no_level_reverts_is_not_told_to_a_profile_that_does_not_write_there(
    daemon: Daemon, fake: FakeNotion
) -> None:
    own = _own("child_page")
    _put(fake, P1, [own, block("paragraph", "p1")])
    write_id = _delete(daemon, [own["id"]], "full")["write_id"]
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id, "bystander")

    _assert_refused(daemon, answer)
    assert own["id"] not in answer["error"] and "history" not in answer["error"], answer


def test_the_revert_of_a_restore_is_refused_as_before(daemon: Daemon, fake: FakeNotion) -> None:
    """Its row keeps no `own`, and it has no revert: no level would give one."""
    write_id = _deleted(daemon, fake, block("paragraph", "p1"))
    undone = daemon.revert(write_id, "editor")
    assert undone["ok"] is True, undone
    daemon.mark = len(fake.requests)

    answer = daemon.revert(undone["write_id"], "editor")

    assert answer["code"] == "invalid_value" and "delete_blocks them" in answer["error"], answer
    assert daemon.sent() == []
