import re
from pathlib import Path

import pytest

from trove.config import Scenarios, find_config
from trove.errors import ConfigInvalid, ConfigNotFound, TroveError
from trove.scenarios import load_scenarios


def test_the_config_path_comes_from_the_environment_first(
    tmp_path: Path, monkeypatch
) -> None:
    chosen = tmp_path / "elsewhere.toml"
    chosen.write_text('[sync]\n')
    monkeypatch.setenv("TROVE_CONFIG", str(chosen))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "trove.toml").write_text('[sync]\n')

    assert find_config() == chosen


def test_without_the_environment_the_working_directory_is_not_read(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    (work / "trove.toml").write_text('[sync]\n')
    monkeypatch.delenv("TROVE_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(work)

    with pytest.raises(ConfigNotFound) as raised:
        find_config()

    assert str(work) not in str(raised.value)


def test_without_the_environment_the_per_user_config_is_used(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "home"
    mine = home / ".config" / "trove" / "trove.toml"
    mine.parent.mkdir(parents=True)
    mine.write_text('[sync]\n')
    work = tmp_path / "work"
    work.mkdir()
    (work / "trove.toml").write_text('[sync]\n')
    monkeypatch.delenv("TROVE_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(work)

    assert find_config() == mine


def test_a_missing_config_says_where_it_was_looked_for(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("TROVE_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)

    with pytest.raises(ConfigNotFound) as raised:
        find_config()

    assert "TROVE_CONFIG" in str(raised.value)
    assert "trove.toml" in str(raised.value)


def test_scenarios_are_read_from_the_briefing_and_dossier_tables(tmp_path: Path) -> None:
    path = tmp_path / "trove.toml"
    path.write_text(
        '[briefing]\ntoday_token = "@today"\n\n'
        '[[briefing.sections]]\ntitle = "live"\ncollection = "loans"\n\n'
        '[dossier]\nlimit = 7\nprojects_collection = "areas"\n'
    )

    scenarios = load_scenarios(path)

    assert [s["title"] for s in scenarios.briefing_sections] == ["live"]
    assert scenarios.today_token == "@today"
    assert (scenarios.dossier_limit, scenarios.projects_collection) == (7, "areas")


def test_scenarios_default_when_the_file_declares_none(tmp_path: Path) -> None:
    path = tmp_path / "trove.toml"
    path.write_text("[sync]\n")

    scenarios = load_scenarios(path)

    assert scenarios.briefing_sections == ()
    assert (scenarios.today_token, scenarios.dossier_limit) == ("$today", 25)
    assert scenarios.projects_collection is None


@pytest.mark.parametrize(
    "dossier",
    ['limit = "ten"', "limit = -1", "projects_collection = 3", 'projects_collection = ""'],
)
def test_a_bad_dossier_key_names_the_key(tmp_path: Path, dossier: str) -> None:
    path = tmp_path / "trove.toml"
    path.write_text(f"[dossier]\n{dossier}\n")

    with pytest.raises(TroveError) as raised:
        load_scenarios(path)

    assert "[dossier]" in str(raised.value)


@pytest.mark.parametrize(
    "line, key",
    [
        ('sort = ["target"]', "sort"),
        ("sort = 3", "sort"),
        ('fields = "Name"', "fields"),
        ('fields = ["Name", 2]', "fields"),
    ],
)
def test_a_briefing_section_with_bad_fields_or_sort_is_refused_on_load(
    tmp_path: Path, line: str, key: str
) -> None:
    """`sort = ["x"]` raised TypeError in the briefing itself, past its error handling."""
    path = tmp_path / "trove.toml"
    path.write_text(
        '[[briefing.sections]]\ntitle = "Open"\ncollection = "loans"\n' f"{line}\n"
    )

    with pytest.raises(ConfigInvalid) as raised:
        load_scenarios(path)

    assert "briefing" in str(raised.value) and key in str(raised.value)


@pytest.mark.parametrize(
    "text, label, key",
    [
        ("[dossier]\nprojects_colection = \"areas\"\n", "[dossier]", "projects_colection"),
        ("[briefing]\ntoday_tokn = \"@today\"\n", "[briefing]", "today_tokn"),
        (('[[briefing.sections]]\ntitle = "a"\ncollection = "loans"\n\n'
         '[[briefing.sections]]\ntitle = "b"\ncollection = "loans"\nsrot = "Name"\n'),
         "[[briefing.sections]] #2", "srot"),
    ],
)
def test_a_key_no_scenario_reads_is_refused_with_its_table_and_name(
    tmp_path: Path, text: str, label: str, key: str
) -> None:
    """A typo once turned the dossier or a part of a section off in silence."""
    path = tmp_path / "trove.toml"
    path.write_text(text)

    with pytest.raises(ConfigInvalid) as raised:
        load_scenarios(path)

    assert f"{label} has no key {key!r}" in str(raised.value)
    assert str(path) in str(raised.value)


@pytest.mark.parametrize(
    "section, key",
    [
        ('collection = "loans"\n', "title"),
        ('title = "open"\n', "collection"),
        ('title = ""\ncollection = "loans"\n', "title"),
        ('title = "open"\ncollection = 3\n', "collection"),
    ],
)
def test_a_section_without_its_title_or_collection_is_refused_on_load(
    tmp_path: Path, section: str, key: str
) -> None:
    """Such a section once loaded, and the briefing broke on it with a KeyError."""
    path = tmp_path / "trove.toml"
    path.write_text(
        '[[briefing.sections]]\ntitle = "a"\ncollection = "loans"\n\n'
        f"[[briefing.sections]]\n{section}"
    )

    with pytest.raises(ConfigInvalid) as raised:
        load_scenarios(path)

    assert f"[[briefing.sections]] #2 {key} must be a non-empty string" in str(raised.value)
    assert str(path) in str(raised.value)


def test_every_key_a_scenario_reads_loads(tmp_path: Path) -> None:
    path = tmp_path / "trove.toml"
    path.write_text(
        '[briefing]\ntoday_token = "@today"\n\n'
        '[[briefing.sections]]\ntitle = "open"\ncollection = "loans"\n'
        'where = { Status = "Open" }\nfields = ["Name"]\nsort = "Name"\nlimit = 5\n'
        'state = "open"\n\n'
        '[[briefing.sections]]\ntitle = "by week"\ncollection = "loans"\n'
        'group_by = "Due"\nbucket = "week"\n\n'
        '[dossier]\nlimit = 7\nprojects_collection = "areas"\n'
    )

    scenarios = load_scenarios(path)

    assert [s["title"] for s in scenarios.briefing_sections] == ["open", "by week"]


def test_a_config_that_does_not_parse_says_where_and_why(tmp_path: Path) -> None:
    broken = tmp_path / "trove.toml"
    broken.write_text('[dossier]\nlimit "no equals sign"\n')

    with pytest.raises(TroveError) as raised:
        load_scenarios(broken)

    assert str(broken) in str(raised.value)
    assert "line 2" in str(raised.value)


def test_briefing_sections_that_are_not_tables_are_refused_with_a_sentence(
    tmp_path: Path,
) -> None:
    """`sections = ["live"]` is a plausible mistake and raised AttributeError."""
    wrong = tmp_path / "trove.toml"
    wrong.write_text('[briefing]\nsections = ["live"]\n')

    with pytest.raises(TroveError) as raised:
        load_scenarios(wrong)

    assert "briefing" in str(raised.value)


def test_the_example_config_shows_a_briefing_and_a_dossier_commented_out(
    tmp_path: Path,
) -> None:
    """trove.example.toml is the config a new user copies: it makes no tool over
    collections that are not theirs, and its scenarios load once uncommented."""
    example = Path(__file__).resolve().parents[1] / "trove.example.toml"
    assert load_scenarios(example) == Scenarios()

    before, rest = example.read_text(encoding="utf-8").split("\n# -- dossier ")
    shown, after = rest.split("\n# -- export contract ")
    shown = re.sub(r"^# (?=\[|[a-z_]+ = )", "", shown, flags=re.MULTILINE)
    copy = tmp_path / "trove.toml"
    copy.write_text(f"{before}\n# -- dossier {shown}\n# -- export contract {after}")
    scenarios = load_scenarios(copy)
    assert scenarios.projects_collection == "example_places"
    assert [s["title"] for s in scenarios.briefing_sections] == [
        "overdue", "open items by place", "log by week", "cost by place"
    ]
    assert scenarios.dossier_limit == 10


@pytest.mark.parametrize("line, key", [
    ('offset = "1"', "offset"),
    ("offset = true", "offset"),
    ('include_empty = "no"', "include_empty"),
    ("value_field = 1", "value_field"),
    ('value_field = ["Fee"]', "value_field"),
    ("limit = '5'", "limit"),
    ("limit = true", "limit"),
    ("where = 'x'", "where"),
])
def test_a_section_argument_of_the_wrong_type_is_refused_on_load(
    tmp_path: Path, line: str, key: str
) -> None:
    """`offset = "1"` raised TypeError in the briefing itself, past its error handling."""
    path = tmp_path / "trove.toml"
    path.write_text(f'[[briefing.sections]]\ntitle = "a"\ncollection = "loans"\n{line}\n')

    with pytest.raises(ConfigInvalid) as raised:
        load_scenarios(path)

    assert key in str(raised.value)


@pytest.mark.parametrize("key", ["answer", "calendar"])
def test_what_the_briefing_supplies_itself_is_no_key_of_a_section(
    tmp_path: Path, key: str
) -> None:
    path = tmp_path / "trove.toml"
    path.write_text(f'[[briefing.sections]]\ntitle = "a"\ncollection = "loans"\n{key} = "x"\n')

    with pytest.raises(ConfigInvalid) as raised:
        load_scenarios(path)

    assert f"has no key {key!r}" in str(raised.value)
