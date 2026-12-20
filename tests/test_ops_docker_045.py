"""Docker-aware operations — deploy_mode / upgrade_supported
in GET /v1/ops/version and the honest 409 upgrade_unsupported_docker
from POST /v1/ops/upgrade.

Every environment probe is pinned explicitly, so the suite is
hermetic on a bare host AND inside a Docker container: MYAPI_DEPLOY_MODE
and MYAPI_IN_DOCKER are controlled per test (restored by the shared
OpsTestBase cleanup) and the /.dockerenv marker is faked through
services.ops._dockerenv_present — the real container state of the
machine running the tests never leaks into a verdict.
"""

import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from services import ops as ops_service
from test_ops import OpsTestBase


def _set_mode(mode: str) -> None:
    """Pin MYAPI_DEPLOY_MODE for the current test (OpsTestBase restores
    the pre-test environment in cleanup)."""
    os.environ["MYAPI_DEPLOY_MODE"] = mode


def _fake_dockerenv(test: unittest.TestCase, present: bool) -> None:
    """Swap the /.dockerenv probe for the duration of one test."""
    was = ops_service._dockerenv_present
    ops_service._dockerenv_present = lambda: present
    test.addCleanup(setattr, ops_service, "_dockerenv_present", was)


class DeployModeTest(unittest.TestCase):
    """Pure detection rules (no HTTP, no DB)."""

    def setUp(self):
        self._saved = {}
        for key in ("MYAPI_DEPLOY_MODE", "MYAPI_IN_DOCKER"):
            self._saved[key] = os.environ.pop(key, None)
        self.addCleanup(self._restore)
        _fake_dockerenv(self, False)

    def _restore(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_explicit_env_wins_over_everything(self):
        os.environ["MYAPI_DEPLOY_MODE"] = "docker"
        os.environ["MYAPI_IN_DOCKER"] = "0"
        _fake_dockerenv(self, False)
        self.assertEqual(ops_service.deploy_mode(), "docker")

        _fake_dockerenv(self, True)
        os.environ["MYAPI_DEPLOY_MODE"] = "host"
        self.assertEqual(ops_service.deploy_mode(), "host")

    def test_explicit_env_is_normalized(self):
        os.environ["MYAPI_DEPLOY_MODE"] = " Docker "
        self.assertEqual(ops_service.deploy_mode(), "docker")
        os.environ["MYAPI_DEPLOY_MODE"] = "HOST"
        self.assertEqual(ops_service.deploy_mode(), "host")
        os.environ["MYAPI_DEPLOY_MODE"] = "chroot"  # not a known value
        os.environ["MYAPI_IN_DOCKER"] = "0"
        _fake_dockerenv(self, False)
        self.assertEqual(ops_service.deploy_mode(), "host")

    def test_in_docker_env_means_docker(self):
        os.environ["MYAPI_IN_DOCKER"] = "1"
        self.assertEqual(ops_service.deploy_mode(), "docker")
        os.environ["MYAPI_IN_DOCKER"] = "0"
        self.assertEqual(ops_service.deploy_mode(), "host")

    def test_dockerenv_marker_means_docker(self):
        _fake_dockerenv(self, True)
        self.assertEqual(ops_service.deploy_mode(), "docker")
        _fake_dockerenv(self, False)
        self.assertEqual(ops_service.deploy_mode(), "host")

    def test_upgrade_supported_matches_mode(self):
        os.environ["MYAPI_DEPLOY_MODE"] = "docker"
        self.assertFalse(ops_service.upgrade_supported())
        os.environ["MYAPI_DEPLOY_MODE"] = "host"
        self.assertTrue(ops_service.upgrade_supported())


class VersionDockerTest(OpsTestBase):
    """GET /v1/ops/version carries the deploy fields; classic fields
    keep their meaning. The git stub comes from
    OpsTestBase.setUp (ls-remote → v0.5.1, describe → v0.2.0)."""

    def test_docker_mode_reports_docker_and_unsupported(self):
        _set_mode("docker")
        status, payload = self.call("GET", "/v1/ops/version")
        self.assertEqual(status, 200)
        data = payload["data"]
        self.assertEqual(data["deploy_mode"], "docker")
        self.assertFalse(data["upgrade_supported"])
        # the classic contract stays intact
        self.assertEqual(data["current"], "v0.5.0")
        self.assertEqual(data["latest"], "v0.5.1")
        self.assertFalse(data["up_to_date"])
        self.assertFalse(data["restart_required"])

    def test_host_mode_reports_host_and_supported(self):
        _set_mode("host")
        _status, payload = self.call("GET", "/v1/ops/version")
        data = payload["data"]
        self.assertEqual(data["deploy_mode"], "host")
        self.assertTrue(data["upgrade_supported"])


class UpgradeDockerTest(OpsTestBase):
    """POST /v1/ops/upgrade: 409 + hint in Docker, untouched 202 on
    host; the service layer refuses to start anything in Docker."""

    def _wait_state(self, wanted: str, timeout: float = 5.0) -> dict:
        deadline = time.monotonic() + timeout
        data: dict = {}
        while time.monotonic() < deadline:
            _status, payload = self.call("GET", "/v1/ops/upgrade/status")
            data = payload["data"]
            if data["state"] == wanted:
                break
            time.sleep(0.02)
        return data

    def test_upgrade_in_docker_is_409_with_hint_and_idle(self):
        _set_mode("docker")
        status, payload = self.call("POST", "/v1/ops/upgrade", {})
        self.assertEqual(status, 409)
        error = payload["error"]
        self.assertEqual(error["code"], "upgrade_unsupported_docker")
        self.assertIn("git pull && docker compose up -d --build",
                      error["details"]["hint"])
        _status, payload = self.call("GET", "/v1/ops/upgrade/status")
        self.assertEqual(payload["data"]["state"], "idle")  # never started

    def test_upgrade_service_layer_refuses_in_docker(self):
        _set_mode("docker")
        self.assertFalse(ops_service.start_upgrade())
        _status, payload = self.call("GET", "/v1/ops/upgrade/status")
        self.assertEqual(payload["data"]["state"], "idle")

    def test_upgrade_on_host_still_starts_and_completes(self):
        _set_mode("host")
        status, payload = self.call("POST", "/v1/ops/upgrade", {})
        self.assertEqual(status, 202)
        self.assertTrue(payload["data"]["started"])
        data = self._wait_state("done")
        self.assertEqual(data["target"], "v0.5.1")


if __name__ == "__main__":
    unittest.main()
