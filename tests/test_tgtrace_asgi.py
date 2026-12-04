"""harness/plugin/tgtrace_asgi.py: per-request backend trace for e2e tests (#157 step 1).

Every scenario runs in a SUBPROCESS: the wrapper starts tracing at import
(sys.monitoring tool 4, or a process-wide setprofile), which must not leak into
this test process or collide with tgtrace's own tool id in other tests.

The fixture app is plain ASGI on the stdlib, so this runs in testgraph's
stdlib-only CI on 3.11-3.13. It reproduces the boundaries Starlette has (a
threadpool for sync work that copies the context, background work run inside
the app call after the body is sent, concurrent requests). The same checks
against real Starlette run when TGTRACE_STARLETTE_PY names an interpreter that
has starlette and httpx (e.g. honeyslate's backend venv).
"""
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN = os.path.join(ROOT, "harness", "plugin")

APP = textwrap.dedent('''
    import asyncio

    def startup_entry():
        return 1

    startup_entry()

    async def async_entry():
        await asyncio.sleep(0)
        return 1

    def sync_entry():
        return 1

    def bg_entry():
        return 1

    def crash_entry():
        raise ValueError("boom")

    def only_a():
        return 1

    def only_b():
        return 1

    async def _respond(send, status=200):
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    def ws_entry():
        return 1

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                msg = await receive()
                kind = msg["type"].rsplit(".", 1)[-1]
                await send({"type": f"lifespan.{kind}.complete"})
                if kind == "shutdown":
                    return
        if scope["type"] == "websocket":
            await receive()
            ws_entry()
            await send({"type": "websocket.close", "code": 1000})
            return
        path = scope["path"]
        if path == "/async":
            await async_entry()
        elif path == "/sync":
            await asyncio.to_thread(sync_entry)   # copies the context, as anyio does
        elif path == "/bg":
            await _respond(send)
            await asyncio.to_thread(bg_entry)     # after the body, inside the call
            return
        elif path == "/crash":
            crash_entry()
        elif path == "/a":
            await asyncio.sleep(0.01)
            only_a()
        elif path == "/b":
            await asyncio.sleep(0)
            only_b()
        await _respond(send)
''')

TESTDIR_APP = "def helper_in_tests():\n    return 1\n"

DRIVER = textwrap.dedent('''
    import asyncio, os, sys
    sys.path[:0] = [sys.argv[1], sys.argv[2]]   # plugin dir, app root
    if os.environ.get("TGTRACE_PRELOAD_TGTRACE"):
        import tgtrace
        tgtrace._start()
    import tgtrace_asgi
    if os.environ.get("TGTRACE_POSTLOAD_TGTRACE"):
        import tgtrace
        try:
            tgtrace._start()
        except RuntimeError as exc:
            print("TGTRACE REFUSED", exc)
    if os.environ.get("TGTRACE_CLOBBER_PROFILE"):
        sys.setprofile(None)
    if os.environ.get("TGTRACE_CLOBBER_THREAD_PROFILE"):
        import threading
        threading.setprofile(None)

    def scope(path, test_id=None):
        headers = [(b"host", b"x")]
        if test_id is not None:
            headers.append((b"X-Testgraph-Test", test_id.encode()))
        kind = "websocket" if path.startswith("/ws") else "http"
        return {"type": kind, "path": path, "headers": headers, "method": "GET"}

    async def lifespan(*phases):
        queue = [{"type": f"lifespan.{p}"} for p in phases]
        async def lreceive():
            return queue.pop(0)
        async def lsend(msg):
            print("LIFESPAN", msg["type"], msg.get("message", ""), flush=True)
        await tgtrace_asgi.app({"type": "lifespan"}, lreceive, lsend)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}  # ws: connect

    sent = []
    async def send(msg):
        sent.append(msg)

    async def call(path, test_id=None):
        try:
            await tgtrace_asgi.app(scope(path, test_id), receive, send)
        except ValueError:
            print("RAISED", path)

    async def main(steps):
        for step in steps:
            if step == "KILL":
                os._exit(0)          # no atexit: a server killed mid-run
            if step == "LIFESPAN":
                await lifespan("startup", "shutdown")
                continue
            if step == "LIFESPAN_START":
                await lifespan("startup")
                continue
            if step == "TOOLS":
                print("TOOLS", sys.monitoring.get_tool(3), sys.monitoring.get_tool(4))
                continue
            if step == "RMOUT":
                import shutil
                shutil.rmtree(os.environ["TGTRACE_OUT_DIR"])
                continue
            if "|" in step:          # concurrent requests
                await asyncio.gather(*(call(*s.split("@")) for s in step.split("|")))
            else:
                await call(*step.split("@"))

    asyncio.run(main(sys.argv[3:]))
    print("SENT", len(sent))
''')


class _Harness(unittest.TestCase):
    python = sys.executable

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tgasgi-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = os.path.join(self.tmp, "backend")
        os.makedirs(os.path.join(self.root, "app"))
        os.makedirs(os.path.join(self.root, "tests"))
        with open(os.path.join(self.root, "app", "__init__.py"), "w"):
            pass
        with open(os.path.join(self.root, "app", "main.py"), "w") as f:
            f.write(APP)
        self.scripts = os.path.join(self.tmp, "scripts")
        os.makedirs(self.scripts)
        self.driver = os.path.join(self.scripts, "drive.py")
        with open(self.driver, "w") as f:
            f.write(DRIVER)
        self.out = os.path.join(self.tmp, "out")

    def run_driver(self, *steps, env=None, out=True):
        e = {k: v for k, v in os.environ.items() if not k.startswith("TGTRACE_")}
        e.update(TGTRACE_APP="app.main:app", TGTRACE_ROOT=self.root)
        if out:
            e["TGTRACE_OUT_DIR"] = self.out
        e.update(env or {})
        return subprocess.run(
            [self.python, "-I", self.driver, PLUGIN, self.root, *steps],
            cwd=self.root, env=e, capture_output=True, text=True, timeout=60,
        )

    def parts(self):
        found = {}
        for path in sorted(glob.glob(os.path.join(self.out, "*.json"))):
            if os.path.basename(path).startswith("_"):
                continue
            with open(path) as f:
                part = json.load(f)
            found.setdefault(part["test"], []).append(part)
        return found

    def symbols(self, test_id):
        return {tuple(s) for p in self.parts().get(test_id, []) for s in p["symbols"]}

    def special(self, prefix):
        paths = glob.glob(os.path.join(self.out, prefix + "*.json"))
        self.assertEqual(len(paths), 1, paths)
        with open(paths[0]) as f:
            return json.load(f)


class Attribution(_Harness):
    def test_async_endpoint_is_credited_to_its_test(self):
        r = self.run_driver("/async@t1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(("app/main.py", "async_entry"), self.symbols("t1"))
        self.assertIn(("app/main.py", "app"), self.symbols("t1"))

    def test_sync_endpoint_in_a_worker_thread_is_credited(self):
        r = self.run_driver("/sync@t1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(("app/main.py", "sync_entry"), self.symbols("t1"))

    def test_background_work_after_the_body_is_in_the_part(self):
        r = self.run_driver("/bg@t1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(("app/main.py", "bg_entry"), self.symbols("t1"))

    def test_a_crashing_request_still_writes_what_it_reached(self):
        r = self.run_driver("/crash@t1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("RAISED /crash", r.stdout)   # the error is not swallowed
        self.assertIn(("app/main.py", "crash_entry"), self.symbols("t1"))

    def test_concurrent_requests_do_not_credit_each_other(self):
        r = self.run_driver("/a@ta|/b@tb")
        self.assertEqual(r.returncode, 0, r.stderr)
        a, b = self.symbols("ta"), self.symbols("tb")
        self.assertIn(("app/main.py", "only_a"), a)
        self.assertNotIn(("app/main.py", "only_b"), a)
        self.assertIn(("app/main.py", "only_b"), b)
        self.assertNotIn(("app/main.py", "only_a"), b)

    def test_each_request_is_its_own_part_and_none_overwrites_another(self):
        r = self.run_driver("/async@t1", "/sync@t1")
        self.assertEqual(r.returncode, 0, r.stderr)
        parts = self.parts()["t1"]
        self.assertEqual(len(parts), 2)
        self.assertEqual(sorted(p["seq"] for p in parts), [0, 1])
        self.assertIn(("app/main.py", "async_entry"), self.symbols("t1"))
        self.assertIn(("app/main.py", "sync_entry"), self.symbols("t1"))

    def test_a_request_with_no_header_credits_nobody_and_lands_in_untested(self):
        r = self.run_driver("/sync")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.parts(), {})
        untested = {tuple(s) for s in self.special("_untested.")["symbols"]}
        self.assertIn(("app/main.py", "sync_entry"), untested)
        # import-time work of the real app ran with no id either
        self.assertIn(("app/main.py", "startup_entry"), untested)

    def test_startup_work_never_reaches_a_test(self):
        r = self.run_driver("/async@t1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(("app/main.py", "startup_entry"), self.symbols("t1"))

    def test_an_id_unsafe_for_a_file_name_is_kept_whole_in_the_part(self):
        tid = "../a b/.x-1"
        r = self.run_driver(f"/async@{tid}")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(tid, self.parts())
        for name in os.listdir(self.out):
            self.assertRegex(name, r"^(_server\.json|_untested\.\d+\.[0-9a-f]{8}\.json|[A-Za-z0-9-]+\.\d+\.[0-9a-f]{8}\.\d+\.json)$")
        self.assertEqual(sorted(os.listdir(self.tmp)), ["backend", "out", "scripts"])

    def test_symlinks_under_the_root_record_the_paths_tgtrace_records(self):  # R3-1
        # backend/app -> backend/src/app, and app/ext.py -> a file outside the root:
        # tgtrace (abspath) records app/main.py and app/ext.py, so must we.
        src = os.path.join(self.root, "src")
        os.makedirs(src)
        os.rename(os.path.join(self.root, "app"), os.path.join(src, "app"))
        os.symlink(os.path.join(src, "app"), os.path.join(self.root, "app"))
        shared = os.path.join(self.tmp, "shared")
        os.makedirs(shared)
        with open(os.path.join(shared, "ext.py"), "w") as f:
            f.write("def ext_fn():\n    return 1\n")
        os.symlink(os.path.join(shared, "ext.py"), os.path.join(src, "app", "ext.py"))
        with open(os.path.join(src, "app", "main.py"), "a") as f:
            f.write("\nfrom app.ext import ext_fn\n_orig_only_a = only_a\n"
                    "def only_a():\n    ext_fn()\n    return _orig_only_a()\n")
        r = self.run_driver("/a@t1")
        self.assertEqual(r.returncode, 0, r.stderr)
        syms = self.symbols("t1")
        self.assertIn(("app/main.py", "only_a"), syms)
        self.assertIn(("app/ext.py", "ext_fn"), syms)
        self.assertFalse(any(p.startswith("src/") for p, _ in syms), syms)

    def test_a_websocket_with_the_header_is_credited_to_its_test(self):  # A8
        r = self.run_driver("/ws@t1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(("app/main.py", "ws_entry"), self.symbols("t1"))

    def test_a_symlinked_root_still_records(self):  # A6
        link = os.path.join(self.tmp, "backend-link")
        os.symlink(self.root, link)
        r = self.run_driver("/async@t1", env={"TGTRACE_ROOT": link})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(("app/main.py", "async_entry"), self.symbols("t1"))
        # the files report the root as configured, not resolved (R2-2: macOS /var)
        self.assertEqual({p["root"] for p in self.parts()["t1"]}, {link})

    def test_files_under_a_skipped_dir_are_not_recorded(self):
        with open(os.path.join(self.root, "app", "main.py"), "a") as f:
            f.write("\nimport sys as _s\n_s.path.insert(0, __file__.rsplit('/app/', 1)[0] + '/tests')\n"
                    "from helper_mod import helper_in_tests\n"
                    "_orig_only_a = only_a\n"
                    "def only_a():\n    helper_in_tests()\n    return _orig_only_a()\n")
        with open(os.path.join(self.root, "tests", "helper_mod.py"), "w") as f:
            f.write(TESTDIR_APP)
        r = self.run_driver("/a@t1")
        self.assertEqual(r.returncode, 0, r.stderr)
        syms = self.symbols("t1")
        self.assertIn(("app/main.py", "only_a"), syms)
        self.assertFalse(any(p.startswith("tests/") for p, _ in syms), syms)


class Lifecycle(_Harness):
    def test_server_json_proves_the_wrapper_loaded(self):
        r = self.run_driver()
        self.assertEqual(r.returncode, 0, r.stderr)
        server = self.special("_server")
        self.assertEqual(server["root"], self.root)
        self.assertEqual(server["app"], "app.main:app")
        self.assertEqual(server["backend"],
                         "sys.monitoring" if sys.version_info >= (3, 12) else "sys.setprofile")

    @unittest.skipUnless(sys.version_info >= (3, 12), "sys.monitoring")
    def test_a_tracer_that_cannot_start_leaves_no_proof_file(self):  # A9
        sitedir = os.path.join(self.tmp, "site")
        os.makedirs(sitedir)
        with open(os.path.join(sitedir, "tg_occupy_tools.py"), "w") as f:
            f.write("import sys\nfor t in range(6):\n    try:\n"
                    "        sys.monitoring.use_tool_id(t, 'other')\n"
                    "    except ValueError:\n        pass\n")
        drv = self.driver
        with open(drv) as f:
            src = f.read()
        with open(drv, "w") as f:
            f.write(f"import sys; sys.path.insert(0, {sitedir!r}); import tg_occupy_tools\n" + src)
        r = self.run_driver("/async@t1")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.out, "_server.json")))

    @unittest.skipUnless(sys.version_info >= (3, 12), "tool ids need sys.monitoring")
    def test_coexists_with_tgtrace_in_one_process(self):  # A9: distinct tool ids
        r = self.run_driver("/async@t1", "TOOLS", env={"TGTRACE_PRELOAD_TGTRACE": "1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("TOOLS testgraph-trace testgraph-trace-asgi", r.stdout)
        self.assertIn(("app/main.py", "async_entry"), self.symbols("t1"))

    @unittest.skipIf(sys.version_info >= (3, 12), "3.11 has one profiler slot")
    def test_refuses_to_replace_another_profiler_on_3_11(self):  # R2-3
        r = self.run_driver("/async@t1", env={"TGTRACE_PRELOAD_TGTRACE": "1"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("another profiler is already installed", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.out, "_server.json")))

    def test_a_killed_server_keeps_every_part_already_written(self):
        r = self.run_driver("/async@t1", "KILL", "/sync@t2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("t1", self.parts())
        self.assertNotIn("t2", self.parts())
        self.assertEqual(glob.glob(os.path.join(self.out, "_untested.*")), [])
        self.assertEqual(glob.glob(os.path.join(self.out, "*.tmp.*")), [])

    def test_a_failed_part_write_never_changes_how_the_request_ends(self):  # A1
        r = self.run_driver("/async@t0", "RMOUT", "/async@t1", "/crash@t2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("RAISED /crash", r.stdout)       # the app's ValueError, not an OSError
        self.assertIn("SENT 4", r.stdout)               # both later requests completed
        self.assertIn("tgtrace_asgi: could not write", r.stderr)

    def test_lifespan_shutdown_writes_untested_before_any_signal_kills_us(self):  # A2
        # uvicorn re-raises SIGTERM after lifespan shutdown, so atexit never runs.
        r = self.run_driver("/sync", "LIFESPAN", "KILL")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("LIFESPAN lifespan.shutdown.complete", r.stdout)
        untested = {tuple(s) for s in self.special("_untested.")["symbols"]}
        self.assertIn(("app/main.py", "sync_entry"), untested)

    def test_an_app_spec_whose_module_is_missing_refuses_at_import(self):  # A3
        r = self.run_driver("/async@t1", env={"TGTRACE_APP": "app.mian:app"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("app.mian", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.out, "_server.json")))

    def test_an_app_spec_whose_attr_is_missing_refuses_at_import(self):  # A3, R2-5
        for spec in ("app.main:nope", "app.main:sync_entry.nope", "app.main:HEADER_NOT_HERE"):
            r = self.run_driver("/async@t1", env={"TGTRACE_APP": spec})
            self.assertNotEqual(r.returncode, 0, spec)
            self.assertIn(repr(spec), r.stderr)
            self.assertFalse(os.path.exists(os.path.join(self.out, "_server.json")), spec)

    def test_a_non_callable_app_refuses_at_import(self):  # R2-5
        with open(os.path.join(self.root, "app", "main.py"), "a") as f:
            f.write("\nNOT_AN_APP = 3\n")
        r = self.run_driver("/async@t1", env={"TGTRACE_APP": "app.main:NOT_AN_APP"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is not callable", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.out, "_server.json")))

    def test_a_class_is_refused_with_a_hint(self):  # R3-4, R4
        with open(os.path.join(self.root, "app", "main.py"), "a") as f:
            f.write("\nclass AppClass:\n    def __init__(self, debug=False):\n        pass\n")
        r = self.run_driver("/async@t1", env={"TGTRACE_APP": "app.main:AppClass"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is a class, not an ASGI app", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.out, "_server.json")))

    @unittest.skipUnless(sys.version_info >= (3, 14), "lazy annotations (PEP 649) are 3.14+")
    def test_an_app_with_unresolvable_annotations_loads(self):  # R4: 3.14 lazy annotations
        with open(os.path.join(self.root, "app", "main.py"), "a") as f:
            f.write("\nfrom typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
                    "    from nowhere import Receive\n"
                    "class Annotated:\n"
                    "    async def __call__(self, scope, receive: Receive, send):\n"
                    "        await app(scope, receive, send)\n"
                    "annotated_app = Annotated()\n")
        r = self.run_driver("/async@t1", env={"TGTRACE_APP": "app.main:annotated_app"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(("app/main.py", "async_entry"), self.symbols("t1"))

    def test_a_forked_child_gets_its_own_token_and_seq(self):  # R4
        script = os.path.join(self.scripts, "fork.py")
        with open(script, "w") as f:
            f.write(textwrap.dedent('''
                import os, sys
                sys.path[:0] = [sys.argv[1], sys.argv[2]]
                import tgtrace_asgi
                next(tgtrace_asgi._seq)
                parent = tgtrace_asgi._token
                r, w = os.pipe()
                pid = os.fork()
                if pid == 0:
                    os.write(w, f"{tgtrace_asgi._token} {next(tgtrace_asgi._seq)}".encode())
                    os._exit(0)
                os.waitpid(pid, 0)
                child_token, child_seq = os.read(r, 100).decode().split()
                print("SAME" if child_token == parent else "DIFFERENT", child_seq)
            '''))
        e = {k: v for k, v in os.environ.items() if not k.startswith("TGTRACE_")}
        e.update(TGTRACE_APP="app.main:app", TGTRACE_ROOT=self.root, TGTRACE_OUT_DIR=self.out)
        r = subprocess.run([self.python, "-I", script, PLUGIN, self.root], cwd=self.root,
                           env=e, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split(), ["DIFFERENT", "0"])

    def test_the_wrapper_itself_is_refused_as_the_app(self):  # R3-5
        r = self.run_driver("/async@t1", env={"TGTRACE_APP": "tgtrace_asgi:app"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("names the wrapper itself", r.stderr)

    def test_a_bad_spec_also_refuses_in_passthrough(self):
        r = self.run_driver("/async@t1", env={"TGTRACE_APP": "app.main:nope"}, out=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("'app.main:nope'", r.stderr)

    def test_a_failed_app_import_stops_the_tracer(self):  # R3-3
        script = os.path.join(self.scripts, "reimport.py")
        with open(script, "w") as f:
            f.write(textwrap.dedent('''
                import os, sys
                sys.path[:0] = [sys.argv[1], sys.argv[2]]
                os.environ["TGTRACE_APP"] = "app.nope:app"
                try:
                    import tgtrace_asgi
                except RuntimeError:
                    sys.modules.pop("tgtrace_asgi", None)
                os.environ["TGTRACE_APP"] = "app.main:app"
                import tgtrace_asgi
                print("REIMPORTED")
            '''))
        e = {k: v for k, v in os.environ.items() if not k.startswith("TGTRACE_")}
        e.update(TGTRACE_ROOT=self.root, TGTRACE_OUT_DIR=self.out)
        r = subprocess.run([self.python, "-I", script, PLUGIN, self.root], cwd=self.root,
                           env=e, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("REIMPORTED", r.stdout)

    @unittest.skipIf(sys.version_info >= (3, 12), "3.11 has one profiler slot")
    def test_tgtrace_refuses_to_replace_the_wrapper_on_3_11(self):  # R3-2
        r = self.run_driver("/async@t1", env={"TGTRACE_POSTLOAD_TGTRACE": "1"})
        self.assertIn("TGTRACE REFUSED", r.stdout)
        self.assertIn("tgtrace_asgi's tracer is already installed", r.stdout)
        self.assertIn(("app/main.py", "async_entry"), self.symbols("t1"))

    @unittest.skipIf(sys.version_info >= (3, 12), "3.11 has one profiler slot")
    def test_a_replaced_thread_profiler_is_reported_on_the_part(self):  # R4
        r = self.run_driver("/sync@t1", env={"TGTRACE_CLOBBER_THREAD_PROFILE": "1"})
        self.assertIn("tracer is no longer installed", r.stderr)
        self.assertEqual({p["tracer_lost"] for p in self.parts()["t1"]}, {True})

    @unittest.skipIf(sys.version_info >= (3, 12), "3.11 has one profiler slot")
    def test_tgtrace_still_replaces_an_unrelated_profiler_on_3_11(self):  # R4
        r = subprocess.run(
            [self.python, "-I", "-c",
             "import sys; sys.path.insert(0, sys.argv[1]); sys.setprofile(lambda *a: None)\n"
             "import tgtrace; tgtrace._start(); print('STARTED', sys.getprofile() is tgtrace._profile)",
             PLUGIN], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("STARTED True", r.stdout)

    @unittest.skipIf(sys.version_info >= (3, 12), "3.11 has one profiler slot")
    def test_a_replaced_profiler_is_reported_on_the_part(self):  # R3-2
        r = self.run_driver("/async@t1", env={"TGTRACE_CLOBBER_PROFILE": "1"})
        self.assertIn("tracer is no longer installed", r.stderr)
        self.assertEqual({p["tracer_lost"] for p in self.parts()["t1"]}, {True})

    def test_an_import_error_inside_the_app_package_names_the_real_cause(self):  # R2-1
        with open(os.path.join(self.root, "app", "__init__.py"), "w") as f:
            f.write("import definitely_missing_dependency\n")
        r = self.run_driver("/async@t1")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("definitely_missing_dependency", r.stderr)

    def test_no_out_dir_is_a_pure_passthrough(self):
        r = self.run_driver("/async@t1", out=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("SENT 2", r.stdout)
        self.assertFalse(os.path.exists(self.out))

    def test_no_app_spec_refuses_at_import(self):
        r = self.run_driver("/async@t1", env={"TGTRACE_APP": ""})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("TGTRACE_APP is not set", r.stderr)


STARLETTE_APP = textwrap.dedent('''
    from starlette.applications import Starlette
    from starlette.background import BackgroundTask
    from starlette.middleware import Middleware
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route

    def sync_entry():
        return 1

    async def async_entry():
        return 1

    def bg_entry():
        return 1

    def sync_ep(request):
        sync_entry()
        return PlainTextResponse("ok")

    async def async_ep(request):
        await async_entry()
        return PlainTextResponse("ok")

    async def bg_ep(request):
        return PlainTextResponse("ok", background=BackgroundTask(bg_entry))

    class Passthrough(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            return await call_next(request)

    app = Starlette(
        routes=[Route("/sync", sync_ep), Route("/async", async_ep), Route("/bg", bg_ep)],
        middleware=[Middleware(Passthrough)],
    )
''')

STARLETTE_DRIVER = textwrap.dedent('''
    import sys
    sys.path[:0] = [sys.argv[1], sys.argv[2]]
    import tgtrace_asgi
    from starlette.testclient import TestClient
    with TestClient(tgtrace_asgi.app) as c:
        for path in ("/sync", "/async", "/bg"):
            assert c.get(path, headers={"x-testgraph-test": "t" + path[1:]}).text == "ok"
        c.get("/sync")
''')


def _starlette_python():
    py = os.environ.get("TGTRACE_STARLETTE_PY")
    if py and os.path.isfile(py):
        return py
    return None


@unittest.skipUnless(_starlette_python(), "set TGTRACE_STARLETTE_PY to a python with starlette+httpx")
class RealStarlette(_Harness):
    """The boundaries the stdlib fixture imitates, on real Starlette + BaseHTTPMiddleware."""

    def setUp(self):
        super().setUp()
        self.python = _starlette_python()
        with open(os.path.join(self.root, "app", "main.py"), "w") as f:
            f.write(STARLETTE_APP)
        with open(self.driver, "w") as f:
            f.write(STARLETTE_DRIVER)

    def test_sync_async_and_background_are_each_credited_to_their_test(self):
        r = self.run_driver()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(("app/main.py", "sync_entry"), self.symbols("tsync"))
        self.assertIn(("app/main.py", "async_entry"), self.symbols("tasync"))
        self.assertIn(("app/main.py", "bg_entry"), self.symbols("tbg"))
        self.assertNotIn(("app/main.py", "sync_entry"), self.symbols("tbg"))
        untested = {tuple(s) for s in self.special("_untested.")["symbols"]}
        self.assertIn(("app/main.py", "sync_entry"), untested)   # the request with no header

    def test_real_uvicorn_sigterm_keeps_parts_and_writes_untested(self):  # A2
        import signal
        import socket
        import time
        import urllib.request
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        e = {k: v for k, v in os.environ.items() if not k.startswith("TGTRACE_")}
        e.update(TGTRACE_APP="app.main:app", TGTRACE_ROOT=self.root,
                 TGTRACE_OUT_DIR=self.out, PYTHONPATH=PLUGIN)
        proc = subprocess.Popen(
            [self.python, "-m", "uvicorn", "tgtrace_asgi:app", "--port", str(port)],
            cwd=self.root, env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        url = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                urllib.request.urlopen(url + "/sync", timeout=1).read()   # no header
                break
            except OSError:
                time.sleep(0.1)
        req = urllib.request.Request(url + "/bg", headers={"x-testgraph-test": "tbg"})
        self.assertEqual(urllib.request.urlopen(req, timeout=5).read(), b"ok")
        proc.send_signal(signal.SIGTERM)
        out = proc.communicate(timeout=20)[0].decode()
        self.assertEqual(proc.returncode, -signal.SIGTERM, out)  # uvicorn re-raised it
        self.assertIn(("app/main.py", "bg_entry"), self.symbols("tbg"))
        untested = {tuple(s) for s in self.special("_untested.")["symbols"]}
        self.assertIn(("app/main.py", "sync_entry"), untested)


if __name__ == "__main__":
    unittest.main()
