"""myapi server entry point: argparse, env canon, serving.

Env canon (hard rule): myapi.env is loaded ONLY when
explicitly requested via --env or MYAPI_ENV_FILE — there is no cwd
auto-pickup. CLI flags win over everything; loaded file values fill
in what the process environment does not already provide.

The HTTP part follows a minimal stdlib-server pattern: static files
from static/ plus API dispatch for
/health, /v1/* and /portal/* through api.router. Single-threaded
HTTPServer per (ThreadingHTTPServer stays a review-driven
option).
"""

import argparse
import hashlib
import os
import signal
import sys
import threading
import time
import traceback
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional, Tuple
from urllib.parse import parse_qs, urlparse

# no bytecode cache: a stale .pyc whose recorded mtime (seconds) and
# size match the freshly checked-out source keeps the OLD code alive
# across a git-tag upgrade restart. Must precede every
# project import — the first of them writes the cache.
sys.dont_write_bytecode = True

import config
import db
from api import router
from api.http import (ApiError, Request, RawResponse, StreamingResponse,
                      envelope_error, json_bytes, log_error, log_info,
                      log_request, log_warning)
from services import avatars as avatars_service
from services import ops as ops_service

# Body-size gate checked on Content-Length BEFORE reading the body
# (hardening): an unauthenticated client must not be able to
# pin the process by declaring a multi-GB body.
MAX_BODY_BYTES = 10 * 1024 * 1024

STATIC_DIR = config.PROJECT_ROOT / "static"
# drain window (+ grace) main waits when a graceful restart is in flight
DRAIN_WAIT_SECONDS = 30.0


class _SafeStreamIterator:
    """Iterator wrapper that always closes the inner generator.

    close() is deterministic even when the wrapper itself was never
    iterated: it first primes the inner generator with one next() —
    entering its body and try/finally — and only then closes it, so
    the upstream response.close() in _sse_transit's finally always
    runs. See MyapiHandler._wrap_stream_iter for the full rationale.
    """

    def __init__(self, inner):
        self._inner = inner
        self._started = False
        self._pending = None  # a primed-but-undelivered chunk, if any

    def __iter__(self):
        return self

    def __next__(self):
        if self._pending is not None:
            chunk, self._pending = self._pending, None
            return chunk
        self._started = True
        return next(self._inner)

    def close(self):
        close = getattr(self._inner, "close", None)
        try:
            if not self._started and close is not None:
                # the inner generator never started: its finally would
                # be skipped by a bare close() (PEP 342) — prime it
                # once so the body (and its try/finally) is entered,
                # then close to unwind through the finally block
                try:
                    next(self._inner)
                except StopIteration:
                    return  # exhausted cleanly; nothing to close
            if close is not None:
                close()
        finally:
            self._inner = iter(())  # any further use is exhausted


class MyapiHandler(SimpleHTTPRequestHandler):
    """Static files from static/ + API dispatch for /health, /v1/*,
    /portal/*."""

    # Optional keeps the class-level defaults type-clean;
    # real values are assigned in main() before serving starts
    context: Optional[router.AppContext] = None
    protocol_version = "HTTP/1.1"
    # Nagle off — SSE chunks are a few bytes and must
    # leave at once, not wait ~40ms for coalescing
    disable_nagle_algorithm = True
    # API paths are matched exactly, except /v1/*. The /portal/* API
    # contour has no {id} segments — fixed paths — so they
    # live in API_EXACT: every OTHER /portal/* path falls through to
    # the static user portal pages (static/portal/).
    # adds the usability routes (summary, export, playground).
    API_EXACT = ("/health",
                 "/portal/login", "/portal/logout", "/portal/me",
                 "/portal/keys", "/portal/usage",
                 "/portal/usage/export", "/portal/summary",
                 "/portal/playground")
    API_PREFIXES = ("/v1/",)
    _static_etag: Optional[str] = None  # pending ETag for the file sent
    # per-connection registry feeding the graceful drain
    drain_tracker: Optional[ops_service.DrainTracker] = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC_DIR), **kwargs)

    # ── graceful-drain bookkeeping ────────────────────────────────────
    # setup/finish bracket the WHOLE connection lifetime (including
    # keep-alive idling between requests): the tracker therefore knows
    # which connections are mid-request (drain waits for those, streams
    # included) and which merely hold an idle keep-alive socket (those
    # get closed at once — no request is in flight on them).
    def setup(self):
        super().setup()
        tracker = type(self).drain_tracker
        if tracker is not None:
            tracker.register(self.connection)

    def finish(self):
        try:
            super().finish()
        finally:
            tracker = type(self).drain_tracker
            if tracker is not None:
                tracker.unregister(self.connection)

    # ── API plumbing ──────────────────────────────────────────────────
    def _is_api(self, path: str) -> bool:
        return (path in self.API_EXACT
                or any(path.startswith(prefix)
                       for prefix in self.API_PREFIXES))

    # ── static files: ETag revalidation ──────────────────────────────
    def end_headers(self):
        """Stamp the pending static ETag + revalidation policy.

        Static answers keep `Cache-Control: no-cache` (revalidate every
        time), but now carry an ETag (mtime+size) so a matching
        If-None-Match short-circuits into a bodyless 304 — the browser
        re-downloads only when the file actually changed. API responses
        are unaffected (they never set _static_etag and keep no-store).
        """
        if self._static_etag is not None:
            self.send_header("ETag", self._static_etag)
            self.send_header("Cache-Control", "no-cache")
            self._static_etag = None
        super().end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if self._is_api(path):
            return self._handle_api()
        tracker = type(self).drain_tracker
        if tracker is not None:
            tracker.mark_active(self.connection)
        try:
            if path.startswith("/avatars/"):
                self._serve_avatar(path)
            else:
                self._static_with_etag()
        finally:
            if tracker is not None:
                tracker.mark_idle(self.connection, True)

    def _serve_avatar(self, path: str) -> None:
        """Serve an avatar over the /avatars/ route.

        Two sources: a stored provider avatar
        from var/avatars (services.avatars.resolve_avatar_path) and —
        when that misses — a repo static preset logo from
        static/avatars/presets (resolve_preset_path, the spoiler's
        24×24 mini-avatars). Both pass a strict canonical-shape +
        containment check, so traversal never reaches the disk.
        Answered with nosniff so nothing reinterprets the payload as
        HTML, and no-cache so a re-upload shows up at once.
        """
        target = avatars_service.resolve_avatar_path(path)
        if target is None or not target.is_file():
            target = avatars_service.resolve_preset_path(path)
        if target is None or not target.is_file():
            self.send_error(404, "Not Found")
            return
        content_type = avatars_service.EXT_CONTENT_TYPE.get(
            target.suffix.lstrip(".").lower(), "application/octet-stream")
        try:
            body = target.read_bytes()
        except OSError:
            self.send_error(404, "Not Found")
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if self.command != "HEAD":  # HEAD: identical headers, no body
            self.wfile.write(body)

    def _static_with_etag(self, head_only: bool = False) -> None:
        """Serve a static file with ETag revalidation.

        Built on the stdlib send_head (all its behavior stays: index
        pages, redirects, 404s, MIME, If-Modified-Since). The only
        addition: before handing the file to copyfile we compare the
        request's If-None-Match with the fresh ETag and answer 304
        without a body when they match (plain string compare — no
        strong/weak semantics). Stale _static_etag never leaks
        into the next answer on this keep-alive connection.

        head_only (HEAD): the identical status/headers, the body is
        never written — send_head already skips the file bytes for
        HEAD; a rare indexless-directory listing handle is closed
        unread (what the stdlib do_HEAD does with it).
        """
        fs_path = self.translate_path(self.path)
        try:
            stat = os.stat(fs_path)
            etag = '"%s"' % hashlib.md5(
                ("%d:%d" % (stat.st_mtime_ns, stat.st_size))
                .encode("ascii")).hexdigest()
        except OSError:
            self._static_etag = None  # 404/redirect path — no stamp
            if head_only:
                self.send_head()  # 404/redirect headers only
            else:
                super().do_GET()
            return
        client_etags = self.headers.get("If-None-Match")
        if client_etags and etag in [tag.strip()
                                     for tag in client_etags.split(",")]:
            self.send_response(304)
            self._static_etag = etag
            self.end_headers()
            return
        self._static_etag = etag
        try:
            if head_only:
                listing = self.send_head()  # headers for HEAD
                if listing:
                    listing.close()  # listing bytes: discarded
            else:
                super().do_GET()
        finally:
            self._static_etag = None
    def _read_body(self) -> Optional[bytes]:
        """Read the declared body; invalid/negative Content-Length -> empty
        (donor canon pfix_81), oversized declaration -> 413 without read."""
        raw_length = (self.headers.get("Content-Length") or "").strip()
        try:
            length = int(raw_length) if raw_length else 0
        except ValueError:
            length = 0
        if length < 0:
            length = 0
        if length > MAX_BODY_BYTES:
            self._reject_body_too_large(length, MAX_BODY_BYTES)
            return None
        return self.rfile.read(length) if length else b""

    def _reject_body_too_large(self, declared: int, limit: int) -> None:
        payload = {"ok": False, "error": {
            "code": "body_too_large",
            "message": "request body exceeds limit of %d bytes (declared %d)"
                       % (limit, declared),
        }}
        body = json_bytes(payload)
        self.send_response(413)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True
        log_warning("body too large: declared %d bytes on %s"
                    % (declared, self.path))

    def _handle_api(self) -> None:
        parsed = urlparse(self.path)
        query = {key: (values[0] if len(values) == 1 else values)
                 for key, values in parse_qs(
                     parsed.query, keep_blank_values=True).items()}
        raw_bytes = self._read_body()
        if raw_bytes is None:
            return
        headers = {key.lower(): value for key, value in self.headers.items()}
        request = Request(
            method=self.command,
            path=parsed.path,
            query=query,
            headers=headers,
            raw_body=raw_bytes.decode("utf-8", errors="replace") if raw_bytes else "",
            raw_bytes=raw_bytes,
            client_ip=self.client_address[0] if self.client_address else "",
        )
        started = time.monotonic()
        tracker = type(self).drain_tracker
        if tracker is not None:
            tracker.mark_active(self.connection)
        try:
            status, payload = self._dispatch(request)
            latency_ms = (time.monotonic() - started) * 1000.0
            try:
                self._write_response(status, payload)
                log_request(self.command, parsed.path, status, latency_ms,
                            ok=200 <= status < 400)
            except (BrokenPipeError, ConnectionResetError):
                # a client gone before the response fully
                # flushed (stream headers, first chunk, raw bodies) is
                # routine — no traceback storm in the log; the socket
                # is closed with the connection either way
                self.close_connection = True
                log_info("client disconnected during response write on %s"
                         % parsed.path)
        finally:
            if tracker is not None:
                tracker.mark_idle(self.connection, True)

    def _dispatch(self, request: Request) -> Tuple[int, dict]:
        try:
            return router.handle(request, type(self).context)
        except Exception:  # belt and suspenders: router.handle already guards
            log_error("unhandled exception on %s %s"
                      % (request.method, request.path))
            log_error(traceback.format_exc())
            return 500, {"error": {"code": "internal_error"}}

    def _write_response(self, status: int, payload) -> None:
        if isinstance(payload, StreamingResponse):
            self.send_response(status)
            self.send_header("Content-Type", payload.content_type)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            for name, value in payload.headers.items():
                self.send_header(str(name), str(value))
            self.end_headers()
            stream = self._wrap_stream_iter(payload.body_iter)
            try:
                for chunk in stream:
                    if not chunk:
                        continue
                    # one buffered write per SSE chunk :
                    # the size line, body and terminator used to be 3
                    # separate send() syscalls
                    frame = ("%x\r\n" % len(chunk)).encode("ascii") \
                        + chunk + b"\r\n"
                    self.wfile.write(frame)
                self.wfile.write(b"0\r\n\r\n")
            except (BrokenPipeError, ConnectionResetError):
                # a client cancelling a stream mid-flight is normal
                # operation, not an error storm: one
                # plain info line, no traceback — the finally below
                # still closes the upstream and records usage
                self.close_connection = True  # never reuse this socket
                log_info("client disconnected mid-stream on %s" % self.path)
            finally:
                # deterministic close on client break, normal end or
                # mid-stream socket error alike: lands in the
                # wrapper's finally -> inner generator close -> upstream
                stream.close()
            return
        if isinstance(payload, RawResponse):
            body = payload.body
            self.send_response(status)
            self.send_header("Content-Type", payload.content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            if not any(name.lower() == "cache-control"
                       for name in payload.headers):
                # raw answers (exports included) must not be cached
                # (review-v040 N-2): an explicit value in payload.headers
                # is never overwritten
                self.send_header("Cache-Control", "no-store")
            for name, value in payload.headers.items():
                self.send_header(str(name), str(value))
            if payload.filename:
                self.send_header(
                    "Content-Disposition",
                    'attachment; filename="%s"' % payload.filename)
            self.end_headers()
            self.wfile.write(body)
            return
        self._write_json(status, payload)

    def _write_json(self, status: int, payload) -> None:
        """The one JSON answer shape (headers + body), shared by the
        API writer and do_HEAD. A HEAD request gets the exact GET
        headers (Content-Length = the body length) with the body
        omitted — RFC 9110 §9.3.2."""
        body = json_bytes(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    # ── HTTP methods ──────────────────────────────────────────────────
    # do_GET lives next to the ETag plumbing above (static files go
    # through _static_with_etag; "/" serves static/index.html)

    def do_HEAD(self):
        """HEAD = the GET answer minus the body (RFC 9110 §9.3.2).

        /health dispatches as GET and answers with the identical
        headers (Content-Length = the GET JSON body length); static
        paths (including the /portal/ pages and /avatars/) take the
        same ETag branch as GET (200 + ETag/Cache-Control or a
        bodyless 304 on If-None-Match); every OTHER API path gets the
        canonical 405 JSON envelope instead of the stdlib HTML error.
        GET behavior stays untouched on every route.
        """
        path = urlparse(self.path).path
        tracker = type(self).drain_tracker
        if tracker is not None:
            tracker.mark_active(self.connection)
        try:
            if self._is_api(path):
                if path == "/health":
                    self._head_api_get(path)
                else:
                    self._write_json(405, envelope_error(ApiError(
                        "HEAD is not allowed on API paths",
                        code="method_not_allowed", http_status=405)))
            elif path.startswith("/avatars/"):
                self._serve_avatar(path)
            else:
                self._static_with_etag(head_only=True)
        finally:
            if tracker is not None:
                tracker.mark_idle(self.connection, True)

    def _head_api_get(self, path: str) -> None:
        """HEAD on a GET-only API endpoint (/health): dispatch exactly
        the GET branch, answer with the identical headers, write no
        body (Content-Length stays the GET body length)."""
        status, payload = self._dispatch(Request(
            method="GET", path=path, query={}, headers={},
            raw_body="", raw_bytes=b"",
            client_ip=self.client_address[0] if self.client_address else ""))
        self._write_json(status, payload)

    def do_POST(self):
        path = urlparse(self.path).path
        if self._is_api(path):
            return self._handle_api()
        self._write_json(405, envelope_error(ApiError(
            "POST is not allowed on static paths",
            code="method_not_allowed", http_status=405)))

    def do_PATCH(self):
        # PATCH /v1/providers/{id} — partial provider update
        path = urlparse(self.path).path
        if self._is_api(path):
            return self._handle_api()
        self._write_json(405, envelope_error(ApiError(
            "PATCH is not allowed on static paths",
            code="method_not_allowed", http_status=405)))

    def do_DELETE(self):
        # DELETE /v1/keys/{id} — archived-key cleanup only
        path = urlparse(self.path).path
        if self._is_api(path):
            return self._handle_api()
        self._write_json(405, envelope_error(ApiError(
            "DELETE is not allowed on static paths",
            code="method_not_allowed", http_status=405)))

    # ── streaming consumer safety ─────────────────────────────────
    @staticmethod
    def _wrap_stream_iter(body_iter):
        """Guarantee the upstream iterator is closed.

        A generator's finally block (where _sse_transit closes the
        upstream response) only runs once the generator has STARTED.
        When the consumer (client socket) breaks before the first
        chunk, the bare generator never starts and close() is a no-op
        — the upstream connection hangs until its read timeout. A
        generator-based wrapper would inherit exactly that trap (its
        own finally never runs on a never-started close), so this is
        a plain iterator object with a deterministic close() instead:
        it force-starts the inner generator (one next() — the body,
        with its try/finally around the upstream response, is entered
        and paused at the first yield) and then closes it, so the
        finally always executes. The normal streaming path passes
        chunks through verbatim until exhaustion.
        """
        return _SafeStreamIterator(body_iter)

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        """Route stdlib access logs into the single project logger."""
        log_info("http %s" % (format % args))


class _OpsHooks:
    """The lifecycle callbacks api/handlers/ops.py finds on
    AppContext (a tiny named tuple-like holder; main() installs it).
    restart_after_upgrade is the same graceful restart invoked by the
    upgrade worker once the new tag is checked out."""

    def __init__(self, graceful_restart, restart_after_upgrade):
        self.graceful_restart = graceful_restart
        self.restart_after_upgrade = restart_after_upgrade


class _MyapiHTTPServer(ThreadingHTTPServer):
    """Serving socket tuned for the SSE contour — a
    deeper listen backlog (parallel SDK clients + bursts must not be
    refused while threads spin up) and an explicit reuse-address so a
    quick restart does not wait out the TIME_WAIT window."""

    request_queue_size = 64
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        """A client vanishing mid-conversation (cancel during an SSE
        stream, RST between keep-alive requests) surfaces as a
        connection error from setup/handle/finish plumbing outside
        _handle_api's guards — routine, one plain line, no traceback.
        Everything else keeps the default loud reporting."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError,
                            ConnectionAbortedError)):
            log_info("client connection dropped (%s) on %s"
                     % (type(exc).__name__, client_address))
            return
        super().handle_error(request, client_address)


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="myapi", description="myapi personal proxy skeleton")
    parser.add_argument("--host", default=None,
                        help="bind host (default MYAPI_HOST or 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None,
                        help="bind port (default MYAPI_PORT or 8800)")
    parser.add_argument("--db", default=None,
                        help="sqlite path (default MYAPI_DB_PATH or var/myapi.db)")
    parser.add_argument("--env", default="",
                        help="path to an env file; loaded ONLY when given "
                             "explicitly (or via MYAPI_ENV_FILE); no cwd pickup")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)

    env_file = config.resolve_env_file(args.env)
    if env_file is not None:
        loaded = config.load_env_file(env_file)
        log_info("env file loaded: %s (%d variable(s))" % (env_file, loaded))

    host = args.host if args.host is not None else config.host()
    port = args.port if args.port is not None else config.port()
    db_path = args.db if args.db is not None else config.db_path()

    conn, created = db.ensure_db(db_path)
    if created:
        log_info("fresh db created at %s" % db_path)

    context = router.AppContext(
        db=conn, db_path=db_path, host=host, port=port,
        env_name=config.env_name(), debug=config.debug_enabled())
    MyapiHandler.context = context

    # connection registry for the graceful drain (active
    # requests incl. SSE streams wait, idle keep-alives close at once)
    tracker = ops_service.DrainTracker()
    MyapiHandler.drain_tracker = tracker

    # mtime-watch the env file; hot values (session secret,
    # MYAPI_PROVIDER__*) apply without a restart, the shared context
    # secret re-resolves so fresh portal logins use the new key.
    # a plain def (not a lambda) — the watcher ignores the
    # hook result, so the bool from reload_session_secret is dropped
    # and the callback keeps the expected -> None shape.
    def _on_env_change(_changes):
        ops_service.reload_session_secret(context)

    ops_service.start_env_watcher(
        env_file, interval=2.0, on_change=_on_env_change)

    # the free-models background sync — a daemon thread
    # (the env-watcher pattern) walking free_filter providers every
    # MYAPI_FREE_SYNC_INTERVAL seconds (default 6h, 0 = disabled).
    # Catalog errors are logged and swallowed inside the loop
    # (fail-open: a stale free list beats an emptied one).
    from services import free_sync as free_sync_service
    free_sync_service.start_free_sync_watcher(
        context, interval=config.free_sync_interval())

    def _graceful_restart(_target=None):
        # runs on a short timer thread so the /v1/ops/restart (or
        # upgrade-completion) answer is fully flushed before the
        # process exec-replaces itself; accepts the upgrade target
        # as an ignored first argument
        threading.Thread(
            target=lambda: (time.sleep(0.5),
                            ops_service.graceful_restart(server, tracker)),
            daemon=True).start()

    context.ops_hooks = _OpsHooks(_graceful_restart, _graceful_restart)
    # exec-safe DB shutdown: the restart helper closes the shared
    # connection right before os.execv replaces the image
    ops_service.register_db_closer(conn.close)

    # warn once if
    # MYAPI_SECRETS_KEY is set but weaker than the 32-byte-hex canon.
    try:
        from services.secrets import rotate_warning_if_short
        rotate_warning_if_short()
    except Exception:  # never block startup on a hint
        pass

    # SSE streams must not block parallel requests
    server = _MyapiHTTPServer((host, port), MyapiHandler)

    def _stop(signum, _frame):
        # shutdown() must run off the serve_forever thread; stop by PID
        # for operators (lesson learned: never pkill by pattern).
        log_info("signal %s received, shutting down" % signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    log_info("server started on %s:%d (env=%s, db=%s)"
             % (host, port, context.env_name, db_path))
    print("myapi skeleton: http://%s:%d/  (env: %s, db: %s)"
          % (host, port, context.env_name, db_path))
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    finally:
        # a graceful restart in flight owns the shutdown sequence
        # (drain + exec); main must not race it to process exit
        ops_service.wait_restart_ready(timeout=DRAIN_WAIT_SECONDS + 35.0)
        server.server_close()
        try:
            conn.close()
        except Exception:
            pass  # already closed by the restart helper's closer
        log_info("server stopped, db closed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
