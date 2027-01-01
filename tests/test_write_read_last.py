"""What a person does to a page while the pages above it are read for the rights of `page:<id>`.

Those reads come after the page itself, up to sixteen of them, and what the write is held to is
its version and its place. So the page is read once more after them, the last read before the
request (`Places.at_place`): a write goes by that one. Where no page above is read, the page is
read once, as before.

The pages are those of `test_write_outside`: `PAGE` is four links below the page whose area the
profile holds. Every id and text is invented.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from daemon import Daemon, text
from fake_notion import FakeNotion
from test_append_body import priced
from test_body import block
from test_create_database import PROPERTIES
from test_delete_blocks_own_content import _own
from test_read_body import _put
from test_write_live_place import _body_version
from test_write_outside import ROOT, STRAY, _id, outside_daemon  # noqa: F401
from test_write_place_repeat import _wait_out

from trove import write_protocol
from trove.notion import LOOKS_MAX
from trove.profiles import LEVELS

# ROOT > _id(100) > ... > _id(104), and _id(110) further down the same chain.
PAGE, LOW = _id(104), _id(110)
CLIMB = [_id(n) for n in (103, 102, 101, 100)]
LOW_CLIMB = [_id(n) for n in range(109, 99, -1)]
AT = pytest.mark.parametrize("link", [CLIMB[0], CLIMB[-1]], ids=["first", "last"])
OUT = {"type": "page_id", "page_id": STRAY}


@pytest.fixture(autouse=True)
def _profiles(daemon: Daemon) -> None:
    daemon.profiles_path.write_text(f"""
[profiles.area]
admin = ["page:{ROOT}"]

[profiles.pages]
admin = ["pages"]

[profiles.two]
write = ["pages"]
delete = ["page:{ROOT}"]

[profiles.both]
write = ["page:{ROOT}"]
delete = ["page:{ROOT}"]

[profiles.apart]
write = ["page:{ROOT}"]
delete = ["page:{_id(102)}"]
""")


def _call(d: Daemon, op: str, *, profile: str = "area", **asked: Any) -> dict:
    return d.call(op=op, profile=profile, page_id=PAGE, **asked)


def _edited(fake: FakeNotion, page_id: str = PAGE) -> None:
    fake.page(page_id)["properties"]["title"]["title"] = text("Edited by a person")


def _as_read(fake: FakeNotion, page_id: str, then: Callable[[], object], *, nth: int = 1) -> None:
    """`then` as Notion is asked for the page `page_id` for the `nth` time from now."""
    _as_asked(fake, f"/v1/pages/{page_id}", then, nth=nth)


def _as_asked(fake: FakeNotion, path: str, then: Callable[[], object], *, nth: int = 1) -> None:
    seen = [0]

    def hook() -> None:
        if fake.requests[-1][1].partition("?")[0] == path:
            seen[0] += 1
            if seen[0] == nth:
                then()

    fake.slow("GET", hook)


def _pages_read(d: Daemon) -> list[str]:
    """The pages asked for before the first request that writes."""
    asked = d.since_mark()
    upto = next((n for n, (method, _p) in enumerate(asked) if method != "GET"), len(asked))
    return [p.removeprefix("/v1/pages/") for _m, p in asked[:upto] if p.startswith("/v1/pages/")]


Send = Callable[[], dict]


def _update(d: Daemon) -> Send:
    version = d.version(PAGE)
    return lambda: _call(d, "update_page", expected_version=version,
                         properties={"title": "Ours"})


def _trash(d: Daemon) -> Send:
    version = d.version(PAGE)
    return lambda: _call(d, "trash_page", expected_version=version)


def _back(d: Daemon, first: dict) -> Send:
    assert first["ok"] is True, first
    return lambda: d.revert(first["write_id"], profile="area")


def _restore(d: Daemon) -> Send:
    assert _call(d, "trash_page")["ok"] is True
    return lambda: _call(d, "restore_page")


def _append(d: Daemon) -> Send:
    version = _body_version(d, PAGE)
    return lambda: _call(d, "append_body", markdown="ours", expected_body_version=version)


VERSIONED: dict[str, Callable[[Daemon], Send]] = {
    "update_page": _update,
    "trash_page": _trash,
    "revert of an update_page": lambda d: _back(d, _update(d)()),
    "revert of a trash_page": lambda d: _back(d, _trash(d)()),
}
PLACED: dict[str, Callable[[Daemon], Send]] = {
    **VERSIONED,
    "trash_page of any version": lambda d: lambda: _call(d, "trash_page"),
    "restore_page": _restore,
    "add_comment": lambda d: lambda: _call(d, "add_comment", text="note"),
    "append_body": _append,
    "move_page": lambda d: lambda: _call(d, "move_page", parent={"page_id": _id(100)}),
}


def _assert_unsent(d: Daemon, answer: dict, code: str, state: str = "refused") -> None:
    assert answer.get("code") == code, answer
    assert d.sent() == []
    row = d.writes()[-1]
    assert (row["state"], row["reason"]) == (state, code), row


@AT
@pytest.mark.parametrize("what", VERSIONED)
def test_an_edit_made_while_the_pages_above_are_read_stops_the_write(
    daemon: Daemon, fake: FakeNotion, what: str, link: str
) -> None:
    send = VERSIONED[what](daemon)
    daemon.mark = len(fake.requests)
    _as_read(fake, link, lambda: _edited(fake))

    answer = send()

    _assert_unsent(daemon, answer, "version_conflict")


@AT
@pytest.mark.parametrize("what", PLACED)
def test_a_page_moved_out_of_the_area_while_the_pages_above_are_read_is_not_written(
    daemon: Daemon, fake: FakeNotion, what: str, link: str
) -> None:
    send = PLACED[what](daemon)
    daemon.mark = len(fake.requests)
    _as_read(fake, link, lambda: fake.set_parent(PAGE, OUT))

    answer = send()

    _assert_unsent(daemon, answer, "forbidden")


@AT
@pytest.mark.parametrize("what", ["update_page", "trash_page"])
def test_an_edit_made_while_the_look_before_a_repeat_reads_the_pages_above_stops_it(
    daemon: Daemon, fake: FakeNotion, what: str, link: str
) -> None:
    """The PATCH a 429 refused is not sent again."""
    send = VERSIONED[what](daemon)
    daemon.mark = len(fake.requests)
    _wait_out(fake, "PATCH")
    _as_read(fake, link, lambda: _edited(fake), nth=2)

    answer = send()

    assert answer.get("code") == "version_conflict", answer
    assert len(daemon.sent()) == 1


@AT
def test_a_page_moved_out_while_the_look_before_a_repeat_reads_those_above_is_not_written(
    daemon: Daemon, fake: FakeNotion, link: str
) -> None:
    daemon.mark = len(fake.requests)
    _wait_out(fake, "PATCH")
    _as_read(fake, link, lambda: fake.set_parent(PAGE, OUT), nth=2)

    answer = _call(daemon, "trash_page")

    assert answer.get("code") == "forbidden", answer
    assert len(daemon.sent()) == 1


def test_a_page_moved_within_the_area_meanwhile_is_looked_for_from_where_it_is(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Once more, and the write goes: outside databases it is one collection to Trove."""
    daemon.mark = len(fake.requests)
    _as_read(fake, CLIMB[-1],
             lambda: fake.set_parent(PAGE, {"type": "page_id", "page_id": _id(100)}))

    answer = _call(daemon, "trash_page")

    assert answer["ok"] is True, answer
    assert _pages_read(daemon) == [PAGE, *CLIMB, PAGE, _id(100), PAGE]


def test_a_page_moved_at_every_look_is_not_written(daemon: Daemon, fake: FakeNotion) -> None:
    daemon.mark = len(fake.requests)
    places = [_id(n) for n in (103, 102)]

    def hook() -> None:
        if fake.requests[-1][1] == f"/v1/pages/{_id(100)}":
            places.reverse()
            fake.set_parent(PAGE, {"type": "page_id", "page_id": places[0]})

    fake.slow("GET", hook)

    answer = _call(daemon, "trash_page")

    _assert_unsent(daemon, answer, "notion_error", "failed")
    assert _pages_read(daemon).count(PAGE) == 1 + LOOKS_MAX
    assert "moved" in answer["error"], answer


@pytest.mark.parametrize(("profile", "read"), [("area", [PAGE, *CLIMB, PAGE]), ("pages", [PAGE])])
def test_the_page_is_read_once_more_only_where_one_above_was(
    daemon: Daemon, fake: FakeNotion, profile: str, read: list[str]
) -> None:
    daemon.mark = len(fake.requests)

    answer = _call(daemon, "trash_page", profile=profile)

    assert answer["ok"] is True, answer
    assert _pages_read(daemon) == read


# -- the page another is put under ---------------------------------------------------


MAKES: dict[str, Callable[[Daemon], dict]] = {
    "create_page": lambda d: d.call(op="create_page", profile="area", parent={"page_id": LOW},
                                    properties={"title": "New"}),
    "create_database": lambda d: d.call(op="create_database", profile="area", title="New",
                                        parent={"page_id": LOW}, properties=PROPERTIES),
    "move_page": lambda d: _call(d, "move_page", parent={"page_id": LOW}),
}
PARENT_AT = pytest.mark.parametrize("link", [LOW_CLIMB[0], LOW_CLIMB[4]], ids=["first", "later"])


@PARENT_AT
@pytest.mark.parametrize("what", MAKES)
def test_nothing_goes_under_a_page_moved_out_while_those_above_it_are_read(
    daemon: Daemon, fake: FakeNotion, what: str, link: str
) -> None:
    daemon.mark = len(fake.requests)
    _as_read(fake, link, lambda: fake.set_parent(LOW, OUT))

    answer = MAKES[what](daemon)

    _assert_unsent(daemon, answer, "forbidden")


@PARENT_AT
def test_a_page_moved_while_the_place_it_goes_to_is_looked_at_is_not_moved_again(
    daemon: Daemon, fake: FakeNotion, link: str
) -> None:
    """It stays where the person put it, though the profile holds that place too."""
    there = {"type": "page_id", "page_id": ROOT}
    daemon.mark = len(fake.requests)
    _as_read(fake, link, lambda: fake.set_parent(PAGE, there))

    answer = MAKES["move_page"](daemon)

    _assert_unsent(daemon, answer, "version_conflict")
    assert fake.page(PAGE)["parent"] == there


@PARENT_AT
def test_a_page_moved_out_while_the_place_it_goes_to_is_looked_at_is_refused_by_the_rights(
    daemon: Daemon, fake: FakeNotion, link: str
) -> None:
    """Not told where it is now: the profile holds nothing there."""
    daemon.mark = len(fake.requests)
    _as_read(fake, link, lambda: fake.set_parent(PAGE, OUT))

    answer = MAKES["move_page"](daemon)

    _assert_unsent(daemon, answer, "forbidden")
    assert STRAY not in answer["error"], answer


@pytest.mark.parametrize("what", ["create_page", "create_database"])
def test_the_parent_of_what_is_made_is_read_once_more_after_those_above_it(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    daemon.mark = len(fake.requests)

    answer = MAKES[what](daemon)

    assert answer["ok"] is True, answer
    assert _pages_read(daemon) == [LOW, *LOW_CLIMB, LOW]


def test_a_page_right_under_the_one_the_profile_names_is_read_once(
    daemon: Daemon, fake: FakeNotion
) -> None:
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="create_page", profile="area", parent={"page_id": _id(100)},
                         properties={"title": "New"})

    assert answer["ok"] is True, answer
    assert _pages_read(daemon) == [_id(100)]


# -- the revert of a restore_page, held to the body it left -----------------------------


def _body_reads(d: Daemon) -> list[str]:
    """What was asked for, in order, before the last request that writes: the page, one above
    it, or its body, in two reads."""
    asked = d.since_mark()
    upto = max(n for n, (method, _p) in enumerate(asked) if method != "GET")
    names = {f"/v1/pages/{PAGE}": "page", f"/v1/blocks/{PAGE}": "body",
             f"/v1/blocks/{PAGE}/children": "body",
             **{f"/v1/pages/{pid}": "above" for pid in CLIMB}}
    return [names[p.partition("?")[0]] for m, p in asked[:upto] if m == "GET"]


def _restored(d: Daemon, fake: FakeNotion) -> Send:
    _put(fake, PAGE, [block("paragraph", "p0")])
    send = _back(d, _restore(d)())
    d.mark = len(fake.requests)
    return send


LOOKED = [*["above"] * len(CLIMB), "page", "body", "body", "page"]


@pytest.mark.parametrize("waits", [False, True], ids=["first look", "repeat"])
def test_the_body_a_revert_is_held_to_is_read_after_the_pages_above(
    daemon: Daemon, fake: FakeNotion, waits: bool
) -> None:
    """And the page once more after it: nothing else comes between them and the request."""
    send = _restored(daemon, fake)
    if waits:
        _wait_out(fake, "PATCH")

    answer = send()

    assert answer["ok"] is True, answer
    assert _body_reads(daemon) == ["page", *LOOKED * (2 if waits else 1)]


@AT
@pytest.mark.parametrize("nth", [1, 2], ids=["first look", "repeat"])
def test_a_body_edited_while_the_pages_above_are_read_stops_the_revert(
    daemon: Daemon, fake: FakeNotion, link: str, nth: int
) -> None:
    send = _restored(daemon, fake)
    _wait_out(fake, "PATCH")
    _as_read(fake, link, lambda: _put(fake, PAGE, [block("paragraph", "by a person")]), nth=nth)

    answer = send()

    assert answer.get("code") == "version_conflict", answer
    assert len(daemon.sent()) == nth - 1


@pytest.mark.parametrize("edited", [False, True])
def test_a_page_moved_within_the_area_while_its_body_is_read_is_looked_at_whole_again(
    daemon: Daemon, fake: FakeNotion, edited: bool
) -> None:
    """Its body too, which may be edited while those above its new place are read."""
    send = _restored(daemon, fake)
    seen: list[str] = []

    def hook() -> None:
        seen.append(fake.requests[-1][1].partition("?")[0])
        if seen[-1] == f"/v1/blocks/{PAGE}/children" and seen.count(seen[-1]) == 1:
            fake.set_parent(PAGE, {"type": "page_id", "page_id": _id(102)})
        if edited and seen[-1] == f"/v1/pages/{_id(102)}" and seen.count(seen[-1]) == 2:
            _put(fake, PAGE, [block("paragraph", "by a person")])

    fake.slow("GET", hook)

    answer = send()

    assert answer.get("code") == ("version_conflict" if edited else None), answer
    assert len(daemon.sent()) == (0 if edited else 1)


def test_the_look_before_a_repeat_goes_up_from_where_the_last_one_found_the_page(
    daemon: Daemon, fake: FakeNotion
) -> None:
    send = _restored(daemon, fake)
    for _time in range(2):
        _wait_out(fake, "PATCH")
    # As its body is read before the first repeat: that look finds it under another page, and
    # is taken whole.
    _as_asked(fake, f"/v1/blocks/{PAGE}/children",
              lambda: fake.set_parent(PAGE, {"type": "page_id", "page_id": _id(100)}), nth=2)

    answer = send()

    assert answer["ok"] is True, answer
    asked = [(m, p.removeprefix("/v1/pages/")) for m, p in daemon.since_mark()]
    first, second, third = [n for n, (method, _p) in enumerate(asked) if method == "PATCH"]
    assert ("GET", CLIMB[0]) in asked[first:second]
    assert ("GET", CLIMB[0]) not in asked[second:third]


# -- the level of what a block holds, asked for after the body is read -------------------


def _deletes(d: Daemon, fake: FakeNotion, profile: str = "two") -> tuple[dict, Send]:
    """A block that holds a page of its own, and what sends its delete by a profile that holds
    `write` with no page read, and `delete` by one named above (`two`)."""
    holder = block("toggle", "holder", children=[_own("child_page")])
    _put(fake, PAGE, [block("paragraph", "p0"), holder])
    version = _body_version(d, PAGE)
    d.mark = len(fake.requests)
    return holder, lambda: _call(d, "delete_blocks", profile=profile, block_ids=[holder["id"]],
                                 expected_body_version=version)


@AT
def test_a_block_edited_while_the_pages_above_are_read_for_its_level_stays(
    daemon: Daemon, fake: FakeNotion, link: str
) -> None:
    holder, send = _deletes(daemon, fake)
    added = block("paragraph", "by a person")
    _as_read(fake, link, lambda: fake.put_children(
        holder["id"], [*holder["children"], added]))

    answer = send()

    assert answer.get("code") == "version_conflict", answer
    assert fake.deletes() == []


@AT
def test_a_page_moved_out_while_those_above_are_read_for_the_level_of_a_block_keeps_it(
    daemon: Daemon, fake: FakeNotion, link: str
) -> None:
    _holder, send = _deletes(daemon, fake)
    _as_read(fake, link, lambda: fake.set_parent(PAGE, OUT))

    answer = send()

    assert answer.get("code") == "forbidden", answer
    assert fake.deletes() == []


# The page, with those above it for `write`, and the page after them; the body, in three; those
# above for `delete`; the look: the page, those above it, each once whatever the levels, the
# page, the body; the page once more; the DELETE.
WEIGHED = {"two": 1 + 3 + 4 + (2 + 4 + 3) + 1 + 1, "both": 6 + 3 + 4 + (2 + 4 + 3) + 1 + 1,
           "apart": 6 + 3 + 4 + (2 + 4 + 3) + 1 + 1}


@pytest.mark.parametrize("profile", WEIGHED)
def test_a_delete_is_weighed_by_what_it_asks_for(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    """Refused before anything is sent where the time is short of one request, not ended with
    every block left; with time for all of them it goes."""
    holder, send = _deletes(daemon, fake, profile)
    clock = priced(monkeypatch, WEIGHED[profile] - 1)

    def passes() -> None:
        clock.now += 1

    fake.slow("GET", passes)
    fake.slow("DELETE", passes)

    short = send()

    assert short.get("code") == "body_too_large", short
    assert "to read where the page is, the pages above it with it, and the page and its body " \
        "again after them;" in short["error"], short
    assert fake.deletes() == []

    monkeypatch.setattr(write_protocol, "CALL_SECONDS_MAX", WEIGHED[profile])
    daemon.mark = len(fake.requests)

    answer = send()

    assert answer["ok"] is True, answer
    assert fake.deletes() == [holder["id"]]
    assert len(daemon.requests()) == WEIGHED[profile]


@pytest.mark.parametrize("profile", ["both", "apart"])
def test_the_level_a_block_needs_is_the_first_refused_by_the_look(
    daemon: Daemon, fake: FakeNotion, profile: str
) -> None:
    """Of a page moved where the profile holds neither."""
    _holder, send = _deletes(daemon, fake, profile)
    _as_asked(fake, f"/v1/pages/{CLIMB[0]}", lambda: fake.set_parent(PAGE, OUT), nth=2)

    answer = send()

    assert answer.get("code") == "forbidden" and "no delete on" in answer["error"], answer
    assert fake.deletes() == []


# The page moved as those above it are read for `delete`, which `apart` holds from `_id(102)`
# down and `write` from the top: by the level it is then held at no more.
LACKING = {"delete": CLIMB[0], "write": _id(101)}


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("level", LACKING)
@pytest.mark.parametrize("what", ["delete_blocks", "its revert"])
def test_the_level_the_profile_lacks_is_the_one_named(
    daemon: Daemon, fake: FakeNotion, what: str, level: str, dry_run: bool
) -> None:
    holder, _send = _deletes(daemon, fake, "apart")
    asked: dict[str, Any] = {"op": "delete_blocks", "page_id": PAGE, "block_ids": [holder["id"]],
                             "expected_body_version": _body_version(daemon, PAGE)}
    if what == "its revert":
        gone = daemon.call(profile="apart", **asked)
        assert gone["ok"] is True, gone
        asked = {"op": "revert", "write_id": gone["write_id"]}
    daemon.mark = len(fake.requests)
    _as_read(fake, CLIMB[0], lambda: fake.set_parent(LACKING[level], OUT), nth=2)

    answer = daemon.call(profile="apart", dry_run=dry_run, **asked)

    assert answer.get("code") == "forbidden", answer
    assert f"has no {level} on page {PAGE}" in answer["error"], answer
    named = [each for each in LEVELS if f"takes level {each}" in answer["error"]]
    assert named == [level], answer
    assert daemon.sent() == []


def test_a_block_that_stays_as_it_was_goes_to_the_trash(
    daemon: Daemon, fake: FakeNotion
) -> None:
    holder, send = _deletes(daemon, fake)

    answer = send()

    assert answer["ok"] is True, answer
    assert fake.deletes() == [holder["id"]]


def _brings_back(d: Daemon, fake: FakeNotion) -> tuple[str, Send]:
    """The block of `_deletes` in the trash, and what sends the revert that takes it out."""
    holder, send = _deletes(d, fake)
    gone = send()
    assert gone["ok"] is True, gone
    d.mark = len(fake.requests)
    return holder["id"], lambda: d.revert(gone["write_id"], profile="two")


def _stands(fake: FakeNotion, block_id: str) -> bool:
    return block_id in [b["id"] for b in fake._children[PAGE]]


READ_BEFORE_IT = {**{f"the page above, {n}": f"/v1/pages/{pid}" for n, pid in enumerate(CLIMB, 1)},
                  "the body": f"/v1/blocks/{PAGE}/children"}


@pytest.mark.parametrize("read", READ_BEFORE_IT)
def test_a_page_moved_out_before_its_block_comes_back_keeps_it_in_the_trash(
    daemon: Daemon, fake: FakeNotion, read: str
) -> None:
    block_id, send = _brings_back(daemon, fake)
    _as_asked(fake, READ_BEFORE_IT[read], lambda: fake.set_parent(PAGE, OUT))

    answer = send()

    _assert_unsent(daemon, answer, "forbidden", "failed")
    assert not _stands(fake, block_id)


def test_the_page_is_looked_at_twice_more_before_its_block_comes_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """After the body, at both levels, and by itself after the block is read: nothing moved."""
    block_id, send = _brings_back(daemon, fake)

    answer = send()

    assert answer["ok"] is True, answer
    assert _stands(fake, block_id)
    assert _pages_read(daemon) == [PAGE, *CLIMB, PAGE, *CLIMB, PAGE, PAGE]


def test_a_block_comes_back_by_one_right_with_no_page_above_read(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Nor is one for the level: the page alone is read again, right before the request."""
    _block_id, _send = _brings_back(daemon, fake)

    answer = daemon.revert(daemon.writes()[-1]["id"], profile="pages")

    assert answer["ok"] is True, answer
    assert _pages_read(daemon) == [PAGE, PAGE]
