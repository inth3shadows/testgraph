"""The shared run discipline for automated e2e runs (epic #162, #157 step 0b).

Every automated run that drives a target's real environment (the Gate A check,
the kill check, `seed_regressions --e2e`, the nightly) goes through `session()`
so that it never touches a working tree, dev server or database a human uses,
and never leaves one behind:

  lock      one flock for all automated runs; held -> Skipped
  worktree  `<main's parent>/tg-e2e-<target>`, detached, created once.
            `.codegraph` and untracked
            dependencies such as `frontend/node_modules` (symlinks into the main
            checkout) are listed in the common `info/exclude`: a trailing-slash
            .gitignore rule does not match a symlink, `init`'s own .gitignore
            does not ignore itself, and `git clean -fd` keeps excluded paths.
  preflight `git status --porcelain` empty (else Refused); the automated ports
            free (else Skipped)
  checkout  `git checkout --detach <sha>`
  contract  `env_script contract` must list every TG_E2E_* variable this run
            sets. A sha from before the target adopted the contract would use
            the developer's ports and database, so it is Refused.
  index     a fresh `codegraph init` of the worktree, after every checkout and
            every mutant commit (`Env.sync`): `sync` cannot be shown to bring
            an index current across shas, so, as in harness/_worktree.py (#52),
            every verdict rests on an index built from what is on disk.
  (shared)  `info/exclude` is the repo's common one: a developer's checkout
            also stops seeing an untracked `/.codegraph` (and the link paths).
  env       `TG_E2E_*` ports, database name and Vite cache dir, plus the
            registry's `env_paths`; the target's own `env_script up` provisions
            the database (testgraph invokes the environment, never builds it:
            decision #8)
  finally   stop what is still running in the worktree (any process of ours
            whose cwd is inside it: Playwright starts its dev servers in their
            own sessions, out of reach of a process-group kill), `git reset --hard`, back to the sha that ran `up`,
            `env_script down` from that sha (which must not need untracked,
            non-ignored files: the tree is cleaned before it) (skipped, as a leftover, if that
            checkout fails: another sha's script could take down the developer's
            container), `git clean -fd`, then a check that the tree is clean and
            the ports are free. Anything left is in `Env.leftovers`, and on any
            exception that leaves the session as `err.leftovers` (a Refused also
            names it), never raised over the body's own result.

Skipped is neither a pass nor a refusal (the box was busy). Refused means the
environment could not be trusted for this run.

The target's facts come from its registry's `e2e` block (verify reads only
runner, cwd and config from it):

  "env_script": "frontend/e2e/real/env.sh",   contract | up | down
  "links":      ["frontend/node_modules"],     symlinked from the main checkout
  "env_paths":  {"HONEYSLATE_PY": "backend/.venv/bin/python"},  main-checkout paths
  "vite_cache": "frontend/.vite/tg-e2e"        exported as TG_E2E_VITE_CACHE

CLI, for a one-command gate run (`{wt}` in the command becomes the worktree):

  python3 -m harness.e2e_env --registry journeys/honeyslate.json \\
      --repo ~/personal_projects/honeyslate/main --sha <sha> -- \\
      python3 -m testgraph.verify --repo {wt} --base <b> --head <sha> \\
      --registry journeys/honeyslate.json --runner playwright --dry-run

(`--registry`: the worktree is named tg-e2e-<target>, so verify cannot find
the registry from its name.)

Signals: while a session is open (main thread), SIGTERM/SIGHUP/SIGINT are
deferred: setup and teardown steps always finish (each bounded by a timeout),
and the session raises _Signalled at the next safe point. The one place a
signal interrupts at once is the wait on a command started by `run_command`:
it is forwarded to that command's process group, which gets GRACE_SECONDS
before SIGKILL. Every subprocess runs in its own session, so a terminal's
Ctrl-C or hangup reaches only this process.

Exit codes: the command's own, or 2 refused (as verify), 75 skipped (busy, try
later), 70 environment left behind (wins over every other code), 127 command
could not start, 128+N stopped by signal N.

Stdlib only, like the rest of testgraph (decision #739).
"""
import argparse
import contextlib
import fcntl
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

BACKEND_PORT = 18000
FRONTEND_PORT = 15173
PG_PORT = 55434
PORTS = (BACKEND_PORT, FRONTEND_PORT, PG_PORT)
LOCK_PATH = os.path.expanduser("~/.local/state/testgraph/e2e.lock")
WORKTREE_PREFIX = "tg-e2e-"
CONTRACT_VARS = ("TG_E2E_BACKEND_PORT", "TG_E2E_FRONTEND_PORT",
                 "TG_E2E_PG_PORT", "TG_E2E_PG_NAME")
EXIT_REFUSED = 2  # the same code verify uses for a refusal
EXIT_LEFTOVERS = 70  # EX_SOFTWARE: the run is over, its environment is not
EXIT_SKIPPED = 75  # EX_TEMPFAIL: try again later; not a verdict
EXIT_NOT_STARTED = 127
GRACE_SECONDS = 10
STEP_TIMEOUT = 1800  # one setup step (`codegraph init` of a large repo, `up`)
TEARDOWN_TIMEOUT = 120  # one teardown step: a wedged `docker rm` is a leftover
STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
EXIT_TIMEOUT = 124


class Skipped(Exception):
    """The environment is busy (lock held, port in use). Not a verdict."""


class Refused(Exception):
    """The environment cannot be trusted for this run."""


class _Signalled(BaseException):
    """SIGTERM/SIGHUP turned into an exception, so `finally` (teardown) runs."""

    def __init__(self, signum):
        super().__init__(signum)
        self.signum = signum


def _say(msg):
    """Print to stderr; a closed terminal (the SIGHUP case) must not turn the
    exit code into a traceback."""
    with contextlib.suppress(OSError, ValueError):
        print(msg, file=sys.stderr, flush=True)


# Deferred signals: `pending` is the first stop signal received; `armed` is
# True only while run_command waits on its command, the one place it raises.
# `received` keeps the last session's signal after it closes, so a run that
# ends Skipped or Refused still reports that it was told to stop.
_state = {"pending": None, "armed": False, "received": None}


def _on_signal(signum, _frame):
    if _state["pending"] is None:
        _state["pending"] = signum
        if not _state["armed"]:
            # os.write, not print: a print here can land inside another
            # print to stderr and raise "reentrant call".
            with contextlib.suppress(OSError):
                os.write(2, f"signal {signum}: stopping after the current step\n".encode())
    if _state["armed"]:
        _state["armed"] = False  # raise once
        raise _Signalled(_state["pending"])


def _raise_pending():
    if _state["pending"] is not None:
        raise _Signalled(_state["pending"])


@contextlib.contextmanager
def _deferred_signals():
    """Install the deferring handler for the block (main thread only, where
    Python can set handlers; elsewhere signals keep their usual effect)."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {}
    _state.update(pending=None, armed=False, received=None)
    try:
        for sig in STOP_SIGNALS:
            if signal.getsignal(sig) is signal.SIG_IGN:
                continue  # nohup, a background job: keep ignoring it
            previous[sig] = signal.signal(sig, _on_signal)
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        _state.update(armed=False, received=_state["pending"], pending=None)


def _stop_group(proc, signum, grace=None):
    """Send `signum` to `proc`'s process group, give it `grace` seconds, then
    SIGKILL whatever is left. Reaps `proc` itself."""
    grace = GRACE_SECONDS if grace is None else grace
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signum)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        proc.poll()  # reap the leader, or the group never empties
        try:
            os.killpg(proc.pid, 0)
        except (ProcessLookupError, PermissionError):
            break
        time.sleep(0.05)
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


# Inherited variables that would point a command somewhere else: git's
# repo-locating ones (a git hook exports GIT_DIR, and `git -C` does not
# override it: teardown's `reset --hard` would hit the caller's repo) and
# libpq's, which redirect a connection even when the URL names a host.
_REDIRECTS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
              "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX",
              "GIT_NAMESPACE", "GIT_CEILING_DIRECTORIES",
              "PGHOST", "PGHOSTADDR", "PGPORT", "PGSERVICE", "PGDATABASE")


def _clean_env(base=None):
    env = dict(os.environ if base is None else base)
    for key in _REDIRECTS:
        env.pop(key, None)
    return env


def _run(cmd, cwd=None, env=None, timeout=STEP_TIMEOUT):
    """Run a command to completion in its own session, output captured. One
    that cannot start comes back as exit 127, one that runs past `timeout` is
    killed (group and all) and comes back as 124: never an exception."""
    # Files, not pipes: a daemon the command detaches (setsid) would hold a
    # pipe open after the command exits, and reading it would never end.
    env = _clean_env(env)
    with contextlib.ExitStack() as files:
        try:
            out = files.enter_context(tempfile.TemporaryFile())
            err = files.enter_context(tempfile.TemporaryFile())
            proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                    stdout=out, stderr=err, start_new_session=True)
        except OSError as exc:  # missing, not executable, out of fds, TMPDIR full
            return subprocess.CompletedProcess(cmd, EXIT_NOT_STARTED, "", str(exc))
        try:
            rc = proc.wait(timeout=timeout)
            note = ""
        except subprocess.TimeoutExpired:
            _stop_group(proc, signal.SIGKILL, grace=1)
            rc, note = EXIT_TIMEOUT, f"timed out after {timeout}s; "

        def text(fh):
            fh.seek(0)
            return fh.read().decode("utf-8", "replace")
        return subprocess.CompletedProcess(cmd, rc, text(out), note + text(err))


def _git(wt, *args, timeout=STEP_TIMEOUT):
    """git in `wt` with hooks off: a target's own post-checkout hook (honeyslate
    runs `codegraph sync` and a backgrounded reindex) would run inside our
    checkouts, eat the teardown's timeout and outlive the run."""
    return _run(["git", "-c", "core.hooksPath=/dev/null", "-C", wt, *args], timeout=timeout)


def _relpath(value, key):
    """A repo-relative path that stays inside the repo (lexically), or Refused.
    `_inside` re-checks it on disk, where a symlinked component could escape."""
    if (not isinstance(value, str) or not value or os.path.isabs(value)
            or os.path.normpath(value).split(os.sep)[0] == ".."):
        raise Refused(f"registry e2e.{key} must be a repo-relative path inside "
                      f"the repo, got {value!r}")
    return os.path.normpath(value)


def _inside(root, rel, follow_last=True):
    """`root/rel`, refused if a symlink takes it outside `root`. With
    follow_last False only the parent directories are resolved: a venv's
    `bin/python` is itself a link to the system interpreter, legitimately."""
    path = os.path.join(root, rel)
    real = os.path.realpath(path if follow_last else os.path.dirname(path))
    base = os.path.realpath(root)
    if os.path.commonpath([real, base]) != base:
        raise Refused(f"{rel} resolves outside {root} ({real})")
    return path


def target(registry):
    """The isolation facts from a registry's `e2e` block, validated."""
    e2e = registry.get("e2e")
    if not isinstance(e2e, dict):
        raise Refused("registry has no e2e block")
    name = registry.get("target")
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", name):
        raise Refused(f"registry target must be a plain name ([a-zA-Z0-9_-]), got {name!r}")
    links = e2e.get("links", [])
    env_paths = e2e.get("env_paths", {})
    if not isinstance(links, list):
        raise Refused(f"registry e2e.links must be a list, got {links!r}")
    if not isinstance(env_paths, dict) or not all(
            isinstance(k, str) and k for k in env_paths):
        raise Refused(f"registry e2e.env_paths must map names to paths, got {env_paths!r}")
    clash = [k for k in env_paths
             if not re.fullmatch(r"[A-Z][A-Z0-9_]*", k) or k in _REDIRECTS or k == "PATH"
             or k.startswith(("TG_E2E_", "GIT_", "LD_", "DYLD_", "PYTHON"))]
    if clash:
        raise Refused(f"registry e2e.env_paths may only set the target's own variables, "
                      f"not {clash}")
    vite = e2e.get("vite_cache")
    return {
        "name": name,
        "env_script": _relpath(e2e.get("env_script"), "env_script"),
        "links": [_relpath(p, "links") for p in links],
        "env_paths": {k: _relpath(v, f"env_paths.{k}") for k, v in env_paths.items()},
        "vite_cache": _relpath(vite, "vite_cache") if vite is not None else None,
    }


def acquire_lock(path):
    """An open, exclusively locked file; Skipped if another run holds it."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fh = open(path, "a")  # noqa: SIM115 - held open for the run, closed by session
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        raise Skipped(f"lock held: {path}")
    return fh


def port_busy(port):
    """True when something accepts connections on localhost:port (v4 or v6)."""
    for host in ("127.0.0.1", "::1"):
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            continue
    return False


def porcelain(wt):
    r = _git(wt, "status", "--porcelain")
    if r.returncode:
        raise Refused(f"git status failed in {wt}: {r.stderr.strip()}")
    return r.stdout.strip()


def _common_dir(path):
    r = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if r.returncode:
        raise Refused(f"cannot find the git dir of {path}: {r.stderr.strip()}")
    return os.path.realpath(r.stdout.strip())


def _exclude(wt, rel):
    """Add `/rel` to the repo's common info/exclude (shared by all worktrees)."""
    path = os.path.join(_common_dir(wt), "info", "exclude")
    line = "/" + rel.replace(os.sep, "/")
    text = ""
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except FileNotFoundError:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    if line in (ln.strip() for ln in text.splitlines()):
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(("\n" if text and not text.endswith("\n") else "") + f"{line}\n")


def ensure_worktree(main, wt, tgt, codegraph):
    """Create the dedicated worktree once and (re)link its untracked
    dependencies. Its index is built by `sync_index` after the checkout."""
    if not os.path.isdir(wt):
        # -f: a hand-deleted dir stays registered. Not `worktree prune`, which
        # would also drop a developer's worktree on an unmounted drive.
        r = _git(main, "worktree", "add", "-f", "--detach", wt, "HEAD")
        if r.returncode:
            raise Refused(f"worktree add failed: {r.stderr.strip()}")
    else:
        top = _git(wt, "rev-parse", "--show-toplevel")
        # `rev-parse` walks up: a stray directory inside the main repo's tree
        # would otherwise pass as its worktree.
        if top.returncode or os.path.realpath(top.stdout.strip()) != os.path.realpath(wt):
            raise Refused(f"{wt} exists but is not a git worktree; remove it and "
                          f"rerun (it is recreated)")
        if _common_dir(wt) != _common_dir(main):
            raise Refused(f"{wt} is a checkout of another repository, not {main}'s")
    _exclude(wt, ".codegraph")
    for rel in tgt["links"]:
        src = _inside(main, rel, follow_last=False)
        dst = os.path.join(wt, rel)
        if not os.path.exists(src):
            raise Refused(f"{rel} is missing in the main checkout ({src}); "
                          f"install it there first")
        if os.path.islink(dst):
            if os.path.realpath(dst) != os.path.realpath(src):
                raise Refused(f"{dst} links somewhere else ({os.readlink(dst)})")
        elif os.path.exists(dst):
            raise Refused(f"{dst} exists and is not a link to the main checkout")
        else:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.symlink(src, dst)
        _exclude(wt, rel)


def _db(wt):
    return os.path.join(wt, ".codegraph", "codegraph.db")


def sync_index(wt, codegraph):
    """Build the worktree's own index from scratch for what is checked out.
    Call after every checkout and every mutant commit. A failed or killed init
    leaves no index behind (the next run builds a new one anyway)."""
    shutil.rmtree(os.path.join(wt, ".codegraph"), ignore_errors=True)
    r = _run([codegraph, "init", "-y", wt])
    if r.returncode or not os.path.exists(_db(wt)):
        shutil.rmtree(os.path.join(wt, ".codegraph"), ignore_errors=True)
        raise Refused(f"codegraph init failed in {wt} (exit {r.returncode}): "
                      f"{(r.stderr or r.stdout).strip()[-300:]}")


def build_env(main, wt, tgt, ports=PORTS, base=None):
    """The run's environment. `ports` is (backend, frontend, postgres): the
    same tuple the preflight and teardown check, so they cannot drift apart."""
    backend, frontend, pg = ports
    env = {k: v for k, v in _clean_env(base).items() if not k.startswith("TG_E2E_")}
    env.update({
        "TG_E2E_BACKEND_PORT": str(backend),
        "TG_E2E_FRONTEND_PORT": str(frontend),
        "TG_E2E_PG_PORT": str(pg),
        "TG_E2E_PG_NAME": f"{tgt['name']}-e2e-pg-tg",
    })
    if tgt["vite_cache"]:
        env["TG_E2E_VITE_CACHE"] = os.path.join(wt, tgt["vite_cache"])
    for key, rel in tgt["env_paths"].items():
        path = _inside(main, rel, follow_last=False)
        if not os.path.exists(path):
            raise Refused(f"env_paths.{key}: {path} does not exist in the main checkout")
        env[key] = path
    return env


def check_contract(script, wt, env, tgt, sha):
    """Refuse a checkout whose env_script does not declare every TG_E2E_*
    variable this run sets: its config would ignore them and use the
    developer's ports and database (and `down` would remove their container)."""
    need = set(CONTRACT_VARS) | ({"TG_E2E_VITE_CACHE"} if tgt["vite_cache"] else set())
    # Read before running: a pre-contract script whose default branch is `up`
    # would start the developer's environment when asked for `contract`.
    text = _git(wt, "show", f"HEAD:{tgt['env_script']}")
    if text.returncode or "TG_E2E_" not in text.stdout:
        raise Refused(f"{tgt['env_script']} at {sha} never mentions TG_E2E_*: it predates "
                      f"the contract; refusing to run it")
    r = _run([script, "contract"], cwd=wt, env=env)
    if r.returncode:
        raise Refused(f"{tgt['env_script']} contract at {sha} exited {r.returncode}: "
                      f"{(r.stderr or r.stdout).strip()[-300:]}; refusing to run it")
    honoured = set(r.stdout.split())
    missing = sorted(need - honoured)
    if missing:
        raise Refused(f"{tgt['env_script']} at {sha} does not declare the TG_E2E_* "
                      f"contract (missing {', '.join(missing)}); refusing to run it")


class Env:
    """What a session yields: the worktree, the env to run commands with,
    `sync()` for mutant commits, and `leftovers`, filled in at exit."""

    def __init__(self, wt, env, codegraph):
        self.wt = wt
        self.env = env
        self.leftovers = []
        self.torn_down = False
        self.up_sha = None
        self._codegraph = codegraph

    def sync(self):
        sync_index(self.wt, self._codegraph)

    @staticmethod
    def check_signal():
        """A safe point for a body: raise _Signalled if a stop signal came in.
        Signals are deferred inside a session; only run_command's wait is
        interrupted at once, so a long body of its own calls this between steps."""
        _raise_pending()


def _proc_stat(pid):
    """(tty_nr, starttime) from /proc/<pid>/stat, or None."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            fields = fh.read().rsplit(")", 1)[1].split()
        return int(fields[4]), int(fields[19])
    except (OSError, IndexError, ValueError):
        return None


def _alive(pid):
    """Running; a zombie (exited, waiting for its parent) counts as gone."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, ValueError):
        return False


def _ancestors():
    pids, pid = set(), os.getpid()
    while pid > 1:
        pids.add(pid)
        try:
            with open(f"/proc/{pid}/status", encoding="utf-8") as fh:
                pid = int(next(ln for ln in fh if ln.startswith("PPid:")).split()[1])
        except (OSError, StopIteration, ValueError):
            break
    return pids


def _strays(wt):
    """{pid: starttime} for our processes (same user, not an ancestor) that
    have no terminal and whose cwd is inside the dedicated worktree: dev
    servers a command started in sessions of their own, this run's or a killed
    earlier run's. A developer's shell or editor there has a terminal and is
    spared. Linux only: without /proc this finds nothing (the port check still
    reports)."""
    base = os.path.realpath(wt)
    found = {}
    if not os.path.isdir("/proc/self"):
        return found
    skip = _ancestors()
    for name in os.listdir("/proc"):
        if not name.isdigit() or int(name) in skip:
            continue
        pid = int(name)
        st = _proc_stat(pid)
        if st is None or st[0] != 0:
            continue
        try:
            if os.stat(f"/proc/{pid}").st_uid != os.getuid():
                continue
            cwd = os.path.realpath(os.readlink(f"/proc/{pid}/cwd"))
        except OSError:
            continue
        if cwd == base or cwd.startswith(base + os.sep):
            found[pid] = st[1]
    return found


def _stop_strays(wt):
    """Stop the strays (TERM, grace, KILL). Returns the pids that survived."""
    strays = _strays(wt)

    def same(pid):  # still that process, not a reused pid
        st = _proc_stat(pid)
        return st is not None and st[1] == strays[pid] and _alive(pid)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in [p for p in strays if same(p)]:
            with contextlib.suppress(OSError):
                os.kill(pid, sig)
        deadline = time.monotonic() + GRACE_SECONDS
        while time.monotonic() < deadline:
            if not any(same(p) for p in strays):
                return []
            time.sleep(0.05)
    return [p for p in strays if same(p)]


def _stop_strays_into(e):
    survived = _stop_strays(e.wt)
    if survived:
        e.leftovers.append(f"processes in the worktree survived SIGKILL: {survived}")


def _clear_stale_locks(wt):
    """A git killed mid-write (a SIGKILLed group, a killed earlier run) leaves
    its lock, and every later reset/checkout fails on it. Called only once
    nothing of ours runs in the worktree."""
    r = _git(wt, "rev-parse", "--absolute-git-dir")
    gitdir = r.stdout.strip() if r.returncode == 0 else ""
    for name in ("index.lock", "HEAD.lock") if gitdir else ():
        with contextlib.suppress(OSError):  # a lock we cannot remove: git will say
            os.remove(os.path.join(gitdir, name))


def _teardown(e, tgt, ports, up_sha):
    """Undo the run. `down` runs only from the sha that ran `up` (the body may
    have committed a mutant or checked out another sha with another script).
    Every command is bounded by TEARDOWN_TIMEOUT. Each step is guarded on its
    own: a failing step is a leftover, and the steps after it still run (above
    all `down` and the port check)."""
    e.torn_down = True

    def git(*args):
        return _git(e.wt, *args, timeout=TEARDOWN_TIMEOUT)

    def restore():
        r = git("reset", "--hard", "-q")
        if r.returncode:
            e.leftovers.append(f"git reset failed: {r.stderr.strip()}")
        # Untracked files survive the reset; one at a path up_sha tracks would
        # block the checkout below, and with it `down`.
        git("clean", "-fdq")

    def down():
        if not up_sha:
            return
        r = git("checkout", "-q", "--detach", up_sha)
        head = git("rev-parse", "HEAD").stdout.strip()
        if r.returncode or head != up_sha:
            e.leftovers.append(f"checkout {up_sha} for teardown failed, so env_script "
                               f"down was not run: {r.stderr.strip()}")
            return
        d = _run([os.path.join(e.wt, tgt["env_script"]), "down"], cwd=e.wt,
                 env=e.env, timeout=TEARDOWN_TIMEOUT)
        if d.returncode:
            e.leftovers.append(f"env_script down exited {d.returncode}: "
                               f"{(d.stderr or d.stdout).strip()[:200]}")

    def check_tree():
        r = git("clean", "-fdq")
        if r.returncode:
            e.leftovers.append(f"git clean failed: {r.stderr.strip()}")
        r = git("status", "--porcelain")
        dirty = r.stdout.strip() if r.returncode == 0 else f"git status failed: {r.stderr.strip()}"
        if dirty:
            e.leftovers.append(f"worktree not clean after reset: {dirty[:200]}")

    def check_ports():
        busy = [p for p in ports if port_busy(p)]
        if busy:
            e.leftovers.append(f"ports still held: {busy}")

    for step in (lambda: _stop_strays_into(e), lambda: _clear_stale_locks(e.wt),
                 restore, down, check_tree, check_ports):
        try:
            step()
        except Exception as err:  # noqa: BLE001 - never lose a step or the report
            e.leftovers.append(f"teardown step failed: {type(err).__name__}: {err}")


def _setup(e, tgt, sha):
    """Check out `sha`, vet its env_script, sync the index, run `up`, with a
    safe point for a deferred signal between steps. Sets `e.up_sha` before
    `up` (which may half-succeed)."""
    wt = e.wt
    _clear_stale_locks(wt)  # from an earlier run killed before its teardown
    r = _git(wt, "checkout", "-q", "--detach", sha)
    if r.returncode:
        raise Refused(f"checkout {sha} failed: {r.stderr.strip()}")
    script = os.path.join(wt, tgt["env_script"])
    if not os.path.isfile(script):
        raise Refused(f"env_script {tgt['env_script']} does not exist at {sha}")
    _inside(wt, tgt["env_script"])
    check_contract(script, wt, e.env, tgt, sha)
    _raise_pending()
    e.sync()
    _raise_pending()
    head = _git(wt, "rev-parse", "HEAD")
    if head.returncode or not head.stdout.strip():
        raise Refused(f"cannot read HEAD in {wt}: {head.stderr.strip()}")
    e.up_sha = head.stdout.strip()
    up = _run([script, "up"], cwd=wt, env=e.env)
    if up.returncode:
        raise Refused(f"env_script up exited {up.returncode}: "
                      f"{(up.stderr or up.stdout).strip()[-300:]}")
    _raise_pending()


def _attach(err, e):
    """Put the teardown's outcome on the exception leaving the session."""
    with contextlib.suppress(AttributeError, TypeError):
        err.leftovers, err.torn_down = e.leftovers, e.torn_down


@contextlib.contextmanager
def session(registry, main, sha, codegraph="codegraph", lock_path=None, ports=None):
    """Run a block in the dedicated, isolated environment at `sha`. Raises
    Skipped or Refused before the block runs; never leaves the environment up
    without saying so. `ports` is (backend, frontend, postgres). A stop signal
    received while it is open (main thread) is raised as _Signalled once the
    environment is torn down, or at once inside run_command's wait."""
    tgt = target(registry)
    lock_path = LOCK_PATH if lock_path is None else lock_path
    ports = PORTS if ports is None else tuple(ports)
    if len(ports) != 3:
        raise ValueError(f"ports must be (backend, frontend, postgres), got {ports!r}")
    main = os.path.abspath(os.path.expanduser(main))
    wt = os.path.join(os.path.dirname(main), WORKTREE_PREFIX + tgt["name"])
    with _deferred_signals():
        lock = acquire_lock(lock_path)
        try:
            top = _git(main, "rev-parse", "--show-toplevel")
            if top.returncode or os.path.realpath(top.stdout.strip()) != os.path.realpath(main):
                raise Refused(f"--repo {main} is not the top of a git checkout "
                              f"(the worktree goes next to it)")
            # Resolved here: `HEAD` or `HEAD~1` inside the worktree would mean
            # the previous run's sha, not the main checkout's.
            r = _git(main, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
            if r.returncode:
                raise Refused(f"checkout {sha} failed: not a commit in {main}")
            sha = r.stdout.strip()
            ensure_worktree(main, wt, tgt, codegraph)
            # A run killed outright (OOM, SIGKILL) skipped its teardown: its dev
            # servers would hold the ports, and every later run be Skipped.
            stale = _stop_strays(wt)
            if stale:
                raise Refused(f"processes left in {wt} survived SIGKILL: {stale}")
            dirty = porcelain(wt)
            if dirty:
                raise Refused(f"{wt} is not clean, refusing to run: {dirty[:200]}")
            busy = [p for p in ports if port_busy(p)]
            if busy:
                raise Skipped(f"ports in use: {busy}. If this persists, see what holds "
                              f"them (`ss -ltnp`); a database container an earlier run "
                              f"left is removed by `{tgt['env_script']} down` with "
                              f"TG_E2E_PG_NAME={tgt['name']}-e2e-pg-tg")
            e = Env(wt, build_env(main, wt, tgt, ports), codegraph)
            _raise_pending()
            # From the checkout on, every way out (body result, Refused, signal,
            # generator close) runs the teardown exactly once.
            try:
                _setup(e, tgt, sha)
                yield e
            except BaseException as err:
                _teardown(e, tgt, ports, e.up_sha)
                _attach(err, e)
                if isinstance(err, Refused) and e.leftovers:
                    new = Refused(f"{err}; left behind: {'; '.join(e.leftovers)}")
                    _attach(new, e)
                    raise new from err
                raise
            _teardown(e, tgt, ports, e.up_sha)
            if _state["pending"] is not None:
                sig = _Signalled(_state["pending"])
                _attach(sig, e)
                raise sig
        finally:
            lock.close()


def run_command(cmd, env):
    """Run `cmd` in its own process group and return its exit code (128+N if
    a signal killed it, 127 if it cannot start). A stop signal during the wait
    is forwarded to the group, then raised as _Signalled. Whatever the command
    leaves running in its group is stopped after it exits."""
    _raise_pending()
    try:
        proc = subprocess.Popen(cmd, env=env, start_new_session=True)
    except OSError as err:
        _say(f"command could not start: {err}")
        return EXIT_NOT_STARTED
    forward = signal.SIGTERM
    try:
        try:
            _state["armed"] = True
            _raise_pending()  # one that came in before the wait
            rc = proc.wait()
        finally:
            _state["armed"] = False
    except _Signalled as sig:
        forward = sig.signum
        raise
    finally:
        _stop_group(proc, forward)
    return 128 - rc if rc < 0 else rc


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--registry", required=True)
    ap.add_argument("--repo", required=True, help="the target's main checkout")
    ap.add_argument("--sha", required=True)
    ap.add_argument("--codegraph", default="codegraph")
    ap.add_argument("command", nargs=argparse.REMAINDER,
                    help="-- then the command; {wt} becomes the worktree path")
    args = ap.parse_args(argv)
    cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not cmd:
        ap.error("give a command after --")
    leftovers = []
    _state["received"] = None  # never an earlier run's signal
    try:
        with open(args.registry, encoding="utf-8") as fh:
            registry = json.load(fh)
        with session(registry, args.repo, args.sha, args.codegraph) as e:
            rc = run_command([c.replace("{wt}", e.wt) for c in cmd], e.env)
        leftovers = e.leftovers
    except Skipped as err:
        _say(f"skipped: {err}")
        rc = EXIT_SKIPPED
    except Refused as err:
        _say(f"refused: {err}")
        rc = EXIT_REFUSED
        leftovers = getattr(err, "leftovers", [])
    except _Signalled as err:
        rc = 128 + err.signum
        leftovers = getattr(err, "leftovers", [])
        _say(f"stopped by signal {err.signum}; " + (
            "teardown ran" if getattr(err, "torn_down", False)
            else "stopped before anything was set up"))
    except Exception as err:  # noqa: BLE001 - an exit code, never a traceback
        _say(f"refused: {type(err).__name__}: {err}")
        rc = EXIT_REFUSED
        leftovers = getattr(err, "leftovers", [])
    received, _state["received"] = _state["received"], None
    if received is not None and rc != 128 + received:
        _say(f"signal {received} came in during the run; exit {rc} -> {128 + received}")
        rc = 128 + received
    for item in leftovers:
        _say(f"LEFTOVER: {item}")
    if leftovers:
        _say(f"exit {rc}; exiting {EXIT_LEFTOVERS} for the leftovers")
        return EXIT_LEFTOVERS
    return rc


if __name__ == "__main__":
    sys.exit(main())
