"""A change of a data source's schema planned as one PATCH body: what update_schema
and update_schema_destructive send, what the schema held before it, how a read
of the data source after it tells that it landed (`Plan`), and the PATCH that puts
a change back (`plan_back`). Pure: it reads the schema it is given and asks nothing
of Notion or of the database; the writes are `writes_admin`'s.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from trove.api_limits import check_change
from trove.body import same_text
from trove.flatten import strip_file
from trove.schema_map import with_name
from trove.settings import bare, canonical_id
from trove.sync.page_values import look_told
from trove.write_base import (
    OPTION_KINDS,
    Refused,
    as_compared,
    left_out,
    line_breaks,
    named_by,
    option_key,
    rich_text,
)
from trove.write_values import (
    OPTIONS_MAX,
    each,
    emoji_icon,
    only,
    restore,
    text_or_none,
)

# The keys of a relation's config: its target and its mode, nothing else.
_RELATION_KEYS = ("data_source_id", "type", "single_property", "dual_property")
# Properties the API does not make.
_NOT_MADE = ("button", "verification")
_SAFE = {
    "add_property": {"name", "type", "config"},
    "rename_property": {"property", "name"},
    "set_config": {"property", "config"},
    "add_options": {"property", "options"},
    "update_options": {"property", "options"},
    "set_title": {"title"},
    "set_icon": {"icon"},
}
_DESTRUCTIVE = {
    "delete_property": {"property"},
    "change_type": {"property", "type", "config"},
    "remove_options": {"property", "options"},
    # Only a relation pointed elsewhere, or two-way made one-way.
    "set_config": {"property", "config"},
}
_LOSES = (
    "loses the values of the property in every page: it is a change of "
    "update_schema_destructive, which a person confirms"
)


_LOSES_OPTIONS = (
    "takes an option away from every page that holds it — what Notion does with "
    "those values is not documented: take them as lost. It is a change of "
    "update_schema_destructive, which a person confirms"
)


@dataclass
class Plan:
    """A change of a schema made into one PATCH body: what it sends, what it held
    before, and how to tell from a read of the data source that it landed."""

    body: dict[str, Any] = field(default_factory=dict)
    # Raw property objects by id before the write; `title` and `icon` when set.
    before: dict[str, Any] = field(default_factory=lambda: {"properties": {}})
    # The changes as the row keeps them: op, and the property id it touched.
    changes: list[dict[str, Any]] = field(default_factory=list)
    checks: list[Callable[[dict], bool]] = field(default_factory=list)
    # The files properties the changes delete or convert, as (name, property).
    losing: list[tuple[str, dict]] = field(default_factory=list)
    # Why update_schema does not make these changes, once they are found sound.
    refusal: Refused | None = None
    # What Notion leaves out of the title the changes give (`left_out`).
    cut: list[str] = field(default_factory=list)

    def props(self) -> dict[str, Any]:
        return self.body.setdefault("properties", {})

    @property
    def lost_files(self) -> dict[str, list[dict]] | None:
        """What a destructive change loses that only a file upload writes back: the
        files Notion hosts, by property name, page by page, as read last. None for
        another change."""
        return self.before.get("lost_files")


def no_change(op: object, *, destructive: bool) -> Refused:
    known = ", ".join(_DESTRUCTIVE if destructive else _SAFE)
    return Refused("invalid_value", f"no change {op!r}; this tool makes: {known}")


def plan_changes(changes: list[dict], live: dict, *, destructive: bool) -> Plan:
    """The PATCH of `changes` on the data source as read now (`live`)."""
    props: dict[str, dict] = live.get("properties") or {}
    given: set[str] = set()  # the names the changes give
    touched: set[str] = set()
    plan = Plan()
    for change in changes:
        op = change.get("op")
        check_change(change, props)
        # A change that takes a property's values: update_schema checks it as the
        # destructive one it is, and refuses it only after all are found sound.
        takes_values = op in ("delete_property", "change_type")
        if op in _DESTRUCTIVE and not destructive and op != "set_config":
            loses = _LOSES_OPTIONS if op == "remove_options" else _LOSES
            refusal = Refused("invalid_value", f"{op} {loses}")
            if not takes_values:
                raise refusal
            plan.refusal = plan.refusal or refusal
        if op in _SAFE and destructive and op != "set_config":
            raise Refused(
                "invalid_value",
                f"{op} loses nothing: it is a change of update_schema, not of "
                "update_schema_destructive",
            )
        kinds = _DESTRUCTIVE if destructive or takes_values else _SAFE
        if op not in kinds:
            raise no_change(op, destructive=destructive)
        only(op, set(change) - {"op"}, kinds[op])
        if op in ("set_title", "set_icon"):
            if op in touched:
                raise Refused("invalid_value", f"{op} is given twice")
            touched.add(op)
            _plan_page_level(plan, op, change, live)
            continue
        if op == "add_property":
            check_new_key(change, props)
            _plan_add(plan, change, props, given)
            continue
        name, prop = _resolve(props, change.get("property"))
        if prop["id"] in touched:
            raise Refused("invalid_value", f"{name} is changed twice in one call")
        touched.add(prop["id"])
        plan.before["properties"][prop["id"]] = prop
        plan.changes.append({"op": op, "property": prop["id"]})
        if takes_values and prop.get("type") == "files":
            plan.losing.append((name, prop))
        if op == "rename_property":
            _plan_rename(plan, name, prop, change, props, given)
        elif op == "set_config":
            _plan_config(plan, name, prop, change.get("config"), destructive=destructive)
        elif op == "add_options":
            _plan_options(plan, name, prop, change.get("options"))
        elif op == "update_options":
            _plan_update_options(plan, name, prop, change.get("options"))
        elif op == "remove_options":
            _plan_remove_options(plan, name, prop, change.get("options"))
        elif op == "delete_property":
            plan.props()[prop["id"]] = None
            plan.checks.append(_gone(prop["id"]))
        else:  # change_type
            _plan_type(plan, name, prop, change)
    return plan


def _resolve(props: Mapping[str, dict], key: Any) -> tuple[str, dict]:
    if not isinstance(key, str) or not key:
        raise Refused("invalid_value", "property must be a property name or id")
    found = named_by(props, key)
    if found is None:
        raise Refused("unknown_property", f"no property {key!r} in the schema")
    name, prop = found
    return name, with_name(name, prop)


def by_id(source: Mapping[str, Any], pid: str) -> dict | None:
    for name, prop in (source.get("properties") or {}).items():
        if prop.get("id") == pid:
            return with_name(name, prop)
    return None


# The checks of a plan on the schema as read after its PATCH, each bound to its
# own values when made: a lambda made in a loop would see the loop's last.
def _titled(sent: list[dict]) -> Callable[[dict], bool]:
    return lambda s: same_text(sent, s.get("title") or [])


def _with_icon(icon: Any) -> Callable[[dict], bool]:
    return lambda s: look_told(s.get("icon")) == look_told(icon)


def _gone(pid: str) -> Callable[[dict], bool]:
    return lambda s: by_id(s, pid) is None


def _named(pid: str, name: Any) -> Callable[[dict], bool]:
    return lambda s: (by_id(s, pid) or {}).get("name") == name


def _configured(pid: str, kind: str, config: Any) -> Callable[[dict], bool]:
    return lambda s: ((by_id(s, pid) or {}).get(kind) or {}) == config


# The id Notion gives the title property of every data source. Taken to be matched
# exactly, so another case of it (`Title`) is a name like any other and is not refused;
# not checked against Notion.
_TITLE_ID = "title"


def check_new_key(change: Mapping[str, Any], props: Mapping[str, dict]) -> None:
    """Refused where an add_property names its property by a key Notion reads as
    the id of one the schema holds: the PATCH would change that one instead. The
    title property's id is `title`, whatever its name."""
    name = change.get("name")
    if change.get("op") != "add_property" or not isinstance(name, str):
        return
    held = next((n for n, p in props.items() if p.get("id") == name), None)
    if held is None and name != _TITLE_ID:
        return
    meant = "the title property" if name == _TITLE_ID else repr(held)
    raise Refused(
        "invalid_value",
        f"add_property {name!r}: Notion reads {name!r} as the id of {meant} and would "
        "change that one; give the new property another name",
    )


def pointed(config: Any) -> dict[str, Any] | None:
    """The config of a relation, of a request or of a row of the journal, as it goes to Notion:
    what it points at named by the id as the API spells it, however it is spelled there
    (`canonical_id`), so the level on the target (`two_way_targets`) is that of what Notion
    changes, and the schema read after holds the same. None where it names nothing: no text, or
    one that is no id, with a blank or a character with no sign beside it too."""
    target = config.get("data_source_id") if isinstance(config, dict) else None
    named = canonical_id(target) if isinstance(target, str) else None
    return None if named is None else {**config, "data_source_id": named}


def relation_config(name: str, config: Any) -> dict[str, Any]:
    """The config a request gives relation `name`, as it goes to Notion (`pointed`). Refused
    `invalid_value` where it is no object, has a key other than its own, a target or a mode
    that is no text, or no target: wherever a request gives one, a new database's too. Notion
    takes no relation without a target, one that has it already neither (seen live)."""
    if not isinstance(config, dict):
        raise Refused("invalid_value", f"config of relation {name} must be an object")
    if unknown := sorted(set(config) - set(_RELATION_KEYS)):
        raise Refused(
            "invalid_value",
            f"config of relation {name} takes {', '.join(_RELATION_KEYS)}, not "
            f"{', '.join(unknown)}: a relation is pointed by data_source_id",
        )
    for key in ("data_source_id", "type"):
        if not isinstance(config.get(key, ""), str):
            raise Refused("invalid_value", f"{key} in the config of relation {name} must be text")
    taken = pointed(config)
    if taken is None:
        raise Refused(
            "invalid_value",
            f"config of relation {name} names no target: a relation is pointed by "
            "data_source_id, the id of a data source, one that keeps its target too",
        )
    return taken


# Seen live: such a name is given with a number after it, "Amount 1", in any order of the
# changes, and a new property under the name of one renamed in the same request is refused.
_TAKEN = ("Notion tells whether a name is taken by the schema before the call: one that another "
          "change of this call frees is free from the next call on, so free it in a call of its "
          "own first")


def _give(name: str, given: set[str]) -> None:
    """Notes that a change gives `name`, which no other property of the schema holds: refused
    where another change of the call gave it."""
    if name in given:
        raise Refused("invalid_value", f"{name!r} is given twice in this call: a property has a "
                                       "name of its own")
    given.add(name)


def _plan_add(plan: Plan, change: dict, props: Mapping[str, dict], given: set[str]) -> None:
    name, kind, config = change.get("name"), change.get("type"), change.get("config")
    if not isinstance(name, str) or not name.strip():
        raise Refused("invalid_value", "add_property takes a name")
    if not isinstance(kind, str) or not kind:
        raise Refused("invalid_value", f"add_property {name!r} takes a type")
    if config is not None and not isinstance(config, dict):
        raise Refused("invalid_value", f"config of {name!r} must be an object")
    if kind in _NOT_MADE:
        raise Refused(
            "invalid_value",
            f"a {kind} property is not made through the API",
        )
    if kind == "relation":
        config = relation_config(name, config or {})
    if name in props:
        raise Refused(
            "invalid_value",
            f"{name!r} is already a property: changing its type is change_type in "
            f"update_schema_destructive. {_TAKEN}",
        )
    _give(name, given)
    plan.props()[name] = {kind: config or {}}
    plan.changes.append({"op": "add_property", "name": name})
    plan.checks.append(
        lambda s: (s.get("properties") or {}).get(name, {}).get("type") == kind
    )


def _plan_rename(plan: Plan, name: str, prop: dict, change: dict, props: Mapping[str, dict],
                 given: set[str]) -> None:
    new = change.get("name")
    if not isinstance(new, str) or not new.strip():
        raise Refused("invalid_value", f"rename_property of {name} takes the new name")
    if new in props and new != name:
        raise Refused("invalid_value", f"{new!r} is already a property. {_TAKEN}")
    _give(new, given)
    plan.props()[prop["id"]] = {"name": new}
    plan.checks.append(_named(prop["id"], new))


def _plan_config(plan: Plan, name: str, prop: dict, config: Any, *,
                 destructive: bool) -> None:
    kind = prop["type"]
    if not isinstance(config, dict):
        raise Refused("invalid_value", f"config of {name} must be an object")
    if kind in OPTION_KINDS and "options" in config:
        raise Refused(
            "invalid_value",
            f"options of {name} are added by add_options: a list of options written "
            "here removes every option it leaves out",
        )
    if kind == "relation":
        config = relation_config(name, config)
    held = prop.get("relation") or {}
    elsewhere = kind == "relation" and (
        config["data_source_id"] != held.get("data_source_id")
        or any(mode != held.get("type") for mode in _relation_modes(config))
    )
    if elsewhere and not destructive:
        raise Refused(
            "invalid_value",
            f"{name} is a relation: pointing it elsewhere, or a two-way relation into "
            f"one way, loses its values or its other side: it is set_config of "
            "update_schema_destructive, which a person confirms",
        )
    if destructive and not elsewhere:
        raise Refused(
            "invalid_value",
            f"set_config of {name} loses nothing: it is a change of update_schema, not of "
            "update_schema_destructive (which takes only a relation pointed elsewhere)",
        )
    plan.props()[prop["id"]] = {kind: config}
    plan.checks.append(lambda s: all(
        ((by_id(s, prop["id"]) or {}).get(kind) or {}).get(k) == v for k, v in config.items()
    ))


def two_way(config: Mapping[str, Any]) -> bool:
    """A relation is two-way unless its config says one-way."""
    modes = _relation_modes(config)
    return not (modes & {"single_property"} and not modes & {"dual_property"})


def two_way_targets(props: Mapping[str, Any], live: Mapping[str, Any] | None) -> set[str]:
    """The data sources whose schema the PATCH of a schema's `props` changes through
    two-way relations, where Notion keeps the property of their other side: the
    target of each two-way relation it asks for, and the target a two-way relation
    of `live` (the schema read) leaves — pointed elsewhere, made one-way, deleted or
    made another type. Each relation asked for names its target (`pointed`)."""
    targets: set[str] = set()
    for key, value in props.items():
        held = ((by_id(live, key) or {}) if live is not None else {}).get("relation")
        was = held.get("data_source_id") if isinstance(held, dict) and two_way(held) else None
        config = value.get("relation") if isinstance(value, dict) else None
        if isinstance(config, dict):
            target = config.get("data_source_id")
            both_ways = two_way(config)
            if both_ways and isinstance(target, str):
                targets.add(target)
            if isinstance(was, str) and not (
                both_ways and isinstance(target, str) and bare(target) == bare(was)
            ):
                targets.add(was)
        elif isinstance(was, str) and (value is None or set(value) - {"name"}):
            # Deleted, or made another type; a rename keeps its other side.
            targets.add(was)
    return targets


def _relation_modes(config: Mapping[str, Any]) -> set[Any]:
    """The modes a relation config asks for: its `type`, and the shape it
    gives — single_property or dual_property, for `type` is not required."""
    modes = {key for key in ("single_property", "dual_property") if key in config}
    if "type" in config:
        modes.add(config["type"])
    return modes


def _option_kind(name: str, prop: dict) -> str:
    kind = prop["type"]
    if kind not in OPTION_KINDS:
        raise Refused(
            "invalid_value",
            f"{name} is {kind}: options are of select, multi_select and status",
        )
    return kind


def _held_option(name: str, held: list[dict], ref: Any) -> dict:
    """The option of `held` that `ref` names: its id, or its name as Notion
    matches it."""
    for option in held:
        if ref == option["id"] or (
            isinstance(ref, str) and option_key(ref) == option_key(option["name"])
        ):
            return option
    known = ", ".join(o["name"] for o in held)
    raise Refused("unknown_option", f"{name} has no option {ref!r}; known: {known or 'none'}")


def _group_of(config: Mapping[str, Any], option_id: str) -> str | None:
    """The name of the group of a status that holds the option."""
    return next((g.get("name") for g in config.get("groups") or []
                 if option_id in (g.get("option_ids") or [])), None)


def _shown_option(config: Mapping[str, Any], option_id: str) -> dict | None:
    """The option as read, by id, with `group` the name of its group where one holds it (a
    status)."""
    for option in config.get("options") or []:
        if option.get("id") == option_id:
            shown = {k: option.get(k) for k in ("color", "description")}
            group = _group_of(config, option_id)
            return shown if group is None else {**shown, "group": group}
    return None


def _same_option(asked: Mapping[str, Any], shown: Mapping[str, Any] | None) -> bool:
    """Whether an option as read holds the colour, description and group asked."""
    if shown is None:
        return False
    for key, value in asked.items():
        now = shown.get(key)
        if key == "group":  # a group is matched by name, as an option is
            if not isinstance(now, str) or option_key(now) != option_key(value):
                return False
        elif now != value:
            return False
    return True


def _plan_update_options(plan: Plan, name: str, prop: dict, options: Any) -> None:
    """The colour, description and group of options the property holds: the
    complete list, the others by id. A name is how an option is found, not
    changed — a rename is api_unsupported."""
    kind = _option_kind(name, prop)
    changed = {"color", "description"} | ({"group"} if kind == "status" else set())
    if not isinstance(options, list) or not options or not all(
        isinstance(o, dict) and ("id" in o or "name" in o) and set(o) - {"id", "name"}
        and set(o) <= changed | {"id", "name"} and isinstance(o.get("id", ""), str)
        for o in options
    ):
        raise Refused(
            "invalid_value",
            f"options of {name} must be a list of {{id or name, "
            f"{', '.join(sorted(changed))}}}: an option found by its id or name, and "
            "at least one of the rest",
        )
    held = (prop.get(kind) or {}).get("options") or []
    asked: dict[str, dict] = {}
    for option in options:
        found = _held_option(name, held, option.get("id", option.get("name")))
        if found["id"] in asked:
            raise Refused("invalid_value", f"option {found['name']!r} of {name} is given twice")
        asked[found["id"]] = {k: v for k, v in option.items() if k in changed}
    _write_options(plan, prop["id"], kind, held, asked)
    plan.changes[-1]["options"] = list(asked)


def _write_options(plan: Plan, pid: str, kind: str, held: list[dict],
                   changes: Mapping[str, Mapping[str, Any]]) -> None:
    """The complete list of the options `held`, those of `changes` (by id) with
    what it gives, and the check that each of them reads so."""
    plan.props()[pid] = {kind: {"options": [
        {"id": o["id"], **changes.get(o["id"], {})} for o in held
    ]}}
    plan.checks.append(lambda s: all(
        _same_option(a, _shown_option((by_id(s, pid) or {}).get(kind) or {}, i))
        for i, a in changes.items()
    ))


def _plan_remove_options(plan: Plan, name: str, prop: dict, options: Any) -> None:
    """Options taken away: the complete list without them. Notion takes an
    option left out of the list as removed."""
    kind = _option_kind(name, prop)
    if not isinstance(options, list) or not options or not all(
        isinstance(o, str) and o.strip() for o in options
    ):
        raise Refused("invalid_value", f"options of {name} must be a list of names or ids")
    held = (prop.get(kind) or {}).get("options") or []
    gone = {_held_option(name, held, ref)["id"] for ref in options}
    plan.changes[-1]["options"] = sorted(gone)
    plan.props()[prop["id"]] = {kind: {"options": [
        {"id": o["id"]} for o in held if o["id"] not in gone
    ]}}
    plan.checks.append(lambda s: not gone & {
        o.get("id") for o in (((by_id(s, prop["id"]) or {}).get(kind) or {}).get("options") or [])
    })


def _plan_options(plan: Plan, name: str, prop: dict, options: Any) -> None:
    kind = _option_kind(name, prop)
    allowed = {"name", "color", "description"} | ({"group"} if kind == "status" else set())
    if not isinstance(options, list) or not options or not all(
        isinstance(o, dict) and isinstance(o.get("name"), str) and o["name"].strip()
        and set(o) <= allowed
        for o in options
    ):
        raise Refused(
            "invalid_value",
            f"options of {name} must be a list of {{{', '.join(sorted(allowed))}}} "
            "with a name",
        )
    held = (prop.get(kind) or {}).get("options") or []
    taken = {option_key(o["name"]) for o in held}
    for option in options:
        key = option_key(option["name"])
        if key in taken:
            raise Refused("invalid_value", f"{option['name']!r} is already an option of {name}")
        taken.add(key)
    if len(taken) > OPTIONS_MAX:
        raise Refused(
            "invalid_value",
            f"{name} would hold {len(taken)} options; Notion takes at most {OPTIONS_MAX}",
        )
    # The complete list: an option left out would be removed.
    plan.props()[prop["id"]] = {kind: {"options": [{"id": o["id"]} for o in held] + options}}
    wanted = {option_key(o["name"]) for o in options}
    plan.checks.append(lambda s: wanted <= {
        option_key(o["name"])
        for o in (((by_id(s, prop["id"]) or {}).get(kind) or {}).get("options") or [])
    })


def _plan_type(plan: Plan, name: str, prop: dict, change: dict) -> None:
    kind, config = change.get("type"), change.get("config")
    if not isinstance(kind, str) or not kind:
        raise Refused("invalid_value", f"change_type of {name} takes the new type")
    if config is not None and not isinstance(config, dict):
        raise Refused("invalid_value", f"config of {name} must be an object")
    if kind in _NOT_MADE:
        raise Refused("invalid_value", f"a {kind} property is not made through the API")
    if kind == prop["type"]:
        raise Refused("invalid_value", f"{name} is {kind} already: set_config changes it")
    if kind == "relation":
        config = relation_config(name, config or {})
    plan.props()[prop["id"]] = {kind: config or {}}
    plan.checks.append(lambda s: (by_id(s, prop["id"]) or {}).get("type") == kind)


def page_level(source: Mapping[str, Any], key: str) -> Any:
    """The title or the icon (`key`) of a data source as read, in the form a row keeps
    it from before a write."""
    return strip_file(source.get(key)) if key == "icon" else source.get(key) or []


def check_title(title: Any) -> str:
    """The title a request gives a database or its collection; Refused where that leaves it
    none. Notion takes an empty one, and from the answer on calls the database `New database`
    (seen live): what was sent is then not what is read, and a write whose answer was lost
    could not be told to have landed."""
    if not isinstance(title, str) or not as_compared(title):
        raise Refused("invalid_value", "title must be the name of the database: a text, and not "
                                       "an empty one")
    return title


def _plan_page_level(plan: Plan, op: str, change: dict, live: dict) -> None:
    if op == "set_title":
        title = check_title(change.get("title"))
        plan.body["title"] = rich_text("title", title)
        plan.cut += left_out(op, line_breaks(title))
        plan.before["title"] = page_level(live, "title")
        plan.checks.append(_titled(plan.body["title"]))
    else:
        icon = change.get("icon")
        written = None if icon is None else emoji_icon(icon)
        plan.body["icon"] = written
        plan.before["icon"] = page_level(live, "icon")
        plan.checks.append(_with_icon(written))
    plan.changes.append({"op": op})


def says_changes(after: Mapping[str, Any]) -> bool:
    """Whether what the row of a schema change holds from after it says what it changed: one
    change or more, each as `Plan.changes` holds it. A revert goes by nothing else of it
    (`plan_back`)."""
    changes = after.get("changes")
    return isinstance(changes, list) and bool(changes) and all(map(_is_change, changes))


def _is_change(change: Any) -> bool:
    op = change.get("op") if isinstance(change, dict) else None
    takes = {**_SAFE, **_DESTRUCTIVE}.get(op) if isinstance(op, str) else None
    if takes is None or ("property" in takes and not isinstance(change.get("property"), str)):
        return False
    options = change.get("options")
    return options is None or each(options, lambda one: isinstance(one, str))


def held_properties(held: Mapping[str, Any]) -> dict[str, dict]:
    """The properties a row of a schema change holds by id, from before it or from after,
    that can be read: each an object with a name and a type, the options and the groups of one
    that has them, where they are said, a list of them, each with an id and a name, its colour
    and its description, where they are said, a text, the options of a group, where they are
    said, a list of ids, and the mode of a relation, where it is said, a text, with an object
    for what it holds of each. A spoiled one is not held."""
    props = held.get("properties")
    return {pid: prop for pid, prop in props.items() if _is_property(prop)} \
        if isinstance(props, dict) else {}


def _is_property(prop: Any) -> bool:
    if not _named_by(prop, "name", "type"):
        return False
    config = prop.get(prop["type"])
    if prop["type"] == "relation" and isinstance(config, dict):
        return text_or_none(config.get("type")) and all(
            isinstance(config.get(mode), dict | None)
            for mode in ("single_property", "dual_property"))
    if prop["type"] not in OPTION_KINDS or config is None:
        return True
    return isinstance(config, dict) and all(
        listed is None or each(listed, _is_choice)
        for listed in (config.get("options"), config.get("groups"))
    ) and all(ids is None or each(ids, lambda one: isinstance(one, str))
              for ids in (group.get("option_ids") for group in config.get("groups") or []))


def _is_choice(held: Any) -> bool:
    """Whether `held` is an option, or a group of a status."""
    return _named_by(held, "id", "name") and all(
        text_or_none(held.get(key)) for key in ("color", "description"))


def _named_by(held: Any, *keys: str) -> bool:
    return isinstance(held, dict) and all(isinstance(held.get(key), str) for key in keys)


def plan_back(after: dict, before: dict, live: dict) -> Plan:
    """The PATCH that puts back what a schema change's row holds from before it:
    each name, configuration, the title and the icon it changed. The title and the
    icon are in no hash: the caller compares them with what the change left
    (`after`) first, and refuses a row that does not say what it changed (`says_changes`)."""
    plan = Plan()
    held_before = held_properties(before)
    for change in after["changes"]:
        op = change["op"]
        if op in ("set_title", "set_icon"):
            key = "title" if op == "set_title" else "icon"
            raw = before.get(key)
            plan.before[key] = page_level(live, key)
            if key == "title":
                plan.body["title"] = restore("title", "title", {"type": "title", "title": raw}).api
                plan.checks.append(_titled(plan.body["title"]))
            else:
                plan.body["icon"] = raw
                plan.checks.append(_with_icon(raw))
            plan.changes.append({"op": op})
            continue
        pid = change["property"]
        old = held_before.get(pid)
        now = by_id(live, pid)
        if old is None or now is None:
            raise Refused("invalid_value", f"the journal holds no property {pid} to put back")
        plan.before["properties"][pid] = now
        plan.changes.append({"op": op, "property": pid})
        if op == "rename_property":
            taken = (live.get("properties") or {}).get(old["name"])
            if taken is not None and taken.get("id") != pid:
                raise Refused(
                    "invalid_value",
                    f"{now['name']!r} was {old['name']!r} before that write, and another "
                    f"property, id {taken.get('id')}, is named {old['name']!r} now: nothing is "
                    f"put back. Give that one another name, then {now['name']!r} its old one, "
                    "by rename_property of update_schema, each in a call of its own",
                )
            plan.props()[pid] = {"name": old["name"]}
            plan.checks.append(_named(pid, old["name"]))
        elif op == "update_options":
            _plan_options_back(plan, pid, old, now, change.get("options"))
        else:  # set_config
            kind = old["type"]
            config = pointed(old.get(kind)) if kind == "relation" else old.get(kind)
            if not isinstance(config, dict):
                what = "target of relation" if kind == "relation" else "configuration of"
                then = "point it" if kind == "relation" else "write it"
                raise Refused("invalid_value", f"the journal holds no {what} "
                              f"{now['name']!r} to put back: {then} by set_config")
            plan.props()[pid] = {kind: config}
            plan.checks.append(_configured(pid, kind, config))
    return plan


def _plan_options_back(plan: Plan, pid: str, old: dict, now: dict,
                       ids: list[str] | None) -> None:
    """The colour, description and group the options of an update_options (`ids`) held
    before it; the other options held now, by id. The row of a revert named none in the
    versions before (None): those that hold something else now, for the schema is the one
    that revert left, by its hash."""
    kind = old["type"]
    was, held = old.get(kind) or {}, (now.get(kind) or {}).get("options") or []
    back: dict[str, dict] = {}
    if ids is None:
        ids = [o["id"] for o in held
               if _shown_option(was, o["id"]) not in (None, _shown_option(now[kind], o["id"]))]
        if not ids:
            raise Refused("invalid_value", f"the options of {old['name']} hold what they held "
                          "before that write: nothing to put back")
    for option_id in ids:
        shown = _shown_option(was, option_id)
        if shown is None or not any(o.get("id") == option_id for o in held):
            raise Refused("invalid_value", f"option {option_id} is not held now: nothing to put back")
        if "group" not in shown and "group" in (_shown_option(now[kind], option_id) or {}):
            raise Refused("invalid_value", f"the journal holds no group of option {option_id} to "
                          "put back: write what it should be by update_options")
        back[option_id] = shown
    plan.changes[-1]["options"] = list(back)
    _write_options(plan, pid, kind, held, back)
