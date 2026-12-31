"""The icon and the cover of a page beside a revert. No version of a page tells of them, so
the row of a write that made the page or took it out of the trash keeps both, and its revert
does not send to the trash with the page one a person put there, changed or took off since. A
custom emoji is told by its id: Notion gives it another name and another link once someone
renames it or uploads its picture anew.

Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

import pytest
from daemon import DS_MAIN, P1, Daemon
from fake_notion import FakeNotion
from test_create_edited_since import _goes, _known, _lost, _once, _stays
from test_write_create import create
from test_write_trash_revert import daemon, restored  # noqa: F401 - `daemon` is a fixture

THEIRS: dict[str, Any] = {
    "icon": {"type": "emoji", "emoji": "\N{CACTUS}"},
    "cover": {"type": "external", "external": {"url": "https://example.com/theirs.png"}},
}
OURS: dict[str, Any] = {
    "icon": {"type": "emoji", "emoji": "\N{SEEDLING}"},
    "cover": {"type": "external", "external": {"url": "https://example.com/ours.png"}},
}
BOTH = pytest.mark.parametrize("keys", [("icon",), ("cover",), ("icon", "cover")], ids=" and ".join)
EMOJI, OTHER = "00000000-0000-4000-8000-0000e0000001", "00000000-0000-4000-8000-0000e0000002"


def _uploaded(link: str = "1") -> dict:
    return {"type": "file", "file": {"url": f"https://files.example.com/a.png?X-Amz-Signature={link}",
                                     "expiry_time": "2026-01-01T00:00:00.000Z"}}


def _last(fake: FakeNotion) -> dict:
    return fake.page(list(fake.children)[-1])


def _refused(d: Daemon, fake: FakeNotion, write_id: int, pid: str, *named: str) -> str:
    """The revert `write_id` is refused, a dry run of it too, and the page is as it was."""
    was, sent = deepcopy(fake.page(pid)), len(fake.patches())
    for dry_run in (True, False):
        answer = d.revert(write_id, profile="keeper", dry_run=dry_run)
        assert answer.get("code") == "version_conflict", answer
        assert f"trash_page page_id={pid} with expected_version" in answer["error"], answer
        for key in named:
            assert key in answer["error"].partition(";")[0], answer
        assert "signature" not in json.dumps(answer).lower(), answer
    assert len(fake.patches()) == sent and fake.page(pid) == was
    error: str = answer["error"]
    return error


# -- a page made --


@BOTH
def test_one_put_on_a_page_made_since_stops_its_revert(
    daemon: Daemon, fake: FakeNotion, keys: tuple[str, ...]  # noqa: F811
) -> None:
    made = create(daemon, "keeper", properties={"Name": "Made"})
    for key in keys:
        fake.page(made["id"])[key] = THEIRS[key]

    error = _refused(daemon, fake, made["write_id"], made["id"], *keys)

    assert [key for key in THEIRS if key in error.partition(";")[0]] == list(keys), error


@BOTH
def test_one_put_before_the_call_that_made_the_page_ended_stops_its_revert(
    daemon: Daemon, fake: FakeNotion, keys: tuple[str, ...]  # noqa: F811
) -> None:
    _once(fake, "/children", lambda: _last(fake).update({key: THEIRS[key] for key in keys}))

    made = create(daemon, "keeper", properties={"Name": "Made"}, body="One.")

    assert all(_last(fake)[key] == THEIRS[key] for key in keys)
    _refused(daemon, fake, made["write_id"], made["id"], *keys)


@pytest.mark.parametrize("since", [THEIRS["icon"], None], ids=["another", "taken off"])
def test_the_icon_asked_changed_since_stops_the_revert_of_the_page_made(
    daemon: Daemon, fake: FakeNotion, since: dict | None  # noqa: F811
) -> None:
    made = create(daemon, "keeper", properties={"Name": "Made"}, icon="\N{SEEDLING}")
    fake.page(made["id"])["icon"] = since

    _refused(daemon, fake, made["write_id"], made["id"], "icon")


@pytest.mark.parametrize("key", THEIRS)
def test_a_file_put_on_a_page_made_since_stops_its_revert(
    daemon: Daemon, fake: FakeNotion, key: str  # noqa: F811
) -> None:
    made = create(daemon, "keeper", properties={"Name": "Made"})
    fake.page(made["id"])[key] = _uploaded()

    assert "changed" in _refused(daemon, fake, made["write_id"], made["id"], key)


@BOTH
@pytest.mark.parametrize("how", ["lost", "learnt"])
def test_one_put_before_the_page_made_was_read_is_not_taken_for_its_own(
    daemon: Daemon, fake: FakeNotion, how: str, keys: tuple[str, ...]  # noqa: F811
) -> None:
    asked: dict[str, Any] = {"properties": {"Name": "Made"}}

    def put() -> None:
        _last(fake).update({key: THEIRS[key] for key in keys})

    if how == "lost":
        _lost(fake, put)
    else:
        _known(daemon, fake, **asked)
        put()

    answer = create(daemon, "keeper", idempotency_key="k1", **asked)

    assert answer["not_as_asked"] == list(keys), answer
    _stays(daemon, fake, answer)


def test_what_a_template_put_on_the_page_found_is_not_named(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    fake.put_templates(DS_MAIN, [{"id": P1, "name": "One", "is_default": True}])
    _lost(fake, lambda: _last(fake).update(THEIRS))

    answer = create(daemon, "keeper", properties={"Name": "Made"}, template="default",
                    icon="\N{SEEDLING}", idempotency_key="k1")

    assert answer["ok"] is True and "not_as_asked" not in answer, answer


def test_the_icon_asked_is_not_named_on_the_page_found(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _lost(fake)

    answer = create(daemon, "keeper", properties={"Name": "Made"}, icon="\N{SEEDLING}",
                    idempotency_key="k1")

    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    assert _last(fake)["icon"] == OURS["icon"]


@pytest.mark.parametrize("icon", ["\N{SEEDLING}", None], ids=["with an icon", "with none"])
def test_a_page_made_and_not_touched_goes_and_comes_back_and_goes(
    daemon: Daemon, fake: FakeNotion, icon: str | None  # noqa: F811
) -> None:
    made = create(daemon, "keeper", properties={"Name": "Made"}, icon=icon)
    pid, write_id = made["id"], made["write_id"]

    for trashed in (True, False, True, False):
        back = daemon.revert(write_id, profile="keeper")
        assert back["ok"] is True and fake.page(pid)["in_trash"] is trashed, back
        write_id = back["write_id"]
    fake.page(pid)["cover"] = THEIRS["cover"]

    _refused(daemon, fake, write_id, pid, "cover")


def test_a_row_that_keeps_neither_is_reverted_as_before(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """A row of a version of Trove that kept neither does not tell."""
    made = create(daemon, "keeper", properties={"Name": "Made"})
    (row,) = [w for w in daemon.writes() if w["id"] == made["write_id"]]
    after = {k: v for k, v in json.loads(row["after_json"]).items() if k not in THEIRS}
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(after), made["write_id"]))
    fake.page(made["id"]).update(THEIRS)

    _goes(daemon, fake, made)


@pytest.mark.parametrize("now", [THEIRS["icon"], None], ids=["another", "taken off"])
def test_a_row_that_keeps_the_icon_asked_alone_stops_where_it_is_another_now(
    daemon: Daemon, fake: FakeNotion, now: dict | None  # noqa: F811
) -> None:
    """0.4.0 kept the icon a create was asked for, and no cover."""
    made = create(daemon, "keeper", properties={"Name": "Made"}, icon="\N{SEEDLING}")
    (row,) = [w for w in daemon.writes() if w["id"] == made["write_id"]]
    after = {k: v for k, v in json.loads(row["after_json"]).items() if k != "cover"}
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(after), made["write_id"]))
    fake.page(made["id"]).update(icon=now, cover=THEIRS["cover"])

    _refused(daemon, fake, made["write_id"], made["id"], "icon")
    fake.page(made["id"])["icon"] = OURS["icon"]
    _goes(daemon, fake, made)


@BOTH
@pytest.mark.parametrize("when", ["as the body is read", "in the wait of a 429"])
def test_one_put_during_the_revert_stops_it(
    daemon: Daemon, fake: FakeNotion, when: str, keys: tuple[str, ...]  # noqa: F811
) -> None:
    made = create(daemon, "keeper", properties={"Name": "Made"}, body="One.")

    def put() -> None:
        fake.page(made["id"]).update({key: THEIRS[key] for key in keys})

    if when == "as the body is read":
        _once(fake, "/children", put)
    else:
        fake.fail(f"^/v1/pages/{made['id']}$", 429, times=1, method="PATCH", retry_after="0",
                  then=put)

    answer = daemon.revert(made["write_id"], profile="keeper")

    assert answer.get("code") == "version_conflict", answer
    assert all(key in answer["error"] for key in keys), answer
    assert fake.page(made["id"])["in_trash"] is False


# -- a page taken out of the trash --


@pytest.mark.parametrize("since", [THEIRS, {"icon": None, "cover": None}],
                         ids=["others", "taken off"])
@BOTH
def test_one_changed_since_the_restore_stops_its_revert(
    daemon: Daemon, fake: FakeNotion, since: dict, keys: tuple[str, ...]  # noqa: F811
) -> None:
    fake.page(P1).update(OURS)
    write_id = restored(daemon, fake)
    fake.page(P1).update({key: since[key] for key in keys})

    _refused(daemon, fake, write_id, P1, *keys)


def test_a_restore_of_a_page_with_both_is_reverted(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    fake.page(P1).update(OURS)
    back = daemon.revert(restored(daemon, fake), profile="keeper")

    assert back["ok"] is True and fake.page(P1)["in_trash"], back


@BOTH
def test_a_file_notion_hosts_does_not_tell_whether_it_was_changed_since_the_restore(
    daemon: Daemon, fake: FakeNotion, keys: tuple[str, ...]  # noqa: F811
) -> None:
    """Its link is another at each read, so one put in its place looks the same: the revert
    is refused, and does not say that someone changed it."""
    fake.page(P1).update({key: _uploaded("1") for key in keys})
    write_id = restored(daemon, fake)
    fake.page(P1).update({key: _uploaded("2") for key in keys})

    error = _refused(daemon, fake, write_id, P1, *keys)

    assert error.startswith("version_conflict: cannot tell whether"), error


# -- a custom emoji --


def _renamed(fake: FakeNotion, what: str) -> None:
    fake.custom_emoji(EMOJI, **{what: {"name": "bloom", "url": "https://example.com/b.png"}[what]})


@pytest.fixture
def custom(fake: FakeNotion) -> dict:
    fake.custom_emoji(OTHER, name="other", url="https://example.com/o.png")
    icon = fake.custom_emoji(EMOJI, name="flower", url="https://example.com/a.png")
    fake.page(P1)["icon"] = icon
    return icon


def _update(d: Daemon) -> dict:
    return d.call(op="update_page", profile="editor", page_id=P1, expected_version=d.version(P1),
                  icon="\N{SEEDLING}")


@pytest.mark.parametrize("what", ["url", "name"])
def test_a_custom_emoji_renamed_since_does_not_stop_the_revert_of_the_revert(
    daemon: Daemon, fake: FakeNotion, custom: dict, what: str  # noqa: F811
) -> None:
    back = daemon.revert(_update(daemon)["write_id"])
    assert back["ok"] is True and fake.page(P1)["icon"] == custom, back
    _renamed(fake, what)
    assert fake.page(P1)["icon"] != custom

    again = daemon.revert(back["write_id"])

    assert again["ok"] is True and fake.page(P1)["icon"] == OURS["icon"], again


def test_another_custom_emoji_stops_the_revert_of_the_revert(
    daemon: Daemon, fake: FakeNotion, custom: dict  # noqa: F811
) -> None:
    back = daemon.revert(_update(daemon)["write_id"])
    theirs = {"type": "custom_emoji", "custom_emoji": {**custom["custom_emoji"], "id": OTHER}}
    fake.page(P1)["icon"] = theirs

    again = daemon.revert(back["write_id"])

    assert again.get("code") == "version_conflict" and fake.page(P1)["icon"] == theirs, again


@pytest.mark.parametrize("what", ["url", "name"])
@pytest.mark.parametrize("applied", [False, True], ids=["did not land", "landed"])
def test_a_custom_emoji_renamed_as_the_answer_was_lost(
    daemon: Daemon, fake: FakeNotion, custom: dict, what: str, applied: bool  # noqa: F811
) -> None:
    """The write over it goes once more, for it is the icon from before; the revert that put it
    back is done, for it is the icon sent."""
    def lose() -> None:
        fake.fail(f"^/v1/pages/{P1}$", 502, times=1, method="PATCH", applied=applied,
                  then=lambda: _renamed(fake, what))

    if applied:
        done = _update(daemon)
        lose()
        answer = daemon.revert(done["write_id"])
    else:
        lose()
        answer = _update(daemon)

    assert answer["ok"] is True, answer
    now = fake.page(P1)["icon"]
    assert (now["custom_emoji"]["id"] == EMOJI) if applied else now == OURS["icon"]


@pytest.mark.parametrize("what", ["url", "name"])
def test_a_custom_emoji_renamed_since_does_not_stop_the_revert_of_a_restore(
    daemon: Daemon, fake: FakeNotion, custom: dict, what: str  # noqa: F811
) -> None:
    write_id = restored(daemon, fake)
    _renamed(fake, what)

    back = daemon.revert(write_id, profile="keeper")

    assert back["ok"] is True and fake.page(P1)["in_trash"], back
