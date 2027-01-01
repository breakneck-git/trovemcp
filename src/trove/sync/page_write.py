"""A write of a page's properties, icon or trash flag, sent and read after it: the
PATCH, the look before it goes again and after an answer that was lost, then the page
as Notion has it taken into the database, its version, and the row done.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from typing import Any, NamedTuple
from urllib.parse import SplitResult, parse_qsl, unquote

from trove import body as body_blocks
from trove import db, sources
from trove.api_limits import check_size
from trove.flatten import (
    capped,
    hosted,
    link_path,
    signed_link,
    strip_file,
    strip_volatile,
)
from trove.notion import (
    NotionClient,
    NotionHTTPError,
    NotionUnavailable,
    RateLimited,
    Stopped,
    advised,
    out_of_time,
    refused_for_the_page,
)
from trove.profiles import Profile
from trove.settings import Settings, Source, bare
from trove.sync import body_read, body_write, page_values, passes, relations, write
from trove.sync.pages import by_id, flagged_gone, names_by_id, props_as_read
from trove.sync.write_journal import (
    VERSION_UNKNOWN,
    Failed,
    Journal,
    NotLanded,
    Unknown,
    as_failures,
    before_repeat,
    failure,
    in_trash,
    look_failed,
    once_sent,
    send_write,
    sweep_after,
    whether_landed,
)
from trove.sync.write_place import NoTimeToAsk, Places, parent_of
from trove.version import CAPPED, canonical_json, normalize_whole, stored_version
from trove.write_base import Refused
from trove.write_values import Planned, hosted_names, landed, with_kept

log = logging.getLogger("trove.sync.write")


# The start of each key of a signature.
_SIGNATURE = "xamz"
# The ends of those whose values open the file; those of the others are words and dates.
_SECRET = ("signature", "credential", "token")
# A shorter part of a path is no id, and may be a word: so is a shorter part of an id.
_ID_CHARS_MIN = 8
_ID_PART = re.compile(rf"[0-9a-z]{{{_ID_CHARS_MIN},}}")


def _plain(text: str) -> str:
    """The text as an id in it is compared (`bare`), decoded: a link may spell it so."""
    return bare(unquote(text))


def _told_by(link: SplitResult) -> Iterator[str]:
    """What a signed link is told by, beside its host: the parts of its path but the name of
    the file, and what signs it; of a credential the id of its key, before a date and words."""
    yield from link.path.split("/")[:-1]
    for key, value in parse_qsl(link.query):
        if (key := _plain(key)).endswith(_SECRET):
            yield value.partition("/")[0] if key.endswith("credential") else value


def _linkless(words: str, files: Iterable[Mapping[str, Any]]) -> str:
    """Notion's `words` on a list it refused, without a link of the `files` or a part of one:
    it may say again what it was sent, cut or spelled its own way, or what signs it without its
    key. Every other word stays, as do the name of the file, which is the last part of a path,
    and the line ends."""
    links = [link for one in files if (link := signed_link(one)) is not None]
    hosts = {_plain(link.netloc) for link in links if link.netloc}
    parts = {part for link in links for part in map(_plain, _told_by(link))
             if len(part) >= _ID_CHARS_MIN}

    def tells(word: str) -> bool:
        plain = _plain(word)
        return (_SIGNATURE in plain or any(whole in plain for whole in (*hosts, *parts))
                or any(cut in one for cut in _ID_PART.findall(plain) for one in parts))

    return re.sub(r"\S+", lambda word: "<link>" if tells(word[0]) else word[0], words)


def patch_page(client: NotionClient, page_id: str, body: dict) -> dict:
    """The page as a PATCH of its properties answers it. What Notion says of one it refuses is
    given on without the links of the files it was sent (`_linkless`), where one it hosts is
    among them: that goes back with its signed link."""
    try:
        return client.patch_page(page_id, body)
    except NotionHTTPError as exc:
        files = [one for value in (body.get("properties") or {}).values()
                 for one in value.get("files") or ()]
        if not any(map(link_path, files)):
            raise
        raise NotionHTTPError(exc.status, exc.code, _linkless(exc.message or "", files),
                              exc.advice) from None


def _links_back(page: dict | None, back: str, page_id: str) -> bool | None:
    """Whether `page`, as Notion gives it, is in the trash and its relation `back` holds `page_id`
    yet; None where the list comes cut without it, or there is no such relation. None given:
    Notion finds no such page."""
    if page is None or not flagged_gone(page):
        return False
    props = by_id(page["properties"])
    if page_id in relations.relation_ids(props, back):
        return True
    return None if back not in props or capped(props[back]) else False


class PagesAsked(NamedTuple):
    """What a call has of the pages beside the one it writes, each asked for once. `given`: by
    id, as Notion gave them, None for one it finds no more. `refused`: by id, how it refused
    them, which does not say that they are gone. `left_out`: by property id, those `warning`
    says already that the list goes without."""

    given: dict[str, dict | None]
    refused: dict[str, Failed]
    left_out: dict[str, list[str]]

    @classmethod
    def none(cls) -> PagesAsked:
        return cls({}, {}, {})


class PageWrites:
    """The PATCH of a page and what every write of one does after it. One for the
    daemon: the writes that make, move and revert pages go through the same."""

    def __init__(self, conn: sqlite3.Connection, client: NotionClient, settings: Settings,
                 places: Places) -> None:
        self._conn = conn
        self._client = client
        self._settings = settings
        self._places = places

    def carry_out(
        self,
        journal: Journal,
        page_id: str,
        source: Source,
        stored: sqlite3.Row,
        page: dict,
        expected: str,
        planner: Callable[[dict, dict, Any], list[Planned]],
        *,
        profile: Profile,
        level: str,
        icon: Any,
        dry_run: bool,
        arrived: float,
        refuse_lost: Callable[[list[str]], None] | None,
        back_of: int | None = None,
        icon_left: Any = page_values.KEEP,
        links_beside: str = "",
        way: str = "",
        left: page_values.Left | None = None,
        pages: PagesAsked | None = None,
    ) -> dict:
        """GET, the version, the planned values, PATCH and the write-through of a
        change of properties; `planner(schema, live, icon_now)` makes the values
        from the page's properties and icon as read now; where it asks Notion for anything, the
        page is looked at once more after it, in a dry run too. `icon` is
        the page's icon object to write (None clears it), or `page_values.KEEP`. `page`: the
        page as `Places.allow_held` read it. `refuse_lost`: called at each look with what
        the icon written would lose (`page_values.icon_lost`), it refuses if that is anything;
        None, of a write that has no revert or of a revert, lets it be lost. `back_of`: the
        write this one reverts, whose row says what the page held (`kept_before`). `arrived`:
        when the call came. The body of the page above
        holds the title of this one in its version: it is read anew after a write that gives
        another (`Journal.under`). `icon_left`: the icon that write left, where it wrote one:
        another there, at any look, is `version_conflict`, for no version covers the icon, which
        names `links_beside` with the values before (`page_values.icon_as_left`). `way`: the one
        by hand back to them (`page_values.by_hand`), where they are too large for one request.
        `left`: the properties that write left, where `expected` is the version it left: the
        page is held to the version the first look finds it at, where only properties that came
        or left since tell the two apart. `pages`: what `planner` asked Notion for, filled by
        it. The links to pages in the trash that the write takes out are looked for before it
        (`_links_lost`), and `warning` names them, in a dry run too."""
        pages = pages or PagesAsked.none()
        schema = json.loads(stored["schema_json"] or "{}")
        stored_props = json.loads(stored["props_json"])
        live = by_id(page["properties"])
        read = self.read_whole(page)
        names = names_by_id(schema)

        def conflict(now: page_values.Read) -> str:
            """The words of a version_conflict, for the page as read `now`."""
            stopping = left.stopping(now, schema) if left is not None else set()
            return page_values.conflict(
                page_values.named(stopping, names, page)
                or page_values.changed(now, stored_props, page_values.held_cut(stored), names),
                unread=page_values.held_unread(stored, names))

        beside = page_values.Beside(stored_props, page_values.held_cut(stored),
                                    stored_version(stored_props, stored["incomplete_json"]))
        if left is not None:
            expected = left.held_to(read, expected, schema)
        page_values.at_version(page, read, expected, lambda: conflict(read), Refused, beside)
        version = expected

        def look_anew() -> None:
            """The page after other reads: an edit made during them is held to `expected` too."""
            nonlocal page, read, live
            page = self._places.at_place(profile, level, page_id, source)
            read = self.read_whole(page)
            page_values.at_version(page, read, expected, lambda: conflict(read), Refused, beside)
            live = by_id(page["properties"])

        def files_as_held(held: Mapping[str, Any]) -> None:
            """The lists of files to write, made anew in place of the page as it holds them now:
            a person may have put another file under the name of one Notion hosts, which no
            version tells, and its link lives an hour."""
            for p in planned:
                if p.kind == "files":
                    p.api[:] = with_kept(p, held.get(p.pid))[0].api

        asked = self._client.asked()
        try:
            planned = planner(schema, live, page.get("icon"))
        except Refused as exc:
            schema = self.schema_anew(source, exc)
            names = names_by_id(schema)
            look_anew()
            asked = self._client.asked()
            planned = planner(schema, live, page.get("icon"))
        links = page_values.LostLinks({}, {}, {}, {}) if flagged_gone(page) else self._links_lost(
            page_id, planned, schema, read, pages, arrived)
        if self._client.asked() != asked:
            # Notion was asked about pages in the trash, which takes a while.
            look_anew()
            files_as_held(live)
        if flagged_gone(page):
            raise in_trash(page_id)
        if refuse_lost is not None:
            refuse_lost(page_values.icon_lost(icon, page.get("icon")))
        page_values.icon_as_left(page, icon_left, back_of, links_beside)
        whole = page_values.check_cut(page, planned, read)
        body = page_values.request_of(planned, icon)
        if not body:
            raise Refused("invalid_value", "nothing to write")
        try:
            check_size("what is to be written to the page", body)
        except Refused as exc:
            if back_of is None:
                raise
            raise Refused(exc.code, f"{exc.message}; {way}") from None
        # A list of 25 or more goes in whole, as read before the write: a revert
        # puts back every member, not the 25 the page shows.
        before = strip_volatile({p.pid: whole.get(p.pid, live.get(p.pid)) for p in planned})
        diff = {p.name: [page_values.flat(before[p.pid]), p.flat] for p in planned}

        def goes_back(hidden: Mapping[str, list[str]]) -> bool:
            """Whether the revert of this write may put back what its row keeps
            (`page_values.goes_back`), `hidden` being the pages in the trash its relations hold."""
            return page_values.goes_back(
                before, icon_before if "icon" in body else page_values.KEEP, schema, live,
                links.lost, hidden)

        icon_before = page.get("icon")  # with its link, which the row does not keep
        # Before the PATCH, by all but `hidden`, which alone is added after it. An
        # update_page_destructive, with neither of the two, has no revert.
        brings_back = bool(links.lost) and (
            refuse_lost is not None or back_of is not None) and goes_back({})

        # What the page held goes into the row before anything is sent: a write
        # that lands and a process that dies after it can still be undone.
        journal.update(
            before_json=canonical_json(page_values.record(
                before, strip_file(page.get("icon")) if "icon" in body else page_values.KEEP)),
            version_before=version,
        )
        if dry_run:
            told = dict(body)
            if planned:
                told["properties"] = {p.pid: {p.kind: [strip_file(one) for one in p.api]
                                              if p.kind == "files" else p.api} for p in planned}
            notion_request = {"method": "PATCH", "path": f"/v1/pages/{page_id}", "body": told}
            return body_write.warned(
                journal.dry_run(version=version, notion_request=notion_request, diff=diff,
                                **page_values.made_key(page_values.to_make(planned))),
                page_values.lost_said(planned, links, brings_back))

        above = self._places.above(journal, arrived)

        def name_above(seen: dict) -> None:
            """The page as a look before the PATCH finds it: where it stands, for the body
            there, if the write gives it another title than it has."""
            now_held = by_id(seen["properties"])
            if any(p.kind == "title" and page_values.flat(now_held.get(p.pid)) != p.flat
                   for p in planned):
                above.at(parent_of(seen))

        name_above(page)
        sent_again = False

        def all_in_trash(pages: Iterable[str]) -> bool:
            """Whether all of `pages`, which the relation lacks after a lost answer, are in the
            trash. Unknown where Notion does not say of one: the write may have landed."""
            for one in pages:
                try:
                    trashed = self._places.trashed(one, arrived=arrived, rest=0.0)
                    why = "Notion finds no such page"
                except Failed as exc:
                    trashed, why = None, exc.message
                if trashed is None:
                    raise Unknown("the answer to the write was lost; the relation does not show "
                                  f"{one}, as it does not a page in the trash, and whether that "
                                  f"one is there is not known ({why}), so the page does not tell "
                                  "whether the write landed")
                if not trashed:
                    return False
            return True

        def holds(seen: dict) -> tuple[bool, bool]:
            """Whether the page holds all that was sent, and whether it holds all that
            was there before. A list of 25 or more is judged whole, never by its cut in
            the page, and read only where the rest does not tell that it is neither. A
            relation that lacks pages in the trash alone holds what was sent. One that is as
            before too looks the same with the link to them and without: the list goes once
            more, which is safe, and after that the outcome is unknown. So it is at once where
            Notion hosts the icon and it may not be the one before (`look_untold`)."""
            if "icon" in body and page_values.look_untold(seen.get("icon"), icon_before):
                raise Unknown("the answer to the write was lost; the page does not hold what was "
                              "sent, and " + page_values.hosted_text(["icon"]))
            properties = props_as_read(seen)
            hidden: list[str] = []

            def there(p: Planned, prop: dict | None) -> bool:
                if landed(p, prop):
                    return True
                lacks = page_values.lacking(p, prop)
                hidden.extend(lacks)
                return bool(lacks)

            cut = page_values.cut(properties, planned)
            short = [p for p in planned if p.pid not in cut]
            sent = page_values.icon_landed(seen, body) and all(
                there(p, properties.get(p.pid)) for p in short)
            as_before = ("icon" not in body or page_values.icon_as(seen, icon_before)) \
                and all(page_values.unchanged(before[p.pid], properties.get(p.pid)) for p in short)
            if cut and (sent or as_before):
                whole, unread, over = self.lists(seen, planned)
                if unread:
                    raise Failed("notion_error", page_values.unread_text(unread))
                # One longer than Trove reads is neither: no such list is written,
                # nor written over.
                lists = [p for p in planned if p.pid in cut]
                sent = sent and not over and all(there(p, whole[p.pid]) for p in lists)
                as_before = as_before and not over and all(
                    page_values.unchanged(before[p.pid], whole[p.pid]) for p in lists)
            if sent and hidden:
                sent = (sent_again or not as_before) and all_in_trash(dict.fromkeys(hidden))
                if sent and as_before:
                    raise Unknown("the answer to the write was lost; the page shows what "
                                  "it showed before, and what was added is in the trash "
                                  f"({', '.join(hidden)}), which Notion does not show in a "
                                  "relation, so that does not tell whether it landed")
            return sent, as_before

        def still(seen: dict | None, lost: bool) -> None:
            """Before the PATCH goes again: the version and the place of the page,
            the lists of 25 or more the version does not cover, and the icon where
            one Notion hosts is not to be lost. `seen`: the page as just read, if it
            was. The version does not cover the icon either: the one the page holds
            now is what is before the write, unless it is the one sent, which a
            request whose answer was `lost` may have left. After such a request
            another icon stops the write: it may have been put over the one sent.
            A list of files is made anew of the page as it is now (`files_as_held`), for the
            client encodes the body anew each time."""
            nonlocal icon_before, sent_again
            sent_again = sent_again or lost
            seen, read = self._still_at(profile, level, page_id, source, expected, seen,
                                        conflict, beside)
            if refuse_lost is not None:
                refuse_lost(page_values.icon_lost(icon, seen.get("icon")))
            if not lost:
                page_values.icon_as_left(seen, icon_left, back_of, links_beside)
            page_values.check_cut(seen, planned, read)
            now_held = by_id(seen["properties"])
            files_as_held(now_held)
            if not page_values.icon_landed(seen, body):
                now = seen.get("icon")
                if lost and (page_values.look_untold(now, icon_before)
                             or not page_values.icon_as(seen, icon_before)):
                    raise Failed("version_conflict", page_values.conflict(["icon"]))
                icon_before = now
                journal.update(before_json=canonical_json(
                    page_values.record(before, strip_file(now))))
            name_above(seen)

        # A list that takes the place of files Notion hosts goes once: lost and landed late, it
        # takes out one put there since, which no write brings back.
        journal.sends_list = any(p.kind == "files" and hosted_names(live.get(p.pid))
                                 for p in planned)
        patched, _at = self._send(page_id, body, holds, expected, still=still, conflict=conflict,
                                  once=journal.sends_list)
        with journal.failed_once_sent():
            return self._after_patch(
                journal, page_id, source, schema, stored, names, planned, before, diff, patched,
                "icon" in body, arrived, pages.given, links,
                goes_back if brings_back else None,
            )

    def _links_lost(
        self, page_id: str, planned: list[Planned], schema: dict, read: page_values.Read,
        asked: PagesAsked, arrived: float,
    ) -> page_values.LostLinks:
        """The links to pages in the trash that the lists of `planned` take out. `read`, the page
        before the write, does not show them: the other side of each two-way relation, as the
        sync keeps it, tells which pages may be linked so. That may be behind, so each page is
        asked for, `LINKS_ASKED_MAX` in all, but those `asked` has, and none more once Notion does
        not answer. Nothing is asked where no page may be linked. One `asked` says is left out of
        a list, and not known to be linked there, is not named again."""
        whole, incomplete = read
        relation_of = by_id(schema.get("properties") or {})
        linked: list[tuple[str, str, list[str]]] = []
        for p in planned:
            # A list not read whole stops the write (`page_values.check_cut`).
            if p.kind != "relation" or p.pid in incomplete:
                continue
            config = (relation_of.get(p.pid) or {}).get("relation") or {}
            back = (config.get("dual_property") or {}).get("synced_property_id")
            if not isinstance(back, str):  # one-way
                continue
            target = sources.of_data_source(self._conn, self._settings,
                                            str(config.get("data_source_id")))
            if target is None:
                continue
            seen = {bare(one) for one in (*p.flat, *relations.relation_ids(whole, p.pid))}
            pages = [one for one in relations.linking(self._conn, target, back, page_id)
                     if bare(one) not in seen]
            linked.append((p.pid, back, pages))

        every = list(dict.fromkeys(one for _pid, _back, pages in linked for one in pages))
        given, refused = dict(asked.given), set(asked.refused)
        to_ask = [one for one in every if one not in given and one not in refused]
        for one in to_ask[:page_values.LINKS_ASKED_MAX]:
            try:
                given[one] = self._places.read_once(one, arrived=arrived)
            except NoTimeToAsk:
                break
            except Failed as exc:
                refused.add(one)
                if exc.status is None:
                    break
        rest = set(to_ask[page_values.LINKS_ASKED_MAX:])

        links = page_values.LostLinks({}, {}, {}, {})
        for pid, back, pages in linked:
            for one in pages:
                if one in given:
                    holds = _links_back(given[one], back, page_id)
                    if holds is False:
                        continue
                    into = links.untold if holds is None else links.lost
                elif one in refused:
                    into = links.untold
                else:
                    into = links.rest if one in rest else links.unasked
                if into is links.untold and one in asked.left_out.get(pid, ()):
                    continue
                into.setdefault(pid, []).append(one)
        return links

    def _after_patch(
        self,
        journal: Journal,
        page_id: str,
        source: Source,
        schema: dict,
        stored: sqlite3.Row,
        names: Mapping[str, str],
        planned: list[Planned],
        before: dict,
        diff: dict,
        patched: dict,
        icon_written: bool,
        arrived: float,
        pages_told: Mapping[str, dict | None],
        links: page_values.LostLinks,
        goes_back: Callable[[Mapping[str, list[str]]], bool] | None,
    ) -> dict:
        """Take the page in, close the row, answer. What is read after the PATCH may hold an
        edit made since: a value not as asked is named (`not_as_asked`), and `diff` tells the
        one asked. `arrived`: when the call came. A page Notion said is in the trash
        (`pages_told`) is not asked for again, for a long call has no time left for it: one
        restored since is shown by the relation, and one restored and taken out of it in these
        seconds is taken for one in the trash yet. `links`: those the write took out.
        `goes_back`: whether the revert may put back what the write took out, by the pages in the
        trash its relations hold; None where no link went, or it is sure to be refused by what
        was there before. `warning` promises the links back only where neither that refuses it
        nor what the page is read to hold now: a value not as asked, an icon Notion hosts."""
        result, read, fresh = self.taken_in(
            journal, page_id, source, schema, stored, planned, patched)

        def gone(one: str) -> bool:
            return flagged_gone(pages_told.get(one) or {}) or self._places.gone(
                one, arrived=arrived, rest=0.0)

        otherwise, hidden = page_values.otherwise(planned, read, gone)
        after_live = props_as_read(result)
        diff = {p.name: [diff[p.name][0], p.flat if p.name in otherwise
                         else page_values.flat(after_live.get(p.pid))] for p in planned}
        shown, version_after = page_values.shown(page_id, result, names,
                                                 page_values.version_of(read))
        icon_after = result.get("icon") if icon_written else page_values.KEEP
        brings_back = (goes_back is not None and not otherwise and not hosted(icon_after)
                       and goes_back(hidden))
        answer = body_write.warned({
            "ok": True,
            "write_id": journal.id,
            "page": shown,
            "version": version_after,
            "diff": diff,
            "db_fresh": fresh,
            **page_values.made_key(page_values.to_make(planned)),
            **({"not_as_asked": otherwise} if otherwise else {}),
            **page_values.hidden_said(planned, hidden),
        }, page_values.lost_said(planned, links, brings_back))
        # Last: a row is done only once its answer is made.
        journal.end(
            "done",
            after_json=canonical_json({**page_values.record(
                {p.pid: after_live.get(p.pid) for p in planned},
                strip_file(icon_after) if icon_written else page_values.KEEP,
                page_values.to_make(planned),
            ), "fields": page_values.fields_of(read),
                **({"not_as_asked": otherwise} if otherwise else {}),
                **({"in_trash": hidden} if hidden else {}),
                **({"lost_links": links.lost} if links.lost else {})}),
            version_after=version_after,
        )
        return answer

    def taken_in(self, journal: Journal, page_id: str, source: Source, schema: dict,
                 stored: sqlite3.Row, planned: list[Planned], patched: dict
                 ) -> tuple[dict, page_values.Read, bool]:
        """The page a PATCH was just answered for, read back and written through: as
        Notion has it now, or as it was `patched` where it could not be read; what its
        version is of (`as_written`); whether the database holds it so."""
        fresh, fetched_at = self.read_after(journal, page_id)
        result = fresh if fresh is not None else patched
        schema = self.learn(source, schema, planned, result)
        written = None if fresh is None else self.write_through(
            journal, source, schema, fresh, fetched_at, stored)
        return result, self.as_written(journal, result, written), written is not None

    def lists(
        self, page: dict, planned: list[Planned]
    ) -> tuple[dict[str, Any], list[str], set[str]]:
        """The relation and people lists of `planned` that come cut in the page, read
        whole, by property id; the names of those that could not be read; the ids of
        those longer than Trove reads."""
        cut = page_values.cut(by_id(page["properties"]), planned)
        whole, incomplete = self.read_whole(page)
        over = page_values.over_limit(incomplete)
        unread = page_values.not_read(((p.pid, p.name) for p in planned if p.pid in cut),
                                      incomplete)
        return {pid: whole[pid] for pid in cut}, unread, over & cut

    def read_whole(self, page: dict, refused_to: set[str] | None = None) -> page_values.Read:
        """The page's properties by id, each relation and people list of 25 or more
        read whole (`relations.complete`), and those that could not be, by id, with the words
        of the deadline that stopped one (`page_values.OUT_OF_TIME`). `refused_to`: filled with
        the ids of those Notion refused to give of this page (`refused_for_the_page`), as it
        may at another try too. Before a write, what it takes is what the read after the write
        will (`Deadline.reading`)."""
        deadline = self._client.deadline()
        failed: dict[str, relations.Failure] = {}
        try:
            with nullcontext() if deadline is None else deadline.reading(self._client):
                whole, incomplete = relations.complete(
                    self._client, page, self._settings.sync.relation_page_limit, failed
                )
        except Stopped as exc:
            raise failure(exc) from None
        told: dict[str, dict[str, Any]] = {pid: {**why} for pid, why in (incomplete or {}).items()}
        for pid, failed_on in failed.items():
            if refused_to is not None and refused_for_the_page(failed_on):
                refused_to.add(pid)
            if out_of_time(failed_on):
                told[pid][page_values.OUT_OF_TIME] = failure(failed_on).message
        return whole, told

    def version(self, page: dict) -> str:
        """The version of the page as read now, its lists whole: the one `query`
        shows and a write checks (`stored_version`)."""
        return page_values.version_of(self.read_whole(page))

    def as_written(self, journal: Journal, page: dict,
                   written: page_values.Read | None) -> page_values.Read:
        """A page just written through, its lists whole: what `passes.write_through`
        wrote, `written`, a list cut by a reading that failed too. Its version
        (`page_values.version_of`) is the one `query` shows for the row
        (`stored_version`), and a later reading could take in an edit the answer does
        not show. Read anew (`read_whole`) only when the page was not written."""
        if written is not None:
            return written
        with body_write.in_time(self._client, journal):
            return self.read_whole(page)

    # -- trash_page / restore_page -----------------------------------------

    def flip(
        self,
        journal: Journal,
        page_id: str,
        source: Source,
        stored: sqlite3.Row,
        page: dict,
        *,
        profile: Profile,
        level: str,
        trash: bool,
        expected: str | None,
        dry_run: bool,
        arrived: float,
        body_since: tuple[int, Any] | None = None,
        then: str = page_values.READ_AGAIN,
        reverts: tuple[int, dict] | None = None,
        left: page_values.Left | None = None,
    ) -> dict:
        """PATCH `in_trash` and take the page from the PATCH's answer. `page`: the
        page as `Places.allow_held` read it, of `profile` at `level`. `arrived`: when the
        call came. `body_since`: a write and the version of the body it left, which the body
        must still be at (`unknown` or none: whether it is cannot be told), asked for only
        where that page is out of the trash: Notion lists the body of one in it 404, and
        nothing goes there with it. `then`: the way out a version_conflict names. `reverts`:
        the write a revert undoes and the properties its row holds as the page after it, by
        id; a field changed since that the row does not hold is told by the write, not named,
        unless `left` tells it: the properties that write left, by which the page is held to a
        version as in `carry_out`, and the icon and the cover, which no version tells, at each
        look (`Left.looks`).

        The PATCH carries no condition (Notion takes none), so an edit made past
        the daemon after the last look goes with the page. The look is taken again
        before each time the PATCH is sent again, at its place alone with no version
        asked: the pause after a 429 is as long as Notion asks. A page brought back
        keeps the version of its body, its icon and its cover in the row, for a revert that
        trashes it to check: the body `unknown` once an answer was lost, or where the page was
        edited between the answer and the read of its body, and that revert is refused. So is
        one that would trash a page with a list not read whole after the write or now
        (`page_values.Left.untold`)."""
        schema = json.loads(stored["schema_json"] or "{}")
        names = names_by_id(schema)
        refused_to: set[str] = set()
        read = self.read_whole(page, refused_to)
        checked, version = read, page_values.version_of(read)
        look_into = None if flagged_gone(page) else body_since
        if look_into is not None and look_into[1] in (None, VERSION_UNKNOWN):
            raise Refused("version_conflict", "cannot tell whether the body changed since "
                          f"write {look_into[0]}; {then}")
        if left is not None and expected is not None:
            if trash and page_values.status_unknown(left.came(read), schema) \
                    and self._schema_known(source):
                schema = write.stored_schema(self._conn, source)
                names = names_by_id(schema)
            expected = left.held_to(read, expected, schema)
        # Once is enough: a list read whole now and not later is at another version then.
        untold = left.untold(read) if left is not None and trash else set()
        moved = left is not None and bool(untold) and bool(left.stopping(read, schema) - untold)
        if untold and not moved:
            told = page_values.named(untold, names, page)
            if version != expected and untold <= page_values.unread_in(read[1]) - refused_to:
                raise Failed("notion_error", page_values.unread_text(  # another try may tell
                    told, (read[1][pid] for pid in untold)))
            raise Refused("version_conflict", page_values.untold_text(told, then))
        moved = moved or expected is not None and page_values.moved(page, read, expected)

        def looks_stop(seen: dict) -> bool:
            return left is not None and any(left.looks(seen))

        # Before the body is read: the page is read again after it, below after its body, else
        # by the look those reads make due (`write_place.Above`).
        above = self._places.above(journal, arrived)
        if not (dry_run or moved or looks_stop(page)):
            above.at(parent_of(page))

        # What goes to the trash with the page, for the answer. The version of a body holds
        # each page and database in it: every reading at the same version says the same.
        inside: dict[str, Any] = {} if body_since is None else body_read.told_inside([])

        def body_edited(since: tuple[int, Any]) -> bool:
            # Not `version_after`, which answers `unknown` for any failure: a body
            # that cannot be read fails as that, not as an edit.
            tree = body_read.whole(self._conn, self._client, page_id)
            now = body_blocks.render(tree).version
            if now == since[1]:
                inside.update(body_read.told_inside(tree))
                return False
            body_write.copy_behind(self._conn, page_id, now)
            return True

        # All that is read from here to the PATCH is of one look, the page after its body.
        since = None if look_into is None else self._client.pauses()
        edited = look_into is not None and body_edited(look_into)
        if look_into is not None and not (moved or edited or looks_stop(page)):
            # The page was read before its body: a move, or a field changed, while
            # the body was read is seen only by reading the page again. The page alone: an
            # edit of the body while those above it were read would not be seen.
            page = self._places.read_again(profile, level, page_id, source, page)
            read = self.read_whole(page)
            checked, version = read, page_values.version_of(read)
            moved = expected is not None and page_values.moved(page, read, expected)

        def conflict(read: page_values.Read, moved: bool, edited: bool) -> str:
            changed = page_values.changed(read, json.loads(stored["props_json"]),
                                          page_values.held_cut(stored), names) if moved else []
            stopping = left.stopping(read, schema) if moved and left is not None else set()
            if left is not None and stopping:
                changed = page_values.named(stopping - left.untold(read) or stopping, names, page)
            elif moved and reverts is not None:
                since, held = reverts
                live = read[0]
                changed = sorted(set(changed).union(
                    page_values.changed(({pid: live.get(pid) for pid in held}, read[1]), held, None,
                                        names)))
                # Moved, yet no field it holds was seen to differ: one it does not
                # hold did, or one `page_values.changed` left out as not whole.
                if not changed:
                    cut = sorted(names.get(pid, pid) for pid in held if CAPPED in (
                        normalize_whole(pid, live.get(pid) or {}, read[1]),
                        normalize_whole(pid, held[pid] or {}, None)))
                    other = f"a field the row of write {since} does not hold"
                    changed = [f"{', '.join(cut)} (cut in the page, so not compared) or {other}"
                               if cut else other]
            looks, untold = ([], []) if left is None else left.looks(page)
            if untold and not (moved or edited or looks):
                return page_values.look_untold_text(untold, then)
            return page_values.conflict(changed + looks + ["body"] * edited, then,
                                        page_values.held_unread(stored, names) if moved else ())

        if moved or edited or looks_stop(page):
            raise Refused("version_conflict", conflict(read, moved, edited))
        was = flagged_gone(page)
        body = {"in_trash": trash}

        def keep_before() -> None:
            journal.update(before_json=canonical_json({"in_trash": was}), version_before=version)

        keep_before()
        diff = {"in_trash": [was, trash]}
        if dry_run:
            notion_request = {"method": "PATCH", "path": f"/v1/pages/{page_id}", "body": body}
            return journal.dry_run(version=version, notion_request=notion_request, diff=diff,
                                   **inside)
        above.at(parent_of(page))

        answer_lost = False

        def holds(seen: dict) -> tuple[bool, bool]:
            # Asked only once an answer was lost. Of two values, one not sent is the one before.
            nonlocal answer_lost
            answer_lost = True
            return flagged_gone(seen) is trash, flagged_gone(seen) is not trash

        def still(seen: dict | None, lost: bool) -> None:
            """The page still as asked, before the PATCH goes again, and into the row as it
            is now: the PATCH changes that. `seen`: the page as just read, if it was. `lost`:
            whether an answer was, and what is read now may be what that request did."""
            nonlocal page, read, was, checked, version

            def body_still() -> None:
                if body_since is not None and body_edited(body_since):
                    raise Failed("version_conflict", conflict(read, False, True))

            # With a body to look at, the page is read after it whatever it was before: its
            # place is asked for of the page as the look before found it. In the trash then,
            # it is read first: whether there is a body to look at goes by where it is now.
            page, read = self._still_at(
                profile, level, page_id, source, expected,
                page if seen is None and body_since is not None and not flagged_gone(page)
                else seen,
                lambda now: conflict(now, True, False),
                body=None if body_since is None else body_still)
            if looks_stop(page):
                raise Failed("version_conflict", conflict(read, False, False))
            if not lost:
                was, checked, version = flagged_gone(page), read, page_values.version_of(read)
                keep_before()
            above.at(parent_of(page))

        # A row marked gone asks for the sweep itself (`write.mark_gone`). So does a page
        # written live again (`write.Upsert.revived`), but not one whose answer was lost: its
        # edit time may be as it was, and no pass but a sweep meets it.
        with sweep_after(self._conn) if sources.is_pages(source) else nullcontext():
            patched, fetched_at = self._send(page_id, body, holds, expected, still=still,
                                             conflict=lambda now: conflict(now, True, False),
                                             since=since)
        with journal.failed_once_sent():
            fresh, taken = self._take_flipped(journal, source, schema, patched, stored, trash,
                                              fetched_at, checked)
            # What is read after a lost answer may hold an edit made since the write: the row,
            # and the version given, are of the page as last looked at before it. Of a body
            # there was no such look, for Notion does not give that of a page in the trash.
            if answer_lost:
                taken = checked
            shown, version_after = page_values.shown(page_id, patched, names,
                                                     page_values.version_of(taken))
            answer = {
                "ok": True,
                "write_id": journal.id,
                "page": shown,
                "version": version_after,
                "diff": {"in_trash": [was, flagged_gone(patched)]},
                "db_fresh": fresh,
                **inside,
            }
            after: dict[str, Any] = {"in_trash": flagged_gone(patched),
                                     "fields": page_values.fields_of(taken)}
            if not trash:
                after |= page_values.looks_of(page if answer_lost else patched)
                after["body_version"] = VERSION_UNKNOWN \
                    if answer_lost else body_write.version_after(
                        self._conn, self._client, journal, patched)
            journal.end("done", after_json=canonical_json(after), version_after=version_after)
            return answer

    def _take_flipped(
        self,
        journal: Journal,
        source: Source,
        schema: dict,
        page: dict,
        stored: sqlite3.Row,
        trash: bool,
        fetched_at: str | None,
        checked: page_values.Read,
    ) -> tuple[bool, page_values.Read]:
        """The page into the database as the PATCH answered it, at the time of that
        answer: gone, or back with its properties. Whether the row is fresh, and
        what the version of the answer is of, no reading after the PATCH: what was
        written (`as_written`) for a page back, the page as `checked` for one
        gone, whose properties the PATCH did not touch."""
        if trash:
            write.mark_gone(self._conn, source, [page["id"]], db.utc_now(),
                            fetched_at=fetched_at)
            return True, checked
        written = self.write_through(journal, source, schema, page, fetched_at, stored)
        return written is not None, self.as_written(journal, page, written)

    # -- Notion --------------------------------------------------------------

    def _still_at(
        self,
        profile: Profile,
        level: str,
        page_id: str,
        source: Source,
        expected: str | None,
        seen: dict | None,
        conflict: Callable[[page_values.Read], str],
        beside: page_values.Beside | None = None,
        body: Callable[[], None] | None = None,
    ) -> tuple[dict, page_values.Read]:
        """The page, where Trove holds it and at `expected` (None: at any version),
        before its PATCH goes again: its place (`Places.at_place`), then the version, else
        `version_conflict`, in the words `conflict` has for the page as read now,
        its lists whole. `seen`: the page as just read, if it was. `body`: the look at its body,
        which raises: between the two, the page read again after it; not taken of a page in the
        trash (`flip`). A look that cannot be taken fails as that (`notion_error`, `sync_down`),
        not as an edit."""
        seen = self._places.at_place(profile, level, page_id, source, seen)
        if body is not None and not flagged_gone(seen):
            body()
            seen = self._places.read_again(profile, level, page_id, source, seen)
        read = self.read_whole(seen)
        if expected is not None:
            page_values.at_version(seen, read, expected, lambda: conflict(read), Failed, beside)
        return seen, read

    def _send(
        self,
        page_id: str,
        body: dict,
        holds: Callable[[dict], tuple[bool, bool]],
        expected: str | None,
        *,
        still: Callable[[dict | None, bool], None],
        conflict: Callable[[page_values.Read], str],
        once: bool = False,
        since: int | None = None,
    ) -> tuple[dict, str | None]:
        """PATCH, and after an answer that leaves it open, look before going again; the
        page, as the PATCH or the look gave it, and when that answer came.
        `holds` says whether a page read since has all that was sent, and whether it
        has all that was there before. With the first the write is done; with the second
        the PATCH goes once more, to a page still at `expected` (or with no version
        asked); with neither the outcome is unknown (`whether_landed`).
        `holds` may read more of the page, and raise as `still` does.
        `still` is called before the PATCH goes again, after a 429 too (in place of
        the look of `Places.held`), and before it goes the first time once the client paused
        since the page was read (`look_if_paused`): since `since`, a count of its pauses, where
        all that `still` looks at was read after it; and raises to stop it; it is given
        the page where it was just read, and whether an answer was lost. What stops it
        is `failed`, not `refused`. A page not at `expected` after a lost answer
        is a version_conflict in the words `conflict` has for it, as read then.
        Once an answer was lost, a look that fails
        or is stopped leaves the outcome unknown (`look_failed`), and after a send again
        that ends otherwise than answered the page is read once more, by the same rule
        (`landed_after`). With `once` it does not go again after a lost answer: a page read
        since that has not all that was sent, edited or not, leaves the outcome unknown, and so
        does one that had all of it before: the write may land yet, over an edit made since."""
        lost: str | None = None
        if since is None:
            since = self._client.looked_at()
        last_read: dict[str, Any] | None = None  # the page read after the last lost answer

        def there(page: dict) -> bool:
            """Whether the write, its answer lost, is in the page read since."""
            sent, before = holds(page)
            if once and sent and before:
                raise Unknown(f"the answer to the write was lost ({lost}); the page shows what "
                              "was sent, and showed it before the write too, so that does not "
                              "tell whether it landed")
            if not whether_landed(sent, before, f"the answer to the write was lost ({lost})",
                                  "the page"):
                return False
            log.info("%s: the write landed though its answer was lost (%s)", page_id, lost)
            return True

        def late(_lost: str) -> tuple[dict, str | None] | None:
            page, at = self._places.get_at(page_id)
            return (page, at) if there(page) else None

        @contextmanager
        def looking() -> Iterator[None]:
            try:
                with once_sent():
                    yield
            except Failed as exc:
                raise look_failed(exc, lost) from None

        def look_again(seen: dict | None = None) -> None:
            with looking():
                still(seen, lost is not None)

        def send() -> tuple[dict, str | None]:
            with before_repeat(self._client, look_again, since=since):
                return patch_page(self._client, page_id, body), self._client.received_at()

        def landed(reason: str) -> tuple[dict, str | None] | None:
            nonlocal lost, since, last_read
            lost = reason
            since = self._client.pauses()
            with looking():
                page, at = self._places.get_at(page_id)
                landed_there = there(page)
                read = None if landed_there or once or expected is None else self.read_whole(page)
                moved = read is not None and expected is not None and page_values.moved(
                    page, read, expected)
            if landed_there:
                return page, at
            if moved and read is not None:
                raise Failed("version_conflict",
                             f"the answer to the write was lost ({lost}) and {conflict(read)}")
            last_read = page
            return None

        def again() -> None:
            look_again(last_read)
            log.info("%s: the write did not land when last read (%s); once more", page_id, lost)

        # NotionUnavailable after a lost answer: each look waited itself.
        sent = send_write(send, landed, times=1 if once else 2, again=again, late=late,
                          unavailable_late=True)
        if isinstance(sent, NotLanded):
            if once:
                raise Unknown(f"the answer to the write was lost ({sent.lost}), and it was not "
                              "there when last read")
            raise Failed(
                "notion_error",
                f"{sent.lost}, twice; the page is as it was, the write did not land when "
                "last read",
            )
        return sent

    def read_after(self, journal: Journal, page_id: str) -> tuple[dict | None, str | None]:
        """The page as Notion has it after a write, and when it was read; None where it
        cannot be read, or not while the caller waits (`body_write.in_time`)."""
        try:
            with body_write.in_time(self._client, journal):
                page = self._client.get_page(page_id)
        except (NotionHTTPError, NotionUnavailable, RateLimited, Stopped) as exc:
            log.warning("%s: written, but not read back: %s", page_id, advised(str(exc), exc))
            return None, None
        return page, self._client.received_at()

    def write_through(
        self,
        journal: Journal,
        source: Source,
        schema: dict,
        page: dict,
        fetched_at: str | None,
        stored: sqlite3.Row | None,
    ) -> page_values.Read | None:
        """The fresh page into the database (`passes.write_through`), its long lists and the
        other side of its relations read while the caller waits (`body_write.in_time`)."""
        with body_write.in_time(self._client, journal):
            return passes.write_through(
                self._conn, self._client, self._settings, source, schema, page, fetched_at, stored
            )

    def _schema_known(self, source: Source) -> bool:
        """The schema of the collection read again for a write to come: whether it was. Failed
        where the deadline of the call stopped it: nothing was learnt of what it holds."""
        with as_failures():
            return passes.schema_read_again(self._conn, self._client, source, before_write=True)

    def schema_anew(self, source: Source, refused: Refused) -> dict:
        """The schema of the collection read again, for values `refused` for a property or
        an option it lacks: Notion may have it since the last full pass. Any other refusal
        stands, and so does this one where the schema cannot be read, but for one the deadline
        of the call stopped (`_schema_known`)."""
        if (refused.code not in ("unknown_property", "unknown_option")
                or not self._schema_known(source)):
            raise refused
        return write.stored_schema(self._conn, source)

    def learn(self, source: Source, schema: dict, planned: list[Planned], page: dict) -> dict:
        """The options the write made, from `page` as Notion answered with it,
        added to the schema Trove holds now — read again in the transaction that
        keeps it, for the sync may have read the schema anew while the write was
        under way — and that schema; `schema` when it made none."""
        if not any(p.created for p in planned):
            return schema
        properties = by_id(page.get("properties") or {})
        learnt: list[dict] = []

        def add(held: dict | None) -> dict | None:
            made = page_values.with_made(held, planned, properties)
            if made is not None:
                learnt.append(made)
            return made

        write.change_schema(self._conn, source, add, db.utc_now())
        return learnt[0] if learnt else schema
