"""The name of a property that another one holds is not asked of Notion, which would give the
name with a number after it: by a rename, by a new property and by a revert.
Notion is the fake on 127.0.0.1; every id and name is invented."""

from __future__ import annotations

import pytest
from daemon import DS_MAIN, Daemon
from fake_notion import FakeNotion
from support import NOTION_VERSION
from test_write_admin import (
    admin_daemon,  # noqa: F401
    schema_call,
    source_patches,
)

from trove.notion import NotionClient, NotionHTTPError


def rename(name: str, new: str) -> dict:
    return {"op": "rename_property", "property": name, "name": new}


def names(fake: FakeNotion) -> dict[str, str]:
    """The name of each property the source has, by its id."""
    return {prop["id"]: name for name, prop in fake.source(DS_MAIN)["properties"].items()}


ADD = {"op": "add_property", "name": "Notes", "type": "number"}


@pytest.mark.parametrize("sent", [
    {"enot": {"name": "Free"}, "eamt": {"name": "Notes"}},
    {"eamt": {"name": "Notes"}, "enot": {"name": "Free"}},
], ids=["freed first", "freed last"])
def test_the_fake_tells_a_taken_name_by_the_schema_before_the_request(
    fake: FakeNotion, sent: dict
) -> None:
    """As live Notion does."""
    client = NotionClient("secret-xyz", version=NOTION_VERSION, base_url=fake.base_url)
    client.patch_data_source(DS_MAIN, {"properties": sent})
    assert (names(fake)["enot"], names(fake)["eamt"]) == ("Free", "Notes 1")

    with pytest.raises(NotionHTTPError) as refused:
        client.patch_data_source(DS_MAIN, {"properties": {
            "enot": {"name": "Other"}, "Free": {"number": {}}}})
    assert refused.value.status == 400
    assert names(fake)["enot"] == "Free"


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("changes", [
    [rename("Notes", "Free"), rename("Amount", "Notes")],
    [rename("Amount", "Notes"), rename("Notes", "Free")],
    [rename("Notes", "Amount"), rename("Amount", "Notes")],
    [rename("Notes", "Free"), ADD],
    [ADD, rename("Notes", "Free")],
], ids=["a chain", "a chain backwards", "a swap", "a new one", "a new one before"])
def test_a_name_that_another_change_of_the_call_frees_is_refused(
    daemon: Daemon, fake: FakeNotion, changes: list[dict], dry_run: bool
) -> None:
    before = names(fake)

    answer = schema_call(daemon, changes, dry_run=dry_run)

    assert answer["code"] == "invalid_value", answer
    assert "already a property" in answer["error"], answer
    assert "in a call of its own first" in answer["error"], answer
    assert source_patches(fake) == [] and names(fake) == before


def test_a_name_freed_by_a_call_of_its_own_is_given_by_the_next(
    daemon: Daemon, fake: FakeNotion
) -> None:
    ids = {name: pid for pid, name in names(fake).items()}
    for change in (rename("Notes", "Free"), rename("Amount", "Notes"), rename("Free", "Amount")):
        assert schema_call(daemon, [change])["ok"] is True

    assert (names(fake)[ids["Notes"]], names(fake)[ids["Amount"]]) == ("Amount", "Notes")


NEW = {"op": "add_property", "name": "Same", "type": "number"}


@pytest.mark.parametrize("changes", [
    [rename("Notes", "Same"), rename("Amount", "Same")], [NEW, NEW],
    [rename("Notes", "Same"), NEW], [NEW, rename("Notes", "Same")],
], ids=["two renames", "two new ones", "a rename and a new one", "a new one and a rename"])
def test_one_name_given_twice_in_a_call_is_refused_as_that(
    daemon: Daemon, fake: FakeNotion, changes: list[dict]
) -> None:
    answer = schema_call(daemon, changes)

    assert answer["code"] == "invalid_value" and source_patches(fake) == [], answer
    assert "'Same' is given twice in this call" in answer["error"], answer
    assert "already a property" not in answer["error"], answer
    assert "in a call of its own first" not in answer["error"], answer


@pytest.mark.parametrize("new", ["Notes", "notes"])
def test_a_rename_to_the_name_a_property_has_is_made_and_put_back(
    daemon: Daemon, fake: FakeNotion, new: str
) -> None:
    before = names(fake)

    first = schema_call(daemon, [rename("Notes", new)])
    assert first["ok"] is True and names(fake)["enot"] == new, first

    back = daemon.call(op="revert", profile="owner", write_id=first["write_id"])
    assert back["ok"] is True and names(fake) == before, back


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_revert_does_not_ask_for_a_name_another_property_took_as_it_was_written(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    dry_run: bool,
) -> None:
    """Someone renamed the property and made another under its name after the last look of the
    write: what the write left has both, so no version tells of it."""
    patched = fake._patch_data_source

    def after_an_edit(ds_id: str, body: dict) -> dict:
        monkeypatch.setattr(fake, "_patch_data_source", patched)
        props = fake.source(ds_id)["properties"]
        props["Taken"] = {**props.pop("Notes"), "name": "Taken"}
        props["Notes"] = {"id": "eext", "name": "Notes", "type": "checkbox", "checkbox": {}}
        for page in fake._props_of_pages(ds_id):
            page["Taken"] = page.pop("Notes")
        return patched(ds_id, body)

    monkeypatch.setattr(fake, "_patch_data_source", after_an_edit)
    first = schema_call(daemon, [rename("Notes", "Remarks")])
    assert first["ok"] is True and first["schema_hash"], first
    before = names(fake)
    assert (before["enot"], before["eext"]) == ("Remarks", "Notes")

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"],
                         dry_run=dry_run)

    assert answer["code"] == "invalid_value", answer
    for said in ("'Remarks'", "'Notes'", "eext", "rename_property"):
        assert said in answer["error"], answer
    assert len(source_patches(fake)) == 1 and names(fake) == before


def test_a_revert_after_a_new_property_took_the_name_changes_nothing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first = schema_call(daemon, [rename("Notes", "Remarks")])
    assert schema_call(daemon, [ADD])["ok"] is True
    before = names(fake)

    answer = daemon.call(op="revert", profile="owner", write_id=first["write_id"])

    assert answer["code"] == "version_conflict", answer
    assert len(source_patches(fake)) == 2 and names(fake) == before
