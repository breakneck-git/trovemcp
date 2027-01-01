"""A block a write sent to the trash, or was to, that a person moved to another place and
trashed there: a revert does not bring it back where it is now, a page the profile may hold
nothing of, or under another block of this one. Each block is read before it is brought back:
what those reads take of the seconds of one call.

Every id and text is invented.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from daemon import NOW, P1, Daemon
from daemon import text as rich
from fake_notion import FakeNotion
from test_append_body import Clock, priced
from test_body import block
from test_delete_blocks import _delete, _restores
from test_read_body import _put
from test_write_killed_body import _all_trashed, _five, _killed, _nested, _sent
from test_write_stopped import _row, started  # noqa: F401 - a fixture

ANOTHER_PAGE = "00000000-0000-4000-8000-0000000000aa"
PLACES = pytest.mark.parametrize("place", ["another page", "another block"])


def _to_trash_there(write_id: int) -> str:
    """The end of a refusal of the revert of delete `write_id` that a block moved back, and no
    more, would not end: the body would not be the one the revert goes on from, or the blocks
    before it would come back after it."""
    return ("move it back in Notion to where it stood, trash it there, and then revert write "
            f"{write_id} again for the blocks left")


def _follows(fake: FakeNotion, block_id: str, under: str = P1, at: int | None = None) -> None:
    """A person does so."""
    moved = fake._children[ANOTHER_PAGE].pop()
    assert moved["id"] == block_id
    stood = fake._children[under]
    stood.insert(len(stood) if at is None else at, moved)
    fake._trash_block(block_id)


def _moved(fake: FakeNotion, block_id: str, to: str, *, trashed: bool = True) -> None:
    """A person takes the block out of the trash where it is there, moves it under `to` and,
    `trashed`, deletes it there."""
    if to == ANOTHER_PAGE and to not in fake._pages:
        fake.put_loose_page({"id": to, "last_edited_time": NOW, "properties": {"title": {
            "id": "title", "type": "title", "title": rich("Another")}}})
    if block_id in fake._trashed_blocks:
        fake._update_block(block_id, {"in_trash": False})
    under = next(blocks for blocks in fake._children.values()
                 if any(b["id"] == block_id for b in blocks))
    moved = next(b for b in under if b["id"] == block_id)
    under.remove(moved)
    fake._children.setdefault(to, []).append(moved)
    if trashed:
        fake._trash_block(block_id)


@PLACES
def test_a_delete_killed_does_not_bring_back_a_block_trashed_in_another_place(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, place: str  # noqa: F811
) -> None:
    ids = _nested(fake)
    d, write_id = _killed(started, short_dir, fake, "DELETE", r"^/v1/blocks/", 2, False,
                          op="delete_blocks", block_ids=[ids["d"], ids["c"]])
    _moved(fake, ids["c"], ANOTHER_PAGE if place == "another page" else ids["t"])
    d.mark = len(fake.requests)

    answer = d.revert(write_id, profile="wide")

    assert answer["code"] == "invalid_value" and "is unknown" in answer["error"], answer
    assert f"block {ids['c']} went to the trash from another place" in answer["error"], answer
    assert _sent(d) == [] and _row(d, write_id)["state"] == "unknown"


def test_the_last_block_of_a_delete_killed_that_stands_elsewhere_is_to_be_trashed_where_it_stood(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    """Moved back alone, it would hold back the one that stood before it."""
    ids = [b["id"] for b in _five(fake)]
    before = started[-1].read_ok()["markdown"]
    d, write_id = _killed(started, short_dir, fake, "DELETE", r"^/v1/blocks/", 2, True,
                          op="delete_blocks", block_ids=ids[3:])
    _moved(fake, ids[4], ANOTHER_PAGE, trashed=False)

    answer = d.revert(write_id, profile="wide")

    assert answer["code"] == "invalid_value" and "is unknown" in answer["error"], answer
    assert f"block {ids[4]} is on page {ANOTHER_PAGE}" in answer["error"], answer
    assert answer["error"].endswith(_to_trash_there(write_id)), answer
    _follows(fake, ids[4])
    again = d.revert(write_id, profile="wide")
    assert (again["ok"], again.get("restored"), again.get("left")) == (True, 2, []), again
    assert d.read_ok()["markdown"] == before


@pytest.mark.parametrize("dry_run", [False, True])
@PLACES
def test_a_delete_done_does_not_bring_back_a_block_trashed_in_another_place(
    daemon: Daemon, fake: FakeNotion, place: str, dry_run: bool
) -> None:
    ids = _nested(fake)
    write_id = _delete(daemon, [ids["c"], ids["d"]])["write_id"]
    _moved(fake, ids["d"], ANOTHER_PAGE if place == "another page" else ids["t"])

    answer = daemon.call(op="revert", profile="editor", write_id=write_id, dry_run=dry_run)

    assert answer["code"] == "version_conflict", answer
    assert f"block {ids['d']} went to the trash from another place" in answer["error"], answer
    assert "page history" in answer["error"], answer
    assert _restores(fake) == []  # nor `c`, which is in the trash where it went


@pytest.mark.parametrize("name", ["c", "d"])
def test_a_delete_done_does_not_bring_back_a_block_that_stands_on_another_page(
    daemon: Daemon, fake: FakeNotion, name: str
) -> None:
    ids = _nested(fake)
    before = daemon.read_ok()["markdown"]
    write_id = _delete(daemon, [ids["c"], ids["d"]])["write_id"]
    _moved(fake, ids[name], ANOTHER_PAGE, trashed=False)

    answer = daemon.call(op="revert", profile="editor", write_id=write_id)

    assert answer["code"] == "version_conflict", answer
    assert f"block {ids[name]} is on page {ANOTHER_PAGE}" in answer["error"], answer
    assert answer["error"].endswith(_to_trash_there(write_id)), answer
    assert _restores(fake) == []
    _follows(fake, ids[name])
    again = daemon.revert(write_id)
    assert (again["ok"], again.get("left")) == (True, []), again
    assert daemon.read_ok()["markdown"] == before


def test_the_one_block_of_a_delete_done_that_stands_on_another_page_is_only_to_be_moved_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    ids = _nested(fake)
    before = daemon.read_ok()["markdown"]
    write_id = _delete(daemon, [ids["d"]])["write_id"]
    _moved(fake, ids["d"], ANOTHER_PAGE, trashed=False)

    answer = daemon.revert(write_id)

    assert answer["code"] == "version_conflict" and answer["error"].endswith(
        "move it back in Notion, or trash it there; read_body before writing again"), answer
    fake._children[P1].append(fake._children[ANOTHER_PAGE].pop())
    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("which", [0, -1], ids=["the next", "the last"])
def test_a_block_left_by_a_revert_and_moved_since_is_to_be_moved_back_and_trashed_there(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, which: int
) -> None:
    write_id, gone = _twenty(daemon, fake)
    clock = _slow_looks(fake, monkeypatch, [3])
    left = daemon.revert(write_id)["left"]
    assert 1 < len(left) < 20
    _moved(fake, left[which], ANOTHER_PAGE, trashed=False)
    clock.now = 0
    answer = daemon.revert(write_id)
    while answer["ok"]:  # those before it
        clock.now = 0
        answer = daemon.revert(write_id)
    assert answer["code"] == "version_conflict", answer
    assert answer["error"].endswith(_to_trash_there(write_id)), answer
    _follows(fake, left[which])
    clock.now = 0
    while (answer := daemon.revert(write_id))["left"]:
        clock.now = 0
    assert answer["ok"] is True and fake.block_ids(P1)[1:] == gone, answer


def test_the_revert_of_a_replace_leaves_a_block_trashed_on_another_page_there(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The blocks before a replace come back as new ones: none is taken out of the trash."""
    ids = [b["id"] for b in _five(fake)]
    before = daemon.read_ok()
    done = daemon.call(op="replace_body", profile="wide", page_id=P1, markdown="new\n",
                       expected_body_version=before["body_version"])
    _moved(fake, ids[4], ANOTHER_PAGE)

    answer = daemon.call(op="revert", profile="wide", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == before["markdown"]
    assert _restores(fake) == [] and fake._children[ANOTHER_PAGE] == []


def test_the_revert_of_an_update_does_not_write_to_a_block_trashed_on_another_page(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """One like it stands in its place: the body reads as the update left it."""
    ids = [b["id"] for b in _five(fake)]
    done = daemon.call(op="update_block", profile="wide", page_id=P1, block_id=ids[4],
                       markdown="new", expected_body_version=daemon.read_ok()["body_version"])
    left = daemon.read_ok()["body_version"]
    fake._trash_block(ids[4])
    _moved(fake, ids[4], ANOTHER_PAGE)
    fake._children[P1].append(block("paragraph", "new"))
    assert daemon.read_ok()["body_version"] == left
    sent = len(fake.block_updates())

    answer = daemon.call(op="revert", profile="wide", write_id=done["write_id"])

    assert answer["code"] == "invalid_value" and ids[4] in answer["error"], answer
    assert len(fake.block_updates()) == sent
    assert fake._children[ANOTHER_PAGE] == []


def test_a_block_trashed_under_the_parent_of_another_of_the_delete_is_not_brought_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    ids = _nested(fake)
    write_id = _delete(daemon, [ids["d"], ids["y"]])["write_id"]
    _moved(fake, ids["y"], P1)

    answer = daemon.revert(write_id)

    assert answer["code"] == "version_conflict" and _restores(fake) == [], answer
    assert f"block {ids['y']} went to the trash from another place" in answer["error"], answer


def test_a_block_of_the_delete_that_cannot_be_read_holds_back_every_restore(
    daemon: Daemon, fake: FakeNotion
) -> None:
    ids = _nested(fake)
    write_id = _delete(daemon, [ids["c"], ids["d"]])["write_id"]
    fake.fail(rf"^/v1/blocks/{ids['d']}$", 404, 1, method="GET", code="object_not_found")

    answer = daemon.revert(write_id)

    assert answer["code"] == "version_conflict" and _restores(fake) == [], answer
    assert f"block {ids['d']} is neither in the body nor in the trash" in answer["error"], answer


@pytest.mark.parametrize("lost", [False, True], ids=["answered", "answer lost"])
@PLACES
def test_a_block_moved_after_it_was_read_is_named_with_where_it_came_back(
    daemon: Daemon, fake: FakeNotion, place: str, lost: bool
) -> None:
    ids = _nested(fake)
    write_id = _delete(daemon, [ids["c"], ids["d"]])["write_id"]
    to = ANOTHER_PAGE if place == "another page" else ids["t"]
    path = rf"^/v1/blocks/{ids['d']}$"

    def moved() -> None:
        if re.match(path, fake.requests[-1][1]):
            _moved(fake, ids["d"], to)

    fake.slow("PATCH", moved)
    if lost:
        fake.fail(path, 502, 1, method="PATCH", applied=True)

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["restored"] == 2, answer
    where = f"on page {to}" if place == "another page" else f"under block {to}"
    assert f"block {ids['d']} came back {where}" in answer["warning"], answer
    assert ids["c"] not in answer["warning"] and "Notion keeps the text" not in answer["warning"]
    assert _restores(fake) == [ids["c"], ids["d"]]
    assert ids["d"] not in fake._trashed_blocks  # it is not sent to the trash again
    assert "move it back in Notion, or trash it there" in answer["warning"], answer


def test_a_block_that_came_back_in_another_place_with_blocks_left_is_to_be_moved_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trashed where it is, it would be in neither place the revert again looks for it."""
    write_id, gone = _twenty(daemon, fake)
    clock = _slow_looks(fake, monkeypatch, [3])

    def moved() -> None:
        clock.now += 1
        if fake.requests[-1][1].endswith(gone[0]):
            _moved(fake, gone[0], ANOTHER_PAGE)

    fake.slow("PATCH", moved)

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"], answer
    assert f"block {gone[0]} came back on page {ANOTHER_PAGE}" in answer["warning"], answer
    assert "move it back in Notion to where it stood" in answer["warning"], answer
    assert "trash it" not in answer["warning"], answer
    fake._children[P1].insert(1, fake._children[ANOTHER_PAGE].pop())
    again = daemon.revert(write_id)
    assert again["ok"] is True and again["restored"] > 0, again


@pytest.mark.parametrize("end", ["the answer to the next lost", "the next refused"])
@pytest.mark.parametrize("by", ["the first answer", "the refusal"])
def test_a_block_that_came_back_in_another_place_is_to_be_moved_back_before_the_revert_again(
    daemon: Daemon, fake: FakeNotion, end: str, by: str
) -> None:
    """The revert again would be refused while it stands elsewhere: the answer says so at once.
    That refusal names a way that holds whatever the calls before did."""
    ids = _nested(fake)
    before = daemon.read_ok()["markdown"]
    write_id = _delete(daemon, [ids["c"], ids["d"]])["write_id"]

    def moved() -> None:
        if fake.requests[-1][1].endswith(ids["c"]):
            _moved(fake, ids["c"], ANOTHER_PAGE)

    fake.slow("PATCH", moved)
    path = rf"^/v1/blocks/{ids['d']}$"
    if end == "the next refused":
        fake.fail(path, 400, 1, method="PATCH", code="validation_error")
    else:
        fake.fail(path, 502, 2, method="PATCH")
    way = ("move it back in Notion to where it stood, and then revert write "
           f"{write_id} again for the blocks left")

    first = daemon.revert(write_id)

    assert first["ok"] is False and first["error"].endswith(way), first
    fake.clear_failures()
    fake.slow("PATCH", lambda: None)
    sent = len(_restores(fake))
    second = daemon.revert(write_id)
    assert second.get("code") == "version_conflict", second
    assert second["error"].endswith(_to_trash_there(write_id)), second
    assert f"block {ids['c']} is on page {ANOTHER_PAGE}" in second["error"], second
    assert len(_restores(fake)) == sent
    if by == "the refusal":
        _follows(fake, ids["c"])
    else:
        fake._children[P1].append(fake._children[ANOTHER_PAGE].pop())
    third = daemon.revert(write_id)
    assert third["ok"] is True and third["left"] == [], third
    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("parent", [None, {}], ids=["no parent", "a parent of no type"])
def test_an_answer_that_names_no_parent_says_nothing_of_another_place(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, parent: dict | None
) -> None:
    ids = _nested(fake)
    write_id = _delete(daemon, [ids["d"]])["write_id"]
    update = fake._update_block
    monkeypatch.setattr(fake, "_update_block",
                        lambda block_id, body: {**update(block_id, body), "parent": parent})

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["restored"] == 1, answer
    assert "warning" not in answer, answer


def test_a_block_that_came_back_in_another_place_is_named_where_the_revert_then_failed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    ids = _nested(fake)
    write_id = _delete(daemon, [ids["c"], ids["d"]])["write_id"]

    def moved() -> None:
        if fake.requests[-1][1].endswith(ids["c"]):
            _moved(fake, ids["c"], ANOTHER_PAGE)

    fake.slow("PATCH", moved)
    fake.fail(rf"^/v1/blocks/{ids['d']}$", 400, 1, method="PATCH", code="validation_error")

    answer = daemon.revert(write_id)

    assert answer["code"] == "partial_write", answer
    assert f"block {ids['c']} came back on page {ANOTHER_PAGE}" in answer["error"], answer


# -- the time those reads take ---------------------------------------------------------


def _slow_looks(fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, look: list[float],
                seconds: float = 30) -> Clock:
    """A call has 30 s, a request 1 s, the read of a block by its id the first of `look`, the
    last of them once they are out."""
    clock = priced(monkeypatch, seconds)

    def got() -> None:
        alone = re.fullmatch(r"/v1/blocks/([^/?]+)", fake.requests[-1][1])
        one = alone is not None and alone[1] != P1
        clock.now += (look.pop(0) if len(look) > 1 else look[0]) if one else 1

    def sent() -> None:
        clock.now += 1

    fake.slow("GET", got)
    fake.slow("PATCH", sent)
    return clock


def _twenty(daemon: Daemon, fake: FakeNotion) -> tuple[int, list[str]]:
    """The last twenty of 21 blocks deleted: the write and their ids."""
    blocks = [block("paragraph", f"p{n}") for n in range(21)]
    _put(fake, P1, blocks)
    gone = [b["id"] for b in blocks[1:]]
    return _delete(daemon, gone)["write_id"], gone


@pytest.mark.parametrize("look", [1, 3, 11])
def test_a_revert_of_a_delete_reads_only_the_blocks_it_has_time_to_bring_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, look: float
) -> None:
    write_id, gone = _twenty(daemon, fake)
    clock = _slow_looks(fake, monkeypatch, [look])
    left = gone
    while left:
        start = clock.now
        answer = daemon.revert(write_id)
        assert answer["ok"] is True and answer["restored"] > 0, answer
        assert clock.now - start <= 30 + 2, answer  # the page and the body read after
        assert answer["left"] == left[answer["restored"]:], answer
        left = answer["left"]

    assert _restores(fake) == gone
    assert daemon.read_ok()["markdown"] == "".join(f"p{n}\n\n" for n in range(21))[:-1]


def test_a_dry_run_says_what_one_call_has_no_time_for(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, gone = _twenty(daemon, fake)
    _slow_looks(fake, monkeypatch, [3])

    dry = daemon.revert(write_id, dry_run=True)
    done = daemon.revert(write_id)

    assert (dry["restore"], dry["left"]) == (done["restored"], len(done["left"])), dry
    assert dry["left"] > 0 and _restores(fake) == gone[:dry["restore"]]


@pytest.mark.parametrize("looks", [[1] * 5 + [18, 1], [1] * 8 + [15, 1]],
                         ids=["the sixth", "the ninth"])
def test_a_dry_run_counts_the_time_a_long_read_of_a_block_took(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, looks: list[float]
) -> None:
    write_id, _gone = _twenty(daemon, fake)
    _slow_looks(fake, monkeypatch, list(looks))
    dry = daemon.revert(write_id, dry_run=True)
    _slow_looks(fake, monkeypatch, list(looks))

    done = daemon.revert(write_id)

    assert (dry["restore"], dry["left"]) == (done["restored"], len(done["left"])), dry


@pytest.mark.parametrize("seconds", [30, 31])
def test_a_revert_of_a_delete_takes_the_call_to_its_last_second(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, seconds: int
) -> None:
    write_id, gone = _twenty(daemon, fake)
    _slow_looks(fake, monkeypatch, [1], seconds)
    mark = len(fake.requests)

    restore = daemon.revert(write_id, dry_run=True)["restore"]

    spent = [r[1] for r in fake.requests[mark:]].index(f"/v1/blocks/{gone[0]}")
    # A second to read a block, one to bring it back; and one for the page right before the first.
    assert restore == (seconds - spent - 1) // 2


def test_a_block_there_was_no_time_to_read_is_read_by_the_revert_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, gone = _twenty(daemon, fake)
    _moved(fake, gone[-1], ANOTHER_PAGE)
    _slow_looks(fake, monkeypatch, [3])
    back = daemon.revert(write_id)["restored"]
    while (answer := daemon.revert(write_id)).get("ok"):
        back += answer["restored"]

    assert answer["code"] == "version_conflict" and gone[-1] in answer["error"], answer
    assert _restores(fake) == gone[:back] and gone[-1] in fake._trashed_blocks


@pytest.mark.parametrize(("why", "dry_run"), [
    ("the first read is long", False), ("the second read is long", False),
    ("the second read is long", True), ("a long pause before the first restore", False)])
def test_a_revert_of_a_delete_with_no_time_to_bring_one_block_back_is_busy(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, why: str,
    dry_run: bool
) -> None:
    write_id, gone = _twenty(daemon, fake)
    clock = _slow_looks(fake, monkeypatch, {"the first read is long": [28, 1.0],
                                            "the second read is long": [1, 28, 1.0]}.get(why, [1]))
    if "pause" in why:
        daemon.client._sleep = lambda s: setattr(clock, "now", clock.now + s)
        fake.fail(rf"^/v1/blocks/{gone[0]}$", 429, 1, method="PATCH", code="rate_limited",
                  retry_after="28")

    busy = daemon.revert(write_id, dry_run=dry_run)

    assert busy["code"] == "busy" and "nothing was written: call again" in busy["error"], busy
    assert not {b for b in gone if b not in fake._trashed_blocks}
    assert _row(daemon, busy["write_id"])["version_after"] is None  # it left no body of its own
    again = daemon.revert(write_id)
    assert again["ok"] is True and again["restored"] > 0, again


@pytest.mark.parametrize(("looks", "state"), [([28, 1], "unknown"), ([1, 28, 1], "done")],
                         ids=["not all read", "all read"])
def test_a_delete_killed_whose_blocks_take_the_call_to_read_is_busy(
    started: list[Daemon], short_dir: Path, fake: FakeNotion,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch, looks: list[float], state: str
) -> None:
    """What of it landed is told by all of them, and is kept once it is."""
    ids = _nested(fake)
    before = started[-1].read_ok()["markdown"]
    d, write_id = _killed(started, short_dir, fake, "DELETE", r"^/v1/blocks/", 2, True,
                          op="delete_blocks", block_ids=[ids["d"], ids["c"]])
    clock = _slow_looks(fake, monkeypatch, looks)
    d.mark, start = len(fake.requests), clock.now

    busy = d.revert(write_id, profile="wide")

    assert busy["code"] == "busy" and "nothing was written: call again" in busy["error"], busy
    assert _sent(d) == [] and _row(d, write_id)["state"] == state
    assert clock.now - start <= 28 + 10, busy  # no block is read past the time
    assert d.revert(write_id, profile="wide")["restored"] == 2
    assert d.read_ok()["markdown"] == before


def test_a_parent_moved_to_another_page_with_all_its_children_trashed_is_not_written_into(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    """No child of it is left to tell where it stands: the parent itself is read."""
    ids = _nested(fake)
    d, write_id = _all_trashed(started, short_dir, fake, [ids["y"], ids["x"]])
    _moved(fake, ids["t"], ANOTHER_PAGE, trashed=False)
    d.mark = len(fake.requests)

    answer = d.revert(write_id, profile="wide")

    assert answer["ok"] is False and _sent(d) == [], answer
    assert _row(d, write_id)["state"] == "unknown"
