"""A profile that may make new options of a select or multi_select it names
(`create_options = ["<collection>.<field>"]`).

Without that right a name the schema lacks is refused, `unknown_option`; with it
the name goes to Notion as given, Notion makes the option, the schema Trove holds
gains it, and the journal row says which were made (`options_created`). A revert
puts the page's value back and leaves the option in the schema. A status option is
never made by a page write. Every id, name and value is invented.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from daemon import DS_MAIN, MAIN, NOW, P1, PROFILES, Daemon
from fake_notion import FakeNotion
from test_server_write import CALLER, _config, _session

from trove.errors import ConfigInvalid
from trove.profiles import LEVELS, parse
from trove.sync import passes
from trove.write_base import (
    Refused,
)
from trove.write_values import (
    OPTIONS_MAX,
    plan,
)

PROFILES_OPTIONS = PROFILES + """
[profiles.maker]
write = ["example_db"]
create_options = ["example_db.Status", "example_db.Labels"]

[profiles.labels_only]
write = ["example_db"]
create_options = ["example_db.Labels"]
"""


@pytest.fixture
def daemon(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    d = Daemon(short_dir, fake)
    d.profiles_path.write_text(PROFILES_OPTIONS)
    yield d
    d.close()


def update(d: Daemon, profile: str, properties: dict) -> dict:
    return d.call(profile=profile, page_id=P1, expected_version=d.version(P1),
                  properties=properties)


def held_options(d: Daemon, field: str) -> list[dict]:
    row = d.conn.execute("SELECT schema_json FROM data_sources WHERE id = ?",
                         (DS_MAIN,)).fetchone()
    prop = json.loads(row[0])["properties"][field]
    return prop[prop["type"]]["options"]


def after(d: Daemon, write_id: int) -> dict:
    row = d.conn.execute("SELECT after_json FROM writes WHERE id = ?", (write_id,)).fetchone()
    return json.loads(row[0])


# -- refused without the right ------------------------------------------------


@pytest.mark.parametrize("profile, properties", [
    ("editor", {"Status": "Gamma"}),
    ("labels_only", {"Status": "Gamma"}),
])
def test_a_new_option_without_the_right_on_its_field_is_unknown_option(
    daemon: Daemon, fake: FakeNotion, profile: str, properties: dict
) -> None:
    answer = update(daemon, profile, properties)
    assert answer["ok"] is False and answer["code"] == "unknown_option", answer
    assert "Gamma" in answer["error"]
    assert fake.patches() == []
    assert [o["name"] for o in held_options(daemon, "Status")] == ["Alpha", "Beta"]


# -- made with the right ------------------------------------------------------


def test_a_new_select_option_goes_to_notion_as_given_and_joins_the_schema(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = update(daemon, "maker", {"Status": "  Gamma ray "})
    assert answer["ok"] is True, answer
    [(path, body)] = fake.patches()
    assert path == f"/v1/pages/{P1}"
    assert body["properties"]["ests"] == {"select": {"name": "Gamma ray"}}
    assert answer["options_created"] == {"Status": ["Gamma ray"]}
    assert after(daemon, answer["write_id"])["options_created"] == {"Status": ["Gamma ray"]}
    made = held_options(daemon, "Status")[-1]
    assert made["name"] == "Gamma ray" and made["id"].startswith("new-")
    assert "color" in made
    # The next write of that name finds it in the schema: nothing made again.
    again = update(daemon, "maker", {"Status": "gamma RAY"})
    assert again["ok"] is True, again
    assert "options_created" not in again
    assert fake.patches()[-1][1]["properties"]["ests"] == {"select": {"name": "Gamma ray"}}


def test_a_known_option_is_written_as_the_schema_spells_it_and_makes_nothing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = update(daemon, "maker", {"Status": " beta"})
    assert answer["ok"] is True, answer
    assert fake.patches()[0][1]["properties"]["ests"] == {"select": {"name": "Beta"}}
    assert "options_created" not in answer
    assert "options_created" not in after(daemon, answer["write_id"])


def test_new_multi_select_options_are_made_once_each(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = update(daemon, "maker", {"Labels": ["x", "Fresh", "fresh", "Other"]})
    assert answer["ok"] is True, answer
    sent = fake.patches()[0][1]["properties"]["etag"]["multi_select"]
    assert sent == [{"name": "x"}, {"name": "Fresh"}, {"name": "Other"}]
    assert answer["options_created"] == {"Labels": ["Fresh", "Other"]}
    assert [o["name"] for o in held_options(daemon, "Labels")] == ["x", "y", "Fresh", "Other"]


def test_a_create_makes_the_option_too(daemon: Daemon) -> None:
    answer = daemon.call(op="create_page", profile="maker",
                         parent={"collection": "example_db"},
                         properties={"Name": "New one", "Status": "Delta"})
    assert answer["ok"] is True, answer
    assert answer["options_created"] == {"Status": ["Delta"]}
    assert after(daemon, answer["write_id"])["options_created"] == {"Status": ["Delta"]}
    assert held_options(daemon, "Status")[-1]["name"] == "Delta"


def test_the_option_joins_the_schema_as_held_after_the_write_not_before(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sync reads the schema anew while the PATCH is under way: the option
    is added to that schema, not to the one the write read before it."""
    sent = daemon.client.patch_page

    def schema_read_then_sent(page_id: str, body: dict, **how: Any) -> dict:
        fake._sources[DS_MAIN]["properties"]["Extra"] = {
            "id": "extr", "name": "Extra", "type": "checkbox", "checkbox": {}}
        passes.refresh_schema(daemon.conn, daemon.client, MAIN, NOW)
        return sent(page_id, body, **how)

    monkeypatch.setattr(daemon.client, "patch_page", schema_read_then_sent)
    answer = update(daemon, "maker", {"Status": "Gamma"})
    assert answer["ok"] is True, answer
    row = daemon.conn.execute(
        "SELECT schema_json, schema_prev_json FROM data_sources WHERE id = ?", (DS_MAIN,)
    ).fetchone()
    assert "Extra" in json.loads(row[0])["properties"]
    assert "Gamma" in [o["name"] for o in held_options(daemon, "Status")]
    assert "Extra" not in json.loads(row[1] or "{}").get("properties", {})


def test_an_option_joins_a_schema_that_held_no_config_for_it(daemon: Daemon) -> None:
    row = daemon.conn.execute("SELECT schema_json FROM data_sources WHERE id = ?",
                              (DS_MAIN,)).fetchone()
    schema = json.loads(row[0])
    schema["properties"]["Status"]["select"] = None
    daemon.conn.execute("UPDATE data_sources SET schema_json = ? WHERE id = ?",
                        (json.dumps(schema), DS_MAIN))
    daemon.conn.commit()
    answer = update(daemon, "maker", {"Status": "Gamma"})
    assert answer["ok"] is True, answer
    assert [o["name"] for o in held_options(daemon, "Status")] == ["Gamma"]


def test_a_create_without_the_right_is_refused(daemon: Daemon) -> None:
    answer = daemon.call(op="create_page", profile="editor",
                         parent={"collection": "example_db"},
                         properties={"Name": "New one", "Status": "Delta"})
    assert answer["code"] == "unknown_option", answer


def test_a_revert_puts_the_value_back_and_leaves_the_option(
    daemon: Daemon, fake: FakeNotion
) -> None:
    written = update(daemon, "maker", {"Status": "Gamma"})
    assert written["ok"] is True, written
    undone = daemon.call(op="revert", profile="maker", write_id=written["write_id"])
    assert undone["ok"] is True, undone
    assert daemon.props(P1)["ests"]["select"]["name"] == "Alpha"
    assert "Gamma" in [o["name"] for o in held_options(daemon, "Status")]


def test_the_descriptions_say_an_option_is_made_and_stays(daemon: Daemon) -> None:
    async def body(s):
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="maker", TROVE_CALLER=CALLER)
    for text in (tools["update_page"].description or "", tools["revert"].description or ""):
        assert ",{" not in text and ";a " not in text
    assert "create_options" in (tools["update_page"].description or "")
    assert "options_created" in (tools["update_page"].description or "")
    assert "stays in the schema" in (tools["revert"].description or "")


# -- what is refused even with the right --------------------------------------


@pytest.mark.parametrize("properties, said", [
    ({"Status": "One, two"}, "comma"),
    ({"Labels": ["x", "a,b"]}, "comma"),
    ({"Status": "   "}, "empty"),
])
def test_a_name_notion_does_not_take_is_refused(
    daemon: Daemon, fake: FakeNotion, properties: dict, said: str
) -> None:
    answer = update(daemon, "maker", properties)
    assert answer["code"] == "invalid_value", answer
    assert said in answer["error"]
    assert fake.patches() == []


def _select(n: int, kind: str = "select") -> dict:
    return {"id": "pid", "name": "Pick", "type": kind,
            kind: {"options": [{"id": f"o{i}", "name": f"o{i}"} for i in range(n)]}}


def test_past_the_options_notion_holds_is_refused() -> None:
    with pytest.raises(Refused) as caught:
        plan(_select(OPTIONS_MAX), "one more", create=True)
    assert caught.value.code == "invalid_value"
    assert str(OPTIONS_MAX) in caught.value.message
    with pytest.raises(Refused) as caught:
        plan(_select(OPTIONS_MAX - 1, "multi_select"), ["a", "b"], create=True)
    assert str(OPTIONS_MAX) in caught.value.message
    assert plan(_select(OPTIONS_MAX - 1), "last", create=True).created == ("last",)


def test_a_status_option_is_never_made_by_a_page_write() -> None:
    with pytest.raises(Refused) as caught:
        plan(_select(2, "status"), "Gamma", create=True)
    assert caught.value.code == "unknown_option"
    assert "update_schema" in caught.value.message


# -- the profile file ---------------------------------------------------------


def test_the_profile_file_reads_create_options() -> None:
    profiles = parse(
        '[profiles.a]\nwrite = ["example_db"]\ncreate_options = ["example_db.Sub.Field"]\n',
        {"example_db"}, "p.toml",
    )
    assert profiles["a"].option_fields("example_db") == frozenset({"Sub.Field"})
    assert profiles["a"].option_fields("other_db") == frozenset()


def test_the_profile_file_names_a_collection_in_either_spelling() -> None:
    """`é` as two characters is `é` as one; the name of the field is left as it is."""
    apart, name = "me\u0301lange", "m\u00e9lange"
    lines = "\n".join(f'{level} = ["{apart}"]' for level in LEVELS)
    a = parse(f'[profiles.a]\n{lines}\ncreate_options = ["{apart}.E\u0301tat.X"]\n',
              {name, "example_db"}, "p.toml")["a"]
    assert [level for level in LEVELS if not a.covers(level, name)] == []
    assert [level for level in LEVELS if a.covers(level, "example_db")] == []
    assert a.option_fields(name) == frozenset({"E\u0301tat.X"})


@pytest.mark.parametrize("value, said", [
    ('"example_db.Status"', "list"),
    ('["example_db"]', "<collection>.<field>"),
    ('["example_db."]', "<collection>.<field>"),
    ('["nowhere.Status"]', "no collection"),
])
def test_a_wrong_create_options_is_an_error(value: str, said: str) -> None:
    with pytest.raises(ConfigInvalid) as caught:
        parse(f'[profiles.a]\nwrite = ["example_db"]\ncreate_options = {value}\n',
              {"example_db"}, "p.toml")
    assert said in str(caught.value)


@pytest.mark.parametrize("dry_run", [False, True], ids=["done", "dry run"])
@pytest.mark.parametrize(("field", "value"), [
    ("Status", "Ga\u200bmma"), ("Labels", ["x", "Ga\u200bmma"]),
])
def test_a_character_notion_leaves_out_of_the_name_of_an_option_made_is_said(
    daemon: Daemon, field: str, value: Any, dry_run: bool
) -> None:
    def written() -> dict:
        return daemon.call(profile="maker", page_id=P1, expected_version=daemon.version(P1),
                           properties={field: value}, dry_run=dry_run)

    answer = written()
    assert answer["ok"] is True, answer
    assert answer["warning"] == (f"{field}: U+200B: not kept, for Notion leaves such a "
                                 "character out of a text")
    if not dry_run:  # The schema holds it by that name: nothing is left out of one it has.
        assert "warning" not in written()
