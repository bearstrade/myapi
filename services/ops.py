"""Operations service: version, upgrade, graceful restart,
env hot-reload. The knowledge lives here; api/handlers/ops.py is a thin
HTTP shell and server.py wires the lifecycle hooks.

Design points :
- git is invoked through a substitutable binary (MYAPI_GIT_BIN,
  default "git") with a 5s timeout: tests plug an echo-stub, and an
  offline machine never hangs the version endpoint.
- upgrade is a state machine (idle/running/done/failed) with a
  single-flight lock; MYAPI_UPGRADE_DRY_RUN=1 simulates fetch/checkout
  (statuses stay honest, the working tree is untouched). The
  in-place upgrade works in BOTH deploy modes (a .git repo must be
  present; Docker images ship one on purpose) — upgrade_plan()
  refuses when infrastructure files changed under the target tag.
- graceful restart: the listener stops accepting new connections,
  in-flight requests and SSE streams drain (30s cap), then the process
  os.execv's itself with the SAME argv+env (so --env/--db survive).
  MYAPI_RESTART_DRY_RUN=1 drains but never execs. stdlib note:
  ThreadingHTTPServer tracks only non-daemon threads, and idle
  keep-alive threads never exit on their own — so the drain uses an
  explicit per-connection registry (DrainTracker) fed by the handler,
  closes idle keep-alive sockets and waits for active requests only.
- hot-reload: a watcher polls the env-file mtime every 2s; on change
  it re-applies ONLY hot-reloadable values (MYAPI_SESSION_SECRET,
  MYAPI_PROVIDER__*) into os.environ and logs `env.reloaded` WITHOUT
  values. A changed boot-time key (host/port/db/…) sets
  restart_required for /v1/ops/version instead of being applied.
"""

import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

import config
from api.http import log_event, log_info, log_warning

# env keys a running process may pick up without a restart
HOT_RELOAD_KEYS = ("MYAPI_SESSION_SECRET",)
HOT_RELOAD_PREFIXES = ("MYAPI_PROVIDER__",)
# boot-time keys: a file change on one of these raises restart_required
RESTART_REQUIRED_KEYS = ("MYAPI_HOST", "MYAPI_PORT", "MYAPI_DB_PATH",
                         "MYAPI_SECRETS_KEY")

GIT_TIMEOUT_SECONDS = 5.0
DRAIN_TIMEOUT_SECONDS = 30.0
TAG_RE = re.compile(r"refs/tags/(v\d+(?:\.\d+)*(?:-\w+)?)$")

# where a remote-less install fetches updates from: Docker images are
# built from the public repository, and an install whose `origin`
# remote is missing/empty falls back to this URL before ls-remote
PUBLIC_REPO_URL = "https://github.com/bearstrade/myapi.git"

# paths whose change between the running and the target tag makes an
# in-place container upgrade unsafe (the image must be rebuilt on the
# host instead) — the git diff pathspec and the infra_files answer
# share this list (deploy/ matches recursively)
INFRA_DIFF_PATHS = ("Dockerfile", "deploy/", "docker-compose.yml")

# the host-side rebuild command (README "Updating" section, base form)
REBUILD_COMMAND = "git pull && docker compose up -d --build"

_state_lock = threading.Lock()
_upgrade = {
    "state": "idle",      # idle | running | done | failed
    "target": None,       # tag being upgraded to
    "started_at": None,
    "finished_at": None,
    "log": [],            # bounded tail of the upgrade log (20 lines)
}
_last_restart = {"at": None, "drained": None}


# ── git plumbing ────────────────────────────────────────────────────
def _git(args: List[str], cwd: Optional[str] = None):
    """Run the (substitutable) git binary; never raises."""
    git_bin = os.environ.get("MYAPI_GIT_BIN") or "git"
    return subprocess.run(
        [git_bin] + args, cwd=cwd, capture_output=True, text=True,
        timeout=GIT_TIMEOUT_SECONDS)


def _is_repo() -> bool:
    try:
        return (config.PROJECT_ROOT / ".git").exists()
    except OSError:
        return False


def _tag_key(tag: str) -> tuple:
    """v0.10.0 > v0.9.1: numeric tuple compare, suffix tolerated."""
    core = tag[1:] if tag.startswith("v") else tag
    core = core.split("-")[0]
    parts = []
    for piece in core.split("."):
        digits = re.sub(r"\D", "", piece)
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def latest_tag() -> Optional[str]:
    """Highest version tag from `git ls-remote --tags origin`, or None
    when the remote is unreachable / no tags answered in time. A
    missing origin remote falls back to PUBLIC_REPO_URL first."""
    if not _is_repo():
        return None
    _ensure_origin()
    try:
        done = _git(["ls-remote", "--tags", "origin"])
    except (subprocess.TimeoutExpired, OSError):
        return None
    if done.returncode != 0:
        return None
    best: Optional[str] = None
    for line in done.stdout.splitlines():
        match = TAG_RE.search(line.strip())
        if match is None:
            continue
        tag = match.group(1)
        if best is None or _tag_key(tag) > _tag_key(best):
            best = tag
    return best


def current_tag() -> Optional[str]:
    """`git describe --tags` of the working HEAD, or None outside a
    repo / with no tags reachable."""
    if not _is_repo():
        return None
    try:
        done = _git(["describe", "--tags", "--abbrev=0"])
    except (subprocess.TimeoutExpired, OSError):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.strip() or None


def _ensure_origin() -> None:
    """Containers built without remote config (or with it stripped)
    still fetch from somewhere: when `git remote get-url origin` is
    empty or errors, the public repository URL is installed as origin
    first and the fallback is logged (the URL is public — no secret
    values ever appear here)."""
    done = _git(["remote", "get-url", "origin"],
                cwd=str(config.PROJECT_ROOT))
    if done.returncode == 0 and done.stdout.strip():
        return
    log_event("ops.origin_fallback", "config", "-",
              {"url": PUBLIC_REPO_URL})
    _git(["remote", "add", "origin", PUBLIC_REPO_URL],
         cwd=str(config.PROJECT_ROOT))


def _current_ref() -> Optional[str]:
    """The diff base for upgrade_plan(): the exact tag when HEAD sits
    on one, else the current commit SHA (a SHA diff is always
    correct — detached checkout heads in containers land here)."""
    done = _git(["describe", "--tags", "--exact-match"],
                cwd=str(config.PROJECT_ROOT))
    if done.returncode == 0 and done.stdout.strip():
        return done.stdout.strip()
    done = _git(["rev-parse", "HEAD"], cwd=str(config.PROJECT_ROOT))
    if done.returncode == 0 and done.stdout.strip():
        return done.stdout.strip()
    return None


def _dockerenv_present() -> bool:
    """The canonical Docker marker file at the filesystem root.
    A module function (not an inline probe) so tests can fake the
    marker hermetically: the machine running the tests may itself be
    (or not be) a container."""
    try:
        return Path("/.dockerenv").exists()
    except OSError:
        return False


def deploy_mode() -> str:
    """Where this server runs: "docker" or "host".

    MYAPI_DEPLOY_MODE wins when set to one of the two values (the
    Docker image sets it explicitly); otherwise MYAPI_IN_DOCKER=1 or
    the presence of /.dockerenv (the canonical Docker marker file)
    means docker; anything else is a plain host install.
    """
    forced = (os.environ.get("MYAPI_DEPLOY_MODE") or "").strip().lower()
    if forced in ("docker", "host"):
        return forced
    if os.environ.get("MYAPI_IN_DOCKER") == "1":
        return "docker"
    if _dockerenv_present():
        return "docker"
    return "host"


def upgrade_supported() -> bool:
    """True when the in-place git upgrade (fetch + checkout + graceful
    restart) may run here: a .git repository must be present. Both
    deploy modes qualify — a Docker image ships .git on purpose and
    restarts in place via drain + execv (the same mechanism as on a
    host). Without .git the only update path is the host-side rebuild
    (REBUILD_COMMAND carries the exact command)."""
    return _is_repo()


def version_info() -> dict:
    """Payload of GET /v1/ops/version: current from
    config.VERSION (+ the git-describe tag spelling when HEAD carries
    one), latest from ls-remote (None offline), up_to_date None while
    latest is unknown, restart_required from the env watcher.
     adds deploy_mode ("docker" | "host") and upgrade_supported
    (True iff a .git repo backs the install) — the previous fields
    keep their meaning. Docker payloads additionally carry the
    upgrade block {supported, infra_changed, infra_files, reason}:
    the docker verdict on updating in place vs rebuilding."""
    current = "v" + config.VERSION
    described = current_tag()
    if described is not None and _tag_key(described) == _tag_key(current):
        current = described  # keep the tag spelling (e.g. v0.2.0)
    latest = latest_tag()
    up_to_date = None
    if latest is not None:
        up_to_date = _tag_key(current) >= _tag_key(latest)
    info = {
        "current": current,
        "latest": latest,
        "up_to_date": up_to_date,
        "restart_required": restart_required_flag(),
        "deploy_mode": deploy_mode(),
        "upgrade_supported": upgrade_supported(),
    }
    if info["deploy_mode"] == "docker":
        info["upgrade"] = _docker_upgrade_block(latest, up_to_date)
    return info


# ── upgrade plan: the docker-aware verdict ──────────────────────────
def _tag_known_locally(tag: str) -> bool:
    """True when the tag ref exists in the local .git (a diff against
    it is possible without any network)."""
    done = _git(["rev-parse", "--verify", "--quiet",
                 "refs/tags/%s" % tag], cwd=str(config.PROJECT_ROOT))
    return done.returncode == 0


def _infra_diff(current_ref: str, target_tag: str) -> Optional[List[str]]:
    """Files under the risky infra paths (INFRA_DIFF_PATHS) that
    changed between current_ref and target_tag; [] = clean,
    None = diff impossible (target ref not known locally)."""
    done = _git(["diff", "--name-only", current_ref, target_tag,
                 "--"] + list(INFRA_DIFF_PATHS),
                cwd=str(config.PROJECT_ROOT))
    if done.returncode != 0:
        return None
    return [line.strip() for line in done.stdout.splitlines()
            if line.strip()]


def upgrade_plan(target_tag: Optional[str] = None) -> dict:
    """The in-place upgrade verdict for one target tag:
    {"mode": "docker"|"host", "infra_changed": bool,
     "infra_files": [...], "supported": bool}.

    Mechanics (after `git fetch --tags origin`): `git diff
    --name-only <current-ref> <target-tag> -- Dockerfile deploy/
    docker-compose.yml` — empty means the container can checkout in
    place, non-empty means the image must be rebuilt on the host.
    current-ref is the exact tag when HEAD sits on one, else the
    commit SHA. The target ref is fetched first when missing locally
    (dry-run simulates the fetch, exactly like the upgrade worker);
    infra_changed stays False when the diff is impossible (offline) —
    the verdict then degrades to the reason codes, never to silence.
    """
    plan = {"mode": deploy_mode(), "infra_changed": False,
            "infra_files": [], "supported": upgrade_supported()}
    if not plan["supported"]:
        return plan
    if target_tag is None:
        target_tag = latest_tag()
    if target_tag is None:
        return plan
    if not _tag_known_locally(target_tag) and not _dry_run():
        _git(["fetch", "--tags", "origin"], cwd=str(config.PROJECT_ROOT))
    current_ref = _current_ref()
    if current_ref is None:
        return plan
    files = _infra_diff(current_ref, target_tag)
    if files is None:
        return plan
    plan["infra_changed"] = bool(files)
    plan["infra_files"] = files
    return plan


def _docker_upgrade_block(latest: Optional[str],
                          up_to_date: Optional[bool]) -> dict:
    """The upgrade block of version_info() in Docker mode: supported
    (a .git repo backs the install), infra_changed + infra_files
    (the rebuild case) and a reason code: ok | infra_changed |
    no_git | offline | unknown_target."""
    if not _is_repo():
        return {"supported": False, "infra_changed": False,
                "infra_files": [], "reason": "no_git"}
    if latest is None:
        return {"supported": True, "infra_changed": False,
                "infra_files": [], "reason": "offline"}
    if up_to_date:
        return {"supported": True, "infra_changed": False,
                "infra_files": [], "reason": "ok"}
    plan = upgrade_plan(latest)
    if not _tag_known_locally(latest):
        return {"supported": True, "infra_changed": False,
                "infra_files": [], "reason": "unknown_target"}
    if plan["infra_changed"]:
        return {"supported": True, "infra_changed": True,
                "infra_files": plan["infra_files"],
                "reason": "infra_changed"}
    return {"supported": True, "infra_changed": False,
            "infra_files": [], "reason": "ok"}


# ── upgrade state machine ───────────────────────────────────────────
def upgrade_status() -> dict:
    """Snapshot for GET /v1/ops/upgrade/status: state + 20-line log
    tail (git output only — secret values never appear here)."""
    with _state_lock:
        return {
            "state": _upgrade["state"],
            "target": _upgrade["target"],
            "log": list(_upgrade["log"][-20:]),
        }


def _ulog(message: str) -> None:
    with _state_lock:
        _upgrade["log"].append("[%s] %s" % (time.strftime("%H:%M:%S"),
                                            message))
        del _upgrade["log"][:-20]
    log_info("upgrade: %s" % message)


def _dry_run() -> bool:
    return (os.environ.get("MYAPI_UPGRADE_DRY_RUN") or "").strip() == "1"


def start_upgrade(on_complete: Optional[Callable[[str], None]] = None
                  ) -> bool:
    """Kick the background upgrade (fetch --tags, checkout latest,
    graceful restart through on_complete). Returns False when one is
    already running (single-flight lock) — or when the install has no
    .git repository (the HTTP handler answers 409 before reaching
    here, this guard is the second line of defense)."""
    if not upgrade_supported():
        return False
    with _state_lock:
        if _upgrade["state"] == "running":
            return False
        _upgrade.update(state="running", target=None,
                        started_at=time.time(), finished_at=None, log=[])
    threading.Thread(target=_upgrade_worker, args=(on_complete,),
                     daemon=True, name="myapi-upgrade").start()
    return True


def _upgrade_worker(on_complete: Optional[Callable[[str], None]]) -> None:
    target = None
    try:
        target = latest_tag()
        if target is None:
            raise RuntimeError("latest tag unknown (offline or no tags)")
        with _state_lock:
            _upgrade["target"] = target
        _ulog("fetching tags from origin")
        if _dry_run():
            _ulog("dry-run: fetch simulated (MYAPI_UPGRADE_DRY_RUN=1)")
        else:
            done = _git(["fetch", "--tags", "origin"])
            if done.returncode != 0:
                raise RuntimeError(
                    "git fetch failed: %s"
                    % ((done.stderr or done.stdout).strip()[:200]
                       or "unknown git error"))
            _ulog("fetch ok")
        current = current_tag() or ("v" + config.VERSION)
        if _tag_key(current) >= _tag_key(target):
            _ulog("already at %s — nothing to upgrade" % target)
            _finish("done")
            return
        if _dry_run():
            _ulog("dry-run: checkout %s simulated" % target)
        else:
            done = _git(["checkout", target],
                        cwd=str(config.PROJECT_ROOT))
            if done.returncode != 0:
                raise RuntimeError(
                    "git checkout %s failed: %s"
                    % (target, (done.stderr or "").strip()[:200]
                       or "git error"))
            _ulog("checked out %s" % target)
        _finish("done")
        with _state_lock:
            hit = _upgrade["target"]
        log_event("upgrade", "server", hit or "-",
                  {"dry_run": _dry_run()})
        if on_complete is not None:
            on_complete(target)
    except Exception as exc:  # honest failed state, tail kept
        _ulog("failed: %s" % exc)
        _finish("failed")


def _finish(state: str) -> None:
    with _state_lock:
        _upgrade["state"] = state
        _upgrade["finished_at"] = time.time()


def reset_upgrade_state() -> None:
    """Test aid: back to idle (never call while an upgrade runs)."""
    with _state_lock:
        _upgrade.update(state="idle", target=None, started_at=None,
                        finished_at=None, log=[])


# ── graceful restart: connection drain ──────────────────────────────
class _ConnState:
    """One live connection served by one handler thread."""

    __slots__ = ("thread", "socket", "active", "finished")

    def __init__(self, thread, socket):
        self.thread = thread
        self.socket = socket
        self.active = False     # inside a request right now
        self.finished = False   # the current request completed cleanly


class DrainTracker:
    """Registry of live connections for a graceful drain.

    The handler registers itself in setup(), marks active/idle around
    each request and unregisters in finish(). drain() then:
    1. stops the listener (new connections refused),
    2. closes IDLE keep-alive sockets (their reader threads exit at
       once — no request is lost, browsers retry on a fresh conn),
    3. waits up to `timeout` for ACTIVE requests (streams!) to finish,
    4. force-closes whatever is still active past the deadline,
    and returns how many active requests completed cleanly.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._conns: Dict[int, _ConnState] = {}

    def register(self, socket) -> None:
        with self._lock:
            self._conns[id(socket)] = _ConnState(
                threading.current_thread(), socket)

    def unregister(self, socket) -> None:
        with self._lock:
            self._conns.pop(id(socket), None)

    def mark_active(self, socket) -> None:
        with self._lock:
            state = self._conns.get(id(socket))
            if state is not None:
                state.active = True
                state.finished = False

    def mark_idle(self, socket, finished: bool) -> None:
        with self._lock:
            state = self._conns.get(id(socket))
            if state is not None:
                state.active = False
                state.finished = finished

    def _snapshot(self) -> List[_ConnState]:
        with self._lock:
            return [state for state in self._conns.values()
                    if state.thread.is_alive()]

    def drain(self, timeout: float = DRAIN_TIMEOUT_SECONDS) -> dict:
        """Drain in-flight work; returns {drained, cut, idle_closed}."""
        active = [state for state in self._snapshot() if state.active]
        idle = [state for state in self._snapshot() if not state.active]
        for state in idle:  # keep-alive waiters: no request in flight
            self._close_quietly(state.socket)
        drained = cut = 0
        deadline = time.monotonic() + timeout
        while active and time.monotonic() < deadline:
            time.sleep(0.05)
            for state in list(active):
                if not state.thread.is_alive():
                    active.remove(state)
                    drained += 1 if state.finished else 0
                elif not state.active and state.finished:
                    active.remove(state)
                    drained += 1
        for state in active:  # past the deadline: hard cut
            self._close_quietly(state.socket)
            state.thread.join(timeout=1.0)
            cut += 1
        return {"drained": drained, "cut": cut, "idle_closed": len(idle)}

    @staticmethod
    def _close_quietly(socket) -> None:
        for closer in (lambda s=socket: s.shutdown(2),
                       lambda s=socket: s.close()):
            try:
                closer()
            except OSError:
                pass

    def active_count(self) -> int:
        return sum(1 for state in self._snapshot() if state.active)


# ── bytecode cache purge (fix B) ────────────────────────────────────
# directories never touched by the purge: runtime data (tmp/, var/),
# git internals and the docs tree carry no importable product code,
# and var/ holds live runtime state (work stays inside the
# project; tmp/ artifacts are task property, not cache garbage)
_PURGE_SKIP_DIRS = frozenset({"tmp", "var", ".git", "docs"})


def _purge_bytecode_cache(project_root) -> int:
    """Delete *.pyc from every __pycache__ under `project_root`.

    Removes the stale-cache trap for already-installed copies that
    started before fix A existed: os.execv alone would re-import from
    a cache whose recorded mtime (seconds) + size match the new
    source. Walks ONLY directories named exactly __pycache__ (never
    follows symlinks), skips tmp/, var/, .git and docs/, deletes
    nothing but *.pyc files. Filesystem errors are logged as warnings
    and skipped — cache hygiene must never block a restart. Returns
    the number of removed files.
    """
    root = Path(project_root)
    removed = 0
    try:
        # phase 1: collect __pycache__ dirs with topdown pruning — the
        # ONLY reliable way to keep tmp/var/.git/docs out and to never
        # follow symlinked directories
        cache_dirs = []
        for directory, subdirs, _files in os.walk(root, topdown=True):
            subdirs[:] = [name for name in subdirs
                          if name not in _PURGE_SKIP_DIRS
                          and not os.path.islink(os.path.join(directory,
                                                              name))]
            if os.path.basename(directory) == "__pycache__":
                cache_dirs.append(directory)
        # phase 2: drop the .pyc files; an emptied dir disappears too
        # (a dir holding a foreign file stays — rmdir just fails)
        for directory in cache_dirs:
            for name in os.listdir(directory):
                if not name.endswith(".pyc"):
                    continue
                try:
                    os.unlink(os.path.join(directory, name))
                    removed += 1
                except OSError as exc:
                    log_warning(
                        "bytecode cache purge: cannot remove %s: %s"
                        % (os.path.join(directory, name), exc))
            try:
                os.rmdir(directory)
            except OSError:
                pass
    except OSError as exc:
        log_warning("bytecode cache purge failed on %s: %s" % (root, exc))
    return removed


def graceful_restart(server, tracker: Optional[DrainTracker] = None
                     ) -> dict:
    """Graceful restart entry: stop the listener, drain active
    requests/streams, then exec-replace the process with the SAME
    argv+env (--env/--db survive). MYAPI_RESTART_DRY_RUN=1 skips the
    exec (drain only — the operator restarts manually).

    Called OFF the serve_forever thread (a timer thread from the ops
    hook): _RESTARTING is set BEFORE shutdown() so main's finally
    block (which wakes the moment shutdown() ends serve_forever)
    reliably observes it and waits for the drain + exec instead of
    racing the restart to process exit.
    """
    _RESTARTING.set()  # main must not exit before the exec happens
    server.shutdown()  # listener off: new connections refused
    result = {"drained": 0, "cut": 0, "idle_closed": 0, "exec": False}
    if tracker is not None:
        result.update(tracker.drain(timeout=DRAIN_TIMEOUT_SECONDS))
    try:
        server.server_close()
    except OSError:
        pass
    _last_restart.update(at=time.time(),
                         drained=result.get("drained", 0))
    log_event("restart", "server", "-", dict(result))
    log_info("graceful restart: %d request(s) drained" % result["drained"])
    if _restart_dry_run():
        log_info("restart dry-run: os.execv skipped "
                 "(MYAPI_RESTART_DRY_RUN=1)")
        _RESTARTING.clear()  # let main exit on its own
        return result
    result["exec"] = True
    log_info("restart: exec %s %s" % (sys.executable, " ".join(sys.argv)))
    sys.stdout.flush()
    sys.stderr.flush()
    # close the shared DB connection before the image is replaced so
    # no WAL locks leak into the fresh process (exec keeps the fd)
    _close_context_db()
    # fix B: stale __pycache__/*.pyc would survive the exec and
    # (same mtime second + same size) keep the restarted server on the
    # OLD code; the dry-run branch above never reaches this point
    purged = _purge_bytecode_cache(config.PROJECT_ROOT)
    if purged:
        log_info("restart: purged %d stale bytecode cache file(s)" % purged)
    os.execv(sys.executable, [sys.executable] + sys.argv)
    return result  # unreachable


_RESTARTING = threading.Event()
_DB_CLOSER: Optional[Callable[[], None]] = None


def register_db_closer(closer: Callable[[], None]) -> None:
    """server.main installs its conn.close here (exec-safe shutdown)."""
    global _DB_CLOSER
    _DB_CLOSER = closer


def _close_context_db() -> None:
    if _DB_CLOSER is not None:
        try:
            _DB_CLOSER()
        except Exception:
            pass


def wait_restart_ready(timeout: float = 60.0) -> bool:
    """Block while a graceful restart owns the shutdown sequence
    (drain + exec). The restart sets _RESTARTING first and clears it
    only after its dry-run drain; in the exec path the image is
    replaced and this wait never returns. Returns False on timeout."""
    deadline = time.monotonic() + timeout
    while _RESTARTING.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.2, remaining))
    return True


def _restart_dry_run() -> bool:
    return (os.environ.get("MYAPI_RESTART_DRY_RUN") or "").strip() == "1"


def last_restart() -> dict:
    """Info about the most recent graceful restart (test/UI aid)."""
    return dict(_last_restart)


# ── env hot-reload ──────────────────────────────────────────────────
def _is_hot_key(key: str) -> bool:
    return (key in HOT_RELOAD_KEYS
            or any(key.startswith(prefix) for prefix in HOT_RELOAD_PREFIXES))


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def parse_env_file(env_path) -> Dict[str, str]:
    """KEY=VALUE pairs from the file ({} when missing/unreadable)."""
    if env_path is None:
        return {}
    try:
        text = Path(env_path).read_text(encoding="utf-8")
    except OSError:
        return {}
    values = {}
    for line in text.splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#") or "=" not in entry:
            continue
        key, _, value = entry.partition("=")
        key = key.strip()
        if not key or key[0].isdigit() \
                or not key.replace("_", "a").isalnum():
            continue  # same name canon as config.load_env_file
        values[key] = _strip_quotes(value.strip())
    return values


def hot_reload_values(env_path) -> Dict[str, bool]:
    """Apply hot-reloadable values from `env_path` into os.environ
    Unlike the boot loader (setdefault — process env wins),
    hot reload OVERRIDES: the operator edited the file precisely to
    change the running values. Only MYAPI_SESSION_SECRET and
    MYAPI_PROVIDER__* are considered; boot-time keys are left alone.
    Returns {key: changed?} for the considered keys."""
    applied: Dict[str, bool] = {}
    for key, value in parse_env_file(env_path).items():
        if not _is_hot_key(key):
            continue
        if os.environ.get(key) != value:
            os.environ[key] = value
            applied[key] = True
        else:
            applied[key] = False
    return applied


class EnvWatcher:
    """mtime-watch of the env file: poll every `interval` (2s
    canon; tests shrink it or call check_once directly). On a change:
    re-apply hot values, log `env.reloaded` WITHOUT values; a changed
    boot-time key (host/port/db/secrets-key) raises restart_required
    for /v1/ops/version instead of being applied."""

    def __init__(self, env_path, interval: float = 2.0,
                 on_change: Optional[Callable[[Dict[str, bool]], None]]
                 = None):
        self._path = Path(env_path) if env_path is not None else None
        self._interval = interval
        self._on_change = on_change
        self._mtime = self._current_mtime()
        self._snapshot = parse_env_file(self._path)
        self._restart_required = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _current_mtime(self) -> Optional[float]:
        if self._path is None:
            return None
        try:
            return self._path.stat().st_mtime
        except OSError:
            return None

    def restart_required_flag(self) -> bool:
        return self._restart_required

    def check_once(self) -> Dict[str, bool]:
        """One poll cycle (public: tests trigger it explicitly)."""
        mtime = self._current_mtime()
        if mtime is None or mtime == self._mtime:
            return {}
        self._mtime = mtime
        fresh = parse_env_file(self._path)
        previous, self._snapshot = self._snapshot, fresh
        changes = hot_reload_values(self._path)
        if any(changes.values()):
            # keys only in the log — never values
            log_event("env.reloaded", "config", "-",
                      {"keys": sorted(k for k, v in changes.items() if v)})
        for key, value in fresh.items():
            if key in RESTART_REQUIRED_KEYS and previous.get(key) != value:
                if not self._restart_required:
                    log_warning(
                        "env file changed boot-time key %s — restart "
                        "required (hint: Settings → Operations)" % key)
                self._restart_required = True
        if any(changes.values()) and self._on_change is not None:
            try:
                self._on_change(changes)
            except Exception:  # a broken hook must not kill the watcher
                log_warning("env reload hook failed")
        return changes

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="myapi-env-watch")
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self.check_once()
            except Exception:  # the watcher never dies silently
                log_warning("env watcher cycle failed")

    def stop(self) -> None:
        self._stop.set()


_WATCHER: Optional[EnvWatcher] = None


def start_env_watcher(env_path, interval: float = 2.0,
                      on_change: Optional[Callable[[Dict[str, bool]], None]]
                      = None) -> Optional[EnvWatcher]:
    """Install the process-wide env watcher (server.main calls this;
    None env_path = nothing to watch, no-op)."""
    global _WATCHER
    if env_path is None:
        return None
    if _WATCHER is not None:
        return _WATCHER
    _WATCHER = EnvWatcher(env_path, interval=interval, on_change=on_change)
    _WATCHER.start()
    log_info("env hot-reload watcher started (%s, every %.0fs)"
             % (env_path, interval))
    return _WATCHER


def restart_required_flag() -> bool:
    """restart_required as seen by /v1/ops/version."""
    if _WATCHER is None:
        return False
    return _WATCHER.restart_required_flag()


def reload_session_secret(context) -> bool:
    """Re-resolve MYAPI_SESSION_SECRET on the shared context after a
    hot reload (portal.py caches the secret once per context)."""
    from_env = (os.environ.get("MYAPI_SESSION_SECRET") or "").strip()
    cached = getattr(context, "session_secret", "")
    if from_env and from_env != cached:
        context.session_secret = from_env
        return True
    return False
