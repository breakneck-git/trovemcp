"""The start and the format of a numbered list set in Notion are an edit of the body: they
move `body_version`, so a write by a version read before is refused, before its first
request and before one sent again. No write of Trove gives either, and once gone neither
is put back. Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import _append
from test_body import block, other
from test_read_body import _put
from test_replace_body import _replace
from test_write_body_whole import COUNTED

from trove import body
from trove.body import render

SET = {"list_start_index": 5, "list_format": "letters"}


def items(**first: Any) -> list[dict]:
    return [block("paragraph", "head"), block("numbered_list_item", "one", **first),
            block("numbered_list_item", "two")]


def held(fake: FakeNotion, block_id: str) -> dict:
    (found,) = [b for b in fake._children[P1] if b["id"] == block_id]
    return found["numbered_list_item"]


def write(daemon: Daemon, op: str, version: str, **asked: Any) -> dict:
    return daemon.call(op=op, profile="wide", page_id=P1, expected_body_version=version, **asked)


# -- the version -----------------------------------------------------------------


@pytest.mark.parametrize("nested", [False, True], ids=["top", "nested"])
@pytest.mark.parametrize("first", COUNTED)
def test_the_start_and_the_format_of_a_list_move_the_version(first: dict, nested: bool) -> None:
    def version(**fields: Any) -> str:
        made = items(**fields)
        return render([block("quote", "q", children=made)] if nested else made).version

    assert version(**first) != version()
    assert version(**SET) not in (version(**first), version())


@pytest.mark.parametrize("nested", [False, True], ids=["top", "nested"])
def test_a_body_tells_its_version_were_its_lists_usual(nested: bool) -> None:
    def made(**fields: Any) -> list[dict]:
        return [block("quote", "q", children=items(**fields))] if nested else items(**fields)

    assert render(made(**SET)).uncounted == render(made()).version
    assert render(made()).uncounted is None


def test_the_version_of_a_body_with_no_such_list_is_what_it_was() -> None:
    """Versions are kept by callers and in the journal: this one was reckoned before the
    number of a list was in any."""
    usual = "abd4ad2dcc4e574e3b3ec777223f8b9b5ed166affbffa024ab2182371af8be5c"
    for fields in ({}, {"list_start_index": 1, "list_format": "numbers"},
                   {"list_start_index": None, "list_format": None}, {"list_format": ""}):
        assert render([
            block("heading_1", "T", is_toggleable=False),
            block("bulleted_list_item", "a", children=items(**fields)),
            block("to_do", "t", checked=True),
            block("code", "x = 1", language="python", caption=[]),
            block("numbered_list_item", "last", **fields),
            other("divider"),
        ]).version == usual, fields


# -- a write by the version read before the number was set -------------------------


WRITES: list[tuple[str, dict]] = [
    ("append_body", {"markdown": "1. three"}),
    ("replace_body", {"markdown": "new"}),
    ("update_block", {"markdown": "1. ONE"}),
    ("delete_blocks", {}),
    ("apply_template_destructive", {"template": "default"}),
]


def named(op: str, asked: dict, stood: list[dict]) -> dict:
    """`asked` with the blocks the write names: the items of the list."""
    return {**asked, **({"block_id": stood[1]["id"]} if op == "update_block" else {}),
            **({"block_ids": [b["id"] for b in stood[1:]]} if op == "delete_blocks" else {})}


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(("op", "asked"), WRITES, ids=[op for op, _ in WRITES])
def test_a_write_by_the_version_read_before_the_number_was_set_is_refused(
    daemon: Daemon, fake: FakeNotion, op: str, asked: dict, dry_run: bool
) -> None:
    stood = items()
    _put(fake, P1, stood)
    version = daemon.read_ok()["body_version"]
    held(fake, stood[1]["id"]).update(SET)
    daemon.mark = len(fake.requests)

    answer = write(daemon, op, version, dry_run=dry_run, **named(op, asked, stood))

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert "the body is as it was" in answer["error"], answer
    assert daemon.sent() == []
    assert SET.items() <= held(fake, stood[1]["id"]).items()


@pytest.mark.parametrize(("op", "method"), [
    ("replace_body", "PATCH"), ("replace_body", "DELETE"), ("delete_blocks", "DELETE"),
    ("apply_template_destructive", "PATCH"), ("revert", "PATCH"), ("revert", "DELETE")])
def test_a_number_set_while_an_erasing_write_waits_after_a_429_is_not_erased(
    daemon: Daemon, fake: FakeNotion, op: str, method: str
) -> None:
    stood = items()
    _put(fake, P1, stood)
    ask = named(op, dict(WRITES).get(op, {}), stood)
    if op == "revert":
        done = _replace(daemon, "head\n\n1. one\n\n1. two")
        assert done["ok"] is True, done
        ask["write_id"] = done["write_id"]
    first = fake._children[P1][1]["id"]
    version = daemon.read_ok()["body_version"]
    fake.fail(r"^/v1/(blocks|pages)/", 429, 1, retry_after="0", method=method,
              then=lambda: held(fake, first).update(SET))

    answer = daemon.revert(ask["write_id"]) if op == "revert" else write(
        daemon, op, version, **ask)

    assert answer["ok"] is False, answer
    assert answer["code"] in ("version_conflict", "partial_write"), answer
    assert SET.items() <= held(fake, first).items()  # it stands on the page


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("nested", [False, True], ids=["top", "nested"])
@pytest.mark.parametrize("of", [_append, _replace], ids=["append_body", "replace_body"])
def test_a_revert_does_not_erase_a_number_set_since(
    daemon: Daemon, fake: FakeNotion, of: Callable[..., dict], nested: bool, dry_run: bool
) -> None:
    _put(fake, P1, [block("paragraph", "old")])
    done = of(daemon, "- top\n\n  1. x\n" if nested else "1. x\n")
    last = fake._children[P1][-1]
    item = fake._children[last["id"]][0] if nested else last
    item["numbered_list_item"]["list_start_index"] = 5
    daemon.mark = len(fake.requests)

    back = daemon.revert(done["write_id"], dry_run=dry_run)

    assert back["ok"] is False and back["code"] == "version_conflict", back
    assert daemon.sent() == []
    # The number as it was: the body is the one the write left again.
    item["numbered_list_item"]["list_start_index"] = 1
    assert daemon.revert(done["write_id"])["ok"] is True


# -- writes on a page that holds such a list ---------------------------------------


@pytest.mark.parametrize("first", COUNTED)
def test_an_update_of_the_first_item_leaves_the_version_the_next_read_gives(
    daemon: Daemon, fake: FakeNotion, first: dict
) -> None:
    stood = items(**first)
    _put(fake, P1, stood)
    before = daemon.read_ok()

    done = write(daemon, "update_block", before["body_version"], block_id=stood[1]["id"],
                 markdown="1. ONE")

    assert done["ok"] is True and "warning" not in done, done
    assert done["body_version"] == daemon.read_ok()["body_version"]
    assert first.items() <= held(fake, stood[1]["id"]).items()
    back = daemon.revert(done["write_id"])
    assert back["ok"] is True, back
    assert daemon.read_ok()["body_version"] == before["body_version"]


def test_a_number_set_during_an_update_of_the_item_is_said_and_not_undone(
    daemon: Daemon, fake: FakeNotion
) -> None:
    stood = items()
    _put(fake, P1, stood)
    fake.on_update(lambda b: b["numbered_list_item"].update(SET))

    done = write(daemon, "update_block", daemon.read_ok()["body_version"],
                 block_id=stood[1]["id"], markdown="1. ONE")

    assert done["ok"] is True and done["body_version"] is None, done
    assert "someone edited it meanwhile" in done["warning"], done
    back = daemon.revert(done["write_id"])
    assert back["ok"] is False and back["code"] == "version_conflict", back
    assert SET.items() <= held(fake, stood[1]["id"]).items()


@pytest.mark.parametrize("first", COUNTED)
def test_a_delete_of_the_first_item_leaves_the_version_the_next_read_gives(
    daemon: Daemon, fake: FakeNotion, first: dict
) -> None:
    """The number is the item's own: the next one does not take it."""
    stood = items(**first)
    _put(fake, P1, stood)

    done = write(daemon, "delete_blocks", daemon.read_ok()["body_version"],
                 block_ids=[stood[1]["id"]])

    assert done["ok"] is True, done
    left = daemon.read_ok()
    assert done["body_version"] == left["body_version"]
    assert left["lossless"] is True, left


@pytest.mark.parametrize("first", COUNTED)
def test_a_delete_of_the_list_and_its_revert_keep_the_number(
    daemon: Daemon, fake: FakeNotion, first: dict
) -> None:
    stood = items(**first)
    _put(fake, P1, stood)
    before = daemon.read_ok()["body_version"]
    done = write(daemon, "delete_blocks", before, block_ids=[b["id"] for b in stood[1:]])
    assert done["ok"] is True, done

    back = daemon.revert(done["write_id"])

    assert back["ok"] is True, back
    assert daemon.read_ok()["body_version"] == before


# -- rows written before the number was in the version -------------------------------


@pytest.mark.parametrize("op", ["append_body", "update_block", "delete_blocks"])
def test_the_revert_of_a_write_an_earlier_version_made_waits_for_the_list_from_1(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Its row holds the version of the body with the list as usual: whether the number
    was there then is not known."""
    stood = [*items(**SET), block("paragraph", "last")]
    _put(fake, P1, stood)
    asked = {"append_body": {"markdown": "tail"},
             "update_block": {"block_id": stood[3]["id"], "markdown": "LAST"},
             "delete_blocks": {"block_ids": [stood[3]["id"]]}}[op]
    with monkeypatch.context() as earlier:
        earlier.setattr(body, "_counted", lambda _block: False)
        done = write(daemon, op, daemon.read_ok()["body_version"], **asked)
    assert done["ok"] is True, done
    daemon.mark = len(fake.requests)

    back = daemon.revert(done["write_id"])

    assert back["ok"] is False and back["code"] == "version_conflict", back
    assert "but for where a numbered list starts or what it is counted in, the body is as it " \
        "was" in back["error"], back
    assert "set the list to start at 1 in numbers in Notion, call again, and set it back" \
        in back["error"], back
    assert daemon.sent() == []
    held(fake, stood[1]["id"]).update(list_start_index=1, list_format="numbers")
    assert daemon.revert(done["write_id"])["ok"] is True
