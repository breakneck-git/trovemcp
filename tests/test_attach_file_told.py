"""What the user of `attach_file` is told where the file did not go as asked: an answer of the
daemon that is lost, by the place the file was for.

The calls go as in `test_attach_file`, by the tool of a real server. Every id, name and
value is invented.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from daemon import Daemon
from test_attach_file import _attach_to, _may_be_there, folder  # noqa: F401 - a fixture

from trove import write_protocol

ASKS_FOR_IT = write_protocol.json_line(write_protocol.GO)


@pytest.mark.parametrize("answers", [(), (ASKS_FOR_IT,)],
                         ids=["before the bytes", "after the bytes"])
def test_an_answer_lost_says_what_may_come_of_it_in_the_place_the_file_was_for(
    daemon: Daemon, folder: Path, answers: tuple[bytes, ...]  # noqa: F811
) -> None:
    """A property goes to Notion as a whole list: one that lands late loses the files of
    others. A block that lands late loses none."""
    body, _ = _attach_to(daemon, folder, *answers)
    (daemon.root / "other.sock").unlink()
    in_property, _ = _attach_to(daemon, folder, *answers, property="Files")

    for said in (body, in_property):
        _may_be_there(said)
    assert "property" not in body and "other files" not in body, body
    assert "takes out what was added since" in in_property, in_property
    assert "see that the other files are there" in in_property, in_property
