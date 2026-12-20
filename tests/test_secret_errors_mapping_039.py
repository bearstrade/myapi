"""One mapping of the two provider-secret vault errors.

The mapping of SecretsKeyMissing / SecretIntegrityError used to be
written three ways (two hand-written `except` branches in proxy.py and
portal.py, two private helpers in providers.py). Before this task NO
test checked the NAMES of the log events — losing the proxy/portal
events kept the whole suite green. These tests pin the whole behavior
baseline of all 5 points x 2 states:

- HTTP status, error.code and the FULL error message text;
- the log_event names, EXPLICITLY: proxy and playground emit exactly
  one event (upstream.secrets_key_missing / upstream.secret_integrity_error,
  entity "provider", id = provider.id); the three admin provider
  endpoints emit NONE (their log never changed — log_warning only);
- the number of log_warning lines (exactly one per call);
- the secret VALUE is absent from the answer body and from the log;
- the module itself: emit_event=False writes no event, emit_event=True
  writes exactly one.

Two traps the task names :
- the helper must NOT live in api/http.py (import cycle through
  services.secrets) — pinned by the leaf-module test below;
- the playground rate gate is 1 request / 5 s PER USER, in memory: the
  two portal states are driven through TWO DIFFERENT USERS, otherwise
  the second answer is 429 playground_rate_limited instead of the
  secret error.
"""

import json
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import cast

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from api import errors as errors_module
from api import router
from api.http import ApiError, RawResponse, Request
from services import secrets as secrets_service
from storage import keys as keys_store
from storage import providers as providers_store

KEY_HEX = "ab" * 32  # the vault key the stored secret is encrypted under
KEY_HEX_OTHER = "cd" * 32  # a DIFFERENT vault key -> integrity branch
SECRET_ENV = "MYAPI_PROVIDER__TEST_039"
SECRET_VALUE = "sk-test-039-vault-stored-secret"  # fake, test-only
MODEL = "m039"
PROVIDER_NAME = "base039"
PASSWORD = "mapping-pass-039"
# nothing listens here; resolve() raises BEFORE any upstream call, so
# the endpoint is never reached (asserted below through the codes)
DEAD_UPSTREAM = "http://127.0.0.1:1/v1"

EVENT_KEY_MISSING = "upstream.secrets_key_missing"
EVENT_INTEGRITY = "upstream.secret_integrity_error"

# The behavior baseline, one entry per (point, state): status, error.code,
# the full message, the log_event names (sorted), the log_warning count.
# The texts are the wire canon of the three contours
# (the acceptance baseline reads the very same facts).
BASELINE = {
    "key_missing": {
        "status": 503,
        "code": "secrets_key_missing",
        "message": "provider secrets key is not configured: %s"
                   % secrets_service.ENV_KEY,
        "log_warning": 1,
    },
    "integrity": {
        "status": 500,
        "code": "secret_integrity_error",
        "message": "stored secret for provider %s is corrupted or was "
                   "encrypted under a different %s; re-enter the secret "
                   "to fix" % (PROVIDER_NAME, secrets_service.ENV_KEY),
        "log_warning": 1,
    },
}
WITH_EVENT = {  # the proxy and the playground: exactly one event
    "key_missing": [EVENT_KEY_MISSING],
    "integrity": [EVENT_INTEGRITY],
}
WITHOUT_EVENT = {"key_missing": [], "integrity": []}  # admin endpoints

STATES = ("key_missing", "integrity")


def _call(context, method, path, body=None, headers=None):
    raw = json.dumps(body) if body is not None else ""
    request = Request(method=method, path=path, raw_body=raw,
                      query={},
                      headers={k.lower(): v
                               for k, v in (headers or {}).items()})
    return router.handle(request, context)


class _LogCapture(logging.Handler):
    """Records every project log line: (level, text) in emission order."""

    def __init__(self):
        logging.Handler.__init__(self)
        self.records = []

    def emit(self, record):
        self.records.append((record.levelno, record.getMessage()))

    @property
    def events(self):
        """The full `event …` lines, in order (name AND payload)."""
        return [text for level, text in self.records
                if text.startswith("event ")]

    @property
    def event_names(self):
        return [text.split("action=", 1)[1].split(" ", 1)[0]
                for text in self.events]

    @property
    def warnings(self):
        return [text for level, text in self.records
                if level >= logging.WARNING]

    @property
    def text(self):
        return "\n".join(text for _level, text in self.records)


class _MappingFixture(unittest.TestCase):
    """A stored (encrypted) provider secret + a proxy key + portal
    users. setUp encrypts under KEY_HEX; a test then switches the vault
    key to trigger one of the two states."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(conn.close)
        self.context = router.AppContext(
            db=conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=0, env_name="test", debug=False,
            session_secret="unit-test-session-secret")

        self._saved_key = os.environ.get(secrets_service.ENV_KEY)
        self._saved_env = os.environ.get(SECRET_ENV)
        os.environ[secrets_service.ENV_KEY] = KEY_HEX
        os.environ.pop(SECRET_ENV, None)
        self.addCleanup(self._restore_env)

        self.provider = providers_store.create_provider(
            conn, PROVIDER_NAME, DEAD_UPSTREAM, models=[MODEL],
            secret_env=SECRET_ENV,
            secret_enc=secrets_service.encrypt(SECRET_VALUE))
        _key_row, plaintext = keys_store.create_key(conn, label="k039")
        self.auth = {"Authorization": "Bearer " + plaintext}

    def _restore_env(self):
        for name, value in ((secrets_service.ENV_KEY, self._saved_key),
                            (SECRET_ENV, self._saved_env)):
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def _set_state(self, state):
        """key_missing: the vault key is gone; integrity: another key."""
        if state == "key_missing":
            os.environ.pop(secrets_service.ENV_KEY, None)
        else:
            os.environ[secrets_service.ENV_KEY] = KEY_HEX_OTHER

    def _portal_user(self, username):
        """A portal user with an active key for MODEL -> session cookie.
        ONE USER PER CALL: the playground rate gate is per user."""
        status, payload = _call(self.context, "POST", "/v1/users",
                                {"username": username, "password": PASSWORD})
        self.assertEqual(status, 201, payload)
        user_id = payload["data"]["id"]
        status, payload = _call(self.context, "POST", "/v1/keys",
                                {"label": "uk-" + username,
                                 "models": [MODEL], "user_id": user_id})
        self.assertEqual(status, 201, payload)
        login = _call(self.context, "POST", "/portal/login",
                      {"username": username, "password": PASSWORD})[1]
        # router.handle is annotated `-> Tuple[int, dict]` although the
        # login answers a RawResponse (Set-Cookie) — cast, not narrow
        login_answer = cast(RawResponse, login)
        return {"Cookie": login_answer.headers["Set-Cookie"].split(";")[0]}

    def _probe(self, state, point):
        """Runs ONE request of `point` under `state`, capturing the log.
        Returns (status, payload, capture)."""
        self._set_state(state)
        pid = self.provider.id
        if point == "portal":
            headers = self._portal_user("u039-%s-%s" % (point, state))
            method, path, body = "POST", "/portal/playground", {
                "model": MODEL, "prompt": "hi"}
        elif point == "proxy":
            headers = self.auth
            method, path, body = "POST", "/v1/chat/completions", {
                "model": MODEL, "messages": [{"role": "user",
                                              "content": "hi"}]}
        elif point == "providers.test":
            headers = None
            method, path, body = "POST", "/v1/providers/%s/test" % pid, {}
        elif point == "providers.sync":
            headers = None
            method, path, body = "POST", (
                "/v1/providers/%s/sync-models" % pid), {}
        elif point == "providers.preview":
            headers = None
            method, path, body = "POST", "/v1/providers/models-preview", {
                "base_url": DEAD_UPSTREAM, "provider_id": pid}
        else:
            raise AssertionError("unknown point %r" % point)
        capture = _LogCapture()
        logger = logging.getLogger("myapi")
        logger.addHandler(capture)
        previous_level = logger.level
        logger.setLevel(logging.INFO)
        try:
            status, payload = _call(self.context, method, path, body,
                                    headers)
        finally:
            logger.removeHandler(capture)
            logger.setLevel(previous_level)
        return status, payload, capture


class MappingBaselineTest(_MappingFixture):
    """5 points x 2 states: the whole behavior baseline, events included."""

    POINTS = ("proxy", "portal", "providers.test", "providers.sync",
              "providers.preview")

    def _assert_baseline(self, state, point, status, payload, capture):
        expected = BASELINE[state]
        # the answer: status, code and the FULL message
        self.assertEqual(status, expected["status"], payload)
        self.assertEqual(payload["error"]["code"], expected["code"],
                         payload)
        self.assertEqual(payload["error"]["message"], expected["message"],
                         payload)
        # the log: exactly one warning, and the secret value nowhere
        self.assertEqual(len(capture.warnings), expected["log_warning"],
                         capture.warnings)
        self.assertNotIn(SECRET_VALUE, capture.text)
        self.assertNotIn(SECRET_VALUE, json.dumps(payload))
        # the events: WITH the event for proxy/portal, WITHOUT for the
        # admin endpoints — the difference the refactor must keep
        events = WITH_EVENT if point in ("proxy", "portal") \
            else WITHOUT_EVENT
        self.assertEqual(capture.event_names, events[state],
                         capture.events)

    def test_proxy_key_missing(self):
        status, payload, capture = self._probe("key_missing", "proxy")
        self._assert_baseline("key_missing", "proxy", status, payload,
                              capture)

    def test_proxy_integrity(self):
        status, payload, capture = self._probe("integrity", "proxy")
        self._assert_baseline("integrity", "proxy", status, payload,
                              capture)

    def test_portal_key_missing(self):
        status, payload, capture = self._probe("key_missing", "portal")
        self._assert_baseline("key_missing", "portal", status, payload,
                              capture)

    def test_portal_integrity(self):
        # a SECOND user drives the second state: the playground rate
        # gate (1 request / 5 s per user) would otherwise answer 429
        status, payload, capture = self._probe("integrity", "portal")
        self._assert_baseline("integrity", "portal", status, payload,
                              capture)

    def test_providers_test_key_missing(self):
        status, payload, capture = self._probe("key_missing",
                                               "providers.test")
        self._assert_baseline("key_missing", "providers.test", status,
                              payload, capture)

    def test_providers_test_integrity(self):
        status, payload, capture = self._probe("integrity",
                                               "providers.test")
        self._assert_baseline("integrity", "providers.test", status,
                              payload, capture)

    def test_providers_sync_key_missing(self):
        status, payload, capture = self._probe("key_missing",
                                               "providers.sync")
        self._assert_baseline("key_missing", "providers.sync", status,
                              payload, capture)

    def test_providers_sync_integrity(self):
        status, payload, capture = self._probe("integrity",
                                               "providers.sync")
        self._assert_baseline("integrity", "providers.sync", status,
                              payload, capture)

    def test_providers_preview_key_missing(self):
        status, payload, capture = self._probe("key_missing",
                                               "providers.preview")
        self._assert_baseline("key_missing", "providers.preview", status,
                              payload, capture)

    def test_providers_preview_integrity(self):
        status, payload, capture = self._probe("integrity",
                                               "providers.preview")
        self._assert_baseline("integrity", "providers.preview", status,
                              payload, capture)

    # ── the event line itself: entity + id, not only the name ────────

    def test_event_carries_provider_entity_and_id(self):
        for point in ("proxy", "portal"):
            for state in STATES:
                with self.subTest(point=point, state=state):
                    _status, _payload, capture = self._probe(state, point)
                    self.assertEqual(len(capture.events), 1, capture.events)
                    line = capture.events[0]
                    self.assertIn("entity=provider", line)
                    self.assertIn("id=%s " % self.provider.id, line)

    def test_two_portal_states_two_users_both_answer_secret_error(self):
        """The trap itself: with two DIFFERENT users both calls reach the
        secret error; the same user twice would hit the rate gate."""
        first = self._probe("key_missing", "portal")
        second = self._probe("integrity", "portal")
        self.assertEqual(first[1]["error"]["code"], "secrets_key_missing")
        self.assertEqual(second[1]["error"]["code"],
                         "secret_integrity_error")


class ErrorsModuleTest(unittest.TestCase):
    """api/errors.py on its own: the emit_event switch and its shape."""

    def _capture(self, function):
        capture = _LogCapture()
        logger = logging.getLogger("myapi")
        logger.addHandler(capture)
        previous_level = logger.level
        logger.setLevel(logging.INFO)
        try:
            result = function()
        finally:
            logger.removeHandler(capture)
            logger.setLevel(previous_level)
        return result, capture

    def _provider(self):
        return providers_store.Provider(
            id="p039abcdef", name=PROVIDER_NAME, base_url=DEAD_UPSTREAM,
            models=[MODEL], enabled=1, secret_env=SECRET_ENV,
            created_at="2026-11-23T00:00:00Z")

    def test_secrets_key_error_emits_exactly_one_event_by_default(self):
        exc = secrets_service.SecretsKeyMissing("x is not set")
        error, capture = self._capture(
            lambda: errors_module.secrets_key_error(exc, self._provider()))
        self.assertIsInstance(error, ApiError)
        self.assertEqual(capture.event_names, [EVENT_KEY_MISSING])
        self.assertEqual(len(capture.warnings), 1)

    def test_secrets_key_error_emit_event_false_writes_no_event(self):
        exc = secrets_service.SecretsKeyMissing("x is not set")
        error, capture = self._capture(
            lambda: errors_module.secrets_key_error(
                exc, self._provider(), emit_event=False))
        self.assertIsInstance(error, ApiError)
        self.assertEqual(capture.events, [])
        self.assertEqual(len(capture.warnings), 1)  # the warning stays

    def test_secret_integrity_error_emits_exactly_one_event_by_default(self):
        exc = secrets_service.SecretIntegrityError("tag mismatch")
        error, capture = self._capture(
            lambda: errors_module.secret_integrity_error(
                self._provider(), exc))
        self.assertIsInstance(error, ApiError)
        self.assertEqual(capture.event_names, [EVENT_INTEGRITY])
        self.assertEqual(len(capture.warnings), 1)

    def test_secret_integrity_error_emit_event_false_writes_no_event(self):
        exc = secrets_service.SecretIntegrityError("tag mismatch")
        error, capture = self._capture(
            lambda: errors_module.secret_integrity_error(
                self._provider(), exc, emit_event=False))
        self.assertIsInstance(error, ApiError)
        self.assertEqual(capture.events, [])
        self.assertEqual(len(capture.warnings), 1)

    def test_warning_precedes_the_event(self):
        """The historical order of the side effects is kept: the warning
        is logged first, then the event (the log line order a reader of
        the server log relies on)."""
        exc = secrets_service.SecretsKeyMissing("x is not set")
        _error, capture = self._capture(
            lambda: errors_module.secrets_key_error(exc, self._provider()))
        self.assertEqual(capture.event_names, [EVENT_KEY_MISSING])
        self.assertEqual(capture.warnings,
                         ["secrets key problem: x is not set"])
        levels = [level for level, _text in capture.records]
        self.assertEqual(levels, [logging.WARNING, logging.INFO])

    def test_the_two_answers_match_the_wire_canon(self):
        provider = self._provider()
        key_error = errors_module.secrets_key_error(
            secrets_service.SecretsKeyMissing("x"), provider,
            emit_event=False)
        integrity_error = errors_module.secret_integrity_error(
            provider, secrets_service.SecretIntegrityError("y"),
            emit_event=False)
        self.assertEqual(
            (key_error.http_status, key_error.code,
             key_error.message),
            (503, "secrets_key_missing",
             "provider secrets key is not configured: %s"
             % secrets_service.ENV_KEY))
        self.assertEqual(
            (integrity_error.http_status, integrity_error.code,
             integrity_error.message),
            (500, "secret_integrity_error",
             "stored secret for provider %s is corrupted or was "
             "encrypted under a different %s; re-enter the secret to "
             "fix" % (PROVIDER_NAME, secrets_service.ENV_KEY)))

    def test_module_is_a_leaf_and_not_in_http(self):
        """Trap 1: the helper lives in its own module; api/http.py stays
        free of project imports (pulling services.secrets into it
        closes an import cycle through services.secrets)."""
        self.assertTrue(hasattr(errors_module, "secrets_key_error"))
        self.assertTrue(hasattr(errors_module, "secret_integrity_error"))
        import api.http as http_module
        self.assertFalse(hasattr(http_module, "secrets_key_error"))
        self.assertFalse(hasattr(http_module, "secret_integrity_error"))
        source = Path(http_module.__file__).read_text(encoding="utf-8")
        self.assertNotIn("services.secrets", source)
        self.assertNotIn("from services", source)
        self.assertNotIn("import services", source)


if __name__ == "__main__":
    unittest.main()
