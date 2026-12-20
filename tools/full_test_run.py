"""Full test run behind a local lock: one run at a time.

    uv run python tools/full_test_run.py [--max-minutes N] [pytest arguments]

Several full runs at once on one machine slow each other down and time out,
so they take turns. The wrapper runs `uv run pytest -q` from the root of its
own clone, plus any arguments given, and exits with pytest's exit code.

* Lint first: before the queue it runs the steps of CI's lint job
  (`LINT_CMDS`: `uv run --locked ruff check`, `uv run --locked mypy`), every
  one of them. If any fails it exits 123 (`LINT_RC`) with a `LINT FAILED`
  line: pytest does not run and the lock is not taken.
Without a `TROVE_DEPLOYMENT_GUARD` file the last line says the guard's tests did
not run; the exit code stays pytest's.

* The lock is `fcntl.flock` on a local file outside the repository: a second
  run with the same lock file waits for the first. `TROVE_FULL_RUN_LOCK`
  names it (default `LOCK_PATH`); the holder writes `{pid, cwd, started}`
  into it. A symlink, a directory or another non-regular file at that path is
  refused (rc 125), never followed.
* The run inherits the lock's file descriptor. SIGKILL only the wrapper and the
  orphaned run still holds the lock; when both are gone the kernel drops it,
  so there is no stale lock to clean up. On SIGINT/SIGTERM/SIGHUP the wrapper
  kills the whole run (uv, pytest, anything they spawned) BEFORE it releases
  the lock, because releasing frees the lock for every holder of the
  descriptor, orphans included.
* Lock taken: wait, don't fail. The holder describes itself in the lock file
  and the waiter prints that on one line.
* Ceiling `--max-minutes` (default 90): past it the run is killed with all its
  descendants and the wrapper exits 124, as `timeout(1)` does, so a hung run
  cannot hold the lock for ever.
* Workers: the run goes to `--workers` processes of pytest-xdist (`-n`), by
  default `TROVE_TEST_WORKERS` or `DEFAULT_WORKERS` - fewer than the cores, for
  the machine is shared. 0 runs the tests in one process. A `-n` among the
  pytest arguments wins over it. A count that is not a whole number of 0 or
  more is refused (rc 125) before the queue.

For the wrapper's own tests: `--lock-path` swaps the lock file (over
`TROVE_FULL_RUN_LOCK`), `--cmd` swaps the command (shell syntax), and each
`--lint-cmd` is one lint step in place of `LINT_CMDS` (shell syntax). The command
is an option, not an environment variable, so a forgotten export cannot
silently replace the real run.
"""
import argparse
import errno
import fcntl
import json
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Run as a script, the path starts at tools/: the package is found from the root.
sys.path.append(str(ROOT))

from tools.text_guard import why_no_guard

LOCK_PATH = "/tmp/trove-full-test-run.lock"
LOCK_ENV = "TROVE_FULL_RUN_LOCK"
PYTEST_CMD = ["uv", "run", "pytest", "-q"]
DEFAULT_MAX_MINUTES = 90.0
WORKERS_ENV = "TROVE_TEST_WORKERS"
DEFAULT_WORKERS = 4
TIMEOUT_RC = 124  # like timeout(1)
REFUSED_RC = 125  # like timeout(1): the wrapper itself could not start
# The steps of CI's lint job, in its order (a test holds them to ci.yml).
LINT_CMDS = [["uv", "run", "--locked", "ruff", "check"], ["uv", "run", "--locked", "mypy"]]
LINT_RC = 123  # a lint step failed: no pytest code (0-5), nor 124 or 125


def _fmt(seconds):
    m, s = divmod(round(seconds), 60)
    return f"{m} min {s:02d} s"


def _holder(fd):
    """Who holds the lock, in the holder's own words."""
    os.lseek(fd, 0, os.SEEK_SET)
    raw = os.read(fd, 4096)
    try:
        info = json.loads(raw)
        # A holder of the shared lock may be another project's wrapper, which
        # writes a local time with no offset: that one is read as local too.
        started = datetime.fromisoformat(info["started"]).astimezone()
        ago = _fmt((datetime.now().astimezone() - started).total_seconds())
        return (f"pid {info['pid']}, cwd {info['cwd']}, "
                f"started {started:%H:%M:%S} ({ago} ago)")
    except (ValueError, KeyError, TypeError):
        return "the holder has not written its record yet"


class BadLockPath(Exception):
    """The lock path is not a plain file: a symlink, a directory, a device, a pipe."""


def _open_lock(path):
    """Open the lock file. It sits in the shared /tmp, where someone else's
    symlink at this path would send the wrapper's `ftruncate` into a foreign
    file - hence O_NOFOLLOW and a check that a plain file was opened."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o666)
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise BadLockPath(f"{path} is a symlink, the lock must be a plain file")
        if e.errno == errno.EISDIR:
            raise BadLockPath(f"{path} is a directory, the lock must be a plain file")
        raise
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise BadLockPath(f"{path} is not a plain file, the lock must be one")
    return fd


def acquire(path):
    """Take the lock, queueing if it is busy. Returns (fd, seconds waited)."""
    fd = _open_lock(path)
    t0 = time.monotonic()
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(f"waiting for the queue: a full run is already going - {_holder(fd)}",
              flush=True)
        fcntl.flock(fd, fcntl.LOCK_EX)
    waited = time.monotonic() - t0
    info = {"pid": os.getpid(), "cwd": str(ROOT),
            "started": datetime.now().astimezone().isoformat(timespec="seconds")}
    os.ftruncate(fd, 0)
    os.pwrite(fd, json.dumps(info).encode(), 0)
    return fd, waited


def release(fd):
    os.ftruncate(fd, 0)
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


def _descendants(pid):
    r = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid="],
                       check=False, capture_output=True, text=True)
    children: dict[int, list[int]] = {}
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2:
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    out, todo = [], [pid]
    while todo:
        for kid in children.get(todo.pop(), []):
            out.append(kid)
            todo.append(kid)
    return out


def _signal(pid, sig):
    # EPERM: the pid is no longer ours (reused) or, for `killpg` on macOS, the
    # group holds only unreaped zombies - nothing left to kill.
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def kill_tree(proc):
    """Kill the run with all its descendants, including any that left for a
    session of their own.

    `uv run pytest` is a chain, and the lock is only free once the whole chain
    is dead. The tree is frozen first (SIGSTOP) so nobody can spawn a new
    descendant between the walk and the kill, then every member and the whole
    group get SIGKILL. Walking by ppid, not only the group, reaches processes
    that called setsid()."""
    stopped = set()
    for _ in range(3):
        fresh = [p for p in [proc.pid, *_descendants(proc.pid)] if p not in stopped]
        if not fresh:
            break
        for p in fresh:
            _signal(p, signal.SIGSTOP)
        stopped.update(fresh)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    for p in stopped:
        _signal(p, signal.SIGKILL)
    # With a timeout, wait() never blocks on Popen's waitpid lock. A plain
    # wait() here would deadlock when this runs from a signal handler while
    # main() is itself inside wait().
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def _workers(workers, pytest_args):
    """The `-n` of the run, unless the pytest arguments give their own."""
    if any(a in ("-n", "--numprocesses") or a.startswith(("-n", "--numprocesses="))
           for a in pytest_args):
        return []
    return ["-n", str(workers)]


def lint(steps):
    """Run every lint step from the root of the clone; the ones that failed."""
    failed = []
    for step in steps:
        print(f"lint: {shlex.join(step)}", flush=True)
        if subprocess.run(step, cwd=ROOT, check=False).returncode != 0:
            failed.append(shlex.join(step))
    return failed


def main(argv):
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--max-minutes", type=float, default=DEFAULT_MAX_MINUTES)
    parser.add_argument("--lock-path", default=os.environ.get(LOCK_ENV) or LOCK_PATH)
    parser.add_argument("--cmd")
    parser.add_argument("--lint-cmd", action="append")
    parser.add_argument("--workers",
                        default=os.environ.get(WORKERS_ENV) or str(DEFAULT_WORKERS))
    opts, pytest_args = parser.parse_known_args(argv)
    if not re.fullmatch(r"[0-9]+", opts.workers):
        print(f"REFUSED: workers must be a whole number of 0 or more, not "
              f"{opts.workers!r} (--workers or {WORKERS_ENV}) (rc={REFUSED_RC})",
              flush=True)
        return REFUSED_RC
    cmd = (shlex.split(opts.cmd) if opts.cmd else PYTEST_CMD) + _workers(
        opts.workers, pytest_args) + pytest_args
    failed = lint([shlex.split(s) for s in opts.lint_cmd] if opts.lint_cmd else LINT_CMDS)
    if failed:
        print(f"LINT FAILED: {'; '.join(failed)} - the tests did not run, the lock "
              f"was not taken (rc={LINT_RC})", flush=True)
        return LINT_RC

    proc = None

    def on_signal(signum, _frame):
        # The tree dies HERE, before SystemExit unwinds into release(): freeing
        # the lock while any of the run lives would let the next run start
        # on top of it.
        if proc is not None and proc.poll() is None:
            kill_tree(proc)
        raise SystemExit(128 + signum)

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)

    try:
        fd, waited = acquire(opts.lock_path)
    except BadLockPath as e:
        print(f"REFUSED: {e} (rc={REFUSED_RC})", flush=True)
        return REFUSED_RC
    t0 = time.monotonic()
    try:
        print(f"full run: {shlex.join(cmd)} (clone {ROOT})", flush=True)
        # pass_fds: the run keeps the lock if the wrapper is SIGKILLed (the
        # handler cannot run then). start_new_session: the run gets its own
        # process group, so kill_tree can take the group as well as the walk.
        proc = subprocess.Popen(cmd, cwd=ROOT, start_new_session=True,
                                pass_fds=(fd,))
        # wait() with a timeout, never a plain one: see kill_tree.
        try:
            rc = proc.wait(timeout=opts.max_minutes * 60)
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            print(f"CEILING: the run went over {opts.max_minutes:g} min - it and "
                  f"its descendants are killed, the lock is free (rc={TIMEOUT_RC})",
                  flush=True)
            rc = TIMEOUT_RC
    finally:
        release(fd)
    print(f"queue wait: {_fmt(waited)} | run: {_fmt(time.monotonic() - t0)}",
          flush=True)
    # The guard's tests are skipped then, which a green run does not show.
    skipped = why_no_guard(os.environ)
    if skipped:
        print(f"GUARD NOT RUN: {skipped}", flush=True)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
