"""A write to a page of a collection takes the profile's level where Notion has
the page now, not where Trove last held it: a page moved to another collection
since the last pass is written only by a profile that holds that one.

The daemon is the one of `test_write_move`. Every id, name and value is invented.
"""

from __future__ import annotations

from typing import Any

import pytest
from fake_notion import FakeNotion
from test_write_daemon import DS_OTHER, P2, Daemon, fake  # noqa: F401 - fixtures
from test_write_move import FOLDER, daemon, short_dir  # noqa: F401 - fixtures

MOVED = {"type": "data_source_id", "data_source_id": DS_OTHER}


def _body_version(d: Daemon, pid: str = P2) -> str:
    answer = d.call(op="read_body", page_id=pid)
    assert answer["ok"] is True, answer
    version: str = answer["body_version"]
    return version


def _asked(d: Daemon, op: str, pid: str = P2) -> dict[str, Any]:
    if op == "trash_page":
        return {}
    if op == "update_page":
        return {"expected_version": d.version(P2), "properties": {"Amount": 7}}
    if op in ("append_body", "replace_body"):
        return {"markdown": "new", "expected_body_version": _body_version(d, pid)}
    if op == "add_comment":
        return {"text": "note"}
    if op == "apply_template":
        return {"template": "default"}
    raise AssertionError(op)


def _sent(d: Daemon, fake: FakeNotion) -> list[tuple[str, str]]:  # noqa: F811
    return [(m, p) for m, p, _b, _h in fake.requests[d.mark:] if m != "GET"]


@pytest.mark.parametrize("op", ["trash_page", "update_page", "append_body", "replace_body",
                                "add_comment", "apply_template"])
def test_a_page_moved_to_a_collection_the_profile_does_not_hold_is_not_written(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    asked = _asked(daemon, op)
    fake.set_parent(P2, MOVED)
    daemon.mark = len(fake.requests)

    answer = daemon.call(op=op, profile="old_only", page_id=P2, **asked)

    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    assert _sent(daemon, fake) == []
    assert daemon.writes()[-1]["state"] == "refused"


def test_a_revert_of_a_page_moved_since_to_a_collection_not_held_is_not_written(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    done = daemon.call(op="append_body", profile="old_only", page_id=P2, markdown="new",
                       expected_body_version=_body_version(daemon))
    assert done["ok"] is True, done
    fake.set_parent(P2, MOVED)
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="revert", profile="old_only", write_id=done["write_id"])

    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    assert _sent(daemon, fake) == []


@pytest.mark.parametrize("op", ["trash_page", "update_page", "append_body", "replace_body",
                                "add_comment", "apply_template"])
def test_a_page_moved_to_a_collection_the_profile_holds_waits_for_the_sync(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    asked = _asked(daemon, op)
    fake.set_parent(P2, MOVED)
    daemon.mark = len(fake.requests)

    answer = daemon.call(op=op, profile="mover", page_id=P2, **asked)

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert "wait for the sync" in answer["error"]
    assert _sent(daemon, fake) == []


def test_a_page_where_trove_holds_it_takes_one_read_of_the_page(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    answer = daemon.call(op="trash_page", profile="old_only", page_id=P2)

    assert answer["ok"] is True, answer
    reads = [p for m, p, _b, _h in fake.requests[daemon.mark:]
             if m == "GET" and p == f"/v1/pages/{P2}"]
    assert len(reads) == 1


LOOSE_OPS = ["trash_page", "append_body", "replace_body", "add_comment"]


@pytest.mark.parametrize("op", LOOSE_OPS)
def test_a_page_outside_databases_moved_to_a_collection_not_held_is_not_written(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    """A profile that holds `pages` whole reads no chain of parents: the page is
    read all the same, to see that it is still outside databases."""
    asked = _asked(daemon, op, FOLDER)
    fake.set_parent(FOLDER, MOVED)
    daemon.mark = len(fake.requests)

    answer = daemon.call(op=op, profile="old_and_pages", page_id=FOLDER, **asked)

    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    assert _sent(daemon, fake) == []


@pytest.mark.parametrize("op", LOOSE_OPS)
def test_a_page_outside_databases_moved_to_a_collection_held_waits_for_the_sync(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    asked = _asked(daemon, op, FOLDER)
    fake.set_parent(FOLDER, MOVED)
    daemon.mark = len(fake.requests)

    answer = daemon.call(op=op, profile="mover", page_id=FOLDER, **asked)

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert "wait for the sync" in answer["error"]
    assert _sent(daemon, fake) == []


@pytest.mark.parametrize("profile", ["old_and_pages", "folder_only"])
def test_a_page_outside_databases_takes_one_read_of_the_page(
    daemon: Daemon, fake: FakeNotion, profile: str  # noqa: F811
) -> None:
    """Whether the profile holds `pages` whole or the page by its id, the page is
    read once: the read of its place is the one the trash takes."""
    daemon.profiles_path.write_text(daemon.profiles_path.read_text() + f"""
[profiles.folder_only]
admin = ["page:{FOLDER}"]
""")
    answer = daemon.call(op="trash_page", profile=profile, page_id=FOLDER)

    assert answer["ok"] is True, answer
    reads = [p for m, p, _b, _h in fake.requests[daemon.mark:]
             if m == "GET" and p == f"/v1/pages/{FOLDER}"]
    assert len(reads) == 1


def test_a_profile_without_the_collection_trove_holds_is_refused_before_any_read(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """The page is written only where Trove holds it: a profile that holds nothing
    there is refused without asking Notion where the page is."""
    answer = daemon.call(op="trash_page", profile="new_only", page_id=P2)

    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    assert fake.requests[daemon.mark:] == []
