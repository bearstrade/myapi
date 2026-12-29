#!/bin/sh
# myapi container entrypoint: nginx + screen(myapi) + nanny
# loop, a proven pattern, now in the repo as the image entrypoint.
#
# Responsibilities:
#   - /app/myapi.env: bind from the myapi_env volume when present, else
#     generate on first start (token_hex(32), chmod 600) with a warning;
#   - nginx in front (80 -> 127.0.0.1:8800);
#   - myapi in a detached screen session (logs: docker logs + var/log);
#   - nanny loop: when the screen session dies (crash, kill -9, or the
#     os.execv self-restart after a git-tag upgrade), wipe dead sockets
#     and relaunch. Container-level lift: restart: unless-stopped.
set -u

APP_DIR=/app
ENV_FILE="$APP_DIR/myapi.env"
ENV_VOL_DIR=/app/myapi.env.d       # mountpoint of the myapi_env volume
LOG_TAG="[myapi-entry]"

# ── 1. myapi.env: volume-mounted, never baked into the image ─────
mkdir -p "$ENV_VOL_DIR"
if [ -f "$ENV_FILE" ] && [ ! -L "$ENV_FILE" ]; then
  # leftovers from a hand-made image (should not happen: .dockerignore)
  echo "$LOG_TAG WARNING: $ENV_FILE exists in the image layer — moving it to the volume"
  mv "$ENV_FILE" "$ENV_VOL_DIR/myapi.env"
fi
if [ -f "$ENV_VOL_DIR/myapi.env" ]; then
  echo "$LOG_TAG myapi.env found in the volume (secrets preserved)"
  ln -sf "$ENV_VOL_DIR/myapi.env" "$ENV_FILE"
else
  # first start: generate secrets; the file lives in the volume and
  # survives rebuilds. MYAPI_HOST/PORT pin myapi to the loopback inside
  # the container; nginx is the only exposed front.
  python3 - "$ENV_VOL_DIR/myapi.env" <<'PYEOF'
import secrets, sys, os
path = sys.argv[1]
vals = {
    "MYAPI_SECRETS_KEY": secrets.token_hex(32),
    "MYAPI_SESSION_SECRET": secrets.token_hex(32),
    "MYAPI_HOST": "127.0.0.1",
    "MYAPI_PORT": "8800",
    "MYAPI_ENV": "production",
}
with open(path, "w", encoding="utf-8") as fh:
    for k, v in vals.items():
        fh.write("%s=%s\n" % (k, v))
os.chmod(path, 0o600)
PYEOF
  chmod 600 "$ENV_VOL_DIR/myapi.env"
  ln -sf "$ENV_VOL_DIR/myapi.env" "$ENV_FILE"
  echo "$LOG_TAG WARNING: myapi.env was MISSING — generated NEW secrets"
  echo "$LOG_TAG WARNING: (MYAPI_SECRETS_KEY/MYAPI_SESSION_SECRET, token_hex(32), chmod 600)"
  echo "$LOG_TAG WARNING: stored in the volume as myapi.env.d/myapi.env — BACK IT UP;"
  echo "$LOG_TAG WARNING: losing MYAPI_SECRETS_KEY makes stored provider secrets unreadable"
fi

# ── 2. runtime dirs ──────────────────────────────────────────────
mkdir -p "$APP_DIR/var/log"
rm -rf /var/run/screen; mkdir -p /var/run/screen; chmod 700 /var/run/screen

# screen config: quiet, utf-8, autodetach (no tty inside the container)
cat > /etc/myapi-screenrc <<'EOF'
termcapinfo * ti@:te@
defscrollback 10000
startup_message off
defutf8 on
autodetach on
vbell off
EOF
export SCREENDIR=/var/run/screen SCREENRC=/etc/myapi-screenrc

launch_myapi() {
  screen -wipe >/dev/null 2>&1 || true
  screen -dmS myapi /bin/bash "$APP_DIR/deploy/run.sh" >/dev/null 2>&1
}

# ── 3. nginx: pick the config variant (plain / ssl / bootstrap) ──
# the ssl layer bind-mounts the HOST ./var/nginx dir to
# /etc/nginx/myapi-ssl.d (read-only). Whatever the setup script left
# there decides the mode — the choice survives any rebuild/recreate:
#   myapi-ssl.conf       -> ssl mode (443 fail-closed allowlist,
#                           80: acme+health+301, 127.0.0.1:8081: admin)
#   myapi-bootstrap.conf -> SAFE bootstrap mode while the FIRST
#                           certificate is being issued (80: acme +
#                           health only, / -> 503; no admin over
#                           plaintext, not even for a second)
#   neither              -> plain http variant (deploy/docker/nginx.conf)
SSL_DIR=/etc/nginx/myapi-ssl.d
HTTP_D=/etc/nginx/http.d

# normalize whatever a previous container generation left in its layer
rm -f "$HTTP_D/myapi-ssl.conf"
if [ -f "$HTTP_D/myapi.conf.disabled" ]; then
  mv "$HTTP_D/myapi.conf.disabled" "$HTTP_D/myapi.conf"
fi

NGINX_MODE=plain
if [ -f "$SSL_DIR/myapi-ssl.conf" ]; then
  ln -sf "$SSL_DIR/myapi-ssl.conf" "$HTTP_D/myapi-ssl.conf"
  mv "$HTTP_D/myapi.conf" "$HTTP_D/myapi.conf.disabled"
  NGINX_MODE=ssl
  echo "$LOG_TAG ssl config found in $SSL_DIR — nginx: ssl mode (443 + admin loopback)"
elif [ -f "$SSL_DIR/myapi-bootstrap.conf" ]; then
  ln -sf "$SSL_DIR/myapi-bootstrap.conf" "$HTTP_D/myapi-ssl.conf"
  mv "$HTTP_D/myapi.conf" "$HTTP_D/myapi.conf.disabled"
  NGINX_MODE=bootstrap
  echo "$LOG_TAG bootstrap config found — nginx: SAFE bootstrap mode (80: acme+health only, / -> 503)"
fi

if ! nginx -t >/dev/null 2>&1; then
  if [ "$NGINX_MODE" = "plain" ]; then
    echo "$LOG_TAG FATAL: nginx config test failed"
    exit 1
  fi
  # fail-closed by design: a broken ssl config must NEVER
  # fall back to the wide-open plain variant on a public :80 — try the
  # minimal bootstrap variant instead; if even that fails, the container
  # exits (docker restarts it, admin stays closed) — owner investigates.
  echo "$LOG_TAG WARNING: nginx -t failed in $NGINX_MODE mode — trying the SAFE bootstrap variant"
  rm -f "$HTTP_D/myapi-ssl.conf"
  mv "$HTTP_D/myapi.conf.disabled" "$HTTP_D/myapi.conf" 2>/dev/null || true
  if [ -f "$SSL_DIR/myapi-bootstrap.conf" ]; then
    ln -sf "$SSL_DIR/myapi-bootstrap.conf" "$HTTP_D/myapi-ssl.conf"
    mv "$HTTP_D/myapi.conf" "$HTTP_D/myapi.conf.disabled"
    if nginx -t >/dev/null 2>&1; then
      NGINX_MODE=bootstrap
      echo "$LOG_TAG fallback: SAFE bootstrap mode active (80: acme+health only, / -> 503)"
    fi
  fi
  if [ "$NGINX_MODE" != "bootstrap" ]; then
    rm -f "$HTTP_D/myapi-ssl.conf"
    mv "$HTTP_D/myapi.conf.disabled" "$HTTP_D/myapi.conf" 2>/dev/null || true
    echo "$LOG_TAG FATAL: no safe nginx config — exiting (admin stays closed)"
    exit 1
  fi
fi
nginx -g 'daemon off;' &
NGINX_PID=$!

# ── 4. nanny loop ────────────────────────────────────────────────
echo "$LOG_TAG starting myapi under screen (nanny on duty)"
launch_myapi
# first-start health probe: up to 30s
i=0
while [ $i -lt 30 ]; do
  curl -fsS -m 3 http://127.0.0.1:8800/health >/dev/null 2>&1 && break
  sleep 1; i=$((i+1))
done
if curl -fsS -m 3 http://127.0.0.1:8800/health >/dev/null 2>&1; then
  echo "$LOG_TAG myapi is UP (health ok)"
else
  echo "$LOG_TAG WARNING: myapi did not answer /health within 30s — the nanny keeps retrying"
fi

while :; do
  sleep 5
  screen -wipe >/dev/null 2>&1 || true
  # a live session shows as "Detached"; anything else -> relaunch
  if ! screen -ls 2>/dev/null | grep -qE "[0-9]+\.myapi[[:space:]]+\(Detached\)"; then
    echo "$LOG_TAG myapi session gone — relaunching (nanny)"
    launch_myapi
  fi
  # nginx lift: if the master died, the container is unhealthy anyway —
  # exit so restart: unless-stopped replaces the whole container
  kill -0 "$NGINX_PID" 2>/dev/null || { echo "$LOG_TAG nginx gone — exiting (docker restarts)"; exit 1; }
done
