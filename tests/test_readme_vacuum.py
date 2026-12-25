"""The command README gives to take back the space of the database, run as it is written.

SQLite does not promise that the rows of `pages` keep their numbers through it, and the
index of page bodies stands on them: the command drops the index first, and the next
start of the sync builds it again from the bodies it keeps. The database is a synthetic
file of the test's own; every name and text is invented.
"""

from __future__ import annotations

import re
import shlex
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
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


@pytest.mark.skipif(shutil.which("sqlite3") is None, reason="no sqlite3 on this system")
def test_the_sqlite3_of_the_system_runs_the_command_of_readme(
    numbered: Host, tmp_path: Path  # noqa: F811
) -> None:
    """The index is of FTS5: a `sqlite3` built without it could not drop it."""
    built(numbered)
    path = tmp_path / "trove.db"
    with sqlite3.connect(path) as copy:
        numbered.conn.backup(copy)
    copy.close()
    program, sql = command()

    ran = subprocess.run([program, str(path), sql], check=False, capture_output=True, text=True,
                         timeout=60)

    assert (ran.returncode, ran.stderr) == (0, "")
    with sqlite3.connect(path) as conn:
        left = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        pages = conn.execute("SELECT count(*) FROM pages").fetchone()[0]
    conn.close()
    assert not {name for name in left if name.startswith("body_search")}
    assert pages == numbered.conn.execute("SELECT count(*) FROM pages").fetchone()[0]
