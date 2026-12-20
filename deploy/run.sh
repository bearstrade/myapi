#!/usr/bin/env bash
# myapi — запускатель (вызывается systemd в screen)
# Логи видны в screen live И пишутся в var/log/myapi.log.
set -uo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_DIR"

mkdir -p var/log
LOG="var/log/myapi.log"

# ротация на старте — на VDS файл не должен забить диск.
# Если лог вырос до MYAPI_LOG_MAX_BYTES (байт; дефолт 10 МБ) — сдвигаем
# его в .1 (старый .1 перезаписывается), новый начинается с чистого.
MAX_BYTES="${MYAPI_LOG_MAX_BYTES:-10485760}"
if [ -f "$LOG" ] && [ "$(wc -c < "$LOG" 2>/dev/null || echo 0)" -ge "$MAX_BYTES" ] 2>/dev/null; then
  mv -f "$LOG" "$LOG.1"
  printf '[run.sh %s] rotated var/log/myapi.log -> .1 (>= %s bytes)\n' "$(date '+%F %T')" "$MAX_BYTES" > "$LOG"
fi

# env-канон myapi: файл грузится ТОЛЬКО явно (--env); путь не зависит от cwd
exec python3 server.py --env "$APP_DIR/myapi.env" 2>&1 | tee -a "$LOG"
