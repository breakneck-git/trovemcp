"""The level `comment` of a profile: it comments and changes nothing else.
`write` and `admin` include it, `delete` does not. The daemon decides through
its socket; the server offers the tools by the same file. Notion is the fake on
127.0.0.1; every id, name and text is invented.
"""

from __future__ import annotations

import subprocess
import sys
from typing import Any

import pytest
from fake_notion import FakeNotion
from mcp import types
from test_server_write import READ_TOOLS, Session, _config, _session
from test_write_daemon import O21, P1, PROFILES, Daemon

from trove.errors import ConfigInvalid
from trove.profiles import LEVELS, Profile, parse

LEVELLED = PROFILES + """
[profiles.commenter]
comment = ["*"]

[profiles.narrow]
comment = ["example_db"]

[profiles.writer]
write = ["example_db"]

[profiles.owner]
admin = ["example_db"]

[profiles.cleaner]
delete = ["example_db"]
"""


@pytest.fixture
def levelled(daemon: Daemon) -> Daemon:
    daemon.profiles_path.write_text(LEVELLED)
    return daemon


def _comment(d: Daemon, profile: str, page_id: str = P1, **extra: object) -> dict:
    return d.call(op="add_comment", profile=profile, page_id=page_id, text="a note", **extra)


# -- a. comment without write ------------------------------------------------------


def test_a_comment_profile_comments(levelled: Daemon, fake: FakeNotion) -> None:
    answer = _comment(levelled, "commenter")

    assert answer["ok"] is True, answer
    assert len(fake.comments()) == 1


def test_a_comment_profile_is_refused_update_page_by_the_daemon(
    levelled: Daemon, fake: FakeNotion
) -> None:
    before = levelled.props(P1)

    answer = levelled.call(profile="commenter", page_id=P1,
                           expected_version=levelled.version(P1), properties={"Amount": 7})

    assert answer["code"] == "forbidden", answer
    assert "write" in answer["error"]
    assert levelled.props(P1) == before
    assert not [r for r in fake.requests if r[0] == "PATCH"]


def test_a_comment_profile_is_refused_create_page_by_the_daemon(
    levelled: Daemon, fake: FakeNotion
) -> None:
    answer = levelled.call(op="create_page", profile="commenter",
                           parent={"collection": "example_db"},
                           properties={"Name": "Fresh"}, idempotency_key="k-1")

    assert answer["code"] == "forbidden", answer
    assert fake.posts() == []


def test_a_comment_profile_is_refused_the_trash(levelled: Daemon, fake: FakeNotion) -> None:
    answer = levelled.call(op="trash_page", profile="commenter", page_id=P1)

    assert answer["code"] == "forbidden", answer


# -- b, c, d. which levels include comment --------------------------------------------


@pytest.mark.parametrize("profile", ["writer", "owner"])
def test_write_and_admin_comment_where_they_hold(
    levelled: Daemon, fake: FakeNotion, profile: str
) -> None:
    answer = _comment(levelled, profile)

    assert answer["ok"] is True, answer


def test_delete_does_not_comment(levelled: Daemon, fake: FakeNotion) -> None:
    answer = _comment(levelled, "cleaner")

    assert answer["code"] == "forbidden", answer
    assert "comment" in answer["error"]
    assert fake.comments() == []


def test_comment_on_a_collection_is_not_comment_elsewhere(
    levelled: Daemon, fake: FakeNotion
) -> None:
    answer = _comment(levelled, "narrow", O21)

    assert answer["code"] == "forbidden", answer
    assert fake.comments() == []


# -- e. a reply is checked by the page of its discussion ----------------------------


def test_a_reply_at_level_comment_goes_into_the_discussion(
    levelled: Daemon, fake: FakeNotion
) -> None:
    first = _comment(levelled, "narrow")

    answer = _comment(levelled, "narrow", discussion_id=first["discussion_id"])

    assert answer["ok"] is True, answer
    assert len(fake.comments()) == 2


def test_a_reply_on_a_page_outside_the_profile_is_refused(
    levelled: Daemon, fake: FakeNotion
) -> None:
    there = _comment(levelled, "commenter", O21)
    assert there["ok"] is True, there

    answer = _comment(levelled, "narrow", O21, discussion_id=there["discussion_id"])

    assert answer["code"] == "forbidden", answer
    assert len(fake.comments()) == 1


# -- f. the file ------------------------------------------------------------------


def test_the_key_comment_is_read() -> None:
    (profile,) = parse('[profiles.p]\ncomment = ["example_db"]\n', {"example_db"}, "p.toml").values()

    assert profile.comment == ("example_db",)
    assert profile.covers("comment", "example_db")
    assert not profile.covers("write", "example_db")


def test_an_unknown_key_names_comment_among_the_known() -> None:
    with pytest.raises(ConfigInvalid) as caught:
        parse('[profiles.p]\ncoment = ["example_db"]\n', {"example_db"}, "p.toml")

    assert "'coment'" in caught.value.reason
    for level in ("comment", "write", "delete", "admin"):
        assert level in caught.value.reason


@pytest.mark.parametrize("held, includes", [
    ("comment", {"comment"}),
    ("write", {"comment", "write"}),
    ("delete", {"delete"}),
    ("admin", {"comment", "write", "delete", "admin"}),
])
def test_the_levels_a_level_includes(held: str, includes: set[str]) -> None:
    held_on: dict[str, Any] = {held: ("example_db",)}
    profile = Profile(name="p", **held_on)

    assert {level for level in LEVELS if profile.covers(level, "example_db")} == includes


# -- g. tools/list ----------------------------------------------------------------


def test_a_comment_profile_is_offered_add_comment_and_no_other_write(levelled: Daemon) -> None:
    async def body(s: Session) -> dict[str, types.Tool]:
        return await s.tools()

    tools = _session(_config(levelled), body, TROVE_PROFILE="commenter")

    assert set(tools) == READ_TOOLS | {"add_comment"}


# -- the tables checked when the daemon is imported ---------------------------------


def _import_with(patch: str) -> subprocess.CompletedProcess[str]:
    """Import the daemon's writes in a fresh interpreter after `patch` changed
    the profile file's tables."""
    code = f"import trove.profiles as p\n{patch}\nimport trove.sync.writes\n"
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False,
                          timeout=60)


def test_the_tables_as_they_are_import() -> None:
    done = _import_with("")

    assert done.returncode == 0, done.stderr


def test_an_operation_without_a_level_stops_the_import() -> None:
    done = _import_with("p.OP_LEVEL = {k: v for k, v in p.OP_LEVEL.items() if k != 'list_views'}")

    assert done.returncode != 0
    assert "operations and their levels differ: ['list_views']" in done.stderr


def test_a_level_offered_revert_without_a_reverse_stops_the_import() -> None:
    done = _import_with("p.REVERT_LEVELS = ('comment', 'write', 'delete', 'admin')")

    assert done.returncode != 0
    assert "the levels with a reverse and REVERT_LEVELS differ: ['comment']" in done.stderr


def test_a_level_with_a_reverse_not_offered_revert_stops_the_import() -> None:
    done = _import_with("p.REVERT_LEVELS = ('write', 'admin')")

    assert done.returncode != 0
    assert "differ: ['delete']" in done.stderr


def test_reverses_whose_own_levels_miss_one_offered_revert_stop_the_import() -> None:
    # Revert decides by the level of the reverse it carries out: keys of every
    # level are not enough when no reverse is of one of them. A move, its own
    # reverse, is taken to another level for it.
    done = _import_with("import trove.sync.writes_admin as a\n"
                        "a.REVERSE = {'update_schema': 'update_page'}\n"
                        "p.OP_LEVEL = {**p.OP_LEVEL, 'move_page': 'write'}")

    assert done.returncode != 0
    assert "the levels with a reverse and REVERT_LEVELS differ: ['admin']" in done.stderr


def test_a_block_that_is_a_page_or_a_database_without_a_level_stops_the_import() -> None:
    done = _import_with("p.TRASH_LEVEL = {'child_page': 'delete'}")

    assert done.returncode != 0
    assert "TRASH_LEVEL differ: ['child_database']" in done.stderr
