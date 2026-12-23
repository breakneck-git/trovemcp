"""Sync, host and source settings read from trove.toml.

Every id and name here is invented.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest

from trove import settings
from trove.errors import ConfigInvalid, UnknownCollection

EXAMPLE_TOML = Path(__file__).resolve().parent.parent / "trove.example.toml"

HOSTS = """
[hosts.example-replica]
role = "replica"
db_path = "/tmp/trove-test-example-replica.db"
incremental_interval_s = 30
integration = "test-sync-example-replica"

[hosts.example-host]
role = "primary"
db_path = "/tmp/trove-test-example-host.db"
incremental_interval_s = 120
integration = "test-sync"
token_env = "TEST_NOTION_TOKEN"
"""
ONE_HOST = HOSTS.split("[hosts.example-host]")[0]

SOURCES = """
[[sources]]
name = "loans"
data_source_id = "00000000-0000-4000-8000-0000000000e1"
archived_fields = []
archived_rollup = "p_rollup"
status_field = "p_done"
closed_status = ["Done", "Cancelled"]

[sources.date_fields]
p_deadline = "start"
p_created = ""

[sources.relations]
p_member = "members"

[[sources]]
name = "members"
data_source_id = "00000000-0000-4000-8000-0000000000e2"
archived_fields = ["p_archived", "p_archive"]
"""


def write(tmp_path: Path, *parts: str) -> Path:
    path = tmp_path / "trove.toml"
    path.write_text("\n".join(parts), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("TROVE_HOST", "TROVE_DB", "TROVE_NOTION_TOKEN", "TEST_NOTION_TOKEN"):
        monkeypatch.delenv(name, raising=False)


def test_defaults_match_spec() -> None:
    sync = settings.SyncSettings()
    assert sync.full_interval_s == 900
    assert sync.overlap_s == 120
    assert sync.reverse_reread_max == 25
    assert sync.backoff_floor_s == 120
    assert sync.backoff_cap_s == 480
    assert sync.backoff_recover_s == 600
    assert sync.timezone == "+00:00"
    assert sync.stale_after_minutes == 20
    assert sync.runs_keep_days == 7
    # The journal of writes is kept whole unless the file limits it.
    assert sync.writes_keep_days is None
    assert sync.gone_check_max == 25
    assert sync.relation_page_limit == 25
    assert sync.rps == 3.0
    assert sync.notion_version == "2026-03-11"


def test_host_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write(tmp_path, HOSTS, SOURCES)
    monkeypatch.setenv("TROVE_HOST", "example-host")
    loaded = settings.load_settings(path)
    assert loaded.host.name == "example-host"
    assert loaded.host.role == "primary"
    assert loaded.host.incremental_interval_s == 120
    assert loaded.host.integration == "test-sync"
    assert loaded.host.token_env == "TEST_NOTION_TOKEN"
    assert loaded.sync == settings.SyncSettings()
    assert [s.name for s in loaded.sources] == ["loans", "members"]


def test_host_argument_wins_and_token_env_defaults(tmp_path: Path) -> None:
    path = write(tmp_path, HOSTS, SOURCES)
    loaded = settings.load_settings(path, host="example-replica")
    assert loaded.host.role == "replica"
    assert loaded.host.token_env == "TROVE_NOTION_TOKEN"


def test_missing_host_names_the_variable(tmp_path: Path) -> None:
    path = write(tmp_path, HOSTS, SOURCES)
    with pytest.raises(ConfigInvalid, match="TROVE_HOST"):
        settings.load_settings(path)


@pytest.mark.parametrize("env", [None, ""], ids=["unset", "empty"])
def test_the_only_host_needs_no_choosing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: str | None
) -> None:
    if env is not None:
        monkeypatch.setenv("TROVE_HOST", env)
    loaded = settings.load_settings(write(tmp_path, ONE_HOST, SOURCES))
    assert loaded.host.name == "example-replica"


def test_a_host_named_wrong_is_refused_though_there_is_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TROVE_HOST", "nowhere")
    with pytest.raises(ConfigInvalid, match="no host 'nowhere'.*available: example-replica"):
        settings.load_settings(write(tmp_path, ONE_HOST, SOURCES))


def test_unknown_host_names_it(tmp_path: Path) -> None:
    path = write(tmp_path, HOSTS, SOURCES)
    with pytest.raises(ConfigInvalid) as caught:
        settings.load_settings(path, host="nowhere")
    assert "nowhere" in str(caught.value)
    assert "example-replica" in str(caught.value) and "example-host" in str(caught.value)


def test_no_archived_fields_is_the_same_as_an_empty_list(tmp_path: Path) -> None:
    key = 'archived_fields = ["p_archived", "p_archive"]\n'
    empty = settings.load_settings(
        write(tmp_path, ONE_HOST, SOURCES.replace(key, "archived_fields = []\n")))
    absent = settings.load_settings(write(tmp_path, ONE_HOST, SOURCES.replace(key, "")))

    assert absent.source("members").archived_fields == ()
    assert absent == empty


def test_empty_archived_fields_means_none(tmp_path: Path) -> None:
    path = write(tmp_path, HOSTS, SOURCES)
    loaded = settings.load_settings(path, host="example-replica")
    assert loaded.source("loans").archived_fields == ()
    assert loaded.source("members").archived_fields == ("p_archived", "p_archive")


def test_source_fields_are_read(tmp_path: Path) -> None:
    path = write(tmp_path, HOSTS, SOURCES)
    loans = settings.load_settings(path, host="example-replica").source("loans")
    assert loans.data_source_id == "00000000-0000-4000-8000-0000000000e1"
    assert loans.coverage == "full"
    assert loans.window_field is None
    assert loans.archived_rollup == "p_rollup"
    assert loans.status_field == "p_done"
    assert loans.closed_status == ("Done", "Cancelled")
    assert dict(loans.date_fields) == {"p_deadline": "start", "p_created": ""}
    assert dict(loans.relations) == {"p_member": "members"}


def log_source(*lines: str, name: str = "example_log", n: int = 3) -> str:
    """A [[sources]] entry with `lines` added to what every source must have."""
    return "\n".join([
        "", "[[sources]]", f'name = "{name}"',
        f'data_source_id = "00000000-0000-4000-8000-0000000000e{n}"',
        "archived_fields = []", *lines, "",
    ])


def test_a_source_is_kept_whole_unless_it_names_a_window(tmp_path: Path) -> None:
    loaded = settings.load_settings(write(tmp_path, HOSTS, log_source()), host="example-replica")
    log = loaded.source("example_log")
    assert (log.coverage, log.window_field, log.window_days) == ("full", None, None)


def test_window_field_and_window_days_make_a_window_of_each_source(tmp_path: Path) -> None:
    path = write(
        tmp_path, HOSTS,
        log_source('window_field = "exStart"', "window_days = 90"),
        log_source('window_field = "exSeen"', "window_days = 1", name="example_visits", n=4),
    )
    loaded = settings.load_settings(path, host="example-replica")
    log, visits = loaded.source("example_log"), loaded.source("example_visits")
    assert (log.coverage, log.window_field, log.window_days) == ("window", "exStart", 90)
    assert (visits.coverage, visits.window_field, visits.window_days) == ("window", "exSeen", 1)


@pytest.mark.parametrize(("given", "missing"), [
    ('window_field = "exStart"', "window_days"),
    ("window_days = 90", "window_field"),
])
def test_half_a_window_is_refused_naming_the_other_half(
    tmp_path: Path, given: str, missing: str
) -> None:
    message = load_error(write(tmp_path, HOSTS, log_source(given)))
    assert "source 'example_log'" in message and f"no {missing}" in message
    # Both ways out: finish the window, or keep the database whole.
    assert f"add {missing}" in message
    assert f"delete {given.split(' =')[0]}" in message


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "true", '"30"', "36501"])
def test_window_days_must_be_a_whole_number_in_range(tmp_path: Path, value: str) -> None:
    # 0 or less would cut every dated row; a start before the year 1 is no date, and
    # would fail the passes of the other sources too.
    path = write(tmp_path, HOSTS, log_source('window_field = "exStart"', f"window_days = {value}"))
    message = load_error(path)
    assert "source 'example_log' window_days must be a whole number from 1 to 36500" in message
    assert "to keep the whole database, set neither window_days nor window_field" in message


def test_window_days_may_reach_back_a_hundred_years(tmp_path: Path) -> None:
    path = write(tmp_path, HOSTS, log_source('window_field = "exStart"', "window_days = 36500"))
    loaded = settings.load_settings(path, host="example-replica")
    assert loaded.source("example_log").window_days == 36500


# -- the keys of 0.2.2: refused, with what the source held and what to write ---


def test_a_window_of_0_2_2_without_days_says_it_was_7(tmp_path: Path) -> None:
    message = load_error(write(
        tmp_path, HOSTS, log_source('coverage = "window"', 'window_field = "exStart"')
    ))
    assert "source 'example_log': coverage is not a key any more" in message
    assert "kept for the last 7 days" in message and "put window_days = 7" in message
    # The key may be gone already, deleted for a source changed before this one:
    # 7 alone would then narrow the window without a word.
    assert "unless [sync] window_days, if you have deleted it, said another number" in message
    assert "To keep the whole database, delete coverage and window_field" in message


def test_a_window_of_0_2_2_with_days_says_how_many(tmp_path: Path) -> None:
    message = load_error(write(
        tmp_path, "[sync]\nwindow_days = 30\n", HOSTS,
        log_source('coverage = "window"', 'window_field = "exStart"'),
    ))
    assert "source 'example_log'" in message
    assert "kept for the last 30 days" in message and "put window_days = 30" in message
    assert "Delete window_days from [sync]" in message
    assert " 7 " not in message and "unless" not in message


def test_a_window_of_0_2_2_past_the_ceiling_is_offered_the_ceiling(tmp_path: Path) -> None:
    message = load_error(write(
        tmp_path, "[sync]\nwindow_days = 40000\n", HOSTS,
        log_source('coverage = "window"', 'window_field = "exStart"'),
    ))
    assert "kept for the last 40000 days" in message and "put window_days = 36500" in message


def test_every_window_of_0_2_2_is_named_at_once(tmp_path: Path) -> None:
    """One at a time, the second would be told 7 once [sync] window_days is deleted,
    as the first message asks."""
    message = load_error(write(
        tmp_path, "[sync]\nwindow_days = 30\n", HOSTS,
        log_source('coverage = "window"', 'window_field = "exStart"'),
        log_source('coverage = "window"', 'window_field = "exSeen"', name="example_visits", n=4),
    ))
    assert "'example_log', 'example_visits'" in message and "window_days = 30" in message


def test_sync_window_days_without_a_window_is_refused(tmp_path: Path) -> None:
    message = load_error(write(tmp_path, "[sync]\nwindow_days = 30\n", HOSTS, SOURCES))
    assert "[sync] window_days is not a key any more" in message
    assert "Delete it" in message


@pytest.mark.parametrize(("lines", "leave"), [
    (['coverage = "full"'], "Delete coverage from 'example_log'."),
    (['coverage = "full"', 'window_field = "exStart"'],
     "Delete coverage and window_field from 'example_log'."),
])
def test_full_coverage_of_0_2_2_is_refused(
    tmp_path: Path, lines: list[str], leave: str
) -> None:
    message = load_error(write(tmp_path, HOSTS, log_source(*lines)))
    assert "source 'example_log': coverage is not a key any more" in message
    assert leave in message


def test_every_full_coverage_of_0_2_2_is_named_at_once(tmp_path: Path) -> None:
    message = load_error(write(
        tmp_path, HOSTS, log_source('coverage = "full"'),
        log_source('coverage = "full"', 'window_field = "exSeen"', name="example_visits", n=4),
    ))
    assert "sources 'example_log', 'example_visits': coverage is not a key any more" in message
    assert ("Delete coverage from 'example_log'; "
            "coverage and window_field from 'example_visits'.") in message


def test_coverage_left_beside_a_whole_window_is_the_only_key_to_delete(tmp_path: Path) -> None:
    """A file half way through the change: its own days stand, 7 is not offered."""
    message = load_error(write(tmp_path, HOSTS, log_source(
        'coverage = "window"', 'window_field = "exStart"', "window_days = 90")))
    assert "coverage is not a key any more" in message
    assert "Delete coverage from 'example_log'." in message
    assert "7" not in message.split("not usable:")[1]


def test_a_window_field_alone_of_0_2_2_says_it_did_nothing(tmp_path: Path) -> None:
    message = load_error(write(tmp_path, HOSTS, log_source('window_field = "exStart"')))
    assert "source 'example_log' has window_field but no window_days" in message
    assert "0.2.2 kept such a source whole" in message


def test_a_config_of_0_2_2_without_a_window_loads_as_it_was(tmp_path: Path) -> None:
    loaded = settings.load_settings(write(tmp_path, HOSTS, SOURCES), host="example-replica")
    assert [s.coverage for s in loaded.sources] == ["full", "full"]


@pytest.mark.parametrize("spelling", [":UPp", "%3AUPp", "%3aUPp"])
def test_property_ids_take_the_api_form(tmp_path: Path, spelling: str) -> None:
    # The API sends ids percent-encoded; trove.toml may hold them decoded.
    sources = f"""
[[sources]]
name = "log"
data_source_id = "00000000-0000-4000-8000-0000000000e3"
window_field = "{spelling}"
window_days = 7
archived_fields = ["{spelling}"]
archived_rollup = "{spelling}"
status_field = "{spelling}"

[sources.date_fields]
"{spelling}" = "start"

[sources.relations]
"{spelling}" = "log"
"""
    log = settings.load_settings(write(tmp_path, HOSTS, sources), host="example-replica").source("log")
    assert log.window_field == "%3AUPp"
    assert log.archived_fields == ("%3AUPp",)
    assert log.archived_rollup == "%3AUPp"
    assert log.status_field == "%3AUPp"
    assert dict(log.date_fields) == {"%3AUPp": "start"}
    assert dict(log.relations) == {"%3AUPp": "log"}


def test_plain_property_ids_stay_as_written(tmp_path: Path) -> None:
    loaded = settings.load_settings(write(tmp_path, HOSTS, SOURCES), host="example-replica")
    loans = loaded.source("loans")
    assert loans.status_field == "p_done"
    assert dict(loans.relations) == {"p_member": "members"}
    assert loaded.source("members").archived_fields == ("p_archived", "p_archive")


def test_a_relation_may_point_at_a_collection_not_in_sources(tmp_path: Path) -> None:
    """[[sources]] are overrides: the target may be a discovered collection."""
    bad = SOURCES.replace('p_member = "members"', 'p_member = "discovered_one"')
    loaded = settings.load_settings(write(tmp_path, HOSTS, bad), host="example-replica")
    assert loaded.source("loans").relations == {"p_member": "discovered_one"}


def test_without_sources_the_settings_load(tmp_path: Path) -> None:
    """No [[sources]]: every data source the integration sees is synced."""
    loaded = settings.load_settings(write(tmp_path, HOSTS), host="example-replica")
    assert loaded.sources == ()
    assert loaded.sync.exclude == ()


def test_exclude_is_read_as_bare_ids(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        '[sync]\nexclude = ["00000000-0000-4000-8000-0000000000F9", "000000000000400080000000000000f8"]\n',
        HOSTS,
    )
    assert settings.load_settings(path, host="example-replica").sync.exclude == (
        "000000000000400080000000000000f9", "000000000000400080000000000000f8",
    )


@pytest.mark.parametrize("value", ['"00000000-0000-4000-8000-0000000000f9"', "[1]", '[""]'])
def test_exclude_must_be_a_list_of_ids(tmp_path: Path, value: str) -> None:
    path = write(tmp_path, f"[sync]\nexclude = {value}\n", HOSTS)
    with pytest.raises(ConfigInvalid, match="exclude"):
        settings.load_settings(path, host="example-replica")


def test_a_source_that_is_also_excluded_is_refused(tmp_path: Path) -> None:
    path = write(
        tmp_path, '[sync]\nexclude = ["000000000000400080000000000000E2"]\n', HOSTS, SOURCES
    )
    with pytest.raises(ConfigInvalid, match="members.*exclude|exclude.*members"):
        settings.load_settings(path, host="example-replica")


def test_broken_toml_is_config_error(tmp_path: Path) -> None:
    path = write(tmp_path, "[hosts.example-replica\nrole =")
    with pytest.raises(ConfigInvalid):
        settings.load_settings(path, host="example-replica")


def test_toml_not_in_utf8_is_config_error(tmp_path: Path) -> None:
    path = tmp_path / "trove.toml"
    path.write_bytes((HOSTS + '\n# r\xe9sum\xe9\n').encode("latin-1"))
    with pytest.raises(ConfigInvalid, match="UTF-8"):
        settings.load_settings(path, host="example-replica")


def test_an_empty_hosts_table_says_it_has_no_host(tmp_path: Path) -> None:
    path = write(tmp_path, "[hosts]\n", SOURCES)
    with pytest.raises(ConfigInvalid, match=r"\[hosts\] has no host") as caught:
        settings.load_settings(path, host="example-replica")
    assert "available: " not in caught.value.reason


@pytest.mark.parametrize("value", ["pages", "loans-db", "00000000-0000-4000-8000-0000000000e"])
def test_a_data_source_id_that_is_no_id_is_refused(tmp_path: Path, value: str) -> None:
    path = write(tmp_path, HOSTS, f'[[sources]]\nname = "loans"\ndata_source_id = "{value}"\n')
    with pytest.raises(ConfigInvalid, match=r"source 'loans' data_source_id .* is no Notion id"):
        settings.load_settings(path, host="example-replica")


def test_an_exclude_that_is_no_id_is_refused_but_pages_is_taken(tmp_path: Path) -> None:
    typo = write(tmp_path, '[sync]\nexclude = ["00000000-0000-4000-8000-0000000000x9"]\n',
                 HOSTS, SOURCES)
    with pytest.raises(ConfigInvalid, match="exclude.*0000000000x9"):
        settings.load_settings(typo, host="example-replica")
    pages = write(tmp_path, '[sync]\nexclude = ["pages"]\n', HOSTS, SOURCES)
    assert settings.load_settings(pages, host="example-replica").sync.exclude == ("pages",)


def test_sync_table_overrides_defaults_and_rejects_typos(tmp_path: Path) -> None:
    path = write(tmp_path, "[sync]\nruns_keep_days = 3\n", HOSTS, SOURCES)
    assert settings.load_settings(path, host="example-replica").sync.runs_keep_days == 3

    path = write(tmp_path, "[sync]\nruns_keep_day = 3\n", HOSTS, SOURCES)
    with pytest.raises(ConfigInvalid, match="runs_keep_day"):
        settings.load_settings(path, host="example-replica")


def test_db_path_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write(tmp_path, HOSTS, SOURCES)
    assert settings.load_settings(path, host="example-replica").host.db_path == Path(
        "/tmp/trove-test-example-replica.db"
    )
    monkeypatch.setenv("TROVE_DB", str(tmp_path / "other.db"))
    assert settings.load_settings(path, host="example-replica").host.db_path == tmp_path / "other.db"


def test_token_is_read_from_the_named_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = settings.load_settings(write(tmp_path, HOSTS, SOURCES), host="example-host").host
    monkeypatch.setenv("TEST_NOTION_TOKEN", "synthetic-value")
    assert settings.token(host) == "synthetic-value"


def test_token_missing_names_variable_not_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = settings.load_settings(write(tmp_path, HOSTS, SOURCES), host="example-host").host
    # A token under another name must not leak into the message.
    monkeypatch.setenv("TROVE_NOTION_TOKEN", "synthetic-other-value")
    with pytest.raises(ConfigInvalid) as caught:
        settings.token(host)
    assert "TEST_NOTION_TOKEN" in str(caught.value)
    assert "synthetic-other-value" not in str(caught.value)


REL_HOST = """
[hosts.example-host]
role = "primary"
db_path = "data/trove.db"
export_dir = "out"
incremental_interval_s = 30
integration = "test-sync"

[write]
socket = "run/write.sock"
profiles = "~/profiles.toml"
"""


@pytest.fixture
def short_dir() -> Iterator[Path]:
    """A folder with a short path: a unix socket path may be at most 103 bytes."""
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        yield Path(name).resolve()


def test_relative_paths_of_the_config_are_read_from_its_folder_not_the_cwd(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path = short_dir
    home = tmp_path / "home"
    folder = home / ".config" / "trove"
    folder.mkdir(parents=True)
    config = folder / "trove.toml"
    config.write_text(REL_HOST, encoding="utf-8")
    elsewhere = tmp_path / "someone-elses-clone"
    elsewhere.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(elsewhere)

    loaded = settings.load_settings(config, host="example-host")

    assert loaded.host.db_path == folder / "data" / "trove.db"
    assert loaded.host.export_dir == folder / "out"
    assert loaded.write is not None
    assert loaded.write.socket == folder / "run" / "write.sock"
    assert loaded.write.profiles == home / "profiles.toml"


def test_a_db_path_from_the_environment_is_taken_as_given_with_the_tilde_expanded(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path = short_dir
    config = write(tmp_path, REL_HOST)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TROVE_DB", "~/mine.db")

    assert settings.load_settings(config, host="example-host").host.db_path == (
        tmp_path / "home" / "mine.db"
    )


def test_example_toml_hosts_parse() -> None:
    """The shipped example names one host, and only that one."""
    laptop = settings.load_settings(EXAMPLE_TOML, host="laptop")
    assert (laptop.host.role, laptop.host.incremental_interval_s) == ("primary", 30)
    assert laptop.host.integration == ""
    # The example keeps the product's defaults: it lists no key it does not change.
    assert laptop.sync == settings.SyncSettings()
    with pytest.raises(ConfigInvalid, match="no host 'example-replica'"):
        settings.load_settings(EXAMPLE_TOML, host="example-replica")


def test_example_toml_sources_parse() -> None:
    """The example's sources: synthetic ids, an archive checkbox, a status that
    closes, and pages outside databases; every database whole."""
    sources = {s.name: s for s in settings.load_settings(EXAMPLE_TOML, host="laptop").sources}
    assert set(sources) == {"example_db", "example_places", "example_log", "pages"}
    ids = [s.data_source_id for n, s in sources.items() if n != "pages"]
    assert len(set(ids)) == 3 and all(i.startswith("00000000-") for i in ids)
    assert len(sources["example_places"].archived_fields) == 1
    assert len(sources["example_db"].archived_fields) == 1
    assert sources["example_db"].archived_rollup is None
    assert sources["example_db"].closed_status == ("Resolved",)
    assert sources["example_log"].relations == {"exSpot": "example_places"}
    # The writeback writes to Notion outside any profile: the example leaves it
    # for the user to switch on.
    assert sources["example_db"].writeback_field is None
    assert all(s.coverage == "full" for s in sources.values())


def test_example_toml_window_works_once_uncommented(tmp_path: Path) -> None:
    text = EXAMPLE_TOML.read_text(encoding="utf-8")
    for line in ('window_field = "exStart"', "window_days = 90"):
        assert text.count(f"\n# {line}") == 1
        text = text.replace(f"\n# {line}", f"\n{line}")
    log = settings.load_settings(write(tmp_path, text), host="laptop").source("example_log")
    assert (log.coverage, log.window_days) == ("window", 90)
    assert log.window_field in log.date_fields


# -- further cases ----------------------------------------------------------


def load_error(path: Path, host: str = "example-replica") -> str:
    with pytest.raises(ConfigInvalid) as caught:
        settings.load_settings(path, host=host)
    return str(caught.value)


@pytest.mark.parametrize(
    ("old", "new", "source", "key"),
    [
        ('archived_fields = ["p_archived", "p_archive"]', 'archived_fields = "p_archived"', "members", "archived_fields"),
        ('closed_status = ["Done", "Cancelled"]', 'closed_status = "Done"', "loans", "closed_status"),
        ('archived_fields = []\narchived_rollup', 'archived_fields = [1]\narchived_rollup', "loans", "archived_fields"),
        ('p_deadline = "start"', 'p_deadline = 5', "loans", "date_fields"),
        ("[sources.date_fields]\np_deadline", "[sources.dates]\np_deadline", "loans", "dates"),
        ('p_member = "members"', 'p_member = ["members"]', "loans", "relations"),
        ('status_field = "p_done"', "status_field = 5", "loans", "status_field"),
        ('archived_rollup = "p_rollup"', "archived_rollup = 5", "loans", "archived_rollup"),
    ],
)
def test_source_values_of_the_wrong_shape_name_source_and_key(
    tmp_path: Path, old: str, new: str, source: str, key: str
) -> None:
    message = load_error(write(tmp_path, HOSTS, SOURCES.replace(old, new)))
    assert source in message and key in message


@pytest.mark.parametrize("kind", ["middle", "Start", "end "])
def test_a_date_read_by_what_no_date_has_is_a_config_error_that_says_what_there_is(
    tmp_path: Path, kind: str
) -> None:
    bad = SOURCES.replace('p_deadline = "start"', f'p_deadline = "{kind}"')

    message = load_error(write(tmp_path, HOSTS, bad))

    assert "loans" in message and "date_fields" in message and "p_deadline" in message
    assert repr(kind) in message and '"start", "end"' in message


@pytest.mark.parametrize("kind", ["start", "end", ""])
def test_each_way_a_date_is_read_is_taken_as_written(tmp_path: Path, kind: str) -> None:
    said = SOURCES.replace('p_deadline = "start"', f'p_deadline = "{kind}"')

    path = write(tmp_path, HOSTS, said)
    loans = settings.load_settings(path, host="example-replica").source("loans")

    assert loans.date_fields["p_deadline"] == kind


def test_date_fields_given_as_a_list_is_a_config_error(tmp_path: Path) -> None:
    bad = SOURCES.replace("[sources.date_fields]\np_deadline = \"start\"\np_created = \"\"\n", "")
    bad = bad.replace('closed_status = ["Done", "Cancelled"]', 'closed_status = ["Done", "Cancelled"]\ndate_fields = ["p_deadline"]')
    message = load_error(write(tmp_path, HOSTS, bad))
    assert "loans" in message and "date_fields" in message


def test_sources_as_a_table_instead_of_an_array(tmp_path: Path) -> None:
    table = '[sources]\nname = "loans"\ndata_source_id = "00000000-0000-4000-8000-0000000000e1"\narchived_fields = []\n'
    assert "[[sources]]" in load_error(write(tmp_path, HOSTS, table))


@pytest.mark.parametrize(
    ("old", "new", "key"),
    [
        ("incremental_interval_s = 30", 'incremental_interval_s = "30"', "incremental_interval_s"),
        ('db_path = "/tmp/trove-test-example-replica.db"', "db_path = 5", "db_path"),
        ('token_env = "TEST_NOTION_TOKEN"', "token_env = 5", "token_env"),
        ('integration = "test-sync-example-replica"', "integration = 5", "integration"),
    ],
)
def test_host_values_of_the_wrong_type_name_host_and_key(
    tmp_path: Path, old: str, new: str, key: str
) -> None:
    host = "example-host" if key == "token_env" else "example-replica"
    message = load_error(write(tmp_path, HOSTS.replace(old, new), SOURCES), host)
    assert host in message and key in message


def test_unknown_key_in_a_host_is_rejected(tmp_path: Path) -> None:
    message = load_error(write(tmp_path, HOSTS.replace("token_env =", "token_evn ="), SOURCES), "example-host")
    assert "token_evn" in message and "example-host" in message


def test_unknown_key_in_a_source_is_rejected(tmp_path: Path) -> None:
    message = load_error(write(tmp_path, HOSTS, SOURCES.replace("status_field =", "status_fild =")))
    assert "status_fild" in message and "loans" in message


def test_token_env_must_be_a_variable_name_and_is_never_echoed(tmp_path: Path) -> None:
    pasted = "secret-pasted-token.value"
    path = write(tmp_path, HOSTS.replace("TEST_NOTION_TOKEN", pasted), SOURCES)
    message = load_error(path, "example-host")
    assert "token_env" in message
    assert pasted not in message


def test_duplicate_source_name_is_rejected(tmp_path: Path) -> None:
    again = (
        '\n[[sources]]\nname = "loans"\n'
        'data_source_id = "00000000-0000-4000-8000-0000000000e9"\narchived_fields = []\n'
    )
    message = load_error(write(tmp_path, HOSTS, SOURCES + again))
    assert "loans" in message


def test_unknown_role_is_rejected(tmp_path: Path) -> None:
    message = load_error(write(tmp_path, HOSTS.replace('"replica"', '"leader"'), SOURCES))
    assert "role" in message and "example-replica" in message


def test_sync_value_of_the_wrong_type_is_rejected(tmp_path: Path) -> None:
    path = write(tmp_path, '[sync]\nruns_keep_days = "seven"\n', HOSTS, SOURCES)
    assert "runs_keep_days" in load_error(path)
    path = write(tmp_path, '[sync]\ntimezone = 7\n', HOSTS, SOURCES)
    assert "timezone" in load_error(path)


@pytest.mark.parametrize("key", ["role", "db_path", "incremental_interval_s"])
def test_host_keys_are_required(tmp_path: Path, key: str) -> None:
    lines = [ln for ln in HOSTS.splitlines() if not ln.startswith(key)]
    message = load_error(write(tmp_path, "\n".join(lines), SOURCES))
    assert key in message


def test_unknown_source_name_lists_the_known_ones(tmp_path: Path) -> None:
    loaded = settings.load_settings(write(tmp_path, HOSTS, SOURCES), host="example-replica")
    with pytest.raises(UnknownCollection) as caught:
        loaded.source("nowhere")
    assert caught.value.available == ["loans", "members"]


def test_empty_token_counts_as_not_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host = settings.load_settings(write(tmp_path, HOSTS, SOURCES), host="example-host").host
    monkeypatch.setenv("TEST_NOTION_TOKEN", "")
    with pytest.raises(ConfigInvalid, match="TEST_NOTION_TOKEN"):
        settings.token(host)


# -- more settings checked at load ------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["7", "", "Z", "+7:00", "+25:00", "07:00", "+07:60", "-03:99",
     "Mars/Olympus", "Europe", "../Europe/Athens", "/etc/localtime"],
)
def test_timezone_must_be_an_offset_or_a_zone_name(tmp_path: Path, value: str) -> None:
    # The window is cut by this zone: a bad one fails at start, not in every pass.
    path = write(tmp_path, f'[sync]\ntimezone = "{value}"\n', HOSTS, SOURCES)
    assert "timezone" in load_error(path)


@pytest.mark.parametrize(
    ("value", "hours"), [("+02:00", 2), ("-03:30", -3.5), ("+00:00", 0)]
)
def test_timezone_offset_is_accepted(tmp_path: Path, value: str, hours: float) -> None:
    path = write(tmp_path, f'[sync]\ntimezone = "{value}"\n', HOSTS, SOURCES)
    loaded = settings.load_settings(path, host="example-replica").sync
    assert loaded.timezone == value
    offset = settings.zone_of(value).utcoffset(None)
    assert offset is not None and offset.total_seconds() == hours * 3600


def test_timezone_name_is_accepted_with_the_offset_of_each_date(tmp_path: Path) -> None:
    path = write(tmp_path, '[sync]\ntimezone = "Europe/Athens"\n', HOSTS, SOURCES)
    loaded = settings.load_settings(path, host="example-replica").sync
    assert loaded.timezone == "Europe/Athens"
    zone = settings.zone_of(loaded.timezone)
    assert datetime(2026, 1, 10, tzinfo=zone).isoformat() == "2026-01-10T00:00:00+02:00"
    assert datetime(2026, 7, 10, tzinfo=zone).isoformat() == "2026-07-10T00:00:00+03:00"


def test_an_unknown_timezone_name_is_refused_with_where_names_come_from(tmp_path: Path) -> None:
    message = load_error(
        write(tmp_path, '[sync]\ntimezone = "Mars/Olympus"\n', HOSTS, SOURCES))
    assert "'Mars/Olympus'" in message
    assert "time zone database" in message and "tzdata" in message


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("%3AUPp", "%3AUPp"),
        ("%3aUPp", "%3AUPp"),
        (":UPp", "%3AUPp"),
        ("p_done", "p_done"),
        # Already encoded: kept as sent, only the hex digits are upper-cased.
        ("%27UPp", "%27UPp"),
        ("%2aUPp", "%2AUPp"),
        ("%3AU'(P)*p!", "%3AU'(P)*p!"),
        # Not encoded: the characters Notion leaves bare stay bare.
        (":U'(P)*p!", "%3AU'(P)*p!"),
        # `-_.~` are bare in encodeURIComponent output and must not be refused.
        ("%3AU-_.~p", "%3AU-_.~p"),
        (":U-_.~p", "%3AU-_.~p"),
    ],
)
def test_an_encoded_property_id_is_not_encoded_again(given: str, expected: str) -> None:
    assert settings._prop_id(given, "status_field", "source 'loans'", "trove.toml") == expected


@pytest.mark.parametrize("given", ["%3AU:p", "100%", "%zz", "%3", "%3AU p", "%3AU/p", "%C3%A9é"])
def test_a_wrongly_encoded_property_id_is_refused(given: str) -> None:
    # A value holding a `%` is taken as copied from the API, so it must be wholly
    # encodeURIComponent output: a stray `:`, a bare `%` or a bad escape matches nothing.
    with pytest.raises(ConfigInvalid) as caught:
        settings._prop_id(given, "status_field", "source 'loans'", "trove.toml")
    message = str(caught.value)
    assert "status_field" in message
    assert "source 'loans'" in message
    assert "trove.toml" in message


@pytest.mark.parametrize(
    ("old", "key"),
    [
        ('status_field = "p_done"', "status_field"),
        ('archived_rollup = "p_rollup"', "archived_rollup"),
        ('p_deadline = "start"', "date_fields"),
        ('archived_fields = []', "archived_fields"),
    ],
)
def test_a_wrongly_encoded_property_id_in_the_file_names_key_and_source(
    tmp_path: Path, old: str, key: str
) -> None:
    bad = {
        'status_field = "p_done"': 'status_field = "%zz"',
        'archived_rollup = "p_rollup"': 'archived_rollup = "100%"',
        'p_deadline = "start"': '"%3AU:p" = "start"',
        'archived_fields = []': 'archived_fields = ["%3AU:p"]',
    }[old]
    path = write(tmp_path, HOSTS, SOURCES.replace(old, bad, 1))
    message = load_error(path)
    assert key in message
    assert "source 'loans'" in message
    assert str(path) in message


# -- stricter values (backlog: settings checks) -------------------------------


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("rps", "0"),
        ("rps", "-1"),
        ("rps", "nan"),
        ("rps", "inf"),
        ("full_interval_s", "0"),
        ("full_interval_s", "-5"),
        ("overlap_s", "-1"),
        ("overlap_s", "0"),
        ("overlap_s", "59.5"),
        ("backoff_floor_s", "0"),
        ("backoff_recover_s", "-1"),
        ("stale_after_minutes", "0"),
        ("reverse_reread_max", "-1"),
        ("reverse_reread_max", "2.5"),
        ("gone_check_max", "-1"),
        ("gone_check_max", "2.5"),
        ("relation_page_limit", "0"),
        ("relation_page_limit", "1.5"),
        ("runs_keep_days", "0"),
        ("runs_keep_days", "1.5"),
        ("writes_keep_days", "0"),
        ("writes_keep_days", "1.5"),
        ("writes_keep_days", '"30"'),
        ("writes_keep_days", "true"),
    ],
)
def test_sync_numbers_must_be_in_range(tmp_path: Path, key: str, value: str) -> None:
    # rps = 0 divides by zero in the client's pacing; a fractional count breaks range().
    message = load_error(write(tmp_path, f"[sync]\n{key} = {value}\n", HOSTS, SOURCES))
    assert f"[sync] {key}" in message


def test_writes_keep_days_is_read_from_the_sync_table(tmp_path: Path) -> None:
    path = write(tmp_path, "[sync]\nwrites_keep_days = 30\n", HOSTS, SOURCES)
    assert settings.load_settings(path, host="example-replica").sync.writes_keep_days == 30


def test_backoff_cap_may_not_be_below_the_floor(tmp_path: Path) -> None:
    path = write(tmp_path, "[sync]\nbackoff_floor_s = 300\nbackoff_cap_s = 100\n", HOSTS, SOURCES)
    message = load_error(path)
    assert "backoff_cap_s" in message and "backoff_floor_s" in message


def test_zero_is_fine_where_it_means_none(tmp_path: Path) -> None:
    path = write(
        tmp_path, "[sync]\nreverse_reread_max = 0\ngone_check_max = 0\n", HOSTS, SOURCES
    )
    sync = settings.load_settings(path, host="example-replica").sync
    assert (sync.reverse_reread_max, sync.gone_check_max) == (0, 0)


def test_the_overlap_is_at_least_the_minute_notion_dates_edits_to(tmp_path: Path) -> None:
    # An edit at 07:00:45 is dated 07:00:00: a bound of 07:00:30 would not list it.
    message = load_error(write(tmp_path, "[sync]\noverlap_s = 30\n", HOSTS, SOURCES))
    assert "[sync] overlap_s must be at least 60" in message
    path = write(tmp_path, "[sync]\noverlap_s = 60\n", HOSTS, SOURCES)
    assert settings.load_settings(path, host="example-replica").sync.overlap_s == 60


@pytest.mark.parametrize("value", ["0", "-15", "nan"])
def test_host_interval_must_be_positive(tmp_path: Path, value: str) -> None:
    hosts = HOSTS.replace("incremental_interval_s = 30", f"incremental_interval_s = {value}")
    message = load_error(write(tmp_path, hosts, SOURCES))
    assert "incremental_interval_s" in message and "example-replica" in message


def test_two_sources_may_not_share_a_data_source_id(tmp_path: Path) -> None:
    same = SOURCES.replace("0000000000e2", "0000000000e1")
    message = load_error(write(tmp_path, HOSTS, same))
    assert "data_source_id" in message
    assert "loans" in message and "members" in message


def test_config_and_sync_compare_ids_by_one_function() -> None:
    # Two copies of the normalisation could drift: a duplicate the config lets
    # through would be one source to the sync.
    from trove.sync import comments, passes, relations, write_area, writes, writes_admin

    for module in (passes, relations, write_area, comments, writes_admin, writes):
        assert module.bare is settings.bare, module.__name__
        assert not hasattr(module, "_bare"), module.__name__
    assert settings.bare("0000-ABcd") == "0000abcd"


def test_a_source_hashes_and_its_mappings_are_read_only(tmp_path: Path) -> None:
    loaded = settings.load_settings(write(tmp_path, HOSTS, SOURCES), host="example-replica")
    assert hash(loaded.source("loans")) == hash(loaded.source("loans"))
    bare = settings.Source(name="x", data_source_id="y")
    assert isinstance(bare.date_fields, type(loaded.source("loans").date_fields))
    assert isinstance(bare.relations, type(loaded.source("loans").relations))
    hash(bare)
    with pytest.raises(TypeError):
        bare.date_fields["a"] = "b"  # type: ignore[index]


def test_a_wrongly_encoded_relations_key_names_relations(tmp_path: Path) -> None:
    path = write(tmp_path, HOSTS, SOURCES.replace("p_member = ", '"%3AU:p" = '))
    message = load_error(path)
    assert "relations" in message and "date_fields" not in message
    assert "source 'loans'" in message


def test_a_wrongly_encoded_window_field_names_window_field(tmp_path: Path) -> None:
    windowed = (
        '[[sources]]\nname = "log"\ndata_source_id = "00000000-0000-4000-8000-0000000000e3"\n'
        'window_field = "%zz"\nwindow_days = 7\narchived_fields = []\n'
    )
    message = load_error(write(tmp_path, HOSTS, windowed))
    assert "window_field" in message and "source 'log'" in message


@pytest.mark.parametrize("table", ["date_fields", "relations"])
def test_two_spellings_of_one_property_id_are_refused(tmp_path: Path, table: str) -> None:
    # `:U` and `%3AU` are one id once normalised; the later would silently win.
    value = '"start"' if table == "date_fields" else '"members"'
    sources = SOURCES.replace(
        f"[sources.{table}]\n", f'[sources.{table}]\n":U" = {value}\n"%3AU" = {value}\n'
    )
    message = load_error(write(tmp_path, HOSTS, sources))
    assert table in message and "source 'loans'" in message and "%3AU" in message


def test_timezone_error_says_what_is_wanted_not_what_it_is_not(tmp_path: Path) -> None:
    message = load_error(write(tmp_path, '[sync]\ntimezone = "+7:00"\n', HOSTS, SOURCES))
    assert "must be an offset such as +02:00 or a zone name such as Europe/Athens" in message


def test_equal_sources_hash_alike_whatever_the_key_order() -> None:
    one = settings.Source(
        name="x", data_source_id="y",
        date_fields={"a": "start", "b": ""}, relations={"c": "p", "d": "q"},
    )
    other = settings.Source(
        name="x", data_source_id="y",
        date_fields={"b": "", "a": "start"}, relations={"d": "q", "c": "p"},
    )
    assert one == other
    assert hash(one) == hash(other)


@pytest.mark.parametrize("second", [
    "000000000000400080000000000000e1",
    "00000000-0000-4000-8000-0000000000E1",
])
def test_two_spellings_of_one_data_source_id_are_one_id(tmp_path: Path, second: str) -> None:
    same = SOURCES.replace("00000000-0000-4000-8000-0000000000e2", second)
    message = load_error(write(tmp_path, HOSTS, same))
    assert "data_source_id" in message
    assert "loans" in message and "members" in message


# -- the Trove export ----------------------------------------


def test_export_dir_is_optional_and_a_path(tmp_path: Path) -> None:
    assert settings.load_settings(write(tmp_path, HOSTS, SOURCES), host="example-replica").host.export_dir is None
    named = HOSTS.replace(
        'integration = "test-sync-example-replica"', 'integration = "test-sync-example-replica"\nexport_dir = "/x/export"'
    )
    host = settings.load_settings(write(tmp_path, named, SOURCES), host="example-replica").host
    assert host.export_dir == Path("/x/export")


@pytest.mark.parametrize("line, exported", [("", True), ("export = false", False),
                                            ("export = true", True)])
def test_source_export_flag_defaults_true(tmp_path: Path, line: str, exported: bool) -> None:
    flagged = SOURCES.replace('archived_fields = ["p_archived", "p_archive"]',
                              f'archived_fields = ["p_archived", "p_archive"]\n{line}')
    sources = {s.name: s for s in settings.load_settings(
        write(tmp_path, HOSTS, flagged), host="example-replica").sources}
    assert sources["members"].export is exported
    assert sources["loans"].export is True


def test_source_export_flag_must_be_bool(tmp_path: Path) -> None:
    flagged = SOURCES.replace('archived_fields = ["p_archived", "p_archive"]',
                              'archived_fields = ["p_archived", "p_archive"]\nexport = "no"')
    message = load_error(write(tmp_path, HOSTS, flagged))
    assert "export" in message and "members" in message


def test_two_sources_apart_only_by_export_are_not_equal() -> None:
    one = settings.Source(name="n", data_source_id="x")
    other = settings.Source(name="n", data_source_id="x", export=False)
    assert one != other
    assert hash(one) != hash(other)


def test_example_config_exports_its_collections_and_not_pages() -> None:
    """No export_dir in the example: no export until one is named; the collections
    it would write are the sources not marked export = false."""
    laptop = settings.load_settings(EXAMPLE_TOML, host="laptop")
    assert laptop.host.db_path == EXAMPLE_TOML.parent / "trove.db"
    assert laptop.host.export_dir is None
    assert [s.name for s in laptop.sources if s.export] == [
        "example_db", "example_places", "example_log"]
    assert [s.name for s in laptop.sources if not s.export] == ["pages"]


# -- the writeback --------------------------------------------------

WRITEBACK = """
[[sources]]
name = "example_db"
data_source_id = "00000000-0000-4000-8000-0000000000c1"
archived_fields = []
status_field = "wsts"
closed_status = ["Done"]
[sources.writeback]
completed_field = ":Cls"
"""


def test_writeback_names_the_date_by_its_encoded_id(tmp_path: Path) -> None:
    loaded = settings.load_settings(write(tmp_path, HOSTS, WRITEBACK), host="example-replica")

    assert loaded.source("example_db").writeback_field == "%3ACls"
    assert loaded.sync.writeback_max_per_pass == 50


def test_writeback_is_off_without_its_table(tmp_path: Path) -> None:
    plain = WRITEBACK.replace('[sources.writeback]\ncompleted_field = ":Cls"\n', "")
    loaded = settings.load_settings(write(tmp_path, HOSTS, plain), host="example-replica")

    assert loaded.source("example_db").writeback_field is None


@pytest.mark.parametrize(("old", "new", "says"), [
    ('status_field = "wsts"\n', "", "needs status_field and closed_status"),
    ('closed_status = ["Done"]', "closed_status = []", "needs status_field and closed_status"),
    ('completed_field = ":Cls"', 'completed_field = ":Cls"\nfield = "x"', "no key 'field'"),
    ('completed_field = ":Cls"', "completed_field = 5", "completed_field"),
    ('[sources.writeback]\ncompleted_field = ":Cls"', 'writeback = "x"', "must be a table"),
])
def test_a_writeback_the_source_cannot_carry_is_refused(
    tmp_path: Path, old: str, new: str, says: str
) -> None:
    message = load_error(write(tmp_path, HOSTS, WRITEBACK.replace(old, new)))

    assert "example_db" in message and says in message, message


@pytest.mark.parametrize("value", ["-1", "1.5"])
def test_a_writeback_quota_that_is_no_count_is_refused(tmp_path: Path, value: str) -> None:
    message = load_error(write(tmp_path, HOSTS, f"[sync]\nwriteback_max_per_pass = {value}\n"))

    assert "writeback_max_per_pass" in message


def test_the_heartbeat_interval_is_read_from_sync(tmp_path: Path) -> None:
    assert settings.load_settings(write(tmp_path, HOSTS), host="example-replica").sync.heartbeat_interval_s == 60
    loaded = settings.load_settings(
        write(tmp_path, HOSTS, "[sync]\nheartbeat_interval_s = 300\n"), host="example-replica")
    assert loaded.sync.heartbeat_interval_s == 300


def test_a_negative_heartbeat_interval_is_refused(tmp_path: Path) -> None:
    message = load_error(write(tmp_path, HOSTS, "[sync]\nheartbeat_interval_s = -1\n"))

    assert "heartbeat_interval_s" in message


# -- a source's name is a slug --------------------------------------------------


@pytest.mark.parametrize("name", ["../x", "a/b", "Loans", "my loans", "грядки", ".hidden"])
def test_a_source_name_that_is_not_a_slug_is_refused(tmp_path: Path, name: str) -> None:
    """The name becomes a file name in the export folder: a path in it would
    write outside the folder."""
    named = SOURCES.replace('name = "loans"', f"name = {json.dumps(name)}", 1)
    message = load_error(write(tmp_path, HOSTS, named))
    assert "[a-z0-9_]" in message and repr(name) in message


def test_a_slug_source_name_loads(tmp_path: Path) -> None:
    named = SOURCES.replace('name = "loans"', 'name = "loans_2"', 1)
    loaded = settings.load_settings(write(tmp_path, HOSTS, named), host="example-replica")
    assert "loans_2" in {s.name for s in loaded.sources}


def test_bodies_are_off_unless_the_file_turns_them_on(tmp_path: Path) -> None:
    loaded = settings.load_settings(write(tmp_path, HOSTS, SOURCES), host="example-replica")

    assert (loaded.bodies.enabled, loaded.bodies.rpm) == (False, 60)
    assert loaded.source("loans").bodies is True


def test_the_bodies_table_and_a_source_left_out_of_it_are_read(tmp_path: Path) -> None:
    text = SOURCES.replace('closed_status = ["Done", "Cancelled"]\n',
                           'closed_status = ["Done", "Cancelled"]\nbodies = false\n')
    path = write(tmp_path, HOSTS, "[bodies]\nenabled = true\nrpm = 30\n", text,
                 '[[sources]]\nname = "pages"\nbodies = false\n')

    loaded = settings.load_settings(path, host="example-replica")

    assert (loaded.bodies.enabled, loaded.bodies.rpm) == (True, 30)
    assert loaded.source("loans").bodies is False
    assert loaded.source("members").bodies is True
    assert loaded.source("pages").bodies is False


@pytest.mark.parametrize(("table", "words"), [
    ("[bodies]\nenabled = 1\n", "[bodies] enabled must be true or false"),
    ("[bodies]\nrpm = 0\n", "[bodies] rpm must be above 0"),
    ("[bodies]\nrpm = true\n", "[bodies] rpm must be a number"),
    ("[bodies]\nrmp = 10\n", "rmp"),
])
def test_a_wrong_bodies_table_names_its_key(tmp_path: Path, table: str, words: str) -> None:
    with pytest.raises(ConfigInvalid) as caught:
        settings.load_settings(write(tmp_path, HOSTS, table, SOURCES), host="example-replica")
    assert words in str(caught.value)


def test_a_source_bodies_key_must_be_true_or_false(tmp_path: Path) -> None:
    text = SOURCES.replace('archived_fields = []\n', 'archived_fields = []\nbodies = "no"\n')
    with pytest.raises(ConfigInvalid) as caught:
        settings.load_settings(write(tmp_path, HOSTS, text), host="example-replica")
    assert "source 'loans' bodies must be true or false" in str(caught.value)


@pytest.mark.parametrize("spelled", [
    "00000000-0000-4000-8000-00000000ABCD",
    "0000000000004000800000000000ABCD",
    "{00000000-0000-4000-8000-00000000ABCD}",
    "urn:uuid:00000000-0000-4000-8000-00000000ABCD",
])
def test_an_id_in_any_spelling_comes_back_as_the_api_spells_it(spelled: str) -> None:
    assert settings.canonical_or_same(spelled) == "00000000-0000-4000-8000-00000000abcd"


@pytest.mark.parametrize("text", ["", "Example Page", "{Example}", "urn:uuid:example"])
def test_text_that_is_no_id_comes_back_as_it_is(text: str) -> None:
    assert settings.canonical_or_same(text) == text


# --- keys an earlier version took ---

# A removed key of each place trove.toml has one in, and what to do instead. Invented:
# what is refused does not depend on which keys this version happens to list.
OLD_KEYS = {
    ("", "gauge"): "ask query",
    ("sync", "old_pace"): "nothing to set",
    ("hosts", "old_label"): "name the host",
    ("sources", "old_flag"): "write a script",
    ("sources", "old_table"): "use an automation",
}


def refused(path: Path) -> str:
    with pytest.raises(ConfigInvalid) as caught:
        settings.load_settings(path, "example-host")
    return str(caught.value)


def test_removed_keys_of_every_level_are_refused_at_once_each_with_its_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "_REMOVED", OLD_KEYS)
    path = write(
        tmp_path,
        "[gauge]\nlimit = 1\n[sync]\nold_pace = 5\nrps = 1.0",
        HOSTS.replace('role = "replica"', 'role = "replica"\nold_label = "a"')
             .replace('role = "primary"', 'role = "primary"\nold_label = "b"'),
        SOURCES.replace('name = "loans"', 'name = "loans"\nold_flag = true'),
        '[sources.old_table]\nfield = "p_x"',
        '[[sources]]\nname = "pages"\nold_flag = false',
    )

    said = refused(path)

    # Every place of one key stands before the one word of what to do instead.
    assert said.endswith(
        "delete what this version no longer takes: "
        "[gauge] (ask query); "
        "[sync] old_pace (nothing to set); "
        "[hosts.example-replica] old_label, [hosts.example-host] old_label (name the host); "
        "source 'loans' old_flag, source 'pages' old_flag (write a script); "
        "source 'members' [sources.old_table] (use an automation)"
    ), said


def test_a_source_without_a_name_is_told_of_a_removed_key_by_its_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "_REMOVED", OLD_KEYS)

    said = refused(write(tmp_path, HOSTS, SOURCES, "[[sources]]\nold_flag = true"))

    assert "[[sources]] #3 old_flag (write a script)" in said


def test_an_export_check_refuses_a_removed_key_of_a_source_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "_REMOVED", OLD_KEYS)
    path = write(tmp_path, HOSTS, "[[sources]]\nname = 'loans'\nold_flag = true")

    with pytest.raises(ConfigInvalid, match="source 'loans' old_flag"):
        settings.load_export_contract(path)


@pytest.mark.parametrize(("text", "says"), [
    ("sync = 3", "[sync] must be a table"),
    ("hosts = [1]", "[hosts] must be a table"),
    ("[hosts]\nexample-host = 3", "[hosts.example-host] must be a table"),
    ("sources = 3", "sources must be written as [[sources]]"),
    ("sources = [3]", "[[sources]] #1 must be a table"),
])
def test_a_table_of_the_wrong_shape_is_refused_as_such_and_not_searched(
    text: str, says: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "_REMOVED", OLD_KEYS)

    assert says in refused(write(tmp_path, text))
