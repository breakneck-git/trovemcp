"""The product speaks English: answers, errors, logs, tool descriptions and
docstrings in src/ and tools/ carry no Cyrillic.

The one exception is data about Cyrillic itself, listed below line by line.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CYRILLIC = re.compile("[Ѐ-ӿ]")

# Lines that hold Cyrillic as data, by file: the letters a collection name is
# transliterated from.
CYRILLIC_DATA = {
    "src/trove/sources.py": {'    "абвгдеёжзийклмнопрстуфхцчшщъыьэюяіїєґ",'},
}


def cyrillic_lines(text: str, allowed: set[str]) -> list[int]:
    return [
        number
        for number, line in enumerate(text.splitlines(), start=1)
        if CYRILLIC.search(line) and line not in allowed
    ]


def product_files() -> list[str]:
    listed = subprocess.run(
        ["git", "ls-files", "-z", "src", "tools"], cwd=ROOT, capture_output=True, check=True
    ).stdout.decode().split("\0")
    return sorted(name for name in listed if name.endswith(".py"))


def test_no_cyrillic_in_the_product() -> None:
    violations = [
        f"{name}:{number}"
        for name in product_files()
        for number in cyrillic_lines(
            (ROOT / name).read_text(encoding="utf-8"), CYRILLIC_DATA.get(name, set())
        )
    ]
    assert not violations, "Cyrillic in the product:\n" + "\n".join(violations)


def test_the_allowed_data_is_still_there() -> None:
    """An allowance that matches nothing is stale: drop it rather than keep a hole."""
    for name, lines in CYRILLIC_DATA.items():
        text = (ROOT / name).read_text(encoding="utf-8").splitlines()
        assert lines <= set(text), name


def test_guard_finds_cyrillic_and_skips_allowed_lines() -> None:
    text = "ok = 'plain'\nbad = 'поле'\nkept = 'щука'\n"
    assert cyrillic_lines(text, {"kept = 'щука'"}) == [2]


def test_product_files_are_listed() -> None:
    names = product_files()
    assert "src/trove/server.py" in names and "tools/full_test_run.py" in names
