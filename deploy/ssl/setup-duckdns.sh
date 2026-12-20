#!/usr/bin/env bash
# myapi — SSL first-time setup: DuckDNS + Let's Encrypt.
#
# ONE command for the owner (on the VDS, real LE, real DuckDNS):
#     bash deploy/ssl/setup-duckdns.sh --production     # боевой LE
#     bash deploy/ssl/setup-duckdns.sh --staging        # тестовый LE
#
# Local acceptance proof (this machine, fake duck + pebble CA, zero LE
# rate limits) — used by the executor and safe to repeat any time:
#     bash deploy/ssl/setup-duckdns.sh --stand
#
# A run WITHOUT --production/--stand (or with --dry-run, or with a
# fake/empty token) NEVER touches real Let's Encrypt: it walks through
# the steps interactively, explains what WOULD happen and exits
# cleanly (a fake token must not crash the script).
#
# Safety model: BEFORE the container is ever
# brought up on 0.0.0.0:80, a SAFE bootstrap nginx config is rendered
# into ./var/nginx/myapi-bootstrap.conf (80: ONLY acme-challenge +
# /health, / -> 503 — no admin over plaintext, not even for a second;
# admin only on the 127.0.0.1 loopback listener). After certbot issues
# the certificate, the ssl config is rendered into ./var/nginx/
# myapi-ssl.conf ATOMICALLY (mktemp + mv, no fixed /tmp path), the
# bootstrap file is removed, `nginx -t` runs in the container and only
# then `nginx -s reload`. Both files live on the HOST in ./var/nginx
# (persistent bind mount) — SSL survives rebuilds/recreates/reboots.
#
# Steps (each logs what it does):
#   1. ask the duck name + DuckDNS token (the OWNER creates both on
#      duckdns.org — 2 minutes, github login; see README_RU.md);
#   2. update the A-record via https://www.duckdns.org/update;
#   3. save duckdns.env (chmod 600; .gitignore + .dockerignore cover it);
#   4. render the SAFE bootstrap nginx config into ./var/nginx/;
#   5. bring up the ssl compose layer (certbot + duckdns + ports
#      80/443 + admin loopback 127.0.0.1:8080->8081) — the container
#      STARTS in the safe bootstrap mode;
#   6. issue the certificate: certbot certonly --webroot through the
#      in-container nginx (--staging = test LE, --production = real LE;
#      switching staging -> production force-renews a Fake LE cert);
#   7. render the ssl nginx config into ./var/nginx/myapi-ssl.conf,
#      remove the bootstrap file, `nginx -t` gate, `nginx -s reload`;
#   8. install the 12h renewal cycle (host crontab -> renew.sh);
#   9. verify https + the fail-closed entrances + the admin loopback,
#      print the OWNER CHEAT-SHEET (like install.sh).
#
# Rollback to the plain-http contour at any time:
#     bash deploy/ssl/setup-duckdns.sh --disable-ssl
set -u

# cron и ручные запуски не должны зависеть от PATH среды
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:${PATH:-}"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
cd "$APP_DIR"

SELF="myapi-ssl-setup"
ENV_FILE="$APP_DIR/duckdns.env"
DOT_ENV="$APP_DIR/.env"
SSL_OVERLAY="$SCRIPT_DIR/docker-compose.ssl.yml"
SSL_TPL="$SCRIPT_DIR/nginx-ssl.conf.tpl"
SSL_TPL_BOOTSTRAP="$SCRIPT_DIR/nginx-ssl-bootstrap.conf.tpl"
NGINX_SSL_DIR="$APP_DIR/var/nginx"   # persistent ssl configs
STAND_COMPOSE="$SCRIPT_DIR/stand/docker-compose.stand.yml"
STAND_PROJECT="myapi-stand"
STAND_FQDN="myapi-stand.duckdns.org"
# CA certs of the stand: pebble.minica.pem signs ONLY the pebble HTTPS
# API (certbot trusts it to talk to the ACME server); the leaf certs
# pebble issues are signed by a GENERATED root ("Pebble Root CA"),
# fetched from the pebble management endpoint into pebble-root.pem —
# that file is what curl --cacert verifies the https response with.
PEBBLE_MINICA="$APP_DIR/tmp/artifacts/pebble/pebble.minica.pem"
PEBBLE_ROOT="$APP_DIR/tmp/artifacts/pebble/pebble-root.pem"

MODE=""            # stand | production | (empty = guided dry walk)
LE_PROFILE=""      # staging | production (real-run Let's Encrypt tier)
DRYRUN=0
ARG_DISABLE=0

usage() {
  sed -n '2,36p' "$0"; echo
  echo "usage:"
  echo "  bash deploy/ssl/setup-duckdns.sh --production   # БОЕВОЙ запуск на VDS (реальный LE)"
  echo "  bash deploy/ssl/setup-duckdns.sh --staging      # реальный прогон с ТЕСТОВЫМ LE (без рейт-лимитов)"
  echo "  bash deploy/ssl/setup-duckdns.sh --stand        # локальная приёмка (pebble, фейковая утка)"
  echo "  bash deploy/ssl/setup-duckdns.sh                # интерактивный прогон с объяснениями (ничего не делает)"
  echo "  bash deploy/ssl/setup-duckdns.sh --disable-ssl  # откат к http-only "
  exit 0
}

while [ $# -gt 0 ]; do
  case "$1" in
    --stand)       MODE="stand" ;;
    --production)  MODE="production"; LE_PROFILE="production" ;;
    --staging)     MODE="production"; LE_PROFILE="staging" ;;
    --dry-run)     DRYRUN=1 ;;
    --disable-ssl) ARG_DISABLE=1 ;;
    -h|--help)     usage ;;
    *) echo "$SELF: неизвестный аргумент: $1 (см. --help)" >&2; exit 2 ;;
  esac
  shift
done

log()  { echo "[$SELF $(date '+%F %T')] $*"; }
warn() { echo "[$SELF] ВНИМАНИЕ: $*" >&2; }
die()  { echo "[$SELF] ОШИБКА: $*" >&2; exit 1; }
ASK()  { local d="$1"; shift; local r=""; read -r -p "$* " r || true; echo "${r:-$d}"; }

dc() {  #: docker compose v2 FIRST — docker-compose v1.29
        # is broken with Engine 29 (KeyError: 'ContainerConfig' AFTER
        # it stopped the old container) and is a last resort
  if docker compose version >/dev/null 2>&1; then
    docker compose "$@"
  elif docker-compose version >/dev/null 2>&1; then
    docker-compose "$@"
  else
    die "не найден ни 'docker compose' (v2), ни 'docker-compose' (v1)"
  fi
}
dc_ssl() { dc -f docker-compose.yml -f "$SSL_OVERLAY" "$@"; }
dc_stand() { dc -p "$STAND_PROJECT" -f "$STAND_COMPOSE" "$@"; }

# read MYAPI_* port settings from.env WITHOUT sourcing
# arbitrary shell code (hygiene): plain key=value scan, last one wins,
# surrounding quotes/whitespace stripped
dot_env_value() {  # $1 = key
  [ -f "$DOT_ENV" ] || return 0
  sed -n "s/^$1=//p" "$DOT_ENV" 2>/dev/null | tail -n 1 \
    | sed 's/^[[:space:]]*//;s/[[:space:]]*$//;s/^"//;s/"$//'
}

is_uint() { case "${1:-}" in ''|*[!0-9]*) return 1 ;; *) return 0 ;; esac; }

# ── --disable-ssl: rollback to the plain-http contour ────────────
if [ "$ARG_DISABLE" = "1" ]; then
  TARGET_C="${MYAPI_SSL_CONTAINER:-myapi}"
  command -v docker >/dev/null 2>&1 || die "docker не найден"
  if [ "$TARGET_C" = "myapi" ]; then
    # the ssl/bootstrap configs live on the HOST in
    # ./var/nginx (read-only INSIDE the container — cleaning there is
    # impossible by design); remove them on the host and also clean
    # whatever an OLDER container generation keeps in its layer
    rm -f "$NGINX_SSL_DIR/myapi-ssl.conf" "$NGINX_SSL_DIR/myapi-bootstrap.conf"
    docker exec "$TARGET_C" sh -c \
      "rm -f /etc/nginx/http.d/myapi-ssl.conf; [ -f /etc/nginx/http.d/myapi.conf.disabled ] && mv /etc/nginx/http.d/myapi.conf.disabled /etc/nginx/http.d/myapi.conf; exit 0" \
      || warn "docker exec $TARGET_C не прошёл (контейнер остановлен?) — просто перезапускаю"
    docker restart "$TARGET_C" >/dev/null || die "docker restart $TARGET_C не прошёл"
    log "ssl отключён ($TARGET_C): ./var/nginx/myapi-ssl.conf(-bootstrap).conf удалены на хосте, контейнер перезапущен в plain-http (сертификат в volume letsencrypt сохранён)"
  else
    # stand (legacy acceptance contour): files were docker-cp'd into
    # the container layer — clean and reload without a restart
    docker exec "$TARGET_C" sh -c \
      "rm -f /etc/nginx/http.d/myapi-ssl.conf; [ -f /etc/nginx/http.d/myapi.conf.disabled ] && mv /etc/nginx/http.d/myapi.conf.disabled /etc/nginx/http.d/myapi.conf" \
      || die "контейнер $TARGET_C не отвечает — docker exec не прошёл"
    docker exec "$TARGET_C" nginx -t >/dev/null 2>&1 || die "nginx -t упал после отката — конфиг повреждён"
    docker exec "$TARGET_C" nginx -s reload
    log "ssl отключён в $TARGET_C: снова http (сертификат и volume letsencrypt сохранены)"
  fi
  log "полная зачистка: docker volume rm myapi_letsencrypt myapi_acme_webroot (по желанию)"
  exit 0
fi

echo "=============================================================="
echo " myapi SSL: DuckDNS + Let's Encrypt (90 дней), контейнерный nginx"
echo "=============================================================="

# ── 0. sanity ───────────────────────────────────────────────────
[ -f "$SSL_OVERLAY" ]        || die "нет $SSL_OVERLAY (репозиторий повреждён?)"
[ -f "$SSL_TPL" ]            || die "нет $SSL_TPL"
[ -f "$SSL_TPL_BOOTSTRAP" ]  || die "нет $SSL_TPL_BOOTSTRAP"
[ -f "$STAND_COMPOSE" ]      || die "нет $STAND_COMPOSE"
command -v docker >/dev/null 2>&1 || die "docker не найден"
docker info >/dev/null 2>&1     || die "docker-демон недоступен (права?)"

# interactive safety: without --production/--stand/--staging nothing
# real happens
if [ -z "$MODE" ]; then
  echo
  echo "Режим не задан. Этот прогон — ОБЗОРНЫЙ: реальный выпуск сертификата"
  echo "не выполняется (рейт-лимиты Let's Encrypt не тратятся)."
  echo "  --stand       локальное доказательство конвейера (pebble-CA, фейковая утка)"
  echo "  --staging     реальный прогон с ТЕСТОВЫМ сертификатом Let's Encrypt"
  echo "  --production  БОЕВОЙ выпуск на VDS (реальный Let's Encrypt)"
  echo
  DRYRUN=1
fi
[ -n "$LE_PROFILE" ] || LE_PROFILE="staging"   # MODE=production always has one

# ── 0b. ports:.env awareness + collision guard ───
# compose MERGES ports from docker-compose.yml and the ssl overlay,
# so the base loopback mappings and the ssl admin mapping must not
# collide on the host. Unset values are shifted for ssl runs; explicit
# collisions stop the run with a clear message BEFORE compose starts.
PORT_FULL="${MYAPI_PORT_HOST:-$(dot_env_value MYAPI_PORT_HOST)}"
PORT_PUB="${MYAPI_PUBLIC_PORT:-$(dot_env_value MYAPI_PUBLIC_PORT)}"
PORT_ADMIN="${MYAPI_ADMIN_PORT:-$(dot_env_value MYAPI_ADMIN_PORT)}"
if [ -n "$PORT_FULL" ] || [ -n "$PORT_PUB" ] || [ -n "$PORT_ADMIN" ]; then
  PORT_FULL="${PORT_FULL:-8080}"; PORT_PUB="${PORT_PUB:-8082}"; PORT_ADMIN="${PORT_ADMIN:-8080}"
  is_uint "$PORT_FULL" && is_uint "$PORT_PUB" && is_uint "$PORT_ADMIN" \
    || die "MYAPI_PORT_HOST/MYAPI_PUBLIC_PORT/MYAPI_ADMIN_PORT должны быть числами (сейчас: '$PORT_FULL'/'$PORT_PUB'/'$PORT_ADMIN')"
  [ "$PORT_FULL" = "80" ] && die "MYAPI_PORT_HOST=80 конфликтует с ssl-слоем (порт 80 публикует ACME-вход). Освободите 80 или задайте другой порт в .env — базовый loopback-вход в ssl-режиме не нужен"
  [ "$PORT_PUB" = "80" ]  && die "MYAPI_PUBLIC_PORT=80 конфликтует с ssl-слоем (порт 80 занят ACME-входом)"
  [ "$PORT_FULL" = "443" ] && die "MYAPI_PORT_HOST=443 конфликтует с ssl-слоем (порт 443 публикует HTTPS)"
  [ "$PORT_PUB" = "443" ]  && die "MYAPI_PUBLIC_PORT=443 конфликтует с ssl-слоем (порт 443 публикует HTTPS)"
  [ "$PORT_FULL" = "$PORT_ADMIN" ] && die "MYAPI_PORT_HOST=$PORT_FULL совпадает с MYAPI_ADMIN_PORT=$PORT_ADMIN — ssl-слой публикует админ-loopback на этом порту; разведите их в .env"
  [ "$PORT_PUB" = "$PORT_ADMIN" ]  && die "MYAPI_PUBLIC_PORT=$PORT_PUB совпадает с MYAPI_ADMIN_PORT=$PORT_ADMIN — разведите их в .env"
  [ "$PORT_FULL" = "$PORT_PUB" ]   && die "MYAPI_PORT_HOST=$PORT_FULL совпадает с MYAPI_PUBLIC_PORT=$PORT_PUB — разведите их в .env"
  log "порты ssl-прогона: базовый loopback ${PORT_FULL}/${PORT_PUB}, админ-loopback ${PORT_ADMIN} (из окружения/.env)"
else
  PORT_FULL=18080; PORT_PUB=18082; PORT_ADMIN=8080
  log "порты из .env не заданы — для ssl-прогона базовые loopback-маппинги сдвинуты на ${PORT_FULL}/${PORT_PUB} (админ-loopback: 127.0.0.1:${PORT_ADMIN}->8081); контейнер слушает их так же, как без ssl"
fi

DUCKDNS_DOMAIN=""
DUCKDNS_TOKEN=""

# ── 1. duck name + token ────────────────────────────────────────
if [ -n "$MODE" ] && [ -f "$ENV_FILE" ] && [ "$DRYRUN" = "0" ]; then
  # shellcheck disable=SC1091
  . "$ENV_FILE" 2>/dev/null || true
  [ -n "${DUCKDNS_DOMAIN:-}" ] && log "найден $ENV_FILE (домен ${DUCKDNS_DOMAIN}.duckdns.org) — использую его"
fi

if [ -z "${DUCKDNS_DOMAIN:-}" ]; then
  if [ "$MODE" = "stand" ]; then
    DUCKDNS_DOMAIN="$(ASK "myapi-stand" "Имя утки для stand (Enter = myapi-stand):")"
  else
    DUCKDNS_DOMAIN="$(ASK "myapi" "Имя утки DuckDNS (метка БЕЗ .duckdns.org; создаст владелец на duckdns.org):")"
  fi
fi
# strict validation — lowercase, [a-z0-9-] only, 1..63,
# no leading/trailing hyphen. Anything else (dots, slashes, spaces,
# '&', unicode) breaks sed and nginx and is rejected here.
DUCKDNS_DOMAIN="$(printf '%s' "$DUCKDNS_DOMAIN" | tr 'A-Z' 'a-z' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//;s/\.duckdns\.org$//')"
if ! printf '%s' "$DUCKDNS_DOMAIN" | grep -qE '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'; then
  die "некорректное имя утки: '$DUCKDNS_DOMAIN' (разрешены только латиница/цифры, дефис внутри, 1–63 символа)"
fi
DUCKDNS_FQDN="$DUCKDNS_DOMAIN.duckdns.org"
[ "$MODE" = "stand" ] && DUCKDNS_FQDN="$STAND_FQDN"   # stand always uses the canonical fake name

# fake-token marker (uuid-shaped but not a real one)
FAKE_MARKER="00000000-1111-2222-3333-444444444444"
if [ -z "${DUCKDNS_TOKEN:-}" ]; then
  if [ "$MODE" = "stand" ]; then
    DUCKDNS_TOKEN="$FAKE_MARKER"
    log "stand-режим: токен не нужен, использую фейковый маркер"
  else
    DUCKDNS_TOKEN="$(ASK "" "Токен DuckDNS (uuid с duckdns.org; Enter = пока нет токена):")"
  fi
fi
if [ -z "$DUCKDNS_TOKEN" ]; then
  echo
  log "Токена нет — реальный выпуск невозможен, и это нормально на этом этапе."
  log "ЧТО ДАЛЬШЕ (владельцу):"
  log "  1) зайдите на https://www.duckdns.org логином github (2 минуты)"
  log "  2) создайте поддомен $DUCKDNS_DOMAIN (панель, поле add domain)"
  log "  3) скопируйте токен (uuid вверху страницы)"
  log "  4) на VDS: bash deploy/ssl/setup-duckdns.sh --production"
  log "     (там же скрипт сам обновит A-запись и выпустит сертификат)"
  log "Скрипт завершился БЕЗ изменений: контур не тронут, лимиты LE целы."
  exit 0
fi
FAKE=0
[ "$DUCKDNS_TOKEN" = "$FAKE_MARKER" ] && FAKE=1
if [ "$FAKE" = "1" ] && [ "$MODE" != "stand" ]; then
  warn "введён фейковый токен — реального DuckDNS-обновления НЕ будет (это безопасный прогон)"
fi

# ── 2. DuckDNS A-record update (real mode only) ─────────────────
if [ "$MODE" = "production" ] && [ "$FAKE" = "0" ]; then
  log "обновляю A-запись: $DUCKDNS_FQDN → текущий белый IP ..."
  UPD="$(curl -fsS -m 20 "https://www.duckdns.org/update?domains=$DUCKDNS_DOMAIN&token=$DUCKDNS_TOKEN&ip=" || true)"
  if [ "$UPD" = "OK" ]; then
    log "DuckDNS ответил OK — A-запись направлена на текущий IP"
  else
    warn "DuckDNS ответил '${UPD:-пусто}' (ожидалось OK): проверьте имя/токен; продолжаю — запись могла обновиться"
  fi
else
  log "DuckDNS-обновление пропущено ($([ "$MODE" = "stand" ] && echo "stand: фейковая утка" || echo "обзорный прогон"))."
  log "  в бою: GET https://www.duckdns.org/update?domains=$DUCKDNS_DOMAIN&token=***&ip= — направит $DUCKDNS_FQDN на белый IP VDS."
fi

# ── 3. duckdns.env (production only; the stand never touches it) ─
if [ "$MODE" = "production" ]; then
  umask 177
  printf '# myapi SSL credentials — SECRET, never in git/image\n# created by deploy/ssl/setup-duckdns.sh %s\nDUCKDNS_DOMAIN=%s\nDUCKDNS_TOKEN=%s\n' \
    "$(date '+%F %T')" "$DUCKDNS_DOMAIN" "$DUCKDNS_TOKEN" > "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  log "секреты: $ENV_FILE (chmod 600; .gitignore и .dockerignore уже содержат *.env)"
else
  log "duckdns.env не пишется ($([ "$MODE" = "stand" ] && echo "stand не использует DuckDNS — фейковый токен не сохраняем" || echo "обзорный прогон"))"
fi

# ── 3b. SAFE bootstrap config BEFORE the container faces :80 ────
# (the certificate-issuing window exposes ONLY
# acme-challenge + /health on :80; / -> 503; admin stays loopback-only)
render_tpl() {  # $1 = template, $2 = output (atomic: tmp in same dir + mv)
  mkdir -p "$(dirname "$2")"
  sed "s/{{DOMAIN}}/$DUCKDNS_FQDN/g" "$1" > "$2.tmp.$$" \
    && chmod 644 "$2.tmp.$$" && mv -f "$2.tmp.$$" "$2"
}

if [ "$MODE" = "production" ] && [ "$DRYRUN" = "0" ]; then
  render_tpl "$SSL_TPL_BOOTSTRAP" "$NGINX_SSL_DIR/myapi-bootstrap.conf"
  rm -f "$NGINX_SSL_DIR/myapi-ssl.conf"
  log "SAFE bootstrap-конфиг записан: $NGINX_SSL_DIR/myapi-bootstrap.conf (80: только ACME+/health, / -> 503)"
fi

# ── 4. ssl compose layer up ─────────────────────────────────────
PROBE_PORT=""
if [ "$DRYRUN" = "0" ]; then
  if [ "$MODE" = "stand" ]; then
    log "поднимаю stand-контур (проект $STAND_PROJECT: pebble + myapi + certbot) ..."
    [ -f "$PEBBLE_MINICA" ] || die "нет $PEBBLE_MINICA — вытащите minica-CA из образа pebble (см. README_RU.md)"
    dc_stand up -d pebble myapi 2>&1 | tail -4 || die "stand-контур не поднялся (образ myapi:latest есть? иначе: docker compose build)"
    PROBE_PORT=8442
    # fetch the CURRENT pebble root (regenerated on every pebble start):
    # it signs the leaf certs; curl verifies https responses with it.
    # The management API (15000) is itself TLS with the image minica.
    PEBBLE_IP="$(docker inspect myapi-stand-pebble --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}')"
    [ -n "$PEBBLE_IP" ] || die "не найден IP контейнера pebble"
    if ! curl -fsS -m 10 --resolve "pebble:15000:$PEBBLE_IP" --cacert "$PEBBLE_MINICA" \
         https://pebble:15000/roots/0 -o "$PEBBLE_ROOT" 2>/dev/null; then
      # older pebble: /root-cert; retry once
      curl -fsS -m 10 --resolve "pebble:15000:$PEBBLE_IP" --cacert "$PEBBLE_MINICA" \
        https://pebble:15000/root-cert -o "$PEBBLE_ROOT" \
        || die "не удалось получить pebble root CA (mgmt API 15000) — docker logs myapi-stand-pebble"
    fi
    log "pebble root CA сохранён: $PEBBLE_ROOT (для curl --cacert)"
  else
    log "поднимаю ssl-слой (certbot + duckdns + 80/443 + админ-loopback) — контейнер стартует в SAFE bootstrap-режиме ..."
    MYAPI_PORT_HOST="$PORT_FULL" MYAPI_PUBLIC_PORT="$PORT_PUB" MYAPI_ADMIN_PORT="$PORT_ADMIN" \
      dc_ssl up -d myapi duckdns 2>&1 | tail -4 || die "ssl-слой не поднялся — смотри вывод выше"
    PROBE_PORT=80
  fi
  # health wait (the myapi container may have been recreated)
  i=0; until curl -fsS -m 3 "http://127.0.0.1:${PROBE_PORT}/health" >/dev/null 2>&1; do
    i=$((i+1)); [ $i -gt 60 ] && die "/health не ответил за 60с на :$PROBE_PORT — смотри docker logs"
    sleep 1
  done
  log "myapi /health: ok (порт $PROBE_PORT)"
fi

# ── 5. certbot issue (webroot) ──────────────────────────────────
STAGING="--staging"
[ "$LE_PROFILE" = "production" ] && STAGING=""
ISSUE_LOG="$APP_DIR/tmp/logs/issue-$MODE.log"
mkdir -p "$(dirname "$ISSUE_LOG")"

if [ "$DRYRUN" = "0" ]; then
  EMAIL="admin@$DUCKDNS_FQDN"
  if [ "$MODE" = "stand" ]; then
    log "выпускаю сертификат у pebble-CA (фейковая утка $DUCKDNS_FQDN; лимиты LE не тратятся) ..."
    docker run --rm \
      -v "${STAND_PROJECT}_letsencrypt":/etc/letsencrypt \
      -v "${STAND_PROJECT}_acme_webroot":/var/www/certbot \
      --network "${STAND_PROJECT}" \
      -v "$PEBBLE_MINICA":/pebble-ca.pem:ro \
      -e REQUESTS_CA_BUNDLE=/pebble-ca.pem \
      certbot/certbot:latest \
      certonly --webroot -w /var/www/certbot -d "$DUCKDNS_FQDN" \
      --server "https://pebble:14000/dir" \
      --email "$EMAIL" --agree-tos --non-interactive --keep-until-expiring \
      2>&1 | tee "$ISSUE_LOG"
    rc=${PIPESTATUS[0]}
  else
    # switching staging -> production must not leave the
    # UNTRUSTED staging certificate in place (--keep-until-expiring
    # would keep it for weeks): detect a Fake LE issuer and force renew
    FORCE_ARGS=""
    if [ "$LE_PROFILE" = "production" ]; then
      CERT_ISSUER="$(dc_ssl run --rm --entrypoint python3 certbot -c "from cryptography import x509; print(x509.load_pem_x509_certificate(open('/etc/letsencrypt/live/$DUCKDNS_FQDN/cert.pem','rb').read()).issuer.rfc4514_string())" 2>/dev/null || true)"
      case "$CERT_ISSUER" in
        *[Ff]ake*|*[Ss]taging*)
          FORCE_ARGS="--force-renewal"
          log "найден STAGING-сертификат ($CERT_ISSUER) — боевой выпуск с --force-renewal (иначе --keep-until-expiring оставил бы untrusted-серт)"
          ;;
        "")
          log "существующий сертификат не найден/не прочитан — обычный выпуск"
          ;;
        *)
          log "существующий сертификат боевой ($CERT_ISSUER) — certbot сам решает по срокам (--keep-until-expiring)"
          ;;
      esac
    fi
    log "выпускаю сертификат ($([ "$LE_PROFILE" = "production" ] && echo 'БОЕВОЙ' || echo staging)) для $DUCKDNS_FQDN ..."
    dc_ssl run --rm certbot \
      certonly --webroot -w /var/www/certbot -d "$DUCKDNS_FQDN" \
      --email "$EMAIL" --agree-tos --non-interactive --keep-until-expiring $FORCE_ARGS $STAGING \
      2>&1 | tee "$ISSUE_LOG"
    rc=${PIPESTATUS[0]}
  fi
  [ "$rc" = "0" ] || die "certbot issue не прошёл (rc=$rc; лог: $ISSUE_LOG). Типовые причины: порт 80 недоступен снаружи, A-запись не дошла (DNS до 5 мин), токен неверный"
  log "сертификат в volume: /etc/letsencrypt/live/$DUCKDNS_FQDN/"
else
  log "обзорный прогон: выпуск пропущен (нужен --stand/--staging/--production)"
fi

# ── 6. nginx → ssl mode ─────────────────────────────────────────
nginx_container="myapi"
[ "$MODE" = "stand" ] && nginx_container="myapi-stand-myapi"

# production: render into the PERSISTENT host dir, drop
# the bootstrap file, gate on `nginx -t` in the container, reload; on
# failure restore the SAFE bootstrap mode and die (fail-closed).
# The container keeps the entrypoint's symlink pointing at whichever
# file was active at ITS start — re-point it before testing (exactly
# what the next restart would do), otherwise a removed bootstrap file
# leaves a dangling symlink and nginx -t fails with "No such file".
enable_ssl_conf_prod() {
  render_tpl "$SSL_TPL" "$NGINX_SSL_DIR/myapi-ssl.conf"
  rm -f "$NGINX_SSL_DIR/myapi-bootstrap.conf"
  docker exec "$nginx_container" sh -c \
    "ln -sf /etc/nginx/myapi-ssl.d/myapi-ssl.conf /etc/nginx/http.d/myapi-ssl.conf"
  if ! docker exec "$nginx_container" nginx -t >/dev/null 2>&1; then
    render_tpl "$SSL_TPL_BOOTSTRAP" "$NGINX_SSL_DIR/myapi-bootstrap.conf"
    rm -f "$NGINX_SSL_DIR/myapi-ssl.conf"
    docker exec "$nginx_container" sh -c \
      "ln -sf /etc/nginx/myapi-ssl.d/myapi-bootstrap.conf /etc/nginx/http.d/myapi-ssl.conf"
    docker exec "$nginx_container" nginx -s reload >/dev/null 2>&1 || true
    die "nginx -t провалился после ssl-конфига — восстановил SAFE bootstrap-режим (80: только ACME+/health); логи: docker logs $nginx_container"
  fi
  docker exec "$nginx_container" nginx -s reload
  log "ssl-конфиг активирован: $NGINX_SSL_DIR/myapi-ssl.conf (персистентный: переживает пересоздание контейнера)"
}

# stand (legacy acceptance contour): render to a UNIQUE temp
# file and docker cp into the container layer (no fixed /tmp name —
#); the container keeps its in-layer copy until recreation
enable_ssl_conf_stand() {
  TMP_RENDER="$(mktemp "$NGINX_SSL_DIR/stand-ssl-render.XXXXXX")"
  sed "s/{{DOMAIN}}/$DUCKDNS_FQDN/g" "$SSL_TPL" > "$TMP_RENDER"
  docker cp "$TMP_RENDER" "$nginx_container":/etc/nginx/http.d/myapi-ssl.conf
  rm -f "$TMP_RENDER"
  docker exec "$nginx_container" sh -c \
    "if [ -f /etc/nginx/http.d/myapi.conf ]; then mv /etc/nginx/http.d/myapi.conf /etc/nginx/http.d/myapi-http.conf.disabled; fi"
  if ! docker exec "$nginx_container" nginx -t >/dev/null 2>&1; then
    docker exec "$nginx_container" sh -c \
      "rm -f /etc/nginx/http.d/myapi-ssl.conf; [ -f /etc/nginx/http.d/myapi-http.conf.disabled ] && mv /etc/nginx/http.d/myapi-http.conf.disabled /etc/nginx/http.d/myapi.conf"
    die "nginx -t провалился после ssl-конфига — откатил на http, контур жив"
  fi
  docker exec "$nginx_container" nginx -s reload
}

if [ "$DRYRUN" = "0" ]; then
  log "включаю ssl в контейнерном nginx ($nginx_container): 443 + redirect 80→443 (acme и /health остаются на 80) ..."
  if [ "$MODE" = "stand" ]; then enable_ssl_conf_stand; else enable_ssl_conf_prod; fi
fi

# ── 7. renewal cycle (production only) ──────────────────────────
if [ "$MODE" = "production" ] && [ "$DRYRUN" = "0" ]; then
  # the cron line pins PATH (cron env is minimal) and
  # single-quotes the paths (spaces in them must not split arguments)
  CRON_LINE="0 */12 * * * PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin /bin/bash '$SCRIPT_DIR/renew.sh' >> '$APP_DIR/var/log/ssl-renew.log' 2>&1"
  mkdir -p "$APP_DIR/var/log"
  if command -v crontab >/dev/null 2>&1; then
    ( crontab -l 2>/dev/null | grep -vF "$SCRIPT_DIR/renew.sh"; echo "$CRON_LINE" ) | crontab - 2>/dev/null \
      && log "cron установлен (проверка раз в 12ч): см. crontab -l" \
      || warn "crontab не записался — добавьте строку вручную: $CRON_LINE"
  else
    warn "crontab отсутствует — альтернатива: screen -dmS ssl-renew env MYAPI_RENEW_INTERVAL=43200 $SCRIPT_DIR/renew.sh --loop"
  fi
fi

# ── 8. verify + cheat-sheet ─────────────────────────────────────
if [ "$DRYRUN" = "0" ]; then
  if [ "$MODE" = "stand" ]; then
    log "проверка https через pebble-цепочку: https://$DUCKDNS_FQDN:8443/health ..."
    # --resolve: the fake duck name has no public DNS; point it at the
    # stand's published loopback port, verify the TLS chain against the
    # pebble CA (exactly the "curl --cacert" acceptance from)
    if curl -fsS -m 10 --resolve "$DUCKDNS_FQDN:8443:127.0.0.1" \
         --cacert "$PEBBLE_ROOT" "https://$DUCKDNS_FQDN:8443/health"; then
      echo "  ← https ok (цепочка доверена pebble-CA)"
    else
      warn "https-проверка не прошла — docker logs $nginx_container"
    fi
    CODE="$(curl -s -o /dev/null -w '%{http_code}' -m 5 --resolve "$DUCKDNS_FQDN:8442:127.0.0.1" "http://$DUCKDNS_FQDN:8442/" || true)"
    log "редирект 80→443 (Host=$DUCKDNS_FQDN): HTTP $CODE (ожидается 301)"
    CODE_H="$(curl -s -o /dev/null -w '%{http_code}' -m 5 http://127.0.0.1:8442/health || true)"
    log "/health на 80 (healthcheck не сломан): HTTP $CODE_H (ожидается 200)"
    CODE_A="$(curl -s -o /dev/null -w '%{http_code}' -m 5 --resolve "$DUCKDNS_FQDN:8442:127.0.0.1" "http://$DUCKDNS_FQDN:8442/.well-known/acme-challenge/probe" || true)"
    log "acme-challenge на 80 без редиректа: HTTP $CODE_A (ожидается 404 — файл отсутствует, но location работает)"
  else
    log "проверка fail-closed-входов (шаг 6):..."
    CODE_H="$(curl -s -o /dev/null -w '%{http_code}' -m 10 "https://$DUCKDNS_FQDN/health" || true)"
    log "  https://$DUCKDNS_FQDN/health        → HTTP $CODE_H (ожидается 200)"
    CODE_ROOT="$(curl -s -o /dev/null -w '%{http_code}' -m 10 "https://$DUCKDNS_FQDN/" || true)"
    log "  https://$DUCKDNS_FQDN/              → HTTP $CODE_ROOT (ожидается 404 — админка закрыта, fail-closed)"
    CODE_ADMIN="$(curl -s -o /dev/null -w '%{http_code}' -m 5 "http://127.0.0.1:${PORT_ADMIN}/health" || true)"
    log "  http://127.0.0.1:${PORT_ADMIN}/health → HTTP $CODE_ADMIN (ожидается 200 — админ-loopback жив)"
    if [ "$CODE_H" != "200" ]; then
      warn "https не отвечает: порты 80/443 открыты на VDS? A-запись дошла (до 5 минут)?"
    fi
  fi
fi

echo
echo "====================== СПРАВКА (владельцу) ======================"
if [ "$MODE" = "stand" ]; then
cat <<EOF
СТЕНД (локальная приёмка, всё на 127.0.0.1):
  https  → curl --resolve $STAND_FQDN:8443:127.0.0.1 --cacert tmp/artifacts/pebble/pebble-root.pem https://$STAND_FQDN:8443/health
  http   → http://127.0.0.1:8442/      (redirect на 443; /health и acme — без редиректа)
  компоненты:  docker ps --filter name=myapi-stand
  продление:   bash deploy/ssl/renew.sh --stand-force    (принудительный renew у pebble + reload nginx)
  логи:        docker logs myapi-stand-pebble / myapi-stand-myapi
  снести:      docker compose -p myapi-stand -f deploy/ssl/stand/docker-compose.stand.yml down -v
Боевой запуск на VDS: bash deploy/ssl/setup-duckdns.sh --production
EOF
else
cat <<EOF
Утка:            $DUCKDNS_FQDN  (A-запись на белый IP VDS; сервис duckdns обновляет её каждые 6ч и при смене IP)
Секреты:         $ENV_FILE (chmod 600; в git НЕ попадает — .gitignore/.dockerignore)
Сертификат:      volume letsencrypt (/etc/letsencrypt), 90 дней, ключи только в volume (600)
SSL-конфиг:      $NGINX_SSL_DIR/myapi-ssl.conf — ПЕРСИСТЕНТНЫЙ на хосте:
                 переживает пересоздание контейнера и ребут;
                 НЕ редактируйте вручную — его рендерит setup-duckdns.sh из deploy/ssl/nginx-ssl.conf.tpl
Обновление:      git pull && docker compose -f docker-compose.yml -f deploy/ssl/docker-compose.ssl.yml up -d --build
                 (именно с ОБОИМИ compose-файлами, иначе при пересоздании пропадут порты 80/443
                 и монтирование $NGINX_SSL_DIR)
HTTPS:           https://$DUCKDNS_FQDN/ — fail-closed: /, /v1/keys, /js/app.js и прочая админка → 404;
                 работают только портал, /v1/chat/completions, /v1/models, /v1/i18n, /health
Админка:         ТОЛЬКО loopback: ssh -L 8080:127.0.0.1:8080 user@vds → http://127.0.0.1:8080/
HTTP→HTTPS:      80 → 301 на https://$DUCKDNS_FQDN (кроме /.well-known/acme-challenge/ и /health)
Продление:       cron раз в 12ч → $SCRIPT_DIR/renew.sh (certbot renew --webroot + nginx -s reload)
                  принудительно: bash $SCRIPT_DIR/renew.sh --force
Логи продления:  $APP_DIR/var/log/ssl-renew.log
Смена IP VDS:    ничего не делать — сервис duckdns сам перенаправит A-запись (проверка каждые 6ч);
                  сертификат НЕ пересоздаётся (имя то же, при продлении валидация идёт по webroot)
Откат ssl:       bash $SCRIPT_DIR/setup-duckdns.sh --disable-ssl  (вернёт http-only; сертификат сохранится в volume)
Бэкап:           cp $ENV_FILE /безопасное/место  +  docker run --rm -v myapi_letsencrypt:/s -v \$(pwd):/b alpine tar czf /b/letsencrypt-backup.tgz -C /s .
VDS-шаги:        1) белый IP, порты 80+443 открыты в фаерволе  2) bash deploy/ssl/setup-duckdns.sh --production
                  3) убедиться: curl -fsS https://$DUCKDNS_FQDN/health;  curl -s -o /dev/null -w '%{http_code}' https://$DUCKDNS_FQDN/  (→ 404)
Полная инструкция: deploy/ssl/README_RU.md
EOF
fi
echo "=================================================================="
log "готово."
exit 0
