"""Run text through the rules that keep the repository clean, before it is
published another way: an issue, a comment, the notes of a release.

    uv run python tools/text_guard.py [FILE ...]      # or the text on stdin

The rules are the ones tests/test_synthetic_guard.py applies to the tracked
files and the commit messages, and they live here:

* an id shaped like a Notion id (a hyphenated UUID or 32 hex digits) that does
  not start with eight zeros is not synthetic, so probably real;
* a reference to a spec by its number and a section sign: the specs are
  not published, so the reader cannot follow it;
* with `TROVE_DEPLOYMENT_GUARD` naming a TOML file kept outside the
  repository, the ids, hosts, paths and account names of that deployment.

Each finding is printed as `FILE:LINE: what` (`-` is stdin). Exit status: 0
clean, 1 something found, 2 an input or the guard file named cannot be read.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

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


SPEC_REFERENCE = re.compile(r"\bspecs? ?\d+(?:\.\d+)* ?\N{SECTION SIGN}", re.IGNORECASE)


def spec_references(text: str) -> list[tuple[int, str]]:
    """(line number, reference) of every `spec N §` in `text`."""
    return [
        (number, match.group(0))
        for number, line in enumerate(text.splitlines(), start=1)
        for match in SPEC_REFERENCE.finditer(line)
    ]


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


def why_no_guard(environ: Mapping[str, str]) -> str | None:
    """Why `TROVE_DEPLOYMENT_GUARD` names no guard file; None when it names one."""
    where = environ.get(GUARD_ENV)
    if not where:
        return f"{GUARD_ENV} is not set: no deployment's names to keep out"
    if not Path(where).is_file():
        return f"{GUARD_ENV} {Path(where)} is not a file"
    return None


def guard_from_environment(environ: Mapping[str, str]) -> DeploymentGuard | str:
    """The guard `TROVE_DEPLOYMENT_GUARD` names, or why there is none."""
    return why_no_guard(environ) or load_deployment_guard(Path(environ[GUARD_ENV]))


def id_hash(found: str) -> str:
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
        if id_hash(found) in guard.id_hashes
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


def findings(text: str, guard: DeploymentGuard) -> list[tuple[int, str]]:
    """(line number, what) of everything the rules find in `text`, by line."""
    found = [(n, f"id that is not synthetic: {i}") for n, i in real_looking_ids(text)]
    found += [
        (n, f"reference to an unpublished spec: {r}") for n, r in spec_references(text)
    ]
    found += [(n, "id the deployment guard lists") for n, _ in deployment_ids(text, guard)]
    found += [
        (n, f"name the deployment guard lists: {w}") for n, w in deployment_words(text, guard)
    ]
    return sorted(found)


def main(argv: list[str]) -> int:
    guard = guard_from_environment(os.environ)
    if isinstance(guard, str):
        print(f"text_guard: {guard}", file=sys.stderr)
        if os.environ.get(GUARD_ENV):
            return 2
        guard = DeploymentGuard()
    inputs: list[tuple[str, str]] = []
    try:
        for name in argv or ["-"]:
            text = sys.stdin.read() if name == "-" else Path(name).read_text(
                encoding="utf-8", errors="replace"
            )
            inputs.append((name, text))
    except OSError as error:
        print(f"text_guard: {error}", file=sys.stderr)
        return 2
    status = 0
    for name, text in inputs:
        for number, what in findings(text, guard):
            print(f"{name}:{number}: {what}")
            status = 1
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
