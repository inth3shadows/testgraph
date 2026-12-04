"""harness/e2e_env.py: the shared run discipline (#157 step 0b).

Hermetic: a throwaway git repo stands in for the target, and a fake `codegraph`
and env script log what they were asked to do. No Docker, no network, no real
index.
"""
import contextlib
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT_DIR)
from harness import e2e_env  # noqa: E402
from testgraph import e2e  # noqa: E402

FAKE_CODEGRAPH = r"""#!/bin/sh
# Fake codegraph: logs each call; `status` reports FAKE_CG_BUILT / FAKE_CG_CURRENT.
cmd=$1; shift
for a in "$@"; do wt=$a; done
echo "codegraph $cmd" >> "$FAKE_LOG"
case $cmd in
  init) mkdir -p "$wt/.codegraph" && printf '*\n!.gitignore\n' > "$wt/.codegraph/.gitignore" \
        && : > "$wt/.codegraph/codegraph.db"
        [ -z "$FAKE_CG_INIT_FAIL" ] || exit 1 ;;
  sync) [ -z "$FAKE_CG_SYNC_FAIL" ] || exit 1 ;;
  status) printf '{"index": {"builtWithExtractionVersion": %s, "currentExtractionVersion": %s}}\n' \
          "${FAKE_CG_BUILT:-31}" "${FAKE_CG_CURRENT:-31}" ;;
esac
"""

ENV_SCRIPT = r"""#!/bin/sh
if [ "$1" = contract ]; then
  echo TG_E2E_BACKEND_PORT TG_E2E_FRONTEND_PORT TG_E2E_PG_PORT TG_E2E_PG_NAME TG_E2E_VITE_CACHE
  exit 0
fi
echo "env $1 $TG_E2E_PG_NAME $TG_E2E_PG_PORT" >> "$FAKE_LOG"
[ "$1" != up ] || [ -z "$FAKE_UP_SLEEP" ] || { sleep "$FAKE_UP_SLEEP"; echo "env up-done" >> "$FAKE_LOG"; }
[ "$1" != up ] || [ -z "$FAKE_UP_FAIL" ] || exit 3
[ "$1" != down ] || [ -z "$FAKE_DOWN_SLEEP" ] || { sleep "$FAKE_DOWN_SLEEP"; echo "env down-done" >> "$FAKE_LOG"; }
[ "$1" != down ] || [ -z "$FAKE_DOWN_FAIL" ] || exit 5
"""

# A script from before the target adopted the TG_E2E_* contract.
OLD_ENV_SCRIPT = r"""#!/bin/sh
case "$1" in
  up|down) echo "old-env $1" >> "$FAKE_LOG" ;;
  *) echo "usage: $0 up|down" >&2; exit 2 ;;
esac
"""

REGISTRY = {
    "target": "demo",
    "e2e": {
        "runner": "playwright", "cwd": "frontend",
        "env_script": "frontend/env.sh",
        "links": ["frontend/node_modules"],
        "env_paths": {"DEMO_PY": "backend/py"},
        "vite_cache": "frontend/.vite/tg-e2e",
    },
}


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", cwd, *args],
        check=True, capture_output=True, text=True).stdout.strip()


def free_ports(n):
    """n distinct free ports (all bound at once, so no two are the same)."""
    socks = [socket.socket() for _ in range(n)]
    try:
        for s in socks:
            s.bind(("127.0.0.1", 0))
        return tuple(s.getsockname()[1] for s in socks)
    finally:
        for s in socks:
            s.close()


class E2eEnvTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tg-e2e-env-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.log = os.path.join(self.tmp, "calls.log")
        # No global or system git config: a global `.codegraph` ignore rule
        # (as on the box this was written on) must not hide a dirty tree (T1).
        env = unittest.mock.patch.dict(os.environ, {
            "FAKE_LOG": self.log, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
        env.start()
        self.addCleanup(env.stop)
        self.main = os.path.join(self.tmp, "main")
        self.wt = os.path.join(self.tmp, "tg-e2e-demo")
        os.makedirs(os.path.join(self.main, "frontend"))
        os.makedirs(os.path.join(self.main, "backend"))
        self._write(os.path.join(self.main, "frontend", "env.sh"), ENV_SCRIPT, exe=True)
        self._write(os.path.join(self.main, "frontend", "app.js"), "v1\n")
        self._write(os.path.join(self.main, ".gitignore"), "node_modules/\n.vite/\n")
        git(self.main, "init", "-q", "-b", "main")
        git(self.main, "add", ".")
        git(self.main, "commit", "-qm", "base")
        self.base = git(self.main, "rev-parse", "HEAD")
        self._write(os.path.join(self.main, "frontend", "app.js"), "v2\n")
        git(self.main, "commit", "-qam", "head")
        self.head = git(self.main, "rev-parse", "HEAD")
        # Untracked in main, as installed dependencies are.
        os.makedirs(os.path.join(self.main, "frontend", "node_modules", "pkg"))
        self._write(os.path.join(self.main, "backend", "py"), "", exe=True)
        self.cg = os.path.join(self.tmp, "bin", "codegraph")
        self._write(self.cg, FAKE_CODEGRAPH, exe=True)
        self.lock = os.path.join(self.tmp, "state", "e2e.lock")
        # (backend, frontend, postgres); the fake env script logs the last.
        self.ports = free_ports(3)
        self.port = self.ports[2]
        self.UP = f"env up demo-e2e-pg-tg {self.port}"
        self.DOWN = f"env down demo-e2e-pg-tg {self.port}"

    @staticmethod
    def _write(path, text, exe=False):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        if exe:
            os.chmod(path, 0o755)

    def session(self, sha=None, registry=REGISTRY):
        return e2e_env.session(registry, self.main, sha or self.head, codegraph=self.cg,
                               lock_path=self.lock, ports=self.ports)

    def calls(self):
        try:
            with open(self.log, encoding="utf-8") as fh:
                return [ln.strip() for ln in fh]
        except FileNotFoundError:
            return []

    def test_runs_in_a_dedicated_worktree_at_the_sha_and_cleans_up(self):
        with self.session(self.base) as e:
            self.assertEqual(e.wt, self.wt)
            self.assertEqual(git(self.wt, "rev-parse", "HEAD"), self.base)
            link = os.path.join(self.wt, "frontend", "node_modules")
            self.assertTrue(os.path.islink(link))
            self.assertEqual(git(self.wt, "status", "--porcelain"), "",
                             "the symlinked node_modules must not dirty the tree")
            exported = tuple(int(e.env[f"TG_E2E_{k}_PORT"]) for k in ("BACKEND", "FRONTEND", "PG"))
            self.assertEqual(exported, self.ports, "the ports checked are the ports exported (R2-T9)")
            self.assertEqual(e.env["TG_E2E_PG_NAME"], "demo-e2e-pg-tg")
            self.assertEqual(e.env["TG_E2E_VITE_CACHE"],
                             os.path.join(self.wt, "frontend", ".vite", "tg-e2e"))
            self.assertEqual(e.env["DEMO_PY"], os.path.join(self.main, "backend", "py"))
            self._write(os.path.join(self.wt, "frontend", "app.js"), "mutant\n")
            self._write(os.path.join(self.wt, "scratch.txt"), "x\n")
        self.assertEqual(e.leftovers, [])
        self.assertEqual(git(self.wt, "status", "--porcelain"), "")
        self.assertTrue(os.path.islink(os.path.join(self.wt, "frontend", "node_modules")),
                        "git clean -fd must keep the excluded link")
        self.assertEqual(self.calls(), [
            "codegraph init", self.UP, self.DOWN])
        exclude = os.path.join(self.main, ".git", "info", "exclude")
        with open(exclude, encoding="utf-8") as fh:
            self.assertIn("/frontend/node_modules", fh.read().split("\n"))
        with open(os.path.join(self.main, "frontend", "app.js"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "v2\n", "the main checkout is never touched")

    def test_second_session_reuses_the_worktree_with_a_fresh_index(self):
        with self.session(self.base):
            pass
        with self.session(self.head) as e:
            self.assertEqual(git(e.wt, "rev-parse", "HEAD"), self.head)
            e.sync()  # a mutant commit: another fresh index
        self.assertEqual(self.calls().count("codegraph init"), 3)
        self.assertNotIn("codegraph sync", self.calls())
        with open(os.path.join(self.main, ".git", "info", "exclude"), encoding="utf-8") as fh:
            self.assertEqual(fh.read().count("/frontend/node_modules"), 1)

    def test_lock_held_is_skipped_and_runs_nothing(self):
        held = e2e_env.acquire_lock(self.lock)
        self.addCleanup(held.close)
        with self.assertRaisesRegex(e2e_env.Skipped, "lock held"):
            with self.session():
                self.fail("the body must not run")
        self.assertEqual(self.calls(), [])

    def test_busy_port_is_skipped(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", self.port))
        srv.listen()
        self.addCleanup(srv.close)
        with self.assertRaisesRegex(e2e_env.Skipped, str(self.port)):
            with self.session():
                self.fail("the body must not run")
        self.assertNotIn(self.UP, self.calls())

    def test_dirty_worktree_refuses(self):
        with self.session():
            pass
        self._write(os.path.join(self.wt, "left.txt"), "x\n")
        with self.assertRaisesRegex(e2e_env.Refused, "not clean"):
            with self.session():
                self.fail("the body must not run")
        self.assertTrue(os.path.exists(os.path.join(self.wt, "left.txt")),
                        "a refusal must not destroy what it found")

    def test_failing_body_still_tears_down(self):
        with self.assertRaisesRegex(RuntimeError, "boom"):
            with self.session() as e:
                self._write(os.path.join(e.wt, "frontend", "app.js"), "mutant\n")
                raise RuntimeError("boom")
        self.assertEqual(self.calls()[-1], self.DOWN)
        self.assertEqual(git(self.wt, "status", "--porcelain"), "")
        self.assertEqual(e.leftovers, [])

    def test_failed_env_up_refuses_and_still_runs_down(self):
        with unittest.mock.patch.dict(os.environ, {"FAKE_UP_FAIL": "1"}):
            with self.assertRaisesRegex(e2e_env.Refused, "env_script up exited 3"):
                with self.session():
                    self.fail("the body must not run")
        self.assertEqual(self.calls()[-1], self.DOWN)

    def test_unknown_sha_refuses(self):
        with self.assertRaisesRegex(e2e_env.Refused, "checkout"):
            with self.session("0" * 40):
                self.fail("the body must not run")
        self.assertNotIn(self.DOWN, self.calls(),
                         "no env_script ran, so there is nothing to take down")

    def test_a_port_still_held_after_the_body_is_a_leftover(self):
        with self.session() as e:
            srv = socket.socket()
            srv.bind(("127.0.0.1", self.port))
            srv.listen()
            self.addCleanup(srv.close)
        self.assertEqual(e.leftovers, [f"ports still held: [{self.port}]"])

    def test_missing_main_checkout_dependency_refuses(self):
        shutil.rmtree(os.path.join(self.main, "frontend", "node_modules"))
        with self.assertRaisesRegex(e2e_env.Refused, "missing in the main checkout"):
            with self.session():
                pass

    def test_registry_shapes_are_validated(self):
        bad = [
            {"target": "demo"},
            {"target": "demo", "e2e": {"runner": "playwright"}},
            {"target": "demo", "e2e": {"env_script": "/abs/env.sh"}},
            {"target": "demo", "e2e": {"env_script": "../out.sh"}},
            {"target": "demo", "e2e": {"env_script": "e.sh", "links": "node_modules"}},
            {"target": "demo", "e2e": {"env_script": "e.sh", "links": ["../x"]}},
            {"target": "demo", "e2e": {"env_script": "e.sh", "env_paths": {"P": "/x"}}},
            {"e2e": {"env_script": "e.sh"}},
        ]
        for reg in bad:
            with self.subTest(reg=reg), self.assertRaises(e2e_env.Refused):
                e2e_env.target(reg)
        tgt = e2e_env.target({"target": "demo", "e2e": {"env_script": "e.sh"}})
        self.assertEqual((tgt["links"], tgt["env_paths"], tgt["vite_cache"]), ([], {}, None))

    def test_cli_substitutes_the_worktree_and_passes_the_exit_code(self):
        reg = os.path.join(self.tmp, "reg.json")
        with open(reg, "w", encoding="utf-8") as fh:
            json.dump(REGISTRY, fh)
        probe = ("import os,sys; sys.exit(0 if os.path.isdir(sys.argv[1]) and "
                 "os.environ['TG_E2E_PG_PORT'] == '%d' else 9)") % self.port
        args = ["--registry", reg, "--repo", self.main, "--sha", self.head,
                "--codegraph", self.cg, "--", sys.executable, "-c", probe, "{wt}"]
        with unittest.mock.patch.object(e2e_env, "LOCK_PATH", self.lock), \
                unittest.mock.patch.object(e2e_env, "PORTS", self.ports):
            self.assertEqual(e2e_env.main(args), 0)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = e2e_env.main(args[:5] + ["0" * 40] + args[6:])
            self.assertEqual(rc, e2e_env.EXIT_REFUSED)
            self.assertIn("refused: checkout", err.getvalue())
            held = e2e_env.acquire_lock(self.lock)
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(e2e_env.main(args), e2e_env.EXIT_SKIPPED)
            finally:
                held.close()


    # --- round-1 review findings (T1-T13) ---

    def _commit_in_main(self, rel, text, exe=False, msg="change"):
        self._write(os.path.join(self.main, rel), text, exe=exe)
        git(self.main, "add", rel)
        git(self.main, "commit", "-qm", msg)
        return git(self.main, "rev-parse", "HEAD")

    def test_t1_real_codegraph_gitignore_does_not_dirty_the_tree(self):
        with self.session() as e:
            self.assertEqual(git(e.wt, "status", "--porcelain"), "")
        self.assertTrue(os.path.exists(os.path.join(self.wt, ".codegraph", "codegraph.db")),
                        "git clean -fd must keep the excluded index")

    def test_t2_a_sha_before_the_contract_is_refused_and_never_runs_the_script(self):
        old = self._commit_in_main("frontend/env.sh", OLD_ENV_SCRIPT, exe=True, msg="old")
        with self.assertRaisesRegex(e2e_env.Refused, "never mentions TG_E2E_"):
            with self.session(old):
                self.fail("the body must not run")
        self.assertFalse([c for c in self.calls() if c.startswith("old-env")])

    def test_t3_down_runs_from_the_sha_that_ran_up(self):
        with self.session() as e:
            # A body that commits a mutant replacing the script.
            self._write(os.path.join(e.wt, "frontend", "env.sh"), OLD_ENV_SCRIPT)
            git(e.wt, "commit", "-qam", "mutant")
        self.assertEqual(self.calls()[-1], self.DOWN)
        self.assertEqual(git(self.wt, "rev-parse", "HEAD"), self.head)

    def test_t4_a_failed_init_is_refused_and_leaves_no_index(self):
        with unittest.mock.patch.dict(os.environ, {"FAKE_CG_INIT_FAIL": "1"}):
            with self.assertRaisesRegex(e2e_env.Refused, "init failed"):
                with self.session():
                    self.fail("the body must not run")
        self.assertFalse(os.path.exists(os.path.join(self.wt, ".codegraph")))

    def test_t5_sigterm_still_tears_down(self):
        reg = self._registry_file()
        code = ("import sys; sys.path.insert(0, %r); from harness import e2e_env; "
                "e2e_env.LOCK_PATH=%r; e2e_env.PORTS=%r; "
                "sys.exit(e2e_env.main(sys.argv[1:]))") % (ROOT_DIR, self.lock, self.ports)
        proc = subprocess.Popen(
            [sys.executable, "-c", code, "--registry", reg, "--repo", self.main,
             "--sha", self.head, "--codegraph", self.cg, "--", "sleep", "30"],
            stderr=subprocess.PIPE, text=True)
        self.wait_for(lambda: self.UP in self.calls(), proc)
        proc.terminate()
        _, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 128 + 15, err)
        self.assertEqual(self.calls()[-1], self.DOWN)

    def test_t6_a_directory_from_another_repo_is_refused(self):
        os.makedirs(self.wt)
        git(self.wt, "init", "-q")
        with self.assertRaisesRegex(e2e_env.Refused, "another repository"):
            with self.session():
                self.fail("the body must not run")

    def test_t7_a_command_that_cannot_start_exits_127_after_teardown(self):
        err = io.StringIO()
        with self._cli_patches(), contextlib.redirect_stderr(err):
            rc = e2e_env.main(self._cli_args(["/no/such/command"]))
        self.assertEqual(rc, e2e_env.EXIT_NOT_STARTED)
        self.assertEqual(self.calls()[-1], self.DOWN)

    def test_t8_leftovers_after_a_failed_up_are_in_the_refusal(self):
        with unittest.mock.patch.dict(os.environ, {"FAKE_UP_FAIL": "1", "FAKE_DOWN_FAIL": "1"}):
            with self.assertRaisesRegex(e2e_env.Refused, "left behind: env_script down exited 5"):
                with self.session():
                    pass

    def test_t8_cli_exits_70_when_the_environment_is_left_behind(self):
        err = io.StringIO()
        with self._cli_patches(), contextlib.redirect_stderr(err), \
                unittest.mock.patch.dict(os.environ, {"FAKE_DOWN_FAIL": "1"}):
            rc = e2e_env.main(self._cli_args(["true"]))
        self.assertEqual(rc, e2e_env.EXIT_LEFTOVERS)
        self.assertIn("LEFTOVER: env_script down exited 5", err.getvalue())

    def test_t9_exclude_without_a_trailing_newline_is_not_corrupted(self):
        exclude = os.path.join(self.main, ".git", "info", "exclude")
        os.makedirs(os.path.dirname(exclude), exist_ok=True)
        with open(exclude, "w", encoding="utf-8") as fh:
            fh.write("*.swp")
        with self.session() as e:
            self.assertEqual(git(e.wt, "status", "--porcelain"), "")
        with open(exclude, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        self.assertEqual(lines[0], "*.swp")
        self.assertIn("/frontend/node_modules", lines)

    def test_t10_a_hand_deleted_worktree_is_recreated(self):
        with self.session():
            pass
        shutil.rmtree(self.wt)
        with self.session() as e:
            self.assertEqual(git(e.wt, "rev-parse", "HEAD"), self.head)

    def test_t11_an_env_script_behind_a_symlink_out_of_the_repo_is_refused(self):
        outside = os.path.join(self.tmp, "outside")
        self._write(os.path.join(outside, "env.sh"), ENV_SCRIPT, exe=True)
        os.symlink(outside, os.path.join(self.main, "frontend", "ext"))
        git(self.main, "add", "frontend/ext")
        git(self.main, "commit", "-qm", "link")
        reg = json.loads(json.dumps(REGISTRY))
        reg["e2e"]["env_script"] = "frontend/ext/env.sh"
        with self.assertRaisesRegex(e2e_env.Refused, "resolves outside"):
            with self.session(git(self.main, "rev-parse", "HEAD"), registry=reg):
                self.fail("the body must not run")
        self.assertEqual(self.calls().count(self.UP), 0)

    def test_t13_verify_ignores_the_isolation_keys(self):
        _cwd, cfg, err = e2e.check_config(self.main, dict(REGISTRY["e2e"], config="x.config.js"))
        self.assertIsNone(err)
        self.assertEqual(cfg, "x.config.js")
        with open(os.path.join(ROOT_DIR, "journeys", "honeyslate.json"), encoding="utf-8") as fh:
            e2e_env.target(json.load(fh))  # the shipped registry validates

    # --- round-2 review findings (R2-T1..T10) ---

    def wait_for(self, pred, proc=None, tries=200):
        """Poll `pred` (0.05s apart); fail, killing `proc`, if it never holds."""
        for _ in range(tries):
            if pred():
                return
            subprocess.run(["sleep", "0.05"])
        if proc:
            proc.kill()
            proc.communicate()
        self.fail(f"timed out; calls: {self.calls()}")

    @staticmethod
    def alive(pid):
        """Running (a zombie waiting to be reaped counts as gone)."""
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
                return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
        except FileNotFoundError:
            return False

    def _cli_proc(self, cmd, extra_env=None, grace=10):
        code = ("import sys; sys.path.insert(0, %r); from harness import e2e_env; "
                "e2e_env.LOCK_PATH=%r; e2e_env.PORTS=%r; e2e_env.GRACE_SECONDS=%r; "
                "sys.exit(e2e_env.main(sys.argv[1:]))") % (ROOT_DIR, self.lock, self.ports, grace)
        env = dict(os.environ, **(extra_env or {}))
        return subprocess.Popen([sys.executable, "-c", code, *self._cli_args(cmd)],
                                stderr=subprocess.PIPE, text=True, env=env)

    def _read_pid(self, path, proc):
        def written():
            try:
                with open(path, encoding="utf-8") as fh:
                    return fh.read().strip()
            except FileNotFoundError:
                return ""
        self.wait_for(written, proc)
        pid = int(written())
        self.addCleanup(lambda: self.alive(pid) and os.kill(pid, 9))
        return pid

    def test_r2_t1_down_is_skipped_when_the_up_sha_cannot_be_checked_out(self):
        real = e2e_env._run

        def fail_teardown_checkout(cmd, *a, **k):
            if "checkout" in cmd and k.get("timeout") == e2e_env.TEARDOWN_TIMEOUT:
                return subprocess.CompletedProcess(cmd, 1, "", "checkout refused")
            return real(cmd, *a, **k)
        with unittest.mock.patch.object(e2e_env, "_run", fail_teardown_checkout):
            with self.session() as e:
                git(e.wt, "rm", "-q", "frontend/app.js")
                git(e.wt, "commit", "-qm", "mutant")
        self.assertNotIn(self.DOWN, self.calls(), "never run down from another sha's script")
        self.assertTrue(any("down was not run" in x for x in e.leftovers), e.leftovers)

    def test_r5_an_untracked_file_in_the_way_does_not_block_down(self):
        with self.session() as e:
            # A mutant that deletes a tracked file, then an untracked file at that
            # path: `reset --hard` keeps it; the clean before the checkout must not.
            git(e.wt, "rm", "-q", "frontend/app.js")
            git(e.wt, "commit", "-qm", "mutant")
            self._write(os.path.join(e.wt, "frontend", "app.js"), "untracked\n")
        self.assertEqual(self.calls()[-1], self.DOWN)
        self.assertEqual(e.leftovers, [])

    def test_r5_an_inherited_git_dir_cannot_aim_teardown_at_another_repo(self):
        self._write(os.path.join(self.main, "frontend", "app.js"), "developer's edit\n")
        with unittest.mock.patch.dict(os.environ, {
                "GIT_DIR": os.path.join(self.main, ".git"), "GIT_WORK_TREE": self.main}):
            with self.session() as e:
                self.assertNotIn("GIT_DIR", e.env)
        with open(os.path.join(self.main, "frontend", "app.js"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "developer's edit\n")

    def test_r5_a_stale_index_lock_does_not_block_teardown(self):
        with self.session() as e:
            gitdir = git(e.wt, "rev-parse", "--absolute-git-dir")
            self._write(os.path.join(gitdir, "index.lock"), "")
            self._write(os.path.join(e.wt, "frontend", "app.js"), "mutant\n")
        self.assertEqual(e.leftovers, [])
        self.assertEqual(self.calls()[-1], self.DOWN)

    def test_r6_a_failing_teardown_step_does_not_skip_down_or_the_port_check(self):
        with unittest.mock.patch.object(e2e_env, "_stop_strays_into",
                                        side_effect=PermissionError("/proc hidden")):
            with self.session() as e:
                srv = socket.socket()
                srv.bind(("127.0.0.1", self.port))
                srv.listen()
                self.addCleanup(srv.close)
        self.assertEqual(self.calls()[-1], self.DOWN)
        self.assertIn(f"ports still held: [{self.port}]", e.leftovers)
        self.assertTrue(any("PermissionError" in x for x in e.leftovers), e.leftovers)

    def test_r6_a_lock_left_by_a_killed_run_does_not_refuse_the_next(self):
        with self.session():
            pass
        gitdir = git(self.wt, "rev-parse", "--absolute-git-dir")
        self._write(os.path.join(gitdir, "index.lock"), "")
        with self.session(self.base) as e:
            self.assertEqual(git(e.wt, "rev-parse", "HEAD"), self.base)

    def test_r5_inherited_isolation_and_libpq_variables_are_dropped(self):
        tgt = e2e_env.target(dict(REGISTRY, e2e=dict(REGISTRY["e2e"], vite_cache=None)))
        env = e2e_env.build_env(self.main, self.wt, tgt, base={
            "TG_E2E_VITE_CACHE": "/main/node_modules/.vite", "PGHOSTADDR": "10.0.0.5",
            "HOME": "/h"})
        self.assertNotIn("TG_E2E_VITE_CACHE", env)
        self.assertNotIn("PGHOSTADDR", env)
        self.assertEqual(env["HOME"], "/h")
        for key in ("PATH", "GIT_DIR", "LD_PRELOAD", "PYTHONPATH", "lower"):
            with self.subTest(key=key), self.assertRaises(e2e_env.Refused):
                e2e_env.target(dict(REGISTRY, e2e=dict(REGISTRY["e2e"], env_paths={key: "x"})))

    def test_r5_an_earlier_runs_signal_is_not_reported(self):
        e2e_env._state["received"] = 15
        with contextlib.redirect_stderr(io.StringIO()):
            rc = e2e_env.main(["--registry", "/no/such.json", "--repo", self.main,
                               "--sha", self.head, "--", "true"])
        self.assertEqual(rc, e2e_env.EXIT_REFUSED)

    def test_r5_no_temp_file_is_exit_127_not_an_exception(self):
        with unittest.mock.patch.object(e2e_env.tempfile, "TemporaryFile",
                                        side_effect=OSError(24, "Too many open files")):
            r = e2e_env._run(["true"])
        self.assertEqual(r.returncode, e2e_env.EXIT_NOT_STARTED)

    def test_r2_t2_a_signal_during_setup_reports_its_leftovers_and_exits_70(self):
        def sync_then_signal(_self):  # a SIGTERM deferred during the sync
            srv = socket.socket()
            srv.bind(("127.0.0.1", self.ports[0]))
            srv.listen()
            self.addCleanup(srv.close)
            e2e_env._state["pending"] = 15
        err = io.StringIO()
        with self._cli_patches(), contextlib.redirect_stderr(err), \
                unittest.mock.patch.object(e2e_env.Env, "sync", sync_then_signal):
            rc = e2e_env.main(self._cli_args(["true"]))
        self.assertEqual(rc, e2e_env.EXIT_LEFTOVERS, err.getvalue())
        self.assertIn("stopped by signal 15; teardown ran", err.getvalue())
        self.assertIn(f"LEFTOVER: ports still held: [{self.ports[0]}]", err.getvalue())
        self.assertNotIn(self.UP, self.calls())

    def test_r2_t2_a_signal_before_setup_does_not_claim_a_teardown(self):
        err = io.StringIO()
        with self._cli_patches(), contextlib.redirect_stderr(err), \
                unittest.mock.patch.object(e2e_env, "ensure_worktree",
                                           side_effect=self._then_signal(1)):
            rc = e2e_env.main(self._cli_args(["true"]))
        self.assertEqual(rc, 128 + 1)
        self.assertIn("stopped before anything was set up", err.getvalue())
        self.assertNotIn("teardown ran", err.getvalue())

    def test_r2_t3_cli_exits_70_when_a_refusal_after_up_leaves_leftovers(self):
        err = io.StringIO()
        with self._cli_patches(), contextlib.redirect_stderr(err), \
                unittest.mock.patch.dict(os.environ, {"FAKE_UP_FAIL": "1", "FAKE_DOWN_FAIL": "1"}):
            rc = e2e_env.main(self._cli_args(["true"]))
        self.assertEqual(rc, e2e_env.EXIT_LEFTOVERS)
        self.assertIn("refused: env_script up exited 3", err.getvalue())
        self.assertIn("LEFTOVER: env_script down exited 5", err.getvalue())

    def test_r2_t4_sigterm_reaches_the_commands_children(self):
        pidfile = os.path.join(self.tmp, "child.pid")
        proc = self._cli_proc(["sh", "-c", f"sleep 30 & echo $! > {pidfile}; wait"])
        child = self._read_pid(pidfile, proc)
        proc.terminate()
        _, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 128 + 15, err)
        self.wait_for(lambda: not self.alive(child))
        self.assertEqual(self.calls()[-1], self.DOWN)

    def test_r2_t4_a_child_ignoring_sigterm_is_killed_after_the_grace(self):
        pidfile = os.path.join(self.tmp, "child.pid")
        proc = self._cli_proc(
            ["sh", "-c", f"trap '' TERM; sleep 30 & echo $! > {pidfile}; wait"], grace=1)
        child = self._read_pid(pidfile, proc)
        proc.terminate()
        _, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 128 + 15, err)
        self.wait_for(lambda: not self.alive(child))

    def test_r2_t4_what_the_command_leaves_running_is_stopped(self):
        pidfile = os.path.join(self.tmp, "child.pid")
        with self._cli_patches(), contextlib.redirect_stderr(io.StringIO()):
            rc = e2e_env.main(self._cli_args(
                ["sh", "-c", f"sleep 30 & echo $! > {pidfile}; exit 4"]))
        self.assertEqual(rc, 4)
        with open(pidfile, encoding="utf-8") as fh:
            child = int(fh.read())
        self.addCleanup(lambda: self.alive(child) and os.kill(child, 9))
        self.wait_for(lambda: not self.alive(child))

    def test_r2_t5_a_second_signal_does_not_cut_the_teardown_short(self):
        proc = self._cli_proc(["sleep", "30"], {"FAKE_DOWN_SLEEP": "1"})
        self.wait_for(lambda: self.UP in self.calls(), proc)
        proc.terminate()
        self.wait_for(lambda: self.DOWN in self.calls(), proc)
        proc.terminate()
        proc.send_signal(1)
        _, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 128 + 15, err)
        self.assertEqual(self.calls()[-1], "env down-done")
        self.assertEqual(git(self.wt, "status", "--porcelain"), "")

    def test_r2_t5_a_signal_during_a_normal_teardown_waits_for_it(self):
        proc = self._cli_proc(["true"], {"FAKE_DOWN_SLEEP": "1"})
        self.wait_for(lambda: self.DOWN in self.calls(), proc)
        proc.terminate()
        _, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 128 + 15, err)
        self.assertIn("teardown ran", err)
        self.assertEqual(self.calls()[-1], "env down-done")

    # --- round-3 review findings (deferred signals) ---

    def _then_signal(self, signum):
        real = e2e_env.ensure_worktree

        def run(*a, **k):
            real(*a, **k)
            e2e_env._state["pending"] = signum
        return run

    def test_r3_a_signal_during_up_lets_up_finish_then_tears_down(self):
        marker = os.path.join(self.tmp, "body-ran")
        proc = self._cli_proc(["sh", "-c", f"touch {marker}; sleep 30"], {"FAKE_UP_SLEEP": "1"})
        self.wait_for(lambda: self.UP in self.calls(), proc)
        proc.terminate()
        _, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 128 + 15, err)
        calls = self.calls()
        self.assertLess(calls.index("env up-done"), calls.index(self.DOWN), calls)
        self.assertFalse(os.path.exists(marker), "a stop during setup must not start the body")

    def test_r3_ctrl_c_is_forwarded_and_exits_130(self):
        pidfile = os.path.join(self.tmp, "child.pid")
        proc = self._cli_proc(["sh", "-c", f"sleep 30 & echo $! > {pidfile}; wait"])
        child = self._read_pid(pidfile, proc)
        proc.send_signal(2)
        _, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 128 + 2, err)
        self.wait_for(lambda: not self.alive(child))
        self.assertEqual(self.calls()[-1], self.DOWN)

    def test_r3_a_dev_server_in_its_own_session_is_stopped(self):
        # Playwright starts webServers detached (setsid): no group kill reaches them.
        pidfile = os.path.join(self.tmp, "child.pid")
        code = ("import os,sys,time; os.setsid(); open(sys.argv[1],'w').write(str(os.getpid())); "
                "time.sleep(60)")
        with self._cli_patches(), contextlib.redirect_stderr(io.StringIO()):
            rc = e2e_env.main(self._cli_args(
                ["sh", "-c", f'cd {{wt}}/frontend && {sys.executable} -c "{code}" {pidfile} &'
                             f' while [ ! -s {pidfile} ]; do sleep 0.05; done']))
        self.assertEqual(rc, 0)
        with open(pidfile, encoding="utf-8") as fh:
            child = int(fh.read())
        self.addCleanup(lambda: self.alive(child) and os.kill(child, 9))
        self.wait_for(lambda: not self.alive(child))

    def test_r3_a_wedged_teardown_step_is_a_leftover_not_a_hang(self):
        err = io.StringIO()
        with self._cli_patches(), contextlib.redirect_stderr(err), \
                unittest.mock.patch.object(e2e_env, "TEARDOWN_TIMEOUT", 1), \
                unittest.mock.patch.dict(os.environ, {"FAKE_DOWN_SLEEP": "20"}):
            rc = e2e_env.main(self._cli_args(["true"]))
        self.assertEqual(rc, e2e_env.EXIT_LEFTOVERS)
        self.assertIn("env_script down exited 124: timed out", err.getvalue())

    def test_r3_an_unexpected_error_is_an_exit_code_not_a_traceback(self):
        err = io.StringIO()
        with self._cli_patches(), contextlib.redirect_stderr(err), \
                unittest.mock.patch.object(e2e_env, "acquire_lock",
                                           side_effect=PermissionError("state dir")):
            rc = e2e_env.main(self._cli_args(["true"]))
        self.assertEqual(rc, e2e_env.EXIT_REFUSED)
        self.assertIn("refused: PermissionError: state dir", err.getvalue())

    def test_r3_a_command_killed_by_a_signal_exits_128_plus_n(self):
        with self._cli_patches(), contextlib.redirect_stderr(io.StringIO()):
            rc = e2e_env.main(self._cli_args(["sh", "-c", "kill -9 $$"]))
        self.assertEqual(rc, 128 + 9)

    # --- round-4 review findings ---

    def test_r4_run_does_not_wait_for_a_detached_daemon(self):
        pidfile = os.path.join(self.tmp, "d.pid")
        t0 = time.monotonic()
        r = e2e_env._run(["sh", "-c", f"setsid sleep 30 & echo $! > {pidfile}; echo hi"],
                         timeout=20)
        took = time.monotonic() - t0
        with open(pidfile, encoding="utf-8") as fh:
            pid = int(fh.read())
        self.addCleanup(lambda: self.alive(pid) and os.kill(pid, 9))
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "hi"))
        self.assertLess(took, 5)

    def test_r4_a_timeout_with_a_detached_daemon_returns(self):
        pidfile = os.path.join(self.tmp, "d.pid")
        t0 = time.monotonic()
        r = e2e_env._run(["sh", "-c", f"setsid sleep 30 & echo $! > {pidfile}; sleep 60"],
                         timeout=1)
        took = time.monotonic() - t0
        with open(pidfile, encoding="utf-8") as fh:
            pid = int(fh.read())
        self.addCleanup(lambda: self.alive(pid) and os.kill(pid, 9))
        self.assertEqual(r.returncode, e2e_env.EXIT_TIMEOUT)
        self.assertLess(took, 6)

    def _spawn_in_wt(self, with_tty):
        """A sleeping process with its cwd in the worktree, in a session of its
        own, with or without a controlling terminal."""
        code = ("import os,sys,time; os.setsid()\n"
                "if sys.argv[1]: os.close(os.open(sys.argv[1], os.O_RDWR))\n"
                "time.sleep(60)")
        tty = ""
        if with_tty:
            master, slave = os.openpty()
            tty = os.ttyname(slave)
            os.close(slave)
            self.addCleanup(os.close, master)
        proc = subprocess.Popen([sys.executable, "-c", code, tty],
                                cwd=os.path.join(self.wt, "frontend"))
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        self.wait_for(lambda: (e2e_env._proc_stat(proc.pid) or (0,))[0] != 0 or not with_tty)
        subprocess.run(["sleep", "0.2"])  # past setsid
        return proc

    def test_r4_the_sweep_spares_a_process_with_a_terminal(self):
        with self.session():
            pass
        dev = self._spawn_in_wt(with_tty=True)  # a developer's shell or editor
        with self.session():
            pass
        self.assertIsNone(dev.poll(), "a process with a terminal must survive")

    def test_r6_a_dev_server_left_by_a_killed_run_is_stopped_first(self):
        with self.session():
            pass
        orphan = self._spawn_in_wt(with_tty=False)  # no teardown ever ran for it
        with self.session():
            self.assertIsNotNone(orphan.poll(), "stopped before the run")

    def test_r6_the_targets_git_hooks_never_run(self):
        hook = os.path.join(self.main, ".git", "hooks", "post-checkout")
        self._write(hook, f"#!/bin/sh\necho hook >> {self.log}\n", exe=True)
        with self.session():
            pass
        self.assertNotIn("hook", self.calls())

    def test_r6_a_relative_sha_means_the_main_checkouts(self):
        with self.session(self.base):
            pass
        with self.session("HEAD") as e:
            self.assertEqual(git(e.wt, "rev-parse", "HEAD"), self.head)

    def test_r6_a_repo_below_the_top_is_refused_before_anything(self):
        sub = os.path.join(self.main, "frontend")
        with self.assertRaisesRegex(e2e_env.Refused, "not the top"):
            with e2e_env.session(REGISTRY, sub, self.head, codegraph=self.cg,
                                 lock_path=self.lock, ports=self.ports):
                self.fail("the body must not run")
        self.assertFalse(os.path.exists(os.path.join(self.main, "tg-e2e-demo")))
        self.assertNotIn("tg-e2e", git(self.main, "status", "--porcelain"))
    def test_r4_an_ignored_signal_stays_ignored(self):
        before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        self.addCleanup(signal.signal, signal.SIGHUP, before)
        with self.session():
            self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
            self.assertIs(signal.getsignal(signal.SIGTERM), e2e_env._on_signal)
        self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)

    def test_r4_a_signal_before_a_skip_is_still_reported(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", self.ports[1]))
        srv.listen()
        self.addCleanup(srv.close)
        err = io.StringIO()
        with self._cli_patches(), contextlib.redirect_stderr(err), \
                unittest.mock.patch.object(e2e_env, "ensure_worktree",
                                           side_effect=self._then_signal(15)):
            rc = e2e_env.main(self._cli_args(["true"]))
        self.assertEqual(rc, 128 + 15, err.getvalue())
        self.assertIn("skipped: ports in use", err.getvalue())

    def test_r4_a_missing_registry_is_refused_not_a_traceback(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = e2e_env.main(["--registry", "/no/such.json", "--repo", self.main,
                               "--sha", self.head, "--", "true"])
        self.assertEqual(rc, e2e_env.EXIT_REFUSED)
        self.assertIn("refused: FileNotFoundError", err.getvalue())

    def test_r4_registry_cannot_override_isolation_or_use_odd_names(self):
        for reg in ({"target": "demo", "e2e": {"env_script": "e.sh",
                                               "env_paths": {"TG_E2E_PG_NAME": "x"}}},
                    {"target": "a.b", "e2e": {"env_script": "e.sh"}}):
            with self.subTest(reg=reg), self.assertRaises(e2e_env.Refused):
                e2e_env.target(reg)

    def test_r3_signal_handlers_are_restored_after_a_session(self):
        before = signal.getsignal(signal.SIGTERM)
        with self.session():
            self.assertIs(signal.getsignal(signal.SIGTERM), e2e_env._on_signal)
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_r2_t5_any_exit_from_the_body_tears_down_once(self):
        with self.assertRaises(KeyboardInterrupt) as cm:
            with self.session():
                raise KeyboardInterrupt
        self.assertEqual(self.calls().count(self.DOWN), 1)
        self.assertEqual((cm.exception.leftovers, cm.exception.torn_down), ([], True))

    def test_r2_t6_a_stray_directory_in_a_bare_layout_is_refused(self):
        layout = os.path.join(self.tmp, "layout")
        bare = os.path.join(layout, ".bare")
        git(self.tmp, "clone", "-q", "--bare", self.main, bare)
        self._write(os.path.join(layout, ".git"), "gitdir: ./.bare\n")
        main = os.path.join(layout, "main")
        git(bare, "worktree", "add", "-q", main, "main")
        shutil.copytree(os.path.join(self.main, "frontend", "node_modules"),
                        os.path.join(main, "frontend", "node_modules"))
        self._write(os.path.join(main, "backend", "py"), "", exe=True)
        os.makedirs(os.path.join(layout, "tg-e2e-demo"))  # not a worktree
        with self.assertRaisesRegex(e2e_env.Refused, "is not a git worktree"):
            with e2e_env.session(REGISTRY, main, self.head, codegraph=self.cg,
                                 lock_path=self.lock, ports=self.ports):
                self.fail("the body must not run")

    def test_r2_t7_a_contract_call_that_fails_reports_its_exit_code(self):
        git(self.main, "update-index", "--chmod=-x", "frontend/env.sh")
        git(self.main, "commit", "-qm", "chmod")
        sha = git(self.main, "rev-parse", "HEAD")
        with self.assertRaisesRegex(e2e_env.Refused, "contract at .* exited 127"):
            with self.session(sha):
                self.fail("the body must not run")

    def test_r2_t8_an_unreadable_head_refuses_before_up(self):
        real = e2e_env._git

        def fake(wt, *args):
            if args == ("rev-parse", "HEAD"):
                return subprocess.CompletedProcess(args, 128, "", "boom")
            return real(wt, *args)
        with unittest.mock.patch.object(e2e_env, "_git", fake):
            with self.assertRaisesRegex(e2e_env.Refused, "cannot read HEAD"):
                with self.session():
                    self.fail("the body must not run")
        self.assertNotIn(self.UP, self.calls())

    def test_r2_t9_the_default_ports_are_the_exported_defaults(self):
        tgt = e2e_env.target(REGISTRY)
        env = e2e_env.build_env(self.main, self.wt, tgt, base={})
        self.assertEqual((env["TG_E2E_BACKEND_PORT"], env["TG_E2E_FRONTEND_PORT"],
                          env["TG_E2E_PG_PORT"]), ("18000", "15173", "55434"))
        self.assertEqual(e2e_env.PORTS, (18000, 15173, 55434))

    def _registry_file(self):
        reg = os.path.join(self.tmp, "reg.json")
        with open(reg, "w", encoding="utf-8") as fh:
            json.dump(REGISTRY, fh)
        return reg

    def _cli_args(self, cmd):
        return ["--registry", self._registry_file(), "--repo", self.main, "--sha", self.head,
                "--codegraph", self.cg, "--", *cmd]

    def _cli_patches(self):
        stack = contextlib.ExitStack()
        stack.enter_context(unittest.mock.patch.object(e2e_env, "LOCK_PATH", self.lock))
        stack.enter_context(unittest.mock.patch.object(e2e_env, "PORTS", self.ports))
        return stack

if __name__ == "__main__":
    unittest.main()
