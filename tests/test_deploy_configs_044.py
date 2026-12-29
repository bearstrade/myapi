"""Deploy contour — Dockerfile, nginx topology, compose layers,
SSL scripts, run.sh rotation, install.sh fixes.

These are FILE-LEVEL checks of the deploy zone (the task's acceptance
lives in the acceptance live probes; here we pin the structural decisions
so a future edit cannot silently undo them):

- Dockerfile: pinned alpine minor, MYAPI_IN_DOCKER, SCREENRC path fix,
  three EXPOSE ports, nginx -t at build, the shared nginx snippets;
- deploy/docker/nginx.conf: loopback full listeners + fail-closed 8082;
- snippets (their bodies live in the Dockerfile printf block): SSE
  profile, security headers, full/public location sets;
- deploy/ssl templates: ssl + SAFE bootstrap variants, redirect to the
  REAL domain (no open redirect), no 443 before a certificate exists;
- compose layers: loopback-only base ports, ssl overlay ports +
  persistent ./var/nginx mount + certbot entrypoint fix;
- setup-duckdns.sh / renew.sh: compose v2 priority, PATH pin, domain
  validation, atomic render (no fixed /tmp name), bootstrap-before-up,
  staging -> production force renewal;
- deploy/run.sh log rotation; deploy/install.sh screen/health/systemd
  fixes; host nginx templates (myapi.conf full; myapi-public.conf —
  fail-closed public).
"""

import re
import unittest
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent

DOCKERFILE = PROJECT / "Dockerfile"
NGINX_INIMAGE = PROJECT / "deploy" / "docker" / "nginx.conf"
ENTRYPOINT = PROJECT / "deploy" / "docker" / "entrypoint.sh"
COMPOSE_BASE = PROJECT / "docker-compose.yml"
COMPOSE_SSL = PROJECT / "deploy" / "ssl" / "docker-compose.ssl.yml"
SSL_TPL = PROJECT / "deploy" / "ssl" / "nginx-ssl.conf.tpl"
SSL_TPL_BOOTSTRAP = PROJECT / "deploy" / "ssl" / "nginx-ssl-bootstrap.conf.tpl"
SETUP_SH = PROJECT / "deploy" / "ssl" / "setup-duckdns.sh"
RENEW_SH = PROJECT / "deploy" / "ssl" / "renew.sh"
RUN_SH = PROJECT / "deploy" / "run.sh"
INSTALL_SH = PROJECT / "deploy" / "install.sh"
NGINX_HOST_FULL = PROJECT / "deploy" / "nginx" / "myapi.conf"
NGINX_HOST_PUBLIC = PROJECT / "deploy" / "nginx" / "myapi-public.conf"

SNIPPET_NAMES = (
    "myapi-proxy-base",
    "myapi-proxy-sse",
    "myapi-security-headers",
    "myapi-locations-full",
    "myapi-locations-public",
)


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def dockerfile_snippet(text: str, name: str) -> str:
    """Extract the body of one printf-installed nginx snippet from the
    Dockerfile: collect the quoted lines that precede the
    `> /etc/nginx/snippets/<name>.conf` marker."""
    marker = "> /etc/nginx/snippets/%s.conf" % name
    end = text.index(marker)
    body_lines = []
    for line in reversed(text[:end].splitlines()):
        stripped = line.strip()
        if not stripped:
            continue  # the partial line cut by text[:end] and stray blanks
        if stripped.endswith("\\") and stripped.startswith("'"):
            body_lines.append(stripped.rstrip("\\").strip().strip("'"))
            continue
        if stripped.startswith("'") and stripped.endswith("'"):
            body_lines.append(stripped[1:-1])
            continue
        break  # RUN prologue reached (comment lines / && printf ...)
    body_lines.reverse()
    return "\n".join(body_lines)


class TestDockerfile044(unittest.TestCase):
    """Pinned base, in-docker marker, SCREENRC fix,
    three listeners, nginx -t at build, snippets installed."""

    def setUp(self) -> None:
        self.text = read_text(DOCKERFILE)

    def test_base_image_pinned_minor(self) -> None:
        self.assertIn("FROM alpine:3.24", self.text)
        self.assertNotIn("FROM alpine:latest", self.text)

    def test_env_myapi_in_docker(self) -> None:
        self.assertRegex(self.text, r"MYAPI_IN_DOCKER=1")

    def test_env_screenrc_matches_entrypoint_file(self) -> None:
        self.assertIn("SCREENRC=/etc/myapi-screenrc", self.text)
        self.assertNotIn("/etc/myapi/screenrc", self.text)
        # the entrypoint must write exactly that file
        self.assertIn("/etc/myapi-screenrc", read_text(ENTRYPOINT))

    def test_expose_three_listeners(self) -> None:
        self.assertIn("\nEXPOSE 80 8081 8082\n", self.text)

    def test_nginx_t_runs_in_build(self) -> None:
        self.assertIn("&& nginx -t", self.text)

    def test_snippets_installed(self) -> None:
        for name in SNIPPET_NAMES:
            self.assertIn("> /etc/nginx/snippets/%s.conf" % name, self.text)

    def test_labels_and_healthcheck_kept(self) -> None:
        self.assertIn('org.opencontainers.image.title="myapi"', self.text)
        self.assertIn("HEALTHCHECK", self.text)
        self.assertIn("curl -fsS -m 5 http://127.0.0.1/health", self.text)

    def test_no_secrets_baked(self) -> None:
        # .dockerignore must keep myapi.env / var/ / tmp/ out of the image
        text = read_text(PROJECT / ".dockerignore")
        self.assertIn("myapi.env", text)
        self.assertIn("var/", text)
        self.assertIn("tmp/", text)
        self.assertIn("duckdns.env", text)

    def test_sse_snippet_directives(self) -> None:
        body = dockerfile_snippet(self.text, "myapi-proxy-sse")
        for directive in (
            "include /etc/nginx/snippets/myapi-proxy-base.conf;",
            "proxy_request_buffering off;",
            "gzip off;",
            "tcp_nodelay on;",
            "tcp_nopush off;",
            "chunked_transfer_encoding on;",
            'proxy_set_header Accept-Encoding "";',
            # nginx consumes X-Accel-Buffering (keeps the response
            # unbuffered) but hides the X-Accel-* family by default —
            # the app signal must reach proxy clients downstream
            "proxy_pass_header X-Accel-Buffering;",
            "proxy_read_timeout 600s;",
            "proxy_send_timeout 600s;",
        ):
            self.assertIn(directive, body)

    def test_proxy_base_snippet_directives(self) -> None:
        body = dockerfile_snippet(self.text, "myapi-proxy-base")
        for directive in (
            "proxy_pass http://127.0.0.1:8800;",
            "proxy_http_version 1.1;",
            "proxy_buffering off;",
            "proxy_cache off;",
            'proxy_set_header Connection "";',
            "proxy_set_header Host $http_host;",
            "proxy_set_header X-Real-IP $remote_addr;",
            "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;",
            "proxy_set_header X-Forwarded-Proto $myapi_xfp;",
        ):
            self.assertIn(directive, body)
        # no timeouts in the snippet: nginx forbids re-declaring a
        # directive in the same context, and SSE re-declares them longer;
        # the 300s baseline lives at server level of each config
        self.assertNotIn("proxy_read_timeout", body)
        self.assertNotIn("proxy_send_timeout", body)

    def test_server_level_timeouts(self) -> None:
        for text in (read_text(NGINX_INIMAGE), read_text(SSL_TPL),
                     read_text(SSL_TPL_BOOTSTRAP)):
            self.assertIn("proxy_read_timeout 300s;", text)
            self.assertIn("proxy_send_timeout 300s;", text)

    def test_security_headers_snippet(self) -> None:
        body = dockerfile_snippet(self.text, "myapi-security-headers")
        self.assertIn('add_header X-Content-Type-Options "nosniff" always;', body)
        self.assertIn('add_header X-Frame-Options "DENY" always;', body)
        self.assertIn('add_header Referrer-Policy "no-referrer" always;', body)
        self.assertNotIn("Strict-Transport-Security", body)  # 443-only

    def test_locations_full_snippet(self) -> None:
        body = dockerfile_snippet(self.text, "myapi-locations-full")
        for location in (
            "location ^~ /.well-known/acme-challenge/",
            "location = /v1/chat/completions",
            "location /v1/",
            "location = /portal/login",
            "location /",
            "location = /health",
        ):
            self.assertIn(location, body)
        self.assertIn("include /etc/nginx/snippets/myapi-proxy-sse.conf;", body)
        self.assertIn("limit_req zone=myapi_login burst=5 nodelay;", body)
        self.assertIn("limit_req_status 429;", body)
        self.assertIn("access_log off;", body)

    def test_locations_public_snippet_fail_closed(self) -> None:
        body = dockerfile_snippet(self.text, "myapi-locations-public")
        # allowlist
        for location in (
            "location = /v1/chat/completions",
            "location = /v1/models",
            "location = /v1/i18n",
            "location = /portal",
            "location = /portal/login",
            "location ~ ^/portal/(logout|me|keys|usage|usage/export|summary|playground)$",
            "location ~ ^/portal/(|index\\.html|login\\.html)$",
            "location ^~ /portal/css/",
            "location ^~ /portal/js/",
            "location ^~ /css/",
            "location ~ ^/js/(ui|i18n|chart)\\.js$",
            "location = /health",
        ):
            self.assertIn(location, body)
        # fail-closed fallthrough
        self.assertIn("location / {", body)
        self.assertIn("return 404;", body)
        # admin surfaces must NOT appear in any location line (comments
        # may mention them for readability)
        location_lines = [ln.strip() for ln in body.splitlines()
                          if ln.strip().startswith("location ")]
        for ln in location_lines:
            for admin in ("/v1/ ", "app.js", "avatars", "pages/"):
                self.assertNotIn(admin, ln)


class TestNginxInImage044(unittest.TestCase):
    """Loopback full listeners + fail-closed 8082."""

    def setUp(self) -> None:
        self.text = read_text(NGINX_INIMAGE)

    def test_rate_zones_declared(self) -> None:
        self.assertIn("limit_req_zone $binary_remote_addr zone=myapi_login:1m rate=6r/m;",
                      self.text)
        self.assertIn("limit_req_zone $binary_remote_addr zone=myapi_api:10m rate=30r/s;",
                      self.text)

    def test_full_listeners(self) -> None:
        self.assertIn("listen 80;", self.text)
        # in-container 8081 binds all interfaces ON PURPOSE: published
        # ports arrive via DNAT to eth0, a container-loopback bind is
        # unreachable (proven live); loopback-only is enforced by the
        # HOST-side publish 127.0.0.1:...:8081 in the compose layers
        self.assertIn("listen 8081;", self.text)
        self.assertNotIn("listen 127.0.0.1:8081;", self.text)

    def test_public_listener_with_allowlist(self) -> None:
        self.assertIn("listen 8082;", self.text)
        self.assertIn("include /etc/nginx/snippets/myapi-locations-public.conf;",
                      self.text)
        self.assertIn("server_tokens off;", self.text)
        self.assertIn("include /etc/nginx/snippets/myapi-security-headers.conf;",
                      self.text)
        self.assertIn("limit_req zone=myapi_api burst=40 nodelay;", self.text)
        # public contour keeps the proto DECLARED BY the external proxy
        self.assertIn("set $myapi_xfp $http_x_forwarded_proto;", self.text)
        # full contour terminates the scheme itself
        self.assertIn("set $myapi_xfp $scheme;", self.text)

    def test_no_prefix_wildcard_proxy_in_public_server(self) -> None:
        # the public server block (after `listen 8082;`) must not contain
        # a catch-all `location /v1/` proxy — only the exact allowlist
        public = self.text.split("listen 8082;", 1)[1]
        self.assertNotIn("location /v1/", public)


class TestSslTpl044(unittest.TestCase):
    """443 fail-closed + admin loopback + redirect to the
    REAL domain."""

    def setUp(self) -> None:
        self.text = read_text(SSL_TPL)

    def test_three_listeners(self) -> None:
        self.assertIn("listen 8081;", self.text)
        self.assertIn("listen 80;", self.text)
        self.assertRegex(self.text, r"listen 443 ssl;")
        self.assertNotIn("listen 127.0.0.1:8081;", self.text)

    def test_redirect_uses_rendered_domain_not_host(self) -> None:
        self.assertIn("return 301 https://{{DOMAIN}}$request_uri;", self.text)
        self.assertNotIn("return 301 https://$host", self.text)

    def test_tls_settings(self) -> None:
        self.assertIn("server_name {{DOMAIN}}", self.text)
        self.assertIn("ssl_certificate     /etc/letsencrypt/live/{{DOMAIN}}/fullchain.pem;",
                      self.text)
        self.assertIn("ssl_certificate_key /etc/letsencrypt/live/{{DOMAIN}}/privkey.pem;",
                      self.text)
        self.assertIn("ssl_protocols TLSv1.2 TLSv1.3;", self.text)
        self.assertIn("ssl_session_tickets off;", self.text)
        self.assertIn("ssl_session_cache shared:MYAPI_SSL:10m;", self.text)

    def test_fail_closed_allowlist_on_443(self) -> None:
        self.assertIn("include /etc/nginx/snippets/myapi-locations-public.conf;",
                      self.text)
        self.assertIn("server_tokens off;", self.text)
        self.assertIn("limit_req zone=myapi_api burst=40 nodelay;", self.text)

    def test_security_headers_with_hsts(self) -> None:
        self.assertIn('add_header Strict-Transport-Security "max-age=31536000" always;',
                      self.text)
        self.assertIn("include /etc/nginx/snippets/myapi-security-headers.conf;",
                      self.text)

    def test_rate_zones_declared(self) -> None:
        self.assertIn("zone=myapi_login:1m rate=6r/m;", self.text)
        self.assertIn("zone=myapi_api:10m rate=30r/s;", self.text)


class TestBootstrapTpl044(unittest.TestCase):
    """Certificate window — 80 only acme+health, 503 on /,
    no 443 listener."""

    def setUp(self) -> None:
        self.text = read_text(SSL_TPL_BOOTSTRAP)

    def test_no_443_listener(self) -> None:
        self.assertNotRegex(self.text, r"listen 443")
        # no ssl_certificate DIRECTIVE (the comment may mention the word)
        self.assertNotRegex(self.text, r"^\s*ssl_certificate", re.M)

    def test_listeners(self) -> None:
        self.assertIn("listen 8081;", self.text)
        self.assertIn("listen 80;", self.text)

    def test_acme_and_health_only_on_80(self) -> None:
        self.assertIn("location ^~ /.well-known/acme-challenge/", self.text)
        self.assertIn("location = /health", self.text)
        self.assertIn("location / {", self.text)
        self.assertIn("return 503;", self.text)

    def test_zones_declared_for_full_locations(self) -> None:
        # the full location set uses zone myapi_login on /portal/login
        self.assertIn("zone=myapi_login:1m rate=6r/m;", self.text)


class TestEntrypoint044(unittest.TestCase):
    """The entrypoint picks plain/ssl/bootstrap from the
    persistent ./var/nginx mount and gates on nginx -t."""

    def setUp(self) -> None:
        self.text = read_text(ENTRYPOINT)

    def test_ssl_dir_variants(self) -> None:
        self.assertIn('SSL_DIR=/etc/nginx/myapi-ssl.d', self.text)
        self.assertIn('myapi-ssl.conf', self.text)
        self.assertIn('myapi-bootstrap.conf', self.text)

    def test_link_and_disable_plain_variant(self) -> None:
        self.assertIn('ln -sf "$SSL_DIR/myapi-ssl.conf" "$HTTP_D/myapi-ssl.conf"',
                      self.text)
        self.assertIn('mv "$HTTP_D/myapi.conf" "$HTTP_D/myapi.conf.disabled"',
                      self.text)

    def test_bootstrap_before_ssl_branch(self) -> None:
        # ssl wins, bootstrap is the fallback order branch
        self.assertLess(self.text.index("myapi-ssl.conf"),
                        self.text.index("myapi-bootstrap.conf"))

    def test_nginx_t_gate_without_wide_open_fallback(self) -> None:
        self.assertIn("nginx -t", self.text)
        # a broken ssl config must NOT fall back to the full-access plain
        # variant: try bootstrap, otherwise the container exits (fail-closed)
        self.assertIn("no safe nginx config", self.text)
        plain_rollback = "rolling back to plain http"
        self.assertNotIn(plain_rollback, self.text)


class TestComposeLayers044(unittest.TestCase):
    """Loopback-only base ports, ssl overlay ports,
    persistent ssl mount, certbot entrypoint fix."""

    def setUp(self) -> None:
        self.base = read_text(COMPOSE_BASE)
        self.ssl = read_text(COMPOSE_SSL)

    def test_base_ports_loopback_only(self) -> None:
        self.assertIn('"127.0.0.1:${MYAPI_PORT_HOST:-8080}:80"', self.base)
        self.assertIn('"127.0.0.1:${MYAPI_PUBLIC_PORT:-8082}:8082"', self.base)
        # no direct public publishes in the base layer
        self.assertNotRegex(self.base, r'^\s*-\s*"(?:80|443):', re.M)

    def test_base_volumes_kept(self) -> None:
        self.assertIn("myapi_var:/app/var", self.base)
        self.assertIn("myapi_env:/app/myapi.env.d", self.base)

    def test_ssl_overlay_ports(self) -> None:
        self.assertIn('- "80:80"', self.ssl)
        self.assertIn('- "443:443"', self.ssl)
        self.assertIn('"127.0.0.1:${MYAPI_ADMIN_PORT:-8080}:8081"', self.ssl)

    def test_ssl_persistent_mount_readonly(self) -> None:
        self.assertIn("- ./var/nginx:/etc/nginx/myapi-ssl.d:ro", self.ssl)

    def test_certbot_entrypoint_fixed(self) -> None:
        # the old echo stub swallowed `compose run --rm certbot <args>`
        # (verified: the args never reached certbot) — the entrypoint is
        # now the certbot binary itself
        self.assertIn('entrypoint: ["certbot"]', self.ssl)
        self.assertNotIn("echo 'myapi certbot helper", self.ssl)

    def test_duckdns_env_file_kept(self) -> None:
        self.assertIn("- duckdns.env", self.ssl)


class TestSetupDuckdns044(unittest.TestCase):
    """Compose v2 priority, PATH pin, strict domain
    validation, atomic render, bootstrap-before-up, staging ->
    production switch, port collision guard."""

    def setUp(self) -> None:
        self.text = read_text(SETUP_SH)

    def test_path_pinned(self) -> None:
        self.assertIn('export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:'
                      '/usr/bin:/sbin:/bin:${PATH:-}"', self.text)

    def test_dc_prefers_compose_v2(self) -> None:
        self.assertLess(self.text.index("docker compose version"),
                        self.text.index("docker-compose version"))

    def test_domain_strict_validation(self) -> None:
        self.assertIn("^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$", self.text)
        self.assertIn("tr 'A-Z' 'a-z'", self.text)

    def test_no_fixed_tmp_render_name(self) -> None:
        self.assertNotIn("/tmp/myapi-ssl-rendered.conf", self.text)
        # atomic render: unique temp in the target dir + mv
        self.assertIn("render_tpl", self.text)
        self.assertIn('mv -f "$2.tmp.$$" "$2"', self.text)

    def test_bootstrap_before_compose_up(self) -> None:
        render_pos = self.text.index('render_tpl "$SSL_TPL_BOOTSTRAP" '
                                     '"$NGINX_SSL_DIR/myapi-bootstrap.conf"')
        up_pos = self.text.index("dc_ssl up -d myapi duckdns")
        self.assertLess(render_pos, up_pos)

    def test_staging_and_production_flags(self) -> None:
        self.assertIn('--production)  MODE="production"; LE_PROFILE="production"',
                      self.text)
        self.assertIn('--staging)     MODE="production"; LE_PROFILE="staging"',
                      self.text)
        # real-run default tier is staging (a bare --production opts in)
        self.assertIn('[ -n "$LE_PROFILE" ] || LE_PROFILE="staging"', self.text)

    def test_staging_to_production_force_renewal(self) -> None:
        self.assertIn("*[Ff]ake*|*[Ss]taging*", self.text)
        self.assertIn('FORCE_ARGS="--force-renewal"', self.text)

    def test_port_collision_guard(self) -> None:
        self.assertIn('MYAPI_PORT_HOST=80', self.text)
        self.assertIn("dot_env_value", self.text)  # safe .env scan
        # the up call passes the resolved ports explicitly
        self.assertIn('MYAPI_PORT_HOST="$PORT_FULL" MYAPI_PUBLIC_PORT='
                      '"$PORT_PUB" MYAPI_ADMIN_PORT="$PORT_ADMIN"',
                      self.text.replace("\\\n      ", " ").replace("\\\n    ", " "))

    def test_disable_ssl_removes_host_files(self) -> None:
        self.assertIn('rm -f "$NGINX_SSL_DIR/myapi-ssl.conf" '
                      '"$NGINX_SSL_DIR/myapi-bootstrap.conf"', self.text)

    def test_cron_line_pins_path(self) -> None:
        self.assertIn("PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:"
                      "/usr/bin:/sbin:/bin", self.text)
        self.assertIn("renew.sh", self.text)

    def test_verify_admin_loopback_and_404(self) -> None:
        # step 8: https /health 200, https / 404, admin loopback 200
        self.assertIn("http://127.0.0.1:${PORT_ADMIN}/health", self.text)
        self.assertIn("(ожидается 404", self.text)


class TestRenew044(unittest.TestCase):
    """PATH pin, compose v2 priority, duckdns.env and
    ssl-active pre-flight checks."""

    def setUp(self) -> None:
        self.text = read_text(RENEW_SH)

    def test_path_pinned(self) -> None:
        self.assertIn('export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:'
                      '/usr/bin:/sbin:/bin:${PATH:-}"', self.text)

    def test_dc_prefers_compose_v2(self) -> None:
        self.assertLess(self.text.index("docker compose version"),
                        self.text.index("docker-compose version"))

    def test_duckdns_env_preflight(self) -> None:
        self.assertIn('[ ! -f "$APP_DIR/duckdns.env" ]', self.text)

    def test_ssl_active_preflight(self) -> None:
        self.assertIn("ssl_active_in_container", self.text)
        self.assertIn("/etc/nginx/http.d/myapi-ssl.conf", self.text)

    def test_flags_kept(self) -> None:
        for flag in ("--force", "--dry-run", "--loop", "--stand-force"):
            self.assertIn(flag, self.text)


class TestRunSh044(unittest.TestCase):
    """Log rotation before the exec pipeline."""

    def setUp(self) -> None:
        self.text = read_text(RUN_SH)

    def test_rotation_logic(self) -> None:
        self.assertIn("MYAPI_LOG_MAX_BYTES:-10485760", self.text)
        self.assertIn('mv -f "$LOG" "$LOG.1"', self.text)
        self.assertIn("wc -c", self.text)

    def test_rotation_before_exec(self) -> None:
        self.assertLess(self.text.index('mv -f "$LOG" "$LOG.1"'),
                        self.text.index("exec python3 server.py"))

    def test_exec_pipeline_kept(self) -> None:
        self.assertIn('exec python3 server.py --env "$APP_DIR/myapi.env" '
                      '2>&1 | tee -a "$LOG"', self.text)


class TestInstallSh044(unittest.TestCase):
    """Screen path, probe host for 0.0.0.0, systemd
    failure diagnostics."""

    def setUp(self) -> None:
        self.text = read_text(INSTALL_SH)

    def test_screen_bin_detected(self) -> None:
        self.assertIn('SCREEN_BIN="$(command -v screen || echo /usr/bin/screen)"',
                      self.text)
        self.assertIn("ExecStart=$SCREEN_BIN -dmS", self.text)
        self.assertIn("ExecStop=$SCREEN_BIN -S", self.text)
        self.assertNotIn("ExecStart=/usr/bin/screen", self.text)

    def test_probe_host_for_wildcard_bind(self) -> None:
        self.assertIn('PROBE_HOST="$HOST"', self.text)
        self.assertIn('[ "$HOST" = "0.0.0.0" ]', self.text)
        self.assertIn("http://$PROBE_HOST:$PORT/health", self.text)

    def test_systemd_failure_not_swallowed(self) -> None:
        self.assertIn("enable --now $INST.service завершился с ошибкой",
                      self.text)
        self.assertIn("systemctl --user status", self.text)
        self.assertIn("XDG_RUNTIME_DIR", self.text)


class TestHostTemplates044(unittest.TestCase):
    """Host nginx templates — full (myapi.conf) and public
    fail-closed (myapi-public.conf)."""

    def setUp(self) -> None:
        self.full = read_text(NGINX_HOST_FULL)
        self.public = read_text(NGINX_HOST_PUBLIC)

    def test_full_template_sse_profile(self) -> None:
        self.assertIn("location = /v1/chat/completions", self.full)
        for directive in ("proxy_buffering off;", "proxy_request_buffering off;",
                          "gzip off;", "tcp_nodelay on;",
                          'proxy_set_header Accept-Encoding "";',
                          "proxy_read_timeout 600s;"):
            self.assertIn(directive, self.full)

    def test_full_template_login_limit_and_headers(self) -> None:
        self.assertIn("limit_req_zone $binary_remote_addr zone=myapi_login:1m rate=6r/m;",
                      self.full)
        self.assertIn("limit_req zone=myapi_login burst=5 nodelay;", self.full)
        self.assertIn("limit_req_status 429;", self.full)
        self.assertIn('add_header X-Content-Type-Options "nosniff" always;',
                      self.full)

    def test_public_template_fail_closed(self) -> None:
        self.assertIn("location / {", self.public)
        self.assertIn("return 404;", self.public)
        for location in (
            "location = /v1/chat/completions",
            "location = /v1/models",
            "location = /v1/i18n",
            "location = /portal/login",
            "location ~ ^/portal/(logout|me|keys|usage|usage/export|summary|playground)$",
            "location ~ ^/portal/(|index\\.html|login\\.html)$",
            "location ~ ^/js/(ui|i18n|chart)\\.js$",
            "location = /health",
        ):
            self.assertIn(location, self.public)
        self.assertNotIn("location /v1/ ", self.public)  # no catch-all API proxy

    def test_public_template_proxies_public_port(self) -> None:
        self.assertIn("proxy_pass http://127.0.0.1:{{MYAPI_PUBLIC_PORT}};",
                      self.public)
        # the admin loopback entrance (8080) must never be a proxy target
        self.assertNotRegex(self.public, r"proxy_pass http://127\.0\.0\.1:8080")

    def test_public_template_tls_and_headers(self) -> None:
        self.assertIn("listen 443 ssl;", self.public)
        self.assertIn("ssl_protocols TLSv1.2 TLSv1.3;", self.public)
        self.assertIn('add_header Strict-Transport-Security "max-age=31536000" always;',
                      self.public)
        self.assertIn("return 301 https://{{SERVER_NAME}}$request_uri;", self.public)
        self.assertNotIn("$host$request_uri", self.public)

    def test_zone_names_do_not_collide(self) -> None:
        # both templates may live in ONE host nginx: distinct zone names
        self.assertIn("zone=myapi_login:1m", self.full)
        self.assertIn("zone=myapi_public_login:1m", self.public)
        self.assertIn("zone=myapi_public_api:10m", self.public)
        self.assertNotIn("zone=myapi_login:1m", self.public)


if __name__ == "__main__":
    unittest.main()
