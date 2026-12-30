"""The options a select, multi_select or status holds: update_options changes
their colour, description and group, remove_options (destructive, a person
confirms) takes them away. A rename stays api_unsupported.

The daemon and its status property are those of `test_api_limits`. Every id,
name and value is invented.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable

import pytest
from daemon import DS_MAIN, Daemon
from fake_notion import FakeNotion
from test_api_limits import DESTRUCTIVE, SAFE, _hash, limits_daemon  # noqa: F401 - fixtures
from test_server_write import CALLER, _config, _payload, _session

CONFIRM = "anthropic/requiresUserInteraction"


def call(d: Daemon, notion: FakeNotion, op: str, *changes: dict) -> dict:
    return d.call(op=op, profile="owner", collection="example_db",
                  changes=list(changes), expected_schema_hash=_hash(notion))


def patches(notion: FakeNotion) -> list[object]:
    return [body for path, body in notion.patches() if path == f"/v1/data_sources/{DS_MAIN}"]


def stage(notion: FakeNotion) -> dict:
    return notion.source(DS_MAIN)["properties"]["Stage"]["status"]


def group_of(config: dict, option_id: str) -> str | None:
    return next((g["name"] for g in config["groups"] if option_id in g["option_ids"]), None)


def test_update_options_sends_the_complete_list_with_the_changes_by_id(
    daemon: Daemon, fake: FakeNotion
) -> None:
    assert call(daemon, fake, SAFE, {"op": "add_options", "property": "Stage",
                                     "options": [{"name": "Shut"}]})["ok"] is True
    answer = call(daemon, fake, SAFE,
                  {"op": "update_options", "property": "Stage", "options": [
                      {"name": " open ", "color": "red", "description": "Not begun",
                       "group": "later"}]},
                  {"op": "update_options", "property": "Status", "options": [
                      {"id": "opt-b", "color": "green"}]})

    assert answer["ok"] is True, answer
    shut = stage(fake)["options"][1]["id"]
    assert patches(fake)[-1] == {"properties": {
        # The options left alone go by id: an option left out would be removed.
        "estg": {"status": {"options": [
            {"id": "st-a", "color": "red", "description": "Not begun", "group": "later"},
            {"id": shut}]}},
        "ests": {"select": {"options": [{"id": "opt-a"}, {"id": "opt-b", "color": "green"}]}},
    }}
    held = stage(fake)
    assert held["options"][0]["color"] == "red"
    assert held["options"][0]["description"] == "Not begun"
    assert group_of(held, "st-a") == "Later" and group_of(held, shut) == "To-do"
    row = daemon.writes()[-1]
    assert (row["op"], row["state"]) == ("update_schema", "done")


def test_a_revert_of_update_options_puts_colour_description_and_group_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first = call(daemon, fake, SAFE, {"op": "update_options", "property": "Stage", "options": [
        {"id": "st-a", "color": "red", "description": "Not begun", "group": "Later"}]})
    assert first["ok"] is True, first

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer["ok"] is True, answer
    assert patches(fake)[-1] == {"properties": {"estg": {"status": {"options": [
        {"id": "st-a", "color": "gray", "description": None, "group": "To-do"}]}}}}
    held = stage(fake)
    assert held["options"][0]["color"] == "gray"
    assert group_of(held, "st-a") == "To-do"


def test_a_revert_of_that_revert_puts_what_was_written_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first = call(daemon, fake, SAFE, {"op": "update_options", "property": "Stage", "options": [
        {"id": "st-a", "color": "red", "description": "Not begun", "group": "Later"}]})
    assert first["ok"] is True, first
    written = copy.deepcopy(stage(fake))
    back = daemon.call(op="revert", profile="owner", write_id=first["write_id"])
    assert back["ok"] is True and stage(fake) != written, back

    answer = daemon.call(op="revert", profile="owner", write_id=back["write_id"])

    assert answer["ok"] is True, answer
    assert stage(fake) == written


# The property before a write, after it and after its revert, as the rows of 0.3.2 hold it.
GRAY = ('{"estg":{"id":"estg","name":"Stage","status":{"groups":[{"color":"gray","id":"g1",'
        '"name":"To-do","option_ids":["st-a"]},{"color":"blue","id":"g2","name":"Later",'
        '"option_ids":[]}],"options":[{"color":"gray","id":"st-a","name":"Open"}]},'
        '"type":"status"}}')
RED = ('{"estg":{"id":"estg","name":"Stage","status":{"groups":[{"color":"gray","id":"g1",'
       '"name":"To-do","option_ids":[]},{"color":"blue","id":"g2","name":"Later",'
       '"option_ids":["st-a"]}],"options":[{"color":"red","description":"Not begun",'
       '"id":"st-a","name":"Open"}]},"type":"status"}}')
GRAY_AGAIN = GRAY.replace('"color":"gray","id":"st-a"',
                          '"color":"gray","description":null,"id":"st-a"')
NAMED, UNNAMED = ('{"op":"update_options","options":["st-a"],"property":"estg"}',
                  '{"op":"update_options","property":"estg"}')


@pytest.mark.parametrize(("reverts", "before", "change", "after", "colour"), [
    (0, GRAY, NAMED, RED, "gray"),
    (1, RED, UNNAMED, GRAY_AGAIN, "red"),
    (1, GRAY_AGAIN, UNNAMED, GRAY_AGAIN, None),
], ids=["a write", "its revert", "a revert that put nothing back"])
def test_a_row_of_an_earlier_version_is_reverted(
    daemon: Daemon, fake: FakeNotion, reverts: int, before: str, change: str, after: str,
    colour: str | None
) -> None:
    """The row of a revert named no options in 0.3.2: they are those that differ since."""
    done = call(daemon, fake, SAFE, {"op": "update_options", "property": "Stage", "options": [
        {"id": "st-a", "color": "red", "description": "Not begun", "group": "Later"}]})
    for _ in range(reverts):
        done = daemon.call(op="revert", profile="owner", write_id=done["write_id"])
    assert done["ok"] is True, done
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET before_json = ?, after_json = ? WHERE id = ?",
            (f'{{"properties":{before}}}', f'{{"changes":[{change}],"properties":{after}}}',
             done["write_id"]))
    sent = len(patches(fake))

    answer = daemon.call(op="revert", profile="owner", write_id=done["write_id"])

    if colour is None:
        assert (answer["ok"], answer["code"]) == (False, "invalid_value"), answer
        assert "nothing to put back" in answer["error"] and len(patches(fake)) == sent
    else:
        assert answer["ok"] is True, answer
        held = stage(fake)
        assert held["options"][0]["color"] == colour
        assert group_of(held, "st-a") == ("Later" if colour == "red" else "To-do")


def _regrouped(daemon: Daemon, fake: FakeNotion, spoil: Callable[[dict], object]) -> dict:
    """An update_options that took 'Open' from 'To-do' to 'Later', its row spoiled by hand:
    `spoil` is given the configuration the row holds from before it."""
    done = call(daemon, fake, SAFE, {"op": "update_options", "property": "Stage", "options": [
        {"id": "st-a", "color": "red", "group": "Later"}]})
    assert done["ok"] is True, done
    held = json.loads(daemon.writes()[-1]["before_json"])
    spoil(held["properties"]["estg"]["status"])
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?",
                            (json.dumps(held), done["write_id"]))
    return done


@pytest.mark.parametrize("ids", [5, 0, True, False, "", "st-a", {}, {"st-a": 1}, [5], [None],
                                 ["st-a", []]], ids=repr)
def test_options_of_a_group_that_cannot_be_read_are_not_put_back(
    daemon: Daemon, fake: FakeNotion, ids: object
) -> None:
    done = _regrouped(daemon, fake, lambda config: config["groups"][0].update(option_ids=ids))

    answer = daemon.call(op="revert", profile="owner", write_id=done["write_id"])

    assert (answer["ok"], answer["code"]) == (False, "invalid_value"), answer
    assert "the journal holds no property estg to put back" in answer["error"], answer
    assert len(patches(fake)) == 1


@pytest.mark.parametrize("unsaid", [
    lambda config: config["groups"][0].update(option_ids=None),
    lambda config: config["groups"][0].pop("option_ids"),
    lambda config: config["groups"][0].update(option_ids=[]),
    lambda config: config.update(groups=None),
    lambda config: config.pop("groups"),
], ids=["ids of null", "no ids", "no id of it", "groups of null", "no groups"])
@pytest.mark.parametrize("named", [True, False], ids=["the row names it", "an older row"])
def test_an_option_whose_group_before_the_row_does_not_say_is_not_put_back(
    daemon: Daemon, fake: FakeNotion, unsaid: Callable[[dict], object], named: bool
) -> None:
    """It would be left in the group it is in now, and the write told as reverted."""
    done = _regrouped(daemon, fake, unsaid)
    if not named:
        after = json.loads(daemon.writes()[-1]["after_json"])
        del after["changes"][0]["options"]
        with daemon.conn:
            daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                                (json.dumps(after), done["write_id"]))

    answer = daemon.call(op="revert", profile="owner", write_id=done["write_id"])

    assert (answer["ok"], answer["code"]) == (False, "invalid_value"), answer
    assert "the journal holds no group of option st-a to put back" in answer["error"], answer
    assert "update_options" in answer["error"], answer
    assert len(patches(fake)) == 1


@pytest.mark.parametrize("lost", [False, True], ids=["answered", "the answer lost"])
def test_an_option_in_no_group_before_nor_now_has_its_colour_put_back(
    daemon: Daemon, fake: FakeNotion, lost: bool
) -> None:
    done = _regrouped(daemon, fake, lambda config: config.update(groups=[]))
    stage(fake)["groups"] = None
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET version_after = ? WHERE id = ?",
                            (_hash(fake), done["write_id"]))
    if lost:
        lose_the_answer(fake, applied=True)

    answer = daemon.call(op="revert", profile="owner", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert patches(fake)[-1] == {"properties": {"estg": {"status": {"options": [
        {"id": "st-a", "color": "gray", "description": None}]}}}}


@pytest.mark.parametrize("key", ["color", "description"])
@pytest.mark.parametrize("which", [0, -1], ids=["the option written", "another"])
@pytest.mark.parametrize("of_revert", [False, True], ids=["the write", "its revert"])
def test_a_revert_of_update_options_leaves_an_option_a_person_changed_since(
    daemon: Daemon, fake: FakeNotion, key: str, which: int, of_revert: bool
) -> None:
    stage(fake)["options"].append({"id": "st-b", "name": "Shut", "color": "gray"})
    stage(fake)["groups"][0]["option_ids"].append("st-b")
    done = call(daemon, fake, SAFE, {"op": "update_options", "property": "Stage", "options": [
        {"id": "st-a", "color": "red", "description": "Not begun"}]})
    if of_revert:
        done = daemon.call(op="revert", profile="owner", write_id=done["write_id"])
    assert done["ok"] is True, done
    sent = len(patches(fake))
    stage(fake)["options"][which][key] = "pink" if key == "color" else "By hand"
    by_hand = copy.deepcopy(stage(fake))

    answer = daemon.call(op="revert", profile="owner", write_id=done["write_id"])

    assert (answer["ok"], answer["code"]) == (False, "version_conflict"), answer
    assert stage(fake) == by_hand and len(patches(fake)) == sent


def test_an_option_a_person_changed_as_the_write_went_out_is_theirs_through_both_reverts(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The edit fell between the read before the PATCH and the PATCH: the version the
    write left covers it, so only the options it named may be put back."""
    stage(fake)["options"].append({"id": "st-b", "name": "Shut", "color": "gray"})
    stage(fake)["groups"][0]["option_ids"].append("st-b")
    patch = daemon.client.patch_data_source

    def after_an_edit(ds_id: str, body: dict) -> dict:
        stage(fake)["options"][1]["color"] = "pink"
        return patch(ds_id, body)

    with monkeypatch.context() as at_once:
        at_once.setattr(daemon.client, "patch_data_source", after_an_edit)
        done = call(daemon, fake, SAFE, {"op": "update_options", "property": "Stage",
                                         "options": [{"id": "st-a", "color": "red"}]})
    for colour in ("gray", "red"):
        done = daemon.call(op="revert", profile="owner", write_id=done["write_id"])

        assert done["ok"] is True, done
        assert [o["color"] for o in stage(fake)["options"]] == [colour, "pink"]


def test_an_option_a_person_changed_as_the_revert_went_out_is_theirs_through_the_next(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row of a revert names the options it put back: one that differs since by the hand
    of another, between its read and its PATCH, is none of them."""
    stage(fake)["options"].append({"id": "st-b", "name": "Shut", "color": "gray"})
    stage(fake)["groups"][0]["option_ids"].append("st-b")
    first = call(daemon, fake, SAFE, {"op": "update_options", "property": "Stage", "options": [
        {"id": "st-a", "color": "red"}]})
    assert first["ok"] is True, first
    patch = daemon.client.patch_data_source

    def after_an_edit(ds_id: str, body: dict) -> dict:
        stage(fake)["options"][1]["color"] = "pink"
        return patch(ds_id, body)

    with monkeypatch.context() as once:
        once.setattr(daemon.client, "patch_data_source", after_an_edit)
        back = daemon.call(op="revert", profile="owner", write_id=first["write_id"])
    assert back["ok"] is True, back

    answer = daemon.call(op="revert", profile="owner", write_id=back["write_id"])

    assert answer["ok"] is True, answer
    assert [o["color"] for o in stage(fake)["options"]] == ["red", "pink"]


def lose_the_answer(notion: FakeNotion, *, applied: bool) -> None:
    """The answer to the next PATCH of the data source is lost; whether the
    write behind it was carried out."""
    notion.fail(f"/v1/data_sources/{DS_MAIN}$", 502, times=1, method="PATCH", applied=applied)


@pytest.mark.parametrize("asked", [
    {"color": "red"}, {"description": "Not begun"}, {"group": "later"},
])
@pytest.mark.parametrize("applied", [True, False])
def test_a_lost_answer_of_update_options_is_ok_only_where_the_change_landed(
    daemon: Daemon, fake: FakeNotion, asked: dict, applied: bool
) -> None:
    lose_the_answer(fake, applied=applied)

    answer = call(daemon, fake, SAFE, {"op": "update_options", "property": "Stage",
                                       "options": [{"id": "st-a", **asked}]})

    assert answer["ok"] is applied, answer
    if not applied:
        assert "did not land" in answer["error"], answer
    assert daemon.writes()[-1]["state"] == ("done" if applied else "failed")
    assert len(patches(fake)) == 1


@pytest.mark.parametrize("applied", [True, False])
def test_a_group_of_null_is_refused_before_an_answer_can_be_lost(
    daemon: Daemon, fake: FakeNotion, applied: bool
) -> None:
    lose_the_answer(fake, applied=applied)

    answer = call(daemon, fake, SAFE, {"op": "update_options", "property": "Stage",
                                       "options": [{"id": "st-a", "color": "red", "group": None}]})

    assert (answer["ok"], answer["code"]) == (False, "invalid_value"), answer
    assert patches(fake) == [] and daemon.writes()[-1]["state"] == "refused"


@pytest.mark.parametrize("applied", [True, False])
def test_a_lost_answer_of_a_revert_of_update_options_is_ok_only_where_it_landed(
    daemon: Daemon, fake: FakeNotion, applied: bool
) -> None:
    first = call(daemon, fake, SAFE, {"op": "update_options", "property": "Stage", "options": [
        {"id": "st-a", "color": "red", "group": "Later"}]})
    assert first["ok"] is True, first
    lose_the_answer(fake, applied=applied)

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer["ok"] is applied, answer
    if not applied:
        assert "did not land" in answer["error"], answer
    assert daemon.writes()[-1]["state"] == ("done" if applied else "failed")
    assert len(patches(fake)) == 2


@pytest.mark.parametrize(("names", "lands_in"), [
    (("Later", "To-do"), "To-do"),
    (("Later", "Parked"), "Later"),
])
def test_a_new_status_option_without_a_group_goes_to_to_do_else_to_the_first(
    daemon: Daemon, fake: FakeNotion, names: tuple[str, str], lands_in: str
) -> None:
    first, second = names
    stage(fake)["groups"] = [
        {"id": "g1", "name": first, "color": "blue", "option_ids": []},
        {"id": "g2", "name": second, "color": "gray", "option_ids": ["st-a"]},
    ]

    answer = call(daemon, fake, SAFE, {"op": "add_options", "property": "Stage",
                                       "options": [{"name": "Shut"}]})

    assert answer["ok"] is True, answer
    assert group_of(stage(fake), stage(fake)["options"][1]["id"]) == lands_in


def test_remove_options_is_destructive_and_has_no_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    removal = {"op": "remove_options", "property": "Status", "options": ["BETA"]}
    unconfirmed = call(daemon, fake, SAFE, removal)
    assert unconfirmed["code"] == "invalid_value", unconfirmed
    assert "update_schema_destructive" in unconfirmed["error"]
    assert patches(fake) == []

    answer = call(daemon, fake, DESTRUCTIVE, removal)

    assert answer["ok"] is True, answer
    assert patches(fake) == [{"properties": {"ests": {"select": {"options": [{"id": "opt-a"}]}}}}]
    live = fake.source(DS_MAIN)["properties"]["Status"]["select"]["options"]
    assert [o["name"] for o in live] == ["Alpha"]
    row = daemon.writes()[-1]
    assert (row["op"], row["state"]) == ("update_schema_destructive", "done")
    kept = json.loads(row["before_json"])["properties"]["ests"]["select"]["options"]
    assert {"id": "opt-b", "name": "Beta"}.items() <= kept[1].items()

    refused = daemon.call(op="revert", profile="owner", write_id=answer["write_id"])
    assert refused["code"] == "invalid_value", refused
    # The option comes back by add_options; the values of the pages do not.
    assert "add_options" in refused["error"] and "'Beta'" in refused["error"]
    assert "pages" in refused["error"]
    assert len(patches(fake)) == 1


@pytest.mark.parametrize(("op", "change", "code", "says"), [
    (SAFE, {"op": "update_options", "property": "Stage",
            "options": [{"name": "Ghost", "color": "red"}]}, "unknown_option", "Ghost"),
    (SAFE, {"op": "update_options", "property": "Stage",
            "options": [{"id": "st-a", "name": "Shut"}]}, "api_unsupported", "renamed"),
    (SAFE, {"op": "update_options", "property": "Stage",
            "options": [{"name": "Open", "group": "Parked"}]}, "api_unsupported", "group"),
    (SAFE, {"op": "update_options", "property": "Status",
            "options": [{"name": "Alpha", "group": "To-do"}]}, "invalid_value",
     "{id or name, color, description}"),
    (SAFE, {"op": "update_options", "property": "Stage",
            "options": [{"name": "Open"}]}, "invalid_value", "color"),
    (SAFE, {"op": "update_options", "property": "Stage", "options": [
        {"name": "Open", "color": "red"}, {"id": "st-a", "color": "blue"}]},
     "invalid_value", "twice"),
    (SAFE, {"op": "update_options", "property": "Notes",
            "options": [{"name": "x", "color": "red"}]}, "invalid_value", "select"),
    (DESTRUCTIVE, {"op": "remove_options", "property": "Status", "options": ["Ghost"]},
     "unknown_option", "Ghost"),
    (DESTRUCTIVE, {"op": "remove_options", "property": "Status", "options": []},
     "invalid_value", "names or ids"),
    (DESTRUCTIVE, {"op": "update_options", "property": "Stage",
                   "options": [{"name": "Open", "color": "red"}]}, "invalid_value", "loses nothing"),
])
def test_option_changes_refused_without_asking_notion(
    daemon: Daemon, fake: FakeNotion, op: str, change: dict, code: str, says: str
) -> None:
    answer = call(daemon, fake, op, change)
    assert answer["code"] == code, answer
    assert says in answer["error"], answer
    assert patches(fake) == []


def test_the_tools_say_what_they_do_with_options(daemon: Daemon) -> None:
    async def body(s):
        return await s.tools(), _payload(await s.call("describe"))

    tools, described = _session(_config(daemon), body, TROVE_PROFILE="owner",
                                TROVE_CALLER=CALLER)

    safe, destructive = tools["update_schema"], tools["update_schema_destructive"]
    assert "update_options" in (safe.description or "")
    assert not (safe.meta or {}).get(CONFIRM)
    text = destructive.description or ""
    assert (destructive.meta or {}).get(CONFIRM) is True
    assert "remove_options" in text and "add_options" in text and "pages" in text
    assert "option_rename" in described["api_limits"]


def test_update_schema_destructive_says_a_removed_option_may_come_back_with_its_values(
    daemon: Daemon,
) -> None:
    """Notion clears a removed option from the pages that hold it; add_options of
    the same name has brought the values back under a new id. The description
    does not promise either way."""
    async def body(s):
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="owner", TROVE_CALLER=CALLER)
    text = tools["update_schema_destructive"].description or ""

    assert "without the values the pages held" not in text
    assert "take them as lost" not in text
    assert "add_options of the same name" in text and "new id" in text
