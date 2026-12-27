"""The icon and the cover of a database: Notion sets them and never removes them.

PATCH /v1/databases takes an icon or a cover object, never null (API reference,
update-database, API 2026-03-11): a write that would empty one is refused before
Notion, and a write that puts one on a database that had none cannot be reverted,
which its answer says before the revert is asked. Every id, name and value is
invented.
"""

from __future__ import annotations

import pytest
from daemon import Daemon
from fake_notion import FakeNotion
from support import NOTION_VERSION
from test_write_admin import DB_MAIN, admin_daemon, db_patches  # noqa: F401 - fixtures

from trove.notion import NotionClient, NotionHTTPError

EMOJI = {"type": "emoji", "emoji": "🗂"}
COVER = {"type": "external", "external": {"url": "https://example.com/c.png"}}
NEVER = [{"type": "text", "text": {"content": "Never"}}]


def update(d: Daemon, **request: object) -> dict:
    return d.call(op="update_database", profile="owner", collection="example_db", **request)


@pytest.mark.parametrize("request_", [
    {"clear": ["icon"]},
    {"clear": ["cover"]},
    {"clear": ["icon", "cover"], "title": "Kept"},
    {"icon": None},
    {"cover": None},
])
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_database_icon_or_cover_is_not_removed(
    daemon: Daemon, fake: FakeNotion, request_: dict, dry_run: bool
) -> None:
    fake.database(DB_MAIN).update(icon=EMOJI, cover=COVER)

    answer = update(daemon, dry_run=dry_run, **request_)

    assert answer["code"] == "api_unsupported", answer
    assert "removed" in answer["error"] and "Notion interface" in answer["error"]
    assert db_patches(fake) == []
    assert fake.database(DB_MAIN)["icon"] == EMOJI
    assert fake.database(DB_MAIN)["cover"] == COVER


@pytest.mark.parametrize(("request_", "says"), [
    ({"cover": "example.com/c.png"}, "cover must be the URL of an image"),
    ({}, "nothing to write: give"),
])
def test_a_refusal_of_update_database_does_not_send_to_a_null_or_a_clear(
    daemon: Daemon, fake: FakeNotion, request_: dict, says: str
) -> None:
    """Notion removes no icon or cover of a database: no refusal offers a way to."""
    answer = update(daemon, **request_)

    assert answer["code"] == "invalid_value", answer
    assert says in answer["error"]
    assert "null" not in answer["error"] and "clear" not in answer["error"]


@pytest.mark.parametrize("op", ["trash_database", "restore_database"])
def test_only_update_database_says_whether_it_is_revertible(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    """A trash, a restore and a revert of a database touch no icon or cover: they
    always come back, and their answers do not say so."""
    if op == "restore_database":
        fake.database(DB_MAIN)["in_trash"] = True
    for dry_run in (True, False):
        answer = daemon.call(op=op, profile="owner", collection="example_db",
                             dry_run=dry_run)
        assert answer["ok"] is True and "revertible" not in answer, answer

    back = daemon.call(op="revert", profile="owner", write_id=answer["write_id"])
    assert back["ok"] is True and "revertible" not in back, back


def test_notion_refuses_a_null_icon_or_cover_of_a_database(fake: FakeNotion) -> None:
    client = NotionClient("secret-xyz", version=NOTION_VERSION, base_url=fake.base_url)
    fake.database(DB_MAIN)["icon"] = EMOJI

    for key in ("icon", "cover"):
        with pytest.raises(NotionHTTPError) as caught:
            client.patch_database(DB_MAIN, {"title": NEVER, key: None})
        assert (caught.value.status, caught.value.code) == (400, "validation_error")
        assert f"body.{key} should be an object or undefined" in str(caught.value.message)

    assert fake.database(DB_MAIN)["icon"] == EMOJI
    assert "Never" not in str(fake.database(DB_MAIN)["title"])


@pytest.mark.parametrize("request_", [
    {"icon": "🌱"},
    {"cover": "https://example.com/new.png"},
    {"icon": "🌱", "title": "New"},
])
def test_a_write_that_puts_an_icon_or_a_cover_where_none_was_says_it_is_not_revertible(
    daemon: Daemon, fake: FakeNotion, request_: dict
) -> None:
    dry = update(daemon, dry_run=True, **request_)
    assert dry["ok"] is True and dry["revertible"] is False, dry

    answer = update(daemon, **request_)
    assert answer["ok"] is True and answer["revertible"] is False, answer
    patched = len(db_patches(fake))

    back = daemon.call(op="revert", profile="owner", write_id=answer["write_id"])

    assert back["code"] == "invalid_value", back
    assert "Notion interface" in back["error"]
    assert ("give title back by update_database" in back["error"]) is ("title" in request_)
    assert len(db_patches(fake)) == patched
    database = fake.database(DB_MAIN)
    assert database["icon"] is not None or database["cover"] is not None


def test_a_write_that_replaces_a_cover_notion_hosts_says_it_is_not_revertible(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.database(DB_MAIN).update(icon=EMOJI, cover={
        "type": "file", "file": {"url": "https://files.example.com/c.png?sig=1",
                                 "expiry_time": "2026-01-01T00:00:00.000Z"}})

    answer = update(daemon, cover="https://example.com/new.png")

    assert answer["ok"] is True and answer["revertible"] is False, answer
    back = daemon.call(op="revert", profile="owner", write_id=answer["write_id"])
    assert back["code"] == "invalid_value", back


def test_a_write_that_changes_an_icon_and_a_cover_is_reverted_in_one_patch(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.database(DB_MAIN).update(icon=EMOJI, cover=COVER)
    answer = update(daemon, icon="🌱", cover="https://example.com/new.png", title="New",
                    description="Made up")
    assert answer["ok"] is True and answer["revertible"] is True, answer

    back = daemon.call(op="revert", profile="owner", write_id=answer["write_id"])

    assert back["ok"] is True, back
    assert db_patches(fake)[-1] == {
        "icon": EMOJI, "cover": COVER,
        # What Notion called it while its title was empty.
        "title": [{"type": "text", "text": {"content": "New database", "link": None}}],
        "description": [],
    }
    assert len(db_patches(fake)) == 2
    assert fake.database(DB_MAIN)["icon"] == EMOJI
    assert fake.database(DB_MAIN)["cover"] == COVER


# A built-in Notion icon (developers.notion.com/reference/emoji-and-icon): a name
# and a color, no file Notion hosts, so a write over it can be reverted.
NATIVE = {"type": "icon", "icon": {"name": "gear", "color": "green"}}


def test_an_emoji_over_a_built_in_icon_is_reverted_to_that_icon(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.database(DB_MAIN).update(icon=dict(NATIVE), cover=COVER)

    answer = update(daemon, icon="🌱")

    assert answer["ok"] is True and answer["revertible"] is True, answer
    assert fake.database(DB_MAIN)["icon"] == {"type": "emoji", "emoji": "🌱"}

    back = daemon.call(op="revert", profile="owner", write_id=answer["write_id"])

    assert back["ok"] is True, back
    assert db_patches(fake)[-1] == {"icon": NATIVE}
    assert fake.database(DB_MAIN)["icon"] == NATIVE
