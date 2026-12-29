"""Resilience tails — the model-picker preview cap (1000 with
total/truncated meta, sync keeps the 256 anti-bloat canon) and the
free-sync backoff (interval x2 after 3 consecutive failed cycles,
capped at 24h, success restores the base, one INFO per change).

The session-flake fix lives where the root was:
tests/test_users_portal_api.py (deterministic tamper suffix); the root
cause was proven by a one-off repro script.
"""

import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from api import router
from api.http import Request
from services import free_sync as free_sync_service
from services import upstream
from storage import providers as providers_store


# ── stub: a catalog of exactly `count` models ────────────────────────
def make_models_stub(count: int):
    class CountingModelsStub(BaseHTTPRequestHandler):
        def do_GET(self):
            if not self.path.endswith("/models"):
                self.send_error(404)
                return
            out = json.dumps({"data": [
                {"id": "vendor/model-%04d" % i} for i in range(count)
            ]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *args):
            pass
    return CountingModelsStub


class StubCatalogBase(unittest.TestCase):
    """A live stub catalog of `count` models + a fresh db/context."""

    COUNT = 1200  # bigger than the picker cap, smaller than 2x it

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.context = router.AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False)
        server = ThreadingHTTPServer(("127.0.0.1", 0),
                                     make_models_stub(self.COUNT))
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        self.base = "http://127.0.0.1:%d" % server.server_address[1]

    def call(self, method, path, body=None):
        return router.handle(
            Request(method=method, path=path,
                    raw_body=json.dumps(body) if body is not None
                    else ""),
            self.context)


class PreviewCapTest(StubCatalogBase):
    """The picker cap is 1000 with meta; the sync cap
    stays 256 (canon 014)."""

    def test_get_models_preview_returns_cap_and_uncapped_total(self):
        models, catalog_total = upstream.get_models_preview(self.base)
        self.assertEqual(len(models), upstream.PREVIEW_PAGE_MAX)
        self.assertEqual(upstream.PREVIEW_PAGE_MAX, 1000)
        self.assertEqual(catalog_total, self.COUNT)
        self.assertEqual(models[0], "vendor/model-0000")
        self.assertEqual(models[-1], "vendor/model-0999")

    def test_get_models_sync_keeps_256_cap(self):
        models = upstream.get_models(self.base)
        self.assertEqual(len(models), upstream.MODELS_PAGE_MAX)
        self.assertEqual(upstream.MODELS_PAGE_MAX, 256)

    def test_preview_answer_carries_truncated_meta(self):
        status, payload = self.call("POST",
                                    "/v1/providers/models-preview",
                                    {"base_url": self.base})
        self.assertEqual(status, 200)
        data = payload["data"]
        self.assertEqual(len(data["models"]),
                         upstream.PREVIEW_PAGE_MAX)
        self.assertEqual(data["total"], self.COUNT)
        self.assertTrue(data["truncated"])

    def test_preview_small_catalog_not_truncated(self):
        # the old total semantics survive for catalogs under the cap:
        # total == len(models), truncated stays false
        server = ThreadingHTTPServer(("127.0.0.1", 0),
                                     make_models_stub(3))
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        small = "http://127.0.0.1:%d" % server.server_address[1]
        status, payload = self.call("POST",
                                    "/v1/providers/models-preview",
                                    {"base_url": small})
        self.assertEqual(status, 200)
        data = payload["data"]
        self.assertEqual(data["models"],
                         ["vendor/model-0000", "vendor/model-0001",
                          "vendor/model-0002"])
        self.assertEqual(data["total"], 3)
        self.assertFalse(data["truncated"])


class BackoffBookkeepingTest(unittest.TestCase):
    """Note_cycle math — doubling at each 3rd consecutive
    failure, cap, reset on success, silence when nothing changes."""

    def setUp(self):
        self.watcher = free_sync_service.FreeSyncWatcher(
            context=None, interval=2.0)

    def test_three_failures_double_the_interval_once(self):
        with mock.patch.object(free_sync_service, "log_event") as log:
            for _ in range(3):
                self.watcher.note_cycle(False)
            self.assertEqual(self.watcher.consecutive_failures, 3)
            self.assertEqual(self.watcher.interval, 4.0)
            # exactly ONE INFO at the transition
            self.assertEqual(log.call_count, 1)
            action = log.call_args[0][0]
            self.assertEqual(action, "provider.free_sync_backoff")
            self.assertEqual(log.call_args[0][3]["interval_s"], 4.0)

    def test_six_failures_double_again_nine_hit_24h_cap(self):
        watcher = free_sync_service.FreeSyncWatcher(
            context=None, interval=6 * 3600.0)
        with mock.patch.object(free_sync_service, "log_event") as log:
            for _ in range(6):
                watcher.note_cycle(False)
            self.assertEqual(watcher.interval, 24 * 3600.0)
            self.assertEqual(log.call_count, 2)  # 12h, then 24h
            for _ in range(3):
                watcher.note_cycle(False)  # past the cap: silence
            self.assertEqual(watcher.interval, 24 * 3600.0)
            self.assertEqual(log.call_count, 2)

    def test_success_restores_base_interval(self):
        with mock.patch.object(free_sync_service, "log_event"):
            for _ in range(3):
                self.watcher.note_cycle(False)
        with mock.patch.object(free_sync_service, "log_event") as log:
            self.watcher.note_cycle(True)
            self.assertEqual(self.watcher.consecutive_failures, 0)
            self.assertEqual(self.watcher.interval, self.watcher.base_interval)
            self.assertEqual(self.watcher.interval, 2.0)
            self.assertEqual(log.call_count, 1)
            self.assertEqual(log.call_args[0][0],
                             "provider.free_sync_backoff_reset")

    def test_success_without_failures_is_silent_noop(self):
        with mock.patch.object(free_sync_service, "log_event") as log:
            self.watcher.note_cycle(True)
            self.assertEqual(self.watcher.interval, 2.0)
            self.assertEqual(self.watcher.consecutive_failures, 0)
            self.assertEqual(log.call_count, 0)

    def test_short_failure_streak_resets_silently(self):
        # 2 failures (< threshold) then success: the interval never
        # moved, so no log — noise only marks real transitions
        with mock.patch.object(free_sync_service, "log_event"):
            self.watcher.note_cycle(False)
            self.watcher.note_cycle(False)
        with mock.patch.object(free_sync_service, "log_event") as log:
            self.watcher.note_cycle(True)
            self.assertEqual(self.watcher.interval, 2.0)
            self.assertEqual(self.watcher.consecutive_failures, 0)
            self.assertEqual(log.call_count, 0)

    def test_base_interval_above_cap_never_shrinks(self):
        # a custom interval above 24h stays put (the cap must
        # not LOWER an explicitly configured interval)
        watcher = free_sync_service.FreeSyncWatcher(
            context=None, interval=48 * 3600.0)
        with mock.patch.object(free_sync_service, "log_event"):
            watcher.note_cycle(False)
            watcher.note_cycle(False)
            watcher.note_cycle(False)
            self.assertEqual(watcher.interval, 48 * 3600.0)


class FreeSyncCycleQuietTest(unittest.TestCase):
    """Log_failures=False silences the per-provider
    WARNING while the error report still flows (fail-open kept)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.context = router.AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False)
        providers_store.create_provider(
            self.conn, "dead-free", "http://127.0.0.1:9", models=[],
            free_filter=True)

    def test_failure_logged_by_default(self):
        with mock.patch.object(free_sync_service, "log_warning") as warn:
            reports = free_sync_service.run_free_sync_cycle(self.context)
            self.assertEqual(len(reports), 1)
            self.assertIn("error", reports[0])
            self.assertEqual(warn.call_count, 1)

    def test_quiet_cycle_still_reports_without_warning(self):
        with mock.patch.object(free_sync_service, "log_warning") as warn:
            reports = free_sync_service.run_free_sync_cycle(
                self.context, log_failures=False)
            self.assertEqual(len(reports), 1)
            self.assertIn("error", reports[0])
            self.assertEqual(warn.call_count, 0)


class WatcherLoopBackoffTest(unittest.TestCase):
    """ end-to-end over the real thread: an injected failing
    sync drives the interval up, the injected success brings it back;
    past the threshold the cycle runs quiet."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.context = router.AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False)

    def _run(self, cycle_stub):
        watcher = free_sync_service.FreeSyncWatcher(self.context,
                                                    interval=0.05)
        watcher.start()
        self.addCleanup(watcher.stop)
        return watcher

    def test_loop_backoff_then_reset(self):
        calls = []

        def failing_cycle(context, log_failures=True):
            calls.append(log_failures)
            return [{"provider_id": "x", "error": "boom"}]

        def healthy_cycle(context, log_failures=True):
            calls.append(log_failures)
            return []

        with mock.patch.object(free_sync_service, "log_event"):
            watcher = self._run(None)
            with mock.patch.object(free_sync_service,
                                   "run_free_sync_cycle",
                                   side_effect=failing_cycle):
                deadline = time.monotonic() + 5.0
                while watcher.interval <= watcher.base_interval and \
                        time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(watcher.interval,
                                 watcher.base_interval * 2)
                self.assertGreaterEqual(watcher.consecutive_failures, 3)
                # let the loop cross the threshold: the NEXT failures
                # must run quiet (the first 3 keep their warnings)
                deadline = time.monotonic() + 5.0
                while len(calls) < 5 and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertGreaterEqual(len(calls), 5)
            self.assertTrue(calls[0] and calls[1] and calls[2])
            self.assertFalse(calls[3] and calls[4])
            with mock.patch.object(free_sync_service,
                                   "run_free_sync_cycle",
                                   side_effect=healthy_cycle):
                deadline = time.monotonic() + 5.0
                while watcher.consecutive_failures and \
                        time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(watcher.interval, watcher.base_interval)
            self.assertEqual(watcher.interval, 0.05)

    def test_loop_success_keeps_base_interval(self):
        def healthy_cycle(context, log_failures=True):
            return []

        with mock.patch.object(free_sync_service, "log_event"):
            watcher = self._run(None)
            with mock.patch.object(free_sync_service,
                                   "run_free_sync_cycle",
                                   side_effect=healthy_cycle):
                deadline = time.monotonic() + 2.0
                while watcher.cycles < 2 and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertGreaterEqual(watcher.cycles, 2)
                self.assertEqual(watcher.interval, 0.05)
                self.assertEqual(watcher.consecutive_failures, 0)


if __name__ == "__main__":
    unittest.main()
