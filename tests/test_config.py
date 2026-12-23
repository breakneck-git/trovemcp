from pathlib import Path

import pytest

from trove.config import find_config
from trove.errors import ConfigInvalid, ConfigNotFound
from trove.settings import load_settings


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


def test_a_config_that_does_not_parse_says_where_and_why(tmp_path: Path) -> None:
    broken = tmp_path / "trove.toml"
    broken.write_text('[sync]\ntimezone "no equals sign"\n')

    with pytest.raises(ConfigInvalid) as raised:
        load_settings(broken)

    assert str(broken) in str(raised.value)
    assert "line 2" in str(raised.value)
