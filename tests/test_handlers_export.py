"""GET /v1/usage/export — CSV (BOM, RFC 4180 escaping,
header-only on empty set, 10k ceiling), JSON envelope with totals
equal to /v1/usage, filters narrow the export exactly like the table,
Content-Disposition + X-Export-Rows pinned at the HTTP level."""

import csv
import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request as UrlRequest
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
import server as app_server
from api import router
from api.http import Request
from models import UsageFact
from storage import keys as keys_store
from storage import providers as providers_store
from storage.usage import record_fact


def seed(conn):
    key_a, _ = keys_store.create_key(conn, label="alpha, main")
    key_b, _ = keys_store.create_key(conn, label="beta")
    provider = providers_store.create_provider(
        conn, "ollama-home", "http://127.0.0.1:11434", models=["m1"])
    provider_b = providers_store.create_provider(
        conn, "remote", "https://api.example.com/v1", models=["m2"])

    def fact(key, prov, model, tin, tout, cache, at):
        record_fact(conn, UsageFact(
            key_id=key.id, provider_id=prov.id, model=model, tokens_in=tin,
            tokens_out=tout, cache_read=cache, created_at=at))

    fact(key_a, provider, "m1", 100, 40, 10, "2026-11-10T10:00:00Z")
    fact(key_a, provider, "m1", 50, 20, 5, "2026-11-11T11:00:00Z")
    fact(key_b, provider_b, "m2", 200, 80, 0, "2026-11-11T12:00:00Z")
    fact(key_b, provider, "m1", 10, 5, 0, "2026-11-12T09:30:00Z")
    return key_a, key_b, provider, provider_b


class ExportRouterTest(unittest.TestCase):
    """Handler-level tests through router.handle (in-process)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.context = router.AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=0, env_name="test", debug=False)
        self.key_a, self.key_b, self.provider, self.provider_b = \
            seed(self.conn)

    def call(self, query=None):
        request = Request(method="GET", path="/v1/usage/export",
                          query=query or {})
        return router.handle(request, self.context)

    def usage(self, query=None):
        request = Request(method="GET", path="/v1/usage", query=query or {})
        return router.handle(request, self.context)

    # ── CSV ───────────────────────────────────────────────────────────

    def test_csv_zero_rows_is_header_only_with_bom(self):
        status, payload = self.call(
            {"format": "csv", "model": "never-used"})
        self.assertEqual(status, 200)
        self.assertTrue(payload.body.startswith(b"\xef\xbb\xbf"))
        lines = payload.body[3:].decode("utf-8").split("\r\n")
        self.assertEqual(
            lines[0],
            "created_at,key_id,key_label,provider_id,provider_name,"
            "model,tokens_in,tokens_out,cache_read")
        self.assertEqual(lines[1], "")  # no data rows, just the line end

    def test_csv_rows_and_columns(self):
        status, payload = self.call({"format": "csv"})
        self.assertEqual(status, 200)
        lines = payload.body[3:].decode("utf-8").strip("\r\n").split("\r\n")
        self.assertEqual(len(lines), 5)  # header + 4 facts (newest first)
        self.assertEqual(payload.headers["X-Export-Rows"], "4")
        first = lines[1].split(",")
        self.assertEqual(first[0], "2026-11-12T09:30:00Z")
        self.assertEqual(first[5], "m1")
        self.assertEqual([first[6], first[7], first[8]], ["10", "5", "0"])

    def test_csv_escapes_comma_in_key_label(self):
        status, payload = self.call(
            {"format": "csv", "key_id": self.key_a.id})
        self.assertEqual(status, 200)
        lines = payload.body[3:].decode("utf-8").strip("\r\n").split("\r\n")
        self.assertEqual(len(lines), 3)  # header + 2 alpha facts
        for line in lines[1:]:
            cells = next(csv.reader([line]))
            self.assertEqual(cells[2], "alpha, main")
            self.assertIn('"alpha, main"', line)  # the raw RFC 4180 quote

    def test_csv_bom_pinned(self):
        _status, payload = self.call({"format": "csv"})
        self.assertTrue(payload.body.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(payload.content_type, "text/csv; charset=utf-8")
        self.assertTrue(payload.filename.startswith("myapi-usage-"))
        self.assertTrue(payload.filename.endswith(".csv"))

    def test_ceiling_over_10k_rows_is_400_export_too_large(self):
        rows = [("k%d" % i, self.provider.id, "m1", 1, 1, 0,
                 "2026-11-01T00:00:00Z") for i in range(10_001)]
        with self.conn:
            self.conn.executemany(
                "INSERT INTO usage_log (key_id, provider_id, model,"
                " tokens_in, tokens_out, cache_read, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        status, payload = self.call({"format": "csv"})
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "export_too_large")
        self.assertEqual(payload["error"]["details"]["rows"], 10_005)

    def test_ceiling_boundary_10k_exactly_exports(self):
        rows = [("k%d" % i, self.provider.id, "m1", 1, 1, 0,
                 "2026-11-01T00:00:00Z") for i in range(10_000 - 4)]
        with self.conn:
            self.conn.executemany(
                "INSERT INTO usage_log (key_id, provider_id, model,"
                " tokens_in, tokens_out, cache_read, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        status, payload = self.call({"format": "csv"})
        self.assertEqual(status, 200)
        self.assertEqual(payload.headers["X-Export-Rows"], "10000")

    def test_bad_format_is_400(self):
        for fmt in ("xml", ""):
            with self.subTest(fmt=fmt):
                status, payload = self.call({"format": fmt})
                self.assertEqual(status, 400)
                self.assertEqual(payload["error"]["code"],
                                 "validation_error")
        # format missing entirely
        status, payload = self.call({})
        self.assertEqual(status, 400)
        # case-insensitive normalization, the group_by canon
        status, payload = self.call({"format": "CSV"})
        self.assertEqual(status, 200)
        self.assertTrue(payload.filename.endswith(".csv"))

    def test_duplicate_query_param_rejected(self):
        status, payload = self.call({"format": ["csv", "json"]})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["message"],
                         "duplicate query parameter")

    # ── JSON ──────────────────────────────────────────────────────────

    def test_json_envelope_shape(self):
        status, payload = self.call({"format": "json"})
        self.assertEqual(status, 200)
        self.assertEqual(
            payload.content_type, "application/json; charset=utf-8")
        self.assertTrue(payload.filename.endswith(".json"))
        body = json.loads(payload.body.decode("utf-8"))
        self.assertTrue(body["ok"])
        data = body["data"]
        self.assertEqual(len(data["items"]), 4)
        self.assertEqual(data["totals"]["tokens_in"], 360)
        self.assertEqual(data["totals"]["tokens_out"], 145)
        self.assertEqual(data["totals"]["cache_read"], 15)
        self.assertEqual(data["totals"]["requests"], 4)
        self.assertIn("generated_at", data)
        self.assertEqual(data["filters"], {})  # nothing was filtered

    def test_json_totals_equal_usage_totals(self):
        for query in ({"key_id": self.key_a.id},
                      {"provider_id": self.provider_b.id},
                      {"from": "2026-11-11", "to": "2026-11-11"},
                      {"model": "m1"}):
            with self.subTest(query=query):
                _st, export_payload = self.call(
                    dict(query, format="json"))
                export = json.loads(
                    export_payload.body.decode("utf-8"))["data"]
                _st2, usage_payload = self.usage(query)
                self.assertEqual(usage_payload["data"]["total"],
                                 len(export["items"]))
                self.assertEqual(export["totals"],
                                 usage_payload["data"]["totals"])

    # ── filters narrow the export exactly like the table ─────────────

    def test_filters_narrow_export_like_table(self):
        _st, narrowed = self.call(
            {"format": "json", "key_id": self.key_a.id})
        data = json.loads(narrowed.body.decode("utf-8"))["data"]
        self.assertEqual(len(data["items"]), 2)
        self.assertEqual(data["filters"], {"key_id": self.key_a.id})
        _st2, usage_payload = self.usage({"key_id": self.key_a.id})
        self.assertEqual(usage_payload["data"]["total"], 2)

        _st, by_date = self.call(
            {"format": "json", "from": "2026-11-11", "to": "2026-11-11"})
        data = json.loads(by_date.body.decode("utf-8"))["data"]
        self.assertEqual(len(data["items"]), 2)
        self.assertEqual(data["filters"],
                         {"from": "2026-11-11", "to": "2026-11-11"})


class ExportHttpTest(unittest.TestCase):
    """HTTP-level pins: Content-Disposition attachment + X-Export-Rows
    survive the real response writer (RawResponse path of server.py)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.previous_context = app_server.MyapiHandler.context
        app_server.MyapiHandler.context = router.AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=0, env_name="test", debug=False)
        seed(self.conn)
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), app_server.MyapiHandler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        app_server.MyapiHandler.context = self.previous_context

    def _get(self, path):
        url = "http://127.0.0.1:%d%s" % (self.server.server_address[1],
                                         path)
        with urlopen(UrlRequest(url), timeout=3) as response:
            return response.headers, response.read()

    def test_csv_headers_content_disposition_and_rows(self):
        headers, body = self._get("/v1/usage/export?format=csv")
        disposition = headers.get("Content-Disposition")
        self.assertTrue(disposition.startswith(
            'attachment; filename="myapi-usage-'), disposition)
        self.assertTrue(disposition.endswith('.csv"'))
        self.assertEqual(headers.get("X-Export-Rows"), "4")
        self.assertEqual(headers.get("Content-Type"),
                         "text/csv; charset=utf-8")
        self.assertTrue(body.startswith(b"\xef\xbb\xbf"))

    def test_json_headers_content_disposition(self):
        headers, body = self._get("/v1/usage/export?format=json")
        disposition = headers.get("Content-Disposition")
        self.assertTrue(disposition.startswith(
            'attachment; filename="myapi-usage-'), disposition)
        self.assertTrue(disposition.endswith('.json"'))
        self.assertEqual(headers.get("X-Export-Rows"), "4")
        payload = json.loads(body.decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["totals"]["requests"], 4)


if __name__ == "__main__":
    unittest.main()
