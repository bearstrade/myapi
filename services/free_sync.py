"""Free-filter sync contour.

A provider with free_filter=1 keeps its model list price-true: every
sync (manual or background) re-fetches the rich catalog, keeps only
models whose prompt AND completion price is exactly zero (the
OpenRouter canon — freeness is the price, never the model name) and
re-shapes `models`/`allowed_models` through storage.sync_models with
auto_allow=True: the free pool only ever widens, and a model that
turned paid upstream falls out of both lists on its own, so a key
holding it gets 403 model_not_allowed from the existing proxy canon.

The background loop is deliberately minimal: one daemon thread (the
env-watcher pattern from services/ops.py) that walks free providers
every MYAPI_FREE_SYNC_INTERVAL seconds. Catalog errors are logged and
swallowed (fail-open): a stale-but-populated free list is safer than
an emptied one. adds a backoff: after 3 failed cycles in a
row the effective interval doubles (capped at 24h), the first success
restores the base — an unreachable catalog then degrades from
WARNING-per-cycle to one INFO per interval change.
"""

import threading
from typing import List, Optional

from api.http import log_event, log_warning
from services import secrets as secrets_service
from services import upstream
from services.secrets import SecretsKeyMissing, SecretIntegrityError
from storage import providers as providers_store

# a quiet catalog walk may take longer than a UI probe
RICH_TIMEOUT_S = 15.0

# backoff: N consecutive failed cycles widen the interval
# (x2 each time the threshold trips again, capped at MAX_INTERVAL_S);
# the first successful cycle restores the base interval.
BACKOFF_AFTER_FAILURES = 3
MAX_INTERVAL_S = 24 * 3600


def filter_free_models(rich: List[dict]) -> List[str]:
    """Ids of the price-free entries, catalog order kept.

    Pure projection over get_models_rich output: _is_free decides,
    fail-closed on missing/malformed pricing.
    """
    return [entry["id"] for entry in rich if upstream._is_free(
        entry.get("pricing"))]


def sync_free_provider(context, provider) -> dict:
    """One price-filtered sync of a free_filter provider.

    Returns the sync_models report extended with `became_paid` — the
    models that were known before and did not survive this price pass
    (dropped because their price rose or they vanished; the admin sees
    exactly what stopped being free). Raises UpstreamError when the
    catalog cannot be read: the CALLER decides the failure policy
    (the API maps it to 502; the background loop logs and keeps the
    old lists — fail-open).
    """
    try:
        secret = secrets_service.resolve(context.db, context.db_lock,
                                         provider)
    except (SecretsKeyMissing, SecretIntegrityError):
        secret = None  # the public OpenRouter catalog needs no key
    rich = upstream.get_models_rich(
        provider.base_url, timeout=RICH_TIMEOUT_S,
        secret_env=provider.secret_env, secret_value=secret)
    free_ids = filter_free_models(rich)
    known_before = set(provider.models)
    with context.db_lock:
        result = providers_store.sync_models(context.db, provider.id,
                                             free_ids, auto_allow=True)
    result["fetched_total"] = len(rich)
    result["became_paid"] = sorted(
        m for m in result.get("disappeared", [])
        if m in known_before)
    return result


def run_free_sync_cycle(context, log_failures: bool = True) -> List[dict]:
    """Sync every free_filter provider once; per-provider failures are
    isolated and reported (the caller decides log-only vs raise).

    log_failures=False: record the error report but skip
    the per-provider WARNING — the watcher passes False once the
    consecutive-failure count passed the backoff threshold, so a
    long-dead catalog stops noising the log (the transition INFO and
    the widened interval carry the signal instead).
    """
    reports = []
    with context.db_lock:
        free_providers = [p for p in
                          providers_store.list_providers(context.db)
                          if p.free_filter == 1]
    for provider in free_providers:
        try:
            reports.append(sync_free_provider(context, provider))
            report = reports[-1]
            if report.get("became_paid"):
                log_warning(
                    "free sync %s: %d model(s) stopped being free and"
                    " were removed from both lists: %s"
                    % (provider.id, len(report["became_paid"]),
                       ", ".join(report["became_paid"])))
            log_event("provider.free_sync", "provider", provider.id, {
                "name": provider.name,
                "fetched": report["fetched"],
                "fetched_total": report["fetched_total"],
                "added": len(report["added"]),
                "removed": len(report["disappeared"]),
                "became_paid": len(report["became_paid"]),
            })
        except upstream.UpstreamError as exc:
            # fail-open: catalog unreadable -> keep the
            # current lists, warn (unless silenced), move
            # on to the next provider
            if log_failures:
                log_warning("free sync skipped %s: %s"
                            % (provider.id, exc))
            reports.append({"provider_id": provider.id,
                            "error": str(exc)})
    return reports


class FreeSyncWatcher:
    """Daemon loop for free providers (the EnvWatcher pattern).
    interval=0 disables the loop entirely.

     backoff: a cycle fails when any provider error was
    reported or the walk itself raised. After BACKOFF_AFTER_FAILURES
    consecutive failures the effective interval doubles (again at each
    further multiple of the threshold, capped at MAX_INTERVAL_S); the
    first successful cycle restores the base interval. Every actual
    change logs exactly ONE INFO event (provider.free_sync_backoff);
    per-provider WARNINGs go quiet once the threshold is crossed — the
    noise stays only on the first failures.
    """

    def __init__(self, context, interval: float):
        self._context = context
        self.base_interval = interval   #  reset target
        self.interval = interval        # effective, grows in backoff
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.cycles = 0  # test observability
        self.consecutive_failures = 0  #  test observability

    def start(self) -> None:
        if self._thread is not None or self.base_interval <= 0:
            return
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="myapi-free-sync")
        self._thread.start()
        log_event("provider.free_sync_watcher", "config", "-", {
            "interval_s": self.interval,
        })

    def note_cycle(self, ok: bool) -> None:
        """ backoff bookkeeping for one finished cycle.

        ok=True: the consecutive counter resets; when the interval had
        actually widened, it restores the base with one INFO. ok=False:
        the counter grows; each time it reaches a multiple of
        BACKOFF_AFTER_FAILURES the interval doubles (never above
        max(base, MAX_INTERVAL_S), never below itself) and the
        transition logs one INFO. A no-change call (cap reached, or
        success without prior failures) stays silent.
        """
        if ok:
            if self.consecutive_failures > 0:
                self.consecutive_failures = 0
                if self.interval != self.base_interval:
                    self.interval = self.base_interval
                    log_event("provider.free_sync_backoff_reset",
                              "provider", "-", {
                                  "interval_s": self.interval,
                                  "consecutive_failures": 0})
            return
        self.consecutive_failures += 1
        if self.consecutive_failures % BACKOFF_AFTER_FAILURES == 0:
            cap = max(self.base_interval, MAX_INTERVAL_S)
            new_interval = min(self.interval * 2, cap)
            if new_interval > self.interval:
                self.interval = new_interval
                log_event("provider.free_sync_backoff", "provider", "-", {
                    "interval_s": self.interval,
                    "interval_human": _human_interval(self.interval),
                    "consecutive_failures": self.consecutive_failures,
                })

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            self.cycles += 1
            # past the threshold the per-provider WARNINGs
            # are silenced (failures 1..3 keep their warnings)
            quiet = self.consecutive_failures >= BACKOFF_AFTER_FAILURES
            ok = False
            try:
                reports = run_free_sync_cycle(self._context,
                                              log_failures=not quiet)
                ok = all("error" not in report for report in reports)
            except Exception:  # never let the loop die silently
                log_warning("free sync cycle failed")
            self.note_cycle(ok)

    def stop(self) -> None:
        self._stop.set()


def _human_interval(seconds: float) -> str:
    """ log wording: whole hours as "Xh", anything else in
    seconds ("4s") — the base interval is seconds-tunable."""
    if seconds and seconds % 3600 == 0:
        return "%dh" % int(seconds // 3600)
    return "%gs" % seconds


_WATCHER: Optional[FreeSyncWatcher] = None


def start_free_sync_watcher(context, interval: float
                            ) -> Optional[FreeSyncWatcher]:
    """Install the process-wide free-sync watcher (server.main calls
    this; interval <= 0 = disabled, no thread at all)."""
    global _WATCHER
    if _WATCHER is not None:
        return _WATCHER
    if interval <= 0:
        log_event("provider.free_sync_watcher", "config", "-",
                  {"disabled": True})
        return None
    _WATCHER = FreeSyncWatcher(context, interval)
    _WATCHER.start()
    return _WATCHER
