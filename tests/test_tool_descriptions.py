"""What `tools/list` tells of the tools that read the database: short enough to be read, of
each argument too, and with examples that are answered.

The examples run on the demo, whose every row is invented.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from mcp.types import Tool
from surface import listed_tools
from test_demo_db import demo  # noqa: F401 - the fixture

from trove.aggregate import METRICS
from trove.catalog import Answer
from trove.domain import BUCKETS
from trove.selection import aggregated, queried


@pytest.fixture(scope="module")
def tools(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Tool]:
    folder: Path = tmp_path_factory.mktemp("listed")
    return {tool.name: tool for tool in listed_tools(folder, everything=False)}


def _arguments(tool: Tool) -> dict[str, str]:
    """What the schema of the tool says of each argument, "" where nothing."""
    return {name: about.get("description", "")
            for name, about in tool.input_schema["properties"].items()}


@pytest.mark.parametrize(("name", "most"), [
    ("query", 3_000), ("inspect_sync", 1_200), ("describe", 1_200), ("aggregate", 2_300),
])
def test_what_a_client_is_told_of_a_tool_is_short(
    tools: dict[str, Tool], name: str, most: int
) -> None:
    """Of the tool and of its arguments together: a model reads both at every start."""
    told = [tools[name].description or "", *_arguments(tools[name]).values()]

    assert told[0] and sum(map(len, told)) <= most


@pytest.mark.parametrize("name", ["query", "aggregate"])
def test_each_argument_is_told_of(tools: dict[str, Tool], name: str) -> None:
    told = _arguments(tools[name])

    assert told and [argument for argument, text in told.items() if not text] == []


def _examples(text: str) -> Iterator[dict[str, Any]]:
    """The objects of JSON in the text, the outermost ones. One with "..." in place of a
    part is none."""
    at = text.find("{")
    while at != -1:
        try:
            example, end = json.JSONDecoder().raw_decode(text, at)
        except json.JSONDecodeError:
            end = at + 1
            while text[at:end].count("{") != text[at:end].count("}"):
                end += 1
            assert "..." in text[at:end], text[at:end]
        else:
            yield example
        at = text.find("{", end)


def test_each_example_of_a_condition_is_answered(
    tools: dict[str, Tool], demo: Answer  # noqa: F811
) -> None:
    examples = list(_examples(_arguments(tools["query"])["where"]))

    # The demo keeps no bodies: there a condition on them is refused, and test_search asks it.
    assert {"body": {"contains": "text"}} in examples
    asked = [example for example in examples if "body" not in example]
    assert len(asked) == 5
    for example in asked:
        reviews = any(field.startswith("Manuscript.") for field in example)
        # Raises where the condition is refused. How many it finds is the demo's.
        found = queried(demo, "reviews" if reviews else "manuscripts", example,
                        fields=[], sort=None, limit=0, calendar=demo.calendar())
        assert found.result.count >= 0


def test_the_pair_told_of_groups_the_demo_and_gives_the_key_told_of(
    tools: dict[str, Tool], demo: Answer  # noqa: F811
) -> None:
    told = _arguments(tools["aggregate"])["group_by"]
    (pair,) = (json.loads(found) for found in re.findall(r"\[.*?\]", told))
    (key,) = _examples(told)

    grouped = aggregated(demo, "manuscripts", {}, pair, calendar=demo.calendar()).result

    assert list(key) == pair
    assert [group["value"] for group in grouped.groups if group["key"] == key] == [6]


def test_the_path_told_of_groups_the_demo(
    tools: dict[str, Tool], demo: Answer  # noqa: F811
) -> None:
    (path,) = re.findall(r'"(\w+\.\w+)" on reviews', _arguments(tools["aggregate"])["group_by"])

    assert aggregated(demo, "reviews", {}, path, calendar=demo.calendar()).result.groups


def test_the_journal_says_itself_what_directory_a_caller_is_told_by(tmp_path: Path) -> None:
    """No other tool gives it: the `roots` of inspect_sync are always null."""
    (tool,) = (each for each in listed_tools(tmp_path, everything=False, writing=True)
               if each.name == "list_writes")
    told = (tool.description or "").partition("A caller is ")[2].partition(". ")[0]

    assert "a root its client named with the call" in told
    assert "the server's working directory" in told
    assert "inspect_sync" not in told


def test_every_metric_and_every_bucket_is_told_of_and_no_other(tools: dict[str, Tool]) -> None:
    told = _arguments(tools["aggregate"])
    metrics = told["metric"].partition(".")[0]
    # Each bucket stands before what it gives, in brackets.
    buckets = re.findall(r"(\w+) \(", told["bucket"])

    assert sorted(re.split(r", | or ", metrics)) == sorted(METRICS)
    assert sorted(buckets) == sorted(BUCKETS)
