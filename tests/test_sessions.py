"""Session tokens — HMAC sign/verify, expiry, tamper,
cookie header plumbing."""

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services import sessions

SECRET = "unit-test-secret"


class SessionTokenTest(unittest.TestCase):
    def test_sign_verify_roundtrip(self):
        token = sessions.sign("user-1", SECRET)
        self.assertEqual(sessions.verify(token, SECRET), "user-1")

    def test_wrong_secret_is_rejected(self):
        token = sessions.sign("user-1", SECRET)
        self.assertIsNone(sessions.verify(token, "another-secret-xx"))

    def test_expired_token_is_rejected(self):
        token = sessions.sign("user-1", SECRET, ttl_seconds=-10)
        self.assertIsNone(sessions.verify(token, SECRET))
        # boundary: exactly at exp it is already expired
        token = sessions.sign("user-1", SECRET, ttl_seconds=0)
        self.assertIsNone(sessions.verify(token, SECRET))

    def test_custom_now_is_honored(self):
        token = sessions.sign("user-1", SECRET, ttl_seconds=60, now=1000.0)
        self.assertEqual(sessions.verify(token, SECRET, now=1000.0), "user-1")
        self.assertEqual(sessions.verify(token, SECRET, now=1059.0), "user-1")
        self.assertIsNone(sessions.verify(token, SECRET, now=1060.0))

    def test_tampered_and_malformed_tokens_are_rejected(self):
        token = sessions.sign("user-1", SECRET)
        # Tamper the LAST signature char to the OPPOSITE hex digit: the old
        # `token[:-2] + "ff"` was a no-op whenever the real signature
        # already ended in "ff" (~1 run in 256) and the test failed as a
        # time-dependent flake (token bytes depend only on uid + exp in
        # whole seconds, so the outcome was decided by the wall clock).
        body, _, signature = token.rpartition(".")
        flipped = ("0" if signature[-1] != "0" else "1")
        tampered = body + "." + signature[:-1] + flipped
        self.assertNotEqual(tampered, token)      # the tamper is real
        self.assertIsNone(sessions.verify(tampered, SECRET))
        self.assertIsNone(sessions.verify(token.replace(".", "-", 1), SECRET))
        for bad in ("", "no-dot", ".dot-only", "body-only.", "a.b.c.d"):
            with self.subTest(token=bad):
                self.assertIsNone(sessions.verify(bad, SECRET))

    def test_token_carries_no_plaintext_secrets(self):
        token = sessions.sign("user-1", SECRET)
        self.assertNotIn(SECRET, token)
        self.assertNotIn("user-1", token)  # payload is base64url, uid is id


class SessionCookieTest(unittest.TestCase):
    def test_cookie_value_flags(self):
        value = sessions.cookie_value("tok-1")
        self.assertTrue(value.startswith("myapi_session=tok-1"))
        self.assertIn("HttpOnly", value)
        self.assertIn("SameSite=Strict", value)
        self.assertIn("Path=/", value)
        self.assertIn("Max-Age=%d" % sessions.SESSION_TTL_SECONDS, value)

    def test_clear_cookie_expires(self):
        value = sessions.clear_cookie_value()
        self.assertIn("myapi_session=;", value)
        self.assertIn("Max-Age=0", value)
        self.assertIn("HttpOnly", value)
        self.assertIn("SameSite=Strict", value)

    def test_token_from_cookie_header(self):
        header = ("other=1; myapi_session=tok-abc; extra=2")
        self.assertEqual(sessions.token_from_cookie_header(header), "tok-abc")
        self.assertEqual(sessions.token_from_cookie_header(
            "myapi_session=tok-xyz"), "tok-xyz")
        self.assertEqual(sessions.token_from_cookie_header(""), "")
        self.assertEqual(sessions.token_from_cookie_header("a=1; b=2"), "")


if __name__ == "__main__":
    unittest.main()
