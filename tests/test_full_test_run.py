"""The full-run wrapper: one run per machine, the rest queue behind it."""
import importlib.util
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

WRAPPER = Path(__file__).resolve().parent.parent / "tools" / "full_test_run.py"


def py(code):
    # --cmd is parsed with shlex, so the program goes in as one quoted word.
    return f'{sys.executable} -c "{code}"'


# A lint step that passes at once: the real ruff and mypy are not what these
# tests are about.
LINT_OK = py("pass")


def run_wrapper(lock, cmd, *extra, lint=(LINT_OK,), **popen):
    steps = [arg for step in lint for arg in ("--lint-cmd", step)]
    return subprocess.Popen(
        [sys.executable, str(WRAPPER), "--lock-path", str(lock), "--cmd", cmd, *steps,
         *extra],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, **popen,
    )


def wait_for(path, timeout=10):
    deadline = time.monotonic() + timeout
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.02)


def test_exit_code_is_the_runs_exit_code(tmp_path):
    proc = run_wrapper(tmp_path / "lock", py("raise SystemExit(3)"))
    proc.communicate(timeout=30)
    assert proc.returncode == 3


def test_extra_arguments_reach_the_run(tmp_path):
    proc = run_wrapper(tmp_path / "lock", py("import sys; print(sys.argv[1:])"),
                       "-k", "smoke")
    out, _ = proc.communicate(timeout=30)
    assert "'-k', 'smoke']" in out  # after the -n of the workers


def test_the_run_goes_to_workers_the_option_or_the_environment_names(tmp_path):
    echo = py("import sys; print(sys.argv[1:])")

    def args(*extra, env=None):
        proc = run_wrapper(tmp_path / "lock", echo, *extra,
                           env={**os.environ, **(env or {})})
        out, _ = proc.communicate(timeout=30)
        assert proc.returncode == 0, out
        return out

    assert "['-n', '3', '-k', 'smoke']" in args("-k", "smoke",
                                                env={"TROVE_TEST_WORKERS": "3"})
    assert "['-n', '2']" in args("--workers", "2", env={"TROVE_TEST_WORKERS": "3"})
    # A -n of the caller's own is passed on alone.
    assert "['-n0']" in args("-n0", env={"TROVE_TEST_WORKERS": "3"})
    assert "['-n', '1']" in args("-n", "1")


def test_second_run_waits_for_the_first(tmp_path):
    lock = tmp_path / "lock"
    first_in, first_out = tmp_path / "first_in", tmp_path / "first_out"
    second_in = tmp_path / "second_in"
    stamp = "import time; open('{}', 'w').write(str(time.monotonic()))"

    # The first ends once the second has said that it waits, however late it starts.
    seen = tmp_path / "seen"
    until_seen = f"any(os.path.exists('{seen}') or time.sleep(0.02) for _ in range(1500))"

    first = run_wrapper(lock, py(
        "import os; " + stamp.format(first_in) + f"; {until_seen}; " + stamp.format(first_out)))
    wait_for(first_in)
    second = run_wrapper(lock, py(stamp.format(second_in)))
    assert second.stdout
    second_text, began = "", False
    stuck = threading.Timer(60, second.kill)  # one that never gets the lock ends too
    stuck.start()
    try:
        for line in second.stdout:  # its lint steps come first
            second_text += line
            if "waiting" in line:
                # Time for a run that does not wait to begin: a slow machine can only miss it.
                time.sleep(0.5)
                began = second_in.exists() and not first_out.exists()
                seen.touch()
    finally:
        stuck.cancel()
    seen.touch()  # it ended and never waited: the first is not left to its own limit
    second.wait(timeout=30)
    first.communicate(timeout=30)

    assert first.returncode == second.returncode == 0
    assert float(second_in.read_text()) >= float(first_out.read_text())
    assert "waiting" in second_text and f"cwd {WRAPPER.parent.parent}" in second_text
    assert not began


def test_lock_outlives_a_killed_wrapper(tmp_path):
    """The run inherits the lock: killing only the wrapper must not let a
    second run start on top of the orphaned first one."""
    lock = tmp_path / "lock"
    first_in, first_out = tmp_path / "first_in", tmp_path / "first_out"
    second_in = tmp_path / "second_in"
    stamp = "import time; open('{}', 'w').write(str(time.monotonic()))"

    first = run_wrapper(lock, py(
        stamp.format(first_in) + "; time.sleep(1.0); " + stamp.format(first_out)))
    wait_for(first_in)
    os.kill(first.pid, signal.SIGKILL)
    # Not communicate(): the orphaned run holds the pipe open until it ends.
    first.wait()
    assert first.stdout
    first.stdout.close()
    second = run_wrapper(lock, py(stamp.format(second_in)))
    second.communicate(timeout=30)

    wait_for(first_out)
    assert float(second_in.read_text()) >= float(first_out.read_text())


GRANDCHILD_PARENT = """
import os, subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
open(sys.argv[1] + ".tmp", "w").write(str(child.pid))
os.replace(sys.argv[1] + ".tmp", sys.argv[1])
child.wait()
"""

PROBE = """
import os, sys, time
pid = int(open(sys.argv[1]).read())
verdict = "alive"
for _ in range(40):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        verdict = "dead"
        break
    time.sleep
open(sys.argv[2], "w").write(verdict)
"""


def test_interrupted_wrapper_takes_the_whole_run_down_before_freeing_the_lock(tmp_path):
    """uv -> pytest is a chain: SIGINT to the wrapper must end the grandchild
    too, because freeing the lock lets the next run start on top of it."""
    lock, pidfile, verdict = tmp_path / "lock", tmp_path / "pid", tmp_path / "verdict"
    parent, probe = tmp_path / "parent.py", tmp_path / "probe.py"
    parent.write_text(GRANDCHILD_PARENT)
    probe.write_text(PROBE)

    first = run_wrapper(lock, f"{sys.executable} {parent} {pidfile}")
    wait_for(pidfile)
    grandchild = int(pidfile.read_text())
    try:
        first.send_signal(signal.SIGINT)
        first.wait(timeout=15)
        assert first.stdout
        first.stdout.close()
        second = run_wrapper(lock, f"{sys.executable} {probe} {pidfile} {verdict}")
        second.communicate(timeout=30)
        assert verdict.read_text() == "dead"
    finally:
        try:
            os.kill(grandchild, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_run_over_the_ceiling_is_killed_whole_and_exits_124(tmp_path):
    """A hung run must not hold the machine's queue forever."""
    lock, pidfile = tmp_path / "lock", tmp_path / "pid"
    parent = tmp_path / "parent.py"
    parent.write_text(GRANDCHILD_PARENT)

    first = run_wrapper(lock, f"{sys.executable} {parent} {pidfile}",
                        "--max-minutes", "0.03")
    try:
        out, _ = first.communicate(timeout=15)
        assert first.returncode == 124
        assert "CEILING" in out
        grandchild = int(pidfile.read_text())
        for _ in range(40):
            try:
                os.kill(grandchild, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("the run's grandchild survived the ceiling")
    finally:
        if first.poll() is None:
            first.kill()
        if pidfile.exists():
            try:
                os.kill(int(pidfile.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_symlinked_lock_is_refused_and_its_target_left_alone(tmp_path):
    """The lock sits in a shared /tmp: a planted symlink must not make the
    wrapper truncate whatever it points at."""
    victim = tmp_path / "victim.txt"
    victim.write_text("precious data")
    lock = tmp_path / "lock"
    lock.symlink_to(victim)

    proc = run_wrapper(lock, py("print('the run happened')"))
    out, _ = proc.communicate(timeout=30)

    assert proc.returncode == 125
    assert "the run happened" not in out
    assert victim.read_text() == "precious data"


def test_lock_lives_outside_the_repo():
    spec = importlib.util.spec_from_file_location("full_test_run", WRAPPER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert not Path(module.LOCK_PATH).resolve().is_relative_to(module.ROOT)


def test_the_default_lock_names_no_one_elses_tool():
    spec = importlib.util.spec_from_file_location("full_test_run", WRAPPER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert Path(module.LOCK_PATH).name == "trove-full-test-run.lock"


def test_the_lock_path_comes_from_the_environment_without_the_option(tmp_path):
    """A machine whose projects share one queue names its lock once, in the
    environment; --lock-path still wins over it."""
    lock = tmp_path / "shared.lock"
    env = {**os.environ, "TROVE_FULL_RUN_LOCK": str(lock)}
    proc = subprocess.Popen(
        [sys.executable, str(WRAPPER), "--cmd", py("print(1)"), "--lint-cmd", LINT_OK],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env,
    )
    out, _ = proc.communicate(timeout=30)
    assert proc.returncode == 0, out
    assert lock.exists()


@pytest.mark.parametrize(("extra", "env"), [
    ((), {"TROVE_TEST_WORKERS": "abc"}),
    (("--workers", "abc"), {}),
    (("--workers", "-1"), {}),
    ((), {"TROVE_TEST_WORKERS": "-2"}),
])
def test_workers_that_are_not_a_count_are_refused_before_the_queue(
    tmp_path, extra, env
):
    proc = run_wrapper(tmp_path / "lock", py("print('the run happened')"), *extra,
                       env={**os.environ, **env})
    out, _ = proc.communicate(timeout=30)

    assert proc.returncode == 125, out
    assert "REFUSED" in out and "workers" in out
    assert "Traceback" not in out and "the run happened" not in out
    assert not (tmp_path / "lock").exists()  # refused before the lock


@pytest.mark.parametrize("by_env", [False, True])
def test_a_directory_as_the_lock_is_refused(tmp_path, by_env):
    lock = tmp_path / "a-directory"
    lock.mkdir()
    cmd = [sys.executable, str(WRAPPER), "--cmd", py("print('the run happened')"),
           "--lint-cmd", LINT_OK]
    env = dict(os.environ)
    if by_env:
        env["TROVE_FULL_RUN_LOCK"] = str(lock)
    else:
        cmd[2:2] = ["--lock-path", str(lock)]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, env=env)
    out, _ = proc.communicate(timeout=30)

    assert proc.returncode == 125, out
    assert "REFUSED" in out and "Traceback" not in out
    assert "the run happened" not in out


@pytest.mark.parametrize("named", [None, "", "no-such-guard.toml", "there"],
                         ids=["unset", "empty", "not_a_file", "a_file"])
def test_a_run_without_the_deployment_guard_says_so_and_stays_as_green(tmp_path, named):
    env = {k: v for k, v in os.environ.items() if k != "TROVE_DEPLOYMENT_GUARD"}
    if named == "there":
        (tmp_path / "guard.toml").write_text("")
        named = str(tmp_path / "guard.toml")
    if named is not None:
        env["TROVE_DEPLOYMENT_GUARD"] = named
    proc = run_wrapper(tmp_path / "lock", py("print('ran')"), env=env)
    out, _ = proc.communicate(timeout=30)

    assert proc.returncode == 0, out
    last = out.strip().splitlines()[-1]
    if named and named.endswith("guard.toml") and Path(named).is_file():
        assert "GUARD NOT RUN" not in out
    else:
        assert last.startswith("GUARD NOT RUN: TROVE_DEPLOYMENT_GUARD"), out


def _module():
    spec = importlib.util.spec_from_file_location("full_test_run", WRAPPER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_failing_lint_step_stops_the_run_before_the_queue(tmp_path):
    proc = run_wrapper(tmp_path / "lock", py("print('the run happened')"),
                       lint=(py("raise SystemExit(1)"), py("print('second step ran')")))
    out, _ = proc.communicate(timeout=30)

    assert proc.returncode == _module().LINT_RC, out
    assert "LINT FAILED" in out and "Traceback" not in out
    assert "second step ran" in out  # every step runs, all of what fails is shown
    assert "the run happened" not in out
    assert not (tmp_path / "lock").exists()  # the lock was not taken


def test_a_green_lint_lets_the_run_go(tmp_path):
    proc = run_wrapper(tmp_path / "lock", py("print('the run happened')"),
                       lint=(py("print('lint ran')"), LINT_OK))
    out, _ = proc.communicate(timeout=30)

    assert proc.returncode == 0, out
    assert out.index("lint ran") < out.index("the run happened")


def test_the_lint_rc_is_none_of_the_others():
    module = _module()
    assert module.LINT_RC not in {module.TIMEOUT_RC, module.REFUSED_RC, *range(6)}


def test_the_lint_steps_are_those_of_ci():
    """The wrapper catches before a push what the lint job of CI would."""
    ci = (WRAPPER.parent.parent / ".github" / "workflows" / "ci.yml").read_text()
    job = ci.split("\n  lint:\n", 1)[1].split("\n  test:\n", 1)[0]
    steps = [line.split("- run:", 1)[1].strip() for line in job.splitlines()
             if "- run:" in line and "uv sync" not in line]
    assert steps and [shlex.split(s) for s in steps] == _module().LINT_CMDS
