"""`--help` and `--version` of the commands, answered before any config is read."""

from __future__ import annotations

import argparse
from importlib import metadata

_CONFIG = (
    "The config is trove.toml: the file TROVE_CONFIG names, or the per-user one. "
    "README.md of the project lists its keys."
)


def answer_flags(description: str) -> None:
    """Exit with the answer to `--help` or `--version`; return otherwise. An argument
    the command does not know is passed over: a client may add its own."""
    parser = argparse.ArgumentParser(description=description, epilog=_CONFIG,
                                     allow_abbrev=False)
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {metadata.version('trovemcp')}"
    )
    parser.parse_known_args()
