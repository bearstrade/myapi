"""Users contour API + portal contour API — validation,
duplicates, password change, delete gates, session login/logout, and
SERVER-SIDE data isolation between portal users."""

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
from storage import usage as usage_store

PASSWORD = "correct-horse-8"


class _Payload(dict):
    """Envelope dict that also carries RawResponse headers (Set-Cookie)."""


class ContourTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(conn.close)
        self.context = router.AppContext(
            db=conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False,
            session_secret="unit-test-session-secret")

    def call(self, method, path, body=None, headers=None, query=None):
        raw = json.dumps(body) if body is not None else ""
        request = Request(method=method, path=path, raw_body=raw,
                          query=query or {},
                          headers={k.lower(): v
                                   for k, v in (headers or {}).items()})
        status, payload = router.handle(request, self.context)
        if isinstance(payload, RawResponse):
            # cookie answers arrive as RawResponse (envelope + headers)
            normalized = _Payload(json.loads(payload.body))
            normalized.headers = payload.headers
            return status, normalized
        return status, payload


class UsersApiTest(ContourTestBase):
    def test_create_user_201_shape_without_secrets(self):
        status, payload = self.call("POST", "/v1/users", {
            "username": "alice", "display_name": "Alice",
            "password": PASSWORD})
        self.assertEqual(status, 201, payload)
        data = payload["data"]
        self.assertEqual(data["username"], "alice")
        self.assertEqual(data["display_name"], "Alice")
        self.assertEqual(data["status"], "active")
        self.assertNotIn("password", data)
        self.assertNotIn("password_hash", data)

    def test_duplicate_username_409(self):
        body = {"username": "alice", "password": PASSWORD}
        self.call("POST", "/v1/users", body)
        status, payload = self.call("POST", "/v1/users", body)
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "username_taken")
        # the 409 message names the username, never the password
        self.assertNotIn(PASSWORD, payload["error"]["message"])

    def test_create_validation_lists_fields(self):
        cases = [
            {"username": "ab", "password": PASSWORD},            # short
            {"username": "bad name", "password": PASSWORD},      # charset
            {"username": "a" * 33, "password": PASSWORD},        # long
            {"username": "ok-name", "password": "short"},        # password <8
            {"username": "ok-name"},                             # no password
            {"username": "ok-name", "password": 12345678},       # non-string
            {"username": "ok-name", "password": PASSWORD,
             "display_name": "x" * 65},                          # too long
        ]
        for body in cases:
            with self.subTest(body=body):
                status, payload = self.call("POST", "/v1/users", body)
                self.assertEqual(status, 400)
                self.assertEqual(payload["error"]["code"], "validation_error")
                self.assertTrue(payload["error"]["details"]["fields"])

    def test_list_users_with_key_aggregates(self):
        _, alice = self._make_user_with_key("alice")
        status, payload = self.call("GET", "/v1/users")
        items = {item["username"]: item
                 for item in payload["data"]["items"]}
        self.assertEqual(items["alice"]["keys_count"], 1)
        self.assertNotIn("password_hash", items["alice"])

    def test_password_change_hashes_differ_and_old_fails(self):
        user_id, _ = self._make_user_with_key("bob")
        stored_before = self._stored_hash(user_id)
        status, payload = self.call("POST", "/v1/users/%s/password" % user_id,
                                    {"new_password": "fresh-pass-99"})
        self.assertEqual(status, 200)
        self.assertNotIn("password_hash", payload["data"])
        stored_after = self._stored_hash(user_id)
        self.assertNotEqual(stored_before, stored_after)
        from storage import users as users_store
        self.assertFalse(users_store.verify_password(stored_after, PASSWORD))
        self.assertTrue(users_store.verify_password(stored_after,
                                                    "fresh-pass-99"))

    def test_password_change_validation_and_404(self):
        user_id, _ = self._make_user_with_key("cara")
        status, payload = self.call("POST", "/v1/users/%s/password" % user_id,
                                    {"new_password": "short"})
        self.assertEqual(status, 400)
        status, payload = self.call("POST", "/v1/users/zzz/password",
                                    {"new_password": "fresh-pass-99"})
        self.assertEqual(status, 404)

    def test_disable_enable_portal_gate_keys_untouched(self):
        user_id, key_data = self._make_user_with_key("dana")
        status, payload = self.call("POST", "/v1/users/%s/disable" % user_id)
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["status"], "disabled")
        self.assertTrue(payload["data"]["disabled_at"])
        # the KEY status is independent of the user status
        status, payload = self.call("GET", "/v1/keys/%s" % key_data["id"])
        self.assertEqual(payload["data"]["status"], "active")
        status, payload = self.call("POST", "/v1/users/%s/enable" % user_id)
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["status"], "active")
        self.assertIsNone(payload["data"]["disabled_at"])

    def test_delete_active_user_refuses_then_archives(self):
        user_id, key_data = self._make_user_with_key("evan")
        status, payload = self.call("POST", "/v1/users/%s/delete" % user_id)
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "user_has_live_keys")
        status, payload = self.call("POST", "/v1/users/%s/delete" % user_id,
                                    {"archive_keys": True})
        self.assertEqual(status, 200)
        self.assertTrue(payload["data"]["deleted"])
        self.assertEqual(payload["data"]["keys_archived"], 1)
        # the key row SURVIVES: archived, owner link released (FK SET NULL)
        status, payload = self.call("GET", "/v1/keys/%s" % key_data["id"])
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["status"], "archived")
        self.assertIsNone(payload["data"]["user_id"])
        status, payload = self.call("GET", "/v1/users")
        self.assertEqual(payload["data"]["items"], [])  # user is gone

    def test_delete_disabled_user_ok_and_unknown_404(self):
        user_id, key_data = self._make_user_with_key("fay")
        self.call("POST", "/v1/users/%s/disable" % user_id)
        # a disabled user is deletable as is: live keys survive
        # released (user_id NULL), keeping their lifecycle status
        status, payload = self.call("POST", "/v1/users/%s/delete" % user_id)
        self.assertEqual(status, 200)
        self.assertTrue(payload["data"]["deleted"])
        self.assertEqual(payload["data"]["keys_archived"], 0)
        self.assertEqual(payload["data"]["keys_released"], 1)
        status, payload = self.call("GET", "/v1/keys/%s" % key_data["id"])
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["status"], "active")
        self.assertIsNone(payload["data"]["user_id"])
        status, payload = self.call("POST", "/v1/users/zzz/delete")
        self.assertEqual(status, 404)

    def test_issue_key_with_user_id(self):
        user_id, _ = self._make_user_with_key("gail")
        status, payload = self.call(
            "POST", "/v1/keys", {"label": "hers", "user_id": user_id})
        self.assertEqual(status, 201, payload)
        self.assertEqual(payload["data"]["user_id"], user_id)
        status, payload = self.call("GET", "/v1/keys")
        self.assertEqual(payload["data"]["items"][0]["user_id"], user_id)

    def test_issue_key_with_unknown_user_is_400(self):
        status, payload = self.call(
            "POST", "/v1/keys", {"label": "ghost", "user_id": "zzz"})
        self.assertEqual(status, 400)
        fields = payload["error"]["details"]["fields"]
        self.assertEqual(fields, {"user_id": "unknown user"})

    # ── helpers ───────────────────────────────────────────────────────
    def _make_user_with_key(self, username):
        status, payload = self.call("POST", "/v1/users", {
            "username": username, "password": PASSWORD})
        self.assertEqual(status, 201, payload)
        user_id = payload["data"]["id"]
        status, payload = self.call("POST", "/v1/keys", {
            "label": "%s-key" % username, "user_id": user_id})
        self.assertEqual(status, 201, payload)
        return user_id, payload["data"]

    def _stored_hash(self, user_id):
        return self.context.db.execute(
            "SELECT password_hash FROM users WHERE id = ?",
            (user_id,)).fetchone()[0]


class PortalApiTest(ContourTestBase):
    def setUp(self):
        super().setUp()
        self.alice_id, self.alice_key = self._user_with_key("alice", "a-key")
        self.bob_id, self.bob_key = self._user_with_key("bob", "b-key")
        # facts: two for alice's key, one for bob's
        usage_store.record_fact(self.context.db, UsageFact(
            key_id=self.alice_key["id"], provider_id="p", model="m1",
            tokens_in=10, tokens_out=5))
        usage_store.record_fact(self.context.db, UsageFact(
            key_id=self.alice_key["id"], provider_id="p", model="m1",
            tokens_in=7, tokens_out=3))
        usage_store.record_fact(self.context.db, UsageFact(
            key_id=self.bob_key["id"], provider_id="p", model="m2",
            tokens_in=99, tokens_out=99))

    def test_login_sets_hmac_cookie(self):
        status, payload = self._login("alice", PASSWORD)
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["username"], "alice")
        cookie = payload.headers["Set-Cookie"]
        self.assertIn("myapi_session=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)

    def test_login_bad_credentials_uniform_401(self):
        for username, password in (("alice", "wrong-pass-9"),
                                   ("nobody", PASSWORD)):
            with self.subTest(user=username):
                status, payload = self._login(username, password)
                self.assertEqual(status, 401)
                self.assertEqual(payload["error"]["code"],
                                 "invalid_credentials")

    def test_login_validation_400(self):
        status, payload = self.call("POST", "/portal/login",
                                    {"username": "alice"})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "validation_error")

    def test_disabled_user_login_403(self):
        self.call("POST", "/v1/users/%s/disable" % self.alice_id)
        status, payload = self._login("alice", PASSWORD)
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "user_disabled")

    def test_me_keys_usage_require_session(self):
        for method, path in (("GET", "/portal/me"),
                             ("GET", "/portal/keys"),
                             ("GET", "/portal/usage")):
            with self.subTest(route=path):
                status, payload = self.call(method, path)
                self.assertEqual(status, 401)
                self.assertEqual(payload["error"]["code"], "unauthorized")

    def test_me_returns_identity(self):
        cookie = self._session_cookie("alice", PASSWORD)
        status, payload = self.call("GET", "/portal/me", headers={
            "Cookie": cookie})
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["username"], "alice")

    def test_portal_keys_only_own(self):
        cookie = self._session_cookie("alice", PASSWORD)
        status, payload = self.call("GET", "/portal/keys", headers={
            "Cookie": cookie})
        items = payload["data"]["items"]
        self.assertEqual([item["id"] for item in items],
                         [self.alice_key["id"]])
        self.assertNotIn("secret", items[0])
        self.assertNotIn("secret_hash", items[0])

    def test_portal_usage_isolation_and_foreign_key_id(self):
        cookie = self._session_cookie("alice", PASSWORD)
        headers = {"Cookie": cookie}
        # no filter: exactly alice's two facts
        status, payload = self.call("GET", "/portal/usage", headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["total"], 2)
        self.assertEqual(payload["data"]["totals"]["tokens_in"], 17)
        # no provider columns anywhere (hidden from users)
        self.assertNotIn("provider_id", payload["data"]["items"][0])
        self.assertNotIn("provider_name", payload["data"]["items"][0])
        # a FOREIGN key_id is applied ON TOP of ownership -> empty
        status, payload = self.call("GET", "/portal/usage",
                                    query={"key_id": self.bob_key["id"]},
                                    headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["total"], 0)
        self.assertEqual(payload["data"]["items"], [])
        # own key_id narrows to its facts
        status, payload = self.call("GET", "/portal/usage",
                                    query={"key_id": self.alice_key["id"]},
                                    headers=headers)
        self.assertEqual(payload["data"]["total"], 2)
        # pagination + group_by=day work on the isolated set
        status, payload = self.call("GET", "/portal/usage",
                                    query={"limit": "1", "group_by": "day"},
                                    headers=headers)
        self.assertEqual(len(payload["data"]["items"]), 1)
        self.assertTrue(payload["data"]["days"])

    def test_usage_validation_still_applies(self):
        cookie = self._session_cookie("alice", PASSWORD)
        status, payload = self.call("GET", "/portal/usage",
                                    query={"from": "not-a-date"},
                                    headers={"Cookie": cookie})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "validation_error")

    def test_logout_clears_cookie_and_session_stops_working(self):
        cookie = self._session_cookie("alice", PASSWORD)
        status, payload = self.call("POST", "/portal/logout", headers={
            "Cookie": cookie})
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", payload.headers["Set-Cookie"])
        # the old token itself is still technically signed, but a client
        # that dropped the cookie has no session anymore
        status, payload = self.call("GET", "/portal/me")
        self.assertEqual(status, 401)

    def test_expired_and_tampered_sessions_are_401(self):
        from services import sessions as sessions_service
        # (flake root): the expired branch is tick-proof by
        # construction (ttl -10s vs an int()-truncated exp — the 10s
        # margin swallows any sub-second boundary), so no time mock is
        # needed here. The REAL flake was in the tamper:
        # fresh[:-2] + "ff" is a NO-OP whenever the HMAC hex happens
        # to end in "ff" (1 in 256 runs) — the "tampered" token stayed
        # the valid original and /portal/me answered 200, failing this
        # test with "200 != 401" in full-suite runs (fixed 16.11 and
        # 21.11 sightings). The replacement suffix is now guaranteed
        # to differ from the original two chars.
        expired = sessions_service.sign(self.alice_id, "unit-test-session-secret",
                                        ttl_seconds=-10)
        status, payload = self.call("GET", "/portal/me", headers={
            "Cookie": "myapi_session=%s" % expired})
        self.assertEqual(status, 401)
        fresh = sessions_service.sign(self.alice_id, "unit-test-session-secret")
        tampered = fresh[:-2] + ("ff" if fresh[-2:] != "ff" else "00")
        self.assertNotEqual(tampered, fresh)
        status, payload = self.call("GET", "/portal/me", headers={
            "Cookie": "myapi_session=%s" % tampered})
        self.assertEqual(status, 401)

    def test_disabled_after_login_cuts_access(self):
        cookie = self._session_cookie("bob", PASSWORD)
        self.call("POST", "/v1/users/%s/disable" % self.bob_id)
        status, payload = self.call("GET", "/portal/me", headers={
            "Cookie": cookie})
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "user_disabled")

    # ── helpers ───────────────────────────────────────────────────────
    def _user_with_key(self, username, key_label):
        status, payload = self.call("POST", "/v1/users", {
            "username": username, "password": PASSWORD})
        self.assertEqual(status, 201, payload)
        user_id = payload["data"]["id"]
        status, payload = self.call("POST", "/v1/keys", {
            "label": key_label, "user_id": user_id})
        self.assertEqual(status, 201, payload)
        return user_id, payload["data"]

    def _login(self, username, password):
        return self.call("POST", "/portal/login",
                         {"username": username, "password": password})

    def _session_cookie(self, username, password):
        status, payload = self._login(username, password)
        self.assertEqual(status, 200, payload)
        return payload.headers["Set-Cookie"].split(";")[0]


if __name__ == "__main__":
    unittest.main()
