""" deploy-readiness suite: DB migration v8 + session revocation,
Secure cookie / trusted-proxy antispoofing, the login_guard rate
limiter, GET /v1/models, PATCH /v1/users/{id}, secrets.resolve() under
db_lock, strict http(s) base_url validation and the SSE-robustness
bits of server.py (single-write chunk frames, quiet client
disconnects, tuned listening socket, upstream read timeout 600s).
"""

import http.client
import json
import logging
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
import server as server_module
from api import router
from api.http import RawResponse, Request
from services import login_guard
from services import secrets as secrets_service
from services import sessions as sessions_service
from services import upstream as upstream_service
from storage import keys as keys_store
from storage import providers as providers_store
from storage import users as users_store

PASSWORD = "correct-horse-8"

ENV_KEYS = ("MYAPI_LOGIN_MAX_ATTEMPTS", "MYAPI_LOGIN_WINDOW_S",
            "MYAPI_LOGIN_LOCKOUT_S", "MYAPI_LOGIN_MAX_ENTRIES",
            "MYAPI_SECRETS_KEY", "MYAPI_PROVIDER__T043")


def _pop_env():
    for name in ENV_KEYS:
        os.environ.pop(name, None)


class EnvIsolationMixin(unittest.TestCase):
    """Every test starts with a clean MYAPI_* env and restores the
    caller's values afterwards (PARALLEL_WORK: no leaked env)."""

    def setUp(self):
        self._saved_env = {name: os.environ.get(name)
                           for name in ENV_KEYS}
        _pop_env()
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for name, value in self._saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class ContourBase(EnvIsolationMixin):
    """Router-level harness (mirrors the users/portal test canon)."""

    def setUp(self):
        super().setUp()
        login_guard.reset_state()
        self.addCleanup(login_guard.reset_state)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(conn.close)
        self.context = router.AppContext(
            db=conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False,
            session_secret="unit-test-session-secret")

    def call(self, method, path, body=None, headers=None, query=None,
             client_ip="") -> Tuple[int, Any]:
        raw = json.dumps(body) if body is not None else ""
        request = Request(method=method, path=path, raw_body=raw,
                          query=query or {},
                          headers={k.lower(): v
                                   for k, v in (headers or {}).items()},
                          client_ip=client_ip)
        status, payload = router.handle(request, self.context)
        if isinstance(payload, RawResponse):
            normalized = _Payload(json.loads(payload.body))
            normalized.headers = payload.headers
            return status, normalized
        return status, payload

    def make_user(self, username="alice"):
        status, payload = self.call("POST", "/v1/users", {
            "username": username, "password": PASSWORD})
        self.assertEqual(status, 201, payload)
        return payload["data"]["id"]

    def login(self, username="alice", password=PASSWORD, client_ip="",
              headers=None):
        return self.call("POST", "/portal/login",
                         {"username": username, "password": password},
                         headers=headers, client_ip=client_ip)

    def cookie_of(self, payload):
        return payload.headers["Set-Cookie"].split(";")[0]


class _Payload(dict):
    """Envelope dict that also carries RawResponse headers."""

    headers: dict = {}


# ── 1. migration v8 ──────────────────────────────────────────────────
class MigrationV8Test(EnvIsolationMixin):
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "test.db"

    def test_fresh_db_has_v8_columns(self):
        conn, _ = db.ensure_db(self.db_path)
        self.addCleanup(conn.close)
        self.assertEqual(db.current_version(conn), len(db.MIGRATIONS))
        self.assertGreaterEqual(db.current_version(conn), 8)
        columns = {row[1] for row in conn.execute(
            "PRAGMA table_info(users)")}
        self.assertIn("session_version", columns)
        self.assertIn("password_changed_at", columns)

    def test_create_user_stamps_v8_defaults(self):
        conn, _ = db.ensure_db(self.db_path)
        self.addCleanup(conn.close)
        user = users_store.create_user(conn, "alice", None, PASSWORD)
        self.assertEqual(user.session_version, 1)
        self.assertIsNotNone(user.password_changed_at)
        row = dict(conn.execute(
            "SELECT session_version, password_changed_at FROM users"
            " WHERE id = ?", (user.id,)).fetchone())
        self.assertEqual(row["session_version"], 1)
        self.assertEqual(row["password_changed_at"],
                         user.password_changed_at)

    def test_password_change_and_disable_bump_version(self):
        conn, _ = db.ensure_db(self.db_path)
        self.addCleanup(conn.close)
        user = users_store.create_user(conn, "bob", None, PASSWORD)
        users_store.set_password(conn, user.id, "fresh-pass-99")
        updated = users_store.get_user(conn, user.id)
        assert updated is not None  # pyright narrowing
        self.assertEqual(updated.session_version, 2)
        self.assertIsNotNone(updated.password_changed_at)
        users_store.set_status(conn, user.id, "disabled")
        disabled = users_store.get_user(conn, user.id)
        assert disabled is not None
        self.assertEqual(disabled.session_version, 3)
        # re-enable does NOT resurrect the old session versions
        users_store.set_status(conn, user.id, "active")
        enabled = users_store.get_user(conn, user.id)
        assert enabled is not None
        self.assertEqual(enabled.session_version, 3)

    def test_update_display_name_set_and_clear(self):
        conn, _ = db.ensure_db(self.db_path)
        self.addCleanup(conn.close)
        user = users_store.create_user(conn, "cara", "Old", PASSWORD)
        updated = users_store.update_display_name(conn, user.id, "New")
        assert updated is not None
        self.assertEqual(updated.display_name, "New")
        updated = users_store.update_display_name(conn, user.id, "")
        assert updated is not None
        self.assertIsNone(updated.display_name)
        updated = users_store.update_display_name(conn, user.id, None)
        assert updated is not None
        self.assertIsNone(updated.display_name)
        self.assertIsNone(users_store.update_display_name(conn, "zzz", "x"))

    def test_v7_upgrade_keeps_rows_and_idempotent(self):
        conn = self._make_v7_db()
        self.assertEqual(db.current_version(conn), 7)
        self.assertEqual(db.migrate(conn), len(db.MIGRATIONS))
        row = dict(conn.execute(
            "SELECT username, session_version, password_changed_at"
            " FROM users WHERE username = 'legacy'").fetchone())
        self.assertEqual(row["username"], "legacy")
        self.assertEqual(row["session_version"], 1)  # DEFAULT 1 applied
        self.assertIsNone(row["password_changed_at"])
        # idempotent re-run
        self.assertEqual(db.migrate(conn), len(db.MIGRATIONS))

    def _make_v7_db(self):
        """Hand-roll a v7 database (migrations 1..7) with a legacy user,
        then open it the way a pre-043 server would."""
        conn = db.connect(self.db_path)
        self.addCleanup(conn.close)
        conn.execute(db.SCHEMA_VERSION_DDL)
        for version, statements in db.MIGRATIONS:
            if version > 7:
                break
            with conn:
                for statement in statements:
                    conn.execute(statement)
                conn.execute(
                    "INSERT OR REPLACE INTO schema_version (k, version)"
                    " VALUES (1, ?)", (version,))
        conn.execute(
            "INSERT INTO users (id, username, password_hash, display_name,"
            " status, created_at, disabled_at) VALUES ('u1', 'legacy',"
            " 'pbkdf2_sha256$120000$00$00', NULL, 'active',"
            " '2026-01-01T00:00:00Z', NULL)")
        conn.commit()
        return conn


# ── 2. session revocation ────────────────────────────────────────────
class SessionRevocationTest(ContourBase):
    def test_old_cookie_dies_on_password_change(self):
        user_id = self.make_user("alice")
        status, payload = self.login("alice")
        self.assertEqual(status, 200)
        cookie = self.cookie_of(payload)
        status, payload = self.call("GET", "/portal/me",
                                    headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        # admin changes the password -> the old cookie is dead at once
        self.call("POST", "/v1/users/%s/password" % user_id,
                  {"new_password": "fresh-pass-99"})
        status, payload = self.call("GET", "/portal/me",
                                    headers={"Cookie": cookie})
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"]["code"], "unauthorized")
        for route in ("/portal/keys", "/portal/usage"):
            status, payload = self.call("GET", route,
                                        headers={"Cookie": cookie})
            self.assertEqual(status, 401, route)
        # the new password logs in and the fresh cookie works
        status, payload = self.login("alice", "fresh-pass-99")
        self.assertEqual(status, 200, payload)
        status, payload = self.call(
            "GET", "/portal/me",
            headers={"Cookie": self.cookie_of(payload)})
        self.assertEqual(status, 200)

    def test_disable_kills_session_and_reenable_stays_dead(self):
        user_id = self.make_user("bob")
        status, payload = self.login("bob")
        cookie = self.cookie_of(payload)
        # disabled: the pinned honest answer is 403 user_disabled
        self.call("POST", "/v1/users/%s/disable" % user_id)
        status, payload = self.call("GET", "/portal/me",
                                    headers={"Cookie": cookie})
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "user_disabled")
        # re-enable: the OLD cookie must NOT come back to life (the
        # disable bumped session_version while the user was off)
        self.call("POST", "/v1/users/%s/enable" % user_id)
        status, payload = self.call("GET", "/portal/me",
                                    headers={"Cookie": cookie})
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"]["code"], "unauthorized")
        # a fresh login works again
        status, payload = self.login("bob")
        self.assertEqual(status, 200)
        status, payload = self.call(
            "GET", "/portal/me",
            headers={"Cookie": self.cookie_of(payload)})
        self.assertEqual(status, 200)

    def test_verify_session_shape_and_pre_v8_tokens(self):
        verified = sessions_service.verify_session(
            sessions_service.sign("u1", "s", session_version=3), "s")
        self.assertEqual(verified, ("u1", 3))
        verified = sessions_service.verify_session(
            sessions_service.sign("u1", "s"), "s")
        self.assertEqual(verified, ("u1", 1))  # default sv
        # a pre-043 token payload has no "sv" at all -> version 1
        import base64
        legacy_payload = base64.urlsafe_b64encode(
            json.dumps({"uid": "u1", "exp": int(time.time()) + 60},
                       separators=(",", ":")).encode("utf-8")).rstrip(b"=")
        import hashlib
        import hmac as hmac_module
        body = legacy_payload.decode("ascii")
        signature = hmac_module.new(b"s", body.encode("ascii"),
                                    hashlib.sha256).hexdigest()
        self.assertEqual(sessions_service.verify_session(
            body + "." + signature, "s"), ("u1", 1))
        self.assertIsNone(sessions_service.verify_session("garbage", "s"))


# ── 3. Secure cookie + trusted-proxy antispoofing ────────────────────
class SecureCookieSpoofTest(ContourBase):
    def test_secure_cookie_only_from_trusted_https(self):
        self.make_user("alice")
        status, payload = self.login(
            "alice", client_ip="127.0.0.1",
            headers={"X-Forwarded-Proto": "https"})
        self.assertEqual(status, 200)
        self.assertIn("Secure", payload.headers["Set-Cookie"])
        # external peer declaring the same header: spoofing, no Secure
        status, payload = self.login(
            "alice", client_ip="203.0.113.5",
            headers={"X-Forwarded-Proto": "https"})
        self.assertEqual(status, 200)
        self.assertNotIn("Secure", payload.headers["Set-Cookie"])
        # loopback WITHOUT the header: plain http, no Secure
        status, payload = self.login("alice", client_ip="127.0.0.1")
        self.assertNotIn("Secure", payload.headers["Set-Cookie"])
        # logout mirrors the same rule
        status, payload = self.call(
            "POST", "/portal/logout", client_ip="127.0.0.1",
            headers={"X-Forwarded-Proto": "https"})
        self.assertIn("Secure", payload.headers["Set-Cookie"])
        status, payload = self.call(
            "POST", "/portal/logout", client_ip="203.0.113.5",
            headers={"X-Forwarded-Proto": "https"})
        self.assertNotIn("Secure", payload.headers["Set-Cookie"])

    def test_real_client_ip_trusts_x_real_ip_from_loopback_only(self):
        request = Request(method="POST", path="/portal/login",
                          headers={"x-real-ip": "198.51.100.7"},
                          client_ip="127.0.0.1")
        self.assertEqual(login_guard.real_client_ip(request),
                         "198.51.100.7")
        # an external peer's X-Real-IP is ignored (spoofable)
        request = Request(method="POST", path="/portal/login",
                          headers={"x-real-ip": "198.51.100.7"},
                          client_ip="203.0.113.5")
        self.assertEqual(login_guard.real_client_ip(request),
                         "203.0.113.5")
        # loopback without the header -> the peer address itself
        request = Request(method="POST", path="/portal/login",
                          headers={}, client_ip="127.0.0.1")
        self.assertEqual(login_guard.real_client_ip(request), "127.0.0.1")
        # header sanitization: no CR/LF may survive into a rate key
        request = Request(method="POST", path="/portal/login",
                          headers={"x-real-ip": " 198.51.100.9\r\nX: y"},
                          client_ip="127.0.0.1")
        value = login_guard.real_client_ip(request)
        self.assertNotIn("\r", value)
        self.assertNotIn("\n", value)
        # no peer address at all (unit-test requests): "unknown", NOT
        # loopback — an empty peer must not unlock proxy trust
        request = Request(method="POST", path="/portal/login",
                          headers={"x-forwarded-proto": "https",
                                   "x-real-ip": "1.2.3.4"})
        self.assertEqual(login_guard.real_client_ip(request), "unknown")
        self.assertFalse(login_guard.is_https_request(request))

    def test_loopback_canon_and_https_gate(self):
        for ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            self.assertTrue(login_guard._is_loopback(ip), ip)
        for ip in ("", "203.0.113.5", "127.0.0.2", "localhost"):
            self.assertFalse(login_guard._is_loopback(ip), ip)
        request = Request(method="GET", path="/portal/me",
                          headers={"x-forwarded-proto": "HTTPS"},
                          client_ip="::1")
        self.assertTrue(login_guard.is_https_request(request))
        request = Request(method="GET", path="/portal/me",
                          headers={"x-forwarded-proto": "http"},
                          client_ip="127.0.0.1")
        self.assertFalse(login_guard.is_https_request(request))


# ── 4. login_guard rate limiter ──────────────────────────────────────
class LoginGuardUnitTest(EnvIsolationMixin):
    def setUp(self):
        super().setUp()
        login_guard.reset_state()
        self.addCleanup(login_guard.reset_state)

    def test_five_failures_lock_and_countdown(self):
        for _ in range(login_guard.DEFAULT_MAX_ATTEMPTS):
            login_guard.record_failure("10.0.0.1", "alice", now=1000.0)
        retry_after = login_guard.check_allowed("10.0.0.1", "alice",
                                                now=1001.0)
        self.assertIsNotNone(retry_after)
        assert retry_after is not None  # pyright narrowing
        self.assertGreaterEqual(retry_after, 1)
        self.assertLessEqual(retry_after, login_guard.DEFAULT_LOCKOUT_S)
        # a clean ip + clean username is not affected
        self.assertIsNone(login_guard.check_allowed("10.0.0.2", "carol",
                                                    now=1001.0))
        # the username key alone also locks (fresh ip, same user)
        self.assertIsNotNone(login_guard.check_allowed("10.0.0.9",
                                                       "alice", now=1002.0))
        # countdown decreases; after the lockout passes it is free
        later = login_guard.check_allowed("10.0.0.1", "alice", now=1500.0)
        assert later is not None
        self.assertLess(later, retry_after)
        self.assertIsNone(login_guard.check_allowed("10.0.0.1", "alice",
                                                    now=1000.0 + 901))

    def test_ip_and_user_are_separate_keys(self):
        login_guard.record_failure("10.0.0.1", "alice", now=1000.0)
        login_guard.record_failure("10.0.0.2", "bob", now=1000.0)
        self.assertIsNone(login_guard.check_allowed("10.0.0.1", "bob",
                                                    now=1000.5))
        for _ in range(login_guard.DEFAULT_MAX_ATTEMPTS - 1):
            login_guard.record_failure("10.0.0.1", "alice", now=1000.5)
        self.assertIsNotNone(login_guard.check_allowed("10.0.0.3", "alice",
                                                       now=1001.0))
        self.assertIsNotNone(login_guard.check_allowed("10.0.0.1", "dave",
                                                       now=1001.0))

    def test_success_resets_counters(self):
        for _ in range(login_guard.DEFAULT_MAX_ATTEMPTS - 1):
            login_guard.record_failure("10.0.0.1", "alice", now=1000.0)
        login_guard.record_success("10.0.0.1", "alice")
        self.assertIsNone(login_guard.check_allowed("10.0.0.1", "alice",
                                                    now=1000.5))
        # fresh failures start from zero again (no carry-over)
        for _ in range(login_guard.DEFAULT_MAX_ATTEMPTS - 1):
            login_guard.record_failure("10.0.0.1", "alice", now=1001.0)
        self.assertIsNone(login_guard.check_allowed("10.0.0.1", "alice",
                                                    now=1001.5))

    def test_window_expiry_frees_the_key(self):
        os.environ["MYAPI_LOGIN_WINDOW_S"] = "60"
        os.environ["MYAPI_LOGIN_LOCKOUT_S"] = "30"
        for _ in range(login_guard.DEFAULT_MAX_ATTEMPTS):
            login_guard.record_failure("10.0.0.1", "alice", now=1000.0)
        self.assertIsNotNone(login_guard.check_allowed("10.0.0.1", "alice",
                                                        now=1020.0))
        # past lockout AND window: free (a successful attempt must not
        # be blocked once the errors expired)
        self.assertIsNone(login_guard.check_allowed("10.0.0.1", "alice",
                                                    now=1095.0))

    def test_clear_user_and_lockout_remaining(self):
        for _ in range(login_guard.DEFAULT_MAX_ATTEMPTS):
            login_guard.record_failure("10.0.0.1", "alice", now=1000.0)
        self.assertGreater(login_guard.user_lockout_remaining("alice",
                                                              now=1001.0), 0)
        self.assertEqual(login_guard.user_lockout_remaining("carol",
                                                            now=1001.0), 0)
        login_guard.clear_user("alice")
        # the user key is free: a fresh ip + alice may try at once...
        self.assertEqual(login_guard.user_lockout_remaining("alice",
                                                            now=1001.0), 0)
        self.assertIsNone(login_guard.check_allowed("10.0.0.9", "alice",
                                                    now=1001.0))
        # ...while the ip key of the failed source stays locked
        self.assertIsNotNone(login_guard.check_allowed("10.0.0.1", "dave",
                                                        now=1001.0))
        # username case is irrelevant to the user key
        self.assertEqual(login_guard.user_lockout_remaining("ALICE",
                                                            now=1001.0), 0)

    def test_env_overrides(self):
        os.environ["MYAPI_LOGIN_MAX_ATTEMPTS"] = "2"
        login_guard.record_failure("10.0.0.1", "alice", now=1000.0)
        self.assertIsNone(login_guard.check_allowed("10.0.0.1", "alice",
                                                    now=1000.5))
        login_guard.record_failure("10.0.0.1", "alice", now=1000.5)
        self.assertIsNotNone(login_guard.check_allowed("10.0.0.1", "alice",
                                                        now=1001.0))

    def test_entries_cap_no_unbounded_memory(self):
        os.environ["MYAPI_LOGIN_MAX_ENTRIES"] = "10"
        for index in range(50):
            login_guard.record_failure("10.0.0.%d" % index,
                                       "user%03d" % index, now=1000.0)
        self.assertLessEqual(len(login_guard._states), 10)

    def test_garbage_env_falls_back_to_safe_defaults(self):
        for name in ("MYAPI_LOGIN_MAX_ATTEMPTS", "MYAPI_LOGIN_WINDOW_S",
                     "MYAPI_LOGIN_LOCKOUT_S", "MYAPI_LOGIN_MAX_ENTRIES"):
            os.environ[name] = "not-a-number"
            self.assertGreater(login_guard.max_attempts(), 0)
            self.assertGreater(login_guard.window_seconds(), 0)
            self.assertGreater(login_guard.lockout_seconds(), 0)
            self.assertGreater(login_guard.max_entries(), 0)
            os.environ.pop(name)


# ── 5. 429 on POST /portal/login ─────────────────────────────────────
class LoginRateLimitApiTest(ContourBase):
    def test_sixth_attempt_is_429_with_retry_after(self):
        self.make_user("alice")
        for _ in range(5):
            status, payload = self.login("alice", "wrong-pass-9")
            self.assertEqual(status, 401)
            self.assertEqual(payload["error"]["code"], "invalid_credentials")
        status, payload = self.login("alice", "wrong-pass-9")
        self.assertEqual(status, 429)
        self.assertEqual(payload["error"]["code"], "login_rate_limited")
        self.assertIn("Retry-After", payload.headers)
        retry_after = int(payload.headers["Retry-After"])
        self.assertGreaterEqual(retry_after, 1)
        self.assertEqual(payload.headers.get("Cache-Control"), "no-store")
        self.assertEqual(payload["error"]["details"]["retry_after"],
                         retry_after)
        self.assertNotIn("wrong-pass-9", json.dumps(payload))

    def test_lockout_is_per_ip_and_per_user(self):
        self.make_user("alice")
        self.make_user("bob")
        for _ in range(5):
            self.login("alice", "wrong-pass-9", client_ip="198.51.100.1")
        # same username from ANOTHER ip is still blocked (user key)
        status, payload = self.login("alice", "wrong-pass-9",
                                     client_ip="198.51.100.2")
        self.assertEqual(status, 429)
        # another user from the blocked ip is blocked too (ip key)
        status, payload = self.login("bob", "wrong-pass-9",
                                     client_ip="198.51.100.1")
        self.assertEqual(status, 429)
        # a different user from a different ip is fine
        status, payload = self.login("bob", PASSWORD,
                                     client_ip="198.51.100.3")
        self.assertEqual(status, 200, payload)

    def test_successful_login_resets_and_unblocks(self):
        self.make_user("alice")
        for _ in range(4):
            self.login("alice", "wrong-pass-9")
        status, payload = self.login("alice")
        self.assertEqual(status, 200)
        # the counters were wiped: the full budget of failures is
        # available again (5 wrong attempts -> only the 6th is 429)
        for _ in range(5):
            status, payload = self.login("alice", "wrong-pass-9")
            self.assertEqual(status, 401)
        status, payload = self.login("alice", "wrong-pass-9")
        self.assertEqual(status, 429)

    def test_admin_password_lifts_the_lockout(self):
        user_id = self.make_user("alice")
        for _ in range(5):
            self.login("alice", "wrong-pass-9", client_ip="198.51.100.1")
        status, payload = self.login("alice", PASSWORD,
                                     client_ip="198.51.100.2")
        self.assertEqual(status, 429)
        status, payload = self.call(
            "POST", "/v1/users/%s/password" % user_id,
            {"new_password": "fresh-pass-99"})
        self.assertEqual(status, 200)
        # from the previously-clean ip the user can sign in right away
        status, payload = self.login("alice", "fresh-pass-99",
                                     client_ip="198.51.100.2")
        self.assertEqual(status, 200, payload)

    def test_users_list_reports_lockout_state(self):
        user_id = self.make_user("alice")
        for _ in range(5):
            self.login("alice", "wrong-pass-9")
        status, payload = self.call("GET", "/v1/users")
        row = {item["username"]: item
               for item in payload["data"]["items"]}["alice"]
        self.assertGreater(row["lock_remaining_s"], 0)
        self.assertIsNotNone(row["locked_until"])
        # the admin password lift clears the lock fields too
        self.call("POST", "/v1/users/%s/password" % user_id,
                  {"new_password": "fresh-pass-99"})
        status, payload = self.call("GET", "/v1/users")
        row = {item["username"]: item
               for item in payload["data"]["items"]}["alice"]
        self.assertEqual(row["lock_remaining_s"], 0)
        self.assertIsNone(row["locked_until"])


# ── 6. GET /v1/models ────────────────────────────────────────────────
class ModelsEndpointTest(ContourBase):
    def _make_provider(self, name, models, allowed=None, enabled=True):
        provider = providers_store.create_provider(
            self.context.db, name, "http://127.0.0.1:11434",
            models=models, enabled=enabled,
            allowed_models=allowed if allowed is not None else models)
        return provider

    def test_bearer_gate_matches_chat_canon(self):
        self._make_provider("p1", ["m1"])
        for bearer, code in ((None, 401), ("wrong-key-1", 401)):
            headers = {} if bearer is None \
                else {"Authorization": "Bearer %s" % bearer}
            status, payload = self.call("GET", "/v1/models",
                                        headers=headers)
            self.assertEqual(status, code)
            self.assertEqual(payload["error"]["code"], "key_invalid")
        frozen_key, frozen_secret = keys_store.create_key(
            self.context.db, label="frozen")
        keys_store.set_status(self.context.db, frozen_key.id, "frozen")
        status, payload = self.call(
            "GET", "/v1/models",
            headers={"Authorization": "Bearer %s" % frozen_secret})
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "key_frozen")
        revoked_key, revoked_secret = keys_store.create_key(
            self.context.db, label="revoked")
        keys_store.set_status(self.context.db, revoked_key.id, "revoked")
        status, payload = self.call(
            "GET", "/v1/models",
            headers={"Authorization": "Bearer %s" % revoked_secret})
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "key_revoked")

    def test_openai_shape_without_envelope(self):
        self._make_provider("home-ollama", ["qwen:0.5b", "llama3"])
        _, secret = keys_store.create_key(self.context.db, label="k")
        status, payload = self.call(
            "GET", "/v1/models",
            headers={"Authorization": "Bearer %s" % secret})
        self.assertEqual(status, 200)
        self.assertEqual(payload["object"], "list")
        ids = [item["id"] for item in payload["data"]]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(set(ids), {"qwen:0.5b", "llama3"})
        for item in payload["data"]:
            self.assertEqual(item["object"], "model")
            self.assertEqual(item["owned_by"], "myapi")
            self.assertIsInstance(item["created"], int)
        from datetime import datetime, timezone
        provider_created_at = providers_store.list_providers(
            self.context.db)[0].created_at
        expected_created = int(datetime.strptime(
            provider_created_at, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc).timestamp())
        for item in payload["data"]:
            self.assertEqual(item["created"], expected_created)
        body_text = json.dumps(payload)
        self.assertNotIn("home-ollama", body_text)  # provider names stay
        self.assertNotIn("secret", body_text)

    def test_filters_disabled_and_allowed_models(self):
        self._make_provider("on", ["a", "b"])
        self._make_provider("off", ["c"], enabled=False)
        self._make_provider("narrow", ["d", "e"], allowed=["d"])
        _, secret = keys_store.create_key(self.context.db, label="k")
        status, payload = self.call(
            "GET", "/v1/models",
            headers={"Authorization": "Bearer %s" % secret})
        ids = [item["id"] for item in payload["data"]]
        self.assertEqual(set(ids), {"a", "b", "d"})  # no "c", no "e"

    def test_key_allowed_models_narrow_the_list(self):
        self._make_provider("p", ["a", "b"])
        _, secret = keys_store.create_key(self.context.db, label="k",
                                          allowed_models=["a"])
        status, payload = self.call(
            "GET", "/v1/models",
            headers={"Authorization": "Bearer %s" % secret})
        self.assertEqual([item["id"] for item in payload["data"]], ["a"])
        # an empty key allowlist means "nothing" — not "everything"
        _, secret = keys_store.create_key(self.context.db, label="k2",
                                          allowed_models=[])
        status, payload = self.call(
            "GET", "/v1/models",
            headers={"Authorization": "Bearer %s" % secret})
        self.assertEqual(payload["data"], [])


# ── 7. PATCH /v1/users/{id} ──────────────────────────────────────────
class UsersPatchTest(ContourBase):
    def test_patch_changes_and_clears_display_name(self):
        user_id = self.make_user("alice")
        status, payload = self.call("PATCH", "/v1/users/%s" % user_id,
                                    {"display_name": "Alice A"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["display_name"], "Alice A")
        self.assertTrue(payload["ok"])
        status, payload = self.call("PATCH", "/v1/users/%s" % user_id,
                                    {"display_name": None})
        self.assertEqual(status, 200)
        self.assertIsNone(payload["data"]["display_name"])
        status, payload = self.call("PATCH", "/v1/users/%s" % user_id,
                                    {"display_name": "  "})
        self.assertEqual(status, 200)
        self.assertIsNone(payload["data"]["display_name"])

    def test_patch_validation_and_not_found(self):
        user_id = self.make_user("alice")
        for body in ({"display_name": 123}, {"display_name": "x" * 65}, {}):
            with self.subTest(body=body):
                status, payload = self.call("PATCH",
                                            "/v1/users/%s" % user_id, body)
                self.assertEqual(status, 400)
                self.assertEqual(payload["error"]["code"],
                                 "validation_error")
        status, payload = self.call("PATCH", "/v1/users/zzz",
                                    {"display_name": "Ghost"})
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["code"], "not_found")


# ── 8. secrets.resolve under db_lock ─────────────────────────────────
class SecretsResolveConcurrencyTest(EnvIsolationMixin):
    def test_concurrent_legacy_migration_is_safe_and_single(self):
        os.environ["MYAPI_SECRETS_KEY"] = "ab" * 32
        os.environ["MYAPI_PROVIDER__T043"] = "sk-test-value-043"
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(conn.close)
        provider = providers_store.create_provider(
            conn, "legacy", "http://127.0.0.1:11434", models=["m"],
            secret_env="MYAPI_PROVIDER__T043")
        lock = threading.Lock()
        results = []
        errors = []

        def worker():
            try:
                # the proxy-contour canon: the provider row is read
                # under the shared lock, resolve() takes it itself
                # for the one-shot migration write
                with lock:
                    current = providers_store.get_provider(conn,
                                                           provider.id)
                value = secrets_service.resolve(conn, lock, current)
                results.append(value)
            except Exception as exc:  # noqa: BLE001 - the test asserts
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(results, ["sk-test-value-043"] * 8)
        stored = conn.execute(
            "SELECT secret_enc FROM providers WHERE id = ?",
            (provider.id,)).fetchone()[0]
        self.assertTrue(stored)
        self.assertEqual(secrets_service.decrypt(stored),
                         "sk-test-value-043")
        # once stored, resolve() reads the DB branch
        current = providers_store.get_provider(conn, provider.id)
        self.assertEqual(secrets_service.resolve(conn, lock, current),
                         "sk-test-value-043")


# ── 9. strict http(s) base_url ───────────────────────────────────────
class BaseUrlValidationTest(ContourBase):
    def test_non_http_schemes_are_rejected(self):
        for base_url in ("file:///etc/passwd", "ftp://example.com",
                         "http://", "https://", "unix:/tmp/sock",
                         "just-a-host:11434"):
            with self.subTest(base_url=base_url):
                status, payload = self.call("POST", "/v1/providers", {
                    "name": "bad-" + base_url[:10].replace("/", "-")
                                           .replace(":", "-"),
                    "base_url": base_url})
                self.assertEqual(status, 400, payload)
                self.assertEqual(payload["error"]["code"],
                                 "validation_error")

    def test_valid_http_https_still_accepted(self):
        for index, base_url in enumerate(
                ("http://127.0.0.1:11434", "https://api.example.com/v1")):
            status, payload = self.call("POST", "/v1/providers", {
                "name": "ok-%d" % index, "base_url": base_url})
            self.assertEqual(status, 201, payload)
            self.assertEqual(payload["data"]["base_url"], base_url)
        # patching to a bad scheme is rejected too
        status, payload = self.call("PATCH", "/v1/providers/ok-0",
                                    {"base_url": "ftp://example.com"})
        self.assertEqual(status, 400)


# ── 10. SSE robustness ───────────────────────────────────────────────
class _RecordingWriter:
    """wfile stand-in capturing writes; can simulate a client RST."""

    def __init__(self, fail_on_write=0):
        self.writes = []
        self._fail_on = fail_on_write

    def write(self, data):
        if self._fail_on and len(self.writes) + 1 >= self._fail_on:
            raise BrokenPipeError(32, "Broken pipe")
        self.writes.append(bytes(data))

    def flush(self):
        pass


class _StubHandler(server_module.MyapiHandler):
    """_write_response collaborator WITHOUT a socket: headers land in
    a plain list, the body goes through the recording writer."""

    _captured_headers: list = []

    def __init__(self):  # instances come from __new__ below
        raise RuntimeError("use _StubHandler.__new__(_StubHandler)")

    def send_response(self, code, message=None):  # noqa: A002 - stdlib
        self._captured_headers.append(("__status__", str(code)))

    def send_header(self, keyword, value):
        self._captured_headers.append((keyword, value))

    def end_headers(self):
        pass


class SseServerRobustnessTest(EnvIsolationMixin):
    def setUp(self):
        super().setUp()
        login_guard.reset_state()
        self.addCleanup(login_guard.reset_state)

    def test_static_pins_of_the_sse_work(self):
        self.assertTrue(server_module.MyapiHandler.disable_nagle_algorithm)
        self.assertEqual(server_module._MyapiHTTPServer.request_queue_size,
                         64)
        self.assertTrue(server_module._MyapiHTTPServer.allow_reuse_address)
        self.assertEqual(upstream_service.READ_TIMEOUT_S, 600)

    def _bare_handler(self, writer, headers):
        handler = _StubHandler.__new__(_StubHandler)
        handler._static_etag = None
        handler.path = "/v1/chat/completions"
        handler.close_connection = False
        handler.wfile = writer
        handler._captured_headers = headers
        return handler

    def test_chunk_leaves_in_one_write(self):
        headers = []
        writer = _RecordingWriter()
        handler = self._bare_handler(writer, headers)
        status, payload = 200, server_module.StreamingResponse(
            body_iter=iter([b"alpha", b"beta-gamma"]))
        handler._write_response(status, payload)
        self.assertEqual(writer.writes, [b"5\r\nalpha\r\n",
                                         b"a\r\nbeta-gamma\r\n",  # %x of 10
                                         b"0\r\n\r\n"])
        self.assertIn(("Transfer-Encoding", "chunked"), headers)

    def test_client_disconnect_midstream_is_quiet_and_closes_upstream(self):
        headers = []
        closed = []
        writer = _RecordingWriter(fail_on_write=2)  # 2nd write = RST

        def stream():
            try:
                yield b"chunk-one"
                yield b"chunk-two"
                yield b"chunk-three"
            finally:
                closed.append(True)

        handler = self._bare_handler(writer, headers)
        with _LogCapture() as capture:
            # must NOT raise and must NOT log a traceback
            handler._write_response(200, server_module.StreamingResponse(
                body_iter=stream()))
        self.assertEqual(closed, [True])  # upstream generator unwound
        frames = [w for w in writer.writes]
        self.assertEqual(frames[0], b"9\r\nchunk-one\r\n")
        messages = " ".join(record for record in capture.messages)
        self.assertIn("client disconnected mid-stream", messages)
        self.assertNotIn("Traceback", messages)

    def test_live_server_stream_disconnect_closes_upstream_and_records(self):
        self._run_live_stream_disconnect()

    def _run_live_stream_disconnect(self):
        upstream_holder = _FakeSSEUpstream()
        upstream_holder.start()
        self.addCleanup(upstream_holder.stop)

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        conn, _ = db.ensure_db(Path(self._tmp.name) / "live.db")
        self.addCleanup(conn.close)
        provider = providers_store.create_provider(
            conn, "fake", "http://127.0.0.1:%d"
            % upstream_holder.port, models=["m"], allowed_models=["m"])
        _, secret = keys_store.create_key(conn, label="live")

        context = router.AppContext(
            db=conn, db_path=str(Path(self._tmp.name) / "live.db"),
            host="127.0.0.1", port=0, env_name="test", debug=False,
            session_secret="unit-test-session-secret")
        previous_context = server_module.MyapiHandler.context
        previous_tracker = server_module.MyapiHandler.drain_tracker
        server_module.MyapiHandler.context = context
        server_module.MyapiHandler.drain_tracker = None

        myapi_server = server_module._MyapiHTTPServer(
            ("127.0.0.1", 0), server_module.MyapiHandler)
        server_thread = threading.Thread(
            target=myapi_server.serve_forever, daemon=True)
        server_thread.start()

        stderr_swap = sys.stderr
        sys.stderr = StringIOStub()
        capture = _LogCapture()
        capture.start()
        try:
            client = http.client.HTTPConnection(
                "127.0.0.1", myapi_server.server_address[1], timeout=10)
            client.request(
                "POST", "/v1/chat/completions",
                body=json.dumps({"model": "m",
                                 "messages": [{"role": "user",
                                               "content": "hi"}],
                                 "stream": True}),
                headers={"Authorization": "Bearer %s" % secret,
                         "Content-Type": "application/json"})
            response = client.getresponse()
            # collect two real SSE data lines (blank event separators
            # between them are skipped)
            data_lines = []
            while len(data_lines) < 2:
                line = response.readline()
                if line.startswith(b"data:"):
                    data_lines.append(line)
            self.assertEqual(len(data_lines), 2)
            # cancel hard: SO_LINGER 0 forces an RST, so the server's
            # next mid-stream write fails for real
            client.sock.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER,
                struct.pack("ii", 1, 0))
            client.close()

            deadline = time.time() + 10
            while time.time() < deadline:
                if upstream_holder.client_gone and not upstream_holder.busy:
                    break
                time.sleep(0.05)
            key_id = keys_store.list_keys(conn)[0].id
            facts = conn.execute(
                "SELECT COUNT(*) FROM usage_log WHERE key_id = ?",
                (key_id,)).fetchone()[0]
            while facts == 0 and time.time() < deadline:
                time.sleep(0.05)
                facts = conn.execute(
                    "SELECT COUNT(*) FROM usage_log WHERE key_id = ?",
                    (key_id,)).fetchone()[0]
            self.assertGreaterEqual(facts, 1)  # usage recorded on break
            self.assertTrue(upstream_holder.client_gone)
            messages = " ".join(capture.messages)
            self.assertIn("client disconnected mid-stream", messages)
            self.assertNotIn("Traceback", messages)
            self.assertNotIn("Traceback", str(sys.stderr.getvalue()))
        finally:
            capture.stop()
            sys.stderr = stderr_swap
            myapi_server.shutdown()
            myapi_server.server_close()
            server_thread.join(timeout=5)
            server_module.MyapiHandler.context = previous_context
            server_module.MyapiHandler.drain_tracker = previous_tracker


class StringIOStub:
    def __init__(self):
        self._parts = []

    def write(self, text):
        self._parts.append(text)

    def getvalue(self):
        return "".join(self._parts)

    def flush(self):
        pass


class _LogCapture(logging.Handler):
    """Collects myapi log records as plain strings (INFO and up);
    usable as a context manager."""

    def __init__(self):
        super().__init__(level=logging.INFO)
        self.records = []

    def start(self):
        from api.http import get_logger
        get_logger()  # ensure the process logger exists at INFO level
        logging.getLogger("myapi").addHandler(self)

    def stop(self):
        logging.getLogger("myapi").removeHandler(self)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc_info):
        self.stop()
        return False

    def emit(self, record):
        self.records.append(record.getMessage())

    @property
    def messages(self):
        return self.records


class _FakeSSEUpstream:
    """A minimal OpenAI-ish SSE endpoint: N slow chunks, then [DONE].
    Tracks whether the consumer closed the connection mid-flight."""

    def __init__(self, chunks=6, pause=0.05):
        self.chunks = chunks
        self.pause = pause
        self.client_gone = False
        self.busy = True
        self.port = 0
        self._server: Optional[HTTPServer] = None
        self._thread: Optional[Thread] = None

    def start(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, format, *args):  # noqa: A002 - stdlib
                pass

            def do_POST(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    for index in range(outer.chunks):
                        self.wfile.write(
                            b'data: {"choices":[{"delta":{"content":'
                            b'"x"}}]}\n\n')
                        self.wfile.flush()
                        time.sleep(outer.pause)
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError,
                        ConnectionAbortedError):
                    outer.client_gone = True

            def finish(self):
                try:
                    super().finish()
                except (BrokenPipeError, ConnectionResetError,
                        ConnectionAbortedError):
                    outer.client_gone = True
                finally:
                    outer.busy = False

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = Thread(
            target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self):
        server = self._server
        thread = self._thread
        if server is None or thread is None:
            return
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
