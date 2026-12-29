"""The operations contour — version, upgrade state machine
+ lock, graceful drain (sleep-stub request), restart dry-run, env
hot-reload mtime trigger.

The git binary is substituted through MYAPI_GIT_BIN (echo-stubs);
exec/checkout are never performed in tests (MYAPI_UPGRADE_DRY_RUN /
MYAPI_RESTART_DRY_RUN).
"""

import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import db
from api import router
from api.http import Request
from services import ops as ops_service

# a fake "git" answering canned ls-remote/describe output (mode +x)
_STUB_GIT = """#!/bin/sh
case "$1" in
  ls-remote) printf 'abc123\\trefs/tags/v0.1.0\\ndef456\\trefs/tags/v0.5.2\\n';;
  describe) printf 'v0.2.0\\n';;
  *) exit 0;;
esac
"""

_STUB_GIT_OFFLINE = """#!/bin/sh
exit 1
"""


def _write_stub(source: str) -> Path:
    directory = Path(tempfile.mkdtemp(prefix="myapi-git-stub-"))
    stub = directory / "git-stub"
    stub.write_text(source, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    return stub


class OpsTestBase(unittest.TestCase):
    """Fresh DB + context; git stub and dry-run flags hermetic."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(conn.close)
        self.context = router.AppContext(
            db=conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False)
        self._env = {}
        for key in ("MYAPI_GIT_BIN", "MYAPI_UPGRADE_DRY_RUN",
                    "MYAPI_RESTART_DRY_RUN", "MYAPI_DEPLOY_MODE"):
            self._env[key] = os.environ.pop(key, None)
        os.environ["MYAPI_UPGRADE_DRY_RUN"] = "1"
        os.environ["MYAPI_RESTART_DRY_RUN"] = "1"
        # pin the deploy mode to "host" so the classic suite
        # behaves identically on a bare host AND inside a Docker
        # container (where /.dockerenv / MYAPI_IN_DOCKER would
        # otherwise flip deploy_mode and break the upgrade tests)
        os.environ["MYAPI_DEPLOY_MODE"] = "host"
        self.addCleanup(self._restore_env)
        self.stub = _write_stub(_STUB_GIT)
        os.environ["MYAPI_GIT_BIN"] = str(self.stub)
        ops_service.reset_upgrade_state()
        self.addCleanup(ops_service.reset_upgrade_state)

    def _restore_env(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def call(self, method, path, body=None):
        raw = json.dumps(body) if body is not None else ""
        request = Request(method=method, path=path, raw_body=raw)
        return router.handle(request, self.context)


class VersionTest(OpsTestBase):
    def test_version_shape_with_stub_git(self):
        status, payload = self.call("GET", "/v1/ops/version")
        self.assertEqual(status, 200)
        data = payload["data"]
        self.assertEqual(data["current"], "v0.5.1")  # config.VERSION (describe stub v0.2.0 no longer matches)
        self.assertEqual(data["latest"], "v0.5.2")
        self.assertFalse(data["up_to_date"])
        self.assertFalse(data["restart_required"])

    def test_version_up_to_date_when_latest_is_older(self):
        # stub's describe (v0.2.0) vs a latest of v0.1.0-only remote —
        # current still comes from config.VERSION
        stub = _write_stub(
            "#!/bin/sh\ncase \"$1\" in ls-remote)"
            " printf 'abc\\trefs/tags/v0.1.0\\n';;"
            " describe) printf 'v0.2.0\\n';; esac\n")
        os.environ["MYAPI_GIT_BIN"] = str(stub)
        status, payload = self.call("GET", "/v1/ops/version")
        data = payload["data"]
        self.assertEqual(data["latest"], "v0.1.0")
        self.assertTrue(data["up_to_date"])

    def test_offline_latest_is_null_and_up_to_date_null(self):
        stub = _write_stub(_STUB_GIT_OFFLINE)
        os.environ["MYAPI_GIT_BIN"] = str(stub)
        status, payload = self.call("GET", "/v1/ops/version")
        data = payload["data"]
        self.assertIsNone(data["latest"])
        self.assertIsNone(data["up_to_date"])

    def test_tag_comparison_is_numeric_not_lexical(self):
        self.assertGreater(ops_service._tag_key("v0.10.0"),
                           ops_service._tag_key("v0.9.1"))
        self.assertEqual(ops_service._tag_key("v0.2.0"),
                         ops_service._tag_key("v0.2.0"))


class UpgradeTest(OpsTestBase):
    def _wait_state(self, wanted, timeout=5.0):
        deadline = time.monotonic() + timeout
        data: dict = {}
        while time.monotonic() < deadline:
            _status, payload = self.call("GET", "/v1/ops/upgrade/status")
            data = payload["data"]
            if data["state"] == wanted:
                return data
            time.sleep(0.02)
        # the loop body runs at least once (deadline is strictly in the
        # future), so `data` always carries the last observed status
        return data

    def test_upgrade_dry_run_reaches_done_with_honest_tail(self):
        status, payload = self.call("POST", "/v1/ops/upgrade", {})
        self.assertEqual(status, 202)
        self.assertTrue(payload["data"]["started"])
        data = self._wait_state("done")
        self.assertEqual(data["target"], "v0.5.2")
        joined = "\n".join(data["log"])
        self.assertIn("dry-run: fetch simulated", joined)
        self.assertIn("dry-run: checkout v0.5.2 simulated", joined)

    def test_status_starts_idle(self):
        _status, payload = self.call("GET", "/v1/ops/upgrade/status")
        self.assertEqual(payload["data"]["state"], "idle")

    def test_second_upgrade_while_running_is_409(self):
        # a stub whose fetch "hangs" briefly keeps the state running
        slow = _write_stub(
            "#!/bin/sh\nsleep 1\ncase \"$1\" in ls-remote)"
            " printf 'x\\trefs/tags/v0.9.9\\n';; esac\n")
        os.environ["MYAPI_GIT_BIN"] = str(slow)
        os.environ.pop("MYAPI_UPGRADE_DRY_RUN")
        status, _payload = self.call("POST", "/v1/ops/upgrade", {})
        self.assertEqual(status, 202)
        status, payload = self.call("POST", "/v1/ops/upgrade", {})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "upgrade_busy")
        self._wait_state("done", timeout=8)

    def test_failed_git_reports_failed_state(self):
        broken = _write_stub("#!/bin/sh\nexit 1\n")
        os.environ["MYAPI_GIT_BIN"] = str(broken)
        os.environ.pop("MYAPI_UPGRADE_DRY_RUN")
        self.call("POST", "/v1/ops/upgrade", {})
        data = self._wait_state("failed")
        joined = "\n".join(data["log"])
        self.assertIn("latest tag unknown", joined)

    def test_log_tail_is_bounded_to_20_lines(self):
        for _ in range(30):
            ops_service._ulog("line")
        _status, payload = self.call("GET", "/v1/ops/upgrade/status")
        self.assertEqual(len(payload["data"]["log"]), 20)


class RestartDryRunTest(OpsTestBase):
    def test_restart_endpoint_without_hook_answers_note(self):
        status, payload = self.call("POST", "/v1/ops/restart", {})
        self.assertEqual(status, 200)
        self.assertTrue(payload["data"]["accepted"])
        self.assertIn("dry", payload["data"]["note"])

    def test_graceful_restart_drains_active_request(self):
        # a real ThreadingHTTPServer + a sleep-stub route: the drain
        # must let the in-flight request finish and count it
        from http.server import ThreadingHTTPServer
        import server as app_server

        was_tracker = app_server.MyapiHandler.drain_tracker
        tracker = ops_service.DrainTracker()
        app_server.MyapiHandler.drain_tracker = tracker
        self.addCleanup(setattr, app_server.MyapiHandler,
                        "drain_tracker", was_tracker)

        class StallHandler(app_server.MyapiHandler):
            def _dispatch(self, request):
                time.sleep(1.0)
                return 200, {"ok": True, "data": {"stalled": True}}

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), StallHandler)
        port = httpd.server_address[1]
        serve_thread = threading.Thread(target=httpd.serve_forever,
                                        daemon=True)
        serve_thread.start()
        self.addCleanup(lambda: _safe_shutdown(httpd, serve_thread))
        self.addCleanup(httpd.server_close)

        result = {}

        def client():
            import urllib.request
            try:
                with urllib.request.urlopen(
                        "http://127.0.0.1:%d/health" % port,
                        timeout=10) as response:
                    result["body"] = json.loads(response.read())
            except Exception as exc:  # pragma: no cover - failure detail
                result["error"] = str(exc)

        thread = threading.Thread(target=client)
        thread.start()
        while tracker.active_count() < 1:  # request reached the handler
            time.sleep(0.02)
        outcome = ops_service.graceful_restart(httpd, tracker)
        thread.join(timeout=10)
        self.assertEqual(result.get("body", {}).get("data"),
                         {"stalled": True})
        self.assertEqual(outcome["drained"], 1)
        self.assertEqual(outcome["cut"], 0)
        # dry-run env: exec never happened (we are still here)
        self.assertFalse(outcome["exec"])

    def test_drain_cuts_past_deadline(self):
        tracker = ops_service.DrainTracker()

        class FakeSocket:
            def shutdown(self, _how):
                pass

            def close(self):
                pass

        class NeverThread:
            def __init__(self):
                self.daemon = False

            def is_alive(self):
                return True

            def join(self, timeout=None):
                pass

        sock = FakeSocket()
        tracker.register(sock)
        state = tracker._conns[id(sock)]
        state.thread = NeverThread()
        tracker.mark_active(sock)
        outcome = tracker.drain(timeout=0.2)
        self.assertEqual(outcome["drained"], 0)
        self.assertEqual(outcome["cut"], 1)

    def test_close_quietly_shuts_down_then_closes(self):
        calls = []

        class RecordingSocket:
            def shutdown(self, how):
                calls.append(("shutdown", how))

            def close(self):
                calls.append(("close",))

        ops_service.DrainTracker._close_quietly(RecordingSocket())
        self.assertEqual(calls, [("shutdown", 2), ("close",)])

    def test_close_quietly_swallows_shutdown_oserror_and_still_closes(self):
        calls = []

        class BrokenShutdown:
            def shutdown(self, how):
                calls.append(("shutdown", how))
                raise OSError("shutdown failed")

            def close(self):
                calls.append(("close",))

        ops_service.DrainTracker._close_quietly(BrokenShutdown())
        self.assertEqual(calls, [("shutdown", 2), ("close",)])

    def test_close_quietly_swallows_close_oserror(self):
        calls = []

        class BrokenClose:
            def shutdown(self, how):
                calls.append(("shutdown", how))

            def close(self):
                calls.append(("close",))
                raise OSError("close failed")

        ops_service.DrainTracker._close_quietly(BrokenClose())
        self.assertEqual(calls, [("shutdown", 2), ("close",)])


class HotReloadTest(OpsTestBase):
    ENV = ("# test env\n"
           "MYAPI_SESSION_SECRET=alpha\n"
           "MYAPI_PROVIDER__X_KEY=one\n"
           "MYAPI_PORT=8800\n")

    def _write_env(self, text):
        path = Path(self._tmp.name) / "myapi-test.env"
        path.write_text(text, encoding="utf-8")
        return path

    def setUp(self):
        super().setUp()
        for key in ("MYAPI_SESSION_SECRET", "MYAPI_PROVIDER__X_KEY"):
            self._env[key] = os.environ.pop(key, None)
        self.path = self._write_env(self.ENV)
        self.watcher = ops_service.EnvWatcher(self.path, interval=0.05)
        self.watcher.check_once()  # baseline snapshot

    def tearDown(self):
        # watcher threads are daemon; stopping is still polite
        self.watcher.stop()
        super().tearDown()

    def test_mtime_change_applies_hot_values(self):
        time.sleep(0.01)
        os.utime(self.path, (time.time() + 2, time.time() + 2))
        self._write_env(self.ENV.replace("alpha", "beta")
                        .replace("one", "two"))
        changes = self.watcher.check_once()
        self.assertTrue(changes.get("MYAPI_SESSION_SECRET"))
        self.assertTrue(changes.get("MYAPI_PROVIDER__X_KEY"))
        self.assertEqual(os.environ["MYAPI_SESSION_SECRET"], "beta")
        self.assertEqual(os.environ["MYAPI_PROVIDER__X_KEY"], "two")

    def test_unchanged_file_is_a_noop(self):
        self.assertEqual(self.watcher.check_once(), {})

    def test_boot_key_change_raises_restart_required(self):
        self._write_env(self.ENV.replace("MYAPI_PORT=8800",
                                         "MYAPI_PORT=9999"))
        self.watcher.check_once()
        self.assertTrue(self.watcher.restart_required_flag())

    def test_hot_reload_ignores_boot_keys(self):
        self._write_env(self.ENV.replace("MYAPI_PORT=8800",
                                         "MYAPI_PORT=9999"))
        changes = self.watcher.check_once()
        self.assertNotIn("MYAPI_PORT", changes)
        self.assertNotEqual(os.environ.get("MYAPI_PORT"), "9999")

    def test_session_secret_reload_reaches_context(self):
        self.context.session_secret = "old"
        os.environ["MYAPI_SESSION_SECRET"] = "fresh"
        changed = ops_service.reload_session_secret(self.context)
        self.assertTrue(changed)
        self.assertEqual(self.context.session_secret, "fresh")


def _safe_shutdown(httpd, serve_thread) -> None:
    """shutdown() only when serve_forever still runs (stdlib: calling
    it after the loop exited deadlocks on __is_shut_down)."""
    if serve_thread.is_alive():
        httpd.shutdown()
        serve_thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
