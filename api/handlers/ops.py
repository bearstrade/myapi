"""Operations API: version, upgrade, upgrade status,
graceful restart. The server lifecycle pieces (drain + exec) are wired
by server.py through context.ops_hooks; handlers only validate and
delegate to services/ops.

Routes (router.py):
- GET  /v1/ops/version         — {current, latest, up_to_date,
                                 restart_required, deploy_mode,
                                 upgrade_supported}; Docker payloads
                                 add the upgrade block {supported,
                                 infra_changed, infra_files, reason}
- POST /v1/ops/upgrade         — background upgrade (single-flight;
                                 409 upgrade_unsupported_docker when
                                 the install has no .git repo; in
                                 Docker additionally 409
                                 upgrade_needs_rebuild when infra
                                 files changed under the target tag)
- GET  /v1/ops/upgrade/status  — {state, target, log[]} (20-line tail)
- POST /v1/ops/restart         — graceful restart (drain + exec)
"""

from typing import Tuple

from ..http import ApiError, envelope_ok, parse_json_body
from services import ops as ops_service


def handle_version(request, context, params=None) -> Tuple[int, dict]:
    """GET /v1/ops/version — current + latest + up_to_date (latest is
    None offline; up_to_date is None until latest is known). Docker
    payloads carry the upgrade block (supported / infra_changed /
    infra_files / reason)."""
    return 200, envelope_ok(ops_service.version_info())


def handle_upgrade(request, context, params=None) -> Tuple[int, dict]:
    """POST /v1/ops/upgrade — spawn the background upgrade thread.

    The restart callback comes from context.ops_hooks (set by
    server.main); when absent (unit tests) the upgrade finishes its
    statuses without a restart — the state machine stays honest.
    Guards: without a .git repo there is nothing to upgrade in place
    (409 upgrade_unsupported_docker + the rebuild command); in Docker
    a plan with infrastructure files changed under the target tag
    refuses too (409 upgrade_needs_rebuild + infra_files + rebuild
    command) — the image must be rebuilt on the host. Host behavior
    is unchanged.
    """
    parse_json_body(request.raw_body)  # any object (or empty) accepted
    if not ops_service.upgrade_supported():
        raise ApiError(
            "in-place upgrade needs a .git repository (none found)",
            code="upgrade_unsupported_docker", http_status=409,
            details={"rebuild_command": ops_service.REBUILD_COMMAND})
    if ops_service.deploy_mode() == "docker":
        plan = ops_service.upgrade_plan()
        if plan["infra_changed"]:
            raise ApiError(
                "infrastructure files changed under the target tag "
                "— rebuild the image on the host",
                code="upgrade_needs_rebuild", http_status=409,
                details={"infra_files": plan["infra_files"],
                         "rebuild_command": ops_service.REBUILD_COMMAND})
    hooks = getattr(context, "ops_hooks", None)
    on_complete = getattr(hooks, "restart_after_upgrade", None)
    started = ops_service.start_upgrade(on_complete=on_complete)
    if not started:
        raise ApiError("upgrade is already running",
                       code="upgrade_busy", http_status=409)
    return 202, envelope_ok({"started": True})


def handle_upgrade_status(request, context, params=None) -> Tuple[int, dict]:
    """GET /v1/ops/upgrade/status — idle/running/done/failed + tail."""
    return 200, envelope_ok(ops_service.upgrade_status())


def handle_restart(request, context, params=None) -> Tuple[int, dict]:
    """POST /v1/ops/restart — graceful restart: drain, then exec.

    The heavy lifting (drain + os.execv) runs in server.py's hook so
    the HTTP answer is written BEFORE the process goes away; without
    a hook (unit tests) the endpoint reports what would happen.
    """
    parse_json_body(request.raw_body)
    hooks = getattr(context, "ops_hooks", None)
    trigger = getattr(hooks, "graceful_restart", None)
    if trigger is None:
        return 200, envelope_ok(
            {"accepted": True, "note": "no restart hook (dry environment)"})
    # the hook runs AFTER this response is flushed (server.py hook
    # wrapper defers via a short timer thread), so the client sees
    # its 202 first
    trigger()
    return 202, envelope_ok({"accepted": True})
