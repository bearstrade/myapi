"""The stale-bytecode upgrade trap.

After an upgrade (git checkout <tag>) a restart can land on OLD code:
Python reuses __pycache__/*.pyc whenever the source mtime (seconds)
and size match, so a checkout landing within the same second and
keeping the file size leaves the stale cache "fresh". Fix A
(server.py: sys.dont_write_bytecode before the first project import)
stops the cache from being written at all; fix B
(services/ops.graceful_restart: purge *.pyc right before os.execv)
heals already-installed copies. Both are proven here, including the
trap itself reproduced on a REAL server process pair through
POST /v1/ops/restart -> os.execv.
"""

import ast
import http.client
import json
import os
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
import re
from typing import Callable, cast
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server as app_server
from services import ops as ops_service

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SERVER_PY = PROJECT_ROOT / "server.py"

# a free port for the live trap test (occupied stands are never
# touched: the child takes this explicit --port flag; override with
# MYAPI_042_TEST_PORT when 8952 is busy on the machine)
TRAP_PORT = int(os.environ.get("MYAPI_042_TEST_PORT", "8952"))
START_TIMEOUT = 30.0

# the port/pid probes below shell out to `ss` (iproute2): tests that
# need it skip with a clear reason when the utility is missing
SS_AVAILABLE = shutil.which("ss") is not None

# child-side reader for the hermetic trap arms: import a module from
# an explicit path (SourceFileLoader uses the __pycache__ cache) and
# print its VERSION — nothing else
_READ_VERSION = (
    "import importlib.util, sys\n"
    "spec = importlib.util.spec_from_file_location('vermod', sys.argv[1])\n"
    "mod = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(mod)\n"
    "print(mod.VERSION)\n"
)


def _port_busy(port: int) -> bool:
    probe = subprocess.run(["ss", "-tlnH", "sport = :%d" % port],
                           capture_output=True, text=True)
    return bool(probe.stdout.strip())


def _wait_listening(port: int, timeout: float = START_TIMEOUT) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if _port_busy(port):
            return True
        time.sleep(0.02)
    return False


def _listener_pid(port: int):
    """PID of the process listening on the port (None when free)."""
    probe = subprocess.run(["ss", "-tlnpH", "sport = :%d" % port],
                           capture_output=True, text=True)
    for token in probe.stdout.replace("(", " ").replace(",", " ").split():
        if token.startswith("pid="):
            return int(token[4:])
    return None


def _http_json(port: int, method: str, path: str) -> tuple:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path)
        response = conn.getresponse()
        body = json.loads(response.read() or b"{}")
        return response.status, body
    finally:
        conn.close()


class EnvGuardMixin(unittest.TestCase):
    """Save/clear the MYAPI_* knobs the tests flip (no leakage between
    tests and nothing inherited from a foreign terminal session).

    Subclassed as `class X(EnvGuardMixin, unittest.TestCase)`: the base
    class here is only for the type checker (setUp/addCleanup exist on
    the TestCase the mixin is combined with); it adds no tests."""

    __test__ = False

    def setUp(self):
        super().setUp()
        self._saved = {}
        for key in ("MYAPI_RESTART_DRY_RUN", "MYAPI_UPGRADE_DRY_RUN",
                    "MYAPI_GIT_BIN"):
            self._saved[key] = os.environ.pop(key, None)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# ── fix A: the flag ─────────────────────────────────────────────────
class DontWriteBytecodeFlagTest(unittest.TestCase):
    def test_flag_is_true_after_import(self):
        self.assertIs(app_server.sys.dont_write_bytecode, True)

    def test_flag_precedes_first_project_import(self):
        # AST check: the assignment must appear BEFORE the first
        # top-level project import (import config) — set later, the
        # first .pyc is already on disk by then
        tree = ast.parse(SERVER_PY.read_text(encoding="utf-8"))
        flag_line = None
        import_line = None
        for node in tree.body:
            if (isinstance(node, ast.Assign)
                    and isinstance(node.targets[0], ast.Attribute)
                    and isinstance(node.targets[0].value, ast.Name)
                    and node.targets[0].value.id == "sys"
                    and node.targets[0].attr == "dont_write_bytecode"):
                flag_line = node.lineno
            elif (import_line is None
                  and ((isinstance(node, ast.Import)
                        and any(alias.name == "config"
                                for alias in node.names))
                       or (isinstance(node, ast.ImportFrom)
                           and node.module == "config"))):
                import_line = node.lineno
        assert flag_line is not None and import_line is not None, (
            "AST guard: flag line %r / first project import %r not found "
            "in server.py (fix A missing or the import moved)"
            % (flag_line, import_line))
        self.assertLess(
            flag_line, import_line,
            "sys.dont_write_bytecode must be assigned BEFORE the first "
            "project import (import config): otherwise the cache is "
            "already written when the flag takes effect")


# ── fix B: the purge ────────────────────────────────────────────────
class CachePurgeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        # allowed places (incl. a nested package — any depth)
        for relative in ("__pycache__", "api/__pycache__",
                         "api/handlers/__pycache__",
                         "services/__pycache__", "storage/__pycache__",
                         "deeply/nested/pkg/__pycache__"):
            cache = self.root / relative
            cache.mkdir(parents=True, exist_ok=True)
            (cache / "mod.cpython-312.pyc").write_bytes(b"stale")
            (cache / "other.cpython-312.pyc").write_bytes(b"stale")
        # forbidden places
        for relative in ("tmp/__pycache__", "var/__pycache__",
                         ".git/__pycache__", "docs/__pycache__",
                         "docs/tasks/x/__pycache__"):
            cache = self.root / relative
            cache.mkdir(parents=True, exist_ok=True)
            (cache / "keep.cpython-312.pyc").write_bytes(b"keep")

    def _pyc_count(self, prefix: str) -> int:
        return len(list((self.root / prefix).glob("*.pyc")))

    def test_purges_only_allowed_caches(self):
        removed = ops_service._purge_bytecode_cache(self.root)
        self.assertEqual(removed, 12)  # 6 dirs x 2 .pyc
        for prefix in ("__pycache__", "api/__pycache__",
                       "api/handlers/__pycache__", "services/__pycache__",
                       "storage/__pycache__", "deeply/nested/pkg/__pycache__"):
            self.assertFalse((self.root / prefix).exists(),
                             "emptied cache dir left behind: " + prefix)
        for prefix in ("tmp/__pycache__", "var/__pycache__",
                       ".git/__pycache__", "docs/__pycache__",
                       "docs/tasks/x/__pycache__"):
            self.assertTrue((self.root / prefix
                             / "keep.cpython-312.pyc").exists(), prefix)
        # non-.pyc content inside an allowed cache dir stays (and the
        # dir itself then stays: only *.pyc are cache property)
        keeper = self.root / "services" / "__pycache__"
        keeper.mkdir()
        (keeper / "notes.txt").write_bytes(b"keep")
        (keeper / "mod.cpython-312.pyc").write_bytes(b"stale")
        removed = ops_service._purge_bytecode_cache(self.root)
        self.assertEqual(removed, 1)
        self.assertTrue((keeper / "notes.txt").exists())
        self.assertFalse((keeper / "mod.cpython-312.pyc").exists())

    def test_symlinked_cache_dir_is_not_followed(self):
        # the victim lives OUTSIDE the purged root: reachable only
        # through a symlink — exactly what the purge must not follow
        outside = Path(tempfile.mkdtemp(prefix="myapi-upg-outside-"))
        self.addCleanup(outside and (lambda: shutil.rmtree(
            outside, ignore_errors=True)))
        victim = outside / "__pycache__"
        victim.mkdir()
        (victim / "precious.cpython-312.pyc").write_bytes(b"precious")
        link_parent = self.root / "linked-snap"
        link_parent.mkdir()
        os.symlink(victim, link_parent / "__pycache__",
                   target_is_directory=True)
        ops_service._purge_bytecode_cache(self.root)
        self.assertTrue((victim / "precious.cpython-312.pyc").exists(),
                        "the purge followed a symlinked __pycache__")
        self.assertTrue(
            (link_parent / "__pycache__").is_symlink(),
            "the purge replaced the symlink itself")

    def test_missing_root_is_noop(self):
        self.assertEqual(
            ops_service._purge_bytecode_cache(self.root / "not-there"), 0)

    def test_filesystem_error_logs_warning_and_continues(self):
        def flaky_unlink(path, *args, **kwargs):
            raise OSError("permission denied (stub)")

        with mock.patch.object(ops_service.os, "unlink", flaky_unlink), \
                self.assertLogs("myapi", level="WARNING") as captured:
            removed = ops_service._purge_bytecode_cache(self.root)
        self.assertEqual(removed, 0)  # nothing deleted, nothing raised
        self.assertIn("bytecode cache", "\n".join(captured.output))


# ── fix B wiring inside graceful_restart ────────────────────────────
class RestartPurgeWiringTest(EnvGuardMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    @staticmethod
    def _quiet_server():
        class _QuietServer:
            def shutdown(self):
                pass

            def server_close(self):
                pass
        return _QuietServer()

    def test_exec_path_closes_db_then_purges_then_execv(self):
        calls = []
        ops_service.register_db_closer(lambda: calls.append("db_close"))
        self.addCleanup(ops_service.register_db_closer, cast(Callable[[], None], None))
        with mock.patch.object(
                ops_service, "_purge_bytecode_cache",
                side_effect=lambda *args, **kwargs: calls.append("purge")), \
                mock.patch.object(
                    ops_service.os, "execv",
                    side_effect=lambda *args, **kwargs: calls.append("execv")):
            result = ops_service.graceful_restart(self._quiet_server(), None)
        self.assertTrue(result["exec"])
        self.assertEqual(calls, ["db_close", "purge", "execv"])

    def test_dry_run_restart_keeps_cache_on_disk(self):
        cache = Path(self._tmp.name) / "__pycache__"
        cache.mkdir()
        (cache / "config.cpython-312.pyc").write_bytes(b"stale")
        os.environ["MYAPI_RESTART_DRY_RUN"] = "1"
        with mock.patch.object(
                ops_service, "_purge_bytecode_cache",
                side_effect=AssertionError("dry-run must not purge")):
            result = ops_service.graceful_restart(self._quiet_server(), None)
        self.assertFalse(result["exec"])
        self.assertTrue((cache / "config.cpython-312.pyc").exists())


# ── the trap, hermetic arms (real child interpreters) ───────────────
@unittest.skipIf(
    sys.flags.dont_write_bytecode,
    "precondition is a real __pycache__/*.pyc written by a child "
    "import; bytecode writing is disabled (PYTHONDONTWRITEBYTECODE=1), "
    "so the same-mtime trap cannot be staged here")
class TrapSameMtimeSizeTest(unittest.TestCase):
    PAD = 40

    def _write_module(self, path: Path, version: str) -> None:
        source = "PAD = '%s'\nVERSION = '%s'\n" % ("x" * self.PAD, version)
        path.write_text(source, encoding="utf-8")

    def _read_version(self, module: Path) -> str:
        done = subprocess.run(
            [sys.executable, "-c", _READ_VERSION, str(module)],
            capture_output=True, text=True, check=True)
        return done.stdout.strip().splitlines()[-1]

    def _stage_trap(self, work: Path) -> Path:
        """Release 1 imported (cache on disk); release 2 written with
        the SAME byte size and pinned to the cache's mtime second."""
        module = work / "trapmod.py"
        self._write_module(module, "v0.4.1")
        self.assertEqual(self._read_version(module), "v0.4.1")
        pyc = next(work.rglob("__pycache__/*.pyc"))
        source_mtime, source_size = struct.unpack(
            "<II", pyc.read_bytes()[8:16])
        self._write_module(module, "v0.4.2")
        self.assertEqual(module.stat().st_size, source_size,
                         "trap setup: source size changed")
        os.utime(module, (source_mtime, source_mtime))
        return module

    def test_child_reads_new_source_with_purge(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        work = Path(self._tmp.name)
        module = self._stage_trap(work)
        removed = ops_service._purge_bytecode_cache(work)
        self.assertGreaterEqual(removed, 1)
        self.assertEqual(self._read_version(module), "v0.4.2")

    def test_trap_reproduces_without_purge(self):
        # control arm: it documents the trap the fix removes. If it
        # ever fails, CPython changed its cache validation and fix A
        # alone already covers the product
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        work = Path(self._tmp.name)
        module = self._stage_trap(work)
        self.assertEqual(self._read_version(module), "v0.4.1")


# ── the trap, live: a REAL server restart via os.execv ──────────────
@unittest.skipIf(
    not SS_AVAILABLE,
    "port/pid probes need the `ss` utility (iproute2), which is not "
    "on PATH on this machine")
class TrapLiveRestartTest(unittest.TestCase):
    """The MAIN test: release 1 runs as a real server with
    config.py "0.4.1"; its bytecode cache sits on disk. Release 2
    rewrites config.py to "0.4.2" — same byte size, mtime pinned to
    the cache's second — then POST /v1/ops/restart exec-replaces the
    process (os.execv keeps the PID: proven by the listener PID).
    Without fix B the restarted server imports the stale cache and
    keeps answering v0.4.1; with it — v0.4.2."""

    def _copy_product(self, work: Path) -> None:
        """The installed-product snapshot: the CURRENT working tree's
        code (what an upgrade would leave on disk), minus caches."""
        def _ignore(directory, names):
            return [name for name in names
                    if name == "__pycache__" or name.endswith(".pyc")]

        for source in PROJECT_ROOT.glob("*.py"):
            shutil.copy2(source, work / source.name)
        for package in ("api", "services", "storage", "static"):
            shutil.copytree(PROJECT_ROOT / package, work / package,
                            ignore=_ignore)

    def _stop_by_pid(self, pid) -> None:
        """SIGTERM the numeric PID, then wait for the port to be free.

        SIGTERM alone is not enough on the RED path: the failing
        assertion fires while the server is mid-drain, and the test
        process can reach its own exit before the child reaps. Escapes
        are escape-proofed: TERM -> wait; still listening -> TERM again
        -> wait; only the exact numeric PID is ever signalled.
        """
        if pid is None:
            pid = _listener_pid(TRAP_PORT)
        if pid is None:
            return
        for attempt in range(3):
            try:
                os.kill(pid, 15)
            except ProcessLookupError:
                break
            end = time.monotonic() + 5.0
            while _port_busy(TRAP_PORT) and time.monotonic() < end:
                time.sleep(0.02)
            if not _port_busy(TRAP_PORT):
                return
        # the last resort stays within the SAME numeric PID: a longer
        # wait for the graceful shutdown path (drain + db close)
        end = time.monotonic() + 15.0
        while _port_busy(TRAP_PORT) and time.monotonic() < end:
            try:
                os.kill(pid, 0)  # existence probe only, no signal
            except ProcessLookupError:
                return
            time.sleep(0.05)

    def test_restarted_server_answers_new_code(self):
        self.assertFalse(_port_busy(TRAP_PORT),
                         "port %d is busy before the test" % TRAP_PORT)
        self._tmp = tempfile.TemporaryDirectory(prefix="myapi-upg-live-")
        self.addCleanup(self._tmp.cleanup)
        work = Path(self._tmp.name)
        self._copy_product(work)
        config_py = work / "config.py"
        old_source = config_py.read_text(encoding="utf-8")
        # NOT pinned to a literal: read the version the copy really has
        # and derive the "next release" from it (flipping the last digit
        # keeps the byte size — the trap's condition). A hardcoded
        # '0.4.1' broke on every release bump.
        version_match = re.search(r'^VERSION = "(\d+)\.(\d+)\.(\d+)"$',
                                  old_source, re.MULTILINE)
        assert version_match is not None, "VERSION line not found"
        old_version = version_match.group(0)[len('VERSION = "'):-1]
        major, minor, patch = (int(g) for g in version_match.groups())
        new_patch = patch + 1 if patch < 9 else patch - 1
        new_version = "%d.%d.%d" % (major, minor, new_patch)
        self.assertNotEqual(new_version, old_version)

        env_file = work / "trap.env"
        env_file.write_text(
            "MYAPI_SECRETS_KEY=%s\nMYAPI_SESSION_SECRET=%s\nMYAPI_ENV=test\n"
            % (secrets.token_hex(32), secrets.token_hex(32)),
            encoding="utf-8")
        os.chmod(env_file, 0o600)
        log_path = work / "trap-server.log"

        env = {key: value for key, value in os.environ.items()
               if not key.startswith("MYAPI_")}
        log_handle = open(log_path, "ab")
        first = subprocess.Popen(
            [sys.executable, "server.py", "--port", str(TRAP_PORT),
             "--db", str(work / "trap.db"), "--env", str(env_file)],
            cwd=str(work), env=env,
            stdout=log_handle, stderr=subprocess.STDOUT,
            start_new_session=True)
        # the port must be free again when the test ends — no matter
        # which path (green, RED, crash) it takes (registered FIRST so
        # it runs LAST, after the tempdir is gone)
        self.addCleanup(self.assertFalse, _port_busy(TRAP_PORT))

        def _fail_note():
            return "server log tail: %s" % log_path.read_text(
                encoding="utf-8", errors="replace")[-2000:]

        self.assertTrue(_wait_listening(TRAP_PORT),
                        "release 1 did not start; " + _fail_note())
        # the listener PID is pinned for the WHOLE test: os.execv keeps
        # it, and any cleanup targets exactly this numeric PID
        first_pid = _listener_pid(TRAP_PORT)
        self.addCleanup(self._stop_by_pid, first_pid)
        self.addCleanup(log_handle.close)
        status, body = _http_json(TRAP_PORT, "GET", "/v1/ops/version")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["current"], "v" + old_version)

        # the poison cache: whichever way it appeared (written by the
        # old-code start, or absent under fix A — then compiled
        # explicitly, as any pre-fix installed copy would have it)
        pyc = work / "__pycache__" / ("config.cpython-%d%d.pyc"
                                      % sys.version_info[:2])
        if not pyc.exists():
            subprocess.run(
                [sys.executable, "-c",
                 "import py_compile, sys; py_compile.compile(sys.argv[1])",
                 str(config_py)], check=True)
        self.assertTrue(pyc.exists(), "poison cache was not created")
        source_mtime, source_size = struct.unpack(
            "<II", pyc.read_bytes()[8:16])

        # release 2: same byte size, pinned to the cache's second
        new_source = old_source.replace(
            'VERSION = "%s"' % old_version, 'VERSION = "%s"' % new_version)
        self.assertNotEqual(new_source, old_source)
        self.assertEqual(len(new_source.encode("utf-8")),
                         len(old_source.encode("utf-8")))
        config_py.write_text(new_source, encoding="utf-8")
        self.assertEqual(config_py.stat().st_size, source_size)
        os.utime(config_py, (source_mtime, source_mtime))

        # the real restart: drain + purge + os.execv. The endpoint
        # answers 202 from a 0.5s-deferred timer thread and the port
        # may never go down, so "port is listening" is NOT completion:
        # poll the version until the NEW release answers (or fail)
        status, body = _http_json(TRAP_PORT, "POST", "/v1/ops/restart")
        self.assertEqual(status, 202, body)
        version_after = None
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            try:
                _status, body = _http_json(TRAP_PORT, "GET",
                                            "/v1/ops/version")
                version_after = body["data"]["current"]
            except (OSError, ValueError):
                version_after = None  # drain gap: the old image is gone
            if version_after == "v" + new_version:
                break
            time.sleep(0.05)
        self.assertEqual(
            version_after, "v" + new_version,
            "the restarted server is running STALE bytecode "
            "(expected v%s after the same-mtime same-size upgrade); "
            % new_version
            + _fail_note())
        # the exec-replaced image keeps the PID (os.execv semantics):
        # by now the restart has certainly happened
        self.assertEqual(_listener_pid(TRAP_PORT), first_pid,
                         "the listener PID changed: this was not an "
                         "os.execv restart of the same process")

        # fix A: the restarted server leaves no cache behind at all
        self.assertEqual(
            len(list(work.rglob("__pycache__"))), 0,
            "__pycache__ dirs remain after the restart")
        # a real exec happened: the boot banner appears twice
        self.assertGreaterEqual(
            log_path.read_text(encoding="utf-8",
                               errors="replace").count("server started on"),
            2, "the restart did not re-exec the server; " + _fail_note())

# ── upgrade mechanism regression ────────────────────────────────────
class UpgradeMechanismRegressionTest(EnvGuardMixin, unittest.TestCase):
    _STUB_GIT = (
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        "  ls-remote) printf 'abc123\\trefs/tags/v0.4.2\\n';;\n"
        "  describe) printf 'v0.4.1\\n';;\n"
        "  *) exit 0;;\n"
        "esac\n"
    )

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        stub = Path(self._tmp.name) / "git-stub"
        stub.write_text(self._STUB_GIT, encoding="utf-8")
        stub.chmod(stub.stat().st_mode | 0o111)
        os.environ["MYAPI_GIT_BIN"] = str(stub)
        os.environ["MYAPI_UPGRADE_DRY_RUN"] = "1"
        os.environ["MYAPI_RESTART_DRY_RUN"] = "1"
        ops_service.reset_upgrade_state()
        self.addCleanup(ops_service.reset_upgrade_state)

    def test_restart_result_shape_unchanged(self):
        class _QuietServer:
            def shutdown(self):
                pass

            def server_close(self):
                pass
        result = ops_service.graceful_restart(_QuietServer(), None)
        for key in ("drained", "cut", "idle_closed", "exec"):
            self.assertIn(key, result)
        self.assertFalse(result["exec"])

    def test_upgrade_still_calls_on_complete_with_target(self):
        completed = []
        started = ops_service.start_upgrade(
            on_complete=completed.append)
        self.assertTrue(started)
        deadline = time.monotonic() + 5.0
        while (ops_service.upgrade_status()["state"]
               not in ("done", "failed")) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(ops_service.upgrade_status()["state"], "done")
        self.assertEqual(completed, ["v0.4.2"])


if __name__ == "__main__":
    unittest.main()
