"""What `inspect_sync` says is wrong in the profiles the server may write by.

Each is taken when the file is read, for it may come right later: a folder is made, a
property is added in Notion. Until then it does nothing, and no refusal says that the
profile is why. Every name here is invented.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from db_fixtures import NOW, NOW_DT, SyncDb, ds_id, schema, settings_for

from trove.catalog import Catalog
from trove.profiles import ProfileStore
from trove.server import Tools
from trove.settings import Source
from trove.sync import write
from trove.write_access import Access

Problems = Callable[..., list[str]]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    made = tmp_path / "home"
    (made / "reports").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(made))
    return made


@pytest.fixture
def problems(sync_db: SyncDb, home: Path) -> Problems:
    """The `problems` of a server over a profile file of this text, `profile` named by its
    launcher."""
    path = home.parent / "profiles.toml"

    def told(text: str, profile: str | None = "editor",
             meanwhile: Callable[[], None] = lambda: None) -> list[str]:
        """`meanwhile` runs before the file is checked against the collections there are."""
        path.write_text(text)
        path.chmod(0o600)
        catalog = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)

        def known() -> list[str]:
            meanwhile()
            return catalog.names

        try:
            access = Access(profile, None, ProfileStore(path, known))
            return Tools(catalog, access).inspect_sync()["problems"]
        finally:
            catalog.close()

    return told


def _profile(line: str, name: str = "editor") -> str:
    return f'[profiles.{name}]\nwrite = ["loans"]\n{line}\n'


def test_a_folder_to_send_files_from_that_is_not_there_is_named_until_it_is(
    problems: Problems, home: Path
) -> None:
    text = _profile(f'upload_from = ["~/reports", "~/repots", "{home}/file.txt"]')
    (home / "file.txt").write_text("no folder")

    assert problems(text) == [
        f"[profiles.editor] upload_from names {folder!r}: no folder is there now, and attach_file "
        f"sends nothing from it" for folder in ("~/repots", f"{home}/file.txt")]

    (home / "repots").mkdir()
    assert len(problems(text)) == 1


@pytest.fixture
def locked(home: Path) -> Iterator[Path]:
    """A folder whose insides the user may not look at, with one in it."""
    made = home / "locked"
    (made / "reports").mkdir(parents=True)
    made.chmod(0)
    yield made
    made.chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root looks into every folder")
def test_a_folder_that_cannot_be_looked_at_is_named_and_the_rest_is_told(
    problems: Problems, locked: Path
) -> None:
    long = f"~/{'a' * 300}"

    told = problems(_profile(f'upload_from = ["~/locked/reports", "{long}", "~/repots"]\n'
                             'create_options = ["loans.Stauts"]'))

    said = "[profiles.editor] upload_from names"
    assert told == [
        (f"{said} '~/locked/reports': it cannot be looked at (Permission denied), and "
         "attach_file sends nothing from it"),
        (f"{said} {long!r}: it cannot be looked at (File name too long), and attach_file sends "
         "nothing from it"),
        f"{said} '~/repots': no folder is there now, and attach_file sends nothing from it",
        ("[profiles.editor] create_options names 'loans.Stauts', but loans has no property "
         "'Stauts': no option is made there")]


@pytest.mark.parametrize("folder", ["/", "~", "{home}/.."])
def test_the_home_folder_or_one_that_holds_it_is_named(
    problems: Problems, home: Path, folder: str
) -> None:
    spelled = folder.format(home=home)

    assert problems(_profile(f'upload_from = ["~/reports", "{spelled}", "~/repots"]')) == [
        (f"[profiles.editor] upload_from names {spelled!r}, the home folder or one that holds "
         "it: name a folder inside it; until then attach_file sends nothing by this profile"),
        ("[profiles.editor] upload_from names '~/repots': no folder is there now, and "
         "attach_file sends nothing from it")]


def test_a_field_to_make_options_in_that_the_collection_lacks_is_named(
    problems: Problems,
) -> None:
    """As Notion spells it: a write compares the name so."""
    fields = '["loans.Name", "loans.name", "loans.Stauts"]'

    assert problems(_profile(f"create_options = {fields}")) == [
        f"[profiles.editor] create_options names 'loans.{field}', but loans has no property "
        f"{field!r}: no option is made there" for field in ("name", "Stauts")]


def test_of_a_collection_that_cannot_be_read_no_field_is_told_of(
    problems: Problems, sync_db: SyncDb
) -> None:
    sync_db.conn.execute("DELETE FROM sync_state WHERE collection = 'loans'")

    told = problems(_profile('create_options = ["loans.Stauts"]'))

    assert [line.split()[0] for line in told if "loans" in line] == ["loans:"]


def test_of_a_collection_found_while_the_answer_is_made_no_field_is_told_of(
    problems: Problems, sync_db: SyncDb
) -> None:
    """The answer is of the collections there were when it began: it knows no field of this
    one, and the next answer does."""
    found = Source(name="shelves", data_source_id=ds_id(99))

    def finds() -> None:
        write.ensure_source(sync_db.conn, found, title="Shelves")
        write.store_schema(sync_db.conn, found, schema("branches"), NOW)

    text = _profile('create_options = ["shelves.Stauts"]').replace('"loans"', '"shelves"')

    assert problems(text, meanwhile=finds) == []
    assert [line for line in problems(text) if "'shelves.Stauts'" in line]


def test_only_the_profiles_this_server_may_write_by_are_looked_at(problems: Problems) -> None:
    """Another's `~` is another home, and one with no roots is for another launcher."""
    wrong = 'upload_from = ["~/repots"]'
    text = (_profile("") + _profile(wrong, "other")
            + _profile(f'{wrong}\nroots = ["/work"]', "rooted"))

    assert problems(text) == []
    assert [line.split()[0] for line in problems(text, None)] == ["[profiles.rooted]"]


def test_a_profile_file_that_cannot_be_used_is_told_of_in_access_alone(
    problems: Problems,
) -> None:
    assert problems("[profiles.editor") == []
    assert problems(_profile("", "other")) == []
