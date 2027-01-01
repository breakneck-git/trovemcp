"""A body Notion lists empty because the page is under one in the trash, where that it is empty
decides what a call does: it is not taken for an empty body (`body_read.whole`). The call is
refused `body_not_kept`, naming what to restore, with nothing sent and no row of the journal
closed by it. A body that is empty costs one look at the trash and is listed again, one with
blocks neither.
Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from daemon import DS_MAIN, P1, Daemon
from fake_notion import FakeNotion
from test_body import block
from test_body_cut_by_trash import (
    DATABASE,
    EMPTY,
    _at_listing,
    _cut,
    _row_of,
    _trash_above,
    _write,
)
from test_read_body import (
    _put,
    daemon,  # noqa: F401 - a fixture, with a page outside databases
)
from test_revert_taken_up import _unknown, break_reads
from test_write_place_repeat import _going_on

from trove.sync import body_read

LISTING = f"/v1/blocks/{P1}/children"


def _two() -> list[dict]:
    return [block("paragraph", "one"), block("paragraph", "two")]


def _in_a_database(fake: FakeNotion, blocks: list[dict]) -> None:
    """The page a row of the database the tests send to the trash, with `blocks` in it."""
    fake.set_parent(P1, _row_of(DS_MAIN))
    _put(fake, P1, blocks)


def _back(fake: FakeNotion) -> None:
    fake.database(DATABASE).update(in_trash=False)


def _version(daemon: Daemon) -> str:  # noqa: F811
    version: str = daemon.read_ok()["body_version"]
    return version


def _asked(daemon: Daemon) -> list[str]:  # noqa: F811
    """What was read since the mark, without the queries of the paths."""
    return [path.split("?")[0] for method, path in daemon.since_mark() if method == "GET"]


def _rows(daemon: Daemon) -> dict[int, dict]:  # noqa: F811
    return {row["id"]: row for row in daemon.writes()}


# -- before a write ------------------------------------------------------------------


@pytest.mark.parametrize("landed", [True, False])
def test_a_body_the_trash_hides_is_not_written_a_second_time(
    daemon: Daemon, fake: FakeNotion, landed: bool  # noqa: F811
) -> None:
    """An append to an empty page is reverted, and that revert too, the answer to its one
    request lost: whether its blocks are on the page is not known. Listed empty for the
    database in the trash, the page is at the version that request was sent at."""
    _in_a_database(fake, [])
    done = _write(daemon, "append_body", _version(daemon), markdown="one\n\ntwo\n")
    undone = daemon.revert(done["write_id"], profile="wide")
    assert undone["ok"] is True, undone
    fake.fail(rf"^{LISTING}$", 502, 1, method="PATCH", applied=landed,
              then=lambda: break_reads(daemon, fake, r"^/v1/blocks/", "stops"))
    _unknown(daemon, daemon.revert(undone["write_id"], profile="wide"))
    _going_on(daemon, fake)
    before, standing = _rows(daemon), fake.block_ids(P1)
    daemon.mark = len(fake.requests)
    _at_listing(fake, P1, lambda: _trash_above(fake))

    _cut(daemon.revert(undone["write_id"], profile="wide"), f"database {DATABASE}")

    assert daemon.sent() == [] and fake.block_ids(P1) == standing
    after = _rows(daemon)
    assert {n: after[n] for n in before} == before


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_a_write_to_a_body_the_trash_hides_sends_nothing(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    """Someone wrote on the page, empty when it was read, and its database went to the trash."""
    _in_a_database(fake, [])
    version = _version(daemon)
    _put(fake, P1, [block("paragraph", "theirs")])
    daemon.mark = len(fake.requests)
    _at_listing(fake, P1, lambda: _trash_above(fake))

    _cut(_write(daemon, op, version, markdown="mine\n"), f"database {DATABASE}")

    assert daemon.sent() == []
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"], row["before_json"]) == ("failed", "body_not_kept", None)
    _back(fake)
    assert _write(daemon, op, version, markdown="mine\n")["code"] == "version_conflict"


@pytest.mark.parametrize("empty", [True, False])
def test_a_write_looks_at_the_trash_and_lists_again_where_the_body_is_empty_alone(
    daemon: Daemon, fake: FakeNotion, empty: bool  # noqa: F811
) -> None:
    _in_a_database(fake, [] if empty else _two())
    version = _version(daemon)
    daemon.mark = len(fake.requests)

    answer = _write(daemon, "append_body", version, markdown="mine\n", dry_run=True)

    assert answer["ok"] is True, answer
    page = f"/v1/pages/{P1}"
    assert _asked(daemon) == [page, f"/v1/blocks/{P1}", LISTING,
                             *([page, LISTING] if empty else [])]


# -- before a request is sent again --------------------------------------------------


@pytest.mark.parametrize("op", ["update_block", "delete_blocks", "replace_body",
                                "apply_template_destructive"])
def test_a_body_the_trash_hides_before_a_repeat_is_not_told_as_edited(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    """The first request of the write is told to wait; the body is read anew before it goes
    again, and nobody edited it: its database is in the trash."""
    _in_a_database(fake, _two())
    version = _version(daemon)
    first, second = fake.block_ids(P1)
    ways: dict[str, dict[str, Any]] = {
        "update_block": {"block_id": first, "markdown": "other\n"},
        "delete_blocks": {"block_ids": [first, second]},
        "replace_body": {"markdown": "new\n"},
        "apply_template_destructive": {"template": "default"}}
    fake.fail(r"^/v1/(blocks|pages)/", 429, 1, method="DELETE" if op == "delete_blocks" else "PATCH",
              code="rate_limited", retry_after="1")
    _at_listing(fake, P1, lambda: _trash_above(fake), after=1)

    answer = _write(daemon, op, version, **ways[op])

    _cut(answer, f"database {DATABASE}")
    assert "changed" not in answer["error"] and "no longer in the body" not in answer["error"], answer
    _back(fake)
    assert fake.block_ids(P1) == [first, second]


# -- after a write -------------------------------------------------------------------


def test_a_revert_of_a_delete_cut_by_the_trash_goes_on_once_it_is_back(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """One block of two is back when the database goes to the trash. The body after is not
    known: kept as an empty one, no revert would go on from the block that is back."""
    _in_a_database(fake, _two())
    ids = fake.block_ids(P1)
    done = _write(daemon, "delete_blocks", _version(daemon), block_ids=ids)
    assert done["ok"] is True, done
    sent: list[int] = []

    def trash() -> None:
        sent.append(1)
        if len(sent) == 2:
            _trash_above(fake)

    fake.slow("PATCH", trash)
    cut = daemon.revert(done["write_id"], profile="wide")
    fake.slow("PATCH", lambda: None)

    assert cut["code"] == "partial_write", cut
    assert _rows(daemon)[cut["write_id"]]["version_after"] == "unknown", cut
    _back(fake)
    assert fake.block_ids(P1) == ids[:1]
    again = daemon.revert(done["write_id"], profile="wide")
    assert again["ok"] is True, again
    assert fake.block_ids(P1) == ids


def test_the_body_after_a_write_hidden_by_the_trash_is_not_told_as_edited(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _in_a_database(fake, _two())
    version = _version(daemon)
    _at_listing(fake, P1, lambda: _trash_above(fake), after=1)

    answer = _write(daemon, "append_body", version, markdown="mine\n")

    assert answer["ok"] is True and answer["body_version"] is None, answer
    assert "warning" not in answer, answer
    assert daemon.writes()[-1]["version_after"] == "unknown"


def test_a_copy_of_the_body_before_hidden_by_the_trash_is_not_told_as_edited(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """The revert of a replace writes the body before at the end of the page and reads the
    body before it sends the rest to the trash."""
    _in_a_database(fake, _two())
    done = _write(daemon, "replace_body", _version(daemon), markdown="new\n")
    assert done["ok"] is True, done
    _at_listing(fake, P1, lambda: _trash_above(fake), after=1)

    answer = daemon.revert(done["write_id"], profile="wide")

    assert answer["code"] == "partial_write", answer
    assert f"restore database {DATABASE} from the trash" in answer["error"], answer
    assert "someone edited it" not in answer["error"], answer
    _back(fake)
    assert len(fake.block_ids(P1)) == 3
    again = daemon.revert(done["write_id"], profile="wide")
    assert again["ok"] is True and again["left"] == [], again
    assert daemon.read_ok()["markdown"] == "one\n\ntwo\n"


# -- the page made with no body, and its revert --------------------------------------


def _made(daemon: Daemon, fake: FakeNotion) -> tuple[int, str]:  # noqa: F811
    made = daemon.call(op="create_page", profile="wide", parent={"collection": "example_db"},
                       properties={"Name": "Mine"})
    assert made["ok"] is True, made
    fake.set_parent(made["id"], _row_of(DS_MAIN))
    return made["write_id"], made["id"]


@pytest.mark.parametrize("dry_run", [True, False])
def test_a_page_made_empty_does_not_go_to_the_trash_with_the_text_the_trash_above_hides(
    daemon: Daemon, fake: FakeNotion, dry_run: bool  # noqa: F811
) -> None:
    write_id, page = _made(daemon, fake)
    _put(fake, page, [block("paragraph", "theirs")])
    daemon.mark = len(fake.requests)
    _at_listing(fake, page, lambda: _trash_above(fake))

    _cut(daemon.revert(write_id, profile="wide", dry_run=dry_run), f"database {DATABASE}")

    assert daemon.sent() == [] and fake.page(page)["in_trash"] is False
    assert _rows(daemon)[write_id]["reverted_by"] is None
    _back(fake)
    assert daemon.revert(write_id, profile="wide")["code"] == "version_conflict"


@pytest.mark.parametrize("asked", [{}, {"body": ""}], ids=["no body", "an empty one"])
def test_a_page_made_empty_is_read_after_without_a_look_at_the_trash(
    daemon: Daemon, fake: FakeNotion, asked: dict[str, str]  # noqa: F811
) -> None:
    """Nothing was put in it: listed empty, its body is as the write left it."""
    daemon.mark = len(fake.requests)

    made = daemon.call(op="create_page", profile="wide", parent={"collection": "example_db"},
                       properties={"Name": "Mine"}, **asked)

    assert made["ok"] is True, made
    page = f"/v1/blocks/{made['id']}"
    assert [path for path in _asked(daemon) if made["id"] in path] == [page, f"{page}/children"]


def test_a_page_made_empty_and_still_so_goes_to_the_trash_after_one_look(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    write_id, page = _made(daemon, fake)
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id, profile="wide")

    assert answer["ok"] is True, answer
    assert fake.page(page)["in_trash"] is True
    asked = _asked(daemon)
    listed = asked.index(f"/v1/blocks/{page}/children")
    # The look, then the page read after its body.
    assert asked[listed + 1:].count(f"/v1/pages/{page}") == 2, asked


# -- the trash gone again before it is looked at -------------------------------------


def _blink(fake: FakeNotion, of: str) -> None:
    """The database goes to the trash as the children of `of` are listed for the first time,
    and is back as the page of them is read by its id."""
    gone: list[bool] = []

    def passes() -> None:
        path = fake.requests[-1][1].split("?")[0]
        if not gone and re.fullmatch(rf"/v1/blocks/{of}/children", path):
            gone.append(True)
            _trash_above(fake)
        elif gone and path.startswith("/v1/pages/"):
            _back(fake)

    fake.slow("GET", passes)


def test_a_page_made_empty_does_not_go_to_the_trash_with_text_hidden_for_a_moment(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    write_id, page = _made(daemon, fake)
    _put(fake, page, [block("paragraph", "theirs")])
    daemon.mark = len(fake.requests)
    _blink(fake, page)

    answer = daemon.revert(write_id, profile="wide")

    assert fake.database(DATABASE)["in_trash"] is False
    assert answer["code"] == "version_conflict", answer
    assert daemon.sent() == [] and fake.page(page)["in_trash"] is False


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_a_write_to_a_body_hidden_for_a_moment_sends_nothing(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    _in_a_database(fake, [])
    version = _version(daemon)
    _put(fake, P1, [block("paragraph", "theirs")])
    daemon.mark = len(fake.requests)
    _blink(fake, P1)

    answer = _write(daemon, op, version, markdown="mine\n")

    assert answer["code"] == "version_conflict", answer
    assert daemon.sent() == []


def test_a_body_hidden_for_a_moment_is_read(daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    _in_a_database(fake, _two())
    _blink(fake, P1)

    assert daemon.read_ok()["markdown"] == "one\n\ntwo\n"


# -- the block just made, whose children are found by their place --------------------

DEEP = "- a\n\n  - b\n\n    - c\n\n      - d\n\n        - e\n"
JUST_MADE = rf"(?!{P1}/)[^/]+"


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_a_write_stopped_as_the_trash_hides_the_block_it_made_says_what_to_restore(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    """The first request made three levels; the rest goes under the third, found by its place
    under the second. Nobody moved it, and once the database is back the write is undone."""
    _in_a_database(fake, _two())
    stood = fake.block_ids(P1)
    version = _version(daemon)
    _at_listing(fake, JUST_MADE, lambda: _trash_above(fake))

    answer = _write(daemon, op, version, markdown=DEEP)

    assert answer["code"] == "partial_write", answer
    assert f"restore database {DATABASE} from the trash" in answer["error"], answer
    assert "3 of 5 blocks were written" in answer["error"], answer
    assert "another stands in its place" not in answer["error"], answer
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"]) == ("failed", "body_not_kept"), row
    _back(fake)
    undone = daemon.revert(answer["write_id"], profile="wide")
    assert undone["ok"] is True and not undone["left"], undone
    assert fake.block_ids(P1) == stood and _version(daemon) == version


def test_a_revert_stopped_as_the_trash_hides_the_block_it_made_goes_on_once_it_is_back(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _in_a_database(fake, [])
    first = _write(daemon, "append_body", _version(daemon), markdown=DEEP)
    before = daemon.read_ok()
    done = _write(daemon, "replace_body", before["body_version"], markdown="new\n")
    assert first["ok"] is done["ok"] is True, done
    _at_listing(fake, JUST_MADE, lambda: _trash_above(fake))

    cut = daemon.revert(done["write_id"], profile="wide")

    assert cut["code"] == "partial_write", cut
    assert f"restore database {DATABASE} from the trash" in cut["error"], cut
    _back(fake)
    again = daemon.revert(done["write_id"], profile="wide")
    assert again["ok"] is True and again["left"] == [], again
    assert daemon.read_ok() == before


def _trash_before_the_second(fake: FakeNotion, method: str) -> None:
    """The database goes to the trash between a read and the second such request."""
    sent: list[int] = []

    def trash() -> None:
        sent.append(1)
        if len(sent) == 2:
            _trash_above(fake)

    fake.slow(method, trash)


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
@pytest.mark.parametrize("edited", [False, True])
def test_a_write_notion_refuses_for_the_trash_is_undone_once_the_page_is_back(
    daemon: Daemon, fake: FakeNotion, op: str, edited: bool  # noqa: F811
) -> None:
    """In the trash since the look, the page takes no more of the write: Notion refuses the
    next request itself. An edit made once the page is back stops the revert."""
    _in_a_database(fake, _two())
    stood = fake.block_ids(P1)
    version = _version(daemon)
    _trash_before_the_second(fake, "PATCH")

    answer = _write(daemon, op, version, markdown=DEEP)

    fake.slow("PATCH", lambda: None)
    assert answer["code"] == "partial_write", answer
    assert "with an archived ancestor" in answer["error"], answer
    _back(fake)
    assert daemon.writes()[-1]["version_after"] == _version(daemon)
    if edited:
        fake.put_children(P1, [block("paragraph", "theirs"), *fake._children[P1]])
        daemon.mark = len(fake.requests)
        refused = daemon.revert(answer["write_id"], profile="wide")
        assert refused["code"] == "version_conflict", refused
        assert daemon.sent() == []
        return
    undone = daemon.revert(answer["write_id"], profile="wide")
    assert undone["ok"] is True and not undone["left"], undone
    assert fake.block_ids(P1) == stood and _version(daemon) == version


def test_an_edit_read_after_a_write_notion_refused_for_the_trash_is_told_to_be_looked_at(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """The page is back, and edited, by the time the body is read after the write."""
    _in_a_database(fake, _two())
    version = _version(daemon)
    _trash_before_the_second(fake, "PATCH")

    def back() -> None:
        if fake.database(DATABASE)["in_trash"]:
            _back(fake)
            fake.put_children(P1, [block("paragraph", "theirs"), *fake._children[P1]])

    fake.slow("GET", back)

    answer = _write(daemon, "append_body", version, markdown=DEEP)

    assert answer["code"] == "partial_write", answer
    assert daemon.writes()[-1]["version_after"] == "unknown"
    assert answer["error"].endswith("read the body before writing it again"), answer


def test_a_replace_refused_for_the_trash_as_it_trashes_the_old_is_undone_too(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _in_a_database(fake, _two())
    before = daemon.read_ok()["markdown"]
    _trash_before_the_second(fake, "DELETE")

    answer = _write(daemon, "replace_body", _version(daemon), markdown="new\n")

    fake.slow("DELETE", lambda: None)
    assert answer["code"] == "partial_write", answer
    _back(fake)
    assert daemon.writes()[-1]["version_after"] == _version(daemon)
    undone = daemon.revert(answer["write_id"], profile="wide")
    assert undone["ok"] is True, undone
    assert daemon.read_ok()["markdown"] == before


def test_an_edit_made_since_a_write_was_stopped_by_the_trash_is_not_undone_with_it(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _in_a_database(fake, [])
    _at_listing(fake, JUST_MADE, lambda: _trash_above(fake))
    cut = _write(daemon, "append_body", _version(daemon), markdown=DEEP)
    assert cut["code"] == "partial_write", cut
    _back(fake)
    (made,) = fake.block_ids(P1)
    fake.put_children(P1, [block("paragraph", "theirs"), *fake._children[P1]])
    daemon.mark = len(fake.requests)

    answer = daemon.revert(cut["write_id"], profile="wide")

    assert answer["code"] == "version_conflict" and made in answer["error"], answer
    assert daemon.sent() == []


def test_the_children_of_a_block_just_made_hidden_for_a_moment_are_found(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _in_a_database(fake, [])
    version = _version(daemon)
    _blink(fake, JUST_MADE)

    answer = _write(daemon, "append_body", version, markdown=DEEP)

    assert answer["ok"] is True and answer["written"] == 5, answer
    assert daemon.read_ok()["markdown"] == DEEP


# -- what the requests on an empty body cost, and are counted to -----------------------


def test_a_body_with_no_blocks_is_counted_as_it_is_read(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """The page, its listing, the look at the trash and the listing again."""
    _in_a_database(fake, [])
    daemon.mark = len(fake.requests)

    daemon.read_ok()

    assert _asked(daemon) == [f"/v1/blocks/{P1}", LISTING, f"/v1/pages/{P1}", LISTING]
    assert body_read.reads([])[0] == 4
    assert body_read.reads(_two())[0] == 2


# -- a write done whose body after was not read --------------------------------------


def _without(daemon: Daemon, write_id: int, key: str) -> None:  # noqa: F811
    kept = json.loads(_rows(daemon)[write_id]["after_json"])
    kept.pop(key, None)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(kept), write_id))


@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_the_revert_of_a_write_whose_body_after_the_trash_hid_keeps_an_edit_made_since(
    daemon: Daemon, fake: FakeNotion, op: str, edited: bool  # noqa: F811
) -> None:
    """The row tells the body the write left (`left_as`): that one is undone, no other."""
    _in_a_database(fake, _two())
    before, version = daemon.read_ok()["markdown"], _version(daemon)
    _at_listing(fake, P1, lambda: _trash_above(fake), after=1)
    done = _write(daemon, op, version, markdown="mine\n")
    assert done["ok"] is True and done["body_version"] is None, done
    _back(fake)
    if edited:
        fake.put_children(P1, [block("paragraph", "theirs"), *fake._children[P1]])
    held = daemon.read_ok()["markdown"]
    daemon.mark = len(fake.requests)

    answer = daemon.revert(done["write_id"], profile="wide")

    if edited:
        assert answer["code"] == "version_conflict", answer
        assert "someone edited it since" in answer["error"], answer
        assert daemon.sent() == [] and daemon.read_ok()["markdown"] == held
        assert held.startswith("theirs\n")
    else:
        assert answer["ok"] is True, answer
        assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize(("op", "way"), [
    ("append_body", 'or a block inside them, of the blocks "made"'),
    ("replace_body", "replace_body with"),
])
def test_the_revert_of_a_write_whose_row_does_not_tell_the_body_after_says_so(
    daemon: Daemon, fake: FakeNotion, op: str, way: str  # noqa: F811
) -> None:
    """Journaled before a row kept what tells that body (`left_as`)."""
    _in_a_database(fake, _two())
    version = _version(daemon)
    _at_listing(fake, P1, lambda: _trash_above(fake), after=1)
    done = _write(daemon, op, version, markdown="mine\n")
    assert done["ok"] is True and done["body_version"] is None, done
    _back(fake)
    _without(daemon, done["write_id"], "left_as")
    daemon.mark = len(fake.requests)

    answer = daemon.revert(done["write_id"], profile="wide")

    assert answer["code"] == "version_conflict", answer
    assert "the body has changed" not in answer["error"], answer
    assert "could not be read then" in answer["error"] and "read_body" in answer["error"], answer
    assert way in answer["error"], answer
    assert daemon.sent() == []
    # A row journaled before it said whether it knows all the blocks it made: done, it does.
    _without(daemon, done["write_id"], "made_whole")
    assert way in daemon.revert(done["write_id"], profile="wide")["error"]


# -- a page found after a lost answer ------------------------------------------------


@pytest.mark.parametrize(("text", "then", "looks"), [
    ("Hello", None, 0),
    ("", None, 0),
    ("Hello", "emptied", 1),
], ids=["as asked", "none asked", "its text taken away"])
def test_a_page_found_takes_a_look_at_the_trash_only_where_its_body_is_missing(
    daemon: Daemon, fake: FakeNotion, text: str, then: str | None, looks: int  # noqa: F811
) -> None:
    def emptied() -> None:
        (made,) = fake.children
        fake.put_children(made, [])

    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    if then is not None:
        _at_listing(fake, "[^/]+", emptied)
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="create_page", profile="wide", parent={"collection": "example_db"},
                         properties={"Name": "Mine"}, **({"body": text} if text else {}))

    assert answer["ok"] is True, answer
    assert answer.get("not_as_asked") == (["body"] if looks else None), answer
    asked = _asked(daemon)
    assert asked.count(f"/v1/pages/{answer['id']}") == looks, asked
    kept = json.loads(daemon.writes()[-1]["after_json"])["body_version"]
    assert (kept == EMPTY) is (text == ""), kept


def test_a_revert_of_a_delete_goes_on_from_the_block_it_brought_back_hidden_for_a_moment(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """All the page held was trashed; the answer to the first block back was lost. Listed
    empty for a moment, the page is as the delete left it, with no block back."""
    _in_a_database(fake, _two())
    ids = fake.block_ids(P1)
    done = _write(daemon, "delete_blocks", _version(daemon), block_ids=ids)
    assert done["ok"] is True, done
    fake.fail(rf"^/v1/blocks/{ids[0]}$", 502, 1, method="PATCH", applied=True,
              then=lambda: break_reads(daemon, fake, r"^/v1/blocks/", "stops"))
    _unknown(daemon, daemon.revert(done["write_id"], profile="wide"))
    _going_on(daemon, fake)
    assert fake.block_ids(P1) == ids[:1]
    daemon.mark = len(fake.requests)
    _blink(fake, P1)

    answer = daemon.revert(done["write_id"], profile="wide")

    assert answer["ok"] is True, answer
    assert daemon.sent() == [("PATCH", f"/v1/blocks/{ids[1]}")]
    assert fake.block_ids(P1) == ids
