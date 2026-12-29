"""Portal usability surface — /portal/usage/export
(isolation, ceiling, CSV guard/BOM, no provider columns) and
/portal/playground (server-side key, no secret in the answer, rate
gate, frozen keys never picked, 404 without an allowed model)."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from api import router
from api.http import RawResponse, Request
from models import UsageFact
from storage import keys as keys_store
from storage import providers as providers_store
from storage import usage as usage_store
from storage import users as users_store

PASSWORD = "correct-horse-8"


class PortalBase(unittest.TestCase):
    """Router-level harness: two users, own facts, session cookies."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(conn.close)
        self.context = router.AppContext(
            db=conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False,
            session_secret="unit-test-session-secret")
        self.alice_id, self.alice_key = self._user_with_key(
            "alice", "a-key")
        self.bob_id, self.bob_key = self._user_with_key("bob", "b-key")

    # ── helpers ─────────────────────────────────────────────────────
    def call(self, method, path, body=None, headers=None, query=None):
        """Router call; RawResponse CSV answers come back through the
        dedicated _raw_export (json.loads would choke on the BOM)."""
        raw = json.dumps(body) if body is not None else ""
        request = Request(method=method, path=path, raw_body=raw,
                          query=query or {},
                          headers={k.lower(): v
                                   for k, v in (headers or {}).items()})
        status, payload = router.handle(request, self.context)
        if isinstance(payload, RawResponse):
            normalized = json.loads(payload.body)
            normalized["headers"] = payload.headers
            normalized["filename"] = payload.filename
            normalized["content_type"] = payload.content_type
            return status, normalized
        return status, payload
    def _user_with_key(self, username, label):
        status, payload = self.call("POST", "/v1/users", {
            "username": username, "password": PASSWORD})
        self.assertEqual(status, 201, payload)
        user_id = payload["data"]["id"]
        status, payload = self.call("POST", "/v1/keys", {
            "label": label, "user_id": user_id})
        self.assertEqual(status, 201, payload)
        return user_id, payload["data"]

    def _login(self, username):
        """Login via a raw router call: the cookie travels in the
        RawResponse headers (the normalized dict loses them)."""
        request = Request(method="POST", path="/portal/login",
                          raw_body=json.dumps(
                              {"username": username,
                               "password": PASSWORD}),
                          query={}, headers={})
        status, payload = router.handle(request, self.context)
        self.assertEqual(status, 200)
        self.assertIsInstance(payload, RawResponse)
        cookie = payload.headers["Set-Cookie"].split(";")[0]
        return {"cookie": cookie}

    @staticmethod
    def _session(cookie: str) -> dict:
        return {"cookie": cookie}

    def _fact(self, key_id, model, tin, tout, at):
        usage_store.record_fact(self.context.db, UsageFact(
            key_id=key_id, provider_id="p", model=model, tokens_in=tin,
            tokens_out=tout, created_at=at))


class PortalExportTest(PortalBase):
    """GET /portal/usage/export?format=csv|json."""

    def setUp(self):
        super().setUp()
        # alice: 2 facts (one with a formula-leading model for the
        # guard); bob: 1 fact that must NEVER appear for alice
        self._fact(self.alice_key["id"], "m1", 10, 5,
                   "2026-11-10T10:00:00Z")
        self._fact(self.alice_key["id"], "=cmd", 7, 3,
                   "2026-11-11T11:00:00Z")
        self._fact(self.bob_key["id"], "m2", 99, 99,
                   "2026-11-11T12:00:00Z")
        self.alice = self._login("alice")
        self.bob = self._login("bob")

    def test_requires_session(self):
        status, payload = self.call(
            "GET", "/portal/usage/export", query={"format": "csv"})
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"]["code"], "unauthorized")

    def test_bad_format_is_400(self):
        status, payload = self.call(
            "GET", "/portal/usage/export", headers=self.alice,
            query={"format": "xlsx"})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "validation_error")

    def test_csv_isolation_two_users(self):
        """The two-user isolation probe: alice's export
        carries ONLY alice's facts; bob's rows never appear.
        bob is now compared by his WHOLE csv row — the old
        substring probes ("99") matched random "99" pairs inside the
        hex key id of alice's own legal rows (~10% flake). Semantic
        checks stay: alice's line count and no "m2" in her rows."""
        status, raw = self._raw_export(self.alice, {"format": "csv"})
        self.assertEqual(status, 200)
        self.assertTrue(raw.filename.startswith("myapi-portal-usage-"))
        self.assertTrue(raw.body.startswith(b"\xef\xbb\xbf"))
        text = raw.body[3:].decode("utf-8").strip("\r\n").split("\r\n")
        self.assertEqual(len(text), 3)  # header + alice's 2 facts
        self.assertNotIn("m2", text[1] + text[2])  # bob's fact is out

        # bob sees only his single fact
        status3, raw_bob = self._raw_export(self.bob, {"format": "csv"})
        self.assertEqual(status3, 200)
        lines_bob = raw_bob.body[3:].decode("utf-8").strip(
            "\r\n").split("\r\n")
        self.assertEqual(len(lines_bob), 2)
        self.assertIn("m2", lines_bob[1])

        # bob's whole row must never leak into alice's export
        self.assertNotIn(lines_bob[1], "\r\n".join(text))

    def test_csv_foreign_key_id_filters_to_empty(self):
        status, raw = self._raw_export(self.alice, {
            "format": "csv", "key_id": self.bob_key["id"]})
        self.assertEqual(status, 200)
        lines = raw.body[3:].decode("utf-8").strip("\r\n").split("\r\n")
        self.assertEqual(len(lines), 1)  # header only
        self.assertIn("created_at", lines[0])

    def test_csv_guard_neutralizes_formula_cells(self):
        """Canon 015: a leading =,+,-,@ gains the apostrophe prefix."""
        status, raw = self._raw_export(self.alice, {"format": "csv"})
        self.assertEqual(status, 200)
        lines = raw.body[3:].decode("utf-8").strip("\r\n").split("\r\n")
        guarded = [line for line in lines if "'=cmd" in line]
        self.assertEqual(len(guarded), 1)
        self.assertNotIn(",=cmd", guarded[0].replace("'=cmd", ""))

    def test_csv_has_no_provider_columns(self):
        """Providers are hidden from portal users."""
        status, raw = self._raw_export(self.alice, {"format": "csv"})
        header = raw.body[3:].decode("utf-8").split("\r\n")[0]
        self.assertNotIn("provider", header)
        self.assertEqual(header, "created_at,key_id,key_label,model,"
                                 "tokens_in,tokens_out,cache_read")

    def test_json_envelope_own_totals_only(self):
        status, payload = self.call(
            "GET", "/portal/usage/export", headers=self.alice,
            query={"format": "json"})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        items = payload["data"]["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual(payload["data"]["totals"]["tokens_in"], 17)
        self.assertEqual(payload["data"]["totals"]["tokens_out"], 8)
        for item in items:
            self.assertNotIn("provider_id", item)
            self.assertNotIn("provider_name", item)

    def test_ceiling_10k_is_400_export_too_large(self):
        with self.context.db:
            self.context.db.executemany(
                "INSERT INTO usage_log (key_id, provider_id, model,"
                " tokens_in, tokens_out, cache_read, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(self.alice_key["id"], "p", "m1", 1, 1, 0,
                  "2026-10-%02dT00:00:00Z" % (i % 28 + 1))
                 for i in range(10_001)])
        status, payload = self.call(
            "GET", "/portal/usage/export", headers=self.alice,
            query={"format": "csv"})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "export_too_large")
        self.assertEqual(payload["error"]["details"]["max"], 10_000)

    def test_period_filter_narrows_export(self):
        status, payload = self.call(
            "GET", "/portal/usage/export", headers=self.alice,
            query={"format": "json", "from": "2026-11-11"})
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["data"]["items"]), 1)
        self.assertEqual(payload["data"]["items"][0]["model"], "=cmd")

    # ── raw helper (the CSV bytes path) ─────────────────────────────
    def _raw_export(self, headers, query):
        request = Request(method="GET", path="/portal/usage/export",
                          query=query,
                          headers={k.lower(): v
                                   for k, v in headers.items()})
        status, payload = router.handle(request, self.context)
        self.assertIsInstance(payload, RawResponse)
        return status, payload

class PortalPlaygroundTest(PortalBase):
    """POST /portal/playground — the server-side call."""

    MODEL = "qwen-tiny"

    def setUp(self):
        super().setUp()
        self.provider = providers_store.create_provider(
            self.context.db, "pg-provider", "http://127.0.0.1:9",
            models=[self.MODEL])
        # restrict the provider's allowed pool to the model
        with self.context.db:
            self.context.db.execute(
                "UPDATE providers SET allowed_models = ? WHERE id = ?",
                (json.dumps([self.MODEL]), self.provider.id))
        self.alice = self._login("alice")
        # the upstream call is stubbed at the router level below
        self._stub_upstream()

    def _stub_upstream(self):
        """Replace upstream.post_chat with a canned 200 answer that
        records the payload it was called with (secret never travels
        to the browser — asserted by absence)."""
        import api.handlers.portal as portal_handler
        from services import upstream

        calls = []

        def fake_post_chat(base_url, payload, stream=False,
                           connect_timeout=None, read_timeout=None,
                           secret_env="", secret_value=None):
            calls.append({"base_url": base_url, "payload": payload,
                          "read_timeout": read_timeout,
                          "secret_env": secret_env})
            answer = {
                "choices": [{"message": {
                    "role": "assistant",
                    "content": "stub-answer"}}],
                "usage": {"prompt_tokens": 12,
                          "completion_tokens": 7},
            }
            return 200, {"content-type": "application/json"}, \
                json.dumps(answer).encode("utf-8")

        portal_handler_upstream = portal_handler  # noqa: F841
        self._original = upstream.post_chat
        upstream.post_chat = fake_post_chat
        self.addCleanup(lambda: setattr(upstream, "post_chat",
                                        self._original))
        self.calls = calls

    def _send(self, body, headers="default"):
        if headers == "default":
            headers = self.alice
        elif headers is None:
            headers = {}
        return self.call("POST", "/portal/playground", body,
                         headers=headers)

    def test_requires_session(self):
        status, payload = self._send(
            {"model": self.MODEL, "prompt": "hi"}, headers=None)
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"]["code"], "unauthorized")

    def test_answer_shape_and_no_secret_grep(self):
        status, payload = self._send(
            {"model": self.MODEL, "prompt": "hello"})
        self.assertEqual(status, 200, payload)
        data = payload["data"]
        self.assertEqual(data["text"], "stub-answer")
        self.assertEqual(data["tokens"], {"in": 12, "out": 7})
        self.assertEqual(data["max_tokens"], 64)
        # the grep probe: the serialized answer carries NO
        # trace of the plaintext secret — only the DISPLAY MASK
        # (prefix + … + tail, canon of keys.py mask_secret). A real
        # secret is "myapi-" + 32 hex chars: the mask never has one.
        blob = json.dumps(payload)
        self.assertNotIn("secret_hash", blob)
        self.assertNotIn("Bearer ", blob)
        self.assertNotIn("password", blob)
        mask = data["key_mask"]
        self.assertTrue(mask.startswith("myapi-"))
        self.assertIn("…", mask)  # the ellipsis of the mask form
        self.assertLess(len(mask), 20)  # a real secret is 39 chars
        stored = keys_store.get_key(self.context.db,
                                    self.alice_key["id"])
        self.assertEqual(mask, stored.secret_mask)
        # the upstream payload was capped and non-streaming
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["payload"]["max_tokens"], 64)
        self.assertFalse(self.calls[0]["payload"]["stream"])
        self.assertEqual(self.calls[0]["read_timeout"], 30)

    def test_usage_fact_and_spend_recorded(self):
        status, _ = self._send({"model": self.MODEL, "prompt": "again"})
        self.assertEqual(status, 200)
        with self.context.db:
            fact = self.context.db.execute(
                "SELECT model, tokens_in, tokens_out, key_id"
                " FROM usage_log ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(fact["model"], self.MODEL)
        self.assertEqual(fact["tokens_in"], 12)
        self.assertEqual(fact["tokens_out"], 7)
        self.assertEqual(fact["key_id"], self.alice_key["id"])
        key = keys_store.get_key(self.context.db, self.alice_key["id"])
        self.assertEqual(key.spent_in, 12)
        self.assertEqual(key.spent_out, 7)

    def test_rate_gate_1_per_5s(self):
        status, _ = self._send({"model": self.MODEL, "prompt": "one"})
        self.assertEqual(status, 200)
        status, payload = self._send(
            {"model": self.MODEL, "prompt": "two"})
        self.assertEqual(status, 429)
        self.assertEqual(payload["error"]["code"],
                         "playground_rate_limited")
        # the second call never reached the provider
        self.assertEqual(len(self.calls), 1)

    def test_frozen_key_is_never_picked(self):
        keys_store.set_status(self.context.db, self.alice_key["id"],
                              "frozen")
        status, payload = self._send(
            {"model": self.MODEL, "prompt": "hi"})
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["code"], "not_found")
        self.assertEqual(self.calls, [])  # no upstream attempt

    def test_model_not_in_key_allowed_is_403(self):
        # restrict alice's key to another model — the playground
        # reports the honest model_not_allowed
        with self.context.db:
            self.context.db.execute(
                "UPDATE api_keys SET allowed_models = ? WHERE id = ?",
                (json.dumps(["other-model"]), self.alice_key["id"]))
        status, payload = self._send(
            {"model": self.MODEL, "prompt": "hi"})
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "model_not_allowed")

    def test_unknown_model_and_no_keys_404(self):
        status, payload = self._send({"model": "ghost", "prompt": "hi"})
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["code"], "not_found")
        # bob has a key (allowed_models NULL = every allowed model)
        # but "ghost" is unknown to every enabled provider — 404 too
        status, payload = self.call(
            "POST", "/portal/playground",
            {"model": "ghost", "prompt": "hi"}, headers=self._login("bob"))
        self.assertEqual(status, 404)
        self.assertEqual(len(self.calls), 0)  # no upstream attempt

    def test_validation_400(self):
        status, payload = self._send({"model": " ", "prompt": "x"})
        self.assertEqual(status, 400)
        status, payload = self._send({"model": self.MODEL})
        self.assertEqual(status, 400)
        status, payload = self._send(
            {"model": self.MODEL, "prompt": "x" * 2001})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "validation_error")

    def test_upstream_failure_is_502(self):
        from services import upstream
        def failing(base_url, payload, **kwargs):
            raise upstream.UpstreamError("boom")
        upstream.post_chat = failing
        status, payload = self._send(
            {"model": self.MODEL, "prompt": "hi"})
        self.assertEqual(status, 502)
        self.assertEqual(payload["error"]["code"], "upstream_error")


class PortalSummaryTest(PortalBase):
    """GET /portal/summary — own month totals + frozen."""

    def test_summary_own_data_only(self):
        import api.handlers.portal as ph
        self._fact(self.alice_key["id"], "m1", 30, 20,
                   ph.users_store.now_utc())
        self._fact(self.bob_key["id"], "m2", 999, 999,
                   ph.users_store.now_utc())
        keys_store.set_status(self.context.db, self.alice_key["id"],
                              "frozen")
        alice = self._login("alice")
        status, payload = self.call("GET", "/portal/summary",
                                    headers=alice)
        self.assertEqual(status, 200, payload)
        data = payload["data"]
        self.assertEqual(data["month"]["tokens_in"], 30)  # bob is out
        self.assertEqual(data["month"]["tokens_out"], 20)
        self.assertEqual(data["frozen_keys"], [self.alice_key["id"]])
        self.assertEqual(data["keys_total"], 1)
        labels = {(l["key_id"], l["side"]) for l in data["limits"]}
        self.assertEqual(labels, set())  # no limits set -> no rows

    def test_summary_requires_session(self):
        status, payload = self.call("GET", "/portal/summary")
        self.assertEqual(status, 401)


if __name__ == "__main__":
    unittest.main()
