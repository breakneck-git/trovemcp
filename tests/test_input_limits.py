"""The bounds of what a caller may send, met as the agent meets them: over
stdio, through the real server, on the synthetic database of `db_fixtures`.

A text searched in bodies, a `limit` and what a refusal repeats of the
caller's input are each bounded by one constant; past it the call is refused
with `invalid_value` naming the bound, and a refusal never sends back more
than a short head of a long input.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import Tool
from test_server_stdio import _call, _env

from trove.answers import LIMIT_MAX
from trove.query import BODY_TEXT_MAX, run_query
from trove.server import ECHO_MAX

HUGE = 200_000
# A refusal is short: its own words, and at most a short head of an input.
SHORT = 2_000


@pytest.fixture
def keeping(server_config: Path) -> Path:
    """The config with bodies on, where search is; no sync has built their index."""
    with server_config.open("a", encoding="utf-8") as file:
        file.write("[bodies]\nenabled = true\n")
    return server_config


def _refusal(result: Any) -> str:
    assert result.is_error
    return result.content[0].text


def test_search_refuses_a_text_past_its_bound_before_it_reads(keeping: Path) -> None:
    _, result = _call(keeping, "search", {"text": "a" * HUGE})

    text = _refusal(result)
    assert text.startswith("invalid_value")
    assert str(BODY_TEXT_MAX) in text
    assert len(text) < SHORT


def test_query_refuses_a_body_text_past_the_same_bound(server_config: Path) -> None:
    _, result = _call(server_config, "query", {
        "collection": "loans", "where": {"body": {"contains": "a" * (BODY_TEXT_MAX + 1)}}})

    text = _refusal(result)
    assert text.startswith("invalid_value")
    assert str(BODY_TEXT_MAX) in text


def test_a_text_at_the_bound_is_searched(keeping: Path) -> None:
    # The index of bodies is not built: a text the bound lets through meets that refusal.
    _, result = _call(keeping, "search", {"text": "a" * BODY_TEXT_MAX})

    text = _refusal(result)
    assert not text.startswith("invalid_value")
    assert "the index of page bodies is not built" in text


def test_a_refusal_repeats_only_the_head_of_a_long_collection_name(server_config: Path) -> None:
    name = "Q" * HUGE
    _, result = _call(server_config, "query", {"collection": name})

    text = _refusal(result)
    assert "unknown collection" in text
    assert "Q" * ECHO_MAX in text
    assert "Q" * (ECHO_MAX + 1) not in text
    assert len(text) < SHORT


def test_a_refusal_repeats_only_the_head_of_a_long_field_name(server_config: Path) -> None:
    _, result = _call(server_config, "query", {"collection": "loans", "where": {"F" * HUGE: 1}})

    text = _refusal(result)
    assert "F" * (ECHO_MAX + 1) not in text
    assert len(text) < SHORT


def test_arguments_of_the_wrong_type_are_refused_in_trove_words(server_config: Path) -> None:
    _, result = _call(server_config, "query", {"collection": "loans", "limit": "9" * 10 + "x" * HUGE})

    text = _refusal(result)
    assert text.startswith("invalid_value")
    assert "limit" in text
    assert "input_value" not in text
    assert "pydantic" not in text
    assert len(text) < SHORT


def test_query_refuses_a_limit_past_its_bound(server_config: Path) -> None:
    _, result = _call(server_config, "query", {"collection": "loans", "limit": 10**9})

    text = _refusal(result)
    assert text.startswith("invalid_value")
    assert str(LIMIT_MAX) in text


def test_query_takes_a_limit_at_its_bound(server_config: Path) -> None:
    _, result = _call(server_config, "query", {"collection": "loans", "limit": LIMIT_MAX})

    assert not result.is_error, result.content[0].text


def test_query_refuses_a_null_limit(server_config: Path) -> None:
    _, result = _call(server_config, "query", {"collection": "loans", "limit": None})

    assert _refusal(result).startswith("invalid_value")


def test_search_refuses_a_limit_past_its_bound(keeping: Path) -> None:
    _, result = _call(keeping, "search", {"text": "abc", "limit": 10**9})

    text = _refusal(result)
    assert text.startswith("invalid_value")
    assert str(LIMIT_MAX) in text


def test_the_bounds_are_named_where_a_reader_finds_them(keeping: Path) -> None:
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text("utf-8")
    assert f"3 to {BODY_TEXT_MAX} characters" in readme
    assert f"`query` is 0 to {LIMIT_MAX}" in readme
    assert f"`search` 1 to {LIMIT_MAX}" in readme
    assert f"first {ECHO_MAX} characters" in readme

    listed = _listed(keeping)
    of_query = listed["query"].input_schema["properties"]
    assert f"3 to {BODY_TEXT_MAX} characters" in of_query["where"]["description"]
    assert f"0 to {LIMIT_MAX}" in of_query["limit"]["description"]
    of_search = listed["search"].description or ""
    assert f"3 to {BODY_TEXT_MAX} characters" in of_search
    assert f"'limit' (1 to {LIMIT_MAX})" in of_search


def _listed(config: Path) -> dict[str, Tool]:
    """The tools by name, as `tools/list` gives them over stdio."""

    async def run() -> dict[str, Tool]:
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "trove.server"], env=_env(config))
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            return {tool.name: tool for tool in (await session.list_tools()).tools}

    return asyncio.run(run())


def test_a_refusal_repeats_only_the_head_of_a_long_tool_name(server_config: Path) -> None:
    _, result = _call(server_config, "T" * HUGE, {})

    text = _refusal(result)
    assert "T" * ECHO_MAX in text
    assert "T" * (ECHO_MAX + 1) not in text
    assert len(text) < SHORT


def test_a_body_text_too_short_is_refused_as_one_too_long_is(keeping: Path) -> None:
    _, result = _call(keeping, "search", {"text": "ab"})

    text = _refusal(result)
    assert text.startswith("invalid_value")
    assert f"3 to {BODY_TEXT_MAX} characters" in text


class _Counted(str):
    """A text that counts how often it is casefolded."""

    folds = 0

    def casefold(self) -> str:
        type(self).folds += 1
        return super().casefold()


def test_contains_folds_its_text_once_for_all_the_items() -> None:
    items = [{"id": f"i{n}", "Name": f"name {n}"} for n in range(200)]
    _Counted.folds = 0

    result = run_query(items, where={"Name": {"contains": _Counted("Name 1")}})

    assert result.count == 111  # name 1, name 10..19, name 100..199
    assert _Counted.folds == 1


def test_an_argument_the_tool_does_not_take_is_refused_by_name(server_config: Path) -> None:
    # A misspelt `where` would otherwise answer every item, unfiltered.
    _, result = _call(server_config, "query", {
        "collection": "loans", "wher": {"Status": "returned-by-nobody"}, "Limit": 1})

    assert _refusal(result) == "invalid_value: query takes no Limit, wher"


def test_a_long_argument_name_is_cut_and_no_value_is_repeated(server_config: Path) -> None:
    _, result = _call(server_config, "query", {
        "collection": "loans", "N" * HUGE: "V" * HUGE})

    text = _refusal(result)
    assert text.startswith("invalid_value: query takes no " + "N" * ECHO_MAX)
    assert "N" * (ECHO_MAX + 1) not in text
    assert "V" not in text.removeprefix("invalid_value: ")
    assert len(text) < SHORT


def test_a_refusal_names_a_few_of_many_extra_arguments_and_counts_the_rest(
    server_config: Path,
) -> None:
    names = {f"x{number:05}": 1 for number in range(10_000)}

    _, result = _call(server_config, "query", {"collection": "loans", **names})

    shown = ", ".join(sorted(names)[:10])
    assert _refusal(result) == f"invalid_value: query takes no {shown} and 9990 more"


@pytest.mark.parametrize(("extra", "tail"), [(10, ""), (11, " and 1 more")])
def test_the_count_of_the_rest_starts_past_the_names_shown(
    server_config: Path, extra: int, tail: str
) -> None:
    names = {f"x{number:02}": 1 for number in range(extra)}

    _, result = _call(server_config, "query", {"collection": "loans", **names})

    shown = ", ".join(sorted(names)[:10])
    assert _refusal(result) == f"invalid_value: query takes no {shown}{tail}"
