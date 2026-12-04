"""ASGI wrapper: record every function that RAN while serving each e2e test's requests.

The server-side half of the e2e trace (#157 step 1). Playwright tests send an
`x-testgraph-test: <testInfo.testId>` header on every request; this wrapper
reads it, and every function under TGTRACE_ROOT that starts while that request
(or websocket connection) is being served is recorded against that test id. verify (`--trace`) then
credits a tagged test only if its requests reached its journey's entries.

Standalone like `tgtrace.py`, and for the same reasons: it loads into the
TARGET's interpreter (its own venv, its own dependencies) and imports nothing
from testgraph or the rest of `harness/`. Configured by environment only:

    TGTRACE_APP      "module:attr" of the real ASGI app (required)
    TGTRACE_OUT_DIR  directory for part files (unset: no tracing, pure passthrough)
    TGTRACE_ROOT     only record functions defined under this directory (default: cwd)
    TGTRACE_SKIP     colon-separated path fragments to ignore (default: the test dirs)

Run as:  TGTRACE_APP=app.main:app python -m uvicorn tgtrace_asgi:app

Outputs in TGTRACE_OUT_DIR, each written atomically (temp file + rename):

    _server.json                  on import, once tracing is on and the app has
                                  imported: proof the wrapper loaded
    <id>.<pid>.<token>.<seq>.json one per request carrying the header, written
                                  AFTER the wrapped app call returns
    _untested.<pid>.<token>.json  at lifespan shutdown and at exit: what ran with
                                  no test id (startup, lifespan, scheduler threads);
                                  never credits a test. Written at shutdown because
                                  uvicorn re-raises SIGTERM after it, and a process
                                  killed by a signal never runs atexit.

No fsync: the rename already keeps a killed SERVER from leaving a partial file,
and that is the failure e2e runs see. fsync only adds OS-crash safety, at ~5 ms
per request on the event loop, which slowed a 50-way run 1.8x (review A4).

A failed write is reported on stderr and never raised: tracing must not change
how a request ends (review A1). A missing part reads as "never entered" later.

One part per request, never one file per test rewritten in place: a test's later
requests must not overwrite its earlier ones, and a server killed mid-run keeps
every part already written (#168). verify merges the parts by the `test` field;
the file name carries a sanitized copy of the id for humans only. <token> is
random per process (reset after a fork), so a restarted server with a reused
pid never overwrites an earlier life's parts.

TGTRACE_APP must name the app INSTANCE. A class is refused at import; a factory
function (`create_app`) is not detected and answers 500 to every request:
point TGTRACE_APP at the module-level app it builds.

Why the part is written after the app call returns: Starlette runs
BackgroundTasks inside that call, after the response body is sent, so their
work is included (confirmed on Starlette 0.41.3, plain and BaseHTTPMiddleware).

Why a ContextVar: the request's id must follow its work into the threadpool
(sync endpoints, sync background tasks) and into tasks a task group spawns, and
must NOT leak into concurrent requests. anyio and asyncio copy the context at
those boundaries, after this wrapper sets the variable. The value is a set that
those copies share, so work in a worker thread lands in the same request's set.

Known limit: work a request hands to something that does NOT copy the context
(a plain `threading.Thread`, `loop.run_in_executor`, a queue worker started in
lifespan) runs with no id and lands in the untested bucket, so a journey whose
entry runs there reads as "never entered" (review A7). honeyslate's app/ uses
none of them (2026-12-04).
"""
import atexit
import contextvars
import importlib
import inspect
import itertools
import json
import os
import re
import sys
import threading

# 0-2 and 5 are reserved (debugger, coverage, profiler, optimizer); 3 is
# tgtrace.py's, so a backend pytest run with -p tgtrace can import this too.
TOOL_ID = 4

_app_spec = os.environ.get("TGTRACE_APP")
_out_dir = os.environ.get("TGTRACE_OUT_DIR")
if _out_dir:
    _out_dir = os.path.abspath(_out_dir)
# `_root` is what the files report, as configured. Matching uses realpath on
# both sides: co_filename comes from the import path, which may not go through
# the same symlink as TGTRACE_ROOT (review A6), and writing the resolved path
# would make /var/... read back as /private/var/... on macOS (review R2-2).
_root = os.path.abspath(os.environ.get("TGTRACE_ROOT", os.getcwd()))
_root_real = os.path.realpath(_root)
_skip = tuple(
    p for p in os.environ.get("TGTRACE_SKIP", "/tests/:/test_:/.venv/").split(":") if p
)

HEADER = b"x-testgraph-test"

_current = contextvars.ContextVar("tgtrace_asgi_request", default=None)
_untested = set()
_seq = itertools.count()
# In every file name beside the pid: a server restarted into the same out dir
# can get the same pid (pid 1 in a container) and restart seq at 0, which would
# overwrite the earlier life's parts (review R3-6).
_token = os.urandom(4).hex()


def _reseed_after_fork():
    # A forked worker (gunicorn --preload) inherits the parent's token and seq;
    # a recycled worker pid would then reuse its names (review R4).
    global _token, _seq
    _token = os.urandom(4).hex()
    _seq = itertools.count()


os.register_at_fork(after_in_child=_reseed_after_fork)
_seen_files = {}  # filename -> relpath or None (outside root, or skipped)
_real_app = None

_HAVE_MONITORING = hasattr(sys, "monitoring")


def _relpath(filename):
    """Path relative to the traced root, or None if this file is not ours.

    Same rules as tgtrace._relpath: memoised, and the skip list is matched
    against the RELATIVE path so a root that itself sits under a directory
    named `tests` still records its own source."""
    if filename in _seen_files:
        return _seen_files[filename]
    rel = None
    if filename and not filename.startswith("<"):
        candidate = _under_root(filename)
        if candidate is not None and not any(s in os.sep + candidate for s in _skip):
            rel = candidate
    _seen_files[filename] = rel
    return rel


def _under_root(filename):
    """`filename` relative to the root, spelled as tgtrace.py spells it.

    The unresolved path first, as tgtrace does: a symlinked subdirectory or a
    file linked in from outside keeps the name it was imported by, so both
    traces name the same symbol (review R3-1). Then the resolved root (an
    unresolved file under a symlinked root, A6), then both resolved."""
    path = os.path.abspath(filename)
    for root in (_root, _root_real):
        if path.startswith(root + os.sep):
            return os.path.relpath(path, root)
    path = os.path.realpath(filename)
    if path.startswith(_root_real + os.sep):
        return os.path.relpath(path, _root_real)
    return None


def _record(code):
    rel = _relpath(getattr(code, "co_filename", None))
    if rel is None:
        return
    bucket = _current.get()
    (_untested if bucket is None else bucket).add(
        (rel, getattr(code, "co_qualname", None) or code.co_name)
    )


def _profile(frame, event, arg):
    if event == "call":
        _record(frame.f_code)


def _start():
    if _HAVE_MONITORING:
        mon = sys.monitoring
        mon.use_tool_id(TOOL_ID, "testgraph-trace-asgi")
        mon.register_callback(
            TOOL_ID, mon.events.PY_START, lambda code, offset: _record(code)
        )
        mon.set_events(TOOL_ID, mon.events.PY_START)
    else:
        # 3.11 has one profiler slot, so a second tracer would silently replace
        # the first (tgtrace in the same pytest process, say). Refuse instead
        # (review R2-3); on 3.12+ the tool ids keep them apart.
        if sys.getprofile() is not None or threading.getprofile() is not None:
            raise RuntimeError(
                "tgtrace_asgi: another profiler is already installed "
                f"({sys.getprofile() or threading.getprofile()!r}); "
                "on Python < 3.12 only one can run."
            )
        # setprofile covers only the calling thread; threading.setprofile covers
        # threads started later (the threadpool sync endpoints run in).
        sys.setprofile(_profile)
        threading.setprofile(_profile)


def _stop():
    if _HAVE_MONITORING:
        sys.monitoring.set_events(TOOL_ID, 0)
        sys.monitoring.free_tool_id(TOOL_ID)
    else:
        sys.setprofile(None)
        threading.setprofile(None)


def _tracer_lost():
    """True when, on 3.11, something replaced our profiler after we started.

    Checked when a part is written, in the thread serving the request. A part
    recorded without the tracer is empty for a reason no reader could guess
    (review R3-2), so it says so."""
    return not _HAVE_MONITORING and (
        sys.getprofile() is not _profile or threading.getprofile() is not _profile
    )


def _snapshot(symbols):
    """Sorted list of `symbols`, safe while a straggler thread still adds to it.

    `set.copy()` is one atomic operation (the GIL, or the set's own lock on a
    free-threaded build), unlike iterating the live set, which raises if
    another thread grows it (review A5)."""
    return sorted(map(list, symbols.copy()))


def _safe_name(test_id):
    # No "_" and no ".": a leading "_" is reserved for _server/_untested, and
    # "." separates the name from pid, token and seq.
    # The `test` field is authoritative.
    return re.sub(r"[^A-Za-z0-9-]", "-", test_id)[:100] or "-"


def _write(path, payload):
    """Write so `path` is either absent or whole after a killed process (#108, #168)."""
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp, "w") as f:
            json.dump(payload, f, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _write_part(test_id, symbols):
    seq = next(_seq)
    lost = _tracer_lost()
    if lost:
        _warn_text(f"the tracer is no longer installed (sys.getprofile() is "
                   f"{sys.getprofile()!r}); part for test {test_id!r} is incomplete")
    name = f"{_safe_name(test_id)}.{os.getpid()}.{_token}.{seq}.json"
    _write(os.path.join(_out_dir, name), {
        "test": test_id,
        "pid": os.getpid(),
        "seq": seq,
        "root": _root,
        "tracer_lost": lost,
        "symbols": _snapshot(symbols),
    })


def _write_untested():
    _write(os.path.join(_out_dir, f"_untested.{os.getpid()}.{_token}.json"), {
        "pid": os.getpid(),
        "root": _root,
        "symbols": _snapshot(_untested),
    })


def _warn_text(text):
    try:
        sys.stderr.write(f"tgtrace_asgi: {text}\n")
        sys.stderr.flush()
    except Exception:
        pass


def _warn(what, exc):
    _warn_text(f"could not write {what}: {exc!r}")


def _safely(fn, what, *args):
    try:
        fn(*args)
    except Exception as exc:
        _warn(what, exc)


def _import_app(spec):
    """Import the real app at our import, after the tracer is on.

    Eager, as uvicorn itself imports an app: a bad spec then fails the server
    at startup under every `--lifespan` mode, with the target's own exception
    chained, instead of serving 500s (review A3, R2-1, R2-5). Tracing is
    already on, so the app's import-time work lands in the untested bucket."""
    module, _, attr = spec.partition(":")
    try:
        obj = importlib.import_module(module)
        for part in (attr or "app").split("."):
            obj = getattr(obj, part)
    except Exception as exc:
        raise RuntimeError(
            f"tgtrace_asgi: cannot load TGTRACE_APP={spec!r} from cwd "
            f"{os.getcwd()!r}: {exc!r}"
        ) from exc
    if obj is app:
        raise RuntimeError(f"tgtrace_asgi: TGTRACE_APP={spec!r} names the wrapper itself; "
                           f"point it at the real app, e.g. app.main:app.")
    if not callable(obj):
        raise RuntimeError(f"tgtrace_asgi: TGTRACE_APP={spec!r} is not callable: {obj!r}")
    if inspect.isclass(obj):
        # The class (FastAPI), not an instance: every request would 500 (R3-4).
        # Signature inspection was dropped: it evaluates annotations on 3.14
        # and refused valid apps (review R4).
        raise RuntimeError(
            f"tgtrace_asgi: TGTRACE_APP={spec!r} is a class, not an ASGI app "
            f"instance. Point it at the app object, e.g. a module-level `app`."
        )
    return obj


def _test_id(scope):
    for name, value in scope.get("headers") or ():
        if name.lower() == HEADER:
            return value.decode("latin-1").strip() or None
    return None


async def _lifespan(scope, receive, send):
    """Write `_untested` when the app reports shutdown complete (review A2).

    Known limit (review R2-4): it needs the app to speak lifespan. Under
    `--lifespan off`, an app that rejects the lifespan scope, or one that
    raises at shutdown without sending `shutdown.failed`, a SIGTERM still loses
    `_untested` (SIGINT does not). Parts are never affected; the bucket only
    explains what ran outside any test."""
    real = _real_app
    if not _out_dir:
        return await real(scope, receive, send)

    async def send_and_flush(message):
        if message.get("type") in ("lifespan.shutdown.complete", "lifespan.shutdown.failed"):
            _safely(_write_untested, "_untested")
        await send(message)

    return await real(scope, receive, send_and_flush)


async def app(scope, receive, send):
    kind = scope.get("type")
    if kind == "lifespan":
        return await _lifespan(scope, receive, send)
    real = _real_app
    test_id = _test_id(scope) if _out_dir and kind in ("http", "websocket") else None
    if test_id is None:
        return await real(scope, receive, send)
    symbols = set()
    token = _current.set(symbols)
    try:
        return await real(scope, receive, send)
    finally:
        _current.reset(token)
        # In `finally`: a request that crashed still reached whatever it
        # reached, and a test that fails is judged on its status, not here.
        _safely(_write_part, f"the part for test {test_id!r}", test_id, symbols)


if not _app_spec:
    raise RuntimeError(
        "tgtrace_asgi: TGTRACE_APP is not set. Set it to the real app as "
        "'module:attr', e.g. TGTRACE_APP=app.main:app."
    )

if _out_dir:
    os.makedirs(_out_dir, exist_ok=True)
    _start()  # before the proof file: a tracer that cannot start leaves none (review A9)

# Before the proof file too: `_server.json` means the wrapper AND the app loaded.
# Any failure up to the proof file releases the tracer (R3-3, R4).
try:
    _real_app = _import_app(_app_spec)
    if _out_dir:
        _write(os.path.join(_out_dir, "_server.json"), {
            "pid": os.getpid(),
            "root": _root,
            "app": _app_spec,
            "python": sys.version.split()[0],
            "backend": "sys.monitoring" if _HAVE_MONITORING else "sys.setprofile",
        })
except BaseException:
    if _out_dir:
        _stop()  # must not leave tool 4 / the profiler claimed
    raise

if _out_dir:
    atexit.register(_safely, _write_untested, "_untested")
