"""The body read after `append_body` and `replace_body`, and the block Notion answers an
`update_block` with, which reads no body after: the version is the write's own only
where that is what the write left. An edit made in Notion between the last request of
a write and that read, or seen in that answer, is not taken for the write's: the answer gives no `body_version` and a `warning`, and the `revert` is a
version conflict that erases nothing. The forms Notion itself gives an address and
a text (a zero-width space dropped) are no edit. Profile `editor` holds `write` on
`example_db`. Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import copy
from collections.abc import Callable

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from support import warned_beside_cuts
from test_body import block, text
from test_read_body import _put
from test_server_write import CALLER, _config, _session
from test_update_block import _table

from trove import body

OPS = ["append_body", "replace_body", "update_block"]
WARNING = (
    "the write landed, but the body is not the one it left: someone edited it "
    "meanwhile, or Notion keeps the text in another form; read_body before writing again. "
    "revert does not undo this write."
)
ZWSP = "\u200b"


def _before_the_read_after(fake: FakeNotion, then: Callable[[], object]) -> None:
    """`then` once the write has sent its last request, before the body after is
    read: the body before takes the first listing of the page, that the second."""
    fake.fail(rf"^/v1/blocks/{P1}/children", 429, 1, method="GET", after=1,
              code="rate_limited", retry_after="1", then=then)


def _meanwhile(fake: FakeNotion, op: str, then: Callable[[], object]) -> None:
    """`then` once the last request of `op` has landed, before the daemon sees what it
    left: the body read after it, or for update_block the block it is answered with."""
    if op == "update_block":
        fake.on_update(lambda _block: then())
    else:
        _before_the_read_after(fake, then)


def _written(daemon: Daemon, fake: FakeNotion, op: str, markdown: str,
             then: Callable[[dict], object], *, first: dict | None = None) -> dict:
    """The answer to `op` on a body of two blocks, `then` called with the block it
    wrote before what it left is seen (`_meanwhile`). Its row is done."""
    first = first or block("paragraph", "p0")
    _put(fake, P1, [first, block("paragraph", "p1")])
    version = daemon.read_ok()["body_version"]
    at = 0 if op == "update_block" else -1
    _meanwhile(fake, op, lambda: then(fake._children[P1][at]))
    extra = {"block_id": first["id"]} if op == "update_block" else {}

    answer = daemon.call(op=op, page_id=P1, profile="editor", markdown=markdown,
                         expected_body_version=version, **extra)

    assert answer["ok"] is True, answer
    assert daemon.writes()[-1]["state"] == "done"
    return answer


def _assert_own(daemon: Daemon, answer: dict) -> None:
    """The version is that of the body, and the revert goes through."""
    assert answer["body_version"] == daemon.read_ok()["body_version"], answer
    assert warned_beside_cuts(answer) == ""
    assert daemon.writes()[-1]["version_after"] == answer["body_version"]
    reverted = daemon.call(op="revert", profile="editor", write_id=answer["write_id"])
    assert reverted["ok"] is True, reverted
    assert "warning" not in reverted


def _assert_edited(daemon: Daemon, fake: FakeNotion, answer: dict) -> None:
    """No version, the warning, and a revert that sends nothing."""
    assert answer["body_version"] is None, answer
    assert warned_beside_cuts(answer) == WARNING
    assert daemon.writes()[-1]["version_after"] == "unknown"
    held = daemon.read_ok()["body_version"]
    daemon.mark = len(fake.requests)

    reverted = daemon.call(op="revert", profile="editor", write_id=answer["write_id"])

    assert reverted["ok"] is False and reverted["code"] == "version_conflict", reverted
    assert daemon.sent() == []
    assert daemon.read_ok()["body_version"] == held


def _link(url: str | None) -> Callable[[dict], object]:
    return lambda b: b[b["type"]].update(rich_text=[text("link", href=url)])


def _text(*runs: dict) -> Callable[[dict], object]:
    return lambda b: b[b["type"]].update(rich_text=list(runs))


# -- an edit made before the body after is read ----------------------------------


@pytest.mark.parametrize(("op", "where"), [
    ("append_body", "written"), ("append_body", "beside"), ("append_body", "under"),
    ("append_body", "gone"),
    ("replace_body", "written"), ("replace_body", "added"),
    # An edit beside the block is in no answer to it: `test_update_block_answer`.
    ("update_block", "written"), ("update_block", "under"),
])
def test_an_edit_made_before_what_the_write_left_is_seen_is_not_taken_for_the_write(
    daemon: Daemon, fake: FakeNotion, op: str, where: str
) -> None:
    def edit(written: dict) -> None:
        blocks = fake._children[P1]
        if where == "written":
            _text(text("EDITED"))(written)
        elif where == "beside":
            _text(text("EDITED"))(blocks[1])
        elif where == "under":
            fake.put_children(written["id"], [block("paragraph", "EDITED")])
            written["has_children"] = True
        elif where == "gone":
            blocks.remove(written)
        else:
            blocks.append(block("paragraph", "EDITED"))

    answer = _written(daemon, fake, op, "- new", edit, first=block("bulleted_list_item", "p0"))

    _assert_edited(daemon, fake, answer)


def test_a_body_after_that_cannot_be_read_has_no_warning(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Not read is not read otherwise: nobody is said to have edited it."""
    version = daemon.read_ok()["body_version"]
    # The body before is empty, and is listed twice.
    fake.fail(rf"^/v1/blocks/{P1}/children", 404, 2, method="GET", after=2)

    answer = daemon.call(op="append_body", page_id=P1, profile="editor", markdown="new",
                         expected_body_version=version)

    assert answer["ok"] is True and answer["body_version"] is None, answer
    assert "warning" not in answer
    assert daemon.writes()[-1]["version_after"] == "unknown"


# -- no edit: the version is the body's -------------------------------------------

NESTED = ("# Title\n\n- one\n  - two\n    - three\n      - four\n        1. five\n\n"
          "> said\n>\n> - in\n\n```python\nx = 1\n```\n\n- [x] done\n\n---\n\n<empty-block/>\n\n"
          "**bold** *slanted* ~~struck~~ `code`")


@pytest.mark.parametrize("position", ["start", "end", "after the first", "after the last"])
def test_an_append_anywhere_is_the_body_it_left(
    daemon: Daemon, fake: FakeNotion, position: str
) -> None:
    held = [block("paragraph", "p0", children=[block("paragraph", "in")]),
            _table(["a", "b"], ["c", ""]), block("paragraph", "p2")]
    _put(fake, P1, held)
    version = daemon.read_ok()["body_version"]
    at = {"after the first": {"after_block": held[0]["id"]},
          "after the last": {"after_block": held[-1]["id"].replace("-", "")}}

    answer = daemon.call(op="append_body", page_id=P1, profile="editor", markdown=NESTED,
                         expected_body_version=version, position=at.get(position, position))

    assert answer["ok"] is True, answer
    _assert_own(daemon, answer)
    assert daemon.read_ok()["body_version"] == version


@pytest.mark.parametrize("markdown", [NESTED, ""])
def test_a_replace_is_the_body_it_left(daemon: Daemon, fake: FakeNotion, markdown: str) -> None:
    _put(fake, P1, [block("paragraph", "p0"), block("paragraph", "p1")])

    answer = daemon.call(op="replace_body", page_id=P1, profile="editor", markdown=markdown,
                         expected_body_version=daemon.read_ok()["body_version"])

    assert answer["ok"] is True, answer
    _assert_own(daemon, answer)


def _row_and_parent() -> list[tuple[str, dict, dict, str]]:
    table = _table(["a", "b"], ["c", "d"])
    parent = block("paragraph", "p", children=[block("paragraph", "in")])
    below = block("paragraph", "deep")
    item = block("bulleted_list_item", "i", children=[below])
    return [("a row of a table", table, table["children"][1], "| new **bold** | x<br>y |"),
            ("a paragraph with children", parent, parent, "new"),
            ("a block below the top", item, below, "new")]


@pytest.mark.parametrize("case", range(3), ids=[c[0] for c in _row_and_parent()])
@pytest.mark.parametrize("edited", [False, True])
def test_a_block_whose_version_holds_the_form_of_notion(
    daemon: Daemon, fake: FakeNotion, case: int, edited: bool
) -> None:
    """The version holds a row, and a paragraph with children, as Notion gives
    them, with more fields than were sent."""
    _, top, target, markdown = _row_and_parent()[case]
    _put(fake, P1, [top, block("paragraph", "beside")])
    version = daemon.read_ok()["body_version"]

    def edit() -> None:
        now = next(b for blocks in fake._children.values() for b in blocks
                   if b["id"] == target["id"])
        if now["type"] == "table_row":
            now["table_row"]["cells"][1] = [text("EDITED")]
        else:
            _text(text("EDITED"))(now)

    if edited:
        _meanwhile(fake, "update_block", edit)
    answer = daemon.call(op="update_block", page_id=P1, profile="editor", block_id=target["id"],
                         markdown=markdown, expected_body_version=version)

    assert answer["ok"] is True, answer
    if edited:
        _assert_edited(daemon, fake, answer)
    else:
        _assert_own(daemon, answer)


def _spaced(kind: str, where: str) -> Callable[[dict], object]:
    """A space put by a person at an edge of the text, which markdown does not carry."""
    def edit(now: dict) -> None:
        payload = now[kind]
        runs = payload["cells"][0] if kind == "table_row" else payload["rich_text"]
        runs.insert(0 if where == "start" else len(runs), text(" ", bold=where == "bold"))
    return edit


@pytest.mark.parametrize("op", ["update_block", "append_body"])
@pytest.mark.parametrize(("kind", "edit"), [
    *((kind, _spaced(kind, where)) for kind in ("table_row", "paragraph")
      for where in ("start", "end", "bold")),
    ("paragraph", lambda now: now["paragraph"].update(icon={"type": "emoji", "emoji": "*"})),
], ids=[*(f"{kind}: a space, {where}" for kind in ("table_row", "paragraph")
            for where in ("start", "end", "bold")), "paragraph: another field"])
def test_an_edit_only_the_version_sees_is_seen(
    daemon: Daemon, fake: FakeNotion, op: str, kind: str, edit: Callable[[dict], object]
) -> None:
    """The version holds these blocks as Notion gives them, the spaces at the edges
    and every field: what it sees, the comparison sees."""
    table = _table(["a", "b"], ["c", "d"])
    parent = block("paragraph", "p", children=[block("paragraph", "in")])
    _put(fake, P1, [table, parent])
    target = table["children"][1] if kind == "table_row" else parent
    version = daemon.read_ok()["body_version"]

    def now() -> dict:
        return next(b for blocks in fake._children.values() for b in blocks
                    if b["id"] == target["id"])

    _meanwhile(fake, op, lambda: edit(now()))
    extra = {"block_id": target["id"]} if op == "update_block" else {}
    answer = daemon.call(op=op, page_id=P1, profile="editor", expected_body_version=version,
                         markdown="| new | d |" if extra and kind == "table_row" else "new",
                         **extra)
    assert answer["ok"] is True, answer
    edited = copy.deepcopy(now()[kind])
    daemon.mark = len(fake.requests)

    reverted = daemon.call(op="revert", profile="editor", write_id=answer["write_id"])

    assert (now()[kind] == edited, daemon.sent(), reverted.get("code")) \
        == (True, [], "version_conflict")
    assert answer["body_version"] is None and answer["warning"] == WARNING


# -- the forms Notion keeps --------------------------------------------------------

# An address sent, and the one Notion gives back for it.
KEPT = [
    ("https://example.com", "https://example.com/"),
    ("http://localhost:8080", "http://localhost:8080/"),
    ("https://example.com?a=1", "https://example.com/?a=1"),
    ("https://example.com#top", "https://example.com/#top"),
    ("https://EXAMPLE.com/Path", "https://example.com/Path"),
    ("HTTPS://example.com/a", "https://example.com/a"),
    ("https://bücher.example/größe", "https://xn--bcher-kva.example/größe"),
    ("https://example.com/a b", "https://example.com/a%20b"),
    ("https://example.com/?q=größe x", "https://example.com/?q=gr%C3%B6%C3%9Fe%20x"),
    ("https://example.com:443/%C3%BC%c3%bc/../b", "https://example.com:443/%C3%BC%c3%bc/../b"),
    ("mailto:a@example.com", "mailto:a@example.com"),
]
# An address sent, and what someone made of it.
EDITS = [
    ("https://example.com", "https://example.org/"),
    ("https://example.com", "http://example.com/"),
    ("https://example.com", "https://example.com/new"),
    ("https://example.com/a", "https://example.com/a/"),
    ("https://example.com/a", "https://example.com/A"),
    ("https://example.com/?a=1", "https://example.com/?a=2"),
    ("https://example.com/?q=a", "https://example.com/?q=A"),
    ("https://example.com/#a", "https://example.com/#b"),
    ("https://example.com/#a b", "https://example.com/#a%20b"),
    ("https://example.com/%C3%BC", "https://example.com/ü"),
    ("https://example.com", "https://www.example.com/"),
    ("https://example.com", "https://example.com:443/"),
    ("https://User@example.com/", "https://user@example.com/"),
    # Two domains, though the older rule of names makes one the other.
    ("https://straße.example/", "https://strasse.example/"),
    ("mailto:a@example.com", "mailto:A@example.com"),
    ("https://example.com", None),
]


@pytest.mark.parametrize(("sent", "held", "own"), [
    ("[link](https://example.com)", [text("link", href="https://example.com/")], True),
    ("[link](https://example.com)", [text("link", href="https://example.org/")], False),
    (f"a{ZWSP}b", [text("ab")], True),
    (f"`{ZWSP}`", [], True),
    ("a b", [text("a "), text("b")], True),  # the same text cut in two
])
def test_the_text_of_a_row_of_a_table_is_compared_so_too(
    daemon: Daemon, fake: FakeNotion, sent: str, held: list[dict], own: bool
) -> None:
    table = _table(["a", "b"], ["c", "d"])
    row = table["children"][1]
    _put(fake, P1, [table])
    version = daemon.read_ok()["body_version"]

    def kept() -> None:
        fake._children[table["id"]][1]["table_row"]["cells"][0] = held

    _meanwhile(fake, "update_block", kept)
    answer = daemon.call(op="update_block", page_id=P1, profile="editor", block_id=row["id"],
                         markdown=f"| {sent} | d |",
                         expected_body_version=version)

    assert answer["ok"] is True, answer
    if own:
        _assert_own(daemon, answer)
    else:
        _assert_edited(daemon, fake, answer)


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize(("sent", "kept"), KEPT)
def test_the_form_notion_keeps_an_address_in_is_no_edit(
    daemon: Daemon, fake: FakeNotion, op: str, sent: str, kept: str
) -> None:
    answer = _written(daemon, fake, op, f"[link](<{sent}>)", _link(kept))

    _assert_own(daemon, answer)


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize(("sent", "edited"), EDITS)
def test_another_address_is_an_edit(
    daemon: Daemon, fake: FakeNotion, op: str, sent: str, edited: str | None
) -> None:
    answer = _written(daemon, fake, op, f"[link](<{sent}>)", _link(edited))

    _assert_edited(daemon, fake, answer)


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize(("sent", "kept"), [
    (f"a{ZWSP}b", [text("ab")]),
    (f"a{ZWSP}", [text("a")]),
    (f"ab {ZWSP}", [text("ab ")]),
    (f"{ZWSP}ab", [text("ab")]),
    (f"a `x{ZWSP}y` b", [text("a "), text("xy", code=True), text(" b")]),
])
def test_a_zero_width_space_notion_drops_is_no_edit(
    daemon: Daemon, fake: FakeNotion, op: str, sent: str, kept: list[dict]
) -> None:
    answer = _written(daemon, fake, op, sent, _text(*kept))

    _assert_own(daemon, answer)


CODE = "```python\n{}\n```"


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize(("sent", "kept"), [
    (f"x{ZWSP} = 1", [text("x = 1")]),
    (f"{ZWSP}  x = 1 {ZWSP}", [text("  x = 1 ")]),
    (ZWSP, []),
])
def test_a_zero_width_space_dropped_from_a_block_of_code_is_no_edit(
    daemon: Daemon, fake: FakeNotion, op: str, sent: str, kept: list[dict]
) -> None:
    answer = _written(daemon, fake, op, CODE.format(sent), _text(*kept),
                      first=block("code", "old", language="python"))

    _assert_own(daemon, answer)


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("edited", ["x = 2", "x  = 1", "x = 1 "])
def test_an_edit_of_a_block_of_code_is_seen(
    daemon: Daemon, fake: FakeNotion, op: str, edited: str
) -> None:
    answer = _written(daemon, fake, op, CODE.format(f"x{ZWSP} = 1"), _text(text(edited)),
                      first=block("code", "old", language="python"))

    _assert_edited(daemon, fake, answer)


# Characters Notion leaves out of a text, as the fake does: of each kind CommonMark, Python
# and Unicode tell apart. All of them are in `test_write_cut_characters`. (A "\r" of a body
# goes to it as "\n": CommonMark reads it so.)
CUT = ["\x00", "\x07", "\x0b", "\x0c", "\r", "\x1b", "\x1f", ZWSP, "\u2028", "\u2029",
       "\U000e0020"]
SHAPES = {
    "in a word": "wo{}rd",
    "in code": CODE.format("x{} = 1 {}"),
    "alone": "{}",
    "alone in bold": "a **{}** b",
    "at an edge of bold": "a **b{}** c",
    "after a space at the end": "word {}",
    "before a space at the start": "{} word",
    "in a list item": "- wo{}rd {}",
}
# Every character inside a text; in the other places one CommonMark takes for a letter
# and one it takes for a space.
PUT = [*((shape, sign) for shape in ("in a word", "in code") for sign in CUT),
       *((shape, sign) for shape in list(SHAPES)[2:] for sign in ("\x07", "\x1f", "\u2028", "\u2029"))]


def _over(shape: str) -> dict:
    """The block an `update_block` with the markdown of `shape` is made on."""
    if shape == "in code":
        return block("code", "old", language="python")
    return block("bulleted_list_item" if shape == "in a list item" else "paragraph", "old")


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize(("shape", "sign"), PUT, ids=ascii)
def test_a_character_notion_leaves_out_is_no_edit(
    daemon: Daemon, fake: FakeNotion, op: str, shape: str, sign: str
) -> None:
    answer = _written(daemon, fake, op, SHAPES[shape].replace("{}", sign),
                      lambda _written: None, first=_over(shape))

    _assert_own(daemon, answer)


@pytest.mark.parametrize("cell", ["wo\u2028rd", "wo\x0brd", "\x07", "word \x07"], ids=ascii)
def test_a_character_notion_leaves_out_of_a_cell_is_no_edit(
    daemon: Daemon, fake: FakeNotion, cell: str
) -> None:
    table = _table(["a", "b"], ["c", "d"])
    _put(fake, P1, [table])

    answer = daemon.call(op="update_block", page_id=P1, profile="editor",
                         block_id=table["children"][1]["id"], markdown=f"| {cell} | d |",
                         expected_body_version=daemon.read_ok()["body_version"])

    assert answer["ok"] is True, answer
    _assert_own(daemon, answer)


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("sign", ["\x07", "\u2028"], ids=ascii)
@pytest.mark.parametrize("shape", ["in a word", "in code"])
def test_an_edit_beside_a_character_notion_leaves_out_is_seen(
    daemon: Daemon, fake: FakeNotion, op: str, shape: str, sign: str
) -> None:
    def edit(written: dict) -> None:
        (run,) = written[written["type"]]["rich_text"]
        _text(text(run["plain_text"] + "s"))(written)

    answer = _written(daemon, fake, op, SHAPES[shape].replace("{}", sign), edit,
                      first=_over(shape))

    _assert_edited(daemon, fake, answer)


# -- update_block whose answer was lost --------------------------------------------


@pytest.mark.parametrize(("held", "code", "state"), [
    ("https://example.com/", None, "done"),
    ("https://example.org/", "outcome_unknown", "unknown"),
])
def test_a_lost_answer_and_the_form_notion_keeps(
    daemon: Daemon, fake: FakeNotion, held: str, code: str | None, state: str
) -> None:
    para = block("paragraph", "old")
    _put(fake, P1, [para])
    version = daemon.read_ok()["body_version"]
    fake.fail(rf"^/v1/blocks/{para['id']}$", 502, 1, method="PATCH", applied=True)

    def kept() -> None:
        now = fake._children[P1][0]
        if now["paragraph"]["rich_text"][0]["text"]["content"] == "link":
            _link(held)(now)

    fake.slow("GET", kept)
    answer = daemon.call(op="update_block", profile="editor", page_id=P1, block_id=para["id"],
                         markdown="[link](https://example.com)", expected_body_version=version)

    assert answer.get("code") == code, answer
    assert len(fake.block_updates()) == 1  # not sent again
    assert " blocks were " not in answer.get("error", "")  # one block: no count of them
    assert daemon.writes()[-1]["state"] == state


@pytest.mark.parametrize("landed", [True, False])
@pytest.mark.parametrize(("kind", "children", "held"), [
    (kind, children, held)
    for kind, children in (("paragraph", True), ("paragraph", False),
                           ("bulleted_list_item", True), ("to_do", False), ("quote", False),
                           ("heading_2", False))
    for held in ("x ", " x", "x\t", "x \ny")
    if not (kind == "heading_2" and "\n" in held)  # no heading of two lines in markdown
])
def test_a_lost_answer_and_a_block_that_differs_by_the_spaces_at_the_ends_of_a_line(
    daemon: Daemon, fake: FakeNotion, kind: str, children: bool, held: str, landed: bool
) -> None:
    """The update takes the spaces off: with them there it did not land."""
    target = block(kind, held, children=[block("paragraph", "kid")] if children else None)
    _put(fake, P1, [target])
    before = daemon.read_ok()
    fake.fail(rf"^/v1/blocks/{target['id']}$", 502, 1, method="PATCH", applied=landed)

    answer = daemon.call(op="update_block", profile="editor", page_id=P1, block_id=target["id"],
                         markdown=body.own(block(kind, held))[0],
                         expected_body_version=before["body_version"])

    assert len(fake.block_updates()) == 1  # not sent again
    row = daemon.writes()[-1]
    if landed:
        assert answer["ok"] is True and "warning" not in answer, answer
        assert row["state"] == "done"
    else:
        assert answer["code"] == "outcome_unknown", answer
        assert row["state"] == "unknown"


@pytest.mark.parametrize("landed", [True, False])
@pytest.mark.parametrize(("held", "markdown"), [("old", "new"), ("x ", "x")])
@pytest.mark.parametrize("kind", ["paragraph", "quote", "to_do"])
def test_a_lost_answer_and_a_child_put_in_the_block_since(
    daemon: Daemon, fake: FakeNotion, kind: str, held: str, markdown: str, landed: bool
) -> None:
    """The block read after says it has children: its own content tells whether the
    update landed."""
    target = block(kind, held)
    _put(fake, P1, [target])
    version = daemon.read_ok()["body_version"]

    def child() -> None:
        if fake.block_updates() and not fake._children[P1][0]["has_children"]:
            _put(fake, P1, [{**fake._children[P1][0], "has_children": True,
                             "children": [block("paragraph", "kid")]}])

    fake.fail(rf"^/v1/blocks/{target['id']}$", 502, 1, method="PATCH", applied=landed)
    fake.slow("GET", child)

    answer = daemon.call(op="update_block", profile="editor", page_id=P1, block_id=target["id"],
                         markdown=body.own(block(kind, markdown))[0],
                         expected_body_version=version)

    assert fake._children[P1][0]["has_children"] is True
    assert len(fake.block_updates()) == 1  # not sent again
    row = daemon.writes()[-1]
    if landed:
        assert answer["ok"] is True, answer
        assert row["state"] == "done"
    else:
        assert answer["code"] == "outcome_unknown", answer
        assert "does not hold what was sent" in answer["error"], answer
        assert row["state"] == "unknown"


# -- the descriptions ---------------------------------------------------------------


def test_the_descriptions_say_when_there_is_no_version(daemon: Daemon) -> None:
    async def body(s):
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="editor", TROVE_CALLER=CALLER)

    for op in [*OPS, "revert"]:
        said = tools[op].description or ""
        assert "'body_version' is null" in said and "'warning'" in said, op
