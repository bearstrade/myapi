"""Last-seen — users.last_seen_at is written on /portal/*
requests, throttled to one write per 30s per user; /v1/stats/summary
answers users_online (5-minute window); /v1/users carries last_seen.

The column arrives with migration v5: on
the current tree it already exists, so tests run against it directly.
The graceful pre-v5 path is probed by dropping the column from a
scratched copy — the portal must keep serving with users_online=0
and last_seen=null, never a 500.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from api import router
from api.http import RawResponse, Request

PASSWORD = "correct-horse-8"


class LastSeenBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(conn.close)
        self.context = router.AppContext(
            db=conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False,
            session_secret="unit-test-session-secret")
        # the in-memory throttle stamps are PROCESS-global: clear them
        # so each test starts from a clean slate (isolation canon)
        from api.handlers import portal as portal_handler
        with portal_handler._last_seen_lock:
            portal_handler._last_seen_stamps.clear()
        if not self._has_column():
            # pre-016 tree (parallel wave not merged yet): create the
            # column the way v5 does — the 018 code only reads/writes
            with self.context.db:
                self.context.db.execute(
                    "ALTER TABLE users ADD COLUMN last_seen_at TEXT")

    def _has_column(self) -> bool:
        cols = {r[1] for r in self.context.db.execute(
            "PRAGMA table_info(users)")}
        return "last_seen_at" in cols

    def _age_stamp(self, user_id: str):
        """Push the in-memory throttle stamp of THIS user into the
        past so the next portal call is allowed to write again."""
        from api.handlers import portal as portal_handler
        with portal_handler._last_seen_lock:
            portal_handler._last_seen_stamps[user_id] -= (
                portal_handler.LAST_SEEN_WRITE_INTERVAL_S + 1)

    def _make_user(self, username):
        request = Request(method="POST", path="/v1/users",
                          raw_body=json.dumps({"username": username,
                                               "password": PASSWORD}),
                          query={}, headers={})
        status, payload = router.handle(request, self.context)
        self.assertEqual(status, 201, payload)
        return payload["data"]["id"]

    def _login(self, username):
        request = Request(method="POST", path="/portal/login",
                          raw_body=json.dumps({"username": username,
                                               "password": PASSWORD}),
                          query={}, headers={})
        status, payload = router.handle(request, self.context)
        self.assertEqual(status, 200)
        self.assertIsInstance(payload, RawResponse)
        return payload.headers["Set-Cookie"].split(";")[0]

    def _portal_get(self, path, cookie):
        request = Request(method="GET", path=path, query={},
                          headers={"cookie": cookie})
        return router.handle(request, self.context)

    def _summary(self):
        request = Request(method="GET", path="/v1/stats/summary",
                          query={}, headers={})
        return router.handle(request, self.context)

    def _users(self):
        request = Request(method="GET", path="/v1/users",
                          query={}, headers={})
        return router.handle(request, self.context)

    def _stored_last_seen(self, user_id):
        return self.context.db.execute(
            "SELECT last_seen_at FROM users WHERE id = ?",
            (user_id,)).fetchone()[0]


class LastSeenWriteTest(LastSeenBase):
    def test_portal_request_writes_last_seen(self):
        # column exists (v5 via setUp on older trees)
        self._make_user("alice")
        cookie = self._login("alice")
        self.assertIsNone(self._stored_last_seen_any())
        status, payload = self._portal_get("/portal/me", cookie)
        self.assertEqual(status, 200)
        stamp = self._stored_last_seen_any()
        self.assertIsNotNone(stamp)

    def test_throttled_once_per_30s(self):
        # column exists (v5 via setUp on older trees)
        self._make_user("alice")
        cookie = self._login("alice")
        self._portal_get("/portal/me", cookie)
        first = self._stored_last_seen_any()
        self.assertIsNotNone(first)
        # a burst of portal calls: the stamp must NOT change (the
        # in-memory throttle holds writes for 30s)
        for path in ("/portal/me", "/portal/keys", "/portal/usage",
                     "/portal/summary"):
            self._portal_get(path, cookie)
        second = self._stored_last_seen_any()
        self.assertEqual(first, second)

    def test_throttle_allows_new_write_after_window(self):
        user_id = self._make_user("alice")
        cookie = self._login("alice")
        self._portal_get("/portal/me", cookie)
        first = self._stored_last_seen_any()
        self.assertIsNotNone(first)
        # age THIS user's in-memory stamp past the window: the next
        # portal call writes a fresh timestamp (monotonic clock, no
        # sleep); now_utc is patched to a distinct literal so the new
        # value differs even within the same wall-clock second
        self._age_stamp(user_id)
        from storage import users as users_store
        original_now = users_store.now_utc
        users_store.now_utc = lambda: "2026-12-31T23:59:59Z"
        try:
            self._portal_get("/portal/me", cookie)
        finally:
            users_store.now_utc = original_now
        second = self._stored_last_seen_any()
        self.assertEqual(second, "2026-12-31T23:59:59Z")
        self.assertNotEqual(first, second)

    def test_users_online_counts_recent_only(self):
        # column exists (v5 via setUp on older trees)
        self._make_user("alice")
        self._make_user("bob")
        cookie_a = self._login("alice")
        cookie_b = self._login("bob")
        status, data = self._summary()
        self.assertEqual(status, 200)
        self.assertEqual(data["data"]["users_online"], 0)
        self._portal_get("/portal/me", cookie_a)
        status, data = self._summary()
        self.assertEqual(data["data"]["users_online"], 1)
        self._portal_get("/portal/me", cookie_b)
        status, data = self._summary()
        self.assertEqual(data["data"]["users_online"], 2)
        # alice goes stale (her stamp is aged past 5 minutes): only
        # bob remains online
        with self.context.db:
            self.context.db.execute(
                "UPDATE users SET last_seen_at = ? WHERE username = 'alice'",
                ("2020-01-01T00:00:00Z",))
        status, data = self._summary()
        self.assertEqual(data["data"]["users_online"], 1)

    def test_v1_users_carries_last_seen(self):
        # column exists (v5 via setUp on older trees)
        self._make_user("alice")
        cookie = self._login("alice")
        self._portal_get("/portal/me", cookie)
        status, payload = self._users()
        self.assertEqual(status, 200)
        items = payload["data"]["items"]
        self.assertEqual(len(items), 1)
        self.assertIsNotNone(items[0]["last_seen"])
        self.assertTrue(items[0]["last_seen"].startswith("20"))

    # ── helpers ─────────────────────────────────────────────────────
    def _stored_last_seen_any(self):
        row = self.context.db.execute(
            "SELECT last_seen_at FROM users LIMIT 1").fetchone()
        return row[0] if row else None


class LastSeenGracefulTest(LastSeenBase):
    """A database WITHOUT the column (pre-v5 shape): everything still
    answers. On the current tree v5 creates the column, so the probe
    rebuilds the users table without it first (SQLite cannot DROP a
    column portably across versions)."""

    def _strip_column(self):
        with self.context.db:
            self.context.db.execute("ALTER TABLE users RENAME TO users_v5")
            self.context.db.execute("""
                CREATE TABLE users (
                    id            TEXT PRIMARY KEY,
                    username      TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    display_name  TEXT,
                    status        TEXT NOT NULL DEFAULT 'active'
                                  CHECK (status IN ('active', 'disabled')),
                    created_at    TEXT NOT NULL,
                    disabled_at   TEXT
                )""")
            self.context.db.execute(
                "INSERT INTO users SELECT id, username, password_hash,"
                " display_name, status, created_at, disabled_at"
                " FROM users_v5")
            self.context.db.execute("DROP TABLE users_v5")
        # forget the handler's cached column check (users.py caches
        # the PRAGMA result on the shared context per process); False
        # (not None) would survive the getattr default
        self.context._users_last_seen_column = None
        del self.context._users_last_seen_column

    def test_portal_works_and_online_is_zero(self):
        self._make_user("alice")
        self._strip_column()
        cookie = self._login("alice")
        status, payload = self._portal_get("/portal/me", cookie)
        self.assertEqual(status, 200)
        status, data = self._summary()
        self.assertEqual(status, 200)
        self.assertEqual(data["data"]["users_online"], 0)
        status, payload = self._users()
        self.assertEqual(status, 200)
        items = payload["data"]["items"]
        self.assertEqual(len(items), 1)
        self.assertIsNone(items[0]["last_seen"])


if __name__ == "__main__":
    unittest.main()
