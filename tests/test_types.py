"""The type check of the product's sources, kept at no errors."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_mypy_finds_no_error_in_the_sources() -> None:
    # The mypy of this environment, told this environment's Python: one from
    # elsewhere does not see the project's dependencies.
    run = subprocess.run(
        [sys.executable, "-m", "mypy", "--python-executable", sys.executable, "src"],
        cwd=ROOT, check=False, capture_output=True, text=True, timeout=300,
    )

    assert run.returncode == 0, run.stdout + run.stderr
