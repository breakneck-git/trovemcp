"""Which profile a session writes by, and which caller it writes as.

The launcher may name the profile in `TROVE_PROFILE`; otherwise the directories
the client says the session works in (its MCP roots) are matched against the
`roots` each profile lists in the profile file. No match is no profile: the
session only reads. Every path here is made under `tmp_path`; the names are
invented (`example_db`, `alpha`, `beta`).
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest

from trove.errors import ConfigInvalid
from trove.profiles import Profile, parse
from trove.write_access import choose, root_paths

KNOWN = {"example_db"}


def _profiles(text: str) -> Mapping[str, Profile]:
    return parse(text, KNOWN, "p.toml")


def _two(a: Path | str, b: Path | str) -> str:
    return (f'[profiles.alpha]\nwrite = ["example_db"]\nroots = ["{a}"]\n\n'
            f'[profiles.beta]\nwrite = ["example_db"]\nroots = ["{b}"]\n')


# -- the file ---------------------------------------------------------------


def test_a_profile_lists_its_roots() -> None:
    profiles = _profiles('[profiles.alpha]\nroots = ["/work/alpha", "~/alpha-w1"]\n')

    assert profiles["alpha"].roots == ("/work/alpha", "~/alpha-w1")


def test_roots_that_are_no_list_of_strings_are_refused() -> None:
    with pytest.raises(ConfigInvalid, match="roots must be a list of strings"):
        _profiles('[profiles.alpha]\nroots = "/work/alpha"\n')


def test_a_relative_root_is_refused() -> None:
    with pytest.raises(ConfigInvalid, match="'work/alpha' is not an absolute path"):
        _profiles('[profiles.alpha]\nroots = ["work/alpha"]\n')


def test_one_root_in_two_profiles_is_read_only_not_refused(tmp_path: Path) -> None:
    """The file is checked by its syntax alone, the same for the daemon and the
    server; a directory under two profiles is the server's to find."""
    (real,) = _dirs(tmp_path, "x")

    choice = choose(_profiles(_two(real, real)), [str(real)], None)

    assert (choice.profile, choice.reason, choice.conflict) == (
        None, "conflict", ("alpha", "beta"))
    assert choice.detail == (f"[profiles.beta] roots names {str(real)!r}, the directory "
                             f"[profiles.alpha] names as {str(real)!r}")


def _case_blind(path: Path) -> bool:
    return (path.parent / path.name.swapcase()).exists()


@pytest.mark.parametrize("spelling", [
    "{home}/Proj", "{real}/", "{real}/sub/..", "{link}", "{upper}",
])
def test_one_directory_spelt_two_ways_in_two_profiles_is_a_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str,
) -> None:
    (real, elsewhere) = _dirs(tmp_path, "Proj", "elsewhere")
    (real / "sub").mkdir()
    (tmp_path / "link").symlink_to(real)
    if spelling == "{upper}" and not _case_blind(real):
        pytest.skip("this file system tells the case of names apart")
    monkeypatch.setenv("HOME", str(tmp_path))
    other = spelling.format(home="~", real=real, link=tmp_path / "link",
                            upper=tmp_path / "PROJ")

    # Any session: the file names one directory twice, so no root decides.
    choice = choose(_profiles(_two(real, other)), [str(elsewhere)], None)

    assert (choice.profile, choice.reason) == (None, "conflict")
    assert "names as" in (choice.detail or "")


def test_a_file_valid_under_one_home_is_valid_under_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (code,) = _dirs(tmp_path, "server-home/code")
    text = _two("~/code", code)

    monkeypatch.setenv("HOME", str(tmp_path / "daemon-home"))
    as_daemon = _profiles(text)
    monkeypatch.setenv("HOME", str(tmp_path / "server-home"))
    as_server = choose(_profiles(text), [str(code)], None)

    assert set(as_daemon) == {"alpha", "beta"}
    assert (as_server.profile, as_server.reason) == (None, "conflict")


def test_the_launchers_profile_is_not_held_up_by_a_twice_named_directory(
    tmp_path: Path,
) -> None:
    (real,) = _dirs(tmp_path, "x")

    choice = choose(_profiles(_two(real, real)), [str(real)], "beta")

    assert (choice.profile, choice.reason) == ("beta", "env")


def test_without_a_usable_file_no_root_decides(tmp_path: Path) -> None:
    (real,) = _dirs(tmp_path, "x")

    assert choose(None, [str(real)], None).reason == "config_invalid"
    assert choose(None, [str(real)], "beta").profile == "beta"


# -- the choice -------------------------------------------------------------


def _dirs(tmp_path: Path, *names: str) -> list[Path]:
    made = [tmp_path / n for n in names]
    for d in made:
        d.mkdir(parents=True, exist_ok=True)
    return made


def test_no_root_under_any_profile_is_no_profile(tmp_path: Path) -> None:
    alpha, beta, elsewhere = _dirs(tmp_path, "alpha", "beta", "elsewhere")

    choice = choose(_profiles(_two(alpha, beta)), [str(elsewhere)], None)

    assert (choice.profile, choice.reason, choice.root) == (None, "no_match", None)


def test_a_root_below_a_profiles_root_takes_that_profile(tmp_path: Path) -> None:
    alpha, beta, wt = _dirs(tmp_path, "alpha", "beta", "alpha/worktrees/wt")

    choice = choose(_profiles(_two(alpha, beta)), [str(wt)], None)

    assert (choice.profile, choice.reason, choice.root) == ("alpha", "root", str(wt))


def test_the_longest_root_wins(tmp_path: Path) -> None:
    alpha, inner, deep = _dirs(tmp_path, "alpha", "alpha/inner", "alpha/inner/deep")

    profiles = _profiles(_two(alpha, inner))

    assert choose(profiles, [str(deep)], None).profile == "beta"
    assert choose(profiles, [str(alpha)], None).profile == "alpha"


FIRMLINK = Path("/System/Volumes/Data")


def test_the_longest_root_is_measured_on_the_session_not_on_the_file(tmp_path: Path) -> None:
    # macOS shows the data volume at / and, the same directories, under a
    # firmlink realpath leaves as written: a longer spelling of a shorter root.
    alpha, inner, deep = _dirs(tmp_path, "alpha", "alpha/inner", "alpha/inner/deep")
    via_firmlink = Path(f"{FIRMLINK}{alpha}")
    if not via_firmlink.is_dir() or via_firmlink.stat().st_ino != alpha.stat().st_ino:
        pytest.skip("no firmlink to the data volume here")

    profiles = _profiles(_two(via_firmlink, inner))

    assert choose(profiles, [str(deep)], None).profile == "beta"
    assert choose(profiles, [str(alpha)], None).profile == "alpha"


def test_a_sibling_whose_name_starts_alike_is_not_below(tmp_path: Path) -> None:
    alpha, beta, clone = _dirs(tmp_path, "alpha", "beta", "alpha-w1")

    choice = choose(_profiles(_two(alpha, beta)), [str(clone)], None)

    assert (choice.profile, choice.reason) == (None, "no_match")


def test_a_symlink_is_followed_on_both_sides(tmp_path: Path) -> None:
    alpha, beta = _dirs(tmp_path, "real/alpha", "beta")
    (tmp_path / "link").symlink_to(tmp_path / "real")

    via_root = choose(_profiles(_two(alpha, beta)), [str(tmp_path / "link/alpha")], None)
    via_file = choose(_profiles(_two(tmp_path / "link/alpha", beta)), [str(alpha)], None)

    assert via_root.profile == "alpha"
    assert via_file.profile == "alpha"


def test_a_root_spelt_in_another_case_takes_the_same_profile(tmp_path: Path) -> None:
    alpha, beta, sub = _dirs(tmp_path, "Alpha", "beta", "Alpha/Sub")
    if not _case_blind(alpha):
        pytest.skip("this file system tells the case of names apart")
    profiles = _profiles(_two(alpha, beta))

    shouted = choose(profiles, [str(tmp_path / "ALPHA/SUB")], None)
    lower = choose(_profiles(_two(tmp_path / "alpha", beta)), [str(sub)], None)

    assert (shouted.profile, shouted.root) == ("alpha", str(tmp_path / "ALPHA/SUB"))
    assert lower.profile == "alpha"


def test_a_home_root_is_read_from_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (alpha,) = _dirs(tmp_path, "alpha")
    monkeypatch.setenv("HOME", str(tmp_path))

    choice = choose(_profiles('[profiles.alpha]\nroots = ["~/alpha"]\n'), [str(alpha)], None)

    assert choice.profile == "alpha"


def test_a_root_under_no_profile_is_left_out_of_the_choice(tmp_path: Path) -> None:
    alpha, beta, other, wt = _dirs(tmp_path, "alpha", "beta", "other", "alpha/wt")

    choice = choose(_profiles(_two(alpha, beta)), [str(other), str(wt)], None)

    assert (choice.profile, choice.reason, choice.root) == ("alpha", "root", str(wt))


def test_roots_under_two_profiles_are_a_conflict(tmp_path: Path) -> None:
    alpha, beta = _dirs(tmp_path, "alpha", "beta")

    choice = choose(_profiles(_two(alpha, beta)), [str(alpha), str(beta)], None)

    assert (choice.profile, choice.reason, choice.conflict) == (
        None, "conflict", ("alpha", "beta"))


def test_of_two_roots_under_one_profile_the_first_is_the_root(tmp_path: Path) -> None:
    alpha, beta, one, two = _dirs(tmp_path, "alpha", "beta", "alpha/one", "alpha/two")

    choice = choose(_profiles(_two(alpha, beta)), [str(two), str(one)], None)

    assert (choice.profile, choice.root) == ("alpha", str(two))


def test_the_launchers_profile_wins_and_the_root_is_the_first(tmp_path: Path) -> None:
    alpha, beta, other = _dirs(tmp_path, "alpha", "beta", "other")

    choice = choose(_profiles(_two(alpha, beta)), [str(other), str(alpha)], "beta")

    assert (choice.profile, choice.reason, choice.root) == ("beta", "env", str(other))


def test_roots_that_did_not_come_are_no_profile(tmp_path: Path) -> None:
    alpha, beta = _dirs(tmp_path, "alpha", "beta")
    profiles = _profiles(_two(alpha, beta))

    assert (choose(profiles, None, None).profile, choose(profiles, None, None).reason) == (
        None, "roots_unavailable")
    assert (choose(profiles, None, "beta").profile, choose(profiles, None, "beta").root) == (
        "beta", None)


# -- the caller -------------------------------------------------------------


def test_the_caller_is_the_launchers_name_or_the_profiles_at_the_root(tmp_path: Path) -> None:
    alpha, beta, wt = _dirs(tmp_path, "alpha", "beta", "alpha/wt")
    choice = choose(_profiles(_two(alpha, beta)), [str(wt)], None)

    assert choice.caller("nightly-job") == "nightly-job"
    assert choice.caller(None) == f"alpha@{wt}"
    assert choose(_profiles(_two(alpha, beta)), None, "beta").caller(None) == "beta"
    assert choose(_profiles(_two(alpha, beta)), None, None).caller(None) is None


# -- the roots a client sends -----------------------------------------------


def test_file_uris_are_read_as_paths_and_other_schemes_left_out() -> None:
    assert root_paths([
        "file:///work/a%20b", "https://example.com/x", "file://localhost/work/c",
        "file://elsewhere/work/d", "file:///work/caf%C3%A9", "file:sub", "file:./x",
    ]) == ["/work/a b", "/work/c", "/work/café"]
