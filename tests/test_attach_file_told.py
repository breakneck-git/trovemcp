"""What the user of `attach_file` is told where the file did not go as asked: an answer of the
daemon that is lost, and a right the integration lacks.

The calls go as in `test_attach_file`, by the tool of a real server. Every id, name and
value is invented.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_attach_file import (  # noqa: F401 - a fixture
    _attach,
    _attach_to,
    _may_be_there,
    folder,
)
from test_attach_file_property import _names
from test_server_write import _payload, _refusal

from trove import write_protocol

ASKS_FOR_IT = write_protocol.json_line(write_protocol.GO)


@pytest.mark.parametrize("place", [{}, {"property": "Files"}], ids=["body", "property"])
@pytest.mark.parametrize("answers", [(), (ASKS_FOR_IT,)],
                         ids=["before the bytes", "after the bytes"])
def test_an_answer_lost_says_what_a_late_list_of_a_property_takes_out(
    daemon: Daemon, folder: Path, answers: tuple[bytes, ...],  # noqa: F811
    place: dict[str, Any],
) -> None:
    """A property goes to Notion as a whole list: one that lands late loses the files of
    others. The answer is one for both places, and says of which it speaks."""
    said, _ = _attach_to(daemon, folder, *answers, **place)

    _may_be_there(said)
    assert "in a files property" in said and "takes out what was added since" in said, said
    assert "see that the other files are there" in said, said


@pytest.mark.parametrize(("place", "method", "path"), [
    ({}, "POST", "/file_uploads$"),
    ({}, "PATCH", "/children$"),
    ({"property": "Files"}, "POST", "/file_uploads$"),
    ({"property": "Files"}, "PATCH", f"/pages/{P1}$"),
], ids=["body, the upload", "body, the block", "property, the upload", "property, the list"])
def test_a_right_the_integration_lacks_is_told_in_the_words_of_notion(
    daemon: Daemon, fake: FakeNotion, folder: Path,  # noqa: F811
    place: dict[str, Any], method: str, path: str,
) -> None:
    """The page has nothing of the call, and the file goes there once the right is given."""
    words = "Insufficient permissions for this endpoint."
    fake.fail(path, 403, times=1, method=method, raw=json.dumps({
        "object": "error", "status": 403, "code": "restricted_resource",
        "message": words}).encode())

    said = _refusal(_attach(daemon, folder / "q3.pdf", **place))

    assert said.startswith("notion_error: ") and "nothing was put on the page" in said, said
    assert "restricted_resource" in said and words in said, said
    assert fake.block_ids(P1) == [] and _names(fake) == []
    assert daemon.writes()[-1]["state"] == "failed"

    assert _payload(_attach(daemon, folder / "q3.pdf", **place))["created"] is True
    assert len(fake.block_ids(P1)) + len(_names(fake)) == 1
