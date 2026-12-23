"""The readers' contract of the export and its gate.

The contract is the deployment's: [export.contract] of trove.toml. The one here is
test data, `CONTRACT_TOML`, read the way trove.toml is read. The databases are
`db_fixtures.build_for_readers`, whose export meets it.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import NOW_DT, SyncDb, build_for_readers, settings_for, settings_toml

from trove import db
from trove.errors import ConfigInvalid
from trove.settings import Settings, load_export_contract, load_settings
from trove.sync import contract, export
from trove.sync.export import Exporter, exporter_for

LATER_DT = datetime(2026, 10, 18, 8, 5, tzinfo=UTC)
FIRST = "2026-10-18T08:00:00.000Z"
LATER = "2026-10-18T08:05:00.000Z"

CONTRACT_TOML = """
[export.contract.members.item]
id = ["str"]
Name = ["str"]
Joined = ["dict", "null"]
"Paid up" = ["bool"]

[export.contract.checkins.wrapper]
export_generated_at = ["str"]
"freshness.success_at" = ["str", "null"]
items = ["list"]
count = ["number"]

[export.contract.checkins.item]
id = ["str"]
Start = ["dict", "null"]
"Late days" = ["number", "null"]
Condition = ["str", "null"]

[export.contract.loans.item]
id = ["str"]
Stage = ["str", "null"]
Tags = ["list"]

[export.contract.branches.wrapper]
"freshness.success_at" = ["str", "null"]

[export.contract.branches.item]
id = ["str"]
Disused = ["bool"]
Seats = ["number", "null"]

[export.contract.notices.item]
id = ["str"]
Posted = ["dict", "null"]

[export.contract.pages.item]
id = ["str"]
title = ["str"]
archived = ["bool"]
"""


@pytest.fixture
def config(tmp_path: Path) -> Path:
    path = tmp_path / "trove.toml"
    path.write_text(CONTRACT_TOML, "utf-8")
    return path


@pytest.fixture
def given(config: Path) -> contract.Contract:
    return load_export_contract(config)


def _settings(sync: SyncDb, out: Path, given: contract.Contract) -> Settings:
    plain = settings_for(sync.path)
    return dataclasses.replace(
        plain, host=dataclasses.replace(plain.host, export_dir=out), export_contract=given
    )


def _export(sync: SyncDb, out: Path, given: contract.Contract, at: datetime = NOW_DT) -> bool:
    exporter = Exporter(sync.conn, _settings(sync, out, given), clock=lambda: at)
    try:
        return exporter.export()
    finally:
        exporter.close()


def _meta(sync: SyncDb) -> dict[str, str]:
    return dict(sync.conn.execute("SELECT key, value FROM sync_meta").fetchall())


def _files(out: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in out.glob("*.json")}


def _check(config: Path, out: Path) -> int:
    return contract.main(["--config", str(config), str(out)])


@pytest.fixture
def readers_db(tmp_path: Path):
    (tmp_path / "a").mkdir()
    sync = build_for_readers(tmp_path / "a" / "trove.db")
    yield sync
    sync.close()


def _answer(**over: Any) -> dict[str, Any]:
    answer: dict[str, Any] = {
        "export_generated_at": "2026-10-18T08:00:00.000Z",
        "freshness": {"success_at": "2026-10-18T08:00:00.000Z"},
        "count": 0,
        "items": [],
    }
    answer.update(over)
    return answer


# -- the contract is the deployment's ------------------------------------------------


def test_with_no_contract_every_set_is_published(readers_db: SyncDb, out: Path) -> None:
    """Trove names no readers of its own: a config without [export.contract] publishes
    whatever the sources give, whatever they are called."""
    assert settings_for(readers_db.path).export_contract == {}
    readers_db.fail("notices", LATER, "Could not find database", http=404)

    assert _export(readers_db, out, {}) is True

    assert "notices.json" in _files(out)
    assert " contract" not in _meta(readers_db).get("export.last_error", "")


def test_the_sync_reads_the_contract_with_its_settings(
    tmp_path: Path, given: contract.Contract
) -> None:
    path = tmp_path / "full.toml"
    path.write_text(settings_toml(tmp_path / "t.db") + CONTRACT_TOML, "utf-8")
    assert load_settings(path, "example-host").export_contract == given


def test_the_contract_is_read_from_the_config(given: contract.Contract) -> None:
    assert set(given) == {"members", "checkins", "loans", "branches", "notices", "pages"}
    assert given["checkins"].wrapper["freshness.success_at"] == ("str", "null")
    assert given["branches"].wrapper == {"freshness.success_at": ("str", "null")}
    assert given["loans"].item["Stage"] == ("str", "null")
    assert given["notices"].wrapper == {}


@pytest.mark.parametrize("text", [
    '[export.contract.x.item]\nid = ["string"]\n',
    '[export.contract.x.item]\nid = []\n',
    '[export.contract.x.item]\nid = "str"\n',
    '[export.contract.x]\nitems = {id = ["str"]}\n',
    '[export]\ncontracts = {}\n',
])
def test_a_contract_the_check_cannot_take_is_refused(tmp_path: Path, text: str) -> None:
    path = tmp_path / "trove.toml"
    path.write_text(text, "utf-8")
    with pytest.raises(ConfigInvalid):
        load_export_contract(path)


def test_the_check_without_a_contract_says_it_checked_nothing(
    readers_db: SyncDb, out: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _export(readers_db, out, {})
    empty = tmp_path / "empty.toml"
    empty.write_text("", "utf-8")

    assert _check(empty, out) == 2
    assert "no [export.contract]" in capsys.readouterr().out


def test_the_check_of_a_config_that_is_not_there_fails(
    out: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _check(tmp_path / "nowhere.toml", out) == 2
    assert "nowhere.toml" in capsys.readouterr().out


def test_the_check_reads_trove_config_without_the_flag(
    readers_db: SyncDb, out: Path, given: contract.Contract, config: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _export(readers_db, out, given)
    monkeypatch.setenv("TROVE_CONFIG", str(config))
    assert contract.main([str(out)]) == 0
    (out / "loans.json").unlink()
    assert contract.main([str(out)]) == 1


def test_an_export_without_a_contract_is_said_at_the_start(
    readers_db: SyncDb, out: Path, given: contract.Contract, caplog: pytest.LogCaptureFixture
) -> None:
    for contract_given in ({}, given):
        caplog.clear()
        settings = _settings(readers_db, out, contract_given)
        exporter = exporter_for(readers_db.conn, settings, clock=lambda: NOW_DT)
        assert exporter is not None
        exporter.close()
        said = "export published without a readers' contract" in caplog.text
        assert said is (not contract_given)


EXAMPLE_TOML = Path(__file__).resolve().parents[1] / "trove.example.toml"


def _example_with_its_contract(tmp_path: Path) -> Settings:
    """trove.example.toml with its contract, shown commented out, put in force."""
    before, shown = EXAMPLE_TOML.read_text("utf-8").split("\n# -- export contract ")
    shown = re.sub(r'^# (?=\[|")', "", shown, flags=re.MULTILINE)
    copy = tmp_path / "trove.toml"
    copy.write_text(f"{before}\n# -- export contract {shown}", "utf-8")
    return load_settings(copy, "laptop")


def test_the_example_config_shows_a_contract_over_its_own_sources(tmp_path: Path) -> None:
    """The shipped example shows the gate, a contract over sources it exports, and has
    none in force: one over sources a copy does without holds its whole export back."""
    assert load_settings(EXAMPLE_TOML, "laptop").export_contract == {}

    settings = _example_with_its_contract(tmp_path)

    assert set(settings.export_contract) == {"example_db", "example_log"}
    assert set(settings.export_contract) <= {s.name for s in settings.sources if s.export}


def test_the_example_contract_refuses_a_log_record_without_its_start(tmp_path: Path) -> None:
    """The example's log contract takes Start only as a date object, as a reader
    that stops on anything else would: the gate refuses what it refuses."""
    key = "Start"
    given = _example_with_its_contract(tmp_path).export_contract
    whole = {"id": "00000000-0000-4000-8000-0000000000e9",
             "Start": {"start": "2026-10-12", "end": None, "time_zone": None}}
    assert contract.check(given, "example_log", _answer(items=[whole], count=1)) == []

    problems = contract.check(given, "example_log", _answer(items=[{**whole, key: None}], count=1))

    assert len(problems) == 1 and f"`{key}`" in problems[0], problems


# -- the gate and the check ----------------------------------------------------------


def test_a_set_without_a_key_the_readers_take_is_not_published(
    readers_db: SyncDb, out: Path, tmp_path: Path, given: contract.Contract
) -> None:
    key = "Stage"
    assert _export(readers_db, out, given) is True
    before = _files(out)
    (tmp_path / "b").mkdir()
    cut = build_for_readers(tmp_path / "b" / "trove.db", without={"loans": {key}})
    try:
        assert _export(cut, out, given, LATER_DT) is False

        assert _files(out) == before  # the readers stay on the last whole set
        assert list(out.glob(".*")) == []
        recorded = _meta(cut)
        assert recorded["export.last_error"].startswith(f"{LATER} contract: loans")
        assert f"`{key}`" in recorded["export.last_error"]
        assert "export.last_at" not in recorded
    finally:
        cut.close()


def test_the_synthetic_export_meets_the_contract(
    readers_db: SyncDb, out: Path, given: contract.Contract, config: Path
) -> None:
    assert _export(readers_db, out, given) is True

    # Every file of the set has rows to check, pages outside databases too: the
    # contract names the form of their items.
    assert "pages" in given
    for path in out.glob("*.json"):
        answer = json.loads(path.read_text("utf-8"))
        assert answer["items"], f"{path.name}: the synthetic set has rows"
        assert contract.check(given, path.stem, answer) == []
    assert contract.check_dir(given, out) == []
    assert _check(config, out) == 0


def test_an_empty_collection_is_no_failure(given: contract.Contract) -> None:
    assert contract.check(given, "loans", _answer()) == []


def test_a_missing_item_key_is_a_problem(given: contract.Contract) -> None:
    item = {"id": "x", "Tags": []}  # no `Stage`

    problems = contract.check(given, "loans", _answer(items=[item], count=1))

    assert len(problems) == 1
    assert "loans" in problems[0] and "`Stage`" in problems[0] and "missing" in problems[0]


def test_a_value_of_another_type_is_a_problem(given: contract.Contract) -> None:
    entry = {"id": "x", "Start": "2026-10-17", "Late days": 1, "Condition": None}

    problems = contract.check(given, "checkins", _answer(items=[entry], count=1))

    assert len(problems) == 1
    assert "`Start`" in problems[0] and "str" in problems[0]


def test_a_bool_is_not_a_number(given: contract.Contract) -> None:
    entry = {"id": "x", "Start": None, "Late days": True, "Condition": None}

    assert any("`Late days`" in p
               for p in contract.check(given, "checkins", _answer(items=[entry])))


def test_a_missing_wrapper_key_is_a_problem(given: contract.Contract) -> None:
    answer = _answer()
    del answer["freshness"]

    problems = contract.check(given, "checkins", answer)

    assert any("`freshness.success_at`" in p for p in problems)


def test_a_collection_out_of_the_contract_has_no_problems(given: contract.Contract) -> None:
    assert contract.check(given, "example_db", {"items": [{"id": 1}]}) == []


def test_a_broken_file_is_published_but_the_check_fails(
    readers_db: SyncDb, out: Path, given: contract.Contract, config: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    readers_db.fail("notices", LATER, "Could not find database", http=404)

    assert _export(readers_db, out, given, LATER_DT) is True  # the set goes out

    assert set(json.loads((out / "notices.json").read_text("utf-8"))) == {
        "export_generated_at", "export_format", "broken"
    }
    assert _check(config, out) == 1
    printed = capsys.readouterr().out
    assert "notices.json: broken: " in printed and "Could not find database" in printed


@pytest.mark.parametrize("items, said", [
    ({}, "`items` missing"),
    ({"items": None}, "`items` is null, not list"),
    ({"items": {"id": "a"}}, "`items` is dict, not list"),
])
@pytest.mark.parametrize("wrapper", ["", '[export.contract.log.wrapper]\nitems = ["list"]\n'])
def test_the_check_wants_the_items_whose_keys_the_contract_names(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], wrapper: str, items: dict[str, Any],
    said: str,
) -> None:
    config = tmp_path / "trove.toml"
    config.write_text(wrapper + '[export.contract.log.item]\nid = ["str"]\n', "utf-8")
    (tmp_path / "log.json").write_text(json.dumps({"export_generated_at": LATER, **items}), "utf-8")

    assert _check(config, tmp_path) == 1
    assert capsys.readouterr().out == f"log.json: {said}\n"  # once, the wrapper's or not


@pytest.mark.parametrize("shape, content, said", [
    # The keys of the wrapper alone: the items are not asked for.
    ('[export.contract.log.wrapper]\ncount = ["number"]\n', {"count": 0}, []),
    # The type the wrapper gives `items` stands, whatever the keys of the items.
    (('[export.contract.log.wrapper]\nitems = ["list", "null"]\n'
     '[export.contract.log.item]\nid = ["str"]\n'), {"items": None}, []),
    ('[export.contract.log.item]\nid = ["str"]\n', {"items": [{"id": 1}]},
     ["log.json: item `id` is number, not str in 1 of 1 (first 1)"]),
])
def test_the_check_wants_no_more_than_the_contract_names_and_names_the_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], shape: str, content: dict[str, Any],
    said: list[str],
) -> None:
    config = tmp_path / "contract.toml"
    config.write_text(shape, "utf-8")
    (tmp_path / "log.json").write_text(
        json.dumps({"export_generated_at": LATER, **content}), "utf-8")

    rc = contract.main(["--config", str(config), str(tmp_path)])

    assert capsys.readouterr().out.splitlines() == said
    assert rc == int(bool(said))


def test_the_check_takes_the_empty_list_of_an_empty_collection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "trove.toml"
    config.write_text('[export.contract.log.item]\nid = ["str"]\n', "utf-8")
    (tmp_path / "log.json").write_text(
        json.dumps({"export_generated_at": LATER, "items": []}), "utf-8")

    assert _check(config, tmp_path) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("name", ["members", "pages"])  # the first and the last
def test_the_check_wants_every_contract_file(
    readers_db: SyncDb, out: Path, given: contract.Contract, config: Path,
    capsys: pytest.CaptureFixture[str], name: str,
) -> None:
    _export(readers_db, out, given)
    (out / f"{name}.json").unlink()

    assert _check(config, out) == 1
    assert f"{name}.json" in capsys.readouterr().out


def test_the_check_wants_one_stamp(
    readers_db: SyncDb, out: Path, given: contract.Contract
) -> None:
    _export(readers_db, out, given)
    loans = json.loads((out / "loans.json").read_text("utf-8"))
    loans["export_generated_at"] = LATER
    (out / "loans.json").write_text(json.dumps(loans), "utf-8")

    assert any("export_generated_at" in p for p in contract.check_dir(given, out))


@pytest.mark.parametrize("number", [2, 0, "1", True, None])
@pytest.mark.parametrize("content", [{"items": [{"id": 1}]}, {"broken": "gone"}])
def test_the_check_does_not_read_a_file_of_a_format_it_does_not_know(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: dict[str, Any], number: Any
) -> None:
    """What such a file holds is not known, so it is not held to the contract too."""
    config = tmp_path / "trove.toml"
    config.write_text('[export.contract.log.item]\nid = ["str"]\n', "utf-8")
    (tmp_path / "log.json").write_text(json.dumps(
        {"export_generated_at": LATER, "export_format": number, **content}), "utf-8")

    assert _check(config, tmp_path) == 1
    assert capsys.readouterr().out == (
        f"log.json: export_format {json.dumps(number)}: this version of Trove reads 1\n")


@pytest.mark.parametrize("stated", [{}, {"export_format": 1}])
def test_the_check_takes_the_format_it_knows_and_a_file_that_states_none(
    tmp_path: Path, stated: dict[str, int]
) -> None:
    config = tmp_path / "trove.toml"
    config.write_text('[export.contract.log.item]\nid = ["str"]\n', "utf-8")
    (tmp_path / "log.json").write_text(json.dumps(
        {"export_generated_at": LATER, **stated, "items": [{"id": "a"}]}), "utf-8")

    assert _check(config, tmp_path) == 0


def test_stamps_that_are_no_text_are_compared_too(
    tmp_path: Path, waits: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    config, folder = _two(tmp_path, LATER, LATER)
    (folder / "log.json").write_text(json.dumps(_answer(export_generated_at=[])), "utf-8")

    assert _check(config, folder) == 1
    assert "export_generated_at differs" in capsys.readouterr().out


def test_the_check_names_a_file_that_is_no_json(
    readers_db: SyncDb, out: Path, given: contract.Contract
) -> None:
    _export(readers_db, out, given)
    (out / "branches.json").write_text("{cut", "utf-8")

    assert any("branches.json" in p for p in contract.check_dir(given, out))


def test_the_check_of_a_missing_folder_fails(
    tmp_path: Path, config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _check(config, tmp_path / "nowhere") == 1
    assert "nowhere" in capsys.readouterr().out


def test_the_check_is_installed_as_a_command(
    readers_db: SyncDb, out: Path, given: contract.Contract, config: Path
) -> None:
    script = Path(sys.executable).parent / "trove-export-check"
    assert script.is_file(), "the trove-export-check entry point is not installed"
    _export(readers_db, out, given)
    run = [str(script), "--config", str(config), str(out)]

    good = subprocess.run(run, capture_output=True, text=True, check=False)
    (out / "loans.json").unlink()
    bad = subprocess.run(run, capture_output=True, text=True, check=False)

    assert (good.returncode, good.stdout) == (0, "")
    assert bad.returncode == 1 and "loans.json" in bad.stdout


# -- what the check ends with ---------------------------------------------------------


def _log(folder: Path, **over: Any) -> Path:
    """A folder of one export file, `log.json`, that meets `LOG_TOML`."""
    folder.mkdir(exist_ok=True)
    (folder / "log.json").write_text(json.dumps(_answer(**over)), "utf-8")
    return folder


LOG_TOML = '[export.contract.log.item]\nid = ["str"]\n'


def _command(*args: str | Path, home: Path) -> subprocess.CompletedProcess[str]:
    """`trove-export-check` as it is installed, with no config to find by itself."""
    env = {name: value for name, value in os.environ.items()
           if not name.startswith(("TROVE_", "XDG_"))}
    return subprocess.run(
        [str(Path(sys.executable).with_name("trove-export-check")), *map(str, args)],
        env={**env, "HOME": str(home)}, check=False, capture_output=True, text=True, timeout=60,
    )


@pytest.mark.parametrize("over", [
    pytest.param({"items": [{"id": 1}]}, id="contract-broken"),
    pytest.param({"broken": "gone"}, id="broken"),
    pytest.param({"export_format": 2}, id="format-not-known"),
])
def test_a_set_with_something_wrong_ends_the_check_with_1(
    tmp_path: Path, over: dict[str, Any]
) -> None:
    config = tmp_path / "trove.toml"
    config.write_text(LOG_TOML, "utf-8")

    good = _command("--config", config, _log(tmp_path / "good"), home=tmp_path)
    bad = _command("--config", config, _log(tmp_path / "bad", **over), home=tmp_path)

    assert (good.returncode, good.stdout, good.stderr) == (0, "", "")
    assert bad.returncode == 1 and bad.stdout.startswith("log.json: ")


def test_a_file_or_a_folder_that_cannot_be_read_ends_the_check_with_1(tmp_path: Path) -> None:
    config = tmp_path / "trove.toml"
    config.write_text(LOG_TOML, "utf-8")
    cut = _log(tmp_path / "cut")
    (cut / "log.json").write_text("{cut", "utf-8")
    (tmp_path / "empty").mkdir()

    for folder in (cut, tmp_path / "empty", tmp_path / "nowhere"):
        done = _command("--config", config, folder, home=tmp_path)
        assert done.returncode == 1 and done.stdout, folder


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_a_folder_behind_a_closed_one_is_told_in_one_line(tmp_path: Path) -> None:
    config = tmp_path / "trove.toml"
    config.write_text(LOG_TOML, "utf-8")
    closed = tmp_path / "closed"
    closed.mkdir()
    folder = _log(closed / "out")
    closed.chmod(0)
    try:
        done = _command("--config", config, folder, home=tmp_path)
    finally:
        closed.chmod(0o700)

    assert (done.returncode, done.stderr) == (1, "")
    assert done.stdout == f"{folder}: Permission denied\n"


@pytest.mark.parametrize("text", [
    pytest.param(None, id="no-config"),
    pytest.param("[export", id="no-toml"),
    pytest.param("[export.contract.log.item]\nid = []\n", id="contract-refused"),
    pytest.param("", id="no-contract"),
])
def test_a_check_with_no_contract_to_go_by_ends_with_2(tmp_path: Path, text: str | None) -> None:
    """Nothing was looked at, whatever the set is: this one is not there."""
    config = tmp_path / "trove.toml"
    if text is not None:
        config.write_text(text, "utf-8")

    done = _command("--config", config, tmp_path / "nowhere", home=tmp_path)

    assert done.returncode == 2
    assert "trove.toml" in done.stdout


def test_a_check_that_finds_no_config_by_itself_ends_with_2(tmp_path: Path) -> None:
    done = _command(_log(tmp_path / "out"), home=tmp_path)

    assert done.returncode == 2
    assert "trove.toml" in done.stdout


@pytest.mark.parametrize("args", [
    [], ["--nothing", "out"], ["--max-age", "0", "out"], ["--max-age", "-5", "out"],
    ["--max-age", "1.5", "out"], ["--max-age", "soon", "out"],
])
def test_a_check_asked_wrong_ends_with_2(tmp_path: Path, args: list[str]) -> None:
    done = _command(*args, home=tmp_path)

    assert done.returncode == 2
    assert done.stderr.startswith("usage: trove-export-check")
    if "--max-age" in args:
        assert f"whole minutes, from 1, not {args[1]!r}" in done.stderr


# -- a set met between two renames ----------------------------------------------------


TWO_TOML = LOG_TOML + '[export.contract.notes.item]\nid = ["str"]\n'


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The seconds the check waited, none of them waited out."""
    waited: list[float] = []
    monkeypatch.setattr(contract, "sleep", waited.append)
    return waited


def _two(tmp_path: Path, log: str | None, notes: str | None) -> tuple[Path, Path]:
    """A config over `log` and `notes`, and a folder of the two at these stamps (None:
    the file is not there)."""
    config, folder = tmp_path / "trove.toml", tmp_path / "out"
    config.write_text(TWO_TOML, "utf-8")
    folder.mkdir(exist_ok=True)
    for name, stamp in (("log", log), ("notes", notes)):
        if stamp is not None:
            (folder / f"{name}.json").write_text(
                json.dumps(_answer(export_generated_at=stamp)), "utf-8")
    return config, folder


@pytest.mark.parametrize("before", [
    pytest.param(FIRST, id="the-set-before"),
    pytest.param(None, id="no-set-before"),
])
def test_a_set_met_between_two_renames_is_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    before: str | None,
) -> None:
    config, folder = _two(tmp_path, LATER, before)
    waited: list[float] = []

    def renamed(seconds: float) -> None:
        waited.append(seconds)
        _two(tmp_path, LATER, LATER)

    monkeypatch.setattr(contract, "sleep", renamed)

    assert _check(config, folder) == 0
    assert capsys.readouterr().out == ""
    assert waited == [1.0]


def test_a_set_that_stays_on_two_stamps_is_a_problem_told_once(
    tmp_path: Path, waits: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    config, folder = _two(tmp_path, LATER, FIRST)

    assert _check(config, folder) == 1
    assert capsys.readouterr().out == (
        f"export_generated_at differs: log.json {LATER}, notes.json {FIRST}\n")
    assert waits == [1.0]


def test_the_second_reading_is_the_one_judged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """What the first one found is not told: the files are others now."""
    config, folder = _two(tmp_path, LATER, FIRST)

    def published(_seconds: float) -> None:
        _two(tmp_path, LATER, LATER)
        (folder / "log.json").write_text(json.dumps(
            _answer(export_generated_at=LATER, broken="gone")), "utf-8")

    monkeypatch.setattr(contract, "sleep", published)

    assert _check(config, folder) == 1
    assert capsys.readouterr().out == "log.json: broken: gone\n"


def test_a_set_of_one_stamp_is_read_once(tmp_path: Path, waits: list[float]) -> None:
    config, folder = _two(tmp_path, LATER, LATER)
    assert _check(config, folder) == 0

    (folder / "log.json").write_text("{cut", "utf-8")
    assert _check(config, folder) == 1
    assert _check(config, tmp_path / "nowhere") == 1

    assert waits == []


# -- how old the set may be -----------------------------------------------------------


def _aged(folder: Path, **ago: float) -> Path:
    """The set of `_log`, its rows read that long before now."""
    read = db.stamp(db.now_utc() - timedelta(**ago))
    return _log(folder, freshness={"success_at": read})


def test_a_set_read_longer_ago_than_the_most_allowed_ends_the_check_with_1(
    tmp_path: Path,
) -> None:
    config = tmp_path / "trove.toml"
    config.write_text(LOG_TOML, "utf-8")
    old = _aged(tmp_path / "old", minutes=31)
    read = json.loads((old / "log.json").read_text("utf-8"))["freshness"]["success_at"]

    done = _command("--config", config, "--max-age", "30", old, home=tmp_path)

    assert done.returncode == 1
    assert done.stdout == (
        f"log.json: freshness.success_at {read} is more than 30 minutes ago\n")
    assert _command("--config", config, "--max-age", "33", old, home=tmp_path).returncode == 0
    # The age is asked for: without the flag none is too old.
    assert _command("--config", config, old, home=tmp_path).returncode == 0


@pytest.mark.parametrize("now, ends", [("08:30:00", 0), ("08:30:01", 1)])
def test_the_most_allowed_is_counted_to_the_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, now: str, ends: int
) -> None:
    config = tmp_path / "trove.toml"
    config.write_text(LOG_TOML, "utf-8")
    folder = _log(tmp_path / "out", freshness={"success_at": FIRST})  # at 08:00:00
    monkeypatch.setattr(
        contract, "now_utc", lambda: datetime.fromisoformat(f"2026-10-18T{now}+00:00"))

    assert contract.main(["--config", str(config), "--max-age", "30", str(folder)]) == ends


def test_a_set_that_says_it_was_read_later_than_now_is_not_old(tmp_path: Path) -> None:
    """The clocks of two machines differ."""
    config = tmp_path / "trove.toml"
    config.write_text(LOG_TOML, "utf-8")
    ahead = _aged(tmp_path / "ahead", minutes=-90)

    assert contract.main(["--config", str(config), "--max-age", "1", str(ahead)]) == 0


@pytest.mark.parametrize("freshness, said", [
    ({"success_at": None}, "null"),
    ({"success_at": ""}, '""'),
    ({"success_at": "yesterday"}, '"yesterday"'),
    ({"success_at": "2026-10-18T08:00:00"}, '"2026-10-18T08:00:00"'),  # of no zone
    ({"success_at": 5}, "5"),
    ({}, None),
    (None, None),
])
def test_a_set_that_does_not_say_when_it_was_read_is_too_old(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], freshness: Any, said: str | None
) -> None:
    config = tmp_path / "trove.toml"
    config.write_text(LOG_TOML, "utf-8")
    folder = _log(tmp_path / "out", freshness=freshness)

    assert contract.main(["--config", str(config), "--max-age", "99999999999999",
                          str(folder)]) == 1
    assert capsys.readouterr().out == (
        "log.json: `freshness.success_at` missing\n" if said is None else
        f"log.json: freshness.success_at is no time: {said}\n")


def test_a_broken_file_is_told_once_whatever_the_age_asked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "trove.toml"
    config.write_text(LOG_TOML, "utf-8")
    (tmp_path / "log.json").write_text(json.dumps(
        {"export_generated_at": LATER, "export_format": 1, "broken": "gone"}), "utf-8")

    assert contract.main(["--config", str(config), "--max-age", "5", str(tmp_path)]) == 1
    assert capsys.readouterr().out == "log.json: broken: gone\n"


def test_a_breach_past_the_first_item_is_found(given: contract.Contract) -> None:
    good = {"id": "a", "Disused": False, "Seats": None}
    bad = {"id": "b", "Disused": "no", "Seats": 4}

    problems = contract.check(given, "branches", _answer(items=[good, good, bad], count=3))

    assert problems == ["branches: item `Disused` is str, not bool in 1 of 3 (first b)"]


def test_a_contract_collection_left_out_of_the_set_is_not_published(
    readers_db: SyncDb, out: Path, given: contract.Contract
) -> None:
    """A source turned `export = false` or renamed would drop its file silently: the
    readers would lose it, and the old file would go as one no longer exported."""
    assert _export(readers_db, out, given) is True
    before = _files(out)
    settings = _settings(readers_db, out, given)
    settings = dataclasses.replace(settings, sources=tuple(
        dataclasses.replace(s, export=False) if s.name == "checkins" else s
        for s in settings.sources
    ))
    exporter = Exporter(readers_db.conn, settings, clock=lambda: LATER_DT)
    try:
        assert exporter.export() is False
    finally:
        exporter.close()

    assert _files(out) == before
    error = _meta(readers_db)["export.last_error"]
    assert error.startswith(f"{LATER} contract: ") and "checkins" in error


def test_an_export_of_an_earlier_version_without_a_manifest_is_written_over(
    readers_db: SyncDb, out: Path, given: contract.Contract
) -> None:
    """An installation upgraded from a version that kept no manifest: its files
    carry `export_generated_at`, they are the export's, and the set goes out."""
    assert _export(readers_db, out, given) is True
    (out / export.MANIFEST).unlink()
    names = sorted(_files(out))

    assert _export(readers_db, out, given, LATER_DT) is True

    for name in names:
        assert json.loads((out / name).read_text("utf-8"))["export_generated_at"] == LATER
    head, *listed = (out / export.MANIFEST).read_text("utf-8").splitlines()
    assert head == "# trove export manifest v1" and listed == names
    assert _meta(readers_db)["export.last_error"] == ""


def test_someone_elses_file_of_a_contract_collection_is_named_in_the_error(
    readers_db: SyncDb, out: Path, given: contract.Contract
) -> None:
    (out / "loans.json").write_text('{"mine": true}')

    assert _export(readers_db, out, given) is False

    assert (out / "loans.json").read_text() == '{"mine": true}'
    error = _meta(readers_db)["export.last_error"]
    assert "loans.json in the export folder is not the export's" in error
