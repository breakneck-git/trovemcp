"""Ratchets: a rule the code keeps in one place stays in one place.

Each test reads the package's source and finds where a rule is spelled out; a
second spelling of it fails here, so it comes back through the one.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "trove"


def _spelled(pattern: str) -> list[str]:
    """The files of the package, relative to it, with a line matching `pattern`,
    one entry per line."""
    found = []
    for path in sorted(SRC.rglob("*.py")):
        for line in path.read_text("utf-8").splitlines():
            if re.search(pattern, line):
                found.append(str(path.relative_to(SRC)))
    return found


def test_canonical_json_is_spelled_once() -> None:
    assert _spelled(r"sort_keys=True") == ["version.py"]


def test_what_notion_answers_for_a_gone_object_is_one_constant() -> None:
    assert _spelled(r"[({]\s*403,\s*404\s*[)}]|[({]\s*404,\s*403\s*[)}]") == ["notion.py"]


def test_the_keys_a_page_owns_are_one_set() -> None:
    assert _spelled(r'"last_edited_time", "archived", "version"') == ["flatten.py"]


def test_a_list_of_any_depth_is_unfolded_in_one_place() -> None:
    assert _spelled(r"for \w+ in value for \w+ in \w+\(") == ["flatten.py"]


def test_the_least_text_the_body_index_finds_is_one_constant() -> None:
    assert _spelled(r"^\s*\w*MIN_TEXT\s*=") == ["query.py"]


def test_the_text_of_a_body_is_taken_from_its_markdown_in_one_place() -> None:
    """The index of bodies holds what `body.visible` gives, and takes it at one line."""
    assert _spelled(r"\bMarkdownIt\(") == ["body.py"]
    assert _spelled(r"\bbody\.visible\(") == ["body_search.py"]
    assert _spelled(r"INSERT INTO \{table\}\(rowid, text\)") == ["body_search.py"]


def test_a_list_of_strings_of_a_config_is_checked_in_one_place() -> None:
    assert _spelled(r"isinstance\(\w+, list\) or not all\(isinstance\(\w+, str\)") == ["profiles.py"]


def test_an_id_is_made_bare_in_one_place() -> None:
    assert _spelled(r'replace\("-", ""\)') == ["settings.py"]


def test_the_page_size_of_a_notion_list_is_one_constant() -> None:
    assert _spelled(r"page_size\D*\b100\b|PAGE_SIZE = 100") == ["notion.py"]


def test_the_clock_is_read_in_one_place() -> None:
    assert _spelled(r"datetime\.now\(") == ["db.py"]


def test_the_wait_for_a_busy_database_is_one_constant() -> None:
    assert _spelled(r"busy_timeout=\d*[1-9]") == []


def test_an_answer_reads_the_database_in_one_place() -> None:
    """There it is refused where the file was opened anew since the answer was begun."""
    assert _spelled(r"_catalog\._(reading|connection|conn)\b") == ["catalog.py"]


def test_whether_the_file_has_the_table_of_the_syncs_own_marks_is_asked_in_one_place() -> None:
    assert _spelled(r"name\s*=\s*'sync_meta'") == ["db.py"]


def test_the_requests_of_a_pass_are_charged_in_one_place() -> None:
    # Either counter, between any two readings of the client's `stats`: one line
    # each in `RunCounters.charge`.
    spelled = _spelled(r"\.(requests|http_429) - \w+\.(requests|http_429)\b")
    assert spelled == ["sync/write.py", "sync/write.py"]


def test_the_marks_of_the_tools_are_made_in_one_place() -> None:
    assert _spelled(r"ToolAnnotations\(") == ["tool_marks.py"] * 3


def test_the_properties_of_a_page_as_read_are_taken_in_one_place() -> None:
    assert _spelled(r"strip_volatile\(by_id\(") == ["sync/pages.py"]


def test_the_names_of_the_properties_by_id_are_taken_from_a_schema_in_one_place() -> None:
    assert _spelled(r"\{\w+(\[|\.get\()\"id\"[\])]: \w+ for \w+, \w+ in ") == ["sync/pages.py"]


def test_the_version_of_a_page_as_read_is_taken_in_one_place() -> None:
    assert _spelled(r"page_version\(props_as_read\(") == ["sync/relations.py"]


def test_a_message_of_the_write_socket_is_made_in_one_place() -> None:
    assert _spelled(r'\.encode\(\) \+ b"\\n"') == ["write_protocol.py"]


def test_the_unknown_outcome_of_a_write_and_its_unknown_version_are_one_constant_each() -> None:
    """A row whose outcome is not known and a version not known are spelled where
    the journal declares them; the other words "unknown" are of other things: the
    schema of the journal, a JSON type, a commit not read."""
    assert _spelled(r"[\"']unknown[\"']") == [
        "db.py", "describe.py", "sync/runner.py", "sync/runner.py", "sync/runner.py",
        "sync/write_journal.py", "sync/write_journal.py",
    ]


def test_the_answer_of_a_dry_run_is_made_in_one_place() -> None:
    """Every write that stops at a dry run ends its row and answers through the
    journal, so the answer keeps one form."""
    assert _spelled(r'"dry_run": True') == ["sync/write_journal.py"]


# The strings that name the time a queued body waits for, by the file: the table, and the reads
# and the writes of the queue.
NAME_THE_WAIT = {"db.py": 1, "sync/bodies.py": 5, "sync/body_queue.py": 9}


def test_the_wait_for_a_template_is_told_by_the_journal_alone() -> None:
    """`filling_until` tells it, and gives it to the queue at the places a body is queued: as
    written, by a pass and by the daemon, and as a first one (`queue_first`)."""
    assert _spelled(r"\bfilling_until\(") == ["sync/write.py", *["sync/write_journal.py"] * 4]
    assert _spelled(r"\bbody_queue\.first\(") == ["sync/write.py", "sync/write_journal.py"]
    assert _spelled(r"\bbody_queue\.edited\(") == ["sync/write.py"]
    assert _spelled(r"\bbody_queue\.refresh\(") == ["sync/write_journal.py"]
    assert _spelled(r"\bbody_queue\.behind\(") == ["sync/write_journal.py"]
    assert {(file, sql.removesuffix(" WHERE page_id = ? AND queued_at = ?"))
            for file, sql in _statements(r"\bnot_before = \?")} == {
        ("sync/bodies.py", f"UPDATE body_queue SET {how}") for how in (
            "not_before = ?",
            "reason = 'same_minute', not_before = ?, attempts = 0, last_error = NULL",
            "attempts = attempts + 1, last_error = ?, not_before = ?")} | {
        ("sync/body_queue.py", "UPDATE body_queue SET not_before = ? WHERE ")}
    # In whatever other SQL gives one, the column is
    # named, by a string of its own too: as many strings name it as did. A string there is now,
    # changed in its place, is not told (`SET not_before = NULL` made `= '9'`), and a new one
    # that only reads the column fails here too: it is counted.
    assert Counter(_said(r"(?i)\bnot_before\b")) == NAME_THE_WAIT
    # But for an INSERT that names no column.
    assert _said(r"(?i)\binto\s+body_queue\b(?!\s*\([^)]*\bpage_id\b)") == []


def test_a_column_of_json_of_a_row_of_the_journal_is_parsed_in_one_place() -> None:
    """`before_json` and `after_json` are read by the readers of the journal, none of which
    fails on a text that cannot be read; so is a key of `after_json` in SQL (`says`)."""
    assert _spelled(r"json\.loads\(.*(before|after)_json") == []
    assert set(_spelled(r"(read_json|object_of)\(.*(before|after)_json")) \
        == {"sync/write_journal.py"}
    assert set(_spelled(r"json_(extract|type|each)\((before|after)_json")) \
        == {"sync/write_journal.py"}


def _said(pattern: str) -> list[str]:
    """The files of the package, relative to it, with a string that matches `pattern`, one
    entry per string."""
    return [file for file, _text in _statements(pattern)]


def _strings(tree: ast.Module) -> Iterator[tuple[ast.expr, str]]:
    """The strings of a module and what each says, one built of parts and each of its parts
    too: what is in the braces of one is told by its source. A docstring is none: it is read by
    people, and says names as they are."""
    nodes = list(ast.walk(tree))
    docs = {id(node.body[0].value) for node in nodes
            if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
            and node.body and isinstance(node.body[0], ast.Expr)}
    for node in nodes:
        if isinstance(node, ast.JoinedStr):
            yield node, "".join(
                f"{{{ast.unparse(part.value)}}}" if isinstance(part, ast.FormattedValue)
                else str(getattr(part, "value", "")) for part in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and id(node) not in docs:
            yield node, node.value


def _modules() -> Iterator[tuple[str, ast.Module]]:
    """The files of the package, relative to it."""
    for path in sorted(SRC.rglob("*.py")):
        yield str(path.relative_to(SRC)), ast.parse(path.read_text("utf-8"))


def _statements(pattern: str) -> list[tuple[str, str]]:
    """The strings of the package that match `pattern`, each with its file, relative to it."""
    return [(file, text) for file, tree in _modules() for node, text in _strings(tree)
            if isinstance(node, ast.Constant) and re.search(pattern, text)]


# The journal, or a table whose name is given, as a statement names it after a keyword or a comma:
# in quotes or not, by its database or not.
JOURNAL = r"""(\s+|(?=["`\[])|(?<=,))(["`\[]?\w+["`\]]?\s*\.\s*)?["`\[]?(writes\b|\{table\})"""
# What a statement that reads the journal may ask for with no `db.rows_read`: nothing of it is a
# text that can be spoiled. The states of a row are the table's own (its CHECK).
NO_TEXT = (r"SELECT\s+(1|id|state|MAX\((row)?id\)|rowid)\s+FROM"
           rf"({JOURNAL}|\s+\{{|\s+(?=\())")
# A read of the journal, or of such a table.
READS = (rf"\bSELECT\b.*(\b(FROM|JOIN)|,){JOURNAL}"
         rf"|\b(UPDATE|INTO|FROM){JOURNAL}.*\bRETURNING\b")
# Read by the merge of the branch that writes this file: till then its reads stay as they are.
READS_LATER = {"sync/body_revert.py"}


def _reads_past_rows_read(tree: ast.Module) -> list[str]:
    """The statements that read a text of the journal and are not given to `rows_read`, as
    `rows_read(conn, sql)` or by a name of the module that no `execute` is given.

    Not seen: a statement whose `SELECT` and table are in strings apart (`"SELECT op FROM " +
    table`), a table given under another name than `table`, a view or a query with a name
    (`WITH`) over the journal, the journal in single quotes (`'writes'`), in
    parentheses (`(writes)`) or after a comment (`FROM/**/writes`), and an `UPDATE OR IGNORE writes`, or
    with another word after `OR`, that has a `RETURNING`."""
    given = [arg for call in ast.walk(tree) if isinstance(call, ast.Call)
             and getattr(call.func, "attr", getattr(call.func, "id", "")) == "rows_read"
             for arg in (*call.args[1:2], *(k.value for k in call.keywords if k.arg == "sql"))]
    read = {id(node) for arg in given for node in ast.walk(arg)}
    names = {arg.id for arg in given if isinstance(arg, ast.Name)}
    names -= {arg.id for call in ast.walk(tree) if isinstance(call, ast.Call)
              and getattr(call.func, "attr", "").startswith("execute")
              for arg in call.args if isinstance(arg, ast.Name)}
    read |= {id(node) for one in ast.walk(tree) if isinstance(one, ast.Assign)
             and all(isinstance(t, ast.Name) and t.id in names for t in one.targets)
             for node in ast.walk(one.value)}
    parts = {id(part) for whole in ast.walk(tree) if isinstance(whole, ast.JoinedStr)
             for part in whole.values}
    flags = re.IGNORECASE | re.DOTALL
    return [sql for node, sql in _strings(tree) if id(node) not in read | parts
            and re.search(READS, re.sub(NO_TEXT, "", sql, flags=flags), flags)]


def test_the_texts_of_the_journal_are_read_in_one_place() -> None:
    """`db.rows_read`: a text that is no UTF-8 fails the statement that asks for it any other
    way, and with it the start of the daemon, a pass or a call that only passes the row by."""
    assert [(file, sql) for file, tree in _modules() if file not in READS_LATER
            for sql in _reads_past_rows_read(tree)] == []
    assert _spelled(r"text_factory = ") == ["db.py"] * 2


@pytest.mark.parametrize("read", [
    'c.execute("SELECT op FROM writes")',
    'c.execute(f"SELECT op FROM writes {w}")',
    'c.execute("SELECT op FROM writes " + w)',
    'c.execute("SELECT op FROM writes {}".format(w))',
    'c.execute("SELECT op FROM\\nwrites")',
    'c.execute("SELECT op FROM  writes")',
    'c.execute("select op from writes")',
    'c.execute("SELECT op FROM pages, writes")',
    'c.execute("SELECT op FROM pages,writes")',
    'c.execute("SELECT op FROM pages,main.writes")',
    'c.execute(f"SELECT op FROM pages,{table}")',
    """c.execute('SELECT op FROM "writes"')""",
    """c.execute('SELECT op FROM"writes"')""",
    'c.execute("SELECT op FROM [writes]")',
    'c.execute("SELECT op FROM `writes`")',
    'c.execute("SELECT op FROM main.writes")',
    """c.execute('SELECT op FROM "main" . "writes"')""",
    'c.execute("SELECT op FROM pages, main.writes")',
    """c.execute(f'SELECT op FROM "{table}"')""",
    'c.execute(f"SELECT op FROM main.{table}")',
    'c.execute("UPDATE main.writes SET state = state RETURNING op")',
    'c.execute("SELECT w.op FROM pages JOIN writes AS w")',
    'c.execute(f"SELECT op FROM {table}")',
    'c.execute(sql="SELECT op FROM writes")',
    'c.execute("UPDATE writes SET state = state RETURNING op")',
    'c.execute("SELECT 1 FROM writes UNION SELECT op FROM writes")',
    'c.execute("SELECT op FROM writes" if w else "SELECT id FROM writes")',
    'sql = "SELECT op FROM writes"\nc.execute(sql)',
    'sql = "SELECT op FROM writes"\nrows_read(c, sql)\nc.execute(sql)',
])
def test_a_text_of_the_journal_read_any_other_way_is_seen(read: str) -> None:
    assert len(_reads_past_rows_read(ast.parse(read))) == 1


@pytest.mark.parametrize("read", [
    'db.rows_read(c, "SELECT op FROM writes")',
    'db.rows_read(c, f"SELECT op FROM {table} " + w)',
    'sql = "SELECT op FROM writes"\nrows_read(c, sql, ())',
    'c.execute("SELECT id FROM writes WHERE op = ?")',
    """c.execute('SELECT id FROM "writes" WHERE op = ?')""",
    'c.execute("SELECT id FROM main.writes WHERE op = ?")',
    """c.execute('SELECT op FROM "writes_v3"')""",
    'c.execute("SELECT title FROM pages WHERE id IN (SELECT 1 FROM writes)")',
    'c.execute("SELECT op FROM writes_v3")',
])
def test_what_reads_no_text_of_the_journal_or_reads_it_whole_is_let_by(read: str) -> None:
    assert _reads_past_rows_read(ast.parse(read)) == []


def test_what_a_row_of_the_journal_holds_is_named_for_the_reader_in_one_place() -> None:
    """As `list_writes` gives it, `before` and `after`: the columns are named otherwise."""
    assert _said(r"\brow's \W?(before|after)|`(before|after)`") == ["sync/write_journal.py"] * 2


def test_the_name_of_a_tool_that_refusals_and_descriptions_name_is_one_constant() -> None:
    """Alone or within a text: a refusal that spelled the name itself would go on sending
    the reader to a tool that is gone."""
    assert _said(r"\b(inspect_sync|list_writes|list_comments)\b") == ["tool_names.py"] * 3


def test_no_text_sends_the_reader_to_a_tool_by_the_name_it_had() -> None:
    """The names before 0.5.0 are words too, and the journal is a table of one of them:
    only the ways a text names a tool are looked for, not the words."""
    had = r"(status|writes|comments)"
    assert _said(rf"\(tool {had}\)|\b(in|row of) {had}\b|[`']{had}[`']") == []


def test_a_required_argument_is_refused_in_one_place() -> None:
    """`write_base.required_text` says it; the schema hash is yet to go through it."""
    assert _spelled(r"is required: the ") == ["sync/writes_admin.py"]


def test_the_schema_held_of_a_collection_is_read_in_one_place() -> None:
    """The writes read it through `write.schema_held`; the catalog has a reader of its own."""
    assert _spelled(r'"SELECT schema_json FROM data_sources') == ["catalog.py", "sync/write.py"]


def test_whether_a_write_is_a_dry_run_is_read_off_its_request_in_one_place() -> None:
    """`WriteService._journaled` puts the flag in every request. The server reads its own."""
    assert _spelled(r'get\("dry_run"') == ["write_access.py"]


def test_the_live_pages_of_a_collection_are_listed_in_one_place() -> None:
    """The probe of a page Notion serves takes one of them, the last written first."""
    assert _said(r"^SELECT id FROM pages WHERE data_source_id = \? AND gone_at IS NULL$") == [
        "sync/write.py"]


def test_a_request_of_a_write_that_failed_ends_the_call_in_one_place() -> None:
    """`write_journal.as_failures`; one that frees a key first, or looks again, has more
    to do than that."""
    tail = re.compile(r"\(NotionHTTPError, RateLimited, NotionUnavailable, Stopped\) as exc:"
                      r"\s+raise _?failure\(exc\)")
    assert [str(path.relative_to(SRC)) for path in sorted(SRC.rglob("*.py"))
            for _ in tail.finditer(path.read_text("utf-8"))] == ["sync/write_journal.py"]


def test_what_another_write_made_is_told_in_one_place() -> None:
    """The look for what a lost request made leaves out what another row names, of a page, a
    comment or a file alike."""
    assert _said(r"SELECT 1 FROM writes WHERE.* id != \?|FROM writes WHERE op = \? AND id != \?") \
        == ["sync/write_journal.py"]


def _private_reaches() -> list[str]:
    """Every use in the package of another module's private name, imported by name
    or read off the imported module."""
    found = []
    for path in sorted(SRC.rglob("*.py")):
        nodes = list(ast.walk(ast.parse(path.read_text("utf-8"))))
        modules: set[str] = set()
        for node in nodes:
            if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "trove":
                if node.module in ("trove", "trove.sync"):
                    modules.update(alias.asname or alias.name for alias in node.names)
                found += [f"{path.name}: {alias.name}" for alias in node.names
                          if alias.name.startswith("_")]
        found += [f"{path.name}: {node.value.id}.{node.attr}" for node in nodes
                  if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                  and node.value.id in modules and node.attr.startswith("_")]
    return found


def test_no_module_reaches_into_the_private_names_of_another() -> None:
    assert _private_reaches() == []
