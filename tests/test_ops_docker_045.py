"""Docker-aware operations — deploy_mode / upgrade_supported /
the version upgrade block and the Docker upgrade contract: an in-place
upgrade runs on a clean infra diff (202 → done, exactly like a host),
infra changes refuse with 409 upgrade_needs_rebuild + infra_files,
a missing .git repo refuses with 409 upgrade_unsupported_docker, and a
double start stays 409 upgrade_busy.

Every environment probe is pinned explicitly, so the suite is
hermetic on a bare host AND inside a Docker container: MYAPI_DEPLOY_MODE
and MYAPI_IN_DOCKER are controlled per test (restored by the shared
OpsTestBase cleanup) and the /.dockerenv marker is faked through
services.ops._dockerenv_present — the real container state of the
machine running the tests never leaks into a verdict.
"""

import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import config
from services import ops as ops_service
from test_ops import (_STUB_GIT_INFRA, _STUB_GIT_OFFLINE,
                      _STUB_GIT_SLOW_WORK, _STUB_GIT_UNKNOWN_TARGET,
                      OpsTestBase, _write_stub)


def _set_mode(mode: str) -> None:
    """Pin MYAPI_DEPLOY_MODE for the current test (OpsTestBase restores
    the pre-test environment in cleanup)."""
    os.environ["MYAPI_DEPLOY_MODE"] = mode


def _fake_dockerenv(test: unittest.TestCase, present: bool) -> None:
    """Swap the /.dockerenv probe for the duration of one test."""
    was = ops_service._dockerenv_present
    ops_service._dockerenv_present = lambda: present
    test.addCleanup(setattr, ops_service, "_dockerenv_present", was)


def _hide_git_repo(test: unittest.TestCase) -> None:
    """Point config.PROJECT_ROOT at an empty dir (no .git) — the
    'image without a repository' scenario, hermetic on any host."""
    saved = config.PROJECT_ROOT
    empty = Path(tempfile.mkdtemp(prefix="myapi-no-git-"))
    config.PROJECT_ROOT = empty
    test.addCleanup(setattr, config, "PROJECT_ROOT", saved)
    test.addCleanup(shutil.rmtree, empty, True)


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

    def test_upgrade_supported_needs_git_repo_not_mode(self):
        # both modes support the in-place upgrade when a .git repo
        # backs the install (a Docker image ships one on purpose)
        os.environ["MYAPI_DEPLOY_MODE"] = "docker"
        self.assertTrue(ops_service.upgrade_supported())
        os.environ["MYAPI_DEPLOY_MODE"] = "host"
        self.assertTrue(ops_service.upgrade_supported())
        # without .git neither mode can upgrade in place
        _hide_git_repo(self)
        self.assertFalse(ops_service.upgrade_supported())


class VersionDockerTest(OpsTestBase):
    """GET /v1/ops/version in Docker carries the deploy fields AND the
    upgrade block {supported, infra_changed, infra_files, reason};
    classic fields keep their meaning. The git stub comes from
    OpsTestBase.setUp (ls-remote → v0.5.3, describe → v0.2.0)."""

    def test_docker_mode_reports_supported_and_clean_upgrade_block(self):
        _set_mode("docker")
        status, payload = self.call("GET", "/v1/ops/version")
        self.assertEqual(status, 200)
        data = payload["data"]
        self.assertEqual(data["deploy_mode"], "docker")
        self.assertTrue(data["upgrade_supported"])  # the image ships .git
        self.assertEqual(data["upgrade"],
                         {"supported": True, "infra_changed": False,
                          "infra_files": [], "reason": "ok"})
        # the classic contract stays intact
        self.assertEqual(data["current"], "v0.5.2")
        self.assertEqual(data["latest"], "v0.5.3")
        self.assertFalse(data["up_to_date"])
        self.assertFalse(data["restart_required"])

    def test_docker_mode_reports_infra_changed_with_files(self):
        _set_mode("docker")
        os.environ["MYAPI_GIT_BIN"] = str(_write_stub(_STUB_GIT_INFRA))
        _status, payload = self.call("GET", "/v1/ops/version")
        data = payload["data"]
        self.assertTrue(data["upgrade"]["infra_changed"])
        self.assertEqual(data["upgrade"]["reason"], "infra_changed")
        self.assertEqual(data["upgrade"]["infra_files"],
                         ["Dockerfile", "deploy/ssl/nginx.conf"])
        self.assertTrue(data["upgrade"]["supported"])

    def test_docker_offline_reports_offline_reason(self):
        _set_mode("docker")
        os.environ["MYAPI_GIT_BIN"] = str(_write_stub(_STUB_GIT_OFFLINE))
        _status, payload = self.call("GET", "/v1/ops/version")
        data = payload["data"]
        self.assertIsNone(data["latest"])
        self.assertIsNone(data["up_to_date"])
        self.assertEqual(data["upgrade"],
                         {"supported": True, "infra_changed": False,
                          "infra_files": [], "reason": "offline"})

    def test_docker_unknown_target_when_tag_not_known_locally(self):
        _set_mode("docker")
        os.environ["MYAPI_GIT_BIN"] = str(
            _write_stub(_STUB_GIT_UNKNOWN_TARGET))
        _status, payload = self.call("GET", "/v1/ops/version")
        data = payload["data"]
        self.assertEqual(data["latest"], "v0.5.3")
        self.assertEqual(data["upgrade"],
                         {"supported": True, "infra_changed": False,
                          "infra_files": [], "reason": "unknown_target"})

    def test_docker_no_git_reports_unsupported(self):
        _set_mode("docker")
        _hide_git_repo(self)
        _status, payload = self.call("GET", "/v1/ops/version")
        data = payload["data"]
        self.assertFalse(data["upgrade_supported"])
        self.assertEqual(data["upgrade"],
                         {"supported": False, "infra_changed": False,
                          "infra_files": [], "reason": "no_git"})

    def test_host_mode_reports_host_without_upgrade_block(self):
        _set_mode("host")
        _status, payload = self.call("GET", "/v1/ops/version")
        data = payload["data"]
        self.assertEqual(data["deploy_mode"], "host")
        self.assertTrue(data["upgrade_supported"])
        self.assertNotIn("upgrade", data)  # host payload shape unchanged


class UpgradeDockerTest(OpsTestBase):
    """POST /v1/ops/upgrade — the Docker contract: clean infra diff →
    202 and the state machine completes (target tag reached); infra
    changes → 409 upgrade_needs_rebuild with the file list and the
    rebuild command; no .git → 409 upgrade_unsupported_docker; a
    double start stays 409 upgrade_busy."""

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

    def test_upgrade_in_docker_runs_on_clean_diff(self):
        _set_mode("docker")
        status, payload = self.call("POST", "/v1/ops/upgrade", {})
        self.assertEqual(status, 202)
        self.assertTrue(payload["data"]["started"])
        data = self._wait_state("done")
        self.assertEqual(data["target"], "v0.5.3")

    def test_upgrade_in_docker_is_409_needs_rebuild_on_infra_change(self):
        _set_mode("docker")
        os.environ["MYAPI_GIT_BIN"] = str(_write_stub(_STUB_GIT_INFRA))
        status, payload = self.call("POST", "/v1/ops/upgrade", {})
        self.assertEqual(status, 409)
        error = payload["error"]
        self.assertEqual(error["code"], "upgrade_needs_rebuild")
        self.assertEqual(error["details"]["infra_files"],
                         ["Dockerfile", "deploy/ssl/nginx.conf"])
        self.assertEqual(error["details"]["rebuild_command"],
                         ops_service.REBUILD_COMMAND)
        _status, payload = self.call("GET", "/v1/ops/upgrade/status")
        self.assertEqual(payload["data"]["state"], "idle")  # never started

    def test_upgrade_without_git_repo_is_409_unsupported(self):
        _set_mode("docker")
        _hide_git_repo(self)
        status, payload = self.call("POST", "/v1/ops/upgrade", {})
        self.assertEqual(status, 409)
        error = payload["error"]
        self.assertEqual(error["code"], "upgrade_unsupported_docker")
        self.assertEqual(error["details"]["rebuild_command"],
                         ops_service.REBUILD_COMMAND)
        _status, payload = self.call("GET", "/v1/ops/upgrade/status")
        self.assertEqual(payload["data"]["state"], "idle")  # never started

    def test_upgrade_service_layer_refuses_without_git(self):
        _set_mode("docker")
        _hide_git_repo(self)
        self.assertFalse(ops_service.start_upgrade())
        _status, payload = self.call("GET", "/v1/ops/upgrade/status")
        self.assertEqual(payload["data"]["state"], "idle")

    def test_second_upgrade_in_docker_while_running_is_409_busy(self):
        _set_mode("docker")
        os.environ["MYAPI_GIT_BIN"] = str(_write_stub(_STUB_GIT_SLOW_WORK))
        os.environ.pop("MYAPI_UPGRADE_DRY_RUN")
        status, _payload = self.call("POST", "/v1/ops/upgrade", {})
        self.assertEqual(status, 202)  # clean plan → the upgrade starts
        status, payload = self.call("POST", "/v1/ops/upgrade", {})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "upgrade_busy")
        data = self._wait_state("done", timeout=10)
        self.assertEqual(data["target"], "v0.9.9")


if __name__ == "__main__":
    unittest.main()
