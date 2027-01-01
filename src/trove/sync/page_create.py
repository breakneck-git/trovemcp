"""A page made in a collection or under a page: the request checked, its idempotency
key looked up, the POST, and the look for the page it made after an answer that was
lost, held to what was asked.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from typing import Any, NamedTuple

from trove import body as body_blocks
from trove import db, sources, write_protocol
from trove.api_limits import check_size
from trove.flatten import PageMeta, flatten_page, page_url
from trove.notion import (
    NotionClient,
    NotionHTTPError,
    NotionIncomplete,
    NotionUnavailable,
    RateLimited,
    Stopped,
    WriteUncertain,
)
from trove.profiles import OP_LEVEL, Profile
from trove.settings import Settings, Source, is_id
from trove.sync import (
    body_read,
    body_write,
    page_values,
    passes,
    people_ids,
    relations,
    write,
    write_place,
)
from trove.sync.page_write import PageWrites
from trove.sync.pages import by_id, names_by_id, props_as_read
from trove.sync.row_form import is_flag, is_text_or_none, is_texts, spoiled
from trove.sync.write_journal import (
    LIST_DELAY,
    SENT_ONCE,
    VERSION_UNKNOWN,
    WITHOUT_OUTCOME,
    Failed,
    Journal,
    Unknown,
    after_of,
    allow,
    before_repeat,
    by_itself,
    by_type,
    clock_kept,
    clock_off,
    dry_run_keyed,
    failure,
    kept_by_key,
    key_checked,
    key_mismatch,
    keyed_before,
    made_since,
    one_made,
    open_before,
    other_listed,
    retry_keyed,
    spoiled_by_key,
)
from trove.sync.write_place import Places
from trove.version import canonical_json, stored_version
from trove.write_base import Refused
from trove.write_values import Planned, emoji_icon


@dataclass(frozen=True)
class _Form:
    """A create request checked in all but the values of its properties: what its key is
    looked up by, and what a write done answers it with."""

    source: Source
    schema: dict
    names: Mapping[str, str]
    # The parent as the POST names it.
    parent: dict
    icon: dict | None
    body: str | None
    # The blocks the body makes, parsed once.
    tree: list[dict]
    # What of the body they hold otherwise than it says.
    body_changed: tuple[str, ...]
    # The template Notion applies after it answers, as the POST names it.
    template: dict | None
    # The request as asked, but its body: what its request_hash and a retry
    # with its key and another request look for.
    asked: dict
    # The client's count of pauses before its place was first looked at.
    since: int
    # When the call came (`time.monotonic`).
    arrived: float

    @property
    def changed(self) -> tuple[str, ...]:
        """What the page holds otherwise than asked (`body_write.warned`)."""
        return (*page_values.cut_signs(self.asked["properties"], self.schema),
                *self.body_changed)

    def request_hash(self) -> str:
        return hashlib.sha256(canonical_json({
            "op": "create_page", **self.asked, "body": self.body,
        }).encode()).hexdigest()


@dataclass(frozen=True)
class _Create(_Form):
    """One page to make, its values checked too: the request to POST and what it should
    hold."""

    api: dict
    planned: list[Planned]
    # The id found for each person asked by name (`people_ids.found`).
    people: Mapping[str, str]


class _Found(NamedTuple):
    """A page a create made, as Notion answered the POST with it, or as read since, where
    `read_since`: after a lost answer (`_look`), or by the id its row learnt (`_known`). A
    person may have edited one read since: `not_as_asked`, what it holds otherwise than
    asked."""

    page: dict
    fetched_at: str | None
    not_as_asked: tuple[str, ...] = ()
    # False: its body could not be read to be held to what was asked, or the page, all as asked,
    # may be another's (`Journal.may_be_of_before`). Its revert does not trash it then.
    body_told: bool = True
    read_since: bool = False


# `_body_plain` of a create that asks none.
_NO_BODY = body_blocks.plain_text_of([])


def _body_plain(create: _Create) -> str | None:
    """The body asked, as a page found is held to it (`body.plain_text_of`); None
    where a template fills it after Notion answers."""
    if create.template is not None:
        return None
    return body_blocks.plain_text_of(create.tree)


def _is_object(held: Any) -> bool:
    return isinstance(held, dict)


def _are_ids(held: Any) -> bool:
    return _is_object(held) and all(map(is_id, held.values()))


def _is_held(held: Any) -> bool:
    """How a page found was held to what was asked (`PageCreates._taken`)."""
    return _is_object(held) and is_texts(held.get("not_as_asked")) \
        and is_flag(held.get("body_told"))


def _kept(earlier: sqlite3.Row) -> Mapping[str, Any]:
    """What the open row of a create keeps beside what it asked, for a call with its key;
    refused where that is spoiled (`kept_by_key`), so before the row is taken up."""
    for key, form in (("people", _are_ids), ("body_plain", is_text_or_none), ("held", _is_held)):
        kept_by_key(earlier, key, form, "page")
    if earlier["target_id"] is not None:
        _page_of(earlier)
    return after_of(earlier)


def _page_of(earlier: sqlite3.Row) -> str:
    """The id of the page the create of `earlier` made, or learnt it made; refused where its row
    names none."""
    page_id = earlier["target_id"]
    if not is_id(page_id):
        raise spoiled_by_key(spoiled("'target_id'", None, earlier["id"]), "page")
    return page_id


def _people_found(earlier: sqlite3.Row, form: _Form) -> Mapping[str, str] | None:
    """The ids the create of `earlier` found for the people it names, where `form` is the
    same request: it names them still, whoever bears the names now."""
    same = earlier["request_hash"] == form.request_hash()
    return _kept(earlier).get("people") if same else None


def _told(earlier: sqlite3.Row, form: _Form) -> Sequence[str]:
    """What the page of `earlier`, a create done, holds otherwise than `form`, the same
    request, asks, as its call told it: a property may bear another name since. By the
    request itself where the row does not keep it: one of a version before, one past its
    keep, and one found for another request (`_take_made`)."""
    told = kept_by_key(earlier, "told", is_texts, "page")
    return form.changed if told is None else told


def _kept_request(earlier: sqlite3.Row) -> dict:
    """What the create of `earlier` asked, for another request with its key to look for it
    by. A row that keeps none is refused."""
    asked = kept_by_key(earlier, "asked", _is_object, "page")
    if asked is None:
        raise key_mismatch(earlier, "page")
    return asked


@contextmanager
def _as_it_asked(earlier: sqlite3.Row) -> Iterator[None]:
    """What the create of `earlier` asked, read anew: a refusal of it names that write."""
    try:
        yield
    except Refused as exc:
        raise Refused(
            exc.code,
            f"write {earlier['id']}, which holds this idempotency_key, asked what "
            f"is refused now: {exc.message}",
        ) from None


class PageCreates:
    """The pages `create_page` makes, and those a retry with its key finds made."""

    def __init__(self, conn: sqlite3.Connection, client: NotionClient, settings: Settings,
                 places: Places, page_writes: PageWrites) -> None:
        self._conn = conn
        self._client = client
        self._settings = settings
        self._places = places
        self._page_writes = page_writes
        # The id of the token's bot, asked at the first look and kept: the
        # daemon starts while Notion cannot be reached too.
        self._bot_id: str | None = None

    # -- create_page ------------------------------------------------------

    def create(self, journal: Journal, profile: Profile, request: dict,
               parse: Callable[[str], body_blocks.Parsed], arrived: float) -> dict:
        """A new page in a collection, by one POST with its body (`parse`: its
        markdown's, `body_write.parsed_ahead`); its idempotency key looked up first,
        before the values of its properties are read (`_create_again`). `arrived`: when the
        call came."""
        key = key_checked(request.get("idempotency_key"))
        form = self._form(journal, profile, request, parse=parse, arrived=arrived)
        journal.note(request_hash=form.request_hash())
        earlier = keyed_before(self._conn, key)
        if request["dry_run"]:
            answer, changed = self._dry_run(journal, profile, form, earlier)
        elif earlier is not None:
            answer, changed = self._create_again(journal, profile, earlier, form)
        else:
            create = self._valued(profile, form)
            self._open_create(journal, create, key)
            answer, changed = self._post(journal, profile, create), create.changed
        # The page of another request does not hold what this one asks.
        return answer if answer.get("input_differed") else body_write.warned(answer, changed)

    def _dry_run(self, journal: Journal, profile: Profile, form: _Form,
                 earlier: sqlite3.Row | None) -> tuple[dict, Sequence[str]]:
        """What `create` would do, `earlier` the row that holds its key (`dry_run_keyed`),
        and what is told with it, as `_create_again` gives it."""
        changed: Sequence[str] = ()

        def done() -> dict:
            """Of a row that is done: the one answer that reads no values."""
            nonlocal changed
            assert earlier is not None
            changed = _told(earlier, form)
            return self._made_before(earlier, form)

        def other() -> None:
            assert earlier is not None
            self._asked_before(profile, earlier, _kept_request(earlier), form.arrived)

        def shown() -> dict:
            nonlocal changed
            create = self._valued(profile, form,
                                  None if earlier is None else _people_found(earlier, form))
            changed = create.changed
            self._places.of_collection(create.source, create.template)
            return journal.dry_run(
                notion_request={"method": "POST", "path": "/v1/pages", "body": create.api},
                diff={p.name: [None, p.flat] for p in create.planned},
                **page_values.made_key(page_values.to_make(create.planned)))

        answer = shown() if earlier is None else dry_run_keyed(
            journal, earlier, form.request_hash(), op="create_page", made="page",
            done=done, other=other, shown=shown,
            made_id=earlier["target_id"] or None)
        return answer, changed

    def _open_create(self, journal: Journal, create: _Create, key: str | None) -> None:
        """The pending row of a create that makes a page; with a key it keeps what was
        asked, for a retry with the key and another request looks for the page as
        asked, and beside it the ids of the people it names: by the retry a name may be
        another's. Its template is looked for in the collection first: a retry that
        answers a page made before looks at none."""
        self._places.of_collection(create.source, create.template)
        # The template from the start, None too: a page met before the row is done waits for
        # it (`write_journal.filling_until`).
        kept: dict[str, Any] = {"template": create.template, **clock_kept(self._client)}
        if key is not None:
            kept |= {"asked": create.asked, "body_plain": _body_plain(create),
                     **({"people": create.people} if create.people else {})}
        journal.open("pending", idempotency_key=key, after_json=canonical_json(kept))

    def _form(
        self, journal: Journal | None, profile: Profile, request: Mapping[str, Any], *,
        parse: Callable[[str], body_blocks.Parsed], arrived: float,
    ) -> _Form:
        """The page a create request asks for, checked against the profile's level on its
        collection; the values of its properties are not read yet (`_valued`)."""
        since = self._client.pauses()
        parent = request.get("parent")
        template = write_place.template(request.get("template"))
        if template is not None and not (isinstance(parent, dict) and "collection" in parent):
            raise Refused(
                "invalid_value",
                "a template is one of a data source's: template is taken only with a "
                'collection parent {"collection": "<name>"}',
            )
        if template is not None and request.get("body"):
            raise Refused(
                "invalid_value",
                "a template provides the page's content: body is not taken with "
                "template; write it after the template is applied, with append_body",
            )
        if isinstance(parent, dict) and set(parent) == {"page_id"}:
            source, api_parent = self._places.under_page(journal, profile, request,
                                                         parent["page_id"])
        else:
            source = self._places.in_collection(journal, profile, parent)
            parent = {"collection": source.name}  # one request_hash for each spelling
            api_parent = {"data_source_id": source.data_source_id}
        name = source.name
        properties = request.get("properties") or {}
        icon, body = request.get("icon"), request.get("body")
        if not isinstance(properties, dict):
            raise Refused("invalid_value", "properties must be an object {name or id: value}")
        icon_object = None if icon is None else emoji_icon(icon)
        if body is not None and not isinstance(body, str):
            raise Refused("invalid_value", "body must be markdown text")
        schema = write.schema_held(self._conn, source)
        if schema is None:
            raise Refused("unknown_collection", f"collection {name!r} is not synced yet")
        made = parse(body) if body else body_blocks.Parsed([])
        return _Form(
            source=source, schema=schema,
            names=names_by_id(schema),
            parent=api_parent, icon=icon_object, body=body, tree=made.blocks,
            body_changed=made.changed,
            template=template,
            asked={"parent": parent, "properties": properties, "icon": icon,
                   **({"template": template.get("template_id", "default")}
                      if template is not None else {})},
            since=since, arrived=arrived,
        )

    def _valued(self, profile: Profile, form: _Form,
                people: Mapping[str, str] | None = None) -> _Create:
        """`_with_values`, by the schema read again where the one held lacks a property or
        an option asked for (`PageWrites.schema_anew`)."""
        try:
            return self._with_values(profile, form, people)
        except Refused as exc:
            schema = self._page_writes.schema_anew(form.source, exc)
        return self._with_values(profile, replace(form, schema=schema, names=names_by_id(schema)),
                                 people)

    def _with_values(self, profile: Profile, form: _Form,
                     people: Mapping[str, str] | None) -> _Create:
        """The page asked with the values of its properties, checked against the
        collection's schema, and the request that makes it. `people`: the ids an earlier
        call of the same request found for the people it names; any other name is looked
        for now."""
        asked = form.asked["properties"]
        people = people_ids.found(self._conn, self._client, asked, form.schema, people)
        planned = page_values.plan_values(
            people_ids.put_in(asked, form.schema, people), form.schema, {}, form.asked,
            option_fields=profile.option_fields(form.source.name))
        api: dict[str, Any] = {
            "parent": form.parent,
            "properties": {p.pid: {p.kind: p.api} for p in planned},
        }
        if form.icon is not None:
            api["icon"] = form.icon
        if form.template is not None:
            api["template"] = form.template
        children = body_blocks.one_request(form.tree)
        body_read.readable(form.tree, "create")
        if children:
            api["children"] = children
        check_size("the page asked for", api)
        return _Create(**vars(form), api=api, planned=planned, people=people)

    def _allow_parent(self, profile: Profile, create: _Create) -> None:
        """Refused `forbidden` unless the profile still holds the place the page is
        made in, by the check `_form` made of it: the page it goes under, read up
        its chain; a collection asks Notion nothing."""
        level = OP_LEVEL["create_page"]
        under = create.api["parent"].get("page_id")
        if under is None:
            allow(profile, level, create.source.name)
        else:
            self._places.allow_page(profile, level, under)

    def _create_again(
        self, journal: Journal, profile: Profile, earlier: sqlite3.Row, form: _Form,
    ) -> tuple[dict, Sequence[str]]:
        """A key seen before, by the one rule of a retry with a key (`retry_keyed`):
        done, it answers that page; with the page's id known, it takes that page;
        otherwise it looks for the page in the collection and makes it only when there
        is none. Another request goes as `_create_instead` says.

        A row that answers by itself (`by_itself`) does so whatever became of the
        schema since. For any other the values are read before the row is taken: a
        refusal after it would close the row of a page that may have been made. The same
        request names the people its row found, whoever bears the names now.

        With the answer, what the page holds otherwise than asked: as the call that was done
        told it (`_told`), else by the schema the values are read by, which may be newer than
        that of `form` (`_valued`)."""
        request_hash = form.request_hash()

        def done() -> dict:
            return self._made_before(earlier, form)

        answered = by_itself(earlier, request_hash, made="page", done=done)
        if answered is not None:
            return answered, _told(earlier, form)
        people = _people_found(earlier, form)
        create = self._valued(profile, form, people)

        def send() -> dict:
            if create.people != (people or {}):  # found by this call: kept for the next
                journal.update(after_json=self._kept_with(journal, people=create.people))
            return self._post(journal, profile, create)

        def known() -> dict:
            return self._take_made(journal, create, self._known(earlier, create), created=False)

        def look() -> dict | None:
            found = self._look(journal, create,
                               f"write {earlier['id']} was left without an outcome",
                               _body_plain(create))
            return None if found is None else self._take_made(journal, create, found,
                                                               created=False)

        return retry_keyed(
            journal, earlier, request_hash, made="page", made_id=earlier["target_id"] or None,
            done=done, send=send, look=look,
            other=lambda: self._create_instead(journal, profile, earlier, create), known=known,
            ahead_s=partial(clock_off, self._client),
        ), create.changed

    def _create_instead(
        self, journal: Journal, profile: Profile, earlier: sqlite3.Row, create: _Create
    ) -> dict:
        """Another request with the key of a write: a client that retries regenerates its
        text. The write was left without an outcome (`by_itself` answers for any other):
        it is looked for as it asked, once Notion lists a page that fresh: found, it
        answers that page; none, it did not land, and the key goes to the new request."""
        asked = _kept_request(earlier)
        other_listed(journal, earlier, "page")
        before, kept = self._asked_before(profile, earlier, asked, create.arrived)
        journal.take(earlier)
        lost = f"write {earlier['id']} was left without an outcome"
        if earlier["target_id"]:
            found: _Found | None = self._known(earlier, before)
        else:
            # The earlier request's body, where its row keeps it, not that of this one;
            # a row kept before rows kept it holds the page to no body, nor tells it.
            found = self._look(journal, before, lost, kept.get("body_plain"),
                               body_kept="body_plain" in kept)
        if found is not None:
            return self._take_made(journal, before, found, created=False, differed=True)
        journal.not_landed()
        self._open_create(journal, create, earlier["idempotency_key"])
        return self._post(journal, profile, create)

    def _asked_before(self, profile: Profile, earlier: sqlite3.Row,
                      asked: dict, arrived: float) -> tuple[_Create, Mapping[str, Any]]:
        """The create of `earlier` as it `asked`, for another request with its key, and what else
        its row keeps (`_kept`): looked at past the rights of this call on the collection that
        one asked for, so that a profile without them is told of these alone."""
        # The row names the collection asked in its own column too, in every version. Looked for
        # in another, the page made is not found, and a second one is made. Where the two differ,
        # one is spoiled, and nothing tells which: both are named. Where they are the same, a
        # collection not synced is one left out since.
        place = {"collection": earlier["collection"]}
        torn = None if asked.get("parent") == place else spoiled_by_key(
            spoiled("'collection', or 'asked'", "after", earlier["id"]), "page")
        try:
            with _as_it_asked(earlier):
                form = self._form(None, profile, {**asked, "parent": place},
                                  parse=body_blocks.parsed, arrived=arrived)
        except Refused as exc:
            raise (exc if torn is None or exc.code == "forbidden" else torn) from None
        if torn is not None:
            raise torn
        kept = _kept(earlier)
        with _as_it_asked(earlier):
            return self._valued(profile, form, kept.get("people")), kept

    def _known(self, earlier: sqlite3.Row, create: _Create) -> _Found:
        """The page `earlier`, a row of `create`, learnt it made, read now: what it held not
        as asked when its id was learnt (`_take_made`), and what of its fields and its icon
        does since. A row that keeps nothing of the first (kept before rows did) tells no
        body: its version stays unknown."""
        try:
            page, fetched_at = self._places.get_at(earlier["target_id"])
        except Failed as exc:
            raise Unknown(
                f"write {earlier['id']} made page {earlier['target_id']}, which could "
                f"not be read now ({exc.message})"
            ) from None
        page = self._whole(page, create, f"write {earlier['id']} was left without an outcome")
        held = after_of(earlier).get("held")
        told = held if isinstance(held, dict) else {}
        return _Found(page, fetched_at,
                      tuple(dict.fromkeys((*(told.get("not_as_asked") or ()),
                                           *self._otherwise(create, page)))),
                      told.get("body_told") is True, read_since=True)

    def _made_before(self, earlier: sqlite3.Row, form: _Form) -> dict:
        """The answer to a key whose write is done: the page as Trove holds it, no
        request to Notion."""
        not_as_asked = kept_by_key(earlier, "not_as_asked", is_texts, "page")
        page_id = _page_of(earlier)
        row = self._conn.execute("SELECT * FROM pages WHERE id = ?", (page_id,)).fetchone()
        if row is None:
            page = self._places.get(page_id)
            shown, version = page_values.shown(page_id, page, form.names,
                                               self._page_writes.version(page))
        else:
            version = stored_version(json.loads(row["props_json"]), row["incomplete_json"])
            meta = PageMeta(
                id=page_id, url=page_url(page_id), created_time=row["created_time"],
                last_edited_time=row["last_edited_time"], in_trash=row["gone_at"] is not None,
                version=version,
            )
            shown = flatten_page(page_values.readable(json.loads(row["props_json"])), meta,
                                 dict(form.names))
        return {"ok": True, "write_id": earlier["id"], "id": page_id, "url": page_url(page_id),
                "parent": form.parent, "created": False, "page": shown, "version": version,
                "diff": {}, "db_fresh": row is not None,
                **({"not_as_asked": not_as_asked} if not_as_asked else {})}

    def _post(self, journal: Journal, profile: Profile, create: _Create) -> dict:
        """POST the page, its place looked at again before it is sent again after a
        429, or sent the first time once the client paused since (`_allow_parent`), and
        never twice on its own: after a lost answer the collection is looked through; no
        page there leaves the outcome unknown, for a page just made may not be listed yet
        — a retry with the key looks again before it makes one. A row that says no POST
        went (`UNSENT`) is a `failed` one, and only `again_unsent` makes it `pending`
        again, no longer saying so: the row it posts into says nothing of it."""
        journal.keeps_lost_at = False
        journal.lost = None
        journal.under(create.api["parent"])
        try:
            with before_repeat(self._client, lambda: self._allow_parent(profile, create),
                               since=create.since):
                page = self._client.create_page(create.api)
            made = _Found(page, self._client.received_at())
        except WriteUncertain as exc:
            lost = f"the answer to the write was lost ({exc.reason})"
            if sources.is_pages(create.source):
                raise Unknown(
                    f"{lost}; a page under a page has no key to be looked for by: "
                    f"{write_protocol.SECOND_PAGE}"
                ) from None
            keyed = journal.keyed()
            try:
                found = self._look(journal, create, lost, _body_plain(create))
            except Unknown as unknown:
                if keyed:
                    raise
                raise Unknown(f"{unknown}; {write_protocol.SECOND_PAGE}") from None
            if found is None and not keyed:
                raise Unknown(
                    f"{lost}, and no page made since is the one it made, yet; "
                    f"{write_protocol.SECOND_PAGE}"
                ) from None
            if found is None:
                raise Unknown(
                    f"{lost}, and no page made since is the one it made, yet; a retry "
                    "with the same idempotency_key looks again before making one, and "
                    f"makes one only {LIST_DELAY.seconds} s after this"
                ) from None
            made = found
        except (NotionHTTPError, RateLimited, NotionUnavailable, Stopped, Failed) as exc:
            # Notion refused, it was never sent, or the look before it was sent
            # stopped it (Failed), or waited itself each time it was taken
            # (NotionUnavailable): the key is free again.
            journal.update(idempotency_key=None)
            raise (exc if isinstance(exc, Failed) else failure(exc)) from None
        return self._take_made(journal, create, made, created=True)

    def _look(
        self, journal: Journal, create: _Create, lost: str, body_plain: str | None,
        *, body_kept: bool = True,
    ) -> _Found | None:
        """The page a POST of `create` may have made, by its creator, not its values
        (a person may edit the page before the retry): the
        collection's pages made since the row (less `LOOK_BACK`) by the
        token's bot that no other create of the journal made — such a
        page is another write's (its revert targets the same page, so it is left
        out with it). One is taken, none is None, more is `Ambiguous`. So is one
        that another create of the collection left without an outcome may have
        made: one opened before the page was made and lost after it (each less or
        plus `LOOK_BACK`) whose page is not known (else a page
        is answered as another's and the values asked are lost)."""
        # When the answer that listed each page came: the listing may go on after it.
        listed_at: dict[str, str] = {}

        def listed(since: datetime) -> Iterator[dict]:
            flt = {"timestamp": "created_time", "created_time": {"on_or_after": db.stamp(since)}}
            for _seq, at, page in self._client.iter_query_at(create.source.data_source_id, flt):
                listed_at[page["id"]] = at
                yield page

        try:
            # First: a daemon that has just started learns by the answer how far its clock is off.
            me = self.bot()
            since = journal.look_from(clock_off(self._client))
            candidates = made_since(self._conn, journal.id, listed(since), me, since,
                                    op="create_page", named="target_id", indexed=True)
        except (NotionHTTPError, NotionUnavailable, RateLimited, NotionIncomplete,
                Stopped) as exc:
            raise Unknown(
                f"{lost}, and the collection could not be read to see whether the page "
                f"was made ({by_type(exc)})"
            ) from None
        found = one_made(candidates, partial(self._open_before, journal, create), "page")
        if found is None:
            return None
        page = self._whole(found, create, lost)
        body_told, differs = self._not_as_asked(create, page, body_plain, body_kept)
        not_as_asked = journal.held_to_asked(page, differs, clock_off(self._client), "page")
        return _Found(page, listed_at[found["id"]], tuple(not_as_asked),
                      body_told and not journal.may_be_of_before(page), read_since=True)

    def _not_as_asked(self, create: _Create, page: dict, body_plain: str | None,
                      body_kept: bool = True) -> tuple[bool, list[str]]:
        """What the page found holds not as `create` asked — its fields by name, its
        icon, its body as `body_plain` (None: not held to one) — and whether its body
        was read: one that could not be is not named, nor one read empty while the page or
        one above it is in the trash (`body_read.whole`), nor one whose body asked is
        not kept (`body_kept` False)."""
        differs = self._otherwise(create, page)
        if not body_kept:
            return False, differs
        if body_plain is None:
            return True, differs
        # An empty body asked is there where none is read.
        reads = body_read.tree if body_plain == _NO_BODY else body_read.whole
        try:
            read = reads(self._conn, self._client, page["id"])
        except (Failed, body_read.OutOfGets, NotionHTTPError, NotionUnavailable, RateLimited,
                NotionIncomplete, Stopped):
            return False, differs
        if body_blocks.plain_text_of(read) != body_plain:
            differs.append("body")
        return True, differs

    def _otherwise(self, create: _Create, page: dict) -> list[str]:
        """What of the fields asked, by name, and of the icon `page` holds not as `create`
        asked."""
        props = by_id(page.get("properties") or {})
        differs, _ = page_values.otherwise(create.planned, (props, {}), self._gone(create))
        # A template may set its own icon over the one asked, as it fills the body.
        if create.icon is not None and create.template is None \
                and not page_values.icon_as(page, create.icon):
            differs.append("icon")
        return differs

    def _gone(self, create: _Create) -> Callable[[str], bool]:
        """`Places.gone` in the call of `create`, which may read the body twice after it: to
        hold a page found to the one asked, and for its version."""
        return partial(self._places.gone, arrived=create.arrived,
                       rest=write_protocol.call_seconds(
                           2 * body_read.reads(create.tree, bare_page=not create.body)[0]))

    def _filled_since(self, create: _Create, page: dict) -> list[str]:
        """The names of the fields `create` did not set that `page`, read since, has filled in,
        and of the icon and the cover where it asked for none: by a person, for the page was
        made with them empty. None of a page a template fills.
        The schema is read again where the one held lacks a status of the page: it alone tells
        the option Notion gives by itself."""
        if create.template is not None:
            return []
        props, schema = by_id(page.get("properties") or {}), create.schema
        if page_values.status_unknown(props, schema) \
                and passes.schema_read_again(self._conn, self._client, create.source):
            schema = write.stored_schema(self._conn, create.source)
        asked = {p.pid for p in create.planned}
        return page_values.named(
            (pid for pid in page_values.filled(props, schema) if pid not in asked),
            names_by_id(schema), page) + [
                key for key in page_values.LOOKS if page.get(key) is not None
                and (key != "icon" or create.icon is None)]

    def _open_before(self, journal: Journal, create: _Create, page: dict) -> int | None:
        """Another create of the collection without an outcome that may have made
        `page`, or None (`open_before`)."""
        return open_before(db.rows_read(
            self._conn, f"SELECT id, state, created_at, finished_at, after_json, {SENT_ONCE} "
            "FROM writes WHERE op = 'create_page' "
            f"AND id != ? AND collection = ? AND {WITHOUT_OUTCOME} "
            "AND target_id IS NULL ORDER BY id",
            (journal.id, create.source.name),
        ), datetime.fromisoformat(page["created_time"]), clock_off(self._client))

    def _whole(self, page: dict, create: _Create, lost: str) -> dict:
        """The page found with the lists it was asked to hold whole: one of 25 or
        more comes cut in a query."""
        props = by_id(page.get("properties") or {})
        cut = page_values.cut(props, create.planned)
        if not cut:
            return page
        try:
            whole, incomplete = relations.complete(
                self._client, page, self._settings.sync.relation_page_limit
            )
        except (NotionHTTPError, NotionUnavailable, RateLimited, NotionIncomplete,
                Stopped) as exc:
            raise Unknown(
                f"{lost}, and page {page['id']}, the one made, could not be read whole "
                f"({by_type(exc)})"
            ) from None
        if cut & set(incomplete or {}):
            raise Unknown(
                f"{lost}, and page {page['id']}, the one made, could not be read whole"
            )
        return {**page, "properties": {
            name: whole.get(prop.get("id"), prop) for name, prop in page["properties"].items()
        }}

    def bot(self) -> str:
        """The id of the user the token is, asked once."""
        if self._bot_id is not None:
            return self._bot_id
        me = self._client.get_self()
        bot = me.get("id")
        if not isinstance(bot, str) or not bot:
            raise NotionIncomplete("/v1/users/me answered no id")
        self._bot_id = bot
        return bot

    def _kept_with(self, journal: Journal, **more: Any) -> str:
        """The `after_json` of the open row with `more` beside what it keeps."""
        (row,) = db.rows_read(self._conn, "SELECT after_json FROM writes WHERE id = ?",
                              (journal.id,))
        return canonical_json({**after_of(row), **more})

    def _take_made(
        self, journal: Journal, create: _Create, found: _Found,
        *, created: bool, differed: bool = False,
    ) -> dict:
        """The made page taken (`_taken`), and its body, where Notion fills it from a
        template, queued to be read once it had time to."""
        take = partial(self._taken, journal, create, found, created=created, differed=differed)
        if create.template is None:
            return take()
        return body_write.then_queued(self._conn, journal, found.page["id"], take)

    def _taken(
        self, journal: Journal, create: _Create, found: _Found,
        *, created: bool, differed: bool,
    ) -> dict:
        """The made page into the row at once, then into the database from the
        answer it came in, then the row done. One found holding something not as
        asked, or whose body could not be read, or that may be of before the call
        (`body_told`), keeps no body version: its revert does not trash what may
        be another's. Nor does one a person edited since: a list
        the page came cut, whose rest, read after it, is not as asked, or a body, read after the
        row is written, that is not the one asked. `differed`: made by another request,
        whose row does not keep its markdown to hold the body to."""
        page, fetched_at = found.page, found.fetched_at
        page_id = page["id"]
        # The id and how the page was held, in one UPDATE: a retry that takes the page
        # by its id answers as this call would have (`_known`).
        kept = self._kept_with(journal, held={
            "not_as_asked": list(found.not_as_asked), "body_told": found.body_told})
        journal.update(target_id=page_id, after_json=kept)
        # Of a create of what the row keeps (`differed`), whether a body was asked is there.
        filled = bool(create.body) or json.loads(kept).get("body_plain", _NO_BODY) != _NO_BODY
        with journal.failed_once_sent():
            if found.read_since:
                # Told of the page only once it is taken: a field filled in does not say that
                # the page is another's (`Journal.held_to_asked`).
                with body_write.in_time(self._client, journal):
                    filled = self._filled_since(create, page)
                found = found._replace(not_as_asked=tuple(dict.fromkeys(
                    (*found.not_as_asked, *filled))))
            schema = self._page_writes.learn(create.source, create.schema, create.planned, page)
            written = self._page_writes.write_through(
                journal, create.source, schema, page, fetched_at, None)
            fresh = written is not None
            read = self._page_writes.as_written(journal, page, written)
            # What the page came without, read after it: a person may have been there first.
            rest = page_values.cut(by_id(page["properties"]), create.planned)
            found = found._replace(not_as_asked=tuple(dict.fromkeys((
                *found.not_as_asked, *page_values.otherwise(
                    [p for p in create.planned if p.pid in rest], read,
                    self._gone(create))[0]))))
            shown, version = page_values.shown(page_id, page, create.names,
                                               page_values.version_of(read))
            live = props_as_read(page)
            after: dict[str, Any] = {"properties": {p.pid: live.get(p.pid)
                                                    for p in create.planned},
                                     "template": create.template,
                                     "fields": page_values.fields_of(read)}
            after |= page_values.looks_of(page)
            if create.body:
                after["body"] = len(create.body)
            # Notion fills a template's body after it answers: no version to keep.
            after["body_version"] = VERSION_UNKNOWN
            if create.template is None and not found.not_as_asked and found.body_told \
                    and not differed:
                after["body_version"], ours = body_write.read_after(
                    self._conn, self._client, journal, page_id, create.tree,
                    bare_page=not filled)
                if after["body_version"] == VERSION_UNKNOWN and ours:  # not read
                    after[body_write.LEFT_AS] = body_blocks.kept_as(create.tree)
            if found.not_as_asked:
                after["not_as_asked"] = list(found.not_as_asked)
            made = page_values.to_make(create.planned)
            if made:
                after["options_created"] = made
            if not differed:  # else `create` is of what the row keeps, which has no markdown
                # As the answer says it: all of a long body, listed, `writes` would cut away
                # with the rest of the row.
                after["told"] = [body_write.named(create.changed)] if create.changed else []
            answer = {
                "ok": True, "write_id": journal.id, "id": page_id, "url": page_url(page_id),
                "parent": create.parent, "created": created, "page": shown, "version": version,
                "diff": {p.name: [None, page_values.flat(live.get(p.pid))] for p in create.planned},
                "db_fresh": fresh,
                **page_values.made_key(made),
            }
            if create.template is not None:
                # The body is empty in Notion's answer; the template fills it later.
                answer["template"] = {**create.template,
                                      "body": "filled by Notion after this answer"}
            if differed:
                # The key's page, made by another request than this one.
                answer["input_differed"] = True
            if found.not_as_asked:
                answer["not_as_asked"] = list(found.not_as_asked)
            journal.end("done", after_json=canonical_json(after), version_after=version,
                        reason="input_differed" if differed else None)
            return answer
