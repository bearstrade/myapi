#!/usr/bin/env bash
# myapi — TLS renewal cycle.
#
# What it does (idempotent, safe to run any time):
#   0.  pre-flight: duckdns.env must exist (the ssl compose layer
#      declares env_file: duckdns.env — without it `compose run` fails
#      cryptically), and the in-container nginx must actually be in the
#      ssl mode (/etc/nginx/http.d/myapi-ssl.conf) — otherwise the run
#      logs a clear warning and exits 0: nothing to renew in plain mode;
#   1. certbot renew --webroot (one-shot certbot/certbot container with
#      the same letsencrypt + acme_webroot volumes as the myapi nginx);
#   2. when the config/certs allow it — reload the in-container nginx
#      (docker exec <myapi> nginx -s reload): graceful reload, master
#      stays, open connections are NOT dropped (same intent as a
#      certbot --deploy-hook, but from the host: certbot runs in its
#      own container and cannot signal the myapi nginx across
#      containers — no docker socket inside certbot by design);
#   3. logs everything (cron appends to var/log/ssl-renew.log).
#
# Cron mechanics WITHOUT systemd (justification):
#   - the myapi container has no systemd/crond by design (Alpine,
#     entrypoint is a nanny shell loop); the certbot image has no
#     daemon at all;
#   - running the 12h cycle INSIDE the myapi container would require
#     certbot baked into the myapi image (forbidden: certbot must stay
#     a separate updateable service) or the host docker socket mounted
#     into the container (root-equivalent power, rejected);
#   - therefore the cycle lives on the HOST: classic crontab (a VDS is
#     a normal Linux box) runs this script every 12h (setup-duckdns.sh
#     installs the line, with PATH pinned inside the line). Hosts
#     without cron may run `renew.sh --loop` (self-repeating cycle
#     under screen/tmux; MYAPI_RENEW_INTERVAL sets the sleep, default
#     12h).
#
# usage:
#   bash deploy/ssl/renew.sh                 # normal check (cron, every 12h)
#   bash deploy/ssl/renew.sh --force         # force renewal now
#   bash deploy/ssl/renew.sh --dry-run       # show what certbot would do
#   bash deploy/ssl/renew.sh --loop          # self-repeating cycle (no cron)
#   bash deploy/ssl/renew.sh --stand-force   # stand (pebble): force renew + reload
set -u

# cron's PATH is minimal and varies by distro; pin the
# sane default first so `docker`/`docker compose` are always found
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:${PATH:-}"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
cd "$APP_DIR"

INTERVAL="${MYAPI_RENEW_INTERVAL:-43200}"   # 12h
CERTBOT_IMAGE="${MYAPI_CERTBOT_IMAGE:-certbot/certbot:latest}"
STAND_PROJECT="myapi-stand"
STAND_FQDN="myapi-stand.duckdns.org"
PEBBLE_CA="$APP_DIR/tmp/artifacts/pebble/pebble.minica.pem"

FORCE=""
DRYRUN=""
LOOP=""
STAND=0

while [ $# -gt 0 ]; do
  case "$1" in
    --force)       FORCE="--force-renewal" ;;
    --dry-run)     DRYRUN="--dry-run" ;;
    --loop)        LOOP=1 ;;
    --stand-force) STAND=1; FORCE="--force-renewal" ;;
    -h|--help)     sed -n '2,42p' "$0"; exit 0 ;;
    *) echo "renew.sh: неизвестный аргумент: $1 (см. --help)" >&2; exit 2 ;;
  esac
  shift
done

log() { echo "[ssl-renew $(date '+%F %T')] $*"; }

dc() {  #: docker compose v2 FIRST (v1.29 breaks with
        # Engine 29); v1 is a last resort
  if docker compose version >/dev/null 2>&1; then
    docker compose "$@"
  elif docker-compose version >/dev/null 2>&1; then
    docker-compose "$@"
  else
    log "ERROR: не найден ни 'docker compose' (v2), ни 'docker-compose' (v1)"
    return 2
  fi
}

# is the in-container nginx actually serving ssl? The
# production contour links the persistent config from the ./var/nginx
# mount into /etc/nginx/http.d/myapi-ssl.conf (entrypoint.sh); the
# stand keeps an in-layer copy at the same path.
ssl_active_in_container() {  # $1 = container name
  docker exec "$1" sh -c 'test -e /etc/nginx/http.d/myapi-ssl.conf' >/dev/null 2>&1
}

renew_once() {
  local rc=0
  if [ "$STAND" = "1" ]; then
    # ── stand path (pebble): same volumes/network as the stand myapi;
    # used ONLY for the local acceptance proof — production never pebbles
    docker run --rm \
      -v "${STAND_PROJECT}_letsencrypt":/etc/letsencrypt \
      -v "${STAND_PROJECT}_acme_webroot":/var/www/certbot \
      --network "${STAND_PROJECT}" \
      -v "$PEBBLE_CA":/pebble-ca.pem:ro \
      -e REQUESTS_CA_BUNDLE=/pebble-ca.pem \
      "$CERTBOT_IMAGE" renew --webroot -w /var/www/certbot $FORCE $DRYRUN
    rc=$?
    NGINX_C="myapi-stand-myapi"
    if [ $rc -eq 0 ] && [ -z "$DRYRUN" ] && ! ssl_active_in_container "$NGINX_C"; then
      log "WARNING: в $NGINX_C нет ssl-конфига (/etc/nginx/http.d/myapi-ssl.conf) — продление прошло, но reload бессмыслен (stand в http-режиме)"
      return 0
    fi
  else
    # ── production path: the compose certbot service
    if [ ! -f "$APP_DIR/duckdns.env" ]; then
      log "WARNING: $APP_DIR/duckdns.env не найден — ssl-слой compose объявляет env_file: duckdns.env и не поднимется; продление пропущено (запустите setup-duckdns.sh --production или верните файл)"
      return 0
    fi
    if ! ssl_active_in_container "myapi"; then
      log "WARNING: ssl-конфиг не активен в контейнере myapi (plain-http режим, /etc/nginx/http.d/myapi-ssl.conf отсутствует) — продление пропущено: нечего продлевать; включить ssl: setup-duckdns.sh --production"
      return 0
    fi
    dc -f docker-compose.yml -f "$SCRIPT_DIR/docker-compose.ssl.yml" \
      run --rm certbot renew --webroot -w /var/www/certbot $FORCE $DRYRUN
    rc=$?
    NGINX_C="myapi"
  fi
  [ $rc -ne 0 ] && { log "ERROR: certbot renew rc=$rc — nginx не перезагружен, старый сертификат продолжает работать"; return $rc; }
  [ -n "$DRYRUN" ] && { log "dry-run завершён — reload не выполнялся"; return 0; }
  # reload nginx: graceful, connections preserved (certs are re-read)
  if docker exec "$NGINX_C" nginx -t >/dev/null 2>&1; then
    if docker exec "$NGINX_C" nginx -s reload >/dev/null 2>&1; then
      log "nginx ($NGINX_C) перезагружен (reload, без разрыва соединений) — актуальный сертификат обслуживается"
    else
      log "ERROR: nginx reload не прошёл — проверьте: docker exec $NGINX_C nginx -t"
      return 1
    fi
  else
    log "WARNING: nginx -t не прошёл — конфиг не трогаю, работает старый (проверьте docker exec $NGINX_C nginx -t)"
    return 1
  fi
  return 0
}

if [ -n "$LOOP" ]; then
  log "режим loop: проверка каждые ${INTERVAL}s (Ctrl+C — выход)"
  while :; do renew_once || true; sleep "$INTERVAL"; done
else
  renew_once
fi
