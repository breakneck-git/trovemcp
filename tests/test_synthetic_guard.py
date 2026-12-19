"""The repository carries only synthetic ids; a deployment's names stay out.

A synthetic id starts with eight zeros (`00000000-0000-4000-8000-…`, see
conftest.py). Anything else shaped like a Notion id — a hyphenated UUID or 32 hex
digits — is probably real, and the repository is published: no tracked file (the
code, the tests, the examples, README and the docs) and no commit message may
carry one. This reads the files as text, so a shortened full run would let one
through.

Whoever deploys Trove can also keep their own ids, hosts, paths and account names
out of the repository: `TROVE_DEPLOYMENT_GUARD` names a TOML file, kept outside
the repository, that lists them (see `load_deployment_guard`). Without it the two
tests that scan tracked files for them are skipped.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
HEX32 = r"[0-9a-f]{32}"
# Not part of a longer run of hex digits or hyphenated id.
SHAPE = re.compile(rf"(?<![0-9a-z-])({UUID}|{HEX32})(?![0-9a-z-])", re.IGNORECASE)


def real_looking_ids(text: str) -> list[tuple[int, str]]:
    """(line number, id) of every id-shaped string that does not start 00000000."""
    found = []
    for number, line in enumerate(text.splitlines(), start=1):
        for match in SHAPE.finditer(line):
            if not match.group(1).startswith("00000000"):
                found.append((number, match.group(1)))
    return found


def scanned_files(root: Path | None = None) -> list[Path]:
    """Every tracked file, and the tests and examples not added to git yet."""
    root = ROOT if root is None else root
    files = set(tracked_files(root))
    files |= set((root / "tests").rglob("*.py"))
    files |= {p for p in (root / "examples").rglob("*") if p.is_file()}
    return sorted(p for p in files if "__pycache__" not in p.parts)


def file_ids(root: Path | None = None) -> list[str]:
    """`path:line: id` of every id that is not synthetic in a scanned file."""
    root = ROOT if root is None else root
    return [
        f"{path.relative_to(root)}:{number}: {found}"
        for path in scanned_files(root)
        for number, found in real_looking_ids(
            path.read_text(encoding="utf-8", errors="replace")
        )
    ]


def commit_messages(root: Path | None = None) -> list[tuple[str, str]]:
    """(sha, message) of every commit reachable from HEAD."""
    out = subprocess.run(
        ["git", "log", "-z", "--format=%H%n%B"],
        cwd=ROOT if root is None else root, capture_output=True, check=True,
    ).stdout.decode("utf-8", errors="replace")
    return [
        (entry.split("\n", 1)[0], entry.split("\n", 1)[1] if "\n" in entry else "")
        for entry in out.split("\0")
        if entry.strip()
    ]


def commit_message_ids(root: Path | None = None) -> list[str]:
    """`sha: id` of every id that is not synthetic in a commit message."""
    return [
        f"{sha[:12]}: {found}"
        for sha, message in commit_messages(root)
        for _, found in real_looking_ids(message)
    ]


def test_no_real_ids_in_tracked_files() -> None:
    violations = file_ids()
    assert not violations, "ids that are not synthetic (00000000-…):\n" + "\n".join(
        violations
    )


def test_no_real_ids_in_commit_messages() -> None:
    violations = commit_message_ids()
    assert not violations, "ids that are not synthetic in commit messages:\n" + (
        "\n".join(violations)
    )


def test_guard_flags_ids_that_are_not_synthetic() -> None:
    # Assembled from pieces so this file does not trip the guard itself.
    hyphenated = "-".join(["abcdef12", "3456", "4789", "8abc", "def012345678"])  # noqa: FLY002
    plain = "a1b2c3d4" * 4
    synthetic = "00000000-0000-4000-8000-0000000000a1"
    text = f"ok = '{synthetic}'\nbad = '{hyphenated}'\nalso = '{plain}'\n"
    assert real_looking_ids(text) == [(2, hyphenated), (3, plain)]


def test_guard_scans_something() -> None:
    assert any(p.name == "conftest.py" for p in scanned_files())
    assert any("examples" in p.parts for p in scanned_files())
    names = {p.relative_to(ROOT).as_posix() for p in scanned_files()}
    assert {"README.md", "src/trove/server.py", "CONTRIBUTING.md"} <= names


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=Example", "-c", "user.email=dev@example.com",
         "-c", "commit.gpgsign=false", *args],
        cwd=root, capture_output=True, check=True,
    )


def test_guard_skips_bytecode_caches(tmp_path: Path) -> None:
    """A .pyc carries the absolute path of the clone it was compiled in, and that
    path may hold an id-shaped segment; it is not a source."""
    _git(tmp_path, "init", "-q")
    (tmp_path / "tests").mkdir()
    (tmp_path / "examples" / "__pycache__").mkdir(parents=True)
    (tmp_path / "examples" / "make.py").write_text("x = 1\n")
    (tmp_path / "examples" / "__pycache__" / "make.cpython-313.pyc").write_bytes(b"\0")
    (tmp_path / "tests" / "__pycache__").mkdir()
    (tmp_path / "tests" / "__pycache__" / "t.cpython-313.pyc").write_bytes(b"\0")

    assert [p.name for p in scanned_files(tmp_path)] == ["make.py"]


def test_an_id_in_the_code_readme_docs_or_a_commit_message_is_found(
    tmp_path: Path,
) -> None:
    # Assembled from pieces so this file does not trip the guard itself.
    real = "-".join(["abcdef12", "3456", "4789", "8abc", "def012345678"])  # noqa: FLY002
    synthetic = "00000000-0000-4000-8000-0000000000a1"
    _git(tmp_path, "init", "-q")
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "mod.py").write_text(f"ID = '{real}'\n")
    (tmp_path / "README.md").write_text(f"ok {synthetic}\nsee {real}\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text(f"{real.replace('-', '')}\n")
    (tmp_path / "notes.txt").write_text("not tracked: " + real + "\n")
    _git(tmp_path, "add", "src", "README.md", "docs")
    _git(tmp_path, "commit", "-q", "-m", f"Add the page\n\nIt is {real}.")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", f"Clean, {synthetic}")

    assert file_ids(tmp_path) == [
        f"README.md:2: {real}",
        f"docs/guide.md:1: {real.replace('-', '')}",
        f"src/pkg/mod.py:1: {real}",
    ]
    [(sha, _)] = [c for c in commit_messages(tmp_path) if real in c[1]]
    assert commit_message_ids(tmp_path) == [f"{sha[:12]}: {real}"]


def test_guard_reads_every_commit_message() -> None:
    assert len(commit_messages()) >= 1
    assert all(len(sha) == 40 for sha, _ in commit_messages())


# -- a deployment's own ids, hosts, paths and accounts, from a file outside git ----

GUARD_ENV = "TROVE_DEPLOYMENT_GUARD"


@dataclass(frozen=True)
class DeploymentGuard:
    """What one deployment keeps out of the repository.

    `id_hashes`: sha256 of each id, lowercase without dashes — the ids themselves
    stay out of the guard file too. `words`: hosts, paths, account names, matched
    in any case. `allowed`: text removed from a line before it is scanned for
    words, such as the public address of the repository. `skip_files`: paths,
    relative to the root, not scanned for words, such as a licence that names its
    copyright holder.
    """

    id_hashes: frozenset[str] = frozenset()
    words: tuple[str, ...] = ()
    allowed: tuple[str, ...] = ()
    skip_files: frozenset[str] = field(default_factory=frozenset)

    @property
    def word_pattern(self) -> re.Pattern[str] | None:
        if not self.words:
            return None
        return re.compile("|".join(re.escape(w) for w in self.words), re.IGNORECASE)


def load_deployment_guard(path: Path) -> DeploymentGuard:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return DeploymentGuard(
        id_hashes=frozenset(h.lower() for h in data.get("id_hashes", [])),
        words=tuple(data.get("words", [])),
        allowed=tuple(data.get("allowed", [])),
        skip_files=frozenset(data.get("skip_files", [])),
    )


def guard_from_environment(environ: dict[str, str]) -> DeploymentGuard | str:
    """The guard `TROVE_DEPLOYMENT_GUARD` names, or why there is none."""
    where = environ.get(GUARD_ENV)
    if not where:
        return f"{GUARD_ENV} is not set: no deployment's names to keep out"
    path = Path(where)
    if not path.is_file():
        return f"{GUARD_ENV} {path} is not a file"
    return load_deployment_guard(path)


@pytest.fixture(scope="module")
def deployment_guard() -> DeploymentGuard:
    guard = guard_from_environment(dict(os.environ))
    if isinstance(guard, str):
        pytest.skip(guard)
    return guard


def _id_hash(found: str) -> str:
    return hashlib.sha256(found.replace("-", "").lower().encode()).hexdigest()


# Every window of 32 hex digits, overlapping: with the dashes dropped a UUID is
# one too, and no boundary is asked for, so an id glued to a slug or a letter
# is still found.
HEX_WINDOW = re.compile(r"(?=([0-9a-f]{32}))")


def deployment_ids(text: str, guard: DeploymentGuard) -> list[tuple[int, str]]:
    """(line number, id) of every 32-hex window whose hash the guard lists."""
    return [
        (number, found)
        for number, line in enumerate(text.splitlines(), start=1)
        for found in HEX_WINDOW.findall(line.replace("-", "").lower())
        if _id_hash(found) in guard.id_hashes
    ]


def deployment_words(text: str, guard: DeploymentGuard) -> list[tuple[int, str]]:
    pattern = guard.word_pattern
    if pattern is None:
        return []
    found = []
    for number, line in enumerate(text.splitlines(), start=1):
        for allowed in guard.allowed:
            line = line.replace(allowed, "")
        found += [(number, m.group(0)) for m in pattern.finditer(line)]
    return found


def tracked_files(root: Path | None = None) -> list[Path]:
    root = ROOT if root is None else root
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True
    ).stdout.decode().split("\0")
    return sorted(root / name for name in listed if name and (root / name).is_file())


def test_no_deployment_ids_in_tracked_files(deployment_guard: DeploymentGuard) -> None:
    """Not only tests: the whole repository is published, so no tracked file may
    carry an id the guard lists."""
    violations = []
    for path in tracked_files():
        text = path.read_text(encoding="utf-8", errors="replace")
        for number, _ in deployment_ids(text, deployment_guard):
            violations.append(f"{path.relative_to(ROOT)}:{number}")
    assert not violations, "listed ids in tracked files:\n" + "\n".join(violations)


def test_no_deployment_hosts_paths_or_accounts_in_tracked_files(
    deployment_guard: DeploymentGuard,
) -> None:
    violations = []
    for path in tracked_files():
        if path.relative_to(ROOT).as_posix() in deployment_guard.skip_files:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for number, found in deployment_words(text, deployment_guard):
            violations.append(f"{path.relative_to(ROOT)}:{number}: {found}")
    assert not violations, "listed names in tracked files:\n" + "\n".join(violations)


def test_tracked_files_are_listed() -> None:
    names = {p.name for p in tracked_files()}
    assert {"pyproject.toml", "conftest.py"} <= names


# -- the guard's own mechanics, on synthetic values --------------------------------

SYNTHETIC_A1 = "00000000-0000-4000-8000-0000000000a1"
SYNTHETIC_A2 = "00000000-0000-4000-8000-0000000000a2"


def test_guard_file_is_read(tmp_path: Path) -> None:
    path = tmp_path / "guard.toml"
    path.write_text(
        f'id_hashes = ["{_id_hash(SYNTHETIC_A1).upper()}"]\n'
        'words = ["example-host", "/srv/example"]\n'
        'allowed = ["github.com/example-org/example"]\n'
        'skip_files = ["LICENSE"]\n'
    )
    guard = load_deployment_guard(path)
    assert guard.id_hashes == {_id_hash(SYNTHETIC_A1)}
    assert guard.words == ("example-host", "/srv/example")
    assert guard.allowed == ("github.com/example-org/example",)
    assert guard.skip_files == {"LICENSE"}


def test_empty_guard_finds_nothing() -> None:
    guard = DeploymentGuard()
    assert deployment_ids(f"x = '{SYNTHETIC_A1}'\n", guard) == []
    assert deployment_words("example-host\n", guard) == []


def test_guard_ids_match_with_or_without_dashes_and_in_capitals() -> None:
    guard = DeploymentGuard(id_hashes=frozenset({_id_hash(SYNTHETIC_A1)}))
    text = f"a = '{SYNTHETIC_A1}'\nb = '{SYNTHETIC_A1.replace('-', '').upper()}'\nc = 'x'\n"
    assert [n for n, _ in deployment_ids(text, guard)] == [1, 2]


def test_guard_finds_an_id_glued_to_other_text() -> None:
    """A Notion link carries the id glued to the page's slug, and an id may sit
    right after a letter: no boundary is needed to match a hash."""
    plain = SYNTHETIC_A2.replace("-", "")
    guard = DeploymentGuard(id_hashes=frozenset({_id_hash(SYNTHETIC_A2)}))
    text = (
        f"https://www.notion.so/My-Page-{plain}\n"
        f"x{SYNTHETIC_A2}\n"
        f"id={plain.upper()}y\n"
        "nothing here\n"
    )
    assert [n for n, _ in deployment_ids(text, guard)] == [1, 2, 3]


def test_guard_words_are_found_in_any_case() -> None:
    guard = DeploymentGuard(words=("example-host",))
    assert deployment_words("ok\nsee Example-HOST here\n", guard) == [(2, "Example-HOST")]


def test_allowed_text_is_removed_before_words_are_matched() -> None:
    guard = DeploymentGuard(
        words=("example-org",), allowed=("github.com/example-org/example",)
    )
    text = "git clone https://github.com/example-org/example.git\nssh example-org@host\n"
    assert deployment_words(text, guard) == [(2, "example-org")]


def test_without_the_guard_file_the_scans_are_skipped_with_a_reason(tmp_path: Path) -> None:
    unset = guard_from_environment({})
    assert isinstance(unset, str) and "is not set" in unset
    missing = tmp_path / "nowhere.toml"
    absent = guard_from_environment({GUARD_ENV: str(missing)})
    assert isinstance(absent, str) and "is not a file" in absent
    missing.write_text('words = ["example-host"]\n')
    guard = guard_from_environment({GUARD_ENV: str(missing)})
    assert isinstance(guard, DeploymentGuard) and guard.words == ("example-host",)
