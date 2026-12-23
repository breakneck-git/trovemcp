"""The commands answer --help and --version before they read any config, and end with
2 on one they cannot begin with."""

from __future__ import annotations

import os
import subprocess
import sys
from importlib import metadata
from pathlib import Path

import pytest

COMMANDS = ["trove", "trovemcp", "trove-sync"]


# An account no system has: `~` before it stands for no folder.
NO_HOME = "~no-such-account-here"


def _run(command: str, *flags: str, home: Path, **given: str) -> subprocess.CompletedProcess[str]:
    """The command started where there is no config to find, with `given` in its
    environment."""
    env = {name: value for name, value in os.environ.items()
           if not name.startswith(("TROVE_", "XDG_"))}
    env |= {"HOME": str(home), **given}
    return subprocess.run(
        [str(Path(sys.executable).with_name(command)), *flags], env=env, cwd=home, input="",
        check=False, capture_output=True, text=True, timeout=60,
    )


@pytest.mark.parametrize("command", COMMANDS)
def test_help_needs_no_config(command: str, tmp_path: Path) -> None:
    done = _run(command, "--help", home=tmp_path)

    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("usage:")
    assert "TROVE_CONFIG" in done.stdout


@pytest.mark.parametrize("command", COMMANDS)
def test_version_needs_no_config(command: str, tmp_path: Path) -> None:
    done = _run(command, "--version", home=tmp_path)

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().endswith(metadata.version("trovemcp"))


@pytest.mark.parametrize("text", [
    pytest.param(None, id="no-config"),
    pytest.param("[sync", id="no-toml"),
    pytest.param("[nothing]\n", id="unknown-key"),
])
@pytest.mark.parametrize("command", COMMANDS)
def test_a_config_it_cannot_begin_with_ends_the_command_with_2(
    command: str, text: str | None, tmp_path: Path
) -> None:
    if text is not None:
        folder = tmp_path / ".config" / "trove"
        folder.mkdir(parents=True)
        (folder / "trove.toml").write_text(text)

    done = _run(command, home=tmp_path)

    assert done.returncode == 2, done.stderr
    assert "trove.toml" in done.stderr
    assert "Traceback" not in done.stderr
    assert done.stdout == ""


@pytest.mark.parametrize("args", [[command] for command in COMMANDS]
                         + [["trove-export-check", "out"]], ids=lambda args: args[0])
def test_a_config_under_no_home_ends_the_command_with_2(args: list[str], tmp_path: Path) -> None:
    done = _run(*args, home=tmp_path, TROVE_CONFIG=f"{NO_HOME}/trove.toml")

    assert done.returncode == 2, done.stderr
    # The check tells everything on stdout, the others on stderr.
    said = done.stdout + done.stderr
    assert len(said.splitlines()) == 1, said
    assert f"no home folder for '{NO_HOME}/trove.toml'" in said


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
@pytest.mark.parametrize("args", [[command] for command in COMMANDS]
                         + [["trove-export-check", "out"]], ids=lambda args: args[0])
def test_a_config_folder_closed_to_the_account_ends_the_command_with_2(
    args: list[str], tmp_path: Path
) -> None:
    folder = tmp_path / ".config" / "trove"
    folder.mkdir(parents=True)
    folder.chmod(0)
    try:
        done = _run(*args, home=tmp_path)
    finally:
        folder.chmod(0o700)

    assert done.returncode == 2, done.stderr
    said = done.stdout + done.stderr
    assert len(said.splitlines()) == 1, said
    assert "trove.toml" in said


HOST = """[hosts.here]
role = "primary"
db_path = "t.db"
incremental_interval_s = 60
"""
WRITE = '[write]\nsocket = "/s"\nprofiles = "p.toml"\n'


@pytest.mark.parametrize(("text", "given"), [
    pytest.param(HOST.replace("t.db", f"{NO_HOME}/t.db"), {}, id="db_path"),
    pytest.param(HOST + f'export_dir = "{NO_HOME}/out"\n', {}, id="export_dir"),
    pytest.param(HOST + WRITE.replace('"/s"', f'"{NO_HOME}/s"'), {}, id="socket"),
    pytest.param(HOST + WRITE.replace("p.toml", f"{NO_HOME}/p.toml"), {}, id="profiles"),
    pytest.param(HOST, {"TROVE_DB": f"{NO_HOME}/t.db"}, id="TROVE_DB"),
])
@pytest.mark.parametrize("command", ["trove", "trove-sync"])
def test_a_path_under_no_home_ends_the_command_with_2(
    command: str, text: str, given: dict[str, str], tmp_path: Path
) -> None:
    config = tmp_path / "trove.toml"
    config.write_text(text)

    done = _run(command, home=tmp_path, TROVE_CONFIG=str(config), **given)

    assert done.returncode == 2, done.stderr
    assert len(done.stderr.splitlines()) == 1, done.stderr
    assert f"no home folder for '{NO_HOME}/" in done.stderr


# What an earlier version took, by the place the refusal names: as a config held it, and
# what the refusal says to do instead. The key of [sync] first: the config begins with it.
REMOVED = {
    "[sync] writeback_max_per_pass": ("writeback_max_per_pass = 50\n", "it was the limit of"),
    "source 'loans' [sources.writeback]": (
        '[[sources]]\nname = "loans"\n[sources.writeback]\ncompleted_field = "p1"\n',
        "update_page"),
    "[briefing]": ('[[briefing.sections]]\ntitle = "loans"\ncollection = "loans"\n',
                   "query or aggregate"),
    "[dossier]": ("[dossier]\nlimit = 10\n", "What points at a page"),
}


@pytest.mark.parametrize("held", [
    *(pytest.param([one], id=one) for one in REMOVED), pytest.param(list(REMOVED), id="all"),
])
@pytest.mark.parametrize("command", [*COMMANDS, "trove-export-check"])
def test_a_config_with_what_is_removed_is_refused_in_one_line_that_names_each(
    command: str, held: list[str], tmp_path: Path
) -> None:
    config = tmp_path / ".config" / "trove" / "trove.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[sync]\n" + "\n".join(REMOVED[table][0] for table in held))

    done = _run(command, *([str(tmp_path)] if command == "trove-export-check" else []),
                home=tmp_path)

    assert done.returncode == 2, done.stderr
    (line,) = (done.stdout + done.stderr).splitlines()
    assert str(config) in line and "delete" in line
    for table, (_, instead) in REMOVED.items():
        assert (table in line) == (instead in line) == (table in held), line
