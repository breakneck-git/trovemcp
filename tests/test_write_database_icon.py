"""The icon and the cover of a database: Notion sets them and never removes them.

PATCH /v1/databases takes an icon or a cover object, never null (API reference,
update-database, API 2026-03-11): a write that would empty one is refused before
Notion, and a write that puts one on a database that had none cannot be reverted,
which its answer says before the revert is asked. Every id, name and value is
invented.
"""

from __future__ import annotations

from typing import Any

import pytest
from daemon import DS_MAIN, Daemon
from fake_notion import FakeNotion
from support import NOTION_VERSION
from test_write_admin import (  # noqa: F401 - fixtures
    DB_MAIN,
    SOURCE,
    admin_daemon,
    db_patches,
    schema_call,
    words,
)
from test_write_place_repeat import _wait_out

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


# -- the answer lost, and an icon or a cover a person changed since -------------------


def hosted(name: str, sig: int = 1) -> dict:
    return {"type": "file", "file": {"url": f"https://files.example.com/{name}.png?sig={sig}",
                                     "expiry_time": "2026-10-17T08:00:00.000Z"}}


OTHER = {"type": "external", "external": {"url": "https://example.com/other.png"}}
CACTUS = {"type": "emoji", "emoji": "🌵"}


def lost(fake: FakeNotion, held: dict, key: str, now: Any, path: str) -> list[bool]:
    """The answer to the next PATCH is lost, the write landed; a person then gives `key` of
    `held` the value `now`, before it is read again. What tells that both came to be."""
    seen: list[bool] = []
    fake.fail(path, 502, 1, method="PATCH", applied=True)
    fake.slow("PATCH", lambda: seen.append(False))

    def person() -> None:
        if seen == [False]:
            held[key] = now
            seen[0] = True

    fake.slow("GET", person)
    return seen


@pytest.mark.parametrize(("key", "was", "now"), [
    ("cover", hosted("a"), None),
    ("cover", None, hosted("a")),
    ("cover", hosted("a"), hosted("b")),
    ("cover", OTHER, None),
    ("cover", OTHER, hosted("a")),
    ("icon", hosted("a"), hosted("b")),
    ("icon", EMOJI, CACTUS),
    ("title", words("Old"), words("Theirs")),
    ("description", words("Old"), words("Theirs")),
], ids=["a cover uploaded, taken off", "no cover, one uploaded", "a cover uploaded, another",
        "a cover by link, taken off", "a cover by link, one uploaded",
        "an icon uploaded, another", "an emoji, another", "title", "description"])
def test_a_field_a_person_changed_as_the_answer_was_lost_leaves_the_outcome_unknown(
    daemon: Daemon, fake: FakeNotion, key: str, was: Any, now: Any
) -> None:
    """The write landed: to say that it did not would be wrong."""
    held = fake.database(DB_MAIN)
    held[key] = was
    seen = lost(fake, held, key, now, f"^/v1/databases/{DB_MAIN}$")

    answer = update(daemon, **{key: {"cover": "https://example.com/new.png",
                                     "icon": "🌱"}.get(key, "Ours")})

    assert seen == [True]
    assert answer["code"] == "outcome_unknown", answer
    assert daemon.writes()[-1]["state"] == "unknown"


def test_an_uploaded_icon_of_a_collection_changed_as_the_answer_was_lost_leaves_it_unknown(
    daemon: Daemon, fake: FakeNotion
) -> None:
    held = fake.source(DS_MAIN)
    held["icon"] = hosted("a")
    seen = lost(fake, held, "icon", hosted("b"), SOURCE)

    answer = schema_call(daemon, [{"op": "set_icon", "icon": "🌱"}])

    assert seen == [True]
    assert answer["code"] == "outcome_unknown", answer


@pytest.mark.parametrize("key", ["icon", "cover"])
@pytest.mark.parametrize(("name", "code", "says"), [
    ("a", "notion_error", "did not land"),
    ("b", "outcome_unknown", "nothing tells whether it is the same one"),
], ids=["the same", "another"])
def test_an_uploaded_image_is_told_by_its_link_without_what_notion_signs_anew(
    daemon: Daemon, fake: FakeNotion, key: str, name: str, code: str, says: str
) -> None:
    held = fake.database(DB_MAIN)
    held[key] = hosted("a")
    fake.fail(f"^/v1/databases/{DB_MAIN}$", 502, 1, method="PATCH",
              then=lambda: held.update({key: hosted(name, sig=2)}))

    answer = update(daemon, title="Ours",
                    **{key: "https://example.com/new.png" if key == "cover" else "🌱"})

    assert answer["code"] == code and says in answer["error"], answer


def test_an_uploaded_image_given_without_its_link_is_not_told(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.database(DB_MAIN)["cover"] = {"type": "file", "file": {}}
    fake.fail(f"^/v1/databases/{DB_MAIN}$", 502, 1, method="PATCH")

    answer = update(daemon, cover="https://example.com/new.png")

    assert answer["code"] == "outcome_unknown", answer


@pytest.mark.parametrize("op", ["update_schema", "update_database"])
def test_an_uploaded_icon_put_there_while_the_client_waited_is_the_one_before(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    schema = op == "update_schema"
    held = fake.source(DS_MAIN) if schema else fake.database(DB_MAIN)
    held["icon"] = hosted("a")
    _wait_out(fake, "PATCH", lambda: held.update(icon=hosted("b")))
    fake.fail(SOURCE if schema else f"^/v1/databases/{DB_MAIN}$", 502, 1, method="PATCH")

    answer = (schema_call(daemon, [{"op": "set_icon", "icon": "🌱"}]) if schema
              else update(daemon, icon="🌱"))

    assert answer["code"] == "notion_error" and "did not land" in answer["error"], answer


def test_a_write_of_another_field_is_known_not_to_have_landed_whoever_changed_the_cover(
    daemon: Daemon, fake: FakeNotion
) -> None:
    held = fake.database(DB_MAIN)
    held.update(icon=hosted("a"), cover=hosted("b"))
    fake.fail(f"^/v1/databases/{DB_MAIN}$", 502, 1, method="PATCH",
              then=lambda: held.update(cover=hosted("c")))

    answer = update(daemon, title="Ours")

    assert answer["code"] == "notion_error" and "did not land" in answer["error"], answer


@pytest.mark.parametrize("now", [CACTUS, EMOJI], ids=["to another", "back"])
def test_a_write_of_two_fields_one_of_them_a_person_changed_leaves_the_outcome_unknown(
    daemon: Daemon, fake: FakeNotion, now: dict
) -> None:
    """One field that holds what was sent, or what was there before, does not tell of all."""
    held = fake.database(DB_MAIN)
    held.update(icon=EMOJI, title=words("Old"))
    seen = lost(fake, held, "icon", now, f"^/v1/databases/{DB_MAIN}$")

    answer = update(daemon, title="Ours", icon="🌱")

    assert seen == [True]
    assert answer["code"] == "outcome_unknown", answer


def test_an_uploaded_cover_nobody_changed_does_not_stop_a_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    held = fake.database(DB_MAIN)
    held.update(icon=EMOJI, cover=hosted("a"))
    done = update(daemon, title="Ours", icon="🌱")

    answer = daemon.call(op="revert", profile="owner", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert (held["icon"], held["cover"]) == (EMOJI, hosted("a"))


def _took_over(d: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, where: str
               ) -> tuple[dict, str, dict]:
    """A write of the icon or the cover `where` tells, the image of which Notion keeps as one of
    its own: what holds it, its key, and the answer to the write."""
    whose, key = where.split()
    held = fake.source(DS_MAIN) if whose == "collection" else fake.database(DB_MAIN)
    held[key] = OTHER
    with monkeypatch.context() as took:
        took.setattr(fake, "_icon", lambda _sent: hosted("ours"))
        done = (schema_call(d, [{"op": "set_icon", "icon": "🌱"}]) if whose == "collection"
                else update(d, title="Ours",
                            **{key: "🌱" if key == "icon" else "https://example.com/new.png"}))
    assert done["ok"] is True and held[key] == hosted("ours"), done
    return held, key, done


WHERE = pytest.mark.parametrize("where", ["database icon", "database cover", "collection icon"])


@WHERE
@pytest.mark.parametrize("now", [hosted("ours", sig=2), hosted("theirs")], ids=["same", "another"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_an_image_of_a_write_that_notion_took_over_from_its_link_stops_its_revert(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, where: str, now: dict,
    dry_run: bool
) -> None:
    """The row keeps no link of an image Notion hosts: one a person uploaded since is not told
    from the one the write left."""
    held, key, done = _took_over(daemon, fake, monkeypatch, where)
    held[key] = now
    sent = len(fake.patches())

    answer = daemon.call(op="revert", profile="owner", write_id=done["write_id"], dry_run=dry_run)

    assert answer["code"] == "version_conflict", answer
    assert f"cannot tell whether the {key} changed since the write" in answer["error"], answer
    assert "nothing was written; undo by hand" in answer["error"], answer
    assert held[key] == now and len(fake.patches()) == sent


@pytest.mark.parametrize(("since", "says"), [
    ({"title": words("Theirs")}, "the database changed after the write: title;"),
    ({"cover": OTHER}, "the database changed after the write: cover;"),
], ids=["another field", "the cover"])
def test_a_field_seen_to_be_changed_is_named_before_an_image_that_does_not_tell(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, since: dict, says: str
) -> None:
    held, _key, done = _took_over(daemon, fake, monkeypatch, "database cover")
    held.update(since)

    answer = daemon.call(op="revert", profile="owner", write_id=done["write_id"])

    assert answer["code"] == "version_conflict" and says in answer["error"], answer


def test_an_uploaded_icon_of_a_collection_the_write_did_not_change_does_not_stop_its_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    held = fake.source(DS_MAIN)
    held["icon"] = hosted("a")
    done = schema_call(daemon, [{"op": "set_title", "title": "Ours"}])
    assert done["ok"] is True, done
    held["icon"] = hosted("b")

    answer = daemon.call(op="revert", profile="owner", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert held["icon"] == hosted("b")
