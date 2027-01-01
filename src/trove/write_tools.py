"""The tools that write to Notion, registered on the MCP server.

`server.build_server` registers them only where a profile file is known
(`write_access.Access.writes`), and the server offers a session those its
profile allows (`Access.tools`). Each passes its call to the sync daemon's socket through
`Tools`. Their descriptions are the contract an agent reads: what each tool
writes, what it refuses and with which code.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import Field

from trove import answers
from trove.api_limits import REQUEST_BYTES_MAX
from trove.body import DEPTH_MAX, NOT_CARRIED
from trove.profiles import TRASH_LEVEL
from trove.tool_marks import LIVE_READ, WRITES
from trove.tool_names import LIST_COMMENTS, LIST_WRITES
from trove.upload_files import FIELD_NAME_MAX
from trove.write_base import OTHER_FORM
from trove.write_protocol import (
    CALL_GETS_MAX,
    CALL_SECONDS_MAX,
    DELETE_COST_S,
    GET_COST_S,
    LATE_LIST,
    LONG_PATCH_BYTES,
    LONG_PATCH_MORE_S,
    PATCH_COST_S,
    UPLOAD_MAX,
    trashes_max,
)

if TYPE_CHECKING:
    from trove.server import Tools

# A change that loses data asks a person each time (delete_view too): the mark is
# on the tool.
CONFIRM = {"anthropic/requiresUserInteraction": True}
# What each request of a body write takes, as the tools say it.
_PRICES = (f"a read of a list of blocks about {GET_COST_S:g} s, a write of up to 100 "
           f"blocks {PATCH_COST_S:g} s, {PATCH_COST_S + LONG_PATCH_MORE_S:g} s where they are "
           f"more than {LONG_PATCH_BYTES // 1000} KB, a block to the trash {DELETE_COST_S:g} s")

# What the schema of `revert` says of each argument.
WriteId = Annotated[int, Field(description=(
    f"The write to undo: 'write_id' of its answer, or 'id' of its row in {LIST_WRITES}."))]
RevertDryRun = Annotated[bool, Field(description=(
    "true: check everything, send nothing, and say what would be done: the request to Notion; "
    "for blocks, how many go to the trash ('trash'), wait for the next call ('left') or come "
    "back ('restore'); for a file, its name and place."))]

# `server.build_server`'s `tool`: registers a function as a tool, refusals as text.
Register = Callable[..., Callable[[Callable[..., str]], Callable[..., str]]]


def register(tool: Register, tools: Tools) -> None:
    """Register every write tool, and list_views, on the server `tool` is of."""
    @tool(
        name="update_page",
        description=(
            "Change properties or the icon of one page through the sync daemon, "
            "as the profile this server runs under allows. 'properties' maps a "
            "property name or id (a key that is the name of one and the id of "
            "another is refused, invalid_value) to a value in the form query "
            "answers with: text "
            "for title and rich_text, a number, true/false, an option name for "
            "select and status (an option the schema lacks is refused, "
            "unknown_option, unless the profile's create_options names that "
            "select or multi_select: then the name goes to Notion as given, which "
            "makes the option, and the answer's options_created lists it; a name "
            "with a comma is refused, a status option is never made), a list of "
            "names for multi_select, {start, end?, time_zone?} "
            "or null for a date, a list of page ids for a relation (the whole list replaced: a "
            "page in the trash, which query does not show there, loses its link when the list "
            "leaves it out, and the revert of that write puts it back only where 'warning' named "
            "the page as taken out: it names those a list written to a two-way relation "
            "leaves out, as far as the sync knows of them, and "
            "'dry_run' names them before anything is written: to keep a link, add the id of its "
            "page to the list; it names those the write set too), a list of user ids "
            "or names for people (a name, whatever its case, is looked for among the users of "
            "the workspace and the people and groups in the pages Trove holds; one that no "
            "one or more than one bears is refused, invalid_value, with those who may be "
            "meant and their ids), "
            "{lat, lon, name?, address?, aws_place_id?, google_place_id?} or null "
            "for a place (no lookup from a name or address), {state: \"verified\", "
            "date?} (start and end with a time) or {state: \"unverified\"} for a "
            "verification (wiki databases only; Notion sets verified_by), a list "
            "of {name, url} for files, each an https link, the whole list replaced, in "
            "its order (of a file Notion hosts, which query shows so, url null keeps the one the "
            "property holds, under its name: a new one is attach_file, a rename api_unsupported; "
            "of several of one name give all, or none; a write that leaves one out loses it, and "
            "is update_page_destructive; outcome_unknown of a list over such files: "
            f"{LATE_LIST}). "
            "Formulas, rollups and other computed properties are refused. "
            "'expected_version' is the version query gave for the page; if the "
            "page changed since, nothing is written (version_conflict). The version "
            "is of the properties: the body, the cover and comments are not "
            "compared, nor the icon but for one Notion hosts. Notion takes no "
            "condition on a write, so an edit made in "
            "Notion at the same moment, after the daemon's last look, to a field "
            "this call writes is written over. 'icon' is "
            "one emoji (over an icon Notion hosts, which no link puts back, it is "
            "update_page_destructive). A page outside databases has one property, its title. "
            "'dry_run' checks everything and returns the request it "
            "would send, writing nothing. 'allow_flatten' lets a write replace "
            "formatted text with plain text. The answer carries the page as "
            "query would show it now, its new version and what changed; "
            "'not_as_asked' names a property that held another value when read right "
            "after the write: someone may have changed it, and the revert is refused. "
            "A refusal starts with its code."
        ),
        annotations=WRITES,
    )
    def update_page(
        page_id: str,
        expected_version: str,
        properties: dict[str, Any] | None = None,
        icon: str | None = None,
        dry_run: bool = False,
        allow_flatten: bool = False,
    ) -> str:
        return answers.as_json(tools.update_page(
            page_id=page_id, expected_version=expected_version, properties=properties,
            icon=icon, dry_run=dry_run, allow_flatten=allow_flatten,
        ))

    @tool(
        name="update_page_destructive",
        description=(
            "The write of update_page, in the same arguments, for one that loses files "
            "Notion hosts — those of a files property its list does not name ({name, url: "
            "null} keeps one), or the page's icon: no link puts them back. A "
            "person confirms each call. There is no revert. An edit made in Notion at "
            "the same moment is written over, as by update_page. 'warning', in a 'dry_run' too, "
            "names the links to pages in the trash that a list written to a two-way relation "
            "takes out for good, as there. A write that loses no "
            "such file is refused here (invalid_value): it is update_page."
        ),
        annotations=WRITES,
        meta=CONFIRM,
    )
    def update_page_destructive(
        page_id: str,
        expected_version: str,
        properties: dict[str, Any] | None = None,
        icon: str | None = None,
        dry_run: bool = False,
        allow_flatten: bool = False,
    ) -> str:
        return answers.as_json(tools.update_page(
            "update_page_destructive", page_id=page_id, expected_version=expected_version,
            properties=properties, icon=icon, dry_run=dry_run, allow_flatten=allow_flatten,
        ))

    # Said by each tool that takes a template: Notion applies it after it answers,
    # so no check of the write sees the body it leaves.
    _template_unweighed = (
        "The template's content is not weighed: the body it leaves may take more than "
        f"{CALL_GETS_MAX} requests to Notion to read, more than one call makes. read_body "
        "then answers only from the sync's copy (body_too_large without one), and "
        "append_body, replace_body, update_block and delete_blocks refuse the page with "
        "body_too_large: such a body is edited in Notion."
    )

    @tool(
        name="create_page",
        description=(
            "Make one page in a collection Trove syncs, or under a page, through "
            "the sync daemon, as the profile this server runs under allows (level "
            "write). 'parent' is {\"collection\": \"<name>\"} or "
            "{\"page_id\": \"<id>\"}: a page under a page (a row's too) is a page "
            "outside databases, whose one property is its title, and takes no "
            "'idempotency_key' — after a lost answer it is not looked for. "
            "'properties' maps a property name or "
            "id (a key that is the name of one and the id of another is refused) "
            "to a value in the same form as update_page takes, a person by name too. "
            "'icon' is one "
            "emoji. 'body' is the page's text in markdown, the subset read_body "
            "gives: paragraphs, headings 1-4, lists, to-dos (- [ ]), quotes, fenced "
            "code with a language, rules (---), bold, italic, strikethrough, code "
            "spans, links, <empty-block/> for an empty paragraph; a backslash before "
            "a sign writes the sign itself. Anything else (an image, HTML, a heading "
            "of level 5) is refused by its line, and so is a body one request cannot "
            "carry: more than 100 blocks side by side or nesting deeper than 2 levels; "
            f"one read_body could not read back (more than {CALL_GETS_MAX} requests to Notion, "
            "about one per block with children) is body_too_large. "
            "Code in a language Notion does not have is written as plain text, words "
            "after the language of code (a title) are not written, and a "
            "numbered list that starts elsewhere than 1 does not keep its start, for "
            "Notion's API takes none (it is numbered from 1, or on from the numbered "
            "items right before it): the answer's 'warning' says so by the line. "
            "'idempotency_key' (up to 200 "
            "characters, chosen from what the page means, e.g. '<import-batch>:<row>') "
            "makes a repeat return the same page with created: false instead of "
            "a second one, even after a lost answer; without it a create is not "
            "idempotent and a repeat makes another page. After a lost answer the "
            "page is looked for among the collection's fresh pages that this "
            "integration made and no other write did, then held to what was asked "
            "(fields, icon, the plain text of the body): one a person edited since is "
            "still taken, with not_as_asked naming what differs, and its revert does "
            "not trash it; one that differs and was made over two minutes after the "
            "answer was lost is another's (two installs on one token), and one that by the "
            "clock may be of before the call may be: ambiguous_retry, nothing made; look at "
            "the page it names, and use a new key only where that is not the one asked for. "
            "A repeat with the key and other "
            "values: after a page made, idempotency_mismatch; after a lost answer, "
            "the same look — found, that page with input_differed: true; none, the "
            "new values are made. "
            "'template' is \"default\" (the collection's default template) or the "
            "id of a template page of the collection; only with a collection "
            "parent and without 'body', for the template provides the content. "
            "Notion applies it after it answers: the body is empty at first and "
            "filled within seconds, so read_body or append_body after that; the "
            "answer's 'template' says so. " + _template_unweighed + " A collection "
            "without a default template, "
            "or an id Notion does not have, is Notion's refusal. "
            "'dry_run' checks "
            "everything and returns the request it would send. The answer carries "
            "the page's id, url, the place it was made in ('parent'), the page as query "
            "would show it and its version; revert (level delete) moves it to the trash while "
            "its fields, body, icon and cover are as made; it is version_conflict if they "
            "changed, and always "
            "for a page made from a template, whose body could not be read after, or that by the "
            "clock may be another's: then "
            "trash_page with expected_version. A refusal starts with its code."
        ),
        annotations=WRITES,
    )
    def create_page(
        parent: dict[str, Any],
        properties: dict[str, Any],
        icon: str | None = None,
        body: str | None = None,
        template: str | None = None,
        idempotency_key: str | None = None,
        dry_run: bool = False,
    ) -> str:
        return answers.as_json(tools.create_page(
            parent=parent, properties=properties, icon=icon, body=body,
            template=template, idempotency_key=idempotency_key, dry_run=dry_run,
        ))

    # What the answer of a write of a body says when the body read after it is not
    # the one it left (`sync/body_write.py`, `finished`).
    _not_as_left = (
        "'body_version' is null where the body could not be read after the write, and, "
        "with a 'warning' that says so, where the body read is not the one the write left: "
        f"someone edited it meanwhile, or {OTHER_FORM}. The write "
        "landed, but revert does not undo it: read_body before writing again."
    )

    def _looked_at(what: str, lost: str) -> str:
        """When a write that erases `what` reads the body, and what an edit then meets."""
        return ("The body is read before the first request, and again before the request "
                f"after a wait (a 429, or a lost answer): {what} changed meanwhile is "
                "left as it is, and the write stops. With no such wait, or after its last "
                f"look, an edit made in Notion {lost}. ")

    @tool(
        name="append_body",
        description=(
            "Add markdown to the body of one page through the sync daemon, as the "
            "profile this server runs under allows (level write). 'markdown' is "
            "the subset create_page takes for 'body'; anything else is refused by its "
            "line, a link of file:, javascript:, vbscript: or data: too, and a block "
            f"nested deeper than {DEPTH_MAX} levels, more than Notion holds (one of the top "
            "level is 1; a paragraph or code under a list item is a level too). "
            "'expected_body_version' is the body_version read_body gave: "
            "a body changed since is not written (version_conflict). 'position' is "
            "\"end\" (the default), \"start\" or {\"after_block\": \"<id>\"} with "
            "the id of a block of the body's top level, as a placeholder of "
            "read_body names it. A long text goes in several requests to Notion, "
            "in order; at most 1000 blocks in one call, none of more than "
            f"{REQUEST_BYTES_MAX // 1000} KB by itself, none to a body read_body "
            "does not read before the write and none after which "
            f"read_body could not read the body back (more than {CALL_GETS_MAX} "
            "requests to Notion), and none whose requests together (reading the "
            "body, writing the markdown, reading it back) take longer than the "
            f"{CALL_SECONDS_MAX:.0f} s of one call, {_PRICES}: body_too_large, "
            "before anything is sent, and the refusal says whether a smaller "
            "piece of the markdown still fits (blocks of the top level, each "
            "whole with what is under it) or not even the smallest, which is "
            "then added by hand in Notion; one that fits only without the wait for "
            "another write under way is refused with busy: call again. If a "
            "request fails in the middle, what was written stays: the refusal "
            "(partial_write) and the journal say how many blocks of how many, and "
            "a call again with "
            "the same expected_body_version is a version_conflict — read the body "
            "first. 'dry_run' checks everything and returns the first request it "
            "would send. The answer carries 'written' and the new 'body_version'. "
            f"{_not_as_left} A 'warning' also says what create_page's does of the markdown. "
            "revert puts back the body as it was before, if it has not changed "
            "since. A refusal starts with its code."
        ),
        annotations=WRITES,
    )
    def append_body(
        page_id: str,
        markdown: str,
        expected_body_version: str,
        position: str | dict[str, str] = "end",
        dry_run: bool = False,
    ) -> str:
        return answers.as_json(tools.append_body(
            page_id=page_id, markdown=markdown, expected_body_version=expected_body_version,
            position=position, dry_run=dry_run,
        ))

    @tool(
        name="replace_body",
        description=(
            "Make the body of one page the given markdown through the sync daemon, "
            "as the profile allows (level write): the markdown (the subset "
            "append_body takes; empty empties the body) is appended at the end, "
            "then every block of the body before it goes to Notion's trash, its "
            "children with it — restorable there, not deleted. "
            "'expected_body_version' is the body_version read_body gave: a body "
            "changed since is not written (version_conflict). A body read_body "
            f"gives with 'lossless': false ({NOT_CARRIED}) is refused: replacing it would trash "
            "what markdown cannot write back; use append_body. "
            + _looked_at("an old block", "goes to the trash with the old block")
            + "A body read_body "
            f"could not read back (more than {CALL_GETS_MAX} requests to Notion), "
            "or a replace whose requests together (reading the body, writing the "
            "new one, a request to trash each old block of the top level, reading "
            f"it back) take longer than the {CALL_SECONDS_MAX:.0f} s of one call, "
            f"{_PRICES}, is refused with body_too_large before "
            "anything is sent; one that fits only without the wait for another "
            "write under way, with busy: call again. If a request fails "
            "in the middle, the refusal (partial_write once something landed) "
            "and the journal say how many new blocks "
            "were written and how many old ones trashed. 'dry_run' checks "
            "everything and returns the first request it would send. The answer "
            "carries 'written', 'trashed' and the new 'body_version'. "
            f"{_not_as_left} A 'warning' also says what create_page's does of the markdown. "
            "revert brings back the body before, if it has not "
            "changed since, in parts where one call does not hold it: its answer's "
            "'left' lists the blocks still to trash, and revert again goes on (see "
            "revert). The blocks then are new ones; where the replace stopped with "
            "none of the old ones known to be in the trash, they keep their ids, but for one "
            "whose trash got no answer. A refusal starts with its code."
        ),
        annotations=WRITES,
    )
    def replace_body(
        page_id: str, markdown: str, expected_body_version: str, dry_run: bool = False
    ) -> str:
        return answers.as_json(tools.replace_body(
            page_id=page_id, markdown=markdown, expected_body_version=expected_body_version,
            dry_run=dry_run,
        ))

    @tool(
        name="update_block",
        description=(
            "Make one block of the body of one page the given markdown through the "
            "sync daemon, as the profile allows (level write), its children left as "
            "they are. 'block_id' is the id read_body with_ids names, at any depth; "
            "a block inside a copy of a synced block belongs to the page of the "
            "original and is refused with invalid_value: write it there. "
            "'markdown' is one block of the subset append_body takes, without "
            "children, of the block's own type: a paragraph, a heading 1-4 that does "
            "not fold, a list item, a to-do, a quote, code; a row of a table is one "
            "line of a GFM table, | a | b |, as many cells as the table is wide, "
            "<br> for a line break in a cell; an empty paragraph is <empty-block/>, "
            "and an empty markdown is refused. Refused with invalid_value: another "
            "type (delete the block and append_body the new one after_block), more "
            "than one block, a block of another type (a rule, a toggle, a callout, "
            "a table itself, columns, a file), and a block holding what markdown "
            "does not carry (a colour, underline, a mention), which the write would "
            "take away. 'expected_body_version' is the body_version read_body gave: "
            "a body changed since is not written (version_conflict). "
            + _looked_at("a block", "to the block is written over")
            + "The answer "
            "carries the new 'body_version', to write the next block without "
            "reading again. It is reckoned from the body read before the write and the block "
            "as Notion answered it: the body is not read after. An edit made in Notion "
            "meanwhile to another block is not said here: the next write by this version, or "
            "the revert, is version_conflict, and the edit stays. 'body_version' is null, with a 'warning', "
            "where the block answered is not as the write left it: someone edited it "
            f"meanwhile, or {OTHER_FORM}. The write landed, but "
            "revert does not undo it: read_body before writing again. A 'warning' also names a "
            "language of code Notion does not have, written as plain text, and words after "
            "the language, not written. 'dry_run' checks everything and returns the request it "
            "would send. revert puts the block's markdown before back, if the body "
            "has not changed since. A refusal starts with its code."
        ),
        annotations=WRITES,
    )
    def update_block(
        page_id: str, block_id: str, markdown: str, expected_body_version: str,
        dry_run: bool = False,
    ) -> str:
        return answers.as_json(tools.update_block(
            page_id=page_id, block_id=block_id, markdown=markdown,
            expected_body_version=expected_body_version, dry_run=dry_run,
        ))

    # What a trash of blocks needs beside write, by the table the daemon decides by.
    _trash_levels = ", and ".join(
        f"{level} where a block is or holds a {kind.removeprefix('child_')}"
        for kind, level in TRASH_LEVEL.items()) \
        + "; what is inside such a page or database goes with it and adds no level"

    @tool(
        name="delete_blocks",
        description=(
            "Send blocks of the body of one page to Notion's trash through the sync "
            f"daemon, as the profile allows (level write, and {_trash_levels}), each "
            "with its children — restorable there, not deleted. What a block holds is "
            "read before the first request, and again before the request after a wait ("
            "a 429, or a lost answer): blocks changed meanwhile are left as they are, and "
            "the call stops (version_conflict, or partial_write once a block is in the "
            "trash). With no such wait, or after its last look, an edit made in Notion "
            "goes to the trash with the block, and a page or database put in it goes "
            "with it at the level already held. 'block_ids' are the ids read_body "
            "with_ids names, at any depth, none twice and none inside another named "
            f"(at most {trashes_max()}); a block inside a copy of a synced block "
            "belongs to the page of the original and is refused with invalid_value, "
            "the copy itself is a block of this page. 'expected_body_version' is the "
            "body_version "
            "read_body gave: a body changed since is not touched (version_conflict). "
            "One call is one write of the journal, one request to Notion a block; a "
            "call whose requests together (reading the body, a request to trash each "
            "block, reading it back) take longer than the "
            f"{CALL_SECONDS_MAX:.0f} s of one call, {_PRICES}, is refused with "
            "body_too_large before anything is sent. Requests slower than their price, "
            "or a wait Notion asks for (429), stop it by the clock: no request is sent that would end past those "
            "seconds, 'left' in the answer names the blocks not trashed, and a call "
            "again with them and the new body_version trashes them; a revert stopped "
            "so names in 'left' the blocks still in the trash, and a revert again "
            "takes them out. If a request fails in the "
            "middle, the refusal and the journal name the blocks trashed and those "
            "left, and a call again with the same expected_body_version is a "
            "version_conflict. The answer carries 'trashed', 'left', the new 'body_version' "
            f"and 'revertible'. {_not_as_left} 'dry_run' checks everything, sends nothing and says "
            "'revertible' too. revert takes the blocks out of the trash, if the body "
            "has not changed since; Notion puts each at the end of its parent, so "
            "revert is refused (the blocks stay in the trash, the page history in "
            "Notion brings them back) unless each stood at the end of its parent, "
            "after it only blocks trashed by the same call: 'revertible' says which. "
            "A refusal starts with its code."
        ),
        annotations=WRITES,
    )
    def delete_blocks(
        page_id: str, block_ids: list[str], expected_body_version: str, dry_run: bool = False,
    ) -> str:
        return answers.as_json(tools.delete_blocks(
            page_id=page_id, block_ids=block_ids, expected_body_version=expected_body_version,
            dry_run=dry_run,
        ))

    _template_applied = (
        "'template' is \"default\" (the collection's default template) or the id of a "
        "template page of the collection (list_templates gives them). Notion applies it "
        "after it answers, its content and its properties, within seconds to a minute; "
        "nothing says when: read_body to see it. " + _template_unweighed + " A lost "
        "answer is not sent again "
        "(outcome_unknown: read the page). 'dry_run' checks everything and returns the "
        "request it would send. A refusal starts with its code."
    )

    @tool(
        name="apply_template",
        description=(
            "Apply a template to one page of a collection through the sync daemon, as "
            "the profile allows (level write): the template's content goes after the "
            "body the page has. " + _template_applied + " There is no revert: what the "
            "template added is taken away by hand or with replace_body."
        ),
        annotations=WRITES,
    )
    def apply_template(page_id: str, template: str, dry_run: bool = False) -> str:
        return answers.as_json(tools.apply_template(
            "apply_template", page_id=page_id, template=template, dry_run=dry_run))

    @tool(
        name="apply_template_destructive",
        description=(
            "Erase the body of one page of a collection and apply a template in its "
            "place, through the sync daemon (level write). A person confirms each call. "
            "There is no revert: Notion cannot bring an erased body back through its API; "
            f"the journal keeps the body as it was as markdown ('before' in {LIST_WRITES}). "
            "The erase takes everything in the body, sub-pages and databases in it "
            f"too, so a body holding what markdown does not carry ({NOT_CARRIED}) is refused "
            "(invalid_value), as by replace_body. 'expected_body_version' is the "
            "body_version read_body gave: a body changed since is not erased "
            "(version_conflict). The body is read before the request, and again before it "
            "is sent again after a 429: an edit made in Notion after the last look is "
            "erased with the body. " + _template_applied
        ),
        annotations=WRITES,
        meta=CONFIRM,
    )
    def apply_template_destructive(
        page_id: str, template: str, expected_body_version: str, dry_run: bool = False
    ) -> str:
        return answers.as_json(tools.apply_template(
            "apply_template_destructive", page_id=page_id, template=template,
            expected_body_version=expected_body_version, dry_run=dry_run))

    @tool(
        name="add_comment",
        description=(
            "Add a comment to one page through the sync daemon, as the profile "
            "allows (level comment on that page, which write and admin include); with "
            f"'discussion_id', one that {LIST_COMMENTS} gives for that page, it is a reply "
            "in that thread. With 'anchor', a fragment of the text of exactly one "
            "block of the page as read_body gives it (markdown or plain text; not "
            "inside a sub-page or a database; copies of synced blocks are not "
            "searched, their blocks belong to another page), the comment is on "
            "that block, and "
            "a reply in a thread of that block takes the same anchor; an anchor "
            "found in no block or in more than one is refused with invalid_value "
            "and nothing is sent. 'text' is markdown "
            "of one paragraph: bold, italic, strikethrough, code spans and links; "
            "a heading, a list, a quote, code or a second paragraph is refused by "
            "its line. The answer carries 'comment_id' and 'discussion_id', and "
            "'block_id' with an anchor. A "
            "comment has no revert; the journal keeps its text. 'dry_run' checks "
            "everything and returns the request it would send. If the answer from "
            "Notion is lost, the comment may or may not be there "
            "(outcome_unknown). 'idempotency_key' (up to 200 characters, chosen "
            "from what the comment means) makes a repeat of the same request "
            "return the same comment with created: false instead of a second one, "
            "even after a lost answer: the comments the integration made since "
            "on that page or block (in that thread for a reply) that no other "
            "write made are looked through, by their author; one resolved in the "
            "meantime is not listed by Notion and so not found. The one found is "
            "held to the plain text asked: one that differs is still taken, with "
            "not_as_asked: [\"text\"]; one that differs and was made over two minutes "
            "after the answer was lost is another's (two installs on one token), and one that "
            "by the clock may be of before the call may be: ambiguous_retry, nothing sent; look "
            "at the comment it names, and use a new key only where that is not the one asked "
            "for. A repeat with the key and "
            "another text: after a comment made, idempotency_mismatch; after a lost "
            "answer, the earlier text is looked for — found, that comment with "
            "input_differed: true; none, the new text is sent. Without it "
            "look before adding it again. A refusal starts with its code."
        ),
        annotations=WRITES,
    )
    def add_comment(
        page_id: str, text: str, discussion_id: str | None = None,
        anchor: str | None = None, idempotency_key: str | None = None,
        dry_run: bool = False,
    ) -> str:
        arguments: dict[str, Any] = {"page_id": page_id, "text": text, "dry_run": dry_run}
        if discussion_id is not None:
            arguments["discussion_id"] = discussion_id
        if anchor is not None:
            arguments["anchor"] = anchor
        if idempotency_key is not None:
            arguments["idempotency_key"] = idempotency_key
        return answers.as_json(tools.add_comment(**arguments))

    @tool(
        name="attach_file",
        description=(
            "Put a file of this machine at the end of the body of one page, or with 'property' "
            "into a files property of it, named by name or id, as the profile "
            "allows (level write, and a folder in the profile's upload_from the file lies "
            "in). 'path' is absolute or begins with ~/. A path outside those folders is "
            "refused (forbidden), and so are a hidden name, a link that leads out of them and "
            "one of several hard links to a file; a name with an extension Notion does not list is "
            f"invalid_value. A file is at most {UPLOAD_MAX >> 20} MiB, and no larger than the "
            "Notion plan of the workspace takes (5 MiB on the free one). Whoever can see the "
            "page can open the file. revert takes it off the page by the answer's 'write_id', "
            "but Notion's API deletes no file from its storage. "
            "A file this tool put on the page, sent there again under the same name with the same "
            "content, is not put there twice: 'created' is false, with the 'block_id' it has "
            "(or the 'property') and the 'write_id' of the write that put it there. One taken off the page since, "
            "or whose write was reverted, or whose block shows a link now, is put there anew; for a "
            "second copy send it under another name. It is known by its link, also once renamed, "
            "captioned or moved in the page: where that does not tell it from another file a person "
            "may have put in its block, or from one of its name in the property, the call is "
            "version_conflict and writes nothing: look there. "
            "'warning' says where a revert of it whose outcome is unknown may still take it off. "
            "In a property the file goes last, and the files there stay, one of the same name "
            "too; it holds at most 100, each of a name of at most "
            f"{FIELD_NAME_MAX} characters, an emoji counted as two. "
            "The answer then has 'property'; that of a call "
            "that wrote it, or found what an earlier one without an outcome wrote, also the "
            "'version' of the page after it; and 'not_as_asked', the names of the files the "
            "property does not hold as sent. One found there after "
            "an answer was lost is known by its name alone, and a person may have "
            "put it there: 'warning' says so, and revert does not take it out. "
            "'dry_run' checks the file, the profile and the page, changes nothing in Notion, "
            "and says by 'created' whether the file would be put there and by 'beside' which "
            "files the property holds. outcome_unknown: the "
            "answer from Notion was lost and the call could not tell whether the file is on "
            "the page. Call again: it is looked for before it is put there, and only one that "
            "gets there after that look is there twice. In a property such a late one takes out "
            "instead what was added there since: see that the other files are there. "
            "A refusal starts with its code."
        ),
        annotations=WRITES,
    )
    def attach_file(path: str, page_id: str, property: str | None = None,
                    dry_run: bool = False) -> str:
        return answers.as_json(tools.attach_file(path, page_id=page_id, property=property,
                                                 dry_run=dry_run))

    @tool(
        name="trash_page",
        description=(
            "Move one page to Notion's trash through the sync daemon, as the "
            "profile allows (level delete). Notion keeps a page in the trash for "
            "30 days and then deletes it for good; until then restore_page or "
            "revert brings it back. Nothing in Trove deletes a page for good. "
            "The pages and databases inside the page go to the trash with it (of a linked "
            "view of a database, only the view), and the answer does not name them. "
            "'expected_version', if given, is the version query gave: a page "
            "changed since is not trashed (version_conflict). The version is of the "
            "properties: the body, the icon, the cover and comments are not "
            "compared. Notion takes no condition on a write, so an edit made in "
            "Notion at the same moment, after the daemon's last look, goes to the "
            "trash with the page: restore_page brings it back. 'dry_run' checks "
            "everything and returns the request it would send."
        ),
        annotations=WRITES,
    )
    def trash_page(
        page_id: str, expected_version: str | None = None, dry_run: bool = False
    ) -> str:
        return answers.as_json(tools.trash_page(
            page_id=page_id, expected_version=expected_version, dry_run=dry_run,
        ))

    @tool(
        name="restore_page",
        description=(
            "Take one page out of Notion's trash through the sync daemon, as the "
            "profile allows (level delete). A page more than 30 days in the trash "
            "is deleted for good by Notion and cannot be restored: Notion's "
            "refusal comes back as notion_error. 'dry_run' checks everything and "
            "returns the request it would send."
        ),
        annotations=WRITES,
    )
    def restore_page(page_id: str, dry_run: bool = False) -> str:
        return answers.as_json(tools.restore_page(page_id=page_id, dry_run=dry_run))

    @tool(
        name="revert",
        description=(
            f"Undo one write of the journal ({LIST_WRITES}): what it changed is put back, what "
            "it made is taken away. Call it with dry_run first: what is taken away may hold "
            "the work of others.\n"
            "\n"
            "What goes with it, and no refusal says so (a revert counts as what it did):\n"
            "- create_page, restore_page: the page goes to the trash with its comments, icon "
            "and cover, and with the pages and databases inside it as they are now; of a "
            "linked view of a database only the view goes. 'inside' lists those, in a dry_run "
            "too: the first 100 in the order of the body, with 'inside_more' where there are "
            "more. What is inside them is not looked at.\n"
            "- create_database, restore_database: the database goes to the trash with every "
            "row, whoever made it, and nothing in it is compared. 'rows' counts them, in a "
            "dry_run too: with 'rows_more' there are more, null is not known.\n"
            "- create_view: the view is deleted for good.\n"
            "- attach_file: the file leaves the page, its block with the comments on it.\n"
            "- move_page: the page goes back to the parent it left as any move does: into a "
            "collection it may add properties to the schema and lose values. A dry_run lists "
            "both.\n"
            "- Any write: an edit made in Notion at the same moment, after the last look, is "
            "written over or goes to the trash too.\n"
            "A dry_run names neither the comments nor such an edit.\n"
            "\n"
            "What is not undone:\n"
            "- An option that create_page or update_page made stays in the schema, and so "
            "does a property that move_page added. A value Notion did not keep in the move "
            "stays lost.\n"
            "- An update_schema that added a property or an option is refused whole, its "
            "other changes too.\n"
            "- update_page_destructive, update_schema_destructive, apply_template, "
            "apply_template_destructive, add_comment and delete_view have no revert. Nor has "
            "the revert of a create_view, a delete_blocks or an attach_file, nor a write, a "
            "revert too, that found the page or the database in the trash, or out of it, as it "
            "was to leave it.\n"
            "\n"
            "Where someone changed since what the write left, the call is refused "
            "version_conflict, and the refusal says what changed, or how to go on.\n"
            "\n"
            "The answer: while 'left' names blocks, the write is undone in part, and after a "
            "replace_body the page may hold both bodies: call again with the same write_id "
            "until 'left' is empty. A body put back whole has new blocks, with new ids. Where "
            "'body_version' is null, with a 'warning' or without, the body may hold an edit "
            "made meanwhile: read_body before writing again. 'not_as_asked' names files that "
            "left a property along with the one taken out."
        ),
        annotations=WRITES,
    )
    def revert(write_id: WriteId, dry_run: RevertDryRun = False) -> str:
        return answers.as_json(tools.revert(write_id=write_id, dry_run=dry_run))

    _schema_changes = (
        "'changes' is a list, each {\"op\": ...}: add_property {name, type, config?} — "
        "config in the API's schema form, e.g. {\"format\": \"percent\"} for a number, "
        "that of a relation always with data_source_id; "
        "rename_property {property, name} — not a name another property holds, one this call "
        "frees too: free it in a call of its own first; set_config {property, config} — a formula's "
        "expression, a rollup's function, a number's format (not the options of a select: "
        "add_options; not what a relation points to: update_schema_destructive); add_options {property, options: "
        "[{name, color?, description?, group?}]} for select, multi_select and status "
        "(group: To-do, In progress or Complete); update_options {property, options: "
        "[{id or name, color?, description?, group?}]} changes options held — found by "
        "id or name, never renamed (api_unsupported); set_title {title}; set_icon {icon: "
        "emoji or null}. 'property' is a name or an id; a key that is the name of one "
        "property and the id of another is refused (invalid_value). add_property under "
        "a name Notion reads as an id — 'title', or the id of a property the schema "
        "holds — is refused (invalid_value): Notion would change that property. "
        "'expected_schema_hash' is the "
        "schema_hash describe gives for the collection: a schema changed since is "
        "version_conflict and nothing is written. What describe lists in api_limits "
        "is refused (api_unsupported). Up to 100 options; Notion's own "
        "limits (a schema of 50 KB) come back as notion_error. "
        "A relation not single_property is two-way: Notion adds its other side to the "
        "target's schema, so the profile needs admin on the target collection too, "
        "and on the collection a two-way relation leaves (retarget, one-way, removal) "
        "(forbidden otherwise). "
    )

    @tool(
        name="update_schema",
        description=(
            "Change the schema of one collection Trove syncs, through the sync daemon, "
            "as the profile allows (level admin): one PATCH of its data source. "
            + _schema_changes
            + "'dry_run' checks everything and returns the request it would send. The "
            "answer carries the new schema and its schema_hash, 'diff' ({property name "
            "before: [before, after]}) and 'collection_diff' ({title or icon: [before, "
            "after]} for those the call set, the title as plain text, {} for none); "
            "'schema_hash' null with a "
            "'warning' is a change that landed while the schema read after it is not "
            "the one it left (someone edited it, or Notion gives it otherwise or late), "
            "or whose answer was lost: read describe before the next change; revert "
            "does not undo it: version_conflict (invalid_value where it added a property "
            "or an option). revert puts back names, "
            "configurations, the title and the icon, and the colour, description and "
            "group of options; a change that added a property or an option is refused "
            "whole (invalid_value), its names, title and icon included: an added "
            "property goes by update_schema_destructive, an added option by hand in "
            "Notion, the rest by update_schema. A refusal starts with its code."
        ),
        annotations=WRITES,
    )
    def update_schema(
        collection: str, changes: list[dict[str, Any]], expected_schema_hash: str,
        dry_run: bool = False,
    ) -> str:
        return answers.as_json(tools.admin(
            "update_schema", collection=collection, changes=changes,
            expected_schema_hash=expected_schema_hash, dry_run=dry_run,
        ))

    @tool(
        name="update_schema_destructive",
        description=(
            "Delete a property of a collection, change its type or remove options, "
            "through the sync daemon, as the profile allows (level admin). Values can "
            "be lost: a deleted property takes its values out of every page, a changed "
            "type can leave them unreadable, and a removed option is cleared from the "
            "pages that hold it. A person confirms each call. There is no revert: a "
            "deleted property comes back only by hand in Notion; a removed option by "
            "add_options of the same name, which makes a new id and has given the pages "
            "their values back (Notion documents neither way: do not count on it). "
            "'changes' is a list of "
            "{\"op\": \"delete_property\", property}, {\"op\": \"change_type\", "
            "property, type, config?}, {\"op\": \"remove_options\", property, options: "
            "[name or id]} of a select, multi_select or status, and "
            "{\"op\": \"set_config\", property, config} "
            "of a relation pointed at another data source or made one-way (config names "
            "data_source_id in both cases); the title "
            "is neither deleted nor converted. A deleted or converted files property "
            "loses the files Notion hosts, which only a file upload writes back: they "
            "are read live from Notion before the request is sent, and again "
            "before it is sent again, and the answer gives them in lost_files "
            "({property: {page_count, pages: [{page_id, files}]}}: pages holds only "
            "the first ones, the write's row keeps all), a dry_run too; one put "
            "there after that read is lost and not named. "
            "'collection_diff' of the answer is always {}: no such change sets the "
            "title or the icon. "
            "'expected_schema_hash' is the schema_hash describe gives. An answer with "
            "'schema_hash' null and a 'warning': the change landed, but someone may have "
            "edited the schema meanwhile; read describe before the next change. 'dry_run' "
            "returns the request it would send."
        ),
        annotations=WRITES,
        meta=CONFIRM,
    )
    def update_schema_destructive(
        collection: str, changes: list[dict[str, Any]], expected_schema_hash: str,
        dry_run: bool = False,
    ) -> str:
        return answers.as_json(tools.admin(
            "update_schema_destructive", collection=collection, changes=changes,
            expected_schema_hash=expected_schema_hash, dry_run=dry_run,
        ))

    @tool(
        name="update_database",
        description=(
            "Change the database that holds a collection: its title, description, "
            "icon (one emoji), cover (an image URL), is_inline, is_locked (locked from "
            "editing in the Notion app). Notion does not remove the icon or the cover "
            "of a database: 'clear' naming icon or cover is refused api_unsupported; "
            "remove them in Notion. An empty title is refused. "
            "Level admin on every collection of that database: a database holding a "
            "data source Trove does not sync is refused. revert puts back what it changed, "
            "but not an icon or a cover put where none was: 'revertible' in the answer says "
            "so before. 'dry_run' returns the request it would send and 'revertible'."
        ),
        annotations=WRITES,
    )
    def update_database(
        collection: str, title: str | None = None, description: str | None = None,
        icon: str | None = None, cover: str | None = None, is_inline: bool | None = None,
        is_locked: bool | None = None, clear: list[str] | None = None,
        dry_run: bool = False,
    ) -> str:
        return answers.as_json(tools.admin(
            "update_database", collection=collection, title=title, description=description,
            icon=icon, cover=cover, is_inline=is_inline, is_locked=is_locked, clear=clear,
            dry_run=dry_run,
        ))

    @tool(
        name="create_database",
        description=(
            "Make a database under a page through the sync daemon (level admin over "
            "'*', or over a page:<id> at or above the parent; 'pages' is not enough). "
            "'parent' is {\"page_id\": \"<id>\"} of a page Trove holds. 'title' "
            "names the database, and its collection is named after it. 'properties' "
            "is the schema in the form of the Notion API, {name: {<type>: "
            "<configuration>}}, as update_schema's config, with one title property; "
            "a relation names data_source_id, and one not single_property needs admin on "
            "its target collection too. "
            "Trove syncs the new collection at once; the answer gives its name: to "
            "write its pages, name it in the profile. A lost answer is not looked "
            "for: outcome_unknown, look in Notion before making it again. revert "
            "moves the database to the trash with the rows made in it since, and says how "
            "many ('rows'), its dry_run too. 'dry_run' returns the request it "
            "would send."
        ),
        annotations=WRITES,
    )
    def create_database(
        parent: dict[str, Any], title: str, properties: dict[str, Any],
        dry_run: bool = False,
    ) -> str:
        return answers.as_json(tools.admin(
            "create_database", parent=parent, title=title, properties=properties,
            dry_run=dry_run,
        ))

    @tool(
        name="trash_database",
        description=(
            "Move the database that holds a collection to Notion's trash, with every "
            "collection in it, through the sync daemon (level admin on each of them). "
            "A database inline in the body of a page is part of that page: delete_blocks "
            "of its block (admin on the page) or trash_page of the page (delete on it) "
            "takes it along, with no level on its own collection asked. "
            "restore_database or revert brings it back while Notion keeps it. "
            "'dry_run' returns the request it would send."
        ),
        annotations=WRITES,
    )
    def trash_database(collection: str, dry_run: bool = False) -> str:
        return answers.as_json(tools.admin("trash_database", collection=collection, dry_run=dry_run))

    @tool(
        name="restore_database",
        description=(
            "Take the database that holds a collection out of Notion's trash (level "
            "admin on each collection in it). 'dry_run' returns the request it would send."
        ),
        annotations=WRITES,
    )
    def restore_database(collection: str, dry_run: bool = False) -> str:
        return answers.as_json(tools.admin("restore_database", collection=collection, dry_run=dry_run))

    @tool(
        name="move_page",
        description=(
            "Move one page into another collection or under another page through the "
            "sync daemon (level admin both where the page is and where it goes). "
            "'parent' is {\"collection\": \"<name>\"} or {\"page_id\": \"<id>\"}; a "
            "database or a block is not moved. Into a collection Notion keeps the "
            "values of properties matched by name and type, of a select only the "
            "options the property there has: it adds none to it, and a value whose "
            "option it lacks is lost, of a status replaced by its default option. "
            "'missing_properties' \"add\" (Notion's default, "
            "and what a call without it does) EXTENDS THE SCHEMA of the receiving "
            "collection with the rest that holds a value on the page (an empty one is "
            "not added), a new select with every option of the one it comes from; a "
            "property whose name is taken by another type is added under a new name "
            "Notion picks, and the one there is left empty; \"omit\" leaves them "
            "out. A formula, a unique id and a verification are not carried over, and "
            "a relation only when one one-way relation of the same name points to the "
            "same collection. Under a page a page keeps its title alone. revert moves "
            "the page back to the parent it left and writes no value itself: what "
            "Notion kept of a value the move dropped comes back with the page (a "
            "two-way relation, empty while the page is away, does), what it did not "
            "keep stays lost. A page moved from the top of the workspace or from under "
            "a block has no revert. 'dry_run' checks everything and returns the "
            "request it would send, and into a collection 'adds_to_schema', the "
            "properties the move would add to its schema (\"as_new_property\": under "
            "a new name), and 'values_lost', the values of the page it would lose "
            "(\"reason\": not_carried, relation_unpaired, option_missing with its "
            "\"options\", option_replaced of a status with its \"options\" and the "
            "option it \"becomes\", null where the schema names no default, omitted)."
        ),
        annotations=WRITES,
    )
    def move_page(
        page_id: str, parent: dict[str, str], missing_properties: str | None = None,
        dry_run: bool = False,
    ) -> str:
        arguments: dict[str, Any] = {"page_id": page_id, "parent": parent, "dry_run": dry_run}
        if missing_properties is not None:
            arguments["missing_properties"] = missing_properties
        return answers.as_json(tools.admin("move_page", **arguments))

    @tool(
        name="list_views",
        description=(
            "Every view of a collection as Notion holds it now — linked views in other "
            "pages too: id, name, type, filter, sorts, quick_filters, configuration "
            "(level admin). Views are not in Trove's database: this reads Notion. "
            "'property_ids' gives the id of each property of the collection, by which a "
            "configuration names it. A view Notion refuses to give is in 'unread': its id "
            "and why. Where 'next' is in the answer there are more views: call again with "
            "it as 'after'."
        ),
        annotations=LIVE_READ,
    )
    def list_views(collection: str, after: str | None = None) -> str:
        return answers.as_json(tools.admin("list_views", collection=collection, after=after))

    @tool(
        name="create_view",
        description=(
            "Make a view of a collection in the database that holds it (level admin). "
            "'type': table, board, list, calendar, timeline, gallery, form, chart or "
            "map. 'filter' in the form of a query filter of the Notion API, 'sorts' a "
            "list of {property, direction}, 'configuration' the view type's layout, which "
            "names a property by its id (see 'property_ids' of list_views), "
            "'position' {type: start|end|after_view, view_id?}. A lost answer is not "
            "sent again: see list_views. revert deletes the view, if the collection it "
            "shows, its name, type, filter, sorts, quick_filters and configuration are as "
            "it was made (else version_conflict: delete_view deletes it all the same). "
            "'dry_run' returns "
            "the request it would send."
        ),
        annotations=WRITES,
    )
    def create_view(
        collection: str, name: str, type: str, filter: dict[str, Any] | None = None,
        sorts: list[dict[str, Any]] | None = None,
        quick_filters: dict[str, Any] | None = None,
        configuration: dict[str, Any] | None = None, position: dict[str, Any] | None = None,
        dry_run: bool = False,
    ) -> str:
        return answers.as_json(tools.admin(
            "create_view", collection=collection, name=name, type=type, filter=filter,
            sorts=sorts, quick_filters=quick_filters, configuration=configuration,
            position=position, dry_run=dry_run,
        ))

    @tool(
        name="update_view",
        description=(
            "Change a view's name, filter, sorts, quick_filters or configuration "
            "(level admin on the collection it shows). Only the fields given are "
            "written; 'clear' lists the fields to empty (filter, sorts, quick_filters, "
            "configuration). A configuration names a property by its id (see "
            "'property_ids' of list_views). revert puts back what it changed, if the view has not "
            "changed since. 'dry_run' returns the request it would send."
        ),
        annotations=WRITES,
    )
    def update_view(
        view_id: str, name: str | None = None, filter: dict[str, Any] | None = None,
        sorts: list[dict[str, Any]] | None = None,
        quick_filters: dict[str, Any] | None = None,
        configuration: dict[str, Any] | None = None, clear: list[str] | None = None,
        dry_run: bool = False,
    ) -> str:
        return answers.as_json(tools.admin(
            "update_view", view_id=view_id, name=name, filter=filter, sorts=sorts,
            quick_filters=quick_filters, configuration=configuration, clear=clear,
            dry_run=dry_run,
        ))

    @tool(
        name="delete_view",
        description=(
            "Delete a view (level admin on the collection it shows). A person "
            "confirms each call. There is no revert: the journal keeps the view as it "
            f"was ('before' in {LIST_WRITES}), from "
            "which create_view can make it again. Notion refuses to delete a "
            "database's last view. 'dry_run' returns the request it would send."
        ),
        annotations=WRITES,
        meta=CONFIRM,
    )
    def delete_view(view_id: str, dry_run: bool = False) -> str:
        return answers.as_json(tools.admin("delete_view", view_id=view_id, dry_run=dry_run))
