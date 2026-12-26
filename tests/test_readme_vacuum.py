"""The command README gives to take back the space of the database, run as it is written.

SQLite does not promise that the rows of `pages` keep their numbers through it, and the
index of page bodies stands on them: the command drops the index first, and the next
start of the sync builds it again from the bodies it keeps. The database is a synthetic
file of the test's own; every name and text is invented.
"""

from __future__ import annotations

import re
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from support import sqlite3_programs
from test_body_index import PAGES, Host, host, numbered  # noqa: F401 - fixtures

README = Path(__file__).resolve().parents[1] / "README.md"
INDEX = {"body_search", "body_search_next"}


def command() -> list[str]:
    """The one `sqlite3` command of README that compacts the database, by its words."""
    found = [line.strip() for line in README.read_text(encoding="utf-8").splitlines()
             if re.match(r"\s*sqlite3 .*VACUUM", line)]
    assert len(found) == 1, found
    program, path, sql = shlex.split(found[0])
    assert (program, path) == ("sqlite3", "/path/to/trove.db")
    return [program, sql]


def built(host: Host) -> None:  # noqa: F811
    """The index whole, and another being built beside it, as a stop in a build leaves them."""
    host.start()
    host.drain()
    host.conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS body_search_next USING fts5("
                      "text, content='', contentless_delete=1)")
    assert host.tables() == INDEX
    assert host.found("mark_11") == {PAGES[0]}


def built_again(host: Host) -> None:  # noqa: F811
    assert host.tables() == set()

    host.start()
    host.drain()

    assert host.tables() == {"body_search"}
    assert [host.found(f"mark_{n}") for n in range(11, 18)] == [{page} for page in PAGES]


def test_after_the_command_of_readme_the_index_is_built_again(
    numbered: Host  # noqa: F811
) -> None:
    built(numbered)

    numbered.conn.executescript(command()[1])

    built_again(numbered)


PROGRAMS = sqlite3_programs()


def ran(program: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([program, *arguments], check=False, capture_output=True, text=True,
                          timeout=60)


def takes_the_index(program: str) -> bool:
    """Whether this `sqlite3` can make a table like the index, and so drop it."""
    return ran(program, ":memory:", "CREATE VIRTUAL TABLE t USING fts5("
                                    "text, content='', contentless_delete=1)").returncode == 0


def copied(host: Host, path: Path) -> Path:  # noqa: F811
    built(host)
    with sqlite3.connect(path) as copy:
        host.conn.backup(copy)
    copy.close()
    return path


def held(path: Path) -> tuple[set[str], int]:
    """The names in the database and how many pages it has."""
    with sqlite3.connect(path) as conn:
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        pages = conn.execute("SELECT count(*) FROM pages").fetchone()[0]
    conn.close()
    return names, pages


def left_as_it_was(path: Path, sql: str, program: str) -> str:
    """The command refused by `program`, the database not touched; what it said."""
    before, whole = held(path), path.read_bytes()

    refused = ran(program, str(path), sql)

    assert refused.returncode != 0
    assert path.read_bytes() == whole
    assert held(path) == before
    assert INDEX <= before[0]
    return refused.stderr


# How a `sqlite3` that cannot run the command ends, as README has it.
REASONS = ("no such module: fts5", 'unrecognized option: "contentless_delete"')


def told_in_readme(said: str) -> None:
    # Some versions put the code of the error after it: " (1)".
    words = re.sub(r" \(\d+\)$", "", said.strip())
    reasons = [reason for reason in REASONS if words.endswith(reason)]
    assert reasons, said
    assert f"`{reasons[0]}`" in README.read_text(encoding="utf-8")


@pytest.mark.parametrize("reason", REASONS)
@pytest.mark.parametrize("before", [
    "Error: in prepare, ", "Error: stepping, ", "Error in 2nd command line argument: "])
@pytest.mark.parametrize("after", ["", " (1)"], ids=["no code", "a code"])
def test_the_reason_of_readme_is_known_among_the_words_of_any_sqlite3(
    before: str, reason: str, after: str
) -> None:
    """What comes before the reason, and whether the code of the error comes after it,
    differs from one version of `sqlite3` to another."""
    told_in_readme(f"{before}{reason}{after}\n")


def test_each_sqlite3_is_found_once_in_the_order_of_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    x, y = (tmp_path / name / "sqlite3" for name in "xy")
    for program in (x, y):
        program.parent.mkdir()
        program.write_text("#!/bin/sh\n")
        program.chmod(0o755)
    system = [one for one in ["/usr/bin/sqlite3"] if Path(one).exists()]

    monkeypatch.setenv("PATH", f"{x.parent}:{y.parent}:{x.parent}")
    assert sqlite3_programs() == [str(x), str(y), *system]
    monkeypatch.setenv("PATH", f"/usr/bin:{y.parent}")
    assert sqlite3_programs() == [*system, str(y)]


@pytest.mark.parametrize("program", PROGRAMS or [
    pytest.param("", marks=pytest.mark.skip(reason="no sqlite3 on this system"))])
def test_each_sqlite3_of_the_system_does_as_readme_says(
    numbered: Host, tmp_path: Path, program: str  # noqa: F811
) -> None:
    path = copied(numbered, tmp_path / "trove.db")
    sql = command()[1]
    if not takes_the_index(program):
        assert (sys.platform, program) != ("darwin", "/usr/bin/sqlite3")  # README sends there
        told_in_readme(left_as_it_was(path, sql, program))
        return
    names, pages = held(path)

    done = ran(program, str(path), sql)

    assert (done.returncode, done.stderr) == (0, "")
    assert held(path) == ({name for name in names if not name.startswith("body_search")}, pages)


@pytest.mark.parametrize(("known", "unknown"), [
    ("fts5", "no_fts5"), ("contentless_delete", "no_such_option")])
def test_a_sqlite3_that_does_not_know_the_index_leaves_the_database_as_it_was(
    numbered: Host, tmp_path: Path, known: str, unknown: str  # noqa: F811
) -> None:
    """A `sqlite3` without FTS5, and one older than `contentless_delete`, are on few systems:
    the index is of a module, and with an option, that no `sqlite3` knows."""
    program = next(filter(takes_the_index, PROGRAMS), None)
    if program is None:
        pytest.skip(f"no sqlite3 with FTS5 on this system: {PROGRAMS}")
    path = copied(numbered, tmp_path / "trove.db")
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA writable_schema = ON")
        changed = conn.execute(
            "UPDATE sqlite_master SET sql = replace(sql, ?, ?) "
            "WHERE name IN ('body_search', 'body_search_next')", (known, unknown)).rowcount
    conn.close()
    assert changed == 2

    said = left_as_it_was(path, command()[1], program)

    assert unknown in said
    told_in_readme(said.replace(unknown, known))
