"""What a write keeps from before it, when it is sent again after a 429.

A 429 is a request that did not land: what the look before the repeat reads is what
is before the write. An edit made in Notion meanwhile, to what the write replaces and
no check of it covers (a title, an icon, the name of a view), goes into the row and
the answer, and a revert puts it back.

The profiles are those of `test_write_admin_repeat`. Every id, name and value is
invented.
"""

from __future__ import annotations

import json
from typing import Any

from fake_notion import FakeNotion
from test_write_admin import DB_MAIN, schema_call
from test_write_admin_repeat import PROFILES, _done
from test_write_daemon import DS_MAIN, P1, Daemon, text
from test_write_place_repeat import _reads, _wait_out

EDITED = "Edited"
CACTUS = {"type": "emoji", "emoji": "🌵"}
SEEDLING = {"type": "emoji", "emoji": "🌱"}


def _before(d: Daemon) -> dict[str, Any]:
    row = d.writes()[-1]
    assert row["state"] == "done", row
    return json.loads(row["before_json"])


def _plain(title: Any) -> str:
    return "".join(part["plain_text"] for part in title or [])


def _revert(d: Daemon, answer: dict, profile: str = "owner") -> None:
    _done(d.call(op="revert", profile=profile, write_id=answer["write_id"]))


def _sent_alike(d: Daemon, fake: FakeNotion, method: str) -> None:
    """The write went twice, the same both times."""
    first, second = (body for m, _p, body, _h in fake.requests[d.mark:] if m == method)
    assert first == second


def _admin(d: Daemon, fake: FakeNotion) -> None:
    d.profiles_path.write_text(PROFILES)
    d.mark = len(fake.requests)


# -- the database ------------------------------------------------------------------


def test_a_database_title_changed_meanwhile_is_the_one_kept_and_put_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _admin(daemon, fake)
    _wait_out(fake, "PATCH", lambda: fake.database(DB_MAIN).update(title=text(EDITED)))

    answer = _done(daemon.call(op="update_database", profile="owner",
                               collection="example_db", title="Ours"))

    assert answer["diff"]["title"] == [EDITED, "Ours"]
    assert _plain(_before(daemon)["title"]) == EDITED
    _sent_alike(daemon, fake, "PATCH")
    _revert(daemon, answer)
    assert _plain(fake.database(DB_MAIN)["title"]) == EDITED


# -- the schema --------------------------------------------------------------------


def test_a_collection_icon_changed_meanwhile_is_the_one_kept_and_put_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _admin(daemon, fake)
    _wait_out(fake, "PATCH", lambda: fake.source(DS_MAIN).update(icon=CACTUS))

    answer = _done(schema_call(daemon, [{"op": "set_icon", "icon": "🌱"}], profile="owner"))

    assert _before(daemon)["icon"] == CACTUS
    _sent_alike(daemon, fake, "PATCH")
    _revert(daemon, answer)
    assert fake.source(DS_MAIN)["icon"] == CACTUS


def test_a_property_named_title_shows_in_the_diff_of_a_change_that_sets_the_title(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _admin(daemon, fake)
    _done(schema_call(daemon, [{"op": "rename_property", "property": "Notes",
                                "name": "title"}]))

    answer = _done(schema_call(daemon, [
        {"op": "rename_property", "property": "title", "name": "Weight"},
        {"op": "set_title", "title": "Ours"},
    ]))

    old, now = answer["diff"]["title"]
    assert (old["name"], now["name"]) == ("title", "Weight")


# -- views -------------------------------------------------------------------------


def _new_view(d: Daemon) -> str:
    made = _done(d.call(op="create_view", profile="owner", collection="example_db",
                        name="Open", type="table"))
    return str(made["view"]["id"])


def test_a_view_name_changed_meanwhile_is_the_one_kept_and_put_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _admin(daemon, fake)
    view_id = _new_view(daemon)
    daemon.mark = len(fake.requests)
    _wait_out(fake, "PATCH", lambda: fake.views()[view_id].update(name=EDITED))

    answer = _done(daemon.call(op="update_view", profile="owner", view_id=view_id,
                               name="Ours"))

    assert answer["diff"]["name"] == [EDITED, "Ours"]
    assert _before(daemon)["name"] == EDITED
    _sent_alike(daemon, fake, "PATCH")
    _revert(daemon, answer)
    assert fake.views()[view_id]["name"] == EDITED


def test_a_view_renamed_before_its_delete_is_kept_as_renamed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _admin(daemon, fake)
    view_id = _new_view(daemon)
    _wait_out(fake, "DELETE", lambda: fake.views()[view_id].update(name=EDITED))

    answer = _done(daemon.call(op="delete_view", profile="owner", view_id=view_id))

    assert answer["deleted"]["name"] == EDITED
    assert _before(daemon)["name"] == EDITED
    assert view_id not in fake.views()


# -- the icon of a page ------------------------------------------------------------


def _update_page(d: Daemon, **request: object) -> dict:
    return _done(d.call(profile="editor", page_id=P1, expected_version=d.version(P1),
                        **request))


def test_a_page_icon_changed_meanwhile_is_the_one_kept_and_put_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    daemon.mark = len(fake.requests)
    _wait_out(fake, "PATCH", lambda: fake.page(P1).update(icon=CACTUS))

    answer = _update_page(daemon, icon="🌱")

    assert _before(daemon)["icon"] == CACTUS
    _sent_alike(daemon, fake, "PATCH")
    _revert(daemon, answer, "editor")
    assert fake.page(P1)["icon"] == CACTUS


def test_a_page_icon_that_is_already_the_one_sent_is_not_taken_as_before(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """After a lost answer the icon sent may be the trace of the write itself."""
    was = fake.page(P1).get("icon")
    _wait_out(fake, "PATCH", lambda: fake.page(P1).update(icon=SEEDLING), status=502)

    _update_page(daemon, properties={"Notes": "Ours"}, icon="🌱")

    assert _before(daemon)["icon"] == was
    assert len(fake.patches()) == 2


def test_a_page_icon_write_that_does_not_wait_reads_the_page_no_more(
    daemon: Daemon, fake: FakeNotion
) -> None:
    daemon.mark = len(fake.requests)
    _update_page(daemon, icon="🌱")
    once = _reads(daemon, fake, P1)

    daemon.mark = len(fake.requests)
    _wait_out(fake, "PATCH")
    _update_page(daemon, icon="🌵")

    assert _reads(daemon, fake, P1) == once + 1
