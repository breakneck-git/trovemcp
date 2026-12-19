"""tools/text_guard.py: text that leaves the repository another way (an issue, a
comment, release notes) goes through the rules of tests/test_synthetic_guard.py
before it is published."""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

TOOL = Path(__file__).resolve().parent.parent / "tools" / "text_guard.py"
SYNTHETIC = "00000000-0000-4000-8000-0000000000a1"
# Assembled from pieces so this file does not trip the guard itself.
REAL = "-".join(["abcdef12", "3456", "4789", "8abc", "def012345678"])  # noqa: FLY002
LISTED = "00000000-0000-4000-8000-0000000000a2"


def run(*args: str, stdin: str = "", guard: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = {"PATH": "/usr/bin:/bin"}
    if guard is not None:
        env["TROVE_DEPLOYMENT_GUARD"] = str(guard)
    return subprocess.run(
        [sys.executable, str(TOOL), *args],
        input=stdin, capture_output=True, text=True, env=env, timeout=30, check=False,
    )


def guard_file(tmp_path: Path) -> Path:
    digest = hashlib.sha256(LISTED.replace("-", "").encode()).hexdigest()
    path = tmp_path / "guard.toml"
    path.write_text(f'id_hashes = ["{digest}"]\nwords = ["example-host"]\n')
    return path


def test_clean_text_on_stdin_passes() -> None:
    done = run(stdin=f"Fixed in {SYNTHETIC}.\nThanks!\n")
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout == ""


def test_an_id_that_is_not_synthetic_fails_with_its_line() -> None:
    done = run(stdin=f"line one\nthe page {REAL} broke\n")
    assert done.returncode == 1
    assert f"-:2: id that is not synthetic: {REAL}" in done.stdout


def test_files_are_read_and_named(tmp_path: Path) -> None:
    clean = tmp_path / "notes.md"
    clean.write_text("All good.\n")
    bad = tmp_path / "issue.md"
    bad.write_text(f"\n\n{REAL.replace('-', '')}\n")
    done = run(str(clean), str(bad))
    assert done.returncode == 1
    assert done.stdout.splitlines() == [
        f"{bad}:3: id that is not synthetic: {REAL.replace('-', '')}"
    ]


def test_the_deployment_guard_is_applied_when_set(tmp_path: Path) -> None:
    guard = guard_file(tmp_path)
    text = f"see {LISTED}\nran on Example-Host\nfine\n"
    done = run(stdin=text, guard=guard)
    assert done.returncode == 1
    assert done.stdout.splitlines() == [
        "-:1: id the deployment guard lists",
        "-:2: name the deployment guard lists: Example-Host",
    ]
    # Without the guard the same text is clean: both are synthetic or plain words.
    assert run(stdin=text).returncode == 0


def test_without_the_guard_it_says_so() -> None:
    done = run(stdin="ok\n")
    assert done.returncode == 0
    assert "TROVE_DEPLOYMENT_GUARD is not set" in done.stderr


def test_a_guard_that_is_named_but_missing_is_an_error(tmp_path: Path) -> None:
    done = run(stdin="ok\n", guard=tmp_path / "nowhere.toml")
    assert done.returncode == 2
    assert "is not a file" in done.stderr


def test_a_missing_input_file_is_an_error(tmp_path: Path) -> None:
    done = run(str(tmp_path / "nowhere.md"))
    assert done.returncode == 2


def test_a_reference_to_a_spec_is_found() -> None:
    sign = chr(0xA7)
    done = run(stdin=f"As spec 3 {sign}2 says.\n")
    assert done.returncode == 1
    assert done.stdout == f"-:1: reference to an unpublished spec: spec 3 {sign}\n"
